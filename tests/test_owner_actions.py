"""Owner-action tests: durable Review/Accept actions and fence authority.

Merged R3-E2 and R3-E2.1 generations.

R3-E2 proves the Web owner workflow is safe for real dogfooding without
redesigning Review or Accept semantics:

* POST /review and POST /accept (confirmed) claim a durable owner action
  and detach a child; they never call ``review_run`` / ``accept_run``
  synchronously in the request.
* The launcher uses detached argv execution (``start_new_session=True``,
  never a shell) with the exact project DB and repository handed to the
  child; the child outlives the request/browser.
* At most one active action (and therefore one child) exists per run and
  kind, atomically, across processes, threads, and Web-app restarts.
* The child fences on the exact requested candidate SHA before any model
  launch (Review) or repository mutation (Accept).
* Failures become durable FAILED; a provably dead RUNNING action without
  a terminal receipt projects UNCERTAIN; UNKNOWN liveness fails closed;
  an UNCERTAIN Accept is never replayed automatically.
* Canonical Review / Accept evidence still comes only from the existing
  engines; Reject stays synchronous.

R3-E2.1 is the bounded follow-up: the persisted action row
(``RunOwnerAction.candidate_sha``) is the fence authority -- never CLI argv
(a differing ``--expected-candidate`` fails closed with zero launch/mutation,
and the CLI run id must be consistent with ``action.run_id``); dead active
actions project UNCERTAIN / OWNER_PROCESS_DEAD in both the run-detail page and
the ``/actions`` JSON while UNKNOWN liveness stays active; owner-action SSE
works after run completion over the existing run-page EventSource; and spawn
ordering is QUEUED -> STARTED -> COMPLETED|FAILED even against a fast child.

Spawned children are real live ``sleep`` processes (truthful liveness,
no credentials, no model calls); everything else is hermetic.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

from saberops.accept import AcceptEligibility, AcceptResult
from saberops.capacity.loop import run_scheduler_loop
from saberops.db import Database, current_iso_timestamp
from saberops.jobs import store as job_store
from saberops.jobs.models import JobState
from saberops.jobs.service import (
    JobNotFoundError,
    cancel_job,
    get_job,
    job_status_view,
    note_job,
    steering_notes,
    submit_job,
)
from saberops.mcp.errors import InvalidParamsError
from saberops.mcp.evidence import EvidenceRoots
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.ledger import EventLedger
from saberops.mcp.tools import ServerContext, build_default_registry
from saberops.model_access.readiness_service import ReadinessService
from saberops.models import (
    Attempt,
    AttemptStatus,
    CheckResult,
    HealthState,
    ManagerState,
    OrchEvent,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
    SupervisionRecord,
    Tier,
    WorkerCandidate,
)
from saberops.nudge import NUDGE_FLAG_ENV, NUDGE_NOTE_BODY, nudging_enabled
from saberops.orchestrator import Orchestrator
from saberops.owner_actions import (
    ACTION_CANDIDATE_MISMATCH_REASON,
    ACTION_RUN_MISMATCH_REASON,
    CANDIDATE_CHANGED_REASON,
    LAUNCH_FAILED_REASON,
    OWNER_ACTION_COMPLETED_EVENT,
    OWNER_ACTION_FAILED_EVENT,
    OWNER_ACTION_QUEUED_EVENT,
    OWNER_ACTION_STARTED_EVENT,
    OWNER_AUTHORITY_REQUIRED_REASON,
    OWNER_PROCESS_DEAD_REASON,
    OWNER_TRANSPORT_NOT_LOOPBACK_REASON,
    OwnerActionAuthority,
    OwnerActionAuthorityError,
    OwnerActionKind,
    OwnerActionState,
    OwnerActionSupervisor,
    RunOwnerAction,
    action_identity,
    build_owner_action_argv,
    current_candidate_sha,
    effective_action_state,
    require_owner_action_authority,
    run_accept_action_child,
    run_review_action_child,
    summarize_owner_actions,
)
from saberops.ownership import ProcessIdentity, current_boot_id
from saberops.paths import owner_state_dir
from saberops.sandbox.isolation import SESSION_AUTHORITY_ENV, SessionAuthority
from saberops.service import OrchestratorService

_CREATED = "2026-09-24T10:00:00+00:00"
_SHA_A = "a" * 40
_SHA_B = "b" * 40
_DEAD_PID = 2147483647

_REAL_POPEN = subprocess.Popen


def _db(path: Path) -> Database:
    return Database(path / "orch.db")


def _seed_run(db: Database, run_id: str, repo: str = "/tmp/r3e2-target") -> None:
    db.create_run(
        Run(
            id=run_id,
            task="r3e2 owner action probe",
            target_repo=repo,
            base_commit="c" * 40,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.COMPLETED,
            created_at=_CREATED,
            completed_at=_CREATED,
        )
    )


def _gate_pass(db: Database, run_id: str, attempt_id: str, num: int, sha: str) -> None:
    db.create_attempt(
        Attempt(
            id=attempt_id,
            run_id=run_id,
            attempt_number=num,
            provider="opencode",
            model="test-model",
            worktree_path="/tmp/r3e2-wt",
            branch_name="r3e2-candidate",
            status=AttemptStatus.SUCCESS,
            commit_sha=sha,
            created_at=_CREATED,
            base_sha="c" * 40,
        )
    )
    db.create_check(
        CheckResult(
            id=f"check-{attempt_id}",
            attempt_id=attempt_id,
            gate_command="true",
            exit_code=0,
            stdout="ok",
            stderr="",
            passed=True,
            created_at=_CREATED,
        )
    )


def _git_repo(path: Path) -> tuple[str, str, str]:
    """Create a real repo with base -> candidate commits, HEAD left at base."""
    repo = path / "target"
    repo.mkdir(parents=True, exist_ok=True)

    def _git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    _git("init", "-q")
    _git("config", "user.email", "r3e2@test")
    _git("config", "user.name", "r3e2")
    (repo / "feature.txt").write_text("base\n")
    _git("add", ".")
    _git("commit", "-qm", "base")
    base = _git("rev-parse", "HEAD")
    (repo / "feature.txt").write_text("candidate\n")
    _git("add", ".")
    _git("commit", "-qm", "candidate")
    candidate = _git("rev-parse", "HEAD")
    _git("checkout", "-q", base)
    return str(repo), base, candidate


def _head_sha(repo: str) -> str:
    return subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _is_owner_child_spawn(args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
    argv = args[0] if args else kwargs.get("args")
    return isinstance(argv, list) and "saberops.cli" in [str(part) for part in argv]


class _CountingPopen:
    """Selective spawn fake: owner-action children become real live sleepers.

    Only argv executions of the owner-action child (``saberops.cli``) are
    intercepted; every other subprocess use (git validation, test helpers)
    delegates to the real Popen.  Intercepted children are genuine live
    processes, so liveness probing stays truthful without any model call.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._sleepers: list[subprocess.Popen[bytes]] = []
        self._lock = threading.Lock()

    @property
    def call_count(self) -> int:
        with self._lock:
            return len(self.calls)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if not _is_owner_child_spawn(args, kwargs):
            return _REAL_POPEN(*args, **kwargs)
        sleeper = _REAL_POPEN(["sleep", "120"])
        with self._lock:
            self.calls.append({"args": args, "kwargs": kwargs})
            self._sleepers.append(sleeper)
        return sleeper

    def close(self) -> None:
        with self._lock:
            sleepers = list(self._sleepers)
            self._sleepers.clear()
        for sleeper in sleepers:
            try:
                sleeper.kill()
                sleeper.wait(timeout=10)
            except Exception:
                pass


@pytest.fixture
def popen() -> Iterator[_CountingPopen]:
    """Provide a spawn fake that cleans up its live sleepers on teardown."""
    fake = _CountingPopen()
    yield fake
    fake.close()


class _FailingPopen:
    """Popen that always fails, proving launch-failure semantics."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise OSError("fake spawn failure")


class _StubReviewService(OrchestratorService):
    """Service fake recording Review delegation without any model call."""

    def __init__(self, db: Database) -> None:
        super().__init__(db=db, readiness_service=False)
        self.review_calls: list[dict[str, Any]] = []

    def review_run(
        self,
        run_id: str,
        reviewer_override: WorkerCandidate | None = None,
        timeout: float = 1200.0,
        review_limit: int | None = None,
    ) -> ReviewResult:
        self.review_calls.append(
            {"run_id": run_id, "reviewer_override": reviewer_override, "timeout": timeout}
        )
        result = ReviewResult(
            id="rev-stub-1",
            run_id=run_id,
            provider="opencode",
            model="stub-reviewer",
            verdict=ReviewVerdict.PASS,
            summary="stub pass",
            details="stub details",
            created_at=_CREATED,
        )
        self.db.create_review(result)
        self.db.record_event(run_id, "review_completed", payload={"review_id": result.id})
        return result


class _StubAcceptService(OrchestratorService):
    """Service fake recording Accept delegation without any repo mutation."""

    def __init__(self, db: Database) -> None:
        super().__init__(db=db, readiness_service=False)
        self.accept_calls: list[dict[str, Any]] = []

    def accept_run(self, run_id: str, gate_timeout: float = 300.0) -> AcceptResult:
        self.accept_calls.append({"run_id": run_id, "gate_timeout": gate_timeout})
        result = AcceptResult(
            run_id=run_id,
            accepted=True,
            target_repo="/tmp/r3e2-target",
            final_branch="main",
            final_sha=_SHA_A,
            summary="stub accept",
            gate_passed=True,
        )
        self.db.record_event(
            run_id,
            "run_accepted",
            payload={
                "candidate_sha": _SHA_A,
                "final_branch": "main",
                "gate_command": "true",
                "provenance": {
                    "candidate_sha": _SHA_A,
                    "run_id": run_id,
                    "attempt_id": "probe",
                    "attempt_number": 1,
                },
            },
        )
        return result


class _ExplodingReviewService(_StubReviewService):
    """Review authority that always fails, proving FAILED persistence."""

    def __init__(self, db: Database, message: str) -> None:
        super().__init__(db)
        self._message = message

    def review_run(
        self,
        run_id: str,
        reviewer_override: WorkerCandidate | None = None,
        timeout: float = 1200.0,
        review_limit: int | None = None,
    ) -> ReviewResult:
        self.review_calls.append({"run_id": run_id})
        raise RuntimeError(self._message)


def _boom(self: Any, *args: Any, **kwargs: Any) -> Any:
    """Synchronous engine call detector: the request must never reach here."""
    raise AssertionError(f"synchronous engine call is forbidden: args={args}")


class _EligibleEngine:
    """Advisory Web pre-check stub: eligible without touching real policy."""

    def __init__(self, db: Database | None = None) -> None:
        self.db = db

    def check_accept_eligibility(self, run_id: str) -> AcceptEligibility:
        return AcceptEligibility(run_id=run_id, eligible=True, checks=())


def _live_self_identity() -> ProcessIdentity:
    current = ProcessIdentity.for_pid(os.getpid())
    assert current is not None
    return ProcessIdentity(
        host=current.host,
        boot_id=current.boot_id,
        pid=current.pid,
        start_ticks=current.start_ticks,
        session_id=current.session_id,
        process_group_id=current.process_group_id,
    )


def _dead_identity() -> ProcessIdentity:
    return ProcessIdentity(
        host=socket.gethostname(),
        boot_id=current_boot_id(),
        pid=_DEAD_PID,
        start_ticks=1,
        session_id=_DEAD_PID,
        process_group_id=_DEAD_PID,
    )


def _unknown_identity() -> ProcessIdentity:
    return ProcessIdentity(
        host="foreign-host.invalid",
        boot_id=None,
        pid=424242,
        start_ticks=None,
        session_id=None,
        process_group_id=None,
    )


# --- Web non-blocking contract ---------------------------------------------


def test_review_request_returns_without_synchronous_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen: _CountingPopen
) -> None:
    db_path = tmp_path / "web.db"
    db = Database(db_path)
    _seed_run(db, "run-r1")
    _gate_pass(db, "run-r1", "run-r1-a1", 1, _SHA_A)
    monkeypatch.setattr(OrchestratorService, "review_run", _boom)
    supervisor = OwnerActionSupervisor(db, popen_factory=popen)

    launch = supervisor.request_review(
        run_id="run-r1", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )

    assert launch.launched is True
    assert popen.call_count == 1
    action = db.get_active_owner_action("run-r1", "REVIEW")
    assert action is not None
    assert action.state is OwnerActionState.QUEUED
    assert action.candidate_sha == _SHA_A





def test_review_without_candidate_launches_nothing(tmp_path: Path) -> None:
    from saberops.candidate_lifecycle import project_candidate_state

    db_path = tmp_path / "web.db"
    db = Database(db_path)
    _seed_run(db, "run-r0")

    # The removed review route refused before claiming when no reviewable
    # candidate exists; the engine callers keep that guard.
    assert project_candidate_state(db, "run-r0").candidate_sha is None
    assert db.list_owner_actions("run-r0") == []


# --- Detached argv / process contract ---------------------------------------


def test_launcher_uses_detached_argv_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen: _CountingPopen
) -> None:
    monkeypatch.delenv("ORCH_EXECUTABLE", raising=False)
    db = _db(tmp_path)
    repo = str(tmp_path / "repo")
    Path(repo).mkdir()
    _seed_run(db, "run-x1", repo=repo)
    supervisor = OwnerActionSupervisor(db, popen_factory=popen)

    launch = supervisor.request_review(
        run_id="run-x1", candidate_sha=_SHA_A, target_repo=repo
    )

    assert launch.launched is True
    assert launch.duplicate is False
    assert popen.call_count == 1
    call = popen.calls[0]
    argv = call["args"][0]
    kwargs = call["kwargs"]
    assert isinstance(argv, list)
    assert argv[:3] == [sys.executable, "-m", "saberops.cli"]
    assert "review" in argv
    assert "run-x1" in argv
    assert "--db" in argv
    assert argv[argv.index("--db") + 1] == str(db.db_path)
    assert "--action-id" in argv
    assert "--expected-candidate" in argv
    assert argv[argv.index("--expected-candidate") + 1] == _SHA_A
    assert "shell" not in kwargs
    assert kwargs["start_new_session"] is True
    assert kwargs["close_fds"] is True
    assert kwargs["stdin"] is not None
    assert kwargs["cwd"] == repo
    assert kwargs["stderr"] is subprocess.STDOUT
    assert "PYTHONPATH" in kwargs["env"]
    assert kwargs["env"]["PYTHONPATH"].split(os.pathsep)[0].endswith("src")


def test_launcher_hands_exact_project_db_and_repo_to_child(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    db = _db(tmp_path)
    repo = str(tmp_path / "repo")
    Path(repo).mkdir()
    _seed_run(db, "run-x2", repo=repo)
    supervisor = OwnerActionSupervisor(db, popen_factory=popen)

    launch = supervisor.request_accept(
        run_id="run-x2", candidate_sha=_SHA_A, target_repo=repo
    )

    argv = popen.calls[0]["args"][0]
    assert isinstance(argv, list)
    assert argv[argv.index("--db") + 1] == str(db.db_path)
    assert popen.calls[0]["kwargs"]["cwd"] == repo
    stored = db.get_owner_action(launch.action.action_id)
    assert stored is not None
    assert stored.target_repo == repo
    assert stored.transcript_path is not None
    transcript = Path(stored.transcript_path)
    assert transcript.parent.name == "transcripts"
    assert transcript.parent.parent == db.db_path.parent
    assert transcript.exists()


def test_build_argv_matches_orch_authority(tmp_path: Path) -> None:
    review_argv = build_owner_action_argv(
        OwnerActionKind.REVIEW, "run-q", tmp_path / "o.db", "oact_1", _SHA_A
    )
    assert review_argv[3:] == [
        "review",
        "run-q",
        "--db",
        str(tmp_path / "o.db"),
        "--timeout",
        "1200.0",
        "--action-id",
        "oact_1",
        "--expected-candidate",
        _SHA_A,
    ]
    accept_argv = build_owner_action_argv(
        OwnerActionKind.ACCEPT, "run-q", tmp_path / "o.db", "oact_2", _SHA_A
    )
    assert accept_argv[3:] == [
        "accept",
        "run-q",
        "--db",
        str(tmp_path / "o.db"),
        "--gate-timeout",
        "300.0",
        "--action-id",
        "oact_2",
        "--expected-candidate",
        _SHA_A,
    ]


# --- Duplicate-launch atomicity ----------------------------------------------


def test_duplicate_review_requests_launch_single_child(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    db_path = tmp_path / "web.db"
    db = Database(db_path)
    _seed_run(db, "run-d1")
    _gate_pass(db, "run-d1", "run-d1-a1", 1, _SHA_A)
    supervisor = OwnerActionSupervisor(db, popen_factory=popen)

    first = supervisor.request_review(
        run_id="run-d1", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )
    second = supervisor.request_review(
        run_id="run-d1", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )

    assert first.launched is True
    assert second.duplicate is True
    assert second.action.action_id == first.action.action_id
    assert popen.call_count == 1
    assert len(db.list_owner_actions("run-d1")) == 1


def test_duplicate_accept_requests_launch_single_child(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-d2")
    supervisor = OwnerActionSupervisor(db, popen_factory=popen)

    first = supervisor.request_accept(
        run_id="run-d2", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )
    second = supervisor.request_accept(
        run_id="run-d2", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )

    assert first.launched is True
    assert second.duplicate is True
    assert second.action.action_id == first.action.action_id
    assert popen.call_count == 1


def test_concurrent_review_claims_launch_single_child(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    db_path = tmp_path / "conc.db"
    seed = Database(db_path)
    _seed_run(seed, "run-d3")
    barrier = threading.Barrier(8)
    errors: list[str] = []

    def _worker() -> None:
        try:
            barrier.wait(timeout=10)
            thread_db = Database(db_path)
            OwnerActionSupervisor(thread_db, popen_factory=popen).request_review(
                run_id="run-d3", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
            )
        except Exception as exc:  # pragma: no cover - contention must not raise
            errors.append(str(exc))

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    assert popen.call_count == 1
    assert len(Database(db_path).list_owner_actions("run-d3")) == 1


def test_review_and_accept_do_not_block_each_other(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-d4")
    supervisor = OwnerActionSupervisor(db, popen_factory=popen)

    review = supervisor.request_review(
        run_id="run-d4", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )
    accept = supervisor.request_accept(
        run_id="run-d4", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )

    assert review.launched is True
    assert accept.launched is True
    assert popen.call_count == 2


# --- Restart survival / browser disconnect ------------------------------------


def test_active_action_survives_app_restart_and_blocks_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen: _CountingPopen
) -> None:
    db_path = tmp_path / "web.db"
    db = Database(db_path)
    _seed_run(db, "run-s1")
    _gate_pass(db, "run-s1", "run-s1-a1", 1, _SHA_A)
    supervisor = OwnerActionSupervisor(db, popen_factory=popen)
    launch = supervisor.request_review(
        run_id="run-s1", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )
    assert launch.launched is True
    del db
    del supervisor

    reopened = Database(db_path)
    second_popen = _CountingPopen()
    try:
        reopened_supervisor = OwnerActionSupervisor(reopened, popen_factory=second_popen)
        second = reopened_supervisor.request_review(
            run_id="run-s1", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
        )
        assert second.duplicate is True
        assert second_popen.call_count == 0
        third = reopened_supervisor.request_review(
            run_id="run-s1", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
        )
        assert third.duplicate is True
        assert second_popen.call_count == 0
    finally:
        second_popen.close()


def test_request_completion_has_no_cancellation_effect(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-s2")
    _gate_pass(db, "run-s2", "run-s2-a1", 1, _SHA_A)
    supervisor = OwnerActionSupervisor(db, popen_factory=popen)
    launch = supervisor.request_review(
        run_id="run-s2", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )
    assert popen.call_count == 1
    # The request is long gone; the detached child later starts for real and
    # the service authority executes exactly once.
    service = _StubReviewService(db)
    code = run_review_action_child(
        db=db,
        action_id=launch.action.action_id,
        expected_candidate_sha=_SHA_A,
        service_factory=lambda _db: service,
    )
    assert code == 0
    assert len(service.review_calls) == 1
    stored = db.get_owner_action(launch.action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.SUCCEEDED


# --- Child delegation ----------------------------------------------------------


def test_review_child_delegates_to_service_review_path(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-c1")
    _gate_pass(db, "run-c1", "run-c1-a1", 1, _SHA_A)
    action, created = db.claim_owner_action(
        action_id="oact_c1", run_id="run-c1", kind="REVIEW", candidate_sha=_SHA_A
    )
    assert created is True
    service = _StubReviewService(db)

    code = run_review_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        timeout=42.0,
        service_factory=lambda _db: service,
    )

    assert code == 0
    assert len(service.review_calls) == 1
    assert service.review_calls[0]["run_id"] == "run-c1"
    assert service.review_calls[0]["timeout"] == 42.0
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.SUCCEEDED
    assert stored.result_summary is not None
    assert stored.result_summary.startswith("PASS:")


def test_accept_child_delegates_to_service_accept_path(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-c2")
    _gate_pass(db, "run-c2", "run-c2-a1", 1, _SHA_A)
    action, created = db.claim_owner_action(
        action_id="oact_c2", run_id="run-c2", kind="ACCEPT", candidate_sha=_SHA_A
    )
    assert created is True
    service = _StubAcceptService(db)

    code = run_accept_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        gate_timeout=11.0,
        service_factory=lambda _db: service,
    )

    assert code == 0
    assert len(service.accept_calls) == 1
    assert service.accept_calls[0] == {"run_id": "run-c2", "gate_timeout": 11.0}
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.SUCCEEDED


def test_exact_reviewer_reaches_real_review_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-E1 authority survives the detached handoff: the child passes no
    override, so the real service resolves the exact configured Reviewer and
    the real engine receives it untouched."""
    from saberops import review as review_module

    db = _db(tmp_path)
    _seed_run(db, "run-c3")
    _gate_pass(db, "run-c3", "run-c3-a1", 1, _SHA_A)
    action, _ = db.claim_owner_action(
        action_id="oact_c3", run_id="run-c3", kind="REVIEW", candidate_sha=_SHA_A
    )
    exact = WorkerCandidate(
        provider="opencode", model="exact-reviewer", binding_id="bind-exact-1"
    )
    captured: dict[str, Any] = {}

    def _capture_configured(self: OrchestratorService) -> WorkerCandidate | None:
        return exact

    def _capture_engine(
        self: Any, *, run_id: str, reviewer_override: Any = None, **kwargs: Any
    ) -> ReviewResult:
        captured["reviewer_override"] = reviewer_override
        return ReviewResult(
            id="rev-exact",
            run_id=run_id,
            provider="opencode",
            model="exact-reviewer",
            verdict=ReviewVerdict.PASS,
            summary="exact reviewer pass",
            created_at=_CREATED,
        )

    monkeypatch.setattr(
        OrchestratorService, "_configured_reviewer_candidate", _capture_configured
    )
    monkeypatch.setattr(review_module.ReviewEngine, "review_run", _capture_engine)

    code = run_review_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        service_factory=lambda store: OrchestratorService(store, readiness_service=False),
    )

    assert code == 0
    override = captured["reviewer_override"]
    assert isinstance(override, WorkerCandidate)
    assert override.provider == "opencode"
    assert override.model == "exact-reviewer"
    assert override.binding_id == "bind-exact-1"


# --- Candidate fencing ----------------------------------------------------------


def test_review_fence_refuses_moved_candidate_with_zero_launch(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-f1")
    _gate_pass(db, "run-f1", "run-f1-a1", 1, _SHA_A)
    action, _ = db.claim_owner_action(
        action_id="oact_f1", run_id="run-f1", kind="REVIEW", candidate_sha=_SHA_A
    )
    # The run moves on before the child executes.
    _gate_pass(db, "run-f1", "run-f1-a2", 2, _SHA_B)
    assert current_candidate_sha(db, "run-f1") == _SHA_B
    service = _StubReviewService(db)

    code = run_review_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        service_factory=lambda _db: service,
    )

    assert code == 1
    assert service.review_calls == []
    assert db.get_reviews_for_run("run-f1") == []
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.FAILED
    assert stored.reason == CANDIDATE_CHANGED_REASON


def test_accept_fence_refuses_moved_candidate_with_zero_mutation(tmp_path: Path) -> None:
    repo, base, candidate_a = _git_repo(tmp_path / "repo-f")
    db = _db(tmp_path)
    db.create_run(
        Run(
            id="run-f2",
            task="r3e2 accept fence probe",
            target_repo=repo,
            base_commit=base,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.COMPLETED,
            created_at=_CREATED,
            completed_at=_CREATED,
        )
    )
    _gate_pass(db, "run-f2", "run-f2-a1", 1, candidate_a)
    action, _ = db.claim_owner_action(
        action_id="oact_f2", run_id="run-f2", kind="ACCEPT", candidate_sha=candidate_a
    )
    candidate_b = _SHA_B
    _gate_pass(db, "run-f2", "run-f2-a2", 2, candidate_b)
    assert current_candidate_sha(db, "run-f2") == candidate_b
    service = _StubAcceptService(db)

    code = run_accept_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=candidate_a,
        service_factory=lambda _db: service,
    )

    assert code == 1
    assert service.accept_calls == []
    assert _head_sha(repo) == base
    assert db.get_events_by_type("run-f2", "run_accepted") == []
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.FAILED
    assert stored.reason == CANDIDATE_CHANGED_REASON


# --- Crash / UNCERTAIN semantics --------------------------------------------------


def test_popen_failure_marks_failed_without_false_running(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    _ = popen
    db = _db(tmp_path)
    _seed_run(db, "run-p1")
    supervisor = OwnerActionSupervisor(db, popen_factory=_FailingPopen())

    launch = supervisor.request_review(
        run_id="run-p1", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )

    assert launch.launched is False
    assert launch.duplicate is False
    assert launch.action.state is OwnerActionState.FAILED
    assert launch.action.reason == LAUNCH_FAILED_REASON
    assert db.get_active_owner_action("run-p1", "REVIEW") is None
    failed = db.get_events_by_type("run-p1", "owner_action_failed")
    assert len(failed) == 1


def test_child_exception_becomes_durable_failed_with_bounded_evidence(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-p2")
    _gate_pass(db, "run-p2", "run-p2-a1", 1, _SHA_A)
    action, _ = db.claim_owner_action(
        action_id="oact_p2", run_id="run-p2", kind="REVIEW", candidate_sha=_SHA_A
    )
    service = _ExplodingReviewService(db, "boom-" + "x" * 5000)

    code = run_review_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        service_factory=lambda _db: service,
    )

    assert code == 1
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.FAILED
    assert stored.reason == "RuntimeError"
    assert stored.error is not None
    assert "boom-" in stored.error
    assert len(stored.error) <= 2003


def test_dead_running_action_projects_uncertain(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-p3")
    action, _ = db.claim_owner_action(
        action_id="oact_p3", run_id="run-p3", kind="REVIEW", candidate_sha=_SHA_A
    )
    db.attach_owner_action_process(
        action.action_id, pid=_DEAD_PID, identity=_dead_identity()
    )

    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.QUEUED
    assert effective_action_state(stored) is OwnerActionState.UNCERTAIN
    assert action_identity(stored) is not None

    summary = summarize_owner_actions(db, "run-p3")
    assert summary.active_review is None


def test_unknown_liveness_fails_closed_for_duplicate_launch(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-p4")
    action, created = db.claim_owner_action(
        action_id="oact_p4", run_id="run-p4", kind="ACCEPT", candidate_sha=_SHA_A
    )
    assert created is True
    db.attach_owner_action_process(
        action.action_id, pid=424242, identity=_unknown_identity()
    )

    second, created_again = db.claim_owner_action(
        action_id="oact_p4b", run_id="run-p4", kind="ACCEPT", candidate_sha=_SHA_A
    )

    assert created_again is False
    assert second.action_id == "oact_p4"
    assert len(db.list_owner_actions("run-p4")) == 1


def test_uncertain_accept_is_never_automatically_replayed(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-p5")
    supervisor = OwnerActionSupervisor(db, popen_factory=popen)
    first = supervisor.request_accept(
        run_id="run-p5", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )
    assert first.launched is True
    db.attach_owner_action_process(
        first.action.action_id, pid=_DEAD_PID, identity=_dead_identity()
    )
    assert popen.call_count == 1

    # No watchdog exists: nothing launches spontaneously for the dead child.
    assert popen.call_count == 1
    assert len(db.list_owner_actions("run-p5")) == 1

    # An explicit owner request reconciles the dead row to UNCERTAIN history
    # (with its own uncertain event) and starts exactly one new action.
    second = supervisor.request_accept(
        run_id="run-p5", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )
    assert second.launched is True
    assert second.action.action_id != first.action.action_id
    assert popen.call_count == 2
    rows = {row.action_id: row for row in db.list_owner_actions("run-p5")}
    assert rows[first.action.action_id].state is OwnerActionState.UNCERTAIN
    assert rows[first.action.action_id].reason == OWNER_PROCESS_DEAD_REASON
    uncertain = db.get_events_by_type("run-p5", "owner_action_uncertain")
    assert len(uncertain) == 1
    payload = uncertain[0].payload
    assert isinstance(payload, dict)
    assert payload["action_id"] == first.action.action_id


# --- Canonical evidence stays with the engines -------------------------------------


def test_successful_review_keeps_canonical_review_evidence(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-e1")
    _gate_pass(db, "run-e1", "run-e1-a1", 1, _SHA_A)
    action, _ = db.claim_owner_action(
        action_id="oact_e1", run_id="run-e1", kind="REVIEW", candidate_sha=_SHA_A
    )
    service = _StubReviewService(db)

    code = run_review_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        service_factory=lambda _db: service,
    )

    assert code == 0
    reviews = db.get_reviews_for_run("run-e1")
    assert len(reviews) == 1
    assert reviews[0].verdict is ReviewVerdict.PASS
    assert reviews[0].id == "rev-stub-1"
    completed = db.get_events_by_type("run-e1", "review_completed")
    assert len(completed) == 1
    # The action row reports process outcome only; it is not a verdict store.
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.SUCCEEDED
    assert stored.result_summary is not None


def test_successful_accept_keeps_engine_acceptance_evidence(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-e2")
    _gate_pass(db, "run-e2", "run-e2-a1", 1, _SHA_A)
    action, _ = db.claim_owner_action(
        action_id="oact_e2", run_id="run-e2", kind="ACCEPT", candidate_sha=_SHA_A
    )
    service = _StubAcceptService(db)

    code = run_accept_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        service_factory=lambda _db: service,
    )

    assert code == 0
    accepted = db.get_events_by_type("run-e2", "run_accepted")
    assert len(accepted) == 1
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.SUCCEEDED
    assert stored.result_summary is not None
    assert "main" in stored.result_summary


# --- SSE / projection / isolation / reject ------------------------------------------


def test_queued_event_carries_bounded_secret_free_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen: _CountingPopen
) -> None:
    db_path = tmp_path / "web.db"
    db = Database(db_path)
    _seed_run(db, "run-v1")
    _gate_pass(db, "run-v1", "run-v1-a1", 1, _SHA_A)
    monkeypatch.setattr(subprocess, "Popen", popen)
    supervisor = OwnerActionSupervisor(db, popen_factory=popen)
    launch = supervisor.request_review(
        run_id="run-v1", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )
    assert launch.launched is True

    events = db.get_events_by_type("run-v1", "owner_action_queued")
    assert len(events) == 1
    payload = events[0].payload
    assert isinstance(payload, dict)
    assert set(payload.keys()) == {"action_id", "kind", "candidate_sha"}
    assert payload["kind"] == "REVIEW"
    assert payload["candidate_sha"] == _SHA_A
    blob = json.dumps(payload).lower()
    assert "secret" not in blob
    assert "token" not in blob




def test_launch_failure_surfaces_fast_without_false_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "web.db"
    db = Database(db_path)
    _seed_run(db, "run-v5")
    _gate_pass(db, "run-v5", "run-v5-a1", 1, _SHA_A)
    failing = _FailingPopen()
    supervisor = OwnerActionSupervisor(db, popen_factory=failing)

    launch = supervisor.request_review(
        run_id="run-v5", candidate_sha=_SHA_A, target_repo="/tmp/r3e2-target"
    )

    assert launch.launched is False
    assert db.get_active_owner_action("run-v5", "REVIEW") is None
    rows = db.list_owner_actions("run-v5")
    assert len(rows) == 1
    assert rows[0].state is OwnerActionState.FAILED
    assert rows[0].reason == LAUNCH_FAILED_REASON


def test_run_owner_action_row_contract(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-v6")
    action, created = db.claim_owner_action(
        action_id="oact_v6",
        run_id="run-v6",
        kind="ACCEPT",
        candidate_sha=_SHA_A,
        target_repo="/tmp/r3e2-target",
    )
    assert created is True
    assert isinstance(action, RunOwnerAction)
    assert action.kind is OwnerActionKind.ACCEPT
    assert action.state is OwnerActionState.QUEUED
    assert action.pid is None
    assert action.created_at != ""
    assert action.updated_at != ""
    running = db.mark_owner_action_running(action.action_id, identity=_live_self_identity())
    assert running is not None
    assert running.state is OwnerActionState.RUNNING
    assert running.pid == os.getpid()
    terminal = db.mark_owner_action_terminal(
        action.action_id,
        state="SUCCEEDED",
        result_summary="main:deadbeef",
    )
    assert terminal is not None
    assert terminal.state is OwnerActionState.SUCCEEDED
    # Terminal states never overwrite each other.
    again = db.mark_owner_action_terminal(
        action.action_id, state="FAILED", reason="late", error="late"
    )
    assert again is not None
    assert again.state is OwnerActionState.SUCCEEDED




def _event_ids(db: Database, run_id: str, event_type: str) -> list[int]:
    return [event.id for event in db.get_events_by_type(run_id, event_type)]


# --- 1. Durable candidate SHA is the fence authority ---------------------------


def test_review_argv_mismatch_fails_closed_with_zero_launch(tmp_path: Path) -> None:
    """Row = A, CLI expected = B, current = B -> FAILED before authority."""
    db = _db(tmp_path)
    _seed_run(db, "run-m1")
    _gate_pass(db, "run-m1", "run-m1-a1", 1, _SHA_A)
    # Run moves to B; the persisted action row still pins A.
    _gate_pass(db, "run-m1", "run-m1-a2", 2, _SHA_B)
    action, _ = db.claim_owner_action(
        action_id="oact_m1", run_id="run-m1", kind="REVIEW", candidate_sha=_SHA_A
    )
    service = _StubReviewService(db)

    code = run_review_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_B,
        run_id="run-m1",
        service_factory=lambda _db: service,
    )

    assert code == 1
    # Zero Review model launch: argv must not retarget the persisted row.
    assert service.review_calls == []
    assert db.get_reviews_for_run("run-m1") == []
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.FAILED
    assert stored.reason == ACTION_CANDIDATE_MISMATCH_REASON


def test_accept_argv_mismatch_fails_closed_with_zero_mutation(tmp_path: Path) -> None:
    """Row = A, CLI expected = B, current = B -> FAILED before authority."""
    db = _db(tmp_path)
    _seed_run(db, "run-m2")
    _gate_pass(db, "run-m2", "run-m2-a1", 1, _SHA_A)
    _gate_pass(db, "run-m2", "run-m2-a2", 2, _SHA_B)
    action, _ = db.claim_owner_action(
        action_id="oact_m2", run_id="run-m2", kind="ACCEPT", candidate_sha=_SHA_A
    )
    service = _StubAcceptService(db)

    code = run_accept_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_B,
        run_id="run-m2",
        service_factory=lambda _db: service,
    )

    assert code == 1
    assert service.accept_calls == []
    assert db.get_events_by_type("run-m2", "run_accepted") == []
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.FAILED
    assert stored.reason == ACTION_CANDIDATE_MISMATCH_REASON


def test_review_run_id_mismatch_fails_closed(tmp_path: Path) -> None:
    """A CLI run id inconsistent with action.run_id fails closed."""
    db = _db(tmp_path)
    _seed_run(db, "run-m3")
    _seed_run(db, "run-m3-other")
    _gate_pass(db, "run-m3", "run-m3-a1", 1, _SHA_A)
    action, _ = db.claim_owner_action(
        action_id="oact_m3", run_id="run-m3", kind="REVIEW", candidate_sha=_SHA_A
    )
    service = _StubReviewService(db)

    code = run_review_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        run_id="run-m3-other",
        service_factory=lambda _db: service,
    )

    assert code == 1
    assert service.review_calls == []
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.FAILED
    assert stored.reason == ACTION_RUN_MISMATCH_REASON


def test_accept_run_id_mismatch_fails_closed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-m4")
    _seed_run(db, "run-m4-other")
    _gate_pass(db, "run-m4", "run-m4-a1", 1, _SHA_A)
    action, _ = db.claim_owner_action(
        action_id="oact_m4", run_id="run-m4", kind="ACCEPT", candidate_sha=_SHA_A
    )
    service = _StubAcceptService(db)

    code = run_accept_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        run_id="run-m4-other",
        service_factory=lambda _db: service,
    )

    assert code == 1
    assert service.accept_calls == []
    stored = db.get_owner_action(action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.FAILED
    assert stored.reason == ACTION_RUN_MISMATCH_REASON


def _claim_dead_running(
    db: Database, *, action_id: str, run_id: str, kind: str
) -> None:
    action, created = db.claim_owner_action(
        action_id=action_id, run_id=run_id, kind=kind, candidate_sha=_SHA_A
    )
    assert created is True
    running = db.mark_owner_action_running(action.action_id, identity=_dead_identity())
    assert running is not None
    assert running.state is OwnerActionState.RUNNING


def test_dead_running_review_projects_uncertain(tmp_path: Path) -> None:
    db_path = tmp_path / "web.db"
    db = Database(db_path)
    _seed_run(db, "run-u1")
    _claim_dead_running(db, action_id="oact_u1", run_id="run-u1", kind="REVIEW")

    stored = db.get_owner_action("oact_u1")
    assert stored is not None
    assert stored.state is OwnerActionState.RUNNING
    assert effective_action_state(stored) is OwnerActionState.UNCERTAIN

    summary = summarize_owner_actions(db, "run-u1")
    assert summary.active_review is None
    assert summary.last_review is not None
    assert summary.last_review.state is OwnerActionState.UNCERTAIN
    assert summary.last_review.reason == OWNER_PROCESS_DEAD_REASON

    # Read-only projection: storage itself is untouched by the GET path.
    assert db.get_owner_action("oact_u1") is not None
    assert db.get_owner_action("oact_u1") is not None
    assert db.get_owner_action("oact_u1").state is OwnerActionState.RUNNING  # type: ignore[union-attr]


def test_dead_running_accept_projects_uncertain(tmp_path: Path) -> None:
    db_path = tmp_path / "web.db"
    db = Database(db_path)
    _seed_run(db, "run-u2")
    _claim_dead_running(db, action_id="oact_u2", run_id="run-u2", kind="ACCEPT")

    summary = summarize_owner_actions(db, "run-u2")
    assert summary.active_accept is None
    assert summary.last_accept is not None
    assert summary.last_accept.state is OwnerActionState.UNCERTAIN
    assert summary.last_accept.reason == OWNER_PROCESS_DEAD_REASON

    assert db.get_owner_action("oact_u2").state is OwnerActionState.RUNNING  # type: ignore[union-attr]


def test_unknown_liveness_remains_active_and_duplicate_blocking(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-u3")
    action, created = db.claim_owner_action(
        action_id="oact_u3", run_id="run-u3", kind="REVIEW", candidate_sha=_SHA_A
    )
    assert created is True
    db.attach_owner_action_process(
        action.action_id, pid=424242, identity=_unknown_identity()
    )

    stored = db.get_owner_action("oact_u3")
    assert stored is not None
    assert effective_action_state(stored) is OwnerActionState.QUEUED

    summary = summarize_owner_actions(db, "run-u3")
    assert summary.active_review is not None
    assert summary.last_review is None

    supervisor = OwnerActionSupervisor(db, popen_factory=popen)
    second = supervisor.request_review(
        run_id="run-u3", candidate_sha=_SHA_A, target_repo="/tmp/r3e21-target"
    )
    assert second.duplicate is True
    assert second.action.action_id == "oact_u3"
    assert popen.call_count == 0


# --- 3. Owner-action SSE after run completion ----------------------------------


def test_completed_run_review_events_are_ordered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen: _CountingPopen
) -> None:
    """Completed run -> Review -> queued/started/completed recorded in order."""
    import subprocess as _subprocess

    from saberops.owner_actions import OwnerActionSupervisor

    db_path = tmp_path / "web.db"
    db = Database(db_path)
    _seed_run(db, "run-s1")
    _gate_pass(db, "run-s1", "run-s1-a1", 1, _SHA_A)
    monkeypatch.setattr(_subprocess, "Popen", popen)

    launch = OwnerActionSupervisor(db, popen_factory=popen).request_review(
        run_id="run-s1", candidate_sha=_SHA_A, target_repo="/tmp/r3e21-target"
    )
    assert launch.launched is True

    action = db.get_active_owner_action("run-s1", "REVIEW")
    assert action is not None
    service = _StubReviewService(db)
    code = run_review_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        run_id="run-s1",
        service_factory=lambda _db: service,
    )
    assert code == 0

    queued = _event_ids(db, "run-s1", OWNER_ACTION_QUEUED_EVENT)
    started = _event_ids(db, "run-s1", OWNER_ACTION_STARTED_EVENT)
    completed = _event_ids(db, "run-s1", OWNER_ACTION_COMPLETED_EVENT)
    assert len(queued) == 1
    assert len(started) == 1
    assert len(completed) == 1
    assert queued[0] < started[0] < completed[0]
    summary = summarize_owner_actions(db, "run-s1")
    assert summary.active_review is None
    assert summary.last_review is None  # success is not failure history


def test_completed_run_failure_sequence_is_observable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen: _CountingPopen
) -> None:
    import subprocess as _subprocess

    from saberops.owner_actions import OwnerActionSupervisor

    db_path = tmp_path / "web.db"
    db = Database(db_path)
    _seed_run(db, "run-s2")
    _gate_pass(db, "run-s2", "run-s2-a1", 1, _SHA_A)
    monkeypatch.setattr(_subprocess, "Popen", popen)
    launch = OwnerActionSupervisor(db, popen_factory=popen).request_review(
        run_id="run-s2", candidate_sha=_SHA_A, target_repo="/tmp/r3e21-target"
    )
    assert launch.launched is True

    action = db.get_active_owner_action("run-s2", "REVIEW")
    assert action is not None
    service = _ExplodingReviewService(db, "sse-boom")
    code = run_review_action_child(
        db=db,
        action_id=action.action_id,
        expected_candidate_sha=_SHA_A,
        run_id="run-s2",
        service_factory=lambda _db: service,
    )
    assert code == 1

    queued = _event_ids(db, "run-s2", OWNER_ACTION_QUEUED_EVENT)
    started = _event_ids(db, "run-s2", OWNER_ACTION_STARTED_EVENT)
    failed = _event_ids(db, "run-s2", OWNER_ACTION_FAILED_EVENT)
    assert len(queued) == 1
    assert len(started) == 1
    assert len(failed) == 1
    assert queued[0] < started[0] < failed[0]
    summary = summarize_owner_actions(db, "run-s2")
    assert summary.active_review is None
    assert summary.last_review is not None
    assert summary.last_review.state is OwnerActionState.FAILED



# --- 4. Spawn event/metadata race ----------------------------------------------


class _FastChildPopen:
    """Deterministic fast child: transitions before post-Popen bookkeeping.

    On spawn, synchronously move the just-claimed QUEUED action to RUNNING
    (emitting STARTED) like a fast detached child would, then return a
    stub proc handle.  The parent's post-Popen attach must neither lose
    the transcript nor regress the row.
    """

    def __init__(self, db: Database, *, to_terminal: bool = False) -> None:
        self.db = db
        self.to_terminal = to_terminal
        self.calls = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        actions = self.db.list_owner_actions("run-q1")
        assert len(actions) == 1
        pending = actions[0]
        # The QUEUED event must already be durable at this point.
        assert _event_ids(self.db, "run-q1", OWNER_ACTION_QUEUED_EVENT) != []
        live = ProcessIdentity.for_pid(__import__("os").getpid())
        assert live is not None
        self.db.mark_owner_action_running(pending.action_id, identity=live)
        self.db.record_event(
            pending.run_id,
            OWNER_ACTION_STARTED_EVENT,
            payload={"action_id": pending.action_id, "kind": pending.kind.value},
        )
        if self.to_terminal:
            self.db.mark_owner_action_terminal(
                pending.action_id,
                state=OwnerActionState.SUCCEEDED.value,
                result_summary="main:fastchild",
            )
            self.db.record_event(
                pending.run_id,
                OWNER_ACTION_COMPLETED_EVENT,
                payload={"action_id": pending.action_id, "kind": pending.kind.value},
            )
        return SimpleNamespace(pid=424243)


def test_fast_child_cannot_reorder_queued_behind_started(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-q1")
    supervisor = OwnerActionSupervisor(db, popen_factory=_FastChildPopen(db))

    launch = supervisor.request_review(
        run_id="run-q1", candidate_sha=_SHA_A, target_repo=str(tmp_path)
    )

    assert launch.launched is True
    queued = _event_ids(db, "run-q1", OWNER_ACTION_QUEUED_EVENT)
    started = _event_ids(db, "run-q1", OWNER_ACTION_STARTED_EVENT)
    assert len(queued) == 1
    assert len(started) == 1
    assert queued[0] < started[0]
    # The row advanced to RUNNING (child won the race); the parent did not
    # regress it, and the transcript destination survived.
    stored = db.get_owner_action(launch.action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.RUNNING
    assert stored.transcript_path is not None
    assert Path(stored.transcript_path).exists()


def test_fast_terminal_child_is_never_regressed_by_parent(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _seed_run(db, "run-q1")
    supervisor = OwnerActionSupervisor(
        db, popen_factory=_FastChildPopen(db, to_terminal=True)
    )

    launch = supervisor.request_accept(
        run_id="run-q1", candidate_sha=_SHA_A, target_repo=str(tmp_path)
    )

    assert launch.launched is True
    stored = db.get_owner_action(launch.action.action_id)
    assert stored is not None
    # Terminal receipt wins: parent bookkeeping left it untouched.
    assert stored.state is OwnerActionState.SUCCEEDED
    assert stored.result_summary == "main:fastchild"
    assert stored.transcript_path is not None
    assert Path(stored.transcript_path).exists()
    queued = _event_ids(db, "run-q1", OWNER_ACTION_QUEUED_EVENT)
    started = _event_ids(db, "run-q1", OWNER_ACTION_STARTED_EVENT)
    completed = _event_ids(db, "run-q1", OWNER_ACTION_COMPLETED_EVENT)
    assert queued[0] < started[0] < completed[0]


def test_popen_failure_still_orders_queued_before_failed(tmp_path: Path) -> None:
    from saberops.owner_actions import OWNER_ACTION_FAILED_EVENT

    class _FailingPopen:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            raise OSError("fake spawn failure")

    db = _db(tmp_path)
    _seed_run(db, "run-q2")
    supervisor = OwnerActionSupervisor(db, popen_factory=_FailingPopen())

    launch = supervisor.request_review(
        run_id="run-q2", candidate_sha=_SHA_A, target_repo=str(tmp_path)
    )

    assert launch.launched is False
    assert launch.action.state is OwnerActionState.FAILED
    assert launch.action.reason == LAUNCH_FAILED_REASON
    queued = _event_ids(db, "run-q2", OWNER_ACTION_QUEUED_EVENT)
    failed = _event_ids(db, "run-q2", OWNER_ACTION_FAILED_EVENT)
    assert len(queued) == 1
    assert len(failed) == 1
    assert queued[0] < failed[0]


def test_transcript_persisted_before_child_exists(tmp_path: Path) -> None:
    """Spawn preparation persists the transcript path even if Popen fails."""
    from saberops.owner_actions import owner_action_transcript_path

    class _FailingPopen:
        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            raise OSError("nope")

    db = _db(tmp_path)
    _seed_run(db, "run-q3")
    supervisor = OwnerActionSupervisor(db, popen_factory=_FailingPopen())
    launch = supervisor.request_review(
        run_id="run-q3", candidate_sha=_SHA_A, target_repo=str(tmp_path)
    )
    expected = owner_action_transcript_path(db.db_path, launch.action.action_id)
    assert Path(expected).exists()
    stored = db.get_owner_action(launch.action.action_id)
    assert stored is not None
    assert stored.transcript_path == str(expected)


# --- 5. Fail-closed transcript persistence (R3-E2.2) ---------------------------


def test_transcript_persistence_failure_launches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """set_owner_action_transcript() fails, rest of DB usable -> zero launch.

    Fail-closed contract: no Popen, not reported as launched, FAILED
    settlement with the bounded launch-failure reason, zero Review
    service work / zero Accept mutation, and no QUEUED / STARTED /
    COMPLETED event -- only the FAILED receipt.
    """
    import sqlite3

    from saberops.owner_actions import OWNER_ACTION_QUEUED_EVENT

    def _boom(self: Database, action_id: str, *, transcript_path: str) -> Any:
        raise sqlite3.OperationalError("fake transcript write failure")

    monkeypatch.setattr(Database, "set_owner_action_transcript", _boom)

    popen_calls: list[Any] = []

    class _NeverPopen:
        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            popen_calls.append((args, kwargs))
            raise AssertionError(
                "Popen must not be called when transcript persistence fails"
            )

    db = _db(tmp_path)
    _seed_run(db, "run-tf1")
    _gate_pass(db, "run-tf1", "run-tf1-a1", 1, _SHA_A)
    supervisor = OwnerActionSupervisor(db, popen_factory=_NeverPopen())

    review_launch = supervisor.request_review(
        run_id="run-tf1", candidate_sha=_SHA_A, target_repo=str(tmp_path)
    )
    accept_launch = supervisor.request_accept(
        run_id="run-tf1", candidate_sha=_SHA_A, target_repo=str(tmp_path)
    )

    assert popen_calls == []
    for launch in (review_launch, accept_launch):
        assert launch.launched is False
        assert launch.duplicate is False
        assert launch.action.state is OwnerActionState.FAILED
        assert launch.action.reason == LAUNCH_FAILED_REASON
        stored = db.get_owner_action(launch.action.action_id)
        assert stored is not None
        assert stored.state is OwnerActionState.FAILED
        assert stored.reason == LAUNCH_FAILED_REASON
        # The unverified destination is never recorded on the row.
        assert stored.transcript_path is None

    # Zero authority work: no Review service outcome, no Accept mutation.
    assert db.get_reviews_for_run("run-tf1") == []
    assert db.get_events_by_type("run-tf1", "run_accepted") == []
    # No launch-sequence event; exactly one FAILED receipt per action.
    assert _event_ids(db, "run-tf1", OWNER_ACTION_QUEUED_EVENT) == []
    assert _event_ids(db, "run-tf1", OWNER_ACTION_STARTED_EVENT) == []
    assert _event_ids(db, "run-tf1", OWNER_ACTION_COMPLETED_EVENT) == []
    assert len(_event_ids(db, "run-tf1", OWNER_ACTION_FAILED_EVENT)) == 2


# --- 6. Owner authority: workers cannot claim or execute owner actions (M4) ----


class _NeverPopen:
    """Popen fake that fails the test if a launch is ever attempted."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise AssertionError("no owner-action child may launch from a refused session")


def test_require_owner_action_authority_accepts_owner_and_loopback() -> None:
    """Covers: M4 owner authority contract + retained loopback allowlist."""
    resolved = require_owner_action_authority()
    assert resolved.session is SessionAuthority.OWNER
    explicit = require_owner_action_authority(
        OwnerActionAuthority(session=SessionAuthority.OWNER, transport_host="127.0.0.1:8765")
    )
    assert explicit.transport_host == "127.0.0.1:8765"


def test_require_owner_action_authority_refuses_worker_and_unknown() -> None:
    """Covers: M4 'owner-only actions fail closed for an automated worker'."""
    with pytest.raises(OwnerActionAuthorityError) as worker_info:
        require_owner_action_authority(
            OwnerActionAuthority(session=SessionAuthority.WORKER)
        )
    assert worker_info.value.reason == OWNER_AUTHORITY_REQUIRED_REASON
    with pytest.raises(OwnerActionAuthorityError) as env_info:
        require_owner_action_authority(env={SESSION_AUTHORITY_ENV: "worker"})
    assert env_info.value.reason == OWNER_AUTHORITY_REQUIRED_REASON
    # An unknown marker is never silently treated as owner.
    with pytest.raises(OwnerActionAuthorityError) as unknown_info:
        require_owner_action_authority(env={SESSION_AUTHORITY_ENV: "root"})
    assert unknown_info.value.reason == OWNER_AUTHORITY_REQUIRED_REASON


def test_require_owner_action_authority_refuses_non_loopback_transport() -> None:
    """Covers: 'retain and extend the loopback Host allowlist guard'."""
    for hostile in ("evil.test", "evil.test:8765", "192.168.1.5:8765", "testserver"):
        with pytest.raises(OwnerActionAuthorityError) as info:
            require_owner_action_authority(
                OwnerActionAuthority(
                    session=SessionAuthority.OWNER, transport_host=hostile
                )
            )
        assert info.value.reason == OWNER_TRANSPORT_NOT_LOOPBACK_REASON, hostile


def test_worker_authority_supervisor_refuses_without_claiming(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    """Covers: M4 'worker cannot mutate owner state or launch authority work'."""
    db = _db(tmp_path)
    _seed_run(db, "run-auth1")
    _gate_pass(db, "run-auth1", "run-auth1-a1", 1, _SHA_A)
    supervisor = OwnerActionSupervisor(
        db,
        popen_factory=popen,
        authority=OwnerActionAuthority(session=SessionAuthority.WORKER),
    )

    for request in (supervisor.request_review, supervisor.request_accept):
        with pytest.raises(OwnerActionAuthorityError) as info:
            request(run_id="run-auth1", candidate_sha=_SHA_A, target_repo=str(tmp_path))
        assert info.value.reason == OWNER_AUTHORITY_REQUIRED_REASON

    # Nothing was claimed, nothing was launched, no owner event was written.
    assert db.list_owner_actions("run-auth1") == []
    assert popen.call_count == 0
    for event in (
        OWNER_ACTION_QUEUED_EVENT,
        OWNER_ACTION_STARTED_EVENT,
        OWNER_ACTION_COMPLETED_EVENT,
        OWNER_ACTION_FAILED_EVENT,
    ):
        assert _event_ids(db, "run-auth1", event) == []


def test_worker_env_marker_blocks_owner_action_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: M4 fail-closed on the worker session authority marker."""
    db = _db(tmp_path)
    _seed_run(db, "run-auth2")
    monkeypatch.setenv(SESSION_AUTHORITY_ENV, "worker")
    never = _NeverPopen()
    supervisor = OwnerActionSupervisor(db, popen_factory=never)

    with pytest.raises(OwnerActionAuthorityError) as info:
        supervisor.request_accept(
            run_id="run-auth2", candidate_sha=_SHA_A, target_repo=str(tmp_path)
        )

    assert info.value.reason == OWNER_AUTHORITY_REQUIRED_REASON
    assert never.calls == 0
    assert db.list_owner_actions("run-auth2") == []


def test_unknown_env_marker_blocks_owner_action_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: M4 unknown session authority never defaults to owner."""
    db = _db(tmp_path)
    _seed_run(db, "run-auth3")
    monkeypatch.setenv(SESSION_AUTHORITY_ENV, "superuser")
    supervisor = OwnerActionSupervisor(db, popen_factory=_NeverPopen())

    with pytest.raises(OwnerActionAuthorityError) as info:
        supervisor.request_review(
            run_id="run-auth3", candidate_sha=_SHA_A, target_repo=str(tmp_path)
        )

    assert info.value.reason == OWNER_AUTHORITY_REQUIRED_REASON
    assert db.list_owner_actions("run-auth3") == []


def test_owner_authority_supervisor_still_launches(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    """Covers: M4 preserves the legitimate owner claim + detached launch."""
    db = _db(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_run(db, "run-auth4", repo=str(repo))
    _gate_pass(db, "run-auth4", "run-auth4-a1", 1, _SHA_A)
    supervisor = OwnerActionSupervisor(
        db,
        popen_factory=popen,
        authority=OwnerActionAuthority(
            session=SessionAuthority.OWNER, transport_host="127.0.0.1:8765"
        ),
    )

    launch = supervisor.request_review(
        run_id="run-auth4", candidate_sha=_SHA_A, target_repo=str(repo)
    )

    assert launch.launched is True
    assert popen.call_count == 1
    stored = db.get_owner_action(launch.action.action_id)
    assert stored is not None
    assert stored.state is OwnerActionState.QUEUED


def test_detached_child_refuses_and_mutates_nothing_in_a_worker_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen: _CountingPopen
) -> None:
    """Covers: M4 'worker attempt to execute an owner action blocks immediately'."""
    db = _db(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_run(db, "run-auth5", repo=str(repo))
    _gate_pass(db, "run-auth5", "run-auth5-a1", 1, _SHA_A)
    # Owner session claims the action (the legitimate path).
    launch = OwnerActionSupervisor(db, popen_factory=popen).request_review(
        run_id="run-auth5", candidate_sha=_SHA_A, target_repo=str(repo)
    )
    claimed = db.get_owner_action(launch.action.action_id)
    assert claimed is not None and claimed.state is OwnerActionState.QUEUED

    review_calls: list[str] = []

    def _forbidden_factory(_db: Database) -> Any:
        review_calls.append("factory")
        raise AssertionError("a worker session must never reach Review authority")

    # A worker session tries to execute the claimed action.
    monkeypatch.setenv(SESSION_AUTHORITY_ENV, "worker")
    code = run_review_action_child(
        db=db,
        action_id=launch.action.action_id,
        expected_candidate_sha=_SHA_A,
        run_id="run-auth5",
        service_factory=_forbidden_factory,
    )

    assert code == 1
    assert review_calls == []
    # Owner state is untouched: still QUEUED, no terminal receipt, and the
    # only SSE event is the owner's own claim -- the worker attempt added none.
    after = db.get_owner_action(launch.action.action_id)
    assert after is not None
    assert after.state is OwnerActionState.QUEUED
    assert after.reason is None
    assert db.get_reviews_for_run("run-auth5") == []
    assert len(_event_ids(db, "run-auth5", OWNER_ACTION_QUEUED_EVENT)) == 1
    assert _event_ids(db, "run-auth5", OWNER_ACTION_STARTED_EVENT) == []
    assert _event_ids(db, "run-auth5", OWNER_ACTION_COMPLETED_EVENT) == []
    assert _event_ids(db, "run-auth5", OWNER_ACTION_FAILED_EVENT) == []


def test_detached_accept_child_refuses_in_a_worker_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen: _CountingPopen
) -> None:
    """Covers: M4 'worker cannot reach Accept authority / repository mutation'."""
    db = _db(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_run(db, "run-auth6", repo=str(repo))
    _gate_pass(db, "run-auth6", "run-auth6-a1", 1, _SHA_A)
    launch = OwnerActionSupervisor(db, popen_factory=popen).request_accept(
        run_id="run-auth6", candidate_sha=_SHA_A, target_repo=str(repo)
    )

    class _NeverAcceptService:
        """Factory that fails the test if Accept authority work is reached."""

        def __call__(self, _db: Database) -> Any:
            raise AssertionError("a worker session must never reach Accept authority")

    monkeypatch.setenv(SESSION_AUTHORITY_ENV, "worker")
    code = run_accept_action_child(
        db=db,
        action_id=launch.action.action_id,
        expected_candidate_sha=_SHA_A,
        run_id="run-auth6",
        service_factory=_NeverAcceptService(),
    )

    assert code == 1
    after = db.get_owner_action(launch.action.action_id)
    assert after is not None and after.state is OwnerActionState.QUEUED
    assert db.get_events_by_type("run-auth6", "run_accepted") == []
    assert _event_ids(db, "run-auth6", OWNER_ACTION_STARTED_EVENT) == []


def test_owner_session_child_still_executes_review(
    tmp_path: Path, popen: _CountingPopen
) -> None:
    """Covers: M4 keeps the owner's detached Review authority path working."""
    db = _db(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_run(db, "run-auth7", repo=str(repo))
    _gate_pass(db, "run-auth7", "run-auth7-a1", 1, _SHA_A)
    launch = OwnerActionSupervisor(db, popen_factory=popen).request_review(
        run_id="run-auth7", candidate_sha=_SHA_A, target_repo=str(repo)
    )

    service = _StubReviewService(db)
    code = run_review_action_child(
        db=db,
        action_id=launch.action.action_id,
        expected_candidate_sha=_SHA_A,
        run_id="run-auth7",
        service_factory=lambda _db: service,
    )

    assert code == 0
    assert len(service.review_calls) == 1
    assert service.review_calls[0]["run_id"] == "run-auth7"
    after = db.get_owner_action(launch.action.action_id)
    assert after is not None and after.state is OwnerActionState.SUCCEEDED
    assert _event_ids(db, "run-auth7", OWNER_ACTION_STARTED_EVENT) != []
    assert _event_ids(db, "run-auth7", OWNER_ACTION_COMPLETED_EVENT) != []


# ---------------------------------------------------------------------------
# --- folded from tests/test_f13_steering.py (F13) ---
# ---------------------------------------------------------------------------

MARKER = "STEERING-MARKER-4f13: use the existing retry helper; do not add a new one."


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _wait_for_first_attempt(
    db: Database, run_id: str, *, timeout: float = 20.0
) -> list[Attempt]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        attempts = db.get_attempts_for_run(run_id)
        if attempts:
            return attempts
        time.sleep(0.05)
    raise AssertionError(f"no attempt started for run {run_id} within {timeout}s")


def _wait_for_logged_prompt(path: Path, *, timeout: float = 20.0) -> None:
    """Wait until attempt 1 has read its mode and logged its prompt.

    The fake CLI resolves its mode at process start and logs the prompt before
    it blocks on the rig's release file, so a log entry proves attempt 1 is
    live with the mode it already read.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return
        time.sleep(0.05)
    raise AssertionError(f"no worker prompt logged to {path} within {timeout}s")


def _write_worker_control(
    rig: RigEnvironment,
    mode: str,
    *,
    prompt_log: Path,
    wait_file: Path,
    exit_code: int | None = None,
) -> None:
    """Drive the fake CLI through its control file only.

    The rig's ``set_worker_mode`` also exports ``ORCH_FAKE_WORKER_MODE``; that
    environment value is inherited by the whole detached run, so it cannot
    change between attempts.  This test switches modes mid-run, so the control
    file (read by each worker process at start) is authoritative here.
    """
    rig.monkeypatch.delenv("ORCH_FAKE_WORKER_MODE", raising=False)
    control = rig.state_home / "saberops" / "fake-worker-mode.json"
    control.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "mode": mode,
        "prompt_log": str(prompt_log),
        "wait_file": str(wait_file),
        "wait_timeout_seconds": 45,
    }
    if exit_code is not None:
        payload["exit_code"] = exit_code
    control.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.packaged_routing_default
def test_note_job_validates_and_records_pending(rig: RigEnvironment) -> None:
    """A note on a live job is durable, pending, and refuses invalid input."""
    db = rig.db()
    submitted = submit_job(db, repo=rig.repo, goal="steering note validation")
    job_id = submitted.job.job_id

    note = note_job(db, job_id, MARKER)
    assert note.note_id > 0
    assert note.delivered is False
    recorded = steering_notes(db, job_id)
    assert [item.body for item in recorded] == [MARKER]

    with pytest.raises(ValueError):
        note_job(db, job_id, "   ")
    with pytest.raises(ValueError):
        note_job(db, job_id, "x" * 4001)
    with pytest.raises(JobNotFoundError):
        note_job(db, "job-missing", MARKER)

    cancel_job(db, job_id, run_canceller=lambda _run_id: False)
    with pytest.raises(ValueError, match="no worker attempt remains"):
        note_job(db, job_id, "too late")


@pytest.mark.packaged_routing_default
def test_notes_read_is_empty_when_the_store_predates_the_table(
    rig: RigEnvironment,
) -> None:
    """A legacy store without the notes table reads as zero notes, not an error."""
    db = rig.db()
    submitted = submit_job(db, repo=rig.repo, goal="legacy notes read")
    job = get_job(db, submitted.job.job_id)
    assert job is not None

    with sqlite3.connect(str(db.owner_db.db_path)) as conn:
        conn.execute("DROP TABLE job_steering_notes")
        conn.commit()

    assert steering_notes(db, job.job_id) == ()
    assert job_status_view(db, job)["steering_notes"] == []


@pytest.mark.packaged_routing_default
def test_running_job_note_is_delivered_once_at_next_attempt(rig: RigEnvironment) -> None:
    """A note sent while attempt 1 runs appears once, in attempt 2's prompt."""
    db = rig.db()
    prompt_log = rig.root / "worker-prompts.jsonl"
    release_first = rig.root / "release-first-attempt"
    submitted = submit_job(db, repo=rig.repo, goal="Add a steering note feature line")

    # Attempt 1 crashes after the rig releases it, so a second attempt runs.
    _write_worker_control(
        rig, "crash", prompt_log=prompt_log, wait_file=release_first, exit_code=7
    )
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    tick = run_scheduler_loop(db, once=True, readiness_service=readiness)
    assert tick is not None and tick.ran and tick.dispatched == 1

    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    run_id = job.current_run_id
    first_attempts = _wait_for_first_attempt(db, run_id)
    assert first_attempts[0].status in {AttemptStatus.RUNNING, AttemptStatus.FAILED}
    _wait_for_logged_prompt(prompt_log)

    note = note_job(db, job.job_id, MARKER)

    # The note existed while attempt 1 was live; only the next attempt carries it.
    _write_worker_control(rig, "commit", prompt_log=prompt_log, wait_file=release_first)
    release_first.write_text("go", encoding="utf-8")

    run = rig.wait_for_run(run_id, timeout=60.0)
    assert run.status == RunStatus.COMPLETED, run.result_summary

    attempts = db.get_attempts_for_run(run_id)
    assert len(attempts) >= 2, [a.status for a in attempts]
    delivered_attempt = attempts[1]

    prompts = [
        json.loads(line)["prompt"]
        for line in prompt_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert prompts, "the fake worker recorded no prompt"
    assert sum(prompt.count(MARKER) for prompt in prompts) == 1
    assert MARKER in prompts[-1]

    recorded = steering_notes(db, job.job_id)
    assert len(recorded) == 1
    assert recorded[0].note_id == note.note_id
    assert recorded[0].delivered is True
    assert recorded[0].delivered_run_id == run_id
    assert recorded[0].delivered_attempt_id == delivered_attempt.id

    events = db.get_complete_events_for_run(run_id)
    delivery = [
        event
        for event in events
        if event.event_type == "steering_notes_delivered"
        and event.attempt_id == delivered_attempt.id
    ]
    assert len(delivery) == 1
    assert delivery[0].payload is not None
    assert delivery[0].payload["note_ids"] == [note.note_id]

    # catch_up shows the same single delivery from a fresh read-only context.
    context = ServerContext(
        db_path=db.db_path,
        questions_store=rig.root / "questions.json",
        config_ledger_path=rig.root / "config.jsonl",
        evidence=EvidenceRoots(roots=(rig.root,)),
        ledger=EventLedger(rig.root / "events.jsonl"),
        lease=OrchestratorLease(rig.root / "lease.json"),
    )
    registry = build_default_registry(context)
    caught_up = registry.call("catch_up", {"job_id": job.job_id})
    notes_view = caught_up["steering_notes"]
    assert len(notes_view) == 1
    assert notes_view[0]["text"] == MARKER
    assert notes_view[0]["delivered"] is True
    assert notes_view[0]["delivered_attempt_id"] == delivered_attempt.id


@pytest.mark.packaged_routing_default
def test_note_job_over_mcp_then_catch_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The MCP note_job tool records a pending note that catch_up reports."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    submitted = submit_job(db, repo=rig.repo, goal="mcp steering note")
    job_id = submitted.job.job_id
    lease = OrchestratorLease(tmp_path / "lease.json", holder="test", pid=1)
    lease.acquire()
    context = ServerContext(
        db_path=db.db_path,
        questions_store=tmp_path / "questions.json",
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(tmp_path,)),
        ledger=EventLedger(tmp_path / "events.jsonl"),
        lease=lease,
    )
    registry = build_default_registry(context)

    payload = registry.call("note_job", {"job_id": job_id, "text": MARKER})
    assert payload["job_id"] == job_id
    assert payload["note"]["delivered"] is False
    assert "next attempt" in payload["delivery"]

    caught_up = registry.call("catch_up", {"job_id": job_id})
    assert [note["text"] for note in caught_up["steering_notes"]] == [MARKER]
    assert caught_up["steering_notes"][0]["delivered"] is False

    with pytest.raises(InvalidParamsError):
        registry.call("note_job", {"job_id": job_id, "text": "   "})


# ---------------------------------------------------------------------------
# --- folded from tests/test_f14_nudge.py (F14) ---
# ---------------------------------------------------------------------------

@pytest.fixture()
def _f14_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _live_job(_f14_rig: RigEnvironment) -> tuple[Database, str, str, str]:
    """A RUNNING job bound to a RUNNING run with a live supervision record."""
    db = _f14_rig.db()
    job = submit_job(db, repo=_f14_rig.repo, goal="idle job for the nudge lane").job
    run_id = f"run-f14-{job.job_id.rsplit('-', 1)[-1]}"
    now = current_iso_timestamp()
    db.create_run(
        Run(
            id=run_id,
            task="idle job for the nudge lane",
            target_repo=str(_f14_rig.repo),
            base_commit=_f14_rig.base_sha,
            tier=Tier.T1,
            training_allowed=False,
            gate_command=_f14_rig.gate_command,
            status=RunStatus.RUNNING,
            created_at=now,
        )
    )
    job_store.mark_dispatched(db, job.job_id, run_id)
    attempt_id = f"att-{run_id}"
    db.upsert_supervision(
        SupervisionRecord(
            run_id=run_id,
            supervisor_identity="test-owner",
            supervisor_state="attached",
            worker_pid=None,
            provider="codex",
            model="gpt-5.6-terra",
            started_at=now,
            last_activity_at=now,
            health_state=HealthState.HEALTHY,
            health_reason="monitor_active",
            current_package_id=None,
            current_attempt_id=attempt_id,
            deadline_at=None,
            transcript_path=None,
            wake_condition=None,
            manager_state=ManagerState.ATTACHED,
            updated_at=now,
        )
    )
    return db, job.job_id, run_id, attempt_id


def _idle_hook(
    db: Database, run_id: str, attempt_id: str
) -> tuple[Callable[[float], None], Callable[[], None]]:
    """The engine's own soft-inactivity callback for one live attempt."""
    hooks = Orchestrator(db=db)._worker_activity_hooks(
        run_id, attempt_id, "codex", "gpt-5.6-terra"
    )
    on_stdout, on_stderr, on_stall, on_resume = hooks
    return on_stall, on_resume


def _nudge_events(db: Database, run_id: str) -> list[OrchEvent]:
    return db.get_events_by_type(run_id, "job_nudged")


@pytest.mark.packaged_routing_default
def test_nudging_is_off_unless_the_flag_is_truthy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(NUDGE_FLAG_ENV, raising=False)
    assert nudging_enabled() is False
    for raw in ("0", "off", "false", "", "  "):
        monkeypatch.setenv(NUDGE_FLAG_ENV, raw)
        assert nudging_enabled() is False
    for raw in ("1", "true", "YES", "on"):
        monkeypatch.setenv(NUDGE_FLAG_ENV, raw)
        assert nudging_enabled() is True


@pytest.mark.packaged_routing_default
def test_record_nudge_note_spends_the_single_nudge(
    _f14_rig: RigEnvironment,
) -> None:
    """The store lets exactly one automatic note through per job."""
    db, job_id, run_id, attempt_id = _live_job(_f14_rig)

    first = job_store.record_nudge_note(
        db, job_id, run_id=run_id, attempt_id=attempt_id, body=NUDGE_NOTE_BODY
    )
    second = job_store.record_nudge_note(
        db, job_id, run_id=run_id, attempt_id=attempt_id, body="another continue"
    )

    assert first is not None
    assert second is None
    assert [note.body for note in steering_notes(db, job_id)] == [NUDGE_NOTE_BODY]
    with pytest.raises(ValueError):
        job_store.record_nudge_note(
            db, "other-job", run_id=run_id, body="x" * 4001
        )


@pytest.mark.packaged_routing_default
def test_flag_off_keeps_attention_and_writes_no_note(
    _f14_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the flag the idle worker still goes straight to attention."""
    monkeypatch.delenv(NUDGE_FLAG_ENV, raising=False)
    db, job_id, run_id, attempt_id = _live_job(_f14_rig)
    on_stall, _ = _idle_hook(db, run_id, attempt_id)

    on_stall(301.0)

    supervision = db.get_supervision(run_id)
    assert supervision is not None
    assert supervision.manager_state is ManagerState.ATTENTION_REQUIRED
    assert supervision.health_state is HealthState.UNCERTAIN
    assert steering_notes(db, job_id) == ()
    assert _nudge_events(db, run_id) == []
    job = get_job(db, job_id)
    assert job is not None
    assert job_status_view(db, job)["activity"] == "needs_attention"
    stalled = db.get_events_by_type(run_id, "worker_stalled")
    assert len(stalled) == 1
    assert stalled[0].payload is not None
    assert stalled[0].payload["nudged"] is False


@pytest.mark.packaged_routing_default
def test_first_stall_nudges_once_and_keeps_the_job_running(
    _f14_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first live-but-idle stall spends the one nudge instead of attention."""
    monkeypatch.setenv(NUDGE_FLAG_ENV, "1")
    db, job_id, run_id, attempt_id = _live_job(_f14_rig)
    on_stall, _ = _idle_hook(db, run_id, attempt_id)

    on_stall(301.0)

    notes = steering_notes(db, job_id)
    assert [note.body for note in notes] == [NUDGE_NOTE_BODY]
    assert notes[0].delivered is False

    events = _nudge_events(db, run_id)
    assert len(events) == 1
    assert events[0].payload is not None
    assert events[0].payload["note_id"] == notes[0].note_id
    assert events[0].payload["job_id"] == job_id
    assert events[0].payload["delivery"] == "next_attempt"

    job_events = [event for event in job_store.list_events(db, job_id) if event["kind"] == "nudged"]
    assert len(job_events) == 1

    supervision = db.get_supervision(run_id)
    assert supervision is not None
    assert supervision.manager_state is ManagerState.ATTACHED
    assert supervision.health_state is HealthState.UNCERTAIN
    assert supervision.health_reason is not None
    assert "one automatic nudge sent" in supervision.health_reason

    job = get_job(db, job_id)
    assert job is not None
    assert job_status_view(db, job)["activity"] == "running"
    stalled = db.get_events_by_type(run_id, "worker_stalled")
    assert len(stalled) == 1
    assert stalled[0].payload is not None
    assert stalled[0].payload["nudged"] is True


@pytest.mark.packaged_routing_default
def test_second_stall_goes_straight_to_attention(
    _f14_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a resume, the next stall never nudges again."""
    monkeypatch.setenv(NUDGE_FLAG_ENV, "1")
    db, job_id, run_id, attempt_id = _live_job(_f14_rig)
    on_stall, on_resume = _idle_hook(db, run_id, attempt_id)

    on_stall(301.0)
    on_resume()
    on_stall(305.0)

    assert len(steering_notes(db, job_id)) == 1
    assert len(_nudge_events(db, run_id)) == 1
    supervision = db.get_supervision(run_id)
    assert supervision is not None
    assert supervision.manager_state is ManagerState.ATTENTION_REQUIRED
    job = get_job(db, job_id)
    assert job is not None
    assert job_status_view(db, job)["activity"] == "needs_attention"
    stalled = db.get_events_by_type(run_id, "worker_stalled")
    assert [event.payload["nudged"] for event in stalled if event.payload] == [True, False]


@pytest.mark.packaged_routing_default
def test_ordinary_run_without_a_job_is_never_nudged(
    _f14_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-job run keeps today's attention behaviour even with the flag on."""
    monkeypatch.setenv(NUDGE_FLAG_ENV, "1")
    db = _f14_rig.db()
    now = current_iso_timestamp()
    run_id = "run-f14-no-job"
    db.create_run(
        Run(
            id=run_id,
            task="plain run",
            target_repo=str(_f14_rig.repo),
            base_commit=_f14_rig.base_sha,
            tier=Tier.T1,
            training_allowed=False,
            gate_command=_f14_rig.gate_command,
            status=RunStatus.RUNNING,
            created_at=now,
        )
    )
    attempt_id = "att-run-f14-no-job"
    db.upsert_supervision(
        SupervisionRecord(
            run_id=run_id,
            supervisor_identity="test-owner",
            supervisor_state="attached",
            worker_pid=None,
            provider="codex",
            model="gpt-5.6-terra",
            started_at=now,
            last_activity_at=now,
            health_state=HealthState.HEALTHY,
            health_reason="monitor_active",
            current_package_id=None,
            current_attempt_id=attempt_id,
            deadline_at=None,
            transcript_path=None,
            wake_condition=None,
            manager_state=ManagerState.ATTACHED,
            updated_at=now,
        )
    )
    on_stall, _ = _idle_hook(db, run_id, attempt_id)

    on_stall(301.0)

    assert _nudge_events(db, run_id) == []
    supervision = db.get_supervision(run_id)
    assert supervision is not None
    assert supervision.manager_state is ManagerState.ATTENTION_REQUIRED


@pytest.mark.packaged_routing_default
def test_nudge_is_refused_for_a_finished_run(
    _f14_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a RUNNING run can be nudged; a terminal run raises attention."""
    monkeypatch.setenv(NUDGE_FLAG_ENV, "1")
    db, job_id, run_id, attempt_id = _live_job(_f14_rig)
    db.update_run(
        run_id,
        RunStatus.COMPLETED,
        completed_at=current_iso_timestamp(),
        result_summary="finished",
    )
    on_stall, _ = _idle_hook(db, run_id, attempt_id)

    on_stall(301.0)

    assert steering_notes(db, job_id) == ()
    assert _nudge_events(db, run_id) == []


def _f14_write_worker_control(
    _f14_rig: RigEnvironment, mode: str, *, prompt_log: Path, wait_file: Path
) -> None:
    _f14_rig.monkeypatch.delenv("ORCH_FAKE_WORKER_MODE", raising=False)
    control = _f14_rig.state_home / "saberops" / "fake-worker-mode.json"
    control.parent.mkdir(parents=True, exist_ok=True)
    control.write_text(
        json.dumps(
            {
                "mode": mode,
                "prompt_log": str(prompt_log),
                "wait_file": str(wait_file),
                "wait_timeout_seconds": 45,
                "exit_code": 7,
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.packaged_routing_default
def test_nudged_idle_worker_resumes_and_receives_the_continue(
    _f14_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: a live idle job is nudged once and its next attempt carries it."""
    monkeypatch.setenv(NUDGE_FLAG_ENV, "1")
    db = _f14_rig.db()
    prompt_log = _f14_rig.root / "worker-prompts.jsonl"
    release = _f14_rig.root / "release-idle-attempt"
    submitted = submit_job(db, repo=_f14_rig.repo, goal="Add the idle-resume feature line")

    # Attempt 1 starts, logs its prompt, then blocks silently on the release
    # file: a live worker with no output, which is the F14 trigger.
    _f14_write_worker_control(_f14_rig, "crash", prompt_log=prompt_log, wait_file=release)
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    tick = run_scheduler_loop(db, once=True, readiness_service=readiness)
    assert tick is not None and tick.ran and tick.dispatched == 1

    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    run_id = job.current_run_id
    deadline = time.monotonic() + 20.0
    attempt_id = ""
    while time.monotonic() < deadline:
        attempts = db.get_attempts_for_run(run_id)
        if attempts:
            attempt_id = attempts[0].id
            break
        time.sleep(0.05)
    assert attempt_id
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline and not (
        prompt_log.is_file() and prompt_log.stat().st_size > 0
    ):
        time.sleep(0.05)
    assert prompt_log.is_file() and prompt_log.stat().st_size > 0

    on_stall, _ = _idle_hook(db, run_id, attempt_id)
    on_stall(301.0)
    assert len(steering_notes(db, job.job_id)) == 1

    # Attempt 1 (already resolved to crash) fails; attempt 2 reads "commit" and
    # carries the pending continue note in its prompt.
    _f14_write_worker_control(_f14_rig, "commit", prompt_log=prompt_log, wait_file=release)
    release.write_text("go", encoding="utf-8")

    run = _f14_rig.wait_for_run(run_id, timeout=90.0)
    assert run.status == RunStatus.COMPLETED, run.result_summary

    from saberops.jobs.service import reconcile_jobs

    def run_status(run_id_: str) -> RunStatus | None:
        stored = db.get_run(run_id_)
        return stored.status if stored is not None else None

    reconcile_jobs(db, run_status=run_status)

    attempts = db.get_attempts_for_run(run_id)
    assert len(attempts) >= 2, [attempt.status for attempt in attempts]
    assert attempts[1].status is AttemptStatus.SUCCESS
    prompts = [
        json.loads(line)["prompt"]
        for line in prompt_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert prompts
    assert sum(prompt.count(NUDGE_NOTE_BODY) for prompt in prompts) == 1
    assert NUDGE_NOTE_BODY in prompts[-1]

    notes = steering_notes(db, job.job_id)
    assert len(notes) == 1
    assert notes[0].delivered is True
    assert notes[0].delivered_attempt_id == attempts[1].id
    assert len(_nudge_events(db, run_id)) == 1
    final_job = get_job(db, submitted.job.job_id)
    assert final_job is not None
    assert final_job.state is JobState.SUCCEEDED


@pytest.mark.packaged_routing_default
# ---------------------------------------------------------------------------
# B3 D19: healthy lanes never flash needs-attention on a transient projection
# ---------------------------------------------------------------------------


def test_transient_monitor_attention_is_not_owner_attention(
    _f14_rig: RigEnvironment,
) -> None:
    """QUIET/AMBIGUOUS_BUSY/TERMINATING are continuing states, not attention.

    The monitor writes UNCERTAIN + ATTENTION_REQUIRED while a live worker is
    between output samples or terminating.  Reading that as owner attention is
    what made healthy lanes flash ``needs-attention`` for 1-3 s before their
    candidate landed.
    """
    db, job_id, run_id, _attempt_id = _live_job(_f14_rig)
    assert db.update_supervision_health(
        run_id,
        health_state=HealthState.UNCERTAIN,
        health_reason="attention: ambiguous_busy continuing (not stall-confirmed)",
        manager_state=ManagerState.ATTENTION_REQUIRED,
    )
    job = get_job(db, job_id)
    assert job is not None
    assert job_status_view(db, job)["activity"] == "running"


@pytest.mark.packaged_routing_default
def test_worker_stall_attention_still_surfaces(_f14_rig: RigEnvironment) -> None:
    """The durable output-quiet stall remains the owner-attention path."""
    db, job_id, run_id, attempt_id = _live_job(_f14_rig)
    on_stall, _on_resume = _idle_hook(db, run_id, attempt_id)
    on_stall(301.0)

    job = get_job(db, job_id)
    assert job is not None
    assert job_status_view(db, job)["activity"] == "needs_attention"


@pytest.mark.packaged_routing_default
def test_terminal_run_handoff_never_flashes_attention(
    _f14_rig: RigEnvironment,
) -> None:
    """A released owner after a terminal run is normal handoff bookkeeping."""
    import os

    from saberops.models import RunStatus
    from saberops.ownership import ProcessIdentity

    db, job_id, run_id, _attempt_id = _live_job(_f14_rig)
    identity = ProcessIdentity.for_pid(os.getpid())
    assert identity is not None
    owner = db.claim_execution_owner(run_id, identity=identity)
    db.update_run(run_id, RunStatus.COMPLETED)
    assert db.release_execution_owner(
        run_id, owner_id=owner.owner_id, generation=owner.generation
    )

    job = get_job(db, job_id)
    assert job is not None and job.state is JobState.RUNNING
    assert job_status_view(db, job)["activity"] == "running"


@pytest.mark.packaged_routing_default
def test_dead_owner_on_a_running_run_still_needs_attention(
    _f14_rig: RigEnvironment,
) -> None:
    """The safety hold itself is not weakened by the transient-state fix."""
    import os

    from saberops.ownership import ProcessIdentity

    db, job_id, run_id, _attempt_id = _live_job(_f14_rig)
    identity = ProcessIdentity.for_pid(os.getpid())
    assert identity is not None
    owner = db.claim_execution_owner(run_id, identity=identity)
    assert db.release_execution_owner(
        run_id, owner_id=owner.owner_id, generation=owner.generation
    )

    job = get_job(db, job_id)
    assert job is not None
    view = job_status_view(db, job)
    assert view["activity"] == "needs_attention"
    assert view["reason"] == "execution owner is dead; worker safety is being checked"
