"""Job store + state machine (M2-3 sections C + D)."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from lifecycle_rig import build_lifecycle_rig

from saberops.db import Database, current_iso_timestamp
from saberops.jobs import store
from saberops.jobs.models import (
    Job,
    JobRequirements,
    JobRole,
    JobState,
    Priority,
    WaitingReason,
)
from saberops.jobs.store import insert_job, mark_dispatched, reconcile_transition
from saberops.mcp.evidence import EvidenceRoots
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.ledger import EventLedger
from saberops.mcp.protocol import McpServer
from saberops.mcp.tools import ServerContext
from saberops.models import (
    Attempt,
    AttemptStatus,
    DispatchStage,
    Run,
    RunStatus,
    Tier,
    WorkerRequest,
)
from saberops.telemetry import persist_worker_usage
from saberops.workers.codex import CodexAdapter
from saberops.workers.opencode import OpenCodeAdapter

_NOW = datetime(2026, 10, 12, 12, 0, 0, tzinfo=UTC)


def _db(tmp_path: Path, name: str = "jobs.db") -> Database:
    return Database(tmp_path / name)


def _job(job_id: str, *, state: JobState = JobState.QUEUED) -> Job:
    waiting = WaitingReason.NEW if state == JobState.QUEUED else None
    current = "run_1" if state == JobState.RUNNING else None
    run_ids = ("run_1",) if state == JobState.RUNNING else ()
    failure = None
    if state == JobState.FAILED:
        failure = "RUN_FAILED"
    return Job(
        job_id=job_id,
        idempotency_key=None,
        caller_id="owner",
        repo="/tmp/repo",
        base_ref="HEAD",
        base_sha="abc123",
        goal="do the thing",
        acceptance=None,
        requirements=JobRequirements(role=JobRole.BUILD),
        priority=Priority.NORMAL,
        state=state,
        waiting_reason=waiting,
        failure_reason=failure,
        current_run_id=current,
        run_ids=run_ids,
        created_at=_NOW.isoformat(),
        updated_at=_NOW.isoformat(),
        request_digest="digest-" + job_id,
    )


def _seed(db: Database, job_id: str, state: JobState = JobState.QUEUED) -> Job:
    return store.insert_job(db, _job(job_id, state=state), now=_NOW)


# ---------------------------------------------------------------------------
# tables
# ---------------------------------------------------------------------------


def test_tables_created_idempotently_in_owner_db(tmp_path: Path) -> None:
    owner_path = tmp_path / "owner.db"
    project_path = tmp_path / "project.db"
    db = Database(project_path, owner_db=Database(owner_path))
    store.ensure_tables(db)
    store.ensure_tables(db)
    assert owner_path.exists()
    import sqlite3

    names = {
        r[0]
        for r in sqlite3.connect(str(owner_path))
        .execute("SELECT name FROM sqlite_master WHERE type='table'")
        .fetchall()
    }
    assert {"jobs", "job_events"} <= names
    # A project Database with an owner_db writes jobs to the owner file.
    _seed(db, "job_owner_1")
    assert store.get_job(db, "job_owner_1") is not None
    if project_path.exists():
        project_names = {
            r[0]
            for r in sqlite3.connect(str(project_path))
            .execute("SELECT name FROM sqlite_master WHERE type='table'")
            .fetchall()
        }
        assert "jobs" not in project_names


# ---------------------------------------------------------------------------
# allowed transitions write exactly one event
# ---------------------------------------------------------------------------


def test_submit_writes_one_event(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, "job_submit_1")
    events = store.list_events(db, "job_submit_1")
    assert len(events) == 1
    assert events[0]["from_state"] is None
    assert events[0]["to_state"] == "QUEUED"


def test_allowed_transitions_write_one_event_each(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, "job_flow_1")
    job = store.mark_dispatched(db, "job_flow_1", "run_1", now=_NOW)
    assert job.state == JobState.RUNNING
    assert job.current_run_id == "run_1"
    assert job.run_ids == ("run_1",)
    assert job.waiting_reason is None
    events = store.list_events(db, "job_flow_1")
    assert len(events) == 2
    assert events[-1]["from_state"] == "QUEUED"
    assert events[-1]["to_state"] == "RUNNING"


def test_full_allowed_flow(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, "job_flow_2")
    store.mark_dispatched(db, "job_flow_2", "run_1", now=_NOW)
    job = store.requeue(db, "job_flow_2", WaitingReason.PREEMPTED, now=_NOW)
    assert job.state == JobState.QUEUED
    assert job.waiting_reason == WaitingReason.PREEMPTED
    assert job.preemptions == 1
    assert job.current_run_id is None
    assert job.run_ids == ("run_1",)
    job = store.set_waiting(db, "job_flow_2", WaitingReason.NO_CAPACITY, now=_NOW)
    assert job.waiting_reason == WaitingReason.NO_CAPACITY
    store.mark_dispatched(db, "job_flow_2", "run_2", now=_NOW)
    job = store.reconcile_transition(
        db, "job_flow_2", to=JobState.SUCCEEDED, now=_NOW
    )
    assert job.state == JobState.SUCCEEDED
    events = store.list_events(db, "job_flow_2")
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "submitted"
    assert events[1]["from_state"] == "QUEUED" and events[1]["to_state"] == "RUNNING"
    # One event per transition, seq strictly increasing.
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    assert len({e["seq"] for e in events}) == len(events)


def test_cancel_from_queued_and_running(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, "job_cancel_q")
    job = store.cancel_transition(db, "job_cancel_q", now=_NOW)
    assert job.state == JobState.CANCELLED
    _seed(db, "job_cancel_r")
    store.mark_dispatched(db, "job_cancel_r", "run_9", now=_NOW)
    job = store.cancel_transition(db, "job_cancel_r", now=_NOW)
    assert job.state == JobState.CANCELLED


def test_reconcile_to_failed_sets_reason(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, "job_rec_f")
    store.mark_dispatched(db, "job_rec_f", "run_1", now=_NOW)
    job = store.reconcile_transition(
        db, "job_rec_f", to=JobState.FAILED, failure_reason="RUN_FAILED", now=_NOW
    )
    assert job.state == JobState.FAILED
    assert job.failure_reason == "RUN_FAILED"


def test_terminal_states_immutable(tmp_path: Path) -> None:
    db = _db(tmp_path)
    for job_id, terminal in (
        ("job_term_s", JobState.SUCCEEDED),
        ("job_term_f", JobState.FAILED),
        ("job_term_c", JobState.CANCELLED),
    ):
        if terminal == JobState.SUCCEEDED:
            _seed(db, job_id)
            store.mark_dispatched(db, job_id, "run_1", now=_NOW)
            store.reconcile_transition(db, job_id, to=JobState.SUCCEEDED, now=_NOW)
        elif terminal == JobState.FAILED:
            _seed(db, job_id)
            store.mark_dispatched(db, job_id, "run_1", now=_NOW)
            store.reconcile_transition(
                db, job_id, to=JobState.FAILED, failure_reason="RUN_FAILED", now=_NOW
            )
        else:
            _seed(db, job_id)
            store.cancel_transition(db, job_id, now=_NOW)
        before = store.get_job(db, job_id)
        assert before is not None
        n_events = len(store.list_events(db, job_id))
        for op_name in (
            "mark_dispatched",
            "set_waiting",
            "requeue",
            "cancel",
            "reconcile",
        ):
            with pytest.raises(store.JobTransitionError):
                if op_name == "mark_dispatched":
                    store.mark_dispatched(db, job_id, "run_x")
                elif op_name == "set_waiting":
                    store.set_waiting(db, job_id, WaitingReason.NO_CAPACITY)
                elif op_name == "requeue":
                    store.requeue(db, job_id, WaitingReason.PREEMPTED)
                elif op_name == "cancel":
                    store.cancel_transition(db, job_id)
                else:
                    store.reconcile_transition(db, job_id, to=JobState.SUCCEEDED)
        after = store.get_job(db, job_id)
        assert after == before
        assert len(store.list_events(db, job_id)) == n_events


def test_requeue_preempted_keeps_run_ids(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, "job_prem_1")
    store.mark_dispatched(db, "job_prem_1", "run_1", now=_NOW)
    job = store.requeue(db, "job_prem_1", WaitingReason.PREEMPTED, now=_NOW)
    assert job.preemptions == 1
    assert job.run_ids == ("run_1",)
    store.mark_dispatched(db, "job_prem_1", "run_2", now=_NOW)
    job = store.requeue(db, "job_prem_1", WaitingReason.NO_CAPACITY, now=_NOW)
    assert job.preemptions == 1
    assert job.run_ids == ("run_1", "run_2")


# ---------------------------------------------------------------------------
# disallowed pairs: JobTransitionError, DB unchanged
# ---------------------------------------------------------------------------


def _seed_in_state(db: Database, job_id: str, state: JobState) -> None:
    if state == JobState.QUEUED:
        _seed(db, job_id, JobState.QUEUED)
    elif state == JobState.RUNNING:
        _seed(db, job_id)
        store.mark_dispatched(db, job_id, "run_1", now=_NOW)
    elif state == JobState.SUCCEEDED:
        _seed(db, job_id)
        store.mark_dispatched(db, job_id, "run_1", now=_NOW)
        store.reconcile_transition(db, job_id, to=JobState.SUCCEEDED, now=_NOW)
    elif state == JobState.FAILED:
        _seed(db, job_id)
        store.mark_dispatched(db, job_id, "run_1", now=_NOW)
        store.reconcile_transition(
            db, job_id, to=JobState.FAILED, failure_reason="RUN_FAILED", now=_NOW
        )
    else:
        _seed(db, job_id)
        store.cancel_transition(db, job_id, now=_NOW)


_DISALLOWED = [
    ("RUNNING", "mark_dispatched"),
    ("SUCCEEDED", "mark_dispatched"),
    ("FAILED", "mark_dispatched"),
    ("CANCELLED", "mark_dispatched"),
    ("RUNNING", "set_waiting"),
    ("SUCCEEDED", "set_waiting"),
    ("FAILED", "set_waiting"),
    ("CANCELLED", "set_waiting"),
    ("QUEUED", "requeue"),
    ("SUCCEEDED", "requeue"),
    ("FAILED", "requeue"),
    ("CANCELLED", "requeue"),
    ("QUEUED", "reconcile"),
    ("SUCCEEDED", "reconcile"),
    ("FAILED", "reconcile"),
    ("CANCELLED", "reconcile"),
    ("SUCCEEDED", "cancel"),
    ("FAILED", "cancel"),
    ("CANCELLED", "cancel"),
]


@pytest.mark.parametrize("from_state,op", _DISALLOWED)
def test_disallowed_pairs_raise_and_leave_db_unchanged(
    tmp_path: Path, from_state: str, op: str
) -> None:
    db = _db(tmp_path)
    job_id = f"job_neg_{from_state}_{op}"
    _seed_in_state(db, job_id, JobState(from_state))
    before = store.get_job(db, job_id)
    assert before is not None
    before_events = store.list_events(db, job_id)
    with pytest.raises(store.JobTransitionError):
        if op == "mark_dispatched":
            store.mark_dispatched(db, job_id, "run_x", now=_NOW)
        elif op == "set_waiting":
            store.set_waiting(db, job_id, WaitingReason.NO_CAPACITY, now=_NOW)
        elif op == "requeue":
            store.requeue(db, job_id, WaitingReason.PREEMPTED, now=_NOW)
        elif op == "reconcile":
            store.reconcile_transition(db, job_id, to=JobState.SUCCEEDED, now=_NOW)
        elif op == "cancel":
            store.cancel_transition(db, job_id, now=_NOW)
        else:  # pragma: no cover
            raise AssertionError(op)
    assert store.get_job(db, job_id) == before
    assert store.list_events(db, job_id) == before_events


def test_unknown_job_ids(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(store.JobNotFoundError):
        store.mark_dispatched(db, "no-such-job", "run_1")
    with pytest.raises(store.JobNotFoundError):
        store.set_waiting(db, "no-such-job", WaitingReason.NEW)
    with pytest.raises(store.JobNotFoundError):
        store.requeue(db, "no-such-job", WaitingReason.PREEMPTED)
    with pytest.raises(store.JobNotFoundError):
        store.cancel_transition(db, "no-such-job")


# ---------------------------------------------------------------------------
# compare-and-set: single dispatch (ADR section 4.9/4.11)
# ---------------------------------------------------------------------------


def test_concurrent_dispatch_exactly_one_wins(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, "job_race_1")
    outcomes: list[str] = []

    def attempt(run_id: str) -> None:
        try:
            store._cas(
                db,
                "job_race_1",
                expected=JobState.QUEUED,
                updates={
                    "state": JobState.RUNNING.value,
                    "waiting_reason": None,
                    "current_run_id": run_id,
                    "run_ids_json": f'["{run_id}"]',
                },
                kind="dispatched",
                to_state=JobState.RUNNING,
                payload={"run_id": run_id},
                now=_NOW,
            )
            outcomes.append("ok:" + run_id)
        except store.JobConflictError:
            outcomes.append("conflict:" + run_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(attempt, ("run_A", "run_B")))
    assert sorted(o.split(":")[0] for o in outcomes) == ["conflict", "ok"]
    job = store.get_job(db, "job_race_1")
    assert job is not None
    assert job.state == JobState.RUNNING
    assert len(job.run_ids) == 1


def test_mcp_job_owner_is_saved_with_job(tmp_path: Path) -> None:
    db = _db(tmp_path)
    store.insert_job(db, _job("mcp-owned"), mcp_session_id="session-123")
    with db._get_connection() as conn:
        row = conn.execute(
            "SELECT session_id FROM mcp_job_owners WHERE job_id = ?", ("mcp-owned",)
        ).fetchone()
    assert row is not None and row[0] == "session-123"


def test_legacy_jobs_can_be_read_without_mcp_owner_table(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed(db, "legacy-job")
    readonly_db = Database(db.db_path, read_only=True)
    assert store.get_job(readonly_db, "legacy-job") is not None


# ---------------------------------------------------------------------------
# --- folded from tests/test_f2_job_usage.py (F2) ---
# ---------------------------------------------------------------------------

CODEX_MODEL = "gpt-5.6-terra"


OPENCODE_MODEL = "opencode-go/deepseek-v4-flash"


def _server(rig: Any) -> McpServer:
    state = rig.state_home / "saberops"
    context = ServerContext(
        db_path=rig.db().db_path,
        questions_store=state / "questions.json",
        config_ledger_path=state / "config.jsonl",
        evidence=EvidenceRoots(roots=(rig.root / ".orch",)),
        ledger=EventLedger(state / "events.jsonl"),
        lease=OrchestratorLease(state / "lease.json", holder="f2-test", pid=os.getpid()),
    )
    server = McpServer(context)
    server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return server


def _payload(server: McpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None
    result = cast(dict[str, Any], response["result"])
    assert result["isError"] is False, result
    return cast(dict[str, Any], result["structuredContent"])


def _seed_job(db: Database, rig: Any, *, job_id: str, run_id: str) -> None:
    now = current_iso_timestamp()
    db.create_run(
        Run(
            id=run_id,
            task="Two attempts on two providers",
            target_repo=str(rig.repo),
            base_commit=rig.base_sha,
            tier=Tier.T1,
            training_allowed=True,
            gate_command=rig.gate_command,
            status=RunStatus.COMPLETED,
            created_at=now,
            completed_at=now,
        )
    )
    insert_job(
        db,
        Job(
            job_id=job_id,
            idempotency_key=None,
            caller_id="planner",
            repo=str(rig.repo),
            base_ref="HEAD",
            base_sha=rig.base_sha,
            goal="Two attempts on two providers",
            acceptance="usage is visible",
            requirements=JobRequirements(),
            state=JobState.QUEUED,
            waiting_reason=WaitingReason.NEW,
            created_at=now,
            updated_at=now,
            request_digest="f2-digest",
        ),
    )
    mark_dispatched(db, job_id, run_id)
    reconcile_transition(db, job_id, to=JobState.SUCCEEDED)


def _attempt(
    db: Database,
    *,
    run_id: str,
    attempt_id: str,
    attempt_number: int,
    provider: str,
    model: str,
    result: Any,
    rig: Any,
) -> Attempt:
    now = current_iso_timestamp()
    attempt = Attempt(
        id=attempt_id,
        run_id=run_id,
        attempt_number=attempt_number,
        provider=provider,
        model=model,
        worktree_path=str(rig.repo),
        branch_name=f"orch/{run_id}/a{attempt_number}",
        status=result.status,
        worker_stdout=result.stdout,
        worker_stderr=result.stderr,
        worker_error=result.error,
        commit_sha=result.commit_sha,
        created_at=now,
        completed_at=now,
    )
    db.create_attempt(attempt)
    persist_worker_usage(
        db,
        run_id=run_id,
        association_id=attempt_id,
        attempt_id=attempt_id,
        review_id=None,
        stage=DispatchStage.IMPLEMENTATION,
        tier=Tier.T1,
        provider=provider,
        model=model,
        prompt_bytes=result.prompt_bytes or 0,
        transport=result.prompt_transport_used or "stdin",
        result=result,
    )
    return attempt


@pytest.mark.packaged_routing_default
def test_job_with_two_attempts_on_two_providers_shows_both_usages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    job_id = "job-f2-two-attempts"
    run_id = "run-f2-two-attempts"
    _seed_job(db, rig, job_id=job_id, run_id=run_id)

    codex_result = CodexAdapter().run(
        WorkerRequest(
            task="first attempt on the codex subscription",
            worktree_path=rig.repo,
            model=CODEX_MODEL,
            timeout_seconds=30.0,
        )
    )
    assert codex_result.status is AttemptStatus.SUCCESS, codex_result
    assert codex_result.usage, codex_result
    _attempt(
        db,
        run_id=run_id,
        attempt_id=f"{run_id}-a1",
        attempt_number=1,
        provider="codex",
        model=CODEX_MODEL,
        result=codex_result,
        rig=rig,
    )

    opencode_result = OpenCodeAdapter().run(
        WorkerRequest(
            task="second attempt on the opencode subscription",
            worktree_path=rig.repo,
            model=OPENCODE_MODEL,
            timeout_seconds=30.0,
        )
    )
    assert opencode_result.status is AttemptStatus.SUCCESS, opencode_result
    assert opencode_result.usage, opencode_result
    _attempt(
        db,
        run_id=run_id,
        attempt_id=f"{run_id}-a2",
        attempt_number=2,
        provider="opencode",
        model=OPENCODE_MODEL,
        result=opencode_result,
        rig=rig,
    )

    server = _server(rig)
    got = _payload(server, "get_job", {"job_id": job_id})
    caught = _payload(server, "catch_up", {"job_id": job_id})

    attempts = got["usage"]["attempts"]
    assert [entry["attempt_id"] for entry in attempts] == [
        f"{run_id}-a1",
        f"{run_id}-a2",
    ]
    assert [entry["subscription"] for entry in attempts] == ["codex", "opencode"]
    assert [entry["provider"] for entry in attempts] == ["codex", "opencode"]
    assert attempts[0]["usage"]["reported"] is True
    assert attempts[1]["usage"]["reported"] is True
    assert attempts[0]["usage"]["input_tokens"] == 12
    assert attempts[0]["usage"]["output_tokens"] == 8
    assert attempts[1]["usage"]["input_tokens"] == 12
    assert attempts[1]["usage"]["output_tokens"] == 8
    assert attempts[0]["usage"]["usage_sources"] == ["codex_turn_completed_json"]
    assert attempts[1]["usage"]["usage_sources"] == ["opencode_step_finish_json"]
    assert got["usage"]["coverage_complete"] is True
    assert [
        entry["subscription"] for entry in got["usage"]["subscriptions"]
    ] == ["codex", "opencode"]

    # catch_up carries the same projection at its top level and in the
    # shared return summary; get_job's result usage is the same object.
    assert caught["usage"] == got["usage"]
    assert caught["result"]["usage"] == got["usage"]
    assert got["result"]["usage"] == got["usage"]


@pytest.mark.packaged_routing_default
def test_attempt_without_provider_counters_reports_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    job_id = "job-f2-unknown-usage"
    run_id = "run-f2-unknown-usage"
    _seed_job(db, rig, job_id=job_id, run_id=run_id)
    now = current_iso_timestamp()
    db.create_attempt(
        Attempt(
            id=f"{run_id}-a1",
            run_id=run_id,
            attempt_number=1,
            provider="codex",
            model=CODEX_MODEL,
            worktree_path=str(rig.repo),
            branch_name=f"orch/{run_id}/a1",
            status=AttemptStatus.SUCCESS,
            created_at=now,
            completed_at=now,
        )
    )

    server = _server(rig)
    got = _payload(server, "get_job", {"job_id": job_id})
    usage = got["usage"]
    entry = usage["attempts"][0]
    assert entry["subscription"] == "codex"
    assert entry["usage"]["reported"] is False
    assert entry["usage"]["input_tokens"] == "unknown"
    assert entry["usage"]["output_tokens"] == "unknown"
    assert entry["usage"]["total_tokens"] == "unknown"
    assert entry["usage"]["provider_usage_event_count"] == 0
    assert usage["subscriptions"][0]["usage"]["input_tokens"] == "unknown"
    assert usage["total"]["input_tokens"] == "unknown"
    assert usage["coverage_complete"] is False


@pytest.mark.packaged_routing_default
def test_review_usage_belongs_to_the_reviewer_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B3 D8: a review dispatch's tokens are not dropped from the job view.

    The Codex batch showed only codex calls because ``job_usage_view`` walked
    attempts only; review usage rows are a separate dispatch (no attempt id).
    """
    from saberops.jobs.service import get_job, job_usage_view
    from saberops.models import ProviderUsage, WorkerResult

    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    job_id = "job-f2-review-usage"
    run_id = "run-f2-review-usage"
    _seed_job(db, rig, job_id=job_id, run_id=run_id)
    now = current_iso_timestamp()
    attempt_id = f"{run_id}-a1"
    db.create_attempt(
        Attempt(
            id=attempt_id,
            run_id=run_id,
            attempt_number=1,
            provider="codex",
            model=CODEX_MODEL,
            worktree_path=str(rig.repo),
            branch_name=f"orch/{run_id}/a1",
            status=AttemptStatus.SUCCESS,
            created_at=now,
            completed_at=now,
        )
    )
    persist_worker_usage(
        db,
        run_id=run_id,
        association_id=attempt_id,
        attempt_id=attempt_id,
        review_id=None,
        stage=DispatchStage.IMPLEMENTATION,
        tier=Tier.T1,
        provider="codex",
        model=CODEX_MODEL,
        prompt_bytes=10,
        transport="stdin",
        result=WorkerResult(
            provider="codex",
            model=CODEX_MODEL,
            status=AttemptStatus.SUCCESS,
            summary="done",
            stdout="",
            stderr="",
            usage=[
                ProviderUsage(
                    input_tokens=12,
                    output_tokens=8,
                    total_tokens=20,
                    usage_source="codex_turn_completed_json",
                )
            ],
        ),
    )
    persist_worker_usage(
        db,
        run_id=run_id,
        association_id="rev-review-1",
        attempt_id=None,
        review_id="rev-review-1",
        stage=DispatchStage.REVIEW,
        tier=Tier.T1,
        provider="anthropic",
        model="claude-haiku-4-5-20251001",
        prompt_bytes=10,
        transport="stdin",
        result=WorkerResult(
            provider="anthropic",
            model="claude-haiku-4-5-20251001",
            status=AttemptStatus.SUCCESS,
            summary="VERDICT: PASS",
            stdout="VERDICT: PASS",
            stderr="",
            usage=[
                ProviderUsage(
                    input_tokens=100,
                    output_tokens=20,
                    total_tokens=120,
                    cache_read_tokens=5,
                    cache_write_tokens=7,
                    usage_source="claude_result_json",
                )
            ],
        ),
    )

    job = get_job(db, job_id)
    assert job is not None
    usage = job_usage_view(db, job)
    assert [entry["subscription"] for entry in usage["subscriptions"]] == [
        "claude",
        "codex",
    ]
    reviewer = usage["subscriptions"][0]
    assert reviewer["attempt_ids"] == []
    assert reviewer["review_ids"] == ["rev-review-1"]
    assert reviewer["usage"]["input_tokens"] == 100
    assert reviewer["usage"]["output_tokens"] == 20
    assert reviewer["usage"]["cache_read_tokens"] == 5
    assert reviewer["usage"]["cache_write_tokens"] == 7
    assert usage["reviews"][0]["review_id"] == "rev-review-1"
    assert usage["coverage_complete"] is True

    from benchmark_core import aggregate_subscription_usage

    rows = aggregate_subscription_usage(db, [job_id])
    by_subscription = {row.subscription: row for row in rows}
    assert set(by_subscription) == {"claude", "codex"}
    assert by_subscription["claude"].input_tokens == 100
    assert by_subscription["claude"].output_tokens == 20
    assert by_subscription["claude"].reported is True
