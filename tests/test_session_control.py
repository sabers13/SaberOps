"""Single-writer takeover and shared conversation contracts, without provider calls."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from saberops.agent_sessions import observe_invocation, owner_directory, read_sessions
from saberops.models import AttemptStatus, WorkerInterruptionReason, WorkerRequest, WorkerResult
from saberops.ownership import ProcessIdentity
from saberops.process import ProcessResult, run_process
from saberops.session_control import ControlConflict, SessionControls
from saberops.session_journal import SessionJournal
from saberops.workers import ClaudeCodeAdapter, CodexAdapter, OpenCodeAdapter

# Contention flakes pass when run serially.
pytestmark = pytest.mark.serial

def live_identity() -> str:
    identity = ProcessIdentity.for_pid(os.getpid())
    assert identity
    return json.dumps(identity.to_dict())


def wait_for(predicate: Any) -> Any:
    """Poll until *predicate* is truthy and return its value.

    Returns the observed value so a caller that must use the row it waited for
    reads it once: re-reading it after the wait was a race of its own (H60).
    """
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for control transition")


def git(path: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


def repository(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@localhost",
        "commit",
        "--allow-empty",
        "-m",
        "base",
    )
    return repo


def result(*, interrupted: bool = False) -> WorkerResult:
    return WorkerResult(
        provider="codex",
        model="m",
        status=AttemptStatus.FAILED if interrupted else AttemptStatus.SUCCESS,
        summary="Done",
        stdout="Native reply",
        stderr="",
        interruption_reason=WorkerInterruptionReason.ABORTED if interrupted else None,
    )


def test_queue_is_idempotent_without_new_dispatch(tmp_path: Path) -> None:
    chat_path = tmp_path / "conversations.db"
    chat_id = "chat-1"
    controls = SessionControls(tmp_path / "sessions")
    controls.register("sid", "run", live_identity(), "worker")
    controls.native_id("sid", "native_1234")
    controls.takeover("sid", chat_path=chat_path, chat_id=chat_id)
    with pytest.raises(ControlConflict):
        controls.submit("sid", "Too early", "early")
    controls.finish("sid", "MANUAL")
    controls.submit("sid", "Inspect the file", "request1")
    controls.submit("sid", "Inspect the file", "request1")
    with pytest.raises(ControlConflict):
        controls.submit("sid", "Different text", "request1")
    with pytest.raises(ControlConflict):
        controls.resume("sid")
    message = controls.next_message("sid")
    assert message
    controls.reply(message, "Inspected")
    stored = controls.get("sid", messages=True)
    assert stored
    first = next(m for m in stored["messages"] if m["id"] == "sid:request1")
    assert (first["state"], first["response"]) == ("DONE", "Inspected")
    controls.submit("sid", "Never delivered", "request2")
    controls.interrupt("sid")
    stored = controls.get("sid", messages=True)
    assert stored
    interrupted = next(m for m in stored["messages"] if m["id"] == "sid:request2")
    assert interrupted["response"] == "Interrupted before delivery."
    controls.resume("sid")
    assert controls.mode("sid") == "RESUMING"


@pytest.mark.parametrize(
    "role,precommit",
    [
        ("worker", False),
        ("reviewer", False),
        ("orchestrator", False),
        ("worker", True),
    ],
)
def test_takeover_holds_caller_manual_turn_reuses_permissions_and_resume_revalidates(
    tmp_path: Path,
    role: str,
    precommit: bool,
) -> None:
    repo = repository(tmp_path)
    root = tmp_path / "sessions"
    controls = SessionControls(root)
    chat_path = tmp_path / "conversations.db"
    chat = "chat-original"
    calls: list[WorkerRequest] = []
    returned: list[WorkerResult] = []
    failures: list[BaseException] = []
    request = WorkerRequest(
        "Original assignment",
        repo,
        "m",
        timeout_seconds=8,
        read_only=role != "worker",
        env={"FROZEN": "value"},
    )

    def invoke(req: WorkerRequest) -> WorkerResult:
        calls.append(req)
        assert req.on_stdout and req.control_interrupt
        req.on_stdout('{"type":"thread.started","thread_id":"native_12345678"}\n')
        assert req.env == request.env and req.read_only == request.read_only
        if len(calls) == 1:
            if precommit:
                git(
                    repo,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=t@localhost",
                    "commit",
                    "--allow-empty",
                    "-m",
                    "Worker commit before pause",
                )
            wait_for(req.control_interrupt)
            return result(interrupted=True)
        if req.task == "Manual question":
            assert req.native_resume_id == "native_12345678"
            return result()
        assert req.task.startswith("Original assignment")
        assert req.native_resume_id == (None if role == "reviewer" else "native_12345678")
        assert req.timeout_seconds < request.timeout_seconds
        return result()

    def run() -> None:
        try:
            returned.append(
                observe_invocation(
                    invoke,
                    request,
                    root=root,
                    owner="run",
                    role=role,
                    provider="codex",
                    association="attempt",
                )
            )
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        wait_for(
            lambda: read_sessions(root, "run") and read_sessions(root, "run")[0].get("can_takeover")
        )
        sid = read_sessions(root, "run")[0]["id"]
        controls.takeover(sid, chat_path=chat_path, chat_id=chat)
        wait_for(lambda: controls.mode(sid) == "MANUAL")
        assert thread.is_alive() and not returned and len(calls) == 1
        controls.submit(sid, "Manual question", "human")
        wait_for(
            lambda: (
                len(calls) == 2
                and (controls.get(sid, messages=True) or {})["messages"][0]["state"] == "DONE"
            )
        )
        assert not returned
        if role == "worker":
            (repo / "manual.txt").write_text("A permitted manual edit")
        controls.resume(sid)
        thread.join(5)
        assert not thread.is_alive() and not failures
        assert returned[0].status == AttemptStatus.SUCCESS and controls.mode(sid) == "DONE"
        journal_messages = (controls.get(sid, messages=True) or {})["messages"]
        assert journal_messages[-1]["response"] == "Native reply"
    finally:
        if thread.is_alive():
            controls.finish(sid, "RESUMING")
            thread.join(10)


@pytest.mark.parametrize("change", ["branch", "commit", "deadline"])
def test_revision_changes_or_expired_deadline_never_resume_automation(
    tmp_path: Path,
    change: str,
) -> None:
    repo = repository(tmp_path)
    root = tmp_path / "sessions"
    controls = SessionControls(root)
    chat_path = tmp_path / "chat.db"
    chat = "chat-test"
    calls: list[str] = []
    returned: list[WorkerResult] = []

    def invoke(req: WorkerRequest) -> WorkerResult:
        calls.append(req.task)
        assert req.on_stdout and req.control_interrupt
        req.on_stdout('{"type":"thread.started","thread_id":"native_12345678"}\n')
        wait_for(req.control_interrupt)
        return result(interrupted=True)

    # The deadline case must not race its own 0.4 s handshake.  Its clock is
    # supplied here and advanced after the manual hold is established, so the
    # expiry is a driven transition: the same product path (remaining <= 0 ->
    # TIMEOUT/EXPIRED) runs whenever the host happens to be slow (H60).
    driven = {"now": time.monotonic()}
    run_clock: dict[str, Any] = (
        {"clock": lambda: driven["now"]} if change == "deadline" else {}
    )

    thread = threading.Thread(
        target=lambda: returned.append(
            observe_invocation(
                invoke,
                WorkerRequest(
                    "original", repo, "m", timeout_seconds=0.4 if change == "deadline" else 5
                ),
                root=root,
                owner="run",
                role="worker",
                provider="codex",
                association="a",
                **run_clock,
            )
        )
    )
    thread.start()
    session = wait_for(
        lambda: next(
            (
                row
                for row in read_sessions(root, "run")
                if row.get("can_takeover")
            ),
            None,
        )
    )
    sid = session["id"]
    controls.takeover(sid, chat_path=chat_path, chat_id=chat)
    wait_for(lambda: controls.mode(sid) == "MANUAL")
    if change == "deadline":
        # The original invocation's deadline has now passed under manual control.
        driven["now"] += 10.0
    if change == "branch":
        git(repo, "checkout", "-b", "different")
    elif change == "commit":
        git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@localhost",
            "commit",
            "--allow-empty",
            "-m",
            "manual",
        )
    if change != "deadline":
        controls.resume(sid)
    thread.join(5)
    assert not thread.is_alive() and len(calls) == 1
    assert returned[0].status == (
        AttemptStatus.TIMEOUT if change == "deadline" else AttemptStatus.FAILED
    )


def test_a_session_stays_listed_while_its_evidence_tables_do_not_exist_yet(
    tmp_path: Path,
) -> None:
    """Covers: registration publishes metadata before it creates the evidence.

    H60: a reader that polls the session list during that window must keep
    seeing the session it has already read.  Dropping the row made the caller's
    follow-up lookup raise `IndexError` (tests/test_session_control.py:254) and
    made the UI report "no sessions" for a live invocation.
    """
    root = tmp_path / "sessions"
    folder = owner_directory(root, "run")
    folder.mkdir(parents=True, exist_ok=True)
    sid = "a" * 32
    (folder / f"{sid}.log").write_text("", encoding="utf-8")
    (folder / f"{sid}.json").write_text(
        json.dumps(
            {
                "id": sid,
                "role": "worker",
                "association": "a",
                "provider": "codex",
                "native_provider": "codex",
                "model": "m",
                "state": "ACTIVE",
                "created": 1.0,
                "control_available": True,
            }
        ),
        encoding="utf-8",
    )
    # The evidence database exists but its schema has not been created yet:
    # exactly what `observe_invocation` looks like between publishing the
    # metadata and `journal.register()`.
    sqlite3.connect(SessionJournal(root).path).close()

    rows = read_sessions(root, "run")

    assert [row["id"] for row in rows] == [sid]
    assert rows[0]["completion"] is None
    assert rows[0].get("can_takeover") in (None, False)


def test_dead_owner_cannot_control_or_resume_and_get_does_not_mutate(tmp_path: Path) -> None:
    controls = SessionControls(tmp_path)
    stale = json.loads(live_identity())
    stale["pid"] = 99999999
    controls.register("sid", "run", json.dumps(stale), "worker")
    controls.native_id("sid", "native_1234")
    controls.finish("sid", "MANUAL")
    assert (controls.get("sid") or {})["mode"] == "INTERRUPTED"
    assert controls.mode("sid") == "MANUAL"
    with pytest.raises(ControlConflict):
        controls.resume("sid")
    with pytest.raises(ControlConflict):
        controls.submit("sid", "hello", "id")


@pytest.mark.parametrize("broken_callback", [False, True])
def test_real_process_control_confirms_descendant_extinction_before_return(
    tmp_path: Path,
    broken_callback: bool,
) -> None:
    child = tmp_path / "child.pid"
    ready = threading.Event()
    code = (
        "import subprocess,sys,time,pathlib; "
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
        "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); print('ready',flush=True);time.sleep(60)"
    )

    def interrupt() -> bool:
        if broken_callback and ready.is_set():
            raise ValueError("Lost control channel")
        return ready.is_set()

    process = run_process(
        [sys.executable, "-c", code, str(child)],
        timeout=8,
        on_stdout=lambda _: ready.set(),
        control_interrupt=interrupt,
        termination_grace_seconds=0.1,
    )
    assert process.control_interrupted and not process.termination_incomplete
    assert not process.timed_out and process.exit_code != 0
    pid = int(child.read_text())
    proc_stat = Path(f"/proc/{pid}/stat")
    assert not proc_stat.exists() or proc_stat.read_text().split()[2] == "Z"


@pytest.mark.parametrize("provider", ["codex", "opencode", "claude-code"])
def test_native_resume_keeps_readonly_permissions_and_frozen_environment(
    tmp_path: Path,
    provider: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers: HV-2 isolation contract (opencode resume argv + pinned config)."""
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr("saberops.workers.codex.GitManager.get_changed_paths", lambda _: [])

    def runner(args: list[str], **kwargs: Any) -> ProcessResult:
        calls.append((args, kwargs))
        text = (
            json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"})
            if "auth" in args
            else '{"type":"result","is_error":false,"result":"OK"}'
        )
        return ProcessResult(args, 0, text, "", 0.01)

    adapters = {
        "codex": CodexAdapter(runner=runner),
        "opencode": OpenCodeAdapter(runner=runner),
        "claude-code": ClaudeCodeAdapter(runner=runner),
    }

    def callback() -> bool:
        return False

    req = WorkerRequest(
        "Manual reply",
        tmp_path,
        # The OpenCode adapter pins billing through ``enabled_providers``
        # and requires a ``<provider>/<model>`` identity; the other
        # adapters accept a bare model name.
        "test/m" if provider == "opencode" else "m",
        env={"ORCH_EXECUTION_BINDING_ID": "same"},
        read_only=True,
        persist_native_session=True,
        native_resume_id="native_12345678",
        control_interrupt=callback,
    )
    adapters[provider].run(req)
    args, kwargs = calls[-1]
    assert kwargs["control_interrupt"] is callback
    assert kwargs["env"]["ORCH_EXECUTION_BINDING_ID"] == "same"
    assert "native_12345678" in args and kwargs["cwd"] == tmp_path
    if provider == "codex":
        assert "--ephemeral" not in args and args[args.index("--sandbox") + 1] == "read-only"
        assert "--skip-git-repo-check" in args
    elif provider == "claude-code":
        assert "--no-session-persistence" not in args
        assert args[args.index("--tools") + 1] == "Read,Glob,Grep"
        assert args[args.index("--permission-mode") + 1] == "plan"
    else:
        # opencode v2.0.29 documents neither ``--pure`` nor ``--dir`` (HV-1 F1,
        # fixed in Step 024/HV-2).  Isolation is the owned private config/home
        # root (asserted in the env below) plus inline deny policies -- not an
        # argv flag.
        assert "--pure" not in args and "--dir" not in args
        assert "--session" in args
        assert kwargs["inherit_env"] is False
        assert kwargs["env"]["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
        assert json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"]) == {
            "enabled_providers": ["test"],
            "policies": [
                {"action": "integration.use", "resource": "plugin:*",
                 "effect": "deny"},
                {"action": "integration.use", "resource": "mcp:*",
                 "effect": "deny"},
                {"action": "integration.use", "resource": "skill:*",
                 "effect": "deny"},
            ],
        }


def test_opencode_direct_run_refuses_before_launch_when_isolation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: HV-2 refusal before spawn (system config cannot be excluded)."""
    import saberops.workers.opencode as opencode_adapter
    from saberops.models import DispatchOutcome
    from saberops.workers.opencode_isolation import OpenCodeIsolationUnavailable

    calls: list[tuple[list[str], dict[str, Any]]] = []

    def runner(args: list[str], **kwargs: Any) -> ProcessResult:
        calls.append((args, kwargs))
        return ProcessResult(args, 0, "{}", "", 0.01)

    def fail(_env: Any) -> Any:
        raise OpenCodeIsolationUnavailable(
            "OpenCode system configuration is present"
        )

    monkeypatch.setattr(opencode_adapter, "opencode_isolation", fail)
    refused = OpenCodeAdapter(runner=runner).run(
        WorkerRequest("Manual reply", tmp_path, "test/m")
    )
    assert refused.status == AttemptStatus.FAILED
    assert refused.outcome == DispatchOutcome.ELIGIBILITY_SKIP
    assert "system configuration" in (refused.error or "")
    # Refusal happens before any process launch.
    assert calls == []


def test_only_successful_matching_orchestrator_session_is_reused(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    req = WorkerRequest(
        "one", tmp_path, "m", read_only=True, env={"ORCH_EXECUTION_BINDING_ID": "binding"}
    )
    resumes: list[str | None] = []

    def invoke(request: WorkerRequest) -> WorkerResult:
        resumes.append(request.native_resume_id)
        assert request.on_stdout
        request.on_stdout('{"type":"thread.started","thread_id":"native_12345678"}\n')
        return result()

    for request in [req, replace(req, task="two"), replace(req, model="other")]:
        observe_invocation(
            invoke,
            request,
            root=root,
            owner="chat",
            role="orchestrator",
            provider="codex",
            association="turn",
        )
    assert resumes == [None, "native_12345678", None]


def _seed_verified_codex_posture(config_home: Path) -> None:
    """Seed an isolated owner config with a verified class-A posture for the
    synthetic ``codex`` provider this orchestrator-dispatch run uses.

    Covers: setup-only posture migration, following the
    accepted 0074109 precedent in ``tests/test_worker_hermetic_env.py``.  The run
    dispatches a synthetic ``codex`` candidate with no matching posture record,
    so the accepted M2-4b F1 admission seam rightfully skips it
    (POSTURE_UNVERIFIED) and the manual-stop callback is never reached.  This
    seeds ONLY that synthetic provider identity plus the same packaged
    ``chatgpt-plus`` membership without ``overage_possible`` (the blank test DB
    carries no quota evidence the historical fixture never provided).  No
    assertion, candidate, or stop/retry expectation changes, no real vendor
    receives an attestation, and no production posture/admission/pool semantics
    are touched.  ``verified_on`` is stamped at run time with a 90-day TTL so
    replay never expires.
    """
    cfg_dir = config_home / "saberops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    today_iso = datetime.now(UTC).date().isoformat()
    cp_doc = {
        "version": 2,
        "providers": {"codex": {"state": "ALLOWED"}},
        "quota_pools": {
            "chatgpt-plus": {
                "mode": "STRICT",
                "red_line_pct": 15.0,
                "members": ["codex", "opencode/openai/*"],
                "overage_possible": False,
            }
        },
        "postures": {
            "codex": {
                "class": "A",
                "policy_urls": ["https://example.com/synthetic-test-posture"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for session-control fixtures",
            }
        },
    }
    (cfg_dir / "control_plane.json").write_text(json.dumps(cp_doc), encoding="utf-8")


def test_manual_stop_terminalizes_run_before_gate_or_automatic_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers: setup-only posture migration."""
    from saberops.db import Database
    from saberops.models import RunStatus
    from saberops.orchestrator import Orchestrator
    from saberops.workers.registry import AdapterRegistry

    repo = repository(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("SABEROPS_PROFILE", raising=False)
    monkeypatch.delenv("ORCH_BINDING_STORE", raising=False)
    _seed_verified_codex_posture(tmp_path / "config")
    calls: list[str] = []
    adapter = CodexAdapter(runner=lambda argv, **kwargs: ProcessResult(argv, 0, "", "", 0.01))

    def stopped(request: WorkerRequest) -> WorkerResult:
        calls.append(request.task)
        return WorkerResult(
            provider="codex",
            model="m",
            status=AttemptStatus.FAILED,
            summary="Worktree reconciliation failed",
            stdout="",
            stderr="",
            has_changes=False,
            manual_control_stopped=True,
        )

    monkeypatch.setattr(adapter, "run", stopped)
    db = Database(tmp_path / "run.db")
    orchestrator = Orchestrator(
        db=db, registry=AdapterRegistry([adapter]), worktree_base=tmp_path / "worktrees"
    )
    marker = tmp_path / "gate-ran"
    outcome = orchestrator.run(
        task="Test",
        repo_path=repo,
        provider_override="codex",
        model_override="m",
        max_attempts=3,
        gate_command=f"touch {marker}",
        review=False,
    )
    assert outcome.status == RunStatus.FAILED and len(calls) == 1
    assert not marker.exists()
    run = db.get_run(outcome.run_id)
    assert run and run.result_summary and "Manual control stopped automation" in run.result_summary
