# ADR-0117: Rig waits detect a stalled engine by durable progress, not by elapsed host time

- **Status:** Accepted. Implemented in phase 1.1 lane H60.
- **Date:** 2026-11-28
- **Decider:** Saber (owner), 2026-11-28: "yes add both lanes" to the firstmate
  recommendation that the flaky integration tests become deterministic.
- **Related:** [ADR-0092](0092-test-suite-admits-without-the-host-guard.md)
  (whose decision 2 this supersedes in part), [ADR-0007](0007-dynamic-memory-budget.md)
  (the host memory ledger and its pressure freeze), the gate flake policy in
  [docs/gate.md](../gate.md), `tests/lifecycle_rig.py`, `tests/benchmark_rig.py`,
  `tests/benchmark_wave3.py`.

## 1. Context

The full gate on the main PC ran 190 times between 2026-11-19 and 2026-11-28 and
only 53 of those runs passed cleanly. A first-pass failure that passes the serial
rerun still fails the gate unless the node is quarantined, so each flake costs a
whole 15-30 minute gate or a judgement call. The most frequent flaky nodes were
`test_p6_plan_landing.py::test_auto_refresh_rebuilds_in_landing_order_without_accepting`
(30), `test_benchmark_rig.py::test_fake_benchmark_ten_tasks_reach_final_state`
(29), `test_p6_plan_landing.py::test_failed_refresh_is_visible_and_stops_the_queue`
(20), `test_lifecycle_rig.py::test_lifecycle_happy_path_via_scheduler` (17), the
`test_parallel_work.py` trio (8 each; that file was deleted with ADR-0083), then
7-8 each for the benchmark wave-3 drills, the C2B dispatch-window drills, the
worker hermetic-env dispatch, the H3 unlaunchable-gate characterisation and the
E4 job-evidence test. Flaky counts rose from 0-1 per gate to 5-10 per gate under
memory pressure.

ADR-0092 had already replaced the rigs' 10-15 s per-phase budgets with 60 s and
their run waits with 90 s. That did not remove the flakes, because it treated a
symptom: every one of those bounds is a **wall-clock budget for a host**, while
the thing the tests actually need to detect is a **stalled engine**. On this
8 GB, four-core host the same nodes take 2-77 s under the gate's four-worker
load, so a fixed window is only ever "several times the whole test"; under
memory pressure the same phases stretch and the window is consumed.

Auditing the thirteen listed nodes found four kinds of wall-clock window, all of
them in test code:

1. `RigEnvironment.wait_for_run` failed when the *total* time since the call
   exceeded its argument, however much durable progress the run had recorded.
   Every P6, lifecycle, refresh, parallel-jobs and benchmark-rig run ends here.
2. Test-only `RunRequest` per-phase deadlines (`worker_timeout`,
   `gate_timeout`, `review_timeout`). ADR-0092 raised them to 60 s in most
   helpers but missed three call sites in `tests/benchmark_wave3.py` that still
   carried 20 s. A slow host made the *engine* fail (a timed-out worker or
   gate) where the test wanted to detect a *hung* engine.
3. `run_fake_benchmark` failed the ten-task table after 300 s of total elapsed
   time, and `test_benchmark_rig.py` asserted `report.elapsed < 360 s`: both
   measure host speed, not a stall.
4. One 30 s poll for the first attempt's prompt file in E4.

The other listed nodes (the two C2B dispatch-window drills, the public
capability lifecycle, the worker hermetic-env dispatch and the H3
characterisation) contain no wall-clock window at all: they drive injected
clocks or an in-process orchestrator, and their only bound is the suite's
180 s pytest cap. They are re-run evidence, not code to change (§4).

The owner added one more node to this lane: the H56 validator reproduced
`tests/test_gate_engine_execution.py::test_slot_pool_concurrent_small_reservations`
15 times in 400 standalone runs with `EAGAIN` in the memory-ledger reaper. It
is a genuine race in `scripts/gate_tools.py`, not a timing window to widen.
`MemoryLedger.try_acquire_nonblocking` and `MemoryLedger.acquire` created the
holder's `*.lock` file, and only then took its `flock`, both outside the ledger
lock. `_reap_dead_holders_locked` runs under that lock and treats an *unlocked*
`*.lock` as a dead owner, so a concurrent reaper could observe the half-created
holder, take its lock, and unlink it. The live owner then either kept a phantom
lease (the ledger stopped counting it, so a third reservation entered past the
budget) or failed its own `flock` with `EAGAIN`.

GitHub CI also flaked on
`tests/test_session_control.py::test_revision_changes_or_expired_deadline_never_resume_automation[deadline]`
with "Timed out waiting for control transition" and an `IndexError` at
`tests/test_session_control.py:254`. Two independent causes, both real:

* The `[deadline]` case gave the product 0.4 seconds of wall clock to cover a
  whole handshake -- thread start, session registration, a takeover (two
  writes), the first turn's return and the manual hold -- and then expected the
  expiry to happen after that handshake. On a loaded runner the deadline
  expired first, so the session finished `EXPIRED` and the mode never reached
  `MANUAL` ("Timed out waiting for control transition"). The expiry is a
  *transition*, not a duration: `observe_invocation` gained a `clock` seam and
  the test advances that clock after the manual hold exists, so the same
  product path (`remaining <= 0` -> `TIMEOUT`/`EXPIRED`) runs deterministically.
* `read_sessions` treated *any* read failure on a session's control/journal
  evidence as "this session is not there" and dropped the row. Registration
  publishes the metadata JSON before it creates those tables, so a reader
  polling the list in that window saw an empty list -- the `IndexError` at the
  double read in the predicate, and a UI that reported no sessions for a live
  invocation. The listing now retries a busy evidence read (the module's
  existing short-window idiom) and leaves the evidence fields unset on any
  remaining failure, so a session already read is never hidden.

## 2. Decision

1. **A rig wait fails only when the run stops recording durable progress.**
   `RigEnvironment.wait_for_run(run_id, *, timeout=RIG_STALL_SECONDS)` —
   `tests/lifecycle_rig.py` sets `RIG_STALL_SECONDS = 90.0` — resets its clock
   on every new durable event id, every status change, and every wake byte
   (the FIFO byte `Database.record_event` writes). A run that is slow but
   progressing is never failed. The failure text names the last status and the
   last event id, and the wait **cancels the run before raising**, so a test
   that caught a genuinely stuck engine does not leave a detached execution
   owner behind.
2. **Success-path rig helpers carry no test-only per-phase deadlines.** The
   product's own bounds apply (worker 1200 s, gate 300 s, review 1200 s) and
   the progress wait in (1) is the stall detector, so a host-speed deadline can
   no longer convert host load into an engine failure. This replaces the 20 s
   budgets in `tests/benchmark_wave3.py` (`_run_lane_for_real`, the advisor
   drill's tuned dispatch spec) and the 60 s budgets in
   `tests/test_p6_plan_landing.py`, `tests/test_e4_job_evidence.py`,
   `tests/test_c4_parallel_jobs.py`, `tests/test_e6_refresh.py` and
   `tests/test_p3_plan_state.py`. A refresh inherits the source run's config, so
   the P6 refresh path loses the same deadlines.
3. **The ten-task benchmark table fails on a stall, not on elapsed time.** Its
   drive loop samples the whole table's durable progress (job state, waiting
   reason, current run, attempts, checks, reviews) once a second and fails only
   after 300 s with no change; `test_benchmark_rig.py` no longer asserts a
   total-elapsed budget and keeps the measured time in the printed table.
4. **Drill thresholds and the suite's own cap stay.** The phase-1
   visible-state (`DRILL_LIMIT_SECONDS`) and C2 recovery thresholds, the
   180 s pytest cap, the gate's FAIL/FLAKY_PASS policy, `tests/quarantine.txt`
   and the SQLite write budget are unchanged. No test is skipped, quarantined or
   deleted, and no timeout was raised to make a test pass: the changes replace
   host-speed windows with condition waits, and the only new number
   (`RIG_STALL_SECONDS = 90`) is one shared stall detector that every rig wait
   now uses instead of scattered 30/60/90/120 s budgets.
5. **A holder record is created atomically with its lock.** `MemoryLedger`
   gained `_open_holder_lock`, which creates the holder's `*.lock` file and
   takes its exclusive `flock` inside `_locked()`; `acquire` and
   `try_acquire_nonblocking` both use it. A holder is therefore never observable
   unlocked, so the reaper cannot reap a live holder and the owner's own lock
   cannot fail with `EAGAIN`. `tests/test_gate_engine_execution.py` gains
   `test_concurrent_grants_are_never_reaped_as_dead`, which holds eight
   simultaneous grants while the reaper scans and asserts every granted lease
   stays visible, with no exception escaping a thread (it fails on the pre-fix
   code in every run and passes after).
6. **A session already read is never hidden by its evidence, and the manual
   deadline is driven.** `read_sessions` lists a session from its metadata and
   log and then enriches it best-effort (`_enrich_session`): a busy evidence
   read is retried, and any remaining failure leaves the evidence fields unset
   instead of dropping the row, because registration publishes the metadata
   before it creates the control/journal tables. `observe_invocation` gained a
   keyword-only `clock` (default `time.monotonic`) for the original
   invocation's deadline; the `[deadline]` case of
   `test_revision_changes_or_expired_deadline_never_resume_automation` advances
   that clock after the manual hold exists instead of giving a multi-step
   handshake 0.4 s of wall clock. New test:
   `test_a_session_stays_listed_while_its_evidence_tables_do_not_exist_yet`
   (fails on the pre-fix listing, passes after).

## 3. Consequences

- A loaded or memory-pressured host can no longer fail a run whose engine keeps
  recording progress; the tests fail only when the engine is quiet. A genuinely
  hung worker, gate or reviewer is still caught, at the same 90 s, with a named
  message instead of an opaque pytest timeout, and the run is cancelled rather
  than orphaned.
- The harness still cannot survive a host that is stopped for longer than the
  stall window (the gate's pressure freeze is bounded at 300 s by
  `DEFAULT_MAX_FREEZE_SECONDS`, and a frozen process records no progress). That
  boundary belongs to the gate's memory budget (H35), is reported as
  `freezes`/`rerun_count` in the gate history, and is not something a test can
  observe about itself.
- A slow-but-progressing run no longer terminates early, so a test that catches
  a hang now spends up to `RIG_STALL_SECONDS` before failing rather than 20-60 s;
  the cancel keeps that cost from leaking into the host.
- Evidence for this change: twenty consecutive repeated runs of every listed
  node under the gate's xdist load, plus the full gate, recorded in the lane's
  commit body. C2B, public-capabilities, hermetic-env and H3 runs are recorded
  there as unchanged-code repeats. The memory-ledger race was additionally
  driven at 400 iterations of a two-holder/one-denied loop: 14 failures in the
  150 pre-fix iterations (`BlockingIOError` and budget under-count) and 0 in
  400 post-fix iterations. The session-list race was driven at 20 rounds of the
  exact registration window (`data/so-h60/repro_session_list.py` outside the
  tree): 20 empty listings before the fix and 0 after.

## 4. References

- Phase 1.1 plan lane H60; the firstmate recommendation of 2026-11-28 in the
  SaberOps gate history (190 full gates, 2026-11-19..28).
- `tests/lifecycle_rig.py` (`RIG_STALL_SECONDS`, `wait_for_run`),
  `tests/benchmark_rig.py` (`run_fake_benchmark`),
  `tests/benchmark_wave3.py` (`_run_lane_for_real`, `run_advisor_drill`),
  `tests/test_p6_plan_landing.py`, `tests/test_e4_job_evidence.py`,
  `tests/test_c4_parallel_jobs.py`, `tests/test_e6_refresh.py`,
  `tests/test_p3_plan_state.py`, `tests/test_benchmark_rig.py`,
  `scripts/gate_tools.py` (`_open_holder_lock`),
  `tests/test_gate_engine_execution.py`
  (`test_concurrent_grants_are_never_reaped_as_dead`),
  `src/saberops/agent_sessions.py` (`_enrich_session`, `observe_invocation`'s
  `clock`), `tests/test_session_control.py`.
- `tests/conftest.py`, [docs/gate.md](../gate.md) "Test policies".
