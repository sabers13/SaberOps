"""Newline-delimited JSON-RPC transport over standard I/O.

MCP's stdio transport is one JSON-RPC message per line on stdin and one
response per line on stdout.  Log or diagnostic output must never be written to
stdout (it would corrupt the stream), so this module writes responses only and
leaves diagnostics to stderr.

The transport is also the last safety boundary: an unexpected handler failure,
an unrenderable result or a client that closes its end costs at most one failed
message, never the server process (H62/N12).  Losing the process would kill
every in-flight background call with it, including a started advisor turn.

Reading happens on a dedicated thread, so a client that cancels one slow
``tools/call`` (``notifications/cancelled``, as Antigravity does at 180 s) is
heard while that handler still waits: the wait stops, no response is sent for
the abandoned id, and the session -- its lease and every background call --
stays up (H66/N18, ADR-0123).
"""

from __future__ import annotations

import json
import queue
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Final, Protocol, TextIO

from saberops.mcp.cancel import (
    CancellationRegistry,
    RequestCancellation,
    bind_request_cancellation,
    unbind_request_cancellation,
)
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

    Reading happens on its own thread, so a client can cancel one slow request
    (``notifications/cancelled``) while its handler still waits and every other
    message keeps its place in the queue.  A cancelled request is abandoned, not
    answered: MCP forbids a reply after the client gave up (H66/N18).  What
    closed Antigravity's session was a ``"id": null`` parse error for a line a
    vendor child had partly read from this stdin (H77).  Ending a
    request never ends the server; only the input stream ending does.
    """
    source: Iterable[str] = sys.stdin if stdin is None else stdin
    sink: TextIO = sys.stdout if stdout is None else stdout
    server.start_heartbeat()
    incoming: queue.Queue[tuple[str, Any, RequestCancellation | None]] = queue.Queue()
    cancellations = CancellationRegistry()
    reader = threading.Thread(
        target=_read_messages,
        args=(source, incoming, cancellations),
        name="saberops-mcp-stdin",
        daemon=True,
    )
    reader.start()
    try:
        while True:
            kind, message, token = incoming.get()
            if kind == _EOF:
                break
            if kind == _PARSE_ERROR:
                response: dict[str, Any] | None = parse_error_response(
                    "input line is not valid JSON"
                )
            else:
                response = _handle_message(server, message, token, cancellations)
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


_EOF: Final[str] = "eof"
_PARSE_ERROR: Final[str] = "parse-error"
_MESSAGE: Final[str] = "message"


def _read_messages(
    source: Iterable[str],
    incoming: queue.Queue[tuple[str, Any, RequestCancellation | None]],
    cancellations: CancellationRegistry,
) -> None:
    """Decode stdin lines onto the dispatcher's queue; absorb cancellations."""
    try:
        for raw_line in source:
            line = raw_line.strip()
            if not line:
                continue
            try:
                decoded: Any = json.loads(line)
            except ValueError:
                incoming.put((_PARSE_ERROR, line, None))
                continue
            if cancellations.absorb(decoded):
                # The client gave up on a request; the dispatcher will drop its
                # response (or skip it entirely when it is still queued).
                continue
            incoming.put((_MESSAGE, decoded, cancellations.register(decoded)))
    except (OSError, ValueError):
        # A closed or unreadable stream ends exactly like EOF: the client is
        # gone, and the finally block still queues the sentinel.
        pass
    finally:
        incoming.put((_EOF, None, None))


def _handle_message(
    server: JsonRpcServer,
    message: Any,
    token: RequestCancellation | None,
    cancellations: CancellationRegistry,
) -> dict[str, Any] | None:
    """Dispatch one message; a cancelled request returns no response at all."""
    if token is not None and token.cancelled():
        # Still queued behind a slow call when the client gave up: run nothing.
        cancellations.release(message, token)
        return None
    context_token = bind_request_cancellation(token)
    try:
        try:
            response: dict[str, Any] | None = server.handle(message)
        except Exception as exc:  # noqa: BLE001 - one call never ends the server
            response = internal_error_response(
                message, f"{type(exc).__name__}: {exc}"
            )
    finally:
        unbind_request_cancellation(context_token)
    if token is not None and cancellations.release(message, token):
        return None
    return response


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
