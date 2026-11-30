"""R3-C: durable owner Reject decision regressions.

Builds every scenario with real Database APIs, the real
``project_candidate_state`` / ``reject_current_candidate`` seams, the
real AcceptEngine, and the real Web app -- never mocks of the seams
themselves.  Covers the required regressions A-K:

A. READY candidate -> Reject (one canonical event, exact SHA,
   REJECTED, survives DB close/reopen).
B. REVIEWED candidate -> Reject (review stays durable, rejection wins
   precedence).
C. Candidate scoping (rejecting A never rejects later candidate B).
D. Foreign/malformed rejection evidence never rejects the current
   candidate.
E. No gate proof -> Reject blocked, no event written.
F. Already accepted -> Reject blocked, no event, stays ACCEPTED.
G. Idempotency (exactly one event, both calls truthful).
H. Acceptance after rejection (eligibility blocker, accept_run refused
   before mutation, HEAD unchanged, no run_accepted event).
I. Diff preservation (same R3-B base->candidate diff after rejection).
J. Web parity (confirmation, POST, REJECTED display, Accept/Review
   blocked, Retry available, diff inspectable).
K. Read-only (lifecycle/action/page reads add no rejection event).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

from saberops.accept import AcceptEngine, AcceptPrecondition
from saberops.candidate_lifecycle import (
    REJECTION_EVENT_TYPE,
    can_reject_candidate,
    find_matching_rejection_event,
    identical_rejected_candidate,
    project_candidate_state,
)
from saberops.capacity.loop import run_scheduler_loop
from saberops.cli import main
from saberops.db import Database
from saberops.jobs import store
from saberops.jobs.models import (
    Job,
    JobRequirements,
    JobRole,
    JobState,
    Priority,
    WaitingReason,
)
from saberops.jobs.service import (
    get_job,
    job_status_view,
    note_job,
    owner_action_view,
    steering_notes,
    submit_job,
)
from saberops.mcp.errors import ToolError
from saberops.mcp.evidence import EvidenceRoots
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.ledger import EventLedger
from saberops.mcp.tools import ServerContext, build_default_registry
from saberops.model_access.readiness_service import ReadinessService
from saberops.models import (
    Attempt,
    AttemptStatus,
    CandidateState,
    CheckResult,
    DispatchEvidence,
    DispatchReason,
    DispatchRole,
    DispatchStage,
    OrchEvent,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
    Tier,
)
from saberops.paths import owner_state_dir
from saberops.plan_runner import lane_touches_for_run, submit_plan_file
from saberops.review_carry import candidate_patch_id
from saberops.service import OrchestratorService

_CREATED = "2026-09-24T10:00:00+00:00"


def _sha(tag: str) -> str:
    """Deterministic 40-hex candidate SHA for ``tag``."""
    return hashlib.sha1(tag.encode("utf-8")).hexdigest()


def _db(path: Path) -> Database:
    return Database(path / "orch.db")


def _seed_run(
    db: Database, run_id: str, base: str, repo: str = "/tmp/r3c-target"
) -> None:
    db.create_run(
        Run(
            id=run_id,
            task="r3c reject probe",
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


def _gate_pass(
    db: Database, run_id: str, attempt_id: str, num: int, sha: str, base: str
) -> None:
    """Record a gate-passed (SUCCESS + passed check) candidate attempt."""
    db.create_attempt(
        Attempt(
            id=attempt_id,
            run_id=run_id,
            attempt_number=num,
            provider="opencode",
            model="test-model",
            worktree_path="/tmp/r3c-wt",
            branch_name="r3c-candidate",
            status=AttemptStatus.SUCCESS,
            commit_sha=sha,
            created_at=_CREATED,
            base_sha=base,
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


def _review_dispatch(db: Database, run_id: str, assoc: str, sha: str | None) -> None:
    db.create_dispatch_evidence(
        DispatchEvidence(
            id=f"dispatch-{assoc}",
            run_id=run_id,
            association_id=assoc,
            stage=DispatchStage.REVIEW,
            role=DispatchRole.CHECK,
            tier=Tier.T1,
            dispatch_reason=DispatchReason.INDEPENDENT_REVIEW,
            requested_provider="opencode",
            requested_model="reviewer",
            candidate_sha=sha,
            started_at=_CREATED,
        )
    )


def _review(db: Database, run_id: str, review_id: str, verdict: ReviewVerdict) -> None:
    db.create_review(
        ReviewResult(
            id=review_id,
            run_id=run_id,
            provider="opencode",
            model="reviewer",
            verdict=verdict,
            summary=f"{verdict.value} summary",
            details="details",
            created_at=_CREATED,
        )
    )


def _accept(db: Database, run_id: str, sha: str) -> None:
    """Record valid authoritative AcceptEngine-shaped acceptance evidence."""
    db.record_event(
        run_id,
        "run_accepted",
        payload={
            "candidate_sha": sha,
            "final_branch": "main",
            "gate_command": "true",
            "provenance": {
                "candidate_sha": sha,
                "run_id": run_id,
                "attempt_id": "probe",
                "attempt_number": 1,
            },
        },
    )


def _rejections(db: Database, run_id: str) -> list[OrchEvent]:
    return list(db.get_events_by_type(run_id, REJECTION_EVENT_TYPE))


def _rejection_blocker(
    checks: tuple[AcceptPrecondition, ...],
) -> AcceptPrecondition | None:
    """Return the canonical rejection blocker check, if present."""
    return next(
        (check for check in checks if check.key == "candidate_not_rejected"),
        None,
    )


def _git_repo(path: Path) -> tuple[str, str, str]:
    """Create a real repo with base -> candidate commits.

    Returns ``(repo_path, base_sha, candidate_sha)`` with HEAD left at
    the base commit so the acceptance contract still holds.
    """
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
    _git("config", "user.email", "r3c@test")
    _git("config", "user.name", "r3c")
    (repo / "feature.txt").write_text("base\n")
    _git("add", ".")
    _git("commit", "-qm", "base")
    base = _git("rev-parse", "HEAD")
    (repo / "feature.txt").write_text("candidate\n")
    _git("add", ".")
    _git("commit", "-qm", "candidate")
    candidate = _git("rev-parse", "HEAD")
    _git("branch", "-f", "r3c-candidate", candidate)
    _git("checkout", "-q", base)
    return str(repo), base, candidate


def _commit_feature_change(path: Path, base: str, text: str, message: str) -> str:
    """Commit ``text`` into ``feature.txt`` on top of ``base``; return the new SHA.

    A different message produces a different commit SHA for the same change,
    which is how the patch-id identity rule (N19, ADR-0124) is exercised.
    """

    def _git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    _git("checkout", "-q", base)
    (path / "feature.txt").write_text(text, encoding="utf-8")
    _git("add", ".")
    _git(
        "-c", "user.email=r3c@test", "-c", "user.name=r3c", "commit", "-qm", message
    )
    return _git("rev-parse", "HEAD")


def _identity_job(job_id: str, repo: str, base: str) -> Job:
    return Job(
        job_id=job_id,
        idempotency_key=None,
        caller_id="owner",
        repo=repo,
        base_ref="HEAD",
        base_sha=base,
        goal="n19 identity probe",
        acceptance=None,
        requirements=JobRequirements(role=JobRole.BUILD),
        priority=Priority.NORMAL,
        state=JobState.QUEUED,
        waiting_reason=WaitingReason.NEW,
        preemptions=0,
        created_at=_CREATED,
        updated_at=_CREATED,
        request_digest="digest-" + job_id,
    )


def _seed_eligible(
    db: Database, run_id: str, repo: str, base: str, candidate: str
) -> None:
    """Seed a run whose candidate is fully accept-eligible pre-rejection."""
    db.create_run(
        Run(
            id=run_id,
            task="r3c eligible probe",
            target_repo=repo,
            base_commit=base,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.COMPLETED,
            created_at=_CREATED,
            completed_at=_CREATED,
            config_json=json.dumps(
                {"review_enabled": False, "review_disabled": True}
            ),
        )
    )
    db.create_attempt(
        Attempt(
            id=f"{run_id}-a1",
            run_id=run_id,
            attempt_number=1,
            provider="opencode",
            model="test-model",
            worktree_path="/tmp/r3c-wt",
            branch_name="r3c-no-such-ref",
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate,
            created_at=_CREATED,
            base_sha=base,
        )
    )
    db.create_check(
        CheckResult(
            id=f"check-{run_id}-a1",
            attempt_id=f"{run_id}-a1",
            gate_command="true",
            exit_code=0,
            stdout="ok",
            stderr="",
            passed=True,
            created_at=_CREATED,
        )
    )


def test_a_ready_candidate_reject(tmp_path: Path) -> None:
    db = _db(tmp_path)
    base = _sha("base-r3c-a")
    candidate = _sha("candidate-r3c-a")
    _seed_run(db, "run-a", base)
    _gate_pass(db, "run-a", "run-a-a1", 1, candidate, base)
    before = project_candidate_state(db, "run-a")
    assert before.state is CandidateState.READY

    service = OrchestratorService(db=db)
    result = service.reject_candidate("run-a")
    assert result.candidate_sha == candidate
    assert result.state is CandidateState.REJECTED
    assert result.reason == "owner_rejected_matching_candidate"
    assert any(
        part.startswith(f"event:{REJECTION_EVENT_TYPE}#") for part in result.evidence
    )

    events = _rejections(db, "run-a")
    assert len(events) == 1
    payload = events[0].payload
    assert isinstance(payload, dict)
    assert payload["candidate_sha"] == candidate

    reopened = Database(db.db_path)
    survived = project_candidate_state(reopened, "run-a")
    assert survived.candidate_sha == candidate
    assert survived.state is CandidateState.REJECTED
    assert survived.reason == "owner_rejected_matching_candidate"


def test_b_reviewed_candidate_reject(tmp_path: Path) -> None:
    db = _db(tmp_path)
    base = _sha("base-r3c-b")
    candidate = _sha("candidate-r3c-b")
    _seed_run(db, "run-b", base)
    _gate_pass(db, "run-b", "run-b-a1", 1, candidate, base)
    _review_dispatch(db, "run-b", "rev-b1", candidate)
    _review(db, "run-b", "rev-b1", ReviewVerdict.PASS)
    assert project_candidate_state(db, "run-b").state is CandidateState.REVIEWED

    OrchestratorService(db=db).reject_candidate("run-b")
    proj = project_candidate_state(db, "run-b")
    assert proj.candidate_sha == candidate
    assert proj.state is CandidateState.REJECTED

    # Review evidence remains durable but no longer wins precedence.
    reviews = db.get_reviews_for_run("run-b")
    assert len(reviews) == 1
    assert reviews[0].verdict is ReviewVerdict.PASS
    assert len(db.get_dispatch_evidence_for_run("run-b")) == 1


def test_c_reject_scoped_to_exact_candidate(tmp_path: Path) -> None:
    db = _db(tmp_path)
    base = _sha("base-r3c-c")
    candidate_a = _sha("candidate-r3c-c-a")
    candidate_b = _sha("candidate-r3c-c-b")
    _seed_run(db, "run-c", base)
    _gate_pass(db, "run-c", "run-c-a1", 1, candidate_a, base)
    OrchestratorService(db=db).reject_candidate("run-c")
    assert project_candidate_state(db, "run-c").state is CandidateState.REJECTED

    # Candidate B later becomes current through its own real passed gate.
    _gate_pass(db, "run-c", "run-c-a2", 2, candidate_b, base)
    proj = project_candidate_state(db, "run-c")
    assert proj.candidate_sha == candidate_b
    assert proj.state is CandidateState.READY
    assert find_matching_rejection_event(db, "run-c", candidate_b) is None


def test_d_foreign_or_malformed_rejection_never_rejects(tmp_path: Path) -> None:
    db = _db(tmp_path)
    base = _sha("base-r3c-d")
    candidate = _sha("candidate-r3c-d")
    foreign = _sha("foreign-r3c-d")
    _seed_run(db, "run-d", base)
    _gate_pass(db, "run-d", "run-d-a1", 1, candidate, base)

    db.record_event("run-d", REJECTION_EVENT_TYPE, payload={"candidate_sha": foreign})
    db.record_event("run-d", REJECTION_EVENT_TYPE, payload={})
    db.record_event(
        "run-d", REJECTION_EVENT_TYPE, payload={"candidate_sha": candidate[:8]}
    )
    db.record_event(
        "run-d", REJECTION_EVENT_TYPE, payload={"candidate_sha": candidate.upper()}
    )
    db.record_event("run-d", REJECTION_EVENT_TYPE, payload=None)

    proj = project_candidate_state(db, "run-d")
    assert proj.candidate_sha == candidate
    assert proj.state is CandidateState.READY
    assert find_matching_rejection_event(db, "run-d", candidate) is None


def test_e_no_gate_proof_reject_blocked(tmp_path: Path) -> None:
    db = _db(tmp_path)
    base = _sha("base-r3c-e")
    candidate = _sha("candidate-r3c-e")
    _seed_run(db, "run-e", base)
    # SUCCESS + SHA but no passed CheckResult: gate success unproven.
    db.create_attempt(
        Attempt(
            id="run-e-a1",
            run_id="run-e",
            attempt_number=1,
            provider="opencode",
            model="test-model",
            worktree_path="/tmp/r3c-wt",
            branch_name="r3c-candidate",
            status=AttemptStatus.SUCCESS,
            commit_sha=candidate,
            created_at=_CREATED,
            base_sha=base,
        )
    )
    proj = project_candidate_state(db, "run-e")
    assert proj.candidate_sha == candidate
    assert proj.state is None

    with pytest.raises(RuntimeError):
        OrchestratorService(db=db).reject_candidate("run-e")
    assert _rejections(db, "run-e") == []


def test_e1_noncanonical_candidate_sha_reject_blocked(tmp_path: Path) -> None:
    db = _db(tmp_path)
    base = _sha("base-r3c-e1")
    malformed = "abc"
    _seed_run(db, "run-e1", base)
    _gate_pass(db, "run-e1", "run-e1-a1", 1, malformed, base)

    proj = project_candidate_state(db, "run-e1")
    assert proj.candidate_sha == malformed
    assert proj.state is CandidateState.READY
    assert can_reject_candidate(db, "run-e1") is False

    with pytest.raises(RuntimeError):
        OrchestratorService(db=db).reject_candidate("run-e1")
    assert _rejections(db, "run-e1") == []

    reopened = Database(db.db_path)
    assert _rejections(reopened, "run-e1") == []
    survived = project_candidate_state(reopened, "run-e1")
    assert survived.candidate_sha == malformed
    assert survived.state is CandidateState.READY


def test_f_already_accepted_reject_blocked(tmp_path: Path) -> None:
    db = _db(tmp_path)
    base = _sha("base-r3c-f")
    candidate = _sha("candidate-r3c-f")
    _seed_run(db, "run-f", base)
    _gate_pass(db, "run-f", "run-f-a1", 1, candidate, base)
    _accept(db, "run-f", candidate)
    assert project_candidate_state(db, "run-f").state is CandidateState.ACCEPTED

    with pytest.raises(RuntimeError):
        OrchestratorService(db=db).reject_candidate("run-f")
    assert _rejections(db, "run-f") == []
    after = project_candidate_state(db, "run-f")
    assert after.state is CandidateState.ACCEPTED


def test_g_reject_idempotent(tmp_path: Path) -> None:
    db = _db(tmp_path)
    base = _sha("base-r3c-g")
    candidate = _sha("candidate-r3c-g")
    _seed_run(db, "run-g", base)
    _gate_pass(db, "run-g", "run-g-a1", 1, candidate, base)
    service = OrchestratorService(db=db)

    first = service.reject_candidate("run-g")
    second = service.reject_candidate("run-g")
    assert first.state is CandidateState.REJECTED
    assert second.state is CandidateState.REJECTED
    assert second.candidate_sha == candidate
    assert len(_rejections(db, "run-g")) == 1
    assert project_candidate_state(db, "run-g").state is CandidateState.REJECTED


def test_h_acceptance_after_rejection(tmp_path: Path) -> None:
    repo, base, candidate = _git_repo(tmp_path / "repo-h")
    db = _db(tmp_path / "db-h")
    db.db_path.parent.mkdir(parents=True, exist_ok=True)
    _seed_eligible(db, "run-h", repo, base, candidate)

    engine = AcceptEngine(db=db)
    assert engine.check_accept_eligibility("run-h").eligible is True

    OrchestratorService(db=db).reject_candidate("run-h")
    assert project_candidate_state(db, "run-h").state is CandidateState.REJECTED

    eligibility = engine.check_accept_eligibility("run-h")
    assert eligibility.eligible is False
    blocker = _rejection_blocker(eligibility.checks)
    assert blocker is not None
    assert blocker.status == "fail"

    head_before = subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    with pytest.raises(RuntimeError, match="[Rr]eject"):
        engine.accept_run("run-h")
    head_after = subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head_after == head_before == base
    assert db.get_events_by_type("run-h", "run_accepted") == []


def test_h1_rejection_blocker_check_shape(tmp_path: Path) -> None:
    db = _db(tmp_path)
    base = _sha("base-r3c-h1")
    candidate = _sha("candidate-r3c-h1")
    _seed_run(db, "run-h1", base)
    _gate_pass(db, "run-h1", "run-h1-a1", 1, candidate, base)
    OrchestratorService(db=db).reject_candidate("run-h1")

    eligibility = AcceptEngine(db=db).check_accept_eligibility("run-h1")
    assert eligibility.eligible is False
    matches = [c for c in eligibility.checks if c.key == "candidate_not_rejected"]
    assert len(matches) == 1
    assert matches[0].label == "Candidate not rejected"
    assert matches[0].status == "fail"



def test_g1_concurrent_reject_is_durably_idempotent(tmp_path: Path) -> None:
    """Concurrent Reject from separate DB instances writes exactly one event.

    R3-C.1 regression: N callers contend on the real durable SQLite
    boundary (own Database instance each, barrier-synchronized start,
    real service-level Reject).  Exactly one canonical
    ``candidate_rejected`` event must exist afterwards and every caller
    must resolve truthfully to the same REJECTED candidate.  Repeated
    over several trials so a non-atomic check-then-write cannot pass by
    scheduling luck.
    """
    from saberops.candidate_lifecycle import CandidateProjection

    db_path = tmp_path / "orch-g1.db"
    seed_db = Database(db_path)
    n_callers = 16
    n_trials = 5
    for trial in range(n_trials):
        run_id = f"run-g1-t{trial}"
        base = _sha(f"base-r3c-g1-{trial}")
        candidate = _sha(f"candidate-r3c-g1-{trial}")
        _seed_run(seed_db, run_id, base)
        _gate_pass(seed_db, run_id, f"{run_id}-a1", 1, candidate, base)
        assert project_candidate_state(seed_db, run_id).state is CandidateState.READY
        assert find_matching_rejection_event(seed_db, run_id, candidate) is None

        barrier = threading.Barrier(n_callers)
        # One independent Database instance per caller, all pointed at
        # the same durable file; built before contention starts so only
        # the Reject decision itself contends.
        caller_dbs = [Database(db_path) for _ in range(n_callers)]
        results: list[CandidateProjection | None] = [None] * n_callers
        errors: list[BaseException | None] = [None] * n_callers

        def _work(
            index: int,
            _barrier: threading.Barrier = barrier,
            _dbs: list[Database] = caller_dbs,
            _run: str = run_id,
            _results: list[CandidateProjection | None] = results,
            _errors: list[BaseException | None] = errors,
        ) -> None:
            try:
                _barrier.wait(timeout=30)
                _results[index] = OrchestratorService(
                    db=_dbs[index]
                ).reject_candidate(_run)
            except BaseException as exc:  # noqa: BLE001 - collected, asserted below
                _errors[index] = exc

        threads = [
            threading.Thread(target=_work, args=(index,), name=f"g1-{trial}-{index}")
            for index in range(n_callers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        assert all(not thread.is_alive() for thread in threads)
        for index in range(n_callers):
            assert errors[index] is None, f"trial {trial} caller {index}: {errors[index]!r}"
            proj = results[index]
            assert proj is not None
            assert proj.candidate_sha == candidate
            assert proj.state is CandidateState.REJECTED

        check_db = Database(db_path)
        events = _rejections(check_db, run_id)
        assert len(events) == 1, f"trial {trial}: {len(events)} rejection events"
        assert events[0].payload == {"candidate_sha": candidate}

        reopened = Database(db_path)
        survived = project_candidate_state(reopened, run_id)
        assert survived.candidate_sha == candidate
        assert survived.state is CandidateState.REJECTED

        retry = OrchestratorService(db=Database(db_path)).reject_candidate(run_id)
        assert retry.candidate_sha == candidate
        assert retry.state is CandidateState.REJECTED
        assert len(_rejections(Database(db_path), run_id)) == 1


def test_k_reads_alone_add_no_rejection_event(tmp_path: Path) -> None:
    repo, base, candidate = _git_repo(tmp_path / "repo-k")
    db_path = tmp_path / "web-k.db"
    db = Database(db_path)
    _seed_eligible(db, "run-k", repo, base, candidate)

    project_candidate_state(db, "run-k")
    AcceptEngine(db=db).check_accept_eligibility("run-k")
    assert db.get_events_by_type("run-k", REJECTION_EVENT_TYPE) == []

    fresh = Database(db_path)
    assert fresh.get_events_by_type("run-k", REJECTION_EVENT_TYPE) == []
    assert project_candidate_state(fresh, "run-k").state is CandidateState.READY


def test_l_identical_rejection_identity_spans_the_job(tmp_path: Path) -> None:
    """N19: rejection identity is the same commit or the same change, per job.

    Extends ``test_c_reject_scoped_to_exact_candidate`` (the same rejection
    scoping rule) because that test proves a rejection never covers another
    candidate on the same run; this one proves the job-wide rule that makes a
    rejection survive a successor run -- including a change committed afresh
    under a different SHA, matched by ``git patch-id --stable`` -- which the
    run-scoped test cannot express.
    """
    repo, base, first = _git_repo(tmp_path / "repo-l")
    repo_path = Path(repo)
    same_change = _commit_feature_change(
        repo_path, base, "candidate\n", "the same change, committed again"
    )
    other_change = _commit_feature_change(
        repo_path, base, "something else\n", "a genuinely different correction"
    )
    assert len({first, same_change, other_change}) == 3
    assert candidate_patch_id(repo_path, base, same_change) == candidate_patch_id(
        repo_path, base, first
    )
    assert candidate_patch_id(repo_path, base, other_change) != candidate_patch_id(
        repo_path, base, first
    )

    db = _db(tmp_path / "identity")
    db.db_path.parent.mkdir(parents=True, exist_ok=True)
    store.insert_job(db, _identity_job("job-identity", repo, base))
    store.mark_dispatched(db, "job-identity", "run-identity-a")
    store.append_run_to_job(db, "job-identity", "run-identity-b")
    _seed_run(db, "run-identity-a", base, repo=repo)
    _seed_run(db, "run-identity-b", base, repo=repo)
    _event_id, inserted = db.record_candidate_rejection_once("run-identity-a", first)
    assert inserted is True

    # The same change under a different commit is still the rejected change.
    match = identical_rejected_candidate(db, "run-identity-b", same_change)
    assert match is not None
    assert match.run_id == "run-identity-a"
    assert match.candidate_sha == first
    assert match.patch_id == candidate_patch_id(repo_path, base, first)
    # The exact rejected commit matches by identity, with no patch id needed.
    exact = identical_rejected_candidate(db, "run-identity-b", first)
    assert exact is not None and exact.candidate_sha == first
    # A genuinely different correction is not identical.
    assert identical_rejected_candidate(db, "run-identity-b", other_change) is None
    # Another job's rejection never governs this job's candidate.
    store.insert_job(db, _identity_job("job-other", repo, base))
    store.mark_dispatched(db, "job-other", "run-other")
    _seed_run(db, "run-other", base, repo=repo)
    assert identical_rejected_candidate(db, "run-other", same_change) is None


# ---------------------------------------------------------------------------
# --- folded from tests/test_h50_reject_with_note.py (H50) ---
# ---------------------------------------------------------------------------

MARKER = "H50 rejection: keep the public API unchanged."


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _succeed_job(rig: RigEnvironment, goal: str) -> tuple[Database, Any, Run]:
    """Submit, dispatch, run, and reconcile one job to SUCCEEDED."""
    db = rig.db()
    submitted = submit_job(db, repo=rig.repo, goal=goal)
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    tick = run_scheduler_loop(db, once=True, readiness_service=readiness)
    assert tick is not None and tick.ran and tick.dispatched == 1

    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    run = rig.wait_for_run(job.current_run_id, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary

    run_scheduler_loop(db, once=True, readiness_service=readiness)
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.state is JobState.SUCCEEDED
    return db, job, run


def _rig_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _succeed_lane_job(
    rig: RigEnvironment, owns: tuple[str, ...]
) -> tuple[Database, Any, Run]:
    """Activate one plan lane, run its job with the fake worker, and settle it."""
    (rig.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _rig_git(rig.repo, "add", "calc.py")
    plan = "\n".join(
        [
            "# SaberOps plan: n20",
            "",
            "```plan",
            json.dumps({"format": "saberops-plan/1", "plan_id": "n20", "base": "main"}),
            "```",
            "",
            "## Wave 0",
            "",
            "### A. Add add()",
            "",
            "- **Why:** the plan needs this lane",
            "- **Do:** implement add",
            "- **Out of scope:** none",
            "- **Done when:**",
            "  - the change is checked",
            "- **Needs:** none",
            "",
            "```plan",
            json.dumps(
                {
                    "id": "A",
                    "wave": "0",
                    "depends_on": [],
                    "run": "job",
                    "size": "S",
                    "effort": "low",
                    "owns": list(owns),
                },
                sort_keys=True,
            ),
            "```",
            "",
        ]
    )
    plan_path = rig.repo / "PLAN.md"
    plan_path.write_text(plan, encoding="utf-8")
    _rig_git(rig.repo, "add", "PLAN.md")
    _rig_git(rig.repo, "commit", "-m", "plan: n20 lane")

    db = rig.db()
    submitted = submit_plan_file(
        db, repo=rig.repo, plan_path=plan_path, owner_initiated=True
    )
    lane = submitted.lanes[0]
    assert lane.job_id is not None
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    rig.set_worker_mode("commit", target_file="calc.py")
    tick = run_scheduler_loop(db, once=True, readiness_service=readiness)
    assert tick is not None and tick.dispatched == 1

    job = get_job(db, lane.job_id)
    assert job is not None and job.current_run_id is not None
    run = rig.wait_for_run(job.current_run_id, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary
    run_scheduler_loop(db, once=True, readiness_service=readiness)
    job = get_job(db, lane.job_id)
    assert job is not None and job.state is JobState.SUCCEEDED
    return db, job, run


def _registry(rig: RigEnvironment) -> Any:
    db = rig.db()
    lease = OrchestratorLease(rig.root / "h50-lease.json", holder="h50-test", pid=1)
    lease.acquire()
    context = ServerContext(
        db_path=db.db_path,
        questions_store=rig.root / "questions.json",
        config_ledger_path=rig.root / "config.jsonl",
        evidence=EvidenceRoots(roots=(rig.root,)),
        ledger=EventLedger(rig.root / "events.jsonl"),
        lease=lease,
    )
    return build_default_registry(context)


def _prompts(path: Path) -> list[str]:
    return [
        json.loads(line)["prompt"]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@pytest.mark.packaged_routing_default
def test_reject_candidate_is_exposed_over_mcp() -> None:
    from saberops.mcp.tools import MUTATING_TOOLS, TOOL_NAMES

    assert "reject_candidate" in TOOL_NAMES
    assert "reject_candidate" in MUTATING_TOOLS


@pytest.mark.packaged_routing_default
def test_mcp_reject_delivers_the_note_and_the_job_finishes(rig: RigEnvironment) -> None:
    db, job, source = _succeed_job(rig, "Add the H50 MCP rejection feature line")
    before = project_candidate_state(db, source.id)
    assert before.state in {CandidateState.READY, CandidateState.REVIEWED}
    prompt_log = rig.root / "h50-mcp-prompts.jsonl"
    rig.set_worker_mode("commit", prompt_log=prompt_log)

    payload = _registry(rig).call(
        "reject_candidate", {"job_id": job.job_id, "note": MARKER}
    )

    assert payload["operation"] == "reject_candidate"
    assert payload["rejected_sha"] == before.candidate_sha
    assert payload["job_id"] == job.job_id
    assert payload["from"] == "last_candidate"
    successor = payload["run_id"]
    assert successor != source.id
    assert db.get_continuation(source.id) == successor

    # The rejection is durable and the candidate can no longer be accepted.
    assert project_candidate_state(db, source.id).state is CandidateState.REJECTED
    with pytest.raises(RuntimeError, match="rejected by the owner"):
        AcceptEngine(db=db).accept_run(source.id)

    run = rig.wait_for_run(successor, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary
    run_scheduler_loop(
        db, once=True, readiness_service=ReadinessService.for_owner_state(owner_state_dir())
    )
    finished = get_job(db, job.job_id)
    assert finished is not None and finished.state is JobState.SUCCEEDED
    assert finished.current_run_id == successor

    prompts = _prompts(prompt_log)
    assert prompts and MARKER in prompts[-1]
    notes = steering_notes(db, job.job_id)
    assert len(notes) == 1
    assert notes[0].body == MARKER
    assert notes[0].delivered is True
    assert notes[0].delivered_run_id == successor

    # A genuine correction is still acceptable: the successor candidate is a
    # different change and passes the ordinary owner-acceptance path.
    corrected = project_candidate_state(db, successor)
    assert corrected.state is CandidateState.REVIEWED
    assert corrected.candidate_sha != before.candidate_sha
    accepted = AcceptEngine(db=db).accept_run(successor)
    assert accepted.accepted is True
    assert accepted.final_sha == corrected.candidate_sha


@pytest.mark.packaged_routing_default
def test_cli_reject_delivers_the_note_and_the_job_finishes(
    rig: RigEnvironment, capsys: pytest.CaptureFixture[str]
) -> None:
    db, job, source = _succeed_job(rig, "Add the H50 CLI rejection feature line")
    prompt_log = rig.root / "h50-cli-prompts.jsonl"
    rig.set_worker_mode("commit", prompt_log=prompt_log)

    code = main(["reject", job.job_id, "--note", MARKER, "--json"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["operation"] == "reject_candidate"
    successor = payload["run_id"]
    assert payload["from"] == "last_candidate"
    assert project_candidate_state(db, source.id).state is CandidateState.REJECTED

    run = rig.wait_for_run(successor, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary
    run_scheduler_loop(
        db, once=True, readiness_service=ReadinessService.for_owner_state(owner_state_dir())
    )
    finished = get_job(db, job.job_id)
    assert finished is not None and finished.state is JobState.SUCCEEDED
    prompts = _prompts(prompt_log)
    assert prompts and MARKER in prompts[-1]


@pytest.mark.packaged_routing_default
def test_reject_refuses_without_any_note(rig: RigEnvironment) -> None:
    db, job, source = _succeed_job(rig, "Add the H50 no-note refusal feature line")

    with pytest.raises(ToolError, match="REJECT_NOTE_REQUIRED"):
        _registry(rig).call("reject_candidate", {"job_id": job.job_id})

    assert project_candidate_state(db, source.id).state is not CandidateState.REJECTED
    unchanged = get_job(db, job.job_id)
    assert unchanged is not None and unchanged.state is JobState.SUCCEEDED


@pytest.mark.packaged_routing_default
def test_reject_delivers_a_note_already_recorded_on_the_job(rig: RigEnvironment) -> None:
    db, job, source = _succeed_job(rig, "Add the H50 existing-note feature line")
    note_job(db, job.job_id, MARKER, allow_terminal=True)

    payload = _registry(rig).call("reject_candidate", {"job_id": job.job_id})
    successor = payload["run_id"]

    rig.wait_for_run(successor, timeout=90.0)
    notes = steering_notes(db, job.job_id)
    assert [note.body for note in notes] == [MARKER]
    assert notes[0].delivered is True
    assert notes[0].delivered_run_id == successor


@pytest.mark.packaged_routing_default
def test_reject_then_no_change_continuation_is_never_acceptable(
    rig: RigEnvironment,
) -> None:
    """N19: a rejection is never satisfied by the identical change.

    Extends ``test_reject_delivers_the_note_and_the_job_finishes`` (the same
    reject-with-note resume flow) because that test's fake worker commits a
    genuine correction and asserts the happy outcome this regression must keep
    proving the other way; only the worker's no-change behaviour differs, so a
    separate test is needed for the opposite outcome.

    The owner rejects a reviewed candidate with a note, the continuation makes
    no change, and the inherited commit is identical to the rejected one.  It
    must never be offered as a candidate, never carry a review, and never be
    acceptable; the job reports that the correction made no change, with the
    note, and waits for the owner.
    """
    db, job, source = _succeed_job(rig, "Add the N19 no-change correction feature line")
    rejected = project_candidate_state(db, source.id)
    assert rejected.state in {CandidateState.READY, CandidateState.REVIEWED}
    assert rejected.candidate_sha is not None
    rejected_sha = rejected.candidate_sha

    prompt_log = rig.root / "n19-prompts.jsonl"
    reviewer_log = rig.root / "n19-reviewer-prompts.jsonl"
    rig.set_worker_mode("commit", prompt_log=prompt_log, no_commit=True)
    rig.set_reviewer_verdict("PASS", prompt_log=reviewer_log)

    payload = OrchestratorService(db=db).reject_job(job.job_id, note=MARKER)
    successor = str(payload["run_id"])
    assert successor != source.id

    run = rig.wait_for_run(successor, timeout=90.0)
    run_scheduler_loop(
        db, once=True, readiness_service=ReadinessService.for_owner_state(owner_state_dir())
    )

    # The no-change correction is not offered: the identical commit did not
    # become a candidate of the successor run.
    assert run.status is RunStatus.FAILED, run.result_summary
    assert project_candidate_state(db, successor).state is None
    summary = run.result_summary or ""
    assert "no change" in summary.lower(), summary
    assert rejected_sha[:8] in summary, summary
    assert MARKER in summary, summary

    # The job reports the no-change outcome and waits for the owner.
    finished = get_job(db, job.job_id)
    assert finished is not None
    assert finished.state is JobState.FAILED
    assert finished.current_run_id == successor

    # No review was dispatched or carried for the identical change.
    review_dispatches = [
        dispatch
        for dispatch in db.get_dispatch_evidence_for_run(successor)
        if dispatch.stage is DispatchStage.REVIEW
    ]
    assert review_dispatches == []
    assert db.get_reviews_for_run(successor) == []
    assert db.get_events_by_type(successor, "review_carried") == []

    # Acceptance refuses with the clear reason before touching the target.
    head_before = subprocess.run(
        ["git", "-C", str(rig.repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    eligibility = AcceptEngine(db=db).check_accept_eligibility(successor)
    assert eligibility.eligible is False
    blocker = _rejection_blocker(eligibility.checks)
    assert blocker is not None and blocker.status == "fail"
    assert "no change" in blocker.reason.lower()
    with pytest.raises(RuntimeError, match="identical to the candidate"):
        AcceptEngine(db=db).accept_run(successor)
    head_after = subprocess.run(
        ["git", "-C", str(rig.repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head_after == head_before == rig.base_sha
    assert db.get_events_by_type(successor, "run_accepted") == []

    # H78: the no-change failure is not a dead end.  The summary names only
    # the path that works, and the other two refuse naming it too.
    assert "reject again" not in summary.lower(), summary
    assert "from scratch" in summary, summary
    registry = _registry(rig)
    with pytest.raises(ToolError, match="from scratch"):
        registry.call(
            "resume_job",
            {"job_id": job.job_id, "from": "last_candidate", "note": "corrected"},
        )
    with pytest.raises(ToolError, match="REJECT_JOB_NOT_SETTLED"):
        registry.call("reject_candidate", {"job_id": job.job_id, "note": "corrected"})

    # Resuming from scratch with a corrected note starts a genuinely new run
    # that carries the note and yields an acceptable, different candidate.
    corrected_note = "H78 correction: add a docstring instead."
    rig.set_worker_mode("commit", prompt_log=prompt_log, content="H78 corrected\n")
    resumed = registry.call(
        "resume_job",
        {"job_id": job.job_id, "from": "scratch", "note": corrected_note},
    )
    fresh = str(resumed["run_id"])
    assert fresh not in {successor, source.id}, resumed
    assert resumed["already_resumed"] is False
    fresh_run = rig.wait_for_run(fresh, timeout=90.0)
    assert fresh_run.status.value == "COMPLETED", fresh_run.result_summary
    run_scheduler_loop(
        db, once=True, readiness_service=ReadinessService.for_owner_state(owner_state_dir())
    )
    recovered = get_job(db, job.job_id)
    assert recovered is not None and recovered.state is JobState.SUCCEEDED
    assert recovered.current_run_id == fresh
    assert corrected_note in _prompts(prompt_log)[-1]
    assert all(note.delivered for note in steering_notes(db, job.job_id))
    offered = project_candidate_state(db, fresh)
    assert offered.state is CandidateState.REVIEWED
    assert offered.candidate_sha not in {None, rejected_sha}
    assert AcceptEngine(db=db).accept_run(fresh).accepted is True


@pytest.mark.packaged_routing_default
def test_refresh_never_republishes_a_rejected_change(rig: RigEnvironment) -> None:
    """N19: a refresh cannot republish the change the owner rejected.

    Extends ``test_reject_then_no_change_continuation_is_never_acceptable``
    (the same identity rule through the other publishing surface) because that
    test covers a continuation, while a refresh creates its own run and commit;
    the shared rule -- identical commit or stable patch id -- is what both must
    enforce, so this cannot be asserted from the continuation test.
    """
    from saberops.refresh import refresh_candidate

    db, job, source = _succeed_job(rig, "Add the N19 refresh-after-reject feature line")
    rejected = project_candidate_state(db, source.id)
    assert rejected.state is CandidateState.REVIEWED
    assert rejected.candidate_sha is not None

    OrchestratorService(db=db).reject_candidate(source.id)
    assert project_candidate_state(db, source.id).state is CandidateState.REJECTED

    # The candidate goes stale, then the owner explicitly refreshes it.
    (rig.repo / "owner.txt").write_text("owner moved the target\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(rig.repo), "add", "owner.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(rig.repo), "commit", "-m", "owner moves target"], check=True
    )
    with pytest.raises(RuntimeError, match="identical to candidate"):
        refresh_candidate(rig.service(), source.id)

    # The rejected candidate and its evidence stay untouched and unacceptable.
    projection = project_candidate_state(db, source.id)
    assert projection.state is CandidateState.REJECTED
    assert projection.candidate_sha == rejected.candidate_sha
    unchanged = get_job(db, job.job_id)
    assert unchanged is not None and unchanged.current_run_id == source.id


@pytest.mark.packaged_routing_default
def test_reject_refuses_an_already_accepted_candidate(rig: RigEnvironment) -> None:
    db, job, source = _succeed_job(rig, "Add the H50 accepted refusal feature line")
    accepted = AcceptEngine(db=db).accept_run(source.id)
    assert accepted.accepted is True

    with pytest.raises(ToolError, match="REJECT_ACCEPTED"):
        _registry(rig).call(
            "reject_candidate", {"job_id": job.job_id, "note": MARKER}
        )

    projection = project_candidate_state(db, source.id)
    assert projection.state is CandidateState.ACCEPTED
    unchanged = get_job(db, job.job_id)
    assert unchanged is not None and unchanged.current_run_id == source.id


@pytest.mark.packaged_routing_default
def test_out_of_scope_note_is_surfaced_not_dropped(
    rig: RigEnvironment, capsys: pytest.CaptureFixture[str]
) -> None:
    """N20: a note naming paths outside the lane's owns becomes an owner notice.

    Closest existing test: ``test_mcp_reject_delivers_the_note_and_the_job_finishes``.
    It cannot cover this because its job has no declared edit scope, so no
    out-of-scope request can exist; this test needs a plan-lane job whose
    ``owns`` is exactly ``calc.py``.
    """
    db, job, source = _succeed_lane_job(rig, ("calc.py",))
    prompt_log = rig.root / "n20-out-of-scope-prompts.jsonl"
    rig.set_worker_mode("commit", target_file="calc.py", prompt_log=prompt_log)

    note = "Also cover add() with a test in `tests/test_calc.py`."
    payload = _registry(rig).call(
        "reject_candidate", {"job_id": job.job_id, "note": note}
    )

    successor = payload["run_id"]
    assert payload["rejected_sha"] == project_candidate_state(db, source.id).candidate_sha
    assert project_candidate_state(db, source.id).state is CandidateState.REJECTED

    current = get_job(db, job.job_id)
    assert current is not None and current.current_run_id == successor
    notices = job_status_view(db, current)["scope_notices"]
    assert len(notices) == 1
    assert notices[0]["note_id"] == steering_notes(db, job.job_id)[0].note_id
    assert notices[0]["paths"] == ["tests/test_calc.py"]
    assert notices[0]["declared_scope"] == ["calc.py"]
    assert "did not widen the scope" in notices[0]["detail"]
    # The next owner action carries the same notice; it never widens the scope.
    assert [n["paths"] for n in owner_action_view(db, current)["scope_notices"]] == [
        ["tests/test_calc.py"]
    ]
    assert lane_touches_for_run(db, successor) == ("calc.py",)

    assert main(["job", "get", job.job_id]) == 0
    out = capsys.readouterr().out
    assert "Notice" in out and "tests/test_calc.py" in out

    run = rig.wait_for_run(successor, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary
    delivered = steering_notes(db, job.job_id)[0]
    assert delivered.body == note and delivered.delivered is True
    assert delivered.delivered_run_id == successor


@pytest.mark.packaged_routing_default
def test_in_scope_note_behaves_as_before(rig: RigEnvironment) -> None:
    """N20: a note inside the lane's owns raises no notice and delivers normally.

    Closest existing test: ``test_mcp_reject_delivers_the_note_and_the_job_finishes``;
    it cannot prove the no-notice case for a scoped lane, so this test runs the
    same flow with ``owns: calc.py`` and an in-scope path.
    """
    db, job, source = _succeed_lane_job(rig, ("calc.py",))
    rig.set_worker_mode("commit", target_file="calc.py")

    note = "Update `calc.py` so add() also returns floats unchanged."
    payload = _registry(rig).call(
        "reject_candidate", {"job_id": job.job_id, "note": note}
    )

    successor = payload["run_id"]
    run = rig.wait_for_run(successor, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary

    current = get_job(db, job.job_id)
    assert current is not None
    assert job_status_view(db, current)["scope_notices"] == []
    assert owner_action_view(db, current)["scope_notices"] == []
    delivered = steering_notes(db, job.job_id)
    assert [item.body for item in delivered] == [note]
    assert delivered[0].delivered is True and delivered[0].delivered_run_id == successor
    assert lane_touches_for_run(db, successor) == ("calc.py",)
    assert project_candidate_state(db, source.id).state is CandidateState.REJECTED


@pytest.mark.packaged_routing_default
def test_chat_job_out_of_scope_note_is_surfaced_not_dropped(
    rig: RigEnvironment, capsys: pytest.CaptureFixture[str]
) -> None:
    """N20 (ADR-0128): a chat job's own declared owns gets the same notice.

    Closest existing test: ``test_out_of_scope_note_is_surfaced_not_dropped``.
    It cannot cover this because its job reaches ``owns`` through a plan lane;
    a chat-submitted job has no lane, so this test declares ``owns`` on
    ``submit_job`` itself and proves the declaration is frozen and used.  The
    note is the owner's exact Antigravity re-check wording: a bare root-level
    filename ending the sentence, so its trailing period must not hide it.
    """
    (rig.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _rig_git(rig.repo, "add", "calc.py")
    _rig_git(rig.repo, "commit", "-m", "add calc")

    db = rig.db()
    registry = _registry(rig)
    submitted = registry.call(
        "submit_job",
        {
            "repo": str(rig.repo),
            "goal": "Editing only calc.py, add a feature line",
            "acceptance": ["pytest tests/test_calc.py passes"],
            "owns": ["calc.py", "./calc.py"],
        },
    )
    job_id = submitted["job_id"]
    assert submitted["job"]["owns"] == ["calc.py"]

    readiness = ReadinessService.for_owner_state(owner_state_dir())
    tick = run_scheduler_loop(db, once=True, readiness_service=readiness)
    assert tick is not None and tick.dispatched == 1
    job = get_job(db, job_id)
    assert job is not None and job.current_run_id is not None
    assert job.owns == ("calc.py",)
    run = rig.wait_for_run(job.current_run_id, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary
    run_scheduler_loop(db, once=True, readiness_service=readiness)
    job = get_job(db, job_id)
    assert job is not None and job.state is JobState.SUCCEEDED

    prompt_log = rig.root / "n20-chat-out-of-scope-prompts.jsonl"
    rig.set_worker_mode("commit", target_file="calc.py", prompt_log=prompt_log)
    note = "Also add a test for power in test_calc.py."
    payload = registry.call("reject_candidate", {"job_id": job_id, "note": note})
    successor = payload["run_id"]

    current = get_job(db, job_id)
    assert current is not None and current.current_run_id == successor
    notices = job_status_view(db, current)["scope_notices"]
    assert len(notices) == 1
    assert notices[0]["note_id"] == steering_notes(db, job_id)[0].note_id
    assert notices[0]["paths"] == ["test_calc.py"]
    assert notices[0]["declared_scope"] == ["calc.py"]
    assert "did not widen the scope" in notices[0]["detail"]
    # The next owner action carries the same notice; it never widens the scope.
    assert [n["paths"] for n in owner_action_view(db, current)["scope_notices"]] == [
        ["test_calc.py"]
    ]
    assert lane_touches_for_run(db, successor) == ("calc.py",)

    assert main(["job", "get", job_id]) == 0
    out = capsys.readouterr().out
    assert "Notice" in out and "test_calc.py" in out

    run = rig.wait_for_run(successor, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary
    delivered = steering_notes(db, job_id)[0]
    assert delivered.body == note and delivered.delivered is True
    assert delivered.delivered_run_id == successor


@pytest.mark.packaged_routing_default
def test_chat_job_without_owns_note_behaves_as_before(rig: RigEnvironment) -> None:
    """N20 (ADR-0128): a chat job with no owns raises no notice, as before.

    Closest existing test: ``test_mcp_reject_delivers_the_note_and_the_job_finishes``.
    It proves delivery but not the absence of a scope notice; this test uses the
    same chat-job flow with a note naming another file and asserts no notice.
    """
    db, job, source = _succeed_job(rig, "Add the chat no-owns feature line")
    assert job.owns == ()
    rig.set_worker_mode("commit")

    note = "Also cover add() with a test in `tests/test_calc.py`."
    payload = _registry(rig).call("reject_candidate", {"job_id": job.job_id, "note": note})

    successor = payload["run_id"]
    run = rig.wait_for_run(successor, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary

    current = get_job(db, job.job_id)
    assert current is not None
    assert job_status_view(db, current)["scope_notices"] == []
    assert owner_action_view(db, current)["scope_notices"] == []
    assert lane_touches_for_run(db, successor) == ()
    delivered = steering_notes(db, job.job_id)
    assert [item.body for item in delivered] == [note]
    assert delivered[0].delivered is True and delivered[0].delivered_run_id == successor
    assert project_candidate_state(db, source.id).state is CandidateState.REJECTED
