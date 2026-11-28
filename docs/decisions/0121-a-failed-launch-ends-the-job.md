# ADR-0121: A launch that cannot start ends the job, and its cause is named

- **Status:** Accepted. Implemented in phase 1.1 lane H64.
- **Date:** 2026-11-28
- **Decider:** Saber (owner), phase 1.1 plan lane H64, written from the H37r
  recheck on 2026-11-28 ("yes run all of them": N5).
- **Related:** [ADR-0112](0112-one-bad-run-never-stops-the-scheduler.md) (the
  next tick settles an abandoned launch), [ADR-0110](0110-connect-never-leaves-a-half-installed-setup.md)
  (project-scope connect files), [ADR-0011](0011-bounded-automatic-actions.md)
  (dispatch-window recovery), the H37r recheck N5.

## 1. Context

After `orch connect claude --repo <project> --project`, the generated
`.mcp.json` (and `opencode.json` for OpenCode) are untracked in the target
repository. Every run start refuses a dirty tree
(`orchestrator.run`), so the first job submitted after a project connect could
never start. The dispatch path writes the `PENDING` run row, reserves capacity
and spawns a detached owner; the owner then exited at its own clean-tree gate
before it adopted the run. The scheduler had no cause to settle it with (the
launch exception happened in the child, not in the dispatcher), so the run
stayed `PENDING` and the job `RUNNING` until the owner noticed.

H54/ADR-0112 already terminalizes a `PENDING` run whose execution owner is
provably dead, and it keeps the scheduler alive. It also names the recorded
`run_launch_failed` reason, but only the *dispatch* path recorded one; a child
that died before adoption left only the generic "the launch never produced a
live execution owner". A submit into a tree that cannot start a run was
accepted silently and failed later.

## 2. Decision

1. **A submit that cannot start is refused at submit time.** `submit_job`
   reads `git status --porcelain` once through `GitManager.unclean_entries`
   and raises `DirtyRepositoryError` (a `ValueError`) when the target has
   committed, uncommitted or untracked changes. The message lists up to ten
   entries, the total count, and the fix: commit, stash, or remove them, then
   submit again. Nothing is written: no job row, no run, no capacity. A
   repository whose status cannot be read is not guessed at; the launch path
   reports that cause. The CLI prints the message as-is (exit 2), the MCP tool
   returns it as a tool error, and plan submission wraps it in the lane's
   existing error, so every submit surface explains the same thing.
2. **A detached owner keeps its own launch cause.** When the adopted CLI
   process fails before it adopts the `PENDING` run, `handle_run` records the
   existing `run_launch_failed` event on the run (bounded to 500 characters)
   before releasing ownership. H54's next tick then terminalizes the run and
   fails the job with that real cause plus the owner action, instead of the
   generic fallback. Any other early failure (unreadable policy, invalid
   config) is named the same way. Failures after adoption are untouched: they
   belong to the run's own attempt handling.
3. **A project connect keeps the target tree clean, locally.** `orch connect
   --project` and `orch connect --agents --project` record every
   machine-specific file they generate (the registration file, the project
   skills and subagents, and the timestamped JSON backup) in a managed block
   of the repository's own `.git/info/exclude`. The block is rooted at
   `git rev-parse --show-toplevel`, so a `--project` folder below the root is
   still named correctly, and lines outside the block are never rewritten.
   `disconnect`/`--remove` drop the entries of the files it deleted and keep
   the ones that remain (a disconnect leaves an emptied registration file in
   place). The message states what was recorded and that a deliberate commit
   needs `git add -f <file>`.
   These files pin the absolute `orch` path and profile store bases, so they
   are local runtime configuration rather than shared project configuration;
   hiding them from `git status` matches what they are. `orch connect` never
   commits anything.
4. **Nothing else changes.** The launch still requires a clean tree, the
   clean-tree checks in `orchestrator.run`, the supervised launcher and
   acceptance keep their ports, and a dirty tree is never repaired
   automatically. A tracked registration file that a connect modifies still
   dirties the tree: it is versioned content, so the owner commits it.

## 3. Consequences

- The first job after `orch connect --project` starts on the same tree, with
  no untracked file left behind to block it, and `orch job submit` explains a
  dirty target immediately instead of queueing a job that cannot start.
- A launch that dies in the child now fails exactly that job within one tick
  with the cause the owner can act on ("... has uncommitted or untracked
  changes ..."), rather than a generic launch failure.
- A repository whose local exclude is unwritable still connects and still
  reports the dirty tree at submit: the exclude is convenience, not a safety
  gate.
- Stale exclude entries may remain after an owner deletes a generated file by
  hand; they only hide untracked files of that exact name and never affect a
  tracked file.
- Evidence: `tests/test_h64_launch_failure.py` drives a real Git repository,
  the real durable store and the real scheduler tick: a dirty submit is
  refused with the entries and the fix and queues nothing; a detached
  `handle_run` on a dirty tree leaves the run `PENDING` with the recorded
  cause, and one tick fails the job `LAUNCH_FAILED` with that cause in the
  summary; a project connect and disconnect leave `git status --porcelain`
  empty while an owner's own exclude lines survive.
