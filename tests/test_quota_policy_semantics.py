"""M2-1 quota_decision semantics (T-005 a-e + exclusions)."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from saberops.control_plane.quota_policy import (
    QUOTA_EVIDENCE_REQUIRED,
    QUOTA_EXCLUDED_UNTIL_RESET,
    WEEKLY_QUOTA_RED_LINE,
    QuotaDecision,
    QuotaPoolMode,
    QuotaPoolPolicy,
    pools_for,
    quota_decision,
)
from saberops.db import Database, current_iso_timestamp
from saberops.models import (
    Attempt,
    AttemptStatus,
    QuotaState,
    RoutingState,
    Run,
    RunStatus,
    Tier,
    WorkerCandidate,
    WorkerCheckpoint,
)
from saberops.provenance import failover_authorized_bases


def _state(
    provider: str = "codex",
    pool: str = "weekly",
    remaining: float = 5.0,
    *,
    pool_id: str | None = None,
    freshness: str | None = "FRESH",
    reset_at: str | None = None,
) -> QuotaState:
    return QuotaState(
        provider=provider,
        pool=pool,
        remaining_percent=remaining,
        reset_at=reset_at,
        routing_state=RoutingState.NORMAL,
        updated_at=datetime(2026, 10, 11, 12, 0, tzinfo=UTC).isoformat(),
        pool_id=pool_id or pool,
        normalized_remaining_pct=remaining,
        freshness=freshness,
    )


def _exclusion_state(
    pool_id: str = "p",
    provider: str = "codex",
    window: str = "weekly",
    until: str | None = "2026-10-12T00:00:00+00:00",
    scope: str | None = None,
) -> QuotaState:
    return QuotaState(
        provider=provider,
        pool=window,
        remaining_percent=0.0,
        reset_at=until,
        routing_state=RoutingState.NORMAL,
        updated_at=datetime(2026, 10, 11, 12, 0, tzinfo=UTC).isoformat(),
        pool_id=pool_id,
        normalized_remaining_pct=0.0,
        freshness="FRESH",
        exclusion_id="exc_test",
        exclusion_until=until,
        exclusion_confidence="EXACT",
        exclusion_model_scope=scope,
    )


def test_order_independence_two_windows() -> None:
    policies = {"p": QuotaPoolPolicy(pool_id="p", red_line_pct=15.0)}
    cand = WorkerCandidate(provider="codex", model="gpt-5")
    low = _state(pool="weekly", remaining=5.0, pool_id="p", reset_at="W1")
    high = _state(pool="5h", remaining=10.0, pool_id="p", reset_at="H1")
    first = quota_decision(cand, [low, high], pool_policies=policies)
    second = quota_decision(cand, [high, low], pool_policies=policies)
    assert first.eligible is False and second.eligible is False
    assert first.normalized_remaining_pct == 5.0
    assert second.normalized_remaining_pct == 5.0
    assert first.reset_at == "W1" and second.reset_at == "W1"


def test_off_denies_even_with_override() -> None:
    policies = {"p": QuotaPoolPolicy(pool_id="p", mode=QuotaPoolMode.OFF)}
    cand = WorkerCandidate(provider="codex", model="gpt-5")
    decision = quota_decision(
        cand, [_state(pool_id="p")], pool_policies=policies, reserve_override=True
    )
    assert decision.eligible is False
    assert decision.reason == "POOL_OFF"


def test_disabled_alias_reads_as_unenforced() -> None:
    assert QuotaPoolMode("DISABLED") is QuotaPoolMode.UNENFORCED
    assert QuotaPoolMode("DISABLED").value == "UNENFORCED"
    assert QuotaPoolMode("disabled") is QuotaPoolMode.UNENFORCED
    policy = QuotaPoolPolicy(pool_id="x", mode="DISABLED")  # type: ignore[arg-type]
    assert policy.mode is QuotaPoolMode.UNENFORCED


def test_overage_stale_denies_when_true_allows_when_false() -> None:
    cand = WorkerCandidate(provider="codex", model="gpt-5")
    stale = _state(pool_id="p", freshness="STALE")
    deny = quota_decision(
        cand, [stale],
        pool_policies={"p": QuotaPoolPolicy(pool_id="p", overage_possible=True)},
    )
    assert deny.eligible is False
    assert deny.reason == QUOTA_EVIDENCE_REQUIRED
    allow = quota_decision(
        cand, [stale],
        pool_policies={"p": QuotaPoolPolicy(pool_id="p", overage_possible=False)},
    )
    assert allow.eligible is True


def test_no_matching_state_with_overage_true_denies() -> None:
    cand = WorkerCandidate(provider="codex", model="gpt-5")
    decision = quota_decision(
        cand, [],
        pool_policies={"codex": QuotaPoolPolicy(pool_id="codex", overage_possible=True)},
    )
    assert decision.eligible is False
    assert decision.reason == QUOTA_EVIDENCE_REQUIRED


def test_reason_codes_per_window() -> None:
    cand = WorkerCandidate(provider="codex", model="gpt-5")
    cases = {
        "5h": "RED_LINE_5H",
        "daily": "RED_LINE_DAILY",
        "weekly": "RED_LINE_WEEKLY",
        "monthly": "RED_LINE_MONTHLY",
        "something-else": "RED_LINE",
    }
    for pool, reason in cases.items():
        policies = {"p": QuotaPoolPolicy(pool_id="p")}
        decision = quota_decision(
            cand, [_state(pool=pool, remaining=1.0, pool_id="p")],
            pool_policies=policies,
        )
        assert decision.reason == reason, pool
    # Deprecated alias still importable.
    assert WEEKLY_QUOTA_RED_LINE == "RED_LINE_WEEKLY"


def test_reserve_override_bypasses_only_red_line() -> None:
    cand = WorkerCandidate(provider="codex", model="gpt-5")
    policies = {"p": QuotaPoolPolicy(pool_id="p", mode=QuotaPoolMode.RESERVE)}
    state = _state(pool_id="p", remaining=1.0)
    denied = quota_decision(cand, [state], pool_policies=policies)
    assert denied.eligible is False
    bypassed: QuotaDecision = quota_decision(
        cand, [state], pool_policies=policies, reserve_override=True
    )
    assert bypassed.eligible is True
    # Override never bypasses OFF / exclusion / evidence.
    off = quota_decision(
        cand, [state],
        pool_policies={"p": QuotaPoolPolicy(pool_id="p", mode=QuotaPoolMode.OFF)},
        reserve_override=True,
    )
    assert off.eligible is False
    excl = quota_decision(
        cand, [_exclusion_state()],
        pool_policies={"p": QuotaPoolPolicy(pool_id="p", members=("codex",))},
        reserve_override=True,
    )
    assert excl.reason == QUOTA_EXCLUDED_UNTIL_RESET


def test_exclusion_denies_under_unenforced_and_with_override() -> None:
    cand = WorkerCandidate(provider="codex", model="gpt-5")
    policies = {
        "p": QuotaPoolPolicy(pool_id="p", mode=QuotaPoolMode.UNENFORCED, members=("codex",))
    }
    plain = quota_decision(cand, [_exclusion_state()], pool_policies=policies)
    assert plain.eligible is False
    assert plain.reason == QUOTA_EXCLUDED_UNTIL_RESET
    assert plain.reset_at == "2026-10-12T00:00:00+00:00"
    forced = quota_decision(
        cand, [_exclusion_state()], pool_policies=policies, reserve_override=True
    )
    assert forced.eligible is False


def test_trailing_glob_and_pools_for() -> None:
    cand = WorkerCandidate(provider="opencode", model="openai/x")
    policies = {
        "shared": QuotaPoolPolicy(pool_id="shared", members=("codex", "opencode/openai/*"))
    }
    assert pools_for(cand, policies) == ["shared"]
    other = WorkerCandidate(provider="opencode", model="opencode-go/x")
    assert pools_for(other, policies) == ["opencode"]


def test_trailing_glob_respects_slash_boundary() -> None:
    """Fix-up 2: `opencode/opencode-go/*` matches only within opencode-go/."""
    from saberops.control_plane.quota_policy import _member_matches

    member = "opencode/opencode-go/*"
    assert _member_matches(
        member, WorkerCandidate(provider="opencode", model="opencode-go/deepseek-v4-pro")
    ) is True
    assert _member_matches(
        member, WorkerCandidate(provider="opencode", model="opencode-go-extra/model")
    ) is False
    assert _member_matches(
        member, WorkerCandidate(provider="opencode", model="opencode/big-pickle")
    ) is False


# ---------------------------------------------------------------------------
# --- folded from tests/test_f4_quota_failover.py (F4) ---
# ---------------------------------------------------------------------------

RUN_ID = "run-f4"


SOURCE_ATTEMPT_ID = f"{RUN_ID}_a1"


CHECKPOINT_ID = "cp_f4_1"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "f4@example.com")
    _git(path, "config", "user.name", "F4")
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "base")
    return path


@pytest.fixture()
def db(tmp_path: Path, repo: Path) -> Database:
    database = Database(tmp_path / "saberops" / "orchestrator.db")
    base_sha = _git(repo, "rev-parse", "HEAD")
    database.create_run(
        Run(
            id=RUN_ID,
            task="Continue after quota",
            target_repo=str(repo),
            base_commit=base_sha,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.RUNNING,
            created_at=current_iso_timestamp(),
        )
    )
    database.create_attempt(
        Attempt(
            id=SOURCE_ATTEMPT_ID,
            run_id=RUN_ID,
            attempt_number=1,
            provider="codex",
            model="gpt-5.6-terra",
            worktree_path=str(repo),
            branch_name=f"orch/{RUN_ID}/a1",
            status=AttemptStatus.FAILED,
            base_sha=base_sha,
            interruption_reason="QUOTA_EXHAUSTED",
            created_at=current_iso_timestamp(),
        )
    )
    return database


def _checkpoint(db: Database, repo: Path, *, sha: str | None = None) -> WorkerCheckpoint:
    """Commit partial work on a branch and record it as the source checkpoint."""
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "partial.txt").write_text("partial work\n", encoding="utf-8")
    _git(repo, "add", "partial.txt")
    _git(repo, "commit", "-m", "checkpoint")
    checkpoint_sha = sha or _git(repo, "rev-parse", "HEAD")
    checkpoint = WorkerCheckpoint(
        id=CHECKPOINT_ID,
        run_id=RUN_ID,
        source_attempt_id=SOURCE_ATTEMPT_ID,
        source_base_sha=base_sha,
        checkpoint_sha=checkpoint_sha,
        reason="QUOTA_EXHAUSTED",
        changed_paths=("partial.txt",),
        created_at=current_iso_timestamp(),
    )
    db.create_worker_checkpoint(checkpoint)
    return checkpoint


def _record(db: Database, *, anchor: str, start: str, attempt_id: str = SOURCE_ATTEMPT_ID) -> None:
    db.record_event(
        RUN_ID,
        "failover_start_authorized",
        attempt_id=attempt_id,
        payload={
            "failover_from_attempt_id": attempt_id,
            "required_base_sha": anchor,
            "start_sha": start,
            "checkpoint_sha": start,
            "path": "ordinary_continuation",
        },
    )


def test_verified_ordinary_continuation_authorizes_its_start(db: Database, repo: Path) -> None:
    checkpoint = _checkpoint(db, repo)
    _record(db, anchor=checkpoint.source_base_sha, start=checkpoint.checkpoint_sha)

    assert failover_authorized_bases(db, RUN_ID) == {checkpoint.checkpoint_sha}


def test_missing_checkpoint_row_never_authorizes(db: Database, repo: Path) -> None:
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "partial.txt").write_text("partial work\n", encoding="utf-8")
    _git(repo, "add", "partial.txt")
    _git(repo, "commit", "-m", "checkpoint")
    start = _git(repo, "rev-parse", "HEAD")
    _record(db, anchor=base_sha, start=start)

    assert failover_authorized_bases(db, RUN_ID) == set()


def test_source_base_disagreement_never_authorizes(db: Database, repo: Path) -> None:
    checkpoint = _checkpoint(db, repo)
    # The record claims a different anchor than the source attempt's real base.
    _record(db, anchor="f" * 40, start=checkpoint.checkpoint_sha)

    assert failover_authorized_bases(db, RUN_ID) == set()


def test_unrelated_start_never_authorizes(db: Database, repo: Path) -> None:
    base_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "--orphan", "unrelated")
    (repo / "other.txt").write_text("unrelated\n", encoding="utf-8")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-m", "unrelated root")
    unrelated = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")
    db.create_worker_checkpoint(
        WorkerCheckpoint(
            id=CHECKPOINT_ID,
            run_id=RUN_ID,
            source_attempt_id=SOURCE_ATTEMPT_ID,
            source_base_sha=base_sha,
            checkpoint_sha=unrelated,
            reason="QUOTA_EXHAUSTED",
            changed_paths=("other.txt",),
            created_at=current_iso_timestamp(),
        )
    )
    _record(db, anchor=base_sha, start=unrelated)

    assert failover_authorized_bases(db, RUN_ID) == set()


def test_record_for_another_runs_attempt_never_authorizes(db: Database, repo: Path) -> None:
    checkpoint = _checkpoint(db, repo)
    db.record_event(
        RUN_ID,
        "failover_start_authorized",
        attempt_id="other-run_a9",
        payload={
            "failover_from_attempt_id": "other-run_a9",
            "required_base_sha": checkpoint.source_base_sha,
            "start_sha": checkpoint.checkpoint_sha,
            "checkpoint_sha": checkpoint.checkpoint_sha,
            "path": "ordinary_continuation",
        },
    )

    assert failover_authorized_bases(db, RUN_ID) == set()


def test_catch_up_switch_reports_the_resource_handoff(db: Database, repo: Path) -> None:
    """A later repair attempt never hides the quota handoff in ``catch_up``."""
    from saberops.mcp.tools import _catch_up_switch
    from saberops.models import DispatchEvidence, DispatchReason, DispatchRole, DispatchStage
    from saberops.observability.run_report import build_run_report

    checkpoint = _checkpoint(db, repo)
    now = current_iso_timestamp()
    replacement = Attempt(
        id=f"{RUN_ID}_a2",
        run_id=RUN_ID,
        attempt_number=2,
        provider="opencode",
        model="opencode-go/deepseek-v4-flash",
        worktree_path=str(repo),
        branch_name=f"orch/{RUN_ID}/a2",
        status=AttemptStatus.SUCCESS,
        base_sha=checkpoint.checkpoint_sha,
        commit_sha=checkpoint.checkpoint_sha,
        created_at=now,
        completed_at=now,
    )
    db.create_attempt(replacement)
    db.create_dispatch_evidence(
        DispatchEvidence(
            id="disp-a2",
            run_id=RUN_ID,
            association_id=replacement.id,
            attempt_id=replacement.id,
            stage=DispatchStage.RETRY,
            role=DispatchRole.BUILD,
            tier=Tier.T1,
            dispatch_reason=DispatchReason.CONTINUATION_AFTER_QUOTA,
            requested_provider="opencode",
            requested_model="opencode-go/deepseek-v4-flash",
            inherited_checkpoint_sha=checkpoint.checkpoint_sha,
            started_at=now,
        )
    )
    # A later repair attempt that failed for a non-resource reason.
    db.create_attempt(
        Attempt(
            id=f"{RUN_ID}_a3",
            run_id=RUN_ID,
            attempt_number=3,
            provider="opencode",
            model="opencode-go/deepseek-v4-flash",
            worktree_path=str(repo),
            branch_name=f"orch/{RUN_ID}/a3",
            status=AttemptStatus.FAILED,
            worker_error="gate failed",
            base_sha=checkpoint.checkpoint_sha,
            created_at=now,
            completed_at=now,
        )
    )

    switch = _catch_up_switch(build_run_report(db, RUN_ID))
    assert switch is not None
    assert switch["reason"] == "QUOTA_EXHAUSTED"
    assert switch["from"]["attempt_id"] == SOURCE_ATTEMPT_ID
    assert switch["to"]["attempt_id"] == replacement.id
    assert switch["different_provider"] is True
    assert switch["checkpoint_sha"] == checkpoint.checkpoint_sha
    assert switch["inherited_checkpoint_sha"] == checkpoint.checkpoint_sha
    assert switch["continued_from_checkpoint"] is True
    assert switch["work_location_preserved"] is True


def test_catch_up_switch_absent_without_an_interruption(db: Database, repo: Path) -> None:
    from saberops.mcp.tools import _catch_up_switch
    from saberops.observability.run_report import build_run_report

    base_sha = _git(repo, "rev-parse", "HEAD")
    now = current_iso_timestamp()
    clean_run_id = "run-f4-clean"
    db.create_run(
        Run(
            id=clean_run_id,
            task="No interruption",
            target_repo=str(repo),
            base_commit=base_sha,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.RUNNING,
            created_at=now,
        )
    )
    for number in (1, 2):
        db.create_attempt(
            Attempt(
                id=f"{clean_run_id}_a{number}",
                run_id=clean_run_id,
                attempt_number=number,
                provider="codex",
                model="gpt-5.6-terra",
                worktree_path=str(repo),
                branch_name=f"orch/{clean_run_id}/a{number}",
                status=AttemptStatus.SUCCESS,
                base_sha=base_sha,
                created_at=now,
                completed_at=now,
            )
        )

    assert _catch_up_switch(build_run_report(db, clean_run_id)) is None
