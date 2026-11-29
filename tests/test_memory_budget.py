"""Hermetic tests for A8 host-wide dynamic memory budget across every heavy step."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from saberops._gate_tools import gate_tools as gt
from saberops.capacity.loop import ensure_scheduler_running, scheduler_alive, stop_scheduler
from saberops.config import RunConfig
from saberops.db import Database
from saberops.gate_runner import (
    _DEFAULT_SAFETY_FLOOR_BYTES,
    GateRunner,
    GateRunnerRequest,
    _tmpfs_mount_for,
)
from saberops.jobs.service import submit_job
from saberops.models import GateScratchMode
from saberops.orchestrator import _run_configured_gate
from saberops.verification_snapshot import fixed_snapshot, source_tree

# H29: this module asserts the host memory guard itself, so conftest's
# default (off for ordinary tests) does not apply here.
pytestmark = pytest.mark.memory_guard


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.check_output(["git", "init", "-q", "-b", "main"], cwd=path)
    subprocess.check_output(["git", "config", "user.email", "t@example.invalid"], cwd=path)
    subprocess.check_output(["git", "config", "user.name", "T"], cwd=path)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.check_output(["git", "add", "-A"], cwd=path)
    subprocess.check_output(["git", "commit", "-qm", "init"], cwd=path)
    return path


def test_heavy_step_waits_when_predicted_peak_exceeds_budget_and_starts_when_freed(
    tmp_path: Path,
) -> None:
    """Heavy step queues while predicted peak > budget and runs once memory frees."""
    reserve = 3 * gt.GB
    cold_start = 3 * gt.GB
    avail = reserve + 1 * gt.GB
    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        reserve_bytes=reserve,
        cold_start_peak_bytes=cold_start,
        available_memory_fn=lambda: avail,
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    # A step that already has a measured sample waits for its budget; only a
    # step with no sample probes once (H57/ADR-0115 covers that path).
    ledger.record_peak("full", "full", cold_start)
    entered = threading.Event()
    done = threading.Event()
    seen_grant: dict[str, int] = {}

    def run_heavy() -> None:
        def invoke(
            cmd: list[str], env: dict[str, str], grant: int, _workers: int
        ) -> tuple[int, bool, bool, int]:
            seen_grant["grant"] = grant
            entered.set()
            return 0, False, False, 0

        _, stats = gt.run_with_lease(
            ledger=ledger,
            step="full",
            size_bucket="full",
            invoke=invoke,
            cmd=["true"],
            wait=5.0,
            scope_prefix_fn=lambda _g, _u, _m: [],
        )
        seen_grant["wait_calls_ok"] = 1 if stats.wait_seconds >= 0.1 else 0
        done.set()

    t = threading.Thread(target=run_heavy)
    t.start()
    time.sleep(0.25)
    assert not entered.is_set()
    # Free desktop/other RAM so budget covers predicted peak.
    avail = reserve + 4 * gt.GB
    assert done.wait(timeout=5.0)
    t.join(timeout=5.0)
    assert entered.is_set()
    assert seen_grant["grant"] == cold_start
    assert seen_grant["wait_calls_ok"] == 1


def test_small_steps_run_side_by_side_while_heavy_waits(tmp_path: Path) -> None:
    """Multiple small steps run concurrently under budget while heavy waits."""
    reserve = 3 * gt.GB
    avail = reserve + 1 * gt.GB
    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        reserve_bytes=reserve,
        cold_start_peak_bytes=3 * gt.GB,
        available_memory_fn=lambda: avail,
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    ledger.record_peak("affected", "small", 400 * gt.MIB, workers=1)
    ledger.record_peak("full", "full", 3 * gt.GB, workers=4)

    heavy_started = threading.Event()
    heavy_done = threading.Event()

    def heavy_worker() -> None:
        with ledger.acquire("full", "full", wait=5.0):
            heavy_started.set()
        heavy_done.set()

    ht = threading.Thread(target=heavy_worker)
    ht.start()
    time.sleep(0.2)
    assert not heavy_started.is_set()

    # 400 MiB + 400 MiB = 800 MiB <= 1 GiB -> both small steps run simultaneously.
    both_inside = threading.Barrier(2, timeout=5.0)
    completed: list[int] = []

    def small_worker(idx: int) -> None:
        with ledger.acquire("affected", "small", wait=2.0) as lease:
            assert lease.grant_bytes == 400 * gt.MIB
            both_inside.wait()
            completed.append(idx)

    s1 = threading.Thread(target=small_worker, args=(1,))
    s2 = threading.Thread(target=small_worker, args=(2,))
    s1.start()
    s2.start()
    s1.join(timeout=5.0)
    s2.join(timeout=5.0)
    assert sorted(completed) == [1, 2]
    assert not heavy_started.is_set()

    avail = reserve + 4 * gt.GB
    assert heavy_done.wait(timeout=5.0)
    ht.join(timeout=5.0)


def test_pytest_workers_follow_grant_bounds(tmp_path: Path) -> None:
    """pytest workers scale with grant // learned per-worker peak, clamped 1..cores."""
    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        cold_start_per_worker_bytes=600 * gt.MIB,
        cpu_cores_fn=lambda: 6,
    )
    # Record a 4-worker run that peaked at 2000 MiB => per-worker = 500 MiB.
    ledger.record_peak("full", "full", 2000 * gt.MIB, workers=4)
    assert ledger.predict_per_worker_peak("full", "full") == 500 * gt.MIB
    assert ledger.workers_for_grant(2000 * gt.MIB, "full", "full") == 4
    assert ledger.workers_for_grant(1000 * gt.MIB, "full", "full") == 2
    assert ledger.workers_for_grant(250 * gt.MIB, "full", "full") == 1
    assert ledger.workers_for_grant(10_000 * gt.MIB, "full", "full") == 6


def test_rising_pressure_freezes_newest_gate_and_resumes_on_clear(tmp_path: Path) -> None:
    """Pressure stall blocks new grants; rising freezes newest gate; clearing resumes it."""
    reserve = 2 * gt.GB
    avail = reserve + 8 * gt.GB
    pressure = gt.MemoryPressure(0.0, 0.0)

    cg1 = tmp_path / "cg-older"
    cg1.mkdir()
    (cg1 / "cgroup.freeze").write_text("0\n", encoding="utf-8")
    (cg1 / "memory.current").write_text(str(500 * gt.MIB), encoding="utf-8")
    (cg1 / "memory.peak").write_text(str(600 * gt.MIB), encoding="utf-8")
    cg2_box: dict[str, Path] = {}

    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        reserve_bytes=reserve,
        cold_start_peak_bytes=1 * gt.GB,
        available_memory_fn=lambda: avail,
        pressure_fn=lambda: pressure,
        freeze_cooldown=0.0,
    )

    gate1_entered = threading.Event()
    gate1_release = threading.Event()
    gate2_entered = threading.Event()
    gate2_saw_frozen = threading.Event()
    gate2_done = threading.Event()
    gate2_stats_box: dict[str, gt.MemoryRunStats] = {}

    def run_gate1() -> None:
        with ledger.acquire("full", "full") as lease:
            lease.set_cgroup_path(cg1, unit_name="cg-older")
            lease.set_freeze_eligible()
            gate1_entered.set()
            assert gate1_release.wait(timeout=10.0)

    def run_gate2() -> None:
        def scope_prefix(_grant: int, unit: str, meta: Path) -> list[str]:
            cg2 = tmp_path / f"cg2-{unit}"
            cg2.mkdir(exist_ok=True)
            (cg2 / "cgroup.freeze").write_text("0\n", encoding="utf-8")
            (cg2 / "memory.current").write_text(str(500 * gt.MIB), encoding="utf-8")
            (cg2 / "memory.peak").write_text(str(750 * gt.MIB), encoding="utf-8")
            cg2_box["path"] = cg2
            (meta / "cgroup_path").write_text(str(cg2), encoding="utf-8")
            (meta / "memory.peak").write_text(str(750 * gt.MIB), encoding="utf-8")
            return []

        def invoke(
            cmd: list[str], env: dict[str, str], _grant: int, _workers: int
        ) -> tuple[int, bool, bool, int]:
            cg2 = cg2_box["path"]
            gate2_entered.set()
            # Simulate kernel freezer pausing execution until cgroup.freeze returns to 0.
            saw_frozen = False
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                state = (cg2 / "cgroup.freeze").read_text(encoding="utf-8").strip()
                if state == "1":
                    saw_frozen = True
                    gate2_saw_frozen.set()
                elif saw_frozen and state == "0":
                    return 0, False, False, 0
                time.sleep(0.01)
            return 1, False, False, 1

        res, stats = gt.run_with_lease(
            ledger=ledger,
            step="affected",
            size_bucket="small",
            invoke=invoke,
            cmd=["true"],
            scope_prefix_fn=scope_prefix,
            freeze_eligible=True,
        )
        gate2_stats_box["res"] = stats
        assert res == 0
        gate2_done.set()

    t1 = threading.Thread(target=run_gate1)
    t1.start()
    assert gate1_entered.wait(timeout=5.0)
    # Ensure gate 2 clearly has a newer started_at timestamp than gate 1.
    time.sleep(0.05)

    t2 = threading.Thread(target=run_gate2)
    t2.start()
    assert gate2_entered.wait(timeout=5.0)
    cg2 = cg2_box["path"]
    # Wait for gate2 monitor loop to publish cg2 into holder metadata.
    for _ in range(50):
        if any(h.get("cgroup_path") == str(cg2) for h in ledger.active_holders()):
            break
        time.sleep(0.05)

    # 1) Pressure appears -> hold new grants without freezing yet.
    pressure = gt.MemoryPressure(some_avg10=7.0, full_avg10=0.0)
    ledger.step_feedback()
    with pytest.raises(TimeoutError):
        with ledger.acquire("affected", "small", wait=0.15, notify=lambda _m: None):
            pytest.fail("new grant allowed while pressure active")
    assert (cg1 / "cgroup.freeze").read_text().strip() == "0"
    assert (cg2 / "cgroup.freeze").read_text().strip() == "0"

    # 2) Pressure keeps rising -> freezes most recently started gate (gate 2), never gate 1.
    pressure = gt.MemoryPressure(some_avg10=22.0, full_avg10=2.5)
    ledger.step_feedback()
    assert (cg2 / "cgroup.freeze").read_text().strip() == "1"
    assert (cg1 / "cgroup.freeze").read_text().strip() == "0"
    assert gate2_saw_frozen.wait(timeout=2.0)
    assert not gate2_done.is_set()

    # 3) Pressure clears -> thaws gate 2, which completes cleanly, and unblocks new grants.
    pressure = gt.MemoryPressure(some_avg10=0.0, full_avg10=0.0)
    ledger.step_feedback()
    assert (cg2 / "cgroup.freeze").read_text().strip() == "0"
    assert gate2_done.wait(timeout=5.0)
    t2.join(timeout=5.0)
    assert gate2_stats_box["res"].freeze_count >= 1

    with ledger.acquire("affected", "small", wait=0.5):
        pass

    gate1_release.set()
    t1.join(timeout=5.0)


def test_stopped_test_run_is_reran_not_failed(tmp_path: Path) -> None:
    """A test run stopped externally (SIGKILL/137/oom_kill) is re-run, never failed."""
    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        reserve_bytes=0,
        cold_start_peak_bytes=1 * gt.GB,
        available_memory_fn=lambda: 8 * gt.GB,
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    attempts: list[int] = []

    def invoke(
        _cmd: list[str], _env: dict[str, str], _grant: int, _workers: int
    ) -> tuple[int, bool, bool, str]:
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            return 137, False, False, "stopped"
        return 0, False, False, "passed"

    payload, stats = gt.run_with_lease(
        ledger=ledger,
        step="affected",
        size_bucket="small",
        invoke=invoke,
        cmd=["pytest"],
        rerun_if_stopped=True,
        scope_prefix_fn=lambda _g, _u, _m: [],
    )
    assert payload == "passed"
    assert attempts == [1, 2]
    assert stats.rerun_count == 1


def test_killed_holder_releases_reservation(tmp_path: Path) -> None:
    """Killing a process (SIGKILL) immediately releases its flock-backed reservation."""
    ledger_dir = tmp_path / "ledger"
    meminfo = tmp_path / "meminfo"
    avail_bytes = gt.DESKTOP_RESERVE_BYTES + 3 * gt.GB
    meminfo.write_text(
        f"MemTotal: {avail_bytes * 2 // 1024} kB\nMemAvailable: {avail_bytes // 1024} kB\n",
        encoding="utf-8",
    )
    ready_file = tmp_path / "child-ready"
    gt_path = Path(__file__).resolve().parents[1] / "scripts" / "gate_tools.py"
    child_code = f"""
import importlib.util, pathlib, sys, time
spec = importlib.util.spec_from_file_location("gate_tools", {str(gt_path)!r})
gt = importlib.util.module_from_spec(spec)
sys.modules["gate_tools"] = gt
spec.loader.exec_module(gt)
ledger = gt.MemoryLedger(pathlib.Path({str(ledger_dir)!r}), cold_start_peak_bytes=2 * gt.GB)
with ledger.acquire("full", "full"):
    pathlib.Path({str(ready_file)!r}).write_text("ready")
    time.sleep(60)
"""
    env = dict(os.environ)
    env[gt.PROC_MEMINFO_ENV] = str(meminfo)
    env[gt.PROC_PRESSURE_MEMORY_ENV] = str(tmp_path / "no-pressure")
    proc = subprocess.Popen([sys.executable, "-c", child_code], env=env)
    try:
        for _ in range(100):
            if ready_file.exists():
                break
            time.sleep(0.05)
        assert ready_file.exists()

        parent_ledger = gt.MemoryLedger(
            ledger_dir,
            cold_start_peak_bytes=2 * gt.GB,
            available_memory_fn=lambda: avail_bytes,
            pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
        )
        # 3 GiB budget minus 2 GiB child grant = 1 GiB remaining < 2 GiB required.
        with pytest.raises(TimeoutError):
            with parent_ledger.acquire("full", "full", wait=0.15, notify=lambda _m: None):
                pytest.fail("acquired while live holder held 2 GiB")
    finally:
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5.0)

    # Flock released by OS on SIGKILL -> dead metadata reaped & reservation succeeds immediately.
    with parent_ledger.acquire("full", "full", wait=0.5):
        assert len(parent_ledger.active_holders()) == 1


def test_learned_peaks_replace_cold_start_after_recorded_runs(tmp_path: Path) -> None:
    """Fresh ledger assumes largest cold start, then switches to measured memory.peak."""
    ledger_dir = tmp_path / "ledger"
    avail = 400 * gt.MIB
    ledger = gt.MemoryLedger(
        ledger_dir,
        reserve_bytes=0,
        cold_start_peak_bytes=3 * gt.GB,
        available_memory_fn=lambda: avail,
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    assert not ledger.peaks_path.exists()
    assert ledger.predict_peak("affected", "small") == 3 * gt.GB

    # On cold start with 400 MiB budget, small step waits because cold-start assumes 3 GiB.
    with pytest.raises(TimeoutError):
        with ledger.acquire("affected", "small", wait=0.05, notify=lambda _m: None):
            pass

    # Run once with sufficient memory and capture measured cgroup peak = 250 MiB.
    avail = 4 * gt.GB

    def scope_with_peak(_grant: int, _unit: str, meta: Path) -> list[str]:
        (meta / "memory.peak").write_text(str(250 * gt.MIB), encoding="utf-8")
        return []

    _, stats = gt.run_with_lease(
        ledger=ledger,
        step="affected",
        size_bucket="small",
        invoke=lambda _c, _e, _g, _w: (0, False, False, 0),
        cmd=["true"],
        scope_prefix_fn=scope_with_peak,
    )
    assert stats.measured_peak_bytes == 250 * gt.MIB
    assert ledger.predict_peak("affected", "small") == 250 * gt.MIB

    # Even with only 400 MiB available, learned small step now fits while unseen full waits.
    avail = 400 * gt.MIB
    with ledger.acquire("affected", "small", wait=0.1) as lease:
        assert lease.grant_bytes == 250 * gt.MIB
    with pytest.raises(TimeoutError):
        with ledger.acquire("full", "full", wait=0.05, notify=lambda _m: None):
            pass

    # Spike raises estimate immediately; lower peak decays smoothly.
    ledger.record_peak("affected", "small", 400 * gt.MIB)
    assert ledger.predict_peak("affected", "small") == 400 * gt.MIB
    ledger.record_peak("affected", "small", 200 * gt.MIB)
    assert ledger.predict_peak("affected", "small") == 320 * gt.MIB


def test_scratch_and_snapshots_land_on_disk_when_tmp_is_tmpfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mountinfo parser + disk_scratch_base + snapshot dirs avoid tmpfs /tmp."""
    fake_mountinfo = tmp_path / "mountinfo"
    disk_dir = tmp_path / "disk_var_tmp"
    disk_dir.mkdir()
    fake_mountinfo.write_text(
        "29 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw\n"
        "334 33 0:49 / /tmp rw,nosuid,nodev shared:299 - tmpfs tmpfs rw,inode64\n"
        f"335 33 259:2 / {disk_dir} rw,relatime shared:300 - ext4 /dev/nvme0n1p3 rw\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(gt.PROC_MOUNTINFO_ENV, str(fake_mountinfo))
    monkeypatch.delenv("SABEROPS_GATE_TMP", raising=False)
    monkeypatch.setenv("TMPDIR", "/tmp")

    assert _tmpfs_mount_for(Path("/tmp/some-dir")) == "TMPFS"
    # Verify sep_index + 1 column bug is fixed (ext4, not /dev/nvme0n1p3!).
    assert _tmpfs_mount_for(disk_dir / "nested") == "EXT4"

    chosen = gt.disk_scratch_base(disk_fallbacks=(disk_dir,))
    assert chosen == disk_dir

    # Fixed verification snapshot & source_tree also obey disk_scratch_base().
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("SABEROPS_GATE_TMP", str(disk_dir))
    assert gt.disk_scratch_base() == disk_dir
    assert source_tree(repo) is not None
    with fixed_snapshot(repo) as snap:
        assert snap.path.exists()
    # Clean snapshot removal left zero snapshot dirs behind.
    assert [p for p in disk_dir.iterdir() if p.name.startswith("saberops-")] == []
    # RAM safety floor is a multi-GiB reserve, not 16 MiB.
    assert _DEFAULT_SAFETY_FLOOR_BYTES >= 2 * gt.GB


def test_passing_per_change_gate_leaves_no_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passing gate-affected.sh removes its temporary scratch directory completely."""
    root = Path(__file__).resolve().parents[1]
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src" / "pkg" / "__init__.py").write_text(
        '"""Minimal module."""\n\n\ndef add(a: int, b: int) -> int:\n    return a + b\n',
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text(
        "from pkg import add\n\n\ndef test_ok() -> None:\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(
        ".venv/\n__pycache__/\n.mypy_cache/\n.pytest_cache/\n",
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[tool.ruff]\nexclude = ["scripts"]\n'
        '[tool.pytest.ini_options]\npythonpath = ["src"]\n'
        '[tool.mypy]\npython_version = "3.12"\nmypy_path = ["src"]\n',
        encoding="utf-8",
    )
    scripts = repo / "scripts"
    scripts.mkdir()
    for script_name in (
        "gate_tools.py",
        "select_tests.py",
        "gate-affected.sh",
        "size_budget.py",
        "size_budget.json",
    ):
        shutil.copy2(root / "scripts" / script_name, scripts / script_name)
    # Reuse the current Python environment cleanly for mypy/ruff/pytest inside temp repo.
    os.symlink(root / ".venv", repo / ".venv")
    subprocess.check_output(["git", "add", "-A"], cwd=repo)
    subprocess.check_output(["git", "commit", "-qm", "seed"], cwd=repo)
    # Create a small passing change on top of main.
    (repo / "src" / "pkg" / "__init__.py").write_text(
        '"""Minimal module."""\n\n\ndef add(a: int, b: int) -> int:\n    return a + b\n',
        encoding="utf-8",
    )
    (repo / "tests" / "test_ok.py").write_text(
        "from pkg import add\n\n\ndef test_ok() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    scratch_root = tmp_path / "gate-scratch"
    scratch_root.mkdir()
    meminfo = tmp_path / "meminfo"
    avail_bytes = gt.DESKTOP_RESERVE_BYTES + 6 * gt.GB
    meminfo.write_text(
        f"MemTotal: {avail_bytes * 2 // 1024} kB\nMemAvailable: {avail_bytes // 1024} kB\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["SABEROPS_GATE_TMP"] = str(scratch_root)
    env["SABEROPS_GATE_KEEP"] = "0"
    env["SABEROPS_GATE_MIN_FREE_GB"] = "0"
    env["SABEROPS_GATE_CGROUP"] = "0"
    env[gt.PROC_MEMINFO_ENV] = str(meminfo)
    env[gt.PROC_PRESSURE_MEMORY_ENV] = str(tmp_path / "no-psi")

    proc = subprocess.run(
        ["bash", str(scripts / "gate-affected.sh"), "--base", "HEAD"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[memory-budget] step=mypy" in proc.stdout
    assert "[memory-budget] step=affected" in proc.stdout
    # Passing gate cleaned up ALL temporary files inside scratch_root.
    assert list(scratch_root.iterdir()) == []


def test_zero_configured_worker_or_slot_counts_remain_in_gate_code() -> None:
    """Assert zero configured worker/slot counts or fixed cgroup ceilings remain."""
    root = Path(__file__).resolve().parents[1]
    gate_files = [
        root / "scripts" / "gate_tools.py",
        root / "scripts" / "gate-affected.sh",
        root / "scripts" / "build_test_map.py",
        root / "scripts" / "gate_lib.sh",
        root / "src" / "saberops" / "gate_runner.py",
    ]
    forbidden = (
        "DEFAULT_GATE_WORKERS",
        "DEFAULT_LANE_WORKERS",
        "DEFAULT_MAP_WORKERS",
        "SABEROPS_GATE_WORKERS",
        "SABEROPS_LANE_WORKERS",
        "SABEROPS_MAP_WORKERS",
        "SABEROPS_GATE_SLOTS",
        "SABEROPS_LANE_SLOTS",
        "MAX_LIGHT_SLOTS",
        "CGROUP_MEMORY_HIGH",
        "CGROUP_MEMORY_MAX",
        "SAFETY_FLOOR_GIB",
        "LIGHT_SLOT_GIB",
        "HEAVY_SLOT_GIB",
        "WORKER_SESSION_GIB",
        "dynamic_light_slots",
        "dynamic_heavy_slots",
        "dynamic_worker_count",
        "resolve_slot_counts",
        "resolve_slot_capacity",
        "-n auto",
    )
    for path in gate_files:
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"forbidden token {token!r} still in {path}"


def test_gate_runner_and_configured_gate_record_memory_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both GateRunner and _run_configured_gate record grant/peak/wait/freeze visibility."""
    repo = _init_repo(tmp_path / "repo")
    avail_bytes = gt.DESKTOP_RESERVE_BYTES + 6 * gt.GB
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        f"MemTotal: {avail_bytes * 2 // 1024} kB\nMemAvailable: {avail_bytes // 1024} kB\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(gt.PROC_MEMINFO_ENV, str(meminfo))
    monkeypatch.setenv("SABEROPS_GATE_TMP", str(tmp_path / "disk-tmp"))

    evidence_dir = tmp_path / "evidence"
    head_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    req = GateRunnerRequest(
        target_repo=repo,
        gate_command=f"{sys.executable} -c pass",
        timeout=30.0,
        frozen_gate_scratch_mode=GateScratchMode.DISK,
        candidate_sha=head_sha,
        expected_post_gate_sha="HEAD",
        evidence_dir=evidence_dir,
    )
    receipt = GateRunner().run(req, disk_guard=lambda _r: None)
    assert receipt.passed()
    assert receipt.memory_grant_bytes > 0
    assert receipt.memory_wait_seconds >= 0.0
    assert receipt.memory_freeze_count == 0
    receipt_files = list(evidence_dir.glob("gate-receipt.*.json"))
    assert len(receipt_files) == 1
    decoded = json.loads(receipt_files[0].read_text(encoding="utf-8"))
    assert decoded["memory_grant_bytes"] == receipt.memory_grant_bytes

    cfg = RunConfig(task="t", target_repo=str(repo), gate_command=f"{sys.executable} -c pass")
    res = _run_configured_gate(cfg, [sys.executable, "-c", "pass"], cwd=repo, timeout=30.0)
    assert res.passed
    assert res.memory_grant_bytes > 0
    assert res.memory_wait_seconds >= 0.0


def test_scoped_launch_failure_propagates_without_masking_exit_127(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlaunchable target binaries report launch_failed=True even inside systemd-run."""
    repo = _init_repo(tmp_path / "repo")
    non_exec = repo / "non_exec.sh"
    non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    non_exec.chmod(0o644)
    subprocess.check_output(["git", "add", "-A"], cwd=repo)
    subprocess.check_output(["git", "commit", "-qm", "add non_exec"], cwd=repo)

    avail_bytes = gt.DESKTOP_RESERVE_BYTES + 6 * gt.GB
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        f"MemTotal: {avail_bytes * 2 // 1024} kB\nMemAvailable: {avail_bytes // 1024} kB\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(gt.PROC_MEMINFO_ENV, str(meminfo))
    monkeypatch.setenv("SABEROPS_GATE_TMP", str(tmp_path / "disk-tmp"))
    monkeypatch.delenv("SABEROPS_GATE_CGROUP", raising=False)

    cfg = RunConfig(task="t", target_repo=str(repo), gate_command="/nonexistent/path/missing_gate")
    res_missing = _run_configured_gate(
        cfg, ["/nonexistent/path/missing_gate"], cwd=repo, timeout=30.0
    )
    assert res_missing.launch_failed is True
    assert res_missing.exit_code == -1

    res_perm = _run_configured_gate(cfg, [str(non_exec)], cwd=repo, timeout=30.0)
    assert res_perm.launch_failed is True
    assert res_perm.exit_code == -1

    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    req = GateRunnerRequest(
        target_repo=repo,
        gate_command="/nonexistent/path/missing_gate",
        timeout=30.0,
        frozen_gate_scratch_mode=GateScratchMode.DISK,
        candidate_sha=head_sha,
        expected_post_gate_sha="HEAD",
        evidence_dir=tmp_path / "evidence",
    )
    receipt = GateRunner().run(req, disk_guard=lambda _r: None)
    assert receipt.launch_failed is True
    assert receipt.exit_code == -1
    assert not receipt.passed()

    # A valid binary that actually runs and exits 127 must NOT be misclassified as launch_failed.
    res_real_127 = _run_configured_gate(
        cfg, [sys.executable, "-c", "raise SystemExit(127)"], cwd=repo, timeout=30.0
    )
    assert res_real_127.launch_failed is False
    assert res_real_127.exit_code == 127


def test_launch_failure_peak_is_not_learned(tmp_path: Path) -> None:
    """A launch failure only measured the launcher; it must not teach a peak.

    ``build_cgroup_scope_prefix`` starts the target through a launcher python
    inside the scope and records the scope's ``memory.peak`` even when the
    target could not be exec'd.  That peak is the launcher alone (a few MB).
    Learning it collapses the step's prediction to that floor, so the next real
    step runs inside a ceiling it cannot fit and is throttled until its own
    wall-clock budget expires (-1) instead of reporting its exit code.
    """
    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        reserve_bytes=0,
        available_memory_fn=lambda: 8 * gt.GB,
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    wrapper_peak = 6 * gt.MIB

    def failed_scope(_grant: int, _unit: str, meta: Path) -> list[str]:
        (meta / "memory.peak").write_text(str(wrapper_peak), encoding="utf-8")
        (meta / "launch_failed").write_text("PermissionError", encoding="utf-8")
        return []

    _, failed = gt.run_with_lease(
        ledger=ledger,
        step="configured-gate",
        size_bucket="default",
        invoke=lambda _c, _e, _g, _w: (-1, False, False, 0),
        cmd=["/nonexistent/target"],
        scope_prefix_fn=failed_scope,
        notify=lambda _m: None,
    )
    assert failed.launch_failed is True
    assert failed.measured_peak_bytes == wrapper_peak
    # The wrapper measurement stays evidence; it is never the learned size.
    assert ledger.predict_peak("configured-gate", "default") == gt.COLD_START_PEAK_BYTES
    with ledger.acquire("configured-gate", "default", wait=0.0) as lease:
        assert lease.grant_bytes == gt.COLD_START_PEAK_BYTES

    # A target that really ran still teaches its measured peak.
    def ran_scope(_grant: int, _unit: str, meta: Path) -> list[str]:
        (meta / "memory.peak").write_text(str(700 * gt.MIB), encoding="utf-8")
        return []

    _, ran = gt.run_with_lease(
        ledger=ledger,
        step="configured-gate",
        size_bucket="default",
        invoke=lambda _c, _e, _g, _w: (0, False, False, 0),
        cmd=["true"],
        scope_prefix_fn=ran_scope,
        notify=lambda _m: None,
    )
    assert ran.launch_failed is False
    assert ledger.predict_peak("configured-gate", "default") == 700 * gt.MIB


def test_parallel_step_grant_does_not_collapse_to_one_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: E2 -- a stale one-worker total peak must not freeze worker count."""
    monkeypatch.setattr(gt, "cpu_core_count", lambda: 8)
    reserve = 2 * gt.GB
    avail = reserve + 6 * gt.GB
    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        reserve_bytes=reserve,
        cold_start_peak_bytes=1 * gt.GB,
        available_memory_fn=lambda: avail,
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    # A partial or one-worker run recorded a small total peak.
    ledger.record_peak("full", "full", 142 * gt.MIB, workers=1)
    assert ledger.predict_peak("full", "full") == 142 * gt.MIB
    with ledger.acquire("full", "full", wait=0.0) as lease:
        assert lease.grant_bytes > 142 * gt.MIB
        assert ledger.workers_for_grant(lease.grant_bytes, "full", "full") >= 2
    # A learned total that genuinely exceeds the budget still waits.
    ledger.record_peak("full", "full", 8 * gt.GB, workers=4)
    with pytest.raises(TimeoutError):
        with ledger.acquire("full", "full", wait=0.05, notify=lambda _m: None):
            pass


def test_first_run_with_unfitting_seed_runs_once_and_learns_the_peak(
    tmp_path: Path,
) -> None:
    """Covers: H57 -- an empty ledger's first gate runs instead of waiting forever."""
    reserve = 3 * gt.GB
    seed = 3 * gt.GB
    budget = 400 * gt.MIB
    avail = reserve + budget
    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        reserve_bytes=reserve,
        cold_start_peak_bytes=seed,
        available_memory_fn=lambda: avail,
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    measured = 40 * gt.MIB
    notices: list[str] = []
    ran_with: list[int] = []

    def learned_scope(_grant: int, _unit: str, meta: Path) -> list[str]:
        (meta / "memory.peak").write_text(str(measured), encoding="utf-8")
        return []

    def invoke(
        _cmd: list[str], _env: dict[str, str], grant: int, _workers: int
    ) -> tuple[int, bool, bool, int]:
        ran_with.append(grant)
        return 0, False, False, 0

    _, stats = gt.run_with_lease(
        ledger=ledger,
        step="configured-gate",
        size_bucket="default",
        invoke=invoke,
        cmd=["true"],
        wait=0.2,
        notify=notices.append,
        scope_prefix_fn=learned_scope,
    )

    # The seed did not fit, so the step ran once under the whole budget cap.
    assert ran_with == [budget]
    assert stats.measured_peak_bytes == measured
    assert stats.wait_seconds < 0.1
    assert any("running once under a" in notice for notice in notices)
    assert ledger.predict_peak("configured-gate", "default") == measured
    assert ledger.refused_peak("configured-gate", "default") == 0

    # The learned value is used from then on: same budget, no second probe.
    def invoke_again(
        _cmd: list[str], _env: dict[str, str], grant: int, _workers: int
    ) -> tuple[int, bool, bool, int]:
        ran_with.append(grant)
        return 0, False, False, 0

    gt.run_with_lease(
        ledger=ledger,
        step="configured-gate",
        size_bucket="default",
        invoke=invoke_again,
        cmd=["true"],
        wait=0.2,
        notify=notices.append,
        scope_prefix_fn=learned_scope,
    )
    assert ran_with == [budget, measured]


def test_probe_lease_holds_the_whole_budget_and_teaches_its_step(
    tmp_path: Path,
) -> None:
    """Covers: H57 -- a probe runs alone, and the child command teaches its step."""
    reserve = 3 * gt.GB
    budget = 400 * gt.MIB
    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        reserve_bytes=reserve,
        cold_start_peak_bytes=3 * gt.GB,
        available_memory_fn=lambda: reserve + budget,
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    lease = ledger.acquire("full", "full", wait=0.0, allow_probe=True)
    assert lease.probe is True
    assert lease.grant_bytes == budget

    # No other step can be admitted while the probe holds the whole budget.
    with pytest.raises(TimeoutError):
        with ledger.acquire(
            "configured-gate", "default", wait=0.05, allow_probe=True, notify=lambda _m: None
        ):
            pytest.fail("a second step ran beside a first-run probe")

    measured = 120 * gt.MIB

    def learned_scope(_grant: int, _unit: str, meta: Path) -> list[str]:
        (meta / "memory.peak").write_text(str(measured), encoding="utf-8")
        return []

    gt.run_with_lease(
        ledger=ledger,
        step="full",
        size_bucket="full",
        invoke=lambda _c, _e, _g, _w: (0, False, False, 0),
        cmd=["true"],
        existing_lease=lease,
        scope_prefix_fn=learned_scope,
    )
    lease.release()
    assert ledger.predict_peak("full", "full") == measured


def test_capped_first_run_reports_memory_refusal_instead_of_waiting(
    tmp_path: Path,
) -> None:
    """Covers: H57 -- a first run killed at the cap refuses fast, then retries when memory grows."""
    reserve = 3 * gt.GB
    seed = 3 * gt.GB
    budget = 400 * gt.MIB
    avail = [reserve + budget]
    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        reserve_bytes=reserve,
        cold_start_peak_bytes=seed,
        available_memory_fn=lambda: avail[0],
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    notices: list[str] = []

    def capped_scope(_grant: int, _unit: str, meta: Path) -> list[str]:
        (meta / "memory.peak").write_text(str(budget), encoding="utf-8")
        (meta / "memory.events").write_text(
            "low 0\nhigh 0\nmax 0\noom 0\noom_kill 1\noom_group_kill 0\n",
            encoding="utf-8",
        )
        return []

    def killed(
        _cmd: list[str], _env: dict[str, str], _grant: int, _workers: int
    ) -> tuple[int, bool, bool, int]:
        return 137, False, False, 0

    started = time.monotonic()
    with pytest.raises(gt.MemoryRefusalError) as caught:
        gt.run_with_lease(
            ledger=ledger,
            step="configured-gate",
            size_bucket="default",
            invoke=killed,
            cmd=["true"],
            wait=0.2,
            notify=notices.append,
            scope_prefix_fn=capped_scope,
        )
    assert time.monotonic() - started < 5.0
    assert "MEMORY_REFUSED" in str(caught.value)
    assert "configured-gate:default" in str(caught.value)
    assert ledger.refused_peak("configured-gate", "default") == budget
    # The kill is a refusal, not a completed sample.
    assert ledger.predict_peak("configured-gate", "default") == seed

    # The same budget refuses immediately instead of waiting or running again.
    second_runs: list[int] = []

    def second(
        _cmd: list[str], _env: dict[str, str], _grant: int, _workers: int
    ) -> tuple[int, bool, bool, int]:
        second_runs.append(1)
        return 0, False, False, 0

    with pytest.raises(gt.MemoryRefusalError):
        gt.run_with_lease(
            ledger=ledger,
            step="configured-gate",
            size_bucket="default",
            invoke=second,
            cmd=["true"],
            wait=0.2,
            notify=notices.append,
            scope_prefix_fn=capped_scope,
        )
    assert second_runs == []

    # More free memory than the refusal cap retries the first run and passes.
    avail[0] = reserve + 2 * budget
    measured = 40 * gt.MIB

    def learned_scope(_grant: int, _unit: str, meta: Path) -> list[str]:
        (meta / "memory.peak").write_text(str(measured), encoding="utf-8")
        return []

    _, stats = gt.run_with_lease(
        ledger=ledger,
        step="configured-gate",
        size_bucket="default",
        invoke=lambda _c, _e, _g, _w: (0, False, False, 0),
        cmd=["true"],
        wait=0.2,
        notify=notices.append,
        scope_prefix_fn=learned_scope,
    )
    assert stats.measured_peak_bytes == measured
    assert ledger.predict_peak("configured-gate", "default") == measured


# ---------------------------------------------------------------------------
# --- folded from tests/test_c1_memory_ledger.py (C1) ---
# ---------------------------------------------------------------------------

def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_two_sessions_start_one_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SABEROPS_DISABLE_AUTO_SCHEDULER")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    db = Database(tmp_path / "owner.db")
    barrier = threading.Barrier(2)
    started: list[bool] = []

    def turn_on() -> None:
        barrier.wait()
        started.append(ensure_scheduler_running(db))

    threads = [threading.Thread(target=turn_on) for _ in range(2)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert sorted(started) == [False, True]
        assert _wait_until(lambda: scheduler_alive(db))
    finally:
        stop_scheduler(db)
    assert not scheduler_alive(db)


def test_submit_starts_scheduler_and_picks_up_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SABEROPS_DISABLE_AUTO_SCHEDULER")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "init"],
                   check=True)
    db = Database(tmp_path / "owner.db")
    try:
        result = submit_job(db, repo=repo, goal="Exercise scheduler")
        assert result.created
        from saberops.jobs.models import JobState

        assert result.job.state == JobState.QUEUED
        assert _wait_until(lambda: scheduler_alive(db))
        from saberops.jobs import store
        from saberops.jobs.models import WaitingReason

        def processed() -> bool:
            job = store.get_job(db, result.job.job_id)
            return job is not None and job.waiting_reason != WaitingReason.NEW

        assert _wait_until(processed, 5.0)
        second = submit_job(db, repo=repo, goal="Exercise cross-process polling")
        assert second.job.state == JobState.QUEUED
        start = time.monotonic()

        def second_processed() -> bool:
            job = store.get_job(db, second.job.job_id)
            return job is not None and job.waiting_reason != WaitingReason.NEW

        assert _wait_until(second_processed, 5.0)
        assert time.monotonic() - start <= 5.0
    finally:
        stop_scheduler(db)


def test_capacity_reports_scheduler_liveness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_mcp_contracts import _payload, _server

    monkeypatch.delenv("SABEROPS_DISABLE_AUTO_SCHEDULER")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    server = _server(tmp_path)
    db = server.context.database(read_only=False)
    assert db is not None
    assert _payload(server, "capacity", {})["capacity"]["scheduler_alive"] is False
    try:
        ensure_scheduler_running(db)
        assert _wait_until(lambda: scheduler_alive(db))
        assert _payload(server, "capacity", {})["capacity"]["scheduler_alive"] is True
    finally:
        stop_scheduler(db)


@pytest.mark.parametrize(
    "reason", ["ledger_read_error", "legacy_running_without_reservation",
               "running_run_status_unresolved", "lost_lease"]
)
def test_scheduler_cli_reports_error_exit(
    reason: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from argparse import Namespace

    from saberops import cli
    from saberops.capacity import loop

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(loop, "run_scheduler_loop", lambda *a, **kw: loop.TickResult(
        ran=False, reason=reason
    ))
    monkeypatch.setattr(cli, "_scheduler_storage_callbacks", lambda db: (None, None))
    args = Namespace(db=str(tmp_path / "owner.db"), once=True, interval_seconds=2,
                     max_concurrent=None, json=False)
    assert cli.handle_scheduler_run(args) != 0
    assert reason in capsys.readouterr().err


def test_nonblocking_worker_reservation_denial_and_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(gt.MEMORY_GUARD_ENV, "1")
    available = 300 * gt.MIB
    ledger = gt.MemoryLedger(
        tmp_path / "ledger",
        reserve_bytes=0,
        available_memory_fn=lambda: available,
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    first, reason = ledger.try_acquire_nonblocking("worker_cli", "M")
    assert first is not None and reason is None
    denied, reason = ledger.try_acquire_nonblocking("worker_cli", "M")
    assert denied is None and reason == "MEMORY_LOW"
    first.release()
    second, reason = ledger.try_acquire_nonblocking("worker_cli", "M")
    assert second is not None and reason is None
    second.release()
    assert ledger.active_holders() == []


def test_learned_worker_sizes_and_pressure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(gt.MEMORY_GUARD_ENV, "1")
    pressure = gt.MemoryPressure(0.0, 0.0)
    ledger = gt.MemoryLedger(
        tmp_path / "ledger", reserve_bytes=0,
        available_memory_fn=lambda: 1000 * gt.MIB,
        pressure_fn=lambda: pressure,
    )
    ledger.record_peak("worker_cli", "small", 100 * gt.MIB)
    ledger.record_peak("worker_cli", "large", 450 * gt.MIB)
    small = [ledger.try_acquire_nonblocking("worker_cli", "small")[0] for _ in range(8)]
    assert all(lease is not None for lease in small)
    for lease in small:
        assert lease is not None
        lease.release()
    large = [ledger.try_acquire_nonblocking("worker_cli", "large")[0] for _ in range(3)]
    assert large[0] is not None and large[1] is not None and large[2] is None
    for lease in large:
        if lease is not None:
            lease.release()
    pressure = gt.MemoryPressure(10.0, 0.0)
    assert ledger.try_acquire_nonblocking("worker_cli", "small")[1] == "MEMORY_LOW"
    pressure = gt.MemoryPressure(0.0, 0.0)
    resumed, reason = ledger.try_acquire_nonblocking("worker_cli", "small")
    assert resumed is not None and reason is None
    resumed.release()


def test_memory_handoff_survives_launcher_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(gt.MEMORY_GUARD_ENV, "1")
    ledger = gt.MemoryLedger(
        tmp_path / "ledger", reserve_bytes=0,
        available_memory_fn=lambda: 250 * gt.MIB,
        pressure_fn=lambda: gt.MemoryPressure(0.0, 0.0),
    )
    lease, _ = ledger.try_acquire_nonblocking("worker_cli", "M")
    assert lease is not None
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        pass_fds=(lease._lock_file.fileno(),),
    )
    try:
        lease.handoff()
        assert ledger.try_acquire_nonblocking("worker_cli", "M")[1] == "MEMORY_LOW"
    finally:
        child.terminate()
        child.wait(timeout=5)
    after, reason = ledger.try_acquire_nonblocking("worker_cli", "M")
    assert after is not None and reason is None
    after.release()


def test_corrupt_job_is_quarantined_and_memory_park_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_loop import _NOW, _make_candidate, _make_job, _make_policy, _make_routes

    from saberops.capacity.ledger import record_owner_quota
    from saberops.capacity.loop import acquire_lease, scheduler_tick
    from saberops.jobs import store
    from saberops.jobs.models import JobState, WaitingReason

    monkeypatch.setenv(gt.LEDGER_ENV, str(tmp_path / "ledger"))
    monkeypatch.setenv(gt.MEMORY_GUARD_ENV, "1")
    available = 0
    monkeypatch.setattr(gt, "available_memory_bytes", lambda: available)
    monkeypatch.setattr(gt, "read_memory_pressure", lambda: gt.MemoryPressure(0.0, 0.0))
    db = Database(tmp_path / "owner.db")
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("bad", "good"):
        job = _make_job(name, str(repo), created_at=_NOW.isoformat(),
                        updated_at=_NOW.isoformat(), request_digest=name)
        store.insert_job(db, job, now=_NOW)
    with db._get_connection() as conn:
        conn.execute("UPDATE jobs SET requirements_json = ? WHERE job_id = ?", ("{", "bad"))
        conn.commit()
    record_owner_quota(db, "openai", "chatgpt-plus", 100.0, None, source="OWNER", now=_NOW)
    lease = acquire_lease(db, "test", now=_NOW)
    assert lease is not None
    routes = _make_routes(((_make_candidate("openai", "gpt-5"),),))
    launched: list[str] = []

    def launch(job: object, decision: object, run_id: str) -> None:
        launched.append(run_id)

    first = scheduler_tick(db, lease, now=_NOW, clock_fn=lambda: _NOW, routes=routes,
                           policy=_make_policy(), run_launcher=launch)
    assert first.ran and first.dispatched == 0
    parked = store.get_job(db, "good")
    assert parked is not None and parked.waiting_reason == WaitingReason.MEMORY_LOW
    with db._get_connection() as conn:
        row = conn.execute("SELECT state, failure_reason FROM jobs WHERE job_id='bad'").fetchone()
    assert row is not None and row["state"] == JobState.FAILED.value
    assert str(row["failure_reason"]).startswith("CORRUPT_JOB_ROW")
    quarantined = store.get_job(db, "bad")
    assert quarantined is not None and quarantined.failure_reason == "CORRUPT_JOB_ROW"
    with db._get_connection() as conn:
        raw = conn.execute("SELECT raw_json FROM jobs_quarantine WHERE job_id='bad'").fetchone()
    assert raw is not None and '"requirements_json": "{"' in raw["raw_json"]
    available = gt.DESKTOP_RESERVE_BYTES + 1000 * gt.MIB
    second = scheduler_tick(db, lease, now=_NOW, clock_fn=lambda: _NOW, routes=routes,
                            policy=_make_policy(), run_launcher=launch)
    assert second.ran and second.dispatched == 1 and len(launched) == 1
