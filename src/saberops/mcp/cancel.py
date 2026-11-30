"""Client cancellation of one in-flight MCP request (H66/N18).

MCP lets a client abandon a request with ``notifications/cancelled`` and tells
the receiver to stop processing it and to send no response.  Antigravity does
exactly that when one ``tools/call`` outlives its 180 s cap: the request is
gone, and MCP forbids a reply for its id afterwards (H66/N18).  (Antigravity's
``invalid request`` close was a null-id parse error, not a late reply: H77.)

The stdio transport therefore reads messages on its own thread, so a
cancellation is observed while a slow handler is still waiting.  The handler
asks :func:`current_request_cancelled` and stops; the transport drops the
response for that id.  A cancellation can never end the session: the lease,
the heartbeat and every started background call stay exactly where they were.

The token travels in a :mod:`contextvars` variable because the tool handlers
are plain callables several layers below the transport; a direct
``registry.call`` (a test, the CLI) has no token and reads as not cancelled.
"""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Mapping
from typing import Any

__all__ = [
    "CancellationRegistry",
    "RequestCancellation",
    "bind_request_cancellation",
    "current_request_cancelled",
    "unbind_request_cancellation",
]


class RequestCancellation:
    """One request's "the client is gone" flag."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    def cancelled(self) -> bool:
        return self._event.is_set()


_CURRENT: contextvars.ContextVar[RequestCancellation | None] = contextvars.ContextVar(
    "saberops_mcp_cancellation", default=None
)

_CANCEL_METHOD = "notifications/cancelled"


def _request_key(value: Any) -> tuple[str, Any] | None:
    """A hashable JSON-RPC id, or ``None`` for a value that cannot be one."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    return (type(value).__name__, value)


def current_request_cancelled() -> bool:
    """Whether the request this thread is serving was cancelled by its client."""
    token = _CURRENT.get()
    return token is not None and token.cancelled()


def bind_request_cancellation(
    token: RequestCancellation | None,
) -> contextvars.Token[RequestCancellation | None]:
    return _CURRENT.set(token)


def unbind_request_cancellation(
    token: contextvars.Token[RequestCancellation | None],
) -> None:
    _CURRENT.reset(token)


class CancellationRegistry:
    """The requests this session has read and not finished, by id.

    The reader thread registers a request as soon as it decodes it, so a
    cancellation that arrives while the request is still queued for the
    dispatcher is matched too.  A completed id is dropped: a late or repeated
    cancellation for it is ignored rather than leaking onto a reused id.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[tuple[str, Any], RequestCancellation] = {}

    def register(self, message: Any) -> RequestCancellation | None:
        """Register one decoded message's request id, if it has one."""
        if not isinstance(message, Mapping):
            return None
        if "id" not in message:
            return None
        key = _request_key(message.get("id"))
        if key is None:
            return None
        token = RequestCancellation()
        with self._lock:
            self._requests[key] = token
        return token

    def release(self, message: Any, token: RequestCancellation) -> bool:
        """Drop one finished request; ``True`` when its client cancelled it."""
        key = _request_key(message.get("id")) if isinstance(message, Mapping) else None
        if key is not None:
            with self._lock:
                if self._requests.get(key) is token:
                    del self._requests[key]
        return token.cancelled()

    def absorb(self, message: Any) -> bool:
        """Consume a cancellation notification; ``True`` when it was one."""
        if not isinstance(message, Mapping) or message.get("method") != _CANCEL_METHOD:
            return False
        params = message.get("params")
        request_id = params.get("requestId") if isinstance(params, Mapping) else None
        key = _request_key(request_id)
        if key is None:
            return True
        with self._lock:
            token = self._requests.get(key)
        # Cancel outside the lock: a handler may be polling the flag right now.
        if token is not None:
            token.cancel()
        return True
