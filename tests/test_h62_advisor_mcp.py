"""H62 (N12, N13): the advisor answers without crashing or pausing work.

The advisor handle is fetched through a **real stdio MCP server process** here,
not by calling the tool registry in-process: N12 only appears across the
transport boundary, where the process serves the call while the advisor's own
background turn keeps writing run records.

Every model turn is the lifecycle rig's fake CLI; no vendor CLI or network
call is made.
"""

from __future__ import annotations

import io
import json
import os
import select
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

from saberops.advisor import ADVISOR_CALL_EVENT, set_advisor_route
from saberops.capacity.loop import run_scheduler_loop
from saberops.jobs import service as job_service
from saberops.jobs.models import Job
from saberops.jobs.service import JobDispatchSpec, get_job, submit_job
from saberops.mcp.stdio import serve_stdio
from saberops.model_access.readiness_service import ReadinessService
from saberops.paths import owner_state_dir
from saberops.runtime_gate import presence, refresh_gate

pytestmark = pytest.mark.packaged_routing_default

ADVICE = "ADVICE-MARKER-h62: reuse the retry helper."
ADVISOR_MODEL = "gpt-5.6-sol"
QUESTION = "Should the retry helper be reused?"


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _run_job(rig: RigEnvironment, *, goal: str) -> tuple[str, str]:
    original = job_service.job_dispatch_spec

    def tuned(job: Job) -> JobDispatchSpec:
        spec = original(job)
        return replace(
            spec,
            request=replace(
                spec.request,
                max_attempts=1,
                review_limit=1,
                worker_timeout=20.0,
                gate_timeout=20.0,
                review_enabled=True,
                review_timeout=20.0,
            ),
        )

    rig.monkeypatch.setattr(job_service, "job_dispatch_spec", tuned)
    db = rig.db()
    submitted = submit_job(db, repo=rig.repo, goal=goal)
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    tick = run_scheduler_loop(db, once=True, readiness_service=readiness)
    assert tick is not None and tick.ran and tick.dispatched == 1
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    rig.wait_for_run(job.current_run_id, timeout=180.0)
    return job.job_id, job.current_run_id


def _readline(stream: Any, timeout: float) -> str:
    """Read one line from a pipe, or return "" when ``timeout`` expires."""
    ready, _, _ = select.select([stream], [], [], timeout)
    if not ready:
        return ""
    return cast(str, stream.readline())


class StdioServer:
    """One ``orch mcp serve`` child process driven over its stdio pipes."""

    def __init__(
        self,
        rig: RigEnvironment,
        *,
        env: dict[str, str] | None = None,
        expect: str = "writer lease acquired",
        startup_timeout: float = 30.0,
    ) -> None:
        self.rig = rig
        self._next_id = 0
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "saberops.cli",
                "mcp",
                "serve",
                "--active",
                "--cwd",
                str(rig.repo),
                "--db",
                str(rig.db().db_path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, **(env or {})},
        )
        self.process = process
        assert process.stderr is not None
        line = _readline(process.stderr, startup_timeout)
        assert expect in line, (
            f"the server did not report {expect!r} within {startup_timeout}s: "
            f"{line!r} (rc={process.poll()})"
        )
        self._initialize()

    def _initialize(self) -> None:
        self.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "h62-rig", "version": "1"},
            },
            timeout=10.0,
        )
        self.notify("notifications/initialized", {})

    def alive(self) -> bool:
        return self.process.poll() is None

    def _send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def request(
        self, method: str, params: dict[str, Any], *, timeout: float = 120.0
    ) -> dict[str, Any]:
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params})
        assert self.process.stdout is not None
        line = _readline(self.process.stdout, timeout)
        assert line, (
            f"server sent no {method} response within {timeout}s: "
            f"rc={self.process.poll()} stderr={self._stderr_tail()}"
        )
        return cast(dict[str, Any], json.loads(line))

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def call_tool(
        self, name: str | None, arguments: dict[str, Any], *, timeout: float = 120.0
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"arguments": arguments}
        if name is not None:
            params["name"] = name
        return self.request("tools/call", params, timeout=timeout)

    def _stderr_tail(self) -> str:
        assert self.process.stderr is not None
        if self.process.poll() is None:
            return "<still running>"
        return self.process.stderr.read()

    def close(self) -> None:
        if self.process.poll() is None:
            assert self.process.stdin is not None
            self.process.stdin.close()
            assert self.process.wait(timeout=30) == 0, (
                self.process.returncode,
                self._stderr_tail(),
            )
        for stream in (self.process.stdout, self.process.stderr):
            if stream is not None and not stream.closed:
                stream.close()


def _structured(response: dict[str, Any]) -> dict[str, Any]:
    assert "error" not in response, response
    return cast(dict[str, Any], response["result"]["structuredContent"])


def _text(response: dict[str, Any]) -> str:
    return cast(str, response["result"]["content"][0]["text"])


def test_h62_an_invalid_fetch_never_kills_the_server_or_the_call(
    rig: RigEnvironment,
) -> None:
    """N12: a bad fetch is an error; the started call still answers."""
    rig.set_worker_mode("commit", report_text=ADVICE, advisor_delay_seconds=1.5)
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, call_budget=3)
    job_id, run_id = _run_job(rig, goal="Fetch an advisor handle")

    server = StdioServer(rig)
    try:
        started = _structured(
            server.call_tool("ask_advisor", {"job_id": job_id, "question": QUESTION})
        )
        assert started["status"] == "started", started
        call_id = started["call_id"]

        # A fetch with no job_id cannot be answered: it is an error result, not
        # a process exit, and it must not spend the in-flight call.
        invalid = server.call_tool("ask_advisor", {"call_id": call_id, "wait_seconds": 1})
        assert invalid["result"]["isError"] is True, invalid
        assert "job_id" in _text(invalid)

        # A protocol-invalid call is a JSON-RPC error, and the server keeps
        # serving both kinds of failure.
        protocol_invalid = server.call_tool(None, {})
        assert protocol_invalid["error"]["code"] == -32602, protocol_invalid
        ping = server.request("ping", {})
        assert ping["result"] == {}, ping

        # The same handle still answers, and neither failed fetch burned a
        # call from the job's budget.
        fetched = _structured(
            server.call_tool(
                "ask_advisor",
                {"job_id": job_id, "call_id": call_id, "wait_seconds": 20},
            )
        )
        assert fetched["status"] == "answered", fetched
        assert fetched["advice"] == ADVICE
        assert started["call_budget"] == 3
        assert len(rig.db().get_events_by_type(run_id, ADVISOR_CALL_EVENT)) == 1
    finally:
        server.close()


def test_h62_a_long_wait_keeps_the_planning_heartbeat_fresh(
    rig: RigEnvironment,
) -> None:
    """N13: a long wait never lets the lease heartbeat go stale or pause work."""
    rig.set_worker_mode("commit", report_text=ADVICE, advisor_delay_seconds=8)
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, call_budget=3)
    job_id, _run_id = _run_job(rig, goal="Wait on a slow advisor")
    # The owner's AI-CLI session is the only presence: close the rig's attended
    # terminal so a stale lease is what the gate sees (N13's observed setup).
    rig.end_attendance()
    rig.monkeypatch.setenv("SABEROPS_PLANNING_HEARTBEAT_TIMEOUT", "3")

    server = StdioServer(
        rig,
        env={
            "SABEROPS_MCP_HEARTBEAT_SECONDS": "0.5",
            "SABEROPS_PLANNING_HEARTBEAT_TIMEOUT": "3",
        },
    )
    try:
        started = _structured(
            server.call_tool("ask_advisor", {"job_id": job_id, "question": QUESTION})
        )
        assert started["status"] == "started", started
        call_id = started["call_id"]

        # The fetch blocks the stdio server for the length of the wait, longer
        # than the 3 s presence timeout.  Sample presence while it is in flight.
        result: dict[str, Any] = {}

        def fetch() -> None:
            result.update(
                server.call_tool(
                    "ask_advisor",
                    {"job_id": job_id, "call_id": call_id, "wait_seconds": 20},
                    timeout=60.0,
                )
            )

        worker = threading.Thread(target=fetch, name="h62-fetch")
        worker.start()
        deadline = time.monotonic() + 60
        samples = 0
        while worker.is_alive():
            assert time.monotonic() < deadline, "the advisor fetch never returned"
            live = presence()
            samples += 1
            assert live.live, (
                "the planning lease went stale during the advisor wait: "
                f"{live.detail}"
            )
            gate = refresh_gate()
            assert not gate.closed, (
                "the work gate auto-paused during the advisor wait: "
                f"{gate.label} ({gate.detail})"
            )
            time.sleep(0.25)
        worker.join(timeout=5)
        assert samples >= 4, samples  # the wait really crossed the 3 s limit
        fetched = _structured(result)
        assert fetched["status"] == "answered", fetched
        assert fetched["advice"] == ADVICE
        assert not refresh_gate().closed
    finally:
        server.close()


def test_h62_a_restart_loads_while_a_fetch_waits(rig: RigEnvironment) -> None:
    """N12: a waiting fetch must not block a client restarting the server."""
    rig.set_worker_mode("commit", report_text=ADVICE, advisor_delay_seconds=12)
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, call_budget=3)
    job_id, _run_id = _run_job(rig, goal="Restart around a wait")

    first = StdioServer(rig)
    second: StdioServer | None = None
    try:
        started = _structured(
            first.call_tool("ask_advisor", {"job_id": job_id, "question": QUESTION})
        )
        call_id = started["call_id"]
        result: dict[str, Any] = {}

        def fetch() -> None:
            result.update(
                first.call_tool(
                    "ask_advisor",
                    {"job_id": job_id, "call_id": call_id, "wait_seconds": 20},
                    timeout=60.0,
                )
            )

        worker = threading.Thread(target=fetch, name="h62-fetch")
        worker.start()
        time.sleep(1.0)
        # The client's restart (a second server) must initialize promptly; the
        # old holder is alive, so it serves read-only.  Holding the lease flock
        # across the wait made this handshake time out in the owner's run.
        second = StdioServer(rig, expect="read-only session", startup_timeout=5.0)
        assert second.request("ping", {})["result"] == {}
        worker.join(timeout=60)
        fetched = _structured(result)
        assert fetched["status"] == "answered", fetched
        assert fetched["advice"] == ADVICE
    finally:
        if second is not None:
            second.close()
        first.close()


class _StubServer:
    """The stdio surface only: one handler that can fail or return junk."""

    def __init__(self) -> None:
        self.started = 0
        self.closed = False

    def start_heartbeat(self, *, interval: float | None = None) -> None:
        self.started += 1

    def stop_heartbeat(self) -> None:
        pass

    def close(self) -> bool:
        self.closed = True
        return True

    def drain_notifications(self) -> list[dict[str, Any]]:
        return []

    def handle(self, message: Any) -> dict[str, Any]:
        request_id = message.get("id") if isinstance(message, dict) else None
        if isinstance(message, dict) and message.get("method") == "tools/call":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"unrenderable": object()},
            }
        if isinstance(message, dict) and message.get("method") == "explode":
            raise RuntimeError("handler blew up")
        return {"jsonrpc": "2.0", "id": request_id, "result": {"ok": True}}


def test_h62_an_unrenderable_response_never_ends_the_server() -> None:
    """N12: a bad result is one JSON-RPC error; the next request is served."""
    server = _StubServer()
    out = io.StringIO()
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "explode", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}}),
        "",
    ]
    code = serve_stdio(server, stdin=[line + "\n" for line in lines], stdout=out)
    assert code == 0
    assert server.closed is True
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [reply["id"] for reply in replies] == [1, 2, 3]
    assert replies[0]["error"]["code"] == -32603
    assert "JSON-serializable" in replies[0]["error"]["message"]
    assert replies[1]["error"]["code"] == -32603
    assert replies[2]["result"] == {"ok": True}
