# ADR-0127: Reviewed lanes land as one batch, gated and accepted once

- **Status:** Accepted. Implemented in phase 1.1 lanes R4 (H72), R5 (H73) and
  R6 (H74); amends [ADR-0008](0008-candidate-bound-acceptance.md) rule 2.
- **Date:** 2026-11-29
- **Decider:** Saber (owner). Answer to the grouped-review and merge-queue
  design: "all recommended"; implementation authorized by the later
  "go build it after H67 lands".
- **Related:** [ADR-0006](0006-stale-candidate-refresh.md) (refresh),
  [ADR-0007](0007-dynamic-memory-budget.md) (memory ledger),
  [ADR-0008](0008-candidate-bound-acceptance.md) (candidate-bound review),
  [ADR-0009](0009-gate-and-test-policy.md) (gate and test policy),
  [ADR-0010](0010-receipt-bound-gate-skip.md) (receipt-bound gate skip),
  [ADR-0011](0011-bounded-automatic-actions.md) (bounded automatic actions),
  [ADR-0015](0015-plan-files-and-rendered-plan-state.md) (plan landing),
  [ADR-0116](0116-a-refreshed-identical-change-keeps-its-review.md) (carried
  review), [ADR-0124](0124-a-rejection-is-never-satisfied-by-the-identical-change.md)
  (a rejected change never returns).

## 1. Context

Acceptance is per lane and moves the target, so every sibling candidate becomes
stale the moment one lands ([ADR-0006](0006-stale-candidate-refresh.md)). A wave
of `N` lanes that all reach candidate-ready therefore pays `N` candidate gates
and, today, `N-1` refresh gates. Each refresh is a patch application, a full
gate, a scheduler tick boundary, and a failure mode that can stop the plan's
landing queue. A four-lane wave pays three extra full gates; the measured median
passing full gate in this repository is about 763 s.

Nothing in the engine ever checks the assembled result, although the owner's
parallel-work contract already says a pure integration merge of reviewed work is
not separately reviewed, and `docs/gate.md` already describes an integration
gate with per-lane failure attribution. The expensive part is the repeated
gate, not the repeated review call.

The owner asked whether one reviewer could cover four ready lanes, and how the
merge would work. The design report answered: yes for review, but the real cost
is the gate; stack the reviewed lanes into one combined candidate, gate that
tree once, and land it with one compare-and-swap. The owner accepted all nine
recommended decisions on 2026-11-29.

## 2. Decision

1. **A batch is a durable record of ordered reviewed candidates.** It names one
   project, one target branch, one base, the ordered members
   `(lane_id, job_id, run_id, candidate_sha)`, the combined commit, the gate
   receipt, the review evidence and a status. One queue is per project; a batch
   may carry an optional `plan_id`. `MIN_BATCH = 3`, so a two-lane wave keeps
   today's per-lane path. A batch is formed by the explicit `orch batch create`
   verb or, from lane R6 (H74), by the plan scheduler after dispatch: a wave of
   at least three candidate-ready lanes on one base is recorded and stacked
   once per project, under the same pause and planning-session rules as
   auto-refresh, and appears in `STATE.md` as
   `batch <id> (L1,L2,L4) - stacked, awaiting owner`. Formation runs no gate,
   reviews nothing and accepts nothing; grouped review stays off
   (`review_session_max_lanes` default 1).
2. **Stacking never resolves a conflict.** Members are merged one at a time in
   landing order with `git merge --no-ff` semantics onto the base, with a fixed
   identity and timestamp so a recomputed stack reproduces the recorded SHA. A
   conflicting member leaves the batch with the paths git named; the remaining
   members still stack. The combined commit is a fast-forward descendant of the
   base and every member candidate is its ancestor. Gate protection runs over
   the union of the stacked changes before the branch moves; a member that
   edited a protected definition blocks the batch as an owner question.
3. **The batch is a real run, so acceptance is the existing acceptance.** The
   combined commit is one `runs` row with one successful attempt whose candidate
   is that commit. The run freezes review as required (the owner's per-run
   `--no-review` switch is not reachable from the batch) and carries the
   project's gate command and project provenance. `AcceptEngine.accept_run` then
   keeps its checklist, target-base check, one compare-and-swap, rollback
   boundary, idempotent `already_installed` recovery and provenance note. The
   batch is not a second acceptance path.
4. **One stack gate, one receipt, one CAS.** The stack gate runs before the CAS
   on a temporary worktree at exactly the combined commit, through the same
   `GateRunner` acceptance uses. Its passing result is recorded as the ADR-0010
   receipt for the batch base, combined SHA, gate command and configuration, so
   acceptance installs the combined commit with one compare-and-swap and skips
   its duplicate post-integration gate. A failing stack gate records its
   evidence and leaves the target at the batch base; no member is accepted and
   no CAS happened. The target branch is never moved by stacking or gating.
5. **The batch verdict is derived, never a second reviewer call.** Acceptance
   needs review evidence bound to the exact combined commit. The batch verdict
   is the deterministic conjunction of every stacked member's candidate-linked
   review — a `REVIEW` dispatch, a carried review under
   [ADR-0116](0116-a-refreshed-identical-change-keeps-its-review.md), or a
   grouped session's per-lane verdict when that lane exists. It is recorded once
   as a `review_session_batch` event and a `reviews` row bound to the combined
   SHA, with `derived: true` and the member review ids. A `dispatch_evidence`
   row still means exactly one model call happened, so the derivation writes no
   dispatch row. The conjunction can only preserve an approval the members
   already earned; it never turns a non-approval into one. A member without a
   substantive bound review, a rejected candidate (including an identical
   rejected change, [ADR-0124](0124-a-rejection-is-never-satisfied-by-the-identical-change.md)),
   an undelivered steering note, a stale base or a changed final candidate
   blocks the batch before the gate.
6. **Acceptance is one owner action for the set.** After the batch run's
   acceptance is durable, one `run_accepted` event is written on each member run
   with `via_batch`, its own `candidate_sha` and the batch's combined SHA, so
   lanes and dependants turn accepted exactly when the target moves. The batch
   records one acceptance and one receipt digest. `orch batch reject` abandons a
   batch without touching the target or any candidate; every member stays
   candidate-ready.
7. **Undo is whole-batch only.** `orch batch undo` (and `orch accept --undo` on
   the combined run) compare-and-swaps the target back to the batch base, records
   `accept_undone` on the batch run and on every landed member, and marks the
   batch undone. A member cannot be removed from the middle of a landed history;
   `orch accept --undo` on a member refuses with the batch named. A later manual
   acceptance of a member is allowed and wins again.
8. **The per-lane ceiling still applies to any automatic acceptance.** This lane
   adds no scheduler auto-accept path. When automatic batch acceptance is added,
   every member must independently satisfy ADR-0008 §4 (same modes, grant,
   checks) and the batch must additionally hold the derived verdict and the
   stack gate receipt. A gated batch reserves the target only against scheduler
   auto-accept; a manual acceptance always wins and invalidates the waiting
   batch instead of being queued behind it.
9. **A failed stack gate is attributed before any lane is blamed** (lane R5,
   design report §5). An `INFRA` or `TIMEOUT` outcome is retried exactly once,
   is never attributed and is never bisected. A plain `FAIL` first runs the
   repository's static `scripts/attribute_failures.py` evidence; exactly one
   high-confidence member lane with no interaction, glue or unattributed
   section is decisive, marks that member `GATE_SUSPECT` and runs no second
   gate. Otherwise prefix bisection gates `base+L1..Lk` within a hard
   `ceil(log2 N)` extra-gate budget: a one-member failing prefix (or a failing
   single-lane probe) is dropped, while a longer minimal failing prefix is an
   interaction reported to the owner with no drops. A missing gate log is no
   evidence, so nothing is attributed. A dropped member needs a new batch:
   changing membership changes the combined commit, and this ADR does not
   re-purpose the existing batch run for a different candidate.

Out of scope, per the design report: an external merge-queue service, forge
APIs, push, PR, conflict resolution, rebase or octopus landings, per-lane undo
inside a batch, a new scheduler loop, web acceptance pages, pairing or
cross-project batches, and batched implementation (one worker per lane stays
untouched). Grouped review sessions stay an explicit owner verb. Plan-driven
formation hooks the existing tick (lane R6, H74) but still runs no gate, review
or accept of its own.

## 3. Owner's words

> wouldnt be more effecient if we run review for each run instead of each lane
> for example on this having one reviewer on all 4, how would merge would work

> all recommended

> go build it after H67 lands

## 4. Consequences

- A four-lane wave moves the target once and pays one stack gate instead of three
  refresh gates (about 25 minutes of measured full-gate wall clock) and one
  batch acceptance instead of four CAS acceptances. A two-lane wave is unchanged.
- The reviewer calls are not multiplied: the derived verdict is the members' own
  reviews interpreted deterministically, and no dispatch row is fabricated. The
  combined tree is still gate-verified as a whole.
- A bad or rejected lane blocks only itself in the sense that it cannot join the
  batch; because it has no per-lane review of the combined tree, the batch fails
  closed before the gate rather than landing a lane the owner rejected. After a
  failed gate, R5 attribution names at most one lane from static evidence or a
  bounded prefix bisection and marks it `GATE_SUSPECT`; it never guesses an
  interaction and never attributes an infrastructure or timeout result.
- A landed batch is less granularly reversible by design: `orch accept --undo`
  on one member refuses, and the whole batch is undone together. Every member
  candidate branch and its evidence stay intact.
- `run_is_accepted` now treats an `accept_undone` newer than the candidate's
  acceptance as un-accepted, so a whole-batch undo is visible to lane and
  dependency projections rather than only to the target branch.
- Evidence: `tests/test_completion_delivery.py` proves a three-lane batch derives
  a review with no dispatch and lands with one stack gate, one CAS, the
  receipt-bound gate skip and one `run_accepted` per member; a failing stack gate
  leaves every member and the batch unaccepted at the base; an already-installed
  combined commit resumes through `already_installed` and finishes the member
  records; a member without a bound review blocks, a carried review satisfies the
  member, and a rejected member blocks; whole-batch undo restores the base, marks
  every member undone and a per-member undo refuses; and the
  `orch batch list|show|accept|reject|undo` surface drives the same records.
  R5 adds evidence in `tests/test_completion_delivery.py`: a decisive static
  result drops one `GATE_SUSPECT` lane with no second gate, an `INFRA` result is
  retried once and never attributed or dropped, a pairwise failure is reported
  with no drops, and bisection can still name a single offender.
