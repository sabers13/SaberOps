"""One review session covering several candidate lanes (ADR-0126).

What this module is
-------------------
A **review session** is one reviewer model call that covers a set of
candidate-ready lanes sharing one base.  It runs in a read-only snapshot of the
combined tree those lanes would form, returns **one verdict per lane** bound to
that lane's own candidate commit, and adds a cross-lane section naming
duplication or one lane invalidating another's assumption.

Grouped review is off by default: the owner setting
``review_session_max_lanes`` defaults to ``1``, which reproduces today's
per-run review exactly.  A session only exists when that setting (or the
explicit ``orch batch review`` verb) asks for one.  This module never gates,
accepts, lands or pushes.

Determinism
-----------
The same deterministic rules an ordinary review applies are applied per lane:

* a lane with no parseable verdict is a ``BLOCK`` for that lane only, after one
  bounded format re-ask;
* clause answers use :mod:`saberops.acceptance_review` unchanged, so a missing
  answer, a ``FAIL`` and a contradictory pair all block that lane;
* a ``PASS`` with unreadable clauses blocks (the stricter outcome wins);
* a cross-lane finding blocks every lane it names, unless it states an
  ``offender:`` among them, which then blocks only that lane;
* an unreadable cross-lane section blocks the batch, never the members, and is
  never silently ignored.

Records
-------
One model call is one ``dispatch_evidence`` row (ADR-0116 §2) stamped with the
session tree SHA.  One verdict over one candidate is one ``reviews`` row, so a
session writes one row per member plus one ``review_session_verdict`` event in
the exact shape of ``review_carried``.  That event is what the binding seam
reads; no schema changes and no fabricated rows.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from saberops.acceptance_review import (
    ClauseCoverage,
    clause_coverage,
    extract_acceptance_clauses,
    render_acceptance_protocol,
)
from saberops.db import Database, current_iso_timestamp
from saberops.git import GitManager
from saberops.merge_queue import (
    BatchMemberRequest,
    CandidateStack,
    MergeQueueError,
    stack_candidates,
)
from saberops.models import (
    Attempt,
    AttemptStatus,
    DispatchReason,
    DispatchRole,
    DispatchStage,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
    Tier,
    WorkerCandidate,
    WorkerRequest,
    WorkerResult,
)
from saberops.observability import new_dispatch_evidence, update_dispatch_from_result
from saberops.paths import saberops_config_dir
from saberops.process import run_process
from saberops.review import (
    REVIEW_WORKER_REPORT_CHARS,
    _bounded_review_diff,
    _bounded_tail,
    _normalized_model,
    _pre_dispatch_skip_reason,
    _review_focus_from_run,
    _review_tier_decision,
    select_reviewer_ladder_unfiltered,
)
from saberops.review_evidence import build_review_evidence
from saberops.verification_snapshot import source_tree

if TYPE_CHECKING:
    from saberops.workers.base import WorkerAdapter
    from saberops.workers.registry import AdapterRegistry

__all__ = [
    "DEFAULT_REVIEW_SESSION_MAX_LANES",
    "MAX_SESSION_LANES",
    "MEASURED_SESSION_CAP",
    "MIN_REVIEW_VALUE_SAMPLE",
    "REVIEW_SESSION_FILENAME",
    "REVIEW_SESSION_MAX_LANES_ENV",
    "REVIEW_VALUE_MARGIN",
    "SESSION_DIFF_BUDGET_BYTES",
    "SESSION_LANE_DIFF_BUDGET_BYTES",
    "SESSION_LANE_MAX_CHANGED_LINES",
    "SESSION_VERDICT_EVENT",
    "CrossLaneFinding",
    "LaneSize",
    "MemberVerdict",
    "ReviewSessionEngine",
    "ReviewSessionError",
    "ReviewValueReport",
    "SessionLane",
    "SessionMember",
    "SessionOutcome",
    "SessionParse",
    "SessionPlan",
    "SessionVerdict",
    "SoloLane",
    "build_session_tree",
    "effective_session_cap",
    "lane_size",
    "load_review_session_max_lanes",
    "parse_session_output",
    "plan_session",
    "record_session_verdicts",
    "render_session_format_reask",
    "render_session_prompt",
    "review_session_max_lanes",
    "review_session_settings_path",
    "review_value_report",
    "session_review_for",
    "set_review_session_max_lanes",
]

_log = logging.getLogger(__name__)

#: Most lanes one session may cover (design report §6, owner decision 5).
MAX_SESSION_LANES: Final[int] = 4
#: Diff bytes embedded for one lane in a session; two thirds of the solo budget
#: so four lanes stay near one today-sized review.
SESSION_LANE_DIFF_BUDGET_BYTES: Final[int] = 40_000
#: Diff bytes embedded for the whole session.
SESSION_DIFF_BUDGET_BYTES: Final[int] = 160_000
#: Changed lines (added + deleted) above which a lane is reviewed solo.
SESSION_LANE_MAX_CHANGED_LINES: Final[int] = 1500
#: Owner setting default: one lane per session means today's per-run review.
DEFAULT_REVIEW_SESSION_MAX_LANES: Final[int] = 1
#: Environment override for the owner setting (tests and explicit runs).
REVIEW_SESSION_MAX_LANES_ENV: Final[str] = "SABEROPS_REVIEW_SESSION_MAX_LANES"
#: The persisted owner setting file under the profiled config directory.
REVIEW_SESSION_FILENAME: Final[str] = "review-session.json"
_REVIEW_SESSION_VERSION: Final[int] = 1
#: Durable per-member binding event, shaped like ``review_carried``.
SESSION_VERDICT_EVENT: Final[str] = "review_session_verdict"
SESSION_STARTED_EVENT: Final[str] = "review_session_started"
SESSION_COMPLETED_EVENT: Final[str] = "review_session_completed"
SESSION_REFUSED_EVENT: Final[str] = "review_session_refused"

_APPROVING = (ReviewVerdict.PASS, ReviewVerdict.PASS_WITH_BACKLOG)
_VERDICT_RANK = {
    ReviewVerdict.PASS: 0,
    ReviewVerdict.PASS_WITH_BACKLOG: 1,
    ReviewVerdict.BLOCK: 2,
}

_LANE_LINE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*{1,2}|_{1,2}|`)?LANE\s+(?P<lane>[A-Za-z0-9_.:-]+)\s+"
    r"(?P<rest>.+?)\s*$"
)
_LANE_VERDICT = re.compile(
    r"^(?:\*{1,2}|_{1,2}|`)?VERDICT(?:\*{1,2}|_{1,2}|`)?\s*:\s*"
    r"(?P<verdict>PASS_WITH_BACKLOG|PASS|FINAL_BLOCK|BLOCK)\b",
    re.IGNORECASE,
)
_LANE_CLAUSE = re.compile(r"^(?:\*{1,2}|_{1,2}|`)?CLAUSE\b", re.IGNORECASE)
_CROSS_FINDING = re.compile(r"^\s*(?:[-*+]\s+)?(?:\*{1,2})?CROSS-LANE\s+FINDING\s*:\s*", re.I)
_CROSS_NONE = re.compile(r"^\s*(?:[-*+]\s+)?(?:\*{1,2})?CROSS-LANE\s*:\s*(?P<rest>.*)$", re.I)


class ReviewSessionError(ValueError):
    """Refusal or failure while planning, running or recording a session."""


# ---------------------------------------------------------------------------
# Owner setting: review_session_max_lanes
# ---------------------------------------------------------------------------


def review_session_settings_path() -> Path:
    """The profiled owner settings file for grouped review."""
    return saberops_config_dir() / REVIEW_SESSION_FILENAME


def _validated_max_lanes(value: object, source: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReviewSessionError(
            f"{source}: max_lanes must be an integer, got {type(value).__name__}"
        )
    if not 1 <= value <= MAX_SESSION_LANES:
        raise ReviewSessionError(
            f"{source}: max_lanes must be 1..{MAX_SESSION_LANES}, got {value}"
        )
    return value


def load_review_session_max_lanes(path: Path | None = None) -> int:
    """Read the owner setting; absent means ``1`` (today's behaviour).

    A present but malformed file fails closed instead of silently falling back
    to the default, exactly like every other owner authority in this product.
    """
    target = path if path is not None else review_session_settings_path()
    if not target.exists():
        return DEFAULT_REVIEW_SESSION_MAX_LANES
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReviewSessionError(
            f"review session setting at {target}: cannot read: {exc}"
        ) from exc
    if not isinstance(raw, dict):
        raise ReviewSessionError(
            f"review session setting at {target}: payload must be a JSON object"
        )
    if raw.get("version") != _REVIEW_SESSION_VERSION:
        raise ReviewSessionError(
            f"review session setting at {target}: unknown schema version "
            f"{raw.get('version')!r}"
        )
    return _validated_max_lanes(raw.get("max_lanes"), str(target))


def set_review_session_max_lanes(value: int, path: Path | None = None) -> Path:
    """Persist the owner setting atomically and return the written path."""
    validated = _validated_max_lanes(value, "review session setting")
    target = path if path is not None else review_session_settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": _REVIEW_SESSION_VERSION, "max_lanes": validated}
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=target.parent, delete=False
    ) as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
        temporary = Path(handle.name)
    os.replace(temporary, target)
    return target


def review_session_max_lanes(explicit: int | None = None) -> int:
    """Resolve the effective setting: explicit, then env, then owner file."""
    if explicit is not None:
        return _validated_max_lanes(explicit, "review_session_max_lanes")
    raw = os.environ.get(REVIEW_SESSION_MAX_LANES_ENV, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ReviewSessionError(
                f"{REVIEW_SESSION_MAX_LANES_ENV} must be an integer, got {raw!r}"
            ) from exc
        return _validated_max_lanes(value, REVIEW_SESSION_MAX_LANES_ENV)
    return load_review_session_max_lanes()


# ---------------------------------------------------------------------------
# Review value: grouped block rate against the measured solo baseline
# ---------------------------------------------------------------------------

#: The grouped per-lane block rate may lag the solo baseline by at most this
#: much before the session cap drops (design report §6, owner decision 5).
REVIEW_VALUE_MARGIN: Final[float] = 0.10
#: Substantive reviews needed on each side before a comparison is trusted.
MIN_REVIEW_VALUE_SAMPLE: Final[int] = 10
#: The rolled-back cap when grouped review is measurably skimming.
MEASURED_SESSION_CAP: Final[int] = 3

_SUBSTANTIVE_VERDICTS = frozenset(
    {"PASS", "PASS_WITH_BACKLOG", "BLOCK", "FINAL_BLOCK"}
)
_BLOCKING_VERDICTS = frozenset({"BLOCK", "FINAL_BLOCK"})


@dataclass(frozen=True)
class ReviewValueReport:
    """Grouped per-lane block rate beside the measured solo baseline.

    Only substantive verdicts are sampled: an execution failure or an
    unavailable reviewer is not evidence about attention one way or the other.
    A comparison needs :data:`MIN_REVIEW_VALUE_SAMPLE` reviews on each side;
    until then the session cap is left alone rather than guessed down.
    """

    solo_reviews: int
    solo_blocks: int
    session_reviews: int
    session_blocks: int
    margin: float = REVIEW_VALUE_MARGIN
    minimum_sample: int = MIN_REVIEW_VALUE_SAMPLE

    @property
    def solo_block_rate(self) -> float:
        return self.solo_blocks / self.solo_reviews if self.solo_reviews else 0.0

    @property
    def session_block_rate(self) -> float:
        return (
            self.session_blocks / self.session_reviews
            if self.session_reviews
            else 0.0
        )

    @property
    def sample_sufficient(self) -> bool:
        return (
            self.solo_reviews >= self.minimum_sample
            and self.session_reviews >= self.minimum_sample
        )

    @property
    def within_margin(self) -> bool:
        """True when grouping has not measurably lowered the block rate."""
        if not self.sample_sufficient:
            return True
        return self.session_block_rate >= self.solo_block_rate - self.margin

    @property
    def recommended_max_lanes(self) -> int:
        return MAX_SESSION_LANES if self.within_margin else MEASURED_SESSION_CAP

    def to_dict(self) -> dict[str, Any]:
        return {
            "solo_reviews": self.solo_reviews,
            "solo_blocks": self.solo_blocks,
            "solo_block_rate": round(self.solo_block_rate, 4),
            "session_reviews": self.session_reviews,
            "session_blocks": self.session_blocks,
            "session_block_rate": round(self.session_block_rate, 4),
            "block_rate_delta": round(
                self.session_block_rate - self.solo_block_rate, 4
            ),
            "margin": self.margin,
            "minimum_sample": self.minimum_sample,
            "sample_sufficient": self.sample_sufficient,
            "within_margin": self.within_margin,
            "recommended_max_lanes": self.recommended_max_lanes,
        }

    def render(self) -> str:
        if not self.sample_sufficient:
            state = (
                f"not enough samples yet ({self.solo_reviews} solo, "
                f"{self.session_reviews} grouped; need {self.minimum_sample} each)"
            )
        elif self.within_margin:
            state = (
                "within margin: grouped review has not measurably lowered the "
                "block rate"
            )
        else:
            state = (
                f"below the solo baseline by more than {self.margin:.0%}: "
                f"session cap drops to {MEASURED_SESSION_CAP}"
            )
        return (
            f"solo block rate {self.solo_block_rate:.1%} "
            f"({self.solo_blocks}/{self.solo_reviews}); grouped block rate "
            f"{self.session_block_rate:.1%} "
            f"({self.session_blocks}/{self.session_reviews}); {state}"
        )


def review_value_report(
    db: Any,
    *,
    margin: float = REVIEW_VALUE_MARGIN,
    minimum_sample: int = MIN_REVIEW_VALUE_SAMPLE,
) -> ReviewValueReport:
    """Compare grouped per-lane block rates with the solo baseline in this store.

    A review counts as grouped when its ``review_session_verdict`` event names
    it; a derived batch verdict is a conjunction, not an independent sample, so
    it is never counted.  Read-only and deterministic.
    """
    try:
        with db._get_connection() as conn:
            event_rows = conn.execute(
                "SELECT payload_json FROM events WHERE event_type = ?",
                (SESSION_VERDICT_EVENT,),
            ).fetchall()
            review_rows = conn.execute(
                "SELECT id, verdict, provider FROM reviews"
            ).fetchall()
    except Exception as exc:  # a report that cannot read is not a zero
        raise ReviewSessionError(f"review value report cannot read the store: {exc}") from exc
    session_verdicts: dict[str, str] = {}
    for row in event_rows:
        try:
            payload = json.loads(str(row["payload_json"] or "{}"))
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        review_id = payload.get("review_id")
        verdict = payload.get("verdict")
        if not isinstance(review_id, str) or not review_id:
            continue
        if isinstance(verdict, str) and verdict in _SUBSTANTIVE_VERDICTS:
            session_verdicts[review_id] = verdict
    solo: list[str] = []
    for row in review_rows:
        review_id = str(row["id"])
        if review_id in session_verdicts:
            continue
        if str(row["provider"]) == "batch":
            continue
        verdict = str(row["verdict"])
        if verdict in _SUBSTANTIVE_VERDICTS:
            solo.append(verdict)
    session = list(session_verdicts.values())
    return ReviewValueReport(
        solo_reviews=len(solo),
        solo_blocks=sum(1 for verdict in solo if verdict in _BLOCKING_VERDICTS),
        session_reviews=len(session),
        session_blocks=sum(
            1 for verdict in session if verdict in _BLOCKING_VERDICTS
        ),
        margin=margin,
        minimum_sample=minimum_sample,
    )


def effective_session_cap(db: Any, configured: int) -> int:
    """Cap grouped sessions by the measured review value, never above it.

    The owner setting stays authoritative for a smaller number; only a
    measured block-rate drop below the margin lowers the cap, and then to
    :data:`MEASURED_SESSION_CAP`.  A store with too few samples leaves the
    configured value unchanged.
    """
    validated = _validated_max_lanes(configured, "review_session_max_lanes")
    return min(validated, review_value_report(db).recommended_max_lanes)


# ---------------------------------------------------------------------------
# Planning: which lanes join one session and which are reviewed solo
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LaneSize:
    """One lane's deterministic size readings against the shared base."""

    diff_bytes: int
    changed_lines: int


@dataclass(frozen=True)
class SessionMember:
    """One lane offered to a grouped review session."""

    lane_id: str
    run_id: str
    candidate_sha: str
    job_id: str | None = None
    diff_bytes: int = 0
    changed_lines: int = 0
    #: Stable digest of the review-admission inputs (repo, base, gate, policy
    #: snapshots).  Members with different keys can never share one session:
    #: one admission decision must be valid for every lane.
    policy_key: str = ""


@dataclass(frozen=True)
class SoloLane:
    """A lane that stays on the ordinary per-run review path."""

    member: SessionMember
    reason: str


@dataclass(frozen=True)
class SessionPlan:
    """The grouped lanes and the lanes that must be reviewed alone."""

    grouped: tuple[SessionMember, ...]
    solo: tuple[SoloLane, ...]


def plan_session(members: Sequence[SessionMember], max_lanes: int) -> SessionPlan:
    """Split lanes into one session and solos, deterministically.

    ``max_lanes`` of 1 means no session at all: every lane keeps today's review.
    An oversized lane, a lane whose admission policy differs from the first
    grouped lane, and a lane beyond the session cap are reviewed solo with a
    stated reason.  A single remaining lane is never a session.
    """
    limit = _validated_max_lanes(max_lanes, "review_session_max_lanes")
    if limit < 2:
        return SessionPlan(
            grouped=(),
            solo=tuple(
                SoloLane(member=member, reason="grouped_review_off")
                for member in members
            ),
        )
    grouped: list[SessionMember] = []
    solo: list[SoloLane] = []
    policy_key: str | None = None
    for member in members:
        if member.changed_lines > SESSION_LANE_MAX_CHANGED_LINES:
            solo.append(SoloLane(member=member, reason="session_too_large"))
            continue
        if member.diff_bytes > SESSION_LANE_DIFF_BUDGET_BYTES:
            solo.append(SoloLane(member=member, reason="session_too_large"))
            continue
        if policy_key is None:
            policy_key = member.policy_key
        elif member.policy_key != policy_key:
            solo.append(SoloLane(member=member, reason="session_mixed_policy"))
            continue
        if len(grouped) >= limit:
            solo.append(SoloLane(member=member, reason="session_capacity"))
            continue
        grouped.append(member)
    session_bytes = sum(member.diff_bytes for member in grouped)
    if session_bytes > SESSION_DIFF_BUDGET_BYTES:
        # Per-lane limits make this unreachable at MAX_SESSION_LANES; keep the
        # check so a future cap change cannot silently exceed the budget.
        solo.extend(
            SoloLane(member=member, reason="session_budget_exceeded")
            for member in grouped
        )
        grouped = []
    if len(grouped) < 2:
        solo.extend(
            SoloLane(member=member, reason="session_too_small") for member in grouped
        )
        grouped = []
    return SessionPlan(grouped=tuple(grouped), solo=tuple(solo))


def lane_size(repo: Path | str, base_sha: str, candidate_sha: str) -> LaneSize:
    """Read one lane's diff bytes and changed-line count against ``base_sha``."""
    diff = run_process(
        ["git", "diff", "--no-ext-diff", base_sha, candidate_sha, "--"],
        cwd=repo,
    )
    if not diff.passed:
        raise ReviewSessionError(
            f"cannot read the diff for {candidate_sha[:8]}: {diff.stderr.strip()[:300]}"
        )
    numstat = run_process(
        ["git", "diff", "--numstat", base_sha, candidate_sha, "--"],
        cwd=repo,
    )
    if not numstat.passed:
        raise ReviewSessionError(
            f"cannot read diff stats for {candidate_sha[:8]}: "
            f"{numstat.stderr.strip()[:300]}"
        )
    changed = 0
    for line in numstat.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) < 2:
            continue
        for value in fields[:2]:
            if value.isdigit():
                changed += int(value)
    return LaneSize(
        diff_bytes=len(diff.stdout.encode("utf-8")),
        changed_lines=changed,
    )


# ---------------------------------------------------------------------------
# Session tree: the tree the members would form
# ---------------------------------------------------------------------------


def build_session_tree(
    repo: Path | str,
    *,
    base_sha: str,
    members: Sequence[SessionMember],
    session_id: str,
    created_at: datetime | None = None,
) -> CandidateStack:
    """Stack the session's lanes into the throwaway tree the reviewer reads."""
    requests = tuple(
        BatchMemberRequest(
            lane_id=member.lane_id,
            run_id=member.run_id,
            candidate_sha=member.candidate_sha,
            job_id=member.job_id,
        )
        for member in members
    )
    try:
        return stack_candidates(
            repo,
            base_sha=base_sha,
            members=requests,
            stack_id=session_id,
            created_at=created_at,
        )
    except MergeQueueError as exc:
        raise ReviewSessionError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Prompt rendering
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionLanePrompt:
    """One lane's bounded section of a session prompt."""

    member: SessionMember
    task: str
    clauses: tuple[str, ...]
    gate_info: str
    changed_paths: tuple[str, ...]
    omitted_paths: tuple[str, ...]
    diff_text: str
    worker_report: str
    evidence: str
    review_focus: str


def _lane_manifest(lane: SessionLanePrompt) -> str:
    omitted = set(lane.omitted_paths)
    lines = [
        f"Changed paths (complete manifest; {len(lane.changed_paths)} file(s)):"
    ]
    if not lane.changed_paths:
        lines.append("- (no changed paths recorded)")
    for path in lane.changed_paths:
        marker = " (diff omitted below; read it from the snapshot)" if path in omitted else ""
        lines.append(f"- {path}{marker}")
    return "\n".join(lines)


def render_session_prompt(
    *,
    base_sha: str,
    tree_sha: str,
    lanes: Sequence[SessionLanePrompt],
) -> str:
    """Render the one reviewer prompt covering every lane in the session."""
    blocks: list[str] = []
    for lane in lanes:
        clause_block = (
            "\n" + render_acceptance_protocol(lane.clauses) if lane.clauses else ""
        )
        evidence_block = f"\n\n{lane.evidence}" if lane.evidence else ""
        worker_report = _bounded_tail(
            lane.worker_report, REVIEW_WORKER_REPORT_CHARS
        )
        worker_block = (
            "\n\nWorker's final report for this lane (the worker's own claim, not "
            f"engine verification):\n{worker_report}"
            if lane.worker_report.strip()
            else ""
        )
        focus_block = (
            "\n\nPlanner review focus for this lane (additional attention only):\n"
            f"{lane.review_focus}"
            if lane.review_focus
            else ""
        )
        if lane.omitted_paths:
            heading = (
                f"Lane diff (partial: {len(lane.omitted_paths)} file(s) omitted; the "
                "manifest is complete. Read every omitted file from the snapshot):"
            )
        else:
            heading = "Lane diff (complete):"
        blocks.append(
            f"=== LANE {lane.member.lane_id} ===\n"
            f"Run: {lane.member.run_id}\n"
            f"Candidate commit: {lane.member.candidate_sha}\n"
            f"Task:\n{lane.task}"
            f"{clause_block}\n\n"
            f"Gate verification: {lane.gate_info}"
            f"{evidence_block}"
            f"{worker_block}"
            f"{focus_block}\n\n"
            f"{_lane_manifest(lane)}\n\n"
            f"{heading}\n```diff\n{lane.diff_text}\n```"
        )
    lane_ids = ", ".join(lane.member.lane_id for lane in lanes)
    protocol = (
        "Review protocol (deterministic; the engine parses exactly these lines):\n"
        f"- Answer every lane listed below ({lane_ids}) and every acceptance clause.\n"
        "- Give each lane exactly one verdict line in this exact form:\n"
        "  LANE <lane-id> VERDICT: PASS\n"
        "  LANE <lane-id> VERDICT: PASS_WITH_BACKLOG\n"
        "  LANE <lane-id> VERDICT: BLOCK\n"
        "- Answer each clause once per lane, using the same numbering, in this form:\n"
        "  LANE <lane-id> CLAUSE <n>: PASS|FAIL — evidence from the diff or the "
        "engine-verified evidence\n"
        "- A lane you cannot verify is a BLOCK for that lane; a BLOCK for one lane "
        "does not block another.\n"
        "- Finish with the cross-lane section, either:\n"
        "  CROSS-LANE: NONE\n"
        "  or one line per finding:\n"
        "  CROSS-LANE FINDING: <high|low> | lanes: L1,L3 | offender: L1 | "
        "path/to/file:name — one line\n"
        "- A finding blocks every lane it names unless it states an offender among "
        "them, which then blocks only that lane.\n"
    )
    return (
        "IMPORTANT: The combined candidate tree is checked out in your current "
        "working directory as a read-only snapshot of the exact commit the session "
        "reviewed. You MAY read any file there. You cannot change it: the engine "
        "detects any write and fails the whole session.\n\n"
        "You are one independent, read-only code reviewer covering several lanes in "
        "one session. The lanes share one base and one integration tree; review each "
        "lane on its own terms, then state cross-lane problems once.\n\n"
        f"Session base commit: {base_sha}\n"
        f"Session tree commit: {tree_sha}\n"
        f"Lanes in this session: {len(lanes)}\n\n"
        + "\n\n".join(blocks)
        + "\n\n"
        + protocol
    )


def render_session_format_reask(
    *,
    parse: SessionParse,
    members: Sequence[SessionMember],
    clauses: Mapping[str, tuple[str, ...]],
    previous_output: str,
    max_previous_chars: int = 4000,
) -> str:
    """Render the one bounded re-ask for missing member lines or cross-lane.

    It asks only for what the deterministic parser could not read, never for a
    new judgement: the existing member verdicts are kept.
    """
    previous = previous_output.strip()
    if len(previous) > max_previous_chars:
        previous = previous[:max_previous_chars] + "\n... [truncated by the engine]"
    lines = [
        "Session format re-ask (one attempt; deterministic gate).",
        "",
        "Your previous answer could not be fully read. The verdicts that were "
        "readable are kept; only the missing lines are asked for. Do not repeat "
        "the whole review.",
        "",
        "Previous answer:",
        "---",
        previous,
        "---",
        "",
    ]
    for member in members:
        verdict = parse.verdict_for(member.lane_id)
        if verdict is None or verdict.format_retry_eligible:
            lines.append(
                f"LANE {member.lane_id} VERDICT: PASS|PASS_WITH_BACKLOG|BLOCK"
            )
        missing_clauses = (
            verdict.clauses.missing
            if verdict is not None and verdict.clauses is not None
            else ()
        )
        for number in missing_clauses:
            lines.append(
                f"LANE {member.lane_id} CLAUSE {number}: PASS|FAIL — evidence"
            )
        lane_clauses = clauses.get(member.lane_id, ())
        for number, clause in enumerate(lane_clauses, start=1):
            if missing_clauses and number in missing_clauses:
                lines.append(f"  clause {number}: {clause}")
    if not parse.cross_lane_ok:
        lines.extend(
            [
                "End with exactly one of:",
                "  CROSS-LANE: NONE",
                "  CROSS-LANE FINDING: <high|low> | lanes: <lane-id,...> | "
                "offender: <lane-id> | <location> — one line",
            ]
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Deterministic per-lane parser
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CrossLaneFinding:
    """One parsed cross-lane finding."""

    severity: str
    lanes: tuple[str, ...]
    offender: str | None
    location: str
    text: str


@dataclass(frozen=True)
class MemberVerdict:
    """One member's deterministic outcome from a session answer."""

    lane_id: str
    run_id: str
    candidate_sha: str
    verdict: ReviewVerdict
    summary: str
    details: str
    clauses: ClauseCoverage | None = None
    format_retry_eligible: bool = False
    findings: tuple[str, ...] = ()


@dataclass(frozen=True)
class SessionParse:
    """The deterministic reading of one session answer."""

    verdicts: tuple[MemberVerdict, ...]
    findings: tuple[CrossLaneFinding, ...]
    cross_lane_ok: bool
    format_reask_eligible: bool
    notes: tuple[str, ...] = ()

    def verdict_for(self, lane_id: str) -> MemberVerdict | None:
        for verdict in self.verdicts:
            if verdict.lane_id == lane_id:
                return verdict
        return None

    @property
    def approving(self) -> bool:
        """True when every lane in the session is a substantive approval."""
        return bool(self.verdicts) and all(
            verdict.verdict in _APPROVING for verdict in self.verdicts
        )


def _parse_cross_lane(
    line: str, known_lanes: frozenset[str]
) -> tuple[CrossLaneFinding | None, bool]:
    """Parse one cross-lane line; ``(finding, valid)`` with no finding on NONE."""
    none_match = _CROSS_NONE.match(line)
    finding_match = _CROSS_FINDING.match(line)
    if finding_match is not None:
        parts = [part.strip() for part in line[finding_match.end() :].split("|")]
        severity = parts[0].lower() if parts else ""
        if severity not in ("high", "low"):
            return None, False
        lanes: tuple[str, ...] = ()
        offender: str | None = None
        location_parts: list[str] = []
        for part in parts[1:]:
            lowered = part.lower()
            if lowered.startswith("lanes:"):
                lanes = tuple(
                    token
                    for token in re.split(r"[,\s]+", part[len("lanes:") :].strip())
                    if token
                )
            elif lowered.startswith("offender:"):
                candidate = part[len("offender:") :].strip()
                offender = candidate or None
            elif part:
                location_parts.append(part)
        location = " | ".join(location_parts)
        if not lanes or any(lane not in known_lanes for lane in lanes):
            return None, False
        if not location:
            return None, False
        if offender is not None and offender not in lanes:
            # Fail closed when the offender is not one of the named lanes.
            offender = None
        return (
            CrossLaneFinding(
                severity=severity,
                lanes=lanes,
                offender=offender,
                location=location,
                text=line.strip(),
            ),
            True,
        )
    if none_match is not None:
        rest = none_match.group("rest").strip().strip("*_` ")
        if rest.upper() == "NONE":
            return None, True
        return None, False
    return None, False


def parse_session_output(
    output_text: str,
    *,
    members: Sequence[SessionMember],
    clauses: Mapping[str, tuple[str, ...]],
    cross_lane_text: str | None = None,
) -> SessionParse:
    """Read one session answer into one outcome per lane, fail closed.

    A lane with no parseable verdict is a ``BLOCK`` for that lane only; a
    cross-lane finding blocks the lanes it names (or only a stated offender);
    an unreadable cross-lane section marks the batch invalid without rewriting
    any member's verdict.
    """
    known = frozenset(member.lane_id for member in members)
    cross_text = output_text if cross_lane_text is None else cross_lane_text
    lane_verdicts: dict[str, list[ReviewVerdict]] = {member.lane_id: [] for member in members}
    lane_clauses: dict[str, list[str]] = {member.lane_id: [] for member in members}
    lane_notes: dict[str, list[str]] = {member.lane_id: [] for member in members}
    notes: list[str] = []
    findings: list[CrossLaneFinding] = []
    cross_seen = False
    cross_ok = True
    for line in cross_text.splitlines():
        if (
            _CROSS_FINDING.match(line) is None
            and _CROSS_NONE.match(line) is None
        ):
            continue
        finding, valid = _parse_cross_lane(line, known)
        cross_seen = True
        if not valid:
            cross_ok = False
            notes.append(f"unreadable cross-lane line: {line.strip()[:200]}")
        elif finding is not None:
            findings.append(finding)
    for line in output_text.splitlines():
        if (
            _CROSS_FINDING.match(line) is not None
            or _CROSS_NONE.match(line) is not None
        ):
            continue
        match = _LANE_LINE.match(line)
        if match is None:
            continue
        lane_id = match.group("lane")
        rest = match.group("rest").strip()
        if lane_id not in known:
            notes.append(f"line names unknown lane {lane_id!r}")
            continue
        verdict_match = _LANE_VERDICT.match(rest)
        if verdict_match is not None:
            token = verdict_match.group("verdict").upper()
            lane_verdicts[lane_id].append(
                ReviewVerdict.BLOCK if token == "FINAL_BLOCK" else ReviewVerdict(token)
            )
            lane_notes[lane_id].append(rest)
            continue
        if _LANE_CLAUSE.match(rest) is not None:
            lane_clauses[lane_id].append(rest)
        lane_notes[lane_id].append(rest)
    if not cross_seen:
        cross_ok = False
        notes.append("no cross-lane section (expected CROSS-LANE: NONE or a finding)")
    blocked_by_finding: dict[str, list[CrossLaneFinding]] = {
        member.lane_id: [] for member in members
    }
    for finding in findings:
        blocked = (finding.offender,) if finding.offender else finding.lanes
        for lane_id in blocked:
            blocked_by_finding[lane_id].append(finding)
    verdicts: list[MemberVerdict] = []
    retry_eligible = False
    for member in members:
        lane_id = member.lane_id
        assigned = lane_verdicts[lane_id]
        coverage = (
            clause_coverage("\n".join(lane_clauses[lane_id]), clauses[lane_id])
            if clauses.get(lane_id)
            else None
        )
        lane_details = "\n".join(lane_notes[lane_id]).strip()
        member_retry = False
        if not assigned:
            verdict = ReviewVerdict.BLOCK
            summary = (
                f"No parseable verdict line for lane {lane_id}; a lane with no "
                "readable section is blocked for that lane only."
            )
            member_retry = True
        else:
            verdict = max(assigned, key=lambda item: _VERDICT_RANK[item])
            summary = _lane_summary(lane_notes[lane_id], verdict)
            if verdict in _APPROVING and coverage is not None and not coverage.usable:
                member_retry = coverage.format_retry_eligible
                verdict = ReviewVerdict.BLOCK
                summary = (
                    f"Acceptance clause check failed: {coverage.describe()}. "
                    "A PASS is usable only when every clause has an explicit PASS "
                    "answer with evidence, so this lane fails closed."
                )
        blocked_findings = blocked_by_finding[lane_id]
        if blocked_findings:
            verdict = ReviewVerdict.BLOCK
            summary = (
                "Cross-lane finding blocks this lane: "
                + " | ".join(finding.text for finding in blocked_findings)
            )
            member_retry = False
        retry_eligible = retry_eligible or member_retry
        verdicts.append(
            MemberVerdict(
                lane_id=lane_id,
                run_id=member.run_id,
                candidate_sha=member.candidate_sha,
                verdict=verdict,
                summary=summary,
                details=lane_details,
                clauses=coverage,
                format_retry_eligible=member_retry,
                findings=tuple(finding.text for finding in blocked_findings),
            )
        )
    return SessionParse(
        verdicts=tuple(verdicts),
        findings=tuple(findings),
        cross_lane_ok=cross_ok,
        format_reask_eligible=retry_eligible or not cross_ok,
        notes=tuple(notes),
    )


def _lane_summary(lines: Sequence[str], verdict: ReviewVerdict) -> str:
    """A bounded, reviewer-authored summary for one lane."""
    text = " ".join(line.strip() for line in lines if line.strip()).strip()
    if not text:
        return f"Review session verdict: {verdict.value}"
    return _bounded_tail(text, 600)


# ---------------------------------------------------------------------------
# Records and the binding projection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionVerdict:
    """A session verdict bound to exactly one member candidate."""

    review: ReviewResult
    session_id: str
    dispatch_evidence_id: str
    session_base_sha: str
    session_tree_sha: str
    lane_id: str
    candidate_sha: str
    cross_lane_findings: tuple[str, ...]


def _session_details(
    verdict: MemberVerdict, cross_lane: Sequence[str]
) -> str:
    parts: list[str] = []
    if verdict.details:
        parts.append(
            f"Session section for lane {verdict.lane_id}:\n{verdict.details}"
        )
    if verdict.findings:
        parts.append(
            "Cross-lane findings touching this lane:\n"
            + "\n".join(verdict.findings)
        )
    elif cross_lane:
        parts.append(
            "Cross-lane section: findings name other lanes only.\n"
            + "\n".join(cross_lane)
        )
    else:
        parts.append("Cross-lane section: NONE")
    return "\n\n".join(parts)


def record_session_verdicts(
    *,
    session_id: str,
    base_sha: str,
    tree_sha: str,
    members: Sequence[SessionMember],
    parse: SessionParse,
    provider: str,
    model: str,
    dispatch_evidence_id: str,
    anchor_db: Database,
    db_for_run: Callable[[str], Database],
    created_at: str | None = None,
) -> tuple[tuple[str, ReviewResult], ...]:
    """Write one review row and one binding event per member, plus one batch record.

    The ``reviews`` row is the verdict over that member's candidate.  The
    ``review_session_verdict`` event is the durable binding the accept engine,
    the candidate projection and auto-accept read; its shape mirrors
    ``review_carried`` and it names the session tree so no one mistakes it for
    a review of that tree.
    """
    timestamp = created_at or current_iso_timestamp()
    cross_lane = [finding.text for finding in parse.findings]
    recorded: list[tuple[str, ReviewResult]] = []
    anchor_id = members[0].run_id
    for member in members:
        verdict = parse.verdict_for(member.lane_id)
        if verdict is None:
            raise ReviewSessionError(
                f"session {session_id} has no parsed verdict for lane {member.lane_id}"
            )
        review_id = f"rev_{uuid.uuid4().hex[:10]}"
        resolved = (
            member.lane_id,
            ReviewResult(
                id=review_id,
                run_id=member.run_id,
                provider=provider,
                model=model,
                verdict=verdict.verdict,
                summary=(
                    f"Review session {session_id} ({len(members)} lanes): "
                    f"{verdict.summary}"
                ),
                details=_session_details(verdict, cross_lane),
                created_at=timestamp,
            ),
        )
        target_db = db_for_run(member.run_id)
        target_db.create_review(resolved[1])
        target_db.record_event(
            member.run_id,
            SESSION_VERDICT_EVENT,
            payload={
                "review_id": review_id,
                "verdict": verdict.verdict.value,
                "provider": provider,
                "model": model,
                "summary": resolved[1].summary,
                "details": resolved[1].details,
                "created_at": timestamp,
                "session_id": session_id,
                "dispatch_evidence_id": dispatch_evidence_id,
                "lane_id": member.lane_id,
                "candidate_sha": member.candidate_sha,
                "session_base_sha": base_sha,
                "session_tree_sha": tree_sha,
                "cross_lane_findings": list(verdict.findings),
                "format_reask_eligible": verdict.format_retry_eligible,
            },
        )
        recorded.append(resolved)
    anchor_db.record_event(
        anchor_id,
        SESSION_COMPLETED_EVENT,
        payload={
            "session_id": session_id,
            "anchor_run_id": anchor_id,
            "base_sha": base_sha,
            "tree_sha": tree_sha,
            "dispatch_evidence_id": dispatch_evidence_id,
            "provider": provider,
            "model": model,
            "cross_lane_ok": parse.cross_lane_ok,
            "cross_lane_findings": cross_lane,
            "members": [
                {
                    "lane_id": member.lane_id,
                    "run_id": member.run_id,
                    "candidate_sha": member.candidate_sha,
                    "review_id": review.id,
                    "verdict": review.verdict.value,
                }
                for member, (_, review) in zip(members, recorded, strict=True)
            ],
            "notes": list(parse.notes),
        },
    )
    return tuple(recorded)


def session_review_for(
    db: Database, run_id: str, candidate_sha: str
) -> SessionVerdict | None:
    """The newest session verdict naming exactly ``candidate_sha``, if any.

    A malformed record is skipped, never treated as an approval.
    """
    for event in reversed(db.get_events_by_type(run_id, SESSION_VERDICT_EVENT)):
        payload = event.payload if isinstance(event.payload, dict) else {}
        if payload.get("candidate_sha") != candidate_sha:
            continue
        try:
            review = ReviewResult(
                id=str(payload["review_id"]),
                run_id=run_id,
                provider=str(payload.get("provider") or ""),
                model=str(payload.get("model") or ""),
                verdict=ReviewVerdict(str(payload["verdict"])),
                summary=str(payload.get("summary") or ""),
                details=str(payload.get("details") or ""),
                created_at=str(payload.get("created_at") or event.created_at),
            )
            findings_raw = payload.get("cross_lane_findings") or []
            findings = (
                tuple(str(item) for item in findings_raw)
                if isinstance(findings_raw, list)
                else ()
            )
            return SessionVerdict(
                review=review,
                session_id=str(payload["session_id"]),
                dispatch_evidence_id=str(payload.get("dispatch_evidence_id") or ""),
                session_base_sha=str(payload["session_base_sha"]),
                session_tree_sha=str(payload["session_tree_sha"]),
                lane_id=str(payload["lane_id"]),
                candidate_sha=str(payload["candidate_sha"]),
                cross_lane_findings=findings,
            )
        except (KeyError, ValueError):
            continue
    return None


# ---------------------------------------------------------------------------
# Engine: one model call over the combined tree
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionLane:
    """One runnable lane: its records plus the store that owns its run."""

    member: SessionMember
    db: Database
    run: Run
    attempt: Attempt


@dataclass(frozen=True)
class SessionOutcome:
    """What one session attempt produced."""

    session_id: str
    base_sha: str
    tree_sha: str
    tree_created_at: str
    plan: SessionPlan
    parse: SessionParse | None
    reviews: tuple[tuple[str, ReviewResult], ...]
    provider: str
    model: str
    format_reask_used: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.parse is not None


def _policy_key(run: Run) -> str:
    """The admission inputs a session requires every member to share.

    One reviewer/reviewer-admission decision must be valid for every lane, so
    lanes whose data policy, capabilities, or frozen policy snapshots differ
    are reviewed solo rather than grouped under another lane's authority.
    """
    config = _run_config_dict(run)
    capabilities = tuple(sorted(str(item) for item in config.get("required_capabilities", ())))
    payload = {
        "repo": str(Path(run.target_repo).resolve()),
        "base": run.base_commit,
        "gate": run.gate_command,
        "training": run.training_allowed,
        "capabilities": capabilities,
        "reserve": bool(config.get("reserve_override", False)),
        "control_plane": run.control_plane_snapshot_digest or run.control_plane_snapshot_json,
        "routing": run.routing_snapshot_json,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _run_config_dict(run: Run) -> dict[str, Any]:
    if not run.config_json:
        return {}
    try:
        raw = json.loads(run.config_json)
    except (TypeError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _final_candidate(db: Database, run_id: str, candidate_sha: str) -> Attempt:
    attempts = [
        attempt
        for attempt in db.get_attempts_for_run(run_id)
        if attempt.status == AttemptStatus.SUCCESS
        and attempt.commit_sha == candidate_sha
    ]
    if not attempts:
        raise ReviewSessionError(
            f"run {run_id} has no successful candidate {candidate_sha[:8]}"
        )
    return attempts[-1]


def session_lane(
    db: Database, *, lane_id: str, run_id: str, candidate_sha: str,
    repo: Path | str, job_id: str | None = None,
) -> SessionLane:
    """Load one run, its candidate attempt and its size readings."""
    run = db.get_run(run_id)
    if run is None:
        raise ReviewSessionError(f"unknown run {run_id!r}")
    if run.status not in (RunStatus.COMPLETED, RunStatus.RUNNING):
        raise ReviewSessionError(
            f"run {run_id} is {run.status.value.lower()}; only a completed "
            "candidate can join a review session"
        )
    attempt = _final_candidate(db, run_id, candidate_sha)
    size = lane_size(repo, run.base_commit, candidate_sha)
    return SessionLane(
        member=SessionMember(
            lane_id=lane_id,
            run_id=run_id,
            candidate_sha=candidate_sha,
            job_id=job_id,
            diff_bytes=size.diff_bytes,
            changed_lines=size.changed_lines,
            policy_key=_policy_key(run),
        ),
        db=db,
        run=run,
        attempt=attempt,
    )


class ReviewSessionEngine:
    """Runs one grouped review call over an already-formed candidate tree."""

    def __init__(
        self,
        *,
        registry: AdapterRegistry | None = None,
        readiness_service: Any | None = None,
        db_for_run: Callable[[str], Database] | None = None,
    ) -> None:
        if registry is None:
            from saberops.workers.registry import AdapterRegistry

            registry = AdapterRegistry.default()
        self.registry = registry
        self.readiness_service = readiness_service
        self._db_for_run = db_for_run

    def db_for_run(self, run_id: str, fallback: Database) -> Database:
        if self._db_for_run is not None:
            return self._db_for_run(run_id)
        target = fallback.get_run(run_id)
        if target is not None:
            return fallback
        try:
            from saberops.runtime import db_path_for_run

            path = db_path_for_run(run_id)
        except Exception:  # unreadable runtime layout falls back, never crashes
            path = None
        if path is None:
            return fallback
        return Database(path, owner_db=getattr(fallback, "owner_db", None))

    def run_session(
        self,
        *,
        repo: Path | str,
        base_sha: str,
        lanes: Sequence[SessionLane],
        tree_sha: str | None = None,
        session_id: str | None = None,
        timeout: float = 300.0,
        reviewer_override: WorkerCandidate | None = None,
        created_at: datetime | None = None,
    ) -> SessionOutcome:
        if len(lanes) < 2:
            raise ReviewSessionError(
                "a review session needs at least two lanes; review them one at a time"
            )
        if len(lanes) > MAX_SESSION_LANES:
            raise ReviewSessionError(
                f"a review session covers at most {MAX_SESSION_LANES} lanes, "
                f"got {len(lanes)}"
            )
        repo_path = Path(repo).expanduser().resolve()
        members = tuple(lane.member for lane in lanes)
        for lane in lanes:
            if lane.run.base_commit != base_sha:
                raise ReviewSessionError(
                    f"lane {lane.member.lane_id} is based on "
                    f"{lane.run.base_commit[:8]}, not the session base {base_sha[:8]}"
                )
        resolved_id = session_id or f"sess_{uuid.uuid4().hex[:10]}"
        tree_created_at = created_at or datetime.now(UTC)
        plan = plan_session(members, len(members))
        if len(plan.grouped) != len(members):
            raise ReviewSessionError(
                "the session's lanes are not all groupable; plan them individually"
            )
        tree = self._resolve_tree(
            repo_path,
            base_sha=base_sha,
            members=members,
            tree_sha=tree_sha,
            session_id=resolved_id,
            created_at=tree_created_at,
        )
        if tree is None:
            return self._refuse(
                lanes, resolved_id, base_sha, plan,
                reason="session_tree_unavailable",
                detail="no session tree could be built from these candidates",
            )
        anchor = lanes[0]
        anchor_db = anchor.db
        anchor_db.record_event(
            anchor.member.run_id,
            SESSION_STARTED_EVENT,
            payload={
                "session_id": resolved_id,
                "anchor_run_id": anchor.member.run_id,
                "base_sha": base_sha,
                "tree_sha": tree,
                "tree_created_at": tree_created_at.isoformat(),
                "max_lanes": len(members),
                "limits": {
                    "lanes": MAX_SESSION_LANES,
                    "lane_diff_bytes": SESSION_LANE_DIFF_BUDGET_BYTES,
                    "session_diff_bytes": SESSION_DIFF_BUDGET_BYTES,
                    "lane_changed_lines": SESSION_LANE_MAX_CHANGED_LINES,
                },
                "members": [
                    {
                        "lane_id": lane.member.lane_id,
                        "run_id": lane.member.run_id,
                        "candidate_sha": lane.member.candidate_sha,
                    }
                    for lane in lanes
                ],
            },
        )
        clauses = {
            lane.member.lane_id: extract_acceptance_clauses(lane.run.task)
            for lane in lanes
        }
        prompts = self._lane_prompts(
            repo_path, base_sha, lanes, session_id=resolved_id
        )
        prompt = render_session_prompt(
            base_sha=base_sha, tree_sha=tree, lanes=prompts
        )
        prompt_bytes = len(prompt.encode("utf-8"))
        try:
            choice = self._select_reviewer(
                lanes,
                prompt_bytes=prompt_bytes,
                reviewer_override=reviewer_override,
            )
        except ReviewSessionError as exc:
            return self._refuse(
                lanes, resolved_id, base_sha, plan,
                reason="no_eligible_reviewer", detail=str(exc),
            )
        reviewer, adapter, tier, resolved = choice
        first = self._invoke(
            session_id=resolved_id,
            anchor=anchor,
            reviewers=(reviewer, adapter, tier, resolved),
            repo_path=repo_path,
            tree_sha=tree,
            prompt=prompt,
            base_sha=base_sha,
            timeout=timeout,
            suffix="",
        )
        if first.error is not None:
            return self._refuse(
                lanes, resolved_id, base_sha, plan,
                reason="review_session_failed", detail=first.error,
            )
        parse = parse_session_output(
            first.output or "", members=members, clauses=clauses
        )
        reask_used = False
        if parse.format_reask_eligible:
            reask_used = True
            reask = render_session_format_reask(
                parse=parse,
                members=members,
                clauses=clauses,
                previous_output=first.output or "",
            )
            second = self._invoke(
                session_id=resolved_id,
                anchor=anchor,
                reviewers=(reviewer, adapter, tier, resolved),
                repo_path=repo_path,
                tree_sha=tree,
                prompt=reask,
                base_sha=base_sha,
                timeout=timeout,
                suffix="_fmt",
            )
            if second.error is not None:
                anchor_db.record_event(
                    anchor.member.run_id,
                    "review_session_format_retry",
                    payload={
                        "session_id": resolved_id,
                        "usable": False,
                        "error": second.error,
                        "first_missing": [
                            verdict.lane_id
                            for verdict in parse.verdicts
                            if verdict.format_retry_eligible
                        ],
                    },
                )
            else:
                parse = parse_session_output(
                    (first.output or "") + "\n\n" + (second.output or ""),
                    members=members,
                    clauses=clauses,
                    cross_lane_text=second.output or "",
                )
                anchor_db.record_event(
                    anchor.member.run_id,
                    "review_session_format_retry",
                    payload={
                        "session_id": resolved_id,
                        "usable": not parse.format_reask_eligible,
                        "missing_lanes": [
                            verdict.lane_id
                            for verdict in parse.verdicts
                            if verdict.format_retry_eligible
                        ],
                        "cross_lane_ok": parse.cross_lane_ok,
                    },
                )
        recorded = record_session_verdicts(
            session_id=resolved_id,
            base_sha=base_sha,
            tree_sha=tree,
            members=members,
            parse=parse,
            provider=reviewer.provider,
            model=reviewer.model,
            dispatch_evidence_id=first.dispatch_id,
            anchor_db=anchor_db,
            db_for_run=lambda run_id: self.db_for_run(run_id, anchor_db),
        )
        return SessionOutcome(
            session_id=resolved_id,
            base_sha=base_sha,
            tree_sha=tree,
            tree_created_at=tree_created_at.isoformat(),
            plan=plan,
            parse=parse,
            reviews=recorded,
            provider=reviewer.provider,
            model=reviewer.model,
            format_reask_used=reask_used,
        )

    # -- internals ---------------------------------------------------------

    def _resolve_tree(
        self,
        repo_path: Path,
        *,
        base_sha: str,
        members: Sequence[SessionMember],
        tree_sha: str | None,
        session_id: str,
        created_at: datetime | None,
    ) -> str | None:
        if tree_sha is None:
            stack = build_session_tree(
                repo_path,
                base_sha=base_sha,
                members=members,
                session_id=session_id,
                created_at=created_at,
            )
            return stack.combined_sha
        if not GitManager.commit_exists(repo_path, tree_sha):
            raise ReviewSessionError(f"session tree {tree_sha[:8]} is not a commit")
        for member in members:
            if not GitManager.is_ancestor(repo_path, member.candidate_sha, tree_sha):
                raise ReviewSessionError(
                    f"session tree does not contain lane {member.lane_id} "
                    f"({member.candidate_sha[:8]})"
                )
        return tree_sha

    def _lane_prompts(
        self,
        repo_path: Path,
        base_sha: str,
        lanes: Sequence[SessionLane],
        *,
        session_id: str,
    ) -> tuple[SessionLanePrompt, ...]:
        remaining = SESSION_DIFF_BUDGET_BYTES
        prompts: list[SessionLanePrompt] = []
        for lane in lanes:
            diff = run_process(
                ["git", "diff", "--no-ext-diff", base_sha, lane.member.candidate_sha, "--"],
                cwd=repo_path,
            )
            if not diff.passed:
                raise ReviewSessionError(
                    f"review evidence unavailable for lane {lane.member.lane_id}: "
                    f"{diff.stderr.strip()[:300]}"
                )
            budget = max(0, min(SESSION_LANE_DIFF_BUDGET_BYTES, remaining))
            diff_text, omitted = _bounded_review_diff(diff.stdout, budget)
            changed = run_process(
                ["git", "diff", "--name-only", base_sha, lane.member.candidate_sha, "--"],
                cwd=repo_path,
            )
            changed_paths = tuple(
                line.strip() for line in changed.stdout.splitlines() if line.strip()
            )
            checks = lane.db.get_checks_for_attempt(lane.attempt.id)
            gate_info = (
                f"Gate command: '{checks[-1].gate_command}' "
                f"(exit code: {checks[-1].exit_code})"
                if checks
                else "No gate check recorded"
            )
            clauses = extract_acceptance_clauses(lane.run.task)
            try:
                from saberops.plan_runner import lane_touches_for_run

                touches = lane_touches_for_run(lane.db, lane.member.run_id)
            except Exception:  # noqa: BLE001 - scope is evidence, never a block
                touches = ()
            last_check = checks[-1] if checks else None
            try:
                evidence = build_review_evidence(
                    worktree=Path(lane.attempt.worktree_path),
                    base_commit=lane.run.base_commit,
                    task=lane.run.task,
                    clauses=clauses,
                    gate_command=last_check.gate_command if last_check else None,
                    gate_exit_code=last_check.exit_code if last_check else None,
                    gate_stdout=last_check.stdout if last_check else "",
                    gate_stderr=last_check.stderr if last_check else "",
                    touches=touches,
                )
            except Exception as exc:
                lane.db.record_event(
                    lane.member.run_id,
                    "review_session_evidence_failed",
                    payload={
                        "session_id": session_id,
                        "error": str(exc)[:500],
                        "candidate_sha": lane.member.candidate_sha,
                    },
                )
                if clauses:
                    raise ReviewSessionError(
                        "review evidence unavailable: engine-verified evidence "
                        f"could not be built for lane {lane.member.lane_id}: {exc}"
                    ) from exc
                evidence = ""
            remaining = max(0, remaining - len(diff_text.encode("utf-8")))
            prompts.append(
                SessionLanePrompt(
                    member=lane.member,
                    task=lane.run.task,
                    clauses=clauses,
                    gate_info=gate_info,
                    changed_paths=changed_paths,
                    omitted_paths=omitted,
                    diff_text=diff_text,
                    worker_report=(lane.attempt.worker_stdout or "").strip(),
                    evidence=evidence,
                    review_focus=_review_focus_from_run(lane.run),
                )
            )
        return tuple(prompts)

    def _select_reviewer(
        self,
        lanes: Sequence[SessionLane],
        *,
        prompt_bytes: int,
        reviewer_override: WorkerCandidate | None,
    ) -> tuple[WorkerCandidate, WorkerAdapter, Tier, Any]:
        from saberops.control_plane import (
            legacy_frozen_control_plane,
            reconstruct_frozen_control_plane,
        )
        from saberops.control_plane.binding_store import (
            BindingStoreError,
            load_owner_bindings,
        )
        from saberops.control_plane.bindings import (
            BindingResolutionError,
            resolve_reviewer_candidate_binding,
        )

        tier_order = {Tier.T1: 1, Tier.T2: 2, Tier.T3: 3}
        tier = max(
            (_review_tier_decision(lane.run).effective_tier for lane in lanes),
            key=lambda item: tier_order[item],
        )
        anchor = lanes[0]
        config = _run_config_dict(anchor.run)
        required_capabilities = tuple(
            str(item) for item in config.get("required_capabilities", ())
        )
        reserve_override = bool(config.get("reserve_override", False))
        if anchor.run.control_plane_snapshot_json is not None:
            frozen = reconstruct_frozen_control_plane(
                anchor.run.control_plane_snapshot_json,
                anchor.run.control_plane_snapshot_digest,
            )
        elif anchor.run.control_plane_snapshot_digest is not None:
            raise ReviewSessionError(
                "the anchor run has a control-plane digest without its snapshot"
            )
        else:
            frozen = legacy_frozen_control_plane(
                required_capabilities=required_capabilities,
                reserve_override=reserve_override,
            )
        implementer_models = {
            _normalized_model(lane.attempt.model) for lane in lanes
        }
        try:
            role_owner = load_owner_bindings()
        except BindingStoreError:
            role_owner = None
        ladder: list[WorkerCandidate] = []
        if role_owner is not None and role_owner.reviewer_binding_ids is not None:
            if role_owner.reviewer_binding_ids == ():
                raise ReviewSessionError("no reviewer models selected")
            for binding_id in role_owner.role_binding_ids("reviewer"):
                binding = role_owner.registry.try_get(binding_id)
                if binding is None:
                    continue
                if _normalized_model(binding.model) in implementer_models:
                    # Anti-self extends to every member's implementer.
                    continue
                ladder.append(
                    WorkerCandidate(
                        provider=binding.provider,
                        model=binding.model,
                        binding_id=binding_id,
                    )
                )
        elif reviewer_override is not None:
            if _normalized_model(reviewer_override.model) in implementer_models:
                raise ReviewSessionError(
                    "configured reviewer "
                    f"{reviewer_override.provider}/{reviewer_override.model} is an "
                    "implementer of one session lane; refusing self-review rather "
                    "than substituting another reviewer"
                )
            ladder = [reviewer_override]
        else:
            ladder = select_reviewer_ladder_unfiltered(
                anchor.attempt.provider,
                anchor.attempt.model,
                tier,
            )
            ladder = [
                candidate
                for candidate in ladder
                if _normalized_model(candidate.model) not in implementer_models
            ]
        if not ladder:
            raise ReviewSessionError(
                "no reviewer remains after excluding every member's implementer"
            )
        try:
            from saberops.capacity.snapshot import effective_quota_states

            quota_states = effective_quota_states(anchor.db)
        except Exception:
            quota_states = anchor.db.list_quota()
        registry = self.registry
        refusal_notes: list[str] = []
        for candidate in ladder:
            adapter = registry.get(candidate.provider)
            if adapter is None:
                refusal_notes.append(
                    f"{candidate.provider}/{candidate.model}: no adapter"
                )
                continue
            resolved: Any = None
            candidate_binding_id: str | None = getattr(
                candidate, "binding_id", None
            )
            if candidate_binding_id:
                try:
                    resolved = resolve_reviewer_candidate_binding(
                        registry=(
                            role_owner.registry if role_owner is not None else None
                        ),
                        candidate_binding_id=candidate_binding_id,
                        provider=candidate.provider,
                        model=candidate.model,
                        adapter=adapter,
                    )
                except BindingResolutionError as exc:
                    refusal_notes.append(
                        f"{candidate.provider}/{candidate.model}: {exc.reason}"
                    )
                    continue
                adapter = resolved.adapter
            readiness = None
            if self.readiness_service is not None:
                readiness = (
                    self.readiness_service.admission_for(
                        provider=candidate.provider,
                        profile_id=resolved.profile_id,
                    )
                    if resolved is not None
                    else self.readiness_service.admission_for(
                        provider=candidate.provider
                    )
                )
            skip_reason: str | None = None
            for lane in lanes:
                skip_reason = _pre_dispatch_skip_reason(
                    candidate=candidate,
                    adapter=adapter,
                    training_allowed=lane.run.training_allowed,
                    quota_states=quota_states,
                    prompt_bytes=prompt_bytes,
                    policy=frozen.policy,
                    required_capabilities=frozen.required_capabilities,
                    control_plane_digest=frozen.digest,
                    binding_pool_id=(
                        resolved.quota_pool_id if resolved is not None else None
                    ),
                    readiness_state=(
                        readiness.state if readiness is not None else None
                    ),
                    readiness_reason=(
                        readiness.reason if readiness is not None else None
                    ),
                    readiness_executable_available=(
                        readiness.executable_available
                        if readiness is not None
                        else True
                    ),
                    worker_candidate=lane.attempt,
                    db=lane.db,
                )
                if skip_reason is not None:
                    lane.db.record_event(
                        lane.member.run_id,
                        "review_candidate_skipped",
                        payload={
                            "provider": candidate.provider,
                            "model": candidate.model,
                            "reason": skip_reason,
                            "session_id": lanes[0].member.run_id,
                        },
                    )
                    break
            if skip_reason is not None:
                refusal_notes.append(
                    f"{candidate.provider}/{candidate.model}: {skip_reason}"
                )
                continue
            return candidate, adapter, tier, resolved
        raise ReviewSessionError(
            "no eligible reviewer for this session: " + "; ".join(refusal_notes[:6])
        )

    def _invoke(
        self,
        *,
        session_id: str,
        anchor: SessionLane,
        reviewers: tuple[WorkerCandidate, WorkerAdapter, Tier, Any],
        repo_path: Path,
        tree_sha: str,
        prompt: str,
        base_sha: str,
        timeout: float,
        suffix: str,
    ) -> _Invocation:
        reviewer, adapter, tier, resolved = reviewers
        anchor_db = anchor.db
        association_id = f"{session_id}{suffix}"
        prompt_bytes = len(prompt.encode("utf-8"))
        from saberops.owner_mode import load_owner_mode_settings

        evidence = new_dispatch_evidence(
            run_id=anchor.member.run_id,
            association_id=association_id,
            stage=DispatchStage.REVIEW,
            role=DispatchRole.CHECK,
            tier=tier,
            dispatch_reason=DispatchReason.INDEPENDENT_REVIEW,
            requested_provider=reviewer.provider,
            requested_model=reviewer.model,
            task=prompt,
            base_sha=base_sha,
            context_mode="REVIEW_SESSION",
            raw_parent_included=True,
            prompt_transport=adapter.prompt_transport_for(prompt_bytes),
            authority_mode=load_owner_mode_settings().mode.value,
            binding_id=getattr(resolved, "binding_id", None),
            profile_id=getattr(resolved, "profile_id", None),
            quota_pool_id=getattr(resolved, "quota_pool_id", None),
        )
        anchor_db.create_dispatch_evidence(evidence)
        result = WorkerResult(
            provider=reviewer.provider,
            model=reviewer.model,
            status=AttemptStatus.FAILED,
            summary="Reviewer was not dispatched",
            stdout="",
            stderr="",
            error="reviewer was not dispatched",
        )
        created: Path | None = None
        try:
            created = GitManager.create_detached_worktree(
                repo_path,
                GitManager.get_default_worktree_base(repo_path)
                / f"session-{session_id}{suffix}-{uuid.uuid4().hex[:8]}",
                tree_sha,
            )
            tree_before = source_tree(created)
            request = WorkerRequest(
                task=prompt,
                worktree_path=created,
                model=reviewer.model,
                timeout_seconds=timeout,
                read_only=True,
                env=(dict(resolved.overlay) if resolved is not None else None),
            )
            from saberops.agent_sessions import observe_invocation

            result = observe_invocation(
                adapter.run,
                request,
                root=Path(anchor_db.db_path).resolve().parent / "agent-sessions",
                owner=anchor.member.run_id,
                role="reviewer",
                provider=reviewer.provider,
                association=association_id,
            )
            if source_tree(created) != tree_before:
                result.status = AttemptStatus.FAILED
                result.error = "Reviewer mutated the verification snapshot"
                result.stdout = ""
                anchor_db.record_event(
                    anchor.member.run_id,
                    "review_snapshot_mutated",
                    payload={
                        "session_id": session_id,
                        "association_id": association_id,
                        "candidate_sha": tree_sha,
                    },
                )
        except Exception as exc:  # noqa: BLE001 - refusal must be recorded
            result = WorkerResult(
                provider=reviewer.provider,
                model=reviewer.model,
                status=AttemptStatus.FAILED,
                summary="Reviewer adapter raised during session dispatch",
                stdout="",
                stderr=str(exc),
                error=str(exc),
            )
        finally:
            if created is not None:
                try:
                    GitManager.remove_worktree(repo_path, created)
                except Exception:
                    _log.warning("could not remove session worktree %s", created)
        update_dispatch_from_result(evidence, result)
        raw = (result.stdout or "") + "\n" + (result.stderr or "")
        output = ""
        error: str | None = None
        if result.status != AttemptStatus.SUCCESS:
            error = result.error or result.summary or "reviewer execution failed"
        elif not raw.strip() or "VERDICT" not in raw.upper():
            error = "reviewer returned no usable verdict output"
        else:
            output = raw
            evidence.candidate_sha = tree_sha
        anchor_db.update_dispatch_evidence(evidence)
        if result.manual_control_stopped:
            from saberops.session_control import ManualControlStopped

            raise ManualControlStopped(result.error or result.summary)
        from saberops.telemetry import persist_worker_usage

        persist_worker_usage(
            anchor_db,
            run_id=anchor.member.run_id,
            association_id=association_id,
            attempt_id=None,
            review_id=None,
            stage=DispatchStage.REVIEW,
            tier=tier,
            provider=reviewer.provider,
            model=reviewer.model,
            prompt_bytes=prompt_bytes,
            transport=adapter.prompt_transport_for(prompt_bytes),
            result=result,
        )
        if self.readiness_service is not None and result.status == AttemptStatus.SUCCESS:
            readiness = (
                self.readiness_service.admission_for(
                    provider=reviewer.provider,
                    profile_id=getattr(resolved, "profile_id", ""),
                )
                if resolved is not None
                else self.readiness_service.admission_for(provider=reviewer.provider)
            )
            if readiness.connection_id is not None:
                self.readiness_service.record_success(readiness.connection_id)
        return _Invocation(
            output=output,
            error=error,
            dispatch_id=evidence.id,
        )

    def _refuse(
        self,
        lanes: Sequence[SessionLane],
        session_id: str,
        base_sha: str,
        plan: SessionPlan,
        *,
        reason: str,
        detail: str,
    ) -> SessionOutcome:
        """Record a refusal and fail every member closed.

        A session that produced no verdict is not "no review": each member gets
        one ``REVIEW_EXECUTION_FAILED`` row, exactly the shape an ordinary
        review uses when its ladder is exhausted, so acceptance cannot mistake
        the missing verdict for "review not required".
        """
        anchor = lanes[0]
        timestamp = current_iso_timestamp()
        recorded: list[tuple[str, ReviewResult]] = []
        for lane in lanes:
            target_db = self.db_for_run(lane.member.run_id, lane.db)
            review = ReviewResult(
                id=f"rev_{uuid.uuid4().hex[:10]}",
                run_id=lane.member.run_id,
                provider="",
                model="",
                verdict=ReviewVerdict.REVIEW_EXECUTION_FAILED,
                summary=f"Review session {session_id} produced no verdict: {reason}",
                details=detail,
                created_at=timestamp,
            )
            target_db.create_review(review)
            recorded.append((lane.member.lane_id, review))
        anchor.db.record_event(
            anchor.member.run_id,
            SESSION_REFUSED_EVENT,
            payload={
                "session_id": session_id,
                "reason": reason,
                "detail": detail,
                "base_sha": base_sha,
                "members": [
                    {
                        "lane_id": lane.member.lane_id,
                        "run_id": lane.member.run_id,
                    }
                    for lane in lanes
                ],
            },
        )
        return SessionOutcome(
            session_id=session_id,
            base_sha=base_sha,
            tree_sha="",
            tree_created_at="",
            plan=plan,
            parse=None,
            reviews=tuple(recorded),
            provider="",
            model="",
            error=detail,
        )


@dataclass(frozen=True)
class _Invocation:
    output: str
    error: str | None
    dispatch_id: str
