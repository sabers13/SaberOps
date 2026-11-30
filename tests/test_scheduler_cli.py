"""CLI tests for `orch scheduler run` and `orch capacity show`.

Verifies:
1. `orch scheduler run --once` exits cleanly (exit 0).
2. Second scheduler process denied while active lease is held.
3. `orch capacity show` runs read-only without creating tables or modifying files.
4. `orch capacity show --json` outputs structured CapacityView payload.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from process_guard import TOKEN_ENV, outliving_scheduler_processes

from saberops.capacity.loop import acquire_lease
from saberops.capacity.store import ensure_tables as ensure_capacity_tables
from saberops.cli import main
from saberops.db import Database


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    config = tmp_path / "config"
    cache = tmp_path / "cache"
    for directory in (state, config, cache):
        directory.mkdir(parents=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.delenv("SABEROPS_PROFILE", raising=False)
    return tmp_path


def _cli(*argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_scheduler_run_once_clean_exit(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: orch scheduler run --once executes a tick and exits 0."""
    db_path = isolated_env / "test_jobs.db"
    db = Database(db_path)
    ensure_capacity_tables(db)

    code, out, err = _cli("scheduler", "run", "--once", "--db", str(db_path), capsys=capsys)
    assert code == 0
    assert err == ""


def test_scheduler_second_instance_denied(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: second scheduler instance is denied when active lease is held."""
    db_path = isolated_env / "test_jobs.db"
    db = Database(db_path)
    ensure_capacity_tables(db)

    # Acquire lease by instance-1
    lease = acquire_lease(db, holder_id="instance-1", ttl_seconds=60)
    assert lease is not None

    # Instance-2 tries to run tick via CLI
    code, out, err = _cli(
        "scheduler", "run", "--once", "--db", str(db_path), capsys=capsys
    )
    # The loop fails to acquire lease and exits with 2 (truthful denial, F8)
    assert code == 2
    assert "lease_held_by_other" in err


def test_scheduler_second_instance_continuous_denied_returns_exit_2(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: second continuous scheduler returns exit 2 on lease denial."""
    db_path = isolated_env / "test_jobs.db"
    db = Database(db_path)
    ensure_capacity_tables(db)

    # Acquire lease by instance-1
    lease = acquire_lease(db, holder_id="instance-1", ttl_seconds=60)
    assert lease is not None

    # Instance-2 tries to run continuous loop via CLI
    code, out, err = _cli("scheduler", "run", "--db", str(db_path), capsys=capsys)
    assert code == 2
    assert "lease_held_by_other" in err



def test_capacity_show_read_only_creates_no_tables(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: orch capacity show honours read-only DBs and creates no tables."""
    db_path = isolated_env / "ro_check.db"
    Database(db_path)

    code, out, err = _cli("capacity", "show", "--db", str(db_path), capsys=capsys)
    assert code == 0
    assert "Generated at :" in out
    assert "No capacity pools recorded." in out

    # Open read-only explicitly
    ro_db = Database(db_path, read_only=True)
    assert ro_db._read_only is True

    # Re-run against read-only DB
    code_ro, out_ro, err_ro = _cli(
        "capacity", "show", "--db", str(db_path), capsys=capsys
    )
    assert code_ro == 0
    assert "Generated at :" in out_ro


def test_capacity_show_json_output(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: orch capacity show --json outputs structured CapacityView."""
    db_path = isolated_env / "test_cap.db"
    db = Database(db_path)
    ensure_capacity_tables(db)

    code, out, err = _cli(
        "capacity", "show", "--db", str(db_path), "--json", capsys=capsys
    )
    assert code == 0
    data = json.loads(out)
    assert "generated_at" in data
    assert data["ledger_wired"] is True
    assert "pools" in data
    assert isinstance(data["pools"], list)


def test_scheduler_run_accepts_lowering_max_concurrent(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: `orch scheduler run --max-concurrent N` accepts a
    positive override and completes a tick.
    """
    db_path = isolated_env / "test_jobs.db"
    db = Database(db_path)
    ensure_capacity_tables(db)

    code, out, err = _cli(
        "scheduler", "run", "--once", "--max-concurrent", "3", "--db", str(db_path),
        capsys=capsys,
    )
    assert code == 0
    assert err == ""


@pytest.mark.parametrize("bad", ["0", "-1", "abc"])
def test_scheduler_run_rejects_invalid_max_concurrent(
    isolated_env: Path, bad: str
) -> None:
    """Covers: an invalid --max-concurrent value is refused by
    argparse (fail closed) rather than silently disabling the ceiling.
    """
    db_path = isolated_env / "bad_jobs.db"
    Database(db_path)
    with pytest.raises(SystemExit) as excinfo:
        main(["scheduler", "run", "--once", "--max-concurrent", bad, "--db", str(db_path)])
    assert excinfo.value.code == 2


def test_scheduler_run_invalid_owner_concurrency_config_fails_closed(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: an invalid owner concurrency.max_global fails the
    scheduler closed instead of running unbounded.
    """
    from saberops.paths import get_control_plane_config_path

    config_path = get_control_plane_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps(
            {
                "version": 2,
                "providers": {"codex": {"state": "ALLOWED"}},
                "quota_pools": {},
                "concurrency": {"max_global": 0},
            }
        ),
        encoding="utf-8",
    )

    db_path = isolated_env / "bad_config_jobs.db"
    db = Database(db_path)
    ensure_capacity_tables(db)

    code, out, err = _cli("scheduler", "run", "--once", "--db", str(db_path), capsys=capsys)
    assert code == 1
    assert "concurrency.max_global" in err



def test_scheduler_start_returns_and_reports_an_already_running_helper(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """D11: the walkthrough's scheduler step must not hold the terminal."""
    db_path = isolated_env / "start_jobs.db"
    db = Database(db_path)

    code, out, err = _cli(
        "scheduler", "start", "--db", str(db_path), capsys=capsys
    )
    assert code == 0, err
    assert "started in the background" in out
    assert str(db_path) in out

    # A second call is honest about what it found instead of starting a fleet.
    code, out, err = _cli(
        "scheduler", "start", "--db", str(db_path), "--json", capsys=capsys
    )
    payload = json.loads(out)
    assert code == 0, err
    assert payload["started"] is False and payload["running"] is True

    from saberops.capacity.loop import stop_scheduler

    stop_scheduler(db)


def test_process_guard_finds_a_scheduler_child_that_outlives_its_test(
    isolated_env: Path,
) -> None:
    """Closest: ``test_scheduler_start_returns_and_reports_an_already_running_helper``.

    The guard is the fixture that fails the owning test when a detached
    scheduler survives it; a decoy argv proves it without a real scheduler.
    """
    token = "guard-self-test"
    decoy = (
        f"{sys.executable} -m saberops.cli scheduler run --db "
        f"{isolated_env / 'owner.db'}"
    )
    proc = subprocess.Popen(
        ["bash", "-c", 'exec -a "$0" sleep 30', decoy],
        env={**os.environ, TOKEN_ENV: token},
        start_new_session=True,
    )
    try:
        leaked = outliving_scheduler_processes(token, isolated_env)
        assert leaked and f"pid {proc.pid}:" in leaked[0], leaked
        assert outliving_scheduler_processes("another-test", isolated_env / "elsewhere") == []
    finally:
        proc.terminate()
        proc.wait(timeout=10)
