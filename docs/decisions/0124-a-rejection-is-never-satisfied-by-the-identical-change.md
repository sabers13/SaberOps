# ADR-0124: A rejection is never satisfied by the identical change

- **Status:** Accepted. Implemented in phase 1.1 lane H67.
- **Date:** 2026-11-29
- **Decider:** Saber (owner), phase 1.1 launch brief "yes start all three
  lanes", fixing N19 from the owner's Antigravity re-check of main `d24358e`.
- **Related:** [ADR-0108](0108-owner-reject-with-a-note.md) (reject with a
  note), [ADR-0116](0116-a-refreshed-identical-change-keeps-its-review.md)
  (identical-patch review carry), [ADR-0068](0068-one-recovery-tool.md)
  (rejection note resumes the work), [ADR-0008](0008-candidate-bound-acceptance.md)
  (candidate-bound acceptance), [ADR-0006](0006-stale-candidate-refresh.md)
  (refresh).

## 1. Context

A real owner session on main `d24358e` rejected a reviewed candidate `ddca1ae`
with a note.  The continuation worker made no change at all.  Because a
continuation starts its worktree at the rejected candidate and the engine takes
the worktree HEAD as the candidate when the worker commits nothing, the
successor run recorded `ddca1ae` itself as its candidate, gated it, and had it
reviewed.  SaberOps then offered the identical commit as a new REVIEWED
candidate, and `orch accept` integrated exactly the work the owner had just
rejected.

Rejection authority (ADR-0108) was bound to one run: the AcceptEngine refuses a
`candidate_rejected` event naming the **current run's** candidate.  A successor
run of the same job therefore started with a clean rejection slate, even though
the owner's decision was about the change, not about the run row.

## 2. Decision

1. **Identity is per job, not per run.**  A candidate is identical to a rejected
   one when it belongs to the same job and has the same commit, or a change
   with the same `git patch-id --stable` as the rejected candidate's change
   against its own recorded base.  Both facts are read from durable evidence:
   the job's run chain, its `candidate_rejected` events, and the recorded base
   of each run.  A run without a job record has no rejection scope.
2. **An identical candidate never becomes a candidate.**  The engine checks the
   identity when the candidate commit is determined, before the gate and
   review.  On a match the attempt fails, the run fails with the no-change
   summary, and a durable `candidate_identical_to_rejection` event records the
   candidate, the rejected candidate and run, whether the match was the same
   commit or the same patch id, and the rejection note.  No review is
   dispatched, no gate receipt is produced, and the run never reaches
   `COMPLETED`.
3. **The job reports the no-change outcome and waits for the owner.**  The run
   summary names the identical candidate and the rejected one, quotes the
   rejection note, and tells the owner to resume the job from scratch with a
   corrected note.  The job reconciles to `FAILED`, never to `SUCCEEDED` with
   an acceptable candidate.
   *Amended by lane H78 (2026-11-30):* the summary originally also offered
   "reject again", which never applied: a `FAILED` job is not rejectable
   (ADR-0108 §6), and `from: last_candidate` refuses because the no-change run
   saved no candidate of its own while the rejected candidate's one
   continuation is already spent.  Resuming from scratch is the one recovery
   path, and it is a genuinely fresh attempt: the retry and try-worker paths
   drop the failed run's continuation reference, which had made the supervisor
   hand back the failed continuation itself as the "new" run.  `resume_job`
   refuses (`RESUME_NOT_STARTED`) rather than report a successor equal to the
   failed source run.
4. **Acceptance refuses the identical change anyway.**  The AcceptEngine's
   read-only eligibility checklist and its pre-mutation `accept_run` both
   refuse the identical candidate with the same reason, keyed on the existing
   `candidate_not_rejected` check.  This covers candidates that completed
   before this decision, and any surface that bypasses the engine's own
   candidate-ready guard.  The `run_failed` summary and the durable event make
   the refusal explicit even for a run that stopped as `FAILED`.
5. **ADR-0116's carry applies only to non-rejected changes.**  A rejected
   source candidate's review never carries, and a refreshed candidate identical
   to any rejected candidate of the same job never receives a carried review.
   The ordinary fresh-review path applies instead; the refresh itself refuses
   to republish a rejected change.
6. **A genuine correction is unchanged.**  A different change -- by commit or
   patch id -- follows the ordinary path: gate, independent review, and owner
   or automatic acceptance.  The rejection remains terminal for the rejected
   candidate only.

Out of scope: blocking a job from being resubmitted with the same goal, and any
"unreject" action.  A rejection is a decision about one change; escaping it
requires a different change.

## 3. Owner's words

> yes start all three lanes

(The lane fixes N19 from the owner's summary: "A rejected candidate can come
straight back and be accepted.")

## 4. Consequences

- A no-op correction can no longer launder a rejected candidate into main; the
  job fails visibly with the note and the exact identical candidate.
- The identity rule spans the job's run chain, so continuations, refreshes and
  scratch resumes of the same job all obey one definition.
- A refresh of a rejected candidate now fails instead of producing a second
  REVIEWED candidate for the same change; the source evidence is preserved.
- Evidence (rig, fake workers/reviewers only): reject, no-op continuation, and
  the identical commit is offered as a failed no-change run -- no review
  dispatch, no carried review, `accept` refused with the identical-change
  reason, target HEAD unmoved, job `FAILED`; a genuine correction is still
  reviewable and acceptable; an unrejected identical refresh still carries its
  review (ADR-0116); a refresh of a rejected candidate is refused.
