"""Owner steering notes, delivered at the next worker attempt boundary.

A note is never typed into a live worker: it is recorded on the job and
included in the prompt of the next attempt that starts for the job's current
run, which is the next safe point (ADR-0016).  Delivery is recorded once, on
the attempt whose prompt carried the note; later attempts do not repeat it.

The orchestrator only reads notes at attempt assembly and records delivery
after the attempt row exists, so a note cannot reach a process that is
already running.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from saberops.jobs.models import SteeringNote

if TYPE_CHECKING:
    from saberops.db import Database

__all__ = [
    "NOTE_SCOPE_CONFLICT_EVENT",
    "append_steering_section",
    "note_path_mentions",
    "note_resolution_view",
    "note_scope_conflicts",
    "note_scope_notices",
    "record_note_scope_conflict",
    "record_steering_delivery",
    "render_steering_section",
    "steering_section_for_run",
    "undelivered_note_block_text",
    "undelivered_notes_for_run",
]

#: Durable job event recording that one steering note mentioned work outside
#: the job's declared edit scope.  The event is owner-facing evidence: it never
#: changes the scope and never blocks the note's delivery.
NOTE_SCOPE_CONFLICT_EVENT = "note_scope_conflict"

#: A path-looking token in a note: an optional directory prefix plus a name
#: with a short alphabetic suffix (``tests/test_calc.py``), or a directory
#: prefix alone (``tests/``).  URLs and absolute paths are filtered out before
#: this point; a suffix allowlist keeps prose such as ``e.g.`` from matching.
#: A period that ends the sentence (``in test_calc.py.``) may follow a path; a
#: period that continues the name (``calc.py.bak``) may not.
_NOTE_PATH_RE = re.compile(
    r"(?<![\w./-])((?:[\w.-]+/)*[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,9})(?![\w/-]|\.[\w/-])"
    r"|(?<![\w./-])((?:[\w.-]+/)+)(?![\w-]|\.[\w-])"
)

#: File suffixes an owner note may name as a repository path.  The allowlist is
#: deliberately narrow: an unknown suffix is not evidence, and a missed path is
#: only a missed notice, never a scope change.
_NOTE_PATH_SUFFIXES = frozenset(
    {
        ".bash",
        ".c",
        ".cc",
        ".cfg",
        ".cjs",
        ".cpp",
        ".css",
        ".go",
        ".h",
        ".hpp",
        ".html",
        ".ini",
        ".j2",
        ".java",
        ".jinja",
        ".js",
        ".json",
        ".jsonl",
        ".jsx",
        ".kt",
        ".lock",
        ".lua",
        ".md",
        ".mjs",
        ".php",
        ".pl",
        ".py",
        ".pyi",
        ".rb",
        ".rs",
        ".rst",
        ".sh",
        ".sql",
        ".swift",
        ".toml",
        ".ts",
        ".tsx",
        ".txt",
        ".yaml",
        ".yml",
        ".zsh",
    }
)

#: Sentence cues that mark a path as something to leave alone rather than a
#: requested edit.  A negated sentence is skipped whole, so a note that says
#: "do not change tests/" never raises a false scope notice.
_NOTE_NEGATION_CUES = (
    "do not",
    "don't",
    "must not",
    "never",
    "without",
    "avoid",
    "leave alone",
    "not touch",
    "no changes to",
    "out of scope",
    "outside the scope",
)

_STEERING_BANNER = (
    "[STEERING NOTES]\n"
    "Corrections for work already in progress. Owner notes come from the owner; "
    "an older advisor note is advice, not authority. Apply them to the current "
    "attempt; keep completed work and do not redo it."
)


def render_steering_section(notes: tuple[SteeringNote, ...] | list[SteeringNote]) -> str:
    """Render one bounded, clearly delimited section for the attempt prompt."""
    lines = [_STEERING_BANNER, ""]
    for note in notes:
        source = "advisor" if getattr(note, "source", "owner") == "advisor" else "owner"
        lines.append(f"- ({note.created_at}) [{source}] {note.body}")
    return "\n".join(lines)


def append_steering_section(prompt: str, section: str) -> str:
    if not section:
        return prompt
    return prompt.rstrip() + "\n\n" + section.rstrip()


def steering_section_for_run(db: Database, run_id: str) -> tuple[str, tuple[SteeringNote, ...]]:
    """Section text plus the pending notes it covers (a read; no delivery mark)."""
    from saberops.jobs.store import pending_steering_notes_for_run

    notes = tuple(pending_steering_notes_for_run(db, run_id))
    if not notes:
        return "", ()
    return render_steering_section(notes), notes


def record_steering_delivery(
    db: Database,
    notes: tuple[SteeringNote, ...] | list[SteeringNote],
    *,
    run_id: str,
    attempt_id: str,
) -> tuple[SteeringNote, ...]:
    """Mark these notes delivered to ``attempt_id`` once and return the winners."""
    from saberops.jobs.store import mark_steering_notes_delivered

    if not notes:
        return ()
    delivered = tuple(
        mark_steering_notes_delivered(
            db,
            [note.note_id for note in notes],
            run_id=run_id,
            attempt_id=attempt_id,
        )
    )
    if delivered:
        db.record_event(
            run_id,
            "steering_notes_delivered",
            attempt_id=attempt_id,
            payload={
                "note_ids": [note.note_id for note in delivered],
                "count": len(delivered),
                "job_ids": sorted({note.job_id for note in delivered}),
            },
        )
    return delivered


def undelivered_notes_for_run(
    db: Database, run_id: str
) -> tuple[SteeringNote, ...]:
    """Notes on the run's job that never reached a worker (read-only).

    Empty for a standalone run with no job record: notes are job state, so a
    run that belongs to no job can carry none.
    """
    from saberops.jobs.store import find_job_for_run, pending_steering_notes_for_job

    job = find_job_for_run(db, run_id)
    if job is None:
        return ()
    return tuple(pending_steering_notes_for_job(db, job.job_id))


def note_path_mentions(body: str) -> tuple[str, ...]:
    """Repository-relative paths an owner note names (deterministic, read-only).

    Only path-shaped tokens with a known source suffix or a directory prefix
    count.  A sentence that says to leave something alone is skipped whole, so
    the evidence is conservative: an unrecognized note yields no mention, never
    a guessed one.
    """
    from saberops.gate_scope import GateScopeError, normalize_path

    mentions: list[str] = []
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+", body or ""):
        lowered = sentence.lower()
        if "://" in sentence or any(cue in lowered for cue in _NOTE_NEGATION_CUES):
            continue
        for match in _NOTE_PATH_RE.finditer(sentence):
            raw = (match.group(1) or match.group(2) or "").strip()
            if not raw or raw.startswith(("/", "~", "-")):
                continue
            if match.group(1) is not None:
                suffix = "." + raw.rsplit(".", 1)[-1].lower()
                if suffix not in _NOTE_PATH_SUFFIXES:
                    continue
            try:
                normalized = normalize_path(raw)
            except GateScopeError:
                continue
            if normalized not in mentions:
                mentions.append(normalized)
    return tuple(mentions)


def note_scope_conflicts(
    body: str, declared_scope: Sequence[str]
) -> tuple[str, ...]:
    """Paths the note names outside the job's declared edit scope.

    ``declared_scope`` is the plan lane's ``owns`` list -- the only reliable
    edit-scope signal a job carries.  An ordinary job with no declaration has
    no scope evidence, so its notes behave exactly as before.
    """
    scope = tuple(entry for entry in declared_scope if str(entry).strip())
    if not scope:
        return ()
    mentions = note_path_mentions(body)
    if not mentions:
        return ()
    from saberops.gate_scope import GateScopeError, check_write_scope

    try:
        check = check_write_scope(mentions, scope)
    except GateScopeError:
        return ()
    return check.out_of_scope


def _scope_notice_detail(
    note_id: int, paths: Sequence[str], declared_scope: Sequence[str]
) -> str:
    return (
        f"Steering note {note_id} mentions {', '.join(paths)} outside this job's "
        f"declared edit scope ({', '.join(declared_scope)}). The note is delivered "
        "unchanged and SaberOps did not widen the scope. To allow that work, widen "
        "the lane's owns through an owner-approved plan revision; otherwise the "
        "worker may leave it undone."
    )


def record_note_scope_conflict(
    db: Any, job: Any, note: SteeringNote, *, now: Any = None
) -> dict[str, Any] | None:
    """Record one durable owner notice when a note names out-of-scope paths.

    Called once when the note is recorded, so reject, redirect, resume and a
    plain ``note_job`` all surface the conflict before the next attempt starts.
    Nothing here changes the edit scope or the note body: this is evidence only.
    """
    from saberops.jobs.store import append_event
    from saberops.plan_runner import lane_touches_for_job

    declared = lane_touches_for_job(db, job.job_id)
    conflicts = note_scope_conflicts(note.body, declared)
    if not conflicts:
        return None
    payload: dict[str, Any] = {
        "note_id": note.note_id,
        "paths": list(conflicts),
        "declared_scope": list(declared),
        "detail": _scope_notice_detail(note.note_id, conflicts, declared),
    }
    append_event(db, job.job_id, NOTE_SCOPE_CONFLICT_EVENT, payload, now=now)
    return payload


def note_scope_notices(db: Any, job_id: str) -> tuple[dict[str, Any], ...]:
    """Every durable out-of-scope note notice recorded on a job (read-only)."""
    from saberops.jobs.store import list_events

    notices: list[dict[str, Any]] = []
    for event in list_events(db, job_id):
        if event.get("kind") != NOTE_SCOPE_CONFLICT_EVENT:
            continue
        raw = event.get("payload_json")
        try:
            payload = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        notices.append(
            {
                **payload,
                "seq": event.get("seq"),
                "at": event.get("at"),
            }
        )
    return tuple(notices)


def undelivered_note_block_text(job_id: str, notes: tuple[SteeringNote, ...]) -> str:
    """One refusal reason shared by acceptance, auto-accept and the projections."""
    ids = ", ".join(str(note.note_id) for note in notes) or "none"
    label = "note" if len(notes) == 1 else "notes"
    return (
        f"job {job_id} has {len(notes)} undelivered steering {label} ({ids}); "
        "the correction never reached a worker, so the candidate cannot be accepted. "
        f"Call redirect_job(job_id='{job_id}', text=...) to carry the pending "
        f"{label} into a new attempt, or discard_note(note_id=...) to drop a "
        f"{label} that no longer applies."
    )


def note_resolution_view(job_id: str, note_ids: Sequence[int]) -> dict[str, Any]:
    """The redirect-or-discard instruction a projection shows the planner."""
    ids = [int(note_id) for note_id in note_ids]
    first = ids[0] if ids else None
    return {
        "job_id": job_id,
        "note_ids": ids,
        "detail": (
            f"{len(ids)} steering note(s) never reached a worker, so acceptance "
            "is blocked. redirect_job stops the current attempt, keeps its work and "
            "carries the note into the continuation attempt; discard_note drops a "
            "note that no longer applies."
        ),
        "redirect": {
            "tool": "redirect_job",
            "job_id": job_id,
            "cli": f"orch job redirect {job_id} --text \"<correction>\"",
        },
        "discard": {
            "tool": "discard_note",
            "note_id": first,
            "cli": f"orch job note-discard {first}" if first is not None else None,
        },
    }
