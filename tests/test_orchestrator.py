"""H3/H3.1 — gate failure decoupled from cross-tier spend authority.

Executable characterization of the H3 hypothesis and its H3.1 correction:

    A launchable but misconfigured gate and a genuine candidate validation
    failure produce no reliable structured distinction before the escalation
    decision.  Therefore a deterministic gate failure may reject/repair a
    candidate, but gate failure alone must NOT authorize cross-tier model
    spend.

Five real Orchestrator runs are driven through the canonical dispatch loop
using the C03 characterization harness (a real git repo, a real gate
subprocess, scripted workers, and the real durable event log):

* A — gate executable does not exist (unlaunchable gate);
* B — gate command launches successfully but the configured target does not
      exist (``make definitely_missing_target`` with a Makefile that defines
      only ``gate``);
* C — correctly configured gate whose assertion genuinely fails on the
      candidate (control);
* D — explicit worker ``CAPABILITY_FAILURE`` (escalation control);
* E — same-tier repair: a second T1 candidate completes from the failed
      candidate lineage.

VERDICT (recorded by this characterization): **H3 WAS CONFIRMED and H3.1
CLOSES IT.**  No structured field on ``ProcessResult`` / ``GateDisposition``
/ ``GateReceipt`` distinguishes "the gate command itself is misconfigured"
from "the candidate genuinely failed validation"; the only structured
discriminator is ``launch_failed`` (a spawn-level failure), which a missing
``make`` target does not set.  Cases B and C therefore keep
``GateOutcome.VALIDATION_FAILURE`` gate truth (FAILED attempt, candidate
commit, ``gate_failed``, repair lineage) but record
``escalation_evidence: False`` and never emit ``tier_escalated``.  Case D
proves explicit ``CAPABILITY_FAILURE`` still escalates T1 -> T2.  Case E
proves suppressing cross-tier escalation does not destroy same-tier repair
lineage.

No free-form stderr is parsed anywhere and no exit-code heuristics exist:
every assertion reads typed structured fields (``gate_outcome``,
``launch_failed``, ``exit_code``, ``escalation_evidence``, typed
``DispatchOutcome``) plus the presence/absence of the ``tier_escalated``
event and the exact provider/model dispatch log.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pytest import MonkeyPatch

from saberops.cli import build_parser
from saberops.config import resolve_run_config
from saberops.context_projection import (
    EVIDENCE_BLOCK_MAX_CHARS,
    build_retry_projection,
    render_projection,
)
from saberops.control_plane import (
    BindingRole,
    OwnerBindings,
    load_owner_bindings,
    materialize_discovered_binding,
    save_owner_bindings,
    upsert_owner_binding,
)
from saberops.db import Database
from saberops.git import GitManager
from saberops.model_access import (
    ReadinessService,
    ReadinessStore,
    build_access_registry,
    default_account_connections,
)
from saberops.models import (
    AttemptStatus,
    DispatchOutcome,
    DispatchRole,
    DispatchStage,
    GateOutcome,
    RunStatus,
    Tier,
    WorkerCandidate,
    WorkerRequest,
    WorkerResult,
)
from saberops.orchestrator import Orchestrator
from saberops.process import run_process
from saberops.service import OrchestratorService
from saberops.workers.base import WorkerAdapter
from saberops.workers.registry import AdapterRegistry


def _isolate_xdg_config(
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[None, None, None]:
    """Covers: authorized setup-only fixture migration
    for synthetic h3 candidates.
    """
    mpatch = pytest.MonkeyPatch()
    temp_dir = tmp_path_factory.mktemp("hermetic_xdg_config_h3")
    cfg_dir = temp_dir / "saberops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    today_iso = datetime.now(UTC).date().isoformat()
    cp_doc = {
        "version": 2,
        "providers": {
            "h3": {"state": "ALLOWED"},
            "opencode": {"state": "ALLOWED"},
            "codex": {"state": "ALLOWED"},
            "antigravity": {"state": "ALLOWED"},
        },
        "quota_pools": {
            "opencode-go": {"mode": "UNENFORCED", "overage_possible": False},
            "opencode-zen": {"mode": "UNENFORCED", "overage_possible": False},
            "chatgpt-plus": {"mode": "UNENFORCED", "overage_possible": False},
        },
        "postures": {
            "h3": {
                "class": "A",
                "policy_urls": ["https://example.com/h3-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for h3 candidate characterization",
            },
            "opencode": {
                "class": "A",
                "policy_urls": ["https://example.com/opencode-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for reviewer ladder",
            },
            "opencode/opencode-go/*": {
                "class": "A",
                "policy_urls": ["https://example.com/opencode-go-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for reviewer ladder",
            },
            "opencode/opencode/*": {
                "class": "C",
                "policy_urls": ["https://example.com/opencode-zen-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for reviewer ladder",
            },
            "codex": {
                "class": "A",
                "policy_urls": ["https://example.com/codex-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for reviewer ladder",
            },
            "antigravity": {
                "class": "A",
                "policy_urls": ["https://example.com/antigravity-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for reviewer ladder",
            },
        },
    }
    (cfg_dir / "control_plane.json").write_text(json.dumps(cp_doc), encoding="utf-8")
    mpatch.setenv("XDG_CONFIG_HOME", str(temp_dir))
    yield
    mpatch.undo()


@pytest.fixture(autouse=True, scope="module")
def _isolate_user_routing_config(
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[None, None, None]:
    yield from _isolate_xdg_config(tmp_path_factory)


def _init_repo(path: Path, *, with_makefile: bool = False) -> str:
    path.mkdir(parents=True, exist_ok=True)
    run_process(["git", "init", "-b", "main"], cwd=path)
    run_process(["git", "config", "user.name", "H3 Tester"], cwd=path)
    run_process(["git", "config", "user.email", "h3@example.test"], cwd=path)
    (path / ".gitignore").write_text("__pycache__/\n*.pyc\n.pytest_cache/\n")
    (path / "app.py").write_text("def hello(): return 'hello'\n")
    if with_makefile:
        # A realistic owner gate: only the documented ``gate`` target exists.
        (path / "Makefile").write_text("gate:\n\t@echo ok\n")
    run_process(["git", "add", "."], cwd=path)
    run_process(["git", "commit", "-m", "init: initial code"], cwd=path)
    return GitManager.get_head_commit(path)


class ScriptedWorker(WorkerAdapter):
    """C03-style scripted worker recording the exact model dispatch order."""

    def __init__(
        self,
        provider_name: str,
        script: dict[str, Any],
        call_log: list[str],
    ) -> None:
        self._provider_name = provider_name
        self._script = script
        self._call_log = call_log

    @property
    def provider_name(self) -> str:
        return self._provider_name

    def is_available(self) -> bool:
        return True

    def run(self, request: WorkerRequest) -> WorkerResult:
        if request.read_only:
            self._call_log.append(f"review:{request.model}")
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
        action = self._script.get(request.model)
        if callable(action):
            result = action(request)
            assert isinstance(result, WorkerResult)
            return result
        return WorkerResult(
            provider=self.provider_name,
            model=request.model,
            status=AttemptStatus.SUCCESS,
            summary="Default no-op",
            stdout="",
            stderr="",
            changed_paths=[],
            has_changes=False,
        )


class _ProviderAliasWorker(WorkerAdapter):
    def __init__(self, alias: str, backing: WorkerAdapter) -> None:
        self._alias = alias
        self._backing = backing

    @property
    def provider_name(self) -> str:
        return self._alias

    def is_available(self) -> bool:
        return self._backing.is_available()

    def run(self, request: WorkerRequest) -> WorkerResult:
        return self._backing.run(request)


def _registry_with_reviewer_ladder(*workers: WorkerAdapter) -> AdapterRegistry:
    reg = AdapterRegistry(list(workers))
    fallback_worker: WorkerAdapter | None = next(
        (w for w in workers if w.is_available()), None
    )
    if fallback_worker is None:
        return reg
    for alias in ("opencode", "codex", "antigravity"):
        if reg.get(alias) is None:
            reg.register(_ProviderAliasWorker(alias, fallback_worker))
    return reg


def _success_with_file(provider: str, model: str, rel_path: str, content: str) -> Any:
    def _action(request: WorkerRequest) -> WorkerResult:
        target = request.worktree_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        return WorkerResult(
            provider=provider,
            model=model,
            status=AttemptStatus.SUCCESS,
            summary=f"Wrote {rel_path}",
            stdout="",
            stderr="",
            changed_paths=[rel_path],
            has_changes=True,
        )

    return _action


def _role_keyed_chain(
    worker: list[WorkerCandidate], strong: list[WorkerCandidate]
) -> Any:
    """Return a resolve_candidate_chain replacement keyed on the build setting."""

    def _resolve(
        *,
        role: Any | None = None,
        strong_start: bool = False,
        **_: Any,
    ) -> list[WorkerCandidate]:
        return list(strong) if strong_start else list(worker)

    return _resolve


def _events_by_type(events: list[Any], event_type: str) -> list[Any]:
    return [e for e in events if e.event_type == event_type]


# ---------------------------------------------------------------------------
# CHARACTERIZATION A — UNLAUNCHABLE GATE
# ---------------------------------------------------------------------------


def test_h3_a_unlaunchable_gate_is_not_capability_evidence(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """A T1 worker produces changes; the gate executable does not exist.

    Expected safety property: unlaunchable gate != capability evidence and
    no stronger-tier escalation.
    """
    repo = tmp_path / "repo"
    _init_repo(repo)
    log: list[str] = []

    script = {"m1": _success_with_file("h3", "m1", "A.txt", "A\n")}
    worker = ScriptedWorker("h3", script, log)
    t1 = [WorkerCandidate("h3", "m1")]
    t2 = [WorkerCandidate("h3", "t2a")]
    monkeypatch.setattr(
        "saberops.orchestrator.resolve_candidate_chain",
        _role_keyed_chain(t1, t2),
    )
    db = Database(tmp_path / "orch.db")
    orch = Orchestrator(
        db=db,
        registry=_registry_with_reviewer_ladder(worker),
        worktree_base=tmp_path / "wt",
    )
    config = resolve_run_config(
        task="hello",
        target_repo=repo,
        gate_command="/nonexistent/path/h3_gate_binary",
        publish_candidate=False,
    )
    result = orch.run(config=config, is_peak=False)

    assert result.status == RunStatus.FAILED
    impl_log = [e for e in log if not e.startswith("review:")]
    assert impl_log == ["m1"], impl_log

    events = db.get_events(result.run_id)
    att1 = result.attempts[0]
    att1_events = [e for e in events if e.attempt_id == att1.id]
    gate_completed = next(
        e for e in att1_events if e.event_type == "gate_completed"
    )
    assert gate_completed.payload is not None
    assert gate_completed.payload["gate_outcome"] == GateOutcome.INFRASTRUCTURE_FAILURE.value
    assert gate_completed.payload["launch_failed"] is True
    assert att1.commit_sha is not None

    classified = _events_by_type(att1_events, "dispatch_outcome_classified")
    assert classified, "dispatch_outcome_classified must be durable"
    assert classified[-1].payload is not None
    assert classified[-1].payload["escalation_evidence"] is False
    assert _events_by_type(events, "tier_escalated") == []
    assert "t2a" not in log


# ---------------------------------------------------------------------------
# CHARACTERIZATION B — LAUNCHABLE BUT MISCONFIGURED GATE
# ---------------------------------------------------------------------------


def test_h3_b_misconfigured_gate_target_does_not_escalate(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """A T1 worker produces changes; the gate command launches but its target
    does not exist (``make definitely_missing_target``).

    H3.1 corrected policy: process evidence cannot distinguish this owner
    gate-configuration error from a genuine candidate validation failure, so
    gate truth stays ``VALIDATION_FAILURE`` but the run records
    ``escalation_evidence: False`` and never spends a stronger tier.
    """
    repo = tmp_path / "repo"
    _init_repo(repo, with_makefile=True)
    log: list[str] = []

    script = {
        "m1": _success_with_file("h3", "m1", "A.txt", "A\n"),
        "t2a": _success_with_file("h3", "t2a", "B.txt", "B\n"),
    }
    worker = ScriptedWorker("h3", script, log)
    t1 = [WorkerCandidate("h3", "m1")]
    t2 = [WorkerCandidate("h3", "t2a")]
    monkeypatch.setattr(
        "saberops.orchestrator.resolve_candidate_chain",
        _role_keyed_chain(t1, t2),
    )
    db = Database(tmp_path / "orch.db")
    orch = Orchestrator(
        db=db,
        registry=_registry_with_reviewer_ladder(worker),
        worktree_base=tmp_path / "wt",
    )
    config = resolve_run_config(
        task="hello",
        target_repo=repo,
        gate_command="make definitely_missing_target",
        publish_candidate=False,
    )
    result = orch.run(config=config, is_peak=False)

    assert result.status == RunStatus.FAILED
    impl_log = [e for e in log if not e.startswith("review:")]
    assert impl_log == ["m1"], impl_log
    events = db.get_events(result.run_id)
    att1 = result.attempts[0]
    att1_events = [e for e in events if e.attempt_id == att1.id]
    gate_completed = next(
        e for e in att1_events if e.event_type == "gate_completed"
    )
    gate_failed = next(
        e for e in att1_events if e.event_type == "gate_failed"
    )
    assert gate_completed.payload is not None
    assert gate_failed.payload is not None
    classified = _events_by_type(att1_events, "dispatch_outcome_classified")
    assert classified and classified[0].payload is not None

    # Gate truth is preserved: a missing ``make`` target launches ``make``
    # successfully (launch_failed is False) and exits nonzero, so the gate
    # is classified as VALIDATION_FAILURE on real candidate changes.
    assert gate_completed.payload["gate_outcome"] == GateOutcome.VALIDATION_FAILURE.value
    assert gate_completed.payload["launch_failed"] is False
    assert gate_completed.payload["exit_code"] != 0
    assert gate_failed.payload["gate_outcome"] == GateOutcome.VALIDATION_FAILURE.value
    assert gate_failed.payload["outcome"] == DispatchOutcome.GATE_FAILURE.value
    # H3.1: gate failure alone carries no cross-tier spend authority.
    assert classified[0].payload["outcome"] == DispatchOutcome.GATE_FAILURE.value
    assert classified[0].payload["escalation_evidence"] is False

    assert _events_by_type(events, "tier_escalated") == []
    # No stronger-tier worker launched even though a T2 candidate exists.
    assert "t2a" not in impl_log, impl_log


# ---------------------------------------------------------------------------
# CHARACTERIZATION C — REAL VALIDATION FAILURE CONTROL
# ---------------------------------------------------------------------------


def test_h3_c_real_validation_failure_keeps_truth_without_escalation(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Correctly configured gate launches normally; the candidate genuinely
    fails the assertion.

    H3.1 corrected policy: gate verification truth is fully preserved
    (FAILED attempt, candidate commit, ``gate_failed`` with
    ``VALIDATION_FAILURE``, repair lineage) but the failure alone must not
    launch a stronger tier.  This conservative loss of automatic
    gate-driven cross-tier escalation is intentional until structured
    gate-cause evidence exists.
    """
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    log: list[str] = []

    script = {
        "m1": _success_with_file("h3", "m1", "A.txt", "A\n"),
        "t2a": _success_with_file("h3", "t2a", "ok.txt", "ok\n"),
    }
    worker = ScriptedWorker("h3", script, log)
    t1 = [WorkerCandidate("h3", "m1")]
    t2 = [WorkerCandidate("h3", "t2a")]
    monkeypatch.setattr(
        "saberops.orchestrator.resolve_candidate_chain",
        _role_keyed_chain(t1, t2),
    )
    db = Database(tmp_path / "orch.db")
    orch = Orchestrator(
        db=db,
        registry=_registry_with_reviewer_ladder(worker),
        worktree_base=tmp_path / "wt",
    )
    # Correctly configured gate: exits 0 only when ok.txt exists.
    gate = (
        f'{sys.executable} -c "import pathlib,sys; '
        'sys.exit(0 if pathlib.Path(\\"ok.txt\\").exists() else 1)"'
    )
    config = resolve_run_config(
        task="hello",
        target_repo=repo,
        gate_command=gate,
        publish_candidate=False,
    )
    result = orch.run(config=config, is_peak=False)

    assert result.status == RunStatus.FAILED
    impl_log = [e for e in log if not e.startswith("review:")]
    assert impl_log == ["m1"], impl_log
    events = db.get_events(result.run_id)
    att1 = result.attempts[0]
    assert att1.status == AttemptStatus.FAILED
    # The failed candidate commit is preserved, not erased.
    assert att1.commit_sha is not None
    att1_events = [e for e in events if e.attempt_id == att1.id]
    gate_completed = next(
        e for e in att1_events if e.event_type == "gate_completed"
    )
    gate_failed = next(e for e in att1_events if e.event_type == "gate_failed")
    assert gate_completed.payload is not None
    assert gate_failed.payload is not None
    assert gate_completed.payload["gate_outcome"] == GateOutcome.VALIDATION_FAILURE.value
    assert gate_failed.payload["gate_outcome"] == GateOutcome.VALIDATION_FAILURE.value
    assert gate_failed.payload["outcome"] == DispatchOutcome.GATE_FAILURE.value
    assert gate_failed.payload["candidate_sha"] == att1.commit_sha
    # Repair lineage: the failed candidate remains the strongest safe
    # implementation state for a corrective descendant.
    lineage = [
        e
        for e in att1_events
        if e.event_type == "candidate_lineage_advanced"
    ]
    assert lineage, "candidate_lineage_advanced must be durable"
    assert lineage[0].payload is not None
    assert lineage[0].payload["from_sha"] == base_sha
    assert lineage[0].payload["to_sha"] == att1.commit_sha
    assert lineage[0].payload["reason"] == "gate_failed_committed_candidate"
    # H3.1: the durable outcome stays GATE_FAILURE but carries no
    # cross-tier spend authority.
    classified = _events_by_type(att1_events, "dispatch_outcome_classified")
    assert classified and classified[-1].payload is not None
    assert classified[-1].payload["outcome"] == DispatchOutcome.GATE_FAILURE.value
    assert classified[-1].payload["escalation_evidence"] is False
    assert _events_by_type(events, "tier_escalated") == []
    assert "t2a" not in impl_log, impl_log


# ---------------------------------------------------------------------------
# H3.1-D — EXPLICIT CAPABILITY EVIDENCE STILL ESCALATES
# ---------------------------------------------------------------------------


def _capability_failure(provider: str, model: str) -> Any:
    """Return a worker action reporting an explicit typed capability failure.

    Classification reads only the typed ``outcome`` field -- no stderr is
    parsed and no exit code is classified.
    """

    def _action(request: WorkerRequest) -> WorkerResult:
        return WorkerResult(
            provider=provider,
            model=model,
            status=AttemptStatus.FAILED,
            summary="Model reports the task exceeds its capability",
            stdout="",
            stderr="",
            has_changes=False,
            error="explicit capability failure",
            outcome=DispatchOutcome.CAPABILITY_FAILURE,
        )

    return _action


def test_h3_1_d_explicit_capability_failure_escalates(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """A worker result carrying typed ``CAPABILITY_FAILURE`` under an
    automatic T1 -> T2 setup must still escalate and launch the
    stronger-tier worker.  H3.1 removes gate failure from escalation
    authority; it does NOT disable automatic escalation globally.
    """
    repo = tmp_path / "repo"
    _init_repo(repo)
    log: list[str] = []

    script = {
        "m1": _capability_failure("h3", "m1"),
        "t2a": _success_with_file("h3", "t2a", "ok.txt", "ok\n"),
    }
    worker = ScriptedWorker("h3", script, log)
    t1 = [WorkerCandidate("h3", "m1")]
    t2 = [WorkerCandidate("h3", "t2a")]
    monkeypatch.setattr(
        "saberops.orchestrator.resolve_candidate_chain",
        _role_keyed_chain(t1, t2),
    )
    db = Database(tmp_path / "orch.db")
    orch = Orchestrator(
        db=db,
        registry=_registry_with_reviewer_ladder(worker),
        worktree_base=tmp_path / "wt",
    )
    gate = (
        f'{sys.executable} -c "import pathlib,sys; '
        'sys.exit(0 if pathlib.Path(\\"ok.txt\\").exists() else 1)"'
    )
    config = resolve_run_config(
        task="hello",
        target_repo=repo,
        gate_command=gate,
        publish_candidate=False,
    )
    result = orch.run(config=config, is_peak=False)

    assert result.status == RunStatus.COMPLETED
    impl_log = [e for e in log if not e.startswith("review:")]
    events = db.get_events(result.run_id)
    att1 = result.attempts[0]
    att1_events = [e for e in events if e.attempt_id == att1.id]
    classified = _events_by_type(att1_events, "dispatch_outcome_classified")
    assert classified and classified[-1].payload is not None
    assert classified[-1].payload["outcome"] == DispatchOutcome.CAPABILITY_FAILURE.value
    assert classified[-1].payload["escalation_evidence"] is True

    tier_escalated = _events_by_type(events, "tier_escalated")
    assert tier_escalated, "explicit capability evidence must escalate"
    assert tier_escalated[0].payload is not None
    assert tier_escalated[0].payload["from_role"] == "BUILD"
    assert tier_escalated[0].payload["to_role"] == "BUILD"
    assert tier_escalated[0].payload["strong_start"] is True
    assert tier_escalated[0].payload["to"] == Tier.T3.value
    # A stronger-tier worker actually launched and completed the run.
    assert "t2a" in impl_log, impl_log


# ---------------------------------------------------------------------------
# H3.1-E — SAME-TIER REPAIR FROM THE FAILED CANDIDATE LINEAGE
# ---------------------------------------------------------------------------


def test_h3_1_e_same_tier_repair_inherits_failed_candidate(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Two T1 candidates: m1 produces real changes that genuinely fail the
    gate; m2 repairs from the failed candidate lineage and completes.

    Proves cross-tier suppression does not destroy repair lineage: m2
    launches before any stronger tier, inherits the failed candidate state,
    and no T2 launch occurs.
    """
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    log: list[str] = []

    def _repair_from_lineage(request: WorkerRequest) -> WorkerResult:
        # The repair worktree must start from the failed candidate, not the
        # original base: m1's A.txt is already present via lineage.
        assert (request.worktree_path / "A.txt").is_file(), (
            "m2 must inherit the failed candidate state",
        )
        target = request.worktree_path / "ok.txt"
        target.write_text("ok\n")
        return WorkerResult(
            provider="h3",
            model="m2",
            status=AttemptStatus.SUCCESS,
            summary="Repaired from failed candidate lineage",
            stdout="",
            stderr="",
            changed_paths=["ok.txt"],
            has_changes=True,
        )

    script = {
        "m1": _success_with_file("h3", "m1", "A.txt", "A\n"),
        "m2": _repair_from_lineage,
    }
    worker = ScriptedWorker("h3", script, log)
    t1 = [WorkerCandidate("h3", "m1"), WorkerCandidate("h3", "m2")]
    t2 = [WorkerCandidate("h3", "t2a")]
    monkeypatch.setattr(
        "saberops.orchestrator.resolve_candidate_chain",
        _role_keyed_chain(t1, t2),
    )
    db = Database(tmp_path / "orch.db")
    orch = Orchestrator(
        db=db,
        registry=_registry_with_reviewer_ladder(worker),
        worktree_base=tmp_path / "wt",
    )
    gate = (
        f'{sys.executable} -c "import pathlib,sys; '
        'sys.exit(0 if pathlib.Path(\\"ok.txt\\").exists() else 1)"'
    )
    config = resolve_run_config(
        task="hello",
        target_repo=repo,
        gate_command=gate,
        publish_candidate=False,
    )
    result = orch.run(config=config, is_peak=False)

    assert result.status == RunStatus.COMPLETED
    impl_log = [e for e in log if not e.startswith("review:")]
    # m2 launches before any stronger tier; T2 never launches.
    assert impl_log == ["m1", "m2"], impl_log
    events = db.get_events(result.run_id)
    assert _events_by_type(events, "tier_escalated") == []

    att1 = result.attempts[0]
    att2 = result.attempts[1]
    assert att1.status == AttemptStatus.FAILED
    assert att1.commit_sha is not None
    assert att2.status == AttemptStatus.SUCCESS

    # m1's failure advanced the lineage away from the original base.
    att1_events = [e for e in events if e.attempt_id == att1.id]
    lineage = [
        e for e in att1_events if e.event_type == "candidate_lineage_advanced"
    ]
    assert lineage, "candidate_lineage_advanced must be durable"
    assert lineage[0].payload is not None
    assert lineage[0].payload["from_sha"] == base_sha
    assert lineage[0].payload["to_sha"] == att1.commit_sha

    # m2 started exactly from the failed candidate commit.
    att2_events = [e for e in events if e.attempt_id == att2.id]
    started = next(
        e for e in att2_events if e.event_type == "attempt_started"
    )
    assert started.payload is not None
    assert started.payload["inherited_base_sha"] == att1.commit_sha

    # m1's gate failure carried no escalation authority.
    classified = _events_by_type(att1_events, "dispatch_outcome_classified")
    assert classified and classified[-1].payload is not None
    assert classified[-1].payload["outcome"] == DispatchOutcome.GATE_FAILURE.value
    assert classified[-1].payload["escalation_evidence"] is False
    # The repair after the failed check ran on the build route: every
    # implementation dispatch is BUILD and the repair dispatch is recorded as
    # such (ADR-0005 §3).  The mandatory independent review adds one CHECK
    # dispatch for the same candidate.
    dispatches = db.get_dispatch_evidence_for_run(result.run_id)
    assert dispatches
    implementation = [
        d for d in dispatches if d.stage is not DispatchStage.REVIEW
    ]
    assert implementation
    assert all(d.role is DispatchRole.BUILD for d in implementation)
    assert any(d.stage is DispatchStage.REVIEW for d in dispatches)
    repair = [
        d for d in dispatches
        if d.stage in (DispatchStage.REPAIR, DispatchStage.RETRY)
    ]
    assert repair and all(d.role is DispatchRole.BUILD for d in repair)


# ---------------------------------------------------------------------------
# N17 — THE ENGINE'S IDLE-TREE CUT IS DURABLE ON THE ATTEMPT
# ---------------------------------------------------------------------------


def _idle_tree_cut(provider: str, model: str) -> Any:
    note = (
        "worker process tree stayed active without producing output for 600s; "
        "stopped early so the repair/retry path can run"
    )

    def _action(request: WorkerRequest) -> WorkerResult:
        return WorkerResult(
            provider=provider,
            model=model,
            status=AttemptStatus.FAILED,
            summary=note,
            stdout="",
            stderr="[Errno 104] Connection reset by peer",
            has_changes=False,
            error=note,
            outcome=DispatchOutcome.PROVIDER_OR_RUNTIME_FAILURE,
            termination_reason="idle_tree_cutoff",
            termination_note=note,
        )

    return _action


def test_idle_tree_cut_reason_and_note_are_durable_on_the_attempt(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """N17: an engine cut must not read like a network failure in evidence."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    log: list[str] = []
    worker = ScriptedWorker(
        "h3", {"m1": _idle_tree_cut("h3", "m1")}, log
    )
    monkeypatch.setattr(
        "saberops.orchestrator.resolve_candidate_chain",
        _role_keyed_chain(
            [WorkerCandidate("h3", "m1")],
            [WorkerCandidate("h3", "t2a")],
        ),
    )
    db = Database(tmp_path / "orch.db")
    orch = Orchestrator(
        db=db,
        registry=_registry_with_reviewer_ladder(worker),
        worktree_base=tmp_path / "wt",
    )
    config = resolve_run_config(
        task="hello",
        target_repo=repo,
        gate_command=f'{sys.executable} -c "raise SystemExit(0)"',
        publish_candidate=False,
        max_attempts=1,
    )
    result = orch.run(config=config, is_peak=False)

    assert result.status == RunStatus.FAILED
    durable = db.get_attempts_for_run(result.run_id)
    assert durable
    assert durable[0].interruption_reason == "idle_tree_cutoff"
    assert "stayed active without producing output" in (durable[0].worker_error or "")
    events = db.get_events(result.run_id)
    failed = _events_by_type(events, "worker_failed")
    assert failed and failed[0].payload is not None
    assert failed[0].payload["termination_reason"] == "idle_tree_cutoff"
    assert "stayed active without producing output" in (
        failed[0].payload["termination_note"] or ""
    )
    completed = _events_by_type(events, "worker_completed")
    assert completed and completed[0].payload is not None
    assert completed[0].payload["status"] == "FAILED"
    assert completed[0].payload["termination_reason"] == "idle_tree_cutoff"


# ---------------------------------------------------------------------------
# --- folded from tests/test_orchestrator_model_removed.py (H3) ---
# ---------------------------------------------------------------------------

_PROVIDER = "opencode"


_CONNECTION = "opencode-account"


_MODEL = "opencode/muse-spark-1.2-contributor-free"


class _CountingWorker(WorkerAdapter):
    """Deterministic stand-in for the vendor CLI; counts every invocation."""

    def __init__(self) -> None:
        self.calls = 0
        self.requests: list[WorkerRequest] = []

    @property
    def provider_name(self) -> str:
        return _PROVIDER

    def is_available(self) -> bool:
        return True

    def run(self, request: WorkerRequest) -> WorkerResult:
        self.calls += 1
        self.requests.append(request)
        if request.read_only:
            return WorkerResult(
                provider=self.provider_name,
                model=request.model,
                status=AttemptStatus.SUCCESS,
                summary="Scripted reviewer approved",
                stdout="VERDICT: PASS\n",
                stderr="",
            )
        (request.worktree_path / "calc.py").write_text("def add(a, b): return a + b\n")
        return WorkerResult(
            provider=self.provider_name,
            model=request.model,
            status=AttemptStatus.SUCCESS,
            summary="implemented add",
            stdout="done",
            stderr="",
            changed_paths=["calc.py"],
            has_changes=True,
        )


def _init_orchestrator_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    run_process(["git", "init", "-b", "main"], cwd=path)
    run_process(["git", "config", "user.name", "Test Runner"], cwd=path)
    run_process(["git", "config", "user.email", "test@localhost"], cwd=path)
    (path / "calc.py").write_text("# placeholder\n")
    run_process(["git", "add", "."], cwd=path)
    run_process(["git", "commit", "-m", "init"], cwd=path)


def _ready_readiness_service(tmp_path: Path) -> ReadinessService:
    service = ReadinessService(
        build_access_registry(default_account_connections()),
        ReadinessStore(tmp_path / "access-readiness.json"),
        which=lambda _name: "/fake/bin",
        max_age=timedelta(days=36500),
    )
    service.record_success(_CONNECTION)
    service.record_success("codex-chatgpt-account")
    return service


def _seed_verified_worker_posture(config_home: Path) -> None:
    """Allow the deterministic fake route through a synthetic Billing posture."""
    cfg_dir = config_home / "saberops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    today_iso = datetime.now(UTC).date().isoformat()
    (cfg_dir / "control_plane.json").write_text(
        json.dumps(
            {
                "version": 2,
                "providers": {_PROVIDER: {"state": "ALLOWED"}},
                "quota_pools": {
                    "opencode-go": {"mode": "UNENFORCED", "overage_possible": False},
                    "opencode-zen": {"mode": "UNENFORCED", "overage_possible": False},
                },
                "postures": {
                    _PROVIDER: {
                        "class": "A",
                        "policy_urls": ["https://example.com/opencode-policy"],
                        "ttl_days": 90,
                        "verified_on": today_iso,
                        "note": "synthetic verified test posture for the fake worker",
                    }
                },
            }
        ),
        encoding="utf-8",
    )


def _write_pre_phase_1_1_store(path: Path) -> str:
    """Write the exact store a pre-1.1 release saved with a pinned PLAN binding."""
    binding, profile, pool = materialize_discovered_binding(
        connection_id=_CONNECTION,
        provider=_PROVIDER,
        model=_MODEL,
        binding_role=BindingRole.PLAN,
    )
    payload = upsert_owner_binding(
        OwnerBindings(), binding=binding, profile=profile, pool=pool
    ).to_dict()
    payload["orch_binding_policy"] = {
        "mode": "PINNED",
        "pinned_binding_id": binding.binding_id,
        "preferred_binding_ids": [],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return binding.binding_id


def test_run_makes_no_model_call_outside_worker_reviewer_and_advisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    # The gate's host memory lease is not this test's subject (the rig does the
    # same); keeping it off makes the run deterministic on a busy host.
    monkeypatch.setenv("SABEROPS_GATE_MEMORY_GUARD", "0")
    _seed_verified_worker_posture(tmp_path / "xdg-config")
    store = tmp_path / "bindings.json"
    _write_pre_phase_1_1_store(store)
    monkeypatch.setenv("ORCH_BINDING_STORE", str(store))
    worker = _CountingWorker()
    repo = tmp_path / "repo"
    _init_orchestrator_repo(repo)
    db = Database(tmp_path / "orch.db")
    service = OrchestratorService(
        db=db,
        registry=AdapterRegistry([worker]),
        worktree_base=tmp_path / "worktrees",
        readiness_service=_ready_readiness_service(tmp_path),
    )

    result = service.run_sync(
        task="Add function",
        repo_path=repo,
        gate_command="true",
    )

    # The subject is which model calls happened, not the gate outcome: under
    # machine load the configured-gate step can fail on its own.
    assert result.run_id
    assert worker.calls >= 1
    assert not any("bounded advisory guidance" in request.task for request in worker.requests)
    guidance = db.get_events_by_type(result.run_id, "orchestrator_guidance_result")
    assert guidance == []


def test_pre_phase_1_1_orchestrator_selection_is_ignored_with_one_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "bindings.json"
    binding_id = _write_pre_phase_1_1_store(store)
    monkeypatch.setenv("ORCH_BINDING_STORE", str(store))

    owner = load_owner_bindings()
    assert [b.binding_id for b in owner.registry.list_bindings()] == [binding_id]
    first = capsys.readouterr().err
    assert "orchestrator" in first.lower()
    assert "ignored" in first.lower()

    # One notice per store, never one per load: the process is already told.
    assert load_owner_bindings().registry.list_bindings()[0].binding_id == binding_id
    assert capsys.readouterr().err == ""

    # The next write drops the retired selection instead of carrying it forward.
    save_owner_bindings(owner)
    saved = json.loads(store.read_text(encoding="utf-8"))
    assert "orch_binding_policy" not in saved


def test_orchestrator_owner_verb_is_gone() -> None:
    with pytest.raises(SystemExit) as excinfo:
        build_parser().parse_args(["orchestrator", "show"])
    assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# --- folded from tests/test_h33_retry_evidence.py (H33) ---
# ---------------------------------------------------------------------------

STDERR_WARNING = "WARNING: coverage threshold not configured; continuing"


FAILING_TEST_NAME = "test_the_answer_is_forty_two"


TRUNCATION_MARKER = "\n...[truncated]...\n"


NOTICE = "[truncated]"


#: The present streams share one evidence block: half each when both are
#: present, the whole block for a lone stream (as before this lane).
TWO_STREAM_LIMIT = EVIDENCE_BLOCK_MAX_CHARS // 2


SINGLE_STREAM_LIMIT = EVIDENCE_BLOCK_MAX_CHARS


#: The fixed line naming the failed gate and one stream label; both labels
#: ("Gate stderr excerpt:\n", "Gate stdout excerpt:\n") are the same length.
GATE_LINE = "Prior gate 'pytest -q' failed with exit code 1."


LABEL = "Gate stdout excerpt:\n"


def pruned_max(limit: int) -> int:
    """Return the longest text one pruned stream keeps: head + marker + tail."""
    return 2 * limit + len(TRUNCATION_MARKER)


#: Both labelled streams with their truncation notices, plus the newlines that
#: join them to the gate line.
MAX_FAILURE_EXCERPT = (
    len(GATE_LINE) + 4 + 2 * (len(LABEL) + pruned_max(TWO_STREAM_LIMIT) + len(NOTICE))
)


def _failed_check_outputs(scratch: Path) -> tuple[int, str, str]:
    """Run one real failing check that warns on stderr.

    The check is a script (as a project's check usually is): it writes its
    warning to stderr, then runs a failing pytest, whose summary lands on
    stdout.  Returns the recorded ``(exit_code, stdout, stderr)``.
    """
    test_file = scratch / "test_fixture_check.py"
    test_file.write_text(
        "def test_the_answer_is_forty_two():\n"
        "    assert 41 + 1 == 43\n",
        encoding="utf-8",
    )
    check_file = scratch / "check.sh.py"
    check_file.write_text(
        "import subprocess\n"
        "import sys\n"
        "\n"
        f"print({STDERR_WARNING!r}, file=sys.stderr, flush=True)\n"
        "raise SystemExit(\n"
        "    subprocess.call(\n"
        "        [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',\n"
        "         '-p', 'no:cov', 'test_fixture_check.py'],\n"
        "        cwd=__file__.rsplit('/', 1)[0],\n"
        "    )\n"
        ")\n",
        encoding="utf-8",
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PYTEST_", "COV_"))
    }
    completed = subprocess.run(
        [sys.executable, str(check_file)],
        cwd=scratch,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return completed.returncode, completed.stdout, completed.stderr


def _prior_attempt() -> SimpleNamespace:
    return SimpleNamespace(
        attempt_number=1,
        provider="fixture-provider",
        model="fixture-model",
        base_sha="base-sha",
        worker_error=None,
    )


def _retry_prompt(
    *,
    stdout: str,
    stderr: str,
    exit_code: int = 1,
) -> str:
    check = SimpleNamespace(
        gate_command="pytest -q",
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
    )
    projection = build_retry_projection(
        original_task="Make the answer forty-two.",
        attempt_idx=2,
        prior_attempt=_prior_attempt(),
        prior_check=check,
        inherited_base_sha="base-sha",
    )
    rendered = render_projection(
        projection,
        validation_policy_text="VALIDATION POLICY\nRun the configured check.",
        validation_policy_marker="VALIDATION POLICY",
    )
    return rendered.prompt


def test_retry_prompt_carries_the_stdout_failure_summary(tmp_path: Path) -> None:
    """The fixture's pytest summary reaches the retry prompt beside the warning."""
    exit_code, stdout, stderr = _failed_check_outputs(tmp_path)
    assert exit_code != 0
    assert STDERR_WARNING in stderr
    assert FAILING_TEST_NAME in stdout

    prompt = _retry_prompt(stdout=stdout, stderr=stderr, exit_code=exit_code)

    assert "Gate stderr excerpt:" in prompt
    assert STDERR_WARNING in prompt
    assert "Gate stdout excerpt:" in prompt
    assert FAILING_TEST_NAME in prompt


def test_retry_prompt_still_carries_stdout_without_stderr(tmp_path: Path) -> None:
    """A stdout-only failure keeps working exactly as before."""
    exit_code, stdout, _stderr = _failed_check_outputs(tmp_path)
    prompt = _retry_prompt(stdout=stdout, stderr="", exit_code=exit_code)

    assert "Gate stdout excerpt:" in prompt
    assert FAILING_TEST_NAME in prompt
    assert "Gate stderr excerpt:" not in prompt


def test_retry_evidence_keeps_head_and_tail_of_both_streams() -> None:
    """Each stream is pruned head and tail and labelled, with a bounded total."""
    stdout = (
        "SHORT SUMMARY: " + FAILING_TEST_NAME + " failed\n"
        + "x" * 20000
        + "\nFINAL SUMMARY LINE: 1 failed, 2 passed"
    )
    stderr = (
        "STDERR HEAD: " + STDERR_WARNING + "\n"
        + "y" * 20000
        + "\nSTDERR TAIL: traceback ended"
    )
    projection = build_retry_projection(
        original_task="Make the answer forty-two.",
        attempt_idx=2,
        prior_attempt=_prior_attempt(),
        prior_check=SimpleNamespace(
            gate_command="pytest -q", exit_code=1, stdout=stdout, stderr=stderr
        ),
        inherited_base_sha="base-sha",
    )
    excerpt = projection.failure_excerpt or ""

    # Both streams, each labelled.
    assert "Gate stdout excerpt:" in excerpt
    assert "Gate stderr excerpt:" in excerpt
    # Head and tail of both streams survive the prune.
    assert "SHORT SUMMARY: " + FAILING_TEST_NAME in excerpt
    assert "FINAL SUMMARY LINE: 1 failed, 2 passed" in excerpt
    assert "STDERR HEAD: " + STDERR_WARNING in excerpt
    assert "STDERR TAIL: traceback ended" in excerpt
    # Each stream is marked as truncated.
    assert [line for line in excerpt.splitlines() if line == NOTICE] == [
        NOTICE,
        NOTICE,
    ]
    # Both streams together keep one old stream's worth of pruned text (two
    # heads and two tails at half the block each), plus their markers.
    assert len(excerpt) <= MAX_FAILURE_EXCERPT


def test_a_lone_stream_keeps_the_whole_evidence_block() -> None:
    """Splitting the budget must not shrink a single-stream retry's evidence."""
    stdout = "HEAD: " + FAILING_TEST_NAME + "\n" + "x" * 20000 + "\nTAIL: 1 failed"
    projection = build_retry_projection(
        original_task="Make the answer forty-two.",
        attempt_idx=2,
        prior_attempt=_prior_attempt(),
        prior_check=SimpleNamespace(
            gate_command="pytest -q", exit_code=1, stdout=stdout, stderr=""
        ),
        inherited_base_sha="base-sha",
    )
    excerpt = projection.failure_excerpt or ""

    assert "HEAD: " + FAILING_TEST_NAME in excerpt
    assert "TAIL: 1 failed" in excerpt
    # Exactly the one-stream size this lane found: the whole block, one label,
    # one marker and one notice.
    assert len(excerpt) == (
        len(GATE_LINE)
        + 2
        + len(LABEL)
        + pruned_max(SINGLE_STREAM_LIMIT)
        + len(NOTICE)
    )
