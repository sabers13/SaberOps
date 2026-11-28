# ADR-0120: Printed owner commands find the run where it is stored

- **Status:** Accepted. Implemented in phase 1.1 lane H63.
- **Date:** 2026-11-28
- **Decider:** Saber (owner), phase 1.1 plan lane H63, from the H37 recheck on
  2026-11-28 (N14: "`orch accept`/`status` still cannot find resume and reject
  runs").
- **Related:** [ADR-0068](0068-one-recovery-tool.md) (one recovery tool,
  `resume_job`), [ADR-0105](0105-resumed-job-completes-and-scheduler-continues.md)
  (resumed jobs complete), [ADR-0108](0108-owner-reject-with-a-note.md) (the
  reject-with-a-note flow), [ADR-0111](0111-continuation-candidates-are-acceptable.md)
  (a corrected candidate is acceptable).

## 1. Context

A run's ID carries its project segment, and the CLI opened the owning project's
store from that segment.  But a run's store is not decided by its ID alone:
runs dispatched by the scheduler and the successor runs that `resume_job` and
the reject-with-a-note flow start are written to the owner store that holds
their job, while still minting a project-scoped ID.  The command SaberOps
printed for such a run -- `orch wait <run> | orch status <run>` after a resume
or rejection, and `orch accept <run>` for a ready candidate -- therefore looked
in the project store, found nothing, and failed with:

    Run '<run>' not found in <project>/orchestrator.db

The owner had to add `--db` to a command the engine itself printed, which is
the wrong next action.

## 2. Decision

1. **Look the run up where it is stored.**  One shared resolver,
   `saberops.runtime.run_store_path`, returns the store that actually holds the
   run: the project store its ID names when the row is there, otherwise the
   global owner store.  The lookup reads the run row read-only in each
   candidate store; it never trusts the ID's project segment for existence.
2. **Fix the lookup once.**  `orch accept`, `orch status`, `orch wait`,
   `orch report`, `orch review`, `orch resume-job`, `orch reject`, `orch
   cancel`, the report provenance reader and the MCP run-database resolver all
   open the run through that one function (the CLI through `db_for_run`), so
   every printed next-action command follows the same resolution.
3. **Explicit `--db` still wins.**  A detached execution owner handed a
   project `--db` and an explicit owner store is never retargeted; the shared
   lookup runs only when the caller did not name a store.
4. **Fail-closed project state is preserved.**  A project-scoped ID whose
   state directory is missing still raises `ProjectStateUnavailableError`
   instead of silently becoming a legacy run -- unless the global store really
   does hold that run, in which case that row is the answer.  An ID that
   neither store holds resolves to the project store its ID names, so the
   not-found diagnostic still names the right project.

## 3. Consequences

- The run created by `resume_job` and the run created by reject-with-a-note are
  each shown by the exact `orch status` command printed after the resume and
  accepted by the exact `orch accept` command SaberOps prints, with exit 0 and
  no owner-supplied `--db`.
- Ordinary project-local runs keep resolving to their project store, and
  genuine legacy IDs keep resolving to the global store.
- A stale or copied row that exists in both stores resolves to the project
  store (the project-first preference), which is the more specific container.
- Making successful scheduling write runs into their project store would be a
  larger storage change; this ADR deliberately fixes only the reader, because
  the durable run row and its evidence are self-consistent in whichever store
  created them.
