"""Carry a passing review across a refresh of the identical change (ADR-0116).

A refresh rebuilds a stale candidate on the current target base and re-runs
the gate.  When the rebuilt change is byte-identical to the reviewed one
(equal ``git patch-id --stable``), the source candidate's passing
candidate-linked review is recorded on the refreshed run as a carried review
that names the source review, both candidate SHAs and the patch id.  The
refreshed run's own gate receipt is still required.

Anything that prevents proving equality - a different patch id, a missing or
non-passing source review, or a review policy that differs - leaves the
ordinary fresh review in place.
"""

from __future__ import annotations

import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from saberops.db import current_iso_timestamp
from saberops.models import ReviewResult, ReviewVerdict

if TYPE_CHECKING:
    from saberops.db import Database
    from saberops.models import Run

#: Durable record of one carried review on the refreshed run.
CARRIED_REVIEW_EVENT = "review_carried"

_APPROVING = (ReviewVerdict.PASS, ReviewVerdict.PASS_WITH_BACKLOG)


@dataclass(frozen=True)
class CarriedReview:
    """One carried review plus the provenance that justifies it."""

    review: ReviewResult
    source_review_id: str
    source_run_id: str
    source_candidate_sha: str
    source_base_sha: str
    candidate_sha: str
    base_sha: str
    patch_id: str


def candidate_patch_id(
    repo: str | Path, base_sha: str, candidate_sha: str
) -> str | None:
    """Return the stable patch id of one candidate's change, or ``None``.

    ``None`` (an empty change or an unreadable diff) never authorizes a carry.
    """
    try:
        patch = subprocess.run(
            ["git", "diff", "--binary", base_sha, candidate_sha, "--"],
            cwd=repo,
            capture_output=True,
            check=True,
        ).stdout
        if not patch.strip():
            return None
        digest = subprocess.run(
            ["git", "patch-id", "--stable"],
            cwd=repo,
            input=patch,
            capture_output=True,
            check=True,
        ).stdout.decode(errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    fields = digest.split()
    return fields[0] if fields else None


def carry_review_for_refresh(
    db: Database,
    *,
    source_run: Run,
    source_candidate_sha: str,
    source_base_sha: str,
    run_id: str,
    candidate_sha: str,
    base_sha: str,
) -> CarriedReview | None:
    """Record the source review on ``run_id`` when the change is identical.

    Returns ``None`` when no carry is proven, so the caller runs the ordinary
    fresh review.  Never raises for a missing or moving source review.
    """
    from saberops.accept import AcceptEngine

    engine = AcceptEngine(db=db)
    if not engine.review_required(source_run.id) or not engine.review_required(run_id):
        return None
    # A rejection is never satisfied by the identical change (N19,
    # ADR-0124).  A rejected source candidate's review never carries, and a
    # refreshed candidate identical to any candidate the owner rejected for
    # the same job never receives a carried review; the ordinary fresh review
    # path applies (and acceptance itself still refuses the identical change).
    from saberops.candidate_lifecycle import (
        find_matching_rejection_event,
        identical_rejected_candidate,
    )

    if find_matching_rejection_event(db, source_run.id, source_candidate_sha) is not None:
        return None
    if identical_rejected_candidate(db, run_id, candidate_sha) is not None:
        return None
    source_review, _historical = engine.candidate_review_evidence(
        source_run.id, source_candidate_sha
    )
    if source_review is None or source_review.verdict not in _APPROVING:
        return None
    patch_id = candidate_patch_id(source_run.target_repo, source_base_sha, source_candidate_sha)
    if patch_id is None:
        return None
    if candidate_patch_id(source_run.target_repo, base_sha, candidate_sha) != patch_id:
        return None

    review_id = f"rev_{uuid.uuid4().hex[:10]}"
    created_at = current_iso_timestamp()
    summary = (
        f"Carried review {source_review.id}: refreshed candidate {candidate_sha[:8]} "
        f"has the identical change (patch-id {patch_id}) to reviewed candidate "
        f"{source_candidate_sha[:8]} on base {source_base_sha[:8]}, re-gated on "
        f"base {base_sha[:8]}."
    )
    details = (
        f"Source review {source_review.id} ({source_review.verdict.value}) on run "
        f"{source_run.id}.\n\n{source_review.summary}"
    )
    db.record_event(
        run_id,
        CARRIED_REVIEW_EVENT,
        payload={
            "review_id": review_id,
            "verdict": source_review.verdict.value,
            "provider": source_review.provider,
            "model": source_review.model,
            "summary": summary,
            "details": details,
            "created_at": created_at,
            "source_review_id": source_review.id,
            "source_run_id": source_run.id,
            "source_candidate_sha": source_candidate_sha,
            "source_base_sha": source_base_sha,
            "candidate_sha": candidate_sha,
            "base_sha": base_sha,
            "patch_id": patch_id,
        },
    )
    return CarriedReview(
        review=ReviewResult(
            id=review_id,
            run_id=run_id,
            provider=source_review.provider,
            model=source_review.model,
            verdict=source_review.verdict,
            summary=summary,
            details=details,
            created_at=created_at,
        ),
        source_review_id=source_review.id,
        source_run_id=source_run.id,
        source_candidate_sha=source_candidate_sha,
        source_base_sha=source_base_sha,
        candidate_sha=candidate_sha,
        base_sha=base_sha,
        patch_id=patch_id,
    )


def carried_reviews(db: Database, run_id: str) -> list[CarriedReview]:
    """Return every readable carried review for ``run_id``, oldest first.

    A malformed record is skipped, never treated as an approval.
    """
    carried: list[CarriedReview] = []
    for event in db.get_events_by_type(run_id, CARRIED_REVIEW_EVENT):
        payload = event.payload if isinstance(event.payload, dict) else {}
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
            carried.append(
                CarriedReview(
                    review=review,
                    source_review_id=str(payload["source_review_id"]),
                    source_run_id=str(payload["source_run_id"]),
                    source_candidate_sha=str(payload["source_candidate_sha"]),
                    source_base_sha=str(payload["source_base_sha"]),
                    candidate_sha=str(payload["candidate_sha"]),
                    base_sha=str(payload["base_sha"]),
                    patch_id=str(payload["patch_id"]),
                )
            )
        except (KeyError, ValueError):
            continue
    return carried


def carried_review_for(
    db: Database, run_id: str, candidate_sha: str
) -> CarriedReview | None:
    """The newest carried review that names exactly ``candidate_sha``."""
    for carried in reversed(carried_reviews(db, run_id)):
        if carried.candidate_sha == candidate_sha:
            return carried
    return None


def carried_review_view(db: Database, run_id: str) -> dict[str, Any] | None:
    """The planner-facing carried-review record, or ``None``."""
    carried = carried_reviews(db, run_id)
    if not carried:
        return None
    latest = carried[-1]
    return {
        "review_id": latest.review.id,
        "carried": True,
        "verdict": latest.review.verdict.value,
        "provider": latest.review.provider,
        "model": latest.review.model,
        "source_review_id": latest.source_review_id,
        "source_run_id": latest.source_run_id,
        "source_candidate_sha": latest.source_candidate_sha,
        "source_base_sha": latest.source_base_sha,
        "candidate_sha": latest.candidate_sha,
        "base_sha": latest.base_sha,
        "patch_id": latest.patch_id,
    }
