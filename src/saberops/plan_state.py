"""The rendered plan state (``STATE.md``).

What this module is
-------------------
One pure projection of an activated plan and one Markdown renderer.  The same
projection serves three callers so they can never disagree:

* the canonical state file ``<owner state dir>/plans/<project>/<plan>/state.md``
  that the scheduler tick renders, and the git-ignored ``STATE.md`` symlink the
  owner reads in the checkout;
* ``orch plan-file status``;
* the read-only MCP ``plan_status`` tool and the plan form of ``catch_up``.

Every value comes from durable records: the immutable plan revision, the
``plans``/``plan_lanes`` rows, jobs, runs, attempts, checks, reviews and the
``run_accepted`` events.  Nothing here invents progress, and nothing here acts
on the view.  Acceptance, dispatch and repair stay exactly where they are.
The landing order (wave, then lane id), ``stale`` marking and the
``refresh-failed`` outcome are derived the same way, from the lane's current run
and the ``plan_lane_refreshed`` / ``plan_lane_refresh_failed`` events.

Placement matters (ADR-0015).  The canonical file lives outside the repository
so a render never moves the target ``HEAD``; the in-repo view is a symlink
listed in ``.git/info/exclude`` so ``git status --porcelain`` stays empty and
acceptance keeps working.  The link is created only by :func:`adopt_state_file`
and only in the canonical checkout, never in a worker worktree.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from saberops.git import GitManager
from saberops.jobs import store
from saberops.jobs.models import Job, JobState
from saberops.models import (
    Attempt,
    AttemptStatus,
    CheckResult,
    ReviewResult,
    Run,
)
from saberops.paths import owner_state_dir
from saberops.plan_runner import (
    LaneView,
    PlanRecord,
    PlanRunnerError,
    get_plan,
    lane_refresh_failure,
    lane_run,
    list_active_plans,
    plan_lane_rows,
    plan_target_head,
    project_plan,
    wave_sort_key,
)
from saberops.project import ProjectRegistry, canonical_repo_root
from saberops.project_scope.plan_store import PlanRevision, PlanTaskDef

__all__ = [
    "LaneState",
    "PlanState",
    "PlanStateError",
    "adopt_state_file",
    "deliver_plan_notices",
    "find_plan",
    "plan_notice_messages",
    "plan_return_summaries",
    "plan_state_path",
    "project_plan_state",
    "render_active_plan_states",
    "render_plan_state",
    "render_plan_state_markdown",
    "write_plan_state",
]

STATE_FILE_NAME = "STATE.md"

_DIGEST_RE = re.compile(
    r"<!--\s*saberops-state-digest:\s*([0-9a-f]{64})\s*-->"
)

#: Lane states that mean "a candidate exists and the owner has not accepted it".
_CANDIDATE_STATES = frozenset({"candidate", "stale", "refresh-failed"})

#: Lane states shown under ``Held``: work the owner or a dependency must move.
_HELD_STATES = frozenset(
    {
        "held",
        "blocked",
        "owner",
        "failed",
        "cancelled",
        "superseded",
        "needs-decision",
        "refresh-failed",
    }
)


class PlanStateError(ValueError):
    """Refusal or failure while rendering or adopting the plan state."""


@dataclass(frozen=True)
class LaneState:
    """One lane's record-derived row in the progress ledger."""

    lane_id: str
    title: str
    wave: str
    owner: bool
    state: str
    status: str
    needs: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    job_id: str | None = None
    waiting_reason: str | None = None
    failure_reason: str | None = None
    refresh_error: str | None = None
    worker: str | None = None
    model: str | None = None
    branch: str | None = None
    commit: str | None = None
    run_id: str | None = None
    check_id: str | None = None
    review_id: str | None = None
    owner_evidence: str | None = None

    @property
    def evidence(self) -> tuple[str, ...]:
        """Stable identifiers only: run, check, review and the run page."""
        parts: list[str] = []
        if self.run_id:
            parts.append(f"run:{self.run_id}")
        if self.check_id:
            parts.append(f"check:{self.check_id}")
        if self.review_id:
            parts.append(f"review:{self.review_id}")
        if self.run_id:
            parts.append(f"/runs/{self.run_id}")
        if self.owner_evidence:
            parts.append(f"owner:{self.owner_evidence}")
        return tuple(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.lane_id,
            "title": self.title,
            "wave": self.wave,
            "owner": self.owner,
            "state": self.state,
            "status": self.status,
            "needs": list(self.needs),
            "reasons": list(self.reasons),
            "job_id": self.job_id,
            "waiting_reason": self.waiting_reason,
            "failure_reason": self.failure_reason,
            "refresh_error": self.refresh_error,
            "worker": self.worker,
            "model": self.model,
            "branch": self.branch,
            "commit": self.commit,
            "run_id": self.run_id,
            "check_id": self.check_id,
            "review_id": self.review_id,
            "owner_evidence": self.owner_evidence,
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True)
class BatchState:
    """One batch record shown in the plan projection.

    The batch is not a lane, so its status stays a batch status; the label is
    the owner-facing wording the design report fixed for ``STATE.md``.
    """

    batch_id: str
    plan_id: str | None
    lanes: tuple[str, ...]
    status: str
    combined_sha: str | None = None

    _LABELS = {
        "QUEUED": "queued",
        "STACKING": "stacking",
        "STACKED": "stacked, awaiting owner",
        "REVIEWING": "reviewing",
        "GATING": "gating",
        "PASSED": "gated, awaiting owner",
        "GATE_FAILED": "gate failed",
        "LANDING": "landing",
        "LANDED": "landed",
        "BLOCKED": "blocked on an owner question",
    }

    @property
    def label(self) -> str:
        return self._LABELS.get(self.status, self.status.lower())

    @property
    def awaiting_owner(self) -> bool:
        return self.status in {"STACKED", "PASSED"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "plan_id": self.plan_id,
            "lanes": list(self.lanes),
            "status": self.status,
            "combined_sha": self.combined_sha,
            "label": self.label,
        }


@dataclass(frozen=True)
class PlanState:
    """The whole ledger: plan identity, lanes and the owner-facing summary."""

    plan_id: str
    project_id: str
    repo: str
    base_ref: str
    target_head: str | None
    revision: str
    sha256: str
    auto_advance: bool
    auto_refresh: bool
    generated_at: str
    digest: str
    lanes: tuple[LaneState, ...]
    ready: tuple[str, ...]
    held: tuple[str, ...]
    landing: tuple[str, ...]
    next_action: str
    #: Why the effective permission currently refuses automatic starts, when
    #: it does.  ``None`` means a ready lane may start on the next tick.
    advance_refusal: str | None = None
    #: This plan's batch records, newest first (one queue per project).
    batches: tuple[BatchState, ...] = ()

    def lane(self, lane_id: str) -> LaneState | None:
        for lane in self.lanes:
            if lane.lane_id == lane_id:
                return lane
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "project_id": self.project_id,
            "repo": self.repo,
            "base_ref": self.base_ref,
            "target_head": self.target_head,
            "revision": self.revision,
            "sha256": self.sha256,
            "auto_advance": self.auto_advance,
            "auto_refresh": self.auto_refresh,
            "generated_at": self.generated_at,
            "digest": self.digest,
            "lanes": [lane.to_dict() for lane in self.lanes],
            "ready": list(self.ready),
            "held": list(self.held),
            "landing": list(self.landing),
            "next_action": self.next_action,
            "advance_refusal": self.advance_refusal,
            "batches": [batch.to_dict() for batch in self.batches],
        }


# ---------------------------------------------------------------------------
# Plan lookup (read-only safe)
# ---------------------------------------------------------------------------


def find_plan(
    db: Any, *, plan_id: str | None = None, repo: str | None = None
) -> PlanRecord | None:
    """Resolve one plan by id, or by a repository's active plan.

    A read-only store that predates the plan tables returns ``None`` instead of
    attempting DDL, so a read-only client never writes.
    """
    if plan_id is not None:
        return _get_plan_readonly(db, plan_id)
    if repo is None:
        raise PlanStateError("pass plan_id or repo")
    root = canonical_repo_root(repo)
    if root is None:
        raise PlanStateError(f"{repo} is not a git repository")
    project_id = _project_id_for(root)
    from saberops.plan_runner import active_plan_for_project

    try:
        return active_plan_for_project(db, project_id)
    except Exception as exc:  # sqlite3.OperationalError on a pre-plan store
        if _is_missing_plan_store(exc):
            return None
        raise


def _get_plan_readonly(db: Any, plan_id: str) -> PlanRecord | None:
    try:
        return get_plan(db, plan_id)
    except Exception as exc:
        if _is_missing_plan_store(exc):
            return None
        raise


def _is_missing_plan_store(exc: Exception) -> bool:
    text = str(exc).lower()
    return ("no such table" in text and "plan" in text) or "readonly" in text


def _project_id_for(root: Path) -> str:
    """Resolve the plan-store project id without requiring registration."""
    try:
        for project in ProjectRegistry().list_projects():
            try:
                if Path(project.repository_root).resolve() == root.resolve():
                    return project.project_id
            except OSError:
                continue
    except Exception:  # pragma: no cover - an unreadable registry falls back
        pass
    from saberops.project import compute_project_identity

    return compute_project_identity(root).project_id


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


def _final_attempt(db: Any, run: Run | None) -> Attempt | None:
    if run is None:
        return None
    attempts = cast(list[Attempt], db.get_attempts_for_run(run.id))
    if not attempts:
        return None
    if run.final_attempt_id:
        for attempt in attempts:
            if attempt.id == run.final_attempt_id:
                return attempt
    successful = [
        attempt
        for attempt in attempts
        if attempt.status is AttemptStatus.SUCCESS and attempt.commit_sha
    ]
    if successful:
        return successful[-1]
    return attempts[-1]


def _lane_run(db: Any, job: Job | None, accepted: bool) -> tuple[Run | None, Any]:
    """Follow the job's run chain, including refreshed runs linked to it."""
    return lane_run(db, job, accepted=accepted)


def _last_check_id(db: Any, attempt: Attempt | None, run: Run | None) -> str | None:
    if attempt is not None:
        checks = cast(list[CheckResult], db.get_checks_for_attempt(attempt.id))
        if checks:
            return checks[-1].id
    if run is not None:
        checks = cast(list[CheckResult], db.get_checks_for_run(run.id))
        if checks:
            return checks[-1].id
    return None


def _last_review(db: Any, run: Run | None) -> ReviewResult | None:
    if run is None:
        return None
    reviews = cast(list[ReviewResult], db.get_reviews_for_run(run.id))
    return reviews[-1] if reviews else None


def _job_detail(job: Job | None, state: str) -> tuple[str | None, str | None]:
    """Return ``(waiting_reason, failure_reason)`` for the lane row."""
    if job is None:
        return None, None
    waiting = job.waiting_reason.value if job.waiting_reason is not None else None
    failure = job.failure_reason if job.state is JobState.FAILED else None
    return waiting, failure


def _lane_refresh_error(
    db: Any, plan_id: str, lane_id: str, job: Job | None, target_head: str | None
) -> str | None:
    """The recorded automatic-refresh error for a currently stale candidate."""
    if not target_head:
        return None
    run, _ = _lane_run(db, job, False)
    if run is None or run.base_commit == target_head:
        return None
    return lane_refresh_failure(db, plan_id, lane_id, run_id=run.id, target_head=target_head)


def _refine_state(
    db: Any,
    view: LaneView,
    job: Job | None,
    target_head: str | None,
    refresh_error: str | None,
) -> str:
    """Extend the frontier state with the owner-facing status vocabulary."""
    state = view.state
    if state == "running" and job is not None:
        try:
            from saberops.jobs.service import job_status_view

            if job_status_view(db, job).get("activity") == "needs_attention":
                state = "needs-attention"
        except Exception:  # pragma: no cover - activity is advisory, never authoritative
            pass
    elif state == "candidate" and target_head:
        run, _ = _lane_run(db, job, False)
        if run is not None and run.base_commit != target_head:
            state = "refresh-failed" if refresh_error is not None else "stale"
    if view.superseded_by:
        # A changed lane never silently inherits its old result.
        if state in {"candidate", "stale", "refresh-failed"}:
            return "needs-decision"
        if state in {"queued", "running", "needs-attention"}:
            return "superseded"
    return state


def _lane_state(
    db: Any,
    plan_id: str,
    task: PlanTaskDef,
    view: LaneView,
    *,
    target_head: str | None,
    owner_evidence: str | None = None,
) -> LaneState:
    job = store.get_job(db, view.job_id) if view.job_id else None
    # The refresh-failure lookup only applies to a candidate the owner has not
    # accepted; running, accepted and held lanes never read the event table.
    refresh_error = (
        _lane_refresh_error(db, plan_id, view.lane_id, job, target_head)
        if view.state == "candidate"
        else None
    )
    state = _refine_state(db, view, job, target_head, refresh_error)
    waiting, failure = _job_detail(job, state)
    accepted = state == "accepted"
    run, run_db = _lane_run(db, job, accepted)
    attempt = _final_attempt(run_db, run)
    check_id = _last_check_id(run_db, attempt, run)
    review = _last_review(run_db, run)
    return LaneState(
        lane_id=view.lane_id,
        title=view.title or task.title,
        wave=view.wave or task.wave or task.phase,
        owner=view.owner,
        state=state,
        status=view.status,
        needs=tuple(task.start_dependencies),
        reasons=tuple(view.reasons),
        job_id=view.job_id,
        waiting_reason=waiting,
        failure_reason=failure,
        refresh_error=refresh_error,
        worker=attempt.provider if attempt is not None else None,
        model=attempt.model if attempt is not None else None,
        branch=attempt.branch_name if attempt is not None else None,
        commit=attempt.commit_sha if attempt is not None else None,
        run_id=run.id if run is not None else None,
        check_id=check_id,
        review_id=review.id if review is not None else None,
        owner_evidence=owner_evidence,
    )


def _next_action(
    lanes: tuple[LaneState, ...],
    plan: PlanRecord,
    *,
    advance_refusal: str | None = None,
    batches: tuple[BatchState, ...] = (),
) -> str:
    """One deterministic owner-facing sentence, derived only from the rows."""
    if plan.status != "ACTIVE":
        return f"Plan {plan.plan_id} is {plan.status.lower()}; nothing is dispatched."

    batch = next((item for item in batches if item.awaiting_owner), None)
    if batch is not None:
        names = ", ".join(batch.lanes)
        verb = "gate once and land" if batch.status == "STACKED" else "land"
        return (
            f"Accept batch {batch.batch_id} ({names}) and {verb} the whole set: "
            f"`orch batch accept {batch.batch_id}`."
        )
    blocked_batch = next(
        (item for item in batches if item.status == "BLOCKED"), None
    )
    if blocked_batch is not None:
        return (
            f"Batch {blocked_batch.batch_id} is blocked on an owner question; "
            f"inspect it with `orch batch show {blocked_batch.batch_id}`."
        )

    ordered = _in_landing_order(list(lanes))

    def first(*states: str) -> LaneState | None:
        return next((lane for lane in ordered if lane.state in states), None)

    lane = first("refresh-failed")
    if lane is not None:
        command = f"orch refresh {lane.run_id}" if lane.run_id else "orch refresh RUN_ID"
        reason = lane.refresh_error or "automatic refresh failed"
        return (
            f"Automatic refresh of lane {lane.lane_id} failed ({reason}); "
            f"fix the conflict, then run `{command}`."
        )

    lane = first("stale")
    if lane is not None:
        command = f"orch refresh {lane.run_id}" if lane.run_id else "orch refresh RUN_ID"
        if plan.auto_refresh:
            return (
                f"Auto-refresh is on: lane {lane.lane_id}'s stale candidate is "
                f"rebuilt in landing order (one per scheduler tick); accept it "
                f"once it is fresh, or run `{command}` now."
            )
        return (
            f"Refresh lane {lane.lane_id}'s stale candidate, then accept it: "
            f"`{command}` (auto-refresh is off; turn it on with "
            f"`orch plan-file auto-refresh on --plan {plan.plan_id}`)."
        )

    lane = first("needs-decision")
    if lane is not None:
        return (
            f"Lane {lane.lane_id} changed after its candidate was ready; accept "
            "that result or revise the plan for a new attempt."
        )

    lane = first("candidate")
    if lane is not None:
        commit = f" ({lane.commit[:12]})" if lane.commit else ""
        run_id = lane.run_id or "RUN_ID"
        return f"Accept lane {lane.lane_id}'s candidate{commit}: `orch accept {run_id}`."

    lane = first("owner")
    if lane is not None:
        return (
            f"Complete owner lane {lane.lane_id} with `orch plan-file done "
            f"{lane.lane_id} --plan {plan.plan_id} --evidence <text>`."
        )

    lane = first("failed")
    if lane is not None:
        return (
            f"Replace or remove failed lane {lane.lane_id} "
            f"({lane.failure_reason or 'job failed'}); its dependants stay held."
        )

    blocked_lane = next(
        (
            item
            for item in ordered
            if item.state in {"blocked", "held"}
            and "dependency_blocked" in item.reasons
        ),
        None,
    )
    if blocked_lane is not None:
        return (
            f"Lane {blocked_lane.lane_id} is blocked by a failed dependency; "
            "replace the dependency."
        )

    moving = [
        item
        for item in ordered
        if item.state in {"running", "needs-attention", "queued"}
    ]
    if moving:
        names = ", ".join(item.lane_id for item in moving)
        return f"No owner action; lanes {names} are running or queued."

    waiting = [item for item in ordered if item.state == "ready"]
    if waiting:
        names = ", ".join(item.lane_id for item in waiting)
        if advance_refusal:
            return f"Lanes {names} are ready but held: {advance_refusal}."
        return f"Lanes {names} are ready and start on the next scheduler tick."

    return "Nothing to accept; every lane is accepted, done or removed."


def _plan_batches(db: Any, plan: PlanRecord) -> tuple[BatchState, ...]:
    """This plan's batch records, newest first, from the owner database only.

    Read-only and fail-soft: a missing or unreadable queue table renders no
    batch line instead of failing the whole plan projection.  Abandoned and
    undone batches are history, not a queue entry.
    """
    try:
        from saberops.merge_queue import batch_members, list_batches

        records = list_batches(db, project_id=plan.project_id, limit=50)
    except Exception:  # a projection never guesses a batch
        return ()
    batches: list[BatchState] = []
    for record in records:
        if record.plan_id != plan.plan_id:
            continue
        if record.status.value in {"ABANDONED", "UNDONE"}:
            continue
        try:
            members = batch_members(db, record.batch_id)
        except Exception:  # pragma: no cover - the record exists, members exist
            continue
        batches.append(
            BatchState(
                batch_id=record.batch_id,
                plan_id=record.plan_id,
                lanes=tuple(
                    member.lane_id
                    for member in members
                    if member.status.value != "CANCELLED"
                ),
                status=record.status.value,
                combined_sha=record.combined_sha,
            )
        )
        if len(batches) >= 5:
            break
    return tuple(batches)


def project_plan_state(
    db: Any,
    plan: PlanRecord,
    *,
    now: datetime | None = None,
    target_head: str | None = None,
) -> PlanState:
    """Build the ledger from durable records only (no writes)."""
    projection = project_plan(db, plan)
    revision: PlanRevision = projection.revision
    head = plan_target_head(plan) if target_head is None else target_head
    rows = plan_lane_rows(db, plan.plan_id)
    lanes: list[LaneState] = []
    for task in revision.tasks:
        view = projection.view(task.task_id)
        if view is None:  # pragma: no cover - every task has a view
            continue
        row = rows.get(task.task_id)
        lanes.append(
            _lane_state(
                db,
                plan.plan_id,
                task,
                view,
                target_head=head,
                owner_evidence=row.owner_evidence if row is not None else None,
            )
        )

    ready = tuple(lane.lane_id for lane in lanes if lane.state == "ready")
    held = tuple(lane.lane_id for lane in lanes if lane.state in _HELD_STATES)
    landing = tuple(
        lane.lane_id for lane in _in_landing_order(lanes) if lane.state in _CANDIDATE_STATES
    )
    generated = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
    advance_refusal = _advance_refusal(plan, db)
    batches = _plan_batches(db, plan)
    base = PlanState(
        plan_id=plan.plan_id,
        project_id=plan.project_id,
        repo=plan.repo,
        base_ref=plan.base_ref,
        target_head=head,
        revision=revision.version,
        sha256=revision.sha256,
        auto_advance=plan.auto_advance,
        auto_refresh=plan.auto_refresh,
        generated_at=generated,
        digest="",
        lanes=tuple(lanes),
        ready=ready,
        held=held,
        landing=landing,
        next_action=_next_action(
            tuple(lanes),
            plan,
            advance_refusal=advance_refusal,
            batches=batches,
        ),
        advance_refusal=advance_refusal,
        batches=batches,
    )
    return replace(base, digest=_projection_digest(base))


def _advance_refusal(plan: PlanRecord, db: Any) -> str | None:
    """One visible reason a ready lane is not starting right now.

    The same two gates the reconciler consults, in the same order: the work
    gate (a closed gate starts nothing in any mode) and the typed owner-mode
    decision.  Read-only, so the file and the reconciler cannot disagree.
    """
    if not plan.auto_advance:
        return "auto-advance is off for this plan"
    try:
        from saberops.runtime_gate import evaluate_gate

        gate = evaluate_gate(db=db)
    except Exception:  # a gate that cannot be read is not permission
        gate = None
    if gate is not None and gate.closed:
        return f"work is paused ({gate.label or gate.reason or 'paused'})"
    try:
        from saberops.owner_mode import ModeAction, decide_owner_action

        decision = decide_owner_action(ModeAction.DISPATCH)
    except Exception as exc:  # a corrupt document must never read as permission
        return f"owner mode is unreadable ({type(exc).__name__})"
    if decision.allowed:
        return None
    return decision.reason


def _in_landing_order(lanes: list[LaneState]) -> list[LaneState]:
    return sorted(lanes, key=lambda lane: (*wave_sort_key(lane.wave), lane.lane_id))


def _projection_digest(state: PlanState) -> str:
    """Hash the fields a render shows, excluding the wall-clock stamp."""
    payload = state.to_dict()
    payload.pop("generated_at", None)
    payload.pop("digest", None)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------


def _cell(value: str | None) -> str:
    if not value:
        return "-"
    return value.replace("|", "\\|").replace("\n", " ").strip()


def _status_cell(lane: LaneState) -> str:
    if lane.state == "queued" and lane.waiting_reason:
        return f"queued ({lane.waiting_reason})"
    if lane.state == "failed" and lane.failure_reason:
        return f"failed ({lane.failure_reason})"
    return lane.state


def _worker_cell(lane: LaneState) -> str:
    if lane.worker and lane.model:
        return f"{lane.worker}/{lane.model}"
    return lane.worker or lane.model or "-"


def render_plan_state_markdown(state: PlanState) -> str:
    """Render one projection as the owner-readable ``STATE.md``."""
    target = state.target_head[:12] if state.target_head else "unknown"
    lines = [
        f"# Plan state: {state.plan_id}",
        "",
        f"<!-- saberops-state-digest: {state.digest} -->",
        f"Generated from SaberOps engine records at {state.generated_at}. Do not edit.",
        (
            f"Plan `{state.plan_id}` - project `{state.project_id}` - revision "
            f"`{state.revision}` (sha256 {state.sha256[:12]}...) - target "
            f"`{state.base_ref}` @ {target}"
        ),
        (
            f"Auto-advance: {'on' if state.auto_advance else 'off'}"
            + (f" - blocked: {state.advance_refusal}" if state.advance_refusal else "")
            + f" - Auto-refresh: {'on' if state.auto_refresh else 'off'}"
        ),
        "",
        "| Lane | Wave | Status | Needs | Worker | Branch | Commit | Evidence |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for lane in state.lanes:
        needs = ", ".join(lane.needs) if lane.needs else "none"
        evidence = ", ".join(lane.evidence) if lane.evidence else "-"
        lines.append(
            "| "
            + " | ".join(
                (
                    _cell(lane.lane_id),
                    _cell(lane.wave or "-"),
                    _cell(_status_cell(lane)),
                    _cell(needs),
                    _cell(_worker_cell(lane)),
                    _cell(lane.branch),
                    _cell(lane.commit),
                    _cell(evidence),
                )
            )
            + " |"
        )

    lines.extend(["", "## Ready now"])
    ready = [lane for lane in state.lanes if lane.state == "ready"]
    if ready:
        lines.extend(f"- {lane.lane_id} - submitted on the next tick" for lane in ready)
    else:
        lines.append("- (none)")

    lines.extend(["", "## Held"])
    held = [lane for lane in state.lanes if lane.state in _HELD_STATES]
    if not held:
        lines.append("- (none)")
    else:
        for lane in held:
            if lane.state == "failed" and lane.failure_reason:
                detail = f"failed ({lane.failure_reason})"
            elif lane.state == "refresh-failed":
                detail = f"refresh-failed ({lane.refresh_error or 'automatic refresh failed'})"
            else:
                detail = lane.state
                if lane.reasons:
                    detail += f" ({', '.join(lane.reasons)})"
                if lane.failure_reason:
                    detail += f" ({lane.failure_reason})"
            if lane.owner_evidence:
                detail += f" - owner: {lane.owner_evidence}"
            lines.append(f"- {lane.lane_id} - {detail}")

    lines.extend(["", "## Landing queue (deterministic: wave, then lane id)"])
    landing = [
        lane
        for lane in _in_landing_order(list(state.lanes))
        if lane.state in _CANDIDATE_STATES
    ]
    if not landing:
        lines.append("- (empty)")
    else:
        for index, lane in enumerate(landing, start=1):
            if lane.state == "refresh-failed":
                command = (
                    f"`orch refresh {lane.run_id}`"
                    if lane.run_id
                    else "`orch refresh RUN_ID`"
                )
                error = lane.refresh_error or "automatic refresh failed"
                lines.append(
                    f"{index}. {lane.lane_id} - refresh failed ({error}); "
                    f"fix it and run {command}"
                )
            elif lane.state == "stale" and lane.run_id:
                if state.auto_refresh:
                    lines.append(
                        f"{index}. {lane.lane_id} - stale; auto-refresh is on and "
                        f"rebuilds it in landing order (`orch refresh {lane.run_id}` "
                        "to do it now)"
                    )
                else:
                    lines.append(
                        f"{index}. {lane.lane_id} - stale; `orch refresh "
                        f"{lane.run_id}` (auto-refresh is off: `orch plan-file "
                        f"auto-refresh on --plan {state.plan_id}`)"
                    )
            else:
                commit = f" at {lane.commit[:12]}" if lane.commit else ""
                lines.append(f"{index}. {lane.lane_id} - candidate ready for accept{commit}")

    if state.batches:
        lines.extend(["", "## Batches (one queue per project)"])
        for batch in state.batches:
            line = (
                f"- batch {batch.batch_id} ({','.join(batch.lanes)}) - "
                f"{batch.label}"
            )
            if batch.awaiting_owner:
                line += (
                    f"; `orch batch accept {batch.batch_id}` gates once and "
                    "lands the whole set"
                )
            lines.append(line)

    lines.extend(["", "## Next owner action", state.next_action, ""])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def plan_state_path(plan: PlanRecord) -> Path:
    """Canonical state file, outside the repository (ADR-0015)."""
    return (
        owner_state_dir()
        / "plans"
        / plan.project_id
        / plan.plan_id
        / "state.md"
    )


def _existing_digest(path: Path) -> str | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            head = handle.read(512)
    except OSError:
        return None
    match = _DIGEST_RE.search(head)
    return match.group(1) if match is not None else None


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def write_plan_state(
    state: PlanState, path: Path, *, force: bool = False
) -> bool:
    """Write the ledger atomically; return ``True`` only when it changed."""
    text = render_plan_state_markdown(state)
    if not force and _existing_digest(path) == state.digest:
        return False
    _atomic_write(path, text)
    return True


def render_plan_state(
    db: Any,
    plan: PlanRecord,
    *,
    now: datetime | None = None,
    path: Path | None = None,
    force: bool = False,
) -> bool:
    """Render one plan to its canonical file (or ``path``)."""
    state = project_plan_state(db, plan, now=now)
    return write_plan_state(state, path or plan_state_path(plan), force=force)


def render_active_plan_states(
    db: Any, *, now: datetime | None = None
) -> tuple[str, ...]:
    """Render every active plan; return the plan ids whose file changed."""
    written: list[str] = []
    for plan in list_active_plans(db):
        try:
            if render_plan_state(db, plan, now=now):
                written.append(plan.plan_id)
        except Exception:
            # A broken plan row must never stop the scheduler or other plans.
            logging.getLogger(__name__).exception(
                "plan state render failed for plan %s", plan.plan_id
            )
    return tuple(written)


# ---------------------------------------------------------------------------
# Plan-level notices and the return-summary section
# ---------------------------------------------------------------------------

#: A lane in one of these states needs nothing more from anybody.
_TERMINAL_LANE_STATES = frozenset(
    {"accepted", "done", "cancelled", "superseded", "removed"}
)

#: A lane in one of these states can still move on its own.
_MOVING_LANE_STATES = frozenset({"ready", "queued", "running"})

#: A lane in one of these states is stalled and needs the owner's decision.
_STALL_LANE_STATES = frozenset({"failed", "needs-attention"})


def _active_plans_readonly(db: Any) -> tuple[PlanRecord, ...]:
    """List active plans without creating tables on a read-only connection.

    ``catch_up`` opens the owner database read-only.  ``list_active_plans``
    first ensures the plan tables exist, which is a write on a store that has
    never activated a plan.  No table means no plan, so an empty list is the
    truthful answer instead of an error.
    """
    try:
        return list_active_plans(db)
    except sqlite3.Error:
        return ()


def plan_notice_messages(
    state: PlanState, *, mode: Any = None
) -> tuple[tuple[str, str, str], ...]:
    """Plan-level notices derived only from one projection.

    Three families, each keyed once so repeated ticks never repeat a notice:

    * ``plan:<id>:complete`` -- every lane is accepted, done or removed.
    * ``plan:<id>:stalled:<lane>`` -- a lane failed or needs attention; the
      body names the exact next owner action.
    * ``plan:<id>:needs-decision:<lane>`` -- in ``away`` or ``critical-only``
      the plan has no moving lane left and a candidate (or owner lane) waits
      for the owner. Auto-accept only clears a candidate when the
      authority preset grants it; otherwise the first candidate is the
      stopping point, so a waiting plan never looks silently stalled.

    No notice is emitted when a lane starts; per-lane terminal notices already
    come from the job notifier.
    """
    messages: list[tuple[str, str, str]] = []
    plan_id = state.plan_id
    if state.lanes and all(lane.state in _TERMINAL_LANE_STATES for lane in state.lanes):
        messages.append(
            (
                f"plan:{plan_id}:complete",
                f"SaberOps plan complete: {plan_id}",
                state.next_action,
            )
        )
        return tuple(messages)

    stalled = False
    for lane in _in_landing_order(list(state.lanes)):
        if lane.state not in _STALL_LANE_STATES:
            continue
        stalled = True
        detail = lane.failure_reason or lane.state
        messages.append(
            (
                f"plan:{plan_id}:stalled:{lane.lane_id}",
                f"SaberOps plan stalled: {plan_id}",
                f"Lane {lane.lane_id} is {lane.state} ({detail}). {state.next_action}",
            )
        )

    if stalled:
        return tuple(messages)
    if mode not in {"away", "critical-only"}:
        return tuple(messages)
    if any(lane.state in _MOVING_LANE_STATES for lane in state.lanes):
        return tuple(messages)

    ordered = _in_landing_order(list(state.lanes))
    waiting = next((lane for lane in ordered if lane.state in _CANDIDATE_STATES), None)
    if waiting is None:
        waiting = next((lane for lane in ordered if lane.state == "owner"), None)
    if waiting is not None:
        messages.append(
            (
                f"plan:{plan_id}:needs-decision:{waiting.lane_id}",
                f"SaberOps plan waits for you: {plan_id}",
                f"Lane {waiting.lane_id} cannot move without the owner. "
                f"{state.next_action}",
            )
        )
    return tuple(messages)


def deliver_plan_notices(
    db: Any, *, now: datetime | None = None, mode: Any = None
) -> tuple[str, ...]:
    """Send every plan notice once; called from the scheduler tick.

    Reads only durable records and never fails the tick: an unreadable plan or
    a missing desktop notifier leaves unrelated work untouched.  Returns the
    keys that were attempted, for tests and logs.
    """
    from saberops.notifications import notify_once

    if mode is None:
        try:
            from saberops.owner_mode import load_effective_owner_mode

            mode = load_effective_owner_mode(now=now)
        except Exception:  # a corrupt mode document is "ask-me", never "away"
            mode = "ask-me"
    owner_db = getattr(db, "owner_db", db)
    ledger = Path(owner_db.db_path).with_name(
        Path(owner_db.db_path).name + ".notifications.sqlite3"
    )
    attempted: list[str] = []
    for plan in _active_plans_readonly(db):
        try:
            state = project_plan_state(db, plan, now=now)
        except Exception:
            logging.getLogger(__name__).exception(
                "plan notice projection failed for plan %s", plan.plan_id
            )
            continue
        for key, title, body in plan_notice_messages(state, mode=mode):
            try:
                notify_once(ledger, key, title, body)
            except Exception:  # pragma: no cover - a notice never breaks the tick
                logging.getLogger(__name__).exception(
                    "plan notice failed for %s", plan.plan_id
                )
                continue
            attempted.append(key)
    return tuple(attempted)


def plan_return_summaries(
    db: Any, *, now: datetime | None = None
) -> tuple[dict[str, Any], ...]:
    """The plan section of the return summary, from the live records.

    One entry per active plan with the lane groups the owner reads after being
    away: accepted, running, parked (stalled) and waiting on the owner, plus
    the same next action ``STATE.md`` shows.
    """
    summaries: list[dict[str, Any]] = []
    for plan in _active_plans_readonly(db):
        try:
            state = project_plan_state(db, plan, now=now)
        except Exception:
            logging.getLogger(__name__).exception(
                "plan return summary failed for plan %s", plan.plan_id
            )
            continue
        summaries.append(
            {
                "plan_id": state.plan_id,
                "revision": state.revision,
                "auto_advance": state.auto_advance,
                "advance_refusal": state.advance_refusal,
                "accepted": [
                    lane.lane_id
                    for lane in state.lanes
                    if lane.state in {"accepted", "done"}
                ],
                "running": [
                    lane.lane_id
                    for lane in state.lanes
                    if lane.state in _MOVING_LANE_STATES
                ],
                "parked": [
                    lane.lane_id
                    for lane in state.lanes
                    if lane.state in _STALL_LANE_STATES
                ],
                "waiting_for_owner": [
                    lane.lane_id
                    for lane in state.lanes
                    if lane.state in _CANDIDATE_STATES or lane.state == "owner"
                ],
                "next_action": state.next_action,
            }
        )
    return tuple(summaries)


def _ensure_excluded(repo: Path, entry: str) -> None:
    """Append ``entry`` to ``.git/info/exclude`` once (never a tracked file)."""
    info = repo / ".git" / "info"
    info.mkdir(parents=True, exist_ok=True)
    exclude = info / "exclude"
    try:
        text = exclude.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    existing = {line.strip() for line in text.splitlines()}
    if entry in existing:
        return
    suffix = "" if not text or text.endswith("\n") else "\n"
    exclude.write_text(f"{text}{suffix}{entry}\n", encoding="utf-8")


def adopt_state_file(db: Any, plan: PlanRecord) -> dict[str, Any]:
    """Create the git-ignored ``STATE.md`` symlink in the canonical checkout.

    Idempotent.  Refuses a real file, a link that points elsewhere, and any
    checkout that is not the repository's main working tree, so a worker
    worktree never receives the link.  The canonical file is rendered first.
    """
    repo = Path(plan.repo).expanduser().resolve()
    if not repo.is_dir():
        raise PlanStateError(f"plan {plan.plan_id!r} checkout {repo} does not exist")
    if not (repo / ".git").is_dir():
        raise PlanStateError(
            f"refusing to create {STATE_FILE_NAME} in {repo}: it is not the "
            "canonical checkout (worker worktrees never receive the state link)"
        )
    canonical = plan_state_path(plan)
    render_plan_state(db, plan, path=canonical, force=True)
    link = repo / STATE_FILE_NAME
    if link.is_symlink():
        target = Path(os.path.realpath(link))
        if target != Path(os.path.realpath(canonical)):
            raise PlanStateError(
                f"refusing to replace {link}: it already points to {target}"
            )
    elif link.exists():
        raise PlanStateError(
            f"refusing to replace the real file {link}; move it aside and re-run adopt"
        )
    else:
        _ensure_excluded(repo, STATE_FILE_NAME)
        link.symlink_to(canonical)
    _ensure_excluded(repo, STATE_FILE_NAME)
    return {
        "plan_id": plan.plan_id,
        "canonical": str(canonical),
        "link": str(link),
        "target": str(Path(os.path.realpath(link))),
        "clean": GitManager.is_clean(repo),
    }


# ---------------------------------------------------------------------------
# Lookup helper used by the CLI
# ---------------------------------------------------------------------------


def resolve_plan(
    db: Any,
    *,
    plan_id: str | None = None,
    project_id: str | None = None,
) -> PlanRecord:
    """Resolve one active plan for a CLI verb, refusing ambiguity."""
    from saberops.plan_runner import active_plan_for_project

    if plan_id:
        plan = get_plan(db, plan_id)
        if plan is None:
            raise PlanRunnerError(f"unknown plan {plan_id!r}")
        return plan
    if project_id:
        plan = active_plan_for_project(db, project_id)
        if plan is None:
            raise PlanRunnerError(
                f"project {project_id!r} has no active plan"
            )
        return plan
    plans = list_active_plans(db)
    if not plans:
        raise PlanRunnerError("no active plan; activate one with `orch plan-file submit`")
    if len(plans) > 1:
        names = ", ".join(plan.plan_id for plan in plans)
        raise PlanRunnerError(f"several active plans ({names}); pass --plan")
    return plans[0]
