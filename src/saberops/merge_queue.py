"""Ordered batch records, a deterministic stacker, and batch acceptance.

What this module is
-------------------
A **batch** is the durable record of several reviewed lane candidates that
share one base and one target, in landing order.  This module owns:

1. the owner-database rows a batch is made of
   (:func:`ensure_merge_queue_tables`, :func:`create_batch`);
2. stacking those candidates into **one combined commit** without resolving a
   single conflict (:func:`stack_batch`);
3. the batch's **stack gate** through the same :class:`GateRunner` acceptance
   uses, its ADR-0010 receipt, and acceptance of the combined commit as one
   real run (:func:`accept_batch`);
4. whole-batch undo (:func:`undo_batch`) and the owner verbs behind
   ``orch batch list|show|accept|reject|undo``.

It never pushes.  A stacked batch is a private branch ``merge/<batch_id>``
until the owner accepts it, and acceptance moves the target once.

How stacking stays deterministic
--------------------------------
Stacking is built in the object store, not in a worktree:

* ``git merge-tree --write-tree`` tests each member against the current stack
  tip and returns the merged tree (or the conflicting paths, which are
  recorded and the member is dropped -- conflicts are never resolved);
* ``git commit-tree`` writes the merge commit with a fixed author/committer
  identity and a timestamp taken from the batch's ``created_at``, so
  recomputing the same stack reproduces the same SHA;
* the batch branch is moved only after the whole stack is computed and its gate
  definitions are verified, so a restart recomputes first and compares.

A recomputation that does not reproduce the recorded ``combined_sha`` fails
closed: the batch is abandoned rather than gating a tree nobody recorded.

Membership and protection
-------------------------
Only a candidate that is a descendant of the batch base may join; a stale
candidate is refused at creation and dropped at stack time.  Before the branch
is moved, :func:`saberops.gate_runner.verify_gate_definitions` checks the union
of every stacked member's changed paths against the base.  A member that edits
a protected gate definition (or adds a check-weakening directive) blocks the
whole batch as an owner question -- it is never silently dropped and it never
lands.  The read-only verification worktree is temporary and removed again.

Gate and acceptance
-------------------
The batch is a real ``runs`` row with one attempt whose candidate is the
combined commit, so :meth:`AcceptEngine.accept_run` keeps the checklist, the
one compare-and-swap, the ADR-0010 receipt rules, the rollback boundary and
idempotent recovery.  The stack gate runs **before** the CAS on a temporary
worktree at the combined commit and records an ADR-0010 receipt for exactly
that base, candidate, command and configuration; acceptance then installs with
one CAS and skips its duplicate gate.

The batch's review evidence is derived, never dispatched: a
``review_session_batch`` event plus a review row bound to the combined SHA,
built from the conjunction of every stacked member's candidate-linked review
(dispatch, carried under ADR-0116, or a grouped-session verdict).  No second
reviewer call and no fabricated dispatch row.  A member without a substantive
bound review, or one whose candidate was rejected, blocks the batch instead of
being landed.

Undo is whole-batch only.  One member cannot be removed from the middle of a
landed batch; the refusal says so rather than pretending otherwise.

What this module deliberately does not do
-----------------------------------------
No review session engine (grouped review stays off, ``review_session_max_lanes``
default 1), no automatic batch formation, no scheduler hook, no failure
attribution/bisection (R5), no push and no PR.  The owner explicitly runs
``orch batch create`` and ``orch batch stack``; ``orch batch accept`` is one
owner action for the whole set.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, NoReturn

from saberops.accept import AcceptEngine
from saberops.candidate_lifecycle import (
    find_matching_rejection_event,
    identical_rejected_candidate,
)
from saberops.config import reconstruct_run_config
from saberops.db import current_iso_timestamp
from saberops.gate_receipt import find_valid_receipt, record_receipt, run_config_for_receipt
from saberops.gate_runner import (
    GateProtectionResult,
    GateReceipt,
    GateRunner,
    GateRunnerInfrastructureError,
    GateRunnerRequest,
    GateScratchPreflightError,
    verify_gate_definitions,
)
from saberops.git import GitManager, validate_candidate_sha
from saberops.models import (
    Attempt,
    AttemptStatus,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
)
from saberops.process import run_process
from saberops.project import canonical_repo_root, objective_id_for
from saberops.provenance import (
    ProvenanceError,
    assert_candidate_provenance,
    execution_authorized_bases,
)
from saberops.review_binding import DERIVED_BATCH_REVIEW_EVENT, bound_review
from saberops.steering import undelivered_notes_for_run

__all__ = [
    "BATCH_BRANCH_PREFIX",
    "EVENT_BATCH_ABANDONED",
    "EVENT_BATCH_ACCEPT_FAILED",
    "EVENT_BATCH_ACCEPTED",
    "EVENT_BATCH_CREATED",
    "EVENT_BATCH_GATE_FAILED",
    "EVENT_BATCH_GATE_PASSED",
    "EVENT_BATCH_GATE_STARTED",
    "EVENT_BATCH_REJECTED",
    "EVENT_BATCH_RUN",
    "EVENT_BATCH_STACKED",
    "EVENT_BATCH_UNDONE",
    "EVENT_MEMBER_ACCEPTED",
    "EVENT_MEMBER_CONFLICT",
    "EVENT_MEMBER_DROPPED",
    "EVENT_MEMBER_STACKED",
    "EVENT_MEMBER_UNDONE",
    "EVENT_REVIEW_DERIVATION_FAILED",
    "EVENT_STACK_PROTECTION_BLOCKED",
    "EVENT_STACK_RECOMPUTE_MISMATCH",
    "EVENT_STACK_STARTED",
    "MIN_BATCH",
    "BatchAcceptResult",
    "BatchConflict",
    "BatchEvent",
    "BatchGateResult",
    "BatchMemberRecord",
    "BatchMemberRequest",
    "BatchRecord",
    "BatchStatus",
    "BatchUndoResult",
    "CandidateStack",
    "MemberStatus",
    "MergeQueueError",
    "StackResult",
    "accept_batch",
    "batch_events",
    "batch_for_member_run",
    "batch_members",
    "batch_projection",
    "create_batch",
    "ensure_batch_run",
    "ensure_merge_queue_tables",
    "gate_batch",
    "get_batch",
    "get_batch_for_run",
    "lane_for_run",
    "list_batches",
    "reject_batch",
    "stack_batch",
    "stack_candidates",
    "undo_batch",
]

_log = logging.getLogger(__name__)

#: The smallest batch worth forming: two lanes are break-even, so the existing
#: per-lane landing path stays cheaper.  (Design report §7.5, owner decision 6.)
MIN_BATCH = 3

#: Private branch namespace for one batch's combined commit.
BATCH_BRANCH_PREFIX = "merge/"

#: Fixed commit identity, so a recomputed stack reproduces its recorded SHA on
#: any host and regardless of the owner's git configuration.
_STACK_AUTHOR_NAME = "SaberOps Batch"
_STACK_AUTHOR_EMAIL = "batch@saberops.invalid"

#: Durable event kinds (one row each, write-once by ``event_key``).
EVENT_BATCH_CREATED = "batch_created"
EVENT_STACK_STARTED = "stack_started"
EVENT_MEMBER_STACKED = "member_stacked"
EVENT_MEMBER_CONFLICT = "member_conflict"
EVENT_MEMBER_DROPPED = "member_dropped"
EVENT_BATCH_STACKED = "batch_stacked"
EVENT_STACK_PROTECTION_BLOCKED = "stack_protection_blocked"
EVENT_STACK_RECOMPUTE_MISMATCH = "stack_recompute_mismatch"
EVENT_BATCH_ABANDONED = "batch_abandoned"
EVENT_BATCH_RUN = "merge_batch_run"
EVENT_REVIEW_DERIVATION_FAILED = "batch_review_derivation_failed"
EVENT_BATCH_GATE_STARTED = "batch_gate_started"
EVENT_BATCH_GATE_PASSED = "batch_gate_passed"
EVENT_BATCH_GATE_FAILED = "batch_gate_failed"
EVENT_BATCH_ACCEPTED = "batch_accepted"
EVENT_BATCH_ACCEPT_FAILED = "batch_accept_failed"
EVENT_BATCH_REJECTED = "batch_rejected"
EVENT_BATCH_UNDONE = "batch_undone"
EVENT_MEMBER_ACCEPTED = "member_accepted"
EVENT_MEMBER_UNDONE = "member_undone"


class MergeQueueError(ValueError):
    """Refusal or failure while recording or stacking a batch."""


class BatchStatus(StrEnum):
    """Lifecycle of one batch record.

    ``STACKED`` is the stacker's stopping point: a combined commit exists and
    is verified, but no gate has run and nothing has been accepted.  ``PASSED``
    means the stack gate passed and an ADR-0010 receipt is recorded; ``LANDED``
    and ``UNDONE`` describe the target branch.  ``BLOCKED`` is an owner
    question (gate protection or an unreadable base), never a silent drop.
    """

    QUEUED = "QUEUED"
    STACKING = "STACKING"
    STACKED = "STACKED"
    REVIEWING = "REVIEWING"
    GATING = "GATING"
    PASSED = "PASSED"
    GATE_FAILED = "GATE_FAILED"
    LANDING = "LANDING"
    LANDED = "LANDED"
    BLOCKED = "BLOCKED"
    ABANDONED = "ABANDONED"
    UNDONE = "UNDONE"


class MemberStatus(StrEnum):
    """Outcome of one member in the most recent stack attempt or landing."""

    QUEUED = "QUEUED"
    STACKED = "STACKED"
    REVIEW_BLOCKED = "REVIEW_BLOCKED"
    STACK_CONFLICT = "STACK_CONFLICT"
    DROPPED_EVIDENCE = "DROPPED_EVIDENCE"
    GATE_SUSPECT = "GATE_SUSPECT"
    PROTECTION_BLOCKED = "PROTECTION_BLOCKED"
    LANDED = "LANDED"
    UNDONE = "UNDONE"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True)
class BatchMemberRequest:
    """One lane candidate offered to a new batch."""

    lane_id: str
    run_id: str
    candidate_sha: str
    job_id: str | None = None


@dataclass(frozen=True)
class BatchRecord:
    """One row of the ``merge_batches`` owner table."""

    batch_id: str
    project_id: str
    plan_id: str | None
    target_repo: str
    target_branch: str
    base_sha: str
    status: BatchStatus
    combined_sha: str | None
    batch_run_id: str | None
    session_id: str | None
    gate_receipt_digest: str | None
    attempts: int
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> BatchRecord:
        return cls(
            batch_id=str(row["batch_id"]),
            project_id=str(row["project_id"]),
            plan_id=str(row["plan_id"]) if row["plan_id"] is not None else None,
            target_repo=str(row["target_repo"]),
            target_branch=str(row["target_branch"]),
            base_sha=str(row["base_sha"]),
            status=BatchStatus(str(row["status"])),
            combined_sha=(
                str(row["combined_sha"]) if row["combined_sha"] is not None else None
            ),
            batch_run_id=(
                str(row["batch_run_id"]) if row["batch_run_id"] is not None else None
            ),
            session_id=(str(row["session_id"]) if row["session_id"] is not None else None),
            gate_receipt_digest=(
                str(row["gate_receipt_digest"])
                if row["gate_receipt_digest"] is not None
                else None
            ),
            attempts=int(row["attempts"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @property
    def branch(self) -> str:
        """The private branch that holds this batch's combined commit."""
        return f"{BATCH_BRANCH_PREFIX}{self.batch_id}"


@dataclass(frozen=True)
class BatchMemberRecord:
    """One row of the ``merge_batch_members`` owner table."""

    batch_id: str
    position: int
    lane_id: str
    job_id: str | None
    run_id: str
    candidate_sha: str
    status: MemberStatus
    drop_reason: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> BatchMemberRecord:
        return cls(
            batch_id=str(row["batch_id"]),
            position=int(row["position"]),
            lane_id=str(row["lane_id"]),
            job_id=str(row["job_id"]) if row["job_id"] is not None else None,
            run_id=str(row["run_id"]),
            candidate_sha=str(row["candidate_sha"]),
            status=MemberStatus(str(row["status"])),
            drop_reason=(
                str(row["drop_reason"]) if row["drop_reason"] is not None else None
            ),
        )


@dataclass(frozen=True)
class BatchEvent:
    """One durable event recorded against a batch."""

    id: int
    batch_id: str
    kind: str
    event_key: str
    payload: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class BatchConflict:
    """One member that could not be merged, with the paths git named."""

    run_id: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class CandidateStack:
    """One review-only stack of candidates, with no batch record behind it.

    A grouped review session needs the tree its members *would* form before
    there is a batch to name it (design report §2.2).  This is exactly that
    tree: the same deterministic merges the batch stacker performs, recorded
    nowhere, so a session can run without creating a queue object.  Gate
    protection is the batch stacker's job; this is evidence for a review, never
    a landing.
    """

    stack_id: str
    base_sha: str
    combined_sha: str | None
    stacked: tuple[BatchMemberRequest, ...]
    conflicts: tuple[BatchConflict, ...]
    dropped: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class StackResult:
    """What one stack attempt did to a batch."""

    batch: BatchRecord
    members: tuple[BatchMemberRecord, ...]
    combined_sha: str | None = None
    conflicts: tuple[BatchConflict, ...] = ()
    owner_question: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        """True only when the batch is stacked and verified."""
        return self.batch.status == BatchStatus.STACKED


@dataclass(frozen=True)
class BatchGateResult:
    """What one stack-gate attempt did to a batch."""

    batch: BatchRecord
    passed: bool
    receipt_digest: str | None = None
    receipt: GateReceipt | None = None
    reused: bool = False
    failure: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class BatchAcceptResult:
    """Outcome of accepting (or proving already accepted) one batch."""

    batch: BatchRecord
    accepted: bool
    final_sha: str | None = None
    final_branch: str | None = None
    gate_passed: bool = False
    receipt_digest: str | None = None
    summary: str = ""
    error: str | None = None
    members: tuple[BatchMemberRecord, ...] = ()


@dataclass(frozen=True)
class BatchUndoResult:
    """Outcome of undoing one landed batch as a whole."""

    batch: BatchRecord
    undone: bool
    reason: str
    restored_sha: str | None = None
    final_branch: str | None = None
    kept_branch: str | None = None
    members: tuple[BatchMemberRecord, ...] = ()


def _utcnow(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)


def _iso(now: datetime | None) -> str:
    return _utcnow(now).isoformat()


@contextmanager
def _owner_conn(db: Any) -> Iterator[sqlite3.Connection]:
    owner = getattr(db, "owner_db", db)
    with owner._get_connection() as conn:
        yield conn


# ---------------------------------------------------------------------------
# Owner-database schema
# ---------------------------------------------------------------------------


def ensure_merge_queue_tables(db: Any) -> None:
    """Create the batch tables idempotently in the owner database.

    An already-initialised store takes a single read-only catalog check, so a
    scheduler tick or a second stack attempt adds no write transaction.
    """
    with _owner_conn(db) as conn:
        present = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
                " AND name IN ('merge_batches', 'merge_batch_members',"
                " 'merge_batch_events', 'idx_merge_batches_project',"
                " 'idx_merge_batch_members_order', 'idx_merge_batch_events_batch')"
            )
        }
        if present == {
            "merge_batches",
            "merge_batch_members",
            "merge_batch_events",
            "idx_merge_batches_project",
            "idx_merge_batch_members_order",
            "idx_merge_batch_events_batch",
        }:
            return
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS merge_batches (
                batch_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                plan_id TEXT,
                target_repo TEXT NOT NULL,
                target_branch TEXT NOT NULL,
                base_sha TEXT NOT NULL,
                status TEXT NOT NULL,
                combined_sha TEXT,
                batch_run_id TEXT,
                session_id TEXT,
                gate_receipt_digest TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS merge_batch_members (
                batch_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                lane_id TEXT NOT NULL,
                job_id TEXT,
                run_id TEXT NOT NULL,
                candidate_sha TEXT NOT NULL,
                status TEXT NOT NULL,
                drop_reason TEXT,
                PRIMARY KEY (batch_id, run_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS merge_batch_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                event_key TEXT NOT NULL UNIQUE,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_merge_batches_project"
            " ON merge_batches(project_id, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_merge_batch_members_order"
            " ON merge_batch_members(batch_id, position)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_merge_batch_events_batch"
            " ON merge_batch_events(batch_id, id)"
        )
        conn.commit()


def _record_event(
    db: Any,
    *,
    batch_id: str,
    kind: str,
    event_key: str,
    payload: dict[str, Any],
    now: datetime | None = None,
) -> None:
    """Record one write-once batch event (same key is a replay)."""
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    with _owner_conn(db) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO merge_batch_events"
            " (batch_id, kind, event_key, payload_json, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (batch_id, kind, event_key, body, _iso(now)),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


def _validate_repo(repo: Path | str) -> Path:
    root = canonical_repo_root(repo)
    if root is None:
        raise MergeQueueError(f"not a Git repository: {Path(repo)}")
    return root


def create_batch(
    db: Any,
    *,
    project_id: str,
    target_repo: Path | str,
    target_branch: str,
    base_sha: str,
    members: Sequence[BatchMemberRequest],
    plan_id: str | None = None,
    now: datetime | None = None,
) -> BatchRecord:
    """Create one QUEUED batch from ordered lane candidates.

    The record is validated before it exists: at least :data:`MIN_BATCH`
    members, one member per run, every candidate a real commit that descends
    from ``base_sha``.  Nothing is stacked and nothing moves here.
    """
    ensure_merge_queue_tables(db)
    if not project_id.strip():
        raise MergeQueueError("a batch needs a project id")
    repo = _validate_repo(target_repo)
    if not target_branch.strip():
        raise MergeQueueError("a batch needs a target branch")
    if not GitManager.validate_local_branch_name(target_branch):
        raise MergeQueueError(f"invalid target branch: {target_branch!r}")
    try:
        base = validate_candidate_sha(base_sha)
    except ValueError as exc:
        raise MergeQueueError(f"invalid batch base: {base_sha!r}") from exc
    if not GitManager.commit_exists(repo, base):
        raise MergeQueueError(f"batch base {base} is not a commit in {repo}")
    if len(members) < MIN_BATCH:
        raise MergeQueueError(
            f"a batch needs at least {MIN_BATCH} lanes; "
            f"a {len(members)}-lane wave uses the existing per-lane path"
        )
    seen_runs: set[str] = set()
    normalised: list[BatchMemberRequest] = []
    for offered in members:
        run_id = offered.run_id.strip()
        lane_id = offered.lane_id.strip()
        if not run_id:
            raise MergeQueueError("every batch member needs a run id")
        if not lane_id:
            raise MergeQueueError(f"batch member {run_id} needs a lane id")
        if run_id in seen_runs:
            raise MergeQueueError(f"run {run_id} appears twice in one batch")
        seen_runs.add(run_id)
        try:
            candidate = validate_candidate_sha(offered.candidate_sha)
        except ValueError as exc:
            raise MergeQueueError(
                f"member {run_id} has an invalid candidate SHA: "
                f"{offered.candidate_sha!r}"
            ) from exc
        if not GitManager.commit_exists(repo, candidate):
            raise MergeQueueError(
                f"member {run_id} candidate {candidate} is not a commit in {repo}"
            )
        if not GitManager.is_ancestor(repo, base, candidate):
            raise MergeQueueError(
                f"member {run_id} candidate {candidate} does not descend from "
                f"batch base {base}; refresh the stale lane first"
            )
        normalised.append(
            BatchMemberRequest(
                lane_id=lane_id,
                run_id=run_id,
                candidate_sha=candidate,
                job_id=offered.job_id,
            )
        )
    created = _utcnow(now)
    new_id = f"batch_{uuid.uuid4().hex[:12]}"
    with _owner_conn(db) as conn:
        conn.execute(
            "INSERT INTO merge_batches"
            " (batch_id, project_id, plan_id, target_repo, target_branch,"
            " base_sha, status, combined_sha, batch_run_id, session_id,"
            " gate_receipt_digest, attempts, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, ?, ?)",
            (
                new_id,
                project_id.strip(),
                plan_id,
                str(repo),
                target_branch,
                base,
                BatchStatus.QUEUED.value,
                created.isoformat(),
                created.isoformat(),
            ),
        )
        for position, member in enumerate(normalised, start=1):
            conn.execute(
                "INSERT INTO merge_batch_members"
                " (batch_id, position, lane_id, job_id, run_id,"
                " candidate_sha, status, drop_reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    new_id,
                    position,
                    member.lane_id,
                    member.job_id,
                    member.run_id,
                    member.candidate_sha,
                    MemberStatus.QUEUED.value,
                ),
            )
        conn.commit()
    _record_event(
        db,
        batch_id=new_id,
        kind=EVENT_BATCH_CREATED,
        event_key=f"batch_created:{new_id}",
        payload={
            "batch_id": new_id,
            "project_id": project_id.strip(),
            "plan_id": plan_id,
            "target_repo": str(repo),
            "target_branch": target_branch,
            "base_sha": base,
            "members": [
                {
                    "position": position,
                    "lane_id": member.lane_id,
                    "job_id": member.job_id,
                    "run_id": member.run_id,
                    "candidate_sha": member.candidate_sha,
                }
                for position, member in enumerate(normalised, start=1)
            ],
        },
        now=created,
    )
    record = get_batch(db, new_id)
    assert record is not None
    return record


def get_batch(db: Any, batch_id: str) -> BatchRecord | None:
    """Return one batch record, or ``None`` when it does not exist."""
    ensure_merge_queue_tables(db)
    with _owner_conn(db) as conn:
        row = conn.execute(
            "SELECT * FROM merge_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
    return BatchRecord.from_row(row) if row is not None else None


def batch_members(db: Any, batch_id: str) -> tuple[BatchMemberRecord, ...]:
    """Return a batch's members in landing order."""
    ensure_merge_queue_tables(db)
    with _owner_conn(db) as conn:
        rows = conn.execute(
            "SELECT * FROM merge_batch_members WHERE batch_id = ?"
            " ORDER BY position ASC, run_id ASC",
            (batch_id,),
        ).fetchall()
    return tuple(BatchMemberRecord.from_row(row) for row in rows)


def batch_events(db: Any, batch_id: str) -> tuple[BatchEvent, ...]:
    """Return a batch's durable events in write order."""
    ensure_merge_queue_tables(db)
    with _owner_conn(db) as conn:
        rows = conn.execute(
            "SELECT * FROM merge_batch_events WHERE batch_id = ? ORDER BY id ASC",
            (batch_id,),
        ).fetchall()
    events: list[BatchEvent] = []
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            payload = {"unreadable": str(row["payload_json"])}
        events.append(
            BatchEvent(
                id=int(row["id"]),
                batch_id=str(row["batch_id"]),
                kind=str(row["kind"]),
                event_key=str(row["event_key"]),
                payload=payload if isinstance(payload, dict) else {"value": payload},
                created_at=str(row["created_at"]),
            )
        )
    return tuple(events)


def lane_for_run(
    db: Any, run_id: str, *, job_id: str | None = None
) -> str | None:
    """The plan lane that owns ``run_id``, if a plan record still names it.

    Used by the explicit CLI verb so an owner does not have to retype a lane
    id.  A missing or unreadable plan table is "no lane evidence", never a
    failure: an ad-hoc job has no lane.
    """
    with _owner_conn(db) as conn:
        tables = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name = 'plan_lanes'"
            )
        }
        if not tables:
            return None
        rows = conn.execute(
            "SELECT plan_id, lane_id, job_id, run_ids_json FROM plan_lanes"
            " ORDER BY plan_id ASC, lane_id ASC"
        ).fetchall()
    for row in rows:
        try:
            run_ids = json.loads(str(row["run_ids_json"] or "[]"))
        except ValueError:
            run_ids = []
        if run_id in run_ids:
            return str(row["lane_id"])
        if job_id is not None and row["job_id"] == job_id:
            return str(row["lane_id"])
    return None


# ---------------------------------------------------------------------------
# Stacking
# ---------------------------------------------------------------------------


def _update_batch(
    db: Any,
    batch_id: str,
    *,
    status: BatchStatus | None = None,
    attempts: int | None = None,
    combined_sha: str | None = None,
    batch_run_id: str | None = None,
    gate_receipt_digest: str | None = None,
    now: datetime | None = None,
) -> BatchRecord:
    assignments = ["updated_at = ?"]
    values: list[Any] = [_iso(now)]
    if status is not None:
        assignments.append("status = ?")
        values.append(status.value)
    if attempts is not None:
        assignments.append("attempts = ?")
        values.append(attempts)
    if combined_sha is not None:
        assignments.append("combined_sha = ?")
        values.append(combined_sha)
    if batch_run_id is not None:
        assignments.append("batch_run_id = ?")
        values.append(batch_run_id)
    if gate_receipt_digest is not None:
        assignments.append("gate_receipt_digest = ?")
        values.append(gate_receipt_digest)
    values.append(batch_id)
    with _owner_conn(db) as conn:
        conn.execute(
            f"UPDATE merge_batches SET {', '.join(assignments)} WHERE batch_id = ?",
            values,
        )
        conn.commit()
    record = get_batch(db, batch_id)
    assert record is not None
    return record


def _set_member(
    db: Any,
    *,
    batch_id: str,
    run_id: str,
    status: MemberStatus,
    drop_reason: str | None = None,
) -> None:
    with _owner_conn(db) as conn:
        conn.execute(
            "UPDATE merge_batch_members SET status = ?, drop_reason = ?"
            " WHERE batch_id = ? AND run_id = ?",
            (status.value, drop_reason, batch_id, run_id),
        )
        conn.commit()


def _merge_tree(
    repo: Path, tip: str, candidate: str
) -> tuple[str | None, tuple[str, ...]]:
    """Merge ``candidate`` into ``tip`` in the object store.

    Returns ``(tree_sha, ())`` for a clean merge and ``(None, paths)`` for a
    conflict.  Any other git failure fails closed.
    """
    result = run_process(
        [
            "git",
            "merge-tree",
            "--write-tree",
            "--name-only",
            "--no-messages",
            tip,
            candidate,
        ],
        cwd=repo,
    )
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.exit_code not in (0, 1) or not lines:
        raise MergeQueueError(
            f"git merge-tree failed for {candidate} onto {tip}: "
            f"{result.stderr.strip() or f'exit {result.exit_code}'}"
        )
    tree = lines[0]
    if result.exit_code == 0:
        return tree, ()
    return None, tuple(lines[1:])


def _stack_message(
    batch: BatchRecord,
    member: BatchMemberRecord,
    stacked_so_far: Sequence[BatchMemberRecord],
) -> str:
    """The deterministic message for one merge commit of a stack."""
    members = ",".join(item.candidate_sha for item in stacked_so_far)
    return (
        f"Batch {batch.batch_id} stacks {member.lane_id} ({member.run_id})\n"
        "\n"
        f"SaberOps-Batch: {batch.batch_id}\n"
        f"SaberOps-Members: {members}\n"
    )


def _commit_tree(
    repo: Path,
    tree: str,
    *,
    first_parent: str,
    second_parent: str,
    message: str,
    created_at: str,
) -> str:
    """Write one deterministic merge commit and return its SHA."""
    env = {
        "GIT_AUTHOR_NAME": _STACK_AUTHOR_NAME,
        "GIT_AUTHOR_EMAIL": _STACK_AUTHOR_EMAIL,
        "GIT_AUTHOR_DATE": created_at,
        "GIT_COMMITTER_NAME": _STACK_AUTHOR_NAME,
        "GIT_COMMITTER_EMAIL": _STACK_AUTHOR_EMAIL,
        "GIT_COMMITTER_DATE": created_at,
    }
    result = run_process(
        [
            "git",
            "commit-tree",
            tree,
            "-p",
            first_parent,
            "-p",
            second_parent,
            "-F",
            "-",
        ],
        cwd=repo,
        env=env,
        input_text=message,
    )
    sha = result.stdout.strip()
    if not result.passed or not sha:
        raise MergeQueueError(
            "git commit-tree failed: "
            f"{result.stderr.strip() or f'exit {result.exit_code}'}"
        )
    return sha


def _verify_stack(
    repo: Path,
    *,
    batch_id: str,
    combined_sha: str,
    base_sha: str,
    changed_paths: Sequence[str],
) -> GateProtectionResult:
    """Verify gate definitions on the combined tree in a temporary worktree."""
    worktree = (
        GitManager.get_default_worktree_base(repo)
        / f"batch-{batch_id}-{uuid.uuid4().hex[:8]}"
    )
    created = GitManager.create_detached_worktree(repo, worktree, combined_sha)
    try:
        return verify_gate_definitions(
            created, base_sha, changed_paths=changed_paths
        )
    finally:
        try:
            GitManager.remove_worktree(repo, created)
        except Exception:
            _log.warning("could not remove batch verification worktree %s", created)


def _attribute_protection(
    repo: Path,
    base_sha: str,
    members: Sequence[BatchMemberRecord],
    protection: GateProtectionResult,
) -> tuple[str, ...]:
    """Members whose own change includes a flagged path or directive."""
    flagged = set(protection.tampered_paths) | {
        directive.path for directive in protection.directives
    }
    offenders: list[str] = []
    for member in members:
        changed = set(
            GitManager.get_changed_paths_between(
                repo, base_sha, member.candidate_sha
            )
        )
        if changed & flagged:
            offenders.append(member.run_id)
    return tuple(offenders)


def _abandon(
    db: Any,
    batch: BatchRecord,
    *,
    reason: str,
    attempt: int,
    payload: dict[str, Any] | None = None,
) -> BatchRecord:
    updated = _update_batch(db, batch.batch_id, status=BatchStatus.ABANDONED)
    body = {"batch_id": batch.batch_id, "reason": reason, "attempt": attempt}
    if payload:
        body.update(payload)
    _record_event(
        db,
        batch_id=batch.batch_id,
        kind=EVENT_BATCH_ABANDONED,
        event_key=f"batch_abandoned:{batch.batch_id}:{attempt}",
        payload=body,
    )
    return updated


def _candidate_stack_message(
    stack_id: str,
    member: BatchMemberRequest,
    stacked_so_far: Sequence[BatchMemberRequest],
) -> str:
    """The deterministic message for one merge commit of a review stack."""
    members = ",".join(item.candidate_sha for item in stacked_so_far)
    return (
        f"Review session {stack_id} stacks {member.lane_id} ({member.run_id})\n"
        "\n"
        f"SaberOps-Review-Session: {stack_id}\n"
        f"SaberOps-Members: {members}\n"
    )


def stack_candidates(
    repo: Path | str,
    *,
    base_sha: str,
    members: Sequence[BatchMemberRequest],
    stack_id: str,
    created_at: datetime | None = None,
) -> CandidateStack:
    """Stack candidates into one throwaway tree for a grouped review session.

    Same deterministic mechanics as :func:`stack_batch` -- ``git merge-tree``
    in the object store, fixed commit identity, the caller's ``created_at`` --
    but without a batch record, without moving a branch and without gate
    protection.  A missing candidate or one that does not descend from the base
    is dropped and named; a conflict is dropped with the paths git refused.

    The result is evidence a reviewer reads.  It is never landed; the batch
    stacker owns protection and the private ``merge/<batch_id>`` branch.
    """
    repo_path = Path(repo).expanduser().resolve()
    if not GitManager.is_git_repo(repo_path):
        raise MergeQueueError(f"not a Git repository: {repo_path}")
    if not GitManager.commit_exists(repo_path, base_sha):
        raise MergeQueueError(f"stack base {base_sha} is not a commit in {repo_path}")
    timestamp = _iso(created_at)
    tip = base_sha
    stacked: list[BatchMemberRequest] = []
    conflicts: list[BatchConflict] = []
    dropped: list[tuple[str, str]] = []
    for member in members:
        try:
            validate_candidate_sha(member.candidate_sha)
        except ValueError as exc:
            dropped.append((member.run_id, f"invalid candidate sha: {exc}"))
            continue
        if not GitManager.commit_exists(repo_path, member.candidate_sha):
            dropped.append((member.run_id, "candidate commit is missing"))
            continue
        if not GitManager.is_ancestor(repo_path, base_sha, member.candidate_sha):
            dropped.append(
                (member.run_id, "candidate does not descend from the stack base")
            )
            continue
        if GitManager.is_ancestor(repo_path, member.candidate_sha, tip):
            stacked.append(member)
            continue
        tree, paths = _merge_tree(repo_path, tip, member.candidate_sha)
        if tree is None:
            conflicts.append(BatchConflict(run_id=member.run_id, paths=paths))
            continue
        stacked.append(member)
        tip = _commit_tree(
            repo_path,
            tree,
            first_parent=tip,
            second_parent=member.candidate_sha,
            message=_candidate_stack_message(stack_id, member, stacked),
            created_at=timestamp,
        )
    return CandidateStack(
        stack_id=stack_id,
        base_sha=base_sha,
        combined_sha=tip if stacked else None,
        stacked=tuple(stacked),
        conflicts=tuple(conflicts),
        dropped=tuple(dropped),
    )


def stack_batch(db: Any, batch_id: str) -> StackResult:
    """Stack a queued (or already stacked) batch into one combined commit.

    This is the only mutation path.  It recomputes from the recorded base
    every time, drops conflicting or stale members, verifies the union of the
    stacked change against the batch base, and only then moves the private
    ``merge/<batch_id>`` branch.  A recomputation that does not reproduce the
    recorded SHA abandons the batch instead of trusting an unrecorded tree.
    """
    ensure_merge_queue_tables(db)
    batch = get_batch(db, batch_id)
    if batch is None:
        raise MergeQueueError(f"unknown batch {batch_id!r}")
    if batch.status == BatchStatus.BLOCKED:
        raise MergeQueueError(
            f"batch {batch_id} is blocked on an owner question; resolve it first"
        )
    if batch.status not in {
        BatchStatus.QUEUED,
        BatchStatus.STACKING,
        BatchStatus.STACKED,
    }:
        raise MergeQueueError(
            f"batch {batch_id} is {batch.status.value.lower()}; "
            "only a queued or stacked batch is stacked"
        )
    repo = Path(batch.target_repo)
    if not GitManager.is_git_repo(repo):
        raise MergeQueueError(f"batch repository is unreadable: {repo}")
    if not GitManager.commit_exists(repo, batch.base_sha):
        raise MergeQueueError(
            f"batch base {batch.base_sha} is not a commit in {repo}"
        )
    attempt = batch.attempts + 1
    batch = _update_batch(
        db, batch_id, status=BatchStatus.STACKING, attempts=attempt
    )
    _record_event(
        db,
        batch_id=batch_id,
        kind=EVENT_STACK_STARTED,
        event_key=f"stack_started:{batch_id}:{attempt}",
        payload={
            "batch_id": batch_id,
            "attempt": attempt,
            "base_sha": batch.base_sha,
            "recorded_combined_sha": batch.combined_sha,
        },
    )
    # Every attempt re-derives membership and member state from the base.
    for member in batch_members(db, batch_id):
        if member.status != MemberStatus.PROTECTION_BLOCKED:
            _set_member(
                db,
                batch_id=batch_id,
                run_id=member.run_id,
                status=MemberStatus.QUEUED,
            )
    active: list[BatchMemberRecord] = []
    for member in batch_members(db, batch_id):
        if not GitManager.commit_exists(repo, member.candidate_sha):
            _set_member(
                db,
                batch_id=batch_id,
                run_id=member.run_id,
                status=MemberStatus.DROPPED_EVIDENCE,
                drop_reason="candidate commit is missing",
            )
            _record_event(
                db,
                batch_id=batch_id,
                kind=EVENT_MEMBER_DROPPED,
                event_key=f"member_dropped:{batch_id}:{attempt}:{member.run_id}",
                payload={
                    "batch_id": batch_id,
                    "run_id": member.run_id,
                    "candidate_sha": member.candidate_sha,
                    "reason": "candidate commit is missing",
                },
            )
            continue
        if not GitManager.is_ancestor(repo, batch.base_sha, member.candidate_sha):
            _set_member(
                db,
                batch_id=batch_id,
                run_id=member.run_id,
                status=MemberStatus.DROPPED_EVIDENCE,
                drop_reason="candidate does not descend from the batch base",
            )
            _record_event(
                db,
                batch_id=batch_id,
                kind=EVENT_MEMBER_DROPPED,
                event_key=f"member_dropped:{batch_id}:{attempt}:{member.run_id}",
                payload={
                    "batch_id": batch_id,
                    "run_id": member.run_id,
                    "candidate_sha": member.candidate_sha,
                    "reason": "candidate does not descend from the batch base",
                },
            )
            continue
        active.append(member)
    if not active:
        abandoned = _abandon(
            db, batch, reason="no_stackable_members", attempt=attempt
        )
        return StackResult(
            batch=abandoned,
            members=batch_members(db, batch_id),
            notes=("no member survived membership checks",),
        )
    tip = batch.base_sha
    stacked: list[BatchMemberRecord] = []
    conflicts: list[BatchConflict] = []
    for member in active:
        if GitManager.is_ancestor(repo, member.candidate_sha, tip):
            _set_member(
                db,
                batch_id=batch_id,
                run_id=member.run_id,
                status=MemberStatus.STACKED,
            )
            stacked.append(member)
            _record_event(
                db,
                batch_id=batch_id,
                kind=EVENT_MEMBER_STACKED,
                event_key=f"member_stacked:{batch_id}:{attempt}:{member.run_id}",
                payload={
                    "batch_id": batch_id,
                    "run_id": member.run_id,
                    "candidate_sha": member.candidate_sha,
                    "already_present": True,
                },
            )
            continue
        tree, paths = _merge_tree(repo, tip, member.candidate_sha)
        if tree is None:
            reason = (
                f"conflicts with the stack on {', '.join(paths)}"
                if paths
                else "conflicts with the stack"
            )
            _set_member(
                db,
                batch_id=batch_id,
                run_id=member.run_id,
                status=MemberStatus.STACK_CONFLICT,
                drop_reason=reason,
            )
            conflicts.append(BatchConflict(run_id=member.run_id, paths=paths))
            _record_event(
                db,
                batch_id=batch_id,
                kind=EVENT_MEMBER_CONFLICT,
                event_key=f"member_conflict:{batch_id}:{attempt}:{member.run_id}",
                payload={
                    "batch_id": batch_id,
                    "run_id": member.run_id,
                    "candidate_sha": member.candidate_sha,
                    "paths": list(paths),
                    "reason": reason,
                },
            )
            continue
        stacked.append(member)
        tip = _commit_tree(
            repo,
            tree,
            first_parent=tip,
            second_parent=member.candidate_sha,
            message=_stack_message(batch, member, stacked),
            created_at=batch.created_at,
        )
        _set_member(
            db,
            batch_id=batch_id,
            run_id=member.run_id,
            status=MemberStatus.STACKED,
        )
        _record_event(
            db,
            batch_id=batch_id,
            kind=EVENT_MEMBER_STACKED,
            event_key=f"member_stacked:{batch_id}:{attempt}:{member.run_id}",
            payload={
                "batch_id": batch_id,
                "run_id": member.run_id,
                "candidate_sha": member.candidate_sha,
                "stack_commit": tip,
                "already_present": False,
            },
        )
    if not stacked:
        abandoned = _abandon(
            db, batch, reason="no_merged_members", attempt=attempt
        )
        return StackResult(
            batch=abandoned,
            members=batch_members(db, batch_id),
            conflicts=tuple(conflicts),
            notes=("every member conflicted with the stack",),
        )
    if batch.combined_sha is not None and batch.combined_sha != tip:
        abandoned = _abandon(
            db,
            batch,
            reason="recompute_mismatch",
            attempt=attempt,
            payload={
                "recorded_combined_sha": batch.combined_sha,
                "recomputed_combined_sha": tip,
            },
        )
        _record_event(
            db,
            batch_id=batch_id,
            kind=EVENT_STACK_RECOMPUTE_MISMATCH,
            event_key=f"stack_recompute_mismatch:{batch_id}:{attempt}",
            payload={
                "batch_id": batch_id,
                "attempt": attempt,
                "recorded_combined_sha": batch.combined_sha,
                "recomputed_combined_sha": tip,
            },
        )
        return StackResult(
            batch=abandoned,
            members=batch_members(db, batch_id),
            conflicts=tuple(conflicts),
            notes=(
                "recomputed stack does not reproduce the recorded SHA; "
                "the batch is abandoned",
            ),
        )
    union: set[str] = set()
    for member in stacked:
        union.update(
            GitManager.get_changed_paths_between(
                repo, batch.base_sha, member.candidate_sha
            )
        )
    try:
        protection = _verify_stack(
            repo,
            batch_id=batch_id,
            combined_sha=tip,
            base_sha=batch.base_sha,
            changed_paths=sorted(union),
        )
    except Exception as exc:  # an unverifiable stack fails closed
        question = f"GATE_PROTECTION_BLOCKED: GATE_BASE_UNVERIFIABLE: {exc}"
        blocked = _update_batch(db, batch_id, status=BatchStatus.BLOCKED)
        _record_event(
            db,
            batch_id=batch_id,
            kind=EVENT_STACK_PROTECTION_BLOCKED,
            event_key=f"stack_protection_blocked:{batch_id}:{attempt}",
            payload={
                "batch_id": batch_id,
                "attempt": attempt,
                "would_be_sha": tip,
                "reason": question,
                "owner_question": question,
                "attributed_run_ids": [],
            },
        )
        return StackResult(
            batch=blocked,
            members=batch_members(db, batch_id),
            conflicts=tuple(conflicts),
            owner_question=question,
            notes=("the batch base could not be verified",),
        )
    if not protection.allowed:
        offenders = _attribute_protection(
            repo, batch.base_sha, stacked, protection
        )
        for member in stacked:
            if member.run_id in offenders:
                _set_member(
                    db,
                    batch_id=batch_id,
                    run_id=member.run_id,
                    status=MemberStatus.PROTECTION_BLOCKED,
                    drop_reason=protection.reason_code,
                )
        blocked = _update_batch(db, batch_id, status=BatchStatus.BLOCKED)
        _record_event(
            db,
            batch_id=batch_id,
            kind=EVENT_STACK_PROTECTION_BLOCKED,
            event_key=f"stack_protection_blocked:{batch_id}:{attempt}",
            payload={
                "batch_id": batch_id,
                "attempt": attempt,
                "would_be_sha": tip,
                "protection": protection.as_dict(),
                "owner_question": protection.owner_question,
                "attributed_run_ids": list(offenders),
            },
        )
        return StackResult(
            batch=blocked,
            members=batch_members(db, batch_id),
            conflicts=tuple(conflicts),
            owner_question=protection.owner_question,
            notes=(protection.reason,),
        )
    ref = f"refs/heads/{batch.branch}"
    update = run_process(["git", "update-ref", ref, tip], cwd=repo)
    if not update.passed:
        raise MergeQueueError(
            f"could not move {batch.branch}: {update.stderr.strip()}"
        )
    updated = _update_batch(
        db,
        batch_id,
        status=BatchStatus.STACKED,
        combined_sha=tip,
    )
    _record_event(
        db,
        batch_id=batch_id,
        kind=EVENT_BATCH_STACKED,
        event_key=f"batch_stacked:{batch_id}:{tip}",
        payload={
            "batch_id": batch_id,
            "attempt": attempt,
            "base_sha": batch.base_sha,
            "combined_sha": tip,
            "branch": batch.branch,
            "members": [
                {
                    "lane_id": member.lane_id,
                    "run_id": member.run_id,
                    "candidate_sha": member.candidate_sha,
                }
                for member in stacked
            ],
            "dropped": [
                {
                    "run_id": conflict.run_id,
                    "paths": list(conflict.paths),
                }
                for conflict in conflicts
            ],
        },
    )
    return StackResult(
        batch=updated,
        members=batch_members(db, batch_id),
        combined_sha=tip,
        conflicts=tuple(conflicts),
    )


# ---------------------------------------------------------------------------
# The batch as a real run
# ---------------------------------------------------------------------------


def _stacked_members(db: Any, batch_id: str) -> tuple[BatchMemberRecord, ...]:
    return tuple(
        member
        for member in batch_members(db, batch_id)
        if member.status in (MemberStatus.STACKED, MemberStatus.LANDED)
    )


def _member_store(db: Any, run_id: str) -> Any:
    """The store that owns ``run_id`` (project store, else the owner store)."""
    from saberops.plan_runner import run_store

    return run_store(db, run_id)


def _batch_task(batch: BatchRecord) -> str:
    return f"integration batch {batch.batch_id}"


def _batch_run_id(batch: BatchRecord) -> str:
    return f"run_{batch.batch_id}"


def _repair_derived_review_row(db: Any, run_id: str, review: ReviewResult) -> None:
    """Make sure a derived verdict has its ``reviews`` row (idempotent)."""
    if any(item.id == review.id for item in db.get_reviews_for_run(run_id)):
        return
    db.create_review(review)


def ensure_batch_run(db: Any, batch: BatchRecord) -> tuple[Run, Attempt]:
    """Return the batch's real run and attempt, creating them once.

    The combined commit is a run whose single attempt names it, so acceptance
    keeps every existing guarantee unchanged.  The run freezes review as
    required and the target project's gate command; it inherits project
    provenance from its members.  Re-entering after a crash adopts the existing
    rows only when they name the recorded combined SHA.
    """
    if batch.combined_sha is None:
        raise MergeQueueError(f"batch {batch.batch_id} is not stacked yet")
    repo = Path(batch.target_repo)
    if batch.batch_run_id:
        existing = db.get_run(batch.batch_run_id)
        if existing is not None:
            attempts = db.get_attempts_for_run(existing.id)
            final = next(
                (
                    attempt
                    for attempt in attempts
                    if attempt.status == AttemptStatus.SUCCESS
                    and attempt.commit_sha == batch.combined_sha
                ),
                None,
            )
            if final is None:
                raise MergeQueueError(
                    f"batch run {existing.id} exists but does not name combined "
                    f"commit {batch.combined_sha}; refusing to guess"
                )
            return existing, final
    stacked = _stacked_members(db, batch.batch_id)
    if not stacked:
        raise MergeQueueError(f"batch {batch.batch_id} has no stacked member")
    representative: Run | None = None
    for member in stacked:
        store = _member_store(db, member.run_id)
        run = store.get_run(member.run_id)
        if run is None:
            raise MergeQueueError(f"member run {member.run_id} was not found")
        if representative is None:
            representative = run
            continue
        if (run.project_id or None) != (representative.project_id or None):
            raise MergeQueueError(
                f"member runs {representative.id} and {run.id} belong to "
                "different projects; one batch is one project"
            )
        if run.gate_command != representative.gate_command:
            raise MergeQueueError(
                f"member runs {representative.id} and {run.id} freeze different "
                "gate commands; one batch is one gate"
            )
        if (
            Path(run.target_repo).resolve() != Path(representative.target_repo).resolve()
        ):
            raise MergeQueueError(
                f"member runs {representative.id} and {run.id} target different "
                "repositories"
            )
    assert representative is not None
    task = _batch_task(batch)
    objective = (
        objective_id_for(representative.project_id, task)
        if representative.project_id
        else None
    )
    representative_config = run_config_for_receipt(representative)
    config = reconstruct_run_config(
        {
            "task": task,
            "target_repo": str(repo),
            "kind": "build",
            "gate_enabled": True,
            # A batch is never a way around mandatory review (ADR-0008 §1,
            # ADR-0127 §2): the engine freezes review required, always.
            "review_disabled": False,
            "review_enabled": True,
            "gate_command": representative.gate_command,
            "gate_timeout": representative_config.gate_timeout,
            "gate_scratch_mode": representative_config.gate_scratch_mode.value,
        }
    )
    now = current_iso_timestamp()
    run_id = _batch_run_id(batch)
    attempt_id = f"{run_id}_a1"
    existing_run = db.get_run(run_id)
    if existing_run is not None:
        # A previous attempt created the run but was interrupted before the
        # batch row recorded it (or before its attempt row was written).  Adopt
        # only a row that is provably this batch's run, then repair a missing
        # deterministic attempt.
        if (
            existing_run.task != task
            or existing_run.base_commit != batch.base_sha
            or Path(existing_run.target_repo).resolve() != repo.resolve()
        ):
            raise MergeQueueError(
                f"run id {run_id} already exists for another purpose; refusing"
            )
        attempts = db.get_attempts_for_run(run_id)
        final = next(
            (
                attempt
                for attempt in attempts
                if attempt.status == AttemptStatus.SUCCESS
                and attempt.commit_sha == batch.combined_sha
            ),
            None,
        )
        if final is None:
            if attempts:
                raise MergeQueueError(
                    f"run {run_id} exists but names a different candidate; refusing"
                )
            final = Attempt(
                id=attempt_id,
                run_id=run_id,
                attempt_number=1,
                provider="batch",
                model="stack",
                worktree_path=str(repo),
                branch_name=batch.branch,
                status=AttemptStatus.SUCCESS,
                commit_sha=batch.combined_sha,
                created_at=existing_run.created_at,
                completed_at=existing_run.created_at,
                project_id=existing_run.project_id,
                objective_id=existing_run.objective_id,
                base_sha=batch.base_sha,
            )
            db.create_attempt(final)
        _update_batch(db, batch.batch_id, batch_run_id=run_id)
        return existing_run, final
    run = Run(
        id=run_id,
        task=task,
        target_repo=str(repo),
        base_commit=batch.base_sha,
        tier=representative.tier,
        training_allowed=True,
        gate_command=representative.gate_command,
        status=RunStatus.COMPLETED,
        created_at=now,
        completed_at=now,
        final_attempt_id=attempt_id,
        result_summary=(
            f"Integration batch {batch.batch_id} of "
            f"{len(stacked)} reviewed lane candidates."
        ),
        config_json=json.dumps(config.as_dict()),
        project_id=representative.project_id,
        project_identity_json=representative.project_identity_json,
        objective_id=objective,
    )
    attempt = Attempt(
        id=attempt_id,
        run_id=run_id,
        attempt_number=1,
        provider="batch",
        model="stack",
        # The combined commit lives on the batch branch in the target repo;
        # there is no separate worker worktree to keep.
        worktree_path=str(repo),
        branch_name=batch.branch,
        status=AttemptStatus.SUCCESS,
        commit_sha=batch.combined_sha,
        created_at=now,
        completed_at=now,
        project_id=representative.project_id,
        objective_id=objective,
        base_sha=batch.base_sha,
    )
    db.create_run(run)
    db.create_attempt(attempt)
    _update_batch(db, batch.batch_id, batch_run_id=run_id)
    _record_event(
        db,
        batch_id=batch.batch_id,
        kind=EVENT_BATCH_RUN,
        event_key=f"batch_run:{batch.batch_id}",
        payload={
            "batch_id": batch.batch_id,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "base_sha": batch.base_sha,
            "combined_sha": batch.combined_sha,
            "members": [
                {"run_id": member.run_id, "candidate_sha": member.candidate_sha}
                for member in stacked
            ],
        },
    )
    return run, attempt


# ---------------------------------------------------------------------------
# The derived batch verdict (no second reviewer call)
# ---------------------------------------------------------------------------


_APPROVING = (ReviewVerdict.PASS, ReviewVerdict.PASS_WITH_BACKLOG)


def _member_review_problem(
    db: Any, batch: BatchRecord, member: BatchMemberRecord
) -> tuple[ReviewResult | None, str | None]:
    """Return the member's bound substantive review, or the exact blocker."""
    store = _member_store(db, member.run_id)
    run = store.get_run(member.run_id)
    if run is None:
        return None, f"member run {member.run_id} was not found"
    if run.status != RunStatus.COMPLETED:
        return None, (
            f"member run {member.run_id} is {run.status.value.lower()}, "
            "expected COMPLETED"
        )
    if run.base_commit != batch.base_sha:
        return None, (
            f"member run {member.run_id} is based on {run.base_commit[:8]}, "
            f"not the batch base {batch.base_sha[:8]}"
        )
    attempts = store.get_attempts_for_run(member.run_id)
    final = next(
        (
            attempt
            for attempt in reversed(attempts)
            if attempt.status == AttemptStatus.SUCCESS and attempt.commit_sha
        ),
        None,
    )
    if final is None or final.commit_sha != member.candidate_sha:
        return None, (
            f"member run {member.run_id} no longer has {member.candidate_sha[:8]} "
            "as its final candidate"
        )
    try:
        assert_candidate_provenance(
            run,
            final,
            extra_authorized_bases=execution_authorized_bases(store, member.run_id),
        )
    except ProvenanceError as exc:
        return None, f"member run {member.run_id} failed provenance: {exc}"
    if find_matching_rejection_event(store, member.run_id, member.candidate_sha):
        return None, (
            f"member candidate {member.candidate_sha[:8]} on run "
            f"{member.run_id} was rejected by the owner"
        )
    if identical_rejected_candidate(store, member.run_id, member.candidate_sha):
        return None, (
            f"member candidate {member.candidate_sha[:8]} on run "
            f"{member.run_id} repeats a rejected change"
        )
    pending = undelivered_notes_for_run(store, member.run_id)
    if pending:
        return None, (
            f"member run {member.run_id} still owes a steering note that never "
            "reached its worker"
        )
    from saberops.jobs.dependencies import run_is_accepted

    if run_is_accepted(store, member.run_id):
        return None, f"member run {member.run_id} was already accepted"
    bound = bound_review(store, member.run_id, member.candidate_sha)
    if bound is None:
        return None, (
            f"member candidate {member.candidate_sha[:8]} on run "
            f"{member.run_id} has no candidate-linked review"
        )
    if bound.review.verdict not in _APPROVING:
        return None, (
            f"member candidate {member.candidate_sha[:8]} on run "
            f"{member.run_id} has review verdict {bound.review.verdict.value}, "
            "not a substantive approval"
        )
    return bound.review, None


def derive_batch_review(
    db: Any, batch: BatchRecord
) -> tuple[ReviewResult | None, str | None]:
    """Return the batch's derived verdict bound to the combined commit.

    It is the deterministic conjunction of every stacked member's
    candidate-linked review: it can only preserve an approval the members
    already earned, never manufacture one.  The result is recorded once as a
    ``reviews`` row plus a ``review_session_batch`` event naming its member
    reviews -- no dispatch row, because no reviewer call happened.
    """
    from saberops.review_binding import derived_batch_review_for

    combined = batch.combined_sha
    if combined is None or batch.batch_run_id is None:
        raise MergeQueueError(f"batch {batch.batch_id} has no stacked run yet")
    existing = derived_batch_review_for(db, batch.batch_run_id, combined)
    if existing is not None:
        _repair_derived_review_row(db, batch.batch_run_id, existing.review)
        return existing.review, None
    stacked = _stacked_members(db, batch.batch_id)
    if not stacked:
        return None, f"batch {batch.batch_id} has no stacked member"
    reviews: list[tuple[BatchMemberRecord, ReviewResult]] = []
    for member in stacked:
        review, problem = _member_review_problem(db, batch, member)
        if problem is not None:
            _record_event(
                db,
                batch_id=batch.batch_id,
                kind=EVENT_REVIEW_DERIVATION_FAILED,
                event_key=f"review_derivation_failed:{batch.batch_id}:{combined}",
                payload={
                    "batch_id": batch.batch_id,
                    "combined_sha": combined,
                    "run_id": member.run_id,
                    "candidate_sha": member.candidate_sha,
                    "reason": problem,
                },
            )
            return None, problem
        assert review is not None
        reviews.append((member, review))
    verdict = (
        ReviewVerdict.PASS_WITH_BACKLOG
        if any(review.verdict == ReviewVerdict.PASS_WITH_BACKLOG for _, review in reviews)
        else ReviewVerdict.PASS
    )
    member_review_ids = [review.id for _, review in reviews]
    member_run_ids = [member.run_id for member, _ in reviews]
    summary = (
        f"Derived batch verdict for {batch.batch_id}: {len(reviews)} member "
        f"reviews ({', '.join(member_review_ids)}) all substantive; no second "
        "reviewer call (ADR-0008 as amended by ADR-0127)."
    )
    details = "\n\n".join(
        f"Member {member.lane_id} ({member.run_id}) candidate "
        f"{member.candidate_sha[:8]}: review {review.id} "
        f"{review.verdict.value} -- {review.summary}"
        for member, review in reviews
    )
    created_at = current_iso_timestamp()
    review = ReviewResult(
        id=f"rev_{batch.batch_id}",
        run_id=batch.batch_run_id,
        provider="batch",
        model="derived",
        verdict=verdict,
        summary=summary,
        details=details,
        created_at=created_at,
    )
    _repair_derived_review_row(db, batch.batch_run_id, review)
    db.record_event(
        batch.batch_run_id,
        DERIVED_BATCH_REVIEW_EVENT,
        payload={
            "review_id": review.id,
            "verdict": verdict.value,
            "provider": review.provider,
            "model": review.model,
            "summary": summary,
            "details": details,
            "created_at": created_at,
            "derived": True,
            "batch_id": batch.batch_id,
            "candidate_sha": combined,
            "base_sha": batch.base_sha,
            "member_review_ids": member_review_ids,
            "member_run_ids": member_run_ids,
            "session_id": batch.session_id,
            "cross_lane_findings": ["NONE"],
        },
    )
    return review, None


# ---------------------------------------------------------------------------
# The stack gate
# ---------------------------------------------------------------------------


def _gate_evidence_dir(repo: Path) -> Path:
    """The project's durable gate-evidence directory for ``repo``."""
    from saberops.project import (
        ProjectIdentity,
        bind_project_state_dir,
        compute_project_identity,
    )

    identity = compute_project_identity(repo)
    if not isinstance(identity, ProjectIdentity):  # pragma: no cover - defensive
        raise MergeQueueError(f"cannot resolve project identity for {repo}")
    return bind_project_state_dir(identity) / "gate-evidence" / "candidates"


def _changed_paths_for(
    repo: Path, base_sha: str, members: Sequence[BatchMemberRecord]
) -> tuple[str, ...]:
    union: set[str] = set()
    for member in members:
        try:
            union.update(
                GitManager.get_changed_paths_between(
                    repo, base_sha, member.candidate_sha
                )
            )
        except Exception:  # noqa: BLE001 - changed paths are evidence only
            continue
    return tuple(sorted(union))


def _refuse_batch_gate(batch: BatchRecord, reason: str) -> NoReturn:
    raise MergeQueueError(
        f"cannot gate batch {batch.batch_id}: {reason}"
    )


def gate_batch(
    db: Any,
    batch_id: str,
    *,
    runner: GateRunner | None = None,
    now: datetime | None = None,
) -> BatchGateResult:
    """Run the stack gate on the combined commit and record its receipt.

    The gate runs on a temporary worktree at exactly ``combined_sha`` with the
    same ``GateRunner`` acceptance uses, so a passing result is an ADR-0010
    receipt for that base, candidate, command and configuration.  The target
    branch is never touched here.  A valid receipt already on the batch run is
    reused instead of running a second gate.
    """
    ensure_merge_queue_tables(db)
    batch = get_batch(db, batch_id)
    if batch is None:
        raise MergeQueueError(f"unknown batch {batch_id!r}")
    if batch.status in (BatchStatus.ABANDONED, BatchStatus.UNDONE):
        raise MergeQueueError(
            f"batch {batch_id} is {batch.status.value.lower()}; nothing to gate"
        )
    if batch.status == BatchStatus.BLOCKED:
        raise MergeQueueError(
            f"batch {batch_id} is blocked on an owner question; resolve it first"
        )
    if batch.combined_sha is None:
        raise MergeQueueError(
            f"batch {batch_id} is not stacked; run `orch batch stack` first"
        )
    repo = Path(batch.target_repo)
    if not GitManager.is_git_repo(repo):
        _refuse_batch_gate(batch, f"repository {repo} is unreadable")
    if GitManager.get_ref_commit(repo, batch.branch) != batch.combined_sha:
        _refuse_batch_gate(
            batch, f"branch {batch.branch} does not name {batch.combined_sha}"
        )
    if GitManager.get_current_branch(repo) != batch.target_branch:
        _refuse_batch_gate(
            batch,
            f"target is not on '{batch.target_branch}'; refusing to gate for another checkout",
        )
    if not GitManager.is_clean(repo):
        _refuse_batch_gate(batch, f"target repository {repo} is not clean")
    head = GitManager.get_head_commit(repo)
    if head not in (batch.base_sha, batch.combined_sha):
        _refuse_batch_gate(
            batch,
            f"target HEAD moved from the batch base {batch.base_sha[:8]}; "
            "re-stack before gating",
        )
    run, attempt = ensure_batch_run(db, batch)
    existing = find_valid_receipt(
        db, run, candidate_sha=batch.combined_sha, now=now
    )
    if existing is not None:
        digest = str(existing.get("receipt_digest") or "")
        updated = _update_batch(
            db,
            batch_id,
            status=BatchStatus.PASSED,
            gate_receipt_digest=digest or None,
            now=now,
        )
        return BatchGateResult(
            batch=updated,
            passed=True,
            receipt_digest=digest or None,
            reused=True,
            notes=("reused the recorded ADR-0010 receipt",),
        )
    config = run_config_for_receipt(run)
    stacked = _stacked_members(db, batch_id)
    evidence_dir = _gate_evidence_dir(repo)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    _update_batch(db, batch_id, status=BatchStatus.GATING, now=now)
    _record_event(
        db,
        batch_id=batch_id,
        kind=EVENT_BATCH_GATE_STARTED,
        event_key=f"batch_gate_started:{batch_id}:{batch.combined_sha}",
        payload={
            "batch_id": batch_id,
            "run_id": run.id,
            "candidate_sha": batch.combined_sha,
            "base_sha": batch.base_sha,
            "members": [member.run_id for member in stacked],
        },
    )
    worktree = (
        GitManager.get_default_worktree_base(repo)
        / f"batch-gate-{batch_id}-{uuid.uuid4().hex[:8]}"
    )
    created = GitManager.create_detached_worktree(repo, worktree, batch.combined_sha)
    request = GateRunnerRequest(
        target_repo=created,
        gate_command=config.gate_command,
        timeout=config.gate_timeout,
        frozen_gate_scratch_mode=config.gate_scratch_mode,
        candidate_sha=batch.combined_sha,
        expected_post_gate_sha=batch.combined_sha,
        evidence_dir=evidence_dir,
        log_digest_label=f"gate-{run.id}",
        base_sha=batch.base_sha,
        changed_files=_changed_paths_for(repo, batch.base_sha, stacked),
    )
    receipt: GateReceipt | None = None
    failure: str | None = None
    try:
        active_runner = runner if runner is not None else GateRunner()
        try:
            receipt = active_runner.run(
                request,
                post_gate_sha_resolver=lambda: (
                    GitManager.get_head_commit(created),
                    GitManager.is_clean(created),
                ),
            )
        except GateScratchPreflightError as exc:
            failure = f"stack gate preflight blocked: {exc}"
        except GateRunnerInfrastructureError as exc:
            failure = f"stack gate infrastructure failure: {exc}"
        except Exception as exc:  # noqa: BLE001 - fail closed, no second launch
            failure = f"stack gate raised unexpected exception: {exc}"
    finally:
        try:
            GitManager.remove_worktree(repo, created)
        except Exception:  # noqa: BLE001 - cleanup never rewrites a verdict
            _log.warning("could not remove batch gate worktree %s", created)
    if receipt is not None and failure is None:
        try:
            db.record_event(run.id, "gate_receipt", payload=receipt.as_dict())
        except Exception as exc:  # noqa: BLE001 - evidence failure fails closed
            failure = f"stack gate receipt event persistence failed: {exc}"
    if receipt is not None and failure is None and receipt.passed() and (
        receipt.post_gate_candidate_sha != batch.combined_sha
        or not receipt.post_gate_worktree_clean
    ):
        failure = (
            "stack gate exited 0 but unexpectedly mutated its worktree "
            f"(HEAD={receipt.post_gate_candidate_sha[:8]}, "
            f"clean={receipt.post_gate_worktree_clean})"
        )
    if receipt is not None and failure is None:
        passed = receipt.passed()
        receipt_body: dict[str, Any] | None = None
        try:
            receipt_body = record_receipt(
                db,
                run_id=run.id,
                attempt_id=attempt.id,
                config=config,
                base_sha=batch.base_sha,
                candidate_sha=batch.combined_sha,
                started_at=receipt.start_timestamp,
                finished_at=receipt.end_timestamp,
                passed=passed,
            )
        except Exception as exc:  # noqa: BLE001 - no receipt means no skip
            failure = f"stack gate receipt persistence failed: {exc}"
            passed = False
            receipt_body = None
        receipt_digest = (
            str(receipt_body.get("receipt_digest") or "")
            if receipt_body is not None
            else None
        )
        if failure is None and passed:
            updated = _update_batch(
                db,
                batch_id,
                status=BatchStatus.PASSED,
                gate_receipt_digest=receipt_digest or None,
                now=now,
            )
            _record_event(
                db,
                batch_id=batch_id,
                kind=EVENT_BATCH_GATE_PASSED,
                event_key=f"batch_gate_passed:{batch_id}:{batch.combined_sha}",
                payload={
                    "batch_id": batch_id,
                    "run_id": run.id,
                    "candidate_sha": batch.combined_sha,
                    "base_sha": batch.base_sha,
                    "receipt_digest": receipt_digest,
                    "gate_command": config.gate_command,
                },
            )
            return BatchGateResult(
                batch=updated,
                passed=True,
                receipt_digest=receipt_digest or None,
                receipt=receipt,
            )
        if failure is None:
            failure = (
                f"stack gate failed (exit code {receipt.exit_code})"
            )
    if failure is None:
        failure = "stack gate produced no receipt"
    failed = _update_batch(db, batch_id, status=BatchStatus.GATE_FAILED, now=now)
    _record_event(
        db,
        batch_id=batch_id,
        kind=EVENT_BATCH_GATE_FAILED,
        event_key=f"batch_gate_failed:{batch_id}:{batch.combined_sha}",
        payload={
            "batch_id": batch_id,
            "run_id": run.id,
            "candidate_sha": batch.combined_sha,
            "base_sha": batch.base_sha,
            "failure": failure,
            "exit_code": receipt.exit_code if receipt is not None else None,
            "stderr_excerpt": (
                receipt.stderr_excerpt if receipt is not None else ""
            ),
        },
    )
    return BatchGateResult(
        batch=failed,
        passed=False,
        receipt=receipt,
        failure=failure,
        notes=("the target branch was not moved",),
    )


# ---------------------------------------------------------------------------
# Acceptance and whole-batch undo
# ---------------------------------------------------------------------------


def _member_acceptance_payload(
    batch: BatchRecord,
    member: BatchMemberRecord,
    *,
    final_branch: str,
) -> dict[str, Any]:
    return {
        "candidate_sha": member.candidate_sha,
        "via_batch": batch.batch_id,
        "batch_candidate_sha": batch.combined_sha,
        "base_sha": batch.base_sha,
        "final_branch": final_branch,
        "target_repo": batch.target_repo,
    }


def _record_member_accepted(
    db: Any,
    batch: BatchRecord,
    member: BatchMemberRecord,
    *,
    final_branch: str,
) -> None:
    """Record one member's acceptance once, on the store that holds its run."""
    store = _member_store(db, member.run_id)
    payload = _member_acceptance_payload(batch, member, final_branch=final_branch)
    already = [
        event
        for event in store.get_events_by_type(member.run_id, "run_accepted")
        if isinstance(event.payload, dict)
        and event.payload.get("candidate_sha") == member.candidate_sha
        and event.payload.get("via_batch") == batch.batch_id
    ]
    if not already:
        store.record_event(member.run_id, "run_accepted", payload=dict(payload))
    _record_event(
        db,
        batch_id=batch.batch_id,
        kind=EVENT_MEMBER_ACCEPTED,
        event_key=f"member_accepted:{batch.batch_id}:{member.run_id}",
        payload={"batch_id": batch.batch_id, **payload},
    )
    _set_member(
        db,
        batch_id=batch.batch_id,
        run_id=member.run_id,
        status=MemberStatus.LANDED,
    )


def _safe_head(repo: Path) -> str | None:
    try:
        return GitManager.get_head_commit(repo)
    except Exception:  # noqa: BLE001 - a diagnostic never replaces the failure
        return None


def accept_batch(
    db: Any,
    batch_id: str,
    *,
    gate_timeout: float | None = None,
    runner: GateRunner | None = None,
    now: datetime | None = None,
) -> BatchAcceptResult:
    """Gate and accept a stacked batch as one owner action.

    Review is derived first (fail closed), then the stack gate runs on the
    combined commit, then :meth:`AcceptEngine.accept_run` installs it with one
    compare-and-swap and skips its duplicate gate through the recorded receipt.
    Only after the batch acceptance is durable are the member ``run_accepted``
    records written, so lanes and dependants turn accepted exactly when the
    target does.  Re-entering after an interruption resumes from the recorded
    state; a combined commit already installed is completed through the
    engine's ``already_installed`` path.
    """
    ensure_merge_queue_tables(db)
    batch = get_batch(db, batch_id)
    if batch is None:
        raise MergeQueueError(f"unknown batch {batch_id!r}")
    if batch.status == BatchStatus.UNDONE:
        raise MergeQueueError(
            f"batch {batch_id} was undone; create a new batch from the "
            "candidate-ready lanes"
        )
    if batch.status == BatchStatus.ABANDONED:
        raise MergeQueueError(f"batch {batch_id} was abandoned")
    if batch.status == BatchStatus.BLOCKED:
        raise MergeQueueError(
            f"batch {batch_id} is blocked on an owner question; resolve it first"
        )
    if batch.status == BatchStatus.LANDED:
        final_branch = GitManager.get_current_branch(
            Path(batch.target_repo)
        ) or batch.target_branch
        for member in _stacked_members(db, batch_id):
            _record_member_accepted(
                db, batch, member, final_branch=final_branch
            )
        return BatchAcceptResult(
            batch=get_batch(db, batch_id) or batch,
            accepted=True,
            final_sha=batch.combined_sha,
            final_branch=final_branch,
            gate_passed=True,
            receipt_digest=batch.gate_receipt_digest,
            summary=(
                f"Batch {batch_id} was already landed at "
                f"{(batch.combined_sha or '')[:8]}."
            ),
            members=batch_members(db, batch_id),
        )
    if batch.combined_sha is None:
        raise MergeQueueError(
            f"batch {batch_id} is not stacked; run `orch batch stack` first"
        )
    repo = Path(batch.target_repo)
    run, _attempt = ensure_batch_run(db, batch)
    batch = get_batch(db, batch_id)
    assert batch is not None
    review, problem = derive_batch_review(db, batch)
    if review is None:
        _record_event(
            db,
            batch_id=batch_id,
            kind=EVENT_BATCH_ACCEPT_FAILED,
            event_key=f"batch_accept_failed:{batch_id}:review",
            payload={
                "batch_id": batch_id,
                "stage": "review",
                "reason": problem,
            },
        )
        return BatchAcceptResult(
            batch=batch,
            accepted=False,
            error=f"batch review evidence is incomplete: {problem}",
            members=batch_members(db, batch_id),
        )
    gate = gate_batch(db, batch_id, runner=runner, now=now)
    if not gate.passed:
        return BatchAcceptResult(
            batch=gate.batch,
            accepted=False,
            receipt_digest=gate.receipt_digest,
            error=gate.failure or "the stack gate did not pass",
            members=batch_members(db, batch_id),
        )
    batch = _update_batch(db, batch_id, status=BatchStatus.LANDING, now=now)
    _record_event(
        db,
        batch_id=batch_id,
        kind=EVENT_BATCH_ACCEPTED,
        event_key=f"batch_landing:{batch_id}",
        payload={
            "batch_id": batch_id,
            "stage": "landing",
            "combined_sha": batch.combined_sha,
            "base_sha": batch.base_sha,
        },
    )
    engine = AcceptEngine(db=db)
    try:
        accepted = engine.accept_run(
            run.id,
            gate_timeout=(
                gate_timeout
                if gate_timeout is not None
                else run_config_for_receipt(run).gate_timeout
            ),
        )
    except Exception as exc:  # noqa: BLE001 - the batch record reports the refusal
        head = _safe_head(repo)
        target_unchanged = head == batch.base_sha
        updated = _update_batch(
            db,
            batch_id,
            status=BatchStatus.PASSED if target_unchanged else BatchStatus.BLOCKED,
            now=now,
        )
        _record_event(
            db,
            batch_id=batch_id,
            kind=EVENT_BATCH_ACCEPT_FAILED,
            event_key=f"batch_accept_failed:{batch_id}:accept",
            payload={
                "batch_id": batch_id,
                "stage": "accept",
                "reason": str(exc),
                "head_sha": head,
                "base_sha": batch.base_sha,
            },
        )
        return BatchAcceptResult(
            batch=updated,
            accepted=False,
            final_sha=head,
            receipt_digest=batch.gate_receipt_digest,
            gate_passed=True,
            error=f"accepting batch {batch_id} failed: {exc}",
            members=batch_members(db, batch_id),
        )
    final_branch = accepted.final_branch
    try:
        for member in _stacked_members(db, batch_id):
            _record_member_accepted(
                db, batch, member, final_branch=final_branch
            )
    except Exception as exc:  # noqa: BLE001 - leave LANDING so a retry resumes
        _record_event(
            db,
            batch_id=batch_id,
            kind=EVENT_BATCH_ACCEPT_FAILED,
            event_key=f"batch_accept_failed:{batch_id}:member_events",
            payload={
                "batch_id": batch_id,
                "stage": "member_accepted_events",
                "reason": str(exc),
                "combined_sha": batch.combined_sha,
            },
        )
        return BatchAcceptResult(
            batch=get_batch(db, batch_id) or batch,
            accepted=False,
            final_sha=accepted.final_sha,
            final_branch=final_branch,
            receipt_digest=batch.gate_receipt_digest,
            gate_passed=True,
            error=(
                "the batch landed but recording a member acceptance failed; "
                f"re-run `orch batch accept {batch_id}` to finish: {exc}"
            ),
            members=batch_members(db, batch_id),
        )
    updated = _update_batch(db, batch_id, status=BatchStatus.LANDED, now=now)
    _record_event(
        db,
        batch_id=batch_id,
        kind=EVENT_BATCH_ACCEPTED,
        event_key=f"batch_accepted:{batch_id}:{batch.combined_sha}",
        payload={
            "batch_id": batch_id,
            "run_id": run.id,
            "candidate_sha": batch.combined_sha,
            "base_sha": batch.base_sha,
            "final_branch": final_branch,
            "receipt_digest": batch.gate_receipt_digest,
            "members": [
                {
                    "run_id": member.run_id,
                    "candidate_sha": member.candidate_sha,
                }
                for member in _stacked_members(db, batch_id)
            ],
        },
    )
    return BatchAcceptResult(
        batch=updated,
        accepted=True,
        final_sha=accepted.final_sha,
        final_branch=final_branch,
        gate_passed=True,
        receipt_digest=batch.gate_receipt_digest,
        summary=accepted.summary,
        members=batch_members(db, batch_id),
    )


def undo_batch(db: Any, batch_id: str) -> BatchUndoResult:
    """Restore the target to the batch base and mark every member undone.

    Undo is whole-batch only: one commit cannot be lifted out of the middle of
    a landed history, and the refusal says so.  The combined commit stays on
    its batch branch, every member candidate branch is untouched, and a member
    can be accepted individually afterwards because its acceptance record is
    now explicitly undone.
    """
    ensure_merge_queue_tables(db)
    batch = get_batch(db, batch_id)
    if batch is None:
        raise MergeQueueError(f"unknown batch {batch_id!r}")
    if batch.status != BatchStatus.LANDED:
        return BatchUndoResult(
            batch=batch,
            undone=False,
            reason=(
                f"batch {batch_id} is {batch.status.value.lower()}; only a "
                "landed batch can be undone"
            ),
            members=batch_members(db, batch_id),
        )
    combined = batch.combined_sha
    if combined is None:
        return BatchUndoResult(
            batch=batch,
            undone=False,
            reason="the landed batch names no combined commit; refusing to guess",
            members=batch_members(db, batch_id),
        )
    repo = Path(batch.target_repo)
    branch = batch.target_branch
    try:
        if not GitManager.is_clean(repo):
            raise MergeQueueError(
                f"target repository '{repo}' is not clean; refusing to move "
                "the branch under uncommitted work"
            )
        current_branch = GitManager.get_current_branch(repo)
        if current_branch != branch:
            raise MergeQueueError(
                f"target is on '{current_branch}', not the batch branch "
                f"'{branch}'; refusing to move an unrelated checkout"
            )
        head = GitManager.get_head_commit(repo)
        if head != combined:
            raise MergeQueueError(
                f"target HEAD is {head[:8]}, not the landed batch candidate "
                f"{combined[:8]}; later work is preserved"
            )
        GitManager.compare_and_swap_ref(
            repo,
            f"refs/heads/{branch}",
            expected_old_sha=combined,
            new_target_sha=batch.base_sha,
        )
        GitManager.sync_index_worktree(repo)
        restored = GitManager.get_head_commit(repo)
        if restored != batch.base_sha:
            raise MergeQueueError(
                "target ref changed after the undo compare-and-swap"
            )
    except Exception as exc:  # noqa: BLE001 - a refusal is a value, not a crash
        return BatchUndoResult(
            batch=batch,
            undone=False,
            reason=str(exc),
            final_branch=branch,
            members=batch_members(db, batch_id),
        )
    if batch.batch_run_id:
        db.record_event(
            batch.batch_run_id,
            "accept_undone",
            payload={
                "candidate_sha": combined,
                "restored_sha": batch.base_sha,
                "final_branch": branch,
                "kept_branch": batch.branch,
                "target_repo": batch.target_repo,
                "via_batch": batch.batch_id,
            },
        )
    for member in batch_members(db, batch_id):
        if member.status != MemberStatus.LANDED:
            continue
        store = _member_store(db, member.run_id)
        attempts = store.get_attempts_for_run(member.run_id)
        kept_branch = next(
            (
                attempt.branch_name
                for attempt in attempts
                if attempt.commit_sha == member.candidate_sha and attempt.branch_name
            ),
            None,
        )
        store.record_event(
            member.run_id,
            "accept_undone",
            payload={
                "candidate_sha": member.candidate_sha,
                "restored_sha": batch.base_sha,
                "final_branch": branch,
                "kept_branch": kept_branch,
                "target_repo": batch.target_repo,
                "via_batch": batch.batch_id,
                "batch_candidate_sha": combined,
            },
        )
        _record_event(
            db,
            batch_id=batch_id,
            kind=EVENT_MEMBER_UNDONE,
            event_key=f"member_undone:{batch_id}:{member.run_id}",
            payload={
                "batch_id": batch_id,
                "run_id": member.run_id,
                "candidate_sha": member.candidate_sha,
                "restored_sha": batch.base_sha,
            },
        )
        _set_member(
            db,
            batch_id=batch_id,
            run_id=member.run_id,
            status=MemberStatus.UNDONE,
        )
    updated = _update_batch(db, batch_id, status=BatchStatus.UNDONE)
    _record_event(
        db,
        batch_id=batch_id,
        kind=EVENT_BATCH_UNDONE,
        event_key=f"batch_undone:{batch_id}:{combined}",
        payload={
            "batch_id": batch_id,
            "candidate_sha": combined,
            "restored_sha": batch.base_sha,
            "final_branch": branch,
            "kept_branch": batch.branch,
        },
    )
    return BatchUndoResult(
        batch=updated,
        undone=True,
        reason=(
            f"restored '{branch}' to {batch.base_sha[:8]}; batch {batch_id} "
            "was one commit, so every member is undone together"
        ),
        restored_sha=batch.base_sha,
        final_branch=branch,
        kept_branch=batch.branch,
        members=batch_members(db, batch_id),
    )


def reject_batch(
    db: Any, batch_id: str, *, note: str | None = None
) -> BatchRecord:
    """Abandon a batch without touching the target or any member candidate."""
    ensure_merge_queue_tables(db)
    batch = get_batch(db, batch_id)
    if batch is None:
        raise MergeQueueError(f"unknown batch {batch_id!r}")
    if batch.status == BatchStatus.LANDED:
        raise MergeQueueError(
            f"batch {batch_id} already landed; use `orch batch undo {batch_id}`"
        )
    if batch.status in (BatchStatus.ABANDONED, BatchStatus.UNDONE):
        raise MergeQueueError(
            f"batch {batch_id} is already {batch.status.value.lower()}"
        )
    for member in batch_members(db, batch_id):
        if member.status in (MemberStatus.STACKED, MemberStatus.QUEUED):
            _set_member(
                db,
                batch_id=batch_id,
                run_id=member.run_id,
                status=MemberStatus.CANCELLED,
                drop_reason=note or "owner rejected the batch",
            )
    updated = _update_batch(db, batch_id, status=BatchStatus.ABANDONED)
    _record_event(
        db,
        batch_id=batch_id,
        kind=EVENT_BATCH_REJECTED,
        event_key=f"batch_rejected:{batch_id}",
        payload={
            "batch_id": batch_id,
            "note": note,
            "members": [member.run_id for member in batch_members(db, batch_id)],
        },
    )
    return updated


# ---------------------------------------------------------------------------
# Owner-facing projections
# ---------------------------------------------------------------------------


def get_batch_for_run(db: Any, run_id: str) -> BatchRecord | None:
    """The batch whose real run is ``run_id``, if any."""
    ensure_merge_queue_tables(db)
    with _owner_conn(db) as conn:
        row = conn.execute(
            "SELECT * FROM merge_batches WHERE batch_run_id = ?", (run_id,)
        ).fetchone()
    return BatchRecord.from_row(row) if row is not None else None


def batch_for_member_run(
    db: Any, run_id: str
) -> tuple[BatchRecord, BatchMemberRecord] | None:
    """The batch membership of a member run, if any (newest batch first)."""
    ensure_merge_queue_tables(db)
    with _owner_conn(db) as conn:
        rows = conn.execute(
            "SELECT batch_id FROM merge_batch_members WHERE run_id = ?"
            " ORDER BY rowid DESC",
            (run_id,),
        ).fetchall()
    for row in rows:
        batch = get_batch(db, str(row["batch_id"]))
        if batch is None:
            continue
        for member in batch_members(db, batch.batch_id):
            if member.run_id == run_id:
                return batch, member
    return None


def list_batches(
    db: Any, *, project_id: str | None = None, limit: int = 50
) -> tuple[BatchRecord, ...]:
    """Return the newest batches, optionally for one project."""
    ensure_merge_queue_tables(db)
    capped = max(1, min(int(limit), 500))
    with _owner_conn(db) as conn:
        if project_id is None:
            rows = conn.execute(
                "SELECT * FROM merge_batches ORDER BY created_at DESC, batch_id DESC"
                " LIMIT ?",
                (capped,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM merge_batches WHERE project_id = ?"
                " ORDER BY created_at DESC, batch_id DESC LIMIT ?",
                (project_id, capped),
            ).fetchall()
    return tuple(BatchRecord.from_row(row) for row in rows)


def batch_projection(db: Any, batch_id: str) -> dict[str, Any] | None:
    """Read-only projection for ``orch batch show`` (no mutation)."""
    batch = get_batch(db, batch_id)
    if batch is None:
        return None
    from dataclasses import asdict

    from saberops.review_binding import derived_batch_review_for

    members = batch_members(db, batch_id)
    events = batch_events(db, batch_id)
    review: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None
    if batch.batch_run_id:
        if batch.combined_sha:
            derived = derived_batch_review_for(
                db, batch.batch_run_id, batch.combined_sha
            )
            if derived is not None:
                review = {
                    "review_id": derived.review.id,
                    "verdict": derived.review.verdict.value,
                    "derived": True,
                    "batch_id": derived.batch_id,
                    "member_review_ids": list(derived.member_review_ids),
                    "member_run_ids": list(derived.member_run_ids),
                    "summary": derived.review.summary,
                }
        run = db.get_run(batch.batch_run_id)
        if run is not None and batch.combined_sha:
            try:
                receipt = find_valid_receipt(
                    db, run, candidate_sha=batch.combined_sha
                )
            except Exception:  # noqa: BLE001 - projection never guesses
                receipt = None
    return {
        "batch": asdict(batch),
        "members": [asdict(member) for member in members],
        "review": review,
        "gate_receipt": receipt,
        "events": [
            {
                "id": event.id,
                "kind": event.kind,
                "created_at": event.created_at,
                "payload": event.payload,
            }
            for event in events
        ],
    }
