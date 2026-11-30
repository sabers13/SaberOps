# Development gate workflow

Workers run `bash scripts/lane-check.sh --base REF [--also PATH_OR_NODE ...]
[--out FILE]`. It prints committed and local changed files, checks the whole
repository with ruff and strict mypy, runs the local size budget
(`scripts/size_budget.py --check`, under a second), and runs the tests selected
by `scripts/select_tests.py` plus explicit targets. `scripts/gate-affected.sh`
is the same runner with the same selector, so a diff always selects the same
tests in both entry points. Tests marked `pytest.mark.slow` are excluded from the
per-change selection (the full gate still runs them); an all-slow selection is
a clean pytest skip, not a selector failure. Deleted test files and stale map
node IDs are omitted. Zero targets skips pytest, while lint and types still run.
This evidence makes a lane provisional; it does not certify integration.

Integration in the owner's manual workflow is one deterministic step: the
integration checkout merges the lanes and runs **one** `bash scripts/gate-full.sh
[--result-dir DIR]`. The engine's reviewed-lane batch path (`orch batch accept`,
ADR-0127) is the automated equivalent: it stacks the reviewed candidates into
one combined commit and runs one stack gate through the same runner. Neither
path pushes. The full gate holds a shared slot during lint, types, the
pytest pass, reruns and cleanup. There is **one** pytest pass: the whole suite
runs in parallel with bounded xdist worksteal (`SABEROPS_GATE_WORKERS`, default
derived from live RAM as `max(1, min(cores, MemAvailable // 0.6 GiB))`, D-0076);
the separate serial tier was removed (`D-0061`). Every failure identified in
JUnit is rerun once serially without xdist (`-p no:xdist`) and only those node
IDs, which is what `FLAKY_PASS` evaluates. No tests are excluded by quarantine.
Each gate child tree is wrapped in a transient `systemd-run --user --scope`
(`MemoryHigh=6G`, `MemoryMax=8G`) when available, so a gate cannot drive the
host out of memory or take down the interactive session; set
`SABEROPS_GATE_CGROUP=0` to disable the wrapper. The engine-run history line
records `kind` (`G1|G2|G3|main-gate|manual`), `producer` (`engine` for
authoritative engine runs) and `profile` alongside the existing fields.
`outcome.json` additionally records `kind`, `producer`, `profile`, `checks_ok`
and `selected`.

On failures, run:

```bash
python scripts/attribute_failures.py --base REF \
  --lane G-001=orch/G-001 --lane FIX=orch/I-003-fix-1@<fork> \
  --head HEAD --glue \
  --failed /path/to/result/failed.txt --junit /path/to/result/full.xml \
  --gate-log /path/to/gate.txt --out /path/to/failures.md
```

Attribution imports the coverage selector with its static fallback, evaluates each
lane's exact tree in a private temporary clone, and never executes pytest. Signals
are selection, a changed file in the traceback, and ownership of the test file.
Two or more signals from one lane means high confidence; one means low confidence;
multiple lanes means interaction; no signals means unattributed. A lane may be
passed as `NAME=BRANCH@FORK`: changed files and test selection are then computed
from `FORK..BRANCH` instead of `base..BRANCH`. `FORK` must be an ancestor of
`BRANCH`, otherwise the command exits 2 naming the lane. `--head REF` (default
`HEAD`) is the integration head being attributed. With `--glue`, a pseudo-lane
named `GLUE` covers integration commits in `base..head` reachable from no lane tip
(`git rev-list <base>..<head> --not <lane tips>`). Its changed files are the union
of `git diff-tree` per commit (`--cc` for merges, so clean merges contribute only
conflict resolutions). GLUE signals are traceback and owns-test only; it has no
selects signal and no test selection is computed for it. GLUE buckets like any
lane: alone it is `GLUE (high|low confidence)`, with another lane it is
interaction. Lint/type diagnostics are parsed by gate-log sections: a section starts
at a `+ ` command echo and only `ruff check` or `mypy` sections are scanned
(`path.py:<line>: error:` for mypy; concise and `--> path.py:l:c` forms for ruff).
Pytest traceback lines are never lint/type entries. A log with no ruff/mypy
sections yields no lint/type entries plus a `## notes` line. Lint/type entries are
assigned by changed file, with GLUE taking part as a lane. Route a single-lane failure to its existing worker
session; interaction, unattributed, closed-session or second-attempt failures go to
a Fixer. Infrastructure problems require environment repair, not product edits.

## Size budget (local only)

Both wrappers run `python scripts/size_budget.py --check` before ruff. It counts
first-party logic lines in `src/`, `tests/` and `scripts/`: a file's strings,
docstrings and comments are blanked, and the remaining non-blank lines count.
It also counts suppression comment directives (`# noqa`, `# type: ignore`,
`# pragma: no cover`, and the like). Comments have no limit. The numbers are
recorded in `scripts/size_budget.json`; growth past a recorded number fails the
gate until the budget is updated with a one-line reason
(`python scripts/size_budget.py --write --reason "..."`). The check takes well
under a second and runs only locally, not in hosted CI. Both files are protected
gate definitions.

## Outcomes and evidence

The final line is `GATE OUTCOME: WORD` or `LANE CHECK OUTCOME: WORD`, with a reason
when applicable. The preceding line reports test/failure/flaky counts and wall time.

| Outcome | Exit | Meaning |
| --- | --- | --- |
| PASS | 0 | Checks and initial tests passed |
| FLAKY_PASS | 0 | Every first-pass failure passed once serially and is quarantined |
| FAIL | 1 | Tests, code collection, lint/types, or unquarantined flakes failed |
| TIMEOUT | 1 | Wall budget or a still-failing test timeout |
| INFRA | 3 | DISK_LOW, SLOT_WAIT_TIMEOUT, ENOSPC, PYTEST_INTERNAL, INTERRUPTED |
| FAIL (SELECTED_BUT_ZERO_RAN) | 5 | Nonempty selection ran no tests |

Code collection errors (for example ImportError) are FAIL. Pytest exit 3 or
INTERNALERROR is PYTEST_INTERNAL. ENOSPC anywhere in pytest output takes precedence.
Infrastructure failures are never rerun automatically.

Full-gate results contain `full.xml` (all passes and rerun), individual pass XML/logs,
`failed.txt`, `flaky.txt`, and `outcome.json` (counts, wall time, HEAD SHA, peak scratch
size and largest test directories). They are copied to the git common directory's
`saberops-gate-last/` before cleanup. An explicit result directory survives cleanup;
the default lives inside private scratch and is available in the copied evidence.

## Gate tamper protection (GT-1)

A candidate must never be able to change the gate that judges it. The engine
therefore loads the **gate definitions from the base SHA** and compares them with
the candidate tree before any gate command runs; a difference blocks the gate
fail-closed as an owner question instead of producing a verdict.

The protected definitions are:

| Kind | Paths |
| --- | --- |
| Gate scripts / tooling | everything under `scripts/` (the named set: `gate-full.sh`, `gate-ui-fast.sh`, `gate-affected.sh`, `gate_tools.py`, `build_test_map.py`, `select_tests.py`, `test_hygiene.py`, `size_budget.py` and `size_budget.json`, plus the G1 runner `lane-check.sh`, `gate_lib.sh` and any future gate helper) |
| Test infrastructure | every `conftest.py`, at the repository root, in `tests/` and in any subdirectory |
| Gate configuration | `pyproject.toml` (`[tool.pytest.ini_options]`, `[tool.ruff]`, `[tool.mypy]`; the whole file is protected because the dev-dependency pins choose the tools the gate runs); every config file that overrides it for pytest, ruff or mypy -- `pytest.ini`, `.pytest.ini`, `tox.ini`, `setup.cfg`, `ruff.toml`, `.ruff.toml`, `mypy.ini`, `.mypy.ini`, and a nested `pyproject.toml`, in any directory; and every workflow under `.github/workflows/` |

A candidate that adds a **check-weakening directive** -- `# noqa`,
`# type: ignore`, another lint disable, a `pytest.mark.skip`/`xfail`,
`pytest.skip(`, `unittest.skip` or `expectedFailure` -- to an added Python line
is the same owner question, even when no definition file changed. The block lists
every directive it found (`path: line [kind]`) and the reason code is
`GATE_WEAKENING_DIRECTIVE_ADDED`. This is a line scan of the candidate diff, so a
string literal that merely contains directive-shaped text can appear; the owner
sees the exact line and decides. Removing an existing suppression is not a
directive (only added lines count).

Mechanism (`saberops.gate_scope`, `saberops.gate_runner`):

- `check_gate_protection(changed_paths, touches, added_lines=...)` is the pure
  path check over the candidate diff, next to the existing write-scope and
  retirement checks; `scan_weakening_directives(added_lines)` lists the added
  suppression and skip lines.
- `load_base_gate_definitions(repo, base)` reads the definitions from the git
  object store at `base` (`git ls-tree` + `git show`), never from the candidate.
- `verify_gate_definitions(repo, base, changed_paths=..., touches=...)` compares
  those base bytes with the candidate working tree, including committed branch
  changes, uncommitted edits and untracked files (`git status --untracked-files=all`),
  so an added or deleted `conftest.py` counts as well. Byte-identical definitions
  *are* the base definitions, so a gate that runs is a base-trusted gate. It also
  scans `git diff base` for added directives.
- The real job check (`_run_configured_gate`) and acceptance (`GateRunner`) both
  run `verify_gate_definitions` before their command. The job check returns a
  failed check whose stderr carries `GATE_PROTECTION_BLOCKED:
  GATE_PROTECTED_PATH_MUTATED: <paths>` (or `GATE_WEAKENING_DIRECTIVE_ADDED`) and
  the owner question; acceptance raises `GateProtectionBlockedError`, rolls the
  target back and records the same question. A successful acceptance receipt
  records the verdict under `gate_protection` (tampered paths, per-path digests,
  added directives and the base SHA).
- `touches` is **evidence, not authorization**: a lane that declares a protected
  path in its `Touches` is still blocked; the declaration is recorded in
  `declared_paths` and named in the owner question.

Owner escalation workflow:

1. The block raises an owner question: accept the definition or directive change
   into the base SHA and re-run the gate against the new base, or reject the change.
2. An accepted definition change reaches the base SHA through the normal owner
   merge; the next gate then loads the new definition from that new base. A lane
   cannot self-authorize the edit by declaring it, by weakening a test, or by
   editing the runner that produced its evidence.
3. INFRA conditions while reading the base (an unresolvable `base`, an unreadable
   object) fail closed as `outcome: BLOCKED` with
   `GATE_PROTECTION_BLOCKED: GATE_BASE_UNVERIFIABLE: <detail>`; the engine cannot
   show that the candidate's definitions are the base definitions, so no verdict
   is produced.

A gate request that declares neither a `base` nor `changed_files` has no candidate
diff to protect and records no protection verdict (`gate_protection` absent); real
G1/G2/G3 runs always declare one.

## Resource knobs

| Variable | Default | Effect |
| --- | --- | --- |
| SABEROPS_GATE_TMP | `${TMPDIR:-/tmp}/saberops-gate-$USER` | Owned scratch root |
| SABEROPS_GATE_MIN_FREE_GB | 10 | Minimum free GiB; 10% filesystem floor also applies |
| SABEROPS_GATE_KEEP_FAILED_GB | 2 | Total retained failed scratch cap in GiB |
| SABEROPS_GATE_KEEP | unset | `1` bypasses exit cleanup |
| SABEROPS_GATE_SLOTS | dynamic | Concurrent full gates in this repository's git common directory (heavy slots) |
| SABEROPS_LANE_SLOTS | dynamic | Concurrent lane/fix checks holding light slots |
| SABEROPS_GATE_SLOT_WAIT | 3600 | Slot wait deadline in seconds |
| SABEROPS_GATE_WORKERS | dynamic | xdist worker count: `max(1, min(cores, MemAvailable // 0.6 GiB))` |
| SABEROPS_LANE_WORKERS | 2 | xdist worker count for lane/fix checks with >1 target |
| SABEROPS_GATE_CGROUP | unset | `0`/`off` disables the `systemd-run` memory scope |
| SABEROPS_GATE_MEMORY_GUARD | unset | `0`/`off` disables the heavy-gate RAM pre-admission guard |
| SABEROPS_GATE_MIN_AVAILABLE_GB | 5 | Heavy-gate guard floor in GiB (2 GiB safety + 3 GiB heavy) |
| SABEROPS_GATE_KIND | derived | History `kind`: `G1`/`G2`/`G3`/`main-gate`/`manual` |
| SABEROPS_GATE_PRODUCER | developer | Evidence producer; the engine sets `engine` |
| SABEROPS_GATE_PROFILE | derived | Gate profile: `fast`/`acceptance`/`full` |
| SABEROPS_GATE_EXTERNAL_SLOT | unset | `1` = caller already holds host-gates slots |
| SABEROPS_GATE_NO_HISTORY | unset | `1` = the engine writes the single history line |
| SABEROPS_LANE_TIMEOUT | 1200 | Whole lane pytest budget in seconds |
| SABEROPS_MAP_WORKERS | dynamic | xdist worker count for `build_test_map.py` |
| MYPY_CACHE_DIR | `<git-common-dir>/saberops-mypy-cache` | Shared incremental type cache |

A slot uses an OS flock, automatically released when its owner dies. The heavy pool
(`saberops-gate-slots`, `SABEROPS_GATE_SLOTS`, dynamic default 1) is exclusive: a
full gate holds the heavy slot and then drains **every potential** light index
`0..MAX_LIGHT_SLOTS` (`MAX_LIGHT_SLOTS = 8`), holding them for the whole
run. The light pool (`saberops-gate-light-slots`, `SABEROPS_LANE_SLOTS`, dynamic
default, must be >= 1) is for lane checks (G1) and fix checks (G2). A lane first
waits while a full gate holds the heavy slot, then acquires one light slot and
holds it for the whole run (lint, types, tests). Waiting prints `waiting for
full-gate slot:`, `waiting for lane slot:`, or `waiting for running lane
checks:` with holder pid, worktree and start time immediately and once per
minute; exceeding `SABEROPS_GATE_SLOT_WAIT` is `INFRA SLOT_WAIT_TIMEOUT`. Because
the full gate always takes heavy before light and a lane never waits for heavy
while holding light, new lanes queue behind a draining full gate and the order
cannot deadlock. Lane checks run in parallel with bounded workers
(`SABEROPS_LANE_WORKERS`, default 2) whenever more than one target is selected; a
single target stays in one process. The engine holds the same heavy/light slots
for its own G1/G2/G3 runs and passes `SABEROPS_GATE_EXTERNAL_SLOT=1` to the child
so the child never re-acquires (which would self-deadlock). The engine also passes
`SABEROPS_GATE_NO_HISTORY=1` and appends the single authoritative history line
itself.

### Dynamic RAM capacity and self-healing slots (D-0076)

Slot counts and the worker cap are derived from live memory instead of being
pinned. Both the product pool (`saberops.gate_runner`) and the developer gate
(`scripts/gate_tools.py`) read `/proc/meminfo` (`MemAvailable`, `MemTotal`) and
fall back to `os.sysconf` when it is missing; no extra dependency is added.

- Safety floor `2.0 GiB` is reserved for the OS, editor/UI and shells.
- Light slot cost `1.0 GiB`; heavy slot cost `3.0 GiB`.
- Light slots: `max(1, min(MAX_LIGHT_SLOTS, (MemAvailable - 2 GiB) // 1 GiB,
  cpu_cores // 2))`.
- Heavy slots: `1`, or `2` when `MemTotal >= 32 GiB` **and** `MemAvailable >=
  8 GiB` **and** `cpu_cores >= 12`.
- Worker auto-scaling: `max(1, min(cpu_cores, MemAvailable // 0.6 GiB))`.

Explicit knobs (`SABEROPS_GATE_SLOTS`, `SABEROPS_LANE_SLOTS`,
`SABEROPS_GATE_WORKERS`) stay authoritative; a malformed value still fails closed
as `INFRA SLOT_WAIT_TIMEOUT`. Before a heavy gate starts, the pre-admission
memory guard soft-queues while available RAM is below the floor (default
`5 GiB = 2 GiB safety + 3 GiB heavy`, override with
`SABEROPS_GATE_MIN_AVAILABLE_GB`), bounded by `SABEROPS_GATE_SLOT_WAIT`, so the
host queues instead of crashing into OOM; unreadable memory never blocks a gate.
A recorded `<index>.json` whose pid is dead is unlinked immediately and is never
shown in a wait notice (`os.kill(pid, 0)`), so a process that died or was
interrupted cannot leave a phantom "waiting for ..." holder behind.

A step with no learned sample whose cold-start guess exceeds the current budget
is not left waiting forever (ADR-0115). It runs once, alone, under a hard
`MemoryMax` equal to the remaining budget, and its measured `memory.peak`
becomes the learned size. If that first run is killed at the cap, the gate
records the refusal and reports `INFRA MEMORY_REFUSED` with the cap and
measurement; later attempts at the same or a tighter budget refuse immediately
instead of waiting. Steps that already have a sample, and hosts without a usable
memory scope, keep the normal wait.

### Wave consolidation test-map policy

Rebuilding the coverage map runs the whole suite under coverage (~10 minutes)
while holding the exclusive heavy slot. In a multi-lane wave, intermediate lane
gates run `scripts/build_test_map.py --reuse-if-current` (a no-op once the map
covers HEAD) and the map is rebuilt once at the consolidation barrier with
`--wave-barrier`; concurrent landings therefore stop serializing on redundant
map builds. `--wave-barrier` alone is the historical always-rebuild behaviour.

Each run creates `<worktree>-<UTC timestamp>-<pid>/owner.json`, and each pytest pass
owns a separate basetemp under it. Startup sweeps owned runs with dead pids or age over
24 hours and legacy `/tmp/pytest-of-$USER/pytest-*` directories older than 24 hours,
logging paths and sizes. Free space is checked on both scratch and repo filesystems:
`max(minimum GiB, 10% of total filesystem size)`. The exit report includes scratch
size, sampled peak size and ten largest test directories at peak. PASS, FLAKY_PASS
and INFRA scratch is deleted; failures keep at most the newest failed run per
worktree, dropping oldest runs until the total cap is met. A single oversized failed
run may therefore be dropped. SIGINT/TERM/HUP stops the child process group and
reports INTERRUPTED. SIGKILL leaves an owned orphan for the next sweep.

## Test policies

`pytest-timeout` enforces 180 seconds per test. Longer timeouts need a measured
reason next to an explicit `@pytest.mark.timeout(N)`. Markers `serial` and `slow`
are registered and strict marker validation is enabled. The timing/process-control
module `test_session_control.py` keeps its `serial` marker as documentation, but
there is no serial tier: it runs in the single
bounded parallel pass and, if they flake, are rerun once serially with just their
node IDs (a still-flaky unquarantined test fails the full gate). Additional
marks require evidence; no test logic is changed. Plain pytest retains only failed
tmp_path directories, with a retention count of one.

`tests/quarantine.txt` contains exact node IDs, one per line; blank lines and comments
are ignored. The initial file is empty. Only owner-approved entries belong there.
A serially passing unquarantined flake still fails the full gate and is listed in
`flaky.txt` and the reason. Do not auto-add flakes or weaken tests to make a gate pass.

The lifecycle rig's waits are stall detectors, not host-speed budgets
(ADR-0117). `RigEnvironment.wait_for_run` fails only when the run stops
recording durable progress (a new event, a status change or a wake byte) for
`RIG_STALL_SECONDS` and cancels the run before raising; success-path rig
helpers carry no test-only per-phase deadlines, so the product's own worker,
gate and review bounds apply. The ten-task benchmark loop samples the whole
table's durable progress and fails only on a stall. A host that is stopped
longer than the stall window (the gate's pressure freeze) is the gate budget's
boundary, not a test's, and stays visible as `freezes`/`rerun_count` in the
gate history.

## Test hygiene report

After a full-gate PASS and a map rebuild, run the read-only
`python scripts/test_hygiene.py [--repo PATH] [--map DIR] [--junit PATH]
[--base REF] [--out PATH] [--json PATH]`, which executes no tests and imports
no `src` module (AST and file reads only), writing only `--out`/`--json`
(markdown to stdout when `--out` is absent). Exit 0 means a report was
produced (candidates are not errors); exit 2 means unusable input (a path
that was given but is unreadable). Point `--junit` at a full-gate
`result/full.xml` and `--base` at the previous wave base.

When the map's build commit is not the `--repo` HEAD, the header says
`map is stale (<map sha> vs <head sha>)` (or `no coverage map` when there is
no map) and the coverage-based sections B and C are skipped; the others still
run. The report lists candidates only, never deletions: (A) top-level
`def`/`class` symbols in `src/saberops/**` referenced only from tests (with a
dynamic-dispatch false-positive caveat), (B) `--junit` node ids covering no
`src` lines, grouped by file (`script test` marks files loading `scripts/`
modules; the map table holds only tests that executed `src` code, so without
`--junit` B prints a needs-junit line with the unmatched count instead), (C)
identical-coverage groups spanning at least two test files (same-file
parametrizations counted, not listed), (D) task-named test files
(`TASK_NAMED_RE` in the script), (E) the slowest 20 tests from `--junit`
times, and (F) with `--base`, new tests whose docstring has no `Covers:` line.
The footer records that the report lists candidates only: the tool never
retires or deletes a test.

## Local trial measurement (2026-10-12)

On this eight-core machine, the exact `54878ce` snapshot's old gate took 496.37 s
(855 passed, one session-control race failed), with 132,638,719 bytes of sampled
pytest scratch. The hardened gate took 225.03 s (875 passed, no flakes), with
5,241,732 bytes of sampled private scratch. Its tiers ran 836 tests in parallel
and 39 serially. Sampling was every 0.5 s; these are observations, not a bound on
future run sizes or durations. The old snapshot's complete duration list and both
runs' disk-heavy directory lists are in the G-002 orchestration evidence.
