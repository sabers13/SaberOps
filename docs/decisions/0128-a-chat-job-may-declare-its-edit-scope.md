# ADR-0128: A chat-submitted job may declare its edit scope

- **Status:** Accepted. Implemented in phase 1.1 lane H75.
- **Date:** 2026-11-30
- **Decider:** Saber (owner), phase 1.1 lane H75, from the Antigravity recheck
  ("yes queue the chat-job scope lane after the build": N20).
- **Related:** [ADR-0125](0125-an-out-of-scope-note-is-surfaced.md) (an
  out-of-scope steering note is surfaced), [ADR-0060](0060-gate-protection-on-the-real-paths.md)
  (a lane's `owns` is write-scope evidence, never a lock), ADR-0016 (notes
  arrive at the next attempt boundary), the H37r recheck N20.

## 1. Context

ADR-0125 surfaced a note that asks for work outside a job's declared edit
scope, but the only declaration it read was a plan lane's `owns`. A job
submitted from chat has no lane, so the same conflict still vanished silently:
the owner said "editing only `calc.py`", the rejection note asked for a test in
`tests/test_calc.py`, the worker left the test undone, and nothing told the
owner.

Judging the goal or the note with a model call would make the notice
non-deterministic and unauditable. Parsing goal prose with heuristics would
invent a scope the owner never stated. The engine therefore needs an explicit,
owner-stated declaration, in the form the plan layer already uses.

## 2. Decision

1. **`submit_job` accepts an optional `owns`.** It is a list of
   repository-relative paths normalized by the same
   `gate_scope.normalize_path` a plan lane's `owns` uses, de-duplicated with
   blanks ignored. An unsafe path is a validation error, never an empty scope.
2. **The declaration is frozen on the job.** `owns` is stored on the job row
   (with an in-place column migration for older stores), returned by
   `get_job` and the job payload, and included in the idempotency request
   identity only when non-empty, so a digest stored before the field existed
   still matches.
3. **One declaration read for every consumer.** `lane_touches_for_job` keeps
   returning the active plan revision's lane `owns` for a lane job, and falls
   back to the job's own frozen `owns` when no lane is linked.
   `lane_touches_for_run`, and therefore `record_note_scope_conflict`, the
   reviewer evidence and the acceptance write-scope check, consume it without
   a parallel path.
4. **The CLI carries the same declaration.** `orch job submit --owns PATH`
   (repeatable) passes the same list.
5. **The planner is told when to pass it.** The planning skill and the
   `submit_job` tool description say to pass `owns` when the owner states an
   edit limit. Goal prose is never parsed, no model call decides scope, and the
   engine never widens a declaration on its own.

## 3. Consequences

- A chat job that names its edit limit gets the ADR-0125 notice from a
  rejected, redirected or resumed note, in `get_job`, `orch job get` and the
  next owner action, exactly like a plan lane.
- A chat job that declares nothing behaves exactly as before: no scope
  evidence, no notice, no change to delivery.
- `owns` stays evidence, never a lock: it informs review and the notice, and a
  note or a candidate outside it is still delivered and still inspectable. Only
  the owner can choose to change the declaration, by submitting the work
  again with the wider scope.
- No admission, routing, gate, review, acceptance or publication rule changes.
