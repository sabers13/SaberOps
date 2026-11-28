# Central configuration and audit

Step 013 (`CFG-1`) centralizes the workflow settings that used to live as
scattered implicit constants, and records every change as an owner-approved
decision in an append-only ledger. The implementation is
`saberops.config`; it is standard-library only and deterministic.

## Workflow settings

`WorkflowSettings` (in `saberops.config`) is the centralized **declarative**
policy for workflow settings: it defines the canonical values, their validation
rules, and the frozen snapshot/hash that the audit ledger records. It is the
single declared source of truth for these settings; runtime consumers adopt it
incrementally (the scheduler reads the two optional concurrency ceilings live,
while the gate-slot and retention layers still read their own frozen constants
until a follow-up step imports them from here — see "Adoption" below).

Concurrency is **not** a configured count by default. Admission follows one
host-wide memory budget — gate slots and worker launches are derived from live
memory and reserve before they run ([ADR-0007](decisions/0007-dynamic-memory-budget.md)).
The two `max_*` concurrency fields below are optional owner **upper ceilings**,
never a default, a quota, or a target. Unset (`null`) is the default and means
memory-based admission alone. When the owner sets one, the scheduler applies it
on top of the memory budget: a job past the ceiling waits with a visible
`CEILING` reason, is never refused, and running work is never stopped when a
ceiling is lowered (see "Adoption" and
[ADR-0118](decisions/0118-optional-owner-concurrency-ceilings.md)).

| Setting | Canonical value | Meaning |
| --- | --- | --- |
| `max_concurrent_tasks` | unset | Optional upper ceiling on concurrently active tasks; unset is memory-only admission |
| `max_worker_sessions_per_project` | unset | Optional upper ceiling on worker sessions per project; unset is memory-only admission |
| `gate_heavy_slots` | `1` | Declared heavy gate-slot ceiling; live capacity is dynamic |
| `gate_light_slots_max` | `8` | Declared light gate-slot ceiling `MAX_LIGHT_SLOTS`; live capacity is dynamic |
| `evidence_accepted_retention_days` | `90` | Accepted-run evidence retention |
| `evidence_other_retention_days` | `30` | Other evidence retention |
| `checkpoint_retention_days` | `7` | Checkpoint retention after terminal state |
| `owner_db_vacuum_interval_days` | `7` | Owner DB vacuum cadence |
| `failed_scratch_cap_gib` | `2.0` | Retained failed gate scratch cap |

`WorkflowSettings(...)` validates itself on construction, so an invalid policy
can never be persisted. The rules are fail-closed:

- a set `max_concurrent_tasks` is `1..3` and a set
  `max_worker_sessions_per_project` is `1..5`; either may be unset (`null`).
  These bound the optional ceilings only; they are never utilization targets
  and never the concurrency the runtime applies on its own;
- `gate_heavy_slots >= 1` and, when `max_concurrent_tasks` is set,
  `gate_light_slots_max >= max_concurrent_tasks` (the declared gate-slot budget
  is validated against a declared worker ceiling; live gate capacity is
  dynamic);
- retention windows are positive and `evidence_other_retention_days` never
  exceeds `evidence_accepted_retention_days`;
- `failed_scratch_cap_gib >= 0`.

`as_dict()` renders a versioned snapshot; `from_dict()` rejects unknown keys,
non-integer values and out-of-range values; `frozen_hash()` is the sha256 of the
canonical snapshot. The frozen hash is what makes a decision *compatible*: a
snapshot that no longer hashes to the value recorded next to it fails closed.

## Proposal, approval and the audit ledger

A change is a two-step decision:

1. `propose_config_change(base, changes, rationale=..., proposed_by=...)`
   validates the requested change against the current settings and returns a
   `ConfigProposal` (the base is untouched; nothing is persisted).
2. `approve_config_proposal(proposal, ledger=..., approved_by=..., created_at=...)`
   records the owner approval as an immutable `ConfigDecision`.

The ledger is a JSONL file at
`<project state dir>/config-decisions.jsonl`. Each line is a `ConfigDecision`
whose `decision_id` is the content hash of its body and whose `supersedes` links
it to the decision it replaces. The chain for a `kind` is linear:

- a replayed decision (same id) is refused;
- a second root for a `kind` (a fork) is refused;
- superseding a decision that is not the chain tip is refused;
- a line whose body no longer matches its `decision_id` is refused.

`current_workflow_settings(ledger)` returns the tip's settings, verifying the
frozen hash; with no decision it returns the canonical default.

`record_decision(...)` is the generic entry point for other recorded decisions
(for example standing-rule proposals and owner overrides). Git/storage cleanup
policies go through `record_cleanup_decision(...)`, which validates the policy
shape (`kind` in `git`/`storage`, non-negative `ttl_days`, non-empty `subjects`)
before recording it with `kind="cleanup"`.

## Dynamic gate capacity (D-0076)

The gate-slot and worker counts are derived from live memory at run time, not
pinned constants. `saberops.gate_runner` (product pool) and
`scripts/gate_tools.py` (developer gate) both read `/proc/meminfo`
(`MemAvailable`, `MemTotal`) with an `os.sysconf` fallback.

- Safety floor `2.0 GiB` for the OS/UI/shells; light slot `1.0 GiB`; heavy slot
  `3.0 GiB`.
- Light slots: `max(1, min(MAX_LIGHT_SLOTS, (MemAvailable - 2 GiB) // 1 GiB,
  cpu_cores // 2))`, `MAX_LIGHT_SLOTS = 8`.
- Heavy slots: `1`, doubled to `2` only when `MemTotal >= 32 GiB` and
  `MemAvailable >= 8 GiB` and `cpu_cores >= 12`.
- Workers: `max(1, min(cpu_cores, MemAvailable // 0.6 GiB))`.

Explicit knobs (`SABEROPS_GATE_SLOTS`, `SABEROPS_LANE_SLOTS`,
`SABEROPS_GATE_WORKERS`) remain authoritative. Before a heavy gate starts, a
pre-admission memory guard queues while available RAM is below the floor (default
`5 GiB`, override `SABEROPS_GATE_MIN_AVAILABLE_GB`, disable
`SABEROPS_GATE_MEMORY_GUARD=0`), bounded by `SABEROPS_GATE_SLOT_WAIT`. The heavy
gate drains every potential light index `0..MAX_LIGHT_SLOTS`. A `<index>.json`
whose recorded pid is dead is unlinked immediately and never displayed as a
holder. See [gate.md](gate.md#dynamic-ram-capacity-and-self-healing-slots-d-0076).

## Frozen-hash compatibility

A `ConfigDecision` carries both the settings snapshot (`value`) and its
`frozen_hash`. Reconstruction re-derives the settings from the snapshot and
re-checks the hash, so a hand-edited `config-decisions.jsonl` cannot silently
change an accepted configuration; it raises `ConfigError` instead. Ledger entries
are schema-versioned (`version == 1`); a missing or mismatched `version` is
rejected on read, mirroring `WorkflowSettings.from_dict`.

## Adoption (current state)

The scheduler is the first runtime consumer. `saberops.capacity.loop` reads the
active profile's config ledger once per tick and applies the two optional
concurrency ceilings (H61, [ADR-0118](decisions/0118-optional-owner-concurrency-ceilings.md)):

- `max_concurrent_tasks` caps the number of top-level RUNNING jobs host-wide;
- `max_worker_sessions_per_project` caps RUNNING jobs in one repository.

An unset ceiling is `null` and reads as "no count limit"; the tick behaves
exactly as before. A set ceiling is applied on top of the memory budget, so a
job past it is parked on the QUEUED side with `waiting_reason=CEILING` and its
waiting details name the ceiling, limit and current count. Nothing is refused,
and lowering or clearing a ceiling never stops running work; the next dispatch
after the ceiling clears uses memory-based admission again. A corrupt or
tampered ledger fails the tick closed with `config_unreadable` instead of
silently dropping the owner's ceilings. `orch scheduler status` prints the
effective ceilings and what a set one does; `orch config show|set|clear` is the
owner CLI path for reading and changing them (it records the ordinary
owner-approved proposal/decision in this ledger, and MCP remains proposal-only).

The other declared values still have **no runtime consumer**: the retention
windows are mirrored by `saberops.storage_cleanup`, the retained-scratch cap by
`scripts/gate_tools.py`, the gate-slot settings by the live dynamic gate
capacity in `saberops.gate_runner` / `scripts/gate_tools.py`, and
`MAX_LIGHT_SLOTS` in the same modules. That mirroring remains deliberate until a
follow-up step imports those constants from one module and deletes the
duplicates.
