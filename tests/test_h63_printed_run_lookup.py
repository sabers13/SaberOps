"""H63: printed owner commands find the runs resume and reject create (N14).

A run created by ``resume_job`` (from scratch or last candidate) or by the
reject-with-a-note flow is written to the store that holds its job -- the
owner store for scheduler-dispatched jobs and the MCP paths.  The owner then
types the command SaberOps printed (``orch status <run>`` / ``orch wait
<run>`` around a resume, ``orch accept <run>`` for a ready candidate) and the
CLI must find the run where it actually lives instead of only in the project
store the run ID names.

These tests use a real durable owner store next to a real bound project store,
a real toy repository, the real CLI dispatch and the real service seams; only
the detached execution launch is stubbed.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path

import pytest

from saberops.cli import main
from saberops.config import resolve_run_config
from saberops.db import Database, current_iso_timestamp, get_default_db_path
from saberops.jobs.models import JobState
from saberops.jobs.service import owner_action_view, submit_job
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
    Run,
    RunStatus,
    Tier,
)
from saberops.provenance import mint_run_provenance
from saberops.runtime import project_db_path_for_repo
from saberops.steering import record_steering_delivery
from saberops.supervisor import RunSupervisor

PROBE_TASK = "H63 printed owner command probe"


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
    _git(path, "config", "user.email", "h63@example.com")
    _git(path, "config", "user.name", "H63")
    (path / "README.md").write_text("# h63\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "base")
    return path, _git(path, "rev-parse", "HEAD")


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _candidate_commit(repo: Path, *, base: str, branch: str, name: str) -> str:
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
) -> Run:
    config = resolve_run_config(
        task=PROBE_TASK,
        target_repo=repo,
        manual_tier=Tier.T1,
        routing_mode="manual",
        gate_command="true",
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
        gate_command="true",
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
            model="h63-model",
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
            gate_command="true",
            exit_code=0,
            stdout="gate ok",
            stderr="",
            passed=True,
            created_at=current_iso_timestamp(),
        )
    )
    return run


def _job_for_run(db: Database, repo: Path, run_id: str, *, state: JobState) -> str:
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
            model="h63-model",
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


def _next_action(stdout: str) -> list[str]:
    """Return the exact argv of the next-action command SaberOps printed.

    The resume/reject renderer prints one line: ``    orch wait <run> | orch
    status <run>``.  The status half is checked here; it must name the run the
    command was about and must run unchanged.
    """
    lines = [line.strip() for line in stdout.splitlines() if "orch status" in line]
    assert lines, f"no printed next action in:\n{stdout}"
    command = lines[-1].split("|")[-1].strip()
    argv = shlex.split(command)
    assert argv[0] == "orch", command
    return argv[1:]


def _owner_store() -> Database:
    return Database(get_default_db_path())


def test_resume_job_run_is_found_by_the_printed_commands(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _make_repo(isolated / "resume-printed")
    # Bind the project store so the successor's project-scoped run ID resolves.
    project_db_path_for_repo(repo)
    db = _owner_store()
    parent_candidate = _candidate_commit(
        repo, base=base, branch="orch/run_h63_resume/a1", name="parent"
    )
    _seed_parent_run(
        db,
        repo,
        "run_h63_resume",
        RunStatus.FAILED,
        candidate=parent_candidate,
        base=base,
    )
    job_id = _job_for_run(db, repo, "run_h63_resume", state=JobState.FAILED)
    launches = _stub_launch(monkeypatch)

    code = main(["resume-job", job_id, "--from", "last_candidate"])
    captured = capsys.readouterr()

    assert code == 0, captured.err
    assert len(launches) == 1
    child_id = launches[0]
    child = db.get_run(child_id)
    assert child is not None, "the resumed run must be created where its job lives"

    # The exact next action printed after the resume must find the successor.
    status_argv = _next_action(captured.out)
    assert status_argv[-1] == child_id
    status_code = main(status_argv)
    status_out = capsys.readouterr()
    assert status_code == 0, status_out.err
    assert child_id in status_out.out

    # And so must the exact accept command SaberOps prints for a ready run.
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
    job = get_job(db, job_id)
    assert job is not None
    owner_action = owner_action_view(db, job)["owner_action"]
    assert owner_action == f"orch accept {child_id}"

    accept_argv = shlex.split(owner_action)
    assert accept_argv[0] == "orch"
    accept_code = main(accept_argv[1:])
    accept_out = capsys.readouterr()
    assert accept_code == 0, accept_out.err
    assert "INTEGRATION SUCCESSFUL" in accept_out.out
    assert _head(repo) == child_candidate


def test_reject_with_a_note_run_is_found_by_the_printed_commands(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _make_repo(isolated / "reject-printed")
    project_db_path_for_repo(repo)
    db = _owner_store()
    parent_candidate = _candidate_commit(
        repo, base=base, branch="orch/run_h63_reject/a1", name="parent"
    )
    _seed_parent_run(
        db,
        repo,
        "run_h63_reject",
        RunStatus.COMPLETED,
        candidate=parent_candidate,
        base=base,
    )
    job_id = _job_for_run(db, repo, "run_h63_reject", state=JobState.SUCCEEDED)
    launches = _stub_launch(monkeypatch)

    code = main(["reject", job_id, "--note", "Keep the public API unchanged."])
    captured = capsys.readouterr()

    assert code == 0, captured.err
    assert len(launches) == 1
    child_id = launches[0]
    child = db.get_run(child_id)
    assert child is not None, "the rejected run must be created where its job lives"

    status_argv = _next_action(captured.out)
    assert status_argv[-1] == child_id
    status_code = main(status_argv)
    status_out = capsys.readouterr()
    assert status_code == 0, status_out.err
    assert child_id in status_out.out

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
    job = get_job(db, job_id)
    assert job is not None
    owner_action = owner_action_view(db, job)["owner_action"]
    assert owner_action == f"orch accept {child_id}"

    accept_argv = shlex.split(owner_action)
    accept_code = main(accept_argv[1:])
    accept_out = capsys.readouterr()
    assert accept_code == 0, accept_out.err
    assert "INTEGRATION SUCCESSFUL" in accept_out.out
    assert _head(repo) == child_candidate


def test_ordinary_project_run_still_resolves_to_its_project_store(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _make_repo(isolated / "ordinary")
    project_db = Database(project_db_path_for_repo(repo), owner_db=_owner_store())
    run_id = mint_run_provenance(repo, PROBE_TASK).run_id
    candidate = _candidate_commit(
        repo, base=base, branch=f"orch/{run_id}/a1", name="ordinary"
    )
    _seed_parent_run(
        project_db,
        repo,
        run_id,
        RunStatus.COMPLETED,
        candidate=candidate,
        base=base,
    )

    code = main(["status", run_id])
    captured = capsys.readouterr()

    assert code == 0, captured.err
    assert run_id in captured.out
