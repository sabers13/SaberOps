# ADR-0118: The owner can set optional concurrency ceilings that actually apply

- **Status:** Accepted. Implemented in phase 1.1 lane H61.
- **Date:** 2026-11-28
- **Decider:** Saber (owner), 2026-11-28, on the H58 finding that the two
  stored ceilings changed nothing: "setting manual limits was an old mechanism,
  we made it dynamic but it can still be but not as default", then "yes add the
  limits lane" to the firstmate's offer.
- **Related:** [ADR-0007](0007-dynamic-memory-budget.md) (the host-wide memory
  budget this decision keeps as the default), [ADR-0092](0092-test-suite-admits-without-the-host-guard.md),
  [docs/config.md](../config.md), `saberops.config`, `saberops.capacity.scheduler`,
  `saberops.capacity.loop`.

## 1. Context

`WorkflowSettings.max_concurrent_tasks` (canonical value 3) and
`max_worker_sessions_per_project` (canonical value 5) were validated on
construction, recorded in the owner-approved config ledger, and exposed to MCP
as a proposal, but no running code read them. The H58 documentation correction
found this: an owner who set either value changed nothing. The owner's design
is that admission stays dynamic by default (ADR-0007: one host-wide memory
budget); a fixed count is an older mechanism that may still be set, but not as
the default.

## 2. Decision

1. **Both fields are optional, and unset is the default.**
   `max_concurrent_tasks` and `max_worker_sessions_per_project` default to
   `None` in `WorkflowSettings` and in every canonical snapshot. `None` means no
   count ceiling at all, so admission is exactly the memory-based behaviour that
   existed before this lane. A ledger entry that already recorded an integer
   keeps that integer as a set ceiling.
2. **The scheduler enforces a set ceiling on top of the memory budget.**
   `saberops.capacity.loop` reads the active profile's config ledger once per
   tick and passes the two values to the pure scheduler. A job at or past
   `max_concurrent_tasks` (top-level RUNNING jobs, host-wide) or
   `max_worker_sessions_per_project` (RUNNING jobs in the same repository) waits
   before routing with `waiting_reason=CEILING`; its waiting details name the
   ceiling, its limit and the current count. Same-tick starts are simulated, so
   two ready jobs cannot overshoot one ceiling in one tick.
3. **A ceiling only delays a start.** It never refuses, fails or kills a job,
   and lowering or clearing a ceiling never stops work that is already RUNNING.
   A cleared ceiling returns the next dispatch to memory-only admission.
4. **The validation bounds stay.** A set `max_concurrent_tasks` is `1..3`, a set
   `max_worker_sessions_per_project` is `1..5`, and a set task ceiling still must
   fit inside `gate_light_slots_max`. `None` is always valid.
5. **The owner path is the existing approval ledger.** `orch config show`,
   `orch config set NAME=VALUE` and `orch config clear NAME` read and write the
   same proposal/approval ledger (`propose_config_change` then
   `approve_config_proposal`) as the rest of the central config; the CLI records
   the owner's own approval. MCP keeps its proposal-only tool and never applies
   a change, as before.
6. **The effect is visible.** `orch scheduler status` states the effective
   ceilings (or "none (memory-based admission alone)") and what a set ceiling
   does. A corrupt or tampered ledger fails the tick closed with
   `config_unreadable` rather than silently dropping the owner's ceilings.

The gate-slot settings, the retention settings, and the memory budget's own
decision are explicitly out of scope and unchanged.

## 3. Consequences

- An owner who sets a ceiling now sees it applied: the parked job's waiting
  reason is `CEILING` and `orch scheduler status` names the limit. An owner who
  sets nothing gets today's dynamic admission with no count limit.
- The scheduler reads one small JSONL file per tick. A missing ledger is an
  empty history and costs one `stat`-like check; a corrupt one stops dispatch
  instead of quietly ignoring the owner's configuration.
- The two declared values are no longer "stored but inert"; the remaining
  declared-only values are named in the Adoption section of
  [docs/config.md](../config.md).
- Rig coverage (`tests/test_h61_owner_ceilings.py`) drives the real tick and
  ledger for: no ceiling, a waiting second job that starts after the first
  finishes, the per-project ceiling with another project still starting, a
  lowered ceiling that leaves both running jobs in place, a cleared ceiling that
  restores memory-only admission, and the `orch scheduler status` text/JSON.

## 4. References

- Phase 1.1 plan lane H61; the H58 finding in `docs/config.md` "Adoption".
- `src/saberops/config.py` (`WorkflowSettings`, `owner_config_ledger`),
  `src/saberops/capacity/scheduler.py` (`schedule`),
  `src/saberops/capacity/loop.py` (`scheduler_tick`),
  `src/saberops/jobs/models.py` (`WaitingReason.CEILING`),
  `src/saberops/cli.py` (`orch config`, `orch scheduler status`),
  `src/saberops/mcp/tools.py` (ceiling guidance).
- `tests/test_config.py`, `tests/test_scheduler.py`,
  `tests/test_h61_owner_ceilings.py`.
