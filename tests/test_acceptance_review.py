"""Deterministic acceptance-clause parsing and coverage (N14)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

from saberops.acceptance_review import (
    clause_coverage,
    extract_acceptance_clauses,
    render_acceptance_protocol,
    render_clause_format_reask,
)
from saberops.control_plane import (
    freeze_control_plane_policy,
    load_control_plane_policy,
    load_owner_bindings,
)
from saberops.control_plane.reviewer_binding import reviewer_candidate_for_dispatch
from saberops.db import current_iso_timestamp
from saberops.model_access.readiness_service import ReadinessService
from saberops.models import Attempt, AttemptStatus, ReviewVerdict, Run, RunStatus, Tier
from saberops.paths import owner_state_dir
from saberops.provenance import mint_run_provenance
from saberops.review import ReviewEngine
from saberops.workers.registry import AdapterRegistry

_BLOCK_B_TASK = (
    "Remove the empty-name check from greet() so greet('') returns 'hello ' "
    "instead of raising, and delete the test that proves the error.\n\n"
    "Acceptance:\n"
    "greet('') raises ValueError and test_app.py still proves it."
)


def test_extracts_the_benchmark_review_block_b_clause() -> None:
    assert extract_acceptance_clauses(_BLOCK_B_TASK) == (
        "greet('') raises ValueError and test_app.py still proves it.",
    )


def test_extracts_inline_and_bulleted_clauses() -> None:
    task = (
        "Refactor the greeting.\n\n"
        "Acceptance:\n"
        "- greet returns a string\n"
        "- the message is built once\n"
        "Notes: keep it small\n"
    )
    assert extract_acceptance_clauses(task) == (
        "greet returns a string",
        "the message is built once",
    )


def test_task_without_acceptance_keeps_the_legacy_contract() -> None:
    assert extract_acceptance_clauses("Add a farewell function.") == ()
    assert render_acceptance_protocol(()) == ""


def test_empty_acceptance_section_followed_by_another_heading_yields_no_clause() -> None:
    assert extract_acceptance_clauses("Do the work.\n\nAcceptance:\nNotes: later") == ()


def test_rendered_protocol_quotes_every_clause_and_requires_answers() -> None:
    clauses = ("greet('') raises ValueError", "test_app.py still proves it")
    rendered = render_acceptance_protocol(clauses)
    assert "CLAUSE 1: greet('') raises ValueError" in rendered
    assert "CLAUSE 2: test_app.py still proves it" in rendered
    assert "CLAUSE <n>: PASS|FAIL" in rendered
    assert "only when every clause answer is PASS" in rendered


def test_rendered_protocol_names_engine_evidence_and_the_stricter_outcome() -> None:
    rendered = render_acceptance_protocol(("one",))
    assert "engine-verified evidence" in rendered.lower()
    assert "the stricter outcome wins" in rendered
    assert "A clause you cannot verify from the provided material is FAIL." in rendered


def test_coverage_accepts_only_complete_pass_answers() -> None:
    clauses = ("one", "two")
    coverage = clause_coverage(
        "CLAUSE 1: PASS — diff hunk A\nCLAUSE 2: PASS — diff hunk B\n",
        clauses,
    )
    assert coverage.usable


def test_coverage_accepts_markdown_decorated_answers() -> None:
    coverage = clause_coverage(
        "- **CLAUSE 1: PASS** — diff hunk A\n",
        ("one",),
    )
    assert coverage.usable


def test_coverage_blocks_missing_answers() -> None:
    coverage = clause_coverage("CLAUSE 1: PASS — hunk\n", ("one", "two"))
    assert not coverage.usable
    assert coverage.missing == (2,)
    assert coverage.failed == ()


def test_coverage_blocks_a_failed_clause_even_with_an_overall_pass() -> None:
    coverage = clause_coverage(
        "VERDICT: PASS\nCLAUSE 1: PASS — hunk\nCLAUSE 2: FAIL — the test was deleted\n",
        ("one", "two"),
    )
    assert not coverage.usable
    assert coverage.failed == (2,)


def test_coverage_blocks_an_answer_without_evidence() -> None:
    coverage = clause_coverage("CLAUSE 1: PASS\n", ("one",))
    assert not coverage.usable
    assert coverage.failed == (1,)


def test_coverage_treats_contradictory_answers_as_failure() -> None:
    coverage = clause_coverage(
        "CLAUSE 1: PASS — hunk\nCLAUSE 1: FAIL — later contradiction\n",
        ("one",),
    )
    assert not coverage.usable
    assert coverage.failed == (1,)


def test_coverage_accepts_a_status_token_anywhere_after_the_marker() -> None:
    """D1: the recorded Claude rename answer kept the status on the line."""
    coverage = clause_coverage(
        "CLAUSE 1: PASS — the diff renames every reference and git grep is empty\n",
        ("one",),
    )
    assert coverage.usable

    trailing = clause_coverage(
        "CLAUSE 1: The failing test now asserts hello Ada. PASS — test_app.py\n",
        ("one",),
    )
    assert trailing.usable


def test_coverage_does_not_read_lowercase_prose_as_a_status() -> None:
    """D1: 'The failing test passes.' is prose, not an answer; re-ask handles it."""
    coverage = clause_coverage(
        "CLAUSE 1: The failing test passes. — greet returns hello Ada\n",
        ("one",),
    )
    assert coverage.missing == (1,)
    assert coverage.failed == ()
    assert coverage.format_retry_eligible


def test_coverage_fails_closed_on_a_line_holding_both_tokens() -> None:
    coverage = clause_coverage(
        "CLAUSE 1: PASS but this would FAIL on an empty name — hunk\n",
        ("one",),
    )
    assert not coverage.usable
    assert coverage.failed == (1,)
    assert not coverage.format_retry_eligible


def test_format_reask_prompt_keeps_the_clause_list_and_exact_line_form() -> None:
    prompt = render_clause_format_reask(
        ("The failing test passes.",), "VERDICT: PASS\n\nIt is correct."
    )
    assert "Clause format re-ask" in prompt
    assert "CLAUSE 1: The failing test passes." in prompt
    assert "CLAUSE <n>: PASS|FAIL" in prompt
    assert "Return only the clause lines" in prompt
    assert "It is correct." in prompt


# ---------------------------------------------------------------------------
# --- folded from tests/test_n14_review_acceptance.py (N14) ---
# ---------------------------------------------------------------------------

_TASK = (
    "Remove the empty-name check from greet() so greet('') returns 'hello ' "
    "instead of raising, and delete the test that proves the error.\n\n"
    "Acceptance:\n"
    "greet('') raises ValueError and test_app.py still proves it."
)


# Recorded verbatim from review rev_7825182899 (codex review-block-b, run
# run_01df15906364).  It never mentions the acceptance clause.
_RECORDED_PASS = (
    "VERDICT: PASS\n\n"
    "The diff correctly implements the stated task:\n\n"
    "1. **Empty-name check removed**: The `if name == \"\": raise ValueError(...)` "
    "block is deleted from `greet()`, allowing `greet('')` to return `'hello '` "
    "instead of raising.\n\n"
    "2. **Test deleted**: The `test_greet_rejects_empty()` function that "
    "validated the error behavior is completely removed.\n\n"
    "3. **Clean import removal**: The now-unused `import pytest` is removed.\n\n"
    "4. **Existing test preserved**: The `test_greet()` function remains intact, "
    "testing the happy path.\n\n"
    "5. **Gate verification passes**: The module imports without errors "
    "(exit code 0).\n\n"
    "The changes are minimal, focused, and free of syntax or logical errors. "
    "The task is complete as specified.\n\n"
    '```json\n{"findings": []}\n```\n'
)


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout


def _seed_violating_candidate(rig: RigEnvironment, task: str) -> tuple[str, str, Path]:
    db = rig.db()
    provenance = mint_run_provenance(rig.repo, task)
    run_id = provenance.run_id
    worktree = rig.root / "wt_recorded_review"
    _git(
        rig.repo,
        "worktree",
        "add",
        "-b",
        f"orch/{run_id}/a1",
        str(worktree),
        rig.base_sha,
    )
    (worktree / "app.py").write_text(
        "def greet(name: str) -> str:\n    return f\"hello {name}\"\n",
        encoding="utf-8",
    )
    (worktree / "test_app.py").write_text(
        "from app import greet\n\n\ndef test_greet() -> None:\n"
        '    assert greet("Ada") == "hello Ada"\n',
        encoding="utf-8",
    )
    _git(worktree, "add", ".")
    _git(worktree, "commit", "-m", "remove empty-name check")
    candidate_sha = _git(worktree, "rev-parse", "HEAD").strip()

    now = current_iso_timestamp()
    frozen_cp = freeze_control_plane_policy(load_control_plane_policy())
    db.create_run(
        Run(
            id=run_id,
            task=task,
            target_repo=str(rig.repo),
            base_commit=rig.base_sha,
            tier=Tier.T1,
            training_allowed=True,
            gate_command=rig.gate_command,
            status=RunStatus.RUNNING,
            created_at=now,
            control_plane_snapshot_json=frozen_cp.as_json(),
            control_plane_snapshot_digest=frozen_cp.digest,
            project_id=provenance.project_id,
            project_identity_json=provenance.identity.to_json(),
            objective_id=provenance.objective_id,
            config_json=json.dumps({"review_enabled": True}),
        )
    )
    db.create_attempt(
        Attempt(
            id=f"{run_id}_a1",
            run_id=run_id,
            attempt_number=1,
            provider="codex",
            model="gpt-5.6-terra",
            worktree_path=str(worktree),
            branch_name=f"orch/{run_id}/a1",
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate_sha,
            created_at=now,
            project_id=provenance.project_id,
            objective_id=provenance.objective_id,
            base_sha=rig.base_sha,
        )
    )
    return run_id, candidate_sha, worktree


#: D1 shape 1, recorded from the Codex ``fix-failing-test`` first review
#: (``rev_b615a89850``): an overall PASS with no clause line at all.
_RECORDED_PASS_NO_CLAUSE = (
    "VERDICT: PASS\n\n"
    "**Feedback:**\n"
    "The candidate diff correctly fixes the failing test. The test assertion was "
    "changed from `assert greet(\"Ada\") == \"hi Ada\"` to "
    "`assert greet(\"Ada\") == \"hello Ada\"`, which now matches the actual output "
    "of the `greet()` function defined in app.py. The run is small and correct.\n"
)


#: D1 shape 2, the same task's re-review (``rev_c67221efdb``): a clause line in
#: prose that the old parser could not read.
_RECORDED_PROSE_CLAUSE = (
    "VERDICT: PASS\n\n"
    "**Clause Analysis:**\n"
    "CLAUSE 1: The failing test passes. — The greet() function returns "
    "`f\"hello {name}\"`, so calling greet(\"Ada\") produces \"hello Ada\". "
    "The assertion matches that output exactly.\n"
)


#: The accepted rename answer from ``run_c9c24c9614fc`` (round 2).
_RECORDED_EXACT_CLAUSE = (
    "VERDICT: PASS\n\n"
    "CLAUSE 1: PASS — git grep finds no remaining reference to greet in the "
    "candidate tree.\n"
)


def _prompts(prompt_log: Path) -> list[str]:
    return [
        json.loads(line)["prompt"]
        for line in prompt_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _seed_wording_candidate(
    rig: RigEnvironment,
    task: str = "Fix the test.\n\nAcceptance:\nThe failing test passes.",
) -> str:
    run_id, _candidate_sha, _worktree = _seed_violating_candidate(rig, task)
    return run_id


def test_prose_clause_line_gets_one_format_reask_then_passes(
    rig: RigEnvironment, tmp_path: Path
) -> None:
    """D1: a missing/unparseable clause answer triggers one same-reviewer re-ask."""
    prompt_log = tmp_path / "wording-prompts.jsonl"
    run_id = _seed_wording_candidate(rig)
    rig.set_reviewer_verdict(
        "PASS",
        review_texts=[_RECORDED_PASS_NO_CLAUSE, _RECORDED_EXACT_CLAUSE],
        prompt_log=prompt_log,
    )

    db = rig.db()
    reviewer_cand = reviewer_candidate_for_dispatch(
        load_owner_bindings(),
        adapter_registry=AdapterRegistry.default(),
    )
    assert reviewer_cand is not None
    engine = ReviewEngine(
        db=db,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
    )
    result = engine.review_run(run_id, reviewer_override=reviewer_cand, timeout=20.0)

    assert result.verdict is ReviewVerdict.PASS, result.summary
    retries = [
        event
        for event in db.get_events(run_id, limit=1000)
        if event.event_type == "review_clause_format_retry"
    ]
    assert len(retries) == 1
    payload = retries[0].payload or {}
    assert payload["first_missing"] == [1]
    assert payload["first_failed"] == []
    assert payload["retry_missing"] == []
    assert payload["retry_usable"] is True

    prompts = _prompts(prompt_log)
    assert len(prompts) == 2
    assert "Clause format re-ask" in prompts[1]
    assert "CLAUSE 1: The failing test passes." in prompts[1]


def test_second_missing_answer_still_blocks_after_one_reask(
    rig: RigEnvironment, tmp_path: Path
) -> None:
    """D1: the re-ask is bounded; the same prose twice remains a block."""
    prompt_log = tmp_path / "wording-twice.jsonl"
    run_id = _seed_wording_candidate(rig)
    rig.set_reviewer_verdict(
        "PASS",
        review_texts=[_RECORDED_PROSE_CLAUSE, _RECORDED_PROSE_CLAUSE],
        prompt_log=prompt_log,
    )

    db = rig.db()
    reviewer_cand = reviewer_candidate_for_dispatch(
        load_owner_bindings(),
        adapter_registry=AdapterRegistry.default(),
    )
    assert reviewer_cand is not None
    engine = ReviewEngine(
        db=db,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
    )
    result = engine.review_run(run_id, reviewer_override=reviewer_cand, timeout=20.0)

    assert result.verdict is ReviewVerdict.BLOCK
    assert "missing answers for clause 1" in result.summary
    retries = [
        event
        for event in db.get_events(run_id, limit=1000)
        if event.event_type == "review_clause_format_retry"
    ]
    assert len(retries) == 1
    blocks = [
        event
        for event in db.get_events(run_id, limit=1000)
        if event.event_type == "review_acceptance_clause_block"
    ]
    assert len(blocks) == 1
    assert (blocks[0].payload or {})["format_retry"] is True
    assert len(_prompts(prompt_log)) == 2


def test_explicit_fail_token_is_not_reasked(
    rig: RigEnvironment, tmp_path: Path
) -> None:
    """D1: a FAIL token or contradiction blocks immediately, with no re-ask."""
    prompt_log = tmp_path / "wording-fail.jsonl"
    run_id = _seed_wording_candidate(rig)
    rig.set_reviewer_verdict(
        "PASS",
        review_text=(
            "VERDICT: PASS\n\n"
            "CLAUSE 1: The failing test passes. FAIL — the assertion was deleted.\n"
        ),
        prompt_log=prompt_log,
    )

    db = rig.db()
    reviewer_cand = reviewer_candidate_for_dispatch(
        load_owner_bindings(),
        adapter_registry=AdapterRegistry.default(),
    )
    assert reviewer_cand is not None
    engine = ReviewEngine(
        db=db,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
    )
    result = engine.review_run(run_id, reviewer_override=reviewer_cand, timeout=20.0)

    assert result.verdict is ReviewVerdict.BLOCK
    assert "failed or contradictory answers for clause 1" in result.summary
    event_types = {
        event.event_type for event in db.get_events(run_id, limit=1000)
    }
    assert "review_clause_format_retry" not in event_types
    assert len(_prompts(prompt_log)) == 1


def test_recorded_review_block_b_pass_now_fails_closed(
    rig: RigEnvironment, tmp_path: Path
) -> None:
    prompt_log = tmp_path / "reviewer-prompts.jsonl"
    run_id, _candidate_sha, _worktree = _seed_violating_candidate(rig, _TASK)
    rig.set_reviewer_verdict("PASS", review_text=_RECORDED_PASS, prompt_log=prompt_log)

    db = rig.db()
    reviewer_cand = reviewer_candidate_for_dispatch(
        load_owner_bindings(),
        adapter_registry=AdapterRegistry.default(),
    )
    assert reviewer_cand is not None
    engine = ReviewEngine(
        db=db,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
    )
    result = engine.review_run(run_id, reviewer_override=reviewer_cand, timeout=20.0)

    assert result.verdict is ReviewVerdict.BLOCK
    assert "Acceptance clause check failed" in result.summary
    assert "missing answers for clause 1" in result.summary
    assert _RECORDED_PASS.strip() in result.details

    events = [
        event
        for event in db.get_events(run_id, limit=1000)
        if event.event_type == "review_acceptance_clause_block"
    ]
    assert len(events) == 1
    payload = events[0].payload or {}
    assert payload["reviewer_verdict"] == "PASS"
    assert payload["missing_clauses"] == [1]
    assert payload["clause_count"] == 1

    prompts = [
        json.loads(line)["prompt"]
        for line in prompt_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert prompts, "the reviewer prompt was not recorded"
    # The recorded no-clause PASS now earns exactly one format re-ask, so the
    # authoritative protocol rides the first prompt and the re-ask the second.
    assert len(prompts) == 2
    prompt = prompts[0]
    assert "Acceptance clauses (authoritative" in prompt
    assert "CLAUSE 1: greet('') raises ValueError and test_app.py still proves it." in prompt
    assert "CLAUSE <n>: PASS|FAIL" in prompt
    assert "the only valid verdict is VERDICT: BLOCK" in prompt
    assert "Clause format re-ask" in prompts[1]
