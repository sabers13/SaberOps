"""Comprehensive tests for canonical admission and scoring policy.

All tests carry docstring `Covers: ...` and run purely in-process without I/O or network.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from saberops.capacity.admission import (
    admit,
    matches_model_family,
    reserve_pct,
    score,
)
from saberops.capacity.ledger import record_owner_quota
from saberops.capacity.store import owner_connection
from saberops.control_plane.plans import (
    PlanSet,
    PoolMember,
    PoolPlan,
    PostureRecord,
    Reserve,
    Window,
)
from saberops.control_plane.policy import (
    ControlPlanePolicy,
    ProviderPolicy,
    ProviderPolicyState,
)
from saberops.control_plane.posture import (
    POSTURE_ATTENDED_ONLY,
    POSTURE_EXPIRED,
    POSTURE_FORBIDDEN,
    POSTURE_METERED,
    POSTURE_UNVERIFIED,
)
from saberops.control_plane.quota_policy import (
    POOL_OFF,
    QUOTA_EVIDENCE_REQUIRED,
    QUOTA_EXCLUDED_UNTIL_RESET,
)
from saberops.db import Database
from saberops.dispatch import control_plane_decision
from saberops.jobs.models import JobRequirements, JobRole
from saberops.models import QuotaState, RoutingState, WorkerCandidate


def _make_candidate(
    provider: str = "codex",
    model: str = "gpt-5.6-sol",
    role: str | None = None,
) -> WorkerCandidate:
    c = WorkerCandidate(provider=provider, model=model)
    if role is not None:
        object.__setattr__(c, "role", role)
    return c


def _make_policy(
    *,
    postures: dict[str, PostureRecord] | None = None,
    pool_plans: dict[str, PoolPlan] | None = None,
    reserves: tuple[Reserve, ...] = (),
    provider_policies: dict[str, ProviderPolicy] | None = None,
) -> ControlPlanePolicy:
    plan_set = PlanSet(
        accounts={},
        pool_plans=pool_plans or {},
        postures=postures or {},
        reserves=reserves,
    )
    provs = provider_policies or {
        "codex": ProviderPolicy("codex", ProviderPolicyState.ALLOWED),
        "opencode": ProviderPolicy("opencode", ProviderPolicyState.ALLOWED),
        "anthropic": ProviderPolicy("anthropic", ProviderPolicyState.ALLOWED),
        "cline": ProviderPolicy("cline", ProviderPolicyState.ALLOWED),
    }
    return ControlPlanePolicy(
        provider_policies=provs,
        quota_pools={},
        content_hash="test-policy-hash",
        plans=plan_set,
    )


def test_admit_purity_and_determinism() -> None:
    """Covers: purity and determinism."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    candidate = _make_candidate()
    today_str = (now.date() - timedelta(days=5)).isoformat()
    postures = {
        "codex": PostureRecord(
            selector="codex",
            posture_class="A",
            ttl_days=30,
            verified_on=today_str,
        )
    }
    pool_plans = {
        "chatgpt-plus": PoolPlan(
            pool_id="chatgpt-plus",
            members=(PoolMember(route="codex", multiplier=1.0),),
            windows=(Window(id="5h"),),
            mode="STRICT",
            red_line_pct=15.0,
            overage_possible=False,
        )
    }
    policy = _make_policy(postures=postures, pool_plans=pool_plans)
    states = [
        QuotaState(
            provider="codex",
            pool="chatgpt-plus",
            remaining_percent=80.0,
            reset_at=(now + timedelta(hours=3)).isoformat(),
            routing_state=RoutingState.NORMAL,
            updated_at=now.isoformat(),
        )
    ]

    decisions = [
        admit(candidate, now=now, policy=policy, quota_states=states)
        for _ in range(5)
    ]
    first = decisions[0]
    assert first.admitted is True
    assert first.score is not None
    assert first.binding_window == "5h"
    for other in decisions[1:]:
        assert other == first


def test_admit_monotonicity_lower_capacity_never_admits_more() -> None:
    """Covers: parametric monotonicity."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    candidate = _make_candidate()
    postures = {
        "codex": PostureRecord(
            selector="codex",
            posture_class="A",
            ttl_days=30,
            verified_on="2026-10-01",
        )
    }
    pool_plans = {
        "chatgpt-plus": PoolPlan(
            pool_id="chatgpt-plus",
            members=(PoolMember(route="codex", multiplier=1.0),),
            windows=(Window(id="5h"),),
            mode="STRICT",
            red_line_pct=15.0,
            overage_possible=False,
        )
    }
    policy = _make_policy(postures=postures, pool_plans=pool_plans)

    capacities = [90.0, 50.0, 25.0, 20.0, 15.0, 10.0, 0.0]
    results: list[bool] = []
    for cap in capacities:
        states = [
            QuotaState(
                provider="codex",
                pool="chatgpt-plus",
                remaining_percent=cap,
                reset_at=(now + timedelta(hours=2)).isoformat(),
                routing_state=RoutingState.NORMAL,
                updated_at=now.isoformat(),
            )
        ]
        decision = admit(candidate, now=now, policy=policy, quota_states=states)
        results.append(decision.admitted)

    false_seen = False
    for res in results:
        if not res:
            false_seen = True
        if false_seen:
            assert res is False


def test_score_calculation_and_invalid_inputs_fail_closed() -> None:
    """Covers: score formula and fail closed."""
    res = score(
        remaining_pct=50.0,
        red_line_pct=15.0,
        reserve_pct=5.0,
        cost_estimate_pct=10.0,
        hours_to_reset=2.0,
    )
    assert res == pytest.approx(10.0)

    res_imminent = score(
        remaining_pct=50.0,
        red_line_pct=15.0,
        reserve_pct=5.0,
        cost_estimate_pct=10.0,
        hours_to_reset=0.1,
    )
    assert res_imminent == pytest.approx(80.0)

    with pytest.raises(ValueError, match="finite and non-NaN"):
        score(float("nan"), 15.0, 0.0, 5.0, 2.0)
    with pytest.raises(ValueError, match="finite and non-NaN"):
        score(50.0, 15.0, 0.0, 5.0, float("inf"))
    with pytest.raises(ValueError, match="non-negative"):
        score(50.0, 15.0, 0.0, 5.0, -1.0)


def test_admit_posture_fail_closed() -> None:
    """Covers: billing posture fail closed."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    cand = _make_candidate()
    fresh_state = QuotaState(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=80.0,
        reset_at=(now + timedelta(hours=3)).isoformat(),
        routing_state=RoutingState.NORMAL,
        updated_at=now.isoformat(),
    )
    object.__setattr__(fresh_state, "freshness", "FRESH")
    states = [fresh_state]

    # Case 1: Posture A with valid TTL -> admitted unattended
    p_a = _make_policy(
        postures={
            "codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01")
        }
    )
    d_a = admit(cand, now=now, policy=p_a, quota_states=states)
    assert d_a.admitted is True

    # Case 2: Posture B (ATTENDED_ONLY) -> denied unattended, admitted with explicit_override
    p_b = _make_policy(
        postures={
            "codex": PostureRecord("codex", "B", ttl_days=30, verified_on="2026-10-01")
        }
    )
    d_b_unattended = admit(cand, now=now, policy=p_b, quota_states=states, explicit_override=False)
    assert d_b_unattended.admitted is False
    assert d_b_unattended.reason == "POSTURE_ATTENDED_ONLY"
    d_b_attended = admit(cand, now=now, policy=p_b, quota_states=states, explicit_override=True)
    assert d_b_attended.admitted is True

    # Case 3: Posture D (METERED) -> denied unattended, admitted with explicit_override
    p_d = _make_policy(
        postures={
            "codex": PostureRecord("codex", "D", ttl_days=30, verified_on="2026-10-01")
        }
    )
    d_d_unattended = admit(cand, now=now, policy=p_d, quota_states=states, explicit_override=False)
    assert d_d_unattended.admitted is False
    assert d_d_unattended.reason == "POSTURE_METERED"
    d_d_attended = admit(cand, now=now, policy=p_d, quota_states=states, explicit_override=True)
    assert d_d_attended.admitted is True

    # Case 4: Posture X (FORBIDDEN) -> denied unattended AND denied with explicit_override
    p_x = _make_policy(
        postures={
            "codex": PostureRecord("codex", "X", ttl_days=30, verified_on="2026-10-01")
        }
    )
    res_x_1 = admit(cand, now=now, policy=p_x, quota_states=states, explicit_override=False).reason
    res_x_2 = admit(cand, now=now, policy=p_x, quota_states=states, explicit_override=True).reason
    assert res_x_1 == "POSTURE_FORBIDDEN"
    assert res_x_2 == "POSTURE_FORBIDDEN"

    # Case 5: Posture UNVERIFIED -> denied unattended AND with explicit_override
    p_unverified = _make_policy(
        postures={
            "codex": PostureRecord("codex", "A", ttl_days=30, verified_on=None)
        }
    )
    res_unv_1 = admit(
        cand, now=now, policy=p_unverified, quota_states=states, explicit_override=False
    ).reason
    res_unv_2 = admit(
        cand, now=now, policy=p_unverified, quota_states=states, explicit_override=True
    ).reason
    assert res_unv_1 == "POSTURE_UNVERIFIED"
    assert res_unv_2 == "POSTURE_UNVERIFIED"

    # Case 6: Posture EXPIRED -> denied unattended AND with explicit_override
    p_expired = _make_policy(
        postures={
            "codex": PostureRecord("codex", "A", ttl_days=10, verified_on="2026-09-01")
        }
    )
    res_exp_1 = admit(
        cand, now=now, policy=p_expired, quota_states=states, explicit_override=False
    ).reason
    res_exp_2 = admit(
        cand, now=now, policy=p_expired, quota_states=states, explicit_override=True
    ).reason
    assert res_exp_1 == "POSTURE_EXPIRED"
    assert res_exp_2 == "POSTURE_EXPIRED"


def test_admit_requirements_role_and_capabilities() -> None:
    """Covers: requirements check."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01")}
    )

    # Role mismatch: a check-required job cannot use a build candidate.
    cand_worker = _make_candidate(role="BUILD")
    req_check = JobRequirements(role=JobRole.CHECK)
    d_role = admit(cand_worker, now=now, policy=policy, requirements=req_check)
    assert d_role.admitted is False
    assert d_role.reason == "ROLE_MISMATCH"

    # Required capabilities satisfied / unsatisfied
    # Codex lacks Capability.RESUME
    cand = _make_candidate()
    req_resume = JobRequirements(
        role=JobRole.BUILD,
        required_capabilities=("resume",),
    )
    d_cap = admit(cand, now=now, policy=policy, requirements=req_resume)
    assert d_cap.admitted is False
    assert d_cap.reason == "REQUIRED_CAPABILITY_UNSUPPORTED"


def test_admit_model_family_include_and_exclude() -> None:
    """Covers: model family include and exclude."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    policy = _make_policy(
        postures={
            "codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01"),
            "opencode": PostureRecord("opencode", "A", ttl_days=30, verified_on="2026-10-01"),
        }
    )

    cand_codex = _make_candidate(provider="codex", model="gpt-5.6-sol")
    cand_opencode = _make_candidate(provider="opencode", model="opencode-go/deepseek-v4-pro")

    assert matches_model_family(cand_codex, "gpt") is True
    assert matches_model_family(cand_codex, "codex") is True
    assert matches_model_family(cand_codex, "deepseek") is False
    assert matches_model_family(cand_opencode, "deepseek") is True

    # Quota states for both
    s_codex = QuotaState(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=80.0,
        reset_at=(now + timedelta(hours=3)).isoformat(),
        routing_state=RoutingState.NORMAL,
        updated_at=now.isoformat(),
    )
    object.__setattr__(s_codex, "freshness", "FRESH")
    s_opencode = QuotaState(
        provider="opencode",
        pool="opencode-go",
        remaining_percent=80.0,
        reset_at=(now + timedelta(hours=3)).isoformat(),
        routing_state=RoutingState.NORMAL,
        updated_at=now.isoformat(),
    )
    object.__setattr__(s_opencode, "freshness", "FRESH")
    states = [s_codex, s_opencode]

    # model_family_include
    req_include = JobRequirements(role=JobRole.BUILD, model_family_include=("deepseek",))
    res_codex = admit(
        cand_codex, now=now, policy=policy, quota_states=states, requirements=req_include
    ).reason
    assert res_codex == "MODEL_FAMILY_NOT_INCLUDED"
    assert admit(
        cand_opencode, now=now, policy=policy, quota_states=states, requirements=req_include
    ).admitted is True

    # model_family_exclude
    req_exclude = JobRequirements(role=JobRole.BUILD, model_family_exclude=("gpt",))
    res_exclude = admit(
        cand_codex, now=now, policy=policy, quota_states=states, requirements=req_exclude
    ).reason
    assert res_exclude == "MODEL_FAMILY_EXCLUDED"
    assert admit(
        cand_opencode, now=now, policy=policy, quota_states=states, requirements=req_exclude
    ).admitted is True


def test_admit_pool_mode_off() -> None:
    """Covers: pool mode off."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    cand = _make_candidate()
    policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="codex", multiplier=1.0),),
                mode="OFF",
            )
        },
    )
    decision = admit(cand, now=now, policy=policy)
    assert decision.admitted is False
    assert decision.reason == POOL_OFF


def test_admit_active_exclusion() -> None:
    """Covers: active exclusions."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    cand = _make_candidate()
    policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="codex", multiplier=1.0),),
                mode="STRICT",
            )
        },
    )
    reset_iso = (now + timedelta(hours=4)).isoformat()
    exclusion = QuotaState(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=0.0,
        reset_at=reset_iso,
        routing_state=RoutingState.NORMAL,
        updated_at=now.isoformat(),
    )
    object.__setattr__(exclusion, "exclusion_id", "exc-123")
    object.__setattr__(exclusion, "exclusion_until", reset_iso)
    object.__setattr__(exclusion, "until_confidence", "EXACT")

    decision = admit(cand, now=now, policy=policy, quota_states=[exclusion])
    assert decision.admitted is False
    assert decision.reason == QUOTA_EXCLUDED_UNTIL_RESET
    assert decision.reset_at == reset_iso
    assert decision.wait_confidence == "EXACT"


def test_admit_overage_possible_requires_fresh_evidence() -> None:
    """Covers: overage evidence rule."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    cand = _make_candidate()
    policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="codex", multiplier=1.0),),
                overage_possible=True,
                windows=(Window(id="5h"),),
            )
        },
    )

    # 1. No evidence on overage_possible pool -> QUOTA_EVIDENCE_REQUIRED + needs_probe=True
    d_no_evidence = admit(cand, now=now, policy=policy, quota_states=[], activate_overage=True)
    assert d_no_evidence.admitted is False
    assert d_no_evidence.reason == QUOTA_EVIDENCE_REQUIRED
    assert d_no_evidence.needs_probe is True
    assert d_no_evidence.probe_harness == "codex"

    # 2. STALE evidence -> QUOTA_EVIDENCE_REQUIRED + needs_probe=True
    stale_state = QuotaState(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=90.0,
        reset_at=(now + timedelta(hours=1)).isoformat(),
        routing_state=RoutingState.NORMAL,
        updated_at=(now - timedelta(hours=2)).isoformat(),
    )
    object.__setattr__(stale_state, "freshness", "STALE")
    d_stale = admit(
        cand, now=now, policy=policy, quota_states=[stale_state], activate_overage=True
    )
    assert d_stale.admitted is False
    assert d_stale.reason == QUOTA_EVIDENCE_REQUIRED
    assert d_stale.needs_probe is True

    # 3. FRESH evidence -> Admitted!
    fresh_state = QuotaState(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=90.0,
        reset_at=(now + timedelta(hours=1)).isoformat(),
        routing_state=RoutingState.NORMAL,
        updated_at=now.isoformat(),
    )
    object.__setattr__(fresh_state, "freshness", "FRESH")
    d_fresh = admit(
        cand, now=now, policy=policy, quota_states=[fresh_state], activate_overage=True
    )
    assert d_fresh.admitted is True


def test_admit_red_line_and_projected_cost() -> None:
    """Covers: red line and cost multiplier."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    cand = _make_candidate()
    policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="codex", multiplier=2.0),),
                windows=(Window(id="5h"),),
                red_line_pct=15.0,
                overage_possible=False,
            )
        },
    )
    states = [
        QuotaState(
            provider="codex",
            pool="chatgpt-plus",
            remaining_percent=30.0,
            reset_at=(now + timedelta(hours=3)).isoformat(),
            routing_state=RoutingState.NORMAL,
            updated_at=now.isoformat(),
        )
    ]
    d_denied = admit(cand, now=now, policy=policy, quota_states=states)
    assert d_denied.admitted is False
    assert d_denied.reason == "RED_LINE_5H"
    assert d_denied.cost_estimate == pytest.approx(16.0)
    assert d_denied.multiplier == pytest.approx(2.0)

    states[0] = QuotaState(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=40.0,
        reset_at=(now + timedelta(hours=3)).isoformat(),
        routing_state=RoutingState.NORMAL,
        updated_at=now.isoformat(),
    )
    d_admitted = admit(cand, now=now, policy=policy, quota_states=states)
    assert d_admitted.admitted is True


def test_admit_reserves_time_of_day_and_tz() -> None:
    """Covers: time-of-day reserves."""
    now_in_reserve = datetime(2026, 10, 14, 14, 0, tzinfo=UTC)
    now_outside_reserve = datetime(2026, 10, 14, 20, 0, tzinfo=UTC)

    reserves = (
        Reserve(
            pool="chatgpt-plus",
            window="5h",
            pct=10.0,
            hours="09:00-17:00",
            days=("Mon", "Tue", "Wed", "Thu", "Fri"),
            tz="UTC",
        ),
    )
    policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="codex", multiplier=1.0),),
                windows=(Window(id="5h"),),
                red_line_pct=15.0,
                overage_possible=False,
            )
        },
        reserves=reserves,
    )
    assert reserve_pct("chatgpt-plus", "5h", now_in_reserve, policy) == 10.0
    assert reserve_pct("chatgpt-plus", "5h", now_outside_reserve, policy) == 0.0

    cand = _make_candidate()
    states = [
        QuotaState(
            provider="codex",
            pool="chatgpt-plus",
            remaining_percent=30.0,
            reset_at=(now_in_reserve + timedelta(hours=2)).isoformat(),
            routing_state=RoutingState.NORMAL,
            updated_at=now_in_reserve.isoformat(),
        )
    ]
    d_in = admit(cand, now=now_in_reserve, policy=policy, quota_states=states)
    assert d_in.admitted is False
    assert d_in.reason == "RED_LINE_5H"

    d_out = admit(cand, now=now_outside_reserve, policy=policy, quota_states=states)
    assert d_out.admitted is True


def test_admit_concurrency_limits() -> None:
    """Covers: concurrency limits."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    cand = _make_candidate()
    policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="codex", multiplier=1.0),),
                max_concurrent=2,
            )
        },
    )

    d1 = admit(cand, now=now, policy=policy, running_counts={"chatgpt-plus": 1})
    assert d1.admitted is True

    d2 = admit(cand, now=now, policy=policy, running_counts={"chatgpt-plus": 2})
    assert d2.admitted is False
    assert d2.reason == "CONCURRENCY_LIMIT"

    d_global = admit(cand, now=now, policy=policy, global_running=5, max_global_concurrent=5)
    assert d_global.admitted is False
    assert d_global.reason == "GLOBAL_CONCURRENCY_LIMIT"


def test_admit_multiple_windows_binds_at_minimum_pace() -> None:
    """Covers: multi-window binding pace."""
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    cand = _make_candidate()
    policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="codex", multiplier=1.0),),
                windows=(
                    Window(id="5h"),
                    Window(id="weekly"),
                ),
                red_line_pct=15.0,
                overage_possible=False,
            )
        },
    )

    states = [
        QuotaState(
            provider="codex",
            pool="chatgpt-plus",
            remaining_percent=80.0,
            reset_at=(now + timedelta(hours=3)).isoformat(),
            routing_state=RoutingState.NORMAL,
            updated_at=now.isoformat(),
        ),
        QuotaState(
            provider="codex",
            pool="chatgpt-plus",
            remaining_percent=20.0,
            reset_at=(now + timedelta(hours=50)).isoformat(),
            routing_state=RoutingState.NORMAL,
            updated_at=now.isoformat(),
        ),
    ]
    object.__setattr__(states[0], "window_id", "5h")
    object.__setattr__(states[1], "window_id", "weekly")

    decision = admit(cand, now=now, policy=policy, quota_states=states)
    assert decision.admitted is True
    assert decision.binding_window == "weekly"
    assert decision.score == pytest.approx(0.05)


def test_owner_reading_projects_against_its_recorded_window() -> None:
    """Covers: H48 / ADR-0106 -- a weekly owner reading is not a 5-hour reading.

    H37's store held the owner's weekly figure (20 %) as a pool reading with no
    window and every review was refused at RED_LINE_5H with the 8 % 5-hour cost
    prior.  A reading that records its window keeps the same 15 % red line but
    projects that window's cost; a window-less reading stays conservative.
    """
    now = datetime(2026, 11, 27, 3, 0, tzinfo=UTC)
    cand = _make_candidate("anthropic", "claude-haiku-4-5-20251001")
    policy = _make_policy(
        postures={
            "anthropic": PostureRecord(
                "anthropic", "A", ttl_days=90, verified_on="2026-11-01"
            )
        }
    )

    def reading(remaining: float, window: str) -> list[QuotaState]:
        state = QuotaState(
            provider="anthropic",
            pool="claude-pro",
            remaining_percent=remaining,
            reset_at=(now + timedelta(days=6)).isoformat(),
            routing_state=RoutingState.NORMAL,
            updated_at=now.isoformat(),
        )
        object.__setattr__(state, "pool_id", "claude-pro")
        object.__setattr__(state, "window_id", window)
        object.__setattr__(state, "normalized_remaining_pct", remaining)
        object.__setattr__(state, "freshness", "FRESH")
        object.__setattr__(state, "source", "OWNER")
        return [state]

    admitted = admit(cand, now=now, policy=policy, quota_states=reading(20.0, "weekly"))
    assert admitted.admitted is True
    assert admitted.binding_window == "weekly"
    # The weekly prior (2.5 % for a medium job), never the 5-hour 8 %.
    assert admitted.cost_estimate == pytest.approx(2.5)

    refused = admit(cand, now=now, policy=policy, quota_states=reading(5.0, "weekly"))
    assert refused.admitted is False
    assert refused.reason == "RED_LINE_WEEKLY"

    # A reading with no recorded window keeps the conservative 5-hour reading:
    # the owner records which window it belongs to; the engine never guesses.
    windowless = admit(cand, now=now, policy=policy, quota_states=reading(20.0, "ALL"))
    assert windowless.admitted is False
    assert windowless.reason == "RED_LINE_5H"


def test_posture_first_prevents_unconfigured_fail_open() -> None:
    """Covers: posture checked before unconfigured capacity grace (fail-closed)."""
    now = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)
    cand = WorkerCandidate("codex", "gpt-5.6-sol")

    # Unverified posture with explicit capacity_configured=False must still deny
    unverified_policy = _make_policy()  # codex posture has verified_on=2026-10-14
    # Break verified_on to make it unverified
    unverified_policy.plans.postures["codex"] = PostureRecord(
        "codex", "A", ttl_days=30, verified_on=None
    )
    dec = admit(cand, now=now, policy=unverified_policy, capacity_configured=False)
    assert dec.admitted is False
    assert dec.reason == POSTURE_UNVERIFIED

    # Posture B (attended-only) with capacity_configured=False must still deny unattended
    b_policy = _make_policy()
    b_policy.plans.postures["codex"] = PostureRecord(
        "codex", "B", ttl_days=30, verified_on="2026-10-14"
    )
    dec_b = admit(cand, now=now, policy=b_policy, capacity_configured=False)
    assert dec_b.admitted is False
    assert dec_b.reason == POSTURE_ATTENDED_ONLY

    # Posture D (metered) with capacity_configured=False must still deny unattended
    d_policy = _make_policy()
    d_policy.plans.postures["codex"] = PostureRecord(
        "codex", "D", ttl_days=30, verified_on="2026-10-14"
    )
    dec_d = admit(cand, now=now, policy=d_policy, capacity_configured=False)
    assert dec_d.admitted is False
    assert dec_d.reason == POSTURE_METERED

    # Posture X with capacity_configured=False must still deny
    x_policy = _make_policy()
    x_policy.plans.postures["codex"] = PostureRecord(
        "codex", "X", ttl_days=30, verified_on="2026-10-14"
    )
    dec_x = admit(cand, now=now, policy=x_policy, capacity_configured=False)
    assert dec_x.admitted is False
    assert dec_x.reason == POSTURE_FORBIDDEN

    # Expired posture with capacity_configured=False must still deny
    exp_policy = _make_policy()
    exp_policy.plans.postures["codex"] = PostureRecord(
        "codex", "A", ttl_days=1, verified_on="2026-10-01"
    )
    dec_exp = admit(cand, now=now, policy=exp_policy, capacity_configured=False)
    assert dec_exp.admitted is False
    assert dec_exp.reason == POSTURE_EXPIRED

    # Verified A/C with capacity_configured=False gracefully admits with reason="unconfigured"
    ver_policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-14")}
    )
    dec_ver = admit(cand, now=now, policy=ver_policy, capacity_configured=False)
    assert dec_ver.admitted is True
    assert dec_ver.reason == "unconfigured"


def test_admit_subtracts_reservations_before_redline() -> None:
    """Covers: admit subtracts outstanding reservations before red-line check."""
    now = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)
    cand = _make_candidate()
    policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-14")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="codex", multiplier=1.0),),
                windows=(Window(id="5h"),),
                red_line_pct=20.0,
                overage_possible=False,
            )
        },
    )
    # Observation says 50% remaining
    state = QuotaState(
        provider="codex",
        pool="chatgpt-plus",
        remaining_percent=50.0,
        reset_at=(now + timedelta(hours=3)).isoformat(),
        routing_state=RoutingState.NORMAL,
        updated_at=now.isoformat(),
    )
    object.__setattr__(state, "window_id", "5h")

    # Without reservations, 50% remaining - 5% cost = 45% >= 20% red-line: ADMITS
    dec_no_res = admit(cand, now=now, policy=policy, quota_states=[state])
    assert dec_no_res.admitted is True

    # With 30% prior reservations: effective remaining is 50 - 30 = 20%.
    # 20% - 5% cost = 15% < 20% red-line: DENIED with red-line reason!
    dec_with_res = admit(
        cand,
        now=now,
        policy=policy,
        quota_states=[state],
        reservations={("chatgpt-plus", "5h"): 30.0},
    )
    assert dec_with_res.admitted is False
    assert dec_with_res.reason == "RED_LINE_5H"


def test_admit_computes_draws_for_all_drawn_pools() -> None:
    """Covers: route drawing multiple pools records draws for all pools."""
    now = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)
    cand = _make_candidate("opencode", "gpt-5")
    policy = _make_policy(
        postures={
            "opencode": PostureRecord("opencode", "A", ttl_days=30, verified_on="2026-10-14")
        },
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="opencode", multiplier=1.0),),
                windows=(Window(id="5h"),),
                red_line_pct=10.0,
                overage_possible=False,
            ),
            "opencode-go": PoolPlan(
                pool_id="opencode-go",
                members=(PoolMember(route="opencode", multiplier=2.0),),
                windows=(Window(id="daily"),),
                red_line_pct=10.0,
                overage_possible=False,
            ),
        },
    )
    states = [
        QuotaState(
            "opencode",
            "chatgpt-plus",
            80.0,
            (now + timedelta(hours=3)).isoformat(),
            RoutingState.NORMAL,
            now.isoformat(),
        ),
        QuotaState(
            "opencode",
            "opencode-go",
            90.0,
            (now + timedelta(hours=20)).isoformat(),
            RoutingState.NORMAL,
            now.isoformat(),
        ),
    ]
    object.__setattr__(states[0], "window_id", "5h")
    object.__setattr__(states[1], "window_id", "daily")

    dec = admit(cand, now=now, policy=policy, quota_states=states)
    assert dec.admitted is True
    assert set(dec.drawn_pools) == {"chatgpt-plus", "opencode-go"}
    assert len(dec.draws) == 2
    draw_map = {(d.pool_id, d.window_id): d.multiplier for d in dec.draws}
    assert draw_map[("chatgpt-plus", "5h")] == 1.0
    assert draw_map[("opencode-go", "daily")] == 2.0


def test_in_run_unverified_policy_unknown_fails_closed_on_unconfigured_db(tmp_path: Path) -> None:
    """Covers: in-run unverified route fails closed even on unconfigured DB
    or with override.
    """
    from saberops.db import Database

    class _AvailableAdapter:
        is_live_dispatch = True

        def is_available(self) -> bool:
            return True

    now = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)
    blank_db = Database(tmp_path / "blank.sqlite3")
    empty_policy = ControlPlanePolicy(
        provider_policies={},
        quota_pools={},
        content_hash="empty_hash",
        plans=PlanSet.empty(),
    )

    # 1. Candidate with no posture record at in-run seam (requirements=None) on unconfigured DB
    cand = WorkerCandidate("h3", "m1")
    dec = admit(
        cand,
        now=now,
        policy=empty_policy,
        requirements=None,
        adapter=_AvailableAdapter(),  # type: ignore[arg-type]
        db=blank_db,
    )
    assert dec.admitted is False
    assert dec.reason == POSTURE_UNVERIFIED

    # 2. Explicit owner override CANNOT bypass unverified posture
    dec_override = admit(
        cand,
        now=now,
        policy=empty_policy,
        requirements=None,
        adapter=_AvailableAdapter(),  # type: ignore[arg-type]
        db=blank_db,
        explicit_override=True,
    )
    assert dec_override.admitted is False
    assert dec_override.reason == POSTURE_UNVERIFIED

    # 3. In-run evaluate_eligibility seam fails closed
    from saberops.dispatch import evaluate_eligibility

    skip = evaluate_eligibility(
        candidate=cand,
        adapter=_AvailableAdapter(),  # type: ignore[arg-type]
        quota_states=[],
        training_allowed=True,
        prompt_bytes=100,
        policy=empty_policy,
        requirements=None,
        db=blank_db,
    )
    assert skip is not None


def test_in_run_two_pool_binding_does_not_discard_second_pool() -> None:
    """Covers: binding_pool_id does not discard second pool
    constraints.
    """
    now = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)
    cand = _make_candidate("opencode", "gpt-5")
    policy = _make_policy(
        postures={
            "opencode": PostureRecord("opencode", "A", ttl_days=30, verified_on="2026-10-14")
        },
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="opencode", multiplier=1.0),),
                windows=(Window(id="5h"),),
                red_line_pct=10.0,
                overage_possible=False,
            ),
            "opencode-go": PoolPlan(
                pool_id="opencode-go",
                members=(PoolMember(route="opencode", multiplier=1.0),),
                windows=(Window(id="daily"),),
                red_line_pct=50.0,
                overage_possible=False,
            ),
        },
    )
    # chatgpt-plus is healthy (80% rem), but opencode-go is exhausted (20% rem < 50% red-line)
    states = [
        QuotaState(
            "opencode",
            "chatgpt-plus",
            80.0,
            (now + timedelta(hours=3)).isoformat(),
            RoutingState.NORMAL,
            now.isoformat(),
        ),
        QuotaState(
            "opencode",
            "opencode-go",
            20.0,
            (now + timedelta(hours=20)).isoformat(),
            RoutingState.NORMAL,
            now.isoformat(),
        ),
    ]
    object.__setattr__(states[0], "window_id", "5h")
    object.__setattr__(states[1], "window_id", "daily")

    # When binding_pool_id is set to "chatgpt-plus", opencode-go MUST NOT be ignored
    dec = admit(
        cand,
        now=now,
        policy=policy,
        quota_states=states,
        requirements=None,
        binding_pool_id="chatgpt-plus",
    )
    assert dec.admitted is False
    assert dec.reason == "RED_LINE_DAILY"
    assert dec.pool_id == "opencode-go"


def test_in_run_safely_derives_db_reservations(tmp_path: Path) -> None:
    """Covers: in-run admission safely derives reservations from db."""
    from saberops.capacity.ledger import reserve
    from saberops.capacity.store import ensure_tables
    from saberops.db import Database

    now = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)
    cand = _make_candidate("openai", "gpt-5")
    policy = _make_policy(
        postures={"openai": PostureRecord("openai", "A", ttl_days=30, verified_on="2026-10-14")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="openai", multiplier=1.0),),
                windows=(Window(id="5h"),),
                red_line_pct=15.0,
                overage_possible=False,
            )
        },
    )
    state = QuotaState(
        "openai",
        "chatgpt-plus",
        25.0,
        (now + timedelta(hours=2)).isoformat(),
        RoutingState.NORMAL,
        now.isoformat(),
    )
    object.__setattr__(state, "window_id", "5h")

    db = Database(tmp_path / "res_test.sqlite3")
    ensure_tables(db)

    # Without reservations in db, 25% rem - 5% cost = 20% > 15% red-line: admitted
    dec_clean = admit(cand, now=now, policy=policy, quota_states=[state], requirements=None, db=db)
    assert dec_clean.admitted is True

    # Record 10% active reservation in db
    from saberops.capacity.ledger import PoolDraw
    reserve(
        db,
        run_id="run_existing_active",
        job_id="job_active_1",
        route="openai/gpt-5",
        draws=[PoolDraw("chatgpt-plus", "5h", 1.0)],
        size_bucket="M",
        now=now,
    )

    # Now in-run admit without explicit reservations derives the 10% charge from db:
    # 25% - 10% = 15% effective; 15% - 5% cost = 10% < 15% red-line -> DENIED
    dec_with_db_res = admit(
        cand, now=now, policy=policy, quota_states=[state], requirements=None, db=db
    )
    assert dec_with_db_res.admitted is False
    assert dec_with_db_res.reason == "RED_LINE_5H"


def test_admit_operational_error_on_reservations_read_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: fail-closed admission on SQLite reservation read error."""
    import sqlite3

    from saberops.capacity.ledger import PoolDraw, reserve
    from saberops.capacity.store import ensure_tables
    from saberops.db import Database

    now = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)
    cand = _make_candidate("openai", "gpt-5")
    policy = _make_policy(
        postures={"openai": PostureRecord("openai", "A", ttl_days=30, verified_on="2026-10-14")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="openai", multiplier=1.0),),
                windows=(Window(id="5h"),),
                red_line_pct=15.0,
                overage_possible=False,
            )
        },
    )
    state = QuotaState(
        "openai",
        "chatgpt-plus",
        25.0,
        (now + timedelta(hours=2)).isoformat(),
        RoutingState.NORMAL,
        now.isoformat(),
    )
    object.__setattr__(state, "window_id", "5h")

    db = Database(tmp_path / "failing_read.sqlite3")
    ensure_tables(db)

    # Record 10% active reservation in db (pushing residual to 15% - 5% cost = 10% < 15% red-line)
    reserve(
        db,
        run_id="run_active",
        job_id="job_active",
        route="openai/gpt-5",
        draws=[PoolDraw("chatgpt-plus", "5h", 1.0)],
        size_bucket="M",
        now=now,
    )

    owner = db.owner_db
    orig_conn = owner._get_connection

    class FailingConn:
        def __init__(self, real: Any) -> None:
            self._real = real

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            if "capacity_reservations" in sql or "capacity_observations" in sql:
                raise sqlite3.OperationalError("database is locked")
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

    @contextmanager
    def failing_get_conn() -> Any:
        with orig_conn() as real:
            yield FailingConn(real)

    monkeypatch.setattr(owner, "_get_connection", failing_get_conn)
    dec = admit(cand, now=now, policy=policy, quota_states=[state], requirements=None, db=db)
    # MUST fail closed: never green when active debt is unreadable!
    assert dec.admitted is False
    assert dec.reason == QUOTA_EVIDENCE_REQUIRED
    assert "reservation_read_failed" in str(dec.details.get("error", ""))


def test_admit_authoritative_zero_vs_read_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: distinguish known zero debt from failed read."""
    import sqlite3

    from saberops.capacity.store import ensure_tables
    from saberops.db import Database

    now = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)
    cand = _make_candidate("openai", "gpt-5")
    policy = _make_policy(
        postures={"openai": PostureRecord("openai", "A", ttl_days=30, verified_on="2026-10-14")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="openai", multiplier=1.0),),
                windows=(Window(id="5h"),),
                red_line_pct=15.0,
                overage_possible=False,
            )
        },
    )
    state = QuotaState(
        "openai",
        "chatgpt-plus",
        25.0,
        (now + timedelta(hours=2)).isoformat(),
        RoutingState.NORMAL,
        now.isoformat(),
    )
    object.__setattr__(state, "window_id", "5h")

    # 1. Authoritative zero: caller supplies empty reservations map -> admitted
    dec_auth_zero = admit(
        cand,
        now=now,
        policy=policy,
        quota_states=[state],
        requirements=None,
        reservations={},
        capacity_configured=True,
    )
    assert dec_auth_zero.admitted is True

    # 2. Failed read: DB error -> strictly denied with QUOTA_EVIDENCE_REQUIRED
    db = Database(tmp_path / "auth_zero_err.sqlite3")
    ensure_tables(db)
    owner = db.owner_db
    orig_conn = owner._get_connection

    class FailingConn:
        def __init__(self, real: Any) -> None:
            self._real = real

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            if "capacity_reservations" in sql or "capacity_observations" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

    @contextmanager
    def failing_get_conn() -> Any:
        with orig_conn() as real:
            yield FailingConn(real)

    monkeypatch.setattr(owner, "_get_connection", failing_get_conn)
    dec_err = admit(
        cand, now=now, policy=policy, quota_states=[state], requirements=None, db=db
    )
    assert dec_err.admitted is False
    assert dec_err.reason == QUOTA_EVIDENCE_REQUIRED


def test_admit_two_matching_pools_nonbinding_debt_enforces_redline() -> None:
    """Covers: nonbinding member pool debt enforces red-line."""
    now = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)
    cand = _make_candidate("openai", "gpt-5")
    policy = _make_policy(
        postures={"openai": PostureRecord("openai", "A", ttl_days=30, verified_on="2026-10-14")},
        pool_plans={
            "chatgpt-plus": PoolPlan(
                pool_id="chatgpt-plus",
                members=(PoolMember(route="openai", multiplier=1.0),),
                windows=(Window(id="5h"),),
                red_line_pct=15.0,
                mode="STRICT",
                overage_possible=False,
            ),
            "openai-shared": PoolPlan(
                pool_id="openai-shared",
                members=(PoolMember(route="openai", multiplier=1.0),),
                windows=(Window(id="5h"),),
                red_line_pct=20.0,
                mode="STRICT",
                overage_possible=False,
            ),
        },
    )
    s_binding = QuotaState(
        "openai",
        "chatgpt-plus",
        50.0,
        (now + timedelta(hours=2)).isoformat(),
        RoutingState.NORMAL,
        now.isoformat(),
    )
    object.__setattr__(s_binding, "window_id", "5h")
    s_shared = QuotaState(
        "openai",
        "openai-shared",
        30.0,
        (now + timedelta(hours=2)).isoformat(),
        RoutingState.NORMAL,
        now.isoformat(),
    )
    object.__setattr__(s_shared, "window_id", "5h")

    # chatgpt-plus has 0 debt (effective 50% - 5% = 45% >= 15%)
    # openai-shared has 15% debt (30% - 15% = 15%; 15% - 5% = 10% < 20% red line)
    reservations = {
        ("chatgpt-plus", "5h"): 0.0,
        ("openai-shared", "5h"): 15.0,
    }

    dec = admit(
        cand,
        now=now,
        policy=policy,
        quota_states=[s_binding, s_shared],
        binding_pool_id="chatgpt-plus",
        reservations=reservations,
        capacity_configured=True,
    )
    # MUST be denied by nonbinding openai-shared pool!
    assert dec.admitted is False
    assert dec.reason == "RED_LINE_5H"
    assert dec.pool_id == "openai-shared"


def test_check_capacity_tables_exist_partial_schema_raises(tmp_path: Path) -> None:
    """Covers: schema probe fails closed on a partial ledger."""
    import sqlite3

    from saberops.capacity.admission import check_capacity_tables_exist
    from saberops.capacity.store import ensure_tables, owner_connection
    from saberops.db import Database

    db = Database(tmp_path / "partial.db")
    ensure_tables(db)
    with owner_connection(db) as conn:
        conn.execute("DROP TABLE capacity_observations")
        conn.commit()

    with pytest.raises(sqlite3.OperationalError, match="partially initialized"):
        check_capacity_tables_exist(db)


def test_check_capacity_tables_exist_all_absent_is_false(tmp_path: Path) -> None:
    """Covers: a wholly uninitialized DB is unconfigured, not partial."""
    from saberops.capacity.admission import check_capacity_tables_exist
    from saberops.db import Database

    db = Database(tmp_path / "blank_check.db")
    assert check_capacity_tables_exist(db) is False


def test_admit_partial_capacity_schema_fails_closed(tmp_path: Path) -> None:
    """Covers: live admit seam returns typed
    QUOTA_EVIDENCE_REQUIRED (never zero debt) on a partial capacity schema.
    """
    from saberops.capacity.store import ensure_tables, owner_connection
    from saberops.db import Database

    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    cand = _make_candidate()
    policy = _make_policy(
        postures={"codex": PostureRecord("codex", "A", ttl_days=30, verified_on="2026-10-01")},
    )
    db = Database(tmp_path / "partial_admit.db")
    ensure_tables(db)
    with owner_connection(db) as conn:
        # Nonzero recorded debt, observations table missing.
        conn.execute(
            "INSERT INTO capacity_reservations (id, run_id, job_id, route,"
            " pool_id, window_id, multiplier, size_bucket, cost_pct, spread_pct,"
            " state, total_tokens, created_at, settled_at) VALUES"
            " ('res_p', 'run_p', 'job_p', 'codex/m', 'chatgpt-plus', '5h', 1.0,"
            " 'M', 42.0, 3.0, 'RESERVED', NULL, '2026-10-14T03:00:00+00:00', NULL)"
        )
        conn.execute("DROP TABLE capacity_observations")
        conn.commit()

    dec = admit(cand, now=now, policy=policy, db=db)
    assert dec.admitted is False
    assert dec.is_allowed is False
    assert dec.reason == QUOTA_EVIDENCE_REQUIRED






def test_admission_refuses_gemini_outside_antigravity() -> None:
    """Covers: owner rule 2026-11-19 (Gemini only through Antigravity).

    A Gemini-family model routed through OpenCode, a proxy provider or any
    other harness is refused even when a verified posture record and quota
    evidence exist.  Only the Antigravity provider may carry it.
    """
    from saberops.capacity.admission import GEMINI_REQUIRES_ANTIGRAVITY

    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    # A generous, verified posture record for the OpenCode Google selector:
    # the guard must not depend on the absence of a posture record.
    postures = {
        "opencode/google/*": PostureRecord(
            "opencode/google/*", "C", ttl_days=30, verified_on="2026-10-01"
        ),
        "antigravity": PostureRecord(
            "antigravity", "B", ttl_days=30, verified_on="2026-10-01"
        ),
    }
    policy = _make_policy(postures=postures)

    for provider, model in (
        ("opencode", "google/gemini-3.7-pro"),
        ("opencode", "gemini-3.5-flash-lite"),
        ("proxy", "gemini-3.7-pro"),
        ("cline", "cline-pass/gemini-x"),
    ):
        decision = admit(
            _make_candidate(provider=provider, model=model),
            now=now,
            policy=policy,
            explicit_override=True,
        )
        assert decision.admitted is False, (provider, model)
        assert decision.reason == GEMINI_REQUIRES_ANTIGRAVITY, (provider, model)

    # An explicit Antigravity Gemini override is not refused by this rule
    # (Antigravity's own attended-only posture still applies).
    antigravity = admit(
        _make_candidate(provider="antigravity", model="gemini-3.7-flash"),
        now=now,
        policy=policy,
        explicit_override=True,
    )
    assert antigravity.reason != GEMINI_REQUIRES_ANTIGRAVITY


def test_parse_candidate_override_refuses_gemini_outside_antigravity() -> None:
    """Covers: routing refuses an explicit OpenCode/proxy Gemini identity."""
    import re

    from saberops.routing import (
        GEMINI_REQUIRES_ANTIGRAVITY,
        parse_candidate_override,
    )

    for model, provider in (
        ("opencode/google/gemini-3.7-pro", None),
        ("proxy/gemini-3.7-pro", None),
        ("gemini-3.7-pro", "opencode"),
        ("cline-pass/gemini-x", None),
    ):
        with pytest.raises(ValueError, match=re.escape(GEMINI_REQUIRES_ANTIGRAVITY)):
            parse_candidate_override(model, provider_override=provider)

    # Antigravity, explicit or inferred, still resolves.
    assert parse_candidate_override("antigravity/gemini-3.7-flash").provider == "antigravity"
    assert parse_candidate_override("gemini-3.7-flash").provider == "antigravity"


def test_resolve_candidate_chain_drops_snapshot_gemini_route() -> None:
    """Covers: a frozen/owner chain cannot smuggle Gemini to another provider."""
    from saberops.control_plane.plans import PlanSet  # noqa: F401
    from saberops.models import WorkerCandidate
    from saberops.routing import resolve_candidate_chain

    class _Snapshot:
        strong_start = ()
        approved_candidates = ()

        def chain_for_role(self, role: str, *, strong_start: bool = False) -> list[WorkerCandidate]:
            return [
                WorkerCandidate(provider="opencode", model="google/gemini-3.7-pro"),
                WorkerCandidate(provider="opencode", model="opencode-go/deepseek-v4-flash"),
            ]

    chain = resolve_candidate_chain(role="BUILD", snapshot=_Snapshot())
    assert [(c.provider, c.model) for c in chain] == [
        ("opencode", "opencode-go/deepseek-v4-flash")
    ]


# ---------------------------------------------------------------------------
# --- folded from tests/test_n7_red_line_refresh.py (N7) ---
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)


class _Adapter:
    def max_prompt_bytes(self) -> int:
        return 200_000

    def prompt_transport_for(self, prompt_bytes: int) -> str:
        return "stdin"

    def instruction_compatibility(self, model: str) -> str:
        return "FULL"

    def is_available(self) -> bool:
        return True


def _policy() -> ControlPlanePolicy:
    return ControlPlanePolicy(
        provider_policies={
            "codex": ProviderPolicy("codex", ProviderPolicyState.ALLOWED),
        },
        quota_pools={},
        content_hash="n7-policy",
        plans=PlanSet(
            accounts={},
            postures={
                "codex": PostureRecord(
                    "codex", "A", ttl_days=30, verified_on=_NOW.date().isoformat()
                )
            },
            pool_plans={
                "chatgpt-plus": PoolPlan(
                    pool_id="chatgpt-plus",
                    members=(PoolMember(route="codex", multiplier=1.0),),
                    windows=(Window(id="5h", duration_min=300),),
                    mode="STRICT",
                    red_line_pct=15.0,
                    overage_possible=False,
                )
            },
        ),
    )


def _seed_tipped_pool(db: Database, *, charges: int = 10) -> None:
    """Owner observation at 100 %, then ten 8 % synthetic charges after it.

    Nine settled charges leave 28 %; the next dispatch's own 8 % projected
    cost is what crosses the 15 % line, which is exactly the report's shape.
    """
    observed_at = _NOW - timedelta(minutes=5)
    record_owner_quota(
        db,
        "codex",
        "chatgpt-plus",
        100.0,
        (_NOW + timedelta(hours=3)).isoformat(),
        source="OWNER",
        now=observed_at,
    )
    with owner_connection(db) as conn:
        for index in range(charges):
            conn.execute(
                "INSERT INTO capacity_reservations (id, run_id, job_id, route,"
                " pool_id, window_id, multiplier, size_bucket, cost_pct, spread_pct,"
                " state, total_tokens, created_at, settled_at) VALUES"
                " (?, ?, ?, 'codex/gpt-5', 'chatgpt-plus', '5h', 1.0, 'M',"
                " 8.0, 4.0, 'SETTLED', NULL, ?, ?)",
                (
                    f"res_n7_{index}",
                    f"run_n7_{index}",
                    f"job_n7_{index}",
                    (_NOW - timedelta(minutes=4, seconds=index)).isoformat(),
                    (_NOW - timedelta(minutes=4, seconds=index)).isoformat(),
                ),
            )
        conn.commit()


def _decide(db: Database, policy: ControlPlanePolicy) -> Any:
    from saberops.capacity.snapshot import effective_quota_states

    return control_plane_decision(
        candidate=WorkerCandidate("codex", "gpt-5"),
        adapter=_Adapter(),  # type: ignore[arg-type]
        training_allowed=True,
        quota_states=effective_quota_states(db, now=_NOW),
        prompt_bytes=100,
        policy=policy,
        db=db,
        now=_NOW,
    )


def test_red_line_tipped_by_charges_exposes_ledger_and_offers_probe(
    tmp_path: Path,
) -> None:
    """The refusal says 100 % because it omits the charges; N7 exposes them."""
    db = Database(tmp_path / "n7.db")
    policy = _policy()
    _seed_tipped_pool(db)

    decision = _decide(db, policy)

    assert decision.eligible is False
    assert decision.exclusion_reason == "RED_LINE_5H"
    assert decision.capacity is not None
    assert decision.capacity["observed_remaining_pct"] == pytest.approx(100.0)
    assert decision.capacity["prior_charges_pct"] == pytest.approx(80.0)
    assert decision.capacity["remaining_after_charges_pct"] == pytest.approx(20.0)
    assert decision.capacity["projected_cost_pct"] == pytest.approx(8.0)
    assert decision.capacity["reserve_pct"] == pytest.approx(0.0)
    assert decision.capacity["needs_probe"] is True
    payload = decision.as_payload()
    assert payload["capacity"] == decision.capacity


def test_tipped_red_line_probe_payload_is_durable_evidence(tmp_path: Path) -> None:
    """N7-observability: the pre-probe charge terms survive the refresh."""
    from saberops.dispatch import capacity_probe_event_payload

    db = Database(tmp_path / "n7.db")
    policy = _policy()
    _seed_tipped_pool(db)
    refused = _decide(db, policy)

    payload = capacity_probe_event_payload(refused, "ran")

    assert payload["provider"] == "codex"
    assert payload["model"] == "gpt-5"
    assert payload["reason"] == "RED_LINE_5H"
    assert payload["probe_outcome"] == "ran"
    capacity = payload["capacity"]
    assert isinstance(capacity, dict)
    assert capacity["prior_charges_pct"] == pytest.approx(80.0)
    assert capacity["remaining_after_charges_pct"] == pytest.approx(20.0)
    assert capacity["projected_cost_pct"] == pytest.approx(8.0)
    assert capacity["red_line_pct"] == pytest.approx(15.0)
    assert payload["quota"]["pool_id"] == "chatgpt-plus"


def test_stale_evidence_probe_payload_names_the_exclusion() -> None:
    """Item 5: a stale-evidence probe is named instead of staying invisible."""
    from saberops.dispatch import capacity_probe_event_payload

    class _Decision:
        exclusion_reason = "QUOTA_EVIDENCE_REQUIRED"
        capacity = {"needs_probe": True}

        def as_payload(self) -> dict[str, Any]:
            return {
                "provider": "codex",
                "model": "gpt-5",
                "reason": self.exclusion_reason,
                "capacity": self.capacity,
            }

    payload = capacity_probe_event_payload(_Decision(), "no-executable")
    assert payload["evidence_state"] == "stale"
    assert payload["probe_outcome"] == "no-executable"
    assert payload["reason"] == "QUOTA_EVIDENCE_REQUIRED"
