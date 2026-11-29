"""Continue preserves failed candidates, frozen policy and single launch authority."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from saberops.cli import main
from saberops.config import RunConfig, reconstruct_run_config, resolve_run_config
from saberops.db import Database, current_iso_timestamp
from saberops.git import GitManager
from saberops.jobs.models import JobState
from saberops.jobs.service import submit_job
from saberops.jobs.store import (
    get_job,
    mark_dispatched,
    pending_steering_notes_for_run,
    reconcile_transition,
)
from saberops.models import (
    Attempt,
    AttemptStatus,
    CheckResult,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
    SideEffectOperation,
    Tier,
    WorkerRequest,
    WorkerResult,
)
from saberops.orchestrator import Orchestrator
from saberops.ownership import ProcessIdentity
from saberops.resume import ContinuationError, prepare_continuation, validate_continuation
from saberops.review import ReviewEngine
from saberops.service import OrchestratorService
from saberops.session_journal import SessionJournal
from saberops.steering import record_steering_delivery
from saberops.supervisor import RunSupervisor
from saberops.workers.codex import CodexAdapter
from saberops.workers.registry import AdapterRegistry


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _seed_verified_codex_posture(config_home: Path) -> None:
    """Seed an isolated owner config with a verified posture for the synthetic
    ``codex/test-model`` candidate used by this module's fixtures.

    Covers: authorized setup-only fixture migration.
    This adds ONLY the synthetic provider/posture record needed to preserve
    the module's historical continuation assertions now that unverified routes
    fail closed (M2-4b D7); no assertion or expected behaviour is changed and
    no real vendor receives an attestation. ``verified_on`` is stamped at run
    time with a 90-day TTL so replay never expires. The hermetic owner config
    additionally scopes the drawn ``chatgpt-plus`` pool exactly as packaged
    (same members) but without ``overage_possible``, so the blank test DB is
    not asked for quota evidence the historical fixture never provided; no
    production pool semantics are changed.
    """
    cfg_dir = config_home / "saberops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    today_iso = datetime.now(UTC).date().isoformat()
    cp_doc = {
        "version": 2,
        "providers": {"codex": {"state": "ALLOWED"}},
        "quota_pools": {
            "chatgpt-plus": {
                "mode": "STRICT",
                "red_line_pct": 15.0,
                "members": ["codex", "opencode/openai/*"],
                "overage_possible": False,
            }
        },
        "postures": {
            "codex": {
                "class": "A",
                "policy_urls": ["https://example.com/synthetic-test-posture"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for continue-run fixtures",
            }
        },
    }
    (cfg_dir / "control_plane.json").write_text(json.dumps(cp_doc), encoding="utf-8")


@pytest.fixture(scope="module")
def project_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One committed toy repository copied per test (T6)."""
    root = tmp_path_factory.mktemp("continue-template")
    repo = root / "project"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Continue Test")
    git(repo, "config", "user.email", "test@localhost")
    (repo / "README.md").write_text("Original project\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    return repo


@pytest.fixture
def failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project_template: Path,
) -> tuple[Database, Path, str, AdapterRegistry]:
    for key in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(key, str(tmp_path / key))
    for key in (
        "SABEROPS_PROFILE",
        "ORCH_BINDING_STORE",
        "ORCH_ACCESS_STORE",
        "ORCH_ACCESS_MODELS_STORE",
        "ORCH_READINESS_STORE",
    ):
        monkeypatch.delenv(key, raising=False)
    _seed_verified_codex_posture(tmp_path / "XDG_CONFIG_HOME")
    repo = tmp_path / "project"
    shutil.copytree(project_template, repo)
    db = Database(tmp_path / "project-state" / "runs.db")
    adapter = CodexAdapter()
    monkeypatch.setattr(adapter, "is_available", lambda: True)

    def implement(request: WorkerRequest) -> WorkerResult:
        (request.worktree_path / "features.json").write_text('{"saved_work": true}\n')
        return WorkerResult(
            "codex",
            request.model,
            AttemptStatus.SUCCESS,
            "Implemented",
            "Saved work",
            "",
            has_changes=True,
            execution_quiescent=True,
        )

    monkeypatch.setattr(adapter, "run", implement)
    registry = AdapterRegistry([adapter])
    result = Orchestrator(db=db, registry=registry, worktree_base=tmp_path / "trees").run(
        config=RunConfig(
            task="Build a useful application",
            target_repo=str(repo),
            provider_override="codex",
            model_override="test-model",
            max_attempts=1,
            gate_command="make gate",
        )
    )
    assert result.status == RunStatus.FAILED
    assert result.attempts[-1].commit_sha
    return db, repo, result.run_id, registry


def launch_without_process(
    db: Database, registry: AdapterRegistry, monkeypatch: pytest.MonkeyPatch
) -> tuple[RunSupervisor, list[str]]:
    launches: list[str] = []
    monkeypatch.setattr(
        RunSupervisor, "_launch", lambda self, run_id, config: launches.append(run_id)
    )
    return RunSupervisor(db=db, registry=registry), launches


def test_continue_repairs_saved_candidate_and_verifies_full_delta(
    failed: tuple[Database, Path, str, AdapterRegistry], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, repo, parent_id, registry = failed
    parent = db.get_run(parent_id)
    assert parent and parent.config_json
    original = db.get_attempts_for_run(parent_id)[-1]
    config = prepare_continuation(db, parent_id)
    assert config.review_enabled and config.gate_command == parent.gate_command
    assert config.task == parent.task and config.worker_binding_registry == json.loads(
        parent.config_json
    ).get("worker_binding_registry")
    assert reconstruct_run_config(config.as_dict()).as_dict() == config.as_dict()
    supervisor, launches = launch_without_process(db, registry, monkeypatch)
    child_id = supervisor.start_supervised_run(config).run_id
    assert launches == [child_id]
    staged = db.get_latest_worker_checkpoint(child_id)
    assert staged is not None
    assert staged.checkpoint_sha == original.commit_sha
    assert staged.source_attempt_id == original.id
    child = db.get_run(child_id)
    assert child and child.config_json
    assert child.base_commit == parent.base_commit
    for field in (
        "routing_snapshot_json",
        "control_plane_snapshot_json",
        "tool_contract_json",
        "gateway_snapshot_json",
    ):
        assert getattr(child, field) == getattr(parent, field)
    dispatched: list[str] = []

    def repair(request: WorkerRequest) -> WorkerResult:
        assert GitManager.get_head_commit(request.worktree_path) == original.commit_sha
        assert json.loads((request.worktree_path / "features.json").read_text())["saved_work"]
        assert "No rule to make target" in request.task
        assert (
            "Owner-requested continuation" in request.task and "[RUN VERIFICATION]" in request.task
        )
        assert "context_mode: REPAIR" in request.task
        dispatched.append(request.task)
        (request.worktree_path / "Makefile").write_text(".PHONY: gate\ngate:\n\t@true\n")
        return WorkerResult(
            "codex",
            request.model,
            AttemptStatus.SUCCESS,
            "Repaired",
            "Gate entrypoint fixed",
            "",
            has_changes=True,
            execution_quiescent=True,
        )

    monkeypatch.setattr(registry.get("codex"), "run", repair)
    reviewed: list[str] = []

    def review(self: ReviewEngine, run_id: str, **kwargs: Any) -> ReviewResult:
        current = db.get_run(run_id)
        assert current
        candidate = db.get_attempts_for_run(run_id)[-1]
        assert candidate and candidate.commit_sha
        assert db.get_checks_for_attempt(candidate.id)[-1].passed
        diff = GitManager.get_diff(candidate.worktree_path, base_commit=current.base_commit)
        assert "features.json" in diff and "Makefile" in diff
        reviewed.append(run_id)
        result = ReviewResult(
            id="continue-review",
            run_id=run_id,
            provider="fake-reviewer",
            model="independent",
            verdict=ReviewVerdict.PASS,
            summary="Reviewed full delta",
            details="PASS",
        )
        db.create_review(result)
        return result

    monkeypatch.setattr(ReviewEngine, "review_run", review)
    outcome = Orchestrator(db=db, registry=registry, worktree_base=repo.parent / "trees").run(
        config=reconstruct_run_config(json.loads(child.config_json)), run_id=child_id
    )
    assert outcome.status == RunStatus.COMPLETED
    assert len(dispatched) == 1 and reviewed == [child_id]
    assert db.get_run(parent_id).status == RunStatus.FAILED  # type: ignore[union-attr]
    assert GitManager.get_head_commit(repo) == parent.base_commit
    assert not (repo / "features.json").exists()
    assert GitManager.get_head_commit(original.worktree_path) == original.commit_sha
    stages = [
        e.payload["stage"] for e in db.get_events_by_type(child_id, "worker_started") if e.payload
    ]
    assert stages == ["repair"]


def test_concurrent_continue_is_one_durable_child_and_one_launch(
    failed: tuple[Database, Path, str, AdapterRegistry], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _, parent_id, registry = failed
    supervisor, launches = launch_without_process(db, registry, monkeypatch)
    config = prepare_continuation(db, parent_id)
    barrier = threading.Barrier(2)
    children: list[str] = []
    failures: list[BaseException] = []

    def request() -> None:
        try:
            barrier.wait()
            children.append(supervisor.start_supervised_run(config).run_id)
        except BaseException as exc:
            failures.append(exc)

    threads = [threading.Thread(target=request) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert not failures and len(children) == 2
    assert children[0] == children[1] and launches == [children[0]]
    assert db.get_continuation(parent_id) == children[0]
    assert len(db.list_runs()) == 2


@pytest.mark.parametrize(
    "problem",
    [
        "no_candidate",
        "moved_project",
        "dirty_candidate",
        "wrong_candidate",
        "wrong_policy",
        "not_failed",
        "started_effect",
        "uncertain_effect",
    ],
)
def test_unsafe_continuation_is_refused_before_launch(
    failed: tuple[Database, Path, str, AdapterRegistry],
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    db, repo, parent_id, registry = failed
    supervisor, launches = launch_without_process(db, registry, monkeypatch)
    config = prepare_continuation(db, parent_id)
    attempt = db.get_attempts_for_run(parent_id)[-1]
    if problem == "no_candidate":
        db.update_attempt(attempt.id, AttemptStatus.FAILED, commit_sha=None)
    elif problem == "moved_project":
        (repo / "extra").write_text("new")
        git(repo, "add", ".")
        git(repo, "commit", "-m", "moved")
    elif problem == "dirty_candidate":
        (Path(attempt.worktree_path) / "features.json").write_text("unsaved edit")
    elif problem == "wrong_candidate":
        assert config.continuation
        config = replace(config, continuation={**config.continuation, "candidate_sha": "a" * 40})
    elif problem == "wrong_policy":
        config = replace(config, gate_command="true", training_allowed=not config.training_allowed)
    elif problem in ("started_effect", "uncertain_effect"):
        db.journal_record_intent(
            "old-effect", parent_id, attempt.id, SideEffectOperation.TOOL_INVOCATION
        )
        if problem == "started_effect":
            db.journal_record_started("old-effect")
        else:
            db.journal_record_uncertain("old-effect", "Outcome unknown")
    else:
        db.update_run(parent_id, RunStatus.COMPLETED)
    with pytest.raises((ContinuationError, RuntimeError)):
        supervisor.start_supervised_run(config)
    assert not launches and len(db.list_runs()) == 1


def test_continue_honors_explicit_review_disable_and_preserves_work_after_cleanup(
    failed: tuple[Database, Path, str, AdapterRegistry],
) -> None:
    db, repo, parent_id, _ = failed
    parent = db.get_run(parent_id)
    assert parent and parent.config_json
    config = reconstruct_run_config(json.loads(parent.config_json))
    with db._get_connection() as conn:
        conn.execute(
            "UPDATE runs SET config_json=? WHERE id=?",
            (json.dumps(replace(config, review_disabled=True).as_dict()), parent_id),
        )
    attempt = db.get_attempts_for_run(parent_id)[-1]
    git(repo, "worktree", "remove", attempt.worktree_path)
    continued = prepare_continuation(db, parent_id)
    assert continued.review_disabled and not continued.review_enabled
    assert validate_continuation(db, continued)


@pytest.mark.parametrize("live,quiescent", [(True, True), (True, False), (False, False)])
def test_continue_refuses_live_or_uncertain_provider_sessions(
    failed: tuple[Database, Path, str, AdapterRegistry], live: bool, quiescent: bool
) -> None:
    db, _, parent_id, _ = failed
    journal = SessionJournal(db.db_path.parent / "agent-sessions")
    journal.register("old-worker", parent_id, "worker", "last-attempt", None)
    if live:
        journal.process("old-worker", ProcessIdentity.for_self().to_dict())
    journal.complete("old-worker", {"quiescent": quiescent})
    with pytest.raises(ContinuationError, match="confirmed stopped"):
        prepare_continuation(db, parent_id)


# ---------------------------------------------------------------------------
# --- folded from tests/test_h53_accept_lineage.py (H53) ---
# ---------------------------------------------------------------------------

PROBE_TASK = "H53 accept lineage probe"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _make_repo(path: Path) -> tuple[Path, str]:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "h53@example.com")
    _git(path, "config", "user.name", "H53")
    (path / "README.md").write_text("# h53\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "base")
    return path, _git(path, "rev-parse", "HEAD")


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _candidate_commit(
    repo: Path, *, base: str, branch: str, name: str
) -> str:
    """Create a real candidate commit descending from ``base`` off to the side."""
    _git(repo, "checkout", "-b", branch, base)
    (repo / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
    _git(repo, "add", f"{name}.txt")
    _git(repo, "commit", "-m", name)
    sha = _head(repo)
    _git(repo, "checkout", "main")
    return sha


def _frozen_contracts() -> tuple[str, str, str]:
    from saberops.control_plane import (
        freeze_control_plane_policy,
        load_control_plane_policy,
    )
    from saberops.routing_config import load_effective_routing, snapshot_to_payload

    created = current_iso_timestamp()
    routing_json = json.dumps(snapshot_to_payload(load_effective_routing(), created))
    frozen_control = freeze_control_plane_policy(load_control_plane_policy())
    return routing_json, frozen_control.as_json(), frozen_control.digest


def _seed_parent_run(
    db: Database,
    repo: Path,
    run_id: str,
    status: RunStatus,
    *,
    candidate: str,
    base: str,
    gate_command: str = "true",
) -> Run:
    config = resolve_run_config(
        task=PROBE_TASK,
        target_repo=repo,
        manual_tier=Tier.T1,
        routing_mode="manual",
        gate_command=gate_command,
        review_disabled=True,
        publish_candidate=False,
    )
    routing_json, control_json, control_digest = _frozen_contracts()
    run = Run(
        id=run_id,
        task=PROBE_TASK,
        target_repo=str(repo),
        base_commit=base,
        tier=Tier.T1,
        training_allowed=True,
        gate_command=gate_command,
        status=status,
        created_at=current_iso_timestamp(),
        config_json=json.dumps(config.as_dict()),
        routing_snapshot_json=routing_json,
        control_plane_snapshot_json=control_json,
        control_plane_snapshot_digest=control_digest,
    )
    db.create_run(run)
    db.create_attempt(
        Attempt(
            id=f"{run_id}_a1",
            run_id=run_id,
            attempt_number=1,
            provider="codex",
            model="h53-model",
            worktree_path=str(repo.parent / f"{run_id}-a1-wt"),
            branch_name=f"orch/{run_id}/a1",
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate,
            base_sha=base,
            created_at=current_iso_timestamp(),
        )
    )
    db.create_check(
        CheckResult(
            id=f"{run_id}_a1-check",
            attempt_id=f"{run_id}_a1",
            gate_command=gate_command,
            exit_code=0,
            stdout="gate ok",
            stderr="",
            passed=True,
            created_at=current_iso_timestamp(),
        )
    )
    return run


def _job_for_run(
    db: Database, repo: Path, run_id: str, *, state: JobState
) -> str:
    submitted = submit_job(db, repo=repo, goal=PROBE_TASK)
    job_id = submitted.job.job_id
    mark_dispatched(db, job_id, run_id)
    reconcile_transition(
        db,
        job_id,
        to=state,
        failure_reason="RUN_FAILED" if state is JobState.FAILED else None,
    )
    return job_id


def _stub_launch(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    launches: list[str] = []
    monkeypatch.setattr(
        RunSupervisor, "_launch", lambda self, run_id, config: launches.append(run_id)
    )
    return launches


def _finish_continuation(
    db: Database,
    repo: Path,
    *,
    run_id: str,
    source_candidate: str,
    candidate: str,
    branch: str,
) -> str:
    """Record the successor's gate-passed attempt, as the worker path would."""
    attempt_id = f"{run_id}_a1"
    db.create_attempt(
        Attempt(
            id=attempt_id,
            run_id=run_id,
            attempt_number=1,
            provider="codex",
            model="h53-model",
            worktree_path=str(repo),
            branch_name=branch,
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate,
            base_sha=source_candidate,
            created_at=current_iso_timestamp(),
        )
    )
    notes = pending_steering_notes_for_run(db, run_id)
    record_steering_delivery(db, notes, run_id=run_id, attempt_id=attempt_id)
    db.update_run(
        run_id,
        RunStatus.COMPLETED,
        completed_at=current_iso_timestamp(),
        final_attempt_id=attempt_id,
        result_summary="continuation candidate ready",
    )
    return attempt_id


# ---------------------------------------------------------------------------
# resume_job from=last_candidate
# ---------------------------------------------------------------------------


def test_accepts_a_candidate_from_resume_job_last_candidate(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _make_repo(isolated / "last-candidate")
    db = Database(isolated / "last-candidate.db")
    parent_candidate = _candidate_commit(
        repo, base=base, branch="orch/run_parent/a1", name="parent"
    )
    _seed_parent_run(
        db,
        repo,
        "run_parent",
        RunStatus.FAILED,
        candidate=parent_candidate,
        base=base,
    )
    job_id = _job_for_run(db, repo, "run_parent", state=JobState.FAILED)
    _stub_launch(monkeypatch)
    service = OrchestratorService(db=db)

    resumed = service.resume_job(job_id, from_="last_candidate")
    child_id = resumed["run_id"]
    child = db.get_run(child_id)
    assert child is not None
    assert child.base_commit == base
    child_candidate = _candidate_commit(
        repo, base=parent_candidate, branch=f"orch/{child_id}/a1", name="child"
    )
    _finish_continuation(
        db,
        repo,
        run_id=child_id,
        source_candidate=parent_candidate,
        candidate=child_candidate,
        branch=f"orch/{child_id}/a1",
    )

    result = service.accept_run(child_id, gate_timeout=60.0)

    assert result.accepted is True
    assert result.final_sha == child_candidate
    assert _head(repo) == child_candidate
    job = get_job(db, job_id)
    assert job is not None and job.current_run_id == child_id


# ---------------------------------------------------------------------------
# resume_job from=scratch (fresh attempt keeps working)
# ---------------------------------------------------------------------------


def test_accepts_a_candidate_from_resume_job_scratch(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _make_repo(isolated / "from-scratch")
    db = Database(isolated / "from-scratch.db")
    parent_candidate = _candidate_commit(
        repo, base=base, branch="orch/run_scratch_parent/a1", name="parent"
    )
    _seed_parent_run(
        db,
        repo,
        "run_scratch_parent",
        RunStatus.FAILED,
        candidate=parent_candidate,
        base=base,
    )
    job_id = _job_for_run(db, repo, "run_scratch_parent", state=JobState.FAILED)
    _stub_launch(monkeypatch)
    service = OrchestratorService(db=db)

    resumed = service.resume_job(job_id, from_="scratch")
    child_id = resumed["run_id"]
    child = db.get_run(child_id)
    assert child is not None and child.base_commit == base
    child_candidate = _candidate_commit(
        repo, base=base, branch=f"orch/{child_id}/a1", name="fresh"
    )
    _finish_continuation(
        db,
        repo,
        run_id=child_id,
        source_candidate=base,
        candidate=child_candidate,
        branch=f"orch/{child_id}/a1",
    )

    result = service.accept_run(child_id, gate_timeout=60.0)

    assert result.accepted is True
    assert _head(repo) == child_candidate


# ---------------------------------------------------------------------------
# reject the candidate with a note, then accept the corrected candidate
# ---------------------------------------------------------------------------


def test_accepts_a_candidate_after_reject_with_a_note(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _make_repo(isolated / "reject-note")
    db = Database(isolated / "reject-note.db")
    parent_candidate = _candidate_commit(
        repo, base=base, branch="orch/run_reject/a1", name="parent"
    )
    _seed_parent_run(
        db,
        repo,
        "run_reject",
        RunStatus.COMPLETED,
        candidate=parent_candidate,
        base=base,
    )
    job_id = _job_for_run(db, repo, "run_reject", state=JobState.SUCCEEDED)
    _stub_launch(monkeypatch)
    service = OrchestratorService(db=db)

    rejected = service.reject_job(job_id, note="Keep the public API unchanged.")
    child_id = rejected["run_id"]
    child = db.get_run(child_id)
    assert child is not None and child.base_commit == base
    child_candidate = _candidate_commit(
        repo, base=parent_candidate, branch=f"orch/{child_id}/a1", name="corrected"
    )
    _finish_continuation(
        db,
        repo,
        run_id=child_id,
        source_candidate=parent_candidate,
        candidate=child_candidate,
        branch=f"orch/{child_id}/a1",
    )

    result = service.accept_run(child_id, gate_timeout=60.0)

    assert result.accepted is True
    assert _head(repo) == child_candidate


# ---------------------------------------------------------------------------
# Unrelated bases are still refused
# ---------------------------------------------------------------------------


def test_refuses_a_continuation_candidate_with_an_unrelated_base(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _make_repo(isolated / "unrelated")
    db = Database(isolated / "unrelated.db")
    parent_candidate = _candidate_commit(
        repo, base=base, branch="orch/run_unrelated/a1", name="parent"
    )
    _seed_parent_run(
        db,
        repo,
        "run_unrelated",
        RunStatus.FAILED,
        candidate=parent_candidate,
        base=base,
    )
    job_id = _job_for_run(db, repo, "run_unrelated", state=JobState.FAILED)
    _stub_launch(monkeypatch)
    service = OrchestratorService(db=db)

    resumed = service.resume_job(job_id, from_="last_candidate")
    child_id = resumed["run_id"]
    # A real commit that is in no way part of this job's lineage.
    unrelated = _candidate_commit(
        repo, base=base, branch="orch/stranger/a1", name="stranger"
    )
    unrelated_head = _candidate_commit(
        repo, base=unrelated, branch="orch/stranger/a2", name="stranger2"
    )
    _finish_continuation(
        db,
        repo,
        run_id=child_id,
        source_candidate=unrelated_head,
        candidate=unrelated_head,
        branch="orch/stranger/a2",
    )

    with pytest.raises(RuntimeError, match="not the authorized base"):
        service.accept_run(child_id, gate_timeout=60.0)
    assert _head(repo) == base


# ---------------------------------------------------------------------------
# orch accept exits non-zero when integration fails (N9)
# ---------------------------------------------------------------------------


def test_cli_accept_exits_non_zero_when_the_gate_fails(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _make_repo(isolated / "gate-failure")
    db = Database(isolated / "gate-failure.db")
    candidate = _candidate_commit(
        repo, base=base, branch="orch/run_gate_fail/a1", name="candidate"
    )
    _seed_parent_run(
        db,
        repo,
        "run_gate_fail",
        RunStatus.COMPLETED,
        candidate=candidate,
        base=base,
        gate_command="false",
    )

    code = main(["accept", "run_gate_fail", "--db", str(db.db_path)])
    captured = capsys.readouterr()

    assert code == 1
    assert "Integration failed" in captured.err
    assert "INTEGRATION SUCCESSFUL" not in captured.out
    assert _head(repo) == base
