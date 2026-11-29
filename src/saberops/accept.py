"""Safe accept and integration engine for verified candidate runs."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from saberops.candidate_lifecycle import (
    RejectedCandidateIdentity,
    find_matching_rejection_event,
    identical_rejected_candidate,
    identical_rejection_evidence,
    identical_rejection_message,
)
from saberops.db import Database, current_iso_timestamp
from saberops.gate_receipt import find_valid_receipt, receipt_summary
from saberops.gate_runner import (
    GateReceipt,
    GateRunner,
    GateRunnerInfrastructureError,
    GateRunnerRequest,
    GateScratchPreflightError,
)
from saberops.git import GitManager, GitRefRaceError
from saberops.models import (
    Attempt,
    AttemptStatus,
    DispatchStage,
    GateScratchMode,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
)
from saberops.provenance import (
    NOTES_REF,
    CandidateProvenance,
    ProvenanceError,
    acceptance_note_text,
    assert_candidate_provenance,
    assert_run_repository,
    execution_authorized_bases,
)
from saberops.steering import undelivered_note_block_text, undelivered_notes_for_run
from saberops.terminal import get_transcript_path


@dataclass(frozen=True)
class AcceptPrecondition:
    """One read-only acceptance precondition for UI rendering.

    ``status`` is ``"pass"`` or ``"fail"``; ``reason`` carries the
    human-readable evidence (or the exact failure).  The Web renders
    these as a checklist and gates the Accept button on the derived
    eligibility -- it never recreates acceptance policy itself.
    """

    key: str
    label: str
    status: str
    reason: str

    def passed(self) -> bool:
        """Return True only for an explicit pass."""
        return self.status == "pass"


@dataclass(frozen=True)
class AcceptEligibility:
    """Read-only projection of acceptance preconditions for a candidate.

    ``eligible`` is True when the acceptance preconditions are
    currently satisfied.  It is a static pre-CAS promise only:
    acceptance revalidates state and still runs the post-integration
    gate, so an eligible projection never guarantees successful
    acceptance.
    """

    run_id: str
    eligible: bool
    checks: tuple[AcceptPrecondition, ...]

    def as_dict(self) -> dict[str, object]:
        """Serialize for JSON endpoints and template contexts."""
        return {
            "run_id": self.run_id,
            "eligible": self.eligible,
            "checks": [
                {
                    "key": check.key,
                    "label": check.label,
                    "status": check.status,
                    "reason": check.reason,
                }
                for check in self.checks
            ],
        }


def _pass(key: str, label: str, reason: str) -> AcceptPrecondition:
    return AcceptPrecondition(key=key, label=label, status="pass", reason=reason)


def _fail(key: str, label: str, reason: str) -> AcceptPrecondition:
    return AcceptPrecondition(key=key, label=label, status="fail", reason=reason)


@dataclass
class AcceptResult:
    """Outcome of safe candidate integration."""

    run_id: str
    accepted: bool
    target_repo: str
    final_branch: str
    final_sha: str
    summary: str
    gate_passed: bool


def _gate_passed(receipt: GateReceipt) -> bool:
    """Authoritative ``ProcessResult.passed`` equivalent.

    Delegates to :meth:`GateReceipt.passed` so the receipt alone is
    sufficient to make the acceptance verdict.  Preserves the
    deterministic ProcessResult.passed contract:

    * exit_code == 0
    * not timed_out
    * not launch_failed
    * not termination_incomplete
    * not evidence_persistence_failed
    * actual_scratch_backend != NOT_RUN
    """
    return receipt.passed()


# Gate-phase failure classifications.  They are SUBORDINATE to the
# rollback invariant: every classification receives the same exact
# CAS-safe rollback; the classification only shapes the surfaced
# diagnostic and the recorded failure event.
PREFLIGHT_BLOCKED = "PREFLIGHT_BLOCKED"
GATE_FAILED = "GATE_FAILED"
INFRASTRUCTURE_OR_EVIDENCE_FAILURE = "INFRASTRUCTURE_OR_EVIDENCE_FAILURE"
UNEXPECTED_GATE_FAILURE = "UNEXPECTED_GATE_FAILURE"


@dataclass(frozen=True)
class _GatePhaseFailure:
    """Internal typed carrier for ONE post-CAS gate-phase failure.

    The gate phase RETURNS this instead of propagating raw exceptions,
    so there is exactly ONE failure boundary
    (:meth:`AcceptEngine._fail_closed_after_cas`): it records the
    failure evidence best-effort and then ALWAYS attempts the exact
    CAS-safe rollback exactly once.  No failure kind may bypass it.
    """

    classification: str
    # Present when the Gate Runner did produce a receipt (failed verdict,
    # receipt-event persistence failure, or post-gate mutation).
    receipt: GateReceipt | None = None
    preflight_error: GateScratchPreflightError | None = None
    infra_error: GateRunnerInfrastructureError | None = None
    unexpected_error: Exception | None = None
    gate_exit_code: int = -1
    # True when the receipt's durable ``gate_receipt`` event was already
    # recorded before this failure surfaced; the boundary never
    # duplicates it.
    receipt_event_recorded: bool = False


def _select_final_candidate(attempts: list[Attempt]) -> Attempt | None:
    """Return the final successful candidate attempt, or None.

    Shared deterministic precondition logic: both the read-only
    projection (:meth:`AcceptEngine.check_accept_eligibility`) and the
    engine (:meth:`AcceptEngine.accept_run`) consume this helper, so
    the "which candidate" decision lives in exactly one place.  The
    latest successful attempt with a commit SHA wins.
    """
    successful = [a for a in attempts if a.status == AttemptStatus.SUCCESS and a.commit_sha]
    if not successful:
        return None
    return successful[-1]


def _lineage_base_sha(attempts: list[Attempt], final_attempt: Attempt) -> str | None:
    """Return the lineage base SHA for provenance of ``final_attempt``.

    Shared with the same consumers as :func:`_select_final_candidate`:
    the most recent commit SHA from an earlier attempt number, if any.
    """
    return next(
        (
            prior.commit_sha
            for prior in reversed(attempts)
            if prior.attempt_number < final_attempt.attempt_number and prior.commit_sha
        ),
        None,
    )


def _is_internal_team_worker(run: Run) -> bool:
    try:
        config = json.loads(run.config_json) if run.config_json else {}
    except (ValueError, TypeError):
        return False  # Canonical frozen-policy validation reports malformed configuration.
    return isinstance(config, dict) and bool(config.get("parallel_parent_run_id"))


class AcceptEngine:
    """Safely merges and verifies completed candidate runs into target repository."""

    def __init__(self, db: Database | None = None) -> None:
        self.db = db or Database()

    def _identical_rejection_refusal(self, run_id: str) -> str | None:
        """Refusal when this run recorded a correction that made no change.

        Reads the durable classification the engine writes when a candidate
        repeats a candidate the owner rejected for the same job (N19,
        ADR-0124).  The refusal is owner-facing and names the rejected
        candidate and run, so it applies even though the run stopped as
        FAILED instead of offering a candidate.
        """
        event = identical_rejection_evidence(self.db, run_id)
        if event is None:
            return None
        payload = event.payload if isinstance(event.payload, dict) else {}
        rejected_run_id = payload.get("rejected_run_id")
        rejected_sha = payload.get("rejected_candidate_sha")
        if not isinstance(rejected_run_id, str) or not isinstance(rejected_sha, str):
            return None
        patch_id = payload.get("patch_id")
        identity = RejectedCandidateIdentity(
            run_id=rejected_run_id,
            candidate_sha=rejected_sha,
            base_sha="",
            patch_id=str(patch_id) if isinstance(patch_id, str) else None,
        )
        candidate_sha = payload.get("candidate_sha")
        note = payload.get("note")
        return identical_rejection_message(
            run_id,
            identity,
            candidate_sha=(
                str(candidate_sha) if isinstance(candidate_sha, str) else None
            ),
            note=str(note) if isinstance(note, str) and note else None,
        )

    def _resolve_review_required_from_persisted_run(self, run_id: str) -> bool:
        """Return whether independent review is required for ``run_id``.

        Authority precedence:

        1. Frozen decision JSON on the run row (when present and
           valid).  Malformed persisted decisions conservatively
           require review.
        2. Otherwise the persisted config's frozen ``review_disabled``
           owner switch -- the only recorded way review is absent.

        Review is mandatory for every candidate that can be accepted, so
        a run with no usable decision and no owner switch requires review.
        This is the canonical helper every accept-side decision must use
        -- the post-CAS verdict / gate / publication checks remain
        unchanged.
        """
        run = self.db.get_run(run_id)
        if run is None:
            return False
        if self._validation_policy(run_id)[1]:
            return False
        decision_json = self.db.get_review_risk_decision_json(run_id)
        if decision_json is not None:
            from saberops.review_adaptive import (
                ReviewDecision,
                ReviewPolicyError,
                validate_review_decision_invariants,
            )

            try:
                decision = ReviewDecision.from_json(decision_json)
                validate_review_decision_invariants(decision)
                if decision.review_requirement_source.value == "OWNER_DISABLED":
                    return True  # no matching frozen owner authorization
                return bool(decision.independent_review_required)
            except ReviewPolicyError:
                # Malformed persisted decision: conservative.
                return True
        # No decision row: the frozen config's owner switch is the only
        # recorded reason review can be absent.  Anything malformed fails
        # closed; a legacy run created before mandatory review can no longer
        # be accepted unreviewed.
        if not run.config_json:
            return True
        try:
            parsed = json.loads(run.config_json)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"Cannot accept run '{run_id}': persisted run configuration "
                f"is invalid: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise RuntimeError(
                f"Cannot accept run '{run_id}': persisted run configuration "
                f"is invalid: config must be a JSON object, got "
                f"{type(parsed).__name__}"
            )
        value = parsed.get("review_disabled", False)
        if type(value) is not bool:
            raise RuntimeError(
                f"Cannot accept run '{run_id}': persisted run configuration "
                f"is invalid: review_disabled must be a boolean, got "
                f"{type(value).__name__}"
            )
        return not value

    def _validation_policy(self, run_id: str) -> tuple[bool, bool]:
        run = self.db.get_run(run_id)
        if run is None or not run.config_json:
            return True, False
        try:
            data = json.loads(run.config_json)
            if not isinstance(data, dict):
                raise ValueError("config must be an object")
            gate = data.get("gate_enabled", True)
            review = data.get("review_disabled", False)
            if type(gate) is not bool or type(review) is not bool:
                raise ValueError("validation policy must use booleans")
            return gate, review
        except (ValueError, TypeError) as exc:
            raise RuntimeError(f"Invalid frozen validation policy: {exc}") from exc

    @staticmethod
    def _gate_evidence_dir(target_repo: Path) -> Path:
        """Return the durable evidence directory for a gate run against ``target_repo``.

        Lives inside the project state directory bound to the target
        repository, so gate receipts and log references survive process
        restarts and never depend on tmpfs or any RAM scratch the runner
        may have used during the gate command itself.
        """
        from saberops.project import (
            ProjectIdentity,
            bind_project_state_dir,
            compute_project_identity,
        )

        identity = compute_project_identity(target_repo)
        if not isinstance(identity, ProjectIdentity):
            # Defensive: ``compute_project_identity`` raises on failure; we
            # never reach this branch.  Kept so the type checker stays happy.
            raise ProvenanceError(
                f"Cannot resolve project identity for {target_repo}"
            )
        state_dir = bind_project_state_dir(identity)
        return state_dir / "gate-evidence" / "candidates"

    @staticmethod
    def _frozen_gate_scratch_mode(run: Run) -> GateScratchMode:
        """Return the gate-scratch mode frozen into the run's config JSON.

        Strict semantics for acceptance:

        * absent field (no key in config JSON, empty config JSON,
          legacy run rows without ``gate_scratch_mode``) -> DISK.
        * present and valid -> exact persisted mode.
        * PRESENT BUT INVALID (non-string, unknown enum value,
          malformed JSON, non-object root) -> fail closed.  Silently
          re-mapping an invalid persisted owner decision to DISK would
          silently weaken what the engine is about to execute.

        ``reconstruct_run_config`` deliberately defaults a missing
        field to DISK (legacy contract for retry/repair/review).
        Acceptance is stricter: it requires either an absent field
        (default DISK) or a syntactically + semantically valid value.
        """
        raw = run.config_json
        # Field absent (no config JSON at all) -> DISK legacy default.
        if not raw:
            return GateScratchMode.DISK
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            # PRESENT BUT INVALID (config JSON exists but is malformed).
            # Fail closed; do NOT silently repair.
            raise RuntimeError(
                f"Cannot accept run '{run.id}': persisted run configuration "
                f"JSON is malformed: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise RuntimeError(
                f"Cannot accept run '{run.id}': persisted run configuration "
                f"must be a JSON object, got {type(data).__name__}"
            )
        if "gate_scratch_mode" not in data:
            # Field absent -> DISK legacy default.
            return GateScratchMode.DISK
        raw_mode = data["gate_scratch_mode"]
        if raw_mode is None:
            # PRESENT BUT INVALID: explicit null is not a recognized
            # owner decision.
            raise RuntimeError(
                f"Cannot accept run '{run.id}': persisted gate_scratch_mode "
                f"is null; must be one of DISK / RAM_PREFERRED / RAM_REQUIRED"
            )
        if not isinstance(raw_mode, str):
            raise RuntimeError(
                f"Cannot accept run '{run.id}': persisted gate_scratch_mode "
                f"must be a string, got {type(raw_mode).__name__}"
            )
        try:
            return GateScratchMode(raw_mode.strip())
        except ValueError as exc:
            raise RuntimeError(
                f"Cannot accept run '{run.id}': persisted gate_scratch_mode "
                f"{raw_mode!r} is not a recognized mode"
            ) from exc

    def _record_gate_receipt_event(
        self,
        run_id: str,
        receipt: GateReceipt | None,
        preflight_error: GateScratchPreflightError | None = None,
    ) -> None:
        """Persist the Gate Runner receipt on the run's durable event stream.

        Receipts survive rollback, raised acceptance failure, and
        ``RAM_REQUIRED`` preflight block: the durable event payload is
        written BEFORE any acceptance decision consumes the receipt.
        When the runner raises ``GateScratchPreflightError`` without a
        receipt, the typed failure is recorded so the event stream
        still carries the preflight-block evidence.
        """
        if receipt is not None:
            self.db.record_event(
                run_id,
                "gate_receipt",
                payload=receipt.as_dict(),
            )
        elif preflight_error is not None:
            self.db.record_event(
                run_id,
                "gate_preflight_blocked",
                payload={
                    "reason": str(preflight_error),
                    "evidence_dir": str(self._gate_evidence_dir_for(run_id)),
                },
            )

    def _record_runner_infra_event(
        self,
        run_id: str,
        exc: GateRunnerInfrastructureError,
    ) -> None:
        """Persist a typed Gate Runner infrastructure/evidence failure.

        Evidence integrity is uncertain; the original error must
        remain visible after rollback handling.
        """
        self.db.record_event(
            run_id,
            "gate_runner_infrastructure_error",
            payload={
                "reason": str(exc),
                "evidence_dir": str(self._gate_evidence_dir_for(run_id)),
                "exception_type": type(exc).__name__,
            },
        )

    def _record_runner_unexpected_event(
        self,
        run_id: str,
        exc: Exception,
    ) -> None:
        """Persist an unexpected Gate Runner exception.

        The original error must remain visible after rollback handling.
        """
        self.db.record_event(
            run_id,
            "gate_runner_unexpected_exception",
            payload={
                "reason": str(exc),
                "evidence_dir": str(self._gate_evidence_dir_for(run_id)),
                "exception_type": type(exc).__name__,
            },
        )

    def _gate_evidence_dir_for(self, run_id: str) -> Path:
        """Return the canonical evidence directory used for ``run_id``.

        Reads the run's persisted target repo so the evidence path is
        computed against the same identity the runner used.
        """
        run = self.db.get_run(run_id)
        if run is None:
            raise ValueError(f"Run '{run_id}' not found")
        target_repo = assert_run_repository(run)
        return self._gate_evidence_dir(target_repo)

    def _rollback_after_gate_failure(
        self,
        target_repo: Path,
        base_commit: str,
        *,
        expected_current_sha: str,
        gate_command: str,
        gate_exit_code: int,
        preflight_message: str | None = None,
        infra_message: str | None = None,
        unexpected_message: str | None = None,
        event_error_message: str | None = None,
    ) -> NoReturn:
        """Roll back to ``base_commit`` after a gate-phase failure, then raise.

        This method ALWAYS raises a ``RuntimeError``: rollback is a
        fail-closed acceptance outcome that the caller MUST propagate.
        The CAS-safe rollback doctrine is preserved exactly:
        ``expected_current_sha`` is the candidate SHA this acceptance
        invocation installed with its own compare-and-swap; the
        rollback never derives the expected-old from a fresh HEAD read
        after the gate (which would authorize deleting another writer's
        revision), and an external writer that advanced the target
        during the gate is preserved (rollback/ref-race law).

        Exactly one classification channel is populated, mapping to the
        four mandated classifications:

        * ``preflight_message``  -> ``PREFLIGHT_BLOCKED`` (typed
          pre-execution block, no subprocess launched).
        * ``infra_message``      -> ``INFRASTRUCTURE_OR_EVIDENCE_FAILURE``
          (Gate Runner evidence / I/O / resolver failure; gate may have
          run).
        * ``unexpected_message`` -> ``UNEXPECTED_GATE_FAILURE``
          (unexpected non-typed failure; gate may or may not have run).
        * none of the above      -> ``GATE_FAILED`` (legacy
          ``ProcessResult`` exit-code path).

        ``event_error_message``, when set, carries a CAPTURED
        failure-evidence event persistence error.  It is appended to the
        surfaced diagnostic so both facts survive -- the primary gate
        failure AND the evidence-recording failure -- but it can never
        prevent or skip the rollback itself.
        """
        reset_ok, head_after, is_clean_after, rollback_detail = self._rollback_to_base(
            target_repo,
            base_commit,
            expected_current_sha=expected_current_sha,
        )
        if preflight_message is not None:
            critical_core = f"Pre-gate preflight blocked ({preflight_message})"
            ok_message = (
                f"Post-integration gate '{gate_command}' did not run: "
                f"preflight blocked: {preflight_message}. "
                f"Target repository has been rolled back to {base_commit[:8]}."
            )
        elif infra_message is not None:
            critical_core = (
                f"Gate Runner infrastructure/evidence failure ({infra_message})"
            )
            ok_message = (
                f"Gate Runner infrastructure/evidence failure for "
                f"'{gate_command}': {infra_message}. "
                f"Target repository has been rolled back to {base_commit[:8]}."
            )
        elif unexpected_message is not None:
            critical_core = (
                f"Gate Runner raised unexpected exception ({unexpected_message})"
            )
            ok_message = (
                f"Gate Runner raised unexpected exception for "
                f"'{gate_command}': {unexpected_message}. "
                f"Target repository has been rolled back to {base_commit[:8]}."
            )
        else:
            critical_core = (
                f"Post-integration gate '{gate_command}' failed "
                f"(exit code {gate_exit_code})"
            )
            ok_message = (
                f"Post-integration gate '{gate_command}' failed "
                f"(exit code {gate_exit_code}). "
                f"Target repository has been rolled back to {base_commit[:8]}."
            )
        if event_error_message is not None:
            critical_core += (
                "; failure-evidence event persistence also failed: "
                f"{event_error_message}"
            )
            ok_message += (
                " Failure-evidence event persistence also failed: "
                f"{event_error_message}."
            )
        if not reset_ok or head_after != base_commit or not is_clean_after:
            raise RuntimeError(
                f"CRITICAL: {critical_core} AND rollback to base commit "
                f"{base_commit[:8]} is incomplete (reset_ok={reset_ok}, "
                f"HEAD={head_after[:8]}, clean={is_clean_after}). "
                f"{rollback_detail} "
                "Manual intervention required."
            )
        raise RuntimeError(ok_message)

    def _rollback_to_base(
        self,
        target_repo: Path,
        base_commit: str,
        *,
        expected_current_sha: str,
    ) -> tuple[bool, str, bool, str]:
        """CAS the target ref candidate->base, then sync index/worktree.

        ``expected_current_sha`` MUST be the exact candidate SHA *this*
        AcceptEngine invocation installed with its own compare-and-swap.
        The rollback therefore never derives its expected-old value from a
        fresh HEAD read after the gate (which would explicitly authorize
        deleting another writer's revision), and the post-CAS
        synchronization never moves the branch ref again: if an external
        writer advanced the target during the gate or inside the
        CAS-to-sync window, the compare-and-swap fails closed, the
        external revision is preserved, and no rollback occurs.

        Returns ``(ok, head, clean, detail)``; ``detail`` carries a
        fail-closed diagnostic whenever ``ok`` is False.
        """
        branch = GitManager.get_current_branch(target_repo)
        ref = f"refs/heads/{branch}" if branch else "HEAD"
        try:
            GitManager.compare_and_swap_ref(
                target_repo,
                ref,
                expected_old_sha=expected_current_sha,
                new_target_sha=base_commit,
            )
        except GitRefRaceError as exc:
            head = GitManager.get_head_commit(target_repo)
            clean = GitManager.is_clean(target_repo)
            return (
                False,
                head,
                clean,
                "rollback/ref race: target ref was no longer the exact "
                f"candidate {expected_current_sha[:8]} installed by this "
                f"acceptance ({exc}); the externally advanced revision is "
                "preserved, no rollback was performed, and manual "
                "reconciliation is required",
            )
        # Index/worktree synchronization from the already-CASed ref: this
        # Git primitive never performs another branch-ref update, so the
        # ref contract above holds even if another writer advances the
        # branch inside this window.
        try:
            GitManager.sync_index_worktree(target_repo)
        except RuntimeError as exc:
            head = GitManager.get_head_commit(target_repo)
            clean = GitManager.is_clean(target_repo)
            return (
                False,
                head,
                clean,
                f"rollback worktree synchronization failed without any "
                f"further ref mutation: {exc}",
            )
        head_after = GitManager.get_head_commit(target_repo)
        is_clean_after = GitManager.is_clean(target_repo)
        ok = head_after == base_commit and is_clean_after
        detail = (
            ""
            if ok
            else (
                "post-rollback verification failed "
                f"(HEAD={head_after[:8]}, clean={is_clean_after}); the "
                "target branch ref was not modified again after the "
                "compare-and-swap"
            )
        )
        return ok, head_after, is_clean_after, detail

    def _execute_gate_phase(
        self,
        run_id: str,
        runner: GateRunner,
        request: GateRunnerRequest,
        *,
        post_gate_sha_resolver: Callable[[], tuple[str, bool]],
    ) -> GateReceipt | _GatePhaseFailure:
        """Execute the authoritative gate exactly once and verify the outcome.

        Returns the verified receipt, OR a ``_GatePhaseFailure`` carrying
        everything the ONE centralized post-CAS boundary needs.  This
        method is the only place gate outcomes are mapped to the four
        failure classifications; the rollback itself lives only in
        ``_fail_closed_after_cas``.  Classification is subordinate to
        the rollback invariant: every failure outcome below is returned
        to the same single boundary.
        """
        try:
            receipt: GateReceipt | None = runner.run(
                request, post_gate_sha_resolver=post_gate_sha_resolver
            )
        except GateScratchPreflightError as exc:
            return _GatePhaseFailure(
                classification=PREFLIGHT_BLOCKED, preflight_error=exc
            )
        except GateRunnerInfrastructureError as exc:
            return _GatePhaseFailure(
                classification=INFRASTRUCTURE_OR_EVIDENCE_FAILURE, infra_error=exc
            )
        except Exception as exc:
            return _GatePhaseFailure(
                classification=UNEXPECTED_GATE_FAILURE, unexpected_error=exc
            )
        if receipt is None:
            # Defensive fail-closed: a runner that returns no receipt must
            # go through the centralized boundary like any other failure,
            # never bypass the CAS-safe rollback.
            return _GatePhaseFailure(
                classification=UNEXPECTED_GATE_FAILURE,
                unexpected_error=RuntimeError("Gate Runner returned no receipt"),
            )
        # Persist receipt-level evidence on the run's durable event stream
        # BEFORE the verdict consumes it.  If this write fails, the failure
        # is routed through the SAME centralized boundary: event
        # persistence must never become a reason the rollback is skipped.
        try:
            self._record_gate_receipt_event(run_id, receipt)
        except Exception as exc:
            return _GatePhaseFailure(
                classification=INFRASTRUCTURE_OR_EVIDENCE_FAILURE,
                receipt=receipt,
                infra_error=GateRunnerInfrastructureError(
                    f"gate receipt event persistence failed: {exc}"
                ),
                gate_exit_code=int(receipt.exit_code),
            )
        if not _gate_passed(receipt):
            return _GatePhaseFailure(
                classification=GATE_FAILED,
                receipt=receipt,
                gate_exit_code=int(receipt.exit_code),
                receipt_event_recorded=True,
            )
        # Guard against the gate moving HEAD or leaving the working tree
        # dirty on exit-0 "success".  The receipt's captured post-gate
        # evidence is authoritative -- the real GateRunner is always
        # given a ``post_gate_sha_resolver``, so a receipt that fails to
        # record the post-gate SHA is an unexpected gate-phase failure,
        # never a reason for a second live repository read.  Any
        # mismatch is a gate-phase failure like any other and reaches
        # the centralized boundary.
        if not receipt.post_gate_candidate_sha:
            return _GatePhaseFailure(
                classification=UNEXPECTED_GATE_FAILURE,
                receipt=receipt,
                unexpected_error=RuntimeError(
                    "gate receipt records no post-gate candidate SHA; "
                    "post-gate evidence is not authoritative"
                ),
                gate_exit_code=int(receipt.exit_code),
                receipt_event_recorded=True,
            )
        head_after_gate = receipt.post_gate_candidate_sha
        if (
            head_after_gate != request.expected_post_gate_sha
            or not receipt.post_gate_worktree_clean
        ):
            return _GatePhaseFailure(
                classification=UNEXPECTED_GATE_FAILURE,
                receipt=receipt,
                unexpected_error=RuntimeError(
                    f"gate exited 0 but unexpectedly mutated the target "
                    f"repository (HEAD={head_after_gate[:8]}, "
                    f"clean={receipt.post_gate_worktree_clean})"
                ),
                gate_exit_code=int(receipt.exit_code),
                receipt_event_recorded=True,
            )
        return receipt

    def _fail_closed_after_cas(
        self,
        run_id: str,
        target_repo: Path,
        base_commit: str,
        *,
        candidate_sha: str,
        gate_command: str,
        failure: _GatePhaseFailure,
    ) -> NoReturn:
        """THE one post-CAS gate-phase failure boundary.

        EVERY gate-phase failure after the candidate CAS arrives here:
        preflight blocks, ``GateRunnerInfrastructureError``, unexpected
        runner exceptions, ``None`` receipts, gate receipt/event
        persistence failures, failed gate verdicts, and post-gate
        state-resolution failures.  The invariant is structural:

            candidate installed
            -> gate phase
            -> either a successful verified gate
               OR the exact CAS-safe rollback attempted exactly once

        Failure-evidence events are recorded BEST-EFFORT and their
        failures are captured and surfaced in the rollback diagnostic --
        event persistence must never prevent or skip the rollback.
        """
        event_error: Exception | None = None

        def _best_effort(record: Callable[[], None]) -> None:
            nonlocal event_error
            try:
                record()
            except Exception as exc:
                # Preserve the first evidence-recording failure so both
                # facts survive (primary failure + event failure); never
                # let it block the rollback below.
                if event_error is None:
                    event_error = exc

        receipt = failure.receipt
        if receipt is not None and not failure.receipt_event_recorded:
            _best_effort(lambda: self._record_gate_receipt_event(run_id, receipt))
        if failure.preflight_error is not None:
            preflight_error = failure.preflight_error
            _best_effort(
                lambda: self._record_gate_receipt_event(run_id, None, preflight_error)
            )
        elif failure.infra_error is not None:
            infra_error = failure.infra_error
            _best_effort(lambda: self._record_runner_infra_event(run_id, infra_error))
        elif failure.unexpected_error is not None:
            unexpected_error = failure.unexpected_error
            _best_effort(
                lambda: self._record_runner_unexpected_event(run_id, unexpected_error)
            )

        self._rollback_after_gate_failure(
            target_repo,
            base_commit,
            expected_current_sha=candidate_sha,
            gate_command=gate_command,
            gate_exit_code=failure.gate_exit_code,
            preflight_message=(
                str(failure.preflight_error) if failure.preflight_error else None
            ),
            infra_message=str(failure.infra_error) if failure.infra_error else None,
            unexpected_message=(
                str(failure.unexpected_error) if failure.unexpected_error else None
            ),
            event_error_message=str(event_error) if event_error is not None else None,
        )

    def check_accept_eligibility(self, run_id: str) -> AcceptEligibility:
        """Project whether acceptance preconditions are currently satisfied, read-only.

        Every blocking check mirrors a precondition enforced by
        :meth:`accept_run` before (or atomically at) the candidate
        compare-and-swap -- the Web renders the returned checks as a
        checklist and gates the Accept button on :attr:`eligible`,
        so acceptance policy lives in exactly one place.  There are
        no projection-only blockers.

        No repository mutation, no gate execution, and no event writes
        happen here.  Anything unreadable fails closed: the check
        reports ``fail`` and the candidate is ineligible.

        Inherently dynamic execution outcomes are NOT static
        eligibility promises and are therefore not modeled here: a
        later CAS race, a post-integration gate failure,
        evidence-directory I/O failure, or infrastructure failure
        occurring after the owner clicks Accept.  Acceptance
        revalidates state and still runs the post-integration gate.
        """
        checks: list[AcceptPrecondition] = []

        run = self.db.get_run(run_id)
        if run and _is_internal_team_worker(run):
            checks.append(_fail("team_worker", "Combined parent Work",
                                "Internal worker: review and accept the parent team result."))
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        if run is None:
            checks.append(_fail("run_completed", "Run completed", f"Run '{run_id}' not found"))
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        identical_refusal = self._identical_rejection_refusal(run_id)
        if identical_refusal is not None:
            checks.append(
                _fail(
                    "candidate_not_rejected",
                    "Candidate not rejected",
                    identical_refusal,
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        if run.status != RunStatus.COMPLETED:
            checks.append(
                _fail(
                    "run_completed",
                    "Run completed",
                    f"Status is {run.status.value}, expected COMPLETED",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        checks.append(_pass("run_completed", "Run completed", "Status is COMPLETED"))

        attempts = self.db.get_attempts_for_run(run_id)
        final_attempt = _select_final_candidate(attempts)
        if final_attempt is None:
            checks.append(
                _fail(
                    "candidate_available",
                    "Candidate available",
                    "Run has no successful candidate commit",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        candidate_sha = final_attempt.commit_sha or ""
        checks.append(
            _pass(
                "candidate_available",
                "Candidate available",
                f"Candidate commit {candidate_sha[:8]} from attempt "
                f"#{final_attempt.attempt_number}",
            )
        )

        # Provenance: same assertion the engine executes, read-only, with
        # the same shared lineage-base helper.
        try:
            provenance = assert_candidate_provenance(
                run,
                final_attempt,
                lineage_base_sha=_lineage_base_sha(attempts, final_attempt),
                extra_authorized_bases=execution_authorized_bases(self.db, run_id),
            )
            candidate_sha = provenance.candidate_sha
            candidate_branch = final_attempt.branch_name
            checks.append(
                _pass(
                    "candidate_provenance",
                    "Candidate belongs to this run",
                    f"Candidate {candidate_sha[:8]} is provably a product of this run",
                )
            )
        except ProvenanceError as exc:
            checks.append(
                _fail("candidate_provenance", "Candidate belongs to this run", str(exc))
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))

        # Owner rejection: a canonical candidate_rejected event for the
        # exact current candidate blocks acceptance.  Uses the SAME
        # shared helper as the lifecycle projection and the Reject
        # action, so "rejected" has exactly one definition.  The Web
        # never invents this blocker; it renders this checklist.
        if find_matching_rejection_event(self.db, run_id, candidate_sha) is not None:
            checks.append(
                _fail(
                    "candidate_not_rejected",
                    "Candidate not rejected",
                    f"Candidate {candidate_sha[:8]} was rejected by the owner "
                    "(candidate_rejected event); re-run to produce a new candidate.",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        checks.append(
            _pass(
                "candidate_not_rejected",
                "Candidate not rejected",
                "No owner rejection recorded for this candidate",
            )
        )

        # A candidate whose change repeats one the owner rejected for this
        # same job is not a correction (N19, ADR-0124).  The same commit, or
        # the same stable patch id, is never acceptable.
        identical_candidate = identical_rejected_candidate(
            self.db, run_id, candidate_sha
        )
        if identical_candidate is not None:
            checks.append(
                _fail(
                    "candidate_not_rejected",
                    "Candidate not rejected",
                    identical_rejection_message(
                        run_id, identical_candidate, candidate_sha=candidate_sha
                    ),
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))

        # A steering note that never reached a worker is a
        # correction the engine still owes the worker.  Accepting past it would
        # publish work the owner already asked to change, so the candidate is
        # ineligible until the note is delivered by a redirect or the owner
        # deliberately discards it.
        pending_notes = undelivered_notes_for_run(self.db, run_id)
        if pending_notes:
            checks.append(
                _fail(
                    "steering_notes",
                    "Steering notes delivered",
                    undelivered_note_block_text(pending_notes[0].job_id, pending_notes),
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        checks.append(
            _pass(
                "steering_notes",
                "Steering notes delivered",
                "No undelivered steering note blocks this candidate",
            )
        )

        # Target repository: derived from the run row, never the UI selection.
        try:
            target_repo = assert_run_repository(run).resolve()
            checks.append(
                _pass(
                    "target_repository",
                    "Target repository resolved",
                    f"Target repository is {target_repo}",
                )
            )
        except ProvenanceError as exc:
            checks.append(
                _fail("target_repository", "Target repository resolved", str(exc))
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))

        # Target must be clean.
        try:
            clean = GitManager.is_clean(target_repo)
        except Exception as exc:
            checks.append(
                _fail("target_clean", "Target repository clean", f"Unreadable: {exc}")
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        if not clean:
            checks.append(
                _fail(
                    "target_clean",
                    "Target repository clean",
                    f"Target repository '{target_repo}' has uncommitted or "
                    "untracked changes. Working tree must be clean before accept.",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        checks.append(
            _pass("target_clean", "Target repository clean", "Working tree is clean")
        )

        # Target HEAD must still equal the candidate base (no rebasing here;
        # rebase and recovery are future work).
        try:
            current_head = GitManager.get_head_commit(target_repo)
        except Exception as exc:
            checks.append(
                _fail(
                    "target_head",
                    "Candidate based on current HEAD",
                    f"Target HEAD unreadable: {exc}",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        if current_head != run.base_commit:
            checks.append(
                _fail(
                    "target_head",
                    "Candidate based on current HEAD",
                    f"Target HEAD moved since this candidate was created "
                    f"(HEAD {current_head[:8]}, base {run.base_commit[:8]}). "
                    "Refusing accept.",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        checks.append(
            _pass(
                "target_head",
                "Candidate based on current HEAD",
                f"Target HEAD equals candidate base {run.base_commit[:8]}",
            )
        )

        # Candidate ref, when present, must name the candidate SHA.
        try:
            branch_commit = GitManager.get_ref_commit(target_repo, candidate_branch)
        except Exception as exc:
            checks.append(
                _fail(
                    "candidate_ref",
                    "Candidate ref consistent",
                    f"Candidate ref unreadable: {exc}",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        if branch_commit is not None and branch_commit != candidate_sha:
            checks.append(
                _fail(
                    "candidate_ref",
                    "Candidate ref consistent",
                    f"Candidate branch '{candidate_branch}' points to "
                    f"{branch_commit[:8]}, expected candidate commit "
                    f"{candidate_sha[:8]}.",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        checks.append(
            _pass(
                "candidate_ref",
                "Candidate ref consistent",
                "Candidate ref names the candidate commit"
                if branch_commit is not None
                else "No candidate ref to reconcile",
            )
        )

        # Deterministic gate evidence: the candidate attempt succeeded, which
        # is only recorded after its run-time gate passed.  The
        # post-integration gate itself still runs inside accept_run.
        checks.append(
            _pass(
                "deterministic_gate",
                "Gate skipped by project policy"
                if not self._validation_policy(run_id)[0]
                else "Deterministic gate passed",
                "Owner disabled the gate for this run"
                if not self._validation_policy(run_id)[0]
                else f"Attempt #{final_attempt.attempt_number} succeeded after its gate",
            )
        )

        # Review rule, exactly as the engine enforces it: required review
        # must exist; any present non-substantive verdict blocks; no review
        # when none is required is valid; PASS and PASS_WITH_BACKLOG approve.
        try:
            review_required = self._resolve_review_required_from_persisted_run(run_id)
        except RuntimeError as exc:
            checks.append(
                _fail("review", "Review requirement satisfied", str(exc))
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        bound_review, historical_review = self._resolve_candidate_review(
            run_id, candidate_sha
        )
        if bound_review is None and review_required:
            hist_note = (
                f" (older review {historical_review.id} is historical only and "
                f"does not cover candidate {candidate_sha[:8]})"
                if historical_review is not None
                else ""
            )
            checks.append(
                _fail(
                    "review",
                    "Review requirement satisfied",
                    f"Independent review is required by the persisted run "
                    f"configuration for candidate {candidate_sha[:8]} but no "
                    f"candidate-linked review exists{hist_note}",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        if bound_review is not None and bound_review.verdict not in (
            ReviewVerdict.PASS,
            ReviewVerdict.PASS_WITH_BACKLOG,
        ):
            checks.append(
                _fail(
                    "review",
                    "Review requirement satisfied",
                    f"Independent review verdict is "
                    f"{bound_review.verdict.value}, not a substantive approval: "
                    f"{bound_review.summary}",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        if bound_review is None:
            hist_note = (
                f" (older review {historical_review.id} shown as historical evidence only)"
                if historical_review is not None
                else ""
            )
            checks.append(
                _pass(
                    "review",
                    "Review requirement satisfied",
                    f"Review not required by policy and none exists for candidate "
                    f"{candidate_sha[:8]}{hist_note}",
                )
            )
        else:
            checks.append(
                _pass(
                    "review",
                    "Review requirement satisfied",
                    f"Review verdict {bound_review.verdict.value} is a "
                    f"substantive approval for candidate {candidate_sha[:8]}",
                )
            )

        # Candidate must fast-forward from the target HEAD.
        try:
            descendant = GitManager.is_ancestor(target_repo, current_head, candidate_sha)
        except Exception as exc:
            checks.append(
                _fail(
                    "fast_forward",
                    "Candidate fast-forwards target",
                    f"Ancestry unreadable: {exc}",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        if not descendant:
            checks.append(
                _fail(
                    "fast_forward",
                    "Candidate fast-forwards target",
                    f"Candidate {candidate_sha[:8]} is not a fast-forward "
                    f"descendant of target {current_head[:8]}",
                )
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        checks.append(
            _pass(
                "fast_forward",
                "Candidate fast-forwards target",
                f"Candidate {candidate_sha[:8]} descends from target "
                f"{current_head[:8]}",
            )
        )

        # Frozen gate-scratch authority must be absent (legacy DISK default)
        # or syntactically valid; present-but-invalid fails closed.
        try:
            frozen_mode = self._frozen_gate_scratch_mode(run)
        except RuntimeError as exc:
            checks.append(
                _fail("gate_scratch", "Gate scratch policy valid", str(exc))
            )
            return AcceptEligibility(run_id=run_id, eligible=False, checks=tuple(checks))
        checks.append(
            _pass(
                "gate_scratch",
                "Gate scratch policy valid",
                f"Frozen gate scratch mode is {frozen_mode.value}",
            )
        )

        # Parity: there is deliberately NO "accepted only once"
        # projection blocker here.  accept_run() enforces no such
        # pre-CAS policy, so a prior run_accepted event must not make
        # the projection ineligible -- the preserved older acceptance
        # policy is authoritative and candidate lifecycle /
        # accepted-state policy belongs to the candidate lifecycle.  Prior acceptance
        # remains visible in the run event stream; it is informational,
        # never a static eligibility blocker.

        return AcceptEligibility(run_id=run_id, eligible=True, checks=tuple(checks))

    def review_required(self, run_id: str) -> bool:
        """Public read-only form of the frozen review requirement."""
        return self._resolve_review_required_from_persisted_run(run_id)

    def _resolve_candidate_review(
        self, run_id: str, candidate_sha: str
    ) -> tuple[ReviewResult | None, ReviewResult | None]:
        """Return ``(bound_review, historical_review)`` for ``candidate_sha``.

        Matches :func:`saberops.candidate_lifecycle.project_candidate_state`:
        only reviews linked to a ``REVIEW`` dispatch for ``candidate_sha``, or a
        carried review recorded for exactly that candidate (ADR-0116), count as
        current review evidence.  Any older/unbound review is returned solely as
        historical context and never qualifies a new candidate.
        """
        dispatches = [
            dispatch
            for dispatch in self.db.get_dispatch_evidence_for_run(run_id)
            if dispatch.stage == DispatchStage.REVIEW
            and dispatch.candidate_sha == candidate_sha
        ]
        bound_associations = {dispatch.association_id for dispatch in dispatches}
        bound_review_ids = {
            dispatch.review_id for dispatch in dispatches if dispatch.review_id
        }
        reviews = self.db.get_reviews_for_run(run_id)
        bound_reviews = [
            review
            for review in reviews
            if review.id in bound_associations or review.id in bound_review_ids
        ]
        if bound_reviews:
            return bound_reviews[-1], None
        # ADR-0116: a refresh that rebuilt the identical reviewed change
        # carries the source passing review to this candidate.
        from saberops.review_carry import carried_review_for

        carried = carried_review_for(self.db, run_id, candidate_sha)
        if carried is not None:
            return carried.review, None
        historical = reviews[-1] if reviews else None
        return None, historical

    def _accepted_payload_for_candidate(
        self, run_id: str, candidate_sha: str
    ) -> dict[str, Any] | None:
        """Return the newest durable acceptance for exactly ``candidate_sha``.

        An acceptance that was explicitly undone no longer describes the
        target, so a later undo must still see the manual re-acceptance as the
        latest owner decision.
        """
        from saberops.auto_accept import ACCEPT_UNDONE_EVENT

        undone_ids = [
            int(event.id)
            for event in self.db.get_events_by_type(run_id, ACCEPT_UNDONE_EVENT)
            if (event.payload or {}).get("candidate_sha") == candidate_sha
        ]
        for event in reversed(self.db.get_events_by_type(run_id, "run_accepted")):
            payload = event.payload
            if not isinstance(payload, dict) or payload.get("candidate_sha") != candidate_sha:
                continue
            if any(undone_id > int(event.id) for undone_id in undone_ids):
                continue
            return payload
        return None

    def candidate_review_evidence(
        self, run_id: str, candidate_sha: str
    ) -> tuple[ReviewResult | None, ReviewResult | None]:
        """Public read-only view of the exact candidate's review evidence.

        Returns ``(bound_review, historical_review)`` with the same matching
        rules acceptance enforces, so a caller that needs stricter evidence
        (for example auto-accept, which always requires a review) never
        re-implements the dispatch association.
        """
        return self._resolve_candidate_review(run_id, candidate_sha)

    def accept_run(
        self,
        run_id: str,
        gate_timeout: float = 300.0,
        *,
        automatic: dict[str, Any] | None = None,
    ) -> AcceptResult:
        """Safely fast-forward integrate a completed candidate run and verify canonical gate.

        Older acceptance policy is preserved: there is no
        "accepted only once" engine precondition here.  Candidate
        lifecycle / accepted-state policy belongs to the candidate lifecycle.

        ``automatic`` is the deterministic auto-accept audit record. When
        present it is embedded in the durable ``run_accepted`` payload, so the
        acceptance and its reason are written atomically and an interrupted
        process cannot leave an unmarked acceptance behind.  It changes no
        acceptance check; the caller is responsible for the mode and evidence
        decision.
        """
        if automatic is not None and not isinstance(automatic, dict):
            raise ValueError("automatic acceptance audit must be an object")
        run = self.db.get_run(run_id)
        if not run:
            raise ValueError(f"Run '{run_id}' not found")

        if _is_internal_team_worker(run):
            raise RuntimeError("Accept the combined parent Work, not an internal team worker.")

        identical_refusal = self._identical_rejection_refusal(run_id)
        if identical_refusal is not None:
            raise RuntimeError(identical_refusal)

        if run.status != RunStatus.COMPLETED:
            raise RuntimeError(
                f"Cannot accept run '{run_id}': status is {run.status.value}, expected COMPLETED"
            )

        attempts = self.db.get_attempts_for_run(run_id)
        final_attempt = _select_final_candidate(attempts)
        if final_attempt is None:
            raise RuntimeError(f"Run '{run_id}' has no successful candidate commit")

        # Fail closed unless this candidate is provably a product of *this*
        # run and *this* objective.  Without it, a candidate from an unrelated
        # run could be integrated as if it satisfied the failed objective.
        try:
            provenance = assert_candidate_provenance(
                run,
                final_attempt,
                lineage_base_sha=_lineage_base_sha(attempts, final_attempt),
                # A failover-legitimate final attempt based at
                # its validated required-base anchor (re-verified live
                # against durable decision evidence) remains provably
                # a candidate of this run.
                extra_authorized_bases=execution_authorized_bases(self.db, run_id),
            )
        except ProvenanceError as exc:
            raise RuntimeError(f"Cannot accept run '{run_id}': {exc}") from exc

        candidate_sha = provenance.candidate_sha
        candidate_branch = final_attempt.branch_name

        # A rejected current candidate must not remain acceptable.  Same
        # shared helper as the eligibility projection above: enforced
        # here before any Git mutation, so direct service/engine
        # acceptance after rejection fails with the target HEAD
        # untouched and no run_accepted event added.
        if find_matching_rejection_event(self.db, run_id, candidate_sha) is not None:
            raise RuntimeError(
                f"Cannot accept run '{run_id}': candidate {candidate_sha[:8]} "
                "was rejected by the owner (candidate_rejected event)."
            )

        # A candidate whose change repeats one the owner rejected for this
        # same job is not a correction (N19, ADR-0124): the same commit, or
        # the same stable patch id, is never acceptable.
        identical_candidate = identical_rejected_candidate(
            self.db, run_id, candidate_sha
        )
        if identical_candidate is not None:
            raise RuntimeError(
                identical_rejection_message(
                    run_id, identical_candidate, candidate_sha=candidate_sha
                )
            )

        # The repository is derived from the run's own persisted identity, never
        # from the UI's currently selected project.
        try:
            target_repo = assert_run_repository(run).resolve()
        except ProvenanceError as exc:
            raise RuntimeError(f"Cannot accept run '{run_id}': {exc}") from exc

        # Target repository must be clean
        if not GitManager.is_clean(target_repo):
            raise RuntimeError(
                f"Target repository '{target_repo}' has uncommitted or untracked changes. "
                "Working tree must be clean before accept."
            )

        # Acceptance is idempotent.  A durable ``run_accepted`` event for this
        # exact candidate is the authoritative proof that the integration
        # already happened; a retry (or a second owner surface) must report
        # that success instead of refusing because the target HEAD now equals
        # the candidate rather than the recorded base.
        accepted_payload = self._accepted_payload_for_candidate(run_id, candidate_sha)
        if accepted_payload is not None:
            final_branch = str(
                accepted_payload.get("final_branch")
                or GitManager.get_current_branch(target_repo)
                or "HEAD"
            )
            return AcceptResult(
                run_id=run_id,
                accepted=True,
                target_repo=str(target_repo),
                final_branch=final_branch,
                final_sha=candidate_sha,
                summary=(
                    f"Candidate commit {candidate_sha[:8]} was already integrated "
                    f"into '{final_branch}' (durable acceptance record)."
                ),
                gate_passed=self._validation_policy(run_id)[0],
            )

        # Acceptance never publishes past a steering note that
        # did not reach a worker.  Same predicate as the read-only checklist, so
        # the projected eligibility and the enforced precondition cannot drift.
        # This runs after the idempotent "already integrated" return: a repeat
        # accept of a durable acceptance reports success, it does not resurrect
        # a note the owner can no longer deliver.
        pending_notes = undelivered_notes_for_run(self.db, run_id)
        if pending_notes:
            raise RuntimeError(
                f"Cannot accept run '{run_id}': "
                + undelivered_note_block_text(pending_notes[0].job_id, pending_notes)
            )

        # Target repository HEAD must match the run's base_commit, unless the
        # candidate is already installed (an interrupted acceptance between
        # the ref CAS and its durable event).  In that case the gate phase
        # below completes the acceptance without moving the ref again.
        current_head = GitManager.get_head_commit(target_repo)
        already_installed = current_head == candidate_sha
        if not already_installed and current_head != run.base_commit:
            raise RuntimeError(
                f"Target repository HEAD ({current_head[:8]}) has moved from recorded base commit "
                f"({run.base_commit[:8]}). Refusing accept."
            )

        # Check candidate branch pointer if ref exists
        branch_commit = GitManager.get_ref_commit(target_repo, candidate_branch)
        if branch_commit is not None and branch_commit != candidate_sha:
            raise RuntimeError(
                f"Candidate branch '{candidate_branch}' points to {branch_commit[:8]}, "
                f"expected candidate commit {candidate_sha[:8]}."
            )

        # The persisted run configuration decides whether a review is required.
        # :meth:`_resolve_review_required_from_persisted_run` consults the
        # frozen decision when present and otherwise the owner's manual
        # switch.  The helper fails closed on malformed persisted decisions
        # and never silently invents a skip.  A required review must exist
        # and be substantive; any present non-substantive verdict
        # remains a hard rejection for legacy safety.
        review_required = self._resolve_review_required_from_persisted_run(run_id)
        bound_review, historical_review = self._resolve_candidate_review(
            run_id, candidate_sha
        )
        if bound_review is None and review_required:
            hist_note = (
                f" (older review {historical_review.id} is historical only and "
                f"does not cover candidate {candidate_sha[:8]})"
                if historical_review is not None
                else ""
            )
            raise RuntimeError(
                f"Cannot accept run '{run_id}': independent review is required "
                f"by the persisted run configuration for candidate {candidate_sha[:8]} "
                f"but no candidate-linked review exists{hist_note}"
            )
        if bound_review is not None and bound_review.verdict not in (
            ReviewVerdict.PASS,
            ReviewVerdict.PASS_WITH_BACKLOG,
        ):
            raise RuntimeError(
                f"Cannot accept run '{run_id}': independent review verdict is "
                f"{bound_review.verdict.value}, not a substantive approval: "
                f"{bound_review.summary}"
            )

        if not GitManager.is_ancestor(target_repo, current_head, candidate_sha):
            raise RuntimeError(
                f"Cannot accept run '{run_id}': candidate {candidate_sha[:8]} "
                f"is not a fast-forward descendant of target {current_head[:8]}"
            )

        # Validate the persisted frozen gate-scratch mode BEFORE the
        # candidate CAS.  The frozen mode is part of the run's
        # authoritative authority; an absent field defaults to DISK
        # (legacy contract) but a PRESENT-but-invalid value MUST fail
        # closed here, before any target HEAD mutation.  Silently
        # repairing a corrupted owner decision would silently weaken
        # what the engine is about to execute.
        frozen_mode = self._frozen_gate_scratch_mode(run)
        gate_enabled = self._validation_policy(run_id)[0]

        # ADR-0010: the post-integration gate may be skipped only for an exact
        # fast-forward to the candidate SHA that holds a passing full-gate
        # receipt for this base, this command and this configuration, less
        # than 24 hours old.  The receipt is re-validated here, at acceptance
        # time; nothing is skipped on a caller's say-so.  Any merge, refresh,
        # changed command/configuration or expired receipt leaves this None
        # and the gate runs as before.
        skip_receipt = (
            find_valid_receipt(self.db, run, candidate_sha=candidate_sha)
            if gate_enabled
            else None
        )

        # ---- PRE-CAS PREPARATION ------------------------------------
        # Everything that can reasonably be resolved WITHOUT mutating the
        # target HEAD happens BEFORE the candidate CAS: the frozen
        # scratch policy above, the durable gate-evidence directory, and
        # the deterministic GateRunner inputs below.  A failure here
        # fails acceptance with target HEAD still at base and zero gate
        # invocations -- no rollback and no partially installed
        # candidate can ever be involved.
        try:
            evidence_dir = self._gate_evidence_dir(target_repo)
        except Exception as exc:
            raise RuntimeError(
                f"Cannot accept run '{run_id}': cannot resolve the durable "
                f"gate evidence directory: {exc}"
            ) from exc
        try:
            # Creating/validating the evidence directory is a project
            # state-dir mutation OUTSIDE the target repository; doing it
            # pre-CAS means an evidence-dir failure can never leave a
            # half-installed candidate behind.
            evidence_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(
                f"Cannot accept run '{run_id}': cannot prepare the durable "
                f"gate evidence directory at {evidence_dir}: {exc}"
            ) from exc
        try:
            candidate_changed_files = tuple(
                GitManager.get_changed_paths_between(
                    target_repo, run.base_commit, candidate_sha
                )
            )
        except Exception:  # noqa: BLE001 - base content comparison still applies
            candidate_changed_files = ()
        try:
            from saberops.plan_runner import lane_touches_for_run

            lane_touches = lane_touches_for_run(self.db, run_id)
        except Exception:  # noqa: BLE001 - scope is evidence, never a block
            lane_touches = ()
        runner = GateRunner()
        runner_request = GateRunnerRequest(
            target_repo=target_repo,
            gate_command=run.gate_command,
            timeout=gate_timeout,
            frozen_gate_scratch_mode=frozen_mode,
            candidate_sha=candidate_sha,
            base_sha=run.base_commit,
            changed_files=candidate_changed_files,
            touches=lane_touches,
            # The CAS below installs exactly ``candidate_sha`` and fails
            # closed if the post-CAS HEAD is anything else, so the
            # expected post-gate SHA is exactly the candidate SHA.
            expected_post_gate_sha=candidate_sha,
            evidence_dir=evidence_dir,
            log_digest_label=f"gate-{run_id}",
        )

        # Integrate through GitManager's expected-old/new-target CAS primitive.
        # A check followed by an ordinary merge would allow another process to
        # advance the target between inspection and mutation.
        #
        # The compare-and-swap below is the ONE branch-ref mutation of
        # acceptance (base -> candidate, expected-old = run.base_commit).
        # Everything after it synchronizes the index/worktree WITHOUT moving
        # the branch ref again, so an external writer that advances the
        # target inside the CAS-to-sync window is never overwritten by a
        # later unconditional ref move: the post-sync HEAD check fails
        # closed instead, preserving the external revision.
        target_branch = GitManager.get_current_branch(target_repo)
        target_ref = f"refs/heads/{target_branch}" if target_branch else "HEAD"
        if already_installed:
            # Recovered acceptance: the ref already points at the candidate, so
            # there is no ref move to repeat.  The gate phase below still runs
            # (or re-validates its receipt) before the durable acceptance.
            new_sha = candidate_sha
        else:
            try:
                GitManager.compare_and_swap_ref(
                    target_repo,
                    target_ref,
                    expected_old_sha=run.base_commit,
                    new_target_sha=candidate_sha,
                )
                GitManager.sync_index_worktree(target_repo)
                new_sha = GitManager.get_head_commit(target_repo)
                if new_sha != candidate_sha:
                    raise GitRefRaceError(
                        "target ref changed after compare-and-swap; the "
                        "externally advanced revision is preserved and "
                        "acceptance fails closed"
                    )
            except GitRefRaceError as exc:
                raise RuntimeError(f"Cannot accept run '{run_id}': target ref race: {exc}") from exc

        # ---- POST-CAS GATE PHASE: ONE centralized failure boundary ---
        # The candidate has been installed by CAS and the HEAD verified.
        # From here, EVERY gate-phase failure -- RAM preflight block,
        # GateRunnerInfrastructureError, unexpected runner exception,
        # malformed command, a runner returning None, gate receipt
        # recording failure, gate failure receipt, receipt/event
        # persistence failure, or post-gate state-resolution failure --
        # flows through exactly ONE boundary that attempts the exact
        # CAS-safe rollback (expected_current_sha == candidate_sha)
        # exactly once.  Event/observability persistence can never
        # become a reason the rollback is skipped.
        # ---- TOTAL POST-CAS FAILURE BOUNDARY -------------------------
        # The ENTIRE gate phase is protected: any ordinary Exception
        # raised anywhere inside `_execute_gate_phase` (including
        # defensive/verification logic after the runner returned) is
        # converted into the same typed failure and reaches the ONE
        # centralized rollback boundary.  By inspection:
        #
        #   candidate CAS-installed
        #     -> entire gate phase protected
        #     -> verified GateReceipt
        #        OR _fail_closed_after_cas(expected_current_sha=candidate_sha)
        #
        # There is no ordinary Exception path around it.  (BaseException,
        # KeyboardInterrupt and SystemExit are deliberately NOT caught.)
        gate_receipt: GateReceipt | None = None
        gate_skip: dict[str, Any] | None = None
        if gate_enabled and skip_receipt is not None:
            gate_skip = receipt_summary(skip_receipt)
            gate_skip["candidate_sha"] = new_sha
            gate_skip["post_gate_candidate_sha"] = new_sha
            gate_skip["post_gate_worktree_clean"] = True
            self.db.record_event(
                run_id,
                "post_integration_gate_skipped",
                payload=dict(gate_skip),
            )
        elif gate_enabled:
            try:
                outcome = self._execute_gate_phase(
                    run_id,
                    runner,
                    runner_request,
                    post_gate_sha_resolver=lambda: (
                        GitManager.get_head_commit(target_repo),
                        GitManager.is_clean(target_repo),
                    ),
                )
            except Exception as exc:
                outcome = _GatePhaseFailure(
                    classification=UNEXPECTED_GATE_FAILURE,
                    unexpected_error=exc,
                )
            if isinstance(outcome, _GatePhaseFailure):
                self._fail_closed_after_cas(
                    run_id,
                    target_repo,
                    run.base_commit,
                    candidate_sha=candidate_sha,
                    gate_command=run.gate_command,
                    failure=outcome,
                )
            gate_receipt = outcome

        else:
            self.db.record_event(run_id, "post_integration_gate_skipped", payload={
                "candidate_sha": new_sha, "reason": "owner-disabled"})

        final_branch = GitManager.get_current_branch(target_repo) or "HEAD"
        if gate_skip is not None:
            gate_summary = (
                f"Post-integration gate '{run.gate_command}' skipped: the exact "
                "candidate SHA holds a passing full-gate receipt for this base "
                "and configuration (ADR-0010)."
            )
        elif gate_enabled:
            gate_summary = f"Post-integration gate '{run.gate_command}' PASSED."
        else:
            gate_summary = "Gate skipped by project policy."
        summary = (
            f"Candidate commit {new_sha[:8]} successfully integrated into '{final_branch}'. "
            + gate_summary
        )

        # H44 (ADR-0102): every acceptance is the one writer of the Git-visible
        # provenance note.  The commit itself was frozen before the gate, so
        # the post-commit facts live under a dedicated notes ref instead.  A
        # failed write never undoes a verified acceptance -- the commit
        # trailer already names job/run/attempt and the store keeps every
        # fact -- but it is recorded in the durable acceptance payload.
        acceptance_at = current_iso_timestamp()
        provenance_note = self._write_acceptance_note(
            run,
            candidate_sha=new_sha,
            attempt=final_attempt,
            provenance=provenance,
            final_branch=final_branch,
            accepted_at=acceptance_at,
            gate_enabled=gate_enabled,
            gate_skip=gate_skip,
            gate_receipt=gate_receipt,
            bound_review=bound_review,
        )

        self.db.record_event(
            run_id,
            "run_accepted",
            payload={
                "candidate_sha": new_sha,
                "final_branch": final_branch,
                "gate_command": run.gate_command,
                "provenance": provenance.as_dict(),
                "gate_receipt": gate_receipt.as_dict() if gate_receipt is not None else None,
                "gate_skipped": not gate_enabled or gate_skip is not None,
                "gate_skip": gate_skip,
                "provenance_note": provenance_note,
                **({"automatic": dict(automatic)} if automatic is not None else {}),
            },
        )

        return AcceptResult(
            run_id=run_id,
            accepted=True,
            target_repo=str(target_repo),
            final_branch=final_branch,
            final_sha=new_sha,
            summary=summary,
            gate_passed=gate_enabled,
        )

    def _write_acceptance_note(
        self,
        run: Run,
        *,
        candidate_sha: str,
        attempt: Attempt,
        provenance: CandidateProvenance,
        final_branch: str,
        accepted_at: str,
        gate_enabled: bool,
        gate_skip: dict[str, Any] | None,
        gate_receipt: GateReceipt | None,
        bound_review: ReviewResult | None,
    ) -> dict[str, Any]:
        """Write (and verify) the acceptance note under :data:`NOTES_REF`.

        Returns the durable outcome recorded in the ``run_accepted`` payload.
        Never raises: acceptance has already installed the candidate through
        the ref CAS and the gate, so a local notes write must not roll it back.
        """
        transcript_path = get_transcript_path(self.db, run.id)
        supervision = self.db.get_supervision(run.id)
        if supervision is not None and supervision.transcript_path:
            transcript_path = Path(supervision.transcript_path)
        if gate_skip is not None:
            gate_label = "passed (full-gate receipt; integration gate skipped)"
        elif gate_enabled:
            gate_label = "passed"
        else:
            gate_label = "skipped (gate disabled by project policy)"
        receipt_digest = (
            gate_receipt.receipt_digest if gate_receipt is not None else None
        )
        if receipt_digest is None and gate_skip is not None:
            skip_digest = gate_skip.get("receipt_digest")
            receipt_digest = str(skip_digest) if skip_digest else None
        findings = (
            len(self.db.get_findings_for_review(bound_review.id))
            if bound_review is not None
            else 0
        )
        text = acceptance_note_text(
            run_id=run.id,
            job_id=run.job_id,
            attempt_id=attempt.id,
            base_sha=provenance.base_sha,
            candidate_sha=candidate_sha,
            provider=attempt.provider,
            model=attempt.model,
            final_branch=final_branch,
            accepted_at=accepted_at,
            gate=gate_label,
            gate_receipt_digest=receipt_digest,
            review_id=bound_review.id if bound_review is not None else None,
            review_verdict=(
                bound_review.verdict.value if bound_review is not None else None
            ),
            finding_count=findings,
            transcript_path=str(transcript_path),
            transcript_present=transcript_path.is_file(),
        )
        try:
            repo = assert_run_repository(run)
            GitManager.add_note(repo, candidate_sha, text, ref=NOTES_REF)
            written = GitManager.show_note(repo, candidate_sha, ref=NOTES_REF)
            if not written:
                raise RuntimeError("note was not readable after it was written")
        except Exception as exc:  # noqa: BLE001 - never undoes a verified acceptance
            return {
                "ref": NOTES_REF,
                "written": False,
                "sha": candidate_sha,
                "error": str(exc)[:500],
            }
        return {"ref": NOTES_REF, "written": True, "sha": candidate_sha, "error": None}
