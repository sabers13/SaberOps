"""R3-E1.1: exact REVIEWER dispatch authority on the production path.

The owner-selected exact REVIEWER binding must govern every production
semantic-review dispatch -- not just the service/manual seam -- and the
exact binding must be re-resolved at the final reviewer launch boundary.
Hermetic and offline: no provider, model, credential, or network access.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from saberops.accept import AcceptEngine
from saberops.config import resolve_run_config
from saberops.control_plane import (
    BindingRole,
    OwnerBindings,
    load_owner_bindings,
    materialize_discovered_binding,
    save_owner_bindings,
    upsert_owner_binding,
)
from saberops.db import Database
from saberops.jobs.models import Job, JobRequirements, JobState, WaitingReason
from saberops.jobs.service import job_dispatch_spec
from saberops.models import (
    Attempt,
    AttemptStatus,
    DispatchStage,
    ReviewVerdict,
    Run,
    RunStatus,
    Tier,
    WorkerCandidate,
    WorkerRequest,
    WorkerResult,
)
from saberops.orchestrator import Orchestrator
from saberops.review import (
    REVIEW_DIFF_BUDGET_BYTES,
    ReviewEngine,
    select_reviewer_ladder_unfiltered,
)
from saberops.run_creation import resolve_effective_run_config
from saberops.workers.base import WorkerAdapter
from saberops.workers.registry import AdapterRegistry

_R3E1_CREATED = "2026-09-25T00:00:00+00:00"
_R3E1_PROVIDER = "opencode"
_R3E1_WORKER_MODEL = "r3e1-worker-model"
_R3E1_REVIEWER_MODEL = "r3e1-reviewer-model"
_R3E1_CONNECTION = "r3e1-conn"


@pytest.fixture()
def isolated_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Covers: authorized setup-only fixture migration
    for synthetic r3e1 candidates.
    """
    state = tmp_path / "state"
    config = tmp_path / "config"
    cache = tmp_path / "cache"
    state.mkdir(parents=True)
    config.mkdir(parents=True)
    cache.mkdir(parents=True)
    cfg_dir = config / "saberops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    today_iso = datetime.now(UTC).date().isoformat()
    cp_doc = {
        "version": 2,
        "providers": {
            "opencode": {"state": "ALLOWED"},
            "codex": {"state": "ALLOWED"},
            "antigravity": {"state": "ALLOWED"},
        },
        "quota_pools": {
            "opencode": {"mode": "UNENFORCED", "overage_possible": False},
            "opencode-go": {"mode": "UNENFORCED", "overage_possible": False},
            "opencode-zen": {"mode": "UNENFORCED", "overage_possible": False},
            "chatgpt-plus": {"mode": "UNENFORCED", "overage_possible": False},
        },
        "postures": {
            "opencode": {
                "class": "A",
                "policy_urls": ["https://example.com/opencode-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for r3e1 candidate characterization",
            },
            "opencode/opencode-go/*": {
                "class": "A",
                "policy_urls": ["https://example.com/opencode-go-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for r3e1 candidate characterization",
            },
            "opencode/opencode/*": {
                "class": "C",
                "policy_urls": ["https://example.com/opencode-zen-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for r3e1 candidate characterization",
            },
            "codex": {
                "class": "A",
                "policy_urls": ["https://example.com/codex-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for r3e1 candidate characterization",
            },
            "antigravity": {
                "class": "A",
                "policy_urls": ["https://example.com/antigravity-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for r3e1 candidate characterization",
            },
        },
    }
    (cfg_dir / "control_plane.json").write_text(json.dumps(cp_doc), encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.delenv("ORCH_BINDING_STORE", raising=False)
    monkeypatch.delenv("SABEROPS_PROFILE", raising=False)


class _R3E1ScriptedAdapter(WorkerAdapter):
    """Hermetic adapter: the implementer writes a file, the reviewer passes."""

    def __init__(
        self, call_log: list[str], env_log: list[dict[str, str]]
    ) -> None:
        self._call_log = call_log
        self._env_log = env_log

    @property
    def provider_name(self) -> str:
        return _R3E1_PROVIDER

    def is_available(self) -> bool:
        return True

    def run(self, request: WorkerRequest) -> WorkerResult:
        if request.read_only:
            self._call_log.append(f"review:{request.model}")
            self._env_log.append(dict(request.env) if request.env else {})
            return WorkerResult(
                provider=self.provider_name,
                model=request.model,
                status=AttemptStatus.SUCCESS,
                summary="Scripted reviewer approved",
                stdout="VERDICT: PASS\n",
                stderr="",
                changed_paths=[],
                has_changes=False,
            )
        self._call_log.append(request.model)
        target = request.worktree_path / "r3e1.txt"
        target.write_text("r3e1 candidate\n", encoding="utf-8")
        return WorkerResult(
            provider=self.provider_name,
            model=request.model,
            status=AttemptStatus.SUCCESS,
            summary="Wrote r3e1.txt",
            stdout="",
            stderr="",
            changed_paths=["r3e1.txt"],
            has_changes=True,
        )


def _patch_implementer_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin worker routing to the single R3-E1.1 implementer candidate."""

    def _resolve(**_: Any) -> list[WorkerCandidate]:
        return [WorkerCandidate(_R3E1_PROVIDER, _R3E1_WORKER_MODEL)]

    monkeypatch.setattr(
        "saberops.orchestrator.resolve_candidate_chain", _resolve
    )


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True
    )
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "Makefile").write_text("gate:\n\t@echo ok\n", encoding="utf-8")
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=path, check=True, capture_output=True
    )
    return path


def _seed_configured_reviewer() -> str:
    """Seed one REVIEWER binding and select it; return its binding id."""
    reviewer, profile, pool = materialize_discovered_binding(
        connection_id=_R3E1_CONNECTION,
        provider=_R3E1_PROVIDER,
        model=_R3E1_REVIEWER_MODEL,
        binding_role=BindingRole.CHECK,
    )
    owner = upsert_owner_binding(
        OwnerBindings(), binding=reviewer, profile=profile, pool=pool
    )
    save_owner_bindings(replace(owner, reviewer_binding_ids=(reviewer.binding_id,)))
    return reviewer.binding_id


def _seed_reviewable_run(db: Database, repo: Path, run_id: str) -> Run:
    """Covers: authorized setup-only fixture migration
    for synthetic r3e1 reviewable run.
    """
    from saberops.control_plane.policy import freeze_control_plane_policy, load_control_plane_policy

    frozen = freeze_control_plane_policy(load_control_plane_policy())
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    run = Run(
        id=run_id,
        task="r3e1 dispatch authority probe",
        target_repo=str(repo),
        base_commit=base,
        tier=Tier.T1,
        training_allowed=True,
        gate_command="true",
        status=RunStatus.RUNNING,
        created_at=_R3E1_CREATED,
        control_plane_snapshot_json=frozen.as_json(),
        control_plane_snapshot_digest=frozen.digest,
    )
    db.create_run(run)
    db.create_attempt(
        Attempt(
            id=f"{run_id}-a1",
            run_id=run_id,
            attempt_number=1,
            provider=_R3E1_PROVIDER,
            model=_R3E1_WORKER_MODEL,
            worktree_path=str(repo),
            branch_name="main",
            status=AttemptStatus.SUCCESS,
            commit_sha=base,
            created_at=_R3E1_CREATED,
        )
    )
    return run


def _legacy_head_model() -> str:
    """Return the model the legacy ladder would launch first, from the real seam."""
    head = select_reviewer_ladder_unfiltered(
        _R3E1_PROVIDER, _R3E1_WORKER_MODEL, Tier.T1
    )[0]
    assert head.provider == _R3E1_PROVIDER
    assert head.model != _R3E1_REVIEWER_MODEL
    assert head.binding_id is None
    return head.model


def _run_production(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    review_mode: str,
    subdir: str,
) -> tuple[Any, list[str], list[dict[str, str]], Database]:
    """Drive the real in-run review lifecycle; return result, logs, db."""
    repo = _git_repo(tmp_path / subdir / "repo")
    call_log: list[str] = []
    env_log: list[dict[str, str]] = []
    _patch_implementer_chain(monkeypatch)
    db = Database(tmp_path / subdir / "orch.db")
    orch = Orchestrator(
        db=db,
        registry=AdapterRegistry([_R3E1ScriptedAdapter(call_log, env_log)]),
        worktree_base=tmp_path / subdir / "wt",
    )
    config = resolve_run_config(
        task="r3e1 probe",
        target_repo=repo,
        gate_command="true",
        review=True,
        review_mode=review_mode,
        publish_candidate=False,
    )
    result = orch.run(config=config, is_peak=False)
    return result, call_log, env_log, db


# --- production review loops -------------------------------------------------


def test_production_bounded_review_launches_configured_reviewer(
    isolated_xdg: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bounded in-run review launches B, never the legacy head A."""
    reviewer_id = _seed_configured_reviewer()
    legacy_a = _legacy_head_model()
    result, call_log, env_log, db = _run_production(
        tmp_path, monkeypatch, review_mode="bounded", subdir="bounded"
    )
    assert result.passed is True
    assert f"review:{_R3E1_REVIEWER_MODEL}" in call_log
    assert f"review:{legacy_a}" not in call_log
    reviews = db.get_reviews_for_run(result.run_id)
    assert reviews
    assert reviews[-1].provider == _R3E1_PROVIDER
    assert reviews[-1].model == _R3E1_REVIEWER_MODEL
    evidence = [
        e
        for e in db.get_dispatch_evidence_for_run(result.run_id)
        if e.stage == DispatchStage.REVIEW
    ]
    assert evidence
    assert all(e.binding_id == reviewer_id for e in evidence)
    assert env_log
    assert all(
        env.get("ORCH_EXECUTION_BINDING_ID") == reviewer_id for env in env_log
    )


def test_production_max_review_launches_configured_reviewer(
    isolated_xdg: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MAX in-run review launches B, never the legacy head A."""
    reviewer_id = _seed_configured_reviewer()
    legacy_a = _legacy_head_model()
    result, call_log, env_log, db = _run_production(
        tmp_path, monkeypatch, review_mode="max", subdir="max"
    )
    assert result.passed is True
    assert f"review:{_R3E1_REVIEWER_MODEL}" in call_log
    assert f"review:{legacy_a}" not in call_log
    evidence = [
        e
        for e in db.get_dispatch_evidence_for_run(result.run_id)
        if e.stage == DispatchStage.REVIEW
    ]
    assert evidence
    assert all(e.binding_id == reviewer_id for e in evidence)


def test_production_unconfigured_review_uses_legacy_ladder(
    isolated_xdg: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: without a configured Reviewer the legacy head A launches."""
    legacy_a = _legacy_head_model()
    result, call_log, _env_log, _db = _run_production(
        tmp_path, monkeypatch, review_mode="bounded", subdir="legacy"
    )
    assert result.passed is True
    assert f"review:{legacy_a}" in call_log
    assert f"review:{_R3E1_REVIEWER_MODEL}" not in call_log


def test_production_review_with_invalid_reviewer_fails_closed(
    isolated_xdg: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured-but-missing Reviewer fails the run with zero review launch."""
    _seed_configured_reviewer()
    owner = load_owner_bindings()
    save_owner_bindings(
        replace(
            owner,
            reviewer_binding_ids=(
                f"discovered-binding:reviewer:{_R3E1_CONNECTION}:missing",
            ),
        )
    )
    repo = _git_repo(tmp_path / "invalid" / "repo")
    call_log: list[str] = []
    env_log: list[dict[str, str]] = []
    _patch_implementer_chain(monkeypatch)
    db = Database(tmp_path / "invalid" / "orch.db")
    orch = Orchestrator(
        db=db,
        registry=AdapterRegistry([_R3E1ScriptedAdapter(call_log, env_log)]),
        worktree_base=tmp_path / "invalid" / "wt",
    )
    config = resolve_run_config(
        task="r3e1 probe",
        target_repo=repo,
        gate_command="true",
        review=True,
        publish_candidate=False,
    )
    # The run-level boundary terminalizes the refusal as a failed run:
    # no exception escapes, no legacy reviewer is substituted.
    result = orch.run(config=config, is_peak=False)
    assert result.passed is False
    assert "REVIEWER_BINDING_NOT_FOUND" in (result.summary or "")
    assert [entry for entry in call_log if entry.startswith("review:")] == []
    assert db.get_reviews_for_run(result.run_id) == []
    assert [
        e
        for e in db.get_dispatch_evidence_for_run(result.run_id)
        if e.stage == DispatchStage.REVIEW
    ] == []
    assert (
        db.get_events_by_type(result.run_id, "review_dispatch_started") == []
    )
    refusals = db.get_events_by_type(result.run_id, "reviewer_binding_unresolvable")
    assert len(refusals) == 1
    assert refusals[0].payload is not None
    assert refusals[0].payload["reason"] == "REVIEWER_BINDING_NOT_FOUND"


# --- launch-boundary refusal --------------------------------------------------


def _reviewer_pair() -> tuple[str, str, str]:
    """Seed REVIEWER bindings for two models plus a WORKER twin; return ids."""
    owner = OwnerBindings()
    first, first_profile, first_pool = materialize_discovered_binding(
        connection_id=_R3E1_CONNECTION,
        provider=_R3E1_PROVIDER,
        model="r3e1-first-model",
        binding_role=BindingRole.CHECK,
    )
    owner = upsert_owner_binding(
        owner, binding=first, profile=first_profile, pool=first_pool
    )
    second, second_profile, second_pool = materialize_discovered_binding(
        connection_id=_R3E1_CONNECTION,
        provider=_R3E1_PROVIDER,
        model="r3e1-second-model",
        binding_role=BindingRole.CHECK,
    )
    owner = upsert_owner_binding(
        owner, binding=second, profile=second_profile, pool=second_pool
    )
    twin, twin_profile, twin_pool = materialize_discovered_binding(
        connection_id=_R3E1_CONNECTION,
        provider=_R3E1_PROVIDER,
        model="r3e1-first-model",
        binding_role=BindingRole.BUILD,
    )
    owner = upsert_owner_binding(
        owner, binding=twin, profile=twin_profile, pool=twin_pool
    )
    save_owner_bindings(owner)
    return first.binding_id, second.binding_id, twin.binding_id


@pytest.mark.parametrize(
    ("candidate_kwargs", "expected_reason"),
    [
        (
            {
                "provider": _R3E1_PROVIDER,
                "model": "r3e1-first-model",
                "binding_id": "discovered-binding:reviewer:r3e1-conn:ghost",
            },
            "UNKNOWN_BINDING",
        ),
        (
            {
                "provider": _R3E1_PROVIDER,
                "model": "r3e1-first-model",
                "binding_id": "twin",
            },
            "WRONG_ROLE",
        ),
        (
            {
                "provider": "other-provider",
                "model": "r3e1-first-model",
                "binding_id": "first",
            },
            "PROVIDER_MODEL_MISMATCH",
        ),
        (
            {
                "provider": _R3E1_PROVIDER,
                "model": "r3e1-second-model",
                "binding_id": "first",
            },
            "PROVIDER_MODEL_MISMATCH",
        ),
    ],
)
def test_bound_reviewer_candidate_refusal_cases(
    isolated_xdg: None,
    tmp_path: Path,
    candidate_kwargs: dict[str, str],
    expected_reason: str,
) -> None:
    """Bound candidates refuse with zero launch and no sibling substitution."""
    first_id, _second_id, twin_id = _reviewer_pair()
    resolved_kwargs = {
        key: (
            {"twin": twin_id, "first": first_id}[value]
            if key == "binding_id" and value in ("twin", "first")
            else value
        )
        for key, value in candidate_kwargs.items()
    }
    repo = _git_repo(tmp_path / "repo")
    db = Database(tmp_path / "review.db")
    _seed_reviewable_run(db, repo, "run_refuse")
    call_log: list[str] = []
    env_log: list[dict[str, str]] = []
    engine = ReviewEngine(
        db=db,
        registry=AdapterRegistry([_R3E1ScriptedAdapter(call_log, env_log)]),
        readiness_service=None,
    )
    result = engine.review_run(
        "run_refuse", reviewer_override=WorkerCandidate(**resolved_kwargs)
    )
    assert result.verdict is ReviewVerdict.REVIEW_UNAVAILABLE
    assert result.provider == ""
    assert result.model == ""
    assert call_log == []
    assert env_log == []
    refusals = db.get_events_by_type("run_refuse", "reviewer_binding_unresolvable")
    assert len(refusals) == 1
    assert refusals[0].payload is not None
    assert refusals[0].payload["reason"] == expected_reason
    assert refusals[0].payload["binding_id"] == resolved_kwargs["binding_id"]
    assert db.get_dispatch_evidence_for_run("run_refuse") == []


def test_bound_reviewer_candidate_empty_registry_refuses(
    isolated_xdg: None, tmp_path: Path
) -> None:
    """A bound candidate with no owner registry refuses (NO_REGISTRY)."""
    repo = _git_repo(tmp_path / "repo")
    db = Database(tmp_path / "review.db")
    _seed_reviewable_run(db, repo, "run_noregistry")
    call_log: list[str] = []
    env_log: list[dict[str, str]] = []
    engine = ReviewEngine(
        db=db,
        registry=AdapterRegistry([_R3E1ScriptedAdapter(call_log, env_log)]),
        readiness_service=None,
    )
    result = engine.review_run(
        "run_noregistry",
        reviewer_override=WorkerCandidate(
            provider=_R3E1_PROVIDER,
            model="r3e1-first-model",
            binding_id="discovered-binding:reviewer:r3e1-conn:first-model",
        ),
    )
    assert result.verdict is ReviewVerdict.REVIEW_UNAVAILABLE
    assert call_log == []
    # H48/ADR-0106: the refusal names the routes it tried and why, so the
    # planner never has to read the database to learn why review was skipped.
    assert "Reviewer routes tried:" in result.details
    assert f"{_R3E1_PROVIDER}/r3e1-first-model (NO_REGISTRY)" in result.details
    refusals = db.get_events_by_type("run_noregistry", "reviewer_binding_unresolvable")
    assert len(refusals) == 1
    assert refusals[0].payload is not None
    assert refusals[0].payload["reason"] == "NO_REGISTRY"


def test_review_dispatch_evidence_names_exact_reviewer_binding(
    isolated_xdg: None, tmp_path: Path
) -> None:
    """A launched bound reviewer records its exact binding/profile/pool identity."""
    reviewer_id = _seed_configured_reviewer()
    owner = load_owner_bindings()
    binding = owner.registry.try_get(reviewer_id)
    assert binding is not None
    repo = _git_repo(tmp_path / "repo")
    db = Database(tmp_path / "review.db")
    _seed_reviewable_run(db, repo, "run_evidence")
    call_log: list[str] = []
    env_log: list[dict[str, str]] = []
    engine = ReviewEngine(
        db=db,
        registry=AdapterRegistry([_R3E1ScriptedAdapter(call_log, env_log)]),
        readiness_service=None,
    )
    result = engine.review_run(
        "run_evidence",
        reviewer_override=WorkerCandidate(
            provider=_R3E1_PROVIDER,
            model=_R3E1_REVIEWER_MODEL,
            binding_id=reviewer_id,
        ),
    )
    assert result.verdict is ReviewVerdict.PASS
    assert call_log == [f"review:{_R3E1_REVIEWER_MODEL}"]
    evidence = db.get_dispatch_evidence_for_run("run_evidence")
    assert len(evidence) == 1
    assert evidence[0].binding_id == reviewer_id
    assert evidence[0].profile_id == binding.profile_id
    assert evidence[0].quota_pool_id == binding.quota_pool_id
    assert len(env_log) == 1
    assert env_log[0].get("ORCH_EXECUTION_BINDING_ID") == reviewer_id
    assert env_log[0].get("ORCH_EXECUTION_PROFILE_ID") == binding.profile_id
    assert env_log[0].get("ORCH_EXECUTION_POOL_ID") == binding.quota_pool_id


# ---------------------------------------------------------------------------
# --- folded from tests/test_h4_review_mandatory.py (H4) ---
# ---------------------------------------------------------------------------

_CREATED = "2026-09-25T00:00:00+00:00"


_PROVIDER = "opencode"


_WORKER_MODEL = "h4-worker"


_REVIEWER_MODEL = "h4-reviewer"


_CONNECTION = "h4-conn"


def _seed_posture(config_home: Path) -> None:
    cfg_dir = config_home / "saberops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now(UTC).date().isoformat()
    doc = {
        "version": 2,
        "providers": {_PROVIDER: {"state": "ALLOWED"}},
        "quota_pools": {},
        "postures": {
            _PROVIDER: {
                "class": "A",
                "policy_urls": ["https://example.com/h4-test-posture"],
                "ttl_days": 90,
                "verified_on": today,
                "note": "synthetic verified test posture",
            }
        },
    }
    (cfg_dir / "control_plane.json").write_text(json.dumps(doc), encoding="utf-8")


@pytest.fixture()
def posture(isolated: Path) -> Path:
    _seed_posture(isolated / "config")
    return isolated


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo_with_candidate(path: Path, *, big_file: bool) -> tuple[Path, str, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "h4@example.com")
    _git(path, "config", "user.name", "H4")
    (path / "Makefile").write_text("gate:\n\t@echo ok\n", encoding="utf-8")
    (path / "app.py").write_text("def greet() -> str:\n    return 'hello'\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial")
    base = _git(path, "rev-parse", "HEAD")
    (path / "app.py").write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    if big_file:
        # A second file whose diff does not fit the (test-shrunk) budget.
        (path / "omitted.py").write_text(
            "VALUE = 'BAD: this file hides a blocking change'\n", encoding="utf-8"
        )
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "candidate")
    return path, base, _git(path, "rev-parse", "HEAD")


def _seed_run(
    db: Database,
    repo: Path,
    base: str,
    candidate: str,
    *,
    review_focus: str | None = None,
    worker_report: str = "",
    task: str = "h4 review prompt probe",
) -> str:
    from saberops.control_plane.policy import (
        freeze_control_plane_policy,
        load_control_plane_policy,
    )

    frozen = freeze_control_plane_policy(load_control_plane_policy())
    run_id = "h4-review"
    config_json: str | None = None
    if review_focus:
        config_json = json.dumps({"review_focus": review_focus, "task": "t"})
    db.create_run(
        Run(
            id=run_id,
            task=task,
            target_repo=str(repo),
            base_commit=base,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.RUNNING,
            created_at=_CREATED,
            config_json=config_json,
            control_plane_snapshot_json=frozen.as_json(),
            control_plane_snapshot_digest=frozen.digest,
        )
    )
    db.create_attempt(
        Attempt(
            id=f"{run_id}-a1",
            run_id=run_id,
            attempt_number=1,
            provider=_PROVIDER,
            model=_WORKER_MODEL,
            worktree_path=str(repo),
            branch_name="main",
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate,
            worker_stdout=worker_report,
            created_at=_CREATED,
        )
    )
    return run_id


def _reviewer_binding() -> tuple[str, OwnerBindings]:
    binding, profile, pool = materialize_discovered_binding(
        connection_id=_CONNECTION,
        provider=_PROVIDER,
        model=_REVIEWER_MODEL,
        binding_role=BindingRole.CHECK,
    )
    owner = upsert_owner_binding(OwnerBindings(), binding=binding, profile=profile, pool=pool)
    save_owner_bindings(owner)
    return binding.binding_id, owner


class _PromptInspectingAdapter(WorkerAdapter):
    """Reviewer stand-in that may read the snapshot and optionally write."""

    def __init__(self, *, write: bool = False) -> None:
        self.prompts: list[str] = []
        self.write = write

    @property
    def provider_name(self) -> str:
        return _PROVIDER

    def is_available(self) -> bool:
        return True

    def max_prompt_bytes(self) -> int | None:
        return None

    def run(self, request: WorkerRequest) -> WorkerResult:
        assert request.read_only is True
        self.prompts.append(request.task)
        if self.write:
            (request.worktree_path / "app.py").write_text("tampered\n", encoding="utf-8")
            return WorkerResult(
                provider=self.provider_name,
                model=request.model,
                status=AttemptStatus.SUCCESS,
                summary="Wrote to the snapshot",
                stdout="VERDICT: PASS\n",
                stderr="",
                changed_paths=["app.py"],
                has_changes=True,
            )
        omitted = request.worktree_path / "omitted.py"
        if omitted.is_file() and "BAD" in omitted.read_text(encoding="utf-8"):
            return WorkerResult(
                provider=self.provider_name,
                model=request.model,
                status=AttemptStatus.SUCCESS,
                summary="Found a blocking change outside the diff",
                stdout="VERDICT: BLOCK\nSUMMARY: omitted.py hides a blocking change\n",
                stderr="",
                changed_paths=[],
                has_changes=False,
            )
        return WorkerResult(
            provider=self.provider_name,
            model=request.model,
            status=AttemptStatus.SUCCESS,
            summary="Reviewed",
            stdout="VERDICT: PASS\n",
            stderr="",
            changed_paths=[],
            has_changes=False,
        )


def _engine(db: Database, adapter: WorkerAdapter) -> ReviewEngine:
    return ReviewEngine(db=db, registry=AdapterRegistry([adapter]), readiness_service=None)


# ---------------------------------------------------------------------------
# Mandatory review on the scheduler path
# ---------------------------------------------------------------------------


def _scheduler_job(repo: Path) -> Job:
    return Job(
        job_id="h4-job",
        idempotency_key=None,
        caller_id="owner",
        repo=str(repo),
        base_ref="HEAD",
        base_sha="0" * 40,
        goal="update the docs",
        acceptance=None,
        requirements=JobRequirements(),
        state=JobState.QUEUED,
        waiting_reason=WaitingReason.NEW,
        created_at=_CREATED,
        updated_at=_CREATED,
        request_digest="h4-digest",
    )


def test_scheduler_job_dispatch_requires_review(
    isolated: Path,
) -> None:
    """The H0 regression: a docs-only scheduler job was accepted unreviewed."""
    from saberops.project_settings import set_project_gate_command

    repo, _base, _candidate = _repo_with_candidate(isolated / "sched", big_file=False)
    set_project_gate_command(repo, "true")
    spec = job_dispatch_spec(_scheduler_job(repo))
    assert spec.request.review_enabled is True
    config = resolve_effective_run_config(spec.request)
    assert config.review_enabled is True
    assert config.review_disabled is False


def test_docs_only_scheduler_candidate_needs_a_review_to_be_accepted(
    isolated: Path,
) -> None:
    """Without a candidate-linked review the default-policy job cannot be accepted."""
    repo, base, candidate = _repo_with_candidate(isolated / "docs", big_file=False)
    db = Database(isolated / "docs.db")
    db.create_run(
        Run(
            id="h4-docs",
            task="update the docs",
            target_repo=str(repo),
            base_commit=base,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.COMPLETED,
            created_at=_CREATED,
            completed_at=_CREATED,
            # The scheduler's frozen config before H4: no review bit at all.
            config_json=json.dumps({"review_enabled": False}),
        )
    )
    db.create_attempt(
        Attempt(
            id="h4-docs-a1",
            run_id="h4-docs",
            attempt_number=1,
            provider=_PROVIDER,
            model=_WORKER_MODEL,
            worktree_path=str(repo),
            branch_name="main",
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate,
            created_at=_CREATED,
        )
    )
    assert AcceptEngine(db).check_accept_eligibility("h4-docs").eligible is False
    assert AcceptEngine(db)._resolve_review_required_from_persisted_run("h4-docs") is True


# ---------------------------------------------------------------------------
# Reviewer prompt: focus, worker report, bounded diff, snapshot access
# ---------------------------------------------------------------------------


def test_reviewer_prompt_carries_focus_report_and_complete_manifest(
    isolated: Path,
    posture: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base, candidate = _repo_with_candidate(isolated / "prompt", big_file=True)
    db = Database(isolated / "prompt.db")
    binding_id, _owner = _reviewer_binding()
    run_id = _seed_run(
        db,
        repo,
        base,
        candidate,
        review_focus="check the new helper for broad exception handlers",
        worker_report=(
            "SKIPPED: nothing\nNOT CHECKED: database migration\nRISK: large file"
        ),
    )
    monkeypatch.setattr("saberops.review.REVIEW_DIFF_BUDGET_BYTES", 220)
    adapter = _PromptInspectingAdapter()
    result = _engine(db, adapter).review_run(
        run_id,
        reviewer_override=WorkerCandidate(
            provider=_PROVIDER, model=_REVIEWER_MODEL, binding_id=binding_id
        ),
        review_limit=1,
    )
    assert result.verdict is ReviewVerdict.BLOCK
    prompt = adapter.prompts[-1]
    # Read-only snapshot access is explicit, and the old prohibition is gone.
    assert "read-only snapshot" in prompt
    assert "You MAY read any file" in prompt
    assert "NO filesystem access" not in prompt
    # Planner focus and the worker's own report both reach the reviewer.
    assert "check the new helper for broad exception handlers" in prompt
    assert "SKIPPED: nothing" in prompt
    assert "RISK: large file" in prompt
    # The manifest is complete even when the diff body is bounded.
    assert "Changed paths (complete manifest; 2 file(s))" in prompt
    assert "- app.py" in prompt
    assert "- omitted.py (diff omitted below; read it from the snapshot)" in prompt
    assert "partial:" in prompt
    assert REVIEW_DIFF_BUDGET_BYTES > 220  # the production budget was not changed
    truncated = db.get_events_by_type(run_id, "review_diff_truncated")
    assert truncated
    payload = truncated[0].payload
    assert payload is not None and payload["omitted_paths"] == ["omitted.py"]


def test_reviewer_write_attempt_is_still_detected(
    isolated: Path,
    posture: Path,
) -> None:
    repo, base, candidate = _repo_with_candidate(isolated / "write", big_file=False)
    db = Database(isolated / "write.db")
    binding_id, _owner = _reviewer_binding()
    run_id = _seed_run(db, repo, base, candidate)
    adapter = _PromptInspectingAdapter(write=True)
    result = _engine(db, adapter).review_run(
        run_id,
        reviewer_override=WorkerCandidate(
            provider=_PROVIDER, model=_REVIEWER_MODEL, binding_id=binding_id
        ),
        review_limit=1,
    )
    assert result.verdict is ReviewVerdict.BLOCK
    assert "read-only policy" in result.summary
    assert db.get_events_by_type(run_id, "review_snapshot_mutated")


def test_bounded_diff_omits_whole_files_never_half_a_hunk() -> None:
    """The budget applies at file boundaries, not inside a hunk."""
    from saberops.review import _bounded_review_diff

    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
        "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-x\n+z\n"
    )
    text, omitted = _bounded_review_diff(diff)
    assert omitted == ()
    assert text.count("diff --git") == 2


def test_review_decision_records_are_legacy_readable() -> None:
    from saberops.review_adaptive import ReviewDecision

    legacy = json.dumps(
        {
            "schema_version": "review-adaptive/1",
            "decision_id": "old",
            "review_policy_mode": "ALWAYS_REQUIRED",
            "owner_explicit_review": False,
            "is_autonomous": True,
            "is_high_t3": False,
            "independent_review_required": True,
            "review_requirement_source": "AUTONOMOUS_SAFETY",
            "review_skip_reason": "",
            "classification": {"change_class": "ORDINARY_PRODUCTION"},
        }
    )
    decision = ReviewDecision.from_json(legacy)
    assert decision.independent_review_required is True
    assert decision.review_requirement_source.value == "MANDATORY"


def test_job_review_focus_reaches_the_frozen_run(
    isolated: Path,
) -> None:
    from saberops.project_settings import set_project_gate_command

    repo, _base, _candidate = _repo_with_candidate(isolated / "focus-job", big_file=False)
    set_project_gate_command(repo, "true")
    job = replace(
        _scheduler_job(repo),
        requirements=JobRequirements(review_focus="  check the retry loop  "),
    )
    spec = job_dispatch_spec(job)
    assert spec.request.review_focus == "check the retry loop"
    config = resolve_effective_run_config(spec.request)
    assert config.review_focus == "check the retry loop"
    assert config.review_enabled is True


def test_plan_lane_review_focus_is_parsed_and_carried() -> None:
    from saberops.plan_file import parse_plan_file

    document = """# SaberOps plan: focus-probe

```plan
{"format": "saberops-plan/1", "plan_id": "focus-probe"}
```

## Wave 0

### P1. Focus probe

- **Why:** probe.
- **Do:** change one file.
- **Out of scope:** none.
- **Done when:**
  - the change is reviewed
- **Needs:** none

```plan
{"id": "P1", "wave": "Wave 0", "depends_on": [], "owns": [], "run": "job",
 "review_focus": "check the migration guard"}
```
"""
    parsed = parse_plan_file(document)
    assert parsed.lanes[0].review_focus == "check the migration guard"
    task = parsed.to_tasks()[0]
    assert task.review_focus == "check the migration guard"
    from saberops.plan_runner import _lane_requirements as lane_requirements

    assert lane_requirements(task).review_focus == "check the migration guard"


def test_unavailable_clause_evidence_blocks_the_review(
    isolated: Path,
    posture: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clause review without engine evidence must block, never pass."""
    repo, base, candidate = _repo_with_candidate(isolated / "evidence", big_file=False)
    db = Database(isolated / "evidence.db")
    binding_id, _owner = _reviewer_binding()
    run_id = _seed_run(
        db,
        repo,
        base,
        candidate,
        task="Add a flag.\n\nAcceptance:\nthe flag defaults to off.",
    )

    def _broken_evidence(**_: object) -> str:
        raise RuntimeError("git grep failed")

    monkeypatch.setattr("saberops.review.build_review_evidence", _broken_evidence)
    adapter = _PromptInspectingAdapter()
    with pytest.raises(ValueError, match="review evidence unavailable"):
        _engine(db, adapter).review_run(
            run_id,
            reviewer_override=WorkerCandidate(
                provider=_PROVIDER, model=_REVIEWER_MODEL, binding_id=binding_id
            ),
            review_limit=1,
        )
    assert adapter.prompts == []


def test_worker_instructions_end_with_the_lines_the_reviewer_reads(
    isolated: Path,
    posture: Path,
) -> None:
    """H12: the worker report's last lines are the reviewer's risk evidence."""
    from saberops.validation_policy import WORKER_INSTRUCTIONS

    repo, base, candidate = _repo_with_candidate(isolated / "report", big_file=False)
    db = Database(isolated / "report.db")
    binding_id, _owner = _reviewer_binding()
    run_id = _seed_run(
        db,
        repo,
        base,
        candidate,
        worker_report=(
            "Implemented the change.\n"
            "SKIPPED: nothing\n"
            "NOT CHECKED: the database migration\n"
            "RISKS: broad exception handler at app.py:12"
        ),
    )
    adapter = _PromptInspectingAdapter()
    _engine(db, adapter).review_run(
        run_id,
        reviewer_override=WorkerCandidate(
            provider=_PROVIDER, model=_REVIEWER_MODEL, binding_id=binding_id
        ),
        review_limit=1,
    )
    prompt = adapter.prompts[-1]
    for line in (
        "SKIPPED: nothing",
        "NOT CHECKED: the database migration",
        "RISKS: broad exception handler at app.py:12",
    ):
        assert line in prompt, line
    flat = " ".join(WORKER_INSTRUCTIONS.split())
    assert "what you skipped" in flat
    assert "what you did not check" in flat
    assert "the risks" in flat
