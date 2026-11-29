"""v0.3.3 public-install hygiene regression tests (F1 + F2).

Hermetic: every test isolates XDG base directories into tmp state so the
owner's actual home state is never touched.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from lifecycle_rig import _install_shim, create_toy_repo

from saberops import paths as saberops_paths
from saberops.accept import AcceptEngine
from saberops.cli import (
    _check_core_imports,
    _check_dev_imports,
    _check_python_requires,
    _check_venv_tools,
    _is_source_checkout,
)
from saberops.cli import main as cli_main
from saberops.control_plane.binding_store import get_binding_store_path
from saberops.control_plane.policy import get_control_plane_config_path
from saberops.db import (
    DB_SCHEMA_VERSION,
    Database,
    DatabaseSchemaError,
    get_db_schema_version,
    get_default_db_path,
)
from saberops.gate_history import GateHistoryEntry, GateKind, append_entry, history_path
from saberops.jobs.service import get_job
from saberops.mcp.evidence import EvidenceRoots
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.ledger import EventLedger
from saberops.mcp.tools import ServerContext, build_default_registry
from saberops.paths import get_owner_mode_path
from saberops.paths import get_projects_registry_path as get_default_projects_path
from saberops.preflight import collect_preflight
from saberops.project import owner_state_dir, projects_state_root
from saberops.routing_config import get_user_routing_path
from saberops.self_update import full_gate_evidence, perform_self_update, read_restart_marker
from saberops.walkthrough import build_walkthrough


@pytest.fixture
def isolated_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Path]:
    """Point all XDG bases at tmp dirs; return the bases."""
    bases = {
        "XDG_STATE_HOME": tmp_path / "state",
        "XDG_CONFIG_HOME": tmp_path / "config",
        "XDG_CACHE_HOME": tmp_path / "cache",
    }
    for key, path in bases.items():
        path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(key, str(path))
    # Keep binding-store / registry / telemetry overrides out of the way.
    for key in (
        "ORCH_BINDING_STORE",
        "ORCH_TOOL_REGISTRY",
        "ORCH_TOOL_TELEMETRY_SINK",
        "ORCH_ACCESS_STORE",
        "ORCH_ACCESS_MODELS_STORE",
    ):
        monkeypatch.delenv(key, raising=False)
    return bases


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# F1 — doctor installed-package vs development-checkout semantics
# ---------------------------------------------------------------------------


def test_installed_package_skips_source_checkout_artifacts(tmp_path: Path) -> None:
    """A non-checkout root must not require pyproject/.venv/dev tooling."""
    plain = tmp_path / "site-packages-shim"
    plain.mkdir()
    assert _is_source_checkout(plain) is False
    venv_finding = _check_venv_tools(plain)
    assert venv_finding.severity == "OK"
    dev_finding = _check_dev_imports(plain)
    assert dev_finding.severity == "OK"


def test_source_checkout_detection(tmp_path: Path) -> None:
    """A real checkout layout is still recognised as a checkout."""
    root = tmp_path / "checkout"
    (root / "src" / "saberops").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    assert _is_source_checkout(root) is True


def test_missing_runtime_module_still_fails_doctor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing genuine runtime requirements must still fail doctor."""
    real_find_spec = importlib.util.find_spec

    def _fake_find_spec(name: str, package: str | None = None) -> object:
        if name == "fastapi":
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", _fake_find_spec)
    finding = _check_core_imports()
    assert finding.severity == "FAIL"
    assert "fastapi" in finding.message


def test_dev_only_tooling_never_blocks_installed_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absent dev tooling is not a runtime readiness blocker when installed."""
    plain = tmp_path / "installed"
    plain.mkdir()
    real_find_spec = importlib.util.find_spec

    def _fake_find_spec(name: str, package: str | None = None) -> object:
        if name in ("httpx", "pytest"):
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", _fake_find_spec)
    # Runtime check ignores dev-only modules.
    assert _check_core_imports().severity == "OK"
    # Dev import diagnostic never FAILs.
    assert _check_dev_imports(plain).severity == "OK"
    # Venv-tool diagnostic never FAILs outside a checkout.
    assert _check_venv_tools(plain).severity == "OK"


def test_python_check_uses_installed_metadata_when_present() -> None:
    """Installed metadata drives the python-requires verdict when available."""
    finding = _check_python_requires(Path("/nonexistent"))
    # Python 3.12+ satisfies the published >=3.12 constraint either via
    # installed metadata or via WARN fallback; it must never FAIL here.
    assert finding.severity in ("OK", "WARN")


def test_python_check_fails_on_unsatisfied_constraint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuinely unsatisfied requires-python still fails doctor."""
    import saberops.cli as cli

    monkeypatch.setattr(
        cli, "_installed_package_metadata", lambda: ("0.3.3", ">=99.0")
    )
    finding = _check_python_requires(tmp_path)
    assert finding.severity == "FAIL"


# ---------------------------------------------------------------------------
# F2 — canonical SaberOps namespace
# ---------------------------------------------------------------------------


def test_default_state_path_uses_saberops_namespace(
    isolated_xdg: dict[str, Path],
) -> None:
    db_path = get_default_db_path()
    assert db_path == isolated_xdg["XDG_STATE_HOME"] / "saberops" / "orchestrator.db"
    assert "orchestrator-mvp" not in str(db_path)
    assert "orchestrator-v2" not in str(db_path)
    assert owner_state_dir() == isolated_xdg["XDG_STATE_HOME"] / "saberops"
    assert projects_state_root() == isolated_xdg["XDG_STATE_HOME"] / "saberops" / "projects"


def test_default_config_paths_use_saberops_namespace(
    isolated_xdg: dict[str, Path],
) -> None:
    expected_dir = isolated_xdg["XDG_CONFIG_HOME"] / "saberops"
    assert get_user_routing_path() == expected_dir / "routing.json"
    assert get_owner_mode_path() == expected_dir / "mode.json"
    assert get_control_plane_config_path() == expected_dir / "control_plane.json"
    assert get_binding_store_path() == expected_dir / "bindings.json"
    for path in (
        get_user_routing_path(),
        get_owner_mode_path(),
        get_control_plane_config_path(),
        get_binding_store_path(),
    ):
        assert "orchestrator-mvp" not in str(path)
        assert "orchestrator-v2" not in str(path)


def test_binding_routing_authority_share_one_config_namespace(
    isolated_xdg: dict[str, Path],
) -> None:
    """All owner config resolves consistently under the one namespace."""
    parents = {
        get_user_routing_path().parent,
        get_owner_mode_path().parent,
        get_control_plane_config_path().parent,
        get_binding_store_path().parent,
    }
    assert parents == {isolated_xdg["XDG_CONFIG_HOME"] / "saberops"}
    assert get_default_projects_path().parent == isolated_xdg["XDG_STATE_HOME"] / "saberops"


def test_xdg_overrides_remain_authoritative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit XDG_* bases change the base; the saberops segment stays fixed."""
    state_base = tmp_path / "custom-state"
    config_base = tmp_path / "custom-config"
    for path in (state_base, config_base):
        path.mkdir(parents=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(state_base))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_base))
    assert get_default_db_path() == state_base / "saberops" / "orchestrator.db"
    assert get_user_routing_path() == config_base / "saberops" / "routing.json"


def test_legacy_state_not_selected_for_fresh_install(
    isolated_xdg: dict[str, Path],
) -> None:
    """Legacy dirs exist but defaults never point at them."""
    legacy_state = isolated_xdg["XDG_STATE_HOME"] / "orchestrator-mvp"
    legacy_config = isolated_xdg["XDG_CONFIG_HOME"] / "orchestrator-v2"
    legacy_state.mkdir(parents=True, exist_ok=True)
    legacy_config.mkdir(parents=True, exist_ok=True)
    assert "orchestrator-mvp" not in str(get_default_db_path())
    assert "orchestrator-v2" not in str(get_user_routing_path())
    assert saberops_paths.is_legacy_path(legacy_state / "orchestrator.db") is True
    assert saberops_paths.is_legacy_path(get_default_db_path()) is False


def test_existing_legacy_db_not_modified_by_starting_saberops(
    isolated_xdg: dict[str, Path],
) -> None:
    """Simply starting SaberOps (default paths) leaves legacy state untouched."""
    legacy_db = isolated_xdg["XDG_STATE_HOME"] / "orchestrator-mvp" / "orchestrator.db"
    legacy_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(legacy_db))
    try:
        conn.execute("CREATE TABLE runs (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO runs (id) VALUES ('run_legacy')")
        conn.commit()
    finally:
        conn.close()
    # user_version stays 0: genuine legacy marker.
    assert get_db_schema_version(legacy_db) == 0
    before_hash = _file_hash(legacy_db)
    before_mtime = legacy_db.stat().st_mtime_ns

    # Starting SaberOps at defaults creates/use the NEW namespace only.
    fresh_db = Database(get_default_db_path())
    assert fresh_db.db_path != legacy_db.resolve()
    assert get_db_schema_version(fresh_db.db_path) == DB_SCHEMA_VERSION
    fresh_db2 = Database()
    assert fresh_db2.db_path == get_default_db_path().resolve()

    assert _file_hash(legacy_db) == before_hash
    assert legacy_db.stat().st_mtime_ns == before_mtime
    assert get_db_schema_version(legacy_db) == 0


def test_legacy_config_not_modified_by_starting_saberops(
    isolated_xdg: dict[str, Path],
) -> None:
    """Default config resolution never reads or writes legacy documents."""
    legacy_routing = isolated_xdg["XDG_CONFIG_HOME"] / "orchestrator-v2" / "routing.json"
    legacy_routing.parent.mkdir(parents=True, exist_ok=True)
    legacy_routing.write_text('{"legacy": true}', encoding="utf-8")
    before_hash = _file_hash(legacy_routing)
    before_mtime = legacy_routing.stat().st_mtime_ns

    assert get_user_routing_path() != legacy_routing
    assert not get_user_routing_path().exists()
    assert get_owner_mode_path() != (
        isolated_xdg["XDG_CONFIG_HOME"] / "orchestrator-v2" / "mode.json"
    )

    assert _file_hash(legacy_routing) == before_hash
    assert legacy_routing.stat().st_mtime_ns == before_mtime


def test_database_schema_identity_deterministic(tmp_path: Path) -> None:
    """Fresh databases are stamped deterministically with the schema version."""
    db_path = tmp_path / "fresh.db"
    Database(db_path)
    assert get_db_schema_version(db_path) == DB_SCHEMA_VERSION == 1
    # Reopening the stamped database is stable and unmodified.
    before_hash = _file_hash(db_path)
    Database(db_path)
    assert get_db_schema_version(db_path) == DB_SCHEMA_VERSION
    assert _file_hash(db_path) == before_hash


def test_database_legacy_schema_fails_closed(tmp_path: Path) -> None:
    """A legacy (user_version 0) database fails closed on writable open."""
    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy))
    try:
        conn.execute("CREATE TABLE runs (id TEXT PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()
    assert get_db_schema_version(legacy) == 0
    before_hash = _file_hash(legacy)
    with pytest.raises(DatabaseSchemaError):
        Database(legacy)
    # Fail-closed means no mutation.
    assert _file_hash(legacy) == before_hash
    assert get_db_schema_version(legacy) == 0


def test_database_future_schema_fails_closed(tmp_path: Path) -> None:
    """A future/unknown schema version fails closed without mutation."""
    future = tmp_path / "future.db"
    Database(future)
    conn = sqlite3.connect(str(future))
    try:
        conn.execute(f"PRAGMA user_version = {DB_SCHEMA_VERSION + 1}")
        conn.commit()
    finally:
        conn.close()
    assert get_db_schema_version(future) == DB_SCHEMA_VERSION + 1
    before_hash = _file_hash(future)
    with pytest.raises(DatabaseSchemaError):
        Database(future)
    assert _file_hash(future) == before_hash


def test_doctor_database_check_fails_on_legacy_schema(tmp_path: Path) -> None:
    """Doctor truthfully reports legacy/unsupported database schemas."""
    from saberops.cli import _check_database

    legacy = tmp_path / "legacy-doctor.db"
    conn = sqlite3.connect(str(legacy))
    try:
        conn.execute("CREATE TABLE runs (id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE quota_state (provider TEXT, pool TEXT)")
        conn.commit()
    finally:
        conn.close()
    finding, _ = _check_database(legacy)
    assert finding.severity == "FAIL"
    assert "user_version" in finding.message


def test_no_default_path_carries_legacy_segments(
    isolated_xdg: dict[str, Path],
) -> None:
    """One coherent namespace: no default carries orchestrator-mvp/v2."""
    assert os.environ.get("XDG_STATE_HOME") == str(isolated_xdg["XDG_STATE_HOME"])
    candidates = [
        get_default_db_path(),
        get_user_routing_path(),
        get_owner_mode_path(),
        get_control_plane_config_path(),
        get_binding_store_path(),
        get_default_projects_path(),
        owner_state_dir(),
        projects_state_root(),
    ]
    for path in candidates:
        assert "orchestrator-mvp" not in str(path), str(path)
        assert "orchestrator-v2" not in str(path), str(path)


# ---------------------------------------------------------------------------
# --- folded from tests/test_f18_self_update.py (F18) ---
# ---------------------------------------------------------------------------

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@localhost",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@localhost",
    "PATH": "/usr/bin:/bin",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=GIT_ENV,
    ).stdout.strip()


def _commit(repo: Path, name: str, text: str = "x\n") -> str:
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "engine"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "a.txt")
    return repo


def _record_gate(
    repo: Path,
    sha: str,
    *,
    outcome: str = "PASS",
    profile: str = "full",
    kind: GateKind = GateKind.G3,
) -> None:
    append_entry(
        history_path(repo / ".git"),
        GateHistoryEntry(
            kind=kind,
            producer="engine",
            head_sha=sha,
            outcome=outcome,
            profile=profile,
        ),
    )


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("state", "config", "cache", "data", "home"):
        (tmp_path / name).mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    yield


def _db(tmp_path: Path) -> object:
    from saberops.db import Database

    return Database(tmp_path / "owner.db")


def _probe_sequence(*versions: str) -> Callable[[Path], str]:
    seen: list[str] = list(versions)

    def probe(_repo: Path) -> str:
        if not seen:
            return versions[-1]
        return seen.pop(0)

    return probe


def _installer(installs: list[Path]) -> Callable[[Path], tuple[bool, str]]:
    def install(root: Path) -> tuple[bool, str]:
        installs.append(root)
        return True, ""

    return install


def test_reinstalls_an_accepted_green_commit_and_reports_both_versions(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    accepted = _commit(repo, "b.txt")
    _record_gate(repo, accepted)
    order: list[str] = []
    installed: list[Path] = []
    states = iter(
        [
            SimpleNamespace(paused_jobs=("job-1", "job-2")),
            SimpleNamespace(paused_jobs=()),
        ]
    )

    def pause(_db: object, **_kwargs: object) -> object:
        order.append("pause")
        return next(states)

    def resume(_db: object, **_kwargs: object) -> None:
        order.append("resume")

    def install(root: Path) -> tuple[bool, str]:
        order.append("install")
        installed.append(root)
        assert _git(root, "rev-parse", "HEAD") == accepted
        return True, "installed"

    result = perform_self_update(
        _db(tmp_path),
        repo=repo,
        install=install,
        version_probe=_probe_sequence("orch 0.5.0", "orch 0.6.0"),
        pause=pause,
        resume=resume,
    )
    assert result.ok is True
    assert result.code == "updated"
    assert result.commit == accepted
    assert result.old_version == "orch 0.5.0"
    assert result.new_version == "orch 0.6.0"
    assert result.paused_jobs == ("job-1", "job-2")
    assert order == ["pause", "install", "resume"]
    assert installed == [repo.resolve()]
    marker = read_restart_marker()
    assert marker["revision"] == accepted
    assert marker["previous_revision"] == accepted


def test_refuses_a_commit_that_is_not_on_the_target_branch(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "side")
    side = _commit(repo, "side.txt")
    _record_gate(repo, side)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "b.txt")
    installs: list[Path] = []
    result = perform_self_update(
        _db(tmp_path),
        repo=repo,
        commit=side,
        install=_installer(installs),
        pause=lambda *_a, **_k: SimpleNamespace(paused_jobs=()),
        resume=lambda *_a, **_k: None,
    )
    assert result.ok is False
    assert result.code == "commit_not_accepted"
    assert installs == []


def test_refuses_a_commit_without_a_passing_full_gate(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    accepted = _commit(repo, "b.txt")
    _record_gate(repo, accepted, outcome="VALIDATION_FAILURE")
    installs: list[Path] = []
    result = perform_self_update(
        _db(tmp_path),
        repo=repo,
        install=_installer(installs),
        pause=lambda *_a, **_k: SimpleNamespace(paused_jobs=()),
        resume=lambda *_a, **_k: None,
    )
    assert result.ok is False
    assert result.code == "no_full_gate"
    assert installs == []


@pytest.mark.parametrize(
    ("outcome", "profile", "kind"),
    [
        ("PASS", "fast", GateKind.G3),
        ("PASS", "full", GateKind.G1),
        ("TIMEOUT", "full", GateKind.MAIN_GATE),
    ],
)
def test_only_a_full_gate_pass_on_the_exact_sha_counts(
    tmp_path: Path, outcome: str, profile: str, kind: GateKind
) -> None:
    repo = _repo(tmp_path)
    accepted = _commit(repo, "b.txt")
    _record_gate(repo, accepted, outcome=outcome, profile=profile, kind=kind)
    assert full_gate_evidence(repo.resolve(), accepted) is None
    result = perform_self_update(
        _db(tmp_path),
        repo=repo,
        install=lambda root: (True, ""),
        pause=lambda *_a, **_k: SimpleNamespace(paused_jobs=()),
        resume=lambda *_a, **_k: None,
    )
    assert result.code == "no_full_gate"


def test_a_flaky_full_gate_pass_is_green(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    accepted = _commit(repo, "b.txt")
    _record_gate(repo, accepted, outcome="FLAKY_PASS")
    assert full_gate_evidence(repo.resolve(), accepted) is not None


def test_refuses_a_commit_that_is_not_checked_out(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    accepted = _commit(repo, "b.txt")
    _record_gate(repo, accepted)
    _commit(repo, "c.txt")
    installs: list[Path] = []
    result = perform_self_update(
        _db(tmp_path),
        repo=repo,
        commit=accepted,
        install=_installer(installs),
        pause=lambda *_a, **_k: SimpleNamespace(paused_jobs=()),
        resume=lambda *_a, **_k: None,
    )
    assert result.code == "checkout_mismatch"
    assert installs == []


def test_refuses_a_dirty_checkout(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    accepted = _git(repo, "rev-parse", "HEAD")
    _record_gate(repo, accepted)
    (repo / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
    installs: list[Path] = []
    result = perform_self_update(
        _db(tmp_path),
        repo=repo,
        install=_installer(installs),
        pause=lambda *_a, **_k: SimpleNamespace(paused_jobs=()),
        resume=lambda *_a, **_k: None,
    )
    assert result.code == "dirty_worktree"
    assert installs == []


def test_a_failed_install_resumes_the_gate_and_leaves_no_marker(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    accepted = _git(repo, "rev-parse", "HEAD")
    _record_gate(repo, accepted)
    order: list[str] = []

    def pause(*_args: object, **_kwargs: object) -> object:
        order.append("pause")
        return SimpleNamespace(paused_jobs=("job-1",))

    def resume(*_args: object, **_kwargs: object) -> None:
        order.append("resume")

    result = perform_self_update(
        _db(tmp_path),
        repo=repo,
        install=lambda _root: (False, "pip exploded"),
        version_probe=_probe_sequence("orch 0.5.0"),
        pause=pause,
        resume=resume,
    )
    assert result.ok is False
    assert result.code == "install_failed"
    assert order == ["pause", "resume"]
    assert result.evidence["install_output"] == "pip exploded"
    assert read_restart_marker() == {}


def test_refuses_to_install_when_running_workers_cannot_be_parked(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    accepted = _git(repo, "rev-parse", "HEAD")
    _record_gate(repo, accepted)
    installs: list[Path] = []

    def pause(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("cannot stop worker")

    result = perform_self_update(
        _db(tmp_path),
        repo=repo,
        install=_installer(installs),
        pause=pause,
        resume=lambda *_a, **_k: None,
    )
    assert result.code == "pause_failed"
    assert installs == []


def test_not_a_repository_is_refused(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    result = perform_self_update(
        _db(tmp_path),
        repo=plain,
        install=lambda _root: (True, ""),
        pause=lambda *_a, **_k: SimpleNamespace(paused_jobs=()),
        resume=lambda *_a, **_k: None,
    )
    assert result.code == "not_a_repository"


def test_cli_reports_a_refusal_and_never_runs_an_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from saberops.cli import main
    from saberops.self_update import SelfUpdateResult

    def fake(db: object, **kwargs: object) -> SelfUpdateResult:
        return SelfUpdateResult(
            ok=False, code="no_full_gate", summary="not green", commit="abc"
        )

    monkeypatch.setattr("saberops.self_update.perform_self_update", fake)
    assert main(["self-update", "--repo", str(tmp_path), "--json"]) == 1


# ---------------------------------------------------------------------------
# The restart keeps a running job (F17 pause path)
# ---------------------------------------------------------------------------

pytestmark_rig = pytest.mark.packaged_routing_default


@pytest.mark.packaged_routing_default
def test_self_update_parks_and_resumes_a_running_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from lifecycle_rig import RigEnvironment, build_lifecycle_rig

    from saberops.capacity.loop import run_scheduler_loop
    from saberops.jobs.models import JobState, WaitingReason
    from saberops.jobs.service import get_job, submit_job
    from saberops.mcp.lease import OrchestratorLease
    from saberops.model_access.readiness_service import ReadinessService
    from saberops.models import RunStatus
    from saberops.paths import owner_state_dir
    from saberops.pause_work import resume_work
    from saberops.runtime_gate import (
        evaluate_gate,
        mark_presence_known,
    )

    rig: RigEnvironment = build_lifecycle_rig(tmp_path / "rig", monkeypatch)
    monkeypatch.delenv("SABEROPS_RUNTIME_GATE", raising=False)
    try:
        lease = OrchestratorLease()
        lease.configure_database(Path(rig.db().db_path))
        assert lease.acquire() is True
        lease.touch()
        mark_presence_known()

        def tick() -> object:
            readiness = ReadinessService.for_owner_state(owner_state_dir())
            return run_scheduler_loop(rig.db(), once=True, readiness_service=readiness)

        def wait(predicate: Callable[[], bool], timeout: float = 180.0) -> None:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if predicate():
                    return
                time.sleep(0.2)
            pytest.fail("condition did not become true")

        rig.set_worker_mode("hang", hang_seconds=180)
        db = rig.db()
        submitted = submit_job(db, repo=rig.repo, goal="survive the engine update").job

        def dispatched() -> bool:
            tick()
            current = get_job(db, submitted.job_id)
            return bool(current and current.current_run_id)

        wait(dispatched)
        job = get_job(db, submitted.job_id)
        assert job is not None and job.current_run_id
        run_id = job.current_run_id

        def worker_started() -> bool:
            from saberops.supervisor import RunSupervisor

            owner, _ = RunSupervisor(db=db).owner_evidence(run_id)
            sup = db.get_supervision(run_id)
            return bool(owner and sup and sup.worker_pid and sup.worker_identity)

        wait(worker_started)
        attempt = db.get_attempts_for_run(run_id)[-1]
        worktree = Path(attempt.worktree_path)
        marker = worktree / "unfinished-work.txt"
        marker.write_text("preserved\n", encoding="utf-8")

        # The engine repository stands in for the SaberOps checkout; the rig's
        # jobs live in their own store, so only the guarded order and the real
        # F17 pause/resume path are exercised here.
        engine = tmp_path / "engine-repo"
        engine.mkdir()
        _git(engine, "init", "-q", "-b", "main")
        accepted = _commit(engine, "engine.txt")
        _record_gate(engine, accepted)
        result = perform_self_update(
            db,
            repo=engine,
            install=lambda _root: (True, "installed"),
            version_probe=_probe_sequence("orch 0.5.0", "orch 0.6.0"),
        )
        assert result.ok is True
        assert submitted.job_id in result.paused_jobs

        parked = get_job(db, submitted.job_id)
        assert parked is not None
        assert parked.state is JobState.QUEUED
        assert parked.waiting_reason is WaitingReason.PAUSED
        assert parked.resume_from is not None
        assert parked.resume_from.run_id == run_id
        run = db.get_run(run_id)
        assert run is not None and run.status is RunStatus.PREEMPTED
        assert marker.read_text(encoding="utf-8") == "preserved\n"
        assert worktree.exists()
        # The pause was released by self-update; the work was never discarded.
        assert evaluate_gate(db=db).closed is False
        assert evaluate_gate(db=db).reason is None

        rig.set_worker_mode("commit", target_file="done.txt", content="ok\n")

        def redispatched() -> bool:
            tick()
            current = get_job(db, submitted.job_id)
            return bool(
                current
                and (
                    current.current_run_id != run_id
                    or current.state is JobState.SUCCEEDED
                )
            )

        wait(redispatched)
        current = get_job(db, submitted.job_id)
        assert current is not None
        assert current.state is JobState.SUCCEEDED or current.current_run_id != run_id
    finally:
        try:
            OrchestratorLease().release()
        except Exception:
            pass
        try:
            resume_work(rig.db(), by="test-cleanup")
        except Exception:
            pass


def test_pause_reason_is_a_named_gate_reason() -> None:
    from saberops.runtime_gate import PAUSE_REASON_LABELS, PauseReason

    assert PauseReason.SELF_UPDATE.value == "self_update"
    assert PauseReason.SELF_UPDATE.value in PAUSE_REASON_LABELS


# ---------------------------------------------------------------------------
# --- folded from tests/test_h36_fresh_install.py (H36) ---
# ---------------------------------------------------------------------------

#: The two answers the walkthrough asks the owner for in this test.  The check
#: command only proves the worker's file exists, so no vendor is involved.
CHECK_COMMAND = (
    f"{sys.executable} -c 'import pathlib; assert pathlib.Path(\"app.py\").is_file()'"
)


QUOTA_PERCENT = "80"


#: A leftover placeholder the walkthrough itself supplies rather than the owner.
CHECK_COMMAND_PLACEHOLDER = "__CHECK_COMMAND__"


ANSWER_PLACEHOLDERS = {
    "<number from 0 to 100>": QUOTA_PERCENT,
    "<percent>": QUOTA_PERCENT,
}


JOB_GOAL = "Add a short greeting to the toy repository"


JOB_ACCEPTANCE = "the check command passes and fake_worker_output.txt exists"


SETUP_TIMEOUT_SECONDS = 120.0


@pytest.mark.packaged_routing_default
@pytest.mark.slow
@dataclass
class FreshInstallStore:
    """An empty owner store, a clean toy repository, and fake CLI shims."""

    root: Path
    home_dir: Path
    state_home: Path
    config_home: Path
    cache_home: Path
    data_home: Path
    bin_dir: Path
    repo: Path
    base_sha: str

    @property
    def state_dir(self) -> Path:
        return self.state_home / "saberops"

    def db(self) -> Database:
        return Database()


def _build_fresh_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FreshInstallStore:
    """Create the environment a clean checkout installs into: nothing else."""
    home_dir = tmp_path / "home"
    state_home = tmp_path / "state"
    config_home = tmp_path / "config"
    cache_home = tmp_path / "cache"
    data_home = tmp_path / "data"
    bin_dir = tmp_path / "bin"
    for directory in (home_dir, state_home, config_home, cache_home, data_home, bin_dir):
        directory.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    monkeypatch.setenv("TMPDIR", "/var/tmp")
    # The test host is not the owner's machine; host memory pressure from other
    # lanes must not park this lane's first job, and the host disk floor belongs
    # to the host rather than to the setup flow under test.
    monkeypatch.setenv("SABEROPS_GATE_MEMORY_GUARD", "0")
    monkeypatch.setenv("SABEROPS_GATE_MIN_FREE_GB", "0")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    for var in (
        "SABEROPS_PROFILE",
        "ORCH_ACCESS_STORE",
        "ORCH_ACCESS_MODELS_STORE",
        "ORCH_BINDING_STORE",
        "ORCH_READINESS_STORE",
        "ORCH_EXECUTABLE",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "ORCH_FAKE_WORKER_MODE",
        "ORCH_FAKE_WORKER_HANG_SECONDS",
        "ORCH_FAKE_WORKER_EXIT_CODE",
        "ORCH_FAKE_WORKER_FILE",
        "ORCH_FAKE_WORKER_CONTENT",
        "ORCH_FAKE_REVIEWER_VERDICT",
    ):
        monkeypatch.delenv(var, raising=False)

    state_dir = state_home / "saberops"
    state_dir.mkdir(parents=True, exist_ok=True)
    for cli_name in ("codex", "opencode", "claude"):
        _install_shim(bin_dir, cli_name, state_dir)

    repo, base_sha = create_toy_repo(tmp_path)
    # The deterministic fake worker commits and the fake reviewer passes.
    (state_dir / "fake-worker-mode.json").write_text(
        json.dumps({"mode": "commit"}), encoding="utf-8"
    )
    (state_dir / "fake-reviewer-mode.json").write_text(
        json.dumps({"verdict": "PASS"}), encoding="utf-8"
    )
    return FreshInstallStore(
        root=tmp_path,
        home_dir=home_dir,
        state_home=state_home,
        config_home=config_home,
        cache_home=cache_home,
        data_home=data_home,
        bin_dir=bin_dir,
        repo=repo,
        base_sha=base_sha,
    )


def _walkthrough_argv(command: str) -> list[list[str]]:
    """Turn one walkthrough command into the argv list(s) it names.

    The walkthrough renders exact shell commands, including one ``&&`` chain.
    A placeholder that is the owner's answer is filled with this test's answer;
    nothing else is rewritten.
    """
    prepared = command.replace("'<check command>'", CHECK_COMMAND_PLACEHOLDER)
    prepared = prepared.replace("<check command>", CHECK_COMMAND_PLACEHOLDER)
    for placeholder, answer in ANSWER_PLACEHOLDERS.items():
        prepared = prepared.replace(placeholder, answer)
    segments: list[list[str]] = []
    for segment in prepared.split(" && "):
        argv = shlex.split(segment)
        argv = [CHECK_COMMAND if part == CHECK_COMMAND_PLACEHOLDER else part for part in argv]
        assert argv[:1] == ["orch"], f"the walkthrough printed a non-orch command: {command}"
        segments.append(argv[1:])
    return segments


def _run_walkthrough_until_ready(store: FreshInstallStore) -> tuple[list[str], list[str]]:
    """Follow the live walkthrough one step at a time until preflight is green."""
    executed: list[str] = []
    keys: list[str] = []
    walkthrough = build_walkthrough(store.repo)
    assert not walkthrough.ready, "a fresh store must not start ready"
    assert walkthrough.next_step is not None, walkthrough
    for _ in range(30):
        step = walkthrough.next_step
        if step is None:
            break
        assert step.command, f"step {step.key} has no command to follow"
        for argv in _walkthrough_argv(step.command):
            assert argv, step.command
            if argv[0] == "scheduler":
                # The walkthrough names ``orch scheduler start``; run exactly
                # that.  Most steps are short commands; this one stays running.
                assert argv == ["scheduler", "start"], argv
                assert cli_main(argv) == 0
            else:
                assert cli_main(argv) == 0, (step.key, step.command, argv)
            executed.append(" ".join(argv))
        keys.append(step.key)
        walkthrough = build_walkthrough(store.repo)
    assert walkthrough.ready, [
        (step.key, step.command) for step in walkthrough.steps if not step.done
    ]
    return executed, keys


def _stop_background_scheduler() -> None:
    from saberops.capacity.loop import stop_scheduler

    stop_scheduler(Database())


def _wait_for_terminal(db: Database, job_id: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = get_job(db, job_id)
        assert job is not None
        if job.state.value in {"SUCCEEDED", "FAILED", "CANCELLED"}:
            return
        time.sleep(0.05)
    job = get_job(db, job_id)
    raise AssertionError(f"job did not reach a final state: {job.state if job else None}")


@pytest.mark.packaged_routing_default
@pytest.mark.slow
def test_fresh_install_reaches_a_green_preflight_and_first_accepted_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _build_fresh_store(tmp_path, monkeypatch)
    try:
        assert not (store.state_dir / "orchestrator.db").exists()
        executed, keys = _run_walkthrough_until_ready(store)
        assert executed, "the walkthrough must have taken at least one step"
        assert {"build_route", "reviewer_route", "check_command", "scheduler"} <= set(keys), (
            keys
        )

        # The planner-visible preflight agrees with the walkthrough.
        db = store.db()
        lease = OrchestratorLease(store.state_dir / "mcp-orchestrator.lock", holder="fresh-install")
        context = ServerContext(
            db_path=db.db_path,
            questions_store=store.state_dir / "questions.json",
            config_ledger_path=store.state_dir / "config-ledger.jsonl",
            evidence=EvidenceRoots(roots=(store.root,)),
            ledger=EventLedger(store.state_dir / "events.jsonl"),
            lease=lease,
        )
        registry = build_default_registry(context)
        reported = registry.call("preflight", {"repo": str(store.repo)})
        assert reported["ready"] is True, reported
        assert [f for f in reported["findings"] if f["severity"] == "FAIL"] == []
        assert [f for f in collect_preflight(store.repo) if f.severity == "FAIL"] == []

        # The first job is submitted through the MCP tool the skill names.
        assert lease.acquire(), "the fresh store must accept the planner's lease"
        submitted = registry.call(
            "submit_job",
            {
                "repo": str(store.repo),
                "goal": JOB_GOAL,
                "acceptance": JOB_ACCEPTANCE,
                "idempotency_key": "h36-fresh-install-first-job",
            },
        )
        assert submitted["created"] is True, submitted

        _wait_for_terminal(db, submitted["job_id"], SETUP_TIMEOUT_SECONDS)
        job = get_job(db, submitted["job_id"])
        assert job is not None and job.state.value == "SUCCEEDED", (
            None if job is None else (job.state, job.failure_reason)
        )
        assert job.current_run_id is not None

        accepted = AcceptEngine(db=db).accept_run(job.current_run_id)
        assert accepted.accepted, accepted
        assert accepted.final_sha
        assert (store.repo / "fake_worker_output.txt").is_file()
    finally:
        _stop_background_scheduler()


@pytest.mark.packaged_routing_default
@pytest.mark.slow
def test_walkthrough_commands_only_name_the_setup_vocabulary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard the parser above: the walkthrough never prints a shell escape."""
    store = _build_fresh_store(tmp_path, monkeypatch)
    walkthrough = build_walkthrough(store.repo)
    allowed = {"access", "posture", "routing", "reviewer", "project", "quota", "scheduler"}
    seen: set[str] = set()
    for step in walkthrough.steps:
        if not step.command:
            continue
        for argv in _walkthrough_argv(step.command):
            seen.add(argv[0])
    assert seen <= allowed, seen - allowed
