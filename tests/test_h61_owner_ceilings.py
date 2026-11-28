"""H61: optional owner concurrency ceilings actually apply (ADR-0118).

These tests drive the real scheduler tick against a durable owner store and a
real config-decision ledger; only the detached execution launch is stubbed.
They cover the lane's contract:

* with nothing set, admission applies no count ceiling;
* ``max_concurrent_tasks=1`` parks a second ready job with a ``CEILING``
  waiting reason until the first finishes;
* ``max_worker_sessions_per_project=1`` parks a second job in the same project
  while another project's job still starts;
* lowering a ceiling never stops running work;
* clearing a ceiling restores memory-only admission;
* ``orch scheduler status`` states the ceilings and their effect.
"""

from __future__ import annotations

import json
import subprocess
from argparse import Namespace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_loop import _make_candidate, _make_job, _make_policy, _make_routes

from saberops.capacity.ledger import PoolDraw, record_owner_quota, reserve
from saberops.capacity.loop import acquire_lease, scheduler_tick
from saberops.cli import (
    handle_config_clear,
    handle_config_set,
    handle_config_show,
    handle_scheduler_status,
)
from saberops.config import (
    ConfigLedger,
    approve_config_proposal,
    config_ledger_path,
    current_workflow_settings,
    propose_config_change,
)
from saberops.db import Database, current_iso_timestamp
from saberops.jobs.models import JobState, WaitingReason
from saberops.jobs.service import submit_job
from saberops.jobs.store import get_job
from saberops.models import Run, RunStatus, Tier
from saberops.paths import saberops_state_dir

T0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
PROJECT_A = "project-a"
PROJECT_B = "project-b"


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "h61@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "H61"], cwd=path, check=True)
    (path / "README.md").write_text("# h61\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=path, check=True, capture_output=True
    )
    return path


def _owner_store(isolated: Path) -> Database:
    _git_repo(isolated / PROJECT_A)
    _git_repo(isolated / PROJECT_B)
    db = Database(isolated / "h61.db")
    record_owner_quota(
        db, "codex", "chatgpt-plus", 100.0, None, source="OWNER", now=T0
    )
    return db


def _ledger() -> ConfigLedger:
    return ConfigLedger(config_ledger_path(saberops_state_dir()))


def _approve(changes: dict[str, object]) -> None:
    ledger = _ledger()
    proposal = propose_config_change(
        current_workflow_settings(ledger),
        changes,
        rationale="H61 rig ceiling",
        proposed_by="owner",
    )
    approve_config_proposal(proposal, ledger=ledger, approved_by="owner")


def _run(repo: Path, run_id: str, status: RunStatus) -> Run:
    return Run(
        id=run_id,
        task="H61 ceiling probe",
        target_repo=str(repo),
        base_commit="abc1234",
        tier=Tier.T1,
        training_allowed=True,
        gate_command="true",
        status=status,
        created_at=current_iso_timestamp(),
    )


def _seed_running(
    db: Database, repo: Path, job_id: str, run_id: str = ""
) -> str:
    """Insert a real dispatched-looking RUNNING job, its run and reservation."""
    run_id = run_id or f"run_{job_id}"
    db.create_run(_run(repo, run_id, RunStatus.RUNNING))
    from saberops.jobs import store

    store.insert_job(
        db,
        _make_job(
            job_id,
            str(repo),
            state=JobState.RUNNING,
            current_run_id=run_id,
            created_at=T0.isoformat(),
            updated_at=T0.isoformat(),
            request_digest=f"dg_{job_id}",
        ),
        now=T0,
    )
    reserve(
        db,
        run_id=run_id,
        job_id=job_id,
        route="codex/gpt-5",
        draws=[PoolDraw(pool_id="chatgpt-plus", window_id="5h", multiplier=1.0)],
        size_bucket="M",
        now=T0,
    )
    return run_id


def _inputs() -> tuple[Any, Any]:
    routes = _make_routes(((_make_candidate("codex", "gpt-5"),),))
    policy = _make_policy(posture_now=T0)
    return routes, policy


def _tick(db: Database, launched: list[str], *, now: datetime = T0) -> Any:
    lease = acquire_lease(db, "h61_rig", ttl_seconds=300.0, now=now)
    assert lease is not None
    routes, policy = _inputs()
    return scheduler_tick(
        db,
        lease,
        now=now,
        routes=routes,
        policy=policy,
        run_launcher=lambda job, decision, run_id: launched.append(job.job_id),
        probes={},
        clock_fn=lambda: now,
    )


def test_nothing_set_imposes_no_count_ceiling(isolated: Path) -> None:
    """Covers: ADR-0118 (unset is memory-based admission, exactly as before)."""
    db = _owner_store(isolated)
    repo = isolated / PROJECT_A
    _seed_running(db, repo, "already_running")
    first = submit_job(db, repo=repo, goal="first queued").job.job_id
    second = submit_job(db, repo=repo, goal="second queued").job.job_id

    launched: list[str] = []
    result = _tick(db, launched)

    assert result.ran is True
    assert sorted(launched) == sorted([first, second])
    assert result.waited == 0


def test_task_ceiling_waits_then_starts_when_first_finishes(isolated: Path) -> None:
    """Covers: ADR-0118 (max_concurrent_tasks=1 parks, then admits)."""
    db = _owner_store(isolated)
    repo = isolated / PROJECT_A
    running_run = _seed_running(db, repo, "running_job")
    queued = submit_job(db, repo=repo, goal="waits on the ceiling").job.job_id
    _approve({"max_concurrent_tasks": 1})

    launched: list[str] = []
    first = _tick(db, launched)

    assert first.ran is True
    assert launched == []
    waiting = get_job(db, queued)
    assert waiting is not None and waiting.state is JobState.QUEUED
    assert waiting.waiting_reason is WaitingReason.CEILING
    wait_decisions = [
        d for d in first.decisions if getattr(d, "reason", None) == WaitingReason.CEILING.value
    ]
    assert wait_decisions
    assert wait_decisions[0].details["ceiling"] == "max_concurrent_tasks"
    assert wait_decisions[0].details["limit"] == 1

    # The first job finishes; the parked job starts on the next tick.
    db.update_run(running_run, RunStatus.COMPLETED, completed_at=T0.isoformat())
    second = _tick(db, launched)
    assert second.ran is True
    assert launched == [queued]
    finished = get_job(db, "running_job")
    assert finished is not None and finished.state is JobState.SUCCEEDED


def test_project_ceiling_waits_while_another_project_starts(isolated: Path) -> None:
    """Covers: ADR-0118 (max_worker_sessions_per_project is per project)."""
    db = _owner_store(isolated)
    repo_a = isolated / PROJECT_A
    repo_b = isolated / PROJECT_B
    _seed_running(db, repo_a, "running_a")
    same_project = submit_job(db, repo=repo_a, goal="same project waits").job.job_id
    other_project = submit_job(db, repo=repo_b, goal="other project starts").job.job_id
    _approve({"max_worker_sessions_per_project": 1})

    launched: list[str] = []
    result = _tick(db, launched)

    assert result.ran is True
    assert launched == [other_project]
    waiting = get_job(db, same_project)
    assert waiting is not None and waiting.waiting_reason is WaitingReason.CEILING
    waits = [
        d for d in result.decisions if getattr(d, "reason", None) == WaitingReason.CEILING.value
    ]
    assert waits and waits[0].details["ceiling"] == "max_worker_sessions_per_project"
    assert waits[0].details["project"] == str(repo_a)


def test_lowering_a_ceiling_never_stops_running_work(isolated: Path) -> None:
    """Covers: ADR-0118 (a lower ceiling only delays the next start)."""
    db = _owner_store(isolated)
    repo = isolated / PROJECT_A
    _seed_running(db, repo, "running_a", run_id="run_a")
    _seed_running(db, repo, "running_b", run_id="run_b")
    queued = submit_job(db, repo=repo, goal="waits after the lower").job.job_id
    _approve({"max_worker_sessions_per_project": 2})
    _approve({"max_worker_sessions_per_project": 1})

    launched: list[str] = []
    result = _tick(db, launched)

    assert result.ran is True
    assert launched == []
    running_a = get_job(db, "running_a")
    running_b = get_job(db, "running_b")
    assert running_a is not None and running_a.state is JobState.RUNNING
    assert running_b is not None and running_b.state is JobState.RUNNING
    run_a = db.get_run("run_a")
    run_b = db.get_run("run_b")
    assert run_a is not None and run_a.status is RunStatus.RUNNING
    assert run_b is not None and run_b.status is RunStatus.RUNNING
    waiting = get_job(db, queued)
    assert waiting is not None and waiting.waiting_reason is WaitingReason.CEILING


def test_clearing_a_ceiling_restores_memory_only_admission(isolated: Path) -> None:
    """Covers: ADR-0118 (clear returns to the memory budget alone)."""
    db = _owner_store(isolated)
    repo = isolated / PROJECT_A
    _seed_running(db, repo, "running_job")
    queued = submit_job(db, repo=repo, goal="starts after the clear").job.job_id
    _approve({"max_concurrent_tasks": 1})
    assert current_workflow_settings(_ledger()).max_concurrent_tasks == 1

    _approve({"max_concurrent_tasks": None})
    assert current_workflow_settings(_ledger()).max_concurrent_tasks is None

    launched: list[str] = []
    result = _tick(db, launched)

    assert result.ran is True
    assert launched == [queued]


def test_owner_cli_sets_and_clears_the_ceilings(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: ADR-0118 (the owner records set and clear through the CLI)."""
    assert (
        handle_config_set(
            Namespace(
                changes=["max_concurrent_tasks=1", "max_worker_sessions_per_project=2"],
                rationale="rig owner change",
                json=False,
            )
        )
        == 0
    )
    capsys.readouterr()
    assert current_workflow_settings(_ledger()).max_concurrent_tasks == 1
    assert current_workflow_settings(_ledger()).max_worker_sessions_per_project == 2

    assert handle_config_show(Namespace(json=True)) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["ceilings"] == {
        "max_concurrent_tasks": 1,
        "max_worker_sessions_per_project": 2,
    }
    assert shown["decision_id"]

    assert (
        handle_config_clear(
            Namespace(
                settings=["max_concurrent_tasks"],
                rationale="rig owner clear",
                json=False,
            )
        )
        == 0
    )
    capsys.readouterr()
    cleared = current_workflow_settings(_ledger())
    assert cleared.max_concurrent_tasks is None
    assert cleared.max_worker_sessions_per_project == 2

    # An out-of-range value still fails closed and records nothing.
    assert (
        handle_config_set(
            Namespace(changes=["max_concurrent_tasks=9"], rationale="bad", json=False)
        )
        == 2
    )
    assert "max_concurrent_tasks" in capsys.readouterr().err
    assert current_workflow_settings(_ledger()).max_concurrent_tasks is None


def test_scheduler_status_states_the_ceilings_and_their_effect(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: ADR-0118 (owner sees the ceilings and what a set one does)."""
    db = _owner_store(isolated)

    assert handle_scheduler_status(Namespace(db=str(db.db_path), json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ceilings"] == {
        "max_concurrent_tasks": None,
        "max_worker_sessions_per_project": None,
    }
    assert handle_scheduler_status(Namespace(db=str(db.db_path), json=False)) == 0
    text = capsys.readouterr().out
    assert "Ceilings   : none (memory-based admission alone)" in text

    _approve({"max_concurrent_tasks": 1, "max_worker_sessions_per_project": 2})
    assert handle_scheduler_status(Namespace(db=str(db.db_path), json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ceilings"] == {
        "max_concurrent_tasks": 1,
        "max_worker_sessions_per_project": 2,
    }
    assert payload["config_decision"]
    assert handle_scheduler_status(Namespace(db=str(db.db_path), json=False)) == 0
    text = capsys.readouterr().out
    assert "max_concurrent_tasks=1" in text
    assert "max_worker_sessions_per_project=2" in text
    assert "Ceiling rule" in text
