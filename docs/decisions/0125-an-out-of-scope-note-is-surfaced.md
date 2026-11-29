# ADR-0125: An out-of-scope steering note is surfaced, never silently dropped

- **Status:** Accepted. Implemented in phase 1.1 lane H68.
- **Date:** 2026-11-29
- **Decider:** Saber (owner), phase 1.1 lane H68, from the H37r recheck
  ("yes start all three lanes": N20).
- **Related:** [ADR-0016](0016-steering-note-channel.md) (notes arrive at the
  next attempt boundary), [ADR-0060](0060-gate-protection-on-the-real-paths.md)
  (a lane's `owns` is write-scope evidence), [ADR-0068](0068-one-recovery-tool.md)
  (one recovery verb carries a note), the H37r recheck N20.

## 1. Context

The owner rejected a candidate whose lane allowed only `calc.py` and asked for
a test as well. The note reached the continuation worker unchanged, but the
test part was never done: the lane's write scope still allowed only
`calc.py`, the worker left the requested test out, the candidate stayed inside
the declared scope, and nothing told the owner that part of the correction had
been dropped. The rejection looked fully applied.

The engine already holds the one reliable scope signal for a job: the plan
lane's declared `owns`, projected by `lane_touches_for_run`. A note is prose,
so judging whether it asks for out-of-scope work with a model call would make
the notice non-deterministic and unauditable. Notices also must never widen the
scope themselves; only an owner-approved plan revision may do that.

## 2. Decision

1. **Record the conflict when the note is recorded.** `note_job` is the single
   seam every reject, redirect and resume note goes through. After the note row
   is written, `record_note_scope_conflict` compares the repository-relative
   paths the note names against the job's declared `owns` and appends one
   durable `note_scope_conflict` job event. The note body is never rewritten
   and the delivery path is unchanged.
2. **Deterministic path evidence only.** `note_path_mentions` extracts
   path-shaped tokens with a known source suffix (`tests/test_calc.py`,
   `calc.py`) or a directory prefix (`tests/`), skips URLs and absolute paths,
   and skips a sentence that says to leave something alone ("do not", "never",
   "out of scope"). An ordinary job with no declared `owns` has no scope
   evidence, so its notes behave exactly as before.
3. **The owner sees it in the record and in the next action.**
   `job_status_view` carries `scope_notices` for every reader (`get_job`,
   `catch_up`, `tail`, `wait`), `orch job get` prints one `Notice` line per
   conflict, and `owner_action_view`, the shared next-owner-action projection,
   carries the same notices. A catch-up next action includes the notice text
   alongside the action it would otherwise name.
4. **The scope never widens on its own.** The event is evidence, not
   authorization. The lane's `owns` stays exactly as the active plan revision
   declares it; an owner who wants the requested work widens the lane through
   the existing owner-approved plan path, and an owner who does not keeps the
   declaration and accepts that the worker may leave the request undone.

## 3. Consequences

- A note that names an out-of-scope path is still delivered, still corrects the
  work inside the declared scope, and now also states what it could not cover.
- The check is conservative: prose without a recognizable path yields no
  notice, and a negated path is ignored. A missed notice is preferable to a
  false accusation; the record is evidence, never a block.
- No admission, routing, gate, review, acceptance or publication rule changes.
  The declared write scope remains reviewer evidence (ADR-0060), and the owner
  remains the only authority that can widen it.
