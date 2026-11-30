"""Static attribution for a failed batch stack gate.

A batch stack gate judges several reviewed lane candidates at once.  When it
fails, the engine must not guess which lane is responsible: static evidence
comes first, and only an inconclusive result falls back to gating prefixes of
the stack (design report section 5, lane R5).

This module owns the parts that do not touch batch records:

* :func:`classify_gate_outcome` separates a real test/lint ``FAIL`` from an
  ``INFRA`` or ``TIMEOUT`` result, which is never attributed to a lane;
* :func:`static_attribution` invokes the repository's existing
  ``scripts/attribute_failures.py`` over each member candidate (the same
  selector-based, pytest-free evidence the integration gate documents in
  ``docs/gate.md``) and parses its per-lane sections;
* :func:`failures_from_gate_log` finds the failed node ids in a gate log so the
  script gets the same ``failed.txt`` the integration gate would give it.

Nothing here launches pytest, launches a vendor CLI, or mutates a batch.  The
batch engine decides what to do with :class:`StaticAttribution`; a decisive
high-confidence lane is a drop candidate, while interaction, glue, low
confidence, no signal, and an unavailable attributor are not proof.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from saberops.gate_runner import GateReceipt, GateScratchBackend

#: Static attribution is selector work plus git reads; it never runs tests.
ATTRIBUTION_TIMEOUT_SECONDS = 300

#: The script the integration gate already documents for this exact job.
ATTRIBUTION_SCRIPT = Path("scripts") / "attribute_failures.py"


class GateOutcome(StrEnum):
    """The deterministic class of one gate execution."""

    PASS = "PASS"
    FAIL = "FAIL"
    INFRA = "INFRA"
    TIMEOUT = "TIMEOUT"


@dataclass(frozen=True)
class AttributionLane:
    """One batch member offered to the static attributor."""

    lane_id: str
    run_id: str
    candidate_sha: str


@dataclass(frozen=True)
class StaticAttribution:
    """What the static evidence says about a failed stack gate.

    ``decisive`` is set only for exactly one lane at high confidence with no
    interaction, glue or unattributed section.  Everything else is evidence the
    caller must not turn into a drop on its own.
    """

    decisive: AttributionLane | None = None
    interaction: bool = False
    unattributed: bool = False
    glue: bool = False
    low_confidence: bool = False
    raw: str = ""
    note: str | None = None
    invoked: bool = False


class StaticAttributor(Protocol):
    """The injectable static-attribution seam (fake in tests)."""

    def __call__(
        self,
        *,
        repo: Path,
        base_sha: str,
        head_sha: str,
        gate_log: Path,
        lanes: Sequence[AttributionLane],
    ) -> StaticAttribution:
        """Attribute failures from the gate log to one of ``lanes``."""


_INFRA_FAILURE = re.compile(
    r"infrastructure|preflight|no receipt|raised unexpected|persist|mutated",
    re.IGNORECASE,
)
_FAILED_NODE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)")
_HEADING = re.compile(r"^##\s+(.+?)\s*$")
_CONFIDENCE = re.compile(r"^(?P<name>.+?)\s+\((?P<level>high|low) confidence\)$")


def classify_gate_outcome(
    receipt: GateReceipt | None, failure: str | None
) -> GateOutcome:
    """Classify one gate execution without trusting an exit code alone.

    A missing receipt, an infrastructure/preflight/evidence failure, a launch
    or termination failure, or a ``NOT_RUN`` scratch backend is ``INFRA``.  A
    timed-out receipt is ``TIMEOUT``.  Only a receipt that actually ran and
    failed for its own reasons is ``FAIL`` -- the one class a lane may be
    blamed for.
    """
    if receipt is None:
        return GateOutcome.INFRA
    if failure is not None and (
        receipt.passed() or _INFRA_FAILURE.search(failure)
    ):
        return GateOutcome.INFRA
    if receipt.timed_out:
        return GateOutcome.TIMEOUT
    if (
        receipt.launch_failed
        or receipt.termination_incomplete
        or receipt.evidence_persistence_failed
        or receipt.actual_scratch_backend is GateScratchBackend.NOT_RUN
    ):
        return GateOutcome.INFRA
    if receipt.passed():
        return GateOutcome.PASS
    return GateOutcome.FAIL


def failures_from_gate_log(text: str) -> tuple[str, ...]:
    """Return the failed pytest node ids a gate log names, in first-seen order."""
    failures: list[str] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        match = _FAILED_NODE.match(raw.strip())
        if match is None:
            continue
        node = match.group(1).rstrip(",")
        if node not in seen:
            seen.add(node)
            failures.append(node)
    return tuple(failures)


def parse_attribution_markdown(
    text: str, lanes: Sequence[AttributionLane]
) -> StaticAttribution:
    """Interpret ``scripts/attribute_failures.py`` markdown sections.

    Decisive means exactly one member lane bucket at ``high confidence`` and no
    interaction, unattributed or GLUE bucket.  A low-confidence lane is not
    decisive: the design requires high confidence before a lane is dropped.
    """
    by_lane = {lane.lane_id: lane for lane in lanes}
    high: list[AttributionLane] = []
    low = False
    interaction = False
    unattributed = False
    glue = False
    for line in text.splitlines():
        heading_match = _HEADING.match(line)
        if heading_match is None:
            continue
        heading = heading_match.group(1)
        confidence = _CONFIDENCE.match(heading)
        if confidence is not None:
            name = confidence.group("name")
            level = confidence.group("level")
            if name in by_lane:
                if level == "high":
                    high.append(by_lane[name])
                else:
                    low = True
            elif name == "GLUE":
                glue = True
            else:
                unattributed = True
            continue
        if heading == "interaction":
            interaction = True
        elif heading == "unattributed":
            unattributed = True
    decisive = None
    if len(high) == 1 and not low and not interaction and not unattributed and not glue:
        decisive = high[0]
    return StaticAttribution(
        decisive=decisive,
        interaction=interaction,
        unattributed=unattributed,
        glue=glue,
        low_confidence=low,
        raw=text,
        invoked=True,
    )


def static_attribution(
    *,
    repo: Path,
    base_sha: str,
    head_sha: str,
    gate_log: Path,
    lanes: Sequence[AttributionLane],
) -> StaticAttribution:
    """Run ``scripts/attribute_failures.py`` over each member candidate.

    The script evaluates each lane's exact tree in a private temporary clone and
    never executes pytest; it is the same static evidence ``docs/gate.md``
    directs a human to.  A missing log, script, or interpreter fails soft as an
    inconclusive result: no evidence is not a lane's fault.
    """
    if not gate_log.is_file():
        return StaticAttribution(note=f"gate log is missing: {gate_log}")
    try:
        log_text = gate_log.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return StaticAttribution(note=f"gate log is unreadable: {exc}")
    script = repo / ATTRIBUTION_SCRIPT
    if not script.is_file():
        return StaticAttribution(note=f"attribution script is missing: {script}")
    failures = failures_from_gate_log(log_text)
    argv = [
        sys.executable,
        str(script),
        "--base",
        base_sha,
        "--head",
        head_sha,
        "--gate-log",
        str(gate_log),
    ]
    for lane in lanes:
        argv.extend(["--lane", f"{lane.lane_id}={lane.candidate_sha}"])
    try:
        with tempfile.TemporaryDirectory(
            prefix="saberops-batch-attribution-"
        ) as directory:
            failed = Path(directory) / "failed.txt"
            failed.write_text(
                "".join(f"{node}\n" for node in failures), encoding="utf-8"
            )
            argv.extend(["--failed", str(failed)])
            completed = subprocess.run(
                argv,
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=ATTRIBUTION_TIMEOUT_SECONDS,
                check=False,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        return StaticAttribution(note=f"attribution could not run: {exc}")
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        first = detail[0] if detail else "no output"
        return StaticAttribution(
            note=f"attribution exited {completed.returncode}: {first}"
        )
    parsed = parse_attribution_markdown(completed.stdout, lanes)
    if not completed.stdout.strip():
        return StaticAttribution(note="attribution produced no sections")
    return parsed


__all__ = [
    "ATTRIBUTION_SCRIPT",
    "ATTRIBUTION_TIMEOUT_SECONDS",
    "AttributionLane",
    "GateOutcome",
    "StaticAttribution",
    "StaticAttributor",
    "classify_gate_outcome",
    "failures_from_gate_log",
    "parse_attribution_markdown",
    "static_attribution",
]
