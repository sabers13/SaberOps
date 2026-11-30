"""MCP server unit/integration tests: transport, lease, ledger, redaction (M3).

Covers the Step 014 server from the outside: the JSON-RPC 2.0 lifecycle, the
``v: 1`` read snapshot, the append-only event ledger, the single-writer
Orchestrator lease with read-only second clients and stale self-healing, the
read-boundary secret redaction and the evidence path guard.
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
from saberops.mcp.evidence import EvidenceRoots
from saberops.mcp.lease import OrchestratorLease, pid_is_alive
from saberops.mcp.ledger import (
    SNAPSHOT_SCHEMA_VERSION,
    EventLedger,
    LedgerConflictError,
    LedgerCorruptError,
)
from saberops.mcp.protocol import (
    PROTOCOL_VERSION,
    SERVER_NAME,
    SERVER_VERSION,
    McpServer,
)
from saberops.mcp.redaction import REDACTED, is_secret_key, redact_secrets
from saberops.mcp.stdio import serve_stdio
from saberops.mcp.tools import TOOL_NAMES, ServerContext
from saberops.model_access.readiness_service import ReadinessService
from saberops.paths import owner_state_dir
from saberops.runtime_gate import presence, refresh_gate


def _context(tmp_path: Path, *, lease: OrchestratorLease | None = None) -> ServerContext:
    """A context whose every path is disposable temp state."""
    orch = tmp_path / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    return ServerContext(
        db_path=tmp_path / "mcp.db",
        questions_store=tmp_path / "questions.json",
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(orch,)),
        ledger=EventLedger(tmp_path / "events.jsonl"),
        lease=lease if lease is not None else OrchestratorLease(tmp_path / "lease.json"),
    )


def _server(tmp_path: Path, *, lease: OrchestratorLease | None = None) -> McpServer:
    return McpServer(_context(tmp_path, lease=lease))


def _ready(server: McpServer) -> None:
    server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})


def _call(server: McpServer, method: str, params: dict[str, object] | None = None,
          mid: int = 1) -> dict[str, Any]:
    response = server.handle(
        {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}
    )
    assert response is not None
    return response


def _tool(server: McpServer, name: str, arguments: dict[str, object]) -> dict[str, Any]:
    response = _call(server, "tools/call", {"name": name, "arguments": arguments})
    assert "result" in response, response
    result: dict[str, Any] = response["result"]
    return result


def _dead_pid() -> int:
    """Return a pid that is certainly not alive (a reaped child)."""
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


# --------------------------------------------------------------------------- #
# Lifecycle
# --------------------------------------------------------------------------- #


def test_initialize_advertises_saberops_and_the_d7_capabilities(tmp_path: Path) -> None:
    """Covers: prompt section 'Protocol Transport & Handshake' (initialize)."""
    server = _server(tmp_path)
    result = _call(server, "initialize", {"protocolVersion": "2025-06-18"})["result"]
    assert isinstance(result, dict)
    assert result["serverInfo"]["name"] == SERVER_NAME == "saberops"
    assert result["serverInfo"]["version"] == SERVER_VERSION == "0.6.0"
    assert result["protocolVersion"] == "2025-06-18"
    assert set(result["capabilities"]) == {"tools", "resources", "prompts"}
    assert result["snapshotSchemaVersion"] == SNAPSHOT_SCHEMA_VERSION == 1
    assert result["readOnly"] is False


@pytest.mark.parametrize("requested", ["2025-03-26", "2024-11-05"])
def test_initialize_accepts_every_supported_revision(tmp_path: Path, requested: str) -> None:
    """Covers: prompt section 'declares protocol version' (negotiation)."""
    server = _server(tmp_path)
    result = _call(server, "initialize", {"protocolVersion": requested})["result"]
    assert result["protocolVersion"] == requested


def test_initialize_falls_back_for_an_unknown_revision(tmp_path: Path) -> None:
    """Covers: prompt section 'declares protocol version' (fail-safe default)."""
    server = _server(tmp_path)
    result = _call(server, "initialize", {"protocolVersion": "1999-01-01"})["result"]
    assert result["protocolVersion"] == PROTOCOL_VERSION


def test_notifications_initialized_produces_no_response(tmp_path: Path) -> None:
    """Covers: prompt section 'notifications/initialized' (no id, no reply)."""
    server = _server(tmp_path)
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.initialized is True


@pytest.mark.parametrize("method", ["tools/list", "tools/call", "resources/list", "resources/read"])
def test_reads_require_the_handshake(tmp_path: Path, method: str) -> None:
    """Covers: prompt section 'Standard MCP lifecycle methods' (ordering)."""
    server = _server(tmp_path)
    response = _call(server, method, {"uri": "saberops://lease"})
    assert response["error"]["code"] == -32600


def test_ping_works_without_initialization(tmp_path: Path) -> None:
    """Covers: prompt section 'ping (healthcheck)'."""
    server = _server(tmp_path)
    assert _call(server, "ping")["result"] == {}


def test_tools_list_exposes_registered_tools(tmp_path: Path) -> None:
    """Covers: tool set (no more, no fewer)."""
    server = _server(tmp_path)
    _ready(server)
    result = _call(server, "tools/list")["result"]
    names = [tool["name"] for tool in result["tools"]]
    # Registered tools (including E6's explicit refresh and C6's preflight)
    # plus both of the user's in-agent switches.
    assert sorted(n for n in names if n not in {"saberops_on", "saberops_off"}) == sorted(
        TOOL_NAMES
    )
    assert "refresh_candidate" in names
    assert "preflight" in names and "saberops_off" in names and "saberops_on" in names
    for tool in result["tools"]:
        assert tool["inputSchema"]["type"] == "object"


def test_unknown_method_is_method_not_found(tmp_path: Path) -> None:
    """Covers: JSON-RPC 2.0 (unknown method -> -32601)."""
    server = _server(tmp_path)
    response = _call(server, "server/unknown")
    assert response["error"]["code"] == -32601


def test_bad_jsonrpc_version_is_invalid_request(tmp_path: Path) -> None:
    """Covers: JSON-RPC 2.0 (envelope validation)."""
    server = _server(tmp_path)
    response = server.handle({"jsonrpc": "1.0", "id": 4, "method": "ping"})
    assert response is not None
    assert response["error"]["code"] == -32600


def test_non_object_message_is_a_parse_error(tmp_path: Path) -> None:
    """Covers: JSON-RPC 2.0 (parse error -> -32700)."""
    server = _server(tmp_path)
    response = server.handle(["not", "a", "request"])
    assert response is not None
    assert response["error"]["code"] == -32700


def test_tool_failure_never_leaks_a_traceback(tmp_path: Path) -> None:
    """Covers: prompt section 'no credentials/tracebacks on the wire'."""
    server = _server(tmp_path)
    _ready(server)
    result = _tool(server, "read_evidence", {"path": "does-not-exist.md"})
    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert error["code"] == -32030
    assert str(tmp_path) not in error["message"]


# --------------------------------------------------------------------------- #
# Snapshot + resources
# --------------------------------------------------------------------------- #


def test_snapshot_resource_is_versioned_v1(tmp_path: Path) -> None:
    """Covers: prompt section 'Versioned Read Snapshot (v:1)'."""
    server = _server(tmp_path)
    _ready(server)
    response = _call(server, "resources/read", {"uri": "saberops://snapshot"})
    payload = json.loads(response["result"]["contents"][0]["text"])
    assert payload["v"] == 1
    assert set(payload) >= {"lease", "ledger", "list_jobs", "capacity", "list_questions"}


def test_resources_list_includes_synthetic_and_evidence(tmp_path: Path) -> None:
    """Covers: prompt section 'resources/list (logs, receipts, evidence)'."""
    orch = tmp_path / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    (orch / "report.md").write_text("lane report\n", encoding="utf-8")
    server = _server(tmp_path)
    _ready(server)
    response = _call(server, "resources/list")
    uris = [item["uri"] for item in response["result"]["resources"]]
    assert "saberops://snapshot" in uris
    assert "saberops://lease" in uris
    assert "saberops://ledger" in uris
    assert (orch / "report.md").as_uri() in uris


def test_read_evidence_reads_an_allowed_file(tmp_path: Path) -> None:
    """Covers: prompt section 'read_evidence' (allowed evidence file)."""
    orch = tmp_path / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    (orch / "gate.txt").write_text("OUTCOME: PASS\n", encoding="utf-8")
    server = _server(tmp_path)
    _ready(server)
    result = _tool(server, "read_evidence", {"path": "gate.txt"})
    assert result["isError"] is False
    payload = result["structuredContent"]
    assert payload["content"] == "OUTCOME: PASS\n"
    assert payload["truncated"] is False


@pytest.mark.parametrize(
    "attempt",
    [
        "../outside.md",
        "../../etc/passwd",
        "/etc/passwd",
        "sub/../../outside.md",
        "..",
    ],
)
def test_read_evidence_refuses_path_traversal(tmp_path: Path, attempt: str) -> None:
    """Covers: prompt section 'Path traversal must be strictly prevented'."""
    server = _server(tmp_path)
    _ready(server)
    result = _tool(server, "read_evidence", {"path": attempt})
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == -32030


def test_read_evidence_refuses_a_disallowed_filename(tmp_path: Path) -> None:
    """Covers: prompt section 'reads allowed evidence files' (allowlist)."""
    orch = tmp_path / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    (orch / "secrets.env").write_text("TOKEN=x\n", encoding="utf-8")
    server = _server(tmp_path)
    _ready(server)
    result = _tool(server, "read_evidence", {"path": "secrets.env"})
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == -32030


def test_read_evidence_refuses_a_symlink_that_escapes_the_root(tmp_path: Path) -> None:
    """Covers: prompt section 'Path traversal' (symlink escape)."""
    orch = tmp_path / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.md"
    outside.write_text("secret\n", encoding="utf-8")
    (orch / "report.md").symlink_to(outside)
    server = _server(tmp_path)
    _ready(server)
    result = _tool(server, "read_evidence", {"path": "report.md"})
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == -32030


def test_read_evidence_refuses_an_absolute_path_under_a_root_prefix(tmp_path: Path) -> None:
    """Covers: prompt section 'Path traversal' (prefix lookalike dir)."""
    orch = tmp_path / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    lookalike = tmp_path / ".orch-evil"
    lookalike.mkdir()
    (lookalike / "report.md").write_text("nope\n", encoding="utf-8")
    server = _server(tmp_path)
    _ready(server)
    result = _tool(server, "read_evidence", {"path": str(lookalike / "report.md")})
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == -32030


# --------------------------------------------------------------------------- #
# Ledger
# --------------------------------------------------------------------------- #


def test_ledger_append_is_idempotent_and_replays_deterministically(tmp_path: Path) -> None:
    """Covers: prompt section 'Append-only event ledger with idempotent replay'."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    first = ledger.append("wave_submitted", {"wave_id": "w1", "n": 1}, key="wave:w1")
    again = ledger.append("wave_submitted", {"wave_id": "w1", "n": 1}, key="wave:w1")
    assert first.digest == again.digest
    assert len(ledger.events()) == 1
    state_a = ledger.replay()
    state_b = EventLedger(tmp_path / "events.jsonl").replay()
    assert state_a == state_b
    assert state_a.waves["w1"]["wave_id"] == "w1"
    assert state_a.last_seq == 1


def test_ledger_conflicts_on_a_reused_key_with_a_different_payload(tmp_path: Path) -> None:
    """Covers: prompt section 'idempotent' (same key, different payload refuses)."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    ledger.append("job_submitted", {"job_id": "j1", "state": "QUEUED"}, key="job:j1")
    with pytest.raises(LedgerConflictError):
        ledger.append("job_submitted", {"job_id": "j1", "state": "FAILED"}, key="job:j1")


def test_ledger_hash_chain_detects_tampering(tmp_path: Path) -> None:
    """Covers: invariant 'engine evidence is never silently rewritten'."""
    path = tmp_path / "events.jsonl"
    ledger = EventLedger(path)
    ledger.append("job_submitted", {"job_id": "j1", "state": "QUEUED"}, key="job:j1")
    tampered = path.read_text(encoding="utf-8").replace("QUEUED", "FAILED")
    path.write_text(tampered, encoding="utf-8")
    with pytest.raises(LedgerCorruptError):
        ledger.events()


def test_ledger_snapshot_is_versioned(tmp_path: Path) -> None:
    """Covers: prompt section 'Versioned Read Snapshot (v:1)'."""
    snapshot = EventLedger(tmp_path / "events.jsonl").snapshot()
    assert snapshot["v"] == 1
    assert snapshot["last_seq"] == 0


# --------------------------------------------------------------------------- #
# Lease
# --------------------------------------------------------------------------- #


def test_first_client_is_writer_and_second_is_read_only(tmp_path: Path) -> None:
    """Covers: prompt section 'Single-Writer Orchestrator Lease'."""
    path = tmp_path / "lease.json"
    primary = OrchestratorLease(path, holder="primary", pid=os.getpid())
    assert primary.acquire() is True
    assert primary.writer is True
    secondary = OrchestratorLease(path, holder="secondary", pid=1)
    assert secondary.acquire() is False
    assert secondary.writer is False
    assert secondary.status()["held_by_live_other"] is True


def test_acquire_is_idempotent_in_the_same_process(tmp_path: Path) -> None:
    """Covers: prompt section 'single-writer ... self-healing' (re-entrant)."""
    path = tmp_path / "lease.json"
    lease = OrchestratorLease(path, holder="same", pid=os.getpid())
    assert lease.acquire() is True
    assert lease.acquire() is True


def test_dead_pid_lease_self_heals(tmp_path: Path) -> None:
    """Covers: prompt section 'Stale lease self-healing (dead-PID detection)'."""
    path = tmp_path / "lease.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "holder": "ghost",
                "pid": _dead_pid(),
                "acquired_at": "2020-01-01T00:00:00+00:00",
                "host": "gone",
            }
        ),
        encoding="utf-8",
    )
    lease = OrchestratorLease(path, holder="next", pid=os.getpid())
    assert lease.acquire() is True
    assert lease.status()["stale_cleared_on_acquire"] is True
    assert lease.status()["holder"] == "next"


def test_malformed_lease_record_never_blocks_the_writer(tmp_path: Path) -> None:
    """Covers: prompt section 'self-healing' (corrupt record is stale)."""
    path = tmp_path / "lease.json"
    path.write_text("{not valid json", encoding="utf-8")
    lease = OrchestratorLease(path, holder="next", pid=os.getpid())
    assert lease.acquire() is True


def test_release_frees_the_writer_role(tmp_path: Path) -> None:
    """Covers: prompt section 'Single-Writer Orchestrator Lease' (release)."""
    path = tmp_path / "lease.json"
    first = OrchestratorLease(path, holder="first", pid=os.getpid())
    assert first.acquire() is True
    assert first.release() is True
    assert not path.read_text(encoding="utf-8").strip()
    other = OrchestratorLease(path, holder="other", pid=os.getpid())
    assert other.acquire() is True


def test_release_never_steals_another_live_holder(tmp_path: Path) -> None:
    """Covers: single-writer (a non-holder cannot free a live lease)."""
    path = tmp_path / "lease.json"
    OrchestratorLease(path, holder="primary", pid=1).acquire()
    other = OrchestratorLease(path, holder="other", pid=os.getpid())
    assert other.release() is False
    assert OrchestratorLease(path).read() is not None


def test_pid_is_alive_reports_self_and_dead(tmp_path: Path) -> None:
    """Covers: prompt section 'dead-PID detection (os.kill(pid, 0))'."""
    assert pid_is_alive(os.getpid()) is True
    assert pid_is_alive(_dead_pid()) is False
    assert pid_is_alive(0) is False
    assert pid_is_alive(-1) is False


def test_read_only_client_refuses_mutations_but_allows_reads(tmp_path: Path) -> None:
    """Covers: prompt section 'read-only second client' (mutating vs read)."""
    path = tmp_path / "lease.json"
    OrchestratorLease(path, holder="primary", pid=1).acquire()
    server = _server(tmp_path, lease=OrchestratorLease(path, holder="secondary", pid=os.getpid()))
    assert server.read_only is True
    _ready(server)
    blocked = _call(server, "tools/call", {"name": "submit_job", "arguments": {}})
    assert blocked["error"]["code"] == -32020
    read = _tool(server, "list_jobs", {})
    assert read["isError"] is False


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def test_redaction_masks_secret_named_keys_and_credential_values() -> None:
    """Covers: 'Read tools never return credentials'."""
    payload = {
        "api_key": "whatever",
        "nested": {"oauth_token": "abc", "safe": "value"},
        "goal": "use sk-live-ABCDEFGH12345678 please",
        "items": ["Bearer abcdefghijklmnopqrst", {"password": "hunter2"}],
    }
    redacted = redact_secrets(payload)
    assert redacted["api_key"] == REDACTED
    assert redacted["nested"]["oauth_token"] == REDACTED
    assert redacted["nested"]["safe"] == "value"
    assert "sk-live-ABCDEFGH12345678" not in redacted["goal"]
    assert redacted["items"][1]["password"] == REDACTED
    assert "abcdefghijklmnopqrst" not in redacted["items"][0]


def test_read_evidence_redacts_credential_values(tmp_path: Path) -> None:
    """Covers: no secret reference values over MCP."""
    orch = tmp_path / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    (orch / "hygiene.md").write_text(
        "NOTE: leaked sk-ant-abcdefghijklmnopqrstuvwx here\n", encoding="utf-8"
    )
    server = _server(tmp_path)
    _ready(server)
    result = _tool(server, "read_evidence", {"path": "hygiene.md"})
    content = result["structuredContent"]["content"]
    assert "sk-ant-abcdefghijklmnopqrstuvwx" not in content
    assert REDACTED in content


def test_redaction_keeps_token_counters_and_still_hides_credentials() -> None:
    """Usage counters are telemetry; credential-named keys stay secret."""
    payload = {
        "usage": {
            "input_tokens": 12,
            "output_tokens": 8,
            "total_tokens": 20,
            "cache_read_tokens": None,
            "access_tokens": "abc",
            "api_tokens": "def",
        }
    }
    redacted = redact_secrets(payload)
    usage = redacted["usage"]
    assert usage["input_tokens"] == 12
    assert usage["output_tokens"] == 8
    assert usage["total_tokens"] == 20
    assert usage["cache_read_tokens"] is None
    assert usage["access_tokens"] == REDACTED
    assert usage["api_tokens"] == REDACTED
    assert is_secret_key("refresh_token") is True


def test_redact_secrets_is_total_on_odd_input() -> None:
    """Covers: redaction is non-raising and JSON-compatible."""
    assert redact_secrets(None) is None
    assert redact_secrets(7) == 7
    assert redact_secrets([1, {"token": "t"}]) == [1, {"token": REDACTED}]


# --------------------------------------------------------------------------- #
# stdio transport
# --------------------------------------------------------------------------- #


def test_stdio_serves_lines_and_skips_notifications(tmp_path: Path) -> None:
    """Covers: prompt section 'Protocol Transport (JSON-RPC 2.0 over stdio)'."""
    server = _server(tmp_path)
    payload = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            "",
        ]
    )
    out = io.StringIO()
    rc = serve_stdio(server, stdin=io.StringIO(payload), stdout=out)
    assert rc == 0
    responses = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r["id"] for r in responses] == [1, 2]
    assert responses[1]["result"] == {}


def test_stdio_reports_a_parse_error_for_a_bad_line(tmp_path: Path) -> None:
    """Covers: prompt section 'stdio transport' (bad line is a parse error)."""
    server = _server(tmp_path)
    out = io.StringIO()
    serve_stdio(server, stdin=io.StringIO("{not json}\n"), stdout=out)
    response = json.loads(out.getvalue().splitlines()[0])
    assert response["error"]["code"] == -32700
    assert response["id"] is None


def test_stdio_releases_the_writer_lease_on_eof(tmp_path: Path) -> None:
    """Covers: prompt section 'single-writer' (session teardown)."""
    path = tmp_path / "lease.json"
    server = _server(tmp_path, lease=OrchestratorLease(path, holder="s", pid=os.getpid()))
    assert server.read_only is False
    serve_stdio(server, stdin=io.StringIO(""), stdout=io.StringIO())
    assert OrchestratorLease(path).read() is None


def test_module_entrypoint_is_importable() -> None:
    """Covers: prompt section 'MCP server in src/saberops/mcp/'."""
    assert sys.modules["saberops.mcp.protocol"].McpServer is McpServer


# ---------------------------------------------------------------------------
# --- folded from tests/test_h62_advisor_mcp.py (H62) ---
# ---------------------------------------------------------------------------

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


@pytest.mark.packaged_routing_default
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
        #: Every raw line sent (``>``) and received (``<``), in order.
        self.transcript: list[str] = []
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
        line = json.dumps(message)
        self.transcript.append("> " + line)
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def request(
        self, method: str, params: dict[str, Any], *, timeout: float = 120.0
    ) -> dict[str, Any]:
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params})
        assert self.process.stdout is not None
        line = _readline(self.process.stdout, timeout)
        if line:
            self.transcript.append("< " + line.rstrip("\n"))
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

    def send_request(self, method: str, params: dict[str, Any]) -> int:
        """Send one request and return its id without waiting for the answer."""
        self._next_id += 1
        self._send(
            {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        )
        return self._next_id

    def read_response(self, *, timeout: float) -> dict[str, Any] | None:
        """Read one response line, or ``None`` when none arrives in ``timeout``."""
        assert self.process.stdout is not None
        line = _readline(self.process.stdout, timeout)
        if not line:
            return None
        self.transcript.append("< " + line.rstrip("\n"))
        return cast(dict[str, Any], json.loads(line))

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


@pytest.mark.packaged_routing_default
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


@pytest.mark.packaged_routing_default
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


@pytest.mark.packaged_routing_default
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


@pytest.mark.packaged_routing_default
def test_n18_a_client_that_gives_up_mid_wait_keeps_the_session(
    rig: RigEnvironment,
) -> None:
    """N18: a cancelled fetch is abandoned, never answered late.

    Closest covered case: ``test_h62_a_long_wait_keeps_the_planning_heartbeat_fresh``
    drives the same long advisor fetch through the same stdio server, but its
    client always waits for the answer.  It cannot be extended because this
    failure needs a client that stops waiting mid-call (Antigravity cancels at
    180 s) and then keeps using the connection; MCP forbids a late reply to an
    abandoned request.  (The ``invalid request`` close itself was H77's null-id
    parse error, see ``test_h77_advisor_polls_keep_the_client_stream_intact``.)
    """
    rig.set_worker_mode("commit", report_text=ADVICE, advisor_delay_seconds=8)
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, call_budget=3)
    job_id, run_id = _run_job(rig, goal="Give up on an advisor fetch")
    # The owner's AI-CLI session is the only presence, exactly as in N18.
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

        # A fetch whose wait outlives the client's cap; the client gives up on
        # it the way Antigravity does: a cancellation notification, no reply
        # expected, and the same connection stays in use afterwards.
        abandoned = server.send_request(
            "tools/call",
            {
                "name": "ask_advisor",
                "arguments": {
                    "job_id": job_id,
                    "call_id": call_id,
                    "wait_seconds": 60,
                },
            },
        )
        time.sleep(0.5)
        server.notify(
            "notifications/cancelled",
            {"requestId": abandoned, "reason": "client call cap"},
        )

        # The abandoned request gets no answer at all: a reply to an id the
        # client already forgot is a protocol violation, not a courtesy.
        assert server.read_response(timeout=2.0) is None
        assert server.alive(), server._stderr_tail()

        # The transport never stopped reading: a later call is served at once
        # instead of waiting out the abandoned fetch.
        assert server.request("ping", {}, timeout=3.0)["result"] == {}
        live = presence()
        assert live.live, f"the planning lease went stale after the cancel: {live.detail}"
        assert not refresh_gate().closed, "the cancel auto-paused the work gate"

        # The work itself is untouched: the same handle still answers, and the
        # abandoned fetch never spent a second call from the job's budget.
        fetched = _structured(
            server.call_tool(
                "ask_advisor",
                {"job_id": job_id, "call_id": call_id, "wait_seconds": 20},
            )
        )
        assert fetched["status"] == "answered", fetched
        assert fetched["advice"] == ADVICE
        assert len(rig.db().get_events_by_type(run_id, ADVISOR_CALL_EVENT)) == 1
        # No late reply for the abandoned id trails the answer either.
        assert server.read_response(timeout=1.0) is None
    finally:
        server.close()


@pytest.mark.packaged_routing_default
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


@pytest.mark.packaged_routing_default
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


def _go_sdk_rejection(line: str) -> str | None:
    """Why the Go MCP SDK's stdio reader would end the session on this line.

    Mirrors ``ioConn.Read`` + ``jsonrpc2.DecodeMessage`` (modelcontextprotocol
    /go-sdk), the client Antigravity embeds: a response without a valid id is
    ``ErrInvalidRequest``, the read loop stops and the connection closes.
    """
    try:
        message = json.loads(line)
    except ValueError:
        return "not JSON"
    if not isinstance(message, dict):
        return "not a JSON-RPC object (a batch is refused from 2025-06-18)"
    if message.get("jsonrpc") != "2.0":
        return "invalid message version tag"
    if "method" in message:
        return None if isinstance(message["method"], str) else "method is not a string"
    request_id = message.get("id")
    if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
        return "response without a valid id: invalid request"
    if ("result" in message) == ("error" in message):
        return "response needs exactly one of result and error"
    return None


@pytest.mark.packaged_routing_default
def test_h77_advisor_polls_keep_the_client_stream_intact(
    rig: RigEnvironment, tmp_path: Path
) -> None:
    """H77: Antigravity's advisor poll sequence, every server line held to the Go SDK.

    Closest covered case: ``test_n18_a_client_that_gives_up_mid_wait_keeps_the_session``
    drives the same advisor fetch over the same stdio server, but it exercises a
    cancelled fetch and parses replies leniently.  It cannot be extended because
    this failure needs consecutive completed polls (60/120/120/10 s, scaled) with
    the advisor's vendor CLI alive the whole time and a strict check of every
    line: a vendor child that inherited the server's stdin read the client's
    next request, and the server's ``"id": null`` parse error closed the session.
    """
    prompts = tmp_path / "h77-prompts.log"
    rig.set_worker_mode(
        "commit", report_text=ADVICE, advisor_delay_seconds=20, prompt_log=prompts
    )
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, call_budget=3)
    job_id, run_id = _run_job(rig, goal="Poll a slow advisor like Antigravity")

    server = StdioServer(rig)
    transcript_path = tmp_path / "h77-transcript.log"

    def poll(arguments: dict[str, Any], wait: float) -> dict[str, Any]:
        sent = server.send_request(
            "tools/call",
            {"name": "ask_advisor", "arguments": {**arguments, "wait_seconds": wait}},
        )
        assert server.process.stdout is not None
        line = _readline(server.process.stdout, wait + 10.0)
        if line:
            server.transcript.append("< " + line.rstrip("\n"))
        transcript_path.write_text("\n".join(server.transcript) + "\n", encoding="utf-8")
        rejection = _go_sdk_rejection(line) if line else "no response"
        assert rejection is None, (rejection, server.transcript[-4:])
        reply = cast(dict[str, Any], json.loads(line))
        assert reply["id"] == sent, (sent, reply)
        return _structured(reply)

    try:
        started = poll({"job_id": job_id, "question": QUESTION}, 3)
        assert started["status"] == "started", started
        call = {"job_id": job_id, "call_id": started["call_id"]}
        for wait in (6, 6, 0.5):
            assert poll(call, wait)["status"] == "running"
        answered = poll(call, 20)
        assert answered["status"] == "answered", answered
        assert answered["advice"] == ADVICE
        assert server.alive()
        assert server.read_response(timeout=1.0) is None  # no late or stray line
        assert len(rig.db().get_events_by_type(run_id, ADVISOR_CALL_EVENT)) == 1
    finally:
        server.close()
        # The vendor CLI never saw a byte of the planner's stream.
        assert "jsonrpc" not in prompts.read_text(encoding="utf-8")
