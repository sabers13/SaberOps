"""H64: a failed launch ends the job, and a dirty tree is explained first.

The lane's contract (ADR-0121):

* a submit into a repository whose tree cannot start a run is refused at
  submit time, naming the entries and the fix (no job is queued);
* a detached owner that dies before it adopts its ``PENDING`` run keeps its
  real cause on the run, and the next scheduler tick terminalizes that run and
  its job with that cause (H54's settlement, ADR-0112);
* ``orch connect --project`` records the machine-specific files it generates
  in the repository's local exclude, so the target tree stays clean for a run.

Everything here is local and deterministic: a real Git repository, a real
durable store and the real scheduler tick.  No vendor CLI, worker or model is
ever launched.
"""

from __future__ import annotations

import json
import subprocess
from argparse import Namespace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_loop import _make_candidate, _make_policy, _make_routes

from saberops import agent_connect
from saberops.agent_connect import (
    PROJECT_EXCLUDE_BEGIN,
    connect,
    disconnect,
    read_project_excludes,
)
from saberops.capacity.ledger import record_owner_quota
from saberops.capacity.loop import (
    LAUNCH_FAILED_EVENT,
    acquire_lease,
    scheduler_tick,
)
from saberops.config import RunConfig
from saberops.db import Database, current_iso_timestamp
from saberops.git import GitManager
from saberops.jobs.models import JobState
from saberops.jobs.service import DirtyRepositoryError, submit_job
from saberops.jobs.store import get_job, mark_dispatched
from saberops.models import Run, RunStatus, Tier
from saberops.project_settings import set_project_gate_command

T0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "h64@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "H64"], cwd=path, check=True)
    (path / "README.md").write_text("# h64\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=path, check=True, capture_output=True
    )
    return path


def _scheduler_inputs(db: Database) -> tuple[Any, Any]:
    record_owner_quota(db, "codex", "chatgpt-plus", 100.0, None, source="OWNER", now=T0)
    routes = _make_routes(((_make_candidate("codex", "gpt-5"),),))
    policy = _make_policy(posture_now=T0)
    return routes, policy


def _pending_run(repo: Path, run_id: str) -> Run:
    config = RunConfig(task="H64 launch probe", target_repo=str(repo), gate_command="true")
    return Run(
        id=run_id,
        task="H64 launch probe",
        target_repo=str(repo),
        base_commit="abc1234",
        tier=Tier.T1,
        training_allowed=True,
        gate_command="true",
        status=RunStatus.PENDING,
        created_at=current_iso_timestamp(),
        config_json=json.dumps(config.as_dict()),
    )


def test_submit_into_a_dirty_repo_names_the_entries_and_the_fix(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _git_repo(isolated / "dirty-repo")
    (repo / ".mcp.json").write_text("{}\n", encoding="utf-8")
    db = Database(isolated / "dirty.db")

    with pytest.raises(DirtyRepositoryError) as caught:
        submit_job(db, repo=repo, goal="must not queue on a dirty tree")
    message = str(caught.value)
    assert ".mcp.json" in message
    assert "Commit, stash, or remove" in message
    assert "never runs a job on a dirty tree" in message

    # Nothing was queued: a submit that cannot start a run leaves no residue.
    assert get_job(db, "anything") is None
    with db._get_connection() as conn:
        rows = conn.execute("SELECT job_id FROM jobs").fetchall()
    assert rows == []

    # The owner CLI prints the same explanation instead of "Invalid job".
    from saberops.cli import main

    code = main(
        ["job", "submit", "--repo", str(repo), "--goal", "explained", "--db", str(db.db_path)]
    )
    assert code == 2
    stderr = capsys.readouterr().err
    assert ".mcp.json" in stderr
    assert "Commit, stash, or remove" in stderr


def test_the_owner_records_a_failed_detached_launch_and_the_next_tick_ends_the_job(
    isolated: Path,
) -> None:
    repo = _git_repo(isolated / "launch-repo")
    set_project_gate_command(repo, "true")
    db = Database(isolated / "launch.db")
    job_id = submit_job(db, repo=repo, goal="launch on a dirty tree").job.job_id

    # The tree changes after the submit and before the launch, which is exactly
    # what a connect (or the owner) can do between the two.
    (repo / ".mcp.json").write_text("{}\n", encoding="utf-8")

    run = _pending_run(repo, "run_h64_dirty")
    db.create_run(run)
    mark_dispatched(db, job_id, run.id)
    routes, policy = _scheduler_inputs(db)
    lease = acquire_lease(db, "h64_launch", ttl_seconds=300.0, now=T0)
    assert lease is not None

    # The detached owner is this CLI entry; it fails at its clean-tree gate
    # before it adopts the PENDING run, and records the real cause on the run.
    from saberops.cli import handle_run

    assert handle_run(Namespace(run_id=run.id, db=str(db.db_path))) == 1
    still_pending = db.get_run(run.id)
    assert still_pending is not None and still_pending.status is RunStatus.PENDING
    recorded = db.get_events_by_type(run.id, LAUNCH_FAILED_EVENT)
    assert recorded and "uncommitted or untracked changes" in str(recorded[-1].payload)

    # One tick settles the abandoned launch with that exact cause.
    result = scheduler_tick(
        db, lease, now=T0, routes=routes, policy=policy, probes={}, clock_fn=lambda: T0
    )
    assert result.ran is True
    failed_job = get_job(db, job_id)
    assert failed_job is not None and failed_job.state is JobState.FAILED
    assert failed_job.failure_reason == "LAUNCH_FAILED"
    settled = db.get_run(run.id)
    assert settled is not None and settled.status is RunStatus.FAILED
    summary = settled.result_summary or ""
    assert "uncommitted or untracked changes" in summary
    assert "Owner action: fix the reported cause, then resubmit the job." in summary
    assert any(change.job_id == job_id for change in result.reconciled_changes)


class _ProjectClaudeRunner:
    """Writes the project ``.mcp.json`` the real ``claude mcp add`` writes."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: Any, cwd: Path | None) -> subprocess.CompletedProcess[str]:
        args = list(argv)
        self.calls.append(args)
        if args[:3] == ["claude", "mcp", "add"] and cwd is not None:
            (cwd / ".mcp.json").write_text(
                '{"mcpServers": {"saberops": {"command": "/opt/orch"}}}\n',
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(args, 0, "", "")


def test_a_project_connect_keeps_the_run_target_tree_clean(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _git_repo(tmp_path / "connect-repo")
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text("# owner local ignore\n.notes\n", encoding="utf-8")
    monkeypatch.setattr(agent_connect, "orch_command", lambda: "/opt/orch")
    runner = _ProjectClaudeRunner()

    result = connect("claude", project=repo, skill=True, runner=runner)
    assert result.ok, result.message
    assert (repo / ".mcp.json").is_file()
    assert (repo / ".claude" / "skills" / "saberops" / "SKILL.md").is_file()
    assert GitManager.is_clean(repo), subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True
    ).stdout

    entries = read_project_excludes(repo)
    assert "/.mcp.json" in entries
    assert "/.claude/skills/saberops/SKILL.md" in entries
    text = exclude.read_text(encoding="utf-8")
    assert PROJECT_EXCLUDE_BEGIN in text
    assert "# owner local ignore" in text and ".notes" in text  # never rewritten away
    assert "git add -f" in result.message and ".git/info/exclude" in result.message

    # A disconnect removes what it wrote and leaves the tree clean as well.
    assert disconnect("claude", project=repo, runner=runner).ok
    assert not (repo / ".claude" / "skills" / "saberops").exists()
    assert GitManager.is_clean(repo)

    # The JSON agent's own config and timestamped backup are covered too.  An
    # untracked config from an earlier connect is repaired by reconnecting.
    (repo / "opencode.json").write_text('{"mcp": {"other": {"type": "local"}}}\n')
    opened = connect("opencode", project=repo)
    assert opened.ok, opened.message
    assert (repo / "opencode.json").is_file()
    backups = list(repo.glob("opencode.json.bak-saberops-*"))
    assert backups
    assert GitManager.is_clean(repo), subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True
    ).stdout
    entries = read_project_excludes(repo)
    assert "/opencode.json" in entries
    assert all(f"/{item.relative_to(repo).as_posix()}" in entries for item in backups)
