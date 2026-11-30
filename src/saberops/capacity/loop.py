"""Scheduler loop, single-instance lease, and atomic dispatch.

Implements:
- Owner DB single-instance scheduler lease with transactional claim, renewal,
  expiry takeover, and fencing token.
- Scheduler tick: startup/periodic reconciliation of terminal runs, pure
  schedule() evaluation, probe dispatch, wait status updates, and atomic
  job dispatch with idempotent ledger reservations and rollback compensation.
- Scheduler loop runner with bounded polling, wake-event support, and --once mode.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from saberops.capacity.cost_model import CostState
from saberops.capacity.exclusions import parse_iso
from saberops.capacity.ledger import (
    PoolDraw,
    post_observation_charges,
    release,
    reserve,
    settle,
)
from saberops.capacity.probes import run_due_probes
from saberops.capacity.scheduler import (
    DispatchDecision,
    ProbeDecision,
    SchedulerDecision,
    WaitDecision,
    schedule,
)
from saberops.capacity.snapshot import effective_quota_states
from saberops.capacity.store import (
    ensure_tables as ensure_capacity_tables,
)
from saberops.capacity.store import (
    owner_connection,
)
from saberops.control_plane.plans import effective_pool_plans
from saberops.control_plane.policy import (
    ControlPlanePolicy,
    load_control_plane_policy,
)
from saberops.jobs import store
from saberops.jobs.models import (
    DISPATCH_WINDOW_LOST,
    LAUNCH_FAILED,
    Job,
    JobState,
    WaitingReason,
)
from saberops.jobs.service import (
    ReconcileChange,
    reconcile_jobs,
)
from saberops.jobs.store import (
    JobConflictError,
    JobNotFoundError,
    JobTransitionError,
)
from saberops.models import TERMINAL_RUN_STATUSES, RunStatus
from saberops.pause_work import pause_running_jobs
from saberops.routing_config import RoutingSnapshot, load_effective_routing
from saberops.runtime_gate import (
    maybe_send_digest,
    refresh_gate,
    register_lane_submit_gate,
    set_pause,
)

DEFAULT_LEASE_NAME = "scheduler"
DEFAULT_LEASE_TTL = 30.0
DEFAULT_TICK_INTERVAL = 2.0

#: Tick holds that clear from durable state or a live run alone.  The
#: continuous loop logs and keeps polling on these instead of exiting: a
#: dispatch-window residue becomes repairable as soon as its lease expiry and
#: grace bound pass, a live split-store run can finish on a later tick, and the
#: legacy-RUNNING hold clears when the run reaches a terminal status.
_RESUMABLE_HOLD_REASONS = frozenset(
    {"legacy_running_without_reservation", "running_run_status_unresolved"}
)

#: Run event carrying the exception that ended a failed launch.  The scheduler
#: reads it back on a later tick so the failed job names the real cause.
LAUNCH_FAILED_EVENT = "run_launch_failed"


def _utcnow(now: datetime | None) -> datetime:
    if now is not None:
        return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    return datetime.now(UTC)


_SCHEDULER_WAKE_EVENT = threading.Event()


def wake_scheduler() -> None:
    """Signal the scheduler loop to evaluate a tick immediately."""
    _SCHEDULER_WAKE_EVENT.set()


_STARTED_SCHEDULERS: dict[str, subprocess.Popen[Any]] = {}
_START_LOCK = threading.Lock()


def _scheduler_path(db: Any) -> Path:
    owner = getattr(db, "owner_db", db)
    return Path(owner.db_path).resolve()


def _holder_liveness(holder: str) -> Any:
    """Probe a scheduler holder's process identity, when one was recorded."""
    from saberops.ownership import Liveness, ProcessIdentity, probe_liveness

    if not holder.startswith("process:"):
        return Liveness.UNKNOWN
    try:
        identity = ProcessIdentity.from_json(holder[len("process:"):])
        return probe_liveness(identity)
    except (ValueError, TypeError, KeyError):
        return Liveness.UNKNOWN


def _holder_dead(holder: str) -> bool:
    """Prove death only for scheduler holders with a recorded process identity."""
    from saberops.ownership import Liveness

    return _holder_liveness(holder) is Liveness.DEAD


#: How long a live holder still counts after its lease timestamp lapses.
#: The loop renews every tick (about two seconds); this only bridges a
#: renewal or read that raced a status check, and a provably dead holder is
#: never counted.  Takeover uses the timestamp alone, so work is not blocked.
LEASE_RENEWAL_GRACE = 10.0


def scheduler_alive(db: Any) -> bool:
    """Report a running scheduler without mutating the store.

    A lease is authoritative while it is unexpired.  A lease whose timestamp
    has just lapsed still names a live holder within
    :data:`LEASE_RENEWAL_GRACE`; treating that moment as "not running" made
    ``orch scheduler status`` disagree with a scheduler the MCP turn-on had
    just started (and with ``orch scheduler start`` a moment later).
    """
    path = _scheduler_path(db)
    if not path.exists():
        return False
    try:
        with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1) as conn:
            row = conn.execute(
                "SELECT expires_at, holder_id FROM capacity_scheduler_lease WHERE lease_name = ?",
                (DEFAULT_LEASE_NAME,),
            ).fetchone()
        if row is None:
            return False
        expires = parse_iso(row[0]) if isinstance(row[0], str) else None
        holder = str(row[1])
        now = datetime.now(UTC)
        if expires is not None and expires > now:
            return not _holder_dead(holder)
        from saberops.ownership import Liveness

        if _holder_liveness(holder) is not Liveness.LIVE:
            return False
        return expires is None or (now - expires).total_seconds() <= LEASE_RENEWAL_GRACE
    except sqlite3.Error:
        return False


def scheduler_starting(db: Any) -> bool:
    """True while another process holds the scheduler's startup lock.

    ``saberops_on`` starts the detached helper under this lock; a status check
    that lands in that short window must say "starting" instead of claiming no
    scheduler exists.
    """
    lock_path = Path(str(_scheduler_path(db)) + ".scheduler.lock")
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)
                return False
    except OSError:
        return False


def scheduler_status_path(db: Any) -> Path:
    """The durable status file for this owner store's scheduler."""
    path = _scheduler_path(db)
    return path.with_name(path.name + ".scheduler-status.json")


def _read_status_file(db: Any) -> dict[str, Any]:
    path = scheduler_status_path(db)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_scheduler_status(
    db: Any,
    *,
    result: TickResult | None,
    now: datetime | None = None,
    holder_id: str | None = None,
    stopped: bool,
) -> None:
    """Record the scheduler's last tick and error; never raise into the loop."""
    moment = _utcnow(now)
    data = _read_status_file(db)
    if result is not None:
        data["last_tick_at"] = moment.isoformat()
        data["last_ran"] = result.ran
        data["last_outcome"] = "ok" if result.ran else (result.reason or "unknown")
        if result.ran:
            data["last_error"] = None
            data["last_error_at"] = None
        else:
            error = result.storage_infra_reason or result.reason or "unknown"
            data["last_error"] = error
            data["last_error_at"] = moment.isoformat()
            if result.legacy_running_jobs:
                data["last_error_jobs"] = list(result.legacy_running_jobs)
            elif result.unresolved_running_jobs:
                data["last_error_jobs"] = list(result.unresolved_running_jobs)
            else:
                data["last_error_jobs"] = []
    data["holder_id"] = holder_id
    data["pid"] = os.getpid()
    data["updated_at"] = moment.isoformat()
    if stopped:
        data["stopped_at"] = moment.isoformat()
        data["stop_reason"] = data.get("last_error")
    else:
        data["stopped_at"] = None
        data["stop_reason"] = None
    path = scheduler_status_path(db)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        logging.getLogger(__name__).exception("could not write scheduler status %s", path)
        tmp.unlink(missing_ok=True)


def read_scheduler_status(db: Any) -> dict[str, Any]:
    """Report liveness and the durable last tick/error of this store's scheduler."""
    data = {
        "running": scheduler_alive(db),
        "starting": scheduler_starting(db),
        "db": str(_scheduler_path(db)),
        "status_file": str(scheduler_status_path(db)),
        "last_tick_at": None,
        "last_outcome": None,
        "last_error": None,
        "last_error_at": None,
        "stopped_at": None,
        "stop_reason": None,
    }
    stored = _read_status_file(db)
    for key in (
        "holder_id",
        "pid",
        "last_tick_at",
        "last_ran",
        "last_outcome",
        "last_error",
        "last_error_at",
        "last_error_jobs",
        "stopped_at",
        "stop_reason",
    ):
        if key in stored:
            data[key] = stored[key]
    return data


def ensure_scheduler_running(db: Any, *, respect_disable: bool = True) -> bool:
    """Start one detached scheduler per owner store, returning whether we started it.

    ``respect_disable`` keeps the environment switch authoritative for every
    *automatic* start (an MCP turn-on, the web UI).  An explicit owner command
    (``orch scheduler start``) passes ``False``: the owner asked for it, and a
    silent no-op would be a lie.
    """
    if respect_disable and os.environ.get("SABEROPS_DISABLE_AUTO_SCHEDULER") == "1":
        return False
    path = _scheduler_path(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _START_LOCK:
        if scheduler_alive(db):
            return False
        lock = open(str(path) + ".scheduler.lock", "a+", encoding="utf-8")
        try:
            deadline = time.monotonic() + 5.0
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if scheduler_alive(db):
                        return False
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Scheduler startup lock held without a lease: {path}"
                        ) from None
                    time.sleep(0.05)
            env = dict(os.environ)
            source = str(Path(__file__).resolve().parents[2])
            env["PYTHONPATH"] = os.pathsep.join((source, env.get("PYTHONPATH", "")))
            with open(str(path) + ".scheduler.log", "ab", buffering=0) as log:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "saberops.cli", "scheduler", "run", "--db",
                     str(path), "--interval-seconds", "2"],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True, pass_fds=(lock.fileno(),), env=env,
                )
            _STARTED_SCHEDULERS[str(path)] = proc
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if scheduler_alive(db):
                    return True
                if proc.poll() is not None:
                    raise RuntimeError(
                        f"Scheduler exited with code {proc.returncode}; "
                        f"see {path}.scheduler.log"
                    )
                time.sleep(0.05)
            raise TimeoutError(f"Scheduler did not acquire its lease; see {path}.scheduler.log")
        finally:
            lock.close()


def stop_scheduler(db: Any) -> None:
    """Stop and reap a scheduler started by this process (useful for tests)."""
    proc = _STARTED_SCHEDULERS.pop(str(_scheduler_path(db)), None)
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def notify_scheduler_submission(db: Any) -> None:
    """Ensure a scheduler exists and prompt local loops; remote loops poll."""
    ensure_scheduler_running(db)
    wake_scheduler()



@dataclass(frozen=True)
class SchedulerLease:
    lease_name: str
    holder_id: str
    fencing_token: int
    acquired_at: str
    expires_at: str


@dataclass(frozen=True)
class TickResult:
    ran: bool
    reason: str | None = None
    reconciled_changes: tuple[ReconcileChange, ...] = ()
    dispatched: int = 0
    probed: int = 0
    waited: int = 0
    decisions: tuple[SchedulerDecision, ...] = ()
    # Crash recovery evidence for this tick.
    preemption_settled: int = 0
    preemption_pending: tuple[str, ...] = ()
    preemption_blocked: tuple[str, ...] = ()
    # Legacy-RUNNING hold diagnostics (owner-visible job ids).
    # ``legacy_running_jobs``: RUNNING jobs with no ``current_run_id`` or no
    # live RESERVED reservation row, held by
    # ``reason="legacy_running_without_reservation"``.
    # ``unresolved_running_jobs``: RUNNING jobs whose run is invisible to the
    # tick's status lookup (e.g. project-local run in another store), held by
    # ``reason="running_run_status_unresolved"`` instead of being failed as
    # RUN_MISSING.  Both are pure functions of durable state, so a repeated
    # tick reports the same diagnostics without any side effect.
    legacy_running_jobs: tuple[str, ...] = ()
    unresolved_running_jobs: tuple[str, ...] = ()
    #: RUNNING jobs repaired by dispatch-window recovery in this tick (job ids):
    #: their reserved capacity was released and each was requeued once, or
    #: failed with ``DISPATCH_WINDOW_LOST`` if it already lost a dispatch.
    dispatch_window_repaired: tuple[str, ...] = ()
    #: Typed storage/SQLite infrastructure reason for this tick.
    #: ``None`` when storage maintenance was not invoked or
    #: reported healthy.  A non-``None`` value is an INFRA park, never a code
    #: failure and never a pass.
    storage_infra_reason: str | None = None
    #: Plan lanes newly submitted this tick, as ``"<plan_id>:<lane_id>"``.
    plan_lanes_submitted: tuple[str, ...] = ()
    #: Jobs whose workers this tick stopped and parked (gate closed).
    paused_jobs: tuple[str, ...] = ()
    #: The pause reason id when ``reason == "paused"``.
    pause_reason: str | None = None
    #: Vendor CLIs whose version change is unverified; their providers
    #: received no new work this tick.
    vendor_unverified: tuple[str, ...] = ()


def acquire_lease(
    db: Any,
    holder_id: str,
    ttl_seconds: float = DEFAULT_LEASE_TTL,
    *,
    lease_name: str = DEFAULT_LEASE_NAME,
    now: datetime | None = None,
) -> SchedulerLease | None:
    """Attempt to acquire or renew the single-instance scheduler lease.

    Transactional claim using SQLite BEGIN IMMEDIATE in the owner DB:
    - If no lease exists: creates one with fencing_token = 1.
    - If held by the same holder_id: extends expires_at.
    - If expired: takes over the lease and increments fencing_token.
    - If held by another instance and not expired: returns None (denied).
    """
    ensure_capacity_tables(db)
    moment = _utcnow(now)
    now_iso = moment.isoformat()
    expires_iso = (moment + timedelta(seconds=ttl_seconds)).isoformat()
    clean_holder = str(holder_id).strip()
    if not clean_holder:
        raise ValueError("holder_id must be a non-empty string")

    with owner_connection(db) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return None
        row = conn.execute(
            "SELECT lease_name, holder_id, acquired_at, expires_at, fencing_token "
            "FROM capacity_scheduler_lease WHERE lease_name = ?",
            (lease_name,),
        ).fetchone()

        if row is None:
            # First acquisition
            fencing_token = 1
            try:
                conn.execute(
                    "INSERT INTO capacity_scheduler_lease "
                    "(lease_name, holder_id, acquired_at, expires_at, fencing_token) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (lease_name, clean_holder, now_iso, expires_iso, fencing_token),
                )
                conn.commit()
                return SchedulerLease(
                    lease_name=lease_name,
                    holder_id=clean_holder,
                    fencing_token=fencing_token,
                    acquired_at=now_iso,
                    expires_at=expires_iso,
                )
            except sqlite3.IntegrityError:
                conn.rollback()
                row = conn.execute(
                    "SELECT lease_name, holder_id, acquired_at, expires_at, fencing_token "
                    "FROM capacity_scheduler_lease WHERE lease_name = ?",
                    (lease_name,),
                ).fetchone()
                if row is None:
                    return None

        current_holder = str(row["holder_id"])
        current_token = int(row["fencing_token"])
        current_expires_raw = row["expires_at"]
        current_expires = (
            parse_iso(current_expires_raw)
            if isinstance(current_expires_raw, str)
            else None
        )
        is_expired = (current_expires is None or moment >= current_expires
                      or _holder_dead(current_holder))

        if current_holder == clean_holder:
            # Same holder: extend expiration
            conn.execute(
                "UPDATE capacity_scheduler_lease SET expires_at = ? "
                "WHERE lease_name = ? AND holder_id = ? AND fencing_token = ?",
                (expires_iso, lease_name, clean_holder, current_token),
            )
            conn.commit()
            return SchedulerLease(
                lease_name=lease_name,
                holder_id=clean_holder,
                fencing_token=current_token,
                acquired_at=str(row["acquired_at"]),
                expires_at=expires_iso,
            )

        if is_expired:
            # Lease expired: takeover by new holder with incremented fencing token
            new_token = current_token + 1
            cur = conn.execute(
                "UPDATE capacity_scheduler_lease SET holder_id = ?, acquired_at = ?, "
                "expires_at = ?, fencing_token = ? "
                "WHERE lease_name = ? AND fencing_token = ?",
                (clean_holder, now_iso, expires_iso, new_token, lease_name, current_token),
            )
            if (cur.rowcount or 0) > 0:
                conn.commit()
                return SchedulerLease(
                    lease_name=lease_name,
                    holder_id=clean_holder,
                    fencing_token=new_token,
                    acquired_at=now_iso,
                    expires_at=expires_iso,
                )

        # Held by another live holder
        return None


def renew_lease(
    db: Any,
    lease: SchedulerLease,
    ttl_seconds: float = DEFAULT_LEASE_TTL,
    *,
    now: datetime | None = None,
) -> SchedulerLease | None:
    """Heartbeat renewal of an active lease; returns None if lease was lost."""
    ensure_capacity_tables(db)
    moment = _utcnow(now)
    expires_iso = (moment + timedelta(seconds=ttl_seconds)).isoformat()

    with owner_connection(db) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return None
        cur = conn.execute(
            "UPDATE capacity_scheduler_lease SET expires_at = ? "
            "WHERE lease_name = ? AND holder_id = ? AND fencing_token = ?",
            (expires_iso, lease.lease_name, lease.holder_id, lease.fencing_token),
        )
        if (cur.rowcount or 0) > 0:
            conn.commit()
            return replace(lease, expires_at=expires_iso)
        return None


def release_lease(
    db: Any,
    lease: SchedulerLease,
    *,
    now: datetime | None = None,
) -> bool:
    """Release the lease on shutdown."""
    ensure_capacity_tables(db)
    with owner_connection(db) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return False
        cur = conn.execute(
            "DELETE FROM capacity_scheduler_lease "
            "WHERE lease_name = ? AND holder_id = ? AND fencing_token = ?",
            (lease.lease_name, lease.holder_id, lease.fencing_token),
        )
        conn.commit()
        return (cur.rowcount or 0) > 0


def check_lease(
    db: Any,
    lease: SchedulerLease,
    *,
    now: datetime | None = None,
) -> bool:
    """Verify that this lease is still valid in the owner DB."""
    ensure_capacity_tables(db)
    moment = _utcnow(now)
    with owner_connection(db) as conn:
        row = conn.execute(
            "SELECT holder_id, expires_at, fencing_token "
            "FROM capacity_scheduler_lease WHERE lease_name = ?",
            (lease.lease_name,),
        ).fetchone()
        if row is None:
            return False
        if str(row["holder_id"]) != lease.holder_id:
            return False
        if int(row["fencing_token"]) != lease.fencing_token:
            return False
        expires_raw = row["expires_at"]
        expires_dt = parse_iso(expires_raw) if isinstance(expires_raw, str) else None
        if expires_dt is None or moment >= expires_dt:
            return False
        return True


def _lease_still_valid(
    conn: sqlite3.Connection, lease: SchedulerLease, moment: datetime
) -> bool:
    """Verify *lease* against the lease row inside an open owner transaction.

    Used as the ``lease_guard`` for capacity settlement so a scheduler whose
    lease expired (or was taken over) between discovery and the write commits
    nothing.  Any missing/malformed row fails closed.
    """
    row = conn.execute(
        "SELECT holder_id, expires_at, fencing_token"
        " FROM capacity_scheduler_lease WHERE lease_name = ?",
        (lease.lease_name,),
    ).fetchone()
    if row is None:
        return False
    if str(row["holder_id"]) != lease.holder_id:
        return False
    if int(row["fencing_token"]) != lease.fencing_token:
        return False
    raw = row["expires_at"]
    expires = parse_iso(raw) if isinstance(raw, str) else None
    return expires is not None and moment < expires


def _lookup_run_status(db: Any, run_id: str) -> RunStatus | None:
    try:
        run = db.get_run(run_id)
        return run.status if run is not None else None
    except Exception:
        return None


def _recorded_launch_failure(db: Any, run_id: str) -> str | None:
    """The exception text of the run's newest failed launch, when recorded."""
    try:
        events = db.get_events_by_type(run_id, LAUNCH_FAILED_EVENT)
    except Exception:
        return None
    for event in reversed(events):
        payload = event.payload or {}
        reason = payload.get("reason")
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
    return None


def record_launch_failure(db: Any, run_id: str, error: BaseException | str) -> None:
    """Persist one failed launch's cause on its run; never raise into dispatch.

    The dispatch path passes the exception it caught; a detached owner that
    failed before it adopted its PENDING run passes the same text so the next
    scheduler tick can settle the run with the real cause instead of the
    generic "no live execution owner" fallback.
    """
    reason = (
        error if isinstance(error, str) else f"{type(error).__name__}: {error}"
    ).strip()
    # A launch error can carry a large provider payload; keep the durable
    # owner-visible reason bounded.
    reason = reason[:500]
    try:
        db.record_event(run_id, LAUNCH_FAILED_EVENT, payload={"reason": reason})
    except Exception:
        logging.getLogger(__name__).exception("could not record failed launch for %s", run_id)


def settle_failed_launch(
    db: Any, job: Job, *, now: datetime | None = None
) -> ReconcileChange | None:
    """Fail one PENDING run whose launch failed or whose owner is gone.

    A dispatch whose launch raised after writing the run row leaves the job
    RUNNING on a PENDING run.  The next tick reads the recorded launch failure
    (or proves the owner is gone) and terminalizes the run, fails the job with
    :data:`LAUNCH_FAILED`, and releases the reservation -- instead of holding
    the whole store on ``legacy_running_without_reservation``.

    Only a PENDING run is considered: a launch path claims ownership before it
    creates a process, so a PENDING run with no live owner cannot have a
    worker.  LIVE and UNKNOWN liveness are never acted on, and a
    cancellation-in-progress keeps its own terminal transition.
    """
    run_id = job.current_run_id
    if not run_id:
        return None
    try:
        run = db.get_run(run_id)
    except Exception:
        return None
    if run is None or run.status is not RunStatus.PENDING:
        return None
    from saberops.native_workers import native_run_marker

    if native_run_marker(db, run_id) is not None:
        # A native attempt is cooperative work, not a supervised launch.
        return None
    from saberops.ownership import ExecutionOwner, Liveness
    from saberops.supervisor import RunSupervisor

    try:
        owner, liveness = RunSupervisor(db=db).owner_evidence(run_id)
    except Exception:
        return None
    if liveness is not Liveness.DEAD:
        return None
    if owner is not None and owner.is_cancelling:
        return None
    detail = _recorded_launch_failure(db, run_id) or (
        "the launch never produced a live execution owner"
    )
    # A recorded cause often ends its own sentence ("... before running
    # orch."); never render a doubled period in the owner-visible summary.
    detail = detail.strip().rstrip(".")
    summary = (
        f"launch failed: {detail}. "
        "Owner action: fix the reported cause, then resubmit the job."
    )
    try:
        outcome = db.terminalize_run_fenced(
            run_id,
            owner_id=owner.owner_id if owner is not None else None,
            generation=owner.generation if owner is not None else None,
            status=RunStatus.FAILED,
            result_summary=summary,
            attempt_reason=f"launch failed: {detail}",
            expected_owner_states=(
                (owner.state,) if owner is not None else (ExecutionOwner.CLAIMED,)
            ),
            release_reason="launch_failed",
        )
    except (sqlite3.OperationalError, sqlite3.DatabaseError, ValueError, OSError):
        return None
    if outcome is None:
        # Ownership moved on, or the run became terminal, while we decided.
        return None
    release(db, run_id, now=now)
    try:
        updated = store.reconcile_transition(
            db,
            job.job_id,
            to=JobState.FAILED,
            failure_reason=LAUNCH_FAILED,
            now=now,
        )
    except (JobConflictError, JobTransitionError, JobNotFoundError):
        # A concurrent cancel/transition owns the row; never fight it.
        return None
    return ReconcileChange(
        job_id=job.job_id,
        run_id=run_id,
        to_state=JobState.FAILED,
        failure_reason=LAUNCH_FAILED,
        job=updated,
    )


#: How long after a dispatch (and after its lease expiry) a RUNNING job with no
#: run row may still be launching.  A residue younger than this is never
#: reconciled: its dispatching scheduler could still be inside the launch
#: window.
DISPATCH_WINDOW_GRACE_SECONDS = 15.0


def _store_path(db: Any) -> str | None:
    """Canonical path of the SQLite store *db* writes runs to, when known."""
    path = getattr(db, "db_path", None)
    if path is None:
        return None
    try:
        return str(Path(path).resolve())
    except OSError:  # pragma: no cover - defensive: unreadable path
        return str(path)


def _dispatch_context(db: Any, lease: SchedulerLease) -> dict[str, Any]:
    """Durable identity of one dispatch generation, stored on its event.

    Recorded beside ``run_id`` inside the same transaction as the QUEUED ->
    RUNNING compare-and-swap, so a later tick can tell *which* scheduler took
    the job and *where* it was about to write the run row.
    """
    return {
        "holder_id": lease.holder_id,
        "fencing_token": lease.fencing_token,
        "lease_expires_at": lease.expires_at,
        "run_store": _store_path(db),
    }


def _event_payload(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("payload_json")
    if not isinstance(raw, str):
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _run_row_absent(run_id: str, run_store: Any, db: Any) -> bool | None:
    """True only when the run row is *provably* absent from its store.

    ``False`` means the run row exists; ``None`` means the answer cannot be
    proven (unreadable store, unknown path) and the caller must not act.
    """
    current = _store_path(db)
    if not isinstance(run_store, str) or not run_store:
        try:
            return db.get_run(run_id) is None
        except Exception:
            return None
    if run_store == current:
        try:
            return db.get_run(run_id) is None
        except Exception:
            return None
    try:
        with sqlite3.connect(
            f"{Path(run_store).as_uri()}?mode=ro", uri=True, timeout=1
        ) as conn:
            row = conn.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone()
            return row is None
    except (sqlite3.Error, OSError, ValueError):
        return None


def reconcile_dispatch_window(
    db: Any,
    *,
    lease: SchedulerLease,
    running_jobs: Sequence[Job],
    unresolved_job_ids: Sequence[str],
    now: datetime | None = None,
) -> list[ReconcileChange]:
    """Repair jobs whose scheduler died between the dispatch CAS and its run.

    A scheduler that is killed after ``mark_dispatched`` (job RUNNING) but
    before the run row exists leaves a RUNNING job holding a RESERVED capacity
    row with nothing running.  Such a job is provable, never guessed:

    * the latest ``dispatched`` event must carry the dispatching lease identity
      (holder, fencing token, lease expiry) and the store the run was going to
      be written to;
    * the run row must be provably absent from that store;
    * that lease must be superseded (this tick holds a different generation)
      and both the dispatch and the recorded lease expiry must be older than
      :data:`DISPATCH_WINDOW_GRACE_SECONDS`.

    A dispatch without that record (an older engine, or a row inserted by hand)
    is never repaired: its dispatching scheduler is unknowable.  A job that
    already lost one dispatch this way is failed instead of requeued a second
    time, so a persistent fault cannot loop.  The caller releases the reserved
    capacity for every returned change.
    """
    if not unresolved_job_ids:
        return []
    moment = _utcnow(now)
    by_id = {job.job_id: job for job in running_jobs}
    changes: list[ReconcileChange] = []
    logger = logging.getLogger(__name__)
    for job_id in unresolved_job_ids:
        job = by_id.get(job_id)
        if job is None or not job.current_run_id:
            continue
        run_id = job.current_run_id
        try:
            events = store.list_events(db, job_id)
        except (sqlite3.OperationalError, sqlite3.DatabaseError):
            continue
        dispatched = next(
            (event for event in reversed(events) if event.get("kind") == "dispatched"),
            None,
        )
        if dispatched is None:
            continue
        payload = _event_payload(dispatched)
        if payload.get("run_id") != run_id:
            continue
        context = payload.get("dispatch")
        if not isinstance(context, dict):
            # A pre-fix dispatch: the dispatching scheduler is unknowable.
            continue
        holder = context.get("holder_id")
        token = context.get("fencing_token")
        dispatched_at = parse_iso(str(dispatched.get("at") or ""))
        recorded_expires = parse_iso(str(context.get("lease_expires_at") or ""))
        if (
            not isinstance(holder, str)
            or not holder
            or isinstance(token, bool)
            or not isinstance(token, int)
            or dispatched_at is None
            or recorded_expires is None
        ):
            continue
        if holder == lease.holder_id and token == lease.fencing_token:
            # This scheduler generation took the job: it is launching it, or
            # the in-tick compensation path already handled the failure.
            continue
        if dispatched_at >= recorded_expires:
            # Inconsistent record (an unleased or already-expired dispatch).
            continue
        bound = max(dispatched_at, recorded_expires) + timedelta(
            seconds=DISPATCH_WINDOW_GRACE_SECONDS
        )
        if moment < bound:
            continue
        if _run_row_absent(run_id, context.get("run_store"), db) is not True:
            continue
        already_requeued = any(
            event.get("kind") == "requeued"
            and _event_payload(event).get("waiting_reason")
            == WaitingReason.DISPATCH_WINDOW_LOST.value
            for event in events
        )
        try:
            if already_requeued:
                updated = store.reconcile_transition(
                    db,
                    job_id,
                    to=JobState.FAILED,
                    failure_reason=DISPATCH_WINDOW_LOST,
                    now=moment,
                )
            else:
                updated = store.requeue_exact(
                    db,
                    job_id,
                    WaitingReason.DISPATCH_WINDOW_LOST,
                    expected_run_id=run_id,
                    expected_preemptions=job.preemptions,
                    now=moment,
                )
        except (JobConflictError, JobTransitionError, JobNotFoundError):
            # A concurrent cancel/transition owns the row; never fight it.
            continue
        logger.warning(
            "dispatch window lost: job %s run %s -> %s (%s)",
            job_id,
            run_id,
            updated.state.value,
            DISPATCH_WINDOW_LOST,
        )
        changes.append(
            ReconcileChange(
                job_id=job_id,
                run_id=run_id,
                to_state=updated.state,
                failure_reason=(
                    DISPATCH_WINDOW_LOST if updated.state is JobState.FAILED else None
                ),
                job=updated,
            )
        )
    return changes


def _load_all_cost_states(db: Any) -> dict[tuple[str, str, str, str], CostState]:
    ensure_capacity_tables(db)
    out: dict[tuple[str, str, str, str], CostState] = {}
    with owner_connection(db) as conn:
        rows = conn.execute(
            "SELECT route, pool_id, window_id, size_bucket, samples, ewma_pct "
            "FROM capacity_cost_model"
        ).fetchall()
        for r in rows:
            route = str(r["route"])
            pool_id = str(r["pool_id"])
            window_id = str(r["window_id"])
            size_bucket = str(r["size_bucket"])
            samples = int(r["samples"])
            ewma = float(r["ewma_pct"]) if r["ewma_pct"] is not None else None
            out[(route, pool_id, window_id, size_bucket)] = CostState(
                samples=samples, ewma_pct=ewma
            )
    return out


def _default_run_launcher(
    db: Any, job: Job, decision: DispatchDecision, run_id: str, memory_lease: Any = None
) -> Any:
    from saberops.config import freeze_owner_binding_registry_payload
    from saberops.control_plane import freeze_control_plane_policy
    from saberops.jobs.dependencies import dispatch_base_sha
    from saberops.jobs.service import job_dispatch_spec
    from saberops.models import Run
    from saberops.owner_mode import load_owner_mode_settings
    from saberops.preemption import prepare_resume
    from saberops.provenance import mint_run_provenance
    from saberops.routing_config import snapshot_references_exact_bindings, snapshot_to_payload
    from saberops.run_creation import resolve_effective_run_config
    from saberops.supervisor import RunSupervisor

    spec = job_dispatch_spec(job)
    # A dependant starts from the revision its accepted dependencies
    # landed, not the base recorded when it was submitted.
    run_base_sha = dispatch_base_sha(db, job)
    cand = decision.candidate
    effort_value: str | None = spec.effort.value if spec.effort is not None else None
    if spec.effort is not None and cand.binding_id:
        from saberops.control_plane.binding_store import load_owner_bindings
        from saberops.models import ReasoningEffort

        requested_effort = ReasoningEffort(spec.effort.value.upper())
        owner_bindings = load_owner_bindings()
        binding = owner_bindings.registry.get(cand.binding_id)
        if binding is not None and not binding.supports_effort(requested_effort):
            raise ValueError(
                f"EFFORT_UNSUPPORTED: binding {cand.binding_id!r} does not support "
                f"requested effort {spec.effort.value!r}"
            )
    req = replace(
        spec.request,
        provider_override=cand.provider,
        model_override=cand.model,
        effort=effort_value,
    )
    config = resolve_effective_run_config(req)
    snapshot = load_effective_routing()
    if config.worker_binding_registry is None and snapshot_references_exact_bindings(snapshot):
        config = replace(config, worker_binding_registry=freeze_owner_binding_registry_payload())
    supervisor = RunSupervisor(db=db, memory_lease=memory_lease)
    frozen_policy = freeze_control_plane_policy(
        load_control_plane_policy(),
        required_capabilities=config.required_capabilities,
        reserve_override=config.reserve_override,
        host_access=load_owner_mode_settings().host_access.value,
    )
    provenance = mint_run_provenance(config.target_repo, config.task)
    created_at = datetime.now(UTC).isoformat()

    run = Run(
        id=run_id,
        task=config.task,
        target_repo=config.target_repo,
        base_commit=run_base_sha,
        tier=config.initial_tier,
        training_allowed=config.training_allowed,
        gate_command=config.gate_command,
        status=RunStatus.PENDING,
        created_at=created_at,
        config_json=json.dumps(config.as_dict()),
        routing_snapshot_json=json.dumps(snapshot_to_payload(snapshot, created_at)),
        control_plane_snapshot_json=frozen_policy.as_json(),
        control_plane_snapshot_digest=frozen_policy.digest,
        project_id=provenance.project_id,
        project_identity_json=provenance.identity.to_json(),
        objective_id=provenance.objective_id,
        job_id=job.job_id,
    )
    db.create_run(run)
    # Durable resume wiring -- and ONLY resume wiring:
    # when the dispatched job carries a verified preemption capsule, stage
    # the checkpoint plus capsule into the new run through its ordinary
    # worker-checkpoint channel.  The new run is still anchored at the
    # original job base and still passes the full posture / quota /
    # readiness / lease / concurrency guard at (and inside) this dispatch;
    # a malformed resume stages nothing and the run launches fresh, with a
    # ``resume_skipped`` event recording the exact cause.  Admission,
    # ledger, pool scheduler, and capacity safety invariants are untouched.
    if job.resume_from is not None:
        prepare_resume(db, job=job, new_run_id=run_id, repo_path=job.repo)
    if not supervisor.ensure_running(run_id, config):
        raise RuntimeError(f"Failed to start execution owner for {run_id}")
    return run_id


def _scout_routes_for(jobs: Sequence[Job]) -> dict[str, str] | None:
    """Per-job scout route from each project's setting (never raises)."""
    from saberops.jobs.models import JobKind
    from saberops.scout_routing import load_scout_route

    routes: dict[str, str] = {}
    by_repo: dict[str, str] = {}
    for job in jobs:
        if job.kind is not JobKind.SCOUT:
            continue
        repo = str(job.repo)
        if repo not in by_repo:
            by_repo[repo] = load_scout_route(repo)
        routes[job.job_id] = by_repo[repo]
    return routes or None


def _notification_ledger(db: Any) -> Path:
    """The durable once-per-key desktop notice ledger for this owner store."""
    owner_db = getattr(db, "owner_db", db)
    path = Path(owner_db.db_path)
    return path.with_name(path.name + ".notifications.sqlite3")


def _notify_away(db: Any, key: str, title: str, body: str) -> None:
    """Send one away notice without ever failing the scheduler tick."""
    try:
        from saberops.notifications import notify_once

        notify_once(_notification_ledger(db), key, title, body)
    except Exception:
        logging.getLogger(__name__).exception("away notification failed")


def scheduler_tick(
    db: Any,
    lease: SchedulerLease,
    *,
    now: datetime | None = None,
    run_launcher: Callable[[Job, DispatchDecision, str], Any] | None = None,
    run_status: Callable[[str], RunStatus | None] | None = None,
    probes: dict[str, Any] | None = None,
    policy: ControlPlanePolicy | None = None,
    routes: RoutingSnapshot | None = None,
    global_slot_limit: int | None = None,
    max_concurrent_override: int | None = None,
    background_min_pace: float = 4.0,
    clock_fn: Callable[[], datetime] | None = None,
    readiness_service: Any = None,
    launch_guard: Callable[[], str | None] | None = None,
) -> TickResult:
    """Execute one complete scheduler tick.

    0. Fail-closed RUNNING accounting: refuse the whole tick when
       any RUNNING job has no trustworthy capacity reservation, or when the
       owner status lookup cannot see a RUNNING job's run (a project-local
       run in a distinct store).  Zero schedule/dispatch/CAS/provider calls.
    1. Verify scheduler lease.
    2. Reconcile terminal runs and settle/release their reservations.
    3. Query queued/running jobs and system state.
    4. Call pure schedule().
    5. Execute probe decisions (forced probes).
    6. Apply wait decisions (set_waiting on jobs).
    7. Execute dispatch decisions atomically:
       - Verify lease
       - CAS mark_dispatched (QUEUED -> RUNNING)
       - Idempotent reservation in capacity ledger
       - Verify lease
       - Invoke run_launcher
       - On error or lost lease: compensate by requeueing and releasing reservation.

    ``launch_guard`` is consulted BEFORE any dispatch,
    reservation or claim transition.  When it returns a typed reason the whole
    tick parks with zero side effects -- no job leaves QUEUED, no ledger row is
    booked and no launcher runs.  The fixed floor is the current guard; adaptive
    admission stays inactive.
    """
    moment = _utcnow(now)

    def _current_moment() -> datetime:
        if clock_fn is not None:
            return clock_fn()
        return _utcnow(None)

    if not check_lease(db, lease, now=_current_moment()):
        return TickResult(ran=False, reason="lost_lease")

    from saberops.notifications import deliver_pending

    try:
        deliver_pending(db)
    except (OSError, sqlite3.Error, ValueError):
        logging.getLogger(__name__).exception("desktop notification scan failed")

    # Away mode is the only place the unattended decision policy acts.
    # The mode document is read once per tick; a corrupt document fails the
    # whole tick closed instead of silently treating away as attended.
    away_active = False
    away_journal: Any = None
    try:
        from saberops.owner_mode import OwnerMode, load_effective_owner_mode

        away_active = load_effective_owner_mode(now=moment) is OwnerMode.AWAY
    except Exception:
        logging.getLogger(__name__).exception("owner mode unavailable; refusing dispatch")
        return TickResult(ran=False, reason="owner_mode_unreadable")
    if away_active:
        from saberops import away as away_module

        away_journal = away_module.AwayJournal()

    if launch_guard is not None:
        guard_reason = launch_guard()
        if guard_reason is not None:
            return TickResult(
                ran=False, reason="storage_infra", storage_infra_reason=guard_reason
            )

    # Optional owner concurrency ceilings (ADR-0118).  The ledger is read once
    # per tick so a CLI change applies on the next tick.  Unset is the default
    # and leaves memory-based admission exactly as it was.  A corrupt or
    # tampered ledger fails the tick closed instead of silently dropping the
    # owner's ceilings.
    from saberops.config import ConfigError, current_workflow_settings, owner_config_ledger

    try:
        workflow_settings = current_workflow_settings(owner_config_ledger())
    except ConfigError:
        logging.getLogger(__name__).exception(
            "owner workflow settings unreadable; refusing dispatch"
        )
        return TickResult(ran=False, reason="config_unreadable")
    task_ceiling = workflow_settings.max_concurrent_tasks
    project_ceiling = workflow_settings.max_worker_sessions_per_project

    status_fn = run_status or (lambda r_id: _lookup_run_status(db, r_id))
    # One status snapshot per tick: the fail-closed RUNNING guard, the RUNNING
    # reconciler and the preemption reconciler all ask about the same runs,
    # so share a single memoized owner lookup instead of repeating the read
    # once per caller.
    status_cache: dict[str, RunStatus | None] = {}

    def tick_status(run_id: str) -> RunStatus | None:
        if run_id not in status_cache:
            status_cache[run_id] = status_fn(run_id)
        return status_cache[run_id]

    # 0. Fail-closed RUNNING accounting (legacy reservations).
    #
    # Per-pool occupancy and outstanding debt are derived from RESERVED
    # ``capacity_reservations`` rows.  A legacy/upgraded job persisted in
    # RUNNING state with no reservation row (or no ``current_run_id``) would
    # therefore read as ZERO occupancy and ZERO debt, so the per-pool guard in
    # ``admit()`` could over-admit and the red-line check could pass on an
    # already-drained pool while the global ceiling alone still held.  A
    # successful read that returns no rows is NOT proof the pool is free.
    #
    # Before anything is reconciled, scheduled, or dispatched we require EVERY
    # RUNNING job to hold a live ``RESERVED`` row.  Any job that does not
    # holds the whole tick (zero reconcile side effects, zero dispatch, zero
    # CAS, zero provider calls) with an owner-visible diagnostic.  We never
    # backfill a reservation or auto-promote the job: an owner-approved
    # promotion rule is a separate decision.
    #
    # A persisted RUNNING row whose ``current_run_id`` is NULL or empty cannot
    # be represented by the ``Job`` model (``__post_init__`` rejects RUNNING
    # without a run id), so ``store.list_jobs_raw`` below would abort the whole
    # tick with a ``ValueError`` instead of surfacing the clean hold.  The
    # ``jobs.current_run_id`` column is nullable and legacy/upgraded owner DBs
    # can really contain such rows, so read that raw persisted state with one
    # deterministic, schema-safe owner SELECT BEFORE materialising any ``Job``.
    # ``ensure_tables`` is idempotent, so a fresh empty owner DB is initialised
    # here (an absent table is never read as legacy occupancy) and a genuine
    # read error still fails closed as ``ledger_read_error``.
    owner_store = getattr(db, "owner_db", db)
    try:
        store.ensure_tables(db)
        with owner_store._get_connection() as conn:
            null_run_rows = conn.execute(
                "SELECT job_id FROM jobs WHERE state = ?"
                " AND (current_run_id IS NULL OR current_run_id = '')",
                (JobState.RUNNING.value,),
            ).fetchall()
    except (sqlite3.OperationalError, sqlite3.DatabaseError):
        return TickResult(ran=False, reason="ledger_read_error")
    if null_run_rows:
        return TickResult(
            ran=False,
            reason="legacy_running_without_reservation",
            legacy_running_jobs=tuple(str(row["job_id"]) for row in null_run_rows),
        )

    try:
        running_snapshot, _ = store.list_jobs_tolerant(
            db, state=JobState.RUNNING, limit=100_000
        )
    except (sqlite3.OperationalError, sqlite3.DatabaseError):
        return TickResult(ran=False, reason="ledger_read_error")
    from saberops.native_workers import native_run_marker

    reserved_run_ids: set[str] = set()
    if running_snapshot:
        try:
            with owner_store._get_connection() as conn:
                reserved_rows = conn.execute(
                    "SELECT DISTINCT run_id FROM capacity_reservations"
                    " WHERE state = 'RESERVED'"
                ).fetchall()
        except (sqlite3.OperationalError, sqlite3.DatabaseError):
            return TickResult(ran=False, reason="ledger_read_error")
        reserved_run_ids = {str(row["run_id"]) for row in reserved_rows}

    legacy_running_jobs: list[str] = []
    unresolved_running_jobs: list[str] = []
    launch_failed_changes: list[ReconcileChange] = []
    for running_job in running_snapshot:
        run_id = running_job.current_run_id
        if run_id and native_run_marker(db, run_id) is not None:
            # A native attempt is not a capacity reservation.  It is
            # cooperative work labelled quota unknown, so it must not park the
            # whole store as a legacy RUNNING job without a reservation.
            continue
        if run_id and run_status is None and tick_status(run_id) is RunStatus.PENDING:
            # A launch that failed after writing its run row leaves exactly
            # this shape.  Settle it with the launch reason instead of letting
            # it hold or stop the scheduler; an unprovable or live owner keeps
            # the existing hold/reconcile path.
            settled = settle_failed_launch(db, running_job, now=moment)
            if settled is not None:
                status_cache[run_id] = RunStatus.FAILED
                launch_failed_changes.append(settled)
                continue
        if not run_id or run_id not in reserved_run_ids:
            if run_id and tick_status(run_id) in TERMINAL_RUN_STATUSES:
                # A terminal run holds no capacity.  Its job is a reconciliation
                # gap (a resumed successor run never reserved capacity), not a
                # live occupancy: let the tick's reconciliation advance it and
                # dispatch other work (H47, ADR-0105).
                continue
            legacy_running_jobs.append(running_job.job_id)
            continue
        if tick_status(run_id) is None:
            # The tick's status lookup cannot see this run.  ``reconcile_jobs``
            # would read that as RUN_MISSING, mark the job FAILED and (through
            # the reconciler above) release a reservation that may still belong
            # to a live project-local run held in a different store.  An
            # unknown run is never proof the run is gone, so hold instead and
            # retain the job and its reservation for owner resolution --
            # unless the dispatch itself is proven abandoned below.
            unresolved_running_jobs.append(running_job.job_id)

    if legacy_running_jobs:
        return TickResult(
            ran=False,
            reason="legacy_running_without_reservation",
            legacy_running_jobs=tuple(legacy_running_jobs),
            reconciled_changes=tuple(launch_failed_changes),
        )

    # 0b. Dispatch-window recovery (ADR-0011 §2.2).  A scheduler killed between
    # the dispatch CAS and its run row leaves a RUNNING job with a RESERVED
    # capacity row and no run.  When that dispatch is proven abandoned from
    # durable records (dispatcher lease identity, superseded generation, run
    # row absent from the recorded store, older than the grace bound) the job
    # is released and requeued once -- or failed with a reason if it already
    # lost a dispatch this way.  An unprovable row still holds the tick as
    # before, but never silently: the continuous loop keeps running on this
    # hold reason instead of exiting.
    dispatch_window_changes: tuple[ReconcileChange, ...] = ()
    if unresolved_running_jobs:
        try:
            dispatch_window_changes = tuple(
                reconcile_dispatch_window(
                    db,
                    lease=lease,
                    running_jobs=running_snapshot,
                    unresolved_job_ids=unresolved_running_jobs,
                    now=moment,
                )
            )
        except (sqlite3.OperationalError, sqlite3.DatabaseError):
            return TickResult(ran=False, reason="ledger_read_error")
        repaired = {change.job_id for change in dispatch_window_changes}
        for change in dispatch_window_changes:
            if change.to_state in (JobState.FAILED, JobState.QUEUED):
                release(db, change.run_id, now=moment)
        unresolved_running_jobs = [
            job_id for job_id in unresolved_running_jobs if job_id not in repaired
        ]

    if unresolved_running_jobs:
        return TickResult(
            ran=False,
            reason="running_run_status_unresolved",
            unresolved_running_jobs=tuple(unresolved_running_jobs),
            dispatch_window_repaired=tuple(
                change.job_id for change in dispatch_window_changes
            ),
        )

    # Reconcile execution owners before projecting terminal runs into jobs.
    # The supervisor fences the owner generation and refuses to orphan while a
    # worker may still be alive. Worktrees and attempts are retained.
    #
    # The work gate is evaluated first.  When it is closed, every running
    # worker is stopped at a safe point (PREEMPTED + checkpoint + resume
    # capsule) before this reconciliation can mistake its dead owner for an
    # abandoned run.  A run the engine already parked is never reconciled
    # again while it is paused.
    register_lane_submit_gate()
    work_gate = refresh_gate(db)
    if work_gate.closed:
        parked = pause_running_jobs(
            db, reason=work_gate.reason or "unknown", detail=work_gate.detail
        )
        if parked:
            work_gate = set_pause(
                work_gate.reason or "unknown",
                work_gate.detail,
                by="engine",
                paused_jobs=tuple(parked),
            )
    paused_run_ids = set(work_gate.paused_runs)

    if run_status is None:
        from saberops.supervisor import RunSupervisor

        supervisor = RunSupervisor(db=db)
        for running_job in running_snapshot:
            run_id = running_job.current_run_id
            if run_id and run_id not in paused_run_ids and tick_status(run_id) in (
                RunStatus.PENDING,
                RunStatus.RUNNING,
            ):
                try:
                    supervisor.reconcile(run_id, orphan_recoverable=True)
                except ValueError:
                    # Unresolvable provenance remains an owner-visible hold.
                    continue
                status_cache.pop(run_id, None)

    # 1. Startup and periodic reconciliation.  Failed-launch settlements are
    # part of the same evidence list so their release/away accounting runs in
    # the ordinary branch below.
    changes = [*launch_failed_changes, *reconcile_jobs(db, run_status=tick_status, now=moment)]
    try:
        deliver_pending(db)
    except (OSError, sqlite3.Error, ValueError):
        logging.getLogger(__name__).exception("desktop notification scan failed")
    for ch in changes:
        if ch.to_state in (JobState.SUCCEEDED, JobState.FAILED) and away_active:
            # The durable three-consecutive-failure breaker folds every
            # finished away task, so a killed scheduler resumes with the same
            # count and a halt is never lost with the process.
            from saberops import away as away_module

            outcome = away_module.record_job_outcome(
                project_id=away_module.project_scope_id(ch.job.repo),
                task_id=ch.job_id,
                passed=ch.to_state == JobState.SUCCEEDED,
                journal=away_journal,
            )
            if outcome.get("kind") == "outcome" and outcome.get("progress", {}).get("halted"):
                _notify_away(
                    db,
                    f"away-halt:{away_module.project_scope_id(ch.job.repo)}",
                    "SaberOps halted away work",
                    "Three consecutive task failures open the away circuit breaker. "
                    "Only the owner clears it with `orch away reset-breaker`.",
                )
        if ch.to_state == JobState.SUCCEEDED:
            settle(db, ch.run_id, total_tokens=None, now=moment)
        elif ch.to_state in (JobState.FAILED, JobState.CANCELLED):
            release(db, ch.run_id, now=moment)
        elif ch.to_state == JobState.QUEUED:
            # A completed preemption requeue. The old
            # run is conclusively terminal (PREEMPTED), so its reservation
            # is released exactly once here; release is idempotent, so this
            # is also safe when the coordinator already released it.
            release(db, ch.run_id, now=moment)

    # 1b. crash recovery. This is the restart entry
    # point for two gaps that the RUNNING-only job reconciliation above cannot
    # see:
    # * a job already requeued (QUEUED / terminal / re-dispatched) still owes
    #   its OLD run's RESERVED capacity; the debt is discovered from durable
    #   owner storage, not from job state.
    # * a run interrupted between its durable decision and terminalization;
    #   the supervisor finishes it BEFORE generic orphaning, only for a
    #   provably dead owner + quiescent worker.
    # It never decides a route, calls a provider, or frees capacity on an
    # unverified receipt, and it is fully idempotent across restarts.
    from saberops.jobs.service import reconcile_preemptions
    from saberops.supervisor import RunSupervisor

    def _preempt_lease_guard(conn: sqlite3.Connection) -> bool:
        return _lease_still_valid(conn, lease, _current_moment())

    def _preempt_recover(run_id: str) -> Any:
        return RunSupervisor(db=db).reconcile(run_id)

    try:
        preempt_recon = reconcile_preemptions(
            db,
            run_status=tick_status,
            recover=_preempt_recover,
            lease_guard=_preempt_lease_guard,
            now=moment,
        )
    except (sqlite3.OperationalError, sqlite3.DatabaseError):
        return TickResult(ran=False, reason="ledger_read_error")
    except Exception:
        preempt_recon = None

    # 1c. Plan lanes. Submit every eligible lane of each active plan
    # BEFORE the queue is read, so a lane that becomes ready in this tick can
    # also dispatch in it.  Submission goes through the single gated function
    # in ``plan_runner`` (the pause seam); a no-planning-session or pause
    # submits nothing.  A malformed plan is a plan-level failure and must never
    # stop unrelated jobs, so the reconciler records it and returns.
    plan_lanes_submitted: tuple[str, ...] = ()
    try:
        from saberops.plan_runner import reconcile_plan_lanes

        plan_results = reconcile_plan_lanes(db, now=moment)
    except Exception:
        logging.getLogger(__name__).exception("plan lane reconciliation failed")
        plan_results = ()
    plan_lanes_submitted = tuple(
        f"{result.plan_id}:{lane_id}"
        for result in plan_results
        for lane_id in result.submitted
    )

    # 1d. Rendered plan state. The tick is the single writer of the
    # canonical ``STATE.md``: it rewrites atomically only when the projection
    # digest changed.  A broken plan or an unwritable state directory must
    # never stop unrelated jobs.
    try:
        from saberops.plan_state import render_active_plan_states

        render_active_plan_states(db, now=moment)
    except Exception:
        logging.getLogger(__name__).exception("plan state rendering failed")

    # 1e. Plan-level notices. Complete, stalled and (away/critical-only)
    # waiting-for-owner notices are derived from the same projection as
    # STATE.md and keyed once, so repeated ticks never repeat a notice.  They
    # run before the pause return because a notice starts no work.
    try:
        from saberops.plan_state import deliver_plan_notices

        deliver_plan_notices(db, now=moment)
    except Exception:
        logging.getLogger(__name__).exception("plan notice delivery failed")

    # A closed gate starts nothing.  Running workers were already stopped
    # and parked above; terminal reconciliation, capacity settlement and
    # notices keep running so the store stays truthful.  The tick keeps
    # returning "paused" so the continuous loop keeps evaluating the gate
    # instead of exiting, and nothing dispatches until an explicit resume.
    if work_gate.closed:
        return TickResult(
            ran=True,
            reason="paused",
            pause_reason=work_gate.reason,
            paused_jobs=work_gate.paused_jobs,
            reconciled_changes=tuple(changes),
            preemption_settled=(
                preempt_recon.settlement.released if preempt_recon is not None else 0
            ),
            plan_lanes_submitted=plan_lanes_submitted,
        )
    maybe_send_digest(db, work_gate, now=moment)

    # 2. Collect scheduling inputs
    queued_jobs, _ = store.list_jobs_tolerant(db, state=JobState.QUEUED, limit=100_000)
    running_jobs, _ = store.list_jobs_tolerant(db, state=JobState.RUNNING, limit=100_000)
    # Resolve dependency gating from durable records before any routing
    # work.  A dependency is satisfied only by an accepted candidate, never by
    # "its run completed earlier".
    from saberops.jobs.dependencies import dependency_blockers

    blockers = dependency_blockers(db, queued_jobs)
    effective_routes = routes or load_effective_routing()
    effective_pol = policy or load_control_plane_policy()

    # Respect explicit owner and caller caps, but do not impose a default
    # job-count ceiling: the memory ledger controls host admission.
    try:
        limits = [v for v in (effective_pol.max_global_concurrent,
                              max_concurrent_override, global_slot_limit) if v is not None]
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 1 for v in limits):
            raise ValueError("invalid concurrency limit")
        effective_global_limit = min(limits) if limits else None
    except ValueError:
        # Invalid override / injected limit / config fails closed: no
        # dispatch this tick, never "unlimited".
        return TickResult(ran=False, reason="invalid_global_concurrency")

    quotas = effective_quota_states(db, now=moment)
    cost_states = _load_all_cost_states(db)
    try:
        charges = post_observation_charges(db, now=moment)
    except (sqlite3.OperationalError, sqlite3.DatabaseError):
        return TickResult(ran=False, reason="ledger_read_error")

    # Derive real running counts per pool from running jobs.
    # Fail closed: per-pool occupancy is authoritative owner-DB state.
    # If the reservation scan for any RUNNING job cannot be read, the pool
    # occupancy is UNKNOWN, never zero — a partially counted map must never
    # reach admission (requires a free pool slot as well as a free
    # global slot). Abort the tick with zero dispatches; do not silently skip a
    # failed job. Only targeted DB read errors are absorbed here; unrelated
    # programming errors are not hidden.
    running_counts: dict[str, int] = {}
    for rj in running_jobs:
        if not rj.current_run_id:
            continue
        try:
            owner = getattr(db, "owner_db", db)
            with owner._get_connection() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT pool_id FROM capacity_reservations"
                    " WHERE run_id = ? AND state = 'RESERVED'",
                    (rj.current_run_id,),
                ).fetchall()
        except (sqlite3.OperationalError, sqlite3.DatabaseError):
            return TickResult(ran=False, reason="ledger_read_error")
        for r in rows:
            p = str(r["pool_id"])
            running_counts[p] = running_counts.get(p, 0) + 1

    # Snapshot readiness/executable availability per provider
    readiness_map: dict[str, Any] = {}
    if readiness_service is not None:
        try:
            for role_name in ("build",):
                try:
                    for grp in effective_routes.groups_for(role_name):
                        for c in grp:
                            if c.provider not in readiness_map:
                                readiness_map[c.provider] = readiness_service.admission_for(
                                    provider=c.provider
                                )
                except Exception:
                    pass
        except Exception:
            pass

    # A vendor CLI whose version change is unverified (or whose repair is
    # outstanding) receives no new work.  Detection runs here; the expensive
    # allowlisted help capture and the one smoke prompt run under the single
    # check claim in a detached process.
    blocked_vendors: dict[str, str] = {}
    try:
        from saberops import vendor_health

        vendor_health.maybe_check(db, now=moment)
        blocked_vendors = vendor_health.blocked_providers(db)
    except Exception:
        logging.getLogger(__name__).exception("vendor CLI health step failed; dispatch continues")

    # 3. Pure deterministic schedule evaluation
    decisions = schedule(
        now=moment,
        queued=queued_jobs,
        running=running_jobs,
        routing_snapshot=effective_routes,
        policy=effective_pol,
        quota_states=quotas,
        cost_states=cost_states,
        running_counts=running_counts,
        reservations=charges,
        global_slot_limit=effective_global_limit,
        max_concurrent_tasks=task_ceiling,
        max_worker_sessions_per_project=project_ceiling,
        background_min_pace=background_min_pace,
        readiness_states=readiness_map if readiness_map else None,
        dependency_blockers=blockers,
        blocked_providers=blocked_vendors if blocked_vendors else None,
        scout_routes=_scout_routes_for(queued_jobs),
    )

    dispatched_count = 0
    probed_count = 0
    waited_count = 0

    pool_policies = effective_pool_plans(effective_pol)

    repaired_job_ids = tuple(change.job_id for change in dispatch_window_changes)
    vendor_unverified = tuple(sorted(blocked_vendors))

    def lost_during_tick() -> TickResult:
        return TickResult(
            ran=False, reason="lost_lease", reconciled_changes=tuple(changes),
            dispatched=dispatched_count, probed=probed_count, waited=waited_count,
            decisions=tuple(decisions),
            dispatch_window_repaired=repaired_job_ids,
            plan_lanes_submitted=plan_lanes_submitted,
            vendor_unverified=vendor_unverified,
        )

    # The plan graph a park is measured against, built from durable queued
    # jobs only.  One parked task holds its dependents; independent work stays.
    away_scopes: tuple[Any, ...] = ()
    if away_active:
        from saberops import away as away_module

        away_scopes = tuple(
            away_module.DecisionScope(
                project_id=away_module.project_scope_id(job.repo),
                task_id=job.job_id,
            )
            for job in queued_jobs
        )

    # 4. Execute decisions
    for dec in decisions:
        if isinstance(dec, ProbeDecision):
            run_due_probes(
                db,
                force_harnesses=[dec.harness],
                probes=probes,
                pool_policies=pool_policies,
                now=moment,
                auto_only=(probes is None),
            )
            probed_count += 1

        elif isinstance(dec, WaitDecision):
            eta_iso = dec.eta.isoformat() if dec.eta else None
            storable_reason = dec.reason
            try:
                WaitingReason(str(storable_reason))
            except ValueError:
                storable_reason = WaitingReason.NO_CAPACITY.value
            try:
                store.set_waiting(
                    db,
                    dec.job.job_id,
                    reason=storable_reason,
                    eta=eta_iso,
                    eta_confidence=dec.confidence,
                    details=dec.details or None,
                    now=moment,
                )
                waited_count += 1
            except (JobConflictError, JobTransitionError, JobNotFoundError, ValueError):
                continue

        elif isinstance(dec, DispatchDecision):
            # One typed owner-mode decision before anything leaves QUEUED.
            # Dispatch follows the mode's ``auto_start``; a persisted grant can
            # only narrow it.  The check happens before the lease, the memory
            # reservation and the CAS, so a refused dispatch has zero side
            # effects.
            from saberops.owner_mode import ModeAction, decide_owner_action

            mode_decision = decide_owner_action(ModeAction.DISPATCH)
            if not mode_decision.allowed:
                try:
                    store.set_waiting(
                        db,
                        dec.job.job_id,
                        reason=WaitingReason.MODE_RESTRICTED,
                        details={
                            "owner_mode": mode_decision.mode.value,
                            "reason": mode_decision.reason,
                        },
                        now=moment,
                    )
                    waited_count += 1
                except (JobConflictError, JobTransitionError, JobNotFoundError, ValueError):
                    pass
                continue

            if away_active:
                from saberops import away as away_module

                # The circuit breaker, the deterministic preflight and
                # every open question blocking this job.  A never-delegable or
                # unhandled decision parks only this job; the loop continues so
                # independent work still dispatches.
                gate = away_module.evaluate_dispatch(
                    job_id=dec.job.job_id,
                    repo=dec.job.repo,
                    plan_tasks=away_scopes,
                    active_workers=len(running_jobs),
                    now=moment,
                    journal=away_journal,
                )
                if not gate.allowed:
                    try:
                        store.set_waiting(
                            db,
                            dec.job.job_id,
                            reason=WaitingReason.AWAY_PARKED,
                            details=gate.as_dict(),
                            now=moment,
                        )
                        waited_count += 1
                    except (JobConflictError, JobTransitionError, JobNotFoundError, ValueError):
                        pass
                    _notify_away(
                        db,
                        f"away-parked:{dec.job.job_id}:{gate.code}:"
                        f"{gate.details.get('question_id') or ''}",
                        "SaberOps away mode parked a task",
                        f"{dec.job.job_id}: {gate.reason}",
                    )
                    continue

            # Check lease before dispatch
            if not check_lease(db, lease, now=_current_moment()):
                return lost_during_tick()

            from saberops._gate_tools import gate_tools

            memory_ledger = gate_tools.MemoryLedger(
                gate_tools.default_ledger_root(repo=Path(dec.job.repo))
            )
            memory_lease, memory_reason = memory_ledger.try_acquire_nonblocking(
                "worker_cli", dec.job.requirements.size_hint or "M", worktree=dec.job.repo
            )
            if memory_lease is None:
                store.set_waiting(
                    db, dec.job.job_id, reason=memory_reason or WaitingReason.MEMORY_LOW.value,
                    eta=None, eta_confidence=None, now=moment,
                )
                waited_count += 1
                continue

            run_id = f"run_{uuid.uuid4().hex[:12]}"

            # Step A: CAS state transition QUEUED -> RUNNING.  The same
            # transaction records this scheduler's lease generation and the
            # store the run row will be written to, so a kill inside the launch
            # window is recoverable from durable evidence (ADR-0011 §2.2).
            try:
                dispatched_job = store.mark_dispatched(
                    db,
                    dec.job.job_id,
                    run_id=run_id,
                    dispatch_context=_dispatch_context(db, lease),
                    now=moment,
                )
            except (JobConflictError, JobTransitionError, JobNotFoundError):
                memory_lease.release()
                continue

            # Item 5: name every probeable stale-quota exclusion that was
            # evaluated for this job, even when a different route dispatched.
            for skipped in dec.skipped_candidates:
                try:
                    store.append_event(
                        db,
                        dec.job.job_id,
                        "candidate_quota_evidence_excluded",
                        payload=skipped,
                        now=moment,
                    )
                except (OSError, sqlite3.Error, ValueError):
                    logging.getLogger(__name__).exception(
                        "job candidate-exclusion evidence failed"
                    )

            # Step B: Re-verify lease before reservation
            if not check_lease(db, lease, now=_current_moment()):
                memory_lease.release()
                try:
                    store.requeue(
                        db,
                        dec.job.job_id,
                        reason=WaitingReason.NO_CAPACITY,
                        now=_current_moment(),
                    )
                except Exception:
                    pass
                return lost_during_tick()

            # Step C: Idempotent reservation in ledger across ALL drawn pools
            draws: list[PoolDraw] = list(dec.draws) if dec.draws else []
            if not draws:
                target_pool_ids = (
                    list(dec.drawn_pools)
                    if dec.drawn_pools
                    else ([dec.pool_id] if dec.pool_id else [])
                )
                mult = float(dec.multiplier or 1.0)
                for pid in target_pool_ids:
                    pp = pool_policies.get(pid)
                    windows = pp.windows if pp else ()
                    if not windows:
                        draws.append(PoolDraw(pool_id=pid, window_id="ALL", multiplier=mult))
                    else:
                        for w in windows:
                            draws.append(
                                PoolDraw(pool_id=pid, window_id=w.id, multiplier=mult)
                            )

            route_str = f"{dec.candidate.provider}/{dec.candidate.model}"
            bucket = dec.job.requirements.size_hint or "M"

            try:
                reserve(
                    db,
                    run_id=run_id,
                    job_id=dec.job.job_id,
                    route=route_str,
                    draws=draws,
                    size_bucket=bucket,
                    now=moment,
                )
            except Exception:
                memory_lease.release()
                # Reservation failed; compensate partial dispatch
                release(db, run_id=run_id, now=_current_moment())
                try:
                    store.requeue(
                        db,
                        dec.job.job_id,
                        reason=WaitingReason.NO_CAPACITY,
                        now=_current_moment(),
                    )
                except Exception:
                    pass
                continue

            # Step D: Re-verify lease right before launch
            if not check_lease(db, lease, now=_current_moment()):
                memory_lease.release()
                # Lost lease between reservation and launch; compensate immediately
                release(db, run_id=run_id, now=_current_moment())
                try:
                    store.requeue(
                        db,
                        dec.job.job_id,
                        reason=WaitingReason.NO_CAPACITY,
                        now=_current_moment(),
                    )
                except Exception:
                    pass
                return lost_during_tick()

            # Step E: Launch run
            try:
                if run_launcher is not None:
                    run_launcher(dispatched_job, dec, run_id)
                    memory_lease.release()
                else:
                    _default_run_launcher(db, dispatched_job, dec, run_id, memory_lease)
                    memory_lease.handoff()
                dispatched_count += 1
            except Exception as exc:
                # Launch failed; inspect durable run existence
                run_exists = False
                try:
                    if hasattr(db, "get_run") and db.get_run(run_id) is not None:
                        run_exists = True
                except Exception:
                    run_exists = True

                if run_exists:
                    # Keep the cause with the run: the next tick settles the
                    # PENDING run with this exact reason (never a scheduler
                    # exit), and the owner sees it on the failed job.
                    record_launch_failure(db, run_id, exc)
                    # A spawned owner may still hold the inherited lock.  Do
                    # not unlock it while its execution state is uncertain.
                    memory_lease.handoff()
                    # Run row exists or status unknown: do NOT requeue, do NOT release reservation.
                    # Leave job in RUNNING for reconciler / supervisor recovery.
                    continue

                # Proven no side effects occurred: safe to compensate partial dispatch
                memory_lease.release()
                release(db, run_id=run_id, now=_current_moment())
                try:
                    store.requeue(
                        db,
                        dec.job.job_id,
                        reason=WaitingReason.NO_CAPACITY,
                        now=_current_moment(),
                    )
                except Exception:
                    pass

    if away_active and away_journal is not None:
        # The same durable summary `catch_up` reads, delivered once per
        # journal revision while the owner is away.
        from saberops import away as away_module

        try:
            from saberops.plan_state import plan_return_summaries

            away_module.deliver_return_summary(
                away_module.build_return_summary(
                    away_journal,
                    plans=plan_return_summaries(db, now=moment),
                    db=db,
                ),
                _notification_ledger(db),
            )
        except Exception:
            logging.getLogger(__name__).exception("away return summary delivery failed")

    # 1e. Plan landing refresh. Deliberately after dispatch: a refresh
    # runs a gate and an independent review, and it must never delay this
    # tick's dispatch or its newly unblocked lanes.  At most one stale sibling
    # is refreshed per tick, in landing order (wave, then lane id); a failed
    # refresh is recorded on the lane and shown by the next render, so nothing
    # stalls silently.  The pass refuses to start while the work gate is
    # closed, so closing the planning CLI pauses refresh spending too.
    try:
        from saberops.plan_runner import refresh_stale_plan_candidates

        refresh_results = refresh_stale_plan_candidates(db, now=moment)
        if any(result.outcomes for result in refresh_results):
            from saberops.plan_state import render_active_plan_states

            render_active_plan_states(db, now=moment)
    except Exception:
        logging.getLogger(__name__).exception("plan landing refresh failed")

    # 1f. Plan batch formation. Deliberately after dispatch and the landing
    # refresh: forming a batch only stacks candidate commits in the object
    # store (no gate, no review, no accept), and the owner still accepts the
    # whole set with one action.  It obeys the same work-gate, owner-mode and
    # planning-session pause rules as auto-refresh, and a two-lane wave or a
    # project that already has an unfinished batch is left on the per-lane
    # path.  At most one batch per project is formed.
    try:
        from saberops.plan_runner import form_plan_batches

        batch_results = form_plan_batches(db, now=moment)
        if any(result.formed for result in batch_results):
            from saberops.plan_state import render_active_plan_states

            render_active_plan_states(db, now=moment)
    except Exception:
        logging.getLogger(__name__).exception("plan batch formation failed")

    # 1g. Auto-accept. Deliberately after dispatch, the landing refresh and
    # batch formation: accepting a local candidate runs the post-integration
    # gate, so it must never delay this tick's dispatch.  At most one candidate
    # is accepted per tick.  The pass refuses unless the effective owner mode is
    # away or critical-only and the work gate is open, and it never pushes.
    try:
        from saberops.auto_accept import auto_accept_next_candidate

        auto_accept_next_candidate(db=db, now=moment)
    except Exception:
        logging.getLogger(__name__).exception("auto-accept pass failed")

    return TickResult(
        ran=True,
        reconciled_changes=tuple(changes),
        dispatched=dispatched_count,
        probed=probed_count,
        waited=waited_count,
        decisions=tuple(decisions),
        dispatch_window_repaired=repaired_job_ids,
        preemption_settled=(
            preempt_recon.settlement.released if preempt_recon is not None else 0
        ),
        preemption_pending=(
            preempt_recon.pending if preempt_recon is not None else ()
        ),
        preemption_blocked=(
            preempt_recon.blocked if preempt_recon is not None else ()
        ),
        plan_lanes_submitted=plan_lanes_submitted,
        vendor_unverified=vendor_unverified,
    )


def _storage_maintenance_interval() -> timedelta:
    """Cadence between periodic storage maintenance passes."""
    from saberops.storage_cleanup import MAINTENANCE_INTERVAL

    return MAINTENANCE_INTERVAL


def _invoke_storage_maintenance(
    maintenance: Callable[[str], str | None], trigger: str
) -> str | None:
    """Invoke bounded storage maintenance without ever raising into the loop.

    A storage/SQLite infrastructure failure becomes a typed reason code so the
    tick reports an INFRA park instead of crashing the scheduler or relaunching
    work. Maintenance runs inside its own bounded budget and must
    not monopolise the tick.
    """
    from saberops.sqlite_policy import StorageInfraError

    try:
        return maintenance(trigger)
    except StorageInfraError as exc:
        return exc.reason_code
    except OSError:
        return "STORAGE_MAINTENANCE_OS_ERROR"


def run_scheduler_loop(
    db: Any,
    *,
    once: bool = False,
    tick_interval: float = DEFAULT_TICK_INTERVAL,
    lease_ttl: float = DEFAULT_LEASE_TTL,
    holder_id: str | None = None,
    stop_event: threading.Event | None = None,
    wake_event: threading.Event | None = None,
    run_launcher: Callable[[Job, DispatchDecision, str], Any] | None = None,
    run_status: Callable[[str], RunStatus | None] | None = None,
    probes: dict[str, Any] | None = None,
    policy: ControlPlanePolicy | None = None,
    routes: RoutingSnapshot | None = None,
    global_slot_limit: int | None = None,
    max_concurrent_override: int | None = None,
    background_min_pace: float = 4.0,
    now_fn: Callable[[], datetime] | None = None,
    readiness_service: Any = None,
    storage_maintenance: Callable[[str], str | None] | None = None,
    launch_guard: Callable[[], str | None] | None = None,
    revision_probe: Callable[[], str] | None = None,
) -> TickResult | None:
    """Run the scheduler loop or a single tick (--once).

    Ordering is safety-critical:

    * Startup maintenance runs BEFORE any tick in both ``--once`` and continuous
      modes.  When it reports a typed infra reason (disk low/unknown, storage
      infra) the loop parks with zero side effects.
    * Periodic maintenance runs at most once per
      :data:`saberops.storage_cleanup.MAINTENANCE_INTERVAL`, before the tick;
      a low reading parks the tick instead of dispatching.
    * ``launch_guard`` is consulted inside every tick before any dispatch, so an
      expensive launch is blocked even between maintenance passes.

    ``storage_maintenance`` receives the trigger name and returns a typed
    storage/SQLite infra reason code (or ``None`` when healthy).  Neither
    callable may raise into the loop.
    """
    if holder_id is None:
        from saberops.ownership import ProcessIdentity

        identity_data = ProcessIdentity.for_self().to_dict()
        identity_data["instance"] = uuid.uuid4().hex
        holder_id = "process:" + json.dumps(identity_data)
    clean_holder = holder_id
    now = now_fn() if now_fn else _utcnow(None)

    lease = acquire_lease(db, clean_holder, ttl_seconds=lease_ttl, now=now)
    if lease is None:
        if once:
            return TickResult(ran=False, reason="lease_held_by_other")
        return None

    # Startup maintenance precedes any tick: a below-floor host must not launch
    # work first and report infra afterwards.
    startup_reason: str | None = None
    if storage_maintenance is not None:
        startup_reason = _invoke_storage_maintenance(storage_maintenance, "startup")
    if startup_reason is not None:
        result = TickResult(
            ran=False, reason="storage_infra", storage_infra_reason=startup_reason
        )
        _write_scheduler_status(
            db, result=result, now=now, holder_id=clean_holder, stopped=True
        )
        try:
            return result
        finally:
            release_lease(db, lease, now=now)

    next_maintenance: datetime | None = (
        now + _storage_maintenance_interval() if storage_maintenance is not None else None
    )

    if once:
        try:
            result = scheduler_tick(
                db,
                lease,
                now=now,
                run_launcher=run_launcher,
                run_status=run_status,
                probes=probes,
                policy=policy,
                routes=routes,
                global_slot_limit=global_slot_limit,
                max_concurrent_override=max_concurrent_override,
                background_min_pace=background_min_pace,
                clock_fn=now_fn,
                readiness_service=readiness_service,
                launch_guard=launch_guard,
            )
            _write_scheduler_status(
                db, result=result, now=now, holder_id=clean_holder, stopped=True
            )
            return result
        finally:
            release_lease(db, lease, now=now)

    last_tick: TickResult | None = None
    stop = stop_event or threading.Event()
    wake = wake_event if wake_event is not None else _SCHEDULER_WAKE_EVENT
    hold_logged: str | None = None
    started_revision = revision_probe() if revision_probe is not None else ""

    try:
        while not stop.is_set():
            if revision_probe is not None and revision_probe() != started_revision:
                # ``orch self-update`` installed a new engine.  Release the
                # lease cleanly; the CLI handler re-execs this process so the
                # new code starts and parked work resumes from the same gate.
                last_tick = TickResult(ran=False, reason="engine_updated")
                break
            now = now_fn() if now_fn else _utcnow(None)
            active_lease = renew_lease(db, lease, ttl_seconds=lease_ttl, now=now)
            if active_lease is None:
                # Lost lease to another instance
                last_tick = TickResult(ran=False, reason="lost_lease")
                break
            lease = active_lease

            if storage_maintenance is not None and (
                next_maintenance is None or now >= next_maintenance
            ):
                storage_reason = _invoke_storage_maintenance(storage_maintenance, "periodic")
                next_maintenance = now + _storage_maintenance_interval()
                if storage_reason is not None:
                    last_tick = TickResult(
                        ran=False, reason="storage_infra", storage_infra_reason=storage_reason
                    )
                    break

            last_tick = scheduler_tick(
                db,
                lease,
                now=now,
                run_launcher=run_launcher,
                run_status=run_status,
                probes=probes,
                policy=policy,
                routes=routes,
                global_slot_limit=global_slot_limit,
                max_concurrent_override=max_concurrent_override,
                background_min_pace=background_min_pace,
                clock_fn=now_fn,
                readiness_service=readiness_service,
                launch_guard=launch_guard,
            )
            _write_scheduler_status(
                db, result=last_tick, now=now, holder_id=clean_holder, stopped=False
            )
            if not last_tick.ran:
                if last_tick.reason in _RESUMABLE_HOLD_REASONS:
                    # The hold is reported (reason + job ids) and re-evaluated
                    # on the next tick; exiting here would make the residue a
                    # silent stall that nothing ever repairs.  Log once per
                    # distinct hold so a long-lived hold does not flood.
                    if last_tick.reason != hold_logged:
                        logging.getLogger(__name__).warning(
                            "scheduler hold: %s legacy=%s unresolved=%s repaired=%s",
                            last_tick.reason,
                            last_tick.legacy_running_jobs,
                            last_tick.unresolved_running_jobs,
                            last_tick.dispatch_window_repaired,
                        )
                        hold_logged = last_tick.reason
                else:
                    break
            else:
                hold_logged = None

            # Bound the poll even when a caller requests a longer cadence: jobs
            # can be submitted by another process which cannot signal this event.
            poll_interval = min(tick_interval, DEFAULT_TICK_INTERVAL)
            waited = 0.0
            step = min(poll_interval, 0.5)
            while waited < poll_interval and not stop.is_set():
                if wake.wait(timeout=step):
                    wake.clear()
                    break
                waited += step
    finally:
        now = now_fn() if now_fn else _utcnow(None)
        _write_scheduler_status(
            db, result=last_tick, now=now, holder_id=clean_holder, stopped=True
        )
        release_lease(db, lease, now=now)

    return last_tick


__all__ = [
    "DEFAULT_LEASE_NAME",
    "DEFAULT_LEASE_TTL",
    "DEFAULT_TICK_INTERVAL",
    "LEASE_RENEWAL_GRACE",
    "SchedulerLease",
    "TickResult",
    "acquire_lease",
    "check_lease",
    "read_scheduler_status",
    "record_launch_failure",
    "release_lease",
    "renew_lease",
    "run_scheduler_loop",
    "scheduler_alive",
    "scheduler_starting",
    "scheduler_tick",
    "settle_failed_launch",
    "wake_scheduler",
]
