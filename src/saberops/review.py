"""Independent code review engine with cross-provider diversity."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

from saberops.acceptance_review import (
    clause_coverage,
    extract_acceptance_clauses,
    render_acceptance_protocol,
    render_clause_format_reask,
)
from saberops.config import DEFAULT_REVIEW_LIMIT, RunConfig, reconstruct_run_config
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
    ResolvedExecutionBinding,
    resolve_reviewer_candidate_binding,
)
from saberops.db import Database, current_iso_timestamp
from saberops.dispatch import (
    capacity_probe_event_payload,
    control_plane_decision,
    is_red_line_reason,
)
from saberops.git import GitManager
from saberops.models import (
    AttemptStatus,
    DispatchEvidence,
    DispatchOutcome,
    DispatchReason,
    DispatchRole,
    DispatchStage,
    PhaseKind,
    ProviderReadiness,
    QuotaState,
    ReviewFinding,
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
from saberops.observability.phase_telemetry import measure_phase
from saberops.owner_mode import load_owner_mode_settings
from saberops.process import run_process
from saberops.provenance import ProvenanceError, assert_run_repository
from saberops.review_evidence import build_review_evidence
from saberops.review_policy import (
    FINDING_LABELS,
    FINDINGS_PROMPT,
    ReviewPolicyVerdict,
    ReviewProtocolError,
    StructuredFinding,
    parse_review_findings,
)
from saberops.routing import (
    CANDIDATE_CODEX_SOL,
    CANDIDATE_CODEX_TERRA,
    CANDIDATE_OPENCODE_GO_DEEPSEEK_V4_PRO,
    CANDIDATE_OPENCODE_MUSE_SPARK,
    CANDIDATE_OPENCODE_OX_ALPHA,
)
from saberops.routing_config import RoutingConfigError, payload_to_snapshot
from saberops.routing_decision import TierDecision, choose_tier
from saberops.telemetry import persist_worker_usage
from saberops.verification_snapshot import fixed_snapshot, source_tree
from saberops.workers.base import WorkerAdapter
from saberops.workers.registry import AdapterRegistry

# Machine-readable pre-dispatch skip reasons are imported from dispatch for single source.

#: Bytes of candidate diff embedded in one reviewer prompt.  The complete
#: changed-path manifest is always included; the diff body stops at a file
#: boundary inside this budget and every omitted file is named so the reviewer
#: reads it from the read-only candidate snapshot.
REVIEW_DIFF_BUDGET_BYTES: int = 60_000
#: Bound on the worker's own final report carried into the review prompt.
REVIEW_WORKER_REPORT_CHARS: int = 4_000

_DIFF_FILE_HEADER = re.compile(r"(?m)^diff --git ")
_DIFF_FILE_PATH = re.compile(r"^diff --git a/(?P<path>.+?) b/(?P<target>.+)$")


def _diff_chunk_path(chunk: str) -> str | None:
    """Return the ``b/`` path of one ``diff --git`` chunk, if it has one."""
    first_line = chunk.splitlines()[0] if chunk else ""
    match = _DIFF_FILE_PATH.match(first_line)
    return match.group("target") if match else None


def _bounded_review_diff(
    diff_text: str,
    budget_bytes: int | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Return the diff text that fits the prompt budget and omitted paths.

    Splits on ``diff --git`` boundaries so an omission is always a whole file
    (never half a hunk hidden from the reviewer).  Preamble text is kept.
    A grouped review session passes its smaller per-lane budget explicitly.
    """
    budget = REVIEW_DIFF_BUDGET_BYTES if budget_bytes is None else budget_bytes
    starts = [match.start() for match in _DIFF_FILE_HEADER.finditer(diff_text)]
    if not starts:
        text = diff_text.strip()
        return (text, ())
    chunks: list[str] = []
    if starts[0] > 0:
        chunks.append(diff_text[: starts[0]])
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(diff_text)
        chunks.append(diff_text[start:end])
    included: list[str] = []
    omitted: list[str] = []
    used = 0
    for chunk in chunks:
        path = _diff_chunk_path(chunk)
        size = len(chunk.encode("utf-8"))
        if path is not None and used + size > budget:
            omitted.append(path)
            continue
        included.append(chunk)
        used += size
    return ("".join(included).strip(), tuple(omitted))



class _ReadinessAdmission(Protocol):
    """Neutral readiness input for one exact resolved connection.

    Structural (not imported) so review never depends on model_access:
    the composition layer injects the real
    :class:`saberops.model_access.ReadinessService`, which
    satisfies this shape.
    """

    @property
    def state(self) -> ProviderReadiness: ...

    @property
    def reason(self) -> str: ...

    @property
    def executable_available(self) -> bool: ...

    @property
    def connection_id(self) -> str | None: ...


class _ReadinessProvider(Protocol):
    """Composition-supplied readiness acquisition/projection seam."""

    def admission_for(
        self, *, provider: str, profile_id: str = "", backend_ref: str = ""
    ) -> _ReadinessAdmission: ...

    def record_success(self, connection_id: str) -> None: ...


def _normalized_model(model: str) -> str:
    return model.rsplit("/", 1)[-1].strip().lower()


def _bounded_tail(text: str | None, limit: int = 4000) -> str:
    """Return a bounded representation of reviewer output for diagnostics.

    Keeps the first and last ``limit`` characters of long output so both
    startup banners and terminal errors survive in persisted event payloads.
    """
    value = text or ""
    if len(value) <= 2 * limit:
        return value
    omitted = len(value) - 2 * limit
    return (
        f"{value[:limit]}\n"
        f"...[diagnostic tail truncated {omitted} middle characters]...\n"
        f"{value[-limit:]}"
    )


def _format_infra_details(notes: list[dict[str, str | None]]) -> str:
    """Render aggregated reviewer infrastructure failures into a readable block."""
    if not notes:
        return ""
    lines: list[str] = ["Reviewer infrastructure failures:"]
    for note in notes:
        provider = note.get("provider") or "?"
        model = note.get("model") or "?"
        status = note.get("status") or "?"
        error = note.get("error")
        lines.append(f"- {provider} / {model} (status={status}, error={error or 'n/a'})")
        stderr_tail = note.get("stderr_tail")
        if stderr_tail:
            lines.append(f"  stderr tail: {stderr_tail}")
        stdout_tail = note.get("stdout_tail")
        if stdout_tail:
            lines.append(f"  stdout tail: {stdout_tail}")
    return "\n".join(lines)


def _format_skipped_reviewers(details: list[dict[str, object]]) -> str:
    """Name every reviewer route that was considered and why it was refused."""
    routes: list[str] = []
    for detail in details:
        provider = detail.get("provider")
        model = detail.get("model")
        if not provider or not model:
            continue
        routes.append(f"{provider}/{model} ({detail.get('reason') or 'skipped'})")
    if not routes:
        return ""
    return "Reviewer routes tried: " + "; ".join(routes) + "."


def _pre_dispatch_skip_reason(
    *,
    candidate: WorkerCandidate,
    adapter: WorkerAdapter | None,
    training_allowed: bool,
    quota_states: list[QuotaState],
    prompt_bytes: int,
    policy: object | None = None,
    required_capabilities: tuple[str, ...] = (),
    control_plane_digest: str | None = None,
    binding_pool_id: str | None = None,
    readiness_state: ProviderReadiness | None = None,
    readiness_reason: str | None = None,
    readiness_executable_available: bool = True,
    training_required: str | None = None,
    routing_snapshot: Any | None = None,
    worker_candidate: Any | None = None,
    db: Any | None = None,
) -> str | None:
    """Determine a deterministic pre-dispatch skip reason, or None to launch.

    Delegates to the shared dispatch evaluator to ensure single-source policy.
    ``training_required`` / ``routing_snapshot`` carry the Run's frozen
    data-policy evidence so reviewer dispatch reaches the same
    decision/reason as worker dispatch and quota preflight.
    ``binding_pool_id`` scopes quota evaluation to the exact resolved
    reviewer's quota pool; ``None`` keeps the legacy
    provider-wide behavior for unbound ladder candidates.
    """
    if worker_candidate is not None:
        worker_model = _normalized_model(getattr(worker_candidate, "model", ""))
        cand_model = _normalized_model(candidate.model)
        if cand_model == worker_model:
            return "same_model_as_worker"
        from saberops.capacity.admission import matches_model_family

        for fam in ("gpt-5", "gpt-4", "deepseek", "claude", "gemini", "muse", "ox"):
            if matches_model_family(worker_candidate, fam) and matches_model_family(
                candidate, fam
            ):
                return "model_family_excluded"

    from saberops.dispatch import evaluate_eligibility

    return evaluate_eligibility(
        candidate=candidate,
        adapter=adapter,
        training_allowed=training_allowed,
        training_required=training_required,
        routing_snapshot=routing_snapshot,
        quota_states=quota_states,
        prompt_bytes=prompt_bytes,
        explicit_override=False,
        policy=policy,  # type: ignore[arg-type]
        required_capabilities=required_capabilities,
        control_plane_digest=control_plane_digest,
        binding_pool_id=binding_pool_id,
        readiness_state=readiness_state,
        readiness_reason=readiness_reason,
        readiness_executable_available=readiness_executable_available,
        db=db,
    )


def _review_limit_from_run(run: Run) -> int:
    """Resolve the review budget from a run's persisted config, if present."""
    if run.config_json:
        try:
            data = json.loads(run.config_json)
            limit = int(data.get("review_limit", DEFAULT_REVIEW_LIMIT))
            if limit >= 1:
                return limit
        except (ValueError, TypeError, json.JSONDecodeError):
            pass
    return DEFAULT_REVIEW_LIMIT


def _review_focus_from_run(run: Run) -> str:
    """Return the frozen planner review focus, or "" when none was given."""
    if not run.config_json:
        return ""
    try:
        data = json.loads(run.config_json)
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    focus = data.get("review_focus")
    if not isinstance(focus, str):
        return ""
    # Bounded so a very long planner note cannot crowd out the evidence.
    return focus.strip()[:2_000]


def _review_tier_decision(run: Run) -> TierDecision:
    """Choose REVIEW's tier from persisted policy and the whole objective.

    Modern runs persist the complete normalized routing config.  Legacy rows
    do not, so retain their historical exact-tier behavior rather than
    guessing an automatic ceiling or manual policy that was never stored.
    """
    config: RunConfig | None = None
    if run.config_json:
        try:
            data = json.loads(run.config_json)
            if isinstance(data, dict):
                config = reconstruct_run_config(data)
        except (ValueError, TypeError, json.JSONDecodeError):
            pass
    if config is None:
        config = RunConfig(
            task=run.task,
            target_repo=run.target_repo,
            routing_mode="manual",
            manual_tier=run.tier,
            max_auto_tier=run.tier,
            training_allowed=run.training_allowed,
            gate_command=run.gate_command,
        )
    return choose_tier(
        config,
        stage=DispatchStage.REVIEW,
    )


def _ordered_reviewer_candidates(
    candidate_provider: str,
    candidate_model: str,
    tier: Tier,
) -> list[WorkerCandidate]:
    """Build the ordered reviewer ladder excluding only the implementer itself.

    Training-policy and provider-availability exclusions are intentionally NOT
    applied here: they are surfaced as pre-dispatch skip reasons by the dispatch
    loop so each skip can be recorded as a machine-readable event.
    """
    model_key = _normalized_model(candidate_model)
    if model_key in ("gpt-5.6-sol", "gpt-5.6-terra"):
        base = [
            CANDIDATE_OPENCODE_MUSE_SPARK,
            CANDIDATE_OPENCODE_OX_ALPHA,
            CANDIDATE_OPENCODE_GO_DEEPSEEK_V4_PRO,
        ]
    elif model_key == "deepseek-v4-pro":
        base = [
            CANDIDATE_OPENCODE_MUSE_SPARK,
            CANDIDATE_OPENCODE_OX_ALPHA,
            CANDIDATE_CODEX_TERRA,
        ]
    elif model_key == "muse-spark-1.2-contributor":
        base = [
            CANDIDATE_OPENCODE_GO_DEEPSEEK_V4_PRO,
            CANDIDATE_OPENCODE_OX_ALPHA,
            CANDIDATE_CODEX_TERRA,
        ]
    elif model_key == "ox-alpha-free":
        base = [
            CANDIDATE_OPENCODE_GO_DEEPSEEK_V4_PRO,
            CANDIDATE_OPENCODE_MUSE_SPARK,
            CANDIDATE_CODEX_TERRA,
        ]
    else:
        base = [
            CANDIDATE_OPENCODE_GO_DEEPSEEK_V4_PRO,
            CANDIDATE_OPENCODE_MUSE_SPARK,
            CANDIDATE_OPENCODE_OX_ALPHA,
            CANDIDATE_CODEX_TERRA,
        ]

    if tier == Tier.T3:
        if candidate_provider.lower() != "codex":
            base = [CANDIDATE_CODEX_SOL]
        else:
            base = [CANDIDATE_OPENCODE_GO_DEEPSEEK_V4_PRO]

    return [candidate for candidate in base if _normalized_model(candidate.model) != model_key]


def select_reviewer_ladder_unfiltered(
    candidate_provider: str,
    candidate_model: str,
    tier: Tier,
) -> list[WorkerCandidate]:
    """Build the ordered reviewer ladder including pre-dispatch-skippable entries.

    This returns every candidate except the implementer itself, leaving
    training-policy, availability, quota, and transport exclusions to the
    dispatch loop so each is recorded as a skip event with a machine-readable
    reason and none consumes a budget slot.
    """
    return _ordered_reviewer_candidates(candidate_provider, candidate_model, tier)


FINAL_CONVERGENCE_NOTICE = (
    "FINAL CONVERGENCE REVIEW - This is the final review attempt. "
    "There is no further review cycle; return PASS, PASS_WITH_BACKLOG, or FINAL_BLOCK. "
    "FINAL_BLOCK is reserved for true release blockers (security-critical defects, "
    "data corruption/loss, fundamentally incorrect or materially non-working behavior). "
    "Minor, stylistic, optional, deferred or compromisable issues must NOT produce "
    "FINAL_BLOCK - they belong in a backlog list returned with the verdict."
)


_VERDICT_RANK: dict[ReviewVerdict, int] = {
    ReviewVerdict.PASS: 0,
    ReviewVerdict.PASS_WITH_BACKLOG: 1,
    ReviewVerdict.BLOCK: 2,
    ReviewVerdict.FINAL_BLOCK: 3,
}


def structured_review_outcome(
    output_text: str, line_verdict: ReviewVerdict, *, is_final: bool = False
) -> tuple[ReviewVerdict, tuple[StructuredFinding, ...], str]:
    """Combine the ``VERDICT:`` line with the reviewer's structured findings.

    Findings are parsed by :func:`parse_review_findings` and their disposition
    is computed, never read from prose. The result is the stricter of the
    line verdict and the computed disposition, so findings can turn a PASS
    into a BLOCK but never the reverse. Without a valid findings block the
    line verdict stands and the reason is returned as a note.
    """
    if line_verdict not in _VERDICT_RANK:
        return line_verdict, (), ""
    try:
        parsed = parse_review_findings(output_text, is_final_round=is_final)
    except ReviewProtocolError as exc:
        return line_verdict, (), f"Structured findings not recorded: {exc}"
    disposition = parsed.verdict
    if disposition is ReviewPolicyVerdict.PASS_WITH_BACKLOG:
        mapped = ReviewVerdict.PASS_WITH_BACKLOG if is_final else ReviewVerdict.PASS
    elif disposition is ReviewPolicyVerdict.PASS:
        mapped = ReviewVerdict.PASS
    elif is_final:
        # BLOCK, FINAL_BLOCK and DESIGN_RETURN all stop a final review.
        mapped = ReviewVerdict.FINAL_BLOCK
    else:
        mapped = ReviewVerdict.BLOCK
    verdict = mapped if _VERDICT_RANK[mapped] > _VERDICT_RANK[line_verdict] else line_verdict
    note = "\n".join(parsed.unstructured)
    if note:
        # Kept verbatim in the durable review detail.  These findings are not
        # part of the computed disposition (they could not be structured), so
        # the line verdict still stands exactly as before this repair.
        note = "Structured findings partly recorded as unstructured text:\n" + note
    return verdict, parsed.findings, note


def render_findings(findings: tuple[StructuredFinding, ...]) -> str:
    """Plain-text findings for review details and the repair worker's context."""
    if not findings:
        return ""
    lines = ["Structured findings:"]
    for f in findings:
        label = FINDING_LABELS.get(f.classification.value, f.classification.value)
        where = f" ({f.code_location})" if f.code_location else ""
        lines.append(f"- [{f.classification.value} {label}, {f.severity}] {f.title}{where}")
        lines.append(f"  Failure: {f.failure_scenario}")
        lines.append(f"  Minimum correction: {f.minimum_correction}")
    return "\n".join(lines)


def parse_review_output(output_text: str, is_final: bool = False) -> tuple[ReviewVerdict, str, str]:
    """Parse reviewer output to determine verdict, summary, and details.

    ``is_final`` gates final-only verdicts: ``FINAL_BLOCK`` and
    ``PASS_WITH_BACKLOG`` are only valid on a final review. On a non-final
    review they deterministically map to substantive ``BLOCK`` so a repair
    cycle proceeds and backlog collection is deferred to the final review.

    Fail-closed protocol (mirrors the structured review machinery in
    :mod:`saberops.review_policy`, whose disposition is computed, never
    trusted from prose): only a single unambiguous explicit ``VERDICT:``
    line can establish ``PASS``.  Bare prose approvals (``LGTM`` /
    ``APPROVED``) without that line, conflicting explicit verdict lines,
    and unknown or ambiguous verdict strings all map to ``BLOCK``.
    """
    text = output_text.strip()
    if not text:
        return ReviewVerdict.BLOCK, "Empty review output", ""

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    verdict = ReviewVerdict.BLOCK
    summary = "Review completed"

    # Scan line-by-line for explicit verdict lines.
    # Anchored as their own line with case-insensitivity and surrounding whitespace allowed.
    explicit_verdicts: list[tuple[int, ReviewVerdict]] = []
    for idx, raw_line in enumerate(text.splitlines()):
        stripped = raw_line.strip()
        m = re.match(
            r"^VERDICT:\s*(PASS_WITH_BACKLOG|FINAL_BLOCK|PASS|BLOCK)$",
            stripped,
            re.IGNORECASE,
        )
        if m:
            token = m.group(1).upper()
            if token == "PASS":
                v = ReviewVerdict.PASS
            elif token == "PASS_WITH_BACKLOG":
                v = ReviewVerdict.PASS_WITH_BACKLOG
            elif token == "FINAL_BLOCK":
                v = ReviewVerdict.FINAL_BLOCK
            else:
                v = ReviewVerdict.BLOCK
            explicit_verdicts.append((idx, v))

    if explicit_verdicts:
        # Gate final-only verdicts behind is_final: on non-final reviews they
        # map deterministically to BLOCK (repair proceeds).
        gated: list[tuple[int, ReviewVerdict]] = []
        for idx, raw_verdict in explicit_verdicts:
            if not is_final and raw_verdict in (
                ReviewVerdict.PASS_WITH_BACKLOG,
                ReviewVerdict.FINAL_BLOCK,
            ):
                raw_verdict = ReviewVerdict.BLOCK
            gated.append((idx, raw_verdict))
        if len({verdict for _, verdict in gated}) > 1:
            # Conflicting explicit verdict lines are malformed reviewer
            # output: fail closed as BLOCK, never approve on contradiction.
            return (
                ReviewVerdict.BLOCK,
                "Conflicting explicit verdict lines without a single "
                "disposition (blocked)",
                text,
            )
        last_idx, last_verdict = gated[-1]
        verdict = last_verdict
        if verdict in (ReviewVerdict.PASS, ReviewVerdict.PASS_WITH_BACKLOG):
            if verdict == ReviewVerdict.PASS_WITH_BACKLOG:
                # Include backlog details if present as summary tail
                following_lines = [
                    line.strip()
                    for line in text.splitlines()[last_idx + 1 :]
                    if line.strip() and not line.strip().upper().startswith("VERDICT:")
                ]
                if following_lines:
                    summary = following_lines[0][:300]
                else:
                    summary = "Code changes approved with backlog"
            else:
                summary = "Code changes approved by reviewer"
        else:
            following_lines = [
                line.strip()
                for line in text.splitlines()[last_idx + 1 :]
                if line.strip() and not line.strip().upper().startswith("VERDICT:")
            ]
            if following_lines:
                summary = following_lines[0][:300]
            else:
                blocker_lines = [line for line in lines if not line.upper().startswith("VERDICT:")]
                summary = blocker_lines[0][:300] if blocker_lines else "Reviewer blocked changes"
        return verdict, summary, text

    # Fall back to existing keyword heuristics when no explicit verdict line exists.
    upper_text = text.upper()
    if "VERDICT:" in upper_text:
        return (
            ReviewVerdict.BLOCK,
            "Ambiguous or echoed verdict markers without explicit verdict line",
            text,
        )

    # Only texts containing no explicit verdict line reach here.  A bare
    # prose approval (``LGTM`` / ``APPROVED``) without the required
    # explicit ``VERDICT:`` line is NOT an authoritative PASS: the
    # fail-closed review protocol only honors the explicit verdict line,
    # so unstructured approval fails closed as BLOCK with a truthful
    # summary.  The verdict vocabulary itself is unchanged (no new
    # protocol); only the approval condition is tightened.
    if "LGTM" in upper_text or "APPROVED" in upper_text:
        return (
            ReviewVerdict.BLOCK,
            "Unstructured approval without explicit VERDICT line "
            f"(blocked): {lines[0][:200]}",
            text,
        )
    return ReviewVerdict.BLOCK, lines[0][:300], text


class ReviewEngine:
    """Performs read-only independent review of completed candidate runs."""

    def __init__(
        self,
        db: Database | None = None,
        registry: AdapterRegistry | None = None,
        readiness_service: _ReadinessProvider | None = None,
    ) -> None:
        self.db = db or Database()
        self.registry = registry or AdapterRegistry.default()
        # ``None`` is an explicit test/compatibility-only
        # disable of readiness admission.  Production construction never
        # passes ``None``: the ``OrchestratorService`` composition seam
        # always injects a provider (owner-state service or the
        # fail-closed unavailable fallback, whose UNKNOWN makes
        # installed reviewers skip).  A missing/broken authority must
        # never resolve to this disabled state.
        self.readiness_service = readiness_service

    def review_run(
        self,
        run_id: str,
        reviewer_override: WorkerCandidate | None = None,
        timeout: float = 300.0,
        review_limit: int | None = None,
        is_final: bool = False,
        final_attempt: int | None = None,
        final_limit: int | None = None,
        extra_evidence: str | None = None,
    ) -> ReviewResult:
        """Review a completed run using a diverse reviewer model.

        ``review_limit`` is the bounded-mode budget: the maximum number of
        reviewer model calls actually launched. When omitted it is resolved from
        the run's persisted config, falling back to the canonical default.

        ``is_final`` marks the bounded final-convergence attempt. When true the
        FINAL CONVERGENCE notice is injected and a ``final_review_started``
        event is recorded.

        ``extra_evidence`` carries the repair worker's bounded report for this
        exact review round (a claim, never proof).  Engine-verified evidence is
        built separately from the candidate tree and embedded as trusted data.
        """
        if is_final:
            payload: dict[str, object] = {}
            if final_attempt is not None:
                payload["attempt"] = final_attempt
            if final_limit is not None:
                payload["limit"] = final_limit
            # Always record, even if values missing
            if not payload:
                payload = {"attempt": 0, "limit": 0}
            self.db.record_event(
                run_id,
                "final_review_started",
                payload=payload,
            )
        self.db.record_event(
            run_id,
            "review_started",
            payload={"run_id": run_id},
        )
        with measure_phase(
            self.db,
            run_id=run_id,
            phase=PhaseKind.REVIEW,
            source_kind="review.ReviewEngine.review_run",
            boundary_kind="review_execution",
            notes="full review cycle wall-clock for this run "
            "(covers every reviewer candidate actually launched until "
            "a verdict is recorded).",
        ):
            try:
                return self._review_run_inner(
                    run_id=run_id,
                    reviewer_override=reviewer_override,
                    timeout=timeout,
                    review_limit=review_limit,
                    is_final=is_final,
                    extra_evidence=extra_evidence,
                )
            except Exception as exc:
                self.db.record_event(
                    run_id,
                    "review_execution_failed",
                    payload={"error": str(exc)},
                )
                self.db.record_event(
                    run_id,
                    "review_failed",
                    payload={"error": str(exc)},
                )
                raise

    def _review_run_inner(
        self,
        run_id: str,
        reviewer_override: WorkerCandidate | None = None,
        timeout: float = 300.0,
        review_limit: int | None = None,
        is_final: bool = False,
        extra_evidence: str | None = None,
    ) -> ReviewResult:
        run = self.db.get_run(run_id)
        if not run:
            raise ValueError(f"Run '{run_id}' not found")
        # A reviewable candidate is the latest SUCCESSFUL attempt's worktree,
        # which exists while the run is still RUNNING (candidate-ready is
        # only persisted after required review passes).  PENDING / FAILED /
        # ORPHANED runs have no reviewable candidate and fail closed here.
        if run.status not in (RunStatus.COMPLETED, RunStatus.RUNNING):
            raise ValueError(
                f"Cannot review run '{run_id}': status is {run.status.value}, "
                "expected COMPLETED or RUNNING"
            )

        # Reviewing an existing run must act on the repository that run was
        # created for, regardless of which project the UI currently shows.
        try:
            assert_run_repository(run)
        except ProvenanceError as exc:
            raise ValueError(f"Cannot review run '{run_id}': {exc}") from exc

        attempts = self.db.get_attempts_for_run(run_id)
        successful_attempts = [a for a in attempts if a.status == AttemptStatus.SUCCESS]
        if not successful_attempts:
            raise ValueError(f"Run '{run_id}' has no successful attempts to review")

        final_attempt = successful_attempts[-1]
        wt_path = Path(final_attempt.worktree_path)
        if not wt_path.exists():
            raise FileNotFoundError(f"Worktree path does not exist: {wt_path}")

        review_tier_decision = _review_tier_decision(run)
        review_tier = review_tier_decision.effective_tier
        self.db.record_event(
            run_id,
            "tier_decision",
            payload=review_tier_decision.as_payload(),
        )

        # Choose reviewer candidate ladder. Unfiltered ordering is used so that
        # training-policy, availability, quota, and transport exclusions are
        # surfaced as recorded skip events instead of being silently dropped.
        try:
            role_owner = load_owner_bindings()
        except BindingStoreError:
            role_owner = None
        configured_chain = (
            role_owner is not None and role_owner.reviewer_binding_ids is not None
            and (reviewer_override is None
                 or reviewer_override.binding_id in role_owner.reviewer_binding_ids)
        )
        if role_owner is not None and role_owner.reviewer_binding_ids == ():
            raise ValueError("No reviewer models selected")
        if configured_chain and role_owner is not None:
            ladder = []
            for binding_id in role_owner.role_binding_ids("reviewer"):
                binding = role_owner.registry.try_get(binding_id)
                if (binding is None or _normalized_model(binding.model)
                        == _normalized_model(final_attempt.model)):
                    self.db.record_event(run_id, "review_candidate_skipped", payload={
                        "binding_id": binding_id, "reason": "missing binding or self-review"})
                    continue
                ladder.append(WorkerCandidate(provider=binding.provider, model=binding.model,
                                              binding_id=binding_id))
        elif reviewer_override is not None:
            # An explicitly selected reviewer keeps the ladder's
            # anti-self-review invariant (the legacy ladder excludes the
            # implementer by normalized model).  A configured reviewer
            # that IS the final implementer fails closed here -- it is
            # never silently replaced by another reviewer.
            # The override's exact ``binding_id`` (when present)
            # is re-resolved at the launch boundary below through the
            # canonical reviewer resolver; provider/model text alone
            # never authorizes the dispatch.
            if _normalized_model(reviewer_override.model) == _normalized_model(
                final_attempt.model
            ):
                raise ValueError(
                    "Configured reviewer "
                    f"{reviewer_override.provider}/{reviewer_override.model} "
                    "is the same model as the final implementer; refusing "
                    "self-review rather than substituting another reviewer"
                )
            ladder = [reviewer_override]
        else:
            ladder = select_reviewer_ladder_unfiltered(
                candidate_provider=final_attempt.provider,
                candidate_model=final_attempt.model,
                tier=review_tier,
            )

        # Gather evidence.  The candidate is already committed at
        # ``final_attempt.commit_sha`` and the reviewer runs in a read-only
        # snapshot of exactly that commit; a failed diff read is unavailable
        # evidence and blocks the review instead of reviewing nothing.
        base_for_diff = run.base_commit
        candidate_sha = final_attempt.commit_sha or "HEAD"
        # Diff the exact candidate commit, not the live working tree: the
        # reviewer's snapshot is that commit and the manifest must describe it.
        diff_res = run_process(
            ["git", "diff", base_for_diff, candidate_sha], cwd=wt_path
        )
        if not diff_res.passed:
            raise ValueError(
                "review evidence unavailable: git diff "
                f"{base_for_diff[:8]} failed: {diff_res.stderr.strip()[:500]}"
            )
        diff_text, omitted_diff_paths = _bounded_review_diff(diff_res.stdout)
        name_res = run_process(
            ["git", "diff", "--name-only", base_for_diff, candidate_sha], cwd=wt_path
        )
        if not name_res.passed:
            raise ValueError(
                "review evidence unavailable: git diff --name-only "
                f"{candidate_sha[:8]} failed: {name_res.stderr.strip()[:500]}"
            )
        changed_paths = tuple(
            line.strip() for line in name_res.stdout.splitlines() if line.strip()
        )
        if omitted_diff_paths:
            self.db.record_event(
                run_id,
                "review_diff_truncated",
                payload={
                    "candidate_sha": candidate_sha,
                    "budget_bytes": REVIEW_DIFF_BUDGET_BYTES,
                    "omitted_count": len(omitted_diff_paths),
                    "changed_count": len(changed_paths),
                    "omitted_paths": list(omitted_diff_paths),
                },
            )
        checks = self.db.get_checks_for_attempt(final_attempt.id)
        gate_info = (
            f"Gate command: '{checks[-1].gate_command}' (exit code: {checks[-1].exit_code})"
            if checks
            else "No gate check recorded"
        )

        prior_reviews = self.db.get_reviews_for_run(run_id)
        prior_review_context = ""
        if prior_reviews:
            prior_blocks = [r for r in prior_reviews if r.verdict == ReviewVerdict.BLOCK]
            if prior_blocks:
                # Only the MOST RECENT block is embedded: the candidate was
                # repaired specifically to address it, so it is the exact
                # blocking evidence this review must verify. Earlier rounds'
                # findings would otherwise be re-embedded, verbatim, into
                # every subsequent review prompt for the rest of the run --
                # duplicate reviewer prose that inflates the call without
                # adding information the repair loop has not already acted
                # on. Bounded deterministically (no model call) against a
                # single reviewer writing an unusually long finding.
                latest_block = prior_blocks[-1]
                raw_detail = (
                    latest_block.details.strip() if latest_block.details else latest_block.summary
                )
                detail = _bounded_tail(raw_detail)
                prior_review_context = (
                    "\n\nPrior Review Feedback (most recent blocking finding):\n"
                    f"--- {latest_block.provider}/{latest_block.model} ---\n"
                    f"Summary: {latest_block.summary}\n"
                    f"Feedback:\n{detail}"
                    + (
                        "\n\nNote: The candidate has been repaired to address prior feedback. "
                        "Verify that prior issues are resolved and no regressions were introduced."
                    )
                )

        acceptance_clauses = extract_acceptance_clauses(run.task)
        acceptance_block = ""
        if acceptance_clauses:
            acceptance_block = "\n\n" + render_acceptance_protocol(acceptance_clauses)

        engine_evidence_context = ""
        last_check = checks[-1] if checks else None
        try:
            from saberops.plan_runner import lane_touches_for_run

            lane_touches = lane_touches_for_run(self.db, run_id)
        except Exception:  # noqa: BLE001 - scope is evidence, never a block
            lane_touches = ()
        try:
            engine_evidence = build_review_evidence(
                worktree=wt_path,
                base_commit=run.base_commit,
                task=run.task,
                clauses=acceptance_clauses,
                gate_command=last_check.gate_command if last_check else None,
                gate_exit_code=last_check.exit_code if last_check else None,
                gate_stdout=last_check.stdout if last_check else "",
                gate_stderr=last_check.stderr if last_check else "",
                touches=lane_touches,
            )
        except Exception as exc:
            self.db.record_event(
                run_id,
                "review_engine_evidence_failed",
                payload={
                    "error": str(exc)[:500],
                    "candidate_sha": final_attempt.commit_sha,
                },
            )
            if acceptance_clauses:
                # A clause review requires engine-verified evidence
                # (ADR-0055); without it the review must block, never pass
                # or silently skip the evidence.
                raise ValueError(
                    "review evidence unavailable: engine-verified evidence "
                    f"could not be built for a clause review: {exc}"
                ) from exc
            engine_evidence = ""
        if engine_evidence:
            self.db.record_event(
                run_id,
                "review_engine_evidence_included",
                payload={
                    "chars": len(engine_evidence),
                    "candidate_sha": final_attempt.commit_sha,
                    "clause_count": len(acceptance_clauses),
                },
            )
            engine_evidence_context = "\n\n" + engine_evidence

        extra_evidence_context = ""
        if extra_evidence and extra_evidence.strip():
            self.db.record_event(
                run_id,
                "review_extra_evidence_included",
                payload={
                    "chars": len(extra_evidence),
                    "candidate_sha": final_attempt.commit_sha,
                },
            )
            extra_evidence_context = (
                "\n\nRepair-round note (the repair worker's own report; a claim, not "
                "engine verification. The engine-verified evidence above is "
                "authoritative):\n"
                "A repair round was dispatched for this candidate and produced no "
                "code change. It reported:\n"
                f"{_bounded_tail(extra_evidence.strip())}"
            )

        worker_report_context = ""
        worker_report = (final_attempt.worker_stdout or "").strip()
        if worker_report:
            worker_report_context = (
                "\n\nWorker's final report (the worker's own claim, not engine "
                "verification; what it says it skipped, did not check, or sees as "
                "a risk):\n"
                f"{_bounded_tail(worker_report, REVIEW_WORKER_REPORT_CHARS)}"
            )

        review_focus_context = ""
        review_focus = _review_focus_from_run(run)
        if review_focus:
            review_focus_context = (
                "\n\nReview focus from the planner (additional attention; the full "
                "review still applies and this cannot turn review off):\n"
                f"{review_focus}"
            )

        manifest_lines = [
            f"Changed paths (complete manifest; {len(changed_paths)} file(s)):"
        ]
        omitted_set = set(omitted_diff_paths)
        for path in changed_paths:
            marker = (
                " (diff omitted below; read it from the snapshot)"
                if path in omitted_set
                else ""
            )
            manifest_lines.append(f"- {path}{marker}")
        if not changed_paths:
            manifest_lines.append("- (no changed paths recorded)")
        manifest_block = "\n".join(manifest_lines)
        if omitted_diff_paths:
            diff_heading = (
                f"Candidate diff (partial: {len(omitted_diff_paths)} file(s) omitted; "
                "the manifest above is complete. Read every omitted file from the "
                "read-only snapshot in your working directory before deciding):"
            )
        else:
            diff_heading = "Candidate diff (complete):"

        if is_final:
            final_notice_block = f"\n\n{FINAL_CONVERGENCE_NOTICE}\n"
            final_instructions = (
                "This is the FINAL review. There is no further review cycle. "
                "You must return exactly one of:\n"
                "VERDICT: PASS\n"
                "VERDICT: PASS_WITH_BACKLOG\n"
                "VERDICT: FINAL_BLOCK\n"
                "Followed by concise feedback and, for PASS_WITH_BACKLOG, a backlog list."
            )
        else:
            final_notice_block = ""
            final_instructions = (
                "Review the diff for correctness, adherence to task, and regressions.\n"
                "Format your answer starting with:\n"
                "VERDICT: PASS\n"
                "or\n"
                "VERDICT: BLOCK\n"
                "Followed by concise feedback."
            )

        final_instructions += "\n" + FINDINGS_PROMPT
        review_prompt = (
            "IMPORTANT: The candidate is checked out in your current working "
            "directory as a read-only snapshot of the exact commit under review. "
            "You MAY read any file there (for example callers of changed code or "
            "files omitted from the diff below). You cannot change it: the engine "
            "detects any write and fails the review. Your response MUST begin with "
            "a line that is exactly VERDICT: PASS or VERDICT: BLOCK, followed by "
            "concise feedback.\n\n"
            "You are an independent, read-only code reviewer.\n"
            f"Task:\n{run.task}"
            f"{acceptance_block}\n\n"
            f"Base commit: {run.base_commit}\n"
            f"Candidate commit: {candidate_sha}\n"
            f"Gate verification: {gate_info}"
            f"{engine_evidence_context}"
            f"{prior_review_context}"
            f"{extra_evidence_context}"
            f"{worker_report_context}"
            f"{review_focus_context}"
            f"{final_notice_block}\n\n"
            f"{manifest_block}\n\n"
            f"{diff_heading}\n```diff\n{diff_text}\n```\n\n"
            "Instructions:\n"
            f"{final_instructions}"
        )

        import tempfile

        if review_limit is not None:
            limit = review_limit
        else:
            total_limit = _review_limit_from_run(run)
            launched_so_far = self.db.count_launched_reviews(run_id)
            limit = max(0, total_limit - launched_so_far)
        prompt_bytes = len(review_prompt.encode("utf-8"))
        try:
            from saberops.capacity.snapshot import effective_quota_states

            quota_states = effective_quota_states(self.db)
        except Exception:
            quota_states = self.db.list_quota()
        review_config = None
        if run.config_json:
            raw_config: object = None
            try:
                raw_config = json.loads(run.config_json)
                if isinstance(raw_config, dict):
                    review_config = reconstruct_run_config(raw_config)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                if isinstance(raw_config, dict) and "required_capabilities" in raw_config:
                    raise ValueError("run config contains invalid required_capabilities") from exc
                review_config = None
        if run.control_plane_snapshot_json is not None:
            frozen_control_plane = reconstruct_frozen_control_plane(
                run.control_plane_snapshot_json,
                run.control_plane_snapshot_digest,
            )
        elif run.control_plane_snapshot_digest is not None:
            raise ValueError("run has a control-plane digest without its snapshot")
        else:
            frozen_control_plane = legacy_frozen_control_plane(
                required_capabilities=(
                    review_config.required_capabilities if review_config is not None else ()
                ),
                reserve_override=(
                    review_config.reserve_override if review_config is not None else False
                ),
            )
        control_plane_policy = frozen_control_plane.policy

        # Reviewer dispatch governs data policy from the Run's frozen
        # routing snapshot (reconstructed from the persisted payload, never
        # mutable live state) so it reaches the same decision/reason as
        # worker dispatch and quota preflight.  A missing/unreadable snapshot
        # (legacy runs) falls back to the candidate's frozen classification
        # plus the static v1 knowledge -- the historical behavior.
        routing_snapshot = None
        if run.routing_snapshot_json:
            try:
                snapshot_payload = json.loads(run.routing_snapshot_json)
            except json.JSONDecodeError:
                snapshot_payload = None
            if isinstance(snapshot_payload, dict):
                try:
                    routing_snapshot = payload_to_snapshot(
                        snapshot_payload, run_id=run_id
                    )
                except RoutingConfigError:
                    routing_snapshot = None

        # Bounded budget accounting: only ACTUALLY LAUNCHED reviewer model calls
        # consume a slot. Deterministic pre-dispatch skips do not.
        skipped_count = 0
        tried_count = 0
        unusable_count = 0
        unusable_notes: list[dict[str, str | None]] = []
        review_dispatches: list[DispatchEvidence] = []
        skipped_candidate_details: list[dict[str, object]] = []
        # A stale-evidence refusal is refreshed at most once per reviewer
        # provider in this review cycle (the bounded admission rule), so a
        # probe that cannot produce fresh evidence never loops.
        probed_providers: set[str] = set()
        # The authoritative owner binding registry the launch
        # boundary re-resolves exact reviewer bindings against.  A
        # corrupt/unreadable store refuses bound candidates (fail closed)
        # while leaving the legacy ladder's provider/model path untouched.
        _owner_binding_registry = role_owner.registry if role_owner is not None else None
        for candidate in ladder:
            if tried_count >= limit:
                break
            cand_adapter = self.registry.get(candidate.provider)
            # Exact REVIEWER binding authority at the launch
            # boundary.  A candidate carrying a non-empty ``binding_id``
            # must re-resolve to exactly that REVIEWER-role binding with
            # matching provider/model through the canonical binding seam
            # with the real adapter.  Any failure refuses with zero
            # model launch and never substitutes a provider/model
            # sibling: no fallback, no budget consumed.
            reviewer_resolved: ResolvedExecutionBinding | None = None
            candidate_binding_id = getattr(candidate, "binding_id", None)
            if candidate_binding_id is not None and str(candidate_binding_id).strip():
                from saberops.dispatch import (
                    build_candidate_skip as _build_binding_refusal_detail,
                )

                try:
                    reviewer_resolved = resolve_reviewer_candidate_binding(
                        registry=_owner_binding_registry,
                        candidate_binding_id=candidate_binding_id,
                        provider=candidate.provider,
                        model=candidate.model,
                        adapter=cand_adapter,
                    )
                except BindingResolutionError as exc:
                    self.db.record_event(
                        run_id,
                        "reviewer_binding_unresolvable",
                        payload={
                            "provider": candidate.provider,
                            "model": candidate.model,
                            "binding_id": str(candidate_binding_id).strip(),
                            "reason": exc.reason,
                        },
                    )
                    skipped_candidate_details.append(
                        dict(
                            _build_binding_refusal_detail(
                                provider=candidate.provider,
                                model=candidate.model,
                                reason=exc.reason,
                                binding_id=str(candidate_binding_id).strip(),
                            )
                        )
                    )
                    skipped_count += 1
                    continue
            if reviewer_resolved is not None:
                cand_adapter = reviewer_resolved.adapter
            if self.readiness_service is not None:
                if reviewer_resolved is not None:
                    # A bound reviewer admits through its exact
                    # resolved profile, never provider-wide.  The
                    # canonical readiness contract resolves
                    # ``discovered-profile:<connection>`` to that exact
                    # connection; ``backend_ref`` stays default because
                    # the contract does not require it and discovered
                    # profiles carry none.  Unbound ladder candidates
                    # keep the historical provider-level call below.
                    readiness = self.readiness_service.admission_for(
                        provider=candidate.provider,
                        profile_id=reviewer_resolved.profile_id,
                    )
                else:
                    readiness = self.readiness_service.admission_for(
                        provider=candidate.provider
                    )
            else:
                readiness = None
            # The selected exact binding's quota pool is the
            # Quota authority; unbound ladder candidates keep the
            # legacy provider-wide (``None``) scope.  No new quota
            # semantics: the existing ``binding_pool_id`` seam filters
            # to observations for this pool only.
            reviewer_pool_id = (
                reviewer_resolved.quota_pool_id
                if reviewer_resolved is not None
                else None
            )
            def _evaluate_reviewer_candidate(
                states: list[QuotaState],
                _candidate: WorkerCandidate = candidate,
                _adapter: WorkerAdapter | None = cand_adapter,
                _pool_id: str | None = reviewer_pool_id,
                _readiness: Any = readiness,
            ) -> tuple[str | None, Any]:
                reason = _pre_dispatch_skip_reason(
                    candidate=_candidate,
                    adapter=_adapter,
                    training_allowed=run.training_allowed,
                    routing_snapshot=routing_snapshot,
                    quota_states=states,
                    prompt_bytes=prompt_bytes,
                    policy=control_plane_policy,
                    required_capabilities=frozen_control_plane.required_capabilities,
                    control_plane_digest=frozen_control_plane.digest,
                    binding_pool_id=_pool_id,
                    readiness_state=(
                        _readiness.state if _readiness is not None else None
                    ),
                    readiness_reason=(
                        _readiness.reason if _readiness is not None else None
                    ),
                    readiness_executable_available=(
                        _readiness.executable_available
                        if _readiness is not None
                        else True
                    ),
                    worker_candidate=final_attempt,
                    db=self.db,
                )
                return reason, control_plane_decision(
                    candidate=_candidate,
                    adapter=_adapter,
                    training_allowed=run.training_allowed,
                    routing_snapshot=routing_snapshot,
                    quota_states=states,
                    prompt_bytes=prompt_bytes,
                    policy=control_plane_policy,
                    required_capabilities=frozen_control_plane.required_capabilities,
                    control_plane_digest=frozen_control_plane.digest,
                    binding_pool_id=_pool_id,
                    readiness_state=(
                        _readiness.state if _readiness is not None else None
                    ),
                    readiness_reason=(
                        _readiness.reason if _readiness is not None else None
                    ),
                    readiness_executable_available=(
                        _readiness.executable_available
                        if _readiness is not None
                        else True
                    ),
                    db=self.db,
                )

            skip_reason, decision = _evaluate_reviewer_candidate(quota_states)
            if (
                decision.reason == "QUOTA_EVIDENCE_REQUIRED"
                or (
                    is_red_line_reason(decision.reason)
                    and bool((decision.capacity or {}).get("needs_probe"))
                )
            ) and candidate.provider not in probed_providers:
                # Refresh the reviewer's own reading when the only blocker is
                # stale evidence or synthetic charges that crossed a red line,
                # exactly as the worker preflight does.  A probe that cannot run
                # (e.g. an interactive-only harness) or fails leaves the
                # refusal intact.
                probed_providers.add(candidate.provider)
                from saberops.capacity.probes import try_safe_quota_probe
                from saberops.control_plane.plans import effective_quota_pools

                probe_outcome = try_safe_quota_probe(
                    self.db,
                    provider=candidate.provider,
                    probes=getattr(self, "quota_probes", None),
                    pool_policies=effective_quota_pools(control_plane_policy),
                )
                self.db.record_event(
                    run_id,
                    "capacity_red_line_probe",
                    payload=capacity_probe_event_payload(decision, probe_outcome),
                )
                if probe_outcome == "ran":
                    try:
                        from saberops.capacity.snapshot import (
                            effective_quota_states as _effective_quota_states,
                        )

                        quota_states = _effective_quota_states(self.db)
                    except Exception:
                        quota_states = self.db.list_quota()
                    self.db.record_event(
                        run_id,
                        "review_quota_evidence_refreshed",
                        payload={
                            "provider": candidate.provider,
                            "model": candidate.model,
                            "probe_outcome": probe_outcome,
                        },
                    )
                    skip_reason, decision = _evaluate_reviewer_candidate(
                        quota_states
                    )
            self.db.record_event(
                run_id,
                "control_plane_decision",
                payload=decision.as_payload(),
            )
            if skip_reason is not None:
                # Build shared payload and merge for backward compatibility
                from saberops.dispatch import (
                    build_candidate_skip as _build_review_skip_detail,
                )
                from saberops.dispatch import build_skip_payload as _build_review_skip

                try:
                    max_b = cand_adapter.max_prompt_bytes() if cand_adapter else None
                except Exception:
                    max_b = None
                transport_v = (
                    cand_adapter.prompt_transport_for(prompt_bytes) if cand_adapter else "unknown"
                )
                shared = _build_review_skip(
                    role=DispatchRole.CHECK,
                    candidate=candidate,
                    reason=skip_reason,
                    prompt_bytes=prompt_bytes,
                    max_prompt_bytes=max_b,
                    transport=transport_v,
                    explicit_override=False,
                )
                # Structured skip record: sanitized typed reason plus
                # readiness state/reason/connection/observed_at when
                # readiness participated and the exact binding id when
                # the candidate carries one.
                skip_detail = _build_review_skip_detail(
                    provider=candidate.provider,
                    model=candidate.model,
                    reason=skip_reason,
                    binding_id=getattr(candidate, "binding_id", None),
                    readiness_state=(
                        readiness.state.value if readiness is not None else None
                    ),
                    readiness_reason=(
                        readiness.reason if readiness is not None else None
                    ),
                    connection_id=(
                        readiness.connection_id if readiness is not None else None
                    ),
                    observed_at=(
                        getattr(readiness, "observed_at", None)
                        if readiness is not None
                        else None
                    ),
                )
                # Preserve legacy keys at top level for compatibility
                payload_merged = {
                    "provider": candidate.provider,
                    "model": candidate.model,
                    "reason": skip_reason,
                    **shared,
                    **{
                        key: skip_detail[key]
                        for key in (
                            "readiness_state",
                            "readiness_reason",
                            "connection_id",
                            "observed_at",
                            "binding_id",
                        )
                        if skip_detail.get(key) is not None
                    },
                }
                if decision.reason == "QUOTA_EVIDENCE_REQUIRED":
                    # The refusal is about expired evidence, not a worker or
                    # reviewer failure.  Name it so the owner can refresh or
                    # reset quota instead of re-running the review blindly.
                    payload_merged["evidence_state"] = "stale"
                    skip_detail["evidence_state"] = "stale"
                self.db.record_event(
                    run_id,
                    "review_candidate_skipped",
                    payload=payload_merged,
                )
                skipped_candidate_details.append(dict(skip_detail))
                skipped_count += 1
                continue

            assert cand_adapter is not None
            tried_count += 1
            reviewer = candidate
            adapter = cand_adapter
            # The resolved exact resource identity authorizing
            # this dispatch.  ``None`` for legacy ladder candidates
            # (historical provider/model behavior, unchanged).
            review_binding_id = (
                reviewer_resolved.binding_id if reviewer_resolved is not None else None
            )
            review_profile_id = (
                reviewer_resolved.profile_id if reviewer_resolved is not None else None
            )
            review_pool_id = (
                reviewer_resolved.quota_pool_id if reviewer_resolved is not None else None
            )
            review_association_id = f"rev_{uuid.uuid4().hex[:10]}"
            review_dispatch_started_payload: dict[str, object] = {
                "review_id": review_association_id,
                "provider": reviewer.provider,
                "model": reviewer.model,
                "stage": DispatchStage.REVIEW.value,
                "tier": review_tier.value,
                "tier_reason": review_tier_decision.source,
                "prompt_bytes": prompt_bytes,
                "transport": adapter.prompt_transport_for(prompt_bytes),
            }
            if review_binding_id is not None:
                review_dispatch_started_payload["binding_id"] = review_binding_id
            self.db.record_event(
                run_id,
                "review_dispatch_started",
                payload=review_dispatch_started_payload,
            )

            # Snapshot before review to ensure read-only invariant
            sha_before = GitManager.get_head_commit(wt_path)
            status_before = run_process(["git", "status", "--porcelain=v1"], cwd=wt_path).stdout
            diff_before = run_process(["git", "diff", "HEAD"], cwd=wt_path).stdout

            review_dispatch_evidence: DispatchEvidence | None = None
            try:
                with tempfile.TemporaryDirectory(prefix=f"orch_rev_{run_id}_") as rev_dir_str:
                    rev_dir = Path(rev_dir_str)
                    req = WorkerRequest(
                        task=review_prompt,
                        worktree_path=rev_dir,
                        model=reviewer.model,
                        timeout_seconds=timeout,
                        read_only=True,
                        # The exactly resolved execution overlay
                        # (binding / profile / pool / backend identity)
                        # rides the actual adapter invocation so the
                        # invocation observes what the evidence records.
                        env=(
                            dict(reviewer_resolved.overlay)
                            if reviewer_resolved is not None
                            else None
                        ),
                    )
                    routing_digest = None
                    if run.routing_snapshot_json:
                        try:
                            snapshot_payload = json.loads(run.routing_snapshot_json)
                            if isinstance(snapshot_payload, dict):
                                raw_digest = snapshot_payload.get("content_hash")
                                routing_digest = str(raw_digest) if raw_digest else None
                        except json.JSONDecodeError:
                            routing_digest = None
                    review_dispatch_evidence = new_dispatch_evidence(
                        run_id=run_id,
                        association_id=review_association_id,
                        review_id=None,
                        stage=DispatchStage.REVIEW,
                        role=DispatchRole.CHECK,
                        tier=review_tier,
                        dispatch_reason=DispatchReason.INDEPENDENT_REVIEW,
                        requested_provider=reviewer.provider,
                        requested_model=reviewer.model,
                        task=req.task,
                        context_mode="REVIEW",
                        raw_parent_included=True,
                        prompt_transport=adapter.prompt_transport_for(prompt_bytes),
                        authority_mode=load_owner_mode_settings().mode.value,
                        routing_snapshot_digest=routing_digest,
                        control_plane_digest=frozen_control_plane.digest,
                        # The exact reviewer binding identity
                        # authorizing this dispatch (binding / profile /
                        # quota-pool), sourced from the resolved value the
                        # runtime is about to invoke.  Legacy ladder
                        # dispatches record no binding (unchanged).
                        binding_id=review_binding_id,
                        profile_id=review_profile_id,
                        quota_pool_id=review_pool_id,
                    )
                    self.db.create_dispatch_evidence(review_dispatch_evidence)
                    review_dispatches.append(review_dispatch_evidence)
                    from saberops.agent_sessions import observe_invocation

                    snapshot_mutated = False
                    with fixed_snapshot(wt_path) as snapshot:
                        if snapshot.commit != final_attempt.commit_sha:
                            raise ValueError("Review candidate revision changed before dispatch")
                        worker_res = observe_invocation(
                            adapter.run, replace(req, worktree_path=snapshot.path),
                            root=Path(self.db.db_path).resolve().parent / "agent-sessions",
                            owner=run_id, role="reviewer", provider=reviewer.provider,
                            association=review_association_id,
                        )
                        if source_tree(snapshot.path) != snapshot.tree:
                            snapshot_mutated = True
                            self.db.record_event(run_id, "review_snapshot_mutated", payload={
                                "review_id": review_association_id,
                                "candidate_sha": snapshot.commit,
                                "diff": run_process(["git", "diff", "HEAD"],
                                                    cwd=snapshot.path).stdout,
                            })
                            worker_res.status = AttemptStatus.FAILED
                            worker_res.error = "Reviewer mutated the verification snapshot"
                            worker_res.stdout = ""
                        self.db.record_event(run_id, "review_snapshot_verified", payload={
                            "review_id": review_association_id,
                            "candidate_sha": snapshot.commit, "source_tree_hash": snapshot.tree,
                            "valid": worker_res.status == AttemptStatus.SUCCESS,
                        })
            except Exception as exc:
                snapshot_mutated = False
                worker_res = WorkerResult(
                    provider=reviewer.provider,
                    model=reviewer.model,
                    status=AttemptStatus.FAILED,
                    summary="Reviewer adapter raised during dispatch",
                    stdout="",
                    stderr=str(exc),
                    error=str(exc),
                    outcome=DispatchOutcome.PROVIDER_OR_RUNTIME_FAILURE,
                )
                if review_dispatch_evidence is not None:
                    update_dispatch_from_result(review_dispatch_evidence, worker_res)
                    self.db.update_dispatch_evidence(review_dispatch_evidence)
            else:
                assert review_dispatch_evidence is not None
                update_dispatch_from_result(review_dispatch_evidence, worker_res)
                review_dispatch_evidence.candidate_sha = final_attempt.commit_sha
                self.db.update_dispatch_evidence(review_dispatch_evidence)

            if worker_res.manual_control_stopped:
                from saberops.session_control import ManualControlStopped
                raise ManualControlStopped(worker_res.error or worker_res.summary)

            if (
                worker_res.status is AttemptStatus.SUCCESS
                and self.readiness_service is not None
                and readiness is not None
                and readiness.connection_id is not None
            ):
                # Successful reviewer execution is direct evidence
                # for the exact connection used (bound reviewers
                # admit through their exact profile, so this connection
                # is the resolved reviewer's own); failures record
                # nothing and never fabricate NOT_READY.
                self.readiness_service.record_success(readiness.connection_id)

            review_prompt_bytes = (
                worker_res.prompt_bytes if worker_res.prompt_bytes is not None else prompt_bytes
            )
            review_transport = worker_res.prompt_transport_used or adapter.prompt_transport_for(
                prompt_bytes
            )
            persist_worker_usage(
                self.db,
                run_id=run_id,
                association_id=review_association_id,
                attempt_id=None,
                review_id=None,
                stage=DispatchStage.REVIEW,
                tier=review_tier,
                provider=reviewer.provider,
                model=reviewer.model,
                prompt_bytes=review_prompt_bytes,
                transport=review_transport,
                result=worker_res,
            )

            # Invariant check: candidate worktree must remain unmutated
            sha_after = GitManager.get_head_commit(wt_path)
            status_after = run_process(["git", "status", "--porcelain=v1"], cwd=wt_path).stdout
            diff_after = run_process(["git", "diff", "HEAD"], cwd=wt_path).stdout

            has_mutated = (
                snapshot_mutated
                or                 sha_before != sha_after
                or status_before != status_after
                or diff_before != diff_after
            )

            raw = (worker_res.stdout or "") + "\n" + (worker_res.stderr or "")
            raw_lower = raw.lower()
            is_usable = "verdict:" in raw_lower or "lgtm" in raw_lower or "approved" in raw_lower

            infrastructure_failure = worker_res.status != AttemptStatus.SUCCESS or not is_usable

            if infrastructure_failure and not has_mutated:
                # Provider down, transport error, reviewer process timeout, or
                # empty/unusable output: never a substantive BLOCK.
                unusable_count += 1
                note: dict[str, str | None] = {
                    "provider": reviewer.provider,
                    "model": reviewer.model,
                    "status": worker_res.status.value,
                    "error": worker_res.error,
                    "stdout_tail": _bounded_tail(worker_res.stdout),
                    "stderr_tail": _bounded_tail(worker_res.stderr),
                }
                unusable_notes.append(note)
                self.db.record_event(
                    run_id,
                    "review_candidate_unusable",
                    payload=dict(note),
                )
                self.db.record_event(
                    run_id,
                    "review_execution_failed",
                    payload=dict(note),
                )
                if (reviewer_override is not None and not configured_chain) or tried_count >= limit:
                    break
                else:
                    continue

            # Usable output from a successful reviewer: proceed to mutation
            # detection then parse into a substantive verdict.
            structured_findings: tuple[StructuredFinding, ...] = ()
            if has_mutated:
                # Do NOT destructive-reset or clean. Preserve mutated  # noqa: E501
                # worktree for forensic inspection.  # noqa: E501
                verdict = ReviewVerdict.BLOCK  # noqa: E501
                summary = (  # noqa: E501
                    "Reviewer violated read-only policy by mutating "  # noqa: E501
                    "candidate worktree (blocked)"  # noqa: E501
                )
                evidence_lines: list[str] = [
                    "Reviewer violated read-only policy by mutating candidate worktree (BLOCKED).",
                    f"Worktree path: {wt_path}",
                ]
                if sha_before != sha_after:
                    evidence_lines.append(f"HEAD changed: {sha_before} -> {sha_after}")
                if status_before != status_after:
                    status_b = status_before or "<clean>"
                    status_a = status_after or "<clean>"
                    evidence_lines.append(  # noqa: E501
                        f"Status changed:\nBefore:\n{status_b}\nAfter:\n{status_a}"  # noqa: E501
                    )
                if diff_before != diff_after:
                    diff_b = diff_before or "<empty>"
                    diff_a = diff_after or "<empty>"
                    evidence_lines.append(  # noqa: E501
                        f"Diff changed:\nBefore:\n{diff_b}\nAfter:\n{diff_a}"  # noqa: E501
                    )
                if worker_res.stdout or worker_res.stderr:
                    evidence_lines.append(  # noqa: E501
                        f"Reviewer output:\n{worker_res.stdout or worker_res.stderr}"  # noqa: E501
                    )
                details = "\n\n".join(evidence_lines)
            else:
                verdict, summary, details = parse_review_output(raw, is_final=is_final)
                verdict, structured_findings, findings_note = structured_review_outcome(
                    raw, verdict, is_final=is_final
                )
                details = "\n\n".join(
                    part for part in (details, render_findings(structured_findings), findings_note)
                    if part
                )

            coverage = (
                clause_coverage(raw, acceptance_clauses)
                if acceptance_clauses
                else None
            )
            format_retry_association_id: str | None = None
            if (
                acceptance_clauses
                and coverage is not None
                and coverage.format_retry_eligible
                and verdict in (ReviewVerdict.PASS, ReviewVerdict.PASS_WITH_BACKLOG)
            ):
                # D1: the reviewer said PASS but wrote prose the deterministic
                # gate cannot read (e.g. "CLAUSE 1: The failing test passes.").
                # Ask the same reviewer once for the exact line format.  A FAIL
                # token or a contradiction never reaches this branch, and a
                # second unusable answer still blocks below.
                first_coverage = coverage
                retry_prompt = render_clause_format_reask(
                    acceptance_clauses, raw
                )
                retry_prompt_bytes = len(retry_prompt.encode("utf-8"))
                format_retry_association_id = f"{review_association_id}_fmt"
                retry_res: WorkerResult | None = None
                retry_evidence: DispatchEvidence | None = None
                try:
                    with tempfile.TemporaryDirectory(
                        prefix=f"orch_revfmt_{run_id}_"
                    ) as rev_dir_str:
                        rev_dir = Path(rev_dir_str)
                        retry_req = WorkerRequest(
                            task=retry_prompt,
                            worktree_path=rev_dir,
                            model=reviewer.model,
                            timeout_seconds=timeout,
                            read_only=True,
                            env=(
                                dict(reviewer_resolved.overlay)
                                if reviewer_resolved is not None
                                else None
                            ),
                        )
                        retry_evidence = new_dispatch_evidence(
                            run_id=run_id,
                            association_id=format_retry_association_id,
                            review_id=None,
                            stage=DispatchStage.REVIEW,
                            role=DispatchRole.CHECK,
                            tier=review_tier,
                            dispatch_reason=DispatchReason.INDEPENDENT_REVIEW,
                            requested_provider=reviewer.provider,
                            requested_model=reviewer.model,
                            task=retry_req.task,
                            context_mode="REVIEW",
                            raw_parent_included=True,
                            prompt_transport=adapter.prompt_transport_for(
                                retry_prompt_bytes
                            ),
                            authority_mode=load_owner_mode_settings().mode.value,
                            routing_snapshot_digest=routing_digest,
                            control_plane_digest=frozen_control_plane.digest,
                            binding_id=review_binding_id,
                            profile_id=review_profile_id,
                            quota_pool_id=review_pool_id,
                        )
                        self.db.create_dispatch_evidence(retry_evidence)
                        review_dispatches.append(retry_evidence)
                        from saberops.agent_sessions import observe_invocation

                        with fixed_snapshot(wt_path) as snapshot:
                            if snapshot.commit != final_attempt.commit_sha:
                                raise ValueError(
                                    "Review candidate revision changed before clause "
                                    "format re-ask"
                                )
                            retry_res = observe_invocation(
                                adapter.run,
                                replace(retry_req, worktree_path=snapshot.path),
                                root=Path(self.db.db_path).resolve().parent
                                / "agent-sessions",
                                owner=run_id,
                                role="reviewer",
                                provider=reviewer.provider,
                                association=format_retry_association_id,
                            )
                            if source_tree(snapshot.path) != snapshot.tree:
                                retry_res.status = AttemptStatus.FAILED
                                retry_res.error = (
                                    "Reviewer mutated the verification snapshot"
                                )
                                retry_res.stdout = ""
                except Exception as exc:
                    retry_res = WorkerResult(
                        provider=reviewer.provider,
                        model=reviewer.model,
                        status=AttemptStatus.FAILED,
                        summary="Clause format re-ask failed",
                        stdout="",
                        stderr=str(exc),
                        error=str(exc),
                        outcome=DispatchOutcome.PROVIDER_OR_RUNTIME_FAILURE,
                    )
                    if retry_evidence is not None:
                        update_dispatch_from_result(retry_evidence, retry_res)
                        self.db.update_dispatch_evidence(retry_evidence)
                else:
                    if retry_evidence is not None:
                        update_dispatch_from_result(retry_evidence, retry_res)
                        retry_evidence.candidate_sha = final_attempt.commit_sha
                        self.db.update_dispatch_evidence(retry_evidence)
                retry_raw = ""
                if retry_res is not None:
                    retry_raw = (retry_res.stdout or "") + "\n" + (
                        retry_res.stderr or ""
                    )
                    persist_worker_usage(
                        self.db,
                        run_id=run_id,
                        association_id=format_retry_association_id,
                        attempt_id=None,
                        review_id=None,
                        stage=DispatchStage.REVIEW,
                        tier=review_tier,
                        provider=reviewer.provider,
                        model=reviewer.model,
                        prompt_bytes=retry_prompt_bytes,
                        transport=adapter.prompt_transport_for(
                            retry_prompt_bytes
                        ),
                        result=retry_res,
                    )
                    raw = raw + "\n\n" + retry_raw
                coverage = clause_coverage(raw, acceptance_clauses)
                self.db.record_event(
                    run_id,
                    "review_clause_format_retry",
                    payload={
                        "review_id": review_association_id,
                        "retry_review_id": format_retry_association_id,
                        "provider": reviewer.provider,
                        "model": reviewer.model,
                        "reviewer_verdict": verdict.value,
                        "first_missing": list(first_coverage.missing),
                        "first_failed": list(first_coverage.failed),
                        "retry_missing": list(coverage.missing),
                        "retry_failed": list(coverage.failed),
                        "retry_usable": coverage.usable,
                        "is_final": is_final,
                    },
                )
                details = "\n\n".join(
                    part
                    for part in (
                        details,
                        "Clause format re-ask (deterministic): the first answer "
                        f"returned {verdict.value}, but {first_coverage.describe()}. "
                        "The same reviewer was asked once for the exact "
                        "one-line answer form; after that re-ask, "
                        f"{coverage.describe()}.",
                    )
                    if part
                )

            if (
                acceptance_clauses
                and coverage is not None
                and not coverage.usable
                and verdict in (ReviewVerdict.PASS, ReviewVerdict.PASS_WITH_BACKLOG)
            ):
                reviewer_verdict = verdict
                verdict = (
                    ReviewVerdict.FINAL_BLOCK if is_final else ReviewVerdict.BLOCK
                )
                summary = "Acceptance clause check failed: " + coverage.describe()
                details = "\n\n".join(
                    part
                    for part in (
                        details,
                        "Acceptance clause gate (deterministic): the reviewer "
                        f"returned {reviewer_verdict.value}, but "
                        f"{coverage.describe()}. A PASS is usable only when every "
                        "clause has an explicit PASS answer with evidence, so this "
                        "verdict fails closed.",
                    )
                    if part
                )
                self.db.record_event(
                    run_id,
                    "review_acceptance_clause_block",
                    payload={
                        "review_id": review_association_id,
                        "reviewer_verdict": reviewer_verdict.value,
                        "clause_count": len(acceptance_clauses),
                        "missing_clauses": list(coverage.missing),
                        "failed_clauses": list(coverage.failed),
                        "format_retry": format_retry_association_id is not None,
                        "is_final": is_final,
                    },
                )

            if (
                acceptance_clauses
                and verdict in (ReviewVerdict.BLOCK, ReviewVerdict.FINAL_BLOCK)
                and clause_coverage(raw, acceptance_clauses).usable
            ):
                # The reviewer answered every clause PASS and still returned a
                # blocking verdict.  The stricter outcome wins (ADR-0055): the
                # block stands, and the conflict is surfaced instead of being
                # silently inferred from the clause answers.
                self.db.record_event(
                    run_id,
                    "review_clause_verdict_conflict",
                    payload={
                        "review_id": review_association_id,
                        "verdict": verdict.value,
                        "clause_count": len(acceptance_clauses),
                        "is_final": is_final,
                    },
                )
                summary = (
                    f"{summary} (clause/verdict conflict: every acceptance clause "
                    f"PASS, overall verdict {verdict.value})"
                )
                details = "\n\n".join(
                    part
                    for part in (
                        details,
                        "Clause/verdict conflict (deterministic): every acceptance "
                        f"clause was answered PASS, but the overall verdict is "
                        f"{verdict.value}. The overall verdict wins: the candidate "
                        "stays blocked and this conflict is recorded.",
                    )
                    if part
                )

            review_id = review_association_id
            review = ReviewResult(
                id=review_id,
                run_id=run_id,
                provider=reviewer.provider,
                model=reviewer.model,
                verdict=verdict,
                summary=summary,
                details=details,
                created_at=current_iso_timestamp(),
            )
            self.db.create_review(review)
            if structured_findings:
                self.db.create_review_findings(
                    [
                        ReviewFinding(
                            id=f"{review_id}-{finding.id}",
                            review_id=review_id,
                            run_id=run_id,
                            classification=finding.classification.value,
                            title=finding.title,
                            severity=finding.severity,
                            contract_reference=finding.contract_reference,
                            invariant_or_requirement=finding.invariant_or_requirement,
                            code_location=finding.code_location,
                            failure_scenario=finding.failure_scenario,
                            evidence=finding.evidence,
                            minimum_correction=finding.minimum_correction,
                            repair_scope=finding.repair_scope.value,
                            blocking=finding.blocking,
                            created_at=review.created_at,
                        )
                        for finding in structured_findings
                    ]
                )
            review_associations = (
                [review_dispatch_evidence.association_id]
                if review_dispatch_evidence is not None
                else []
            )
            if format_retry_association_id is not None:
                review_associations.append(format_retry_association_id)
            self.db.link_model_calls_to_review(
                run_id,
                review_associations,
                review_id,
            )
            self.db.record_event(
                run_id,
                "review_completed",
                payload={
                    "review_id": review_id,
                    "provider": reviewer.provider,
                    "model": reviewer.model,
                    "verdict": verdict.value,
                    "summary": summary,
                    # Execution telemetry (never token telemetry): actual
                    # transport used for this dispatch when the adapter
                    # reports it, falling back to the adapter's static
                    # capability descriptor.
                    "prompt_bytes": review_prompt_bytes,
                    "transport": review_transport,
                    "stage": "review",
                    "tier": review_tier.value,
                    # Deterministic launch ordinal within this review_run
                    # call: tried_count was incremented immediately before
                    # THIS candidate was dispatched (bounded-budget
                    # accounting above), so it is already this launch's
                    # 1-indexed ordinal among actually-launched reviewer
                    # calls (pre-dispatch skips never increment it).
                    "attempt": tried_count,
                },
            )
            if verdict == ReviewVerdict.PASS_WITH_BACKLOG:
                self.db.record_event(
                    run_id,
                    "backlog_recorded",
                    payload={
                        "review_id": review_id,
                        "provider": reviewer.provider,
                        "model": reviewer.model,
                        "summary": summary,
                    },
                )
            if verdict == ReviewVerdict.REVIEW_EXECUTION_FAILED:
                self.db.record_event(
                    run_id,
                    "review_execution_failed",
                    payload={
                        "review_id": review_id,
                        "provider": reviewer.provider,
                        "model": reviewer.model,
                        "error": summary,
                    },
                )
            return review

        # Ladder exhausted without a substantive verdict (or the bounded budget
        # is spent). Infrastructure failures never surface as BLOCK; map them to
        # the explicit states.
        self.db.record_event(
            run_id,
            "review_ladder_exhausted",
            payload={
                "candidates_total": len(ladder),
                "candidates_tried": tried_count,
                "candidates_skipped": skipped_count,
                "candidates_unusable": unusable_count,
                "review_limit": limit,
            },
        )
        review_id = f"rev_{uuid.uuid4().hex[:10]}"
        if tried_count == 0:
            self.db.record_event(
                run_id,
                "no_eligible_candidate",
                payload={
                    "outcome": "NO_ELIGIBLE_CANDIDATE",
                    "stage": DispatchStage.REVIEW.value,
                    "candidates": [
                        {"provider": c.provider, "model": c.model} for c in ladder
                    ],
                    "skipped_candidates": list(skipped_candidate_details),
                },
            )
            verdict = ReviewVerdict.REVIEW_UNAVAILABLE
            if any(
                detail.get("evidence_state") == "stale"
                for detail in skipped_candidate_details
            ):
                summary = (
                    "No reviewer available: reviewer quota evidence is stale "
                    "and could not be refreshed"
                )
                details = (
                    "The reviewer route is blocked only because its quota "
                    "reading expired. Refresh the quota evidence (or record a "
                    "long-lived owner reading) and retry the review."
                )
            else:
                summary = "No reviewer available"
                details = ""
            routes_tried = _format_skipped_reviewers(skipped_candidate_details)
            if routes_tried:
                details = f"{details} {routes_tried}".strip()
        else:
            verdict = ReviewVerdict.REVIEW_EXECUTION_FAILED
            summary = "Reviewer execution failed (no usable verdict produced)"
            details = _format_infra_details(unusable_notes)
        review = ReviewResult(
            id=review_id,
            run_id=run_id,
            provider="",
            model="",
            verdict=verdict,
            summary=summary,
            details=details,
            created_at=current_iso_timestamp(),
        )
        self.db.create_review(review)
        self.db.link_model_calls_to_review(
            run_id,
            [dispatch.association_id for dispatch in review_dispatches],
            review_id,
        )
        self.db.record_event(
            run_id,
            "review_completed",
            payload={
                "review_id": review_id,
                "verdict": verdict.value,
                "summary": summary,
                "stage": DispatchStage.REVIEW.value,
                "tier": review_tier.value,
            },
        )
        if verdict == ReviewVerdict.REVIEW_EXECUTION_FAILED:
            self.db.record_event(
                run_id,
                "review_execution_failed",
                payload={
                    "review_id": review_id,
                    "verdict": verdict.value,
                    "summary": summary,
                },
            )
        if verdict == ReviewVerdict.PASS_WITH_BACKLOG:
            self.db.record_event(
                run_id,
                "backlog_recorded",
                payload={
                    "review_id": review_id,
                    "verdict": verdict.value,
                    "summary": summary,
                },
            )
        return review
