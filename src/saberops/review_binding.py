"""One seam deciding which review evidence is bound to a candidate.

Acceptance, the candidate-lifecycle projection and auto-accept all need the
same answer to one question: *which review, if any, covers exactly this
candidate commit?*  Historically the predicate was written twice --
``AcceptEngine._resolve_candidate_review`` and
``candidate_lifecycle.project_candidate_state`` -- and the copies agree today.
A third evidence source (a grouped review session) would make that drift a
live risk, so this module is the single implementation they delegate to.

Three provenances can bind a review to a candidate:

``dispatch``
    A ``dispatch_evidence`` row at stage ``REVIEW`` stamped with this exact
    ``candidate_sha``; the review is linked through ``association_id`` or
    ``review_id`` (ADR-0008).
``carried``
    A ``review_carried`` event naming this exact candidate after a refresh
    rebuilt the identical change (ADR-0116).  A rejected change never carries.
``session``
    A ``review_session_verdict`` event naming this exact candidate, written by
    a grouped review session (ADR-0126).  The session tree is what the reviewer
    read; the verdict is still bound to the member's own candidate commit.

The module is read-only.  It writes no event, review or dispatch row, and it
never treats an unbound older review as approval: an older review is returned
only as ``historical_review`` for explanation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from saberops.models import DispatchStage, ReviewResult

if TYPE_CHECKING:
    from saberops.db import Database

#: How a review came to bind the candidate it covers.
ReviewProvenance = Literal["dispatch", "carried", "session"]


@dataclass(frozen=True)
class BoundReview:
    """One review bound to a candidate, with the evidence that binds it.

    ``source_ids`` names the durable rows that establish the binding, in
    provenance-specific order:

    * ``dispatch``: the ``dispatch_evidence`` row id(s) linking the review to
      the candidate SHA.
    * ``carried``: ``(source_review_id, source_run_id)`` from the
      ``review_carried`` event.
    * ``session``: ``(session_id, dispatch_evidence_id)`` from the
      ``review_session_verdict`` event (ADR-0126).
    """

    review: ReviewResult
    provenance: ReviewProvenance
    source_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class CandidateReviewBinding:
    """Every review bound to one candidate, plus the unbound review history.

    ``bound_reviews`` keeps the durable review order, so ``latest_bound`` is
    the newest review that covers the candidate -- the same choice acceptance
    has always made.  ``in_flight_associations`` lists ``REVIEW`` dispatch
    association ids for this candidate with no completed review row yet, which
    is what the projection reports as ``IN_REVIEW``.  ``historical_review`` is
    the newest unbound review and is only set when nothing is bound.
    """

    run_id: str
    candidate_sha: str
    bound_reviews: tuple[BoundReview, ...] = ()
    in_flight_associations: tuple[str, ...] = ()
    historical_review: ReviewResult | None = None

    @property
    def latest_bound(self) -> BoundReview | None:
        """The newest review bound to the candidate, or ``None``."""
        return self.bound_reviews[-1] if self.bound_reviews else None


def candidate_review_binding(
    db: Database, run_id: str, candidate_sha: str
) -> CandidateReviewBinding:
    """Return every review bound to exactly ``candidate_sha`` for ``run_id``.

    Dispatch-bound reviews are preferred over a carried one, exactly as
    acceptance has always resolved them; a carried review is consulted only
    when no dispatched review is bound.  Anything else is historical context
    and never covers the candidate.
    """
    dispatches = [
        dispatch
        for dispatch in db.get_dispatch_evidence_for_run(run_id)
        if dispatch.stage == DispatchStage.REVIEW
        and dispatch.candidate_sha == candidate_sha
    ]
    bound_associations = {dispatch.association_id for dispatch in dispatches}
    bound_review_ids = {
        dispatch.review_id for dispatch in dispatches if dispatch.review_id
    }
    reviews = db.get_reviews_for_run(run_id)
    bound: list[BoundReview] = []
    for review in reviews:
        if review.id not in bound_associations and review.id not in bound_review_ids:
            continue
        sources = tuple(
            dispatch.id
            for dispatch in dispatches
            if review.id == dispatch.association_id or review.id == dispatch.review_id
        )
        bound.append(
            BoundReview(review=review, provenance="dispatch", source_ids=sources)
        )
    if not bound:
        # ADR-0116: a refresh that rebuilt the identical reviewed change
        # carries the source passing review to this candidate.  A rejected
        # change never carries (review_carry refuses it).
        from saberops.review_carry import carried_review_for

        carried = carried_review_for(db, run_id, candidate_sha)
        if carried is not None:
            bound.append(
                BoundReview(
                    review=carried.review,
                    provenance="carried",
                    source_ids=(carried.source_review_id, carried.source_run_id),
                )
            )
    if not bound:
        # ADR-0126: one grouped review session returns one verdict per lane,
        # bound to that lane's own candidate commit by a durable event.  It is
        # consulted only when no dispatched or carried review binds the
        # candidate, so it can never outrank stronger provenance.
        from saberops.review_session import session_review_for

        session_verdict = session_review_for(db, run_id, candidate_sha)
        if session_verdict is not None:
            bound.append(
                BoundReview(
                    review=session_verdict.review,
                    provenance="session",
                    source_ids=(
                        session_verdict.session_id,
                        session_verdict.dispatch_evidence_id,
                    ),
                )
            )
    completed_ids = {item.review.id for item in bound}
    in_flight = tuple(
        sorted(
            dispatch.association_id
            for dispatch in dispatches
            if dispatch.association_id not in completed_ids
            and (dispatch.review_id is None or dispatch.review_id not in completed_ids)
        )
    )
    historical = reviews[-1] if reviews and not bound else None
    return CandidateReviewBinding(
        run_id=run_id,
        candidate_sha=candidate_sha,
        bound_reviews=tuple(bound),
        in_flight_associations=in_flight,
        historical_review=historical,
    )


def bound_review(
    db: Database, run_id: str, candidate_sha: str
) -> BoundReview | None:
    """The newest review bound to exactly ``candidate_sha``, or ``None``."""
    return candidate_review_binding(db, run_id, candidate_sha).latest_bound
