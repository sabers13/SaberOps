# ADR-0126: One review session may cover several candidates, with one verdict each

- **Status:** Proposed. Implemented in phase 1.1 lane H70 (design lane R2).
- **Date:** 2026-11-30
- **Decider:** Saber (owner), phase 1.1 plan lane H70. The owner accepted all
  nine recommendations of the grouped-review/merge-queue design on 2026-11-29
  ("all recommended"), including the session limits and the minimum batch of
  three.
- **Related:** [ADR-0008](0008-candidate-bound-acceptance.md) (candidate-bound
  evidence; this record adds a third provenance),
  [ADR-0053](0053-acceptance-clause-review-gate.md),
  [ADR-0055](0055-review-evidence-guarantee.md),
  [ADR-0057](0057-clause-format-retry-and-gate-execution.md),
  [ADR-0065](0065-mandatory-review-and-snapshot.md),
  [ADR-0109](0109-review-refusal-states-its-reason.md),
  [ADR-0116](0116-a-refreshed-identical-change-keeps-its-review.md)
  (`review_carried` shape reused), [ADR-0124](0124-a-rejection-is-never-satisfied-by-the-identical-change.md)
  (a rejected change never carries).

## 1. Context

With parallel lanes, every candidate that lands after the first forces a
refresh, and before ADR-0116 a fresh review as well (ADR-0006, ADR-0015 §13).
Four lanes that share one base and one integration therefore cost four reviewer
calls and, after the first lands, three refreshes. The measured cost of one
refresh in this repository is a full gate, median 762 s, plus a patch
application. Grouping the review removes `N-1` reviewer calls per wave even
before the merge queue exists.

One reviewer reading four diffs is also a real attention risk. The design that
was accepted bounds it with deterministic limits, not prompt wording: four
lanes per session, 40 KB of diff per lane, 160 KB per session and 1500 changed
lines per lane, with an oversized lane reviewed solo.

## 2. Decision

1. **A session covers the candidate-ready lanes that share one base and one
   project, at most four per session**, and reviews the *combined tree* they
   would form. The combined tree is built by the same deterministic stacker the
   batch queue uses: merges in landing order, never resolving a conflict, with
   a fixed identity and timestamp so a recomputation reproduces the same
   commit. A lane that conflicts leaves the session, exactly as it leaves a
   batch.
2. **One verdict and one set of clause answers per lane**, each bound to that
   lane's own candidate commit, plus a cross-lane section whose findings name
   lanes and, when possible, an offender.
3. **Every existing deterministic rule still applies per lane**: evidence
   classes, clause coverage, the single format re-ask, the stricter-outcome-wins
   rule. A lane with an unreadable section is a `BLOCK` for that lane only,
   after one bounded format re-ask that asks only for the missing member lines.
4. **A dispatch row means one model call, and the session records exactly one**
   (`dispatch_evidence`, stage `REVIEW`, `candidate_sha` = session tree SHA). A
   `reviews` row means one verdict over one candidate, and the session records
   one per member. The member-to-verdict binding is a durable
   `review_session_verdict` event in the exact shape of `review_carried`; the
   tenant is the member's own run, so acceptance, the candidate projection and
   auto-accept can read it through the one seam.
5. **`review_binding.candidate_review_binding` reports the third provenance**
   (`session`), consulted only when no dispatched or carried review binds the
   candidate. No existing verdict changes.
6. **Reviewer selection excludes the implementer of any member**, uses the
   strictest member's tier, and applies family exclusion to any member's
   implementer. Lanes whose admission inputs differ (repository, base, gate,
   training flag, required capabilities, reserve override, frozen control-plane
   or routing snapshot) are never grouped: one admission decision must be valid
   for every lane in the session.
7. **Limits are constants, not prose**: 4 lanes, 40 KB of embedded diff per
   lane, 160 KB per session, 1500 changed lines per lane. A lane over a limit is
   reviewed solo through the ordinary per-run path, with a stated reason; the
   rest of the session still runs.
8. **Grouped review is off by default.** The owner setting
   `review_session_max_lanes` defaults to `1`, which reproduces today's
   per-run review exactly (one candidate, one reviewer call). The persisted
   setting lives at `<config>/review-session.json`; the explicit owner verbs are
   `orch batch configure --max-lanes N` and `orch batch review`, never an MCP
   tool. `orch batch review` on a stacked batch uses that batch's combined tree;
   an ad-hoc `--member` set uses a throwaway tree.
9. **A cross-lane finding blocks only a stated offender; without one it blocks
   every lane it names.** An unreadable cross-lane section blocks the batch,
   never the members, and is reported instead of guessed.
10. **Review precedes gate and acceptance, and this module does neither.** It
    never gates, accepts, lands, pushes or writes a batch verdict; the batch
    gate/acceptance lane and the plan integration lane build on the per-member
    bound verdicts.

## 3. Consequences

- `N-1` reviewer calls saved per wave, and the prompt bytes fall with them.
- A bad lane blocks only itself; the reviewer sees the exact combined tree that
  would land.
- The review limit is now a per-session budget as well as a per-lane one; the
  owner accepted sampling the first ten sessions to check attention.
- The grouped and solo per-lane block rates are compared deterministically
  (`orch batch review-value`, at least ten substantive reviews on each side). A
  grouped rate more than ten percentage points below the measured solo baseline
  lowers the effective session cap to 3; too few samples never guess, and the
  owner setting itself is not rewritten.
- The session is one more evidence source in a place that previously had two;
  the one-seam refactor from lane R1 means the predicate is
  still written once.
- Nothing changes for an owner who never sets `review_session_max_lanes` above
  `1` and never runs `orch batch review`.

## 4. What is deliberately not here

- No derived batch verdict, no stack gate, no acceptance, no undo (the batch
  gate/acceptance lane).
- No failure attribution or prefix bisection (its own lane).
- No scheduler hook in this lane; plan-driven batch formation arrives with the
  plan-integration lane (H74), where the scheduler records and stacks a batch
  for a ready wave but still runs no session of its own. Grouping at run time
  remains the explicit owner verb.
- No second review call for a pure integration tree.
- No web acceptance page and no MCP mutation surface.
