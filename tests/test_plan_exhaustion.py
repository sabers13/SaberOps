"""Plan exhaustion -> QUOTA_EXHAUSTED with reset time (T-004).

Classifier fixtures are taken from ``.orch/R-001/findings.md``: verbatim
where R-001 marks the signal VERIFIED, explicitly marked SYNTHETIC where
R-001 marks it INFERRED/UNKNOWN (Cline + Antigravity failure text, auth
messages, trap shapes).  No provider/LLM is called; all fixtures are
static strings fed to the pure classifiers or to adapters behind fake
runners.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

import saberops.plan_runner as plan_runner
from saberops.accept import AcceptEngine
from saberops.capacity.loop import run_scheduler_loop
from saberops.capacity.scheduler import DispatchDecision
from saberops.cli import main as cli_main
from saberops.config import RunConfig
from saberops.control_plane.quota_policy import quota_decision
from saberops.db import Database, current_iso_timestamp
from saberops.jobs import store
from saberops.jobs.dependencies import job_is_accepted
from saberops.jobs.models import RUN_FAILED, Job, JobState
from saberops.jobs.service import list_jobs
from saberops.mcp.errors import InvalidParamsError
from saberops.mcp.guide import GUIDE
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.ledger import EventLedger
from saberops.mcp.tools import MUTATING_TOOLS, READ_TOOLS, ServerContext, build_default_registry
from saberops.model_access.readiness_service import ReadinessService
from saberops.models import (
    Attempt,
    AttemptStatus,
    CheckResult,
    DispatchOutcome,
    QuotaState,
    ReviewResult,
    ReviewVerdict,
    RoutingState,
    Run,
    RunStatus,
    Tier,
    WorkerCandidate,
    WorkerInterruptionReason,
    WorkerRequest,
    WorkerResult,
)
from saberops.owner_mode import set_owner_mode
from saberops.paths import get_owner_mode_path, owner_state_dir
from saberops.plan_runner import (
    NO_PLANNING_SESSION,
    get_plan,
    lane_spec_digest,
    latest_lane_refresh_event,
    mark_owner_lane_done,
    plan_lane_rows,
    plan_target_head,
    project_plan,
    reconcile_plan_lanes,
    refresh_stale_plan_candidates,
    set_auto_refresh,
    set_lane_submit_gate,
    submit_plan_file,
    wave_sort_key,
)
from saberops.plan_state import (
    PlanStateError,
    adopt_state_file,
    deliver_plan_notices,
    plan_return_summaries,
    plan_state_path,
    project_plan_state,
)
from saberops.process import ProcessResult
from saberops.project_scope.plan_store import PlanRevision, PlanTaskDef
from saberops.provenance import mint_run_provenance
from saberops.review_carry import carried_review_for
from saberops.run_creation import RunRequest, resolve_effective_run_config
from saberops.runtime_gate import mark_presence_known, refresh_gate
from saberops.supervisor import RunSupervisor
from saberops.workers.exhaustion import (
    PROVISIONAL,
    VERIFIED,
    ExhaustionVerdict,
    build_quota_observation,
    classify_antigravity,
    classify_claude,
    classify_codex,
    classify_opencode,
    parse_antigravity_usage,
    record_exhaustion,
    reset_to_iso,
)


def _line(payload: dict[str, Any]) -> str:
    return json.dumps(payload)


# ---------------------------------------------------------------------------
# Codex fixtures (R-001: VERBATIM event shapes + message texts).
# ---------------------------------------------------------------------------

# VERBATIM plan-limit text (harness-cli-normalizer #325), dual events.
CODEX_QUOTA_TEXT = (
    "You've hit your usage limit. Visit "
    "https://chatgpt.com/codex/settings/usage to purchase more credits "
    "or try again at Oct 3rd, 2026 11:58 PM."
)
CODEX_QUOTA_STDOUT = (
    _line({"type": "error", "message": CODEX_QUOTA_TEXT})
    + "\n"
    + _line({"type": "turn.failed", "error": {"message": CODEX_QUOTA_TEXT}})
)

# VERBATIM API rate-limit text (codex #246, #88).
CODEX_RATE_TEXT = (
    "Rate limit reached for o4-mini in organization org-abc on tokens "
    "per min (TPM): Limit 200000, Used 162582, Requested 45297. "
    "Please try again in 2.363s. ..."
)
CODEX_RATE_STDOUT = _line({"type": "turn.failed", "error": {"message": CODEX_RATE_TEXT}})

# VERBATIM capacity text (codex #43337), dual events.
CODEX_CAPACITY_TEXT = "Selected model is at capacity. Please try a different model."
CODEX_CAPACITY_STDOUT = (
    _line({"type": "error", "message": CODEX_CAPACITY_TEXT})
    + "\n"
    + _line({"type": "turn.failed", "error": {"message": CODEX_CAPACITY_TEXT}})
)

# SYNTHETIC auth failure (no verified Codex auth text in R-001; shape only).
CODEX_AUTH_STDOUT = _line(
    {"type": "turn.failed", "error": {"message": "Not authenticated. Please run `codex login`."}}
)

# SYNTHETIC Interrupted trap: stream ends with no terminal turn event (#50585).
CODEX_INTERRUPTED_STDOUT = (
    _line({"type": "thread.started", "thread_id": "thread-1"})
    + "\n"
    + _line({"type": "turn.started"})
)

# SYNTHETIC success shape.
CODEX_SUCCESS_STDOUT = _line(
    {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}
)


def test_codex_quota_verbatim() -> None:
    result = classify_codex(CODEX_QUOTA_STDOUT, tz=UTC)
    assert result.verdict is ExhaustionVerdict.QUOTA_EXHAUSTED
    assert result.confidence == VERIFIED
    # M2-1: prose date without timezone is a HINT in host-local time.
    assert result.reset_confidence == "HINT"
    assert result.reset_at == datetime(2026, 10, 3, 23, 58, tzinfo=UTC)
    assert result.window is None
    assert result.model_scope is None


def test_codex_rate_limit_verbatim() -> None:
    now = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
    result = classify_codex(CODEX_RATE_STDOUT, now=now)
    assert result.verdict is ExhaustionVerdict.RATE_LIMITED
    assert result.reset_at is not None
    assert abs((result.reset_at - now).total_seconds() - 2.363) < 0.01


def test_codex_capacity_is_other() -> None:
    result = classify_codex(CODEX_CAPACITY_STDOUT)
    assert result.verdict is ExhaustionVerdict.OTHER


def test_codex_auth_is_never_quota() -> None:
    result = classify_codex(CODEX_AUTH_STDOUT)
    assert result.verdict is ExhaustionVerdict.OTHER


def test_codex_interrupted_stream_end_is_other() -> None:
    # Trap: Interrupted turns emit NO terminal event; stream end alone
    # must not classify as a limit.
    assert classify_codex(CODEX_INTERRUPTED_STDOUT).verdict is ExhaustionVerdict.OTHER
    assert classify_codex("").verdict is ExhaustionVerdict.OTHER
    assert classify_codex(CODEX_SUCCESS_STDOUT).verdict is ExhaustionVerdict.OTHER


# ---------------------------------------------------------------------------
# Claude fixtures (R-001: VERBATIM captures).
# ---------------------------------------------------------------------------

# VERBATIM limit prose (rhei #451) with the success/is_error trap.
CLAUDE_SESSION_STDOUT = (
    _line({"type": "system", "subtype": "init", "model": "claude-opus-4-6"})
    + "\n"
    + _line(
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": (
                        "You've hit your session limit \u00b7 "
                        "resets 10:20pm (Europe/Zurich)"
                    ),
                    }
                ],
            },
            "error": "rate_limit",
        }
    )
    + "\n"
    + _line(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "result": "You've hit your session limit \u00b7 resets 10:20pm (Europe/Zurich)",
        }
    )
)

# VERBATIM structured companions (thirdshift #587): epoch resetsAt plus
# weekly prose with an explicit UTC zone.
CLAUDE_WEEKLY_STDOUT = (
    _line(
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": []},
            "api_error": {
                "api_error": "usage_limit_reached",
                "rateLimitType": "seven_day",
                "resetsAt": 1791597600,
                "overageStatus": "rejected",
            },
        }
    )
    + "\n"
    + _line(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "api_error_status": 429,
            "result": (
                "You've hit your monthly spend limit \u00b7 raise it at "
                "https://claude.ai/settings/usage?from=cc_cli_limit_message "
                "\u00b7 your weekly limit resets Oct 10, 2am (UTC)"
            ),
        }
    )
)

# SYNTHETIC rate surface (VERBATIM text "Request rejected (429)").
CLAUDE_RATE_STDOUT = _line(
    {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "result": "Request rejected (429)",
        "errors": ["Request rejected (429)"],
    }
)

# VERBATIM throttle text -> OTHER.
CLAUDE_THROTTLE_STDOUT = _line(
    {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "result": "Server is temporarily limiting requests",
    }
)

# VERBATIM spend-cap marker -> OTHER (needs human action, no reset).
CLAUDE_SPEND_CAP_STDOUT = _line(
    {
        "type": "assistant",
        "message": {"role": "assistant", "content": []},
        "error": {"details": {"error_code": "enforced_spend_limit_reached"}},
    }
)

# SYNTHETIC auth failure.
CLAUDE_AUTH_STDOUT = _line(
    {"type": "result", "subtype": "success", "is_error": True, "result": "Not authenticated"}
)

# SYNTHETIC clean success.
CLAUDE_SUCCESS_STDOUT = _line(
    {"type": "result", "subtype": "success", "is_error": False, "result": "Done"}
)


def test_claude_success_trap_session_limit() -> None:
    # The trap: subtype "success" must NOT read as success.
    now = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
    result = classify_claude(CLAUDE_SESSION_STDOUT, now=now, tz=UTC)
    assert result.verdict is ExhaustionVerdict.QUOTA_EXHAUSTED
    assert result.confidence == VERIFIED
    # M2-1: bare clock prose is a HINT (next host-local occurrence).
    assert result.reset_confidence == "HINT"
    assert result.reset_at == datetime(2026, 10, 11, 22, 20, tzinfo=UTC)
    assert result.window == "5h"
    assert result.model_scope is None


def test_claude_structured_epoch_reset() -> None:
    result = classify_claude(CLAUDE_WEEKLY_STDOUT)
    assert result.verdict is ExhaustionVerdict.QUOTA_EXHAUSTED
    assert result.reset_at == datetime.fromtimestamp(1791597600, tz=UTC)


def test_claude_zoned_dated_prose_reset() -> None:
    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    stdout = _line(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "api_error_status": 429,
            "result": "You've hit your weekly limit \u00b7 resets Oct 10, 2am (UTC)",
        }
    )
    result = classify_claude(stdout, now=now)
    assert result.verdict is ExhaustionVerdict.QUOTA_EXHAUSTED
    assert result.reset_at == datetime(2026, 10, 10, 2, 0, tzinfo=UTC)


def test_claude_rate_limit() -> None:
    assert classify_claude(CLAUDE_RATE_STDOUT).verdict is ExhaustionVerdict.RATE_LIMITED


def test_claude_throttle_and_spend_cap_are_other() -> None:
    assert classify_claude(CLAUDE_THROTTLE_STDOUT).verdict is ExhaustionVerdict.OTHER
    assert classify_claude(CLAUDE_SPEND_CAP_STDOUT).verdict is ExhaustionVerdict.OTHER


def test_claude_auth_and_success_are_other() -> None:
    assert classify_claude(CLAUDE_AUTH_STDOUT).verdict is ExhaustionVerdict.OTHER
    assert classify_claude(CLAUDE_SUCCESS_STDOUT).verdict is ExhaustionVerdict.OTHER


# ---------------------------------------------------------------------------
# OpenCode fixtures (R-001: VERBATIM live envelopes).
# ---------------------------------------------------------------------------

# VERBATIM Zen pool exhaustion (coforge #749): quota despite rate text.
OPENCODE_ZEN_QUOTA_STDOUT = _line(
    {
        "type": "error",
        "timestamp": "2026-09-23T10:00:00Z",
        "sessionID": "ses_abc",
        "error": {
            "type": "provider.quota",
            "message": "Rate limit exceeded. Please try again later.",
            "status": 429,
        },
    }
)

# VERBATIM ClinePass weekly limit through opencode (relevo #616).
OPENCODE_CLINEPASS_STDOUT = _line(
    {
        "type": "error",
        "timestamp": "2026-09-23T10:00:00Z",
        "sessionID": "ses_abc",
        "error": {
            "type": "provider.rate-limit",
            "message": (
                "Error 429: You have reached your weekly Clinepass limit. "
                "The limit resets in 23m, please try again later."
            ),
            "status": 429,
        },
    }
)

# VERBATIM Zen free-tier envelope (sst/opencode #33495).
OPENCODE_FREE_TIER_STDOUT = _line(
    {
        "type": "error",
        "error": {
            "type": "FreeUsageLimitError",
            "message": "Rate limit exceeded. Please try again later.",
        },
        "statusCode": 429,
    }
)

# VERBATIM cheatsheet burst-rate shape -> RATE_LIMITED.
OPENCODE_RATE_STDOUT = _line(
    {
        "type": "error",
        "timestamp": "2026-09-23T10:00:00Z",
        "sessionID": "ses_abc",
        "error": {
            "name": "APIError",
            "data": {"message": "Rate limit exceeded", "statusCode": 429, "isRetryable": True},
        },
    }
)

# SYNTHETIC trap: step_finish stream with no error event -> OTHER.
OPENCODE_NO_ERROR_STDOUT = (
    _line({"type": "step_start"})
    + "\n"
    + _line({"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}})
)

# SYNTHETIC auth failure (VERBATIM AUTH_REQUIRED lead from OpenMausBot).
OPENCODE_AUTH_STDOUT = _line(
    {
        "type": "error",
        "error": {
            "name": "APIError",
            "data": {"message": "AUTH_REQUIRED: not authenticated", "statusCode": 401},
        },
    }
)


def test_opencode_zen_quota_despite_rate_text() -> None:
    result = classify_opencode(OPENCODE_ZEN_QUOTA_STDOUT)
    assert result.verdict is ExhaustionVerdict.QUOTA_EXHAUSTED
    assert result.confidence == VERIFIED


def test_opencode_clinepass_window_with_relative_reset() -> None:
    now = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
    result = classify_opencode(OPENCODE_CLINEPASS_STDOUT, now=now)
    assert result.verdict is ExhaustionVerdict.QUOTA_EXHAUSTED
    assert result.reset_at is not None
    assert abs((result.reset_at - now).total_seconds() - 23 * 60) < 1.0


def test_opencode_free_tier_quota() -> None:
    assert classify_opencode(OPENCODE_FREE_TIER_STDOUT).verdict is ExhaustionVerdict.QUOTA_EXHAUSTED


def test_opencode_burst_rate_is_rate_limited() -> None:
    assert classify_opencode(OPENCODE_RATE_STDOUT).verdict is ExhaustionVerdict.RATE_LIMITED


def test_opencode_missing_step_finish_is_other() -> None:
    # Trap: missing step_finish must never imply a limit.
    assert classify_opencode(OPENCODE_NO_ERROR_STDOUT).verdict is ExhaustionVerdict.OTHER


def test_opencode_auth_is_never_quota() -> None:
    assert classify_opencode(OPENCODE_AUTH_STDOUT).verdict is ExhaustionVerdict.OTHER


# ---------------------------------------------------------------------------
# Antigravity fixtures (failure text SYNTHETIC/INFERRED; /usage VERIFIED).
# ---------------------------------------------------------------------------

AGY_QUOTA_STDOUT = _line(
    {
        "event": "result",
        "result": {
            "status": "ERROR",
            "error": "RESOURCE_EXHAUSTED: quota exhausted for gemini-weekly pool",
            "usage": {},
        },
    }
)
AGY_RATE_STDOUT = _line(
    {
        "event": "result",
        "result": {"status": "ERROR", "error": "Rate limit exceeded, retry shortly"},
    }
)
AGY_SUCCESS_STDOUT = _line(
    {"event": "result", "result": {"status": "SUCCESS", "response": "Done"}}
)

# VERBATIM /usage shape (ai-limits-gnome #3, agy 1.3.1).
AGY_USAGE_JSON = json.dumps(
    {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.0,
                                "reset_time": "2026-10-13T09:15:45Z",
                            }
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": 1.0,
                                "reset_time": "2026-10-15T13:32:48Z",
                            }
                        ],
                    },
                ]
            },
        },
    }
)


def test_antigravity_provisional_quota_with_usage_reset() -> None:
    result = classify_antigravity(AGY_QUOTA_STDOUT, usage_json=AGY_USAGE_JSON)
    assert result.verdict is ExhaustionVerdict.QUOTA_EXHAUSTED
    assert result.confidence == PROVISIONAL
    # Most-exhausted bucket (remaining 0) selects the reset clock.
    assert result.reset_at == datetime(2026, 10, 13, 9, 15, 45, tzinfo=UTC)


def test_antigravity_quota_without_usage_has_no_reset() -> None:
    result = classify_antigravity(AGY_QUOTA_STDOUT)
    assert result.verdict is ExhaustionVerdict.QUOTA_EXHAUSTED
    assert result.reset_at is None


def test_antigravity_rate_success_and_auth() -> None:
    assert classify_antigravity(AGY_RATE_STDOUT).verdict is ExhaustionVerdict.RATE_LIMITED
    assert classify_antigravity(AGY_SUCCESS_STDOUT).verdict is ExhaustionVerdict.OTHER
    assert (
        classify_antigravity("", "AGY_ERROR: Not authenticated").verdict is ExhaustionVerdict.OTHER
    )
    assert parse_antigravity_usage("not json") is None
    assert parse_antigravity_usage(json.dumps({"status": "SUCCESS"})) is None


# ---------------------------------------------------------------------------
# Adapter mapping: QUOTA_EXHAUSTED -> interruption; RATE_LIMITED unchanged.
# ---------------------------------------------------------------------------


@pytest.fixture()
def worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for module in (
        "saberops.workers.codex",
        "saberops.workers.claude",
        "saberops.workers.opencode",
        "saberops.workers.antigravity",
    ):
        monkeypatch.setattr(f"{module}.GitManager.get_changed_paths", lambda path: [])
    return tmp_path


def _require_quota_interruption(result: WorkerResult, provider: str) -> None:
    assert result.provider == provider
    assert result.status is AttemptStatus.FAILED
    assert result.interruption_reason is WorkerInterruptionReason.QUOTA_EXHAUSTED
    # The orchestrator's continuation-after-quota path consumes the
    # interruption; the outcome must never be capability evidence.
    assert result.outcome is DispatchOutcome.PROVIDER_OR_RUNTIME_FAILURE
    assert "quota exhausted" in (result.error or "").lower()


def test_codex_adapter_maps_quota_to_interruption(worktree: Path) -> None:
    from saberops.workers.codex import CodexAdapter

    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        return ProcessResult(argv, 1, CODEX_QUOTA_STDOUT, "", 0.1)

    result = CodexAdapter(runner=runner).run(WorkerRequest("Do work", worktree, "gpt-5"))
    _require_quota_interruption(result, "codex")
    # M2-1: prose reset without timezone is a HINT clock.
    assert result.quota_reset_at is not None
    assert result.quota_reset_confidence == "HINT"


def test_codex_adapter_rate_limit_keeps_retry_behaviour(worktree: Path) -> None:
    from saberops.workers.codex import CodexAdapter

    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        return ProcessResult(argv, 1, CODEX_RATE_STDOUT, "", 0.1)

    result = CodexAdapter(runner=runner).run(WorkerRequest("Do work", worktree, "gpt-5"))
    assert result.status is AttemptStatus.FAILED
    assert result.interruption_reason is None
    assert result.outcome is DispatchOutcome.PROVIDER_OR_RUNTIME_FAILURE


def _claude_auth() -> str:
    return json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"})


def test_claude_adapter_maps_success_trap_to_interruption(worktree: Path) -> None:
    from saberops.workers.claude import ClaudeCodeAdapter

    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        if "auth" in argv:
            return ProcessResult(argv, 0, _claude_auth(), "", 0.1)
        return ProcessResult(argv, 1, CLAUDE_SESSION_STDOUT, "", 0.1)

    result = ClaudeCodeAdapter(runner=runner).run(WorkerRequest("Do work", worktree, "sonnet"))
    _require_quota_interruption(result, "anthropic")


def test_claude_adapter_rate_limit_keeps_retry_behaviour(worktree: Path) -> None:
    from saberops.workers.claude import ClaudeCodeAdapter

    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        if "auth" in argv:
            return ProcessResult(argv, 0, _claude_auth(), "", 0.1)
        return ProcessResult(argv, 1, CLAUDE_RATE_STDOUT, "", 0.1)

    result = ClaudeCodeAdapter(runner=runner).run(WorkerRequest("Do work", worktree, "sonnet"))
    assert result.status is AttemptStatus.FAILED
    assert result.interruption_reason is None


def test_opencode_adapter_maps_quota_to_interruption(worktree: Path) -> None:
    from saberops.workers.opencode import OpenCodeAdapter

    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        return ProcessResult(argv, 1, OPENCODE_ZEN_QUOTA_STDOUT, "", 0.1)

    result = OpenCodeAdapter(runner=runner).run(
        WorkerRequest("Do work", worktree, "opencode/claude-sonnet")
    )
    _require_quota_interruption(result, "opencode")


def test_opencode_adapter_passes_relative_reset_through(worktree: Path) -> None:
    from saberops.workers.opencode import OpenCodeAdapter

    before = datetime.now(UTC)

    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        return ProcessResult(argv, 1, OPENCODE_CLINEPASS_STDOUT, "", 0.1)

    result = OpenCodeAdapter(runner=runner).run(
        WorkerRequest("Do work", worktree, "opencode/claude-sonnet")
    )
    _require_quota_interruption(result, "opencode")
    assert result.quota_reset_at is not None
    reset = datetime.fromisoformat(result.quota_reset_at)
    assert 22 * 60 <= (reset - before).total_seconds() <= 24 * 60


def test_opencode_adapter_rate_limit_keeps_retry_behaviour(worktree: Path) -> None:
    from saberops.workers.opencode import OpenCodeAdapter

    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        return ProcessResult(argv, 1, OPENCODE_RATE_STDOUT, "", 0.1)

    result = OpenCodeAdapter(runner=runner).run(
        WorkerRequest("Do work", worktree, "opencode/claude-sonnet")
    )
    assert result.status is AttemptStatus.FAILED
    assert result.interruption_reason is None


def test_antigravity_adapter_maps_quota_to_interruption(worktree: Path) -> None:
    from saberops.workers.antigravity import AntigravityAdapter

    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        return ProcessResult(argv, 1, AGY_QUOTA_STDOUT, "", 0.1)

    result = AntigravityAdapter(runner=runner).run(WorkerRequest("Do work", worktree, "m-high"))
    _require_quota_interruption(result, "antigravity")


def test_antigravity_adapter_rate_limit_keeps_retry_behaviour(worktree: Path) -> None:
    from saberops.workers.antigravity import AntigravityAdapter

    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        return ProcessResult(argv, 1, AGY_RATE_STDOUT, "", 0.1)

    result = AntigravityAdapter(runner=runner).run(WorkerRequest("Do work", worktree, "m-high"))
    assert result.status is AttemptStatus.FAILED
    assert result.interruption_reason is None


# ---------------------------------------------------------------------------
# Quota evidence: exhaustion may only EXCLUDE; never metered failover.
# ---------------------------------------------------------------------------


def _seed_run(db: Database, tmp_path: Path, run_id: str) -> None:
    db.create_run(
        Run(
            id=run_id,
            task="plan-exhaustion probe",
            target_repo=str(tmp_path),
            base_commit="0" * 40,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.RUNNING,
            created_at=current_iso_timestamp(),
        )
    )


def test_record_exhaustion_writes_fresh_zero_evidence(tmp_path: Path) -> None:
    db = Database(tmp_path / "exh.db")
    _seed_run(db, tmp_path, "run-1")
    reset = datetime(2026, 10, 13, 9, 15, 45, tzinfo=UTC)
    state = record_exhaustion(db, provider="codex", run_id="run-1", reset_at=reset)
    assert state.provider == "codex"
    assert state.remaining_percent == 0.0
    # M2-1: no sticky BLOCK; exclusion via the seam (routing NORMAL).
    assert state.routing_state is RoutingState.NORMAL
    assert state.reset_at == reset_to_iso(reset)
    assert state.exclusion_id
    assert db.list_quota() == []
    observations = db.get_quota_observations_for_run("run-1")
    assert len(observations) == 1
    observation = observations[0]
    assert observation.freshness == "FRESH"
    assert observation.raw_value == 0.0
    assert observation.normalized_remaining_pct == 0.0
    assert observation.reset_at == reset_to_iso(reset)


def test_exhaustion_evidence_only_excludes_never_enables(tmp_path: Path) -> None:
    db = Database(tmp_path / "exh.db")
    _seed_run(db, tmp_path, "run-1")
    chain = [
        WorkerCandidate(provider="codex", model="gpt-5"),
        WorkerCandidate(provider="opencode", model="opencode/m"),
        WorkerCandidate(provider="anthropic", model="sonnet"),
    ]
    states: list[QuotaState] = [
        record_exhaustion(db, provider="codex", run_id="run-1"),
        record_exhaustion(db, provider="opencode", run_id="run-1"),
    ]
    # Canonical control-plane admission: exhausted pools are ineligible.
    assert quota_decision(chain[0], states).eligible is False
    assert quota_decision(chain[1], states).eligible is False
    assert quota_decision(chain[2], states).eligible is True


def test_exhaustion_never_fails_over_to_metered_route(tmp_path: Path) -> None:
    """Hard rule: exhaustion must never synthesize an API-key route.

    When every chain member is exhausted, routing ends with an empty
    chain -- never with an injected OmniRoute / direct_api candidate.
    The adapters likewise preserve the subscription provider identity
    instead of rewriting the route.
    """
    db = Database(tmp_path / "exh.db")
    _seed_run(db, tmp_path, "run-1")
    chain = [
        WorkerCandidate(provider="codex", model="gpt-5"),
        WorkerCandidate(provider="anthropic", model="sonnet"),
    ]
    states: list[QuotaState] = [
        record_exhaustion(db, provider="codex", run_id="run-1"),
        record_exhaustion(db, provider="anthropic", run_id="run-1"),
    ]
    survivors = [c for c in chain if quota_decision(c, states).eligible]
    assert survivors == []
    # No metered provider is admitted by exhaustion evidence: a provider
    # with no observation (e.g. omniroute) gains nothing and, crucially,
    # nothing in this module ever constructs a candidate for one.
    metered = WorkerCandidate(provider="omniroute", model="auto")
    assert quota_decision(metered, states).eligible is True  # no evidence against it...
    assert metered not in chain  # ...but exhaustion never adds it to the chain
    assert all(c.provider in {"codex", "anthropic"} for c in survivors)


def test_build_quota_observation_defaults() -> None:
    observation = build_quota_observation(provider="ANTHROPIC")
    assert observation.provider == "anthropic"
    assert observation.pool == "weekly"
    assert observation.freshness == "FRESH"
    assert observation.normalized_remaining_pct == 0.0
    assert observation.reset_at is None


# ---------------------------------------------------------------------------
# M2-1: window / model_scope / reset_confidence passthrough.
# ---------------------------------------------------------------------------


def test_m21_claude_window_and_scope() -> None:
    from saberops.workers.exhaustion import classify_claude as _cc

    out = _cc(CLAUDE_WEEKLY_STDOUT)
    assert out.verdict is ExhaustionVerdict.QUOTA_EXHAUSTED
    assert out.window == "weekly"
    assert out.reset_confidence == "EXACT"


def test_m21_claude_opus_scope() -> None:
    from saberops.workers.exhaustion import classify_claude as _cc

    stdout = _line(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "api_error_status": 429,
            "result": "You've hit your Opus limit \u00b7 resets Oct 10, 2am (UTC)",
        }
    )
    out = _cc(stdout, now=datetime(2026, 10, 1, 12, 0, tzinfo=UTC))
    assert out.window == "weekly"
    assert out.model_scope == "opus"
    assert out.reset_confidence == "PARSED"


def test_m21_opencode_window_and_parsed_reset() -> None:
    out = classify_opencode(
        OPENCODE_CLINEPASS_STDOUT, now=datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
    )
    assert out.window == "weekly"
    assert out.reset_confidence == "PARSED"
    assert out.reset_at is not None


def test_m21_codex_hint_confidence() -> None:

    out = classify_codex(CODEX_QUOTA_STDOUT, tz=UTC)
    assert out.reset_confidence == "HINT"
    assert out.reset_at is not None


def test_m21_record_exhaustion_writes_exclusion_not_quota_row(tmp_path: Path) -> None:
    from saberops.capacity.store import list_active_exclusions

    db = Database(tmp_path / "m21.db")
    _seed_run(db, tmp_path, "run-1")
    reset = datetime(2026, 10, 13, 9, 15, 45, tzinfo=UTC)
    state = record_exhaustion(
        db, provider="codex", model="gpt-5", window="weekly",
        reset_at=reset, reset_confidence="EXACT", run_id="run-1",
    )
    assert db.list_quota() == []
    active = list_active_exclusions(db, now=datetime(2026, 10, 11, 12, 0, tzinfo=UTC))
    assert len(active) == 1
    assert active[0]["window_id"] == "weekly"
    assert state.exclusion_confidence == "EXACT"


# ---------------------------------------------------------------------------
# --- folded from tests/test_p2_plan_lanes.py (P2) ---
# ---------------------------------------------------------------------------

PLAN_ID = "p2-rig"


# ---------------------------------------------------------------------------
# Rig helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


@pytest.fixture()
def planner(rig: RigEnvironment) -> Any:
    """A live planning session: the MCP planning lease held by this process."""
    lease = OrchestratorLease()
    assert lease.acquire() is True
    try:
        yield lease
    finally:
        lease.release()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _spec(**fields: Any) -> dict[str, Any]:
    """Build one lane spec with an explicit, mypy-stable value type."""
    return dict(fields)


def _lane_block(lane: Mapping[str, Any]) -> list[str]:
    machine: dict[str, Any] = {
        "id": lane["id"],
        "wave": lane.get("wave", "0"),
        "depends_on": list(lane.get("needs", ())),
        "run": lane.get("run", "job"),
    }
    if machine["run"] == "job":
        machine["size"] = lane.get("size", "S")
        machine["effort"] = lane.get("effort", "low")
        if lane.get("difficulty"):
            machine["difficulty"] = lane["difficulty"]
    needs = ", ".join(lane.get("needs", ())) or "none"
    return [
        f"### {lane['id']}. {lane.get('title', lane['id'])}",
        "",
        f"- **Why:** {lane.get('why', 'the plan needs this lane')}",
        f"- **Do:** {lane.get('do', 'make the change')}",
        f"- **Out of scope:** {lane.get('out_of_scope', 'none')}",
        "- **Done when:**",
        f"  - {lane.get('done', 'the change is checked')}",
        f"- **Needs:** {needs}",
        "",
        "```plan",
        json.dumps(machine, sort_keys=True),
        "```",
        "",
    ]


def _write_plan(
    rig: RigEnvironment, lanes: Sequence[Mapping[str, Any]], *, plan_id: str = PLAN_ID
) -> Path:
    lines = [
        f"# SaberOps plan: {plan_id}",
        "",
        "```plan",
        json.dumps({"format": "saberops-plan/1", "plan_id": plan_id, "base": "main"}),
        "```",
        "",
        "## Wave 0",
        "",
    ]
    for lane in lanes:
        lines.extend(_lane_block(lane))
    path = rig.repo / "PLAN.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    _git(rig.repo, "add", "PLAN.md")
    _git(rig.repo, "commit", "-m", "plan: activate p2-rig")
    return path


def _activate(
    rig: RigEnvironment,
    lanes: Sequence[Mapping[str, Any]],
    *,
    owner_initiated: bool = True,
) -> Any:
    path = _write_plan(rig, lanes)
    return submit_plan_file(
        rig.db(),
        repo=rig.repo,
        plan_path=path,
        owner_initiated=owner_initiated,
    )


def _tick(db: Database) -> Any:
    """One scheduler tick with a launcher that records dispatch and spawns nothing."""
    tick = run_scheduler_loop(
        db,
        once=True,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
        run_launcher=lambda job, decision, run_id: run_id,
    )
    assert tick is not None and tick.ran is True, tick
    return tick


def _dispatched(tick: Any) -> list[str]:
    return [
        decision.job.job_id
        for decision in tick.decisions
        if isinstance(decision, DispatchDecision)
    ]


def _lane_job(db: Database, lane_id: str, *, plan_id: str = PLAN_ID) -> Job | None:
    plan = get_plan(db, plan_id)
    assert plan is not None
    view = project_plan(db, plan).view(lane_id)
    assert view is not None
    if view.job_id is None:
        return None
    return store.get_job(db, view.job_id)


def _plan_jobs(db: Database, *, plan_id: str = PLAN_ID) -> list[Job]:
    return [
        job for job in list_jobs(db, limit=500) if job.caller_id == f"plan:{plan_id}"
    ]


def _complete_and_accept(rig: RigEnvironment, db: Database, job: Job) -> str:
    """Finish a QUEUED lane job on a real run row and record its acceptance."""
    provenance = mint_run_provenance(rig.repo, "p2 lane")
    now = current_iso_timestamp()
    db.create_run(
        Run(
            id=provenance.run_id,
            task="p2 lane",
            target_repo=str(rig.repo),
            base_commit=rig.base_sha,
            tier=Tier.T1,
            training_allowed=True,
            gate_command=rig.gate_command,
            status=RunStatus.COMPLETED,
            created_at=now,
            completed_at=now,
            project_id=provenance.project_id,
            project_identity_json=provenance.identity.to_json(),
            objective_id=provenance.objective_id,
            config_json=json.dumps({"review_enabled": True}),
        )
    )
    store.mark_dispatched(db, job.job_id, provenance.run_id)
    store.reconcile_transition(db, job.job_id, to=JobState.SUCCEEDED)
    db.record_event(provenance.run_id, "run_accepted", payload={"candidate_sha": "c" * 40})
    return provenance.run_id


def _fail(rig: RigEnvironment, db: Database, job: Job) -> None:
    store.mark_dispatched(db, job.job_id, "run_p2_failed")
    store.reconcile_transition(
        db, job.job_id, to=JobState.FAILED, failure_reason=RUN_FAILED
    )


def _commit_file(rig: RigEnvironment, name: str) -> str:
    (rig.repo / name).write_text("accepted lane moved HEAD\n", encoding="utf-8")
    _git(rig.repo, "add", name)
    _git(rig.repo, "commit", "-m", f"accept: {name}")
    return _git(rig.repo, "rev-parse", "HEAD")


LANES_A_B_C: list[dict[str, Any]] = [
    {"id": "A", "title": "Root lane"},
    {"id": "B", "title": "Dependent lane", "needs": ["A"]},
    {"id": "C", "title": "Independent lane"},
]


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Done-when: parallel ready lanes, held dependent
# ---------------------------------------------------------------------------


def test_lane_difficulty_reaches_the_submitted_job(
    rig: RigEnvironment, planner: Any
) -> None:
    """Covers: H1 (a lane's difficulty is a requirement of its job)."""
    from saberops.jobs.models import Difficulty

    db = rig.db()
    submission = _activate(
        rig,
        [
            {"id": "H", "title": "Hard lane", "difficulty": "hard"},
            {"id": "R", "title": "Routine lane"},
        ],
    )
    assert set(submission.submitted) == {"H", "R"}
    hard = _lane_job(db, "H")
    routine = _lane_job(db, "R")
    assert hard is not None and hard.requirements.difficulty is Difficulty.HARD
    assert routine is not None and routine.requirements.difficulty is Difficulty.ROUTINE


@pytest.mark.packaged_routing_default
def test_ready_lanes_submit_in_parallel_and_hold_the_dependent(
    rig: RigEnvironment, planner: Any
) -> None:
    db = rig.db()
    submission = _activate(rig, LANES_A_B_C)
    assert set(submission.submitted) == {"A", "C"}
    assert submission.paused is None

    a_job = _lane_job(db, "A")
    c_job = _lane_job(db, "C")
    assert a_job is not None and c_job is not None
    assert _lane_job(db, "B") is None

    tick = _tick(db)
    dispatched = set(_dispatched(tick))
    assert {a_job.job_id, c_job.job_id} <= dispatched
    assert _lane_job(db, "B") is None

    plan = get_plan(db, PLAN_ID)
    assert plan is not None
    view = project_plan(db, plan).view("B")
    assert view is not None
    assert view.state == "held"
    assert "dependency_pending" in view.reasons


@pytest.mark.packaged_routing_default
def test_dependent_lane_starts_after_accept_on_the_new_head(
    rig: RigEnvironment, planner: Any
) -> None:
    db = rig.db()
    _activate(rig, LANES_A_B_C)
    a_job = _lane_job(db, "A")
    assert a_job is not None and a_job.state == JobState.QUEUED
    _complete_and_accept(rig, db, a_job)
    new_head = _commit_file(rig, "accepted.txt")

    tick = _tick(db)
    b_job = _lane_job(db, "B")
    assert b_job is not None
    assert b_job.base_sha == new_head
    assert b_job.job_id in _dispatched(tick)
    assert "p2-rig:B" in tick.plan_lanes_submitted


@pytest.mark.packaged_routing_default
def test_second_tick_submits_nothing_twice(rig: RigEnvironment, planner: Any) -> None:
    db = rig.db()
    _activate(rig, LANES_A_B_C)
    assert len(_plan_jobs(db)) == 2

    # The scheduler tick calls this reconciler before reading the queue; a
    # second pass must find every lane already mapped and submit nothing.
    again = reconcile_plan_lanes(db)
    assert again[0].submitted == ()
    assert again[0].recovered == ()
    assert len(_plan_jobs(db)) == 2


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Done-when: owner lanes
# ---------------------------------------------------------------------------


def test_owner_lane_is_never_submitted_and_done_unblocks_its_dependent(
    rig: RigEnvironment, planner: Any
) -> None:
    db = rig.db()
    submission = _activate(
        rig,
        [
            _spec(id="O", title="Captain check", run="owner"),
            _spec(id="D", title="After the captain", needs=["O"]),
        ],
    )
    assert submission.submitted == ()
    assert _plan_jobs(db) == []
    view = project_plan(db, get_plan(db, PLAN_ID)).view("O")  # type: ignore[arg-type]
    assert view is not None and view.state == "owner"

    done = mark_owner_lane_done(
        db, plan_id=PLAN_ID, lane_id="O", evidence="captain confirmed the manual step"
    )
    assert done.state == "done"
    # Recording completion alone does not submit; the next tick does.
    assert _lane_job(db, "D") is None

    tick = _tick(db)
    d_job = _lane_job(db, "D")
    assert d_job is not None
    assert d_job.job_id in _dispatched(tick)


@pytest.mark.packaged_routing_default
def test_cli_plan_file_submit_and_done(rig: RigEnvironment, planner: Any) -> None:
    path = _write_plan(
        rig,
        [
            _spec(id="O", title="Captain check", run="owner"),
            _spec(id="D", title="After the captain", needs=["O"]),
        ],
    )
    submitted = rig.run_cli(
        "plan-file", "submit", str(path), "--repo", str(rig.repo), "--json"
    )
    assert submitted.returncode == 0, submitted.stderr
    payload = json.loads(submitted.stdout)
    assert payload["ok"] is True
    assert payload["submitted"] == []

    done = rig.run_cli(
        "plan-file",
        "done",
        "O",
        "--plan",
        PLAN_ID,
        "--evidence",
        "captain confirmed",
        "--json",
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["state"] == "done"

    tick = _tick(rig.db())
    d_job = _lane_job(rig.db(), "D")
    assert d_job is not None
    assert d_job.job_id in _dispatched(tick)


@pytest.mark.packaged_routing_default
def test_a_job_lane_cannot_be_marked_done_by_the_owner(rig: RigEnvironment, planner: Any) -> None:
    db = rig.db()
    _activate(rig, [_spec(id="A", title="Root lane")])
    with pytest.raises(plan_runner.PlanRunnerError, match="job lane"):
        mark_owner_lane_done(db, plan_id=PLAN_ID, lane_id="A", evidence="nope")


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Done-when: failure, crash safety, pause gates
# ---------------------------------------------------------------------------


def test_failed_lane_blocks_its_dependent_and_leaves_independents_alone(
    rig: RigEnvironment, planner: Any
) -> None:
    db = rig.db()
    _activate(rig, LANES_A_B_C)
    a_job = _lane_job(db, "A")
    c_job = _lane_job(db, "C")
    assert a_job is not None and c_job is not None
    _fail(rig, db, a_job)

    _tick(db)
    assert _lane_job(db, "B") is None
    plan = get_plan(db, PLAN_ID)
    assert plan is not None
    view = project_plan(db, plan).view("B")
    assert view is not None
    assert "dependency_blocked" in view.reasons
    independent = store.get_job(db, c_job.job_id)
    assert independent is not None
    assert independent.state in {JobState.QUEUED, JobState.RUNNING}


@pytest.mark.packaged_routing_default
def test_crash_between_submit_and_mapping_does_not_duplicate(
    rig: RigEnvironment, planner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = rig.db()
    original = plan_runner._write_lane_job
    calls = {"n": 0}

    def flaky(*args: Any, **kwargs: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash between submit and mapping write")
        original(*args, **kwargs)

    monkeypatch.setattr(plan_runner, "_write_lane_job", flaky)
    submission = _activate(rig, [_spec(id="A", title="Root lane")])
    assert submission.error is not None
    assert _lane_job(db, "A") is None
    assert len(_plan_jobs(db)) == 1

    monkeypatch.setattr(plan_runner, "_write_lane_job", original)
    result = reconcile_plan_lanes(db, owner_initiated=True)
    assert result[0].recovered == ("A",)
    jobs = _plan_jobs(db)
    assert len(jobs) == 1
    assert _lane_job(db, "A") is not None
    assert _lane_job(db, "A").job_id == jobs[0].job_id  # type: ignore[union-attr]


@pytest.mark.packaged_routing_default
def test_reconciler_submits_nothing_without_a_planning_session(
    rig: RigEnvironment,
) -> None:
    # F24: the lane seam is about absence, so close the rig's attended terminal.
    rig.end_attendance()
    db = rig.db()
    submission = _activate(rig, LANES_A_B_C, owner_initiated=False)
    assert submission.submitted == ()
    assert submission.paused == NO_PLANNING_SESSION
    assert _plan_jobs(db) == []

    lease = OrchestratorLease()
    assert lease.acquire() is True
    try:
        result = reconcile_plan_lanes(db)
        assert set(result[0].submitted) == {"A", "C"}
    finally:
        lease.release()


@pytest.mark.packaged_routing_default
def test_f17_gate_pauses_every_lane_submission(
    rig: RigEnvironment, planner: Any
) -> None:
    db = rig.db()
    set_lane_submit_gate(lambda _db: "paused: no planning session")
    try:
        submission = _activate(rig, LANES_A_B_C, owner_initiated=True)
    finally:
        set_lane_submit_gate(None)
    assert submission.submitted == ()
    assert submission.paused == "paused: no planning session"
    assert _plan_jobs(db) == []

    # Clearing the gate lets the ordinary reconciler submit on the next tick.
    _tick(db)
    assert len(_plan_jobs(db)) == 2


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# MCP surface
# ---------------------------------------------------------------------------


def test_mcp_submit_plan_is_path_only_and_repo_confined(
    rig: RigEnvironment, planner: Any
) -> None:
    path = _write_plan(rig, LANES_A_B_C)
    db = rig.db()
    ledger = EventLedger()
    registry = build_default_registry(
        ServerContext(
            db_path=db.db_path,
            questions_store=rig.root / "questions.json",
            ledger=ledger,
            lease=planner,
        )
    )
    payload = registry.call(
        "submit_plan", {"repo": str(rig.repo), "plan_path": str(path)}
    )
    assert payload["plan_id"] == PLAN_ID
    assert set(payload["submitted"]) == {"A", "C"}
    assert payload["v"] == 1

    events = ledger.events()
    assert [event.type for event in events].count("plan_submitted") == 1
    lane_events = [event for event in events if event.type == "plan_lane_submitted"]
    assert {event.payload["lane_id"] for event in lane_events} == {"A", "C"}

    with pytest.raises(InvalidParamsError):
        registry.call(
            "submit_plan", {"repo": str(rig.repo), "plan_path": "../outside.md"}
        )

    # Re-submitting identical content is a replay: no new jobs, no ledger
    # conflict, no duplicate lane events.
    replay = registry.call(
        "submit_plan", {"repo": str(rig.repo), "plan_path": str(path)}
    )
    assert replay["submitted"] == []
    assert len(_plan_jobs(db)) == 2
    assert len(ledger.events()) == len(events)


@pytest.mark.packaged_routing_default
def test_plan_events_are_recorded_once(rig: RigEnvironment, planner: Any) -> None:
    db = rig.db()
    _activate(rig, LANES_A_B_C)
    reconcile_plan_lanes(db)
    reconcile_plan_lanes(db)
    with db.owner_db._get_connection() as conn:
        rows = conn.execute(
            "SELECT kind, event_key FROM plan_events WHERE plan_id = ?", (PLAN_ID,)
        ).fetchall()
    keys = [str(row["event_key"]) for row in rows]
    assert len(keys) == len(set(keys))
    kinds = {str(row["kind"]) for row in rows}
    assert "plan_submitted" in kinds
    assert "plan_lane_submitted" in kinds


# ---------------------------------------------------------------------------
# --- folded from tests/test_p3_plan_state.py (P3) ---
# ---------------------------------------------------------------------------

_p3_PLAN_ID = "p3-rig"


# ---------------------------------------------------------------------------
# Rig helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def _p3_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


@pytest.fixture()
def _p3_planner(_p3_rig: RigEnvironment) -> Any:
    """A live planning session: the MCP planning lease held by this process."""
    lease = OrchestratorLease()
    assert lease.acquire() is True
    try:
        yield lease
    finally:
        lease.release()


def _p3_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _p3_lane_block(lane: Mapping[str, Any]) -> list[str]:
    machine: dict[str, Any] = {
        "id": lane["id"],
        "wave": lane.get("wave", "0"),
        "depends_on": list(lane.get("needs", ())),
        "run": lane.get("run", "job"),
    }
    if machine["run"] == "job":
        machine["size"] = lane.get("size", "S")
        machine["effort"] = lane.get("effort", "low")
    needs = ", ".join(lane.get("needs", ())) or "none"
    return [
        f"### {lane['id']}. {lane.get('title', lane['id'])}",
        "",
        f"- **Why:** {lane.get('why', 'the plan needs this lane')}",
        f"- **Do:** {lane.get('do', 'make the change')}",
        f"- **Out of scope:** {lane.get('out_of_scope', 'none')}",
        "- **Done when:**",
        f"  - {lane.get('done', 'the change is checked')}",
        f"- **Needs:** {needs}",
        "",
        "```plan",
        json.dumps(machine, sort_keys=True),
        "```",
        "",
    ]


def _p3_write_plan(
    _p3_rig: RigEnvironment, lanes: Sequence[Mapping[str, Any]], *, plan_id: str = _p3_PLAN_ID
) -> Path:
    lines = [
        f"# SaberOps plan: {plan_id}",
        "",
        "```plan",
        json.dumps({"format": "saberops-plan/1", "plan_id": plan_id, "base": "main"}),
        "```",
        "",
        "## Wave 0",
        "",
    ]
    for lane in lanes:
        lines.extend(_p3_lane_block(lane))
    path = _p3_rig.repo / "PLAN.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    _p3_git(_p3_rig.repo, "add", "PLAN.md")
    _p3_git(_p3_rig.repo, "commit", "-m", f"plan: activate {plan_id}")
    return path


def _p3_activate(_p3_rig: RigEnvironment, lanes: Sequence[Mapping[str, Any]]) -> Any:
    path = _p3_write_plan(_p3_rig, lanes)
    return submit_plan_file(
        _p3_rig.db(), repo=_p3_rig.repo, plan_path=path, owner_initiated=True
    )


def _p3_tick(db: Database) -> Any:
    tick = run_scheduler_loop(
        db,
        once=True,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
        run_launcher=lambda job, decision, run_id: run_id,
    )
    assert tick is not None and tick.ran is True, tick
    return tick


def _p3_lane_job(db: Database, lane_id: str) -> Job | None:
    plan = get_plan(db, _p3_PLAN_ID)
    assert plan is not None
    view = project_plan(db, plan).view(lane_id)
    assert view is not None
    if view.job_id is None:
        return None
    return store.get_job(db, view.job_id)


def _finish_lane(
    _p3_rig: RigEnvironment,
    db: Database,
    job: Job,
    *,
    accept: bool,
    provider: str = "codex",
    model: str = "gpt-5.6-terra",
    verdict: ReviewVerdict = ReviewVerdict.PASS,
) -> str:
    """Finish one lane on a real run row with attempt, check and review."""
    current = store.get_job(db, job.job_id)
    assert current is not None
    provenance = mint_run_provenance(_p3_rig.repo, f"p3 lane {job.job_id}")
    run_id = current.current_run_id or provenance.run_id
    if current.current_run_id is None:
        store.mark_dispatched(db, job.job_id, run_id)
    base = current.base_sha or _p3_rig.base_sha
    now = current_iso_timestamp()
    db.create_run(
        Run(
            id=run_id,
            task=f"p3 lane {job.job_id}",
            target_repo=str(_p3_rig.repo),
            base_commit=base,
            tier=Tier.T1,
            training_allowed=True,
            gate_command=_p3_rig.gate_command,
            status=RunStatus.COMPLETED,
            created_at=now,
            completed_at=now,
            final_attempt_id=f"{run_id}_a1",
            project_id=provenance.project_id,
            project_identity_json=provenance.identity.to_json(),
            objective_id=provenance.objective_id,
            config_json=json.dumps({"review_enabled": True}),
        )
    )
    db.create_attempt(
        Attempt(
            id=f"{run_id}_a1",
            run_id=run_id,
            attempt_number=1,
            provider=provider,
            model=model,
            worktree_path=str(_p3_rig.root / "worktrees" / run_id / "a1"),
            branch_name=f"orch/{run_id}/a1",
            status=AttemptStatus.SUCCESS,
            commit_sha=base,
            created_at=now,
            completed_at=now,
            base_sha=base,
        )
    )
    db.create_check(
        CheckResult(
            id=f"check_{run_id}",
            attempt_id=f"{run_id}_a1",
            gate_command=_p3_rig.gate_command,
            exit_code=0,
            stdout="ok",
            stderr="",
            passed=True,
            created_at=now,
        )
    )
    db.create_review(
        ReviewResult(
            id=f"review_{run_id}",
            run_id=run_id,
            provider="anthropic",
            model="claude-sonnet-4-6",
            verdict=verdict,
            summary="independent review",
            details="",
            created_at=now,
        )
    )
    store.reconcile_transition(db, job.job_id, to=JobState.SUCCEEDED)
    if accept:
        db.record_event(run_id, "run_accepted", payload={"candidate_sha": base})
    return run_id


def _p3_fail(db: Database, job: Job) -> None:
    current = store.get_job(db, job.job_id)
    assert current is not None
    if current.state is JobState.QUEUED:
        store.mark_dispatched(db, job.job_id, "run_p3_failed")
    store.reconcile_transition(db, job.job_id, to=JobState.FAILED, failure_reason=RUN_FAILED)


def _state_file(_p3_rig: RigEnvironment) -> Path:
    plan = get_plan(_p3_rig.db(), _p3_PLAN_ID)
    assert plan is not None
    return (
        owner_state_dir()
        / "plans"
        / plan.project_id
        / plan.plan_id
        / "state.md"
    )


def _plan_row(text: str, lane_id: str) -> str:
    for line in text.splitlines():
        if line.startswith(f"| {lane_id} |"):
            return line
    raise AssertionError(f"lane {lane_id} missing from:\n{text}")


def _run_real_job(_p3_rig: RigEnvironment) -> Run:
    _p3_rig.set_worker_mode("commit", target_file="lane.txt", content="lane\n")
    config: RunConfig = resolve_effective_run_config(
        RunRequest(
            task="p3 real lane",
            repo_path=_p3_rig.repo,
            provider_override="codex",
            model_override="gpt-5.6-terra",
            max_attempts=1,
            # No test-only phase deadlines (H60, ADR-0117): the product's own
            # bounds apply and ``wait_for_run`` fails only on a stall.
            review_enabled=True,
        )
    )
    started = RunSupervisor(db=_p3_rig.db()).start_supervised_run(config)
    return _p3_rig.wait_for_run(started.run_id)


LANES: list[dict[str, Any]] = [
    {"id": "A", "title": "Root lane", "wave": "0"},
    {"id": "B", "title": "Dependent lane", "needs": ["C"], "wave": "1"},
    {"id": "O", "title": "Owner check", "run": "owner", "wave": "2"},
    {"id": "C", "title": "Independent lane", "wave": "0"},
]


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Done-when: the ledger matches the records
# ---------------------------------------------------------------------------


def test_state_ledger_matches_records(_p3_rig: RigEnvironment, _p3_planner: Any) -> None:
    db = _p3_rig.db()
    _p3_activate(_p3_rig, LANES)

    a_job = _p3_lane_job(db, "A")
    c_job = _p3_lane_job(db, "C")
    assert a_job is not None and c_job is not None
    run_id = _finish_lane(_p3_rig, db, a_job, accept=True)
    _finish_lane(_p3_rig, db, c_job, accept=False, provider="opencode", model="deepseek-v4-flash")

    plan = get_plan(db, _p3_PLAN_ID)
    assert plan is not None

    from saberops.plan_state import project_plan_state, render_plan_state_markdown

    projection = project_plan_state(db, plan)
    text = render_plan_state_markdown(projection)

    accepted = projection.lane("A")
    candidate = projection.lane("C")
    held = projection.lane("B")
    owner = projection.lane("O")
    assert accepted is not None and candidate is not None
    assert held is not None and owner is not None

    assert accepted.state == "accepted"
    assert accepted.job_id == a_job.job_id
    assert accepted.worker == "codex"
    assert accepted.model == "gpt-5.6-terra"
    assert accepted.branch == f"orch/{run_id}/a1"
    assert accepted.commit == a_job.base_sha
    assert accepted.run_id == run_id
    assert accepted.check_id == f"check_{run_id}"
    assert accepted.review_id == f"review_{run_id}"

    assert candidate.state == "candidate"
    assert candidate.worker == "opencode"
    assert candidate.model == "deepseek-v4-flash"

    assert held.state == "held"
    assert "dependency_pending" in held.reasons
    assert owner.state == "owner"
    assert owner.owner is True

    a_row = _plan_row(text, "A")
    assert "| accepted |" in a_row
    assert "codex/gpt-5.6-terra" in a_row
    assert f"orch/{run_id}/a1" in a_row
    assert a_job.base_sha in a_row
    assert f"run:{run_id}" in a_row
    assert f"check:check_{run_id}" in a_row
    assert f"review:review_{run_id}" in a_row
    assert f"/runs/{run_id}" in a_row

    assert "| candidate |" in _plan_row(text, "C")
    assert "| owner |" in _plan_row(text, "O")
    assert "| held |" in _plan_row(text, "B")
    assert "## Landing queue" in text
    assert "1. C - candidate ready for accept" in text


@pytest.mark.packaged_routing_default
def test_projection_reads_a_project_local_run(
    _p3_rig: RigEnvironment, _p3_planner: Any
) -> None:
    """Run state may live in the owning project store, not the owner database."""
    from saberops.plan_state import project_plan_state
    from saberops.runtime import project_db_path_for_repo

    db = _p3_rig.db()
    _p3_activate(_p3_rig, [{"id": "A", "title": "Root lane"}])
    job = _p3_lane_job(db, "A")
    plan = get_plan(db, _p3_PLAN_ID)
    assert job is not None and plan is not None

    provenance = mint_run_provenance(_p3_rig.repo, "p3 project run")
    run_id = provenance.run_id
    base = job.base_sha
    now = current_iso_timestamp()
    project_db = Database(project_db_path_for_repo(_p3_rig.repo), owner_db=db)
    project_db.create_run(
        Run(
            id=run_id,
            task="p3 project run",
            target_repo=str(_p3_rig.repo),
            base_commit=base,
            tier=Tier.T1,
            training_allowed=True,
            gate_command=_p3_rig.gate_command,
            status=RunStatus.COMPLETED,
            created_at=now,
            completed_at=now,
            final_attempt_id=f"{run_id}_a1",
            project_id=provenance.project_id,
            project_identity_json=provenance.identity.to_json(),
            objective_id=provenance.objective_id,
            config_json=json.dumps({"review_enabled": True}),
        )
    )
    project_db.create_attempt(
        Attempt(
            id=f"{run_id}_a1",
            run_id=run_id,
            attempt_number=1,
            provider="opencode",
            model="deepseek-v4-flash",
            worktree_path=str(_p3_rig.root / "worktrees" / run_id / "a1"),
            branch_name=f"orch/{run_id}/a1",
            status=AttemptStatus.SUCCESS,
            commit_sha=base,
            created_at=now,
            completed_at=now,
            base_sha=base,
        )
    )
    project_db.create_check(
        CheckResult(
            id=f"check_{run_id}",
            attempt_id=f"{run_id}_a1",
            gate_command=_p3_rig.gate_command,
            exit_code=0,
            stdout="ok",
            stderr="",
            passed=True,
            created_at=now,
        )
    )
    project_db.create_review(
        ReviewResult(
            id=f"review_{run_id}",
            run_id=run_id,
            provider="anthropic",
            model="claude-sonnet-4-6",
            verdict=ReviewVerdict.PASS,
            summary="independent review",
            details="",
            created_at=now,
        )
    )
    project_db.record_event(run_id, "run_accepted", payload={"candidate_sha": base})
    store.mark_dispatched(db, job.job_id, run_id)
    store.reconcile_transition(db, job.job_id, to=JobState.SUCCEEDED)

    lane = project_plan_state(db, plan).lane("A")
    assert lane is not None
    assert lane.state == "accepted"
    assert lane.worker == "opencode"
    assert lane.model == "deepseek-v4-flash"
    assert lane.branch == f"orch/{run_id}/a1"
    assert lane.commit == base
    assert lane.check_id == f"check_{run_id}"
    assert lane.review_id == f"review_{run_id}"


@pytest.mark.packaged_routing_default
def test_state_file_updates_within_one_tick_after_accept_and_fail(
    _p3_rig: RigEnvironment, _p3_planner: Any
) -> None:
    db = _p3_rig.db()
    _p3_activate(_p3_rig, LANES)
    path = _state_file(_p3_rig)
    assert path.is_file()
    assert "| queued (NEW) |" in _plan_row(path.read_text(encoding="utf-8"), "A")

    a_job = _p3_lane_job(db, "A")
    c_job = _p3_lane_job(db, "C")
    assert a_job is not None and c_job is not None
    _finish_lane(_p3_rig, db, a_job, accept=False)

    _p3_tick(db)
    text = path.read_text(encoding="utf-8")
    assert "| candidate |" in _plan_row(text, "A")
    assert "1. A - candidate ready for accept" in text

    # An unchanged projection is not rewritten.
    from saberops.plan_state import render_active_plan_states

    render_active_plan_states(db)  # settle to the post-tick record state
    assert render_active_plan_states(db) == ()

    # A failure becomes visible within the next tick.
    _p3_fail(db, c_job)
    _p3_tick(db)
    text = path.read_text(encoding="utf-8")
    assert "| failed (RUN_FAILED) |" in _plan_row(text, "C")
    assert "- C - failed (RUN_FAILED)" in text
    assert "Accept lane A's candidate" in text

    # An acceptance becomes visible within the next tick.
    refreshed = store.get_job(db, a_job.job_id)
    assert refreshed is not None
    run_id = refreshed.current_run_id
    assert run_id is not None
    db.record_event(run_id, "run_accepted", payload={"candidate_sha": a_job.base_sha})
    _p3_tick(db)
    text = path.read_text(encoding="utf-8")
    assert "| accepted |" in _plan_row(text, "A")
    assert "1. A - candidate ready for accept" not in text
    assert "Refresh lane" not in text


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Done-when: adoption keeps the checkout clean and acceptance working
# ---------------------------------------------------------------------------


def test_adopt_creates_ignored_link_and_accept_still_works(
    _p3_rig: RigEnvironment, _p3_planner: Any
) -> None:
    db = _p3_rig.db()
    _p3_activate(_p3_rig, [{"id": "A", "title": "Root lane"}])
    plan = get_plan(db, _p3_PLAN_ID)
    assert plan is not None

    result = adopt_state_file(db, plan)
    link = _p3_rig.repo / "STATE.md"
    assert link.is_symlink()
    assert Path(result["canonical"]) == _state_file(_p3_rig)
    assert Path(result["canonical"]).is_file()
    assert link.read_text(encoding="utf-8").startswith("# Plan state: p3-rig")
    assert _p3_git(_p3_rig.repo, "status", "--porcelain") == ""
    exclude = (_p3_rig.repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert "STATE.md" in exclude.splitlines()

    # Idempotent: a second adopt changes nothing and still refuses a real file.
    again = adopt_state_file(db, plan)
    assert Path(again["link"]) == link
    assert _p3_git(_p3_rig.repo, "status", "--porcelain") == ""

    # A real file is never replaced.
    (_p3_rig.repo / "STATE.md").unlink()
    (_p3_rig.repo / "STATE.md").write_text("owner notes\n", encoding="utf-8")
    with pytest.raises(PlanStateError):
        adopt_state_file(db, plan)
    (_p3_rig.repo / "STATE.md").unlink()
    assert _p3_git(_p3_rig.repo, "status", "--porcelain") == ""

    # A worker worktree never receives the link.
    linked = _p3_rig.root / "linked-worktree"
    linked.mkdir()
    (linked / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    with pytest.raises(PlanStateError):
        adopt_state_file(db, replace(plan, repo=str(linked)))
    assert not (linked / "STATE.md").exists()

    # The clean tree is exactly the acceptance guard, and a real accept works.
    assert _p3_git(_p3_rig.repo, "status", "--porcelain") == ""
    run = _run_real_job(_p3_rig)
    assert run.status is RunStatus.COMPLETED, run.result_summary
    assert _p3_git(_p3_rig.repo, "status", "--porcelain") == ""
    accepted = AcceptEngine(db).accept_run(run.id)
    assert accepted.accepted is True
    attempt = db.get_attempts_for_run(run.id)[-1]
    assert not (Path(attempt.worktree_path) / "STATE.md").exists()


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Refresh chain
# ---------------------------------------------------------------------------


def test_refresh_links_the_new_run_into_the_job_chain(
    _p3_rig: RigEnvironment, _p3_planner: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _p3_rig.db()
    _p3_activate(_p3_rig, [{"id": "A", "title": "Root lane"}])
    job = _p3_lane_job(db, "A")
    assert job is not None
    source = _run_real_job(_p3_rig)
    store.mark_dispatched(db, job.job_id, source.id)
    store.reconcile_transition(db, job.job_id, to=JobState.SUCCEEDED)
    before = store.get_job(db, job.job_id)
    assert before is not None and before.run_ids == (source.id,)

    (_p3_rig.repo / "owner.txt").write_text("moved\n", encoding="utf-8")
    _p3_git(_p3_rig.repo, "add", "owner.txt")
    _p3_git(_p3_rig.repo, "commit", "-m", "owner moves target")

    code = cli_main(["refresh", source.id, "--db", str(db.db_path), "--json"])
    out = capsys.readouterr().out
    payload = json.loads(out[out.index("{") :])
    assert code == 0
    refreshed = payload["run_id"]
    assert refreshed != source.id

    after = store.get_job(db, job.job_id)
    assert after is not None
    assert after.run_ids == (source.id, refreshed)
    assert job_is_accepted(db, after) is False
    db.record_event(refreshed, "run_accepted", payload={"candidate_sha": payload["candidate_sha"]})
    after = store.get_job(db, job.job_id)
    assert after is not None and job_is_accepted(db, after) is True


# ---------------------------------------------------------------------------
# MCP read paths
# ---------------------------------------------------------------------------


def _registry(_p3_rig: RigEnvironment, db: Database) -> Any:
    return build_default_registry(
        ServerContext(
            db_path=db.db_path,
            questions_store=_p3_rig.root / "questions.json",
            ledger=EventLedger(),
            lease=OrchestratorLease(),
        )
    )


@pytest.mark.packaged_routing_default
def test_plan_status_matches_the_file_from_a_read_only_client(
    _p3_rig: RigEnvironment, _p3_planner: Any
) -> None:
    db = _p3_rig.db()
    _p3_activate(_p3_rig, LANES)
    a_job = _p3_lane_job(db, "A")
    assert a_job is not None
    _finish_lane(_p3_rig, db, a_job, accept=True)

    plan = get_plan(db, _p3_PLAN_ID)
    assert plan is not None
    from saberops.plan_state import (
        plan_state_path,
        project_plan_state,
        render_plan_state,
    )

    render_plan_state(db, plan, force=True)
    text = plan_state_path(plan).read_text(encoding="utf-8")
    expected = project_plan_state(db, plan).to_dict()

    assert "plan_status" in READ_TOOLS
    assert "plan_status" not in MUTATING_TOOLS
    registry = _registry(_p3_rig, db)
    payload = registry.call("plan_status", {"plan_id": _p3_PLAN_ID})
    assert payload["v"] == 1
    payload.pop("v")
    assert payload["plan_id"] == expected["plan_id"]
    assert payload["digest"] == expected["digest"]
    assert {lane["id"]: lane["state"] for lane in payload["lanes"]} == {
        lane["id"]: lane["state"] for lane in expected["lanes"]
    }

    # A read-only client never writes the canonical file.
    plan_state_path(plan).unlink()
    by_repo = registry.call("plan_status", {"repo": str(_p3_rig.repo)})
    assert by_repo["plan_id"] == _p3_PLAN_ID
    assert not plan_state_path(plan).exists()

    for lane in expected["lanes"]:
        row = _plan_row(text, lane["id"])
        assert lane["state"] in row or f"({lane['state']})" in row
        if lane["commit"]:
            assert lane["commit"] in row

    with pytest.raises(InvalidParamsError):
        registry.call("plan_status", {})


@pytest.mark.packaged_routing_default
def test_catch_up_accepts_an_optional_plan_id(
    _p3_rig: RigEnvironment, _p3_planner: Any
) -> None:
    db = _p3_rig.db()
    _p3_activate(_p3_rig, LANES)
    a_job = _p3_lane_job(db, "A")
    assert a_job is not None
    registry = _registry(_p3_rig, db)

    plan_payload = registry.call("catch_up", {"plan_id": _p3_PLAN_ID})
    assert plan_payload["plan_id"] == _p3_PLAN_ID
    assert plan_payload["project_id"]
    assert {lane["id"] for lane in plan_payload["lanes"]} == {"A", "B", "O", "C"}
    assert plan_payload["next_action"]
    assert plan_payload["state"]["digest"]

    job_payload = registry.call("catch_up", {"job_id": a_job.job_id})
    assert job_payload["job_id"] == a_job.job_id
    assert "state" in job_payload and "candidate" in job_payload
    assert "plan_id" not in job_payload

    with pytest.raises(InvalidParamsError):
        registry.call("catch_up", {})


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# CLI parity
# ---------------------------------------------------------------------------


def test_cli_status_render_and_adopt(
    _p3_rig: RigEnvironment, _p3_planner: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _p3_rig.db()
    _p3_activate(_p3_rig, [{"id": "A", "title": "Root lane"}])
    plan = get_plan(db, _p3_PLAN_ID)
    assert plan is not None
    a_job = _p3_lane_job(db, "A")
    assert a_job is not None
    _finish_lane(_p3_rig, db, a_job, accept=True)

    status_code = cli_main(["plan-file", "status", "--plan", _p3_PLAN_ID])
    status_out = capsys.readouterr().out
    assert status_code == 0
    assert "# Plan state: p3-rig" in status_out
    assert "| accepted |" in _plan_row(status_out, "A")

    json_code = cli_main(["plan-file", "status", "--json"])
    json_out = capsys.readouterr().out
    assert json_code == 0
    payload = json.loads(json_out)
    assert payload["plan_id"] == _p3_PLAN_ID
    assert payload["lanes"][0]["state"] == "accepted"

    out_path = _p3_rig.root / "rendered-state.md"
    assert cli_main(["plan-file", "render", "--plan", _p3_PLAN_ID, "--out", str(out_path)]) == 0
    assert out_path.is_file()
    assert "# Plan state: p3-rig" in out_path.read_text(encoding="utf-8")

    assert cli_main(["plan-file", "adopt", "--plan", _p3_PLAN_ID]) == 0
    assert (_p3_rig.repo / "STATE.md").is_symlink()
    assert _p3_git(_p3_rig.repo, "status", "--porcelain") == ""


# ---------------------------------------------------------------------------
# --- folded from tests/test_p4_plan_edits.py (P4) ---
# ---------------------------------------------------------------------------

_p4_PLAN_ID = "p4-rig"


# ---------------------------------------------------------------------------
# Rig helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def _p4_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


@pytest.fixture()
def _p4_planner(_p4_rig: RigEnvironment) -> Any:
    """A live planning session: the MCP planning lease held by this process."""
    lease = OrchestratorLease()
    assert lease.acquire() is True
    try:
        yield lease
    finally:
        lease.release()


@pytest.fixture()
def paused() -> Any:
    """Hold every lane submission without a live planning session."""
    set_lane_submit_gate(lambda _db: "paused for the edit test")
    try:
        yield
    finally:
        set_lane_submit_gate(None)


def _p4_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _p4_lane_block(lane: Mapping[str, Any], *, include_done: bool = True) -> list[str]:
    machine: dict[str, Any] = {
        "id": lane["id"],
        "wave": lane.get("wave", "0"),
        "depends_on": list(lane.get("needs", ())),
        "run": lane.get("run", "job"),
    }
    if machine["run"] == "job":
        machine["size"] = lane.get("size", "S")
        machine["effort"] = lane.get("effort", "low")
    needs = ", ".join(lane.get("needs", ())) or "none"
    lines = [
        f"### {lane['id']}. {lane.get('title', lane['id'])}",
        "",
        f"- **Why:** {lane.get('why', 'the plan needs this lane')}",
        f"- **Do:** {lane.get('do', 'make the change')}",
        f"- **Out of scope:** {lane.get('out_of_scope', 'none')}",
    ]
    if include_done:
        lines.extend(
            ["- **Done when:**", f"  - {lane.get('done', 'the change is checked')}"]
        )
    lines.extend(
        [
            f"- **Needs:** {needs}",
            "",
            "```plan",
            json.dumps(machine, sort_keys=True),
            "```",
            "",
        ]
    )
    return lines


def _p4_write_plan(
    _p4_rig: RigEnvironment,
    lanes: Sequence[Mapping[str, Any]],
    *,
    plan_id: str = _p4_PLAN_ID,
    include_done: bool = True,
    commit: bool = True,
) -> Path:
    lines = [
        f"# SaberOps plan: {plan_id}",
        "",
        "```plan",
        json.dumps({"format": "saberops-plan/1", "plan_id": plan_id, "base": "main"}),
        "```",
        "",
        "## Wave 0",
        "",
    ]
    for lane in lanes:
        lines.extend(_p4_lane_block(lane, include_done=include_done))
    path = _p4_rig.repo / "PLAN.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    if commit:
        _p4_git(_p4_rig.repo, "add", "PLAN.md")
        _p4_git(_p4_rig.repo, "commit", "-m", f"plan: revise {plan_id}")
    return path


def _p4_activate(_p4_rig: RigEnvironment, lanes: Sequence[Mapping[str, Any]]) -> Any:
    path = _p4_write_plan(_p4_rig, lanes)
    return submit_plan_file(
        _p4_rig.db(), repo=_p4_rig.repo, plan_path=path, owner_initiated=True
    )


def _p4_tick(db: Database) -> Any:
    tick = run_scheduler_loop(
        db,
        once=True,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
        run_launcher=lambda job, decision, run_id: run_id,
    )
    assert tick is not None and tick.ran is True, tick
    return tick


def _plan(db: Database) -> Any:
    plan = get_plan(db, _p4_PLAN_ID)
    assert plan is not None
    return plan


def _revision(db: Database) -> PlanRevision:
    plan = _plan(db)
    revision: PlanRevision = plan.plan_store().get_revision(
        plan.project_id, plan.active_version
    )
    return revision


def _p4_lane_job(db: Database, lane_id: str) -> Job | None:
    plan = _plan(db)
    view = project_plan(db, plan).view(lane_id)
    if view is None:
        return None
    if view.job_id is None:
        return None
    return store.get_job(db, view.job_id)


def _p4_plan_jobs(db: Database) -> list[Job]:
    return [
        job for job in list_jobs(db, limit=500) if job.caller_id == f"plan:{_p4_PLAN_ID}"
    ]


def _run_lane(db: Database, job: Job) -> str:
    """Move a lane job to RUNNING with a run id, without executing anything."""
    run_id = f"run_{job.job_id}"
    store.mark_dispatched(db, job.job_id, run_id)
    return run_id


def _p4_finish_lane(
    _p4_rig: RigEnvironment, db: Database, job: Job, *, accept: bool
) -> str:
    """Finish a lane on a real run row; acceptance is an explicit event."""
    current = store.get_job(db, job.job_id)
    assert current is not None
    if current.current_run_id is None:
        run_id = f"run_{job.job_id}"
        store.mark_dispatched(db, job.job_id, run_id)
    else:
        run_id = current.current_run_id
    provenance = mint_run_provenance(_p4_rig.repo, f"p4 lane {job.job_id}")
    now = current_iso_timestamp()
    db.create_run(
        Run(
            id=run_id,
            task=f"p4 lane {job.job_id}",
            target_repo=str(_p4_rig.repo),
            base_commit=current.base_sha or _p4_rig.base_sha,
            tier=Tier.T1,
            training_allowed=True,
            gate_command=_p4_rig.gate_command,
            status=RunStatus.COMPLETED,
            created_at=now,
            completed_at=now,
            project_id=provenance.project_id,
            project_identity_json=provenance.identity.to_json(),
            objective_id=provenance.objective_id,
            config_json=json.dumps({"review_enabled": True}),
        )
    )
    store.reconcile_transition(db, job.job_id, to=JobState.SUCCEEDED)
    if accept:
        db.record_event(run_id, "run_accepted", payload={"candidate_sha": "c" * 40})
    return run_id


def _fail_lane(db: Database, job: Job) -> None:
    current = store.get_job(db, job.job_id)
    assert current is not None
    if current.state is JobState.QUEUED:
        store.mark_dispatched(db, job.job_id, f"run_{job.job_id}")
    store.reconcile_transition(
        db, job.job_id, to=JobState.FAILED, failure_reason=RUN_FAILED
    )


def _events(db: Database, *, kind: str | None = None) -> list[dict[str, Any]]:
    with db.owner_db._get_connection() as conn:
        rows = conn.execute(
            "SELECT kind, lane_id, payload_json FROM plan_events"
            " WHERE plan_id = ? ORDER BY id",
            (_p4_PLAN_ID,),
        ).fetchall()
    events = [
        {
            "kind": str(row["kind"]),
            "lane_id": str(row["lane_id"]) if row["lane_id"] else None,
            "payload": json.loads(str(row["payload_json"])),
        }
        for row in rows
    ]
    if kind is not None:
        events = [event for event in events if event["kind"] == kind]
    return events


def _supersede_actions(db: Database, lane_id: str) -> list[str]:
    return [
        str(event["payload"].get("action"))
        for event in _events(db, kind="plan_lane_superseded")
        if event["lane_id"] == lane_id
    ]


def _lane_spec(db: Database, lane_id: str) -> PlanTaskDef | None:
    for task in _revision(db).tasks:
        if task.task_id == lane_id:
            return task
    return None


@pytest.fixture()
def cancel_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every job id the plan layer asks ``cancel_job`` to cancel."""
    calls: list[str] = []
    original = plan_runner.__dict__["cancel_job"]

    def spy(db: Any, job_id: str, *, run_canceller: Any) -> Any:
        calls.append(job_id)
        return original(db, job_id, run_canceller=run_canceller)

    monkeypatch.setattr(plan_runner, "cancel_job", spy)
    return calls


LANES_A_C: list[dict[str, Any]] = [
    {"id": "A"},
    {"id": "C"},
]


def _spec_id(lane_id: str, **fields: Any) -> dict[str, Any]:
    return {"id": lane_id, **fields}


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# New lane added
# ---------------------------------------------------------------------------


def test_new_lane_is_registered_and_submitted(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, [_spec_id("A")])
    a_job = _p4_lane_job(db, "A")
    assert a_job is not None

    _p4_activate(_p4_rig, [_spec_id("A"), _spec_id("C")])
    c_job = _p4_lane_job(db, "C")
    assert c_job is not None and c_job.state is JobState.QUEUED
    assert _p4_lane_job(db, "A") is not None
    assert _p4_lane_job(db, "A").job_id == a_job.job_id  # type: ignore[union-attr]
    assert {task.task_id for task in _revision(db).tasks} == {"A", "C"}


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Lane removed
# ---------------------------------------------------------------------------


def test_removed_lane_without_a_job_is_dropped(
    _p4_rig: RigEnvironment, paused: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, LANES_A_C)
    assert _p4_plan_jobs(db) == []

    _p4_activate(_p4_rig, [_spec_id("A")])
    assert _p4_lane_job(db, "C") is None
    assert {task.task_id for task in _revision(db).tasks} == {"A"}
    assert _supersede_actions(db, "C") == ["dropped"]
    assert _p4_plan_jobs(db) == []


@pytest.mark.packaged_routing_default
def test_removed_queued_lane_is_cancelled(_p4_rig: RigEnvironment, _p4_planner: Any) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, LANES_A_C)
    c_job = _p4_lane_job(db, "C")
    assert c_job is not None
    c_id = c_job.job_id

    _p4_activate(_p4_rig, [_spec_id("A")])
    cancelled = store.get_job(db, c_id)
    assert cancelled is not None and cancelled.state is JobState.CANCELLED
    assert _supersede_actions(db, "C") == ["cancelled_queued"]
    assert _p4_lane_job(db, "C") is None


@pytest.mark.packaged_routing_default
def test_removed_running_lane_is_never_signalled(
    _p4_rig: RigEnvironment, _p4_planner: Any, cancel_spy: list[str]
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, LANES_A_C)
    running = _p4_lane_job(db, "C")
    assert running is not None
    _run_lane(db, running)
    running_id = running.job_id

    _p4_activate(_p4_rig, [_spec_id("A")])
    after = store.get_job(db, running_id)
    assert after is not None and after.state is JobState.RUNNING
    assert running_id not in cancel_spy
    assert _supersede_actions(db, "C") == ["kept_running"]
    row = plan_lane_rows(db, _p4_PLAN_ID)["C"]
    assert row.superseded_by == _plan(db).active_version


@pytest.mark.packaged_routing_default
def test_removed_candidate_waits_for_the_owner(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, LANES_A_C)
    candidate = _p4_lane_job(db, "C")
    assert candidate is not None
    run_id = _p4_finish_lane(_p4_rig, db, candidate, accept=False)

    _p4_activate(_p4_rig, [_spec_id("A")])
    kept = store.get_job(db, candidate.job_id)
    assert kept is not None and kept.state is JobState.SUCCEEDED
    assert not job_is_accepted(db, kept)
    assert _supersede_actions(db, "C") == ["needs_decision"]
    # The owner may still accept the preserved candidate.
    db.record_event(run_id, "run_accepted", payload={"candidate_sha": "c" * 40})
    assert job_is_accepted(db, store.get_job(db, candidate.job_id))  # type: ignore[arg-type]


@pytest.mark.packaged_routing_default
def test_removed_accepted_lane_is_kept_as_history(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, LANES_A_C)
    accepted = _p4_lane_job(db, "C")
    assert accepted is not None
    _p4_finish_lane(_p4_rig, db, accepted, accept=True)

    _p4_activate(_p4_rig, [_spec_id("A")])
    kept = store.get_job(db, accepted.job_id)
    assert kept is not None and job_is_accepted(db, kept)
    row = plan_lane_rows(db, _p4_PLAN_ID)["C"]
    assert row.superseded_by is None
    assert _supersede_actions(db, "C") == []


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Lane brief changed
# ---------------------------------------------------------------------------


def test_changed_lane_without_a_job_uses_the_new_brief(
    _p4_rig: RigEnvironment, paused: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, [_spec_id("A", do="old body")])
    assert _p4_plan_jobs(db) == []

    _p4_activate(_p4_rig, [_spec_id("A", do="new body")])
    row = plan_lane_rows(db, _p4_PLAN_ID)["A"]
    task = _lane_spec(db, "A")
    assert task is not None
    assert row.lane_digest == plan_runner.lane_digest(task)
    assert row.job_id is None


@pytest.mark.packaged_routing_default
def test_changed_queued_lane_is_cancelled_and_resubmitted(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, [_spec_id("A", do="old body")])
    old = _p4_lane_job(db, "A")
    assert old is not None
    old_id = old.job_id

    _p4_activate(_p4_rig, [_spec_id("A", do="new body")])
    retired = store.get_job(db, old_id)
    assert retired is not None and retired.state is JobState.CANCELLED
    replacement = _p4_lane_job(db, "A")
    assert replacement is not None
    assert replacement.job_id != old_id
    assert "new body" in replacement.goal
    assert _supersede_actions(db, "A") == ["cancelled_queued"]


@pytest.mark.packaged_routing_default
def test_changed_running_lane_finishes_its_original_brief(
    _p4_rig: RigEnvironment, _p4_planner: Any, cancel_spy: list[str]
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, [_spec_id("A", do="old body")])
    running = _p4_lane_job(db, "A")
    assert running is not None
    _run_lane(db, running)
    running_id = running.job_id

    _p4_activate(_p4_rig, [_spec_id("A", do="new body")])
    kept = store.get_job(db, running_id)
    assert kept is not None and kept.state is JobState.RUNNING
    assert "old body" in kept.goal
    assert running_id not in cancel_spy
    assert _supersede_actions(db, "A") == ["kept_running"]
    row = plan_lane_rows(db, _p4_PLAN_ID)["A"]
    assert row.superseded_by == _plan(db).active_version
    # The superseded attempt is not counted; its failure frees the new brief.
    _fail_lane(db, kept)
    _p4_tick(db)
    replacement = _p4_lane_job(db, "A")
    assert replacement is not None
    assert replacement.job_id != running_id
    assert "new body" in replacement.goal
    assert _events(db, kind="plan_lane_retried")[0]["lane_id"] == "A"


@pytest.mark.packaged_routing_default
def test_changed_candidate_becomes_an_owner_decision(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, [_spec_id("A", do="old body")])
    candidate = _p4_lane_job(db, "A")
    assert candidate is not None
    _p4_finish_lane(_p4_rig, db, candidate, accept=False)

    _p4_activate(_p4_rig, [_spec_id("A", do="new body")])
    kept = store.get_job(db, candidate.job_id)
    assert kept is not None and kept.state is JobState.SUCCEEDED
    # No automatic discard and no automatic new attempt.
    assert [job.job_id for job in _p4_plan_jobs(db)] == [candidate.job_id]
    assert _supersede_actions(db, "A") == ["needs_decision"]
    state = project_plan_state(db, _plan(db))
    lane = next(item for item in state.lanes if item.lane_id == "A")
    assert lane.state == "needs-decision"
    assert "changed after its candidate was ready" in state.next_action


@pytest.mark.packaged_routing_default
def test_accepted_lane_cannot_be_rewritten(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, [_spec_id("A", do="old body")])
    accepted = _p4_lane_job(db, "A")
    assert accepted is not None
    _p4_finish_lane(_p4_rig, db, accepted, accept=True)
    version = _plan(db).active_version
    job_ids = [job.job_id for job in _p4_plan_jobs(db)]

    with pytest.raises(plan_runner.PlanRunnerError, match="accepted"):
        _p4_activate(_p4_rig, [_spec_id("A", do="new body")])

    assert _plan(db).active_version == version
    assert _lane_spec(db, "A") is not None and _lane_spec(db, "A").goal == "old body"  # type: ignore[union-attr]
    assert [job.job_id for job in _p4_plan_jobs(db)] == job_ids
    assert _supersede_actions(db, "A") == []


@pytest.mark.packaged_routing_default
def test_owner_completed_lane_cannot_be_rewritten(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, [_spec_id("O", run="owner", do="check it")])
    mark_owner_lane_done(
        db, plan_id=_p4_PLAN_ID, lane_id="O", evidence="captain confirmed"
    )

    with pytest.raises(plan_runner.PlanRunnerError, match="completed by the owner"):
        _p4_activate(_p4_rig, [_spec_id("O", run="owner", do="check it differently")])


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Dependencies changed
# ---------------------------------------------------------------------------


def test_dependency_change_without_a_job_applies_the_new_edge(
    _p4_rig: RigEnvironment, _p4_planner: Any, paused: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, LANES_A_C)
    assert _p4_plan_jobs(db) == []

    _p4_activate(_p4_rig, [_spec_id("A"), _spec_id("C", needs=["A"])])
    task = _lane_spec(db, "C")
    assert task is not None and task.start_dependencies == ("A",)
    row = plan_lane_rows(db, _p4_PLAN_ID)["C"]
    assert row.lane_digest == plan_runner.lane_digest(task)
    assert row.job_id is None
    set_lane_submit_gate(None)
    _p4_tick(db)
    assert _p4_lane_job(db, "A") is not None
    assert _p4_lane_job(db, "C") is None
    assert "dependency_pending" in project_plan(db, _plan(db)).view("C").reasons  # type: ignore[union-attr]


@pytest.mark.packaged_routing_default
def test_dependency_change_on_a_queued_lane_cancels_and_waits(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, LANES_A_C)
    c_job = _p4_lane_job(db, "C")
    assert c_job is not None
    c_id = c_job.job_id

    _p4_activate(_p4_rig, [_spec_id("A"), _spec_id("C", needs=["A"])])
    retired = store.get_job(db, c_id)
    assert retired is not None and retired.state is JobState.CANCELLED
    assert _p4_lane_job(db, "C") is None
    assert _events(db, kind="plan_lane_dependencies_changed")[0]["lane_id"] == "C"

    # Accepting A releases the new edge and the lane is submitted then.
    a_job = _p4_lane_job(db, "A")
    assert a_job is not None
    _p4_finish_lane(_p4_rig, db, a_job, accept=True)
    _p4_tick(db)
    replacement = _p4_lane_job(db, "C")
    assert replacement is not None and replacement.job_id != c_id


@pytest.mark.packaged_routing_default
def test_dependency_change_on_a_running_lane_is_not_retroactive(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, LANES_A_C)
    running = _p4_lane_job(db, "C")
    assert running is not None
    _run_lane(db, running)
    running_id = running.job_id

    _p4_activate(_p4_rig, [_spec_id("A"), _spec_id("C", needs=["A"])])
    kept = store.get_job(db, running_id)
    assert kept is not None and kept.state is JobState.RUNNING
    row = plan_lane_rows(db, _p4_PLAN_ID)["C"]
    assert row.superseded_by is None
    assert row.job_id == running_id
    assert _supersede_actions(db, "C") == []
    event = _events(db, kind="plan_lane_dependencies_changed")
    assert event[0]["payload"]["depends_on"] == ["A"]


@pytest.mark.packaged_routing_default
def test_dependency_change_on_a_candidate_is_not_retroactive(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, LANES_A_C)
    candidate = _p4_lane_job(db, "C")
    assert candidate is not None
    _p4_finish_lane(_p4_rig, db, candidate, accept=False)

    _p4_activate(_p4_rig, [_spec_id("A"), _spec_id("C", needs=["A"])])
    kept = store.get_job(db, candidate.job_id)
    assert kept is not None and kept.state is JobState.SUCCEEDED
    assert plan_lane_rows(db, _p4_PLAN_ID)["C"].superseded_by is None
    assert _supersede_actions(db, "C") == []


@pytest.mark.packaged_routing_default
def test_dependency_change_on_an_accepted_lane_is_not_retroactive(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, LANES_A_C)
    accepted = _p4_lane_job(db, "C")
    assert accepted is not None
    _p4_finish_lane(_p4_rig, db, accepted, accept=True)

    _p4_activate(_p4_rig, [_spec_id("A"), _spec_id("C", needs=["A"])])
    kept = store.get_job(db, accepted.job_id)
    assert kept is not None and job_is_accepted(db, kept)
    assert plan_lane_rows(db, _p4_PLAN_ID)["C"].superseded_by is None


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Invalid revision
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "lanes, include_done, message",
    [
        ([_spec_id("A"), _spec_id("B", needs=["Z"])], True, "unknown"),
        ([_spec_id("A", needs=["B"]), _spec_id("B", needs=["A"])], True, "cycle"),
        ([_spec_id("A")], False, "Done when"),
    ],
)
def test_invalid_revision_leaves_the_old_one_active_and_cancels_nothing(
    _p4_rig: RigEnvironment,
    _p4_planner: Any,
    lanes: list[dict[str, Any]],
    include_done: bool,
    message: str,
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, [_spec_id("A")])
    a_job = _p4_lane_job(db, "A")
    assert a_job is not None
    version = _plan(db).active_version
    old_tasks = {task.task_id for task in _revision(db).tasks}

    path = _p4_write_plan(_p4_rig, lanes, include_done=include_done)
    with pytest.raises(plan_runner.PlanRunnerError, match=message):
        submit_plan_file(db, repo=_p4_rig.repo, plan_path=path, owner_initiated=True)

    assert _plan(db).active_version == version
    assert {task.task_id for task in _revision(db).tasks} == old_tasks
    kept = store.get_job(db, a_job.job_id)
    assert kept is not None and kept.state is JobState.QUEUED
    assert _supersede_actions(db, "A") == []


@pytest.mark.packaged_routing_default
def test_removing_an_accepted_dependency_refuses_the_revision(
    _p4_rig: RigEnvironment, _p4_planner: Any
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, [_spec_id("A"), _spec_id("B", needs=["A"])])
    accepted = _p4_lane_job(db, "A")
    assert accepted is not None
    _p4_finish_lane(_p4_rig, db, accepted, accept=True)
    version = _plan(db).active_version

    # B still names A, so removing A leaves an unknown dependency.
    path = _p4_write_plan(_p4_rig, [_spec_id("B", needs=["A"])])
    with pytest.raises(plan_runner.PlanRunnerError, match="unknown"):
        submit_plan_file(db, repo=_p4_rig.repo, plan_path=path, owner_initiated=True)

    assert _plan(db).active_version == version
    kept = store.get_job(db, accepted.job_id)
    assert kept is not None and job_is_accepted(db, kept)


@pytest.mark.packaged_routing_default
def test_second_tick_does_not_reapply_an_edit(
    _p4_rig: RigEnvironment, _p4_planner: Any, cancel_spy: list[str]
) -> None:
    db = _p4_rig.db()
    _p4_activate(_p4_rig, [_spec_id("A", do="old body")])
    running = _p4_lane_job(db, "A")
    assert running is not None
    _run_lane(db, running)
    _p4_activate(_p4_rig, [_spec_id("A", do="new body")])
    calls = len(cancel_spy)

    reconcile_plan_lanes(db)
    reconcile_plan_lanes(db)
    assert len(cancel_spy) == calls
    assert len(_supersede_actions(db, "A")) == 1
    kept = store.get_job(db, running.job_id)
    assert kept is not None and kept.state is JobState.RUNNING
    task = _lane_spec(db, "A")
    assert task is not None
    assert lane_spec_digest(task) == plan_lane_rows(db, _p4_PLAN_ID)[
        "A"
    ].lane_spec_digest


# ---------------------------------------------------------------------------
# --- folded from tests/test_p5_plan_modes.py (P5) ---
# ---------------------------------------------------------------------------

_p5_PLAN_ID = "p5-rig"


# ---------------------------------------------------------------------------
# Rig helpers (the same shapes the P2/P3 lanes use)
# ---------------------------------------------------------------------------


@pytest.fixture()
def _p5_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


@pytest.fixture()
def _p5_planner(_p5_rig: RigEnvironment) -> Any:
    """A live planning session: the MCP planning lease held by this process."""
    lease = OrchestratorLease()
    assert lease.acquire() is True
    try:
        yield lease
    finally:
        lease.release()


def _p5_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _p5_spec(**fields: Any) -> dict[str, Any]:
    return dict(fields)


def _p5_lane_block(lane: Mapping[str, Any]) -> list[str]:
    machine: dict[str, Any] = {
        "id": lane["id"],
        "wave": lane.get("wave", "0"),
        "depends_on": list(lane.get("needs", ())),
        "run": lane.get("run", "job"),
    }
    if machine["run"] == "job":
        machine["size"] = lane.get("size", "S")
        machine["effort"] = lane.get("effort", "low")
    needs = ", ".join(lane.get("needs", ())) or "none"
    return [
        f"### {lane['id']}. {lane.get('title', lane['id'])}",
        "",
        f"- **Why:** {lane.get('why', 'the plan needs this lane')}",
        f"- **Do:** {lane.get('do', 'make the change')}",
        f"- **Out of scope:** {lane.get('out_of_scope', 'none')}",
        "- **Done when:**",
        f"  - {lane.get('done', 'the change is checked')}",
        f"- **Needs:** {needs}",
        "",
        "```plan",
        json.dumps(machine, sort_keys=True),
        "```",
        "",
    ]


def _p5_write_plan(
    _p5_rig: RigEnvironment, lanes: Sequence[Mapping[str, Any]], *, plan_id: str = _p5_PLAN_ID
) -> Path:
    lines = [
        f"# SaberOps plan: {plan_id}",
        "",
        "```plan",
        json.dumps({"format": "saberops-plan/1", "plan_id": plan_id, "base": "main"}),
        "```",
        "",
        "## Wave 0",
        "",
    ]
    for lane in lanes:
        lines.extend(_p5_lane_block(lane))
    path = _p5_rig.repo / "PLAN.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    _p5_git(_p5_rig.repo, "add", "PLAN.md")
    _p5_git(_p5_rig.repo, "commit", "-m", "plan: activate p5-rig")
    return path


def _p5_activate(
    _p5_rig: RigEnvironment,
    lanes: Sequence[Mapping[str, Any]],
    *,
    owner_initiated: bool = True,
) -> Any:
    path = _p5_write_plan(_p5_rig, lanes)
    return submit_plan_file(
        _p5_rig.db(),
        repo=_p5_rig.repo,
        plan_path=path,
        owner_initiated=owner_initiated,
    )


def _p5_tick(db: Database) -> Any:
    tick = run_scheduler_loop(
        db,
        once=True,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
        run_launcher=lambda job, decision, run_id: run_id,
    )
    assert tick is not None and tick.ran is True, tick
    return tick


def _p5_dispatched(tick: Any) -> list[str]:
    return [
        decision.job.job_id
        for decision in tick.decisions
        if isinstance(decision, DispatchDecision)
    ]


def _p5_lane_job(db: Database, lane_id: str, *, plan_id: str = _p5_PLAN_ID) -> Job | None:
    plan = get_plan(db, plan_id)
    assert plan is not None
    view = project_plan(db, plan).view(lane_id)
    assert view is not None
    if view.job_id is None:
        return None
    return store.get_job(db, view.job_id)


def _p5_plan_jobs(db: Database, *, plan_id: str = _p5_PLAN_ID) -> list[Job]:
    return [
        job for job in list_jobs(db, limit=500) if job.caller_id == f"plan:{plan_id}"
    ]


def _run_for_job(_p5_rig: RigEnvironment, db: Database, job: Job) -> str:
    provenance = mint_run_provenance(_p5_rig.repo, "p5 lane")
    now = current_iso_timestamp()
    base_commit = _p5_git(_p5_rig.repo, "rev-parse", "HEAD")
    db.create_run(
        Run(
            id=provenance.run_id,
            task="p5 lane",
            target_repo=str(_p5_rig.repo),
            base_commit=base_commit,
            tier=Tier.T1,
            training_allowed=True,
            gate_command=_p5_rig.gate_command,
            status=RunStatus.COMPLETED,
            created_at=now,
            completed_at=now,
            project_id=provenance.project_id,
            project_identity_json=provenance.identity.to_json(),
            objective_id=provenance.objective_id,
            config_json=json.dumps({"review_enabled": True}),
        )
    )
    store.mark_dispatched(db, job.job_id, provenance.run_id)
    store.reconcile_transition(db, job.job_id, to=JobState.SUCCEEDED)
    return provenance.run_id


def _complete_candidate(_p5_rig: RigEnvironment, db: Database, job: Job) -> str:
    """Finish the job as a candidate-ready result; nothing is accepted."""
    return _run_for_job(_p5_rig, db, job)


def _p5_complete_and_accept(_p5_rig: RigEnvironment, db: Database, job: Job) -> str:
    run_id = _run_for_job(_p5_rig, db, job)
    db.record_event(run_id, "run_accepted", payload={"candidate_sha": "c" * 40})
    return run_id


def _p5_fail(_p5_rig: RigEnvironment, db: Database, job: Job) -> None:
    store.mark_dispatched(db, job.job_id, "run_p5_failed")
    store.reconcile_transition(
        db, job.job_id, to=JobState.FAILED, failure_reason=RUN_FAILED
    )


def _p5_commit_file(_p5_rig: RigEnvironment, name: str) -> str:
    (_p5_rig.repo / name).write_text("accepted lane moved HEAD\n", encoding="utf-8")
    _p5_git(_p5_rig.repo, "add", name)
    _p5_git(_p5_rig.repo, "commit", "-m", f"accept: {name}")
    return _p5_git(_p5_rig.repo, "rev-parse", "HEAD")


def _notice_stub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    log = tmp_path / "plan-notices"
    command = tmp_path / "notify-send"
    command.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$NOTICE_LOG"\n', encoding="utf-8")
    command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("NOTICE_LOG", str(log))
    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")
    return log


_p5_LANES_A_B_C: list[dict[str, Any]] = [
    {"id": "A", "title": "Root lane"},
    {"id": "B", "title": "Dependent lane", "needs": ["A"]},
    {"id": "C", "title": "Independent lane"},
]


# ---------------------------------------------------------------------------
# F1: auto-advance asks the typed effective permission
# ---------------------------------------------------------------------------


def _legacy_store_without_auto_start() -> None:
    """A pre-1.1 ``ask_before_actions`` store migrates with start parked."""
    import json

    path = get_owner_mode_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    (path.parent / "authority.json").write_text(
        json.dumps({"version": 1, "mode": "ask_before_actions"}), encoding="utf-8"
    )


@pytest.mark.packaged_routing_default
def test_a_narrowed_store_without_auto_start_refuses_auto_advance(
    _p5_rig: RigEnvironment, _p5_planner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _p5_rig.db()
    _legacy_store_without_auto_start()
    submission = _p5_activate(_p5_rig, _p5_LANES_A_B_C, owner_initiated=False)
    assert submission.submitted == ()
    assert submission.paused is not None
    assert submission.paused.startswith("mode_restricted")
    assert _p5_plan_jobs(db) == []

    plan = get_plan(db, _p5_PLAN_ID)
    assert plan is not None
    state = project_plan_state(db, plan)
    assert state.advance_refusal is not None
    assert "auto_start" in state.advance_refusal
    # The visible reason is in the rendered ledger, not only in a return value.
    from saberops.plan_state import plan_state_path

    rendered = plan_state_path(plan).read_text(encoding="utf-8")
    assert "Auto-advance: on - blocked:" in rendered

    # The same plan advances once the mode allows a start.
    set_owner_mode("ask-me")
    result = reconcile_plan_lanes(db)
    assert set(result[0].submitted) == {"A", "C"}
    assert project_plan_state(db, get_plan(db, _p5_PLAN_ID)).advance_refusal is None  # type: ignore[arg-type]


@pytest.mark.packaged_routing_default
def test_away_keeps_starting_unblocked_lanes_then_parks_at_the_accept(
    _p5_rig: RigEnvironment, _p5_planner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _p5_rig.db()
    set_owner_mode("away", until="2999-01-01T00:00:00Z")
    submission = _p5_activate(_p5_rig, _p5_LANES_A_B_C)
    assert set(submission.submitted) == {"A", "C"}
    a_job = _p5_lane_job(db, "A")
    c_job = _p5_lane_job(db, "C")
    assert a_job is not None and c_job is not None

    # Away keeps submitting; the dependent lane stays held until A is accepted.
    tick = _p5_tick(db)
    assert {a_job.job_id, c_job.job_id} <= set(_p5_dispatched(tick))
    assert _p5_lane_job(db, "B") is None

    # Both unblocked lanes reach candidate-ready.  The default supervised
    # preset does not grant auto-accept, so the plan parks here instead of
    # pretending to progress.
    _complete_candidate(_p5_rig, db, a_job)
    _complete_candidate(_p5_rig, db, c_job)
    _p5_tick(db)
    assert _p5_lane_job(db, "B") is None
    state = project_plan_state(db, get_plan(db, _p5_PLAN_ID))  # type: ignore[arg-type]
    assert state.next_action.startswith("Accept lane A's candidate")
    assert state.advance_refusal is None

    summaries = plan_return_summaries(db)
    assert summaries[0]["waiting_for_owner"] == ["A", "C"]
    assert summaries[0]["next_action"] == state.next_action

    # The parked plan sends one "waiting for you" notice, not one per tick.
    log = _notice_stub(tmp_path, monkeypatch)
    deliver_plan_notices(db, mode="away")
    deliver_plan_notices(db, mode="away")
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "A" in lines[0]
    assert "plan waits for you" in lines[0]

    # A fresh CLI reads the same plan section through M3's return summary.
    registry = build_default_registry(
        ServerContext(
            db_path=db.db_path,
            questions_store=tmp_path / "questions.json",
        )
    )
    caught = registry.call("catch_up", {"job_id": a_job.job_id})
    plans = caught["return_summary"]["plans"]
    assert plans[0]["plan_id"] == _p5_PLAN_ID
    assert plans[0]["waiting_for_owner"] == ["A", "C"]
    assert plans[0]["next_action"] == state.next_action


@pytest.mark.packaged_routing_default
def test_stalled_plan_notifies_once(
    _p5_rig: RigEnvironment, _p5_planner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _p5_rig.db()
    _p5_activate(_p5_rig, _p5_LANES_A_B_C)
    a_job = _p5_lane_job(db, "A")
    assert a_job is not None
    _p5_fail(_p5_rig, db, a_job)
    _p5_tick(db)

    state = project_plan_state(db, get_plan(db, _p5_PLAN_ID))  # type: ignore[arg-type]
    assert "failed" in state.next_action
    assert plan_return_summaries(db)[0]["parked"] == ["A"]

    log = _notice_stub(tmp_path, monkeypatch)
    deliver_plan_notices(db)
    deliver_plan_notices(db)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "plan stalled" in lines[0]
    assert "A" in lines[0]


@pytest.mark.packaged_routing_default
def test_completed_plan_notifies_once(
    _p5_rig: RigEnvironment, _p5_planner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _p5_rig.db()
    _p5_activate(_p5_rig, [_p5_spec(id="A", title="Only lane")])
    a_job = _p5_lane_job(db, "A")
    assert a_job is not None
    _p5_complete_and_accept(_p5_rig, db, a_job)
    _p5_commit_file(_p5_rig, "accepted.txt")
    _p5_tick(db)

    state = project_plan_state(db, get_plan(db, _p5_PLAN_ID))  # type: ignore[arg-type]
    assert state.next_action.startswith("Nothing to accept")
    assert plan_return_summaries(db)[0]["accepted"] == ["A"]

    log = _notice_stub(tmp_path, monkeypatch)
    deliver_plan_notices(db)
    deliver_plan_notices(db)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "plan complete" in lines[0]


@pytest.mark.packaged_routing_default
def test_plan_can_disable_auto_advance(_p5_rig: RigEnvironment) -> None:
    db = _p5_rig.db()
    # Activate the plan with no session attached (F24): an unattended
    # activation records the plan and starts nothing, which gives auto-advance
    # something to prove below.  F24 gives the rig an attended terminal by
    # default, and a live session legitimately starts the ready root lane.
    _p5_rig.end_attendance()
    submission = _p5_activate(_p5_rig, [_p5_spec(id="A", title="Root lane")], owner_initiated=False)
    assert submission.submitted == ()
    assert submission.paused == NO_PLANNING_SESSION
    assert _p5_plan_jobs(db) == []
    with sqlite3.connect(db.owner_db.db_path) as conn:
        conn.execute("UPDATE plans SET auto_advance = 0 WHERE plan_id = ?", (_p5_PLAN_ID,))
        conn.commit()

    lease = OrchestratorLease()
    assert lease.acquire() is True
    try:
        result = reconcile_plan_lanes(db)
    finally:
        lease.release()
    assert result[0].submitted == ()
    assert result[0].paused == "auto_advance_off"
    assert _p5_plan_jobs(db) == []

    state = project_plan_state(db, get_plan(db, _p5_PLAN_ID))  # type: ignore[arg-type]
    assert state.advance_refusal == "auto-advance is off for this plan"
    assert "held: auto-advance is off" in state.next_action


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Docs and the guide: no capability the engine does not have
# ---------------------------------------------------------------------------


def test_docs_and_guide_name_the_real_plan_surface() -> None:
    root = Path(__file__).resolve().parents[1]
    mcp_doc = (root / "docs" / "mcp.md").read_text(encoding="utf-8")
    parallel = (root / "docs" / "orchestrator-parallel-first.md").read_text(
        encoding="utf-8"
    )
    team = (root / "docs" / "parallel-work.md").read_text(encoding="utf-8")

    # No production path appends wave_submitted, and nothing reports waves.
    assert "wave_submitted" not in mcp_doc
    assert "submitted waves" not in mcp_doc
    # Store verbs are `plan-store show|validate`, by symbol, not `plan show`.
    assert "plan-store show|validate" in parallel
    assert "plan-store show|validate" in team
    assert "orch plan show|validate" not in parallel
    assert "orch plan show|validate" not in team
    # The guide teaches the plan surface a planner can actually use.
    assert "plan_status" in GUIDE
    assert "submit_plan" in GUIDE
    assert "plan_id" in GUIDE


# ---------------------------------------------------------------------------
# --- folded from tests/test_p6_plan_landing.py (P6) ---
# ---------------------------------------------------------------------------

_p6_PLAN_ID = "p6-rig"


_p6_LANES: list[dict[str, Any]] = [
    {"id": "A", "title": "First lane", "wave": "0"},
    {"id": "B", "title": "Second lane", "wave": "0"},
    {"id": "C", "title": "Third lane", "wave": "0"},
]

_p6_FOUR_LANES: list[dict[str, Any]] = [
    *_p6_LANES,
    {"id": "D", "title": "Fourth lane", "wave": "0"},
]


# ---------------------------------------------------------------------------
# Rig helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def _p6_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RigEnvironment]:
    environment = build_lifecycle_rig(tmp_path, monkeypatch)
    monkeypatch.delenv("SABEROPS_RUNTIME_GATE", raising=False)
    # Presence must stay live for the whole test.  A wave runs three real runs,
    # which takes longer than an idle host's minute under the gate's parallel
    # load, and an expired heartbeat silently skips the refresh these tests
    # assert (H29: the module's most frequent flake).  The pause drill closes
    # the session by releasing the lease, not by waiting out a heartbeat, so
    # conftest's long default is right here.
    yield environment
    try:
        OrchestratorLease().release()
    except Exception:
        pass


@pytest.fixture()
def _p6_planner(_p6_rig: RigEnvironment) -> Iterator[OrchestratorLease]:
    """One connected planning session: a live, heartbeating lease."""
    lease = OrchestratorLease()
    lease.configure_database(Path(_p6_rig.db().db_path))
    assert lease.acquire() is True
    lease.touch()
    mark_presence_known()
    try:
        yield lease
    finally:
        lease.release()


def _p6_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _p6_lane_block(lane: Mapping[str, Any]) -> list[str]:
    machine: dict[str, Any] = {
        "id": lane["id"],
        "wave": lane.get("wave", "0"),
        "depends_on": [],
        "run": "job",
        "size": "S",
        "effort": "low",
    }
    return [
        f"### {lane['id']}. {lane['title']}",
        "",
        f"- **Why:** {lane.get('why', 'the wave needs this lane')}",
        f"- **Do:** {lane.get('do', 'make the change')}",
        "- **Out of scope:** none",
        "- **Done when:**",
        f"  - {lane.get('done', 'the change is checked')}",
        "- **Needs:** none",
        "",
        "```plan",
        json.dumps(machine, sort_keys=True),
        "```",
        "",
    ]


def _p6_activate(_p6_rig: RigEnvironment, lanes: Sequence[Mapping[str, Any]]) -> Any:
    lines = [
        f"# SaberOps plan: {_p6_PLAN_ID}",
        "",
        "```plan",
        json.dumps({"format": "saberops-plan/1", "plan_id": _p6_PLAN_ID, "base": "main"}),
        "```",
        "",
        "## Wave 0",
        "",
    ]
    for lane in lanes:
        lines.extend(_p6_lane_block(lane))
    path = _p6_rig.repo / "PLAN.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    _p6_git(_p6_rig.repo, "add", "PLAN.md")
    _p6_git(_p6_rig.repo, "commit", "-m", f"plan: activate {_p6_PLAN_ID}")
    return submit_plan_file(
        _p6_rig.db(), repo=_p6_rig.repo, plan_path=path, owner_initiated=True
    )


def _p6_tick(db: Database) -> Any:
    tick = run_scheduler_loop(
        db,
        once=True,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
        run_launcher=lambda job, decision, run_id: run_id,
    )
    assert tick is not None and tick.ran is True, tick
    return tick


def _p6_lane_job(db: Database, lane_id: str) -> Job:
    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None
    view = project_plan(db, plan).view(lane_id)
    assert view is not None and view.job_id is not None
    job = store.get_job(db, view.job_id)
    assert job is not None
    return job


def _p6_run_lane(
    _p6_rig: RigEnvironment, db: Database, lane_id: str, target_file: str, content: str
) -> Run:
    """Run one lane's job for real against the toy repo and mark it succeeded."""
    job = _p6_lane_job(db, lane_id)
    assert job.state is JobState.QUEUED, job.state
    _p6_rig.set_worker_mode("commit", target_file=target_file, content=content)
    # No test-only phase deadlines: the run's worker, gate and reviewer keep
    # the product's own bounds, and ``wait_for_run`` fails only when the run
    # stops recording durable progress.  A host-speed deadline here (15 s in
    # H29, 60 s afterwards) failed the run instead of detecting a stuck one
    # whenever the gate's parallel load slowed a phase (H60).
    config: RunConfig = resolve_effective_run_config(
        RunRequest(
            task=f"p6 lane {lane_id}",
            repo_path=_p6_rig.repo,
            provider_override="codex",
            model_override="gpt-5.6-terra",
            max_attempts=1,
            review_enabled=True,
        )
    )
    started = RunSupervisor(db=_p6_rig.db()).start_supervised_run(config)
    run = _p6_rig.wait_for_run(started.run_id)
    assert run.status is RunStatus.COMPLETED, run.result_summary
    store.mark_dispatched(db, job.job_id, run.id)
    store.reconcile_transition(db, job.job_id, to=JobState.SUCCEEDED)
    return run


def _prepare_wave(
    _p6_rig: RigEnvironment,
    files: Mapping[str, str],
    lanes: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Run]:
    """Activate the plan, run every lane and return its completed run."""
    lane_defs = list(_p6_LANES if lanes is None else lanes)
    db = _p6_rig.db()
    _p6_activate(_p6_rig, lane_defs[: len(files)])
    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None
    activation_head = plan_target_head(plan)
    assert activation_head is not None
    runs: dict[str, Run] = {}
    for lane in lane_defs:
        if lane["id"] not in files:
            continue
        runs[lane["id"]] = _p6_run_lane(
            _p6_rig, db, lane["id"], files[lane["id"]], f"{lane['id']}\n"
        )
    # Activating the plan committed PLAN.md, so every lane starts from that
    # commit; nothing else moved the target while the lanes ran.
    assert {run.base_commit for run in runs.values()} == {activation_head}
    assert plan_target_head(plan) == activation_head
    return runs


def _accept(db: Database, run: Run) -> str:
    accepted = AcceptEngine(db).accept_run(run.id)
    assert accepted.accepted is True, accepted.summary
    return accepted.final_sha


def _lanes(db: Database) -> dict[str, Any]:
    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None
    state = project_plan_state(db, plan)
    return {lane.lane_id: lane for lane in state.lanes}


def _p6_events(db: Database, kind: str) -> list[dict[str, Any]]:
    with db.owner_db._get_connection() as conn:
        rows = conn.execute(
            "SELECT lane_id, payload_json FROM plan_events"
            " WHERE plan_id = ? AND kind = ? ORDER BY id ASC",
            (_p6_PLAN_ID, kind),
        ).fetchall()
    return [
        {"lane_id": str(row["lane_id"]), **json.loads(str(row["payload_json"]))}
        for row in rows
    ]


def _run_count(db: Database) -> int:
    return len(db.list_runs(limit=1000))


def _p6_batches(db: Database) -> tuple[Any, ...]:
    from saberops.merge_queue import list_batches

    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None
    return list_batches(db, project_id=plan.project_id)


def _p6_fake_stack_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> list[Any]:
    """Replace the stack gate with a receipt-producing fake (no test gate)."""
    from saberops.gate_runner import GateReceipt, GateRunner, GateScratchBackend
    from saberops.models import GateScratchMode

    calls: list[Any] = []

    def fake_run(
        self: Any,
        request: Any,
        *,
        post_gate_sha_resolver: Any = None,
        disk_guard: Any = None,
    ) -> Any:
        _ = (self, disk_guard)
        calls.append(request)
        sha, clean = (
            post_gate_sha_resolver()
            if post_gate_sha_resolver is not None
            else (request.candidate_sha, True)
        )
        return GateReceipt(
            requested_scratch_mode=GateScratchMode.DISK,
            actual_scratch_backend=GateScratchBackend.DISK,
            fallback_reason=None,
            scratch_path="",
            candidate_sha=request.candidate_sha,
            post_gate_candidate_sha=sha,
            post_gate_worktree_clean=clean,
            gate_command=request.gate_command,
            exit_code=0,
            start_timestamp=current_iso_timestamp(),
            end_timestamp=current_iso_timestamp(),
            duration_seconds=0.0,
            log_path="",
            log_digest="",
            stdout_excerpt="",
            stderr_excerpt="",
            timed_out=False,
        )

    monkeypatch.setattr(GateRunner, "run", fake_run)
    return calls


def _p6_count_cas(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """Count target compare-and-swaps while delegating to the real one."""
    from saberops.git import GitManager

    real = GitManager.compare_and_swap_ref
    calls: list[tuple[str, str, str]] = []

    def counting(
        repo_path: Path | str,
        ref: str,
        *,
        expected_old_sha: str,
        new_target_sha: str,
    ) -> str:
        calls.append((ref, expected_old_sha, new_target_sha))
        return real(
            repo_path,
            ref,
            expected_old_sha=expected_old_sha,
            new_target_sha=new_target_sha,
        )

    monkeypatch.setattr(GitManager, "compare_and_swap_ref", counting)
    return calls


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Done-when: an accept marks the siblings stale, off shows the exact command
# ---------------------------------------------------------------------------


def test_accept_marks_siblings_stale_and_off_names_the_command(
    _p6_rig: RigEnvironment, _p6_planner: Any
) -> None:
    db = _p6_rig.db()
    runs = _prepare_wave(_p6_rig, {"A": "lane-a.txt", "B": "lane-b.txt", "C": "lane-c.txt"})

    head = _accept(db, runs["A"])
    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None and plan.auto_refresh is False
    _p6_tick(db)  # the scheduler tick is the single writer of STATE.md
    lanes = _lanes(db)

    assert lanes["A"].state == "accepted"
    assert lanes["B"].state == "stale"
    assert lanes["C"].state == "stale"
    assert lanes["B"].run_id == runs["B"].id
    assert lanes["C"].run_id == runs["C"].id

    text = plan_state_path(plan).read_text(encoding="utf-8")
    assert "Auto-refresh: off" in text
    # Deterministic landing order (wave, then lane id) and the exact command.
    assert f"1. B - stale; `orch refresh {runs['B'].id}`" in text
    assert f"2. C - stale; `orch refresh {runs['C'].id}`" in text
    assert text.index("1. B") < text.index("2. C")
    assert "orch plan-file auto-refresh on --plan p6-rig" in text
    assert f"`orch refresh {runs['B'].id}`" in project_plan_state(db, plan).next_action

    # Nothing was pushed and the target still holds only the accepted lane.
    assert _p6_git(_p6_rig.repo, "rev-parse", "HEAD") == head
    assert _p6_git(_p6_rig.repo, "remote") == ""
    assert (_p6_rig.repo / "lane-a.txt").exists()
    assert not (_p6_rig.repo / "lane-b.txt").exists()
    # The stale candidate's own evidence is untouched.
    assert db.get_run(runs["B"].id) is not None
    assert db.get_attempts_for_run(runs["B"].id)


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Done-when: auto-refresh rebuilds in order, re-gates, re-reviews, never accepts
# ---------------------------------------------------------------------------


def test_auto_refresh_rebuilds_in_landing_order_without_accepting(
    _p6_rig: RigEnvironment, _p6_planner: Any
) -> None:
    db = _p6_rig.db()
    runs = _prepare_wave(_p6_rig, {"A": "lane-a.txt", "B": "lane-b.txt", "C": "lane-c.txt"})
    head = _accept(db, runs["A"])
    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None
    updated = set_auto_refresh(db, plan_id=_p6_PLAN_ID, enabled=True)
    assert updated.auto_refresh is True

    old_b = db.get_attempts_for_run(runs["B"].id)[-1]
    old_b_reviews = {review.id for review in db.get_reviews_for_run(runs["B"].id)}
    assert old_b.commit_sha is not None

    # One refresh per tick: the earlier lane first, the later lane untouched.
    _p6_tick(db)
    lanes = _lanes(db)
    assert lanes["B"].state == "candidate"
    assert lanes["C"].state == "stale"
    events = _p6_events(db, "plan_lane_refreshed")
    assert [event["lane_id"] for event in events] == ["B"]
    recorded = latest_lane_refresh_event(db, _p6_PLAN_ID, "B")
    assert recorded is not None
    assert recorded["kind"] == "plan_lane_refreshed"
    assert recorded["refreshed_run_id"] == events[0]["refreshed_run_id"]

    refreshed_b = lanes["B"].run_id
    assert refreshed_b is not None and refreshed_b != runs["B"].id
    refreshed_run = db.get_run(refreshed_b)
    assert refreshed_run is not None and refreshed_run.status is RunStatus.COMPLETED
    assert refreshed_run.base_commit == head
    # Re-gated on the refreshed commit; the identical change keeps its review
    # as a carried review instead of dispatching a duplicate (ADR-0116).
    new_attempt = db.get_attempts_for_run(refreshed_b)[-1]
    assert new_attempt.commit_sha is not None
    assert new_attempt.commit_sha != old_b.commit_sha
    checks = db.get_checks_for_run(refreshed_b)
    assert checks and checks[-1].passed is True
    assert db.get_reviews_for_run(refreshed_b) == []
    carried = carried_review_for(db, refreshed_b, new_attempt.commit_sha)
    assert carried is not None
    assert carried.source_review_id in old_b_reviews
    assert recorded["review_carried"] is True
    assert not db.get_events_by_type(refreshed_b, "review_started")
    assert AcceptEngine(db).check_accept_eligibility(refreshed_b).eligible is True
    # Linked into the lane's run chain and still awaiting the owner.
    job_b = _p6_lane_job(db, "B")
    assert job_b.run_ids == (runs["B"].id, refreshed_b)
    assert job_is_accepted(db, job_b) is False
    assert not db.get_events_by_type(refreshed_b, "run_accepted")
    # The old candidate and its evidence survive.
    assert db.get_run(runs["B"].id) is not None
    assert db.get_attempts_for_run(runs["B"].id)[-1].commit_sha == old_b.commit_sha

    # The next tick refreshes the next stale lane; the target never moves.
    _p6_tick(db)
    lanes = _lanes(db)
    assert lanes["C"].state == "candidate"
    assert [event["lane_id"] for event in _p6_events(db, "plan_lane_refreshed")] == [
        "B",
        "C",
    ]
    assert _p6_git(_p6_rig.repo, "rev-parse", "HEAD") == head
    assert _p6_git(_p6_rig.repo, "status", "--porcelain") == ""

    # Idempotent: nothing stale remains, so no further refresh and no new run.
    before = _run_count(db)
    _p6_tick(db)
    assert _run_count(db) == before
    assert len(_p6_events(db, "plan_lane_refreshed")) == 2


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Done-when: a failed refresh is a visible lane failure, not a silent stall
# ---------------------------------------------------------------------------


def test_failed_refresh_is_visible_and_stops_the_queue(
    _p6_rig: RigEnvironment, _p6_planner: Any
) -> None:
    db = _p6_rig.db()
    # B writes the same file as A, so refreshing B onto A's accepted commit
    # conflicts.  C is independent and must wait behind the failure.
    _p6_activate(_p6_rig, _p6_LANES)
    runs = {
        "A": _p6_run_lane(_p6_rig, db, "A", "shared.txt", "first\n"),
        "B": _p6_run_lane(_p6_rig, db, "B", "shared.txt", "second\n"),
        "C": _p6_run_lane(_p6_rig, db, "C", "lane-c.txt", "C\n"),
    }
    head = _accept(db, runs["A"])
    set_auto_refresh(db, plan_id=_p6_PLAN_ID, enabled=True)
    before = _run_count(db)

    _p6_tick(db)

    lanes = _lanes(db)
    assert lanes["B"].state == "refresh-failed"
    assert lanes["B"].refresh_error and "conflict" in lanes["B"].refresh_error.lower()
    assert lanes["C"].state == "stale"
    failures = _p6_events(db, "plan_lane_refresh_failed")
    assert len(failures) == 1
    assert failures[0]["lane_id"] == "B"
    assert failures[0]["source_run_id"] == runs["B"].id
    assert _p6_events(db, "plan_lane_refreshed") == []

    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None
    text = plan_state_path(plan).read_text(encoding="utf-8")
    assert "refresh-failed (Refresh run_" in text
    assert f"`orch refresh {runs['B'].id}`" in text
    assert "Automatic refresh of lane B failed" in text

    # The same projection is available to a read-only client without writing.
    readonly = Database(db.db_path, read_only=True)
    readonly_plan = get_plan(readonly, _p6_PLAN_ID)
    assert readonly_plan is not None
    readonly_lanes = {
        lane.lane_id: lane.state
        for lane in project_plan_state(readonly, readonly_plan).lanes
    }
    assert readonly_lanes["B"] == "refresh-failed"

    # The failed refresh left no partial candidate and the target did not move.
    assert _p6_git(_p6_rig.repo, "rev-parse", "HEAD") == head
    assert _p6_git(_p6_rig.repo, "status", "--porcelain") == ""
    assert (_p6_rig.repo / "shared.txt").read_text(encoding="utf-8") == "first\n"
    failed_runs = [
        run
        for run in db.list_runs(limit=1000)
        if run.status is RunStatus.FAILED and run.id not in {r.id for r in runs.values()}
    ]
    assert len(failed_runs) == 1

    # No retry storm and no leapfrogging: the queue stops at the failure.
    _p6_tick(db)
    assert len(_p6_events(db, "plan_lane_refresh_failed")) == 1
    assert _run_count(db) == before + 1  # only the single failed refresh run
    assert _lanes(db)["C"].state == "stale"


@pytest.mark.packaged_routing_default
def test_auto_refresh_skips_a_superseded_lane(
    _p6_rig: RigEnvironment, _p6_planner: Any
) -> None:
    """P4: a changed lane's old candidate is an owner decision, not a refresh."""
    db = _p6_rig.db()
    runs = _prepare_wave(_p6_rig, {"A": "lane-a.txt", "B": "lane-b.txt"})
    _accept(db, runs["A"])
    set_auto_refresh(db, plan_id=_p6_PLAN_ID, enabled=True)
    with db.owner_db._get_connection() as conn:
        conn.execute(
            "UPDATE plan_lanes SET superseded_by = 'next-version'"
            " WHERE plan_id = ? AND lane_id = 'B'",
            (_p6_PLAN_ID,),
        )
        conn.commit()
    before = _run_count(db)

    _p6_tick(db)

    assert _run_count(db) == before
    assert _p6_events(db, "plan_lane_refreshed") == []
    assert _lanes(db)["B"].state == "needs-decision"


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Closing the planning CLI pauses refresh spending
# ---------------------------------------------------------------------------
def test_closed_planning_cli_pauses_auto_refresh(
    _p6_rig: RigEnvironment, _p6_planner: Any
) -> None:
    db = _p6_rig.db()
    runs = _prepare_wave(_p6_rig, {"A": "lane-a.txt", "B": "lane-b.txt"})
    head = _accept(db, runs["A"])
    set_auto_refresh(db, plan_id=_p6_PLAN_ID, enabled=True)

    # The owner closes the planning CLI and the attended terminal; the gate
    # closes with them (F17 sticky pause, F24 strict presence).
    assert _p6_planner.release() is True
    _p6_rig.end_attendance()
    gate = refresh_gate(db)
    assert gate.closed is True
    before = _run_count(db)

    result = refresh_stale_plan_candidates(db)
    assert result == () or all(not item.outcomes for item in result)
    _p6_tick(db)
    assert _run_count(db) == before
    assert _p6_events(db, "plan_lane_refreshed") == []
    assert _lanes(db)["B"].state == "stale"
    assert _p6_git(_p6_rig.repo, "rev-parse", "HEAD") == head


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Batch formation: one wave, one queue entry, one landing
# ---------------------------------------------------------------------------


def test_plan_tick_forms_one_batch_for_a_four_lane_wave(
    _p6_rig: RigEnvironment, _p6_planner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_auto_refresh_rebuilds_in_landing_order_without_accepting``.

    That test drives the tick's landing preparation one stale sibling at a
    time and proves it never accepts; it has no batch record, no combined
    commit and no owner accept for a set.  Batch formation is the other landing
    path R6 adds, so it needs its own four-lane wave assertion.

    Four candidate-ready lanes that share one base form exactly one batch in
    the tick, the projection names it, a second tick forms nothing, and the
    owner's one accept runs one stack gate and moves the target with one CAS.
    """
    from saberops.merge_queue import (
        BatchStatus,
        MemberStatus,
        accept_batch,
        batch_members,
        get_batch,
    )

    db = _p6_rig.db()
    runs = _prepare_wave(
        _p6_rig,
        {
            "A": "lane-a.txt",
            "B": "lane-b.txt",
            "C": "lane-c.txt",
            "D": "lane-d.txt",
        },
        lanes=_p6_FOUR_LANES,
    )
    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None
    base = plan_target_head(plan)
    assert base is not None

    _p6_tick(db)

    batches = _p6_batches(db)
    assert len(batches) == 1
    batch = batches[0]
    assert batch.plan_id == _p6_PLAN_ID
    assert batch.status is BatchStatus.STACKED
    assert batch.base_sha == base
    assert batch.combined_sha is not None
    members = batch_members(db, batch.batch_id)
    assert [member.lane_id for member in members] == ["A", "B", "C", "D"]
    assert {member.run_id for member in members} == {
        runs[lane].id for lane in "ABCD"
    }
    assert {member.status for member in members} == {MemberStatus.STACKED}
    assert (
        _p6_git(_p6_rig.repo, "rev-parse", f"refs/heads/{batch.branch}")
        == batch.combined_sha
    )
    formed = _p6_events(db, "plan_batch_formed")
    assert len(formed) == 1
    assert formed[0]["batch_id"] == batch.batch_id
    assert formed[0]["lane_ids"] == ["A", "B", "C", "D"]
    # The target itself has not moved: formation is not acceptance.
    assert _p6_git(_p6_rig.repo, "rev-parse", "HEAD") == base

    # The rendered projection names the queue entry and the one owner action.
    text = plan_state_path(plan).read_text(encoding="utf-8")
    assert f"batch {batch.batch_id} (A,B,C,D) - stacked, awaiting owner" in text
    assert f"`orch batch accept {batch.batch_id}`" in text
    state = project_plan_state(db, plan)
    assert [item.batch_id for item in state.batches] == [batch.batch_id]
    assert state.to_dict()["batches"][0]["status"] == "STACKED"

    # One queue per project: a second tick forms no second batch.
    _p6_tick(db)
    assert len(_p6_batches(db)) == 1
    assert len(_p6_events(db, "plan_batch_formed")) == 1

    gate_calls = _p6_fake_stack_gate(monkeypatch)
    cas_calls = _p6_count_cas(monkeypatch)
    result = accept_batch(db, batch.batch_id)

    assert result.accepted is True, result.error
    assert len(gate_calls) == 1
    assert gate_calls[0].candidate_sha == batch.combined_sha
    assert cas_calls == [("refs/heads/main", base, batch.combined_sha)]
    assert _p6_git(_p6_rig.repo, "rev-parse", "HEAD") == batch.combined_sha
    stored = get_batch(db, batch.batch_id)
    assert stored is not None and stored.status is BatchStatus.LANDED
    for lane in "ABCD":
        assert job_is_accepted(db, _p6_lane_job(db, lane)) is True
        accepted = db.get_events_by_type(runs[lane].id, "run_accepted")
        assert len(accepted) == 1
        assert accepted[0].payload is not None
        assert accepted[0].payload["via_batch"] == batch.batch_id
        assert (_p6_rig.repo / f"lane-{lane.lower()}.txt").exists()

    _p6_tick(db)
    text = plan_state_path(plan).read_text(encoding="utf-8")
    assert f"batch {batch.batch_id} (A,B,C,D) - landed" in text


@pytest.mark.packaged_routing_default
def test_plan_tick_leaves_a_two_lane_wave_on_the_per_lane_path(
    _p6_rig: RigEnvironment, _p6_planner: Any
) -> None:
    """Closest: ``test_plan_tick_forms_one_batch_for_a_four_lane_wave``.

    That test proves a four-lane wave forms one batch; the minimum is the other
    half of the same rule, and it has no three-lane wave to assert against.
    ``MIN_BATCH = 3`` means two lanes keep today's cheaper per-lane path.
    """
    db = _p6_rig.db()
    _prepare_wave(
        _p6_rig,
        {"A": "lane-a.txt", "B": "lane-b.txt"},
        lanes=_p6_LANES,
    )
    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None
    base = plan_target_head(plan)

    _p6_tick(db)

    assert _p6_batches(db) == ()
    assert _p6_events(db, "plan_batch_formed") == []
    text = plan_state_path(plan).read_text(encoding="utf-8")
    assert "## Batches" not in text
    assert _lanes(db)["A"].state == "candidate"
    assert _lanes(db)["B"].state == "candidate"
    assert _p6_git(_p6_rig.repo, "rev-parse", "HEAD") == base


@pytest.mark.packaged_routing_default
def test_closed_planning_cli_pauses_batch_formation(
    _p6_rig: RigEnvironment, _p6_planner: Any
) -> None:
    """Closest: ``test_closed_planning_cli_pauses_auto_refresh``.

    That test proves the closed planning session stops the landing refresh; it
    has only two lanes, so it can never form a batch even unpaused.  This one
    has a full three-lane wave and proves the pause, not the minimum, is what
    keeps the queue empty.
    """
    db = _p6_rig.db()
    _prepare_wave(
        _p6_rig,
        {"A": "lane-a.txt", "B": "lane-b.txt", "C": "lane-c.txt"},
        lanes=_p6_LANES,
    )
    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None
    base = plan_target_head(plan)

    # The owner closes the planning CLI and the attended terminal.
    assert _p6_planner.release() is True
    _p6_rig.end_attendance()
    gate = refresh_gate(db)
    assert gate.closed is True

    _p6_tick(db)

    assert _p6_batches(db) == ()
    assert _p6_events(db, "plan_batch_formed") == []
    assert _lanes(db)["A"].state == "candidate"
    text = plan_state_path(plan).read_text(encoding="utf-8")
    assert "## Batches" not in text
    assert _p6_git(_p6_rig.repo, "rev-parse", "HEAD") == base


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# Owner command and deterministic order
# ---------------------------------------------------------------------------


def test_owner_toggles_auto_refresh_from_the_cli(
    _p6_rig: RigEnvironment, _p6_planner: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _p6_rig.db()
    _p6_activate(_p6_rig, _p6_LANES[:1])

    code = cli_main(["plan-file", "auto-refresh", "on", "--plan", _p6_PLAN_ID, "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["auto_refresh"] is True
    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None and plan.auto_refresh is True
    assert len(_p6_events(db, "plan_auto_refresh_set")) == 1

    status = cli_main(["plan-file", "status", "--plan", _p6_PLAN_ID])
    assert status == 0
    text = capsys.readouterr().out
    assert "Auto-refresh: on" in text

    off = cli_main(["plan-file", "auto-refresh", "off", "--plan", _p6_PLAN_ID, "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert off == 0 and payload["auto_refresh"] is False
    plan = get_plan(db, _p6_PLAN_ID)
    assert plan is not None and plan.auto_refresh is False
    assert len(_p6_events(db, "plan_auto_refresh_set")) == 2

    missing = cli_main(["plan-file", "auto-refresh", "on", "--plan", "nope"])
    assert missing == 1


@pytest.mark.packaged_routing_default
def test_landing_order_is_wave_then_lane_id() -> None:
    lanes = [("P10", "10"), ("P2", "2"), ("B", "0"), ("A", "0"), ("Z", "next")]
    ordered = sorted(lanes, key=lambda lane: (*wave_sort_key(lane[1]), lane[0]))
    assert [lane[0] for lane in ordered] == ["A", "B", "P2", "P10", "Z"]
