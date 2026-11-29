# ADR-0116: A refreshed candidate with the identical change keeps its review

- **Status:** Accepted. Implemented in phase 1.1 lane H59.
- **Date:** 2026-11-28
- **Decider:** Saber (owner), phase 1.1 plan lane H59, on firstmate's
  recommendation from the test-and-gate review. The owner chose to add both
  recommended lanes (H59 and H60).
- **Related:** [ADR-0008](0008-candidate-bound-acceptance.md) rule 4 (amended
  here), [ADR-0006](0006-stale-candidate-refresh.md) (refresh),
  [ADR-0010](0010-receipt-bound-gate-skip.md) (gate receipts),
  [ADR-0015](0015-plan-files-and-rendered-plan-state.md) (plan landing).

## 1. Context

With parallel lanes, every candidate that lands after the first must be
refreshed onto the new target base (manually, or by plan auto-refresh under
ADR-0006/ADR-0015). ADR-0008 rule 4 then required a fresh independent review
even when the refreshed change was identical to the reviewed one. Four parallel
lanes cost three extra model reviews against the owner's plan quota, while the
gate already re-ran on the refreshed commit and catches behavioural
interactions.

The trade-off stated with the recommendation, and accepted: a design clash
between two lanes that both pass the tests will no longer get a second review.
The gate re-run, the receipt requirement, and the reviewer's view of the
combined candidate at acceptance remain unchanged.

## 2. Decision

1. **An identical refreshed change keeps its review.** When a refresh produces
   a candidate whose change against its new base has the same
   `git patch-id --stable` as the source candidate's change against its base,
   the source candidate's passing candidate-linked review is carried to the
   refreshed candidate. A change that cannot be read, an empty change, or a
   different patch id never carries.
2. **The carried review is a durable record that names its source.** The
   refreshed run records a `review_carried` event carrying the new review id,
   the source review id, both candidates and both bases, the patch id and the
   verdict. Acceptance, the candidate projection, the run report, `get_job` and
   `catch_up` read that record and show it as carried. No review row or dispatch
   row is fabricated: no reviewer model call happened for the refreshed run.
3. **The refreshed commit still runs its own gate and needs its own receipt.**
   Carrying a review never skips the refreshed gate, its check row, or the
   ADR-0010 receipt rules. The acceptance fast-forward, target-base and
   compare-and-swap checks are unchanged.
4. **The carried review qualifies exactly where a fresh one would.** It counts
   for owner acceptance and for `away`/`critical-only` auto-acceptance, because
   both paths read the same candidate-linked review seam.
5. **Anything short of proven identity gets a fresh review, as today.** A
   different patch id (including a conflict-resolved candidate), a missing or
   non-passing source review, and a review policy that does not require review
   on both runs all leave the ordinary fresh review in place.

Out of scope, as the plan states: a merge queue or batched gate, skipping the
refreshed gate, and changing review routing.

## 3. Owner's words

> yes add both lanes

## 4. Consequences

- Four parallel lanes no longer cost three duplicate model reviews when the
  refreshed changes are identical; the source reviewer's judgment is reused and
  attributed.
- The evidence still says who reviewed which change and why it applies to the
  refreshed commit, instead of implying a review of the new run.
- A design clash between two lanes that both pass their own tests no longer gets
  a second reviewer pass; the refreshed gate and the owner's acceptance remain
  the safeguards.
- Evidence: `tests/test_completion_delivery.py` proves an identical refreshed
  change is accepted with the carried review and no new review dispatch; a
  refreshed
  change whose patch id differs (a commit hook changes the candidate) gets a
  fresh review and a fresh REVIEW dispatch; a source with no review gets a fresh
  review; the refreshed run still holds its own gate check; and the run report
  and candidate projection show the review as carried.
