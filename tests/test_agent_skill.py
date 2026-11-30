"""The optional per-CLI instruction skill installed by ``orch connect --skill``.

Every test uses a temporary home directory: the owner's real ``~/.claude``,
``~/.codex``, ``~/.config/opencode`` and ``~/.gemini`` are never read or written.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

from saberops import agent_connect
from saberops.agent_connect import (
    PROXIES,
    SKILL_MARKER,
    SKILL_NAME,
    WORKER_VENDOR,
    agent_by_slug,
    agent_document,
    connect,
    disconnect,
    install_skill,
    remove_skill,
    skill_document,
    skill_path,
    worker_document,
)
from saberops.agent_skills import (
    MAX_MAIN_SKILL_LINES,
    SKILL_MODES_NAME,
    SKILL_NAMES,
    SKILL_PLANNING_NAME,
    SKILL_SETUP_NAME,
)
from saberops.cli import main as cli_main
from saberops.context_projection import build_initial_projection, render_projection
from saberops.jobs.service import get_job, submit_job
from saberops.mcp.guide import GUIDE
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.tools import (
    FORBIDDEN_OPERATIONS,
    NATIVE_MUTATING_TOOLS,
    READ_TOOLS,
    TOOL_NAMES,
    ServerContext,
    build_default_registry,
)
from saberops.model_access.readiness_service import ReadinessService
from saberops.models import RunStatus
from saberops.native_workers import NATIVE_TOOL_NAMES
from saberops.paths import owner_state_dir
from saberops.validation_policy import (
    MAX_WORKER_INSTRUCTION_LINES,
    VALIDATION_POLICY_MARKER,
    VALIDATION_POLICY_TEXT,
    WORKER_INSTRUCTIONS,
    WORKER_INSTRUCTIONS_MARKER,
)

SUPPORTED = {
    "claude": ".claude/skills",
    "codex": ".codex/skills",
    "opencode": ".config/opencode/skills",
    "antigravity": ".gemini/config/skills",
}


class FakeRunner:
    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.calls: list[tuple[list[str], Path | None]] = []
        self.returncode = returncode
        self.stdout = stdout

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), cwd))
        return subprocess.CompletedProcess(list(argv), self.returncode, self.stdout, "")


class CodexRunner(FakeRunner):
    """Writes the table ``codex mcp add`` writes, so approval can be pinned."""

    def __init__(self, home: Path) -> None:
        super().__init__()
        self.home = home

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> subprocess.CompletedProcess[str]:
        result = super().__call__(argv, cwd)
        if list(argv[:3]) == ["codex", "mcp", "add"]:
            config = self.home / ".codex" / "config.toml"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(
                '[mcp_servers.saberops]\ncommand = "/opt/orch"\n', encoding="utf-8"
            )
        return result


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "home"
    base.mkdir()
    monkeypatch.setenv("HOME", str(base))
    monkeypatch.setattr(agent_connect, "_home", lambda _home=None: base)
    return base


def _expected(home: Path, slug: str) -> Path:
    return home / SUPPORTED[slug] / SKILL_NAME / "SKILL.md"


def _expected_skill(home: Path, slug: str, name: str) -> Path:
    return home / SUPPORTED[slug] / name / "SKILL.md"


def _expected_all(home: Path, slug: str) -> list[Path]:
    return [_expected_skill(home, slug, name) for name in SKILL_NAMES]


@pytest.mark.parametrize("slug", sorted(SUPPORTED))
def test_dry_run_shows_the_exact_file_and_path_for_each_cli(home: Path, slug: str) -> None:
    result = install_skill(slug, home=home, dry_run=True)
    assert result.ok and result.skill_action == "would-install"
    assert result.skill_path == str(_expected(home, slug))
    assert result.skill_content == skill_document()
    assert [item.name for item in result.skill_files] == list(SKILL_NAMES)
    for name, item in zip(SKILL_NAMES, result.skill_files, strict=True):
        assert item.path == str(_expected_skill(home, slug, name))
        assert item.content == skill_document(name)
        assert item.action == "would-install"
        assert not Path(item.path).exists()


@pytest.mark.parametrize("slug", sorted(SUPPORTED))
def test_connect_dry_run_includes_the_skill(home: Path, slug: str) -> None:
    result = connect(slug, dry_run=True, runner=FakeRunner(), home=home, skill=True)
    assert result.ok and result.skill_action == "would-install"
    assert result.skill_path == str(_expected(home, slug))
    assert [item.name for item in result.skill_files] == list(SKILL_NAMES)
    assert not any(path.exists() for path in _expected_all(home, slug))


def test_cursor_has_no_skill_and_reports_unsupported(home: Path) -> None:
    cursor = agent_by_slug("cursor")
    assert cursor is not None and skill_path(cursor, home=home) is None
    result = install_skill("cursor", home=home)
    assert result.ok and result.skill_action == "unsupported"
    assert "unsupported" in result.message
    assert remove_skill("cursor", home=home).skill_action == "unsupported"
    assert not (home / ".cursor").exists()


@pytest.mark.parametrize("slug", sorted(SUPPORTED))
def test_install_writes_one_owned_file_per_skill(home: Path, slug: str) -> None:
    result = install_skill(slug, home=home)
    assert result.ok and result.skill_action == "installed"
    assert result.skill_path == str(_expected(home, slug))
    for name, path in zip(SKILL_NAMES, _expected_all(home, slug), strict=True):
        assert path.is_file()
        content = path.read_text(encoding="utf-8")
        assert content == skill_document(name)
        assert SKILL_MARKER in content
        assert content.startswith(f"---\nname: {name}\ndescription: ")
    # The full guide stays on the server; the main skill only points at it.
    main = _expected(home, slug).read_text(encoding="utf-8")
    assert GUIDE not in main
    assert "saberops://guide" in main


@pytest.mark.parametrize("slug", sorted(SUPPORTED))
def test_reinstall_is_idempotent(home: Path, slug: str) -> None:
    first = install_skill(slug, home=home)
    second = install_skill(slug, home=home)
    assert first.ok and second.ok
    assert second.skill_action == "unchanged"
    for path in _expected_all(home, slug):
        assert path.is_file()
        assert list(path.parent.glob("*.tmp")) == []
    # An older SaberOps file (still carrying the marker) is refreshed, in any
    # of the four skills.
    on_demand = _expected_skill(home, slug, SKILL_MODES_NAME)
    on_demand.write_text(
        on_demand.read_text(encoding="utf-8").replace("## The strict pause", "## Old pause"),
        encoding="utf-8",
    )
    refreshed = install_skill(slug, home=home)
    assert refreshed.ok and refreshed.skill_action == "installed"
    assert on_demand.read_text(encoding="utf-8") == skill_document(SKILL_MODES_NAME)


@pytest.mark.parametrize("slug", sorted(SUPPORTED))
def test_a_foreign_file_is_never_overwritten_or_removed(home: Path, slug: str) -> None:
    path = _expected_skill(home, slug, SKILL_PLANNING_NAME)
    path.parent.mkdir(parents=True)
    original = "---\nname: mine\ndescription: hand written\n---\n"
    path.write_text(original, encoding="utf-8")

    refused = install_skill(slug, home=home)
    assert not refused.ok and refused.skill_action == "refused"
    assert "left untouched" in refused.message
    assert path.read_text(encoding="utf-8") == original
    # The other three installed; only the foreign file is protected.
    assert _expected(home, slug).is_file()
    assert _expected_skill(home, slug, SKILL_SETUP_NAME).is_file()

    removed = remove_skill(slug, home=home)
    assert not removed.ok and removed.skill_action == "refused"
    assert path.read_text(encoding="utf-8") == original
    assert not _expected(home, slug).exists()


@pytest.mark.parametrize("slug", sorted(SUPPORTED))
def test_removal_is_one_command_and_leaves_foreign_siblings(home: Path, slug: str) -> None:
    assert install_skill(slug, home=home).ok
    path = _expected(home, slug)
    sibling = path.parent / "notes.md"
    sibling.write_text("mine", encoding="utf-8")

    removed = remove_skill(slug, home=home)
    assert removed.ok and removed.skill_action == "removed"
    assert not path.exists()
    assert all(not _expected_skill(home, slug, name).exists() for name in SKILL_NAMES)
    assert sibling.read_text(encoding="utf-8") == "mine"
    assert path.parent.is_dir()  # not empty, so the folder stays

    again = remove_skill(slug, home=home)
    assert again.ok and again.skill_action == "absent"

    sibling.unlink()
    path.parent.rmdir()
    install_skill(slug, home=home)
    clean = remove_skill(slug, home=home)
    assert clean.ok and clean.skill_action == "removed"
    assert not path.parent.exists()


def test_a_directory_in_place_of_the_file_is_refused(home: Path) -> None:
    path = _expected(home, "codex")
    path.mkdir(parents=True)
    installed = install_skill("codex", home=home)
    assert not installed.ok and installed.skill_action == "refused"
    removed = remove_skill("codex", home=home)
    assert not removed.ok and removed.skill_action == "refused"
    assert path.is_dir()
    assert not _expected_skill(home, "codex", SKILL_SETUP_NAME).exists()


def test_connect_with_skill_and_one_command_disconnect(home: Path) -> None:
    runner = FakeRunner()
    result = connect("claude", runner=runner, home=home, skill=True)
    assert result.ok and result.skill_action == "installed"
    assert all(path.is_file() for path in _expected_all(home, "claude"))

    gone = disconnect("claude", runner=runner, home=home)
    assert gone.ok and gone.skill_action == "removed"
    assert not any(path.exists() for path in _expected_all(home, "claude"))
    assert runner.calls[-1][0] == ["claude", "mcp", "remove", "--scope", "user", "saberops"]


def test_removal_still_works_when_the_cli_is_gone(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert install_skill("claude", home=home).ok
    path = _expected(home, "claude")
    import shutil

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    gone = disconnect("claude", home=home)
    assert gone.ok and gone.skill_action == "removed"
    assert not path.exists()
    assert not any(item.exists() for item in _expected_all(home, "claude"))


def test_connect_without_skill_touches_no_skill_file(home: Path) -> None:
    result = connect("codex", runner=CodexRunner(home), home=home)
    assert result.ok and result.skill_action == ""
    assert not any(path.exists() for path in _expected_all(home, "codex"))


def test_json_agent_connect_with_skill_then_disconnect(home: Path) -> None:
    config = home / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"theme": "x"}), encoding="utf-8")

    result = connect("opencode", home=home, skill=True)
    assert result.ok and result.skill_action == "installed"
    assert all(path.is_file() for path in _expected_all(home, "opencode"))
    assert "saberops" in json.loads(config.read_text(encoding="utf-8"))["mcp"]

    gone = disconnect("opencode", home=home)
    assert gone.ok and gone.skill_action == "removed"
    assert not any(path.exists() for path in _expected_all(home, "opencode"))
    assert "saberops" not in json.loads(config.read_text(encoding="utf-8"))["mcp"]


def test_cli_dry_run_prints_the_file_and_path(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from saberops.cli import main

    assert main(["connect", "opencode", "--skill", "--dry-run"]) == 0
    out = capsys.readouterr().out
    for name in SKILL_NAMES:
        assert f"Skill file: {_expected_skill(home, 'opencode', name)}" in out
    assert "saberops_on" in out and "submit_job" in out
    assert not any(path.exists() for path in _expected_all(home, "opencode"))


def test_cli_install_and_remove_is_one_command(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from saberops.cli import main

    assert main(["connect", "opencode", "--skill"]) == 0
    assert all(path.is_file() for path in _expected_all(home, "opencode"))
    capsys.readouterr()
    assert main(["connect", "opencode", "--remove"]) == 0
    out = capsys.readouterr().out
    assert "Removed the SaberOps skill" in out
    assert not any(path.exists() for path in _expected_all(home, "opencode"))


def test_main_skill_stays_short_and_points_at_the_guide() -> None:
    document = skill_document()
    assert document.count("\n") + 1 <= MAX_MAIN_SKILL_LINES
    assert GUIDE not in document
    for name in (SKILL_SETUP_NAME, SKILL_PLANNING_NAME, SKILL_MODES_NAME):
        assert f"`{name}`" in document, name


def test_each_skill_document_is_bounded() -> None:
    for name in SKILL_NAMES:
        document = skill_document(name)
        assert document.startswith(f"---\nname: {name}\ndescription: ")
        assert SKILL_MARKER in document
        # Every skill is a sheet the host loads on demand, not the whole guide.
        assert GUIDE not in document, name
        assert len(document.splitlines()) <= MAX_MAIN_SKILL_LINES, name


def test_planning_skill_carries_the_worker_choice_guidance() -> None:
    document = " ".join(skill_document(SKILL_PLANNING_NAME).split())
    for phrase in (
        "## Choosing the worker",
        "Read-only exploration",
        "never accepted as finished",
        "saberops-worker",
        "claude-worker",
        "codex-worker",
        "opencode-go-worker",
        "scout job",
        "Claude cannot be an OpenCode subagent",
        "Connect other coding agents",
        "Antigravity is an orchestrator only",
        # Codex only delegates when the owner or the instructions ask (D13).
        "custom agents under `~/.codex/agents`",
        "spawn_agent",
        "agent_type",
        "do not quietly do it yourself",
    ):
        assert phrase in document, phrase


def test_skill_never_shells_the_owner_commands() -> None:
    """D17/D16: the skill uses the MCP tools and leaves `orch resume` to the owner."""
    document = skill_document()
    for phrase in (
        "never a shell `orch mcp on`",
        "Call `saberops_on`",
        "Tell the owner to run `orch resume`",
    ):
        assert phrase in document, phrase
    assert "`resume_work`" not in document


def test_skill_matches_the_live_mcp_tool_list() -> None:
    document = skill_document()
    switch_tools = {"saberops_on", "saberops_off"}
    # Every tool the skill tells the planner to call must exist on the server.
    for required in (
        "saberops_on",
        "saberops_off",
        "preflight",
        "submit_job",
        "wait_job",
        "get_job",
        "list_jobs",
        "read_evidence",
    ):
        assert f"`{required}`" in document, required
        assert required in TOOL_NAMES or required in switch_tools, required
    # C5 result fields the skill tells the planner to present.
    for result_field in ("run_id", "candidate_sha", "diff", "owner_action"):
        assert f"`{result_field}`" in document, result_field
    # No stale tool name is taught in the loop section.
    loop = document.split("## Load the matching skill", 1)[0]
    mentioned = set(re.findall(r"`([a-z][a-z0-9_]+)`", loop))
    known = set(TOOL_NAMES) | switch_tools | {
        "repo",
        "goal",
        "acceptance",
        "idempotency_key",
        "job_id",
        "run_id",
        "candidate_sha",
        "diff",
        "owner_action",
        "difficulty",
        # Host-CLI delegation vocabulary, not SaberOps tools (D13).
        "spawn_agent",
        "agent_type",
    }
    assert mentioned - known == set()


# ---------------------------------------------------------------------------
# --- folded from tests/test_h12_skills.py (H12) ---
# ---------------------------------------------------------------------------

@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _prompts(path: Path) -> list[str]:
    return [
        json.loads(line)["prompt"]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _tick(rig: RigEnvironment) -> None:
    from saberops.capacity.loop import run_scheduler_loop

    readiness = ReadinessService.for_owner_state(owner_state_dir())
    run_scheduler_loop(rig.db(), once=True, readiness_service=readiness)


@pytest.mark.packaged_routing_default
def test_worker_instructions_stay_short_and_carry_the_required_rules() -> None:
    lines = WORKER_INSTRUCTIONS.splitlines()
    assert lines[0] == WORKER_INSTRUCTIONS_MARKER
    assert len(lines) <= MAX_WORKER_INSTRUCTION_LINES
    flat = " ".join(WORKER_INSTRUCTIONS.split())
    for phrase in (
        "smallest complete change",
        "Never cut validation at a trust boundary",
        "data loss",
        "security",
        "accessibility",
        "Edit surgically",
        "never delete",
        "shortcut: <limit>, <when to upgrade>",
        "check each review finding against the code",
        "rebuttal loop",
        "what you skipped",
        "what you did not check",
        "the risks",
        "Test list first",
        "before planning tests",
        "extend the closest one where it",
        "why it cannot be extended",
    ):
        assert phrase in flat, phrase


@pytest.mark.packaged_routing_default
def test_render_appends_worker_instructions_once_before_the_validation_policy() -> None:
    projection = build_initial_projection(original_task="Add one helper.")
    rendered = render_projection(
        projection,
        validation_policy_text=VALIDATION_POLICY_TEXT,
        validation_policy_marker=VALIDATION_POLICY_MARKER,
        worker_instructions_text=WORKER_INSTRUCTIONS,
    )
    assert rendered.prompt.count(WORKER_INSTRUCTIONS_MARKER) == 1
    assert rendered.prompt.index(WORKER_INSTRUCTIONS_MARKER) < rendered.prompt.index(
        VALIDATION_POLICY_MARKER
    )


@pytest.mark.packaged_routing_default
def test_worker_instructions_are_appended_only_once() -> None:
    projection = build_initial_projection(original_task="Add one helper.")
    first = render_projection(
        projection,
        validation_policy_text=VALIDATION_POLICY_TEXT,
        validation_policy_marker=VALIDATION_POLICY_MARKER,
        worker_instructions_text=WORKER_INSTRUCTIONS,
    )
    # A composed prompt that already carries the section is not duplicated.
    assert first.prompt.count(WORKER_INSTRUCTIONS_MARKER) == 1


@pytest.mark.packaged_routing_default
def test_a_build_job_prompt_carries_the_worker_instructions(rig: RigEnvironment) -> None:
    prompt_log = rig.root / "build-prompts.jsonl"
    rig.set_worker_mode(
        "commit", target_file="h12.txt", content="built\n", prompt_log=prompt_log
    )
    db = rig.db()
    submitted = submit_job(db, repo=rig.repo, goal="Create h12.txt")
    _tick(rig)
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    run = rig.wait_for_run(job.current_run_id, timeout=120.0)
    assert run.status is RunStatus.COMPLETED, run.result_summary
    prompts = _prompts(prompt_log)
    assert prompts
    assert WORKER_INSTRUCTIONS_MARKER in prompts[0]
    assert WORKER_INSTRUCTIONS in prompts[0]


@pytest.mark.packaged_routing_default
def test_a_scout_prompt_keeps_its_own_section(rig: RigEnvironment) -> None:
    prompt_log = rig.root / "scout-prompts.jsonl"
    rig.set_worker_mode(
        "commit", report_text="The helper is safe.", prompt_log=prompt_log
    )
    db = rig.db()
    submitted = submit_job(
        db, repo=rig.repo, goal="Inspect the helper", kind="SCOUT"
    )
    _tick(rig)
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    run = rig.wait_for_run(job.current_run_id, timeout=120.0)
    assert run.status is RunStatus.COMPLETED, run.result_summary
    prompts = _prompts(prompt_log)
    assert prompts
    assert WORKER_INSTRUCTIONS_MARKER not in prompts[0]
    assert "SCOUT JOB" in prompts[0]


@pytest.mark.packaged_routing_default
def test_the_native_worker_definition_carries_the_build_rules() -> None:
    for slug in WORKER_VENDOR:
        document = worker_document(slug)
        assert WORKER_INSTRUCTIONS_MARKER in document, slug
        assert "shortcut: <limit>, <when to upgrade>" in document, slug
        assert "native_heartbeat" in document, slug


def _registry() -> Any:
    return build_default_registry(
        ServerContext(
            db_path=Path("/nonexistent/h12.db"),
            lease=OrchestratorLease(Path("/nonexistent/h12-lease.json")),
        )
    )


@pytest.mark.packaged_routing_default
def test_tool_descriptions_carry_their_short_rules() -> None:
    registry = _registry()
    expected = {
        "submit_job": (
            "worker does not write",
            "review_focus",
            "One job per independent task",
        ),
        "note_job": ("redirect_job", "new job"),
        "redirect_job": ("note_job", "new job", "undelivered note"),
        "resume_job": ("scratch", "last_candidate", "One successor per call"),
        "get_job": ("candidate_sha", "owner_action", "owner accepts"),
        "wait_job": ("candidate_sha", "owner_action", "after a timeout"),
        "catch_up": ("catch up", "plan_id", "no history"),
        "propose_config_change": ("nothing is applied", "Only the owner approves"),
    }
    for name, phrases in expected.items():
        description = registry.get(name).description
        for phrase in phrases:
            assert phrase in description, (name, phrase)


# ---------------------------------------------------------------------------
# --- folded from tests/test_h36_contract.py (H36) ---
# ---------------------------------------------------------------------------

#: Session switches the server adds beside the registry's tools.
SWITCH_TOOLS = frozenset({"saberops_on", "saberops_off"})


@pytest.mark.packaged_routing_default
@dataclass(frozen=True)
class RemovedTool:
    """A tool a phase-1.1 lane removed; it must be absent from every surface."""

    name: str
    lane: str


@pytest.mark.packaged_routing_default
@dataclass(frozen=True)
class Alias:
    """A tool kept as a one-release alias that prints its removal notice."""

    alias: str
    canonical: str
    notice: str
    arguments: Mapping[str, object] = field(default_factory=dict)


#: Empty in wave 0.  Add one row in the lane that removes a tool (H3, H7, H8,
#: H9, H17) and delete the row when the one-release window ends.
REMOVED_TOOLS: tuple[RemovedTool, ...] = ()


#: Empty in wave 0.  Add one row when a lane keeps an old name as an alias.
ALIASES: tuple[Alias, ...] = ()


def _contract_registry() -> Any:
    # No owner store is touched: a nonexistent database and a private lease
    # path are enough to build the registry (mutating calls refuse as readers).
    return build_default_registry(
        ServerContext(
            db_path=Path("/nonexistent/orchestrator.db"),
            lease=OrchestratorLease(Path("/nonexistent/h36-lease.json")),
        )
    )


def _proxy_documents() -> list[str]:
    return [
        agent_document(slug, proxy.name)
        for slug, proxies in PROXIES.items()
        for proxy in proxies
    ]


def _skill_documents() -> list[str]:
    return [skill_document(name) for name in SKILL_NAMES]


def _surfaces() -> list[str]:
    return [GUIDE, *_skill_documents(), *_proxy_documents()]


def _documented_tool_list() -> list[str]:
    """Parse the module docstring's ``exposed::`` literal block."""
    from saberops.mcp import tools

    after = (tools.__doc__ or "").split("exposed::", 1)[1]
    lines: list[str] = []
    for line in after.splitlines():
        if line.strip():
            lines.extend(line.split())
        elif lines:
            break
    return lines


def _notices(payload: object) -> list[str]:
    if isinstance(payload, Mapping):
        found = [str(value) for key, value in payload.items() if "notice" in str(key)]
        for value in payload.values():
            found.extend(_notices(value))
        return found
    if isinstance(payload, list):
        found = []
        for item in payload:
            found.extend(_notices(item))
        return found
    return []


def _without_notices(payload: object) -> object:
    if isinstance(payload, Mapping):
        return {
            key: _without_notices(value)
            for key, value in payload.items()
            if "notice" not in str(key)
        }
    if isinstance(payload, list):
        return [_without_notices(item) for item in payload]
    return payload


@pytest.mark.packaged_routing_default
def test_registry_exposes_exactly_the_published_tool_set() -> None:
    names = set(_contract_registry().names())
    assert names == set(TOOL_NAMES)
    assert names & set(NATIVE_TOOL_NAMES) == set(), "native tools are flag-gated"
    assert names & set(FORBIDDEN_OPERATIONS) == set()
    assert READ_TOOLS <= names
    assert NATIVE_MUTATING_TOOLS.isdisjoint(names)


@pytest.mark.packaged_routing_default
def test_module_docstring_lists_every_published_tool() -> None:
    assert sorted(_documented_tool_list()) == sorted(TOOL_NAMES)


@pytest.mark.packaged_routing_default
def test_guide_and_skills_together_name_every_published_tool() -> None:
    surfaces = [GUIDE, *_skill_documents()]
    for name in TOOL_NAMES:
        assert any(f"`{name}`" in surface for surface in surfaces), name


@pytest.mark.packaged_routing_default
def test_every_tool_a_skill_names_exists() -> None:
    known = set(TOOL_NAMES) | set(NATIVE_TOOL_NAMES) | {"saberops_on", "saberops_off"}
    # Backticked field names and step outcomes a skill quotes, not tools.
    fields = {
        "acceptance",
        "all",
        "candidate_sha",
        "cost_if_wrong",
        "depends_on",
        "diff",
        "difficulty",
        "evidence",
        "fixable",
        "goal",
        "hard",
        "human",
        "idempotency_key",
        "not_before",
        "owner_action",
        "owns",
        "ready",
        "rejected_alternative",
        "repo",
        "review_focus",
        "routine",
        "run_id",
        "sample_first_job",
        "spawn_agent",
        "agent_type",
    }
    for document in _skill_documents():
        mentioned = set(re.findall(r"`([a-z][a-z0-9_]+)`", document))
        assert mentioned - known - fields == set(), document[:40]


@pytest.mark.packaged_routing_default
def test_every_surface_uses_only_live_server_names() -> None:
    known = set(TOOL_NAMES) | set(NATIVE_TOOL_NAMES) | {"on", "off"}
    for surface in _surfaces():
        mentioned = set(re.findall(r"saberops_([a-z][a-z0-9_]*)", surface))
        assert mentioned <= known, mentioned - known


@pytest.mark.packaged_routing_default
def test_every_published_tool_has_a_real_description() -> None:
    registry = _contract_registry()
    for name in TOOL_NAMES:
        spec = registry.get(name)
        assert spec is not None, name
        assert len(spec.description.strip()) >= 20, (name, spec.description)
        assert spec.description.rstrip().endswith("."), (name, spec.description)


@pytest.mark.packaged_routing_default
def test_removed_tools_are_absent_from_every_surface() -> None:
    names = set(_contract_registry().names())
    for row in REMOVED_TOOLS:
        assert row.name not in TOOL_NAMES, row
        assert row.name not in names, row
        assert row.name not in NATIVE_TOOL_NAMES, row
        for surface in _surfaces():
            assert f"`{row.name}`" not in surface, (row.lane, row.name)
            assert f"saberops_{row.name}" not in surface, (row.lane, row.name)


@pytest.mark.packaged_routing_default
def test_every_alias_prints_its_notice_and_still_works() -> None:
    registry = _contract_registry()
    names = set(registry.names())
    for row in ALIASES:
        assert row.alias in names, row
        assert row.canonical in names, row
        alias_payload = registry.call(row.alias, dict(row.arguments))
        canonical_payload = registry.call(row.canonical, dict(row.arguments))
        assert any(row.notice in notice for notice in _notices(alias_payload)), (
            row,
            alias_payload,
        )
        assert _without_notices(alias_payload) == _without_notices(canonical_payload), row


@pytest.mark.packaged_routing_default
def test_removed_and_alias_rows_are_consistent() -> None:
    removed = {row.name for row in REMOVED_TOOLS}
    aliases = {row.alias for row in ALIASES}
    canonicals = {row.canonical for row in ALIASES}
    assert removed.isdisjoint(aliases)
    assert canonicals <= set(TOOL_NAMES)
    for alias_row in ALIASES:
        assert alias_row.alias != alias_row.canonical
    for removed_row in REMOVED_TOOLS:
        assert removed_row.lane, removed_row


@pytest.mark.packaged_routing_default
def test_cli_tool_list_matches_the_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for var in ("ORCH_DIR", "SABEROPS_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    argv = [
        "mcp",
        "tools",
        "--json",
        "--db",
        str(tmp_path / "mcp.db"),
        "--lease",
        str(tmp_path / "lease.json"),
        "--ledger",
        str(tmp_path / "events.jsonl"),
        "--questions-store",
        str(tmp_path / "questions.json"),
        "--config-ledger",
        str(tmp_path / "config.jsonl"),
        "--cwd",
        str(tmp_path),
    ]
    assert cli_main(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    assert sorted(tool["name"] for tool in payload["tools"]) == sorted(TOOL_NAMES)
