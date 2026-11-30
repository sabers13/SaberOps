"""Ordered batch records and a deterministic stacker for landing together.

What this module is
-------------------
A **batch** is the durable record of several reviewed lane candidates that
share one base and one target, in landing order.  This module owns exactly two
things:

1. the owner-database rows a batch is made of
   (:func:`ensure_merge_queue_tables`, :func:`create_batch`), and
2. stacking those candidates into **one combined commit** without resolving a
   single conflict (:func:`stack_batch`).

It never runs a gate, never accepts, never moves the target branch and never
pushes.  A stacked batch is evidence for the acceptance lane that follows;
until then it is only a private branch ``merge/<batch_id>`` and its records.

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

What this module deliberately does not do
-----------------------------------------
No review session, no gate run, no acceptance, no undo, no scheduler hook.
Grouped review stays off (``review_session_max_lanes`` default 1) and no batch
is formed automatically; the owner creates one explicitly with ``orch batch
create`` and stacks it with ``orch batch stack``.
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
from typing import Any

from saberops.gate_runner import GateProtectionResult, verify_gate_definitions
from saberops.git import GitManager, validate_candidate_sha
from saberops.process import run_process
from saberops.project import canonical_repo_root

__all__ = [
    "BATCH_BRANCH_PREFIX",
    "EVENT_BATCH_ABANDONED",
    "EVENT_BATCH_CREATED",
    "EVENT_BATCH_STACKED",
    "EVENT_MEMBER_CONFLICT",
    "EVENT_MEMBER_DROPPED",
    "EVENT_MEMBER_STACKED",
    "EVENT_STACK_PROTECTION_BLOCKED",
    "EVENT_STACK_RECOMPUTE_MISMATCH",
    "EVENT_STACK_STARTED",
    "MIN_BATCH",
    "BatchConflict",
    "BatchEvent",
    "BatchMemberRecord",
    "BatchMemberRequest",
    "BatchRecord",
    "BatchStatus",
    "CandidateStack",
    "MemberStatus",
    "MergeQueueError",
    "StackResult",
    "batch_events",
    "batch_members",
    "create_batch",
    "ensure_merge_queue_tables",
    "get_batch",
    "lane_for_run",
    "stack_batch",
    "stack_candidates",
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


class MergeQueueError(ValueError):
    """Refusal or failure while recording or stacking a batch."""


class BatchStatus(StrEnum):
    """Lifecycle of one batch record.

    ``STACKED`` is this module's own stopping point: a combined commit exists
    and is verified, but no gate has run and nothing has been accepted.  The
    later states are reserved for the acceptance lane and are never written
    here.
    """

    QUEUED = "QUEUED"
    STACKING = "STACKING"
    STACKED = "STACKED"
    REVIEWING = "REVIEWING"
    GATING = "GATING"
    PASSED = "PASSED"
    LANDING = "LANDING"
    LANDED = "LANDED"
    BLOCKED = "BLOCKED"
    ABANDONED = "ABANDONED"


class MemberStatus(StrEnum):
    """Outcome of one member in the most recent stack attempt."""

    QUEUED = "QUEUED"
    STACKED = "STACKED"
    REVIEW_BLOCKED = "REVIEW_BLOCKED"
    STACK_CONFLICT = "STACK_CONFLICT"
    DROPPED_EVIDENCE = "DROPPED_EVIDENCE"
    GATE_SUSPECT = "GATE_SUSPECT"
    PROTECTION_BLOCKED = "PROTECTION_BLOCKED"
    LANDED = "LANDED"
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
