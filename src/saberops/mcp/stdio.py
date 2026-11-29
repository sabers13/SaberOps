"""Newline-delimited JSON-RPC transport over standard I/O.

MCP's stdio transport is one JSON-RPC message per line on stdin and one
response per line on stdout.  Log or diagnostic output must never be written to
stdout (it would corrupt the stream), so this module writes responses only and
leaves diagnostics to stderr.

The transport is also the last safety boundary: an unexpected handler failure,
an unrenderable result or a client that closes its end costs at most one failed
message, never the server process (H62/N12).  Losing the process would kill
every in-flight background call with it, including a started advisor turn.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol, TextIO

from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.ledger import EventLedger
from saberops.mcp.protocol import McpServer, parse_error_response
from saberops.mcp.tools import ServerContext

__all__ = ["JsonRpcServer", "build_server_context", "run_stdio", "serve_stdio"]


class JsonRpcServer(Protocol):
    """What the transport needs from a server (``McpServer`` satisfies this)."""

    def start_heartbeat(self) -> None: ...

    def handle(self, message: Any) -> dict[str, Any] | None: ...

    def drain_notifications(self) -> list[dict[str, Any]]: ...

    def close(self) -> bool: ...


def build_server_context(
    *,
    db_path: str | None = None,
    lease_path: str | None = None,
    ledger_path: str | None = None,
    questions_store: str | None = None,
    config_ledger: str | None = None,
    cwd: str | None = None,
) -> ServerContext:
    """Build a :class:`ServerContext` from explicit CLI options."""
    from pathlib import Path

    from saberops.db import get_default_db_path
    from saberops.mcp.evidence import EvidenceRoots

    lease = OrchestratorLease(lease_path) if lease_path else OrchestratorLease()
    lease.configure_database(Path(db_path) if db_path else get_default_db_path())
    project_dir = Path(cwd).resolve() if cwd else Path.cwd()
    return ServerContext(
        db_path=Path(db_path) if db_path else None,
        questions_store=Path(questions_store) if questions_store else None,
        config_ledger_path=Path(config_ledger) if config_ledger else None,
        repo=project_dir,
        evidence=EvidenceRoots.discover(Path(cwd).resolve() if cwd else None),
        ledger=EventLedger(ledger_path) if ledger_path else EventLedger(),
        lease=lease,
    )


def serve_stdio(
    server: JsonRpcServer,
    *,
    stdin: Iterable[str] | None = None,
    stdout: TextIO | None = None,
    restart_probe: Callable[[], bool] | None = None,
) -> int:
    """Serve ``server`` until the input stream ends; returns an exit code.

    ``restart_probe`` (``orch self-update``, ADR-0031) is consulted after each
    handled message.  When it reports a newer engine revision the server
    finishes the in-flight call and returns, so the client reconnects to the
    reinstalled code; no request is dropped mid-flight.
    """
    source: Iterable[str] = sys.stdin if stdin is None else stdin
    sink: TextIO = sys.stdout if stdout is None else stdout
    server.start_heartbeat()
    try:
        for raw_line in source:
            line = raw_line.strip()
            if not line:
                continue
            try:
                decoded: Any = json.loads(line)
            except ValueError:
                response: dict[str, Any] | None = parse_error_response(
                    "input line is not valid JSON"
                )
            else:
                try:
                    response = server.handle(decoded)
                except Exception as exc:  # noqa: BLE001 - one call never ends the server
                    response = internal_error_response(
                        decoded, f"{type(exc).__name__}: {exc}"
                    )
            if response is not None:
                encoded = _encode_response(response)
                if encoded is None:
                    # The client closed its end: stop serving, keep the exit
                    # code clean, and let ``finally`` release the lease.
                    break
                try:
                    sink.write(encoded + "\n")
                    sink.flush()
                except (BrokenPipeError, OSError):
                    break
            for notification in server.drain_notifications():
                notification_line = _encode_response(notification)
                if notification_line is None:
                    continue
                try:
                    sink.write(notification_line + "\n")
                    sink.flush()
                except (BrokenPipeError, OSError):
                    break
            if restart_probe is not None and restart_probe():
                break
    finally:
        server.close()
    return 0


def _encode_response(message: dict[str, Any]) -> str | None:
    """Encode one response; an unrenderable result becomes an internal error.

    A tool payload is normally JSON already, but the transport is the last
    boundary: an unexpected non-JSON value must cost one JSON-RPC error, never
    the server process (H62/N12).
    """
    try:
        return json.dumps(message, sort_keys=True)
    except (TypeError, ValueError):
        fallback = internal_error_response(message, "response is not JSON-serializable")
        try:
            return json.dumps(fallback, sort_keys=True)
        except (TypeError, ValueError):  # pragma: no cover - the fallback is literal
            return None


def internal_error_response(message: Any, detail: str) -> dict[str, Any]:
    """Render the JSON-RPC internal-error envelope for a request id."""
    request_id = message.get("id") if isinstance(message, Mapping) else None
    if not isinstance(request_id, (str, int)):
        request_id = None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": -32603,
            "message": f"internal server error: {detail}",
        },
    }


def run_stdio(context: ServerContext, **kwargs: Any) -> int:
    """Construct a server for ``context`` and serve stdio."""
    from saberops.self_update import marker_revision, restart_requested

    server = McpServer(context)
    started_revision = marker_revision()
    return serve_stdio(
        server,
        restart_probe=lambda: restart_requested(started_revision),
        **kwargs,
    )
