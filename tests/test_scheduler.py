"""Comprehensive tests for pure deterministic pacing scheduler.

All tests carry docstring `Covers: ...` and execute purely in-memory.
"""

from __future__ import annotations

import fcntl
import json
import subprocess
import threading
from argparse import Namespace
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_loop import _make_candidate, _make_routes
from test_loop import _make_policy as _h47__make_policy
from test_loop import _make_policy as _loop_make_policy

from saberops import agent_connect
from saberops.agent_connect import PROJECT_EXCLUDE_BEGIN, connect, disconnect, read_project_excludes
from saberops.capacity import loop
from saberops.capacity.ledger import record_owner_quota
from saberops.capacity.loop import (
    LAUNCH_FAILED_EVENT,
    TickResult,
    acquire_lease,
    read_scheduler_status,
    run_scheduler_loop,
    scheduler_tick,
)
from saberops.capacity.scheduler import (
    DispatchDecision,
    ProbeDecision,
    WaitDecision,
    schedule,
)
from saberops.capacity.store import owner_connection
from saberops.cli import handle_scheduler_status
from saberops.config import RunConfig, resolve_run_config
from saberops.control_plane.plans import (
    PlanSet,
    PoolMember,
    PoolPlan,
    PostureRecord,
    Window,
)
from saberops.control_plane.policy import (
    ControlPlanePolicy,
    ProviderPolicy,
    ProviderPolicyState,
)
from saberops.db import Database, current_iso_timestamp
from saberops.git import GitManager
from saberops.jobs.models import (
    NO_ROUTE_FOR_REQUIREMENTS,
    Job,
    JobRequirements,
    JobRole,
    JobState,
    Priority,
    WaitingReason,
)
from saberops.jobs.service import DirtyRepositoryError, cancel_job, submit_job
from saberops.jobs.store import get_job, mark_dispatched, reconcile_transition
from saberops.models import (
    Attempt,
    AttemptStatus,
    QuotaState,
    RoutingState,
    Run,
    RunStatus,
    Tier,
    WorkerCandidate,
)
from saberops.ownership import ProcessIdentity
from saberops.project_settings import set_project_gate_command
from saberops.routing_config import RoutingSnapshot
from saberops.service import OrchestratorService
from saberops.supervisor import RunSupervisor

_NOW = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)


def _cand(provider: str, model: str) -> WorkerCandidate:
    return WorkerCandidate(provider=provider, model=model)


def _job(
    job_id: str,
    *,
    priority: Priority = Priority.NORMAL,
    deadline: datetime | None = None,
    created_at: datetime = _NOW,
    role: JobRole = JobRole.BUILD,
    not_before: datetime | None = None,
    size_hint: str | None = None,
    repo: str = "/tmp/repo",
) -> Job:
    req = JobRequirements(
        role=role,
        size_hint=size_hint,
    )
    return Job(
        job_id=job_id,
        idempotency_key=None,
        caller_id="owner",
        repo=repo,
        base_ref="HEAD",
        base_sha="abc123",
        goal=f"goal for {job_id}",
        acceptance=None,
        requirements=req,
        priority=priority,
        deadline=deadline.isoformat() if deadline else None,
        not_before=not_before.isoformat() if not_before else None,
        state=JobState.QUEUED,
        waiting_reason=WaitingReason.NEW,
        failure_reason=None,
        current_run_id=None,
        run_ids=(),
        created_at=created_at.isoformat(),
        updated_at=created_at.isoformat(),
        request_digest=f"digest-{job_id}",
    )


def _make_policy(
    pool_plans: dict[str, PoolPlan] | None = None,
    postures: dict[str, PostureRecord] | None = None,
) -> ControlPlanePolicy:
    today_str = (_NOW.date() - timedelta(days=5)).isoformat()
    if postures is None:
        postures = {
            "codex": PostureRecord("codex", "A", ttl_days=30, verified_on=today_str),
            "opencode": PostureRecord("opencode", "A", ttl_days=30, verified_on=today_str),
        }
    providers = {
        name: ProviderPolicy(name, ProviderPolicyState.ALLOWED)
        for name in ("codex", "opencode", "anthropic", "cline")
    }
    base_plans: dict[str, PoolPlan] = {
        "chatgpt-plus": PoolPlan(
            pool_id="chatgpt-plus",
            members=(PoolMember(route="codex", multiplier=1.0),),
            windows=(Window(id="5h", duration_min=300),),
            mode="STRICT",
            red_line_pct=10.0,
            overage_possible=False,
        ),
        "chatgpt-app-opencode": PoolPlan(
            pool_id="chatgpt-app-opencode",
            members=(),
            windows=(),
            mode="OFF",
            overage_possible=False,
        ),
        "opencode-go": PoolPlan(
            pool_id="opencode-go",
            members=(PoolMember(route="opencode", multiplier=1.0),),
            windows=(Window(id="5h", duration_min=300),),
            mode="STRICT",
            red_line_pct=10.0,
            overage_possible=False,
        ),
    }
    if pool_plans:
        base_plans.update(pool_plans)
    return ControlPlanePolicy(
        provider_policies=providers,
        quota_pools={},
        content_hash="test-policy-hash",
        plans=PlanSet(accounts={}, pool_plans=base_plans, postures=postures),
    )


def _make_pool_plan(
    pool_id: str,
    routes: list[tuple[str, float]],
    *,
    windows: tuple[Window, ...] | None = None,
    overage_possible: bool = False,
    max_concurrent: int | None = None,
    mode: str = "STRICT",
    red_line_pct: float = 10.0,
) -> PoolPlan:
    mem_objs = tuple(
        PoolMember(route=route, multiplier=mult)
        for route, mult in routes
    )
    win_objs = windows if windows else (
        Window(id="5h", duration_min=300),
    )
    return PoolPlan(
        pool_id=pool_id,
        members=mem_objs,
        windows=win_objs,
        mode=mode,
        red_line_pct=red_line_pct,
        overage_possible=overage_possible,
        max_concurrent=max_concurrent,
    )


def _make_quota_state(
    *,
    provider: str,
    pool: str,
    remaining_percent: float,
    reset_at: str,
    routing_state: RoutingState = RoutingState.NORMAL,
    freshness: str | None = None,
) -> QuotaState:
    qs = QuotaState(
        provider=provider,
        pool=pool,
        remaining_percent=remaining_percent,
        reset_at=reset_at,
        routing_state=routing_state,
        updated_at=_NOW.isoformat(),
    )
    if freshness is not None:
        object.__setattr__(qs, "freshness", freshness)
    return qs


def _make_snapshot(
    worker_groups: tuple[tuple[WorkerCandidate, ...], ...],
    pacing_metadata: tuple[int, ...] = (),
) -> RoutingSnapshot:
    pacing_tuples = (("BUILD", pacing_metadata),) if pacing_metadata else ()
    return RoutingSnapshot(
        schema_version=3,
        source="test",
        source_path=None,
        content_hash="test-hash",
        role_chains=(
            ("BUILD", worker_groups),
            ("SURGEON", ((_cand("codex", "gpt-5.6-sol"),),)),
            ("INTEGRATOR", ((_cand("codex", "gpt-5.6-sol"),),)),
        ),
        pacing_metadata=pacing_tuples,
    )


def test_scheduler_determinism_and_purity() -> None:
    """Covers: D7 purity and byte-for-byte deterministic decision ordering."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("chatgpt-plus", [("codex", 1.0)])
    policy = _make_policy({"chatgpt-plus": pool})
    reset_at = (_NOW + timedelta(hours=3)).isoformat()
    q_state = _make_quota_state(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=80.0,
        reset_at=reset_at,
    )
    jobs = [
        _job("j1", created_at=_NOW - timedelta(minutes=5)),
        _job("j2", created_at=_NOW - timedelta(minutes=2)),
    ]

    decisions_1 = schedule(
        now=_NOW,
        queued=jobs,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q_state],
    )
    decisions_2 = schedule(
        now=_NOW,
        queued=jobs,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q_state],
    )

    assert len(decisions_1) == 2
    assert len(decisions_2) == 2
    for d1, d2 in zip(decisions_1, decisions_2, strict=True):
        assert d1 == d2
        assert isinstance(d1, DispatchDecision)
        assert d1.candidate == c1


def test_scheduler_priority_and_deadline_ordering() -> None:
    """Covers: D7 job order: URGENT > NORMAL > BACKGROUND, deadline then FIFO."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("chatgpt-plus", [("codex", 1.0)], max_concurrent=1)
    policy = _make_policy({"chatgpt-plus": pool})
    q_state = _make_quota_state(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=80.0,
        reset_at=(_NOW + timedelta(hours=3)).isoformat(),
    )

    j_bg = _job(
        "bg_early", priority=Priority.BACKGROUND, created_at=_NOW - timedelta(hours=2)
    )
    j_norm_no_dl = _job(
        "norm_no_dl", priority=Priority.NORMAL, created_at=_NOW - timedelta(minutes=30)
    )
    j_norm_late_dl = _job(
        "norm_late_dl",
        priority=Priority.NORMAL,
        deadline=_NOW + timedelta(hours=5),
        created_at=_NOW - timedelta(minutes=10),
    )
    j_norm_early_dl = _job(
        "norm_early_dl",
        priority=Priority.NORMAL,
        deadline=_NOW + timedelta(hours=1),
        created_at=_NOW - timedelta(minutes=5),
    )
    j_urgent = _job("urgent_late", priority=Priority.URGENT, created_at=_NOW)

    queued = [j_bg, j_norm_no_dl, j_norm_late_dl, j_norm_early_dl, j_urgent]

    decisions = schedule(
        now=_NOW,
        queued=queued,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q_state],
    )

    # Concurrency limit is 1, so exactly 1 job will dispatch, others will wait
    job_order = [
        d.job.job_id for d in decisions if isinstance(d, (DispatchDecision, WaitDecision))
    ]
    expected_order = [
        "urgent_late",       # URGENT > NORMAL
        "norm_early_dl",     # NORMAL with earlier deadline
        "norm_late_dl",      # NORMAL with later deadline
        "norm_no_dl",        # NORMAL without deadline
        "bg_early",          # BACKGROUND lowest priority
    ]
    assert job_order == expected_order
    # First job dispatched
    assert isinstance(decisions[0], DispatchDecision)
    assert decisions[0].job.job_id == "urgent_late"
    # Second job waited due to concurrency limit
    assert isinstance(decisions[1], WaitDecision)
    assert decisions[1].reason == WaitingReason.CONCURRENCY.value


def test_scheduler_fallback_first_group_wins() -> None:
    """Covers: D7 fallback: first admissible group beats a higher-score lower group."""
    c_g1 = _cand("codex", "gpt-5.6-sol")
    c_g2 = _cand("opencode", "gpt-5.6-sonnet")

    # Group 1 has c_g1, Group 2 has c_g2
    snapshot = _make_snapshot(((c_g1,), (c_g2,)))

    # Pool 1 (Group 1) has remaining capacity 30 (score lower)
    # Pool 2 (Group 2) has remaining capacity 90 (score much higher)
    p1 = _make_pool_plan("chatgpt-plus", [("codex", 1.0)])
    p2 = _make_pool_plan("opencode-go", [("opencode", 1.0)])
    policy = _make_policy({"chatgpt-plus": p1, "opencode-go": p2})

    reset = (_NOW + timedelta(hours=2)).isoformat()
    q1 = _make_quota_state(
        provider="codex", pool="chatgpt-plus", remaining_percent=30.0, reset_at=reset
    )
    q2 = _make_quota_state(
        provider="opencode", pool="opencode-go", remaining_percent=90.0, reset_at=reset
    )

    decisions = schedule(
        now=_NOW,
        queued=[_job("j1")],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q1, q2],
    )

    assert len(decisions) == 1
    d = decisions[0]
    assert isinstance(d, DispatchDecision)
    # Must choose c_g1 from Group 1, NOT c_g2 from Group 2 even though Group 2 score is higher!
    assert d.candidate == c_g1
    assert d.pool_id == "chatgpt-plus"


def test_scheduler_intra_group_scoring_and_tie_breaking() -> None:
    """Covers: D7 intra-group higher min-window pace wins, deterministic tie-breaking."""
    c1 = _cand("codex", "gpt-5.6-sol")
    c2 = _cand("opencode", "gpt-5.6-spark")
    snapshot = _make_snapshot(((c1, c2),))

    p1 = _make_pool_plan("chatgpt-plus", [("codex", 1.0)])
    p2 = _make_pool_plan("opencode-go", [("opencode", 1.0)])
    policy = _make_policy({"chatgpt-plus": p1, "opencode-go": p2})

    reset = (_NOW + timedelta(hours=2)).isoformat()
    q1 = _make_quota_state(
        provider="codex", pool="chatgpt-plus", remaining_percent=20.0, reset_at=reset
    )
    q2 = _make_quota_state(
        provider="opencode", pool="opencode-go", remaining_percent=80.0, reset_at=reset
    )

    decisions = schedule(
        now=_NOW,
        queued=[_job("j1")],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q1, q2],
    )

    assert len(decisions) == 1
    d = decisions[0]
    assert isinstance(d, DispatchDecision)
    # c2 has higher pace score in the same group -> c2 wins
    assert d.candidate == c2


def test_scheduler_background_min_pace_gating() -> None:
    """Covers: D7 background pace below threshold waits, normal dispatches."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("chatgpt-plus", [("codex", 1.0)])
    policy = _make_policy({"chatgpt-plus": pool})

    # Remaining=25.0, red_line=10.0, cost_est=8.0 -> remaining_usable = 7.0
    reset = (_NOW + timedelta(hours=2)).isoformat()
    q = _make_quota_state(
        provider="codex", pool="chatgpt-plus", remaining_percent=25.0, reset_at=reset
    )

    # BACKGROUND job should wait
    bg_decisions = schedule(
        now=_NOW,
        queued=[_job("bg_job", priority=Priority.BACKGROUND)],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q],
        background_min_pace=4.0,
    )
    assert len(bg_decisions) == 1
    assert isinstance(bg_decisions[0], WaitDecision)
    assert bg_decisions[0].reason == WaitingReason.NO_CAPACITY.value
    assert bg_decisions[0].details.get("min_pace") == 4.0

    # NORMAL job under exact same conditions should dispatch!
    norm_decisions = schedule(
        now=_NOW,
        queued=[_job("norm_job", priority=Priority.NORMAL)],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q],
        background_min_pace=4.0,
    )
    assert len(norm_decisions) == 1
    assert isinstance(norm_decisions[0], DispatchDecision)
    assert norm_decisions[0].candidate == c1


def test_scheduler_prefer_wait_minutes() -> None:
    """Covers: D7 optional prefer_wait_minutes with EXACT/PARSED ETA."""
    c_g1 = _cand("codex", "gpt-5.6-sol")
    c_g2 = _cand("opencode", "gpt-5.6-sonnet")

    # Group 1 has prefer_wait_minutes=20
    snapshot = _make_snapshot(((c_g1,), (c_g2,)), pacing_metadata=(20, 0))

    p1 = _make_pool_plan("chatgpt-plus", [("codex", 1.0)])
    p2 = _make_pool_plan("opencode-go", [("opencode", 1.0)])
    policy = _make_policy({"chatgpt-plus": p1, "opencode-go": p2})

    # Group 1 is exhausted (remaining=0), reset in 10 minutes (<= 20 min)
    reset_in_10 = (_NOW + timedelta(minutes=10)).isoformat()
    q1 = _make_quota_state(
        provider="codex", pool="chatgpt-plus", remaining_percent=0.0, reset_at=reset_in_10
    )
    # Group 2 has available capacity right now
    q2 = _make_quota_state(
        provider="opencode", pool="opencode-go", remaining_percent=50.0, reset_at=reset_in_10
    )

    # 1. Reset is in 10 min (<= 20 min): Should wait for Group 1 rather than fall back to Group 2!
    decisions = schedule(
        now=_NOW,
        queued=[_job("j1")],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q1, q2],
    )
    assert len(decisions) == 1
    d = decisions[0]
    assert isinstance(d, WaitDecision)
    assert d.candidate == c_g1
    assert d.details.get("prefer_wait_minutes") == 20

    # 2. If reset is in 30 min (> 20 min): Should fall back to Group 2 and dispatch!
    reset_in_30 = (_NOW + timedelta(minutes=30)).isoformat()
    q1_late = _make_quota_state(
        provider="codex", pool="chatgpt-plus", remaining_percent=0.0, reset_at=reset_in_30
    )
    decisions_late = schedule(
        now=_NOW,
        queued=[_job("j1")],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q1_late, q2],
    )
    assert len(decisions_late) == 1
    d_late = decisions_late[0]
    assert isinstance(d_late, DispatchDecision)
    assert d_late.candidate == c_g2
    assert d_late.pool_id == "opencode-go"


def test_scheduler_probe_demand_collection() -> None:
    """Covers: D4 probes: overage without fresh evidence demands probe."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("chatgpt-plus", [("codex", 1.0)], overage_possible=True)
    policy = _make_policy({"chatgpt-plus": pool})

    # QuotaState has freshness=None (stale/unknown)
    q = _make_quota_state(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=80.0,
        reset_at=(_NOW + timedelta(hours=2)).isoformat(),
    )

    decisions = schedule(
        now=_NOW,
        queued=[_job("j1")],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q],
    )

    # Must return ProbeDecision + WaitDecision(reason=PROBE_PENDING)
    assert len(decisions) == 2
    probe_dec = decisions[0]
    wait_dec = decisions[1]

    assert isinstance(probe_dec, ProbeDecision)
    assert probe_dec.pool_id == "chatgpt-plus"
    assert probe_dec.harness == "codex"

    assert isinstance(wait_dec, WaitDecision)
    assert wait_dec.reason == WaitingReason.PROBE_PENDING.value


def test_scheduler_refuses_quota_evidence_no_safe_probe_can_collect() -> None:
    """An Anthropic build route must not promise a probe it never runs.

    Claude usage needs an interactive reader, so the engine never probes it
    automatically.  A pool that needs evidence therefore parks with a typed
    quota-evidence refusal and the exact owner command, not with a
    ``PROBE_PENDING`` wait that no tick can ever clear.
    """
    c1 = _cand("anthropic", "claude-haiku-4-5-20251001")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("claude-pro", [("anthropic", 1.0)], overage_possible=True)
    today_str = (_NOW.date() - timedelta(days=5)).isoformat()
    policy = _make_policy(
        {"claude-pro": pool},
        postures={
            "anthropic": PostureRecord(
                "anthropic", "A", ttl_days=30, verified_on=today_str
            ),
        },
    )
    q = _make_quota_state(
        provider="anthropic",
        pool="claude-pro",
        remaining_percent=80.0,
        reset_at=(_NOW + timedelta(hours=2)).isoformat(),
    )

    decisions = schedule(
        now=_NOW,
        queued=[_job("j1")],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q],
    )

    assert not any(isinstance(decision, ProbeDecision) for decision in decisions)
    assert len(decisions) == 1
    wait_dec = decisions[0]
    assert isinstance(wait_dec, WaitDecision)
    assert wait_dec.reason == WaitingReason.QUOTA_EVIDENCE_REQUIRED.value
    assert wait_dec.details["diagnostic"] == "QUOTA_EVIDENCE_REQUIRED"
    assert wait_dec.details["pool_id"] == "claude-pro"
    assert (
        wait_dec.details["remedy"]
        == "orch quota set anthropic claude-pro --remaining <percent>"
    )


def test_scheduler_not_before_delay() -> None:
    """Covers: D7 job order: not_before in the future emits WaitDecision(NEW)."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("chatgpt-plus", [("codex", 1.0)])
    policy = _make_policy({"chatgpt-plus": pool})
    q = _make_quota_state(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=80.0,
        reset_at=(_NOW + timedelta(hours=2)).isoformat(),
    )

    future_time = _NOW + timedelta(minutes=45)
    j = _job("delayed", not_before=future_time)

    decisions = schedule(
        now=_NOW,
        queued=[j],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q],
    )

    assert len(decisions) == 1
    d = decisions[0]
    assert isinstance(d, WaitDecision)
    assert d.reason == WaitingReason.NEW.value
    assert d.eta == future_time
    assert d.confidence == "EXACT"


def test_scheduler_non_dispatchable_role() -> None:
    """Covers: D7 role validation: non-dispatchable role fails to NO_ROUTE_FOR_REQUIREMENTS."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    policy = _make_policy()

    j = _job("planned_job", role=JobRole.PLAN)
    decisions = schedule(
        now=_NOW,
        queued=[j],
        routing_snapshot=snapshot,
        policy=policy,
    )

    assert len(decisions) == 1
    d = decisions[0]
    assert isinstance(d, WaitDecision)
    assert d.reason == WaitingReason.NO_CAPACITY.value
    assert d.details.get("diagnostic") == NO_ROUTE_FOR_REQUIREMENTS


def test_scheduler_monotonicity_lower_capacity_never_admits_more() -> None:
    """Covers: D7 purity: lower remaining capacity cannot admit MORE jobs."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("chatgpt-plus", [("codex", 1.0)])
    policy = _make_policy({"chatgpt-plus": pool})
    reset = (_NOW + timedelta(hours=2)).isoformat()

    jobs = [_job(f"j{i}", created_at=_NOW - timedelta(minutes=i)) for i in range(5)]

    # Run across decreasing quota levels
    dispatched_counts: list[int] = []
    for cap in (100.0, 50.0, 20.0, 10.0, 5.0, 0.0):
        q = _make_quota_state(
            provider="codex", pool="chatgpt-plus", remaining_percent=cap, reset_at=reset
        )
        decisions = schedule(
            now=_NOW,
            queued=jobs,
            routing_snapshot=snapshot,
            policy=policy,
            quota_states=[q],
        )
        count = sum(1 for d in decisions if isinstance(d, DispatchDecision))
        dispatched_counts.append(count)

    # Monotonic non-increasing: count[i] >= count[i+1]
    for i in range(len(dispatched_counts) - 1):
        assert dispatched_counts[i] >= dispatched_counts[i + 1]


def test_schedule_simulates_reservations_across_batch() -> None:
    """Covers: batch simulated reservations prevent over-admitting."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("chatgpt-plus", [("codex", 1.0)], red_line_pct=15.0)
    policy = _make_policy({"chatgpt-plus": pool})
    reset = (_NOW + timedelta(hours=2)).isoformat()

    # Remaining is 35%. Red line is 15%. Cost per job is 8.0%.
    # Job 0: 35 - 8 = 27 >= 15 -> dispatches.
    # Job 1: Simulated remaining becomes 35 - 8 = 27. 27 - 8 = 19 >= 15 -> dispatches.
    # Job 2: Simulated remaining becomes 35 - 16 = 19. 19 - 8 = 11 < 15 -> must WAIT!
    q = _make_quota_state(
        provider="codex", pool="chatgpt-plus", remaining_percent=35.0, reset_at=reset
    )
    jobs = [_job(f"j{i}", created_at=_NOW - timedelta(minutes=10 - i)) for i in range(3)]

    decisions = schedule(
        now=_NOW,
        queued=jobs,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q],
    )
    # N7: the simulated charges that crossed the red line request a fresh safe
    # probe before the third job is refused, so the denial parks as PROBE_PENDING
    # instead of NO_CAPACITY.
    assert len(decisions) == 4
    assert isinstance(decisions[0], ProbeDecision)
    assert decisions[0].harness == "codex"
    assert isinstance(decisions[1], DispatchDecision)
    assert isinstance(decisions[2], DispatchDecision)
    assert isinstance(decisions[3], WaitDecision)
    assert decisions[3].reason == WaitingReason.PROBE_PENDING.value


def test_schedule_respects_running_counts() -> None:
    """Covers: running counts per pool enforce max_concurrent."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("chatgpt-plus", [("codex", 1.0)], max_concurrent=1)
    policy = _make_policy({"chatgpt-plus": pool})
    reset = (_NOW + timedelta(hours=2)).isoformat()
    q = _make_quota_state(
        provider="codex", pool="chatgpt-plus", remaining_percent=100.0, reset_at=reset
    )
    job = _job("j1")

    # When 1 job is already running on chatgpt-plus, slot is full
    decisions = schedule(
        now=_NOW,
        queued=[job],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q],
        running_counts={"chatgpt-plus": 1},
    )
    assert len(decisions) == 1
    assert isinstance(decisions[0], WaitDecision)
    assert decisions[0].reason == WaitingReason.CONCURRENCY.value


def test_wait_eta_picks_min_from_exact_or_parsed_decisions() -> None:
    """Covers: wait ETA picks minimum reset ETA over posture-valid decisions."""
    c1 = _cand("codex", "gpt-5.6-sol")
    c2 = _cand("opencode", "claude-sonnet")
    snapshot = _make_snapshot(((c1,), (c2,)))
    pool1 = _make_pool_plan("codex-pool", [("codex", 1.0)])
    pool2 = _make_pool_plan("opencode-pool", [("opencode", 1.0)])
    policy = _make_policy({"codex-pool": pool1, "opencode-pool": pool2})

    eta1 = _NOW + timedelta(hours=3)
    eta2 = _NOW + timedelta(hours=1)
    q1 = _make_quota_state(
        provider="codex", pool="codex-pool", remaining_percent=0.0, reset_at=eta1.isoformat()
    )
    q2 = _make_quota_state(
        provider="opencode", pool="opencode-pool", remaining_percent=0.0, reset_at=eta2.isoformat()
    )

    job = _job("j_eta")
    decisions = schedule(
        now=_NOW,
        queued=[job],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[q1, q2],
    )
    assert len(decisions) == 1
    d = decisions[0]
    assert isinstance(d, WaitDecision)
    assert d.reason == WaitingReason.NO_CAPACITY.value
    # Minimum ETA (1 hour from c2) is picked
    assert d.eta == eta2
    assert d.candidate == c2


def _running_job(job_id: str, repo: str = "/tmp/repo") -> Job:
    return replace(
        _job(job_id, repo=repo),
        state=JobState.RUNNING,
        waiting_reason=None,
        current_run_id=f"run_{job_id}",
    )


def _global_quota(pool: str, provider: str) -> QuotaState:
    return _make_quota_state(
        provider=provider,
        pool=pool,
        remaining_percent=100.0,
        reset_at=(_NOW + timedelta(hours=3)).isoformat(),
    )


def test_schedule_global_ceiling_blocks_when_full() -> None:
    """Covers: global aggregate ceiling: at 15 RUNNING the
    next queued job WAITs with CONCURRENCY, counting jobs even without pool
    reservation rows.
    """
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    policy = _make_policy({"chatgpt-plus": _make_pool_plan("chatgpt-plus", [("codex", 1.0)])})
    running = [_running_job(f"run_{i}") for i in range(15)]

    decisions = schedule(
        now=_NOW,
        queued=[_job("q1")],
        running=running,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[_global_quota("chatgpt-plus", "codex")],
        global_slot_limit=15,
    )
    assert len(decisions) == 1
    assert isinstance(decisions[0], WaitDecision)
    assert decisions[0].reason == WaitingReason.CONCURRENCY.value
    assert decisions[0].details.get("global_running") == 15
    assert decisions[0].details.get("limit") == 15


def test_schedule_global_ceiling_admits_at_most_one_from_last_slot() -> None:
    """Covers: at 14 RUNNING with ceiling 15, exactly one of
    two queued jobs begins and the second waits (simulated same-tick start).
    """
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    policy = _make_policy({"chatgpt-plus": _make_pool_plan("chatgpt-plus", [("codex", 1.0)])})
    running = [_running_job(f"run_{i}") for i in range(14)]
    queued = [
        _job("q_old", created_at=_NOW - timedelta(minutes=2)),
        _job("q_new", created_at=_NOW - timedelta(minutes=1)),
    ]

    decisions = schedule(
        now=_NOW,
        queued=queued,
        running=running,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[_global_quota("chatgpt-plus", "codex")],
        global_slot_limit=15,
    )
    dispatches = [d for d in decisions if isinstance(d, DispatchDecision)]
    waits = [d for d in decisions if isinstance(d, WaitDecision)]
    assert len(dispatches) == 1
    assert dispatches[0].job.job_id == "q_old"
    assert len(waits) == 1
    assert waits[0].reason == WaitingReason.CONCURRENCY.value
    assert waits[0].details.get("global_running") == 15


def test_schedule_global_ceiling_spans_distinct_pools() -> None:
    """Covers: two queued jobs bound for distinct pools with
    spare per-pool capacity still share one global ceiling.
    """
    c_g1 = _cand("codex", "gpt-5.6-sol")
    c_g2 = _cand("opencode", "gpt-5.6-sonnet")
    snapshot = _make_snapshot(((c_g1,), (c_g2,)))
    policy = _make_policy({
        "chatgpt-plus": _make_pool_plan("chatgpt-plus", [("codex", 1.0)]),
        "opencode-go": _make_pool_plan("opencode-go", [("opencode", 1.0)]),
    })
    queued = [
        _job("j_codex", created_at=_NOW - timedelta(minutes=2)),
        _job("j_open", created_at=_NOW - timedelta(minutes=1)),
    ]

    decisions = schedule(
        now=_NOW,
        queued=queued,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[
            _global_quota("chatgpt-plus", "codex"),
            _global_quota("opencode-go", "opencode"),
        ],
        global_slot_limit=1,
    )
    dispatches = [d for d in decisions if isinstance(d, DispatchDecision)]
    waits = [d for d in decisions if isinstance(d, WaitDecision)]
    assert len(dispatches) == 1
    assert len(waits) == 1
    # Denied by the shared global ceiling, not by pool exhaustion.
    assert waits[0].reason == WaitingReason.CONCURRENCY.value


def test_schedule_optional_task_ceiling_waits_and_admits_after_it_clears() -> None:
    """Covers: ADR-0118 (a set task ceiling waits; no running job is refused)."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    policy = _make_policy({"chatgpt-plus": _make_pool_plan("chatgpt-plus", [("codex", 1.0)])})
    running = [_running_job("run_0")]
    queued = [
        _job("q_old", created_at=_NOW - timedelta(minutes=2)),
        _job("q_new", created_at=_NOW - timedelta(minutes=1)),
    ]

    blocked = schedule(
        now=_NOW,
        queued=queued,
        running=running,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[_global_quota("chatgpt-plus", "codex")],
        max_concurrent_tasks=1,
    )
    waits = [d for d in blocked if isinstance(d, WaitDecision)]
    assert not [d for d in blocked if isinstance(d, DispatchDecision)]
    assert len(waits) == 2
    assert all(w.reason == WaitingReason.CEILING.value for w in waits)
    assert all(w.details["ceiling"] == "max_concurrent_tasks" for w in waits)
    assert all(w.details["limit"] == 1 for w in waits)

    # The same queue dispatches once nothing is running: the wait never
    # turned the jobs into refusals.
    after = schedule(
        now=_NOW,
        queued=queued,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[_global_quota("chatgpt-plus", "codex")],
        max_concurrent_tasks=1,
    )
    dispatches = [d for d in after if isinstance(d, DispatchDecision)]
    waits = [d for d in after if isinstance(d, WaitDecision)]
    assert [d.job.job_id for d in dispatches] == ["q_old"]
    assert [w.job.job_id for w in waits] == ["q_new"]


def test_schedule_optional_project_ceiling_is_per_project() -> None:
    """Covers: ADR-0118 (a same-project job waits; another project still starts)."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    policy = _make_policy({"chatgpt-plus": _make_pool_plan("chatgpt-plus", [("codex", 1.0)])})
    queued = [
        _job("same_old", repo="/tmp/a", created_at=_NOW - timedelta(minutes=3)),
        _job("same_new", repo="/tmp/a", created_at=_NOW - timedelta(minutes=2)),
        _job("other", repo="/tmp/b", created_at=_NOW - timedelta(minutes=1)),
    ]

    decisions = schedule(
        now=_NOW,
        queued=queued,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[_global_quota("chatgpt-plus", "codex")],
        max_worker_sessions_per_project=1,
    )
    dispatches = [d for d in decisions if isinstance(d, DispatchDecision)]
    waits = [d for d in decisions if isinstance(d, WaitDecision)]
    assert [d.job.job_id for d in dispatches] == ["same_old", "other"]
    assert [w.job.job_id for w in waits] == ["same_new"]
    assert waits[0].reason == WaitingReason.CEILING.value
    assert waits[0].details["ceiling"] == "max_worker_sessions_per_project"
    assert waits[0].details["project"] == "/tmp/a"
    assert waits[0].details["limit"] == 1


def test_schedule_optional_ceilings_unset_impose_no_count() -> None:
    """Covers: ADR-0118 (the default, ``None``, changes nothing)."""
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("chatgpt-plus", [("codex", 1.0)], red_line_pct=0.0)
    policy = _make_policy({"chatgpt-plus": pool})
    running = [_running_job("run_0")] * 3
    jobs = [
        _job(f"j{i}", repo="/tmp/a", created_at=_NOW - timedelta(minutes=10 - i))
        for i in range(3)
    ]

    decisions = schedule(
        now=_NOW,
        queued=jobs,
        running=running,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[_global_quota("chatgpt-plus", "codex")],
        max_concurrent_tasks=None,
        max_worker_sessions_per_project=None,
    )
    assert all(isinstance(d, DispatchDecision) for d in decisions)
    assert len(decisions) == 3


def test_schedule_global_ceiling_absent_is_unbounded() -> None:
    """Covers: pure scheduler leaves the global gate off when
    no ceiling is supplied (backward-compatible per-pool-only behaviour).
    """
    c1 = _cand("codex", "gpt-5.6-sol")
    snapshot = _make_snapshot(((c1,),))
    pool = _make_pool_plan("chatgpt-plus", [("codex", 1.0)], red_line_pct=0.0)
    policy = _make_policy({"chatgpt-plus": pool})
    jobs = [_job(f"j{i}", created_at=_NOW - timedelta(minutes=10 - i)) for i in range(3)]

    decisions = schedule(
        now=_NOW,
        queued=jobs,
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[_global_quota("chatgpt-plus", "codex")],
        global_slot_limit=None,
    )
    assert all(isinstance(d, DispatchDecision) for d in decisions)
    assert len(decisions) == 3





def test_stale_candidate_skip_is_named_on_the_dispatch_decision() -> None:
    """Item 5: using the next candidate must not hide a stale exclusion."""
    c_stale = _cand("codex", "gpt-5.6-sol")
    c_fresh = _cand("opencode", "opencode-go/deepseek-v4-flash")
    snapshot = _make_snapshot(((c_stale, c_fresh),))
    codex_pool = _make_pool_plan(
        "chatgpt-plus", [("codex", 1.0)], overage_possible=True
    )
    opencode_pool = _make_pool_plan("opencode-go", [("opencode", 1.0)])
    policy = _make_policy(
        {"chatgpt-plus": codex_pool, "opencode-go": opencode_pool}
    )
    reset_at = (_NOW + timedelta(hours=2)).isoformat()
    stale = _make_quota_state(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=80.0,
        reset_at=reset_at,
    )
    fresh = _make_quota_state(
        provider="opencode",
        pool="opencode-go",
        remaining_percent=80.0,
        reset_at=reset_at,
        freshness="FRESH",
    )

    decisions = schedule(
        now=_NOW,
        queued=[_job("j1")],
        routing_snapshot=snapshot,
        policy=policy,
        quota_states=[stale, fresh],
    )

    dispatched = [d for d in decisions if isinstance(d, DispatchDecision)]
    assert len(dispatched) == 1
    assert dispatched[0].candidate == c_fresh
    assert dispatched[0].skipped_candidates == (
        {
            "provider": "codex",
            "model": "gpt-5.6-sol",
            "reason": "QUOTA_EVIDENCE_REQUIRED",
            "pool_id": "chatgpt-plus",
            "binding_window": "5h",
            "evidence_state": "stale",
            "needs_probe": True,
            "probe_harness": "codex",
        },
    )


# ---------------------------------------------------------------------------
# --- folded from tests/test_h47_resume_completion.py (H47) ---
# ---------------------------------------------------------------------------

PROBE_TASK = "H47 resume probe"


T0 = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "h47@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "H47"], cwd=path, check=True)
    (path / "README.md").write_text("# h47\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=path, check=True, capture_output=True
    )
    return path


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _seed_run(
    db: Database,
    repo: Path,
    run_id: str,
    status: RunStatus,
    *,
    with_contracts: bool = False,
) -> Run:
    config = resolve_run_config(
        task=PROBE_TASK,
        target_repo=repo,
        manual_tier=Tier.T1,
        routing_mode="manual",
        gate_command="true",
    )
    routing_json: str | None = None
    control_json: str | None = None
    control_digest: str | None = None
    if with_contracts:
        from saberops.control_plane import (
            freeze_control_plane_policy,
            load_control_plane_policy,
        )
        from saberops.routing_config import load_effective_routing, snapshot_to_payload

        created = current_iso_timestamp()
        routing_json = json.dumps(snapshot_to_payload(load_effective_routing(), created))
        frozen_control = freeze_control_plane_policy(load_control_plane_policy())
        control_json = frozen_control.as_json()
        control_digest = frozen_control.digest
    run = Run(
        id=run_id,
        task=PROBE_TASK,
        target_repo=str(repo),
        base_commit=_head(repo),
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
    return run


def _failed_job(db: Database, repo: Path, run_id: str) -> str:
    """A FAILED job whose one run is ``run_id`` (the ordinary dispatch chain)."""
    submitted = submit_job(db, repo=repo, goal=PROBE_TASK)
    job_id = submitted.job.job_id
    mark_dispatched(db, job_id, run_id)
    reconcile_transition(db, job_id, to=JobState.FAILED, failure_reason="RUN_FAILED")
    return job_id


def _stub_launch(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    launches: list[str] = []
    monkeypatch.setattr(
        RunSupervisor, "_launch", lambda self, run_id, config: launches.append(run_id)
    )
    return launches


def _commit_candidate(db: Database, repo: Path, run_id: str) -> str:
    candidate = _head(repo)
    db.create_attempt(
        Attempt(
            id=f"{run_id}-a1",
            run_id=run_id,
            attempt_number=1,
            provider="codex",
            model="h47-model",
            worktree_path=str(repo),
            branch_name="main",
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate,
            created_at=current_iso_timestamp(),
        )
    )
    return candidate


@pytest.mark.parametrize("from_", ["scratch", "last_candidate"])
def test_resume_stamps_the_dispatching_job_on_the_successor_run(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, from_: str
) -> None:
    repo = _git_repo(isolated / f"link-{from_}")
    db = Database(isolated / f"link-{from_}.db")
    _seed_run(db, repo, "run_link_src", RunStatus.FAILED, with_contracts=True)
    if from_ == "last_candidate":
        _commit_candidate(db, repo, "run_link_src")
    job_id = _failed_job(db, repo, "run_link_src")
    _stub_launch(monkeypatch)

    payload = OrchestratorService(db=db).resume_job(job_id, from_=from_)

    successor = db.get_run(payload["run_id"])
    assert successor is not None
    assert successor.job_id == job_id
    job = get_job(db, job_id)
    assert job is not None and job.current_run_id == payload["run_id"]


def _scheduler_inputs(db: Database) -> tuple[Any, Any]:
    record_owner_quota(
        db, "codex", "chatgpt-plus", 100.0, None, source="OWNER", now=T0
    )
    routes = _make_routes(((_make_candidate("codex", "gpt-5"),),))
    policy = _h47__make_policy(posture_now=T0)
    return routes, policy


@pytest.mark.parametrize("from_", ["scratch", "last_candidate"])
def test_completed_resumed_run_advances_its_job_and_the_next_tick_dispatches(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, from_: str
) -> None:
    repo = _git_repo(isolated / f"finish-{from_}")
    db = Database(isolated / f"finish-{from_}.db")
    _seed_run(db, repo, "run_finish_src", RunStatus.FAILED, with_contracts=True)
    if from_ == "last_candidate":
        _commit_candidate(db, repo, "run_finish_src")
    job_id = _failed_job(db, repo, "run_finish_src")
    _stub_launch(monkeypatch)

    payload = OrchestratorService(db=db).resume_job(job_id, from_=from_)
    successor = payload["run_id"]
    # The resumed run ends without ever holding a capacity reservation.
    db.update_run(
        successor,
        RunStatus.COMPLETED,
        completed_at=current_iso_timestamp(),
        result_summary="resumed candidate completed",
    )
    queued = submit_job(db, repo=repo, goal="independent queued work").job.job_id

    routes, policy = _scheduler_inputs(db)
    lease = acquire_lease(db, "h47_finish", ttl_seconds=300.0, now=T0)
    assert lease is not None
    launched: list[str] = []

    result = scheduler_tick(
        db,
        lease,
        now=T0,
        routes=routes,
        policy=policy,
        run_launcher=lambda job, decision, run_id: launched.append(job.job_id),
        probes={},
        clock_fn=lambda: T0,
    )

    assert result.reason != "legacy_running_without_reservation"
    assert result.legacy_running_jobs == ()
    finished = get_job(db, job_id)
    assert finished is not None and finished.state is JobState.SUCCEEDED
    assert queued in launched


def test_one_stuck_legacy_job_does_not_stop_other_dispatch(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _git_repo(isolated / "legacy-repo")
    db = Database(isolated / "legacy.db")
    _seed_run(db, repo, "run_legacy_src", RunStatus.FAILED)
    job_id = _failed_job(db, repo, "run_legacy_src")
    _stub_launch(monkeypatch)
    successor = OrchestratorService(db=db).resume_job(job_id, from_="scratch")["run_id"]
    # The exact stuck shape from H37: the job stayed RUNNING while its current
    # run is terminal and nothing reserved capacity for it.
    db.update_run(successor, RunStatus.FAILED, completed_at=current_iso_timestamp())
    queued = submit_job(db, repo=repo, goal="independent queued work").job.job_id

    routes, policy = _scheduler_inputs(db)
    lease = acquire_lease(db, "h47_legacy", ttl_seconds=300.0, now=T0)
    assert lease is not None
    launched: list[str] = []

    result = scheduler_tick(
        db,
        lease,
        now=T0,
        routes=routes,
        policy=policy,
        run_launcher=lambda job, decision, run_id: launched.append(job.job_id),
        probes={},
        clock_fn=lambda: T0,
    )

    assert result.legacy_running_jobs == ()
    assert result.dispatched >= 1
    assert queued in launched


def test_pending_run_without_attempt_can_be_cancelled(isolated: Path) -> None:
    repo = _git_repo(isolated / "cancel-repo")
    db = Database(isolated / "cancel.db")
    _seed_run(db, repo, "run_pending_shape", RunStatus.PENDING)
    job_id = submit_job(db, repo=repo, goal=PROBE_TASK).job.job_id
    mark_dispatched(db, job_id, "run_pending_shape")
    # The launch never produced an attempt, and its owner is already released.
    owner = db.claim_execution_owner(
        "run_pending_shape", identity=ProcessIdentity.for_self()
    )
    assert db.release_execution_owner(
        "run_pending_shape",
        owner_id=owner.owner_id,
        generation=owner.generation,
    )
    assert db.get_attempts_for_run("run_pending_shape") == []

    result = cancel_job(
        db, job_id, run_canceller=RunSupervisor(db=db).cancel
    )

    assert result.cancelled is True
    assert result.job.state is JobState.CANCELLED
    run = db.get_run("run_pending_shape")
    assert run is not None and run.status is RunStatus.FAILED


# ---------------------------------------------------------------------------
# --- folded from tests/test_h54_scheduler_resilience.py (H54) ---
# ---------------------------------------------------------------------------

_h54_T0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)


def _h54_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "h54@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "H54"], cwd=path, check=True)
    (path / "README.md").write_text("# h54\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=path, check=True, capture_output=True
    )
    return path


def _pending_run(repo: Path, run_id: str) -> Run:
    return Run(
        id=run_id,
        task="H54 launch probe",
        target_repo=str(repo),
        base_commit="abc1234",
        tier=Tier.T1,
        training_allowed=True,
        gate_command="true",
        status=RunStatus.PENDING,
        created_at=current_iso_timestamp(),
    )


def _h54_scheduler_inputs(db: Database) -> tuple[Any, Any]:
    record_owner_quota(db, "codex", "chatgpt-plus", 100.0, None, source="OWNER", now=_h54_T0)
    routes = _make_routes(((_make_candidate("codex", "gpt-5"),),))
    policy = _loop_make_policy(posture_now=_h54_T0)
    return routes, policy


def _reservation_states(db: Database, run_id: str) -> list[str]:
    with owner_connection(db) as conn:
        rows = conn.execute(
            "SELECT state FROM capacity_reservations WHERE run_id = ?", (run_id,)
        ).fetchall()
    return [str(row["state"]) for row in rows]


def test_failed_launch_names_its_reason_and_the_next_tick_runs_other_jobs(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _h54_git_repo(isolated / "failed-launch-repo")
    db = Database(isolated / "failed-launch.db")
    bad = submit_job(db, repo=repo, goal="launch fails").job.job_id
    routes, policy = _h54_scheduler_inputs(db)
    lease = acquire_lease(db, "h54_launch", ttl_seconds=300.0, now=_h54_T0)
    assert lease is not None

    def failing_launcher(job: Any, decision: Any, run_id: str) -> None:
        db.create_run(_pending_run(repo, run_id))
        raise RuntimeError("target repository has uncommitted changes")

    first = scheduler_tick(
        db,
        lease,
        now=_h54_T0,
        routes=routes,
        policy=policy,
        run_launcher=failing_launcher,
        probes={},
        clock_fn=lambda: _h54_T0,
    )
    assert first.ran is True
    still_running = get_job(db, bad)
    assert still_running is not None and still_running.state is JobState.RUNNING
    bad_run = db.get_run(still_running.current_run_id or "")
    assert bad_run is not None and bad_run.status is RunStatus.PENDING
    recorded = db.get_events_by_type(bad_run.id, LAUNCH_FAILED_EVENT)
    assert recorded and "uncommitted changes" in str(recorded[-1].payload)

    # Independent work submitted after the failure still dispatches on the
    # next tick, and the failed launch is named instead of stopping the store.
    good = submit_job(db, repo=repo, goal="independent work").job.job_id
    launched: list[str] = []
    second = scheduler_tick(
        db,
        lease,
        now=_h54_T0,
        routes=routes,
        policy=policy,
        run_launcher=lambda job, decision, run_id: launched.append(job.job_id),
        probes={},
        clock_fn=lambda: _h54_T0,
    )

    assert second.ran is True
    assert second.reason != "legacy_running_without_reservation"
    failed = get_job(db, bad)
    assert failed is not None and failed.state is JobState.FAILED
    assert failed.failure_reason == "LAUNCH_FAILED"
    settled_run = db.get_run(bad_run.id)
    assert settled_run is not None and settled_run.status is RunStatus.FAILED
    assert "uncommitted changes" in (settled_run.result_summary or "")
    assert "Owner action:" in (settled_run.result_summary or "")
    assert _reservation_states(db, bad_run.id) == ["RELEASED"]
    assert any(change.job_id == bad for change in second.reconciled_changes)
    assert good in launched

    from saberops.cli import handle_job_get

    assert handle_job_get(Namespace(job_id=bad, db=str(db.db_path), json=False)) == 0
    shown = capsys.readouterr().out
    assert "uncommitted changes" in shown
    assert "Owner action:" in shown


def test_unreserved_pending_run_does_not_stop_the_scheduler(isolated: Path) -> None:
    """The exact H37 shape: RUNNING job, PENDING current run, no reservation."""
    repo = _h54_git_repo(isolated / "legacy-pending-repo")
    db = Database(isolated / "legacy-pending.db")
    stuck = submit_job(db, repo=repo, goal="stuck pending run").job.job_id
    run_id = "run_legacy_pending"
    db.create_run(_pending_run(repo, run_id))
    mark_dispatched(db, stuck, run_id)
    good = submit_job(db, repo=repo, goal="independent work").job.job_id
    routes, policy = _h54_scheduler_inputs(db)
    lease = acquire_lease(db, "h54_legacy", ttl_seconds=300.0, now=_h54_T0)
    assert lease is not None
    launched: list[str] = []

    result = scheduler_tick(
        db,
        lease,
        now=_h54_T0,
        routes=routes,
        policy=policy,
        run_launcher=lambda job, decision, run_id: launched.append(job.job_id),
        probes={},
        clock_fn=lambda: _h54_T0,
    )

    assert result.ran is True
    assert result.reason != "legacy_running_without_reservation"
    failed = get_job(db, stuck)
    assert failed is not None and failed.state is JobState.FAILED
    assert failed.failure_reason == "LAUNCH_FAILED"
    settled = db.get_run(run_id)
    assert settled is not None and settled.status is RunStatus.FAILED
    assert "never produced a live execution owner" in (settled.result_summary or "")
    assert "Owner action:" in (settled.result_summary or "")
    assert good in launched


def test_scheduler_loop_keeps_polling_through_a_resumable_hold(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(isolated / "loop-hold.db")
    calls: list[str] = []
    stop = threading.Event()

    def fake_tick(*args: Any, **kwargs: Any) -> TickResult:
        calls.append("tick")
        if len(calls) == 1:
            return TickResult(
                ran=False,
                reason="legacy_running_without_reservation",
                legacy_running_jobs=("job_stuck",),
            )
        stop.set()
        return TickResult(ran=True)

    monkeypatch.setattr(loop, "scheduler_tick", fake_tick)

    result = run_scheduler_loop(
        db, tick_interval=0.01, stop_event=stop, holder_id="h54_loop_hold"
    )

    assert len(calls) == 2
    assert result is not None and result.ran is True
    status = read_scheduler_status(db)
    assert status["running"] is False
    assert status["last_outcome"] == "ok"
    assert status["last_error"] is None


def test_status_sees_a_live_holder_across_a_lease_renewal(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """N16: a just-started scheduler is not "not running" during a renewal."""
    db = Database(isolated / "renewal.db")
    now = datetime.now(UTC)
    holder = "process:" + json.dumps(ProcessIdentity.for_self().to_dict())
    lease = acquire_lease(db, holder, ttl_seconds=30.0, now=now - timedelta(seconds=32))
    assert lease is not None

    assert loop.scheduler_alive(db) is True
    status = read_scheduler_status(db)
    assert status["running"] is True

    assert handle_scheduler_status(Namespace(db=str(db.db_path), json=False)) == 0
    assert "Scheduler  : running" in capsys.readouterr().out


def test_a_provably_dead_holder_is_not_running_even_inside_the_grace(isolated: Path) -> None:
    db = Database(isolated / "dead-holder.db")
    now = datetime.now(UTC)
    dead = ProcessIdentity(
        host=ProcessIdentity.for_self().host,
        boot_id="00000000-0000-0000-0000-000000000000",
        pid=2147483646,
        start_ticks=None,
        session_id=None,
        process_group_id=None,
    )
    lease = acquire_lease(
        db,
        "process:" + json.dumps(dead.to_dict()),
        ttl_seconds=30.0,
        now=now - timedelta(seconds=32),
    )
    assert lease is not None

    assert loop.scheduler_alive(db) is False
    assert read_scheduler_status(db)["running"] is False


def test_status_reports_a_starting_helper_instead_of_not_running(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """N16: the MCP turn-on's startup window is visible, not "not running"."""
    db = Database(isolated / "starting.db")
    lock_path = Path(str(db.db_path) + ".scheduler.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        status = read_scheduler_status(db)
        assert status["starting"] is True
        assert status["running"] is False

        assert handle_scheduler_status(Namespace(db=str(db.db_path), json=False)) == 0
        assert "Scheduler  : starting" in capsys.readouterr().out


def test_scheduler_status_reports_a_stopped_scheduler_and_its_last_error(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = Database(isolated / "status.db")

    def fatal_tick(*args: Any, **kwargs: Any) -> TickResult:
        return TickResult(ran=False, reason="ledger_read_error")

    monkeypatch.setattr(loop, "scheduler_tick", fatal_tick)
    result = run_scheduler_loop(db, tick_interval=0.01, holder_id="h54_status")

    assert result is not None and result.reason == "ledger_read_error"
    status = read_scheduler_status(db)
    assert status["running"] is False
    assert status["last_outcome"] == "ledger_read_error"
    assert status["last_error"] == "ledger_read_error"
    assert status["last_tick_at"] is not None
    assert status["stopped_at"] is not None

    assert handle_scheduler_status(Namespace(db=str(db.db_path), json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["running"] is False
    assert payload["last_error"] == "ledger_read_error"

    assert handle_scheduler_status(Namespace(db=str(db.db_path), json=False)) == 0
    text = capsys.readouterr().out
    assert "not running" in text
    assert "ledger_read_error" in text


# ---------------------------------------------------------------------------
# --- folded from tests/test_h64_launch_failure.py (H64) ---
# ---------------------------------------------------------------------------

_h64_T0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)


def _h64_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "h64@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "H64"], cwd=path, check=True)
    (path / "README.md").write_text("# h64\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=path, check=True, capture_output=True
    )
    return path


def _h64_scheduler_inputs(db: Database) -> tuple[Any, Any]:
    record_owner_quota(db, "codex", "chatgpt-plus", 100.0, None, source="OWNER", now=_h64_T0)
    routes = _make_routes(((_make_candidate("codex", "gpt-5"),),))
    policy = _loop_make_policy(posture_now=_h64_T0)
    return routes, policy


def _h64_pending_run(repo: Path, run_id: str) -> Run:
    config = RunConfig(task="H64 launch probe", target_repo=str(repo), gate_command="true")
    return Run(
        id=run_id,
        task="H64 launch probe",
        target_repo=str(repo),
        base_commit="abc1234",
        tier=Tier.T1,
        training_allowed=True,
        gate_command="true",
        status=RunStatus.PENDING,
        created_at=current_iso_timestamp(),
        config_json=json.dumps(config.as_dict()),
    )


def test_submit_into_a_dirty_repo_names_the_entries_and_the_fix(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _h64_git_repo(isolated / "dirty-repo")
    (repo / ".mcp.json").write_text("{}\n", encoding="utf-8")
    db = Database(isolated / "dirty.db")

    with pytest.raises(DirtyRepositoryError) as caught:
        submit_job(db, repo=repo, goal="must not queue on a dirty tree")
    message = str(caught.value)
    assert ".mcp.json" in message
    assert "Commit, stash, or remove" in message
    assert "never runs a job on a dirty tree" in message

    # Nothing was queued: a submit that cannot start a run leaves no residue.
    assert get_job(db, "anything") is None
    with db._get_connection() as conn:
        rows = conn.execute("SELECT job_id FROM jobs").fetchall()
    assert rows == []

    # The owner CLI prints the same explanation instead of "Invalid job".
    from saberops.cli import main

    code = main(
        ["job", "submit", "--repo", str(repo), "--goal", "explained", "--db", str(db.db_path)]
    )
    assert code == 2
    stderr = capsys.readouterr().err
    assert ".mcp.json" in stderr
    assert "Commit, stash, or remove" in stderr


def test_the_owner_records_a_failed_detached_launch_and_the_next_tick_ends_the_job(
    isolated: Path,
) -> None:
    repo = _h64_git_repo(isolated / "launch-repo")
    set_project_gate_command(repo, "true")
    db = Database(isolated / "launch.db")
    job_id = submit_job(db, repo=repo, goal="launch on a dirty tree").job.job_id

    # The tree changes after the submit and before the launch, which is exactly
    # what a connect (or the owner) can do between the two.
    (repo / ".mcp.json").write_text("{}\n", encoding="utf-8")

    run = _h64_pending_run(repo, "run_h64_dirty")
    db.create_run(run)
    mark_dispatched(db, job_id, run.id)
    routes, policy = _h64_scheduler_inputs(db)
    lease = acquire_lease(db, "h64_launch", ttl_seconds=300.0, now=_h64_T0)
    assert lease is not None

    # The detached owner is this CLI entry; it fails at its clean-tree gate
    # before it adopts the PENDING run, and records the real cause on the run.
    from saberops.cli import handle_run

    assert handle_run(Namespace(run_id=run.id, db=str(db.db_path))) == 1
    still_pending = db.get_run(run.id)
    assert still_pending is not None and still_pending.status is RunStatus.PENDING
    recorded = db.get_events_by_type(run.id, LAUNCH_FAILED_EVENT)
    assert recorded and "uncommitted or untracked changes" in str(recorded[-1].payload)

    # One tick settles the abandoned launch with that exact cause.
    result = scheduler_tick(
        db, lease, now=_h64_T0, routes=routes, policy=policy, probes={}, clock_fn=lambda: _h64_T0
    )
    assert result.ran is True
    failed_job = get_job(db, job_id)
    assert failed_job is not None and failed_job.state is JobState.FAILED
    assert failed_job.failure_reason == "LAUNCH_FAILED"
    settled = db.get_run(run.id)
    assert settled is not None and settled.status is RunStatus.FAILED
    summary = settled.result_summary or ""
    assert "uncommitted or untracked changes" in summary
    assert "Owner action: fix the reported cause, then resubmit the job." in summary
    assert any(change.job_id == job_id for change in result.reconciled_changes)


class _ProjectClaudeRunner:
    """Writes the project ``.mcp.json`` the real ``claude mcp add`` writes."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: Any, cwd: Path | None) -> subprocess.CompletedProcess[str]:
        args = list(argv)
        self.calls.append(args)
        if args[:3] == ["claude", "mcp", "add"] and cwd is not None:
            (cwd / ".mcp.json").write_text(
                '{"mcpServers": {"saberops": {"command": "/opt/orch"}}}\n',
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(args, 0, "", "")


def test_a_project_connect_keeps_the_run_target_tree_clean(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _h64_git_repo(tmp_path / "connect-repo")
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text("# owner local ignore\n.notes\n", encoding="utf-8")
    monkeypatch.setattr(agent_connect, "orch_command", lambda: "/opt/orch")
    runner = _ProjectClaudeRunner()

    result = connect("claude", project=repo, skill=True, runner=runner)
    assert result.ok, result.message
    assert (repo / ".mcp.json").is_file()
    assert (repo / ".claude" / "skills" / "saberops" / "SKILL.md").is_file()
    assert GitManager.is_clean(repo), subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True
    ).stdout

    entries = read_project_excludes(repo)
    assert "/.mcp.json" in entries
    assert "/.claude/skills/saberops/SKILL.md" in entries
    text = exclude.read_text(encoding="utf-8")
    assert PROJECT_EXCLUDE_BEGIN in text
    assert "# owner local ignore" in text and ".notes" in text  # never rewritten away
    assert "git add -f" in result.message and ".git/info/exclude" in result.message

    # A disconnect removes what it wrote and leaves the tree clean as well.
    assert disconnect("claude", project=repo, runner=runner).ok
    assert not (repo / ".claude" / "skills" / "saberops").exists()
    assert GitManager.is_clean(repo)

    # The JSON agent's own config and timestamped backup are covered too.  An
    # untracked config from an earlier connect is repaired by reconnecting.
    (repo / "opencode.json").write_text('{"mcp": {"other": {"type": "local"}}}\n')
    opened = connect("opencode", project=repo)
    assert opened.ok, opened.message
    assert (repo / "opencode.json").is_file()
    backups = list(repo.glob("opencode.json.bak-saberops-*"))
    assert backups
    assert GitManager.is_clean(repo), subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True
    ).stdout
    entries = read_project_excludes(repo)
    assert "/opencode.json" in entries
    assert all(f"/{item.relative_to(repo).as_posix()}" in entries for item in backups)
