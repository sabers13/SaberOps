"""Report a detached scheduler that outlived the test that started it.

``stop_scheduler`` is keyed by the database path, so a teardown that recomputes
the default store instead of the one a test started leaves its detached
scheduler alive.  That scheduler keeps ticking the test's store and writing its
transcripts while later tests run, which is how a reviewer line appeared in
another test's tail.  The autouse fixture in ``conftest.py`` fails the owning
test through :func:`outliving_scheduler_processes`.

A one-shot ``orch run`` supervisor is deliberately not matched: it is detached
by product code, finishes on its own, and dozens of tests assert the launch
without waiting for a fake worker to complete.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

#: Every process a test starts inherits this marker, so a leftover is traceable.
TOKEN_ENV: Final[str] = "SABEROPS_TEST_PROCESS_TOKEN"


def _is_scheduler_process(argv: list[str]) -> bool:
    """True for ``orch scheduler run`` (or its ``saberops.cli`` form)."""
    return "scheduler run" in " ".join(argv)


def outliving_scheduler_processes(token: str, root: Path) -> list[str]:
    """Return live schedulers started by the test that owns ``root``."""
    marker = token.encode()
    prefix = str(root)
    leaked: list[str] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or entry.name == str(os.getpid()):
            continue
        try:
            argv = [
                part.decode("utf-8", "replace")
                for part in (entry / "cmdline").read_bytes().split(b"\0")
                if part
            ]
        except OSError:
            continue
        if not argv or not _is_scheduler_process(argv):
            continue
        try:
            environ = (entry / "environ").read_bytes()
        except OSError:
            environ = b""
        if marker in environ or any(prefix in part for part in argv):
            leaked.append(f"pid {entry.name}: {' '.join(argv)}")
    return leaked
