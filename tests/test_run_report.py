"""Focused C16-B1 coverage: canonical run report + live monitor projection."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

from saberops.cli import main as orch_main
from saberops.db import Database, current_iso_timestamp
from saberops.jobs.models import Job, JobState
from saberops.jobs.service import get_job, job_status_view, review_refusal_view, submit_job
from saberops.mcp.tools import ServerContext, build_default_registry
from saberops.model_access.readiness_service import ReadinessService
from saberops.models import (
    Attempt,
    AttemptStatus,
    CheckResult,
    DispatchOutcome,
    DispatchReason,
    DispatchRole,
    DispatchStage,
    Handoff,
    PhaseKind,
    ProviderUsage,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
    Tier,
    WorkerCheckpoint,
    WorkerResult,
)
from saberops.observability import new_dispatch_evidence, update_dispatch_from_result
from saberops.observability.phase_telemetry import mark_phase_unknown
from saberops.observability.run_report import (
    REPORT_SCHEMA,
    UNKNOWN,
    build_run_report,
    canonical_report_json,
    is_terminal_report,
    render_monitor_frame,
    render_report_text,
)
from saberops.paths import owner_state_dir
from saberops.telemetry import persist_worker_usage

_CREATED = "2026-09-23T10:00:00+00:00"
_COMPLETED = "2026-09-23T10:05:00+00:00"


def _run(
    db: Database,
    run_id: str = "run_c16b1",
    *,
    status: RunStatus = RunStatus.RUNNING,
    completed_at: str | None = None,
    final_attempt_id: str | None = None,
    config: dict[str, Any] | None = None,
) -> Run:
    cfg = {"provider_override": "test", "model_override": "requested"} if config is None else config
    run = Run(
        id=run_id,
        task="docs task",
        target_repo="/tmp/does-not-exist-repo",
        base_commit="base-commit-sha",
        tier=Tier.T1,
        training_allowed=True,
        gate_command="true",
        status=status,
        created_at=_CREATED,
        completed_at=completed_at,
        final_attempt_id=final_attempt_id,
        project_id="proj_c16b1",
        config_json=json.dumps(cfg),
    )
    db.create_run(run)
    return run


def _attempt(
    db: Database,
    run_id: str,
    attempt_id: str,
    number: int,
    *,
    status: AttemptStatus = AttemptStatus.RUNNING,
    commit_sha: str | None = None,
    worktree: str = "/tmp/does-not-exist-wt",
) -> Attempt:
    attempt = Attempt(
        id=attempt_id,
        run_id=run_id,
        attempt_number=number,
        provider="test",
        model="requested",
        worktree_path=worktree,
        branch_name=f"attempt-{number}",
        status=status,
        commit_sha=commit_sha,
        created_at=_CREATED,
    )
    db.create_attempt(attempt)
    return attempt


def _dispatch(
    db: Database,
    run_id: str,
    assoc: str,
    stage: DispatchStage,
    role: DispatchRole,
    *,
    attempt_id: str | None = None,
    review_id: str | None = None,
    actual_provider: str | None = None,
    actual_model: str | None = None,
    outcome: DispatchOutcome | None = None,
    usage: list[ProviderUsage] | None = None,
) -> str:
    evidence = new_dispatch_evidence(
        run_id=run_id,
        association_id=assoc,
        stage=stage,
        role=role,
        tier=Tier.T1,
        dispatch_reason=DispatchReason.INITIAL_IMPLEMENTATION,
        requested_provider="test",
        requested_model="requested",
        task="docs task",
        attempt_id=attempt_id,
        review_id=review_id,
    )
    db.create_dispatch_evidence(evidence)
    if outcome is not None or actual_provider is not None or usage is not None:
        result = WorkerResult(
            provider="test",
            model="requested",
            status=AttemptStatus.SUCCESS,
            summary="done",
            stdout="",
            stderr="",
            actual_provider=actual_provider,
            actual_model=actual_model,
            outcome=outcome,
            usage=usage or [],
        )
        update_dispatch_from_result(evidence, result)
        db.update_dispatch_evidence(evidence)
        persist_worker_usage(
            db,
            run_id=run_id,
            association_id=assoc,
            attempt_id=attempt_id,
            review_id=review_id,
            stage=stage,
            tier=Tier.T1,
            provider="test",
            model="requested",
            prompt_bytes=10,
            transport="stdin",
            result=result,
        )
    return evidence.id


def _review_decision(*, required: bool, skip_reason: str = "", reason: str = "low risk") -> str:
    from saberops.review_adaptive import mandatory_review_decision

    return mandatory_review_decision(
        decision_id="test", owner_disabled=not required
    ).to_json()


# --- running projection -----------------------------------------------------


def test_c16b1_unknown_sentinel_is_literal() -> None:
    """The local UNKNOWN sentinel is the literal string ``"UNKNOWN"``."""
    assert UNKNOWN == "UNKNOWN"


def test_c16b1_running_projection(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1)
    _dispatch(
        db, "run_c16b1", "assoc_1", DispatchStage.IMPLEMENTATION, DispatchRole.BUILD,
        attempt_id="att_1",
    )
    db.record_event("run_c16b1", "run_started", payload={})
    db.record_event("run_c16b1", "worker_started", attempt_id="att_1", payload={})

    report = build_run_report(db, "run_c16b1")
    assert report["schema"] == REPORT_SCHEMA
    assert report["lifecycle"]["status"] == "RUNNING"
    assert report["lifecycle"]["current_stage"] == "worker"
    assert report["lifecycle"]["current_stage_source"].startswith("worker_started#")
    assert report["lifecycle"]["completed_at"] == UNKNOWN
    assert report["lifecycle"]["total_wall_seconds"] == UNKNOWN
    assert report["worker"]["requested_provider"] == "test"
    assert report["worker"]["requested_model"] == "requested"
    assert report["worker"]["actual_provider"] == UNKNOWN
    assert report["worker"]["actual_model"] == UNKNOWN
    assert report["worker"]["actual_identity_status"] == UNKNOWN
    assert report["execution"]["attempt_count"] == 1
    assert report["execution"]["worker_dispatch_count"] == 1
    assert report["acceptance"]["acceptance_status"] == "NOT_ACCEPTED"
    assert not is_terminal_report(report)
    frame = render_monitor_frame(report, now_iso="2026-09-23T10:01:00+00:00")
    assert "stage=worker" in frame
    assert "elapsed=60s" in frame


def test_c16b1_unknown_run_raises(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    try:
        build_run_report(db, "run_missing")
    except ValueError:
        return
    raise AssertionError("expected ValueError for unknown run")


# --- completed successful run ----------------------------------------------


def test_c16b1_completed_successful_run(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db, status=RunStatus.COMPLETED, completed_at=_COMPLETED, final_attempt_id="att_1")
    _attempt(db, "run_c16b1", "att_1", 1, status=AttemptStatus.SUCCESS, commit_sha="cand-sha")
    _dispatch(
        db, "run_c16b1", "assoc_1", DispatchStage.IMPLEMENTATION, DispatchRole.BUILD,
        attempt_id="att_1",
        actual_provider="test",
        actual_model="actual-model",
        outcome=DispatchOutcome.CAPABILITY_FAILURE,
        usage=[ProviderUsage(input_tokens=4, output_tokens=2, total_tokens=6,
                             usage_source="fixture")],
    )
    db.create_check(
        CheckResult(id="chk_1", attempt_id="att_1", gate_command="true", exit_code=0,
                    stdout="", stderr="", passed=True, created_at=_COMPLETED)
    )
    db.update_review_risk_decision("run_c16b1", _review_decision(required=True))
    db.create_review(
        ReviewResult(id="rev_1", run_id="run_c16b1", provider="test", model="reviewer",
                     verdict=ReviewVerdict.PASS, summary="ok", created_at=_COMPLETED)
    )
    for event_type in ("run_started", "attempt_completed", "gate_completed",
                       "review_completed", "run_completed"):
        db.record_event("run_c16b1", event_type, payload={})
    db.record_event("run_c16b1", "run_accepted",
                    payload={"candidate_sha": "cand-sha", "final_branch": "main",
                             "gate_command": "true"})

    report = build_run_report(db, "run_c16b1")
    assert report["identity"]["candidate_sha"] == "cand-sha"
    assert report["identity"]["candidate_source"] == "final_attempt"
    assert report["lifecycle"]["current_stage"] == "terminal:COMPLETED"
    assert report["lifecycle"]["current_stage_source"] == "run_row:status"
    assert report["lifecycle"]["total_wall_seconds"] == 300.0
    assert report["worker"]["actual_provider"] == "test"
    assert report["worker"]["actual_model"] == "actual-model"
    assert report["worker"]["actual_identity_status"] == "KNOWN"
    assert report["gate"]["summary"] == {"check_total": 1, "check_passed": 1,
                                         "check_failed": 0, "check_skipped": 0, "receipt_total": 0}
    assert report["review"]["review_required"] is True
    assert report["review"]["rounds"] == 1
    assert report["review"]["verdicts"] == ["PASS"]
    assert report["acceptance"]["acceptance_status"] == "ACCEPTED"
    assert report["acceptance"]["accepted_candidate_sha"] == "cand-sha"
    assert is_terminal_report(report)
    text = render_report_text(report)
    assert "candidate_sha     cand-sha (final_attempt)" in text


def test_c16b1_failed_run(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db, status=RunStatus.FAILED, completed_at=_COMPLETED)
    _attempt(db, "run_c16b1", "att_1", 1, status=AttemptStatus.FAILED)
    _dispatch(db, "run_c16b1", "assoc_1", DispatchStage.IMPLEMENTATION, DispatchRole.BUILD,
              attempt_id="att_1", outcome=DispatchOutcome.GATE_FAILURE,
              usage=[ProviderUsage(usage_source="unavailable")])
    db.create_check(
        CheckResult(id="chk_1", attempt_id="att_1", gate_command="true", exit_code=1,
                    stdout="", stderr="boom", passed=False, created_at=_COMPLETED)
    )
    db.record_event("run_c16b1", "gate_failed", payload={})
    db.record_event("run_c16b1", "run_failed", payload={})

    report = build_run_report(db, "run_c16b1")
    assert report["lifecycle"]["status"] == "FAILED"
    assert report["lifecycle"]["current_stage"] == "terminal:FAILED"
    assert report["gate"]["checks"][0]["verdict"] == "FAIL"
    assert report["acceptance"]["acceptance_status"] == "NOT_ACCEPTED"
    assert is_terminal_report(report)


# --- dispatch counting semantics -------------------------------------------


def test_c16b1_retry_vs_repair_separation(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1)
    _dispatch(db, "run_c16b1", "a1", DispatchStage.IMPLEMENTATION, DispatchRole.BUILD,
              attempt_id="att_1")
    _dispatch(db, "run_c16b1", "a2", DispatchStage.RETRY, DispatchRole.BUILD,
              attempt_id="att_1")
    _dispatch(db, "run_c16b1", "a3", DispatchStage.RETRY, DispatchRole.BUILD,
              attempt_id="att_1")
    _dispatch(db, "run_c16b1", "a4", DispatchStage.REPAIR, DispatchRole.BUILD,
              attempt_id="att_1")

    report = build_run_report(db, "run_c16b1")
    execution = report["execution"]
    assert execution["worker_dispatch_count"] == 1
    assert execution["retry_dispatch_count"] == 2
    assert execution["repair_dispatch_count"] == 1
    assert execution["reviewer_dispatch_count"] == 0


def test_c16b1_worker_vs_reviewer_dispatch_counts(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1)
    _dispatch(db, "run_c16b1", "a1", DispatchStage.IMPLEMENTATION, DispatchRole.BUILD,
              attempt_id="att_1")
    _dispatch(db, "run_c16b1", "a2", DispatchStage.RETRY, DispatchRole.BUILD,
              attempt_id="att_1")
    _dispatch(db, "run_c16b1", "a3", DispatchStage.REPAIR, DispatchRole.BUILD,
              attempt_id="att_1")
    _dispatch(db, "run_c16b1", "r1", DispatchStage.REVIEW, DispatchRole.CHECK,
              review_id="rev_1")
    _dispatch(db, "run_c16b1", "r2", DispatchStage.REVIEW, DispatchRole.CHECK,
              review_id="rev_2")

    report = build_run_report(db, "run_c16b1")
    execution = report["execution"]
    assert execution["worker_dispatch_count"] == 1
    assert execution["reviewer_dispatch_count"] == 2
    # Reviewer dispatches never leak into worker identity.
    assert report["worker"]["actual_identity_status"] == UNKNOWN


def test_c16b1_requested_never_becomes_actual(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1)
    _dispatch(db, "run_c16b1", "a1", DispatchStage.IMPLEMENTATION, DispatchRole.BUILD,
              attempt_id="att_1")

    report = build_run_report(db, "run_c16b1")
    assert report["worker"]["requested_provider"] == "test"
    assert report["worker"]["requested_model"] == "requested"
    assert report["worker"]["actual_provider"] == UNKNOWN
    assert report["worker"]["actual_model"] == UNKNOWN


def test_c16b1_mixed_actual_identities_flagged(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1)
    _dispatch(db, "run_c16b1", "a1", DispatchStage.IMPLEMENTATION, DispatchRole.BUILD,
              attempt_id="att_1", actual_provider="prov-a", actual_model="model-a",
              outcome=DispatchOutcome.CAPABILITY_FAILURE,
              usage=[ProviderUsage(usage_source="unavailable")])
    _dispatch(db, "run_c16b1", "a2", DispatchStage.RETRY, DispatchRole.BUILD,
              attempt_id="att_1", actual_provider="prov-b", actual_model="model-b",
              outcome=DispatchOutcome.CAPABILITY_FAILURE,
              usage=[ProviderUsage(usage_source="unavailable")])

    report = build_run_report(db, "run_c16b1")
    assert report["worker"]["actual_identity_status"] == "MIXED"
    assert report["worker"]["actual_provider"] == "prov-b"
    assert len(report["worker"]["dispatch_identities"]) == 2


# --- usage semantics --------------------------------------------------------


def test_c16b1_usage_events_are_not_dispatch_counts(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1)
    result = WorkerResult(
        provider="test", model="requested", status=AttemptStatus.SUCCESS,
        summary="done", stdout="", stderr="",
        usage=[
            ProviderUsage(input_tokens=10, output_tokens=5, cache_read_tokens=3,
                          cache_write_tokens=1, reasoning_tokens=2, total_tokens=15,
                          usage_source="fixture"),
            ProviderUsage(usage_source="unavailable"),
        ],
    )
    evidence = new_dispatch_evidence(
        run_id="run_c16b1", association_id="assoc_1",
        stage=DispatchStage.IMPLEMENTATION, role=DispatchRole.BUILD, tier=Tier.T1,
        dispatch_reason=DispatchReason.INITIAL_IMPLEMENTATION,
        requested_provider="test", requested_model="requested",
        task="docs task", attempt_id="att_1",
    )
    db.create_dispatch_evidence(evidence)
    update_dispatch_from_result(evidence, result)
    db.update_dispatch_evidence(evidence)
    persist_worker_usage(
        db, run_id="run_c16b1", association_id="assoc_1", attempt_id="att_1",
        review_id=None, stage=DispatchStage.IMPLEMENTATION, tier=Tier.T1,
        provider="test", model="requested", prompt_bytes=10, transport="stdin",
        result=result,
    )

    report = build_run_report(db, "run_c16b1")
    usage = report["usage"]
    assert usage["provider_usage_event_count"] == 2
    assert report["execution"]["worker_dispatch_count"] == 1
    assert usage["input_tokens"] == 10
    assert usage["output_tokens"] == 5
    assert usage["cache_read_tokens"] == 3
    assert usage["cache_write_tokens"] == 1
    assert usage["reasoning_tokens"] == 2
    assert usage["total_tokens"] == 15
    assert usage["calls_with_known_usage"] == 1
    assert usage["calls_with_unknown_usage"] == 1


def test_c16b1_all_unknown_usage_stays_unknown(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1)
    _dispatch(db, "run_c16b1", "a1", DispatchStage.IMPLEMENTATION, DispatchRole.BUILD,
              attempt_id="att_1", outcome=DispatchOutcome.CAPABILITY_FAILURE,
              usage=[ProviderUsage(usage_source="unavailable")])

    report = build_run_report(db, "run_c16b1")
    for field in ("input_tokens", "output_tokens", "cache_read_tokens",
                  "cache_write_tokens", "reasoning_tokens", "total_tokens"):
        assert report["usage"][field] == UNKNOWN, field


# --- review semantics -------------------------------------------------------


def test_c16b1_owner_disabled_review_skip(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db, status=RunStatus.COMPLETED, completed_at=_COMPLETED, final_attempt_id="att_1")
    _attempt(db, "run_c16b1", "att_1", 1, status=AttemptStatus.SUCCESS, commit_sha="cand")
    db.update_review_risk_decision("run_c16b1", _review_decision(required=False))

    report = build_run_report(db, "run_c16b1")
    assert report["review"]["review_required"] is False
    assert report["review"]["review_skip_reason"] == "owner-disabled"
    assert report["review"]["rounds"] == 0
    assert report["review"]["verdicts"] == []


def test_c16b1_independent_review(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1)
    db.update_review_risk_decision("run_c16b1", _review_decision(required=True))
    db.create_review(
        ReviewResult(id="rev_1", run_id="run_c16b1", provider="test", model="reviewer",
                     verdict=ReviewVerdict.BLOCK, summary="issue", created_at=_CREATED))
    db.create_review(
        ReviewResult(id="rev_2", run_id="run_c16b1", provider="test", model="reviewer",
                     verdict=ReviewVerdict.PASS, summary="fixed", created_at=_COMPLETED))
    _dispatch(db, "run_c16b1", "r1", DispatchStage.REVIEW, DispatchRole.CHECK,
              review_id="rev_1")
    _dispatch(db, "run_c16b1", "r2", DispatchStage.REVIEW, DispatchRole.CHECK,
              review_id="rev_2")

    report = build_run_report(db, "run_c16b1")
    assert report["review"]["review_required"] is True
    assert report["review"]["rounds"] == 2
    assert report["review"]["verdicts"] == ["BLOCK", "PASS"]
    assert report["execution"]["reviewer_dispatch_count"] == 2


def test_c16b1_malformed_review_decision_fails_closed(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    db.update_review_risk_decision("run_c16b1", "{not-json")

    report = build_run_report(db, "run_c16b1")
    assert report["review"]["review_required"] is True
    assert any("fail closed" in gap for gap in report["evidence_gaps"])


# --- acceptance semantics ---------------------------------------------------


def test_c16b1_durable_acceptance_without_repo_present(tmp_path: Path) -> None:
    """Acceptance comes from the durable event even though the target repo path
    does not exist on disk: the live HEAD is never consulted."""
    assert not Path("/tmp/does-not-exist-repo").exists()
    db = Database(tmp_path / "state.db")
    _run(db, status=RunStatus.COMPLETED, completed_at=_COMPLETED, final_attempt_id="att_1")
    _attempt(db, "run_c16b1", "att_1", 1, status=AttemptStatus.SUCCESS, commit_sha="cand-sha")
    db.record_event("run_c16b1", "run_accepted",
                    payload={"candidate_sha": "cand-sha", "final_branch": "main"})

    report = build_run_report(db, "run_c16b1")
    assert report["acceptance"]["acceptance_status"] == "ACCEPTED"
    assert report["acceptance"]["accepted_candidate_sha"] == "cand-sha"
    assert "current_head" not in json.dumps(report)


def test_c16b1_no_acceptance_inference(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db, status=RunStatus.COMPLETED, completed_at=_COMPLETED, final_attempt_id="att_1")
    _attempt(db, "run_c16b1", "att_1", 1, status=AttemptStatus.SUCCESS, commit_sha="cand-sha")

    report = build_run_report(db, "run_c16b1")
    assert report["acceptance"]["acceptance_status"] == "NOT_ACCEPTED"
    assert report["acceptance"]["accepted_candidate_sha"] == UNKNOWN


# --- failures, resumes, determinism ----------------------------------------


def test_c16b1_provider_runtime_failure_warns(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1, status=AttemptStatus.FAILED)
    _dispatch(db, "run_c16b1", "a1", DispatchStage.IMPLEMENTATION, DispatchRole.BUILD,
              attempt_id="att_1", outcome=DispatchOutcome.PROVIDER_OR_RUNTIME_FAILURE,
              usage=[ProviderUsage(usage_source="unavailable")])
    db.create_review(
        ReviewResult(id="rev_1", run_id="run_c16b1", provider="test", model="reviewer",
                     verdict=ReviewVerdict.REVIEW_EXECUTION_FAILED, summary="down",
                     created_at=_CREATED))

    report = build_run_report(db, "run_c16b1")
    assert any("provider/runtime failure" in warning for warning in report["warnings"])
    assert any("REVIEW_EXECUTION_FAILED" in warning for warning in report["warnings"])
    frame = render_monitor_frame(report)
    assert "Warnings (2)" in frame


def test_c16b1_resume_count_from_events(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    db.record_event("run_c16b1", "worker_started", payload={})
    db.record_event("run_c16b1", "worker_resumed", payload={})
    db.record_event("run_c16b1", "worker_resumed", payload={})

    report = build_run_report(db, "run_c16b1")
    assert report["execution"]["resume_count"] == 2


def test_c16b1_json_stability_and_determinism(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db, status=RunStatus.COMPLETED, completed_at=_COMPLETED, final_attempt_id="att_1")
    _attempt(db, "run_c16b1", "att_1", 1, status=AttemptStatus.SUCCESS, commit_sha="cand")
    _dispatch(db, "run_c16b1", "a1", DispatchStage.IMPLEMENTATION, DispatchRole.BUILD,
              attempt_id="att_1", actual_provider="test", actual_model="m",
              outcome=DispatchOutcome.CAPABILITY_FAILURE,
              usage=[ProviderUsage(input_tokens=1, output_tokens=1, total_tokens=2,
                                   usage_source="fixture")])

    first = canonical_report_json(build_run_report(db, "run_c16b1"))
    second = canonical_report_json(build_run_report(db, "run_c16b1"))
    assert first == second
    # Canonical form: sorted keys, compact separators.
    assert first == json.dumps(json.loads(first), sort_keys=True,
                               separators=(",", ":"),
                               ensure_ascii=False).encode("utf-8")


def test_c16b1_changed_paths_from_durable_checkpoint(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1)
    db.create_worker_checkpoint(
        WorkerCheckpoint(id="ckpt_1", run_id="run_c16b1", source_attempt_id="att_1",
                         source_base_sha="base", checkpoint_sha="ckpt",
                         reason="test", changed_paths=("b.md", "a.md"),
                         created_at=_CREATED))

    report = build_run_report(db, "run_c16b1")
    assert report["workspace"]["changed_paths"] == ["a.md", "b.md"]
    assert report["workspace"]["cleanup_state"] == "CLEANED_UNRECORDED"


def test_c16b1_cleanup_state_from_durable_storage_event(tmp_path: Path) -> None:
    """A recorded worktree removal is durable cleanup evidence, not a guess."""
    db = Database(tmp_path / "state.db")
    _run(db, status=RunStatus.COMPLETED, completed_at=_COMPLETED, final_attempt_id="att_1")
    _attempt(db, "run_c16b1", "att_1", 1, status=AttemptStatus.SUCCESS, commit_sha="cand")
    db.record_storage_event(
        at=_COMPLETED,
        phase="result",
        action="remove-worktree",
        artifact_class="attempt-worktree",
        artifact_ref="/tmp/does-not-exist-wt",
        artifact_identity="/tmp/does-not-exist-wt",
        reason="test cleanup",
        run_id="run_c16b1",
    )

    report = build_run_report(db, "run_c16b1")
    assert report["workspace"]["cleanup_state"] == "CLEANED"
    assert not any("cleanup" in gap for gap in report["evidence_gaps"])


# --- CLI + API surfaces -----------------------------------------------------


def test_c16b1_cli_report_and_monitor(tmp_path: Path, capsys: Any) -> None:
    db_path = tmp_path / "state.db"
    db = Database(db_path)
    _run(db, status=RunStatus.COMPLETED, completed_at=_COMPLETED, final_attempt_id="att_1")
    _attempt(db, "run_c16b1", "att_1", 1, status=AttemptStatus.SUCCESS, commit_sha="cand")

    assert orch_main(["report", "run_c16b1", "--json", "--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["identity"]["run_id"] == "run_c16b1"
    assert payload["schema"] == REPORT_SCHEMA

    assert orch_main(["report", "run_c16b1", "--db", str(db_path)]) == 0
    text = capsys.readouterr().out
    assert "Run report  run_c16b1" in text
    assert "evidence_gaps" in text

    assert orch_main(["monitor", "run_c16b1", "--once", "--db", str(db_path)]) == 0
    frame = capsys.readouterr().out
    assert "Run run_c16b1" in frame
    assert "terminal:COMPLETED" in frame

    # Terminal runs exit cleanly even without --once.
    assert orch_main(["monitor", "run_c16b1", "--db", str(db_path),
                      "--interval", "0.5"]) == 0

    assert orch_main(["report", "run_missing", "--db", str(db_path)]) == 1




# --- plan / build / check roles (ADR-0005 §3) ------------------------------


def test_roles_show_who_planned_built_and_checked(tmp_path: Path) -> None:
    """Every run record names the plan, build and check roles."""
    db = Database(tmp_path / "state.db")
    _run(db)
    db.record_event(
        "run_c16b1",
        "run_created",
        payload={
            "planned_by": {
                "identity": "claude-code",
                "client": "claude-code",
                "session_id": "session-1",
                "source": "planning lease",
            }
        },
    )
    _attempt(db, "run_c16b1", "att_1", 1)
    _dispatch(
        db,
        "run_c16b1",
        "a1",
        DispatchStage.IMPLEMENTATION,
        DispatchRole.BUILD,
        attempt_id="att_1",
        actual_provider="codex",
        actual_model="gpt-5.6-terra",
    )
    db.create_review(
        ReviewResult(
            id="rev_1",
            run_id="run_c16b1",
            provider="anthropic",
            model="claude-sonnet-4-6",
            verdict=ReviewVerdict.PASS,
            summary="ok",
            created_at=_COMPLETED,
        )
    )

    report = build_run_report(db, "run_c16b1")
    roles = report["roles"]
    assert roles["plan"]["identity"] == "claude-code"
    assert roles["plan"]["session_id"] == "session-1"
    assert roles["build"]["provider"] == "codex"
    assert roles["build"]["model"] == "gpt-5.6-terra"
    assert roles["build"]["identity_status"] == "reported"
    assert roles["check"]["provider"] == "anthropic"
    assert roles["check"]["model"] == "claude-sonnet-4-6"
    assert roles["check"]["verdict"] == "PASS"
    text = render_report_text(report)
    assert "roles" in text
    assert "plan   claude-code" in text
    assert "build  codex/gpt-5.6-terra" in text
    assert "check  anthropic/claude-sonnet-4-6" in text


def test_roles_stay_unknown_without_evidence(tmp_path: Path) -> None:
    """An unreported role stays UNKNOWN; the record never invents an identity."""
    db = Database(tmp_path / "state.db")
    _run(db)

    roles = build_run_report(db, "run_c16b1")["roles"]
    assert roles["plan"]["identity"] == UNKNOWN
    assert roles["build"]["provider"] == UNKNOWN
    assert roles["build"]["identity_status"] == UNKNOWN
    assert roles["check"]["verdict"] == UNKNOWN


def test_legacy_dispatch_and_review_evidence_roles_load(tmp_path: Path) -> None:
    """Durable evidence written before ADR-0005 §3 keeps loading."""
    db = Database(tmp_path / "state.db")
    _run(db)
    _attempt(db, "run_c16b1", "att_1", 1)
    _dispatch(
        db,
        "run_c16b1",
        "a1",
        DispatchStage.IMPLEMENTATION,
        DispatchRole.BUILD,
        attempt_id="att_1",
        actual_provider="codex",
        actual_model="gpt-5.6-terra",
    )
    # Rewrite the stored role to its pre-ADR-0005 spelling, as an old row has.
    with db._get_connection() as conn:
        conn.execute(
            "UPDATE dispatch_evidence SET role = 'BULK' WHERE id = ?",
            (db.get_dispatch_evidence_for_run("run_c16b1")[0].id,),
        )
    dispatches = db.get_dispatch_evidence_for_run("run_c16b1")
    assert [d.role for d in dispatches] == [DispatchRole.BUILD]
    report = build_run_report(db, "run_c16b1")
    assert report["roles"]["build"]["provider"] == "codex"


def test_full_gate_receipt_projects_failed_and_invalid_timestamps(tmp_path: Path) -> None:
    db = Database(tmp_path / "report.db")
    run = _run(db)
    db.record_event(run.id, "full_gate_receipt", payload={
        "candidate_sha": "candidate", "gate_command": "check",
        "passed": False, "started_at": "invalid", "finished_at": _COMPLETED,
    })
    report = build_run_report(db, run.id)
    receipt = report["gate"]["receipts"][0]
    assert receipt["verdict"] == "FAIL"
    assert receipt["duration_seconds"] == UNKNOWN
    assert "[FAIL] full_gate_receipt" in render_report_text(report)


# ---------------------------------------------------------------------------
# --- folded from tests/test_h51_review_refusal_surfaces.py (H51) ---
# ---------------------------------------------------------------------------

def _tick(db: Database) -> None:
    from saberops.capacity.loop import run_scheduler_loop

    readiness = ReadinessService.for_owner_state(owner_state_dir())
    run_scheduler_loop(db, once=True, readiness_service=readiness)


def _refused_job(rig: RigEnvironment) -> str:
    db = rig.db()
    submitted = submit_job(db, repo=rig.repo, goal="Surface a refused review")
    _tick(db)
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    run = rig.wait_for_run(job.current_run_id, timeout=60.0)
    assert run.status is RunStatus.FAILED, run.result_summary
    _tick(db)
    return submitted.job.job_id


@pytest.mark.packaged_routing_default
def test_review_unavailable_reaches_wait_job_and_job_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quota-blocked reviewer names the cause and the owner's next action."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch, reviewer_remaining=0)
    db = rig.db()
    job_id = _refused_job(rig)

    job = get_job(db, job_id)
    assert job is not None
    assert job.state is JobState.FAILED

    view = job_status_view(db, job)
    assert view["reason"] and "quota" in view["reason"].lower(), view["reason"]
    review = view["review"]
    assert review["verdict"] == ReviewVerdict.REVIEW_UNAVAILABLE.value
    assert review["reason"] == "quota"
    assert review["next_action"]

    context = ServerContext(
        db_path=db.db_path,
        questions_store=owner_state_dir() / "questions.json",
    )
    registry = build_default_registry(context)
    waited = registry.call("wait_job", {"job_id": job_id, "timeout_seconds": 0})
    assert waited["outcome"] == "final"
    assert waited["job"]["state"] == JobState.FAILED.value
    assert waited["job"]["review"]["reason"] == "quota"
    assert "quota" in waited["guidance"].lower()
    assert "resume_job" in waited["guidance"]
    assert waited["result"]["review"] == waited["job"]["review"]

    fetched = registry.call("get_job", {"job_id": job_id})
    assert fetched["result"]["review"]["verdict"] == (
        ReviewVerdict.REVIEW_UNAVAILABLE.value
    )


@pytest.mark.packaged_routing_default
class _RefusalDB:
    """The two durable reads the refusal projection makes."""

    def __init__(
        self,
        review: ReviewResult,
        skips: list[dict[str, Any]] | None = None,
    ) -> None:
        self._review = review
        self._skips = skips or []

    def get_reviews_for_run(self, run_id: str) -> list[ReviewResult]:
        assert run_id == self._review.run_id
        return [self._review]

    def get_events_by_type(self, run_id: str, event_type: str) -> list[Any]:
        assert event_type == "review_candidate_skipped"
        return [SimpleNamespace(payload=dict(skip)) for skip in self._skips]


def _job(state: JobState = JobState.FAILED) -> Job:
    return Job.from_dict(
        {
            "job_id": "job_h51",
            "caller_id": "orchestrator",
            "repo": "/tmp/repo",
            "base_ref": "HEAD",
            "base_sha": "0" * 40,
            "goal": "surface a refused review",
            "requirements": {},
            "state": state.value,
            "failure_reason": "RUN_FAILED" if state is JobState.FAILED else None,
            "current_run_id": "run_h51",
            "run_ids": ["run_h51"],
        }
    )


def _review(
    verdict: ReviewVerdict,
    *,
    summary: str = "No reviewer available",
    details: str = "",
) -> ReviewResult:
    return ReviewResult(
        id="rev_h51",
        run_id="run_h51",
        provider="",
        model="",
        verdict=verdict,
        summary=summary,
        details=details,
        created_at=current_iso_timestamp(),
    )


@pytest.mark.packaged_routing_default
@pytest.mark.parametrize(
    ("review", "skips", "reason"),
    [
        (
            _review(ReviewVerdict.REVIEW_UNAVAILABLE),
            [{"provider": "anthropic", "model": "claude-sonnet", "reason": "quota_blocked"}],
            "quota",
        ),
        (
            _review(ReviewVerdict.REVIEW_UNAVAILABLE),
            [{"provider": "codex", "model": "gpt-6", "reason": "same_model_as_worker"}],
            "no_independent_reviewer",
        ),
        (
            _review(ReviewVerdict.REVIEW_UNAVAILABLE),
            [],
            "no_independent_reviewer",
        ),
        (
            _review(
                ReviewVerdict.REVIEW_EXECUTION_FAILED,
                summary="Reviewer execution failed (no usable verdict produced)",
                details="- anthropic / claude-sonnet (status=TIMEOUT, error=TIMEOUT)",
            ),
            [{"provider": "anthropic", "model": "claude-sonnet", "reason": "provider_unavailable"}],
            "timeout",
        ),
        (
            _review(
                ReviewVerdict.REVIEW_EXECUTION_FAILED,
                summary="Reviewer execution failed (no usable verdict produced)",
                details="- anthropic / claude-sonnet (status=FAILED, error=non-zero exit)",
            ),
            [{"provider": "anthropic", "model": "claude-sonnet", "reason": "provider_unavailable"}],
            "execution_failed",
        ),
        (
            _review(ReviewVerdict.REVIEW_UNAVAILABLE),
            [
                {
                    "provider": "anthropic",
                    "model": "claude-sonnet",
                    "reason": "provider_readiness_not_ready",
                }
            ],
            "unavailable",
        ),
    ],
)
def test_refusal_categories_name_the_owner_action(
    review: ReviewResult,
    skips: list[dict[str, Any]],
    reason: str,
) -> None:
    """Each refusal kind says why and what the owner does next."""
    view = review_refusal_view(_RefusalDB(review, skips), _job())
    assert view is not None
    assert view["reason"] == reason
    assert view["next_action"]
    if skips:
        assert skips[0]["provider"] in view["detail"]


@pytest.mark.packaged_routing_default
@pytest.mark.parametrize(
    "verdict", [ReviewVerdict.PASS, ReviewVerdict.BLOCK, ReviewVerdict.PASS_WITH_BACKLOG]
)
def test_a_substantive_review_is_not_a_refusal(verdict: ReviewVerdict) -> None:
    assert review_refusal_view(_RefusalDB(_review(verdict)), _job()) is None


# ---------------------------------------------------------------------------
# --- folded from tests/test_h24_one_projection.py (H24) ---
# ---------------------------------------------------------------------------

_H24_CREATED = "2026-11-24T09:00:00+00:00"


_H24_COMPLETED = "2026-11-24T09:05:00+00:00"


_RUN_ID = "run_h24"


_CANDIDATE = "cand-a"


_REPAIR_HEAD = "cand-b"


_CHECKPOINT = "checkpoint-sha"


def _recorded_run(db: Database) -> None:
    """Record one run with the evidence every kept view reads."""
    db.create_run(
        Run(
            id=_RUN_ID,
            task="one projection",
            target_repo=str(db.db_path.parent),
            base_commit="base-sha",
            tier=Tier.T1,
            training_allowed=True,
            gate_command="make check",
            status=RunStatus.RUNNING,
            created_at=_H24_CREATED,
            final_attempt_id=f"{_RUN_ID}_a2",
            project_id="proj_h24",
            config_json=json.dumps({"provider_override": "test", "model_override": "worker"}),
        )
    )
    db.create_attempt(
        Attempt(
            id=f"{_RUN_ID}_a1",
            run_id=_RUN_ID,
            attempt_number=1,
            provider="test",
            model="worker",
            worktree_path=str(db.db_path.parent),
            branch_name="attempt-a",
            status=AttemptStatus.FAILED,
            base_sha="base-sha",
            commit_sha=_CANDIDATE,
            interruption_reason="QUOTA_EXHAUSTED",
            created_at=_H24_CREATED,
            completed_at=_H24_COMPLETED,
        )
    )
    db.create_attempt(
        Attempt(
            id=f"{_RUN_ID}_a2",
            run_id=_RUN_ID,
            attempt_number=2,
            provider="other",
            model="other-model",
            worktree_path=str(db.db_path.parent),
            branch_name="attempt-b",
            status=AttemptStatus.SUCCESS,
            base_sha="base-sha",
            commit_sha=_CANDIDATE,
            created_at=_H24_CREATED,
            completed_at=_H24_COMPLETED,
        )
    )
    db.create_attempt(
        Attempt(
            id=f"{_RUN_ID}_a3",
            run_id=_RUN_ID,
            attempt_number=3,
            provider="other",
            model="other-model",
            worktree_path=str(db.db_path.parent),
            branch_name="attempt-c",
            status=AttemptStatus.FAILED,
            base_sha=_CANDIDATE,
            commit_sha=_REPAIR_HEAD,
            created_at=_H24_CREATED,
            completed_at=_H24_COMPLETED,
        )
    )
    db.create_worker_checkpoint(
        WorkerCheckpoint(
            id="checkpoint-1",
            run_id=_RUN_ID,
            source_attempt_id=f"{_RUN_ID}_a1",
            source_base_sha="base-sha",
            checkpoint_sha=_CHECKPOINT,
            reason="quota",
            changed_paths=("src/app.py",),
            created_at=_H24_CREATED,
        )
    )
    db.create_handoff(
        Handoff(
            id="handoff-1",
            run_id=_RUN_ID,
            kind="handoff_full",
            version=1,
            content="resume from the checkpoint",
            created_at=_H24_CREATED,
        )
    )
    review_dispatch = new_dispatch_evidence(
        run_id=_RUN_ID,
        association_id="rev-1",
        attempt_id=f"{_RUN_ID}_a2",
        review_id="rev-1",
        stage=DispatchStage.REVIEW,
        role=DispatchRole.CHECK,
        tier=Tier.T1,
        dispatch_reason=DispatchReason.INITIAL_IMPLEMENTATION,
        requested_provider="test",
        requested_model="reviewer",
        task="review the candidate",
    )
    db.create_dispatch_evidence(review_dispatch)
    update_dispatch_from_result(
        review_dispatch,
        WorkerResult(
            provider="test",
            model="reviewer",
            status=AttemptStatus.SUCCESS,
            summary="reviewed",
            stdout="",
            stderr="",
            actual_provider="test",
            actual_model="reviewer",
            outcome=DispatchOutcome.UNKNOWN,
            commit_sha=_CANDIDATE,
        ),
    )
    db.update_dispatch_evidence(review_dispatch)
    persist_worker_usage(
        db,
        run_id=_RUN_ID,
        association_id="rev-1",
        attempt_id=f"{_RUN_ID}_a2",
        review_id="rev-1",
        stage=DispatchStage.REVIEW,
        tier=Tier.T1,
        provider="test",
        model="reviewer",
        prompt_bytes=10,
        transport="stdin",
        result=WorkerResult(
            provider="test",
            model="reviewer",
            status=AttemptStatus.SUCCESS,
            summary="reviewed",
            stdout="",
            stderr="",
            actual_provider="test",
            actual_model="reviewer",
            outcome=DispatchOutcome.UNKNOWN,
        ),
    )
    db.create_check(
        CheckResult(
            id="chk-1",
            attempt_id=f"{_RUN_ID}_a3",
            gate_command="make check",
            exit_code=1,
            stdout="",
            stderr="FAILED tests/test_app.py::test_greeting - 1 failed",
            passed=False,
            created_at=_H24_COMPLETED,
        )
    )
    db.create_review(
        ReviewResult(
            id="rev-1",
            run_id=_RUN_ID,
            provider="test",
            model="reviewer",
            verdict=ReviewVerdict.PASS,
            summary="looks right",
            details="reviewer detail line",
            created_at=_H24_COMPLETED,
        )
    )
    db.record_event(_RUN_ID, "run_started", payload={})
    db.record_event(_RUN_ID, "gate_failed", attempt_id=f"{_RUN_ID}_a3", payload={})
    db.record_event(
        _RUN_ID,
        "run_accepted",
        payload={"candidate_sha": _CANDIDATE, "final_branch": "main"},
    )


def test_kept_views_state_the_same_facts(tmp_path: Path) -> None:
    from saberops.mcp.tools import _catch_up_check, _catch_up_review, _catch_up_switch

    db = Database(tmp_path / "state.db")
    _recorded_run(db)
    report = build_run_report(db, _RUN_ID)

    # The candidate is the run's frozen final attempt, never "the latest commit".
    assert report["identity"]["candidate_sha"] == _CANDIDATE
    assert report["identity"]["candidate_source"] == "final_attempt"

    # The failed check assessed the repair head, not the accepted candidate.
    check = report["gate"]["checks"][-1]
    assert check["assessed_commit"] == _REPAIR_HEAD
    assert check["assessed_current_candidate"] is False
    assert check["passed"] is False
    assert "1 failed" in check["output_excerpt"]

    # The review assessed the candidate through its REVIEW dispatch row.
    review = report["review"]["round_detail"][-1]
    assert review["assessed_commit"] == _CANDIDATE
    assert review["assessed_current_candidate"] is True
    assert review["summary_excerpt"] == "looks right"
    assert review["carried"] is False

    # catch_up reads exactly these facts, not its own copies.
    assert _catch_up_check(report, _CANDIDATE) == {
        "check_id": "chk-1",
        "attempt_id": f"{_RUN_ID}_a3",
        "assessed_commit": _REPAIR_HEAD,
        "assessed_current_candidate": False,
        "passed": False,
        "skipped": False,
        "gate_command": "make check",
        "exit_code": 1,
        "excerpt": check["output_excerpt"],
    }
    assert _catch_up_review(report, _CANDIDATE) == {
        "review_id": "rev-1",
        "assessed_commit": _CANDIDATE,
        "assessed_current_candidate": True,
        "verdict": "PASS",
        "provider": "test",
        "model": "reviewer",
        "created_at": _H24_COMPLETED,
        "excerpt": "looks right",
        "carried": False,
        "carried_from_review_id": None,
    }
    switch = _catch_up_switch(report)
    assert switch is not None
    assert switch["reason"] == "QUOTA_EXHAUSTED"
    assert switch["from"]["attempt_id"] == f"{_RUN_ID}_a1"
    assert switch["to"]["attempt_id"] == f"{_RUN_ID}_a2"
    assert switch["checkpoint_sha"] == _CHECKPOINT
    assert switch["continued_from_checkpoint"] is False
    assert switch["work_location_preserved"] is True

    # report text and the live frame are rendered from the same mapping.
    text = render_report_text(report)
    assert f"candidate_sha     {_CANDIDATE} (final_attempt)" in text
    assert "[FAIL] exit=1" in text
    assert "verdicts     PASS" in text
    frame = render_monitor_frame(report, now_iso=_H24_COMPLETED)
    assert f"Run {_RUN_ID}  [RUNNING]" in frame
    assert "Pipeline worker=0x" in frame
    assert "acceptance=ACCEPTED" in frame

    # Deterministic: the same store yields byte-identical canonical JSON.
    assert canonical_report_json(report) == canonical_report_json(build_run_report(db, _RUN_ID))


def test_report_evidence_carries_the_retired_snapshot_facts(tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    _recorded_run(db)
    bindings = [{"ref": "read_file"}, {"ref": "write_file"}]
    digest = hashlib.sha256(
        json.dumps(
            sorted(bindings, key=lambda item: item["ref"]),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    run = db.get_run(_RUN_ID)
    assert run is not None
    with sqlite3.connect(db.db_path) as conn:
        conn.execute(
            "UPDATE runs SET tool_contract_json = ?, tool_contract_digest = ? WHERE id = ?",
            (
                json.dumps({"schema_version": 1, "bindings": bindings, "digest": digest}),
                digest,
                _RUN_ID,
            ),
        )
        conn.commit()
    mark_phase_unknown(
        db,
        run_id=_RUN_ID,
        phase=PhaseKind.REVIEW,
        source_kind="test",
        notes="no boundary in this fixture",
    )

    evidence = build_run_report(db, _RUN_ID)["evidence"]

    assert [row["id"] for row in evidence["candidate_lineage"]] == [
        f"{_RUN_ID}_a1",
        f"{_RUN_ID}_a2",
        f"{_RUN_ID}_a3",
    ]
    assert len(evidence["dispatches"]) == 1
    assert evidence["dispatches"][0]["review_id"] == "rev-1"
    assert [row["id"] for row in evidence["review_evidence"]] == ["rev-1"]
    assert evidence["review_evidence"][0]["details"] == "reviewer detail line"
    assert evidence["project_scope"] is None
    assert evidence["continuation"]["checkpoint_count"] == 1
    assert evidence["continuation"]["handoffs"][0]["byte_count"] == len(
        "resume from the checkpoint"
    )
    assert evidence["frozen_tool_contract"] is not None
    assert evidence["frozen_tool_contract"]["digest"] == digest
    assert evidence["phases"]["summary"]["REVIEW"]["UNKNOWN"] == 1
    assert evidence["phases"]["rows"][0]["status"] == "UNKNOWN"
    completeness = evidence["completeness"]
    assert completeness["dispatch_count"] == 1
    assert completeness["usage_row_count"] == 1
    assert completeness["dispatch_contract_complete"] is True
    assert completeness["usage_association_complete"] is True
    assert completeness["reconstruction_complete"] is True


def test_terminal_status_comes_from_the_canonical_set(tmp_path: Path) -> None:
    """The follow view and the report agree on every terminal status."""
    db = Database(tmp_path / "state.db")
    db.create_run(
        Run(
            id="run_preempted",
            task="preempted",
            target_repo=str(tmp_path),
            base_commit="base-sha",
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.PREEMPTED,
            created_at=_H24_CREATED,
            completed_at=_H24_COMPLETED,
        )
    )
    report = build_run_report(db, "run_preempted")
    assert report["lifecycle"]["status"] == "PREEMPTED"
    assert is_terminal_report(report) is True


def test_unused_trace_and_phase_readers_are_gone() -> None:
    from saberops import db as db_module

    for name in (
        "get_attempt_trace",
        "get_attempt_traces_for_run",
        "get_tool_effects_for_run",
        "get_worker_activations_for_run",
        "get_phase_observation",
    ):
        assert not hasattr(db_module.Database, name)
