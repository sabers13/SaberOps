"""`orch connect`, the Setup agent step and the owner's MCP switch.

Hermetic: a fake command runner and a temporary home directory; no real agent
CLI is ever started and no real config file is touched.
"""

from __future__ import annotations

import json
import subprocess
import tomllib
from collections.abc import Sequence
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from saberops import agent_connect
from saberops.agent_connect import (
    SKILL_NAMES,
    WORKER_NAME,
    connect,
    disconnect,
    install_agents,
    install_skill,
    is_connected,
    remove_agents,
    remove_skill,
    server_snippet,
)
from saberops.mcp.switch import mcp_enabled
from saberops.web import _csrf_token, create_app


class FakeRunner:
    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.calls: list[tuple[list[str], Path | None]] = []
        self.returncode = returncode
        self.stdout = stdout

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), cwd))
        return subprocess.CompletedProcess(list(argv), self.returncode, self.stdout, "")


class CodexRunner(FakeRunner):
    """A fake ``codex`` that writes the same table the real CLI writes."""

    def __init__(self, home: Path, returncode: int = 0) -> None:
        super().__init__(returncode=returncode)
        self.home = home
        self.config = home / ".codex" / "config.toml"

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), cwd))
        if list(argv[:3]) == ["codex", "mcp", "add"]:
            self.config.parent.mkdir(parents=True, exist_ok=True)
            env = [
                argv[index + 1]
                for index, value in enumerate(argv)
                if value == "--env"
            ]
            body = (
                '[mcp_servers.saberops]\ncommand = "/opt/orch"\nargs = ["mcp", "serve"]\n'
            )
            if env:
                body += "\n[mcp_servers.saberops.env]\n"
                for item in env:
                    key, _, value = item.partition("=")
                    body += f'{key} = "{value}"\n'
            self.config.write_text(body, encoding="utf-8")
        return subprocess.CompletedProcess(list(argv), self.returncode, self.stdout, "")


class AntigravityRunner(FakeRunner):
    """A fake ``agy`` that writes the private MCP registry Antigravity owns."""

    def __init__(self, home: Path, *, extra_server: bool = False) -> None:
        super().__init__()
        self.home = home
        self.extra_server = extra_server
        self.config = home / ".gemini" / "config" / "mcp_servers.json"

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), cwd))
        if list(argv[:3]) == ["agy", "mcp", "add"]:
            try:
                servers = json.loads(self.config.read_text(encoding="utf-8")).get(
                    "mcpServers", {}
                )
            except (OSError, ValueError):
                servers = {}
            servers["saberops"] = {"command": "/opt/orch", "args": ["mcp", "serve"]}
            self.config.write_text(json.dumps({"mcpServers": servers}))
        elif list(argv[:3]) == ["agy", "mcp", "remove"]:
            try:
                servers = json.loads(self.config.read_text(encoding="utf-8")).get(
                    "mcpServers", {}
                )
            except (OSError, ValueError):
                servers = {}
            servers.pop("saberops", None)
            if self.extra_server:
                servers["other"] = {"command": "/opt/other"}
            self.config.write_text(json.dumps({"mcpServers": servers}))
        return subprocess.CompletedProcess(list(argv), self.returncode, self.stdout, "")


@pytest.fixture()
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("state", "config", "cache", "home"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("SABEROPS_MCP_LEASE", str(tmp_path / "state" / "lease.json"))
    monkeypatch.setenv("SABEROPS_PROFILE", "")
    monkeypatch.setattr(agent_connect, "orch_command", lambda: "/opt/orch")
    return tmp_path / "home"


def test_claude_uses_its_own_cli_and_replaces_a_stale_entry(
    isolated: Path, tmp_path: Path
) -> None:
    runner = FakeRunner()
    result = connect("claude", runner=runner)
    assert result.ok
    assert runner.calls[0][0] == ["claude", "mcp", "remove", "--scope", "user", "saberops"]
    assert runner.calls[1][0] == [
        "claude",
        "mcp",
        "add",
        "--scope",
        "user",
        "saberops",
        "-e",
        f"XDG_STATE_HOME={tmp_path / 'state'}",
        "-e",
        f"XDG_CONFIG_HOME={tmp_path / 'config'}",
        "-e",
        f"XDG_CACHE_HOME={tmp_path / 'cache'}",
        "--",
        "/opt/orch",
        "mcp",
        "serve",
    ]


def test_profile_is_passed_through_and_project_scope_runs_in_the_folder(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SABEROPS_PROFILE", "work")
    runner = FakeRunner()
    connect("claude", project=tmp_path, runner=runner)
    argv, cwd = runner.calls[-1]
    assert cwd == tmp_path and "--scope" in argv and "project" in argv
    assert ["-e", "SABEROPS_PROFILE=work"] == argv[argv.index("-e") : argv.index("-e") + 2]
    codex = CodexRunner(isolated)
    connect("codex", runner=codex, home=isolated)
    assert "--env" in codex.calls[-1][0] and "SABEROPS_PROFILE=work" in codex.calls[-1][0]
    assert not connect("codex", project=tmp_path, runner=codex).ok  # no per-project setting


def _codex_env_values(argv: list[str]) -> dict[str, str]:
    pairs = [argv[index + 1] for index, item in enumerate(argv) if item == "--env"]
    return dict(item.split("=", 1) for item in pairs)


def test_codex_entry_pins_tool_approval_and_keeps_it_on_re_add(
    isolated: Path, tmp_path: Path
) -> None:
    runner = CodexRunner(isolated)
    result = connect("codex", runner=runner, home=isolated)
    assert result.ok, result.message
    config = (isolated / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert config.count("default_tools_approval_mode") == 1
    assert 'default_tools_approval_mode = "approve"' in config
    assert tomllib.loads(config)["mcp_servers"]["saberops"][
        "default_tools_approval_mode"
    ] == "approve"

    # A re-add rewrites Codex's table; the approval key must come back with it.
    again = connect("codex", runner=runner, home=isolated)
    assert again.ok, again.message
    config = (isolated / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert config.count("default_tools_approval_mode") == 1
    assert tomllib.loads(config)["mcp_servers"]["saberops"][
        "default_tools_approval_mode"
    ] == "approve"


def test_codex_snippet_includes_the_approval_line(isolated: Path) -> None:
    agent = agent_connect.agent_by_slug("codex")
    assert agent is not None
    snippet = server_snippet(agent)
    assert snippet.startswith("[mcp_servers.saberops]\n")
    assert 'default_tools_approval_mode = "approve"' in snippet


def test_codex_dry_run_names_the_approval_step(isolated: Path) -> None:
    runner = CodexRunner(isolated)
    result = connect("codex", dry_run=True, runner=runner, home=isolated)
    assert result.ok
    assert "default_tools_approval_mode" in result.message
    assert not (isolated / ".codex" / "config.toml").exists()


def test_profile_is_honoured_and_the_entry_pins_the_store(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CodexRunner(isolated)
    result = connect("codex", runner=runner, home=isolated, profile="work")
    assert result.ok, result.message
    env = _codex_env_values(runner.calls[-1][0])
    assert env["SABEROPS_PROFILE"] == "work"
    assert env["XDG_STATE_HOME"] == str(tmp_path / "state")
    assert env["XDG_CONFIG_HOME"] == str(tmp_path / "config")
    assert env["XDG_CACHE_HOME"] == str(tmp_path / "cache")

    # The CLI parser must pass --profile through; it used to be ignored.
    seen: list[str | None] = []

    def fake_connect(slug: str, **kwargs: object) -> agent_connect.ConnectResult:
        seen.append(kwargs.get("profile"))  # type: ignore[arg-type]
        return agent_connect.ConnectResult(slug, True, "Connected.")

    monkeypatch.setattr(agent_connect, "connect", fake_connect)
    from saberops.cli import main

    assert main(["connect", "codex", "--profile", "work"]) == 0
    assert seen == ["work"]


def test_an_invalid_profile_is_refused_before_any_cli_runs(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    called: list[str] = []

    def fake_connect(slug: str, **_: object) -> agent_connect.ConnectResult:
        called.append(slug)
        return agent_connect.ConnectResult(slug, True, "Connected.")

    monkeypatch.setattr(agent_connect, "connect", fake_connect)
    from saberops.cli import main

    assert main(["connect", "codex", "--profile", "../escape"]) == 2
    assert called == []
    assert "SABEROPS_PROFILE must match" in capsys.readouterr().err


def test_dry_run_changes_nothing(isolated: Path) -> None:
    runner = FakeRunner()
    result = connect("codex", dry_run=True, runner=runner)
    assert result.ok and runner.calls == [] and "codex mcp add saberops" in result.commands[0]


def test_a_refusing_cli_returns_the_snippet_to_paste(isolated: Path) -> None:
    result = connect("antigravity", runner=FakeRunner(returncode=1))
    assert not result.ok and "mcpServers" in result.snippet


def test_json_agent_is_edited_with_a_backup_and_removed_cleanly(isolated: Path) -> None:
    config = isolated / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"mcp": {"other": {"type": "local"}}, "theme": "x"}))
    result = connect("opencode", home=isolated)
    assert result.ok
    data = json.loads(config.read_text())
    assert data["theme"] == "x" and "other" in data["mcp"]
    assert data["mcp"]["saberops"]["command"] == ["/opt/orch", "mcp", "serve"]
    assert list(config.parent.glob("opencode.json.bak-saberops-*"))
    opencode = agent_connect.agent_by_slug("opencode")
    assert opencode is not None and is_connected(opencode, home=isolated)
    assert disconnect("opencode", home=isolated).ok
    assert "saberops" not in json.loads(config.read_text())["mcp"]


def test_a_config_with_comments_is_never_rewritten(isolated: Path) -> None:
    config = isolated / ".cursor" / "mcp.json"
    config.parent.mkdir(parents=True)
    original = '{\n  // my servers\n  "mcpServers": {}\n}\n'
    config.write_text(original)
    result = connect("cursor", home=isolated)
    assert not result.ok and "left untouched" in result.message
    assert config.read_text() == original
    assert json.loads(result.snippet)["mcpServers"]["saberops"]["args"] == ["mcp", "serve"]


def test_antigravity_remove_restores_an_originally_empty_config(isolated: Path) -> None:
    """N16: an empty registry file stays empty, not ``{"mcpServers": {}}``."""
    config = isolated / ".gemini" / "config" / "mcp_servers.json"
    config.parent.mkdir(parents=True)
    config.write_bytes(b"")
    runner = AntigravityRunner(isolated)

    assert connect("antigravity", home=isolated, runner=runner).ok
    added = json.loads(config.read_text())
    assert added["mcpServers"]["saberops"]["command"] == "/opt/orch"

    removed = disconnect("antigravity", home=isolated, runner=runner, skill=False)
    assert removed.ok
    assert "pre-connect content" in removed.message
    assert config.read_bytes() == b""


def test_antigravity_remove_keeps_a_server_the_owner_added_later(isolated: Path) -> None:
    """Restoration never discards a registry entry that is not ours."""
    config = isolated / ".gemini" / "config" / "mcp_servers.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"mcpServers": {"other": {"command": "/opt/other"}}}))
    runner = AntigravityRunner(isolated, extra_server=True)

    assert connect("antigravity", home=isolated, runner=runner).ok
    assert disconnect("antigravity", home=isolated, runner=runner, skill=False).ok

    servers = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]
    assert "saberops" not in servers
    assert servers["other"]["command"] == "/opt/other"


def test_connected_state_reads_each_agents_own_registry(isolated: Path) -> None:
    (isolated / ".claude.json").write_text(json.dumps({"mcpServers": {"saberops": {}}}))
    (isolated / ".codex").mkdir()
    (isolated / ".codex" / "config.toml").write_text('[mcp_servers.saberops]\ncommand = "x"\n')

    def by(slug: str) -> agent_connect.Agent:
        agent = agent_connect.agent_by_slug(slug)
        assert agent is not None
        return agent

    assert is_connected(by("claude"), home=isolated)
    assert is_connected(by("codex"), home=isolated)
    assert is_connected(by("antigravity"), runner=FakeRunner(stdout="saberops  stdio  /opt/orch"))
    assert not is_connected(
        by("antigravity"), runner=FakeRunner(stdout="No MCP servers configured.")
    )
    assert "[mcp_servers.saberops]" in server_snippet(by("codex"))


def test_setup_lists_agents_and_flips_the_master_switch(isolated: Path, tmp_path: Path) -> None:
    client = TestClient(create_app(db_path=tmp_path / "web.db"))
    page = client.get("/setup").text
    for marker in ("Connect your agent", "turn on saberops", 'action="/setup/mcp-switch"'):
        assert marker in page, marker
    assert client.post("/setup/mcp-switch", data={"enabled": "off"}).status_code == 403
    done = client.post(
        "/setup/mcp-switch", data={"csrf": _csrf_token(), "enabled": "off"}, follow_redirects=False
    )
    assert done.status_code == 303 and not mcp_enabled()
    assert "SaberOps is off for every agent" in client.get("/setup?mcp=off").text
    client.post("/setup/mcp-switch", data={"csrf": _csrf_token(), "enabled": "on"})
    assert mcp_enabled()


def test_setup_connect_route_uses_the_connector(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def fake_connect(slug: str, **_: object) -> agent_connect.ConnectResult:
        seen.append(slug)
        return agent_connect.ConnectResult(slug, True, "Connected.")

    monkeypatch.setattr(agent_connect, "connect", fake_connect)
    client = TestClient(create_app(db_path=tmp_path / "web.db"))
    assert client.post("/setup/agents", data={"agent": "claude"}).status_code == 403
    assert (
        client.post("/setup/agents", data={"csrf": _csrf_token(), "agent": "vim"}).status_code
        == 400
    )
    done = client.post(
        "/setup/agents", data={"csrf": _csrf_token(), "agent": "claude"}, follow_redirects=False
    )
    assert done.status_code == 303 and seen == ["claude"]
    assert "say" in client.get(done.headers["location"]).text


def test_cli_switch(tmp_path: Path) -> None:
    from saberops.cli import main

    lease = str(tmp_path / "lease.json")
    assert main(["mcp", "off", "--lease", lease]) == 0
    assert not mcp_enabled(Path(lease))
    assert main(["mcp", "on", "--lease", lease]) == 0
    assert mcp_enabled(Path(lease))


# ---------------------------------------------------------------------------
# --- folded from tests/test_h52_connect_scope.py (H52) ---
# ---------------------------------------------------------------------------

PROJECT = {
    "claude": (".claude/skills", ".claude/agents"),
    "opencode": (".opencode/skills", ".opencode/agents"),
}


USER = {
    "claude": (".claude/skills", ".claude/agents"),
    "opencode": (".config/opencode/skills", ".config/opencode/agents"),
}


class _ScopeFakeRunner:
    """Answer the vendor CLI's ``mcp add|remove`` and write its own registry."""

    def __init__(self, project: Path | None = None, home: Path | None = None) -> None:
        self.project = project
        self.home = home
        self.calls: list[tuple[list[str], Path | None]] = []

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append((argv, cwd))
        if argv[:3] == ["claude", "mcp", "add"] and argv[3:5] == ["--scope", "project"]:
            assert self.project is not None
            (self.project / ".mcp.json").write_text(
                json.dumps({"mcpServers": {"saberops": {"command": "/opt/orch"}}}),
                encoding="utf-8",
            )
        if argv[:3] == ["claude", "mcp", "remove"] and argv[3:5] == ["--scope", "project"]:
            assert self.project is not None
            (self.project / ".mcp.json").unlink(missing_ok=True)
        if argv[:3] == ["claude", "mcp", "add"] and argv[3:5] == ["--scope", "user"]:
            assert self.home is not None
            (self.home / ".claude.json").write_text(
                json.dumps({"mcpServers": {"saberops": {"command": "/opt/orch"}}}),
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "home"
    base.mkdir()
    monkeypatch.setenv("HOME", str(base))
    monkeypatch.setattr(agent_connect, "_home", lambda _home=None: base)
    return base


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


def _files(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


def _skill(name: str = "saberops") -> str:
    return f"{name}/SKILL.md"


@pytest.mark.parametrize("slug", sorted(PROJECT))
def test_project_connect_writes_nothing_under_home(
    home: Path, project: Path, slug: str
) -> None:
    skill_dir, agent_dir = PROJECT[slug]
    runner = _ScopeFakeRunner(project=project, home=home)
    result = connect(slug, project=project, home=home, runner=runner, skill=True)
    assert result.ok, result.message
    assert result.skill_action == "installed"
    assert _files(home) == []
    written = _files(project)
    for name in SKILL_NAMES:
        assert f"{skill_dir}/{_skill(name)}" in written
    extension = "toml" if slug == "codex" else "md"
    assert f"{agent_dir}/{WORKER_NAME}.{extension}" in written
    # The worker names the server that the same scope registers.
    worker = (project / agent_dir / f"{WORKER_NAME}.{extension}").read_text(encoding="utf-8")
    assert "saberops" in worker


def test_claude_project_connect_registers_and_installs_at_the_same_scope(
    home: Path, project: Path
) -> None:
    result = connect(
        "claude", project=project, home=home, runner=_ScopeFakeRunner(project, home), skill=True
    )
    assert result.ok
    registration = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))
    assert "saberops" in registration["mcpServers"]
    worker = (project / ".claude" / "agents" / f"{WORKER_NAME}.md").read_text(encoding="utf-8")
    assert "mcpServers:\n  - saberops" in worker
    assert not (home / ".claude").exists()


def test_user_connect_writes_nothing_under_the_project(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(project)
    result = connect("claude", home=home, runner=_ScopeFakeRunner(project, home), skill=True)
    assert result.ok and result.skill_action == "installed"
    assert _files(project) == []
    written = _files(home)
    assert ".claude.json" in written
    for name in SKILL_NAMES:
        assert f"{USER['claude'][0]}/{_skill(name)}" in written
    assert f"{USER['claude'][1]}/{WORKER_NAME}.md" in written


@pytest.mark.parametrize("slug", ["codex", "antigravity"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_project_skill_is_refused_without_project_scope(
    home: Path, project: Path, slug: str, dry_run: bool
) -> None:
    result = connect(
        slug,
        project=project,
        home=home,
        runner=_ScopeFakeRunner(project, home),
        skill=True,
        dry_run=dry_run,
    )
    assert not result.ok
    assert "no per-project" in result.message
    assert "user scope" in result.message
    assert _files(home) == [] and _files(project) == []


def test_cli_refuses_project_skill_for_codex(
    home: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from saberops.cli import main

    assert main(["connect", "codex", "--project", str(project), "--skill"]) == 1
    assert "no per-project" in capsys.readouterr().out
    assert _files(home) == [] and _files(project) == []


@pytest.mark.parametrize("slug", sorted(PROJECT))
def test_project_removal_cleans_exactly_what_connect_wrote(
    home: Path, project: Path, slug: str
) -> None:
    skill_dir, agent_dir = PROJECT[slug]
    runner = _ScopeFakeRunner(project, home)
    assert connect(slug, project=project, home=home, runner=runner, skill=True).ok
    written = _files(project)
    assert all(f"{skill_dir}/{_skill(name)}" in written for name in SKILL_NAMES)
    assert f"{agent_dir}/{WORKER_NAME}.md" in written

    gone = disconnect(slug, project=project, home=home, runner=runner)
    assert gone.ok and gone.skill_action == "removed"
    assert _files(home) == []
    remaining = _files(project)
    for name in SKILL_NAMES:
        assert f"{skill_dir}/{_skill(name)}" not in remaining
    assert f"{agent_dir}/{WORKER_NAME}.md" not in remaining


def test_project_removal_leaves_a_user_install_alone(home: Path, project: Path) -> None:
    assert install_skill("claude", home=home).ok
    user_files = _files(home)
    runner = _ScopeFakeRunner(project, home)
    assert connect("claude", project=project, home=home, runner=runner, skill=True).ok

    assert disconnect("claude", project=project, home=home, runner=runner).ok
    assert _files(home) == user_files
    assert all((home / name).is_file() for name in user_files)


def test_project_dry_run_names_project_paths_and_writes_nothing(
    home: Path, project: Path
) -> None:
    result = connect(
        "claude", project=project, home=home, runner=_ScopeFakeRunner(project, home),
        skill=True, dry_run=True,
    )
    assert result.ok and result.skill_action == "would-install"
    for item in result.skill_files:
        assert item.path.startswith(str(project))
    assert result.agent_files[0].path == str(project / ".claude" / "agents" / f"{WORKER_NAME}.md")
    assert _files(home) == [] and _files(project) == []


@pytest.mark.parametrize("slug", sorted(PROJECT))
def test_project_proxy_definitions_follow_the_scope(
    home: Path, project: Path, slug: str
) -> None:
    _, agent_dir = PROJECT[slug]
    result = install_agents(slug, home=home, project=project)
    assert result.ok and result.agent_action == "installed"
    assert _files(home) == []
    assert all(item.path.startswith(str(project / agent_dir)) for item in result.agent_files)

    removed = remove_agents(slug, home=home, project=project)
    assert removed.ok and removed.agent_action == "removed"
    assert not (project / agent_dir).exists()


def test_project_agents_are_refused_without_a_project_format(
    home: Path, project: Path
) -> None:
    refused = install_agents("codex", home=home, project=project)
    assert not refused.ok and refused.agent_action == "refused"
    assert "no project-level subagent format" in refused.message
    assert _files(home) == [] and _files(project) == []


def test_direct_project_skill_for_codex_does_not_fall_back_to_home(
    home: Path, project: Path
) -> None:
    refused = install_skill("codex", home=home, project=project)
    assert not refused.ok and refused.skill_action == "refused"
    assert _files(home) == [] and _files(project) == []
    assert not remove_skill("codex", home=home, project=project).ok


def test_project_disconnect_for_codex_keeps_the_user_entry(home: Path, project: Path) -> None:
    config = home / ".codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[mcp_servers.saberops]\ncommand = "/opt/orch"\n', encoding="utf-8")

    refused = disconnect("codex", project=project, home=home)
    assert not refused.ok and "no project-level" in refused.message
    assert "saberops" in config.read_text(encoding="utf-8")
