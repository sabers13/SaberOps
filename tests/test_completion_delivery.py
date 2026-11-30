from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig, create_toy_repo

import saberops.refresh as refresh_module
from saberops.accept import AcceptEngine
from saberops.candidate_lifecycle import project_candidate_state
from saberops.cli import build_parser
from saberops.cli import main as cli_main
from saberops.config import RunConfig
from saberops.gate_receipt import find_valid_receipt
from saberops.git import GitManager
from saberops.jobs.service import submit_job
from saberops.mcp.errors import ToolError
from saberops.mcp.guide import GUIDE
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.tools import (
    MUTATING_TOOLS,
    READ_TOOLS,
    TOOL_NAMES,
    ServerContext,
    build_default_registry,
)
from saberops.models import (
    Attempt,
    AttemptStatus,
    DispatchEvidence,
    DispatchReason,
    DispatchRole,
    DispatchStage,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
    Tier,
)
from saberops.observability.run_report import build_run_report
from saberops.review_binding import bound_review, candidate_review_binding
from saberops.review_carry import candidate_patch_id, carried_review_for
from saberops.run_creation import RunRequest, resolve_effective_run_config
from saberops.service import RunOperationError
from saberops.supervisor import RunSupervisor

pytestmark = pytest.mark.packaged_routing_default


def test_wait_timeout_on_queued_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    job = submit_job(rig.db(), repo=rig.repo, goal="wait test").job
    registry = build_default_registry(
        ServerContext(db_path=rig.db().db_path, questions_store=tmp_path / "questions.json")
    )
    result = registry.call("wait_job", {"job_id": job.job_id, "timeout_seconds": 0})
    assert result["timed_out"] is True
    assert result["job"]["state"] == "QUEUED"


def test_notices_are_deduplicated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from saberops.notifications import notify_once

    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")
    log = tmp_path / "notices"
    command = tmp_path / "notify-send"
    command.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$NOTICE_LOG"\n', encoding="utf-8")
    command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("NOTICE_LOG", str(log))
    db = tmp_path / "notices.db"
    notify_once(db, "job:1:failed", "Failed", "job 1")
    notify_once(db, "job:1:failed", "Failed", "job 1")
    notify_once(db, "question:1", "Question", "question 1")
    assert log.read_text().splitlines() == ["Failed job 1", "Question question 1"]


@pytest.mark.parametrize("state", ["SUCCEEDED", "FAILED"])
def test_wait_returns_terminal_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    import threading
    import time

    from saberops.jobs import store
    from saberops.jobs.models import RUN_FAILED, JobState

    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    job = submit_job(db, repo=rig.repo, goal="terminal test").job
    store.mark_dispatched(db, job.job_id, "run-test")

    def finish() -> None:
        time.sleep(0.2)
        store.reconcile_transition(
            db,
            job.job_id,
            to=JobState(state),
            failure_reason=RUN_FAILED if state == "FAILED" else None,
        )

    thread = threading.Thread(target=finish)
    thread.start()
    registry = build_default_registry(
        ServerContext(db_path=db.db_path, questions_store=tmp_path / "questions.json")
    )
    result = registry.call("wait_job", {"job_id": job.job_id, "timeout_seconds": 3})
    thread.join()
    assert result["timed_out"] is False
    assert result["job"]["state"] == state


def test_question_wakes_wait_and_delivery_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from saberops.notifications import deliver_pending
    from saberops.questions import (
        AskRole,
        DecisionClass,
        Escalation,
        OwnerQuestionQueue,
        QuestionRequest,
    )

    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    job = submit_job(db, repo=rig.repo, goal="question test").job
    queue = OwnerQuestionQueue()
    queue.ask(
        QuestionRequest(
            key="test-question",
            subject="Choose a direction",
            kind="decision",
            decision_class=DecisionClass.OTHER,
            raised_by_role=AskRole.BUILD,
            raised_by="worker",
            escalation=Escalation(
                requirement="r",
                proposed_expansion="p",
                smallest_compliant="s",
                consequences="c",
                recommendation="r",
            ),
            blocks=(job.job_id,),
        )
    )
    registry = build_default_registry(ServerContext(db_path=db.db_path, questions_store=queue.path))
    result = registry.call("wait_job", {"job_id": job.job_id, "timeout_seconds": 0})
    assert result["outcome"] == "needs_attention"
    log = tmp_path / "notice-log"
    stub = tmp_path / "notify-send"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$NOTICE_LOG"\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("NOTICE_LOG", str(log))
    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")
    deliver_pending(db)
    deliver_pending(rig.db())
    assert len(log.read_text().splitlines()) == 2


def test_disabled_notifications_never_invoke_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from saberops.notifications import notify_once

    command = tmp_path / "notify-send"
    log = tmp_path / "log"
    command.write_text('#!/bin/sh\ntouch "$NOTICE_LOG"\n', encoding="utf-8")
    command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("NOTICE_LOG", str(log))
    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "0")
    notify_once(tmp_path / "ledger", "event", "title", "body")
    assert not log.exists()


@pytest.mark.parametrize(("mode", "expected"), [("commit", "SUCCEEDED"), ("crash", "FAILED")])
def test_wait_real_scheduler_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, expected: str
) -> None:
    import threading
    from typing import Literal, cast

    from saberops.capacity.loop import run_scheduler_loop
    from saberops.jobs.service import get_job
    from saberops.model_access.readiness_service import ReadinessService
    from saberops.paths import owner_state_dir

    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    rig.set_worker_mode(cast(Literal["commit", "crash"], mode))
    log = tmp_path / "notices"
    stub = tmp_path / "notify-send"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$NOTICE_LOG"\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv("NOTICE_LOG", str(log))
    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")
    db = rig.db()
    job = submit_job(db, repo=rig.repo, goal="real wait lifecycle").job
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    first = run_scheduler_loop(db, once=True, readiness_service=readiness)
    assert first and first.dispatched == 1
    running = get_job(db, job.job_id)
    assert running and running.current_run_id
    registry = build_default_registry(ServerContext(db_path=db.db_path))
    result: dict[str, object] = {}

    def wait() -> None:
        result.update(registry.call("wait_job", {"job_id": job.job_id, "timeout_seconds": 60}))

    thread = threading.Thread(target=wait)
    thread.start()
    try:
        rig.wait_for_run(running.current_run_id, timeout=50)
        for _ in range(2):
            tick = run_scheduler_loop(db, once=True, readiness_service=readiness)
            assert tick and tick.ran
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert result["timed_out"] is False
        assert isinstance(result["job"], dict) and result["job"]["state"] == expected
        assert len(log.read_text().splitlines()) == 1
        assert ("finished" if expected == "SUCCEEDED" else "failed") in log.read_text()
        if expected == "SUCCEEDED":
            assert isinstance(result["result"], dict)
            assert result["result"]["candidate_sha"]
            assert result["result"]["owner_action"]
    finally:
        thread.join(timeout=60)


def test_ordinary_lifecycle_delivery_is_disabled_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from saberops.jobs import store
    from saberops.jobs.models import JobState
    from saberops.notifications import deliver_pending

    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    log = tmp_path / "notice-log"
    stub = tmp_path / "notify-send"
    stub.write_text('#!/bin/sh\ntouch "$NOTICE_LOG"\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("NOTICE_LOG", str(log))
    db = rig.db()
    job = submit_job(db, repo=rig.repo, goal="ordinary lifecycle").job
    store.mark_dispatched(db, job.job_id, "run-test")
    store.reconcile_transition(db, job.job_id, to=JobState.SUCCEEDED)
    deliver_pending(db)
    assert not log.exists()


def test_persistent_notifications_setting_and_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from saberops.cli import main
    from saberops.notifications import notify_once

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("SABEROPS_DESKTOP_NOTIFICATIONS", raising=False)
    log = tmp_path / "log"
    stub = tmp_path / "notify-send"
    stub.write_text('#!/bin/sh\ntouch "$NOTICE_LOG"\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("NOTICE_LOG", str(log))
    assert main(["notifications", "set", "off"]) == 0
    assert main(["notifications", "show", "--json"]) == 0
    assert '"enabled": false' in capsys.readouterr().out
    notify_once(tmp_path / "ledger", "a", "title", "body")
    assert not log.exists()
    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")
    notify_once(tmp_path / "ledger", "a", "title", "body")
    assert log.exists()
    log.unlink()
    assert main(["notifications", "set", "on"]) == 0
    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "0")
    notify_once(tmp_path / "ledger", "b", "title", "body")
    assert not log.exists()


def _install_corrupt_running_row(db: object, repo: Path, created_at: str) -> None:
    """Write a RUNNING job row with a NULL run id the ``Job`` model rejects."""
    from saberops.capacity.store import owner_connection

    with owner_connection(db) as conn:  # type: ignore[arg-type]
        conn.execute(
            "INSERT INTO jobs (job_id, caller_id, repo, base_ref, base_sha,"
            " goal, requirements_json, priority, state, current_run_id,"
            " created_at, updated_at, request_digest, run_ids_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy_null_run",
                "test",
                str(repo),
                "main",
                "abc1234",
                "legacy row without a run id",
                "{}",
                "NORMAL",
                "RUNNING",
                None,
                created_at,
                created_at,
                "dg_legacy_null_run",
                "[]",
            ),
        )
        conn.commit()


def _failed_job(db: object, repo: Path) -> str:
    from saberops.jobs import store
    from saberops.jobs.models import RUN_FAILED, JobState

    job = submit_job(db, repo=repo, goal="failed job needing a notice").job
    store.mark_dispatched(db, job.job_id, "run-notice")
    store.reconcile_transition(db, job.job_id, to=JobState.FAILED, failure_reason=RUN_FAILED)
    return job.job_id


def _notice_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log = tmp_path / "notice-log"
    stub = tmp_path / "notify-send"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$NOTICE_LOG"\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("NOTICE_LOG", str(log))
    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")
    return log


def test_delivery_scan_is_read_only_for_corrupt_running_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3 delivery runs before C1's fail-closed guards, so its job scan must not
    quarantine the legacy RUNNING row those guards report to the owner.
    """
    from saberops.capacity.store import owner_connection
    from saberops.notifications import deliver_pending

    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    log = _notice_stub(tmp_path, monkeypatch)
    db = rig.db()
    job_id = _failed_job(db, rig.repo)
    _install_corrupt_running_row(db, rig.repo, "2026-11-19T12:00:00+00:00")

    deliver_pending(db)

    # The terminal job still produces exactly one notice.
    lines = log.read_text().splitlines()
    assert len(lines) == 1
    assert "failed" in lines[0] and job_id in lines[0]
    # The corrupt row is left exactly as found: no quarantine, no FAILED rewrite.
    with owner_connection(db) as conn:
        row = conn.execute(
            "SELECT state, current_run_id, failure_reason FROM jobs WHERE job_id = ?",
            ("legacy_null_run",),
        ).fetchone()
        tables = {
            str(r["name"])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        quarantined = (
            conn.execute(
                "SELECT COUNT(*) AS n FROM jobs_quarantine WHERE job_id = ?",
                ("legacy_null_run",),
            ).fetchone()["n"]
            if "jobs_quarantine" in tables
            else 0
        )
    assert row is not None
    assert row["state"] == "RUNNING"
    assert row["current_run_id"] is None
    assert row["failure_reason"] is None
    assert quarantined == 0


def test_tick_delivers_notice_while_fail_closed_guard_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delivery at the top of the tick still runs when the legacy-RUNNING guard
    parks the tick, and it must not erase the row the guard names.
    """
    from datetime import UTC, datetime

    from saberops.capacity.loop import acquire_lease, scheduler_tick

    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    log = _notice_stub(tmp_path, monkeypatch)
    t0 = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    db = rig.db()
    _failed_job(db, rig.repo)
    _install_corrupt_running_row(db, rig.repo, t0.isoformat())
    lease = acquire_lease(db, "c3c_delivery", ttl_seconds=300.0, now=t0)
    assert lease is not None

    result = scheduler_tick(db, lease, now=t0, probes={}, clock_fn=lambda: t0)

    assert result.ran is False
    assert result.reason == "legacy_running_without_reservation"
    assert result.legacy_running_jobs == ("legacy_null_run",)
    lines = log.read_text().splitlines()
    assert len(lines) == 1 and "failed" in lines[0]


# ---------------------------------------------------------------------------
# B3 D10: notice accounting must not require a working desktop bus
# ---------------------------------------------------------------------------


def test_missing_notify_send_records_a_durable_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A headless host records the attempt instead of leaving the key absent."""
    from benchmark_core import _notice_delivered

    from saberops.notifications import notice_attempted, notify_once

    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")
    empty = tmp_path / "bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    ledger = tmp_path / "owner.db.notifications.sqlite3"

    assert notify_once(ledger, "job:job-1:SUCCEEDED", "Done", "job-1") == "unavailable"
    assert notice_attempted(ledger, "job:job-1:SUCCEEDED") is True

    class _Db:
        db_path = tmp_path / "owner.db"

    assert _notice_delivered(_Db(), "job-1", "SUCCEEDED") is True


def _counting_notifier(tmp_path: Path, body: str) -> Path:
    """A ``notify-send`` stub that counts launches and then runs *body*."""
    counter = tmp_path / "launcher-count"
    command = tmp_path / "notify-send"
    command.write_text(
        '#!/bin/sh\nprintf "x" >> "' + str(counter) + '"\n' + body + "\n",
        encoding="utf-8",
    )
    command.chmod(0o755)
    return counter


def test_failed_notice_backs_off_instead_of_retrying_every_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Report §12.6: a headless host must not launch a doomed notifier per tick.

    The durable attempt (D10) keeps its exact status and time; only the retry
    cadence changes.  After the backoff window the same key is attempted again.
    """
    import sqlite3
    from datetime import UTC, datetime, timedelta

    from saberops.notifications import notify_once

    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")
    counter = _counting_notifier(tmp_path, "exit 3")
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    ledger = tmp_path / "owner.db.notifications.sqlite3"
    key = "job:job-backoff:FAILED"

    assert notify_once(ledger, key, "Failed", "job") == "failed"
    assert notify_once(ledger, key, "Failed", "job") == "failed"
    assert counter.read_text() == "x", "the retry window must suppress a relaunch"

    with sqlite3.connect(ledger) as conn:
        conn.execute(
            "UPDATE delivery SET attempted_at = ? WHERE event_key = ?",
            ((datetime.now(UTC) - timedelta(seconds=301)).isoformat(), key),
        )
        conn.commit()
    assert notify_once(ledger, key, "Failed", "job") == "failed"
    assert counter.read_text() == "xx"


def test_no_session_bus_is_unavailable_and_not_retried_every_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing desktop transport is recorded as unavailable, not as a flake."""
    import sqlite3

    from saberops.notifications import notice_attempted, notify_once

    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")
    counter = _counting_notifier(
        tmp_path,
        'echo "Cannot autolaunch D-Bus without X11 $DISPLAY" >&2\nexit 1',
    )
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    ledger = tmp_path / "owner.db.notifications.sqlite3"
    key = "job:job-headless:SUCCEEDED"

    assert notify_once(ledger, key, "Done", "job") == "unavailable"
    assert notify_once(ledger, key, "Done", "job") == "unavailable"
    assert counter.read_text() == "x"
    assert notice_attempted(ledger, key) is True
    with sqlite3.connect(ledger) as conn:
        status = conn.execute(
            "SELECT status FROM delivery WHERE event_key = ?", (key,)
        ).fetchone()
    assert status is not None and status[0] == "unavailable"


def test_failed_notify_send_still_counts_as_an_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchmark_core import _notice_delivered

    from saberops.notifications import notice_attempted, notify_once

    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")
    command = tmp_path / "notify-send"
    command.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    ledger = tmp_path / "owner.db.notifications.sqlite3"

    assert notify_once(ledger, "job:job-2:FAILED", "Failed", "job-2") == "failed"
    assert notice_attempted(ledger, "job:job-2:FAILED") is True

    class _Db:
        db_path = tmp_path / "owner.db"

    assert _notice_delivered(_Db(), "job-2", "FAILED") is True


def test_direct_run_terminal_notice_is_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N16: a job-less ``orch run`` gets the same once-per-key notice path."""
    from saberops.db import Database
    from saberops.notifications import (
        notice_attempted,
        notify_run_terminal,
        run_notification_ledger,
    )

    db = Database(tmp_path / "owner.db")
    log = _notice_stub(tmp_path, monkeypatch)

    outcome = notify_run_terminal(
        db,
        run_id="run_direct_n16",
        status="FAILED",
        summary="All 2 attempt(s) failed to pass gate 'make gate'.",
    )
    assert outcome == "delivered"
    text = log.read_text()
    assert "SaberOps run failed" in text
    assert "run_direct_n16" in text
    assert "failed to pass gate" in text
    assert notice_attempted(
        run_notification_ledger(db), "run:run_direct_n16:FAILED"
    )

    # A repeated terminal read never duplicates the notice.
    assert (
        notify_run_terminal(
            db, run_id="run_direct_n16", status="FAILED", summary=None
        )
        == "duplicate"
    )
    assert log.read_text() == text


def test_direct_orch_run_adoption_writes_the_terminal_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N16: a job-less direct run's terminal state is delivered durably."""
    from types import SimpleNamespace

    from saberops.cli import main
    from saberops.db import Database
    from saberops.models import Run, RunResult, RunStatus, Tier

    db_path = tmp_path / "project.db"
    db = Database(db_path)
    run_id = "run_direct_cli_n16"
    db.create_run(
        Run(
            id=run_id,
            task="direct run",
            target_repo=str(tmp_path),
            base_commit="0" * 40,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.PENDING,
            created_at="2026-11-22T00:00:00+00:00",
            config_json="{}",
        )
    )
    config = SimpleNamespace(
        target_repo=str(tmp_path),
        task="direct run",
        gate_command="true",
        routing_mode="auto",
        initial_tier=Tier.T1,
        gate_scratch_mode=SimpleNamespace(value="AUTO"),
        accept_target_branch="main",
        publish_candidate=False,
        provider_override=None,
        model_override=None,
    )
    monkeypatch.setattr(
        "saberops.cli.reconstruct_run_config", lambda _data: config
    )

    def fake_run_sync(self: Any, **kwargs: Any) -> RunResult:
        return RunResult(
            run_id=run_id,
            passed=False,
            status=RunStatus.FAILED,
            summary="All 1 attempt(s) failed to pass gate 'true'.",
            target_repo=str(tmp_path),
            base_commit="0" * 40,
        )

    monkeypatch.setattr(
        "saberops.service.OrchestratorService.run_sync", fake_run_sync
    )
    log = _notice_stub(tmp_path, monkeypatch)

    code = main(["run", "--db", str(db_path), "--run-id", run_id])

    assert code == 1
    text = log.read_text()
    assert "SaberOps run failed" in text
    assert run_id in text
    assert "failed to pass gate" in text


# ---------------------------------------------------------------------------
# --- folded from tests/test_e6_refresh.py (E6) ---
# ---------------------------------------------------------------------------

def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant],
            capture_output=True,
        ).returncode
        == 0
    )


def _run_job(
    rig: RigEnvironment,
    *,
    task: str,
    target_file: str,
    content: str,
    review_enabled: bool = True,
    review_disabled: bool = False,
) -> Run:
    rig.set_worker_mode("commit", target_file=target_file, content=content)
    config: RunConfig = resolve_effective_run_config(
        RunRequest(
            task=task,
            repo_path=rig.repo,
            provider_override="codex",
            model_override="gpt-5.6-terra",
            max_attempts=1,
            # No test-only phase deadlines (H60, ADR-0117): the product's own
            # bounds apply and ``wait_for_run`` fails only on a stall.
            review_enabled=review_enabled,
            review_disabled=review_disabled,
        )
    )
    started = RunSupervisor(db=rig.db()).start_supervised_run(config)
    run = rig.wait_for_run(started.run_id)
    assert run.status == RunStatus.COMPLETED, run.result_summary
    return run


def _run_ids(rig: RigEnvironment) -> set[str]:
    return {run.id for run in rig.db().list_runs(limit=100)}


def _new_run_after(rig: RigEnvironment, before: set[str]) -> Run:
    added = [run for run in rig.db().list_runs(limit=100) if run.id not in before]
    assert len(added) == 1, added
    return added[0]


def _move_target(repo: Path, name: str = "owner.txt") -> str:
    (repo / name).write_text("owner moved the target\n", encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-m", "owner moves target during acceptance")
    return git(repo, "rev-parse", "HEAD")


def test_refresh_sibling_and_accept_separately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    first = _run_job(rig, task="Create first", target_file="first.txt", content="first\n")
    second = _run_job(rig, task="Create second", target_file="second.txt", content="second\n")

    old_attempt = db.get_attempts_for_run(second.id)[-1]
    old_reviews = db.get_reviews_for_run(second.id)
    old_check_ids = {check.id for check in db.get_checks_for_run(second.id)}
    old_worktree = Path(old_attempt.worktree_path)
    assert old_attempt.commit_sha is not None
    assert old_worktree.is_dir()
    assert GitManager.get_ref_commit(rig.repo, old_attempt.branch_name) == old_attempt.commit_sha

    AcceptEngine(db).accept_run(first.id)
    base = git(rig.repo, "rev-parse", "HEAD")
    before = _run_ids(rig)
    assert len(before) == 2

    # Refresh starts only on explicit request; nothing has run automatically.
    code = cli_main(
        ["refresh", second.id, "--db", str(db.db_path), "--json"]
    )
    output = capsys.readouterr().out
    payload = json.loads(output[output.index("{") :])
    assert code == 0

    refreshed = db.get_run(payload["run_id"])
    assert refreshed is not None and refreshed.status == RunStatus.COMPLETED
    assert refreshed.id != second.id
    assert second.project_id
    assert refreshed.id.startswith(f"run_{second.project_id}_")
    assert refreshed.base_commit == base
    assert _new_run_after(rig, before).id == refreshed.id

    # Refresh never touches the target branch.
    assert git(rig.repo, "rev-parse", "HEAD") == base
    assert git(rig.repo, "status", "--porcelain") == ""

    # The old candidate commit, worktree and evidence survive unchanged.
    old_run = db.get_run(second.id)
    assert old_run is not None and old_run.status == RunStatus.COMPLETED
    assert db.get_attempts_for_run(second.id)[-1].commit_sha == old_attempt.commit_sha
    assert {check.id for check in db.get_checks_for_run(second.id)} == old_check_ids
    assert [review.id for review in db.get_reviews_for_run(second.id)] == [
        review.id for review in old_reviews
    ]
    assert old_worktree.is_dir()
    assert GitManager.get_ref_commit(rig.repo, old_attempt.branch_name) == old_attempt.commit_sha

    new_attempt = db.get_attempts_for_run(refreshed.id)[-1]
    assert new_attempt.commit_sha is not None
    assert new_attempt.commit_sha != old_attempt.commit_sha
    assert _is_ancestor(rig.repo, base, new_attempt.commit_sha)
    new_checks = db.get_checks_for_run(refreshed.id)
    assert new_checks and all(check.passed for check in new_checks)

    # ADR-0116: the refreshed change is identical to the reviewed one, so the
    # source review is carried instead of dispatching a duplicate review.
    assert payload["review_carried"] is True
    new_reviews = db.get_reviews_for_run(refreshed.id)
    assert new_reviews == []
    assert not any(
        dispatch.stage == DispatchStage.REVIEW
        and dispatch.candidate_sha == new_attempt.commit_sha
        for dispatch in db.get_dispatch_evidence_for_run(refreshed.id)
    )
    carried = carried_review_for(db, refreshed.id, new_attempt.commit_sha)
    assert carried is not None
    assert carried.source_review_id == old_reviews[-1].id
    assert carried.source_candidate_sha == old_attempt.commit_sha
    assert carried.source_base_sha == second.base_commit
    assert carried.base_sha == base
    assert carried.candidate_sha == new_attempt.commit_sha
    assert carried.review.verdict == old_reviews[-1].verdict
    assert carried.patch_id == candidate_patch_id(
        rig.repo, second.base_commit, old_attempt.commit_sha
    ) == candidate_patch_id(rig.repo, base, new_attempt.commit_sha)
    carried_event = db.get_events_by_type(refreshed.id, "review_carried")[-1]
    carried_payload = carried_event.payload
    assert carried_payload is not None
    assert carried_payload["source_review_id"] == old_reviews[-1].id
    assert carried_payload["source_candidate_sha"] == old_attempt.commit_sha
    assert carried_payload["source_base_sha"] == second.base_commit
    assert carried_payload["candidate_sha"] == new_attempt.commit_sha
    assert carried_payload["base_sha"] == base
    assert carried_payload["patch_id"] == carried.patch_id
    bound, historical = AcceptEngine(db).candidate_review_evidence(
        refreshed.id, new_attempt.commit_sha
    )
    assert bound is not None and bound.id == carried.review.id
    assert historical is None
    # The one review-binding seam reports the carried provenance and names the
    # source review and run that justify it.
    binding = bound_review(db, refreshed.id, new_attempt.commit_sha)
    assert binding is not None
    assert binding.review.id == carried.review.id
    assert binding.provenance == "carried"
    assert binding.source_ids == (old_reviews[-1].id, second.id)
    assert candidate_review_binding(db, refreshed.id, new_attempt.commit_sha).bound_reviews == (
        binding,
    )
    # The refreshed gate still ran and its own receipt is what acceptance uses.
    assert payload["review_id"] == carried.review.id
    assert find_valid_receipt(
        db, refreshed, candidate_sha=new_attempt.commit_sha
    ) is not None
    assert AcceptEngine(db).check_accept_eligibility(refreshed.id).eligible is True

    # The planner sees the carried review through the run report and catch_up.
    report = build_run_report(db, refreshed.id)
    carried_round = report["review"]["round_detail"][-1]
    assert carried_round["carried"] is True
    assert carried_round["carried_from_review_id"] == old_reviews[-1].id
    assert carried_round["assessed_commit"] == new_attempt.commit_sha
    projection = project_candidate_state(db, refreshed.id)
    assert f"carried-from:{old_reviews[-1].id}" in projection.evidence

    registry = build_default_registry(ServerContext(db_path=db.db_path))
    spec = registry.get("refresh_candidate")
    assert spec is not None and spec.mutating is True
    assert spec.input_schema["required"] == ["run_id"]

    accepted = AcceptEngine(db).accept_run(refreshed.id)
    assert accepted.accepted is True
    assert accepted.final_sha == new_attempt.commit_sha
    assert git(rig.repo, "rev-parse", "HEAD") == new_attempt.commit_sha
    assert (rig.repo / "first.txt").exists() and (rig.repo / "second.txt").exists()


def test_refresh_with_a_different_change_gets_a_fresh_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0116: only an identical change keeps its review.

    A commit hook changes the refreshed candidate while it is committed, so
    its diff against the new base no longer matches the source patch id.
    """
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    first = _run_job(rig, task="Create first", target_file="first.txt", content="first\n")
    second = _run_job(rig, task="Create second", target_file="second.txt", content="second\n")
    old_attempt = db.get_attempts_for_run(second.id)[-1]
    assert old_attempt.commit_sha is not None
    AcceptEngine(db).accept_run(first.id)
    base = git(rig.repo, "rev-parse", "HEAD")

    # Installed only now: the source candidate was committed before the hook.
    hook = rig.repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\nprintf 'changed by hook\\n' >> hook-change.txt\ngit add hook-change.txt\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)

    result = rig.service().refresh_run(second.id)
    refreshed = db.get_run(result["run_id"])
    assert refreshed is not None and refreshed.status == RunStatus.COMPLETED
    assert result["review_carried"] is False
    new_attempt = db.get_attempts_for_run(refreshed.id)[-1]
    assert new_attempt.commit_sha is not None
    source_patch = candidate_patch_id(rig.repo, second.base_commit, old_attempt.commit_sha)
    new_patch = candidate_patch_id(rig.repo, base, new_attempt.commit_sha)
    assert source_patch is not None and new_patch is not None
    assert source_patch != new_patch

    # A fresh candidate-linked review was dispatched as today.
    assert carried_review_for(db, refreshed.id, new_attempt.commit_sha) is None
    assert db.get_events_by_type(refreshed.id, "review_carried") == []
    new_reviews = db.get_reviews_for_run(refreshed.id)
    assert new_reviews
    assert any(
        dispatch.stage == DispatchStage.REVIEW
        and dispatch.candidate_sha == new_attempt.commit_sha
        for dispatch in db.get_dispatch_evidence_for_run(refreshed.id)
    )
    assert AcceptEngine(db).check_accept_eligibility(refreshed.id).eligible is True


def test_refresh_without_a_source_review_gets_a_fresh_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0116: a missing source review (owner-disabled here) never carries."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    first = _run_job(rig, task="Create first", target_file="first.txt", content="first\n")
    second = _run_job(
        rig,
        task="Create second",
        target_file="second.txt",
        content="second\n",
        review_disabled=True,
    )
    assert db.get_reviews_for_run(second.id) == []
    AcceptEngine(db).accept_run(first.id)

    result = rig.service().refresh_run(second.id)
    refreshed = db.get_run(result["run_id"])
    assert refreshed is not None and refreshed.status == RunStatus.COMPLETED
    assert result["review_carried"] is False
    assert db.get_events_by_type(refreshed.id, "review_carried") == []
    assert db.get_reviews_for_run(refreshed.id)
    new_attempt = db.get_attempts_for_run(refreshed.id)[-1]
    assert new_attempt.commit_sha is not None
    assert any(
        dispatch.stage == DispatchStage.REVIEW
        and dispatch.candidate_sha == new_attempt.commit_sha
        for dispatch in db.get_dispatch_evidence_for_run(refreshed.id)
    )
    assert AcceptEngine(db).check_accept_eligibility(refreshed.id).eligible is True


def test_patch_id_fails_closed_without_a_repository() -> None:
    """An unreadable diff never authorizes a carry."""
    assert candidate_patch_id(Path("/nonexistent"), "a" * 40, "b" * 40) is None


def test_refresh_conflict_preserves_original_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    first = _run_job(
        rig, task="Create shared first", target_file="shared.txt", content="first\n"
    )
    second = _run_job(
        rig, task="Create shared second", target_file="shared.txt", content="second\n"
    )

    old_attempt = db.get_attempts_for_run(second.id)[-1]
    old_worktree = Path(old_attempt.worktree_path)
    old_check_ids = {check.id for check in db.get_checks_for_run(second.id)}
    old_review_ids = {review.id for review in db.get_reviews_for_run(second.id)}
    AcceptEngine(db).accept_run(first.id)
    base = git(rig.repo, "rev-parse", "HEAD")
    before = _run_ids(rig)

    with pytest.raises(RunOperationError, match="conflict"):
        rig.service().refresh_run(second.id)

    # The target branch is untouched and still carries only the first sibling.
    assert git(rig.repo, "rev-parse", "HEAD") == base
    assert git(rig.repo, "status", "--porcelain") == ""
    assert (rig.repo / "shared.txt").read_text(encoding="utf-8") == "first\n"

    # The original work, candidate commit and evidence remain for repair.
    old_run = db.get_run(second.id)
    assert old_run is not None and old_run.status == RunStatus.COMPLETED
    assert db.get_attempts_for_run(second.id)[-1].commit_sha == old_attempt.commit_sha
    assert old_worktree.is_dir()
    assert (old_worktree / "shared.txt").read_text(encoding="utf-8") == "second\n"
    assert {check.id for check in db.get_checks_for_run(second.id)} == old_check_ids
    assert {review.id for review in db.get_reviews_for_run(second.id)} == old_review_ids

    failed = _new_run_after(rig, before)
    assert failed.status == RunStatus.FAILED
    assert failed.result_summary and "conflict" in failed.result_summary.lower()


def test_refresh_refuses_dirty_source_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    first = _run_job(rig, task="Create first", target_file="first.txt", content="first\n")
    second = _run_job(rig, task="Create second", target_file="second.txt", content="second\n")

    old_attempt = db.get_attempts_for_run(second.id)[-1]
    old_worktree = Path(old_attempt.worktree_path)
    dirty = old_worktree / "uncommitted-notes.txt"
    dirty.write_text("work in progress\n", encoding="utf-8")
    AcceptEngine(db).accept_run(first.id)
    base = git(rig.repo, "rev-parse", "HEAD")
    before = _run_ids(rig)

    lease = OrchestratorLease(tmp_path / "lease.json", holder="mcp-test", pid=os.getpid())
    assert lease.acquire() is True
    with pytest.raises(ToolError, match="Source worktree has changed"):
        build_default_registry(ServerContext(db_path=db.db_path, lease=lease)).call(
            "refresh_candidate", {"run_id": second.id}
        )

    assert git(rig.repo, "rev-parse", "HEAD") == base
    assert git(rig.repo, "status", "--porcelain") == ""
    assert dirty.read_text(encoding="utf-8") == "work in progress\n"
    old_run = db.get_run(second.id)
    assert old_run is not None and old_run.status == RunStatus.COMPLETED
    assert db.get_attempts_for_run(second.id)[-1].commit_sha == old_attempt.commit_sha
    assert _run_ids(rig) == before


def test_refresh_refuses_repository_identity_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    first = _run_job(rig, task="Create first", target_file="first.txt", content="first\n")
    second = _run_job(rig, task="Create second", target_file="second.txt", content="second\n")
    AcceptEngine(db).accept_run(first.id)
    base = git(rig.repo, "rev-parse", "HEAD")

    other_repo, other_base = create_toy_repo(tmp_path, name="other-repo")
    with db.write_transaction() as conn:
        conn.execute(
            "UPDATE runs SET target_repo = ? WHERE id = ?",
            (str(other_repo), second.id),
        )
    before = _run_ids(rig)

    with pytest.raises(RunOperationError, match="repository validation failed"):
        rig.service().refresh_run(second.id)

    assert git(rig.repo, "rev-parse", "HEAD") == base
    assert git(rig.repo, "status", "--porcelain") == ""
    assert git(other_repo, "rev-parse", "HEAD") == other_base
    assert git(other_repo, "status", "--porcelain") == ""
    assert _run_ids(rig) == before


def test_refresh_detects_target_moving_during_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    first = _run_job(rig, task="Create first", target_file="first.txt", content="first\n")
    second = _run_job(rig, task="Create second", target_file="second.txt", content="second\n")
    old_attempt = db.get_attempts_for_run(second.id)[-1]
    old_worktree = Path(old_attempt.worktree_path)
    AcceptEngine(db).accept_run(first.id)
    before = _run_ids(rig)

    move: dict[str, str | None] = {"sha": None}

    def carry_then_move(*args: Any, **kwargs: Any) -> Any:
        # Force the fresh-review path (the change would otherwise carry,
        # ADR-0116) so the move happens inside the refresh and the
        # post-review target check must catch it.
        if move["sha"] is None:
            move["sha"] = _move_target(rig.repo)
        return None

    monkeypatch.setattr(
        refresh_module, "carry_review_for_refresh", carry_then_move
    )

    with pytest.raises(RunOperationError, match="Target moved during refresh"):
        rig.service().refresh_run(second.id)

    assert move["sha"] is not None
    assert git(rig.repo, "rev-parse", "HEAD") == move["sha"]
    assert git(rig.repo, "status", "--porcelain") == ""
    assert (rig.repo / "owner.txt").exists()
    assert old_worktree.is_dir()
    assert db.get_attempts_for_run(second.id)[-1].commit_sha == old_attempt.commit_sha

    failed = _new_run_after(rig, before)
    assert failed.status == RunStatus.FAILED
    assert failed.result_summary and "Target moved" in failed.result_summary


def test_accept_refuses_refreshed_candidate_after_target_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    first = _run_job(rig, task="Create first", target_file="first.txt", content="first\n")
    second = _run_job(rig, task="Create second", target_file="second.txt", content="second\n")
    AcceptEngine(db).accept_run(first.id)
    base = git(rig.repo, "rev-parse", "HEAD")

    result = rig.service().refresh_run(second.id)
    refreshed = db.get_run(result["run_id"])
    assert refreshed is not None and refreshed.status == RunStatus.COMPLETED
    attempt = db.get_attempts_for_run(refreshed.id)[-1]
    assert attempt.commit_sha is not None
    assert git(rig.repo, "rev-parse", "HEAD") == base

    moved = _move_target(rig.repo)

    eligibility = AcceptEngine(db).check_accept_eligibility(refreshed.id)
    assert eligibility.eligible is False
    assert any(
        check.key == "target_head" and not check.passed() for check in eligibility.checks
    )
    with pytest.raises(RuntimeError, match="has moved from recorded base commit"):
        AcceptEngine(db).accept_run(refreshed.id)

    # Acceptance refused before mutating anything: the owner's new commit and
    # the refreshed candidate both survive.
    assert git(rig.repo, "rev-parse", "HEAD") == moved
    assert git(rig.repo, "status", "--porcelain") == ""
    assert (rig.repo / "first.txt").exists()
    assert not (rig.repo / "second.txt").exists()
    assert Path(attempt.worktree_path).is_dir()
    assert db.get_attempts_for_run(refreshed.id)[-1].commit_sha == attempt.commit_sha


def test_refresh_is_explicit_cli_and_mcp_surface() -> None:
    parser = build_parser()
    args = parser.parse_args(["refresh", "run_example", "--json"])
    assert args.command == "refresh"
    assert args.run_id == "run_example"
    assert args.json is True

    assert "refresh_candidate" in TOOL_NAMES
    assert "refresh_candidate" in MUTATING_TOOLS
    assert "refresh_candidate" not in READ_TOOLS
    assert "refresh_candidate" in GUIDE
    assert "resubmit" not in GUIDE


def test_mcp_refresh_resolves_project_local_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from saberops.db import Database
    from saberops.mcp.tools import _run_database

    project_db = Database(tmp_path / "project.db")
    run = Run(
        id="run_0123456789ab_abcdef1234",
        task="Project-local candidate",
        target_repo=str(tmp_path),
        base_commit="0" * 40,
        tier=Tier.T1,
        training_allowed=True,
        gate_command="true",
        status=RunStatus.COMPLETED,
        created_at="2026-11-19T00:00:00+00:00",
    )
    project_db.create_run(run)
    owner_db = Database(tmp_path / "owner.db")
    context = ServerContext(db_path=owner_db.db_path)

    monkeypatch.setattr(
        "saberops.runtime.db_path_for_run", lambda _run_id: project_db.db_path
    )
    resolved = _run_database(context, run.id)
    assert resolved.db_path == project_db.db_path
    assert resolved.get_run(run.id) is not None


# ---------------------------------------------------------------------------
# --- batch records and deterministic stacking (R3) ---
# ---------------------------------------------------------------------------


def _batch_lane(
    repo: Path, base: str, branch: str, path: str, content: str
) -> str:
    """Commit one lane change on its own branch and return the candidate SHA."""
    git(repo, "checkout", "-q", "-b", branch, base)
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    git(repo, "add", path)
    git(repo, "commit", "-q", "-m", f"lane {branch}")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    return sha


def _batch_members(*pairs: tuple[str, str, str]) -> list[Any]:
    from saberops.merge_queue import BatchMemberRequest

    return [
        BatchMemberRequest(lane_id=lane_id, run_id=run_id, candidate_sha=sha)
        for lane_id, run_id, sha in pairs
    ]


def test_batch_stacks_disjoint_lanes_and_drops_a_conflict(tmp_path: Path) -> None:
    """Closest: ``test_refresh_sibling_and_accept_separately``.

    That test is the existing sibling-lane landing path: it accepts one
    candidate and then refreshes the other through the run/worktree machinery,
    one lane at a time, so it has no batch record and no combined commit to
    assert.  Stacking is a new surface; this test drives it directly.

    Two disjoint lanes and one conflicting lane yield two stacked members and
    one ``STACK_CONFLICT`` that names the path git refused to resolve.
    """
    from datetime import UTC, datetime

    from saberops.db import Database
    from saberops.merge_queue import (
        BatchStatus,
        MemberStatus,
        create_batch,
        get_batch,
        stack_batch,
    )

    repo, base = create_toy_repo(tmp_path)
    first = _batch_lane(repo, base, "lane-first", "conflict.txt", "first\n")
    disjoint = _batch_lane(repo, base, "lane-disjoint", "disjoint.txt", "other\n")
    conflicting = _batch_lane(
        repo, base, "lane-conflicting", "conflict.txt", "second\n"
    )
    db = Database(tmp_path / "owner.db")
    batch = create_batch(
        db,
        project_id="toy-project",
        target_repo=repo,
        target_branch="main",
        base_sha=base,
        members=_batch_members(
            ("L1", "run_first", first),
            ("L2", "run_disjoint", disjoint),
            ("L3", "run_conflicting", conflicting),
        ),
        now=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
    )
    assert batch.status == BatchStatus.QUEUED
    assert batch.combined_sha is None

    result = stack_batch(db, batch.batch_id)

    assert result.batch.status == BatchStatus.STACKED
    assert result.combined_sha is not None
    by_run = {member.run_id: member for member in result.members}
    assert by_run["run_first"].status == MemberStatus.STACKED
    assert by_run["run_disjoint"].status == MemberStatus.STACKED
    assert by_run["run_conflicting"].status == MemberStatus.STACK_CONFLICT
    assert "conflict.txt" in (by_run["run_conflicting"].drop_reason or "")
    assert result.conflicts[0].run_id == "run_conflicting"
    assert result.conflicts[0].paths == ("conflict.txt",)

    combined = result.combined_sha
    assert _is_ancestor(repo, base, combined)
    assert _is_ancestor(repo, first, combined)
    assert _is_ancestor(repo, disjoint, combined)
    assert not _is_ancestor(repo, conflicting, combined)
    assert git(repo, "rev-parse", f"merge/{batch.batch_id}") == combined
    message = git(repo, "log", "-1", "--format=%B", combined)
    assert f"SaberOps-Batch: {batch.batch_id}" in message
    assert "SaberOps-Members:" in message
    first_parent_chain = git(repo, "rev-list", "--first-parent", combined).splitlines()
    assert first_parent_chain[-1] == base
    stored = get_batch(db, batch.batch_id)
    assert stored is not None
    assert stored.combined_sha == combined


def test_batch_stack_recompute_reproduces_the_recorded_sha(tmp_path: Path) -> None:
    """Closest: ``test_auto_refresh_rebuilds_in_landing_order_without_accepting``.

    That scheduler test rebuilds one stale candidate in landing order and shows
    the rebuild is deterministic, but it goes through the refresh run/worktree
    path and records a new run.  A batch resume has no run and must reproduce
    the recorded combined SHA or abandon the batch, which is a new invariant
    and cannot be asserted there.

    The same stack recomputed on a second attempt yields the identical commit;
    a recorded SHA the recompute cannot reproduce abandons the batch and leaves
    the branch where it was.
    """
    from datetime import UTC, datetime

    from saberops.db import Database
    from saberops.merge_queue import (
        EVENT_STACK_RECOMPUTE_MISMATCH,
        BatchStatus,
        MergeQueueError,
        batch_events,
        create_batch,
        stack_batch,
    )

    repo, base = create_toy_repo(tmp_path)
    members = _batch_members(
        ("L1", "run_a", _batch_lane(repo, base, "lane-a", "a.txt", "a\n")),
        ("L2", "run_b", _batch_lane(repo, base, "lane-b", "b.txt", "b\n")),
        ("L3", "run_c", _batch_lane(repo, base, "lane-c", "c.txt", "c\n")),
    )
    db = Database(tmp_path / "owner.db")
    batch = create_batch(
        db,
        project_id="toy-project",
        target_repo=repo,
        target_branch="main",
        base_sha=base,
        members=members,
        now=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
    )
    first = stack_batch(db, batch.batch_id)
    assert first.ok and first.combined_sha is not None
    recorded = first.combined_sha

    again = stack_batch(db, batch.batch_id)
    assert again.batch.status == BatchStatus.STACKED
    assert again.batch.attempts == 2
    assert again.combined_sha == recorded

    with db._get_connection() as conn:
        conn.execute(
            "UPDATE merge_batches SET combined_sha = ? WHERE batch_id = ?",
            (base, batch.batch_id),
        )
        conn.commit()
    drifted = stack_batch(db, batch.batch_id)
    assert drifted.batch.status == BatchStatus.ABANDONED
    assert drifted.combined_sha is None
    assert "does not reproduce" in " ".join(drifted.notes)
    assert git(repo, "rev-parse", f"merge/{batch.batch_id}") == recorded
    kinds = [event.kind for event in batch_events(db, batch.batch_id)]
    assert EVENT_STACK_RECOMPUTE_MISMATCH in kinds
    with pytest.raises(MergeQueueError, match="abandoned"):
        stack_batch(db, batch.batch_id)


def test_batch_tampered_member_blocks_at_stack_time_with_the_owner_question(
    tmp_path: Path,
) -> None:
    """Closest: ``test_gate_tamper_gate_script_weakening_is_blocked``.

    That adversarial test proves the shared ``verify_gate_definitions`` seam
    refuses a candidate that edits its own gate.  It has no batch record to
    extend: what this test adds is that the stacker runs that same seam over
    the union of stacked members, attributes the flagged path to the member,
    and blocks the batch as an owner question without creating the branch.

    A tampered member never lands and never disappears silently.
    """
    from datetime import UTC, datetime

    from saberops.db import Database
    from saberops.merge_queue import (
        EVENT_STACK_PROTECTION_BLOCKED,
        BatchStatus,
        MemberStatus,
        batch_events,
        create_batch,
        stack_batch,
    )

    repo, base = create_toy_repo(tmp_path)
    members = _batch_members(
        ("L1", "run_clean_a", _batch_lane(repo, base, "lane-a", "a.txt", "a\n")),
        ("L2", "run_clean_b", _batch_lane(repo, base, "lane-b", "b.txt", "b\n")),
        (
            "L3",
            "run_tampered",
            _batch_lane(repo, base, "lane-tampered", "conftest.py", "import pytest\n"),
        ),
    )
    db = Database(tmp_path / "owner.db")
    batch = create_batch(
        db,
        project_id="toy-project",
        target_repo=repo,
        target_branch="main",
        base_sha=base,
        members=members,
        now=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
    )
    result = stack_batch(db, batch.batch_id)

    assert result.batch.status == BatchStatus.BLOCKED
    assert result.combined_sha is None
    assert result.owner_question is not None
    assert "gate definition" in result.owner_question
    by_run = {member.run_id: member for member in result.members}
    assert by_run["run_tampered"].status == MemberStatus.PROTECTION_BLOCKED
    assert by_run["run_tampered"].drop_reason == "GATE_PROTECTED_PATH_MUTATED"
    assert by_run["run_clean_a"].status == MemberStatus.STACKED
    assert (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", f"merge/{batch.batch_id}"],
            capture_output=True,
        ).returncode
        != 0
    )
    blocked = [
        event
        for event in batch_events(db, batch.batch_id)
        if event.kind == EVENT_STACK_PROTECTION_BLOCKED
    ]
    assert len(blocked) == 1
    assert blocked[0].payload["attributed_run_ids"] == ["run_tampered"]
    assert blocked[0].payload["owner_question"] == result.owner_question


def test_batch_cli_creates_and_stacks_an_explicit_batch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Closest: ``test_refresh_is_explicit_cli_and_mcp_surface``.

    That test asserts the explicit owner CLI surface of the existing refresh
    landing path and has no batch verb to extend.  This one drives the new
    ``orch batch create``/``stack`` pair end to end: the CLI resolves each
    completed run's final candidate, records the batch, and stacks it.
    """
    from datetime import UTC, datetime

    from saberops.db import Database
    from saberops.merge_queue import BatchStatus
    from saberops.models import Attempt, AttemptStatus

    repo, base = create_toy_repo(tmp_path)
    db = Database(tmp_path / "owner.db")
    for index, path in enumerate(("a.txt", "b.txt", "c.txt")):
        run_id = f"run_lane_{index}"
        sha = _batch_lane(repo, base, f"lane-{index}", path, f"lane {index}\n")
        db.create_run(
            Run(
                id=run_id,
                task=f"lane {index}",
                target_repo=str(repo),
                base_commit=base,
                tier=Tier.T1,
                training_allowed=True,
                gate_command="true",
                status=RunStatus.COMPLETED,
                created_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC).isoformat(),
            )
        )
        db.create_attempt(
            Attempt(
                id=f"attempt_{index}",
                run_id=run_id,
                attempt_number=1,
                provider="fake",
                model="fake-model",
                worktree_path=str(tmp_path / f"worktree-{index}"),
                branch_name=f"lane-{index}",
                status=AttemptStatus.SUCCESS,
                commit_sha=sha,
            )
        )

    create_code = cli_main(
        [
            "batch",
            "create",
            "--repo",
            str(repo),
            "--base",
            base,
            "--member",
            "run_lane_0",
            "--member",
            "run_lane_1",
            "--member",
            "run_lane_2",
            "--db",
            str(db.db_path),
            "--json",
        ]
    )
    created = json.loads(capsys.readouterr().out)
    assert create_code == 0
    assert created["ok"] is True
    assert len(created["members"]) == 3
    batch_id = created["batch"]["batch_id"]

    stack_code = cli_main(
        ["batch", "stack", batch_id, "--db", str(db.db_path), "--json"]
    )
    stacked = json.loads(capsys.readouterr().out)
    assert stack_code == 0
    assert stacked["ok"] is True
    assert stacked["batch"]["status"] == BatchStatus.STACKED.value
    assert stacked["batch"]["combined_sha"] is not None
    assert {member["status"] for member in stacked["members"]} == {
        "STACKED"
    }


# ---------------------------------------------------------------------------
# --- grouped review sessions over the explicit batch verb (R2, ADR-0126) ---
# ---------------------------------------------------------------------------


def test_batch_cli_configures_the_grouped_review_setting(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Closest: ``test_batch_cli_creates_and_stacks_an_explicit_batch``.

    That test drives the batch verb's create/stack pair and has no review-side
    owner setting to configure.  Grouped review is off by default, so the
    setting itself is the safety surface: unset must report 1, and an explicit
    value must be persisted and read back through the same owner verb.
    """
    from saberops.review_session import (
        DEFAULT_REVIEW_SESSION_MAX_LANES,
        load_review_session_max_lanes,
        review_session_settings_path,
    )

    assert (
        load_review_session_max_lanes(review_session_settings_path())
        == DEFAULT_REVIEW_SESSION_MAX_LANES
    )

    show_code = cli_main(["batch", "configure", "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert show_code == 0
    assert shown["value"] == DEFAULT_REVIEW_SESSION_MAX_LANES

    set_code = cli_main(["batch", "configure", "--max-lanes", "3", "--json"])
    persisted = json.loads(capsys.readouterr().out)
    assert set_code == 0
    assert persisted["value"] == 3
    assert load_review_session_max_lanes(review_session_settings_path()) == 3

    bad_code = cli_main(["batch", "configure", "--max-lanes", "9", "--json"])
    refused = json.loads(capsys.readouterr().out)
    assert bad_code == 1
    assert refused["ok"] is False


def test_batch_cli_reviews_a_stacked_batch_as_one_session(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Closest: ``test_batch_cli_creates_and_stacks_an_explicit_batch``.

    That test ends at a stacked batch; this one exercises the review verb that
    follows it.  The reviewer call is replaced by a scripted engine outcome, so
    the test asserts the CLI wiring (one session over the stacked members, no
    per-lane solo reviews at ``--max-lanes 3``) without a vendor CLI.
    """
    from datetime import UTC, datetime

    from saberops.db import Database
    from saberops.merge_queue import (
        BatchMemberRequest,
        create_batch,
        stack_batch,
    )
    from saberops.models import (
        Attempt,
        AttemptStatus,
        ReviewResult,
        ReviewVerdict,
    )
    from saberops.review_session import (
        MemberVerdict,
        ReviewSessionEngine,
        SessionOutcome,
        SessionParse,
    )

    repo, base = create_toy_repo(tmp_path)
    db = Database(tmp_path / "owner.db")
    requests: list[BatchMemberRequest] = []
    for index, path in enumerate(("a.txt", "b.txt", "c.txt")):
        run_id = f"run_session_lane_{index}"
        sha = _batch_lane(repo, base, f"lane-{index}", path, f"lane {index}\n")
        db.create_run(
            Run(
                id=run_id,
                task=f"lane {index}",
                target_repo=str(repo),
                base_commit=base,
                tier=Tier.T1,
                training_allowed=True,
                gate_command="true",
                status=RunStatus.COMPLETED,
                created_at=datetime(2026, 11, 30, 12, 0, tzinfo=UTC).isoformat(),
            )
        )
        db.create_attempt(
            Attempt(
                id=f"attempt_session_{index}",
                run_id=run_id,
                attempt_number=1,
                provider="fake",
                model=f"worker-{index}",
                worktree_path=str(tmp_path / f"worktree-{index}"),
                branch_name=f"lane-{index}",
                status=AttemptStatus.SUCCESS,
                commit_sha=sha,
            )
        )
        requests.append(
            BatchMemberRequest(
                lane_id=f"L{index}", run_id=run_id, candidate_sha=sha
            )
        )
    batch = create_batch(
        db,
        project_id="toy-project",
        target_repo=repo,
        target_branch="main",
        base_sha=base,
        members=requests,
        now=datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
    )
    stacked = stack_batch(db, batch.batch_id)
    assert stacked.combined_sha is not None
    calls: list[str] = []

    def fake_run_session(
        self: ReviewSessionEngine, **kwargs: Any
    ) -> SessionOutcome:
        lanes = kwargs["lanes"]
        assert len(lanes) == 3
        calls.append("session")
        reviews = tuple(
            (
                lane.member.lane_id,
                ReviewResult(
                    id=f"rev_{lane.member.lane_id}",
                    run_id=lane.member.run_id,
                    provider="fake",
                    model="session-reviewer",
                    verdict=ReviewVerdict.PASS,
                    summary="session pass",
                    details="session pass",
                    created_at="2026-11-30T12:00:00+00:00",
                ),
            )
            for lane in lanes
        )
        parse = SessionParse(
            verdicts=tuple(
                MemberVerdict(
                    lane_id=lane.member.lane_id,
                    run_id=lane.member.run_id,
                    candidate_sha=lane.member.candidate_sha,
                    verdict=ReviewVerdict.PASS,
                    summary="session pass",
                    details="session pass",
                )
                for lane in lanes
            ),
            findings=(),
            cross_lane_ok=True,
            format_reask_eligible=False,
        )
        return SessionOutcome(
            session_id="sess_test",
            base_sha=str(kwargs["base_sha"]),
            tree_sha=stacked.combined_sha or "",
            tree_created_at="2026-11-30T12:00:00+00:00",
            plan=_plan_for(lanes),
            parse=parse,
            reviews=reviews,
            provider="fake",
            model="session-reviewer",
        )

    def _plan_for(lanes: Any) -> Any:
        from saberops.review_session import SessionPlan

        return SessionPlan(
            grouped=tuple(lane.member for lane in lanes), solo=()
        )

    monkeypatch.setattr(ReviewSessionEngine, "run_session", fake_run_session)
    code = cli_main(
        [
            "batch",
            "review",
            batch.batch_id,
            "--max-lanes",
            "3",
            "--db",
            str(db.db_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["ok"] is True
    assert calls == ["session"]
    assert payload["session"]["session_id"] == "sess_test"
    assert [result["via"] for result in payload["results"]] == ["session"] * 3
    assert {result["verdict"] for result in payload["results"]} == {"PASS"}


def test_batch_cli_default_reviews_each_lane_on_its_own_run(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Closest: ``test_batch_cli_reviews_a_stacked_batch_as_one_session``.

    The session test passes ``--max-lanes 3``.  The owner setting defaults to
    1, and that default must keep today's behaviour exactly: no session engine
    call at all, one ordinary per-run review per stacked lane.
    """
    from datetime import UTC, datetime

    from saberops.db import Database
    from saberops.merge_queue import BatchMemberRequest, create_batch, stack_batch
    from saberops.models import (
        Attempt,
        AttemptStatus,
        ReviewResult,
        ReviewVerdict,
    )
    from saberops.review_session import ReviewSessionEngine
    from saberops.service import OrchestratorService

    repo, base = create_toy_repo(tmp_path)
    db = Database(tmp_path / "owner.db")
    requests: list[BatchMemberRequest] = []
    for index, path in enumerate(("a.txt", "b.txt", "c.txt")):
        run_id = f"run_default_lane_{index}"
        sha = _batch_lane(repo, base, f"default-lane-{index}", path, f"lane {index}\n")
        db.create_run(
            Run(
                id=run_id,
                task=f"lane {index}",
                target_repo=str(repo),
                base_commit=base,
                tier=Tier.T1,
                training_allowed=True,
                gate_command="true",
                status=RunStatus.COMPLETED,
                created_at=datetime(2026, 11, 30, 12, 0, tzinfo=UTC).isoformat(),
            )
        )
        db.create_attempt(
            Attempt(
                id=f"attempt_default_{index}",
                run_id=run_id,
                attempt_number=1,
                provider="fake",
                model=f"worker-{index}",
                worktree_path=str(tmp_path / f"worktree-{index}"),
                branch_name=f"default-lane-{index}",
                status=AttemptStatus.SUCCESS,
                commit_sha=sha,
            )
        )
        requests.append(
            BatchMemberRequest(lane_id=f"L{index}", run_id=run_id, candidate_sha=sha)
        )
    batch = create_batch(
        db,
        project_id="toy-project",
        target_repo=repo,
        target_branch="main",
        base_sha=base,
        members=requests,
        now=datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
    )
    assert stack_batch(db, batch.batch_id).combined_sha is not None
    calls: list[str] = []

    def no_session(self: ReviewSessionEngine, **kwargs: Any) -> Any:
        raise AssertionError("grouped review must stay off at the default setting")

    def fake_review_run(
        self: OrchestratorService, run_id: str, **kwargs: Any
    ) -> ReviewResult:
        calls.append(run_id)
        return ReviewResult(
            id=f"rev_{run_id}",
            run_id=run_id,
            provider="fake",
            model="solo-reviewer",
            verdict=ReviewVerdict.PASS,
            summary="solo pass",
            details="solo pass",
            created_at="2026-11-30T12:00:00+00:00",
        )

    monkeypatch.setattr(ReviewSessionEngine, "run_session", no_session)
    monkeypatch.setattr(OrchestratorService, "review_run", fake_review_run)
    code = cli_main(
        [
            "batch",
            "review",
            batch.batch_id,
            "--db",
            str(db.db_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert calls == [f"run_default_lane_{index}" for index in range(3)]
    assert payload["session"] is None
    assert [result["via"] for result in payload["results"]] == ["solo"] * 3
    assert {result["reason"] for result in payload["results"]} == {"grouped_review_off"}
# --- batch gate and acceptance (R4) ---
# ---------------------------------------------------------------------------

_BATCH_CREATED = "2026-11-29T12:00:00+00:00"


def _gate_now() -> str:
    """Stamp a fake gate receipt from the clock acceptance compares it against.

    A receipt expires after ``RECEIPT_MAX_AGE`` (ADR-0010) measured on that
    clock; a fixed stamp made these tests fail once the wall clock passed it.
    """
    from saberops import gate_receipt

    clock: type[datetime] = vars(gate_receipt)["datetime"]  # pinned or real
    return clock.now(UTC).isoformat()


def _pin_receipt_clock(monkeypatch: pytest.MonkeyPatch, pinned: datetime) -> None:
    """Freeze the receipt-freshness clock at ``pinned``."""
    from saberops import gate_receipt

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Self:
            _ = tz
            return cls.fromisoformat(pinned.isoformat())

    monkeypatch.setattr(gate_receipt, "datetime", _Frozen)


def _batch_review(
    db: Any, run_id: str, candidate: str, name: str
) -> str:
    """Record one dispatch-bound substantive review for a member run."""
    review_id = f"rev_{name}"
    db.create_review(
        ReviewResult(
            id=review_id,
            run_id=run_id,
            provider="fake",
            model="fake-reviewer",
            verdict=ReviewVerdict.PASS,
            summary=f"approved {name}",
            created_at=_BATCH_CREATED,
        )
    )
    db.create_dispatch_evidence(
        DispatchEvidence(
            id=f"dispatch_{name}",
            run_id=run_id,
            association_id=review_id,
            review_id=review_id,
            stage=DispatchStage.REVIEW,
            role=DispatchRole.CHECK,
            tier=Tier.T1,
            dispatch_reason=DispatchReason.INDEPENDENT_REVIEW,
            requested_provider="fake",
            requested_model="fake-reviewer",
            candidate_sha=candidate,
            started_at=_BATCH_CREATED,
            completed_at=_BATCH_CREATED,
        )
    )
    return review_id


def _batch_carried_review(
    db: Any, run_id: str, candidate: str, base: str, name: str
) -> str:
    """Record a carried review (ADR-0116) instead of a fresh dispatch."""
    review_id = f"rev_carried_{name}"
    db.record_event(
        run_id,
        "review_carried",
        payload={
            "review_id": review_id,
            "verdict": ReviewVerdict.PASS.value,
            "provider": "fake",
            "model": "fake-reviewer",
            "summary": f"carried approval for {name}",
            "details": "identical change rebuilt by a refresh",
            "created_at": _BATCH_CREATED,
            "source_review_id": f"rev_source_{name}",
            "source_run_id": f"run_source_{name}",
            "source_candidate_sha": candidate,
            "source_base_sha": base,
            "candidate_sha": candidate,
            "base_sha": base,
            "patch_id": "0" * 40,
        },
    )
    return review_id


def _batch_member_run(
    db: Any,
    repo: Path,
    base: str,
    name: str,
    candidate: str,
    *,
    review: str = "dispatch",
) -> str:
    """Create one completed lane run with its attempt and review evidence."""
    run_id = f"run_{name}"
    db.create_run(
        Run(
            id=run_id,
            task=f"lane {name}",
            target_repo=str(repo),
            base_commit=base,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.COMPLETED,
            created_at=_BATCH_CREATED,
            completed_at=_BATCH_CREATED,
            config_json=json.dumps(
                {
                    "task": f"lane {name}",
                    "target_repo": str(repo),
                    "gate_command": "true",
                    "gate_enabled": True,
                    "review_disabled": False,
                    "review_enabled": True,
                }
            ),
        )
    )
    db.create_attempt(
        Attempt(
            id=f"attempt_{name}",
            run_id=run_id,
            attempt_number=1,
            provider="fake",
            model="fake-worker",
            worktree_path=str(repo),
            branch_name=f"lane-{name}",
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate,
            created_at=_BATCH_CREATED,
            completed_at=_BATCH_CREATED,
            base_sha=base,
        )
    )
    if review == "dispatch":
        _batch_review(db, run_id, candidate, name)
    elif review == "carried":
        _batch_carried_review(db, run_id, candidate, base, name)
    return run_id


def _batch_fixture(
    tmp_path: Path,
    *,
    reviews: tuple[str, str, str] = ("dispatch", "dispatch", "dispatch"),
) -> tuple[Path, str, Any, Any, list[tuple[str, str, str]]]:
    """Three disjoint lane candidates, stacked into one batch."""
    from saberops.db import Database
    from saberops.merge_queue import create_batch, stack_batch

    repo, base = create_toy_repo(tmp_path)
    db = Database(tmp_path / "owner.db")
    members: list[tuple[str, str, str]] = []
    for index, review_kind in enumerate(reviews):
        sha = _batch_lane(
            repo, base, f"lane-{index}", f"file{index}.txt", f"lane {index}\n"
        )
        run_id = _batch_member_run(
            db, repo, base, f"lane{index}", sha, review=review_kind
        )
        members.append((f"L{index + 1}", run_id, sha))
    batch = create_batch(
        db,
        project_id="toy-project",
        target_repo=repo,
        target_branch="main",
        base_sha=base,
        members=_batch_members(*members),
        now=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
    )
    stacked = stack_batch(db, batch.batch_id)
    assert stacked.ok, stacked.notes
    assert stacked.combined_sha is not None
    return repo, base, db, stacked.batch, members


def _fake_stack_gate(
    monkeypatch: pytest.MonkeyPatch, *, passed: bool = True
) -> list[Any]:
    """Replace the real gate command with a receipt-producing fake."""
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
            exit_code=0 if passed else 1,
            start_timestamp=_gate_now(),
            end_timestamp=_gate_now(),
            duration_seconds=0.0,
            log_path="",
            log_digest="",
            stdout_excerpt="",
            stderr_excerpt="" if passed else "fake stack gate failure",
            timed_out=False,
        )

    monkeypatch.setattr(GateRunner, "run", fake_run)
    return calls


def _count_cas(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """Count target compare-and-swaps while delegating to the real one."""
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


@pytest.mark.parametrize(
    "pinned_now",
    [
        None,
        # H80: the first wall-clock time this failed, 24h after _BATCH_CREATED.
        datetime(2026, 11, 30, 12, 22, tzinfo=UTC),
        datetime(2036, 1, 1, tzinfo=UTC),
    ],
    ids=["wall-clock", "past-batch-created-plus-24h", "far-future"],
)
def test_batch_accept_gates_once_and_lands_with_one_cas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned_now: datetime | None
) -> None:
    """Closest: ``test_batch_stacks_disjoint_lanes_and_drops_a_conflict``.

    That test proves deterministic stacking but stops before any run row, gate,
    review or acceptance, so it has no combined run to accept.  The closest
    acceptance test (``test_receipt_bound_fast_forward_skips_the_duplicate_gate``)
    is per-lane and has no batch.  This drives R4 end to end: a derived batch
    verdict with no dispatch, one stack gate, one CAS, and the engine's
    receipt-bound skip.
    """
    from saberops.merge_queue import (
        BatchStatus,
        MemberStatus,
        accept_batch,
        batch_members,
        get_batch,
    )
    from saberops.review_binding import bound_review

    if pinned_now is not None:
        _pin_receipt_clock(monkeypatch, pinned_now)
    repo, base, db, batch, members = _batch_fixture(tmp_path)
    gate_calls = _fake_stack_gate(monkeypatch, passed=True)
    cas_calls = _count_cas(monkeypatch)

    result = accept_batch(db, batch.batch_id)

    assert result.accepted is True, result.error
    assert result.gate_passed is True
    assert result.receipt_digest
    assert len(gate_calls) == 1
    assert gate_calls[0].candidate_sha == batch.combined_sha
    assert gate_calls[0].base_sha == base
    assert cas_calls == [("refs/heads/main", base, batch.combined_sha)]
    assert GitManager.get_head_commit(repo) == batch.combined_sha

    stored = get_batch(db, batch.batch_id)
    assert stored is not None
    assert stored.status == BatchStatus.LANDED
    assert stored.gate_receipt_digest
    assert {member.status for member in batch_members(db, batch.batch_id)} == {
        MemberStatus.LANDED
    }

    batch_run = stored.batch_run_id
    assert batch_run is not None
    receipts = db.get_events_by_type(batch_run, "full_gate_receipt")
    assert len(receipts) == 1
    assert receipts[0].payload is not None
    assert receipts[0].payload["receipt_digest"] == stored.gate_receipt_digest
    skipped = db.get_events_by_type(batch_run, "post_integration_gate_skipped")
    assert len(skipped) == 1
    assert skipped[0].payload is not None
    assert skipped[0].payload["reason"] == "receipt-bound-fast-forward"

    # The derived batch verdict is bound to the combined SHA and no reviewer
    # was dispatched for the batch: one review row, zero dispatch rows.
    bound = bound_review(db, batch_run, batch.combined_sha)
    assert bound is not None
    assert bound.provenance == "session"
    assert bound.review.verdict == ReviewVerdict.PASS
    assert db.get_dispatch_evidence_for_run(batch_run) == []
    derived_events = db.get_events_by_type(batch_run, "review_session_batch")
    assert len(derived_events) == 1
    assert derived_events[0].payload is not None
    assert derived_events[0].payload["derived"] is True
    assert len(derived_events[0].payload["member_review_ids"]) == 3

    batch_accepted = db.get_events_by_type(batch_run, "run_accepted")
    assert len(batch_accepted) == 1
    for _lane, run_id, candidate in members:
        member_events = db.get_events_by_type(run_id, "run_accepted")
        assert len(member_events) == 1
        assert member_events[0].payload is not None
        assert member_events[0].payload["candidate_sha"] == candidate
        assert member_events[0].payload["via_batch"] == batch.batch_id

    # The target is one commit: the stacker's combined commit with every member
    # as an ancestor, not three separate lane commits.
    assert GitManager.is_ancestor(repo, members[0][2], batch.combined_sha)


def test_batch_gate_failure_leaves_the_target_at_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_acceptance_blocks_a_tampered_conftest_and_rolls_back``.

    That test proves a failed per-lane gate is rolled back to the base with no
    acceptance record.  It has no batch, stack gate or member records, so it
    cannot assert what R4 adds: a failing stack gate moves nothing and leaves
    every member and the batch unaccepted at the batch base.
    """
    from saberops.merge_queue import (
        BatchStatus,
        MemberStatus,
        accept_batch,
        batch_events,
        batch_members,
        get_batch,
    )

    repo, base, db, batch, members = _batch_fixture(tmp_path)
    gate_calls = _fake_stack_gate(monkeypatch, passed=False)
    cas_calls = _count_cas(monkeypatch)

    result = accept_batch(db, batch.batch_id)

    assert result.accepted is False
    assert result.error is not None and "failed" in result.error
    assert len(gate_calls) == 1
    assert cas_calls == []
    assert GitManager.get_head_commit(repo) == base
    stored = get_batch(db, batch.batch_id)
    assert stored is not None
    assert stored.status == BatchStatus.GATE_FAILED
    assert {member.status for member in batch_members(db, batch.batch_id)} == {
        MemberStatus.STACKED
    }
    assert stored.batch_run_id is not None
    assert db.get_events_by_type(stored.batch_run_id, "run_accepted") == []
    for _lane, run_id, _candidate in members:
        assert db.get_events_by_type(run_id, "run_accepted") == []
    failures = batch_events(db, batch.batch_id)
    assert any(event.kind == "batch_gate_failed" for event in failures)


def test_batch_accept_resumes_when_the_combined_commit_is_already_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_repeat_accept_after_durable_integration_reports_success``.

    That test proves a repeat accept of an already-recorded integration is
    idempotent; it never reaches the engine's ``already_installed`` branch
    (HEAD at the candidate with no acceptance record), which is the crash
    window between the CAS and the acceptance event.  A batch adds member
    acceptance records after that window, so this resumes and finishes them.
    """
    from saberops.merge_queue import (
        BatchStatus,
        accept_batch,
        gate_batch,
        get_batch,
    )

    repo, base, db, batch, members = _batch_fixture(tmp_path)
    gate_calls = _fake_stack_gate(monkeypatch, passed=True)
    gated = gate_batch(db, batch.batch_id)
    assert gated.passed and gated.receipt_digest
    assert len(gate_calls) == 1

    # Simulate a crash after the CAS but before the acceptance event.
    GitManager.compare_and_swap_ref(
        repo,
        "refs/heads/main",
        expected_old_sha=base,
        new_target_sha=batch.combined_sha,
    )
    GitManager.sync_index_worktree(repo)
    assert GitManager.get_head_commit(repo) == batch.combined_sha
    reused = get_batch(db, batch.batch_id)
    assert reused is not None
    assert db.get_events_by_type(reused.batch_run_id or "", "run_accepted") == []

    resumed = accept_batch(db, batch.batch_id)

    assert resumed.accepted is True, resumed.error
    assert len(gate_calls) == 1  # the recorded receipt was reused, no second gate
    stored = get_batch(db, batch.batch_id)
    assert stored is not None
    assert stored.status == BatchStatus.LANDED
    assert GitManager.get_head_commit(repo) == batch.combined_sha
    for _lane, run_id, _candidate in members:
        events = db.get_events_by_type(run_id, "run_accepted")
        assert len(events) == 1
        assert events[0].payload is not None
        assert events[0].payload["via_batch"] == batch.batch_id


def test_batch_undo_is_whole_batch_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_auto_accept_undo_restores_base_and_keeps_candidate``.

    That test undoes one automatic per-lane acceptance.  A landed batch is one
    commit on the target, so R4 adds a different rule: only the whole batch can
    be undone, every member acceptance is marked undone, and a per-member undo
    is refused with the batch named.
    """
    from saberops.auto_accept import undo_auto_accept
    from saberops.merge_queue import (
        BatchStatus,
        MemberStatus,
        accept_batch,
        batch_members,
        get_batch,
        undo_batch,
    )

    repo, base, db, batch, members = _batch_fixture(tmp_path)
    _fake_stack_gate(monkeypatch, passed=True)
    landed = accept_batch(db, batch.batch_id)
    assert landed.accepted is True, landed.error
    assert GitManager.get_head_commit(repo) == batch.combined_sha

    # A member cannot be lifted out of the landed history.
    refused = undo_auto_accept(db=db, run_id=members[1][1])
    assert refused.undone is False
    assert batch.batch_id in refused.reason
    assert "orch batch undo" in refused.reason
    assert GitManager.get_head_commit(repo) == batch.combined_sha

    undone = undo_batch(db, batch.batch_id)

    assert undone.undone is True, undone.reason
    assert undone.restored_sha == base
    assert GitManager.get_head_commit(repo) == base
    assert GitManager.get_ref_commit(repo, f"merge/{batch.batch_id}") == batch.combined_sha
    stored = get_batch(db, batch.batch_id)
    assert stored is not None
    assert stored.status == BatchStatus.UNDONE
    assert {member.status for member in batch_members(db, batch.batch_id)} == {
        MemberStatus.UNDONE
    }
    from saberops.jobs.dependencies import run_is_accepted

    for _lane, run_id, candidate in members:
        events = db.get_events_by_type(run_id, "accept_undone")
        assert len(events) == 1
        assert events[0].payload is not None
        assert events[0].payload["candidate_sha"] == candidate
        assert events[0].payload["restored_sha"] == base
        assert run_is_accepted(db, run_id) is False


def test_batch_accept_refuses_a_member_without_a_bound_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_r0b_required_review_missing_blocks_accept``.

    That test proves a per-lane candidate with no review is refused.  A batch
    derives its verdict from its members instead of making a second call, so it
    must refuse when one member cannot supply its own bound review -- and accept
    that member again when the review is a carried one (ADR-0116/ADR-0127).
    """
    from saberops.merge_queue import accept_batch, get_batch
    from saberops.review_binding import bound_review

    repo, base, db, batch, members = _batch_fixture(
        tmp_path, reviews=("dispatch", "none", "dispatch")
    )
    gate_calls = _fake_stack_gate(monkeypatch, passed=True)
    cas_calls = _count_cas(monkeypatch)

    refused = accept_batch(db, batch.batch_id)

    assert refused.accepted is False
    assert refused.error is not None
    assert "no candidate-linked review" in refused.error
    assert gate_calls == []
    assert cas_calls == []
    assert GitManager.get_head_commit(repo) == base

    # A carried review is a legitimate member review (ADR-0116 as accepted).
    _lane, run_id, candidate = members[1]
    _batch_carried_review(db, run_id, candidate, base, "carried-lane")
    accepted = accept_batch(db, batch.batch_id)
    assert accepted.accepted is True, accepted.error
    stored = get_batch(db, batch.batch_id)
    assert stored is not None and stored.batch_run_id is not None
    bound = bound_review(db, stored.batch_run_id, batch.combined_sha)
    assert bound is not None
    assert bound.provenance == "session"


def test_batch_accept_refuses_a_rejected_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_r0b1_prior_acceptance_restored_base_stays_eligible``.

    That per-lane test separates "reviewed and acceptable" from "the owner
    rejected this candidate".  Here the rejection is on a stacked member: the
    derived batch verdict must not let a rejected lane land through the batch
    (H67), even though its review row still exists.
    """
    from saberops.merge_queue import accept_batch

    repo, base, db, batch, members = _batch_fixture(tmp_path)
    _fake_stack_gate(monkeypatch, passed=True)
    _lane, run_id, candidate = members[2]
    db.record_event(
        run_id, "candidate_rejected", payload={"candidate_sha": candidate}
    )
    cas_calls = _count_cas(monkeypatch)

    result = accept_batch(db, batch.batch_id)

    assert result.accepted is False
    assert result.error is not None and "rejected" in result.error
    assert cas_calls == []
    assert GitManager.get_head_commit(repo) == base


def test_batch_cli_lists_shows_accepts_and_rejects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Closest: ``test_batch_cli_creates_and_stacks_an_explicit_batch``.

    That CLI test stops at stacking.  It has no review evidence or batch run,
    so extending it would mix five verbs and a fake gate into one scenario;
    this drives the new owner surface against a stacked batch instead.
    """
    from saberops.merge_queue import BatchStatus

    repo, base, db, batch, _members = _batch_fixture(tmp_path)
    _fake_stack_gate(monkeypatch, passed=True)
    db_arg = str(db.db_path)

    show_code = cli_main(["batch", "show", batch.batch_id, "--db", db_arg, "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert show_code == 0
    assert shown["ok"] is True
    assert len(shown["members"]) == 3
    assert shown["review"] is None  # review is derived at accept time

    list_code = cli_main(["batch", "list", "--db", db_arg, "--json"])
    listed = json.loads(capsys.readouterr().out)
    assert list_code == 0
    assert [item["batch_id"] for item in listed["batches"]] == [batch.batch_id]

    accept_code = cli_main(["batch", "accept", batch.batch_id, "--db", db_arg, "--json"])
    accepted = json.loads(capsys.readouterr().out)
    assert accept_code == 0
    assert accepted["ok"] is True
    assert accepted["batch"]["status"] == BatchStatus.LANDED.value
    assert GitManager.get_head_commit(repo) == batch.combined_sha

    undo_code = cli_main(["batch", "undo", batch.batch_id, "--db", db_arg, "--json"])
    undone = json.loads(capsys.readouterr().out)
    assert undo_code == 0
    assert undone["ok"] is True
    assert undone["batch"]["status"] == BatchStatus.UNDONE.value
    assert GitManager.get_head_commit(repo) == base

    from saberops.merge_queue import create_batch

    rejected_batch = create_batch(
        db,
        project_id="toy-project",
        target_repo=repo,
        target_branch="main",
        base_sha=base,
        members=_batch_members(*_members),
        now=datetime(2026, 11, 29, 13, 0, tzinfo=UTC),
    )
    reject_code = cli_main(
        [
            "batch",
            "reject",
            rejected_batch.batch_id,
            "--note",
            "not needed",
            "--db",
            db_arg,
            "--json",
        ]
    )
    rejected = json.loads(capsys.readouterr().out)
    assert reject_code == 0
    assert rejected["ok"] is True
    assert rejected["batch"]["status"] == BatchStatus.ABANDONED.value
    assert GitManager.get_head_commit(repo) == base


# ---------------------------------------------------------------------------
# Failure attribution for a failed stack gate (R5)
# ---------------------------------------------------------------------------

_FAILED_GATE_LOG = "FAILED tests/test_lane.py::test_lane - AssertionError: boom\n"


def _fake_attributed_gate(
    monkeypatch: pytest.MonkeyPatch,
    decide: Any,
    *,
    log_text: str = _FAILED_GATE_LOG,
    timed_out: bool = False,
) -> list[Any]:
    """Gate fake that writes a real log and lets the worktree decide.

    ``decide(worktree, call_index) -> (passed, infra)`` gives each call its own
    verdict, so one fake can serve the stack gate and every bisection probe.
    """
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
        if timed_out:
            passed, infra = False, False
        else:
            passed, infra = decide(Path(request.target_repo), len(calls) - 1)
        evidence = Path(request.evidence_dir)
        evidence.mkdir(parents=True, exist_ok=True)
        log = evidence / f"{request.log_digest_label}-{len(calls)}.log"
        log.write_text(log_text, encoding="utf-8")
        return GateReceipt(
            requested_scratch_mode=GateScratchMode.DISK,
            actual_scratch_backend=GateScratchBackend.DISK,
            fallback_reason=None,
            scratch_path="",
            candidate_sha=request.candidate_sha,
            post_gate_candidate_sha=sha,
            post_gate_worktree_clean=clean,
            gate_command=request.gate_command,
            exit_code=0 if passed else 1,
            start_timestamp=_gate_now(),
            end_timestamp=_gate_now(),
            duration_seconds=0.0,
            log_path=str(log),
            log_digest="",
            stdout_excerpt="",
            stderr_excerpt="" if passed else "fake stack gate failure",
            timed_out=timed_out,
            launch_failed=infra,
        )

    monkeypatch.setattr(GateRunner, "run", fake_run)
    return calls


def test_batch_gate_failure_attributes_a_decisive_lane_without_a_second_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_batch_gate_failure_leaves_the_target_at_base``.

    That test covers a failure with no evidence at all.  It cannot assert what
    R5 adds, because its fake gate writes no log and names no failed test, so
    there is nothing an attributor could read.  This uses a real log and a
    decisive static result: one lane leaves as ``GATE_SUSPECT`` and the gate is
    not run a second time.
    """
    from saberops.failure_attribution import AttributionLane, StaticAttribution
    from saberops.merge_queue import (
        AttributionOutcome,
        BatchStatus,
        MemberStatus,
        MergeQueueError,
        accept_batch,
        batch_events,
        batch_members,
        get_batch,
    )

    repo, base, db, batch, members = _batch_fixture(tmp_path)
    calls = _fake_attributed_gate(
        monkeypatch, lambda _worktree, _index: (False, False)
    )
    cas_calls = _count_cas(monkeypatch)
    target_lane, target_run, target_sha = members[1]

    def attributor(
        *,
        repo: Path,
        base_sha: str,
        head_sha: str,
        gate_log: Path,
        lanes: Any,
    ) -> StaticAttribution:
        _ = (repo, base_sha, head_sha, gate_log, lanes)
        return StaticAttribution(
            decisive=AttributionLane(
                lane_id=target_lane,
                run_id=target_run,
                candidate_sha=target_sha,
            ),
            invoked=True,
        )

    result = accept_batch(db, batch.batch_id, attributor=attributor)

    assert result.accepted is False
    assert result.attribution is not None
    assert result.attribution.outcome is AttributionOutcome.ATTRIBUTED
    assert result.attribution.method == "static"
    assert result.attribution.gates_run == 0
    assert result.error is not None and target_run in result.error
    assert len(calls) == 1  # no bisection gate
    assert cas_calls == []
    assert GitManager.get_head_commit(repo) == base
    stored = get_batch(db, batch.batch_id)
    assert stored is not None
    assert stored.status == BatchStatus.GATE_FAILED
    statuses = {
        member.run_id: member.status for member in batch_members(db, batch.batch_id)
    }
    assert statuses[target_run] == MemberStatus.GATE_SUSPECT
    assert {status for run_id, status in statuses.items() if run_id != target_run} == {
        MemberStatus.STACKED
    }
    attributed = [
        event
        for event in batch_events(db, batch.batch_id)
        if event.kind == "batch_gate_attributed"
    ]
    assert len(attributed) == 1
    assert attributed[0].payload["method"] == "static"
    assert attributed[0].payload["attributed_run_ids"] == [target_run]

    # A dropped member changes membership, so the same batch cannot gate again;
    # the owner creates a new batch from the repaired lanes.
    with pytest.raises(MergeQueueError, match="GATE_SUSPECT"):
        accept_batch(db, batch.batch_id, attributor=attributor)


def test_batch_gate_infra_retries_once_then_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_batch_gate_failure_leaves_the_target_at_base``.

    It has one deterministic failure and no retry.  An ``INFRA`` result must be
    retried exactly once, and a retry that passes must continue to a normal
    landing instead of being reported as a lane failure.
    """
    from saberops.merge_queue import (
        BatchStatus,
        accept_batch,
        batch_events,
        get_batch,
    )

    repo, _base, db, batch, _members = _batch_fixture(tmp_path)
    calls = _fake_attributed_gate(
        monkeypatch,
        lambda _worktree, index: (index >= 1, index == 0),
    )
    cas_calls = _count_cas(monkeypatch)

    result = accept_batch(db, batch.batch_id)

    assert result.accepted is True, result.error
    assert len(calls) == 2
    assert cas_calls == [("refs/heads/main", batch.base_sha, batch.combined_sha)]
    stored = get_batch(db, batch.batch_id)
    assert stored is not None
    assert stored.status == BatchStatus.LANDED
    kinds = [event.kind for event in batch_events(db, batch.batch_id)]
    assert "batch_gate_retry" in kinds
    assert "batch_gate_infrastructure" not in kinds
    assert "batch_gate_attributed" not in kinds


def test_batch_gate_infra_is_retried_once_and_never_attributed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_batch_gate_failure_leaves_the_target_at_base``.

    It never produces an infrastructure result.  This repeats one twice: the
    engine retries once, stops, and must not blame or drop a lane even when an
    attributor is available.
    """
    from saberops.merge_queue import (
        AttributionOutcome,
        BatchStatus,
        MemberStatus,
        accept_batch,
        batch_events,
        batch_members,
        get_batch,
    )

    repo, base, db, batch, _members = _batch_fixture(tmp_path)
    calls = _fake_attributed_gate(
        monkeypatch, lambda _worktree, _index: (False, True)
    )
    cas_calls = _count_cas(monkeypatch)

    def exploding(**kwargs: Any) -> Any:
        raise AssertionError("an INFRA gate must never be attributed")

    result = accept_batch(db, batch.batch_id, attributor=exploding)

    assert result.accepted is False
    assert result.attribution is not None
    assert result.attribution.outcome is AttributionOutcome.INFRASTRUCTURE
    assert len(calls) == 2  # the first attempt plus exactly one retry
    assert cas_calls == []
    assert GitManager.get_head_commit(repo) == base
    stored = get_batch(db, batch.batch_id)
    assert stored is not None
    assert stored.status == BatchStatus.GATE_FAILED
    assert {member.status for member in batch_members(db, batch.batch_id)} == {
        MemberStatus.STACKED
    }
    kinds = [event.kind for event in batch_events(db, batch.batch_id)]
    assert kinds.count("batch_gate_retry") == 1
    assert "batch_gate_infrastructure" in kinds
    assert "batch_gate_attributed" not in kinds
    assert result.error is not None and "not attributed" in result.error


def test_batch_gate_pairwise_failure_reports_an_interaction_and_drops_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_batch_gate_failure_leaves_the_target_at_base``.

    That test asserts a bare failure with no attribution.  A pairwise failure
    needs three distinct gate verdicts (full stack, prefix one, prefix two), so
    extending the single-call fake would hide the bisection it must prove.
    """
    from saberops.failure_attribution import StaticAttribution
    from saberops.merge_queue import (
        AttributionOutcome,
        BatchStatus,
        MemberStatus,
        accept_batch,
        batch_events,
        batch_members,
        get_batch,
    )

    repo, base, db, batch, members = _batch_fixture(tmp_path)

    def decide(worktree: Path, _index: int) -> tuple[bool, bool]:
        pair = (worktree / "file0.txt").exists() and (worktree / "file1.txt").exists()
        return (not pair, False)

    calls = _fake_attributed_gate(monkeypatch, decide)
    cas_calls = _count_cas(monkeypatch)

    def inconclusive(**kwargs: Any) -> StaticAttribution:
        return StaticAttribution(invoked=True)

    result = accept_batch(db, batch.batch_id, attributor=inconclusive)

    assert result.accepted is False
    assert result.attribution is not None
    assert result.attribution.outcome is AttributionOutcome.INTERACTION
    assert result.attribution.gates_run == 2
    assert result.attribution.budget == 2
    assert len(calls) == 3  # full stack plus ceil(log2 3) = 2 prefix probes
    assert cas_calls == []
    assert GitManager.get_head_commit(repo) == base
    assert {member.status for member in batch_members(db, batch.batch_id)} == {
        MemberStatus.STACKED
    }
    stored = get_batch(db, batch.batch_id)
    assert stored is not None
    assert stored.status == BatchStatus.GATE_FAILED
    interactions = [
        event
        for event in batch_events(db, batch.batch_id)
        if event.kind == "batch_gate_interaction"
    ]
    assert len(interactions) == 1
    assert interactions[0].payload["named_run_ids"] == [
        members[0][1],
        members[1][1],
    ]
    assert result.attribution.dropped_run_ids == ()
    assert result.error is not None and "no member was dropped" in result.error


def test_batch_gate_bisection_names_a_single_offender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closest: ``test_batch_gate_failure_attributes_a_decisive_lane...``.

    That test proves the static path with zero extra gates.  This proves the
    bisection fallback can still name one lane (prefix one fails), which the
    static path cannot exercise.
    """
    from saberops.failure_attribution import StaticAttribution
    from saberops.merge_queue import (
        AttributionOutcome,
        BatchStatus,
        MemberStatus,
        accept_batch,
        batch_events,
        batch_members,
        get_batch,
    )

    repo, base, db, batch, members = _batch_fixture(tmp_path)
    offender_lane, offender_run, _sha = members[0]

    def decide(worktree: Path, _index: int) -> tuple[bool, bool]:
        return (not (worktree / "file0.txt").exists(), False)

    calls = _fake_attributed_gate(monkeypatch, decide)
    cas_calls = _count_cas(monkeypatch)

    def inconclusive(**kwargs: Any) -> StaticAttribution:
        return StaticAttribution(invoked=True)

    result = accept_batch(db, batch.batch_id, attributor=inconclusive)

    assert result.accepted is False
    assert result.attribution is not None
    assert result.attribution.outcome is AttributionOutcome.ATTRIBUTED
    assert result.attribution.method == "bisection"
    assert result.attribution.gates_run == 1
    assert result.attribution.budget == 2
    assert len(calls) == 2  # full stack plus one decisive prefix probe
    assert cas_calls == []
    assert GitManager.get_head_commit(repo) == base
    stored = get_batch(db, batch.batch_id)
    assert stored is not None
    assert stored.status == BatchStatus.GATE_FAILED
    statuses = {
        member.run_id: member.status for member in batch_members(db, batch.batch_id)
    }
    assert statuses[offender_run] == MemberStatus.GATE_SUSPECT
    attributed = [
        event
        for event in batch_events(db, batch.batch_id)
        if event.kind == "batch_gate_attributed"
    ]
    assert len(attributed) == 1
    assert attributed[0].payload["method"] == "bisection"
    assert attributed[0].payload["attributed_lanes"] == [offender_lane]
