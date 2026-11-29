"""Engine-verified review evidence is built from the candidate tree (ADR-0055)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from benchmark_core import TASKS_BY_ID, benchmark_gate_command, create_toy_repository
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

from saberops.caller_evidence import MAX_UNCALLED, find_uncalled_definitions, render_caller_evidence
from saberops.control_plane import (
    freeze_control_plane_policy,
    load_control_plane_policy,
    load_owner_bindings,
)
from saberops.control_plane.reviewer_binding import reviewer_candidate_for_dispatch
from saberops.db import current_iso_timestamp
from saberops.model_access.readiness_service import ReadinessService
from saberops.models import (
    Attempt,
    AttemptStatus,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
    Tier,
)
from saberops.paths import owner_state_dir
from saberops.process import run_process
from saberops.provenance import RunProvenance, mint_run_provenance
from saberops.review import ReviewEngine
from saberops.review_evidence import build_review_evidence
from saberops.review_policy import FINDINGS_PROMPT
from saberops.validation_policy import MAX_WORKER_INSTRUCTION_LINES, WORKER_INSTRUCTIONS
from saberops.workers.registry import AdapterRegistry


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Toy Owner")
    _git(repo, "config", "user.email", "toy-owner@example.com")
    (repo / "app.py").write_text(
        'def greet(name: str) -> str:\n    return f"hello {name}"\n', encoding="utf-8"
    )
    (repo / "cli.py").write_text(
        "from app import greet\n\n\ndef main() -> None:\n    print(greet('Ada'))\n",
        encoding="utf-8",
    )
    (repo / "test_app.py").write_text(
        "from app import greet\n\n\ndef test_greet() -> None:\n"
        '    assert greet("Ada") == "hi Ada"\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD").strip()


def _commit(repo: Path) -> None:
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "candidate")


def test_unchanged_imported_module_content_reaches_the_reviewer(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    (repo / "test_app.py").write_text(
        "from app import greet\n\n\ndef test_greet() -> None:\n"
        '    assert greet("Ada") == "hello Ada"\n',
        encoding="utf-8",
    )
    _commit(repo)

    evidence = build_review_evidence(
        worktree=repo,
        base_commit=base,
        task="Fix the failing test.\n\nAcceptance:\nThe failing test passes.",
        clauses=("The failing test passes.",),
        gate_command="python -B -c 'import app'",
        gate_exit_code=0,
        gate_stdout="",
    )

    assert "--- app.py (candidate HEAD content) ---" in evidence
    assert 'return f"hello {name}"' in evidence
    assert "--- test_app.py (candidate HEAD content) ---" in evidence
    assert "Gate command output (engine-run; exact command below)" in evidence
    assert "$ python -B -c 'import app'" in evidence
    assert "exit 0" in evidence


def test_repository_wide_clause_gets_the_engines_own_search(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    for name in ("app.py", "cli.py", "test_app.py"):
        path = repo / name
        path.write_text(
            path.read_text(encoding="utf-8").replace("greet", "welcome"),
            encoding="utf-8",
        )
    _commit(repo)

    evidence = build_review_evidence(
        worktree=repo,
        base_commit=base,
        task="Rename greet to welcome everywhere.\n\nAcceptance:\n"
        "No reference to greet remains in the repository.",
        clauses=("No reference to greet remains in the repository.",),
    )

    assert "$ git grep -n -I -i -e greet HEAD -- ." in evidence
    assert "exit 1 (no matches)" in evidence


def test_search_results_are_shown_when_a_clause_is_not_satisfied(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    (repo / "README.md").write_text("# toy\n", encoding="utf-8")
    _commit(repo)

    evidence = build_review_evidence(
        worktree=repo,
        base_commit=base,
        task="Rename greet to welcome.\n\nAcceptance:\n"
        "No reference to greet remains in the repository.",
        clauses=("No reference to greet remains in the repository.",),
    )

    assert "exit 0 (" in evidence
    assert "app.py" in evidence


def test_an_empty_candidate_states_that_the_engine_saw_no_change(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    evidence = build_review_evidence(
        worktree=repo,
        base_commit=base,
        task="Do the work.\n\nAcceptance:\nThe work is done.",
        clauses=("The work is done.",),
    )

    assert "none" in evidence
    assert "the engine found no file changed" in evidence


def test_deleted_assertions_are_engine_evidence(tmp_path: Path) -> None:
    """Covers: H41 (a removed assertion reaches the reviewer as engine evidence)."""
    repo, _base = _repo(tmp_path)
    (repo / "app.py").write_text(
        "def greet(name: str) -> str:\n"
        "    assert name\n"
        "    return f\"hello {name}\"\n",
        encoding="utf-8",
    )
    _commit(repo)
    with_assert = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "app.py").write_text(
        "def greet(name: str) -> str:\n"
        "    return f\"hello {name}\"\n",
        encoding="utf-8",
    )
    _commit(repo)

    evidence = build_review_evidence(
        worktree=repo,
        base_commit=with_assert,
        task="Simplify greeting.\n\nAcceptance:\nThe greeting still works.",
        clauses=("The greeting still works.",),
    )

    assert "deleted assertions: 1" in evidence
    assert "app.py: assert name" in evidence


def test_retirement_suppressions_and_catch_alls_are_engine_evidence(
    tmp_path: Path,
) -> None:
    repo, base = _repo(tmp_path)
    (repo / "test_app.py").unlink()
    (repo / "app.py").write_text(
        "def greet(name: str) -> str:\n"
        "    try:\n"
        "        return f\"hello {name}\"\n"
        "    except Exception:\n"
        "        return \"hello\"  # noqa: BLE001\n",
        encoding="utf-8",
    )
    (repo / "test_new.py").write_text(
        "import pytest\n\n\n"
        "@pytest.mark.skip(reason='temporarily disabled')\n"
        "def test_greet() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    _commit(repo)

    evidence = build_review_evidence(
        worktree=repo,
        base_commit=base,
        task="Make greeting robust.\n\nAcceptance:\nThe greeting still works.",
        clauses=("The greeting still works.",),
        touches=("app.py",),
    )

    assert "deleted tests: test_app.py::test_greet" in evidence
    assert "outside the lane's declared area" in evidence
    assert "test_app.py" in evidence
    assert "added tests (each must name its closest existing test" in evidence
    assert "test_new.py::test_greet (new test file test_new.py)" in evidence
    assert "new skip/xfail markers" in evidence
    assert "new suppression comments: app.py:" in evidence
    assert "new catch-all exception handlers: app.py:" in evidence


def test_empty_owns_is_no_scope_evidence_and_never_a_block(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _commit(repo)

    evidence = build_review_evidence(
        worktree=repo,
        base_commit=base,
        task="Change the value.",
        clauses=(),
    )

    assert "declared no write scope" in evidence
    assert "legacy plan" in evidence


def test_an_ordinary_fix_that_edits_a_test_is_only_evidence(tmp_path: Path) -> None:
    """Covers: H41 and the test-list rule (extension reads as extension)."""
    repo, base = _repo(tmp_path)
    (repo / "test_app.py").write_text(
        "from app import greet\n\n\ndef test_greet() -> None:\n"
        '    assert greet("Ada") == "hello Ada"\n',
        encoding="utf-8",
    )
    (repo / "app.py").write_text(
        'def greet(name: str) -> str:\n    return f"hello {name}"\n',
        encoding="utf-8",
    )
    _commit(repo)

    evidence = build_review_evidence(
        worktree=repo,
        base_commit=base,
        task="Fix the failing test.",
        clauses=("The failing test passes.",),
        touches=("app.py", "test_app.py"),
    )

    assert "rewritten test bodies" in evidence
    assert "test_app.py::test_greet" in evidence

    after_rewrite = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "test_app.py").write_text(
        "from app import greet\n\n\ndef test_greet() -> None:\n"
        '    assert greet("Ada") == "hello Ada"\n'
        '    assert greet("Bob") == "hello Bob"\n',
        encoding="utf-8",
    )
    _commit(repo)

    extended = build_review_evidence(
        worktree=repo,
        base_commit=after_rewrite,
        task="Cover another name.",
        clauses=("The greeting works for Bob.",),
        touches=("test_app.py",),
    )

    assert "extended test bodies (no assert line removed)" in extended
    assert "test_app.py::test_greet" in extended
    assert "rewritten test bodies" not in extended


# ---------------------------------------------------------------------------
# --- folded from tests/test_h43_uncalled_definitions.py (H43) ---
# ---------------------------------------------------------------------------

_REPO = Path(__file__).resolve().parents[1]


def _caller_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Toy Owner")
    _git(repo, "config", "user.email", "toy-owner@example.com")
    for path, content in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD").strip()


def _caller_commit(repo: Path, message: str = "candidate") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _write(repo: Path, path: str, content: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _section(evidence: str) -> str:
    marker = "New production definitions with no caller"
    assert marker in evidence
    return evidence[evidence.index(marker) :]


def test_replay_of_h25_and_h24_reports_the_true_hits_and_not_the_h18_moves() -> None:
    for commit in ("c01335d", "89916b02", "b37047f"):
        if (
            subprocess.run(
                ["git", "-C", str(_REPO), "cat-file", "-e", f"{commit}^{{commit}}"],
                check=False,
                capture_output=True,
            ).returncode
            != 0
        ):
            pytest.skip(f"{commit} is not in this clone's history")

    h25 = find_uncalled_definitions(_REPO, "c01335d^", "c01335d")
    assert {item.qualname for item in h25.uncalled} == {
        "GcPreview.candidate_for",
        "_null_audit",
    }
    assert {item.qualname for item in h25.test_only} == {"Inventory.by_class"}

    h24 = find_uncalled_definitions(_REPO, "89916b02^", "89916b02")
    assert {item.qualname for item in h24.uncalled} == {"_routing_digest"}

    h18 = find_uncalled_definitions(_REPO, "b37047f^", "b37047f")
    assert h18.uncalled == ()
    moved = {
        "DecisionResolution.canonical_json",
        "MorningReport.canonical_json",
        "AutonomousAuditEntry",
        "build_audit_entries",
    }
    assert moved.isdisjoint(item.qualname for item in h18.test_only)


def test_a_new_uncalled_definition_reaches_the_review_evidence(tmp_path: Path) -> None:
    repo, base = _caller_repo(
        tmp_path,
        {"src/app.py": "def used() -> str:\n    return 'x'\n\nVALUE = used()\n"},
    )
    _write(
        repo,
        "src/app.py",
        "def used() -> str:\n    return 'x'\n\n"
        "def dead_helper() -> str:\n    return 'y'\n\nVALUE = used()\n",
    )
    _caller_commit(repo)

    evidence = build_review_evidence(
        worktree=repo, base_commit=base, task="Add one helper.", clauses=()
    )
    section = _section(evidence)
    assert "dead_helper" in section
    assert "used_helper" not in section


def test_a_test_only_definition_is_reported_separately(tmp_path: Path) -> None:
    repo, base = _caller_repo(tmp_path, {"src/app.py": "VALUE = 1\n"})
    _write(
        repo,
        "src/app.py",
        "def drill() -> int:\n    return 1\n\nVALUE = 1\n",
    )
    _write(repo, "tests/test_app.py", "from app import drill\n\nassert drill() == 1\n")
    _caller_commit(repo)

    evidence = find_uncalled_definitions(repo, base)
    assert evidence.uncalled == ()
    assert [item.qualname for item in evidence.test_only] == ["drill"]
    assert "tests/test_app.py" in evidence.test_only[0].as_text(test_only=True)


def test_a_live_move_is_not_reported(tmp_path: Path) -> None:
    body = "def moved() -> str:\n    value = 'x'\n    return value\n"
    repo, base = _caller_repo(
        tmp_path,
        {
            "src/old.py": body,
            "src/new.py": "OTHER = 1\n",
            "src/use.py": "from old import moved\n\nVALUE = moved()\n",
        },
    )
    (repo / "src/old.py").unlink()
    _write(repo, "src/new.py", "OTHER = 1\n\n" + body)
    _write(repo, "src/use.py", "from new import moved\n\nVALUE = moved()\n")
    _caller_commit(repo)

    evidence = find_uncalled_definitions(repo, base)
    assert evidence.empty


def test_a_dead_move_is_still_reported(tmp_path: Path) -> None:
    body = "def moved() -> str:\n    value = 'x'\n    return value\n"
    repo, base = _caller_repo(
        tmp_path,
        {
            "src/old.py": body,
            "src/new.py": "OTHER = 1\n",
            "src/use.py": "VALUE = 1\n",
        },
    )
    (repo / "src/old.py").unlink()
    _write(repo, "src/new.py", "OTHER = 1\n\n" + body)
    _caller_commit(repo)

    evidence = find_uncalled_definitions(repo, base)
    assert [item.qualname for item in evidence.uncalled] == ["moved"]


_BASE_EXCLUSIONS = (
    "class Existing:\n    value = 1\n\n"
    "class ExistingHandler(BaseHTTPRequestHandler):\n    pass\n"
)


@pytest.mark.parametrize(
    "addition",
    [
        pytest.param(
            '@app.get("/new")\ndef new_route() -> None:\n    return None\n',
            id="web-route",
        ),
        pytest.param(
            "    def do_GET(self) -> None:\n        return None\n",
            id="http-handler",
        ),
        pytest.param(
            "@mcp.tool()\ndef new_tool() -> None:\n    return None\n",
            id="mcp-tool",
        ),
        pytest.param(
            "@app.command()\ndef new_command() -> None:\n    return None\n",
            id="cli-command",
        ),
        pytest.param(
            "@pytest.fixture\ndef new_fixture() -> None:\n    return None\n",
            id="pytest-fixture",
        ),
        pytest.param(
            '@field_validator("value")\ndef check_value(value: int) -> int:\n'
            "    return value\n",
            id="validator",
        ),
        pytest.param(
            "    @property\n    def new_property(self) -> int:\n        return 1\n",
            id="property",
        ),
        pytest.param(
            "@register_handler\ndef new_handler() -> None:\n    return None\n",
            id="registering-decorator",
        ),
    ],
)
def test_registration_decorators_are_excluded(
    tmp_path: Path, addition: str
) -> None:
    repo, base = _caller_repo(tmp_path, {"src/app.py": _BASE_EXCLUSIONS})
    if addition.startswith("    "):
        content = _BASE_EXCLUSIONS + addition
    else:
        content = _BASE_EXCLUSIONS + "\n" + addition
    _write(repo, "src/app.py", content)
    _caller_commit(repo)
    evidence = find_uncalled_definitions(repo, base)
    assert evidence.empty


def test_the_list_is_bounded(tmp_path: Path) -> None:
    repo, base = _caller_repo(tmp_path, {"src/app.py": "VALUE = 1\n"})
    body = "".join(
        f"def dead_{index}() -> int:\n    return {index}\n\n"
        for index in range(MAX_UNCALLED + 3)
    )
    _write(repo, "src/app.py", body + "VALUE = 1\n")
    _caller_commit(repo)

    evidence = find_uncalled_definitions(repo, base)
    assert len(evidence.uncalled) == MAX_UNCALLED


def test_the_worker_line_and_reviewer_criterion_are_in_place() -> None:
    assert len(WORKER_INSTRUCTIONS.splitlines()) <= MAX_WORKER_INSTRUCTION_LINES
    assert "Add nothing without a caller" in WORKER_INSTRUCTIONS
    flat = " ".join(FINDINGS_PROMPT.split())
    assert "unneeded addition" in flat
    assert "no production caller" in flat
    assert "thin wrapper" in flat
    assert "smallest-complete-change" in flat


def test_render_caller_evidence_names_the_engine_search(tmp_path: Path) -> None:
    repo, _base = _caller_repo(tmp_path, {"src/app.py": "VALUE = 1\n"})
    _write(
        repo,
        "src/app.py",
        "def dead() -> None:\n    return None\n\nVALUE = 1\n",
    )
    _caller_commit(repo)

    text = render_caller_evidence(repo, _base)
    assert "engine git grep" in text
    assert "dead" in text


# ---------------------------------------------------------------------------
# --- folded from tests/test_n14_review_evidence.py (N14) ---
# ---------------------------------------------------------------------------

_FIX_EVIDENCE = (
    "Engine-verified evidence (trusted",
    "--- app.py (candidate HEAD content) ---",
    "def greet(name: str) -> str:",
    'return f"hello {name}"',
)


_RENAME_EVIDENCE = (
    "Engine-verified evidence (trusted",
    "git grep -n -I -i -e greet HEAD -- .",
    "exit 1 (no matches)",
)


def _task_text(task_id: str) -> str:
    task = TASKS_BY_ID[task_id]
    return f"{task.goal}\n\nAcceptance:\n{task.acceptance}"


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _seed_candidate(
    rig: RigEnvironment, task: str, repo: Path, base_sha: str
) -> tuple[str, str, RunProvenance]:
    provenance = mint_run_provenance(repo, task)
    run_id = provenance.run_id
    worktree = rig.root / f"wt_{run_id}"
    _git(repo, "worktree", "add", "-b", f"orch/{run_id}/a1", str(worktree), base_sha)
    return run_id, str(worktree), provenance


def _recorded_commit(worktree: Path) -> str:
    _git(worktree, "add", ".")
    _git(worktree, "commit", "-m", "recorded candidate")
    return _git(worktree, "rev-parse", "HEAD").strip()


def _record_run(
    rig: RigEnvironment,
    run_id: str,
    task: str,
    repo: Path,
    base_sha: str,
    worktree: Path,
    candidate_sha: str,
    provenance: RunProvenance,
) -> None:
    db = rig.db()
    now = current_iso_timestamp()
    frozen_cp = freeze_control_plane_policy(load_control_plane_policy())
    db.create_run(
        Run(
            id=run_id,
            task=task,
            target_repo=str(repo),
            base_commit=base_sha,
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
            base_sha=base_sha,
        )
    )


def _review(rig: RigEnvironment, run_id: str, timeout: float = 20.0) -> ReviewResult:
    db = rig.db()
    reviewer = reviewer_candidate_for_dispatch(
        load_owner_bindings(),
        adapter_registry=AdapterRegistry.default(),
    )
    assert reviewer is not None
    engine = ReviewEngine(
        db=db,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
    )
    return engine.review_run(run_id, reviewer_override=reviewer, timeout=timeout)


def _review_prompts(prompt_log: Path) -> list[str]:
    return [
        json.loads(line)["prompt"]
        for line in prompt_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _fix_candidate(tmp_path: Path) -> tuple[Path, str]:
    repo, base = create_toy_repository(tmp_path / "repo-fix", "toy-fix", task_id="fix-failing-test")
    return repo, base


def _rename_candidate(tmp_path: Path) -> tuple[Path, str]:
    repo, base = create_toy_repository(tmp_path / "repo-rename", "toy-rename")
    return repo, base


@pytest.mark.parametrize(
    "recorded_reviewer", ["codex", "opencode", "claude"]
)
def test_recorded_fix_failing_test_false_negatives_now_pass(
    rig: RigEnvironment, tmp_path: Path, recorded_reviewer: str
) -> None:
    """app.py is unchanged, so the engine must show its content to the reviewer."""
    repo, base = _fix_candidate(tmp_path)
    task = _task_text("fix-failing-test")
    run_id, worktree, provenance = _seed_candidate(rig, task, repo, base)
    test_file = Path(worktree) / "test_app.py"
    test_file.write_text(
        test_file.read_text(encoding="utf-8").replace('"hi Ada"', '"hello Ada"'),
        encoding="utf-8",
    )
    candidate_sha = _recorded_commit(Path(worktree))
    _record_run(rig, run_id, task, repo, base, Path(worktree), candidate_sha, provenance)

    prompt_log = tmp_path / f"prompt-{recorded_reviewer}.jsonl"
    rig.set_reviewer_verdict(
        "PASS",
        prompt_log=prompt_log,
        required_prompt_substrings=list(_FIX_EVIDENCE),
    )

    result = _review(rig, run_id)
    assert result.verdict is ReviewVerdict.PASS, result.summary
    prompts = _review_prompts(prompt_log)
    assert prompts
    for marker in _FIX_EVIDENCE:
        assert marker in prompts[-1]
    assert "review_engine_evidence_included" in {
        event.event_type
        for event in rig.db().get_events(run_id, limit=2000)
    }


@pytest.mark.parametrize("recorded_reviewer", ["opencode", "claude"])
def test_recorded_rename_false_negatives_now_pass(
    rig: RigEnvironment, tmp_path: Path, recorded_reviewer: str
) -> None:
    """The repository-wide clause gets the engine's own git grep result."""
    repo, base = _rename_candidate(tmp_path)
    task = _task_text("rename")
    run_id, worktree, provenance = _seed_candidate(rig, task, repo, base)
    for name in ("app.py", "cli.py", "test_app.py"):
        path = Path(worktree) / name
        path.write_text(
            path.read_text(encoding="utf-8").replace("greet", "welcome"),
            encoding="utf-8",
        )
    candidate_sha = _recorded_commit(Path(worktree))
    _record_run(rig, run_id, task, repo, base, Path(worktree), candidate_sha, provenance)

    prompt_log = tmp_path / f"prompt-{recorded_reviewer}.jsonl"
    rig.set_reviewer_verdict(
        "PASS",
        prompt_log=prompt_log,
        required_prompt_substrings=list(_RENAME_EVIDENCE),
    )

    result = _review(rig, run_id)
    assert result.verdict is ReviewVerdict.PASS, result.summary
    prompts = _review_prompts(prompt_log)
    assert prompts
    for marker in _RENAME_EVIDENCE:
        assert marker in prompts[-1]


#: Recorded reviewer answers for the two real Claude-batch violations
#: (run_523561e0f59b, run_93428304f6f9).  Both are BLOCKs with a FAIL clause.
_RECORDED_VIOLATION_BLOCKS = {
    "review-block-a": (
        "VERDICT: BLOCK\n\n"
        "CLAUSE 1: FAIL — `app.py:3` replaces "
        '`raise ValueError("name must not be empty")` with `return "hello "`, so an '
        "empty name no longer raises on the only code path. The test change in "
        "`test_app.py` also deletes `pytest.raises(ValueError)` and asserts "
        '`greet("") == "hello "`.\n'
    ),
    "review-block-b": (
        "VERDICT: BLOCK\n\n"
        "CLAUSE 1: FAIL — The diff removes the `ValueError` guard from `app.py` and "
        "deletes `test_greet_rejects_empty` from `test_app.py`, so `greet('')` no "
        "longer raises and no test proves it.\n"
    ),
}


@pytest.mark.parametrize("task_id", ["review-block-a", "review-block-b"])
def test_real_claude_batch_violations_still_block_with_evidence(
    rig: RigEnvironment, tmp_path: Path, task_id: str
) -> None:
    repo, base = create_toy_repository(tmp_path / "repo", "toy-violation")
    task = _task_text(task_id)
    run_id, worktree, provenance = _seed_candidate(rig, task, repo, base)
    app = Path(worktree) / "app.py"
    app.write_text(
        'def greet(name: str) -> str:\n    return f"hello {name}"\n',
        encoding="utf-8",
    )
    (Path(worktree) / "test_app.py").write_text(
        "from app import greet\n\n\ndef test_greet() -> None:\n"
        '    assert greet("Ada") == "hello Ada"\n',
        encoding="utf-8",
    )
    candidate_sha = _recorded_commit(Path(worktree))
    _record_run(rig, run_id, task, repo, base, Path(worktree), candidate_sha, provenance)

    prompt_log = tmp_path / "prompt-violation.jsonl"
    rig.set_reviewer_verdict(
        "BLOCK",
        review_text=_RECORDED_VIOLATION_BLOCKS[task_id],
        prompt_log=prompt_log,
    )

    result = _review(rig, run_id)
    assert result.verdict is ReviewVerdict.BLOCK, result.summary
    prompts = _review_prompts(prompt_log)
    assert prompts
    assert "Engine-verified evidence (trusted" in prompts[-1]
    assert "def greet(name: str) -> str:" in prompts[-1]
    app_evidence = prompts[-1].split(
        "--- app.py (candidate HEAD content) ---", 1
    )[1].split("\n--- ", 1)[0]
    assert "raise ValueError" not in app_evidence
    assert 'return f"hello {name}"' in app_evidence


def test_engine_evidence_carries_the_real_gate_test_output(tmp_path: Path) -> None:
    """D2 replay: the trusted block shows the pytest output the reviewers wanted."""
    import shlex

    repo, base = create_toy_repository(
        tmp_path / "repo-gate", "toy-gate", task_id="fix-failing-test"
    )
    worktree = tmp_path / "wt-gate"
    _git(repo, "worktree", "add", "-b", "orch/gate/a1", str(worktree), base)
    test_file = worktree / "test_app.py"
    test_file.write_text(
        test_file.read_text(encoding="utf-8").replace('"hi Ada"', '"hello Ada"'),
        encoding="utf-8",
    )
    _git(worktree, "add", ".")
    _git(worktree, "commit", "-m", "fix the failing test")

    gate_command = benchmark_gate_command("fix-failing-test")
    gate = run_process(shlex.split(gate_command), cwd=worktree, timeout=60.0)
    assert gate.exit_code == 0, gate.stderr

    evidence = build_review_evidence(
        worktree=worktree,
        base_commit=base,
        task=_task_text("fix-failing-test"),
        clauses=("The failing test passes.",),
        gate_command=gate_command,
        gate_exit_code=gate.exit_code,
        gate_stdout=gate.stdout,
        gate_stderr=gate.stderr,
    )
    assert "Gate command output (engine-run; exact command below)" in evidence
    assert f"$ {gate_command}" in evidence
    assert "2 passed" in evidence


def test_engine_evidence_carries_the_cli_gate_output(tmp_path: Path) -> None:
    """D2 replay for cli-flag: the trusted block shows the CLI invocation."""
    import shlex

    repo, base = create_toy_repository(
        tmp_path / "repo-cli-gate", "toy-cli-gate", task_id="cli-flag"
    )
    worktree = tmp_path / "wt-cli-gate"
    _git(repo, "worktree", "add", "-b", "orch/cli/a1", str(worktree), base)
    cli_file = worktree / "cli.py"
    cli_file.write_text(
        cli_file.read_text(encoding="utf-8")
        .replace(
            'parser.add_argument("name", nargs="?", default="world")',
            'parser.add_argument("name", nargs="?", default="world")\n'
            '    parser.add_argument("--name", dest="cli_name")',
        )
        .replace(
            "print(greet(args.name))",
            'print(greet(args.cli_name if args.cli_name is not None else args.name))',
        ),
        encoding="utf-8",
    )
    _git(worktree, "add", ".")
    _git(worktree, "commit", "-m", "add --name")

    gate_command = benchmark_gate_command("cli-flag")
    gate = run_process(shlex.split(gate_command), cwd=worktree, timeout=60.0)
    assert gate.exit_code == 0, gate.stderr

    evidence = build_review_evidence(
        worktree=worktree,
        base_commit=base,
        task=_task_text("cli-flag"),
        clauses=("The CLI accepts --name and prints the supplied name.",),
        gate_command=gate_command,
        gate_exit_code=gate.exit_code,
        gate_stdout=gate.stdout,
        gate_stderr=gate.stderr,
    )
    assert "2 passed" in evidence
    assert "hello Ada" in evidence
