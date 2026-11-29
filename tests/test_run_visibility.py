"""C9 tests: run visibility for project-scoped CLI and Web Runs page."""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

from saberops.cli import main
from saberops.cli import main as orch_main
from saberops.config import RunConfig, resolve_run_config
from saberops.db import Database, current_iso_timestamp
from saberops.db import get_default_db_path as _h63_get_default_db_path
from saberops.jobs.models import JobRequirements, JobState
from saberops.jobs.service import get_job, list_jobs, owner_action_view, submit_job
from saberops.jobs.store import get_job as _h63_get_job
from saberops.jobs.store import (
    mark_dispatched,
    pending_steering_notes_for_run,
    reconcile_transition,
)
from saberops.mcp.errors import MCP_NOT_FOUND, InvalidParamsError
from saberops.mcp.evidence import EvidenceRoots
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.ledger import EventLedger
from saberops.mcp.protocol import McpServer
from saberops.mcp.tail import (
    MAX_TAIL_BYTES,
    TailCursor,
    parse_cursor,
    strip_terminal_control,
    tail_run,
)
from saberops.mcp.tools import READ_TOOLS, TOOL_NAMES, ServerContext
from saberops.models import Attempt, AttemptStatus, CheckResult, Run, RunStatus, Tier
from saberops.paths import get_default_db_path
from saberops.provenance import mint_run_provenance
from saberops.run_creation import RunRequest, resolve_effective_run_config
from saberops.runtime import project_db_path_for_repo
from saberops.steering import record_steering_delivery
from saberops.supervisor import RunSupervisor
from saberops.watch import (
    DEFAULT_SESSION_BASE,
    Tmux,
    WatchError,
    WindowAction,
    apply_window_actions,
    default_session_name,
    plan_window_actions,
    render_summary,
    resolve_session_name,
)


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "c9@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "C9"], cwd=path, check=True)
    (path / "README.md").write_text(f"# {path.name}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, sub in (
        ("XDG_STATE_HOME", "state"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_CACHE_HOME", "cache"),
    ):
        d = tmp_path / sub
        d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(name, str(d))
    monkeypatch.delenv("SABEROPS_PROFILE", raising=False)
    return tmp_path


def test_runs_visible_in_cli_for_second_project_from_fresh_store(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_repo(isolated_env / "proj1")
    proj2 = _make_repo(isolated_env / "proj2")

    db2_path = project_db_path_for_repo(proj2)
    db2 = Database(db2_path)
    db2.create_run(
        Run(
            id="run_c9_proj2_fail",
            task="c9 visible failed task",
            target_repo=str(proj2),
            gate_command="true",
            base_commit="0000000",
            training_allowed=False,
            created_at=current_iso_timestamp(),
            status=RunStatus.FAILED,
            tier=Tier.T1,
        )
    )

    code = main(["list", "--repo", str(proj2)])
    out = capsys.readouterr().out
    assert code == 0
    assert str(db2_path) in out
    assert "run_c9_proj2_fail" in out


def test_list_names_the_store_it_reads_without_repo_state(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    non_repo = isolated_env / "plain-dir"
    non_repo.mkdir()
    monkeypatch.chdir(non_repo)

    default_db_path = get_default_db_path()
    code = main(["list"])
    empty_out = capsys.readouterr().out
    assert code == 0
    assert str(default_db_path) in empty_out

    default_db = Database(default_db_path)
    default_db.create_run(
        Run(
            id="run_c9_default_fail",
            task="c9 default store task",
            target_repo=str(non_repo),
            gate_command="true",
            base_commit="0000000",
            training_allowed=False,
            created_at=current_iso_timestamp(),
            status=RunStatus.FAILED,
            tier=Tier.T1,
        )
    )

    code = main(["list"])
    filled_out = capsys.readouterr().out
    assert code == 0
    assert str(default_db_path) in filled_out
    assert "run_c9_default_fail" in filled_out


# ---------------------------------------------------------------------------
# D7: the owner store the scheduler writes to, and the exact owner action
# ---------------------------------------------------------------------------


def test_list_for_a_repo_also_reads_the_owner_store_the_scheduler_writes(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """D7: a scheduled run lives in the owner store; listing must find it."""
    from saberops.db import get_default_db_path
    from saberops.project import compute_project_identity

    repo = _make_repo(isolated_env / "scheduled-proj")
    project_id = compute_project_identity(repo).project_id
    owner_path = get_default_db_path()
    owner_db = Database(owner_path)
    owner_db.create_run(
        Run(
            id="run_d7_owner_store",
            task="d7 scheduled task",
            target_repo=str(repo),
            gate_command="true",
            base_commit="0000000",
            training_allowed=False,
            created_at=current_iso_timestamp(),
            status=RunStatus.COMPLETED,
            tier=Tier.T1,
            project_id=project_id,
        )
    )

    code = main(["list", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "run_d7_owner_store" in out, out
    assert str(owner_path) in out
    assert str(project_db_path_for_repo(repo)) in out


def test_job_get_names_the_exact_owner_action(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D7: ``orch job get`` must surface the same owner action ``wait_job`` does."""
    from saberops import candidate_lifecycle
    from saberops.accept import AcceptEngine
    from saberops.jobs import store as job_store

    db = Database(get_default_db_path())
    job_store.ensure_tables(db)
    repo = _make_repo(isolated_env / "job-get-proj")
    job_store.insert_job(
        db,
        _queued_job("job-d7-owner-action", repo, run_ids=("run_d7_action",)),
    )

    class _Projection:
        candidate_sha = "c0ffee1"
        state = None

    monkeypatch.setattr(
        candidate_lifecycle, "project_candidate_state", lambda _db, _run_id: _Projection()
    )

    class _Eligibility:
        eligible = True

    monkeypatch.setattr(
        AcceptEngine, "check_accept_eligibility", lambda self, run_id: _Eligibility()
    )
    code = main(["job", "get", "job-d7-owner-action", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["result"]["owner_action"] == "orch accept run_d7_action"
    assert payload["result"]["candidate_sha"] == "c0ffee1"

    code = main(["job", "get", "job-d7-owner-action"])
    out = capsys.readouterr().out
    assert code == 0
    assert "Owner action: orch accept run_d7_action" in out
    assert "Candidate  : c0ffee1 (run_d7_action)" in out


def test_job_get_reports_an_accepted_candidate_as_accepted(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D7 residual: an accepted candidate is never "not eligible right now"."""
    from saberops import candidate_lifecycle
    from saberops.accept import AcceptEngine
    from saberops.jobs import store as job_store
    from saberops.models import CandidateState

    db = Database(get_default_db_path())
    job_store.ensure_tables(db)
    repo = _make_repo(isolated_env / "job-get-accepted")
    job_store.insert_job(
        db,
        _queued_job("job-d7-accepted", repo, run_ids=("run_d7_accepted",)),
    )

    class _Projection:
        candidate_sha = "accepted1"
        state = CandidateState.ACCEPTED

    monkeypatch.setattr(
        candidate_lifecycle, "project_candidate_state", lambda _db, _run_id: _Projection()
    )

    class _Eligibility:
        eligible = False

    monkeypatch.setattr(
        AcceptEngine, "check_accept_eligibility", lambda self, run_id: _Eligibility()
    )
    code = main(["job", "get", "job-d7-accepted", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["result"]["candidate_sha"] == "accepted1"
    assert payload["result"]["candidate_state"] == "ACCEPTED"
    assert payload["result"]["owner_action"] is None

    code = main(["job", "get", "job-d7-accepted"])
    out = capsys.readouterr().out
    assert code == 0
    assert "Candidate  : accepted1 (run_d7_accepted)" in out
    assert "Candidate state: ACCEPTED" in out
    assert "accepted" in out.lower()
    assert "not eligible right now" not in out


def _queued_job(job_id: str, repo: Path, *, run_ids: tuple[str, ...] = ()) -> Any:
    """One minimal queued job for store-level tests."""
    from saberops.jobs.models import (
        Job,
        JobRequirements,
        JobState,
        Priority,
        WaitingReason,
    )

    created = current_iso_timestamp()
    return Job(
        job_id=job_id,
        idempotency_key=None,
        caller_id="test",
        repo=str(repo),
        base_ref="main",
        base_sha="0000000",
        goal="d7 owner action",
        acceptance=None,
        requirements=JobRequirements(),
        priority=Priority.NORMAL,
        deadline=None,
        not_before=None,
        state=JobState.QUEUED,
        waiting_reason=WaitingReason.NEW,
        failure_reason=None,
        eta=None,
        eta_confidence=None,
        current_run_id=None,
        run_ids=run_ids,
        created_at=created,
        updated_at=created,
        request_digest=f"digest-{job_id}",
    )


# ---------------------------------------------------------------------------
# --- folded from tests/test_f23_watch.py (F23) ---
# ---------------------------------------------------------------------------

FAKE_TMUX = Path(__file__).resolve().parent / "fixtures" / "fake_tmux.py"


@pytest.mark.packaged_routing_default
class FakeTmux:
    """Install and inspect the fake tmux binary for one test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.root = tmp_path / "fake-tmux"
        self.root.mkdir(parents=True, exist_ok=True)
        shim = tmp_path / "bin" / "fake-tmux"
        shim.parent.mkdir(parents=True, exist_ok=True)
        shim.write_text(
            "#!/bin/sh\n"
            f'exec "{sys.executable}" "{FAKE_TMUX}" "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        monkeypatch.setenv("ORCH_TMUX_BIN", str(shim))
        monkeypatch.setenv("ORCH_FAKE_TMUX_STATE", str(self.root))
        self.shim = shim

    @property
    def state(self) -> dict[str, Any]:
        path = self.root / "state.json"
        if not path.exists():
            return {"sessions": {}}
        return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))

    def windows(self, session: str) -> list[dict[str, Any]]:
        return list(self.state["sessions"][session]["windows"])

    def window_names(self, session: str) -> list[str]:
        return [window["name"] for window in self.windows(session)]

    def calls(self) -> list[list[str]]:
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def create_session(
        self, name: str, *, ours: bool = False, window: str = "foreign"
    ) -> None:
        env = dict(os.environ)
        subprocess.run(
            [str(self.shim), "new-session", "-d", "-s", name, "-n", window, "--", "sleep", "1"],
            check=True,
            env=env,
        )
        if ours:
            subprocess.run(
                [str(self.shim), "set-option", "-t", name, "@saberops_watch", "1"],
                check=True,
                env=env,
            )
        # The direct set-up calls are not part of what the watcher asked for.
        (self.root / "calls.jsonl").write_text("", encoding="utf-8")


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from lifecycle_rig import build_lifecycle_rig

    return build_lifecycle_rig(tmp_path, monkeypatch)


def _submit_running(rig: Any, goal: str, run_id: str) -> str:
    db = rig.db()
    result = submit_job(
        db,
        repo=rig.repo,
        goal=goal,
        acceptance="the change is checked",
        requirements=JobRequirements(),
        caller_id="f23-test",
    )
    assert result.job.state == JobState.QUEUED, result.job
    mark_dispatched(db, result.job.job_id, run_id)
    return result.job.job_id


def _start_watch(rig: Any, capsys: Any, *extra: str) -> int:
    db_path = rig.db().db_path
    code = orch_main(["watch", "--session", "f23-test", "--db", str(db_path), *extra])
    capsys.readouterr()
    return code


@pytest.mark.packaged_routing_default
def test_two_running_jobs_get_two_windows_plus_the_summary(
    rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    fake = FakeTmux(monkeypatch, tmp_path)
    first = _submit_running(rig, "fix the parser", "run_f23_first")
    second = _submit_running(rig, "document the CLI", "run_f23_second")

    assert _start_watch(rig, capsys) == 0
    windows = fake.windows("f23-test")
    assert windows[0]["name"] == "summary"
    assert len(windows) == 3
    by_job = {window["job"]: window for window in windows if window["job"]}
    assert set(by_job) == {first, second}
    for job_id, window in by_job.items():
        assert window["name"].startswith(f"job-{job_id[-8:]}")
    # Each window runs the read-only follow loop for exactly one job.
    for window in by_job.values():
        assert window["argv"][:3] == [sys.executable, "-m", "saberops.cli"]
        assert window["argv"][3:5] == ["watch", "--follow"]
        assert "--job" in window["argv"]
        assert window["job"] in window["argv"]
    # The session carries our marker, so a later run can safely attach.
    assert fake.state["sessions"]["f23-test"]["ours"] is True


@pytest.mark.packaged_routing_default
def test_finished_job_window_is_marked_and_kept(
    rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    fake = FakeTmux(monkeypatch, tmp_path)
    done = _submit_running(rig, "first lane", "run_f23_done")
    still = _submit_running(rig, "second lane", "run_f23_live")
    assert _start_watch(rig, capsys) == 0
    before = {window["job"]: window["name"] for window in fake.windows("f23-test") if window["job"]}

    reconcile_transition(rig.db(), done, to=JobState.SUCCEEDED)
    db_path = rig.db().db_path
    assert (
        orch_main(
            ["watch", "--summary", "--session", "f23-test", "--db", str(db_path), "--once"]
        )
        == 0
    )
    out = capsys.readouterr().out

    after = {window["job"]: window["name"] for window in fake.windows("f23-test") if window["job"]}
    assert after[still] == before[still]
    assert after[done] == f"{before[done]}-ok"
    assert len(after) == 2  # marked, never closed
    assert "SUCCEEDED" in out

    # The job window itself prints the final state and the next owner action.
    assert (
        orch_main(
            [
                "watch",
                "--follow",
                "--job",
                done,
                "--once",
                "--db",
                str(db_path),
                "--interval",
                "0.5",
            ]
        )
        == 0
    )
    follow_out = capsys.readouterr().out
    assert "Final: SUCCEEDED" in follow_out
    assert "Next owner action:" in follow_out
    assert "read-only; keystrokes never reach a worker" in follow_out


@pytest.mark.packaged_routing_default
def test_new_job_adds_a_window_on_the_next_tick(
    rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    fake = FakeTmux(monkeypatch, tmp_path)
    _submit_running(rig, "first lane", "run_f23_one")
    assert _start_watch(rig, capsys) == 0
    assert len([w for w in fake.windows("f23-test") if w["job"]]) == 1

    third = _submit_running(rig, "third lane", "run_f23_three")
    db_path = rig.db().db_path
    assert (
        orch_main(
            ["watch", "--summary", "--session", "f23-test", "--db", str(db_path), "--once"]
        )
        == 0
    )
    capsys.readouterr()
    windows = [window for window in fake.windows("f23-test") if window["job"]]
    assert len(windows) == 2
    assert third in {window["job"] for window in windows}


@pytest.mark.packaged_routing_default
def test_watch_never_delivers_input_to_a_worker(
    rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    fake = FakeTmux(monkeypatch, tmp_path)
    job = _submit_running(rig, "never touched", "run_f23_untouched")
    assert _start_watch(rig, capsys) == 0
    assert (
        orch_main(
            [
                "watch",
                "--follow",
                "--job",
                job,
                "--once",
                "--db",
                str(rig.db().db_path),
            ]
        )
        == 0
    )
    capsys.readouterr()
    for call in fake.calls():
        assert call[0] not in {
            "send-keys",
            "pipe-pane",
            "respawn-pane",
            "respawn-window",
            "set-buffer",
            "paste-buffer",
        }, call
    # No shell or worker CLI is ever the command a window runs.
    for window in fake.windows("f23-test"):
        if window["job"]:
            assert window["argv"][:3] == [sys.executable, "-m", "saberops.cli"]


@pytest.mark.packaged_routing_default
def test_default_session_name_never_collides_with_a_foreign_session(
    rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    fake = FakeTmux(monkeypatch, tmp_path)
    _submit_running(rig, "a lane", "run_f23_collision")
    db_path = rig.db().db_path
    wanted = default_session_name(rig.repo.resolve(), db_path)
    fake.create_session(wanted)

    assert (
        orch_main(["watch", "--repo", str(rig.repo), "--db", str(db_path)]) == 0
    )
    capsys.readouterr()
    chosen = f"{wanted}-2"
    assert chosen in fake.state["sessions"]
    assert fake.state["sessions"][chosen]["ours"] is True
    # The foreign session is untouched: same single window, no marker.
    assert fake.window_names(wanted) == ["foreign"]
    assert fake.state["sessions"][wanted]["ours"] is False
    for call in fake.calls():
        if call[0] in ("new-window", "rename-window", "kill-session", "send-keys"):
            target = call[call.index("-t") + 1] if "-t" in call else ""
            assert target.split(":", 1)[0] != wanted, call


@pytest.mark.packaged_routing_default
def test_explicit_foreign_session_is_refused_without_touching_it(
    rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    fake = FakeTmux(monkeypatch, tmp_path)
    _submit_running(rig, "a lane", "run_f23_foreign")
    fake.create_session("firstmate")
    db_path = rig.db().db_path

    code = orch_main(["watch", "--session", "firstmate", "--db", str(db_path)])
    captured = capsys.readouterr()
    assert code == 2
    assert "not created by orch watch" in captured.err
    assert fake.window_names("firstmate") == ["foreign"]
    assert fake.state["sessions"]["firstmate"]["ours"] is False
    assert not any(
        call[0] in ("new-window", "rename-window", "kill-session", "send-keys", "set-option")
        for call in fake.calls()
    )


@pytest.mark.packaged_routing_default
def test_existing_own_session_is_reused(
    rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    fake = FakeTmux(monkeypatch, tmp_path)
    _submit_running(rig, "a lane", "run_f23_reuse")
    assert _start_watch(rig, capsys) == 0
    windows_before = fake.window_names("f23-test")
    calls_before = len(fake.calls())

    assert _start_watch(rig, capsys) == 0
    assert fake.window_names("f23-test") == windows_before
    new_calls = fake.calls()[calls_before:]
    assert not any(call[0] == "new-session" for call in new_calls)


@pytest.mark.packaged_routing_default
def test_without_tmux_the_summary_names_what_to_follow_and_monitor_takes_over(
    rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    monkeypatch.setenv("ORCH_TMUX_BIN", str(tmp_path / "no-such-tmux"))
    first = _submit_running(rig, "first lane", "run_f23_fallback")
    _submit_running(rig, "second lane", "run_f23_fallback_two")
    db_path = rig.db().db_path

    code = orch_main(["watch", "--db", str(db_path)])
    captured = capsys.readouterr()
    assert code == 0
    assert "tmux is not installed" in captured.err
    assert "--job ID" in captured.err
    assert first in captured.out

    db = Database(db_path)
    db.create_run(
        Run(
            id="run_f23_fallback",
            task="fallback lane",
            target_repo=str(rig.repo),
            base_commit=rig.base_sha,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.RUNNING,
            created_at="2026-11-19T10:00:00+00:00",
        )
    )
    db.record_event(
        "run_f23_fallback", "worker_started", payload={"provider": "codex", "attempt": 1}
    )
    assert (
        orch_main(
            ["watch", "--follow", "--job", first, "--once", "--db", str(db_path)]
        )
        == 0
    )
    follow_out = capsys.readouterr().out
    assert "· worker_started" in follow_out
    assert "codex" in follow_out

    code = orch_main(
        [
            "watch",
            "--job",
            first,
            "--db",
            str(db_path),
            "--timeout",
            "0.05",
            "--interval",
            "0.5",
        ]
    )
    captured = capsys.readouterr()
    assert "following" in captured.err
    assert "`orch report run_f23_fallback --follow`" in captured.err
    assert "Run run_f23_fallback" in captured.out
    assert code in (0, 2)


@pytest.mark.packaged_routing_default
def test_session_name_resolution_is_safe_and_deterministic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeTmux(monkeypatch, tmp_path)
    tmux = Tmux()
    assert resolve_session_name(tmux, "saberops-watch-x", explicit=False) == "saberops-watch-x"
    fake.create_session("saberops-watch-x")
    assert resolve_session_name(tmux, "saberops-watch-x", explicit=False) == "saberops-watch-x-2"
    with pytest.raises(WatchError):
        resolve_session_name(tmux, "saberops-watch-x", explicit=True)
    with pytest.raises(WatchError):
        resolve_session_name(tmux, "bad name", explicit=True)
    fake.create_session("saberops-watch-x-2", ours=True)
    assert resolve_session_name(tmux, "saberops-watch-x-2", explicit=True) == "saberops-watch-x-2"
    assert default_session_name(tmp_path, tmp_path / "x.db").startswith(DEFAULT_SESSION_BASE)


@pytest.mark.packaged_routing_default
def test_plan_window_actions_creates_then_marks(
    rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeTmux(monkeypatch, tmp_path)
    job_id = _submit_running(rig, "apply the change", "run_f23_plan")
    job = next(job for job in list_jobs(rig.db()) if job.job_id == job_id)
    expected_label = f"job-{job.job_id[-8:]}-apply-the-change"
    assert plan_window_actions([job], [("summary", None)]) == [
        WindowAction("create", job.job_id, expected_label, expected_label)
    ]

    tmux = Tmux()
    tmux.new_session("f23-unit", [sys.executable, "-c", "pass"])
    tmux.mark_session_ours("f23-unit")
    apply_window_actions(
        tmux,
        "f23-unit",
        plan_window_actions([job], tmux.list_windows("f23-unit")),
        db_path=rig.db().db_path,
        interval=2.0,
    )
    assert len(fake.windows("f23-unit")) == 2
    assert fake.windows("f23-unit")[0]["job"] is None  # summary window

    reconcile_transition(rig.db(), job_id, to=JobState.FAILED, failure_reason="RUN_FAILED")
    failed = next(job for job in list_jobs(rig.db()) if job.job_id == job_id)
    actions = plan_window_actions([failed], tmux.list_windows("f23-unit"))
    assert [action.kind for action in actions] == ["rename"]
    assert actions[0].label == f"{expected_label}-failed"


@pytest.mark.packaged_routing_default
def test_summary_flags_pause_state_and_missing_store(
    rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    fake = FakeTmux(monkeypatch, tmp_path)
    db = rig.db()
    frame = render_summary(db, [], session="f23-summary", repo=None)
    assert "Pause" in frame
    assert "not paused" in frame
    assert "no jobs" in frame
    assert "read-only" in frame

    code = orch_main(
        ["watch", "--once", "--db", str(tmp_path / "missing.db"), "--session", "x"]
    )
    assert code == 1
    assert "no SaberOps store" in capsys.readouterr().err
    assert fake.calls() == []


# ---------------------------------------------------------------------------
# --- folded from tests/test_f3_tail.py (F3) ---
# ---------------------------------------------------------------------------

@pytest.fixture()
def _f3_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _second_session(_f3_rig: RigEnvironment) -> McpServer:
    """A second MCP session: another client holds the planning lease."""
    orch = _f3_rig.root / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    lease_path = _f3_rig.root / "second-session-lease.json"
    OrchestratorLease(lease_path, holder="primary-planner", pid=1).acquire()
    server = McpServer(
        ServerContext(
            db_path=Path(_f3_rig.db().db_path),
            questions_store=_f3_rig.root / "second-questions.json",
            config_ledger_path=_f3_rig.root / "second-config.jsonl",
            evidence=EvidenceRoots(roots=(orch,)),
            ledger=EventLedger(_f3_rig.root / "second-session-ledger.jsonl"),
            lease=OrchestratorLease(lease_path, holder="second", pid=os.getpid()),
        )
    )
    server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return server


def _call(server: McpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None
    return response


def _payload(server: McpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = _call(server, name, arguments)
    assert "result" in response, response
    assert response["result"]["isError"] is False, response
    structured: dict[str, Any] = response["result"]["structuredContent"]
    return structured


def _tail(server: McpServer, job_id: str, **arguments: Any) -> dict[str, Any]:
    return _payload(server, "tail_job", {"job_id": job_id, **arguments})


def _start_supervised(
    _f3_rig: RigEnvironment, *, task: str, worker_timeout: float = 60.0
) -> str:
    db = _f3_rig.db()
    config: RunConfig = resolve_effective_run_config(
        RunRequest(
            task=task,
            repo_path=_f3_rig.repo,
            max_attempts=1,
            worker_timeout=worker_timeout,
            gate_timeout=30.0,
            review_enabled=True,
            review_timeout=30.0,
        )
    )
    started = RunSupervisor(db=db).start_supervised_run(config)
    return str(started.run_id)


def _run_to_completion(_f3_rig: RigEnvironment, *, task: str) -> Run:
    run_id = _start_supervised(_f3_rig, task=task)
    # Stall detector, not a product timeout (H29): 45 s was sized for an idle
    # host and failed a busy one.
    return _f3_rig.wait_for_run(run_id, timeout=90.0)


def _wait_until(predicate: Any, *, timeout: float, interval: float = 0.2) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError("condition not met within the timeout")


def _job_for_run(db: Database, run_id: str) -> str:
    """Bind a dispatched run to a real job so ``tail_job`` has its job id."""
    from saberops.jobs.models import Job, JobRequirements, JobState
    from saberops.jobs.store import insert_job

    run = db.get_run(run_id)
    assert run is not None
    state = JobState.RUNNING
    if run.status == RunStatus.COMPLETED:
        state = JobState.SUCCEEDED
    elif run.status == RunStatus.FAILED:
        state = JobState.FAILED
    job_id = f"job-{run_id}"
    now = "2026-11-19T00:00:00+00:00"
    insert_job(
        db,
        Job(
            job_id=job_id,
            idempotency_key=None,
            caller_id="f3-test",
            repo=run.target_repo,
            base_ref=run.base_commit,
            base_sha=run.base_commit,
            goal="tail probe",
            acceptance=None,
            requirements=JobRequirements(),
            state=state,
            current_run_id=run_id,
            run_ids=(run_id,),
            created_at=now,
            updated_at=now,
        ),
    )
    return job_id


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# Contract surface
# --------------------------------------------------------------------------- #


def test_tail_job_is_a_read_only_tool() -> None:
    assert "tail_job" in TOOL_NAMES
    assert "tail_job" in READ_TOOLS


@pytest.mark.packaged_routing_default
def test_tail_job_is_listed_with_a_cursor_schema(tmp_path: Path) -> None:
    from saberops.mcp.tools import build_default_registry

    registry = build_default_registry(ServerContext(db_path=tmp_path / "mcp.db"))
    descriptor = next(
        tool for tool in registry.descriptors() if tool["name"] == "tail_job"
    )
    properties = descriptor["inputSchema"]["properties"]
    assert set(properties) == {"job_id", "after_sequence", "max_bytes"}
    assert descriptor["inputSchema"]["required"] == ["job_id"]


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# The lane's done-when: a running rig worker
# --------------------------------------------------------------------------- #


def test_tail_job_follows_a_running_worker_from_a_second_session(
    _f3_rig: RigEnvironment,
) -> None:
    """Read a live rig worker's output incrementally without changing anything."""
    _f3_rig.set_worker_mode("live", live_lines=60, live_interval=0.15)
    run_id = _start_supervised(_f3_rig, task="Tail live worker output")
    job_id = _job_for_run(_f3_rig.db(), run_id)
    server = _second_session(_f3_rig)
    assert server.read_only is True

    first: dict[str, Any] = {}

    def _has_live_output() -> bool:
        payload = _tail(server, job_id, max_bytes=4096)
        if payload.get("transcript", {}).get("text"):
            first.update(payload)
            return True
        return False

    _wait_until(_has_live_output, timeout=30.0)
    assert first["run_id"] == run_id
    assert first["state"] == "RUNNING"
    assert first["activity"] == "running"
    assert "fake codex live line" in first["transcript"]["text"]
    assert first["events"], "a running worker must expose its structured progress"
    assert first["transcript"]["offset"] == 0
    assert first["transcript"]["next_offset"] > 0

    # The next call returns only what is new: no repeated lines, a moved cursor.
    second = _tail(server, job_id, after_sequence=first["next_sequence"], max_bytes=4096)
    assert second["transcript"]["offset"] == first["transcript"]["next_offset"]
    assert not set(_lines(second["transcript"]["text"])) & set(
        _lines(first["transcript"]["text"])
    )
    assert parse_cursor(second["next_sequence"]).transcript_offset >= (
        parse_cursor(first["next_sequence"]).transcript_offset
    )

    # Follow the same cursor while the worker is alive: every further call may
    # add new output, and the cursor only ever moves forward.
    collected = list(_lines(first["transcript"]["text"]))
    collected.extend(_lines(second["transcript"]["text"]))
    cursor = second["next_sequence"]

    def _grew() -> bool:
        nonlocal cursor
        payload = _tail(server, job_id, after_sequence=cursor, max_bytes=4096)
        collected.extend(_lines(payload["transcript"]["text"]))
        assert parse_cursor(payload["next_sequence"]).transcript_offset >= (
            parse_cursor(cursor).transcript_offset
        )
        cursor = payload["next_sequence"]
        return bool(payload["transcript"]["text"])

    _wait_until(_grew, timeout=30.0)

    # Drain to the end and account for every line exactly once.
    run = _f3_rig.wait_for_run(run_id, timeout=60.0)
    assert run.status == RunStatus.COMPLETED, run.result_summary
    for _ in range(200):
        payload = _tail(server, job_id, after_sequence=cursor, max_bytes=8192)
        collected.extend(_lines(payload["transcript"]["text"]))
        payload_events = [event["id"] for event in payload["events"]]
        assert payload_events == sorted(set(payload_events))
        cursor = payload["next_sequence"]
        if not payload["has_more"] and not payload["transcript"]["text"]:
            break
    worker_lines = [line for line in collected if "fake codex live line" in line]
    assert len(worker_lines) == len(set(worker_lines)) == 60


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# Read-only guarantee
# --------------------------------------------------------------------------- #


def test_tail_job_changes_nothing(_f3_rig: RigEnvironment) -> None:
    run = _run_to_completion(_f3_rig, task="Tail a finished run")
    assert run.status == RunStatus.COMPLETED, run.result_summary
    db = _f3_rig.db()
    job_id = _job_for_run(db, run.id)
    server = _second_session(_f3_rig)

    events_before = db.get_events(run.id, after_id=0, limit=10_000)
    transcript = Path(
        Path(db.db_path).resolve().parent / "transcripts" / f"{run.id}.ansi"
    )
    assert transcript.is_file()
    raw_before = transcript.read_bytes()
    mtime_before = transcript.stat().st_mtime_ns
    job_before = get_job(db, job_id)
    assert job_before is not None
    updated_before = job_before.updated_at
    ledger = _f3_rig.root / "second-session-ledger.jsonl"

    cursor: Any = None
    for _ in range(50):
        payload = _tail(server, job_id, **({"after_sequence": cursor} if cursor else {}))
        cursor = payload["next_sequence"]
        if not payload["has_more"]:
            break

    assert db.get_events(run.id, after_id=0, limit=10_000) == events_before
    assert transcript.read_bytes() == raw_before
    assert transcript.stat().st_mtime_ns == mtime_before
    job_after = get_job(db, job_id)
    assert job_after is not None and job_after.updated_at == updated_before
    assert not ledger.exists(), "a read tool must never append to the ledger"


@pytest.mark.packaged_routing_default
def test_tail_job_works_while_another_session_holds_the_lease(
    _f3_rig: RigEnvironment,
) -> None:
    run = _run_to_completion(_f3_rig, task="Tail under a foreign lease")
    job_id = _job_for_run(_f3_rig.db(), run.id)
    server = _second_session(_f3_rig)
    assert server.read_only is True
    payload = _tail(server, job_id)
    assert payload["run_id"] == run.id
    # A mutating call in the same session is still refused.
    refused = _call(server, "cancel_job", {"job_id": job_id, "reason": "nope"})
    assert refused["error"]["code"] == -32020


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# Bounded, resumable reads
# --------------------------------------------------------------------------- #


def test_tail_job_pages_events_and_transcript(_f3_rig: RigEnvironment) -> None:
    run = _run_to_completion(_f3_rig, task="Tail in small pages")
    db = _f3_rig.db()
    job_id = _job_for_run(db, run.id)
    server = _second_session(_f3_rig)

    cursor: Any = None
    texts: list[str] = []
    event_ids: list[int] = []
    for _ in range(400):
        arguments: dict[str, Any] = {"max_bytes": 512}
        if cursor is not None:
            arguments["after_sequence"] = cursor
        payload = _tail(server, job_id, **arguments)
        texts.append(payload["transcript"]["text"])
        event_ids.extend(event["id"] for event in payload["events"])
        cursor = payload["next_sequence"]
        if not payload["has_more"]:
            break
    expected_events = [event.id for event in db.get_events(run.id, after_id=0, limit=10_000)]
    assert event_ids == expected_events, "every event exactly once, in order"

    transcript_path = (
        Path(db.db_path).resolve().parent / "transcripts" / f"{run.id}.ansi"
    )
    expected_text = strip_terminal_control(
        transcript_path.read_bytes().decode("utf-8", errors="replace")
    )
    assert "".join(texts) == expected_text

    # A second read from the final cursor is empty and stable.
    final = _tail(server, job_id, after_sequence=cursor)
    assert final["events"] == []
    assert final["transcript"]["text"] == ""
    assert final["has_more"] is False


@pytest.mark.packaged_routing_default
def test_tail_job_returns_an_empty_tail_before_dispatch(_f3_rig: RigEnvironment) -> None:
    db = _f3_rig.db()
    submitted = submit_job(db, repo=_f3_rig.repo, goal="Never dispatched")
    server = _second_session(_f3_rig)
    payload = _tail(server, submitted.job.job_id)
    assert payload["state"] == "QUEUED"
    assert payload["run_id"] is None
    assert payload["events"] == []
    assert payload["transcript"] is None
    assert payload["has_more"] is False
    assert payload["next_sequence"] == ":0:0"


@pytest.mark.packaged_routing_default
def test_tail_job_reports_the_same_run_facts_as_the_report(_f3_rig: RigEnvironment) -> None:
    """H24: the live tail's run facts are the one run-report projection."""
    from saberops.observability.run_report import build_run_report

    run = _run_to_completion(_f3_rig, task="Tail a finished run's report facts")
    db = _f3_rig.db()
    job_id = _job_for_run(db, run.id)
    report = build_run_report(db, run.id)
    payload = _tail(_second_session(_f3_rig), job_id)
    assert payload["run"] == {
        "status": report["lifecycle"]["status"],
        "current_stage": report["lifecycle"]["current_stage"],
        "candidate_sha": report["identity"]["candidate_sha"],
        "candidate_source": report["identity"]["candidate_source"],
        "gate": report["gate"]["summary"],
        "review_verdicts": report["review"]["verdicts"],
        "acceptance_status": report["acceptance"]["acceptance_status"],
    }


@pytest.mark.packaged_routing_default
def test_tail_job_refuses_an_unknown_job(_f3_rig: RigEnvironment) -> None:
    server = _second_session(_f3_rig)
    response = _call(server, "tail_job", {"job_id": "job-missing"})
    assert response["result"]["isError"] is True
    assert response["result"]["structuredContent"]["error"]["code"] == MCP_NOT_FOUND


@pytest.mark.packaged_routing_default
def test_tail_job_refuses_a_malformed_cursor(_f3_rig: RigEnvironment) -> None:
    db = _f3_rig.db()
    submitted = submit_job(db, repo=_f3_rig.repo, goal="Malformed cursor")
    server = _second_session(_f3_rig)
    response = _call(
        server,
        "tail_job",
        {"job_id": submitted.job.job_id, "after_sequence": "not-a-cursor"},
    )
    assert response["result"]["isError"] is True
    assert "after_sequence" in response["result"]["structuredContent"]["error"]["message"]


@pytest.mark.packaged_routing_default
def test_tail_run_restarts_when_the_job_moves_to_another_run(_f3_rig: RigEnvironment) -> None:
    run = _run_to_completion(_f3_rig, task="First run")
    db = _f3_rig.db()
    stale = TailCursor(run_id="run_previous", event_id=9_999, transcript_offset=9_999)
    payload = tail_run(db, run_id=run.id, cursor=stale, max_bytes=4096)
    assert payload["run_changed"] is True
    assert parse_cursor(payload["next_sequence"]).transcript_offset >= 0
    # Restarting means the run's own early events are returned, not skipped.
    first_ids = [event["id"] for event in payload["events"]]
    assert first_ids and first_ids[0] == db.get_events(run.id, after_id=0, limit=1)[0].id


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# Cursor and transcript units
# --------------------------------------------------------------------------- #


def test_cursor_round_trips_and_rejects_garbage() -> None:
    cursor = TailCursor(run_id="run_abc", event_id=12, transcript_offset=345)
    assert parse_cursor(cursor.encode()) == cursor
    assert parse_cursor(12) == TailCursor(event_id=12)
    assert parse_cursor(None) == TailCursor()
    for bad in ("garbage", "run:1", "run:x:1", "run:1:x"):
        with pytest.raises(InvalidParamsError):
            parse_cursor(bad)
    with pytest.raises(InvalidParamsError):
        parse_cursor(-1)


@pytest.mark.packaged_routing_default
def test_strip_terminal_control_removes_escapes_and_keeps_text() -> None:
    raw = "\x1b[31mred\x1b[0m\r\nprogress 1\rprogress 2\x07\n\ttab\n\x1b]0;title\x07after"
    stripped = strip_terminal_control(raw)
    assert "\x1b" not in stripped and "\x07" not in stripped and "\r" not in stripped
    assert "red" in stripped and "progress 1" in stripped and "after" in stripped


@pytest.mark.packaged_routing_default
def test_transcript_read_is_bounded_line_aligned_and_utf8_safe(tmp_path: Path) -> None:
    from saberops.mcp.tail import _read_transcript

    path = tmp_path / "run.ansi"
    path.write_text("one\ntwö\nthree\n", encoding="utf-8")

    first = _read_transcript(path, offset=0, budget=6)
    assert first["text"] == "one\n"
    assert first["next_offset"] == 4
    # Cut mid-line is completed on the next call, never split mid-character.
    second = _read_transcript(path, offset=first["next_offset"], budget=7)
    assert second["text"].startswith("twö\n")
    assert "�" not in second["text"]

    # A cursor past the end means the file was replaced: restart cleanly.
    rotated = _read_transcript(path, offset=10_000, budget=64)
    assert rotated["reset"] is True
    assert rotated["offset"] == 0
    assert rotated["text"] == "one\ntwö\nthree\n"


@pytest.mark.packaged_routing_default
def test_transcript_read_returns_an_overlong_line_without_stalling(tmp_path: Path) -> None:
    from saberops.mcp.tail import _read_transcript

    path = tmp_path / "long.ansi"
    path.write_bytes(b"x" * 5000)
    chunk = _read_transcript(path, offset=0, budget=512)
    assert chunk["partial_line"] is True
    assert chunk["next_offset"] == 512
    assert len(chunk["text"]) == 512
    assert chunk["truncated"] is True


@pytest.mark.packaged_routing_default
def test_transcript_read_with_no_budget_leaves_the_position_untouched(
    tmp_path: Path,
) -> None:
    """A spent budget must never look like end-of-file to a follow-up call."""
    from saberops.mcp.tail import _read_transcript

    path = tmp_path / "pending.ansi"
    path.write_bytes(b"still running\n")
    chunk = _read_transcript(path, offset=0, budget=0)
    assert chunk["text"] == ""
    assert chunk["next_offset"] == 0
    assert chunk["size"] == len(b"still running\n")


@pytest.mark.packaged_routing_default
def test_max_bytes_is_clamped(_f3_rig: RigEnvironment) -> None:
    run = _run_to_completion(_f3_rig, task="Clamp the budget")
    db = _f3_rig.db()
    payload = tail_run(
        db, run_id=run.id, cursor=TailCursor(), max_bytes=MAX_TAIL_BYTES * 10
    )
    assert payload["max_bytes"] == MAX_TAIL_BYTES


@pytest.mark.packaged_routing_default
def test_tail_job_response_is_json_serialisable(_f3_rig: RigEnvironment) -> None:
    run = _run_to_completion(_f3_rig, task="Serialise the tail")
    job_id = _job_for_run(_f3_rig.db(), run.id)
    server = _second_session(_f3_rig)
    payload = _tail(server, job_id)
    json.dumps(payload)  # no non-JSON values leak into the read snapshot
    assert payload["v"] == 1


# ---------------------------------------------------------------------------
# --- folded from tests/test_h63_printed_run_lookup.py (H63) ---
# ---------------------------------------------------------------------------

PROBE_TASK = "H63 printed owner command probe"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _h63_make_repo(path: Path) -> tuple[Path, str]:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "h63@example.com")
    _git(path, "config", "user.name", "H63")
    (path / "README.md").write_text("# h63\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "base")
    return path, _git(path, "rev-parse", "HEAD")


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _candidate_commit(repo: Path, *, base: str, branch: str, name: str) -> str:
    """Create a real candidate commit descending from ``base`` off to the side."""
    _git(repo, "checkout", "-b", branch, base)
    (repo / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
    _git(repo, "add", f"{name}.txt")
    _git(repo, "commit", "-m", name)
    sha = _head(repo)
    _git(repo, "checkout", "main")
    return sha


def _frozen_contracts() -> tuple[str, str, str]:
    from saberops.control_plane import (
        freeze_control_plane_policy,
        load_control_plane_policy,
    )
    from saberops.routing_config import load_effective_routing, snapshot_to_payload

    created = current_iso_timestamp()
    routing_json = json.dumps(snapshot_to_payload(load_effective_routing(), created))
    frozen_control = freeze_control_plane_policy(load_control_plane_policy())
    return routing_json, frozen_control.as_json(), frozen_control.digest


def _seed_parent_run(
    db: Database,
    repo: Path,
    run_id: str,
    status: RunStatus,
    *,
    candidate: str,
    base: str,
) -> Run:
    config = resolve_run_config(
        task=PROBE_TASK,
        target_repo=repo,
        manual_tier=Tier.T1,
        routing_mode="manual",
        gate_command="true",
        review_disabled=True,
        publish_candidate=False,
    )
    routing_json, control_json, control_digest = _frozen_contracts()
    run = Run(
        id=run_id,
        task=PROBE_TASK,
        target_repo=str(repo),
        base_commit=base,
        tier=Tier.T1,
        training_allowed=True,
        gate_command="true",
        status=status,
        created_at=current_iso_timestamp(),
        config_json=json.dumps(config.as_dict()),
        routing_snapshot_json=routing_json,
        control_plane_snapshot_json=control_json,
        control_plane_snapshot_digest=control_digest,
    )
    db.create_run(run)
    db.create_attempt(
        Attempt(
            id=f"{run_id}_a1",
            run_id=run_id,
            attempt_number=1,
            provider="codex",
            model="h63-model",
            worktree_path=str(repo.parent / f"{run_id}-a1-wt"),
            branch_name=f"orch/{run_id}/a1",
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate,
            base_sha=base,
            created_at=current_iso_timestamp(),
        )
    )
    db.create_check(
        CheckResult(
            id=f"{run_id}_a1-check",
            attempt_id=f"{run_id}_a1",
            gate_command="true",
            exit_code=0,
            stdout="gate ok",
            stderr="",
            passed=True,
            created_at=current_iso_timestamp(),
        )
    )
    return run


def _h63_job_for_run(db: Database, repo: Path, run_id: str, *, state: JobState) -> str:
    submitted = submit_job(db, repo=repo, goal=PROBE_TASK)
    job_id = submitted.job.job_id
    mark_dispatched(db, job_id, run_id)
    reconcile_transition(
        db,
        job_id,
        to=state,
        failure_reason="RUN_FAILED" if state is JobState.FAILED else None,
    )
    return job_id


def _stub_launch(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    launches: list[str] = []
    monkeypatch.setattr(
        RunSupervisor, "_launch", lambda self, run_id, config: launches.append(run_id)
    )
    return launches


def _finish_continuation(
    db: Database,
    repo: Path,
    *,
    run_id: str,
    source_candidate: str,
    candidate: str,
    branch: str,
) -> str:
    """Record the successor's gate-passed attempt, as the worker path would."""
    attempt_id = f"{run_id}_a1"
    db.create_attempt(
        Attempt(
            id=attempt_id,
            run_id=run_id,
            attempt_number=1,
            provider="codex",
            model="h63-model",
            worktree_path=str(repo),
            branch_name=branch,
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate,
            base_sha=source_candidate,
            created_at=current_iso_timestamp(),
        )
    )
    notes = pending_steering_notes_for_run(db, run_id)
    record_steering_delivery(db, notes, run_id=run_id, attempt_id=attempt_id)
    db.update_run(
        run_id,
        RunStatus.COMPLETED,
        completed_at=current_iso_timestamp(),
        final_attempt_id=attempt_id,
        result_summary="continuation candidate ready",
    )
    return attempt_id


def _next_action(stdout: str) -> list[str]:
    """Return the exact argv of the next-action command SaberOps printed.

    The resume/reject renderer prints one line: ``    orch wait <run> | orch
    status <run>``.  The status half is checked here; it must name the run the
    command was about and must run unchanged.
    """
    lines = [line.strip() for line in stdout.splitlines() if "orch status" in line]
    assert lines, f"no printed next action in:\n{stdout}"
    command = lines[-1].split("|")[-1].strip()
    argv = shlex.split(command)
    assert argv[0] == "orch", command
    return argv[1:]


def _owner_store() -> Database:
    return Database(_h63_get_default_db_path())


def test_resume_job_run_is_found_by_the_printed_commands(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _h63_make_repo(isolated / "resume-printed")
    # Bind the project store so the successor's project-scoped run ID resolves.
    project_db_path_for_repo(repo)
    db = _owner_store()
    parent_candidate = _candidate_commit(
        repo, base=base, branch="orch/run_h63_resume/a1", name="parent"
    )
    _seed_parent_run(
        db,
        repo,
        "run_h63_resume",
        RunStatus.FAILED,
        candidate=parent_candidate,
        base=base,
    )
    job_id = _h63_job_for_run(db, repo, "run_h63_resume", state=JobState.FAILED)
    launches = _stub_launch(monkeypatch)

    code = main(["resume-job", job_id, "--from", "last_candidate"])
    captured = capsys.readouterr()

    assert code == 0, captured.err
    assert len(launches) == 1
    child_id = launches[0]
    child = db.get_run(child_id)
    assert child is not None, "the resumed run must be created where its job lives"

    # The exact next action printed after the resume must find the successor.
    status_argv = _next_action(captured.out)
    assert status_argv[-1] == child_id
    status_code = main(status_argv)
    status_out = capsys.readouterr()
    assert status_code == 0, status_out.err
    assert child_id in status_out.out

    # And so must the exact accept command SaberOps prints for a ready run.
    child_candidate = _candidate_commit(
        repo, base=parent_candidate, branch=f"orch/{child_id}/a1", name="child"
    )
    _finish_continuation(
        db,
        repo,
        run_id=child_id,
        source_candidate=parent_candidate,
        candidate=child_candidate,
        branch=f"orch/{child_id}/a1",
    )
    job = _h63_get_job(db, job_id)
    assert job is not None
    owner_action = owner_action_view(db, job)["owner_action"]
    assert owner_action == f"orch accept {child_id}"

    accept_argv = shlex.split(owner_action)
    assert accept_argv[0] == "orch"
    accept_code = main(accept_argv[1:])
    accept_out = capsys.readouterr()
    assert accept_code == 0, accept_out.err
    assert "INTEGRATION SUCCESSFUL" in accept_out.out
    assert _head(repo) == child_candidate


def test_reject_with_a_note_run_is_found_by_the_printed_commands(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _h63_make_repo(isolated / "reject-printed")
    project_db_path_for_repo(repo)
    db = _owner_store()
    parent_candidate = _candidate_commit(
        repo, base=base, branch="orch/run_h63_reject/a1", name="parent"
    )
    _seed_parent_run(
        db,
        repo,
        "run_h63_reject",
        RunStatus.COMPLETED,
        candidate=parent_candidate,
        base=base,
    )
    job_id = _h63_job_for_run(db, repo, "run_h63_reject", state=JobState.SUCCEEDED)
    launches = _stub_launch(monkeypatch)

    code = main(["reject", job_id, "--note", "Keep the public API unchanged."])
    captured = capsys.readouterr()

    assert code == 0, captured.err
    assert len(launches) == 1
    child_id = launches[0]
    child = db.get_run(child_id)
    assert child is not None, "the rejected run must be created where its job lives"

    status_argv = _next_action(captured.out)
    assert status_argv[-1] == child_id
    status_code = main(status_argv)
    status_out = capsys.readouterr()
    assert status_code == 0, status_out.err
    assert child_id in status_out.out

    child_candidate = _candidate_commit(
        repo, base=parent_candidate, branch=f"orch/{child_id}/a1", name="corrected"
    )
    _finish_continuation(
        db,
        repo,
        run_id=child_id,
        source_candidate=parent_candidate,
        candidate=child_candidate,
        branch=f"orch/{child_id}/a1",
    )
    job = _h63_get_job(db, job_id)
    assert job is not None
    owner_action = owner_action_view(db, job)["owner_action"]
    assert owner_action == f"orch accept {child_id}"

    accept_argv = shlex.split(owner_action)
    accept_code = main(accept_argv[1:])
    accept_out = capsys.readouterr()
    assert accept_code == 0, accept_out.err
    assert "INTEGRATION SUCCESSFUL" in accept_out.out
    assert _head(repo) == child_candidate


def test_ordinary_project_run_still_resolves_to_its_project_store(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _h63_make_repo(isolated / "ordinary")
    project_db = Database(project_db_path_for_repo(repo), owner_db=_owner_store())
    run_id = mint_run_provenance(repo, PROBE_TASK).run_id
    candidate = _candidate_commit(
        repo, base=base, branch=f"orch/{run_id}/a1", name="ordinary"
    )
    _seed_parent_run(
        project_db,
        repo,
        run_id,
        RunStatus.COMPLETED,
        candidate=candidate,
        base=base,
    )

    code = main(["status", run_id])
    captured = capsys.readouterr()

    assert code == 0, captured.err
    assert run_id in captured.out
