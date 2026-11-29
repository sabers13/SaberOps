"""Native Claude dispatch contracts; no provider calls or real credentials."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

from saberops import native_workers
from saberops.jobs.models import JobState
from saberops.jobs.service import cancel_job, get_job, job_status_view, note_job, submit_job
from saberops.mcp.evidence import EvidenceRoots
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.ledger import EventLedger
from saberops.mcp.tools import (
    NATIVE_MUTATING_TOOLS,
    TOOL_NAMES,
    ServerContext,
    build_default_registry,
)
from saberops.models import AttemptStatus, ReviewVerdict, RunStatus, WorkerRequest
from saberops.native_workers import (
    NATIVE_TOOL_NAMES,
    NativeWorkerError,
    claim_native_job,
    native_controls,
    native_enabled,
    native_heartbeat,
    record_native_attempt,
)
from saberops.process import ProcessResult
from saberops.workers import AdapterRegistry, ClaudeCodeAdapter


@pytest.fixture()
def worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr('saberops.workers.claude.GitManager.get_changed_paths', lambda path: [])
    return tmp_path


def _auth() -> str:
    return json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', 'apiProvider': 'firstParty'})


def _completion(*, error: bool = False) -> str:
    return json.dumps({'type': 'system', 'subtype': 'init', 'model': 'claude-native-id'}) + '\n' + \
        json.dumps({'type': 'result', 'subtype': 'success', 'is_error': error, 'result': 'Done'})


def test_native_dispatch_and_billing_source(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'ambient-test-value')
    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        calls.append((argv, kwargs))
        return ProcessResult(argv, 0, _auth() if 'auth' in argv else _completion(), '', 0.1)
    adapter = ClaudeCodeAdapter(runner=runner)
    def callback(line: str) -> None:
        pass
    request = WorkerRequest('Task with unicode λ', worktree, 'sonnet', timeout_seconds=30,
                            env={'ANTHROPIC_AUTH_TOKEN': 'explicit-test-value', 'CUSTOM': 'kept',
                                 'ORCH_RUN_ID': 'run-1'},
                            on_stdout=callback)
    result = adapter.run(request)
    assert result.status == AttemptStatus.SUCCESS
    assert result.model == 'sonnet' and result.actual_model == 'claude-native-id'
    assert len(calls) == 2 and calls[0][0][-3:] == ['auth', 'status', '--json']
    argv, kwargs = calls[1]
    assert argv[0] == 'claude' and '--print' in argv
    assert argv[argv.index('--model') + 1] == 'sonnet'
    assert request.task not in argv and kwargs['input_text'] == request.task
    assert kwargs['cwd'] == worktree and kwargs['timeout'] == 29.9
    assert kwargs['on_stdout'] is callback
    assert 'on_stdout' not in calls[0][1]
    assert kwargs['inherit_env'] is False
    assert 'ANTHROPIC_API_KEY' not in kwargs['env']
    assert 'ANTHROPIC_AUTH_TOKEN' not in kwargs['env']
    assert 'CUSTOM' not in kwargs['env']
    assert kwargs['env']['ORCH_RUN_ID'] == 'run-1'
    assert kwargs['env']['CLAUDE_CODE_DISABLE_FAST_MODE'] == '1'
    assert '--bare' not in argv and '--dangerously-skip-permissions' not in argv
    assert json.loads(argv[argv.index('--settings') + 1])['forceLoginMethod'] == 'claudeai'
    assert '--setting-sources=' in argv


@pytest.mark.parametrize('login', [
    {'loggedIn': False}, {'loggedIn': True, 'authMethod': 'api_key'},
    {'loggedIn': True, 'authMethod': 'claude.ai', 'apiProvider': 'bedrock'}, None,
])
def test_no_prompt_or_api_fallback_without_subscription(worktree: Path, login: Any) -> None:
    calls: list[list[str]] = []
    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        calls.append(argv)
        return ProcessResult(argv, 0, json.dumps(login), '', 0.1)
    result = ClaudeCodeAdapter(runner=runner).run(WorkerRequest('Do work', worktree, 'sonnet'))
    assert result.status == AttemptStatus.FAILED
    assert len(calls) == 1 and 'auth' in calls[0] and '--print' not in calls[0]
    assert 'fallback is disabled' in (result.error or '')


@pytest.mark.parametrize('payload,exit_code,timed_out,incomplete', [
    (_completion(error=True), 0, False, False), ('not-json', 0, False, False),
    (_completion(), 1, False, False), (_completion(), 0, True, False),
    (_completion(), 0, False, True),
])
def test_exit_alone_never_invents_success(
    worktree: Path, payload: str, exit_code: int, timed_out: bool, incomplete: bool
) -> None:
    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        if 'auth' in argv:
            return ProcessResult(argv, 0, _auth(), '', 0.1)
        return ProcessResult(argv, exit_code, payload, '', 0.1,
                             timed_out=timed_out, termination_incomplete=incomplete)
    result = ClaudeCodeAdapter(runner=runner).run(WorkerRequest('Do work', worktree, 'sonnet'))
    assert result.status != AttemptStatus.SUCCESS


def test_reviewer_has_no_write_shell_or_external_tools(worktree: Path) -> None:
    calls: list[list[str]] = []
    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        calls.append(argv)
        return ProcessResult(argv, 0, _auth() if 'auth' in argv else _completion(), '', 0.1)
    result = ClaudeCodeAdapter(runner=runner).run(
        WorkerRequest('Review', worktree, 'sonnet', read_only=True)
    )
    assert result.status == AttemptStatus.SUCCESS
    argv = calls[-1]
    assert argv[argv.index('--tools') + 1] == 'Read,Glob,Grep'
    assert argv[argv.index('--permission-mode') + 1] == 'plan'
    assert '--allowedTools' not in argv
    assert '--strict-mcp-config' in argv


def test_registration_and_prompt_ceiling(worktree: Path) -> None:
    adapter = AdapterRegistry.default().get('anthropic')
    assert isinstance(adapter, ClaudeCodeAdapter)
    def never_run(argv: list[str], **kwargs: Any) -> ProcessResult:
        raise AssertionError('Oversized prompt must fail before any CLI launch')
    result = ClaudeCodeAdapter(runner=never_run).run(
        WorkerRequest('λ' * 5_000_001, worktree, 'sonnet')
    )
    assert result.status == AttemptStatus.FAILED


def test_native_image_inputs_use_structured_content(worktree: Path) -> None:
    import base64

    image = worktree / 'reference.png'
    image.write_bytes(b'owner-provided-picture')
    calls: list[tuple[list[str], dict[str, Any]]] = []
    def runner(argv: list[str], **kwargs: Any) -> ProcessResult:
        calls.append((argv, kwargs))
        return ProcessResult(argv, 0, _auth() if 'auth' in argv else _completion(), '', .1)
    result = ClaudeCodeAdapter(runner=runner).run(WorkerRequest(
        'Describe this picture', worktree, 'sonnet', read_only=True, input_images=(image,)))
    assert result.status is AttemptStatus.SUCCESS
    argv, kwargs = calls[-1]
    assert argv[argv.index('--input-format') + 1] == 'stream-json'
    assert argv[argv.index('--permission-mode') + 1] == 'plan'
    content = json.loads(kwargs['input_text'])['message']['content']
    assert content[0]['text'] == 'Describe this picture'
    assert content[1]['source']['media_type'] == 'image/png'
    assert base64.b64decode(content[1]['source']['data']) == image.read_bytes()


# ---------------------------------------------------------------------------
# --- folded from tests/test_f16_native_workers.py (F16) ---
# ---------------------------------------------------------------------------

@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    monkeypatch.setenv("SABEROPS_DISABLE_AUTO_SCHEDULER", "1")
    monkeypatch.setenv("ORCH_NATIVE_WORKERS", "1")
    monkeypatch.delenv("ORCH_NATIVE_QUOTA_SAMPLE", raising=False)
    return build_lifecycle_rig(tmp_path, monkeypatch)


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _load(rig: RigEnvironment, job_id: str) -> Any:
    job = get_job(rig.db(), job_id)
    assert job is not None
    return job


def _job(rig: RigEnvironment, goal: str = "Add a native change") -> str:
    result = submit_job(rig.db(), repo=rig.repo, goal=goal, acceptance="the file exists")
    return result.job.job_id


def _commit(rig: RigEnvironment, worktree: Path, name: str = "native.txt") -> str:
    (worktree / name).write_text("native\n", encoding="utf-8")
    git(worktree, "add", name)
    git(worktree, "commit", "-m", "native change")
    return git(worktree, "rev-parse", "HEAD")


@pytest.mark.packaged_routing_default
class FakeReview:
    """A stand-in for the independent reviewer (different family by default)."""

    def __init__(
        self,
        *,
        provider: str = "anthropic",
        model: str = "claude-sonnet-4-6",
        verdict: ReviewVerdict = ReviewVerdict.PASS,
    ) -> None:
        self.id = "rev_native"
        self.provider = provider
        self.model = model
        self.verdict = verdict
        self.summary = "native review"


def _reviewer(**kwargs: Any) -> Any:
    return lambda _db, _run_id, _timeout: FakeReview(**kwargs)


def _claim(rig: RigEnvironment, job_id: str, vendor: str = "codex") -> dict[str, Any]:
    return claim_native_job(
        rig.db(), job_id, vendor=vendor, model=f"{vendor}-native-test-model"
    )


def _report(
    rig: RigEnvironment,
    job_id: str,
    claim: dict[str, Any],
    *,
    candidate: str | None = None,
    base: str | None = None,
    worktree: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return record_native_attempt(
        rig.db(),
        job_id,
        vendor=claim["vendor"],
        model=claim["model"],
        base_sha=base or claim["base_sha"],
        candidate_sha=candidate or claim["base_sha"],
        worktree=worktree or claim["worktree"],
        transcript="native transcript",
        reviewer=kwargs.pop("reviewer", _reviewer()),
        **kwargs,
    )


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# Flag and tool surface
# --------------------------------------------------------------------------- #


def test_flag_off_removes_the_native_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORCH_NATIVE_WORKERS", raising=False)
    assert not native_enabled()
    for name in NATIVE_TOOL_NAMES:
        assert name not in TOOL_NAMES
    context = ServerContext(
        db_path=tmp_path / "db.sqlite3",
        questions_store=tmp_path / "questions.json",
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(tmp_path,)),
        ledger=EventLedger(tmp_path / "ledger.jsonl"),
        lease=OrchestratorLease(tmp_path / "lease.json", holder="test", pid=os.getpid()),
    )
    assert not (set(build_default_registry(context).names()) & set(NATIVE_TOOL_NAMES))


@pytest.mark.packaged_routing_default
def test_flag_on_adds_exactly_the_native_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCH_NATIVE_WORKERS", "1")
    lease = OrchestratorLease(tmp_path / "lease.json", holder="test", pid=os.getpid())
    lease.acquire()
    context = ServerContext(
        db_path=tmp_path / "db.sqlite3",
        questions_store=tmp_path / "questions.json",
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(tmp_path,)),
        ledger=EventLedger(tmp_path / "ledger.jsonl"),
        lease=lease,
    )
    registry = build_default_registry(context)
    assert set(registry.names()) == set(TOOL_NAMES) | set(NATIVE_TOOL_NAMES)
    for name in NATIVE_TOOL_NAMES:
        assert name in NATIVE_MUTATING_TOOLS
        assert registry.get(name) is not None
    # The tool refusal is durable: Antigravity is never an automated worker.
    from saberops.mcp.errors import InvalidParamsError

    with pytest.raises(InvalidParamsError):
        registry.call("native_claim", {"job_id": "job_x", "vendor": "antigravity", "model": "m"})


@pytest.mark.packaged_routing_default
def test_native_tools_require_the_writer_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from saberops.mcp.errors import LeaseReadOnlyError

    monkeypatch.setenv("ORCH_NATIVE_WORKERS", "1")
    lease = OrchestratorLease(tmp_path / "lease.json", holder="someone-else", pid=1)
    context = ServerContext(
        db_path=tmp_path / "db.sqlite3",
        questions_store=tmp_path / "questions.json",
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(tmp_path,)),
        ledger=EventLedger(tmp_path / "ledger.jsonl"),
        lease=lease,
    )
    registry = build_default_registry(context)
    for name in sorted(NATIVE_MUTATING_TOOLS):
        with pytest.raises(LeaseReadOnlyError):
            registry.call(name, {"job_id": "job_x"})


@pytest.mark.packaged_routing_default
def test_flag_off_refuses_a_direct_claim(
    rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _job(rig)
    monkeypatch.delenv("ORCH_NATIVE_WORKERS", raising=False)
    with pytest.raises(NativeWorkerError) as excinfo:
        _claim(rig, job_id)
    assert excinfo.value.code == "NATIVE_WORKERS_DISABLED"
    assert _load(rig, job_id).state is JobState.QUEUED


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# Claim
# --------------------------------------------------------------------------- #


def test_claim_prepares_the_worktree_and_marks_the_job_running(rig: RigEnvironment) -> None:
    job_id = _job(rig)
    claim = _claim(rig, job_id)
    db = rig.db()
    job = _load(rig, job_id)
    assert job.state is JobState.RUNNING
    assert job.current_run_id == claim["run_id"]
    worktree = Path(claim["worktree"])
    assert worktree.is_dir()
    assert git(worktree, "rev-parse", "HEAD") == claim["base_sha"]
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == claim["branch"]
    attempts = db.get_attempts_for_run(claim["run_id"])
    assert len(attempts) == 1 and attempts[0].status is AttemptStatus.RUNNING
    assert attempts[0].worktree_path == str(worktree)
    marker = native_workers.native_run_marker(db, claim["run_id"])
    assert marker is not None
    assert marker["supervision"] == "host" and marker["quota"] == "unknown"
    # The canonical checkout did not move.
    assert git(rig.repo, "rev-parse", "HEAD") == rig.base_sha
    assert git(rig.repo, "status", "--porcelain") == ""


@pytest.mark.packaged_routing_default
def test_claim_refuses_antigravity_and_a_second_concurrent_child(
    rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _job(rig, "First native task")
    _claim(rig, first)
    with pytest.raises(NativeWorkerError) as excinfo:
        _claim(rig, first)
    assert excinfo.value.code == "NATIVE_JOB_NOT_QUEUED"

    second = _job(rig, "Second native task")
    with pytest.raises(NativeWorkerError) as excinfo:
        _claim(rig, second, vendor="claude")
    assert excinfo.value.code == "NATIVE_CONCURRENCY_LIMIT"

    third = _job(rig, "Antigravity must not run")
    with pytest.raises(NativeWorkerError) as excinfo:
        _claim(rig, third, vendor="antigravity")
    assert excinfo.value.code == "NATIVE_VENDOR_UNSUPPORTED"
    assert _load(rig, third).state is JobState.QUEUED


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# Fail-closed verification
# --------------------------------------------------------------------------- #


def test_mismatched_lineage_worktree_and_canonical_checkout_fail_closed(
    rig: RigEnvironment,
) -> None:
    job_id = _job(rig)
    claim = _claim(rig, job_id)
    worktree = Path(claim["worktree"])
    candidate = _commit(rig, worktree)

    with pytest.raises(NativeWorkerError) as excinfo:
        _report(rig, job_id, claim, candidate=candidate, base="1" * 40)
    assert excinfo.value.code == "NATIVE_BASE_MISMATCH"

    with pytest.raises(NativeWorkerError) as excinfo:
        _report(rig, job_id, claim, candidate=candidate, worktree=str(rig.repo))
    assert excinfo.value.code == "NATIVE_WORKTREE_MISMATCH"

    # A dirty canonical checkout is a violation, even if the candidate is fine.
    (rig.repo / "owner.txt").write_text("owner edit\n", encoding="utf-8")
    with pytest.raises(NativeWorkerError) as excinfo:
        _report(rig, job_id, claim, candidate=candidate)
    assert excinfo.value.code == "NATIVE_CANONICAL_MOVED"
    (rig.repo / "owner.txt").unlink()

    assert _load(rig, job_id).state is JobState.RUNNING


@pytest.mark.packaged_routing_default
def test_empty_candidate_fails_closed(rig: RigEnvironment) -> None:
    job_id = _job(rig)
    claim = _claim(rig, job_id)
    with pytest.raises(NativeWorkerError) as excinfo:
        _report(rig, job_id, claim, candidate=claim["base_sha"])
    assert excinfo.value.code == "NATIVE_EMPTY_CANDIDATE"
    assert _load(rig, job_id).state is JobState.RUNNING


@pytest.mark.packaged_routing_default
def test_gate_failure_blocks_acceptance(rig: RigEnvironment) -> None:
    job_id = _job(rig)
    claim = _claim(rig, job_id)
    worktree = Path(claim["worktree"])
    (worktree / "app.py").unlink()
    git(worktree, "add", "app.py")
    git(worktree, "commit", "-m", "break the gate")
    candidate = git(worktree, "rev-parse", "HEAD")
    with pytest.raises(NativeWorkerError) as excinfo:
        _report(rig, job_id, claim, candidate=candidate)
    assert excinfo.value.code == "NATIVE_GATE_FAILED"
    db = rig.db()
    assert _load(rig, job_id).state is JobState.FAILED
    failed_run = db.get_run(claim["run_id"])
    assert failed_run is not None and failed_run.status is RunStatus.FAILED
    assert db.get_checks_for_run(claim["run_id"])[-1].passed is False


@pytest.mark.packaged_routing_default
def test_gate_infrastructure_failure_fails_closed(rig: RigEnvironment) -> None:
    job_id = _job(rig)
    claim = _claim(rig, job_id)
    candidate = _commit(rig, Path(claim["worktree"]))

    def broken_gate(_config: Any, _worktree: Path) -> Any:
        raise RuntimeError("gate runner crashed")

    with pytest.raises(NativeWorkerError) as excinfo:
        _report(rig, job_id, claim, candidate=candidate, gate_runner=broken_gate)
    assert excinfo.value.code == "NATIVE_GATE_UNAVAILABLE"
    assert _load(rig, job_id).state is JobState.FAILED


@pytest.mark.packaged_routing_default
def test_same_vendor_review_fails_closed(rig: RigEnvironment) -> None:
    job_id = _job(rig)
    claim = _claim(rig, job_id, vendor="codex")
    candidate = _commit(rig, Path(claim["worktree"]))
    with pytest.raises(NativeWorkerError) as excinfo:
        _report(
            rig,
            job_id,
            claim,
            candidate=candidate,
            reviewer=_reviewer(provider="codex", model="gpt-5.6-terra"),
        )
    assert excinfo.value.code == "NATIVE_REVIEW_SAME_VENDOR"
    assert _load(rig, job_id).state is JobState.FAILED


@pytest.mark.packaged_routing_default
def test_rejected_review_fails_closed(rig: RigEnvironment) -> None:
    job_id = _job(rig)
    claim = _claim(rig, job_id)
    candidate = _commit(rig, Path(claim["worktree"]))
    with pytest.raises(NativeWorkerError) as excinfo:
        _report(
            rig,
            job_id,
            claim,
            candidate=candidate,
            reviewer=_reviewer(verdict=ReviewVerdict.BLOCK),
        )
    assert excinfo.value.code == "NATIVE_REVIEW_REJECTED"
    assert _load(rig, job_id).state is JobState.FAILED


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# The passing path
# --------------------------------------------------------------------------- #


def test_verified_native_candidate_waits_for_owner_acceptance(rig: RigEnvironment) -> None:
    job_id = _job(rig)
    claim = _claim(rig, job_id, vendor="codex")
    worktree = Path(claim["worktree"])
    candidate = _commit(rig, worktree)
    result = _report(rig, job_id, claim, candidate=candidate)

    db = rig.db()
    assert result["state"] == "SUCCEEDED"
    assert result["candidate_sha"] == candidate
    assert result["supervision"] == "host"
    assert result["owner_action"] == f"orch accept {claim['run_id']}"
    job = _load(rig, job_id)
    assert job.state is JobState.SUCCEEDED
    run = db.get_run(claim["run_id"])
    assert run is not None and run.status is RunStatus.COMPLETED
    assert run.final_attempt_id == claim["attempt_id"]
    attempt = db.get_attempts_for_run(claim["run_id"])[-1]
    assert attempt.status is AttemptStatus.SUCCESS and attempt.commit_sha == candidate
    check = db.get_checks_for_run(claim["run_id"])[-1]
    assert check.passed is True and check.attempt_id == claim["attempt_id"]
    # The canonical checkout is untouched and the candidate is not on it.
    assert git(rig.repo, "rev-parse", "HEAD") == rig.base_sha
    assert git(rig.repo, "status", "--porcelain") == ""
    # The candidate is reachable only through the prepared worktree branch.
    assert git(worktree, "rev-parse", "HEAD") == candidate


@pytest.mark.packaged_routing_default
def test_native_run_is_never_orphaned_and_never_parks_the_scheduler(
    rig: RigEnvironment,
) -> None:
    from datetime import UTC, datetime

    from saberops.capacity.loop import acquire_lease, scheduler_tick
    from saberops.supervisor import RunSupervisor

    job_id = _job(rig)
    claim = _claim(rig, job_id)
    db = rig.db()
    # The supervisor has no process to probe; it must keep the cooperative run.
    reconciled = RunSupervisor(db=db).reconcile(claim["run_id"], orphan_recoverable=True)
    assert reconciled["action"] == "native_cooperative"
    run = db.get_run(claim["run_id"])
    assert run is not None and run.status is RunStatus.RUNNING
    assert _load(rig, job_id).state is JobState.RUNNING
    # A native attempt holds no capacity reservation; it must not be read as a
    # legacy RUNNING job that parks every other dispatch in the store.
    t0 = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    lease = acquire_lease(db, "f16_tick", ttl_seconds=300.0, now=t0)
    assert lease is not None
    result = scheduler_tick(db, lease, now=t0, probes={}, clock_fn=lambda: t0)
    assert result.reason != "legacy_running_without_reservation"
    assert job_id not in result.legacy_running_jobs


@pytest.mark.packaged_routing_default
def test_native_candidate_is_accept_eligible_after_the_real_review(rig: RigEnvironment) -> None:
    """The candidate reaches the owner through the real gate and reviewer."""
    from saberops.accept import AcceptEngine

    job_id = _job(rig)
    claim = _claim(rig, job_id, vendor="codex")
    candidate = _commit(rig, Path(claim["worktree"]))
    result = record_native_attempt(
        rig.db(),
        job_id,
        vendor=claim["vendor"],
        model=claim["model"],
        base_sha=claim["base_sha"],
        candidate_sha=candidate,
        worktree=claim["worktree"],
        transcript="native transcript",
    )
    assert result["review"]["provider"] == "anthropic"
    eligibility = AcceptEngine(rig.db()).check_accept_eligibility(claim["run_id"])
    assert eligibility.eligible is True, eligibility.as_dict()
    assert result["owner_action"] == f"orch accept {claim['run_id']}"


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# F17 work gate
# --------------------------------------------------------------------------- #


def test_paused_gate_refuses_new_native_claims_and_reports(rig: RigEnvironment) -> None:
    from saberops.runtime_gate import PauseReason, clear_pause, set_pause

    job_id = _job(rig)
    set_pause(PauseReason.OWNER, "owner paused the engine")
    with pytest.raises(NativeWorkerError) as excinfo:
        _claim(rig, job_id)
    assert excinfo.value.code == "NATIVE_WORK_GATE_CLOSED"
    assert _load(rig, job_id).state is JobState.QUEUED

    clear_pause()
    claim = _claim(rig, job_id)
    candidate = _commit(rig, Path(claim["worktree"]))
    set_pause(PauseReason.OWNER, "owner paused during the attempt")
    with pytest.raises(NativeWorkerError) as excinfo:
        _report(rig, job_id, claim, candidate=candidate)
    assert excinfo.value.code == "NATIVE_WORK_GATE_CLOSED"
    # Nothing was mutated: the worktree, the run and the job survive the pause.
    assert _load(rig, job_id).state is JobState.RUNNING
    run = rig.db().get_run(claim["run_id"])
    assert run is not None and run.status is RunStatus.RUNNING
    assert git(Path(claim["worktree"]), "rev-parse", "HEAD") == candidate

    clear_pause()
    result = _report(rig, job_id, claim, candidate=candidate)
    assert result["state"] == "SUCCEEDED"


@pytest.mark.packaged_routing_default
def test_engine_pause_posts_a_native_stop_without_parking_the_work(
    rig: RigEnvironment,
) -> None:
    from saberops.pause_work import pause_running_jobs

    job_id = _job(rig)
    claim = _claim(rig, job_id)
    worktree = Path(claim["worktree"])
    candidate = _commit(rig, worktree)
    from saberops.runtime_gate import PauseReason

    parked = pause_running_jobs(
        rig.db(),
        reason=PauseReason.NO_PLANNING_SESSION.value,
        detail="CLI closed",
    )
    # A native child cannot be proven stopped, so it is never reported parked.
    assert job_id not in parked
    controls = native_controls(rig.db(), job_id)
    assert controls["stop_requested"] is True
    assert controls["stop_reason"] == PauseReason.NO_PLANNING_SESSION.value
    assert _load(rig, job_id).state is JobState.RUNNING
    run = rig.db().get_run(claim["run_id"])
    assert run is not None and run.status is RunStatus.RUNNING
    assert git(worktree, "rev-parse", "HEAD") == candidate


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# Heartbeat, steering and stop
# --------------------------------------------------------------------------- #


def test_heartbeat_delivers_steering_once(rig: RigEnvironment) -> None:
    job_id = _job(rig)
    _claim(rig, job_id)
    note_job(rig.db(), job_id, "Keep the public API unchanged.")
    first = native_heartbeat(rig.db(), job_id, progress="half way")
    assert [note["text"] for note in first["steering_notes"]] == [
        "Keep the public API unchanged."
    ]
    assert first["stop_requested"] is False
    second = native_heartbeat(rig.db(), job_id, progress="still working")
    assert second["steering_notes"] == []


@pytest.mark.packaged_routing_default
def test_missed_heartbeat_marks_needs_attention_and_posts_a_stop(rig: RigEnvironment) -> None:
    from datetime import UTC, datetime, timedelta

    job_id = _job(rig)
    claim = _claim(rig, job_id)
    later = datetime.now(UTC) + timedelta(seconds=3600)
    status = native_controls(rig.db(), job_id, now=later)
    assert status["needs_attention"] is True
    assert status["stop_requested"] is True
    assert status["stop_reason"] == "heartbeat_deadline"
    view = job_status_view(rig.db(), _load(rig, job_id))
    assert view["activity"] == "needs_attention"
    assert view["native"]["stop_reason"] == "heartbeat_deadline"
    # A heartbeat after the deadline still reports the stop: it never clears.
    heartbeat = native_heartbeat(rig.db(), job_id, now=later + timedelta(seconds=5))
    assert heartbeat["stop_requested"] is True
    assert claim["run_id"] == status["run_id"]


@pytest.mark.packaged_routing_default
def test_cancel_posts_a_stop_and_refuses_the_late_report(rig: RigEnvironment) -> None:
    job_id = _job(rig)
    claim = _claim(rig, job_id)
    candidate = _commit(rig, Path(claim["worktree"]))
    result = cancel_job(rig.db(), job_id, run_canceller=lambda _run_id: False)
    assert result.cancelled is True
    assert result.job.state is JobState.CANCELLED
    controls = native_controls(rig.db(), job_id)
    assert controls["stop_requested"] is True
    assert controls["stop_reason"] == "owner_cancelled"
    with pytest.raises(NativeWorkerError) as excinfo:
        _report(rig, job_id, claim, candidate=candidate)
    assert excinfo.value.code == "NATIVE_JOB_NOT_RUNNING"
    assert _load(rig, job_id).state is JobState.CANCELLED


@pytest.mark.packaged_routing_default
# --------------------------------------------------------------------------- #
# MCP surface
# --------------------------------------------------------------------------- #


def test_mcp_native_tools_run_the_whole_loop(
    rig: RigEnvironment, tmp_path: Path
) -> None:
    lease = OrchestratorLease(tmp_path / "lease.json", holder="test", pid=os.getpid())
    lease.acquire()
    context = ServerContext(
        db_path=Path(rig.db().db_path),
        questions_store=tmp_path / "questions.json",
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(tmp_path,)),
        ledger=EventLedger(tmp_path / "ledger.jsonl"),
        lease=lease,
    )
    registry = build_default_registry(context)
    job_id = _job(rig)
    claim = registry.call(
        "native_claim",
        {"job_id": job_id, "vendor": "codex", "model": "gpt-native-test"},
    )
    assert claim["worktree"]
    heartbeat = registry.call("native_heartbeat", {"job_id": job_id, "progress": "go"})
    assert heartbeat["job_id"] == job_id
    controls = registry.call("native_controls", {"job_id": job_id})
    assert controls["stop_requested"] is False
    # A report with no candidate commit fails closed at the evidence edge.
    from saberops.mcp.errors import ToolError

    with pytest.raises(ToolError):
        registry.call(
            "record_native_attempt",
            {
                "job_id": job_id,
                "vendor": "codex",
                "model": "gpt-native-test",
                "base_sha": claim["base_sha"],
                "candidate_sha": claim["base_sha"],
                "worktree": claim["worktree"],
            },
        )
    assert _load(rig, job_id).state is JobState.RUNNING


@pytest.mark.packaged_routing_default
def test_guide_documents_two_layer_control() -> None:
    from saberops.mcp.guide import GUIDE

    assert "native_controls" in GUIDE
    assert "saberops-worker" in GUIDE
    assert "stop_requested" in GUIDE
    assert "needs-attention" in GUIDE.replace("needs attention", "needs-attention")
    for name in NATIVE_TOOL_NAMES:
        assert f"`{name}`" in GUIDE
