from __future__ import annotations

import io
import json
import subprocess
import time
from collections.abc import Callable
from contextlib import redirect_stderr
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig
from pre_1_1_store import Pre11Store, restore_pre_1_1_store

from saberops.accept import AcceptEngine
from saberops.capacity.loop import run_scheduler_loop
from saberops.control_plane.binding_store import RETIRED_SELECTION_NOTICE, load_owner_bindings
from saberops.db import Database
from saberops.jobs.dependencies import dependency_blockers
from saberops.jobs.models import (
    Effort,
    Job,
    JobKind,
    JobRequirements,
    JobState,
    Priority,
    WaitingReason,
)
from saberops.jobs.service import get_job, job_usage_view, promote_scout, submit_job
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.tools import ServerContext, build_default_registry
from saberops.model_access.readiness_service import ReadinessService
from saberops.models import RunStatus
from saberops.owner_mode import HostAccessMode, OwnerMode, load_owner_mode_settings
from saberops.paths import owner_state_dir
from saberops.preflight import collect_preflight, disk_findings
from saberops.project_settings import load_project_settings, set_project_scout_route
from saberops.questions import DecisionClass, OwnerQuestionQueue, QuestionStatus
from saberops.routing_config import (
    RETIRED_ROUTE_NOTICE,
    add_candidate_to_chain,
    load_effective_routing,
    load_effective_routing_payload,
    save_user_routing,
)
from saberops.scout import SCOUT_REPORT_EVENT, parse_report, write_report
from saberops.scout_routing import (
    is_cheap_scout_model,
    order_candidates_for_scout,
    subscription_key,
)


def test_disk_findings_identify_target_and_scratch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from saberops import storage_cleanup

    target = tmp_path / "target"
    scratch = tmp_path / "scratch"
    target.mkdir()
    scratch.mkdir()
    monkeypatch.setattr(
        storage_cleanup,
        "_statvfs",
        lambda p: (1 if p == target else 20_000_000_000, 100_000_000_000),
    )
    findings = disk_findings(target, scratch)
    assert findings[0].severity == "FAIL"
    assert str(target) in findings[0].message
    assert findings[1].severity == "OK"
    monkeypatch.setattr(
        storage_cleanup,
        "_statvfs",
        lambda p: (1 if p == scratch else 20_000_000_000, 100_000_000_000),
    )
    findings = disk_findings(target, scratch)
    assert findings[0].severity == "OK"
    assert findings[1].severity == "FAIL"
    assert str(scratch) in findings[1].message
    assert "SABEROPS_GATE_TMP" in findings[1].remedy


@pytest.mark.packaged_routing_default
def test_configured_rig_reports_readiness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from lifecycle_rig import build_lifecycle_rig

    from saberops import vendor_cli_fixtures
    from saberops.preflight import collect_preflight

    monkeypatch.setattr(vendor_cli_fixtures, "read_installed_version", lambda cli: f"{cli} fake")
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    findings = collect_preflight(rig.repo)
    failures = [item.message for item in findings if item.severity == "FAIL"]
    assert not any("quota:" in failure for failure in failures)
    assert failures[-1] == "scheduler: not running"
    from saberops.cli import main

    assert (
        main(["project", "set-gate-state", "disabled", "--repo", str(rig.repo)]) == 0
    )
    findings = collect_preflight(rig.repo)
    assert any(item.severity == "FAIL" and "gate is disabled" in item.message for item in findings)
    # Review is mandatory: the project has no switch that could disable it.
    assert not any("review is disabled" in item.message for item in findings)


@pytest.mark.packaged_routing_default
def test_fresh_store_walks_printed_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os
    import shlex
    import time

    from lifecycle_rig import _install_shim, create_toy_repo

    from saberops.cli import main
    from saberops.preflight import collect_preflight

    for variable, name in (
        ("HOME", "home"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_DATA_HOME", "data"),
    ):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setenv(variable, str(directory))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    state = tmp_path / "state" / "saberops"
    state.mkdir()
    log = tmp_path / "vendor-commands"
    for cli in ("codex", "claude"):
        shim = _install_shim(bindir, cli, state)
        contents = shim.read_text()
        prefix = (
            f'printf "%s\\n" "$*" >> "{log}"\n'
            f'if [ "$1" = "--version" ]; then echo "{cli} fake"; exit 0; fi\n'
        )
        shim.write_text(contents.replace("#!/bin/sh\n", "#!/bin/sh\n" + prefix))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    repo, _ = create_toy_repo(tmp_path)
    collect_preflight(repo)
    assert log.read_text().splitlines() == ["--version", "--version"]

    def remedy(prefix: str) -> str:
        return next(f.remedy for f in collect_preflight(repo) if f.message.startswith(prefix))

    def run(command: str) -> None:
        for part in command.split(" && "):
            words = shlex.split(part)
            assert words.pop(0) == "orch"
            assert main(words) == 0

    run(remedy("check command:").replace("<check command>", "true"))
    run(remedy("codex sign-in:"))
    run(remedy("anthropic sign-in:"))
    for provider in ("codex", "anthropic"):
        billing = remedy(f"{provider}/* billing:")
        # The recorded posture carries the class and the policy pages already.
        assert "<" not in billing, billing
        run(billing)
    run(remedy("build route:"))
    run(remedy("reviewer route:"))
    run(remedy("reviewer route:"))
    while True:
        quota = [
            f for f in collect_preflight(repo) if f.severity == "FAIL" and " quota:" in f.message
        ]
        if not quota:
            break
        run(quota[0].remedy.replace("<number from 0 to 100>", "80"))
    remaining = [f.message for f in collect_preflight(repo) if f.severity == "FAIL"]
    assert remaining == ["scheduler: not running"]
    # The walkthrough's scheduler step starts a detached scheduler and returns.
    scheduler_command = shlex.split(remedy("scheduler:"))
    assert scheduler_command.pop(0) == "orch"
    assert scheduler_command == ["scheduler", "start"]
    assert main(scheduler_command) == 0
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            failures = [f for f in collect_preflight(repo) if f.severity == "FAIL"]
            if not failures:
                break
            time.sleep(0.2)
        assert not failures
    finally:
        from saberops.capacity.loop import stop_scheduler
        from saberops.db import Database

        stop_scheduler(Database())


@pytest.mark.packaged_routing_default
def test_independent_reviewer_refusal_names_the_alternative(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """H48/ADR-0106: the refusal names a route, never a placeholder to guess.

    H37's owner selected a reviewer whose model equalled the build route and
    preflight only said "reviewer is not independent of the build route" with
    ``'<independent-binding-id>'`` to guess.  The remedy now names the cheapest
    independent CHECK binding, and running it clears the finding.
    """
    import shlex

    from lifecycle_rig import build_lifecycle_rig

    from saberops.cli import main
    from saberops.db import Database
    from saberops.preflight import collect_preflight
    from saberops.service import OrchestratorService

    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    OrchestratorService(db=Database()).set_reviewer_binding(
        "discovered-binding:reviewer:codex-chatgpt-account:gpt-5.6-terra"
    )
    finding = next(
        item
        for item in collect_preflight(rig.repo)
        if item.message == "reviewer is not independent of the build route"
    )
    assert "<" not in finding.remedy
    assert "orch reviewer select" in finding.remedy
    # The cheapest independent route wins over Anthropic's larger model.
    assert "discovered-binding:reviewer:opencode-account:opencode-go/deepseek-v4-flash" in (
        finding.remedy
    )

    command = shlex.split(finding.remedy)
    assert command.pop(0) == "orch"
    assert main(command) == 0
    assert not [
        item
        for item in collect_preflight(rig.repo)
        if item.message.startswith("reviewer is not independent")
    ]


def test_mcp_preflight_uses_same_findings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from saberops import preflight
    from saberops.mcp.tools import ServerContext, build_default_registry

    expected = [preflight.Finding("FAIL", "check missing", "orch project set-gate")]
    monkeypatch.setattr(preflight, "collect_preflight", lambda repo, db: expected)
    registry = build_default_registry(ServerContext(db_path=tmp_path / "owner.db"))
    payload = registry.call("preflight", {"repo": str(tmp_path)})
    assert payload["ready"] is False
    assert payload["findings"] == [
        {"severity": "FAIL", "message": "check missing", "remedy": "orch project set-gate"}
    ]


def test_preflight_cli_serializes_shared_results(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import json

    from saberops import preflight
    from saberops.cli import main

    expected = [preflight.Finding("FAIL", "check missing", "orch project set-gate")]
    monkeypatch.setattr(preflight, "collect_preflight", lambda repo, db: expected)
    assert main(["preflight", "--repo", str(tmp_path), "--json"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert not output["ready"] and output["findings"][0]["remedy"] == "orch project set-gate"


def test_login_remedy_refreshes_evidence_after_signin() -> None:
    from saberops.preflight import sign_in_remedy

    assert sign_in_remedy("codex", "NOT_AUTHENTICATED", "codex-chatgpt-account") == (
        "codex login && orch access test codex-chatgpt-account"
    )
    assert sign_in_remedy("codex", "NO_EVIDENCE", "codex-chatgpt-account") == (
        "orch access test codex-chatgpt-account"
    )


def test_opencode_login_remedy_does_not_require_a_first_run() -> None:
    """A7: the check must not claim only a run can prove OpenCode sign-in.

    The v2.3 ``auth list`` probe makes ``orch access test`` a zero-inference
    check, and an attended run proceeds even when the probe cannot read a
    verdict.  The remedy must say that instead of implying a broken login.
    """
    from saberops.preflight import sign_in_remedy

    remedy = sign_in_remedy("opencode", "INSUFFICIENT_EVIDENCE", "opencode-account")
    assert "orch access test opencode-account" in remedy
    assert "does not block an attended run" in remedy
    assert "only by a first successful run" not in remedy


def test_quota_status_does_not_call_fresh_evidence_stale() -> None:
    """A7: a fresh observation that the pool policy cannot use is not "stale".

    The caller appends the age, so a fresh row must never produce
    ``stale (age 0s)`` -- the condition is unusable evidence, not staleness.
    """
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from saberops.preflight import quota_status

    now = datetime.now(UTC)
    decision = SimpleNamespace(eligible=False, reason="QUOTA_EVIDENCE_REQUIRED")
    fresh = SimpleNamespace(updated_at=now.isoformat(), freshness="FRESH")
    stale = SimpleNamespace(updated_at=now.isoformat(), freshness="STALE")

    assert quota_status(decision, [fresh], now) == (
        False,
        "unusable evidence for this pool",
    )
    assert quota_status(decision, [stale], now) == (False, "stale")
    assert quota_status(decision, [], now) == (False, "missing")


def test_billing_remedy_names_the_recorded_class_and_policy_pages() -> None:
    """D11: no unexplained placeholders when the plan registry already knows them."""
    from saberops.preflight import _posture_verify_remedy

    remedy = _posture_verify_remedy("codex")
    assert remedy.startswith("orch posture verify codex --class A --url ")
    assert "learn.chatgpt.com" in remedy
    assert "<" not in remedy

    unknown = _posture_verify_remedy("nobody/never-heard-of-it")
    assert "--class '<A if this use is included in a plan you already pay for>'" in unknown
    assert "--url '<the page on your plan that says so>'" in unknown


def test_disk_finding_reads_in_gigabytes_and_the_step_quotes_only_the_failure() -> None:
    """D11: an OK filesystem must never read like part of a disk problem."""
    from saberops.preflight import Finding
    from saberops.walkthrough import _steps_from_findings

    target = "/p"
    findings = [
        Finding("OK", "target/gate: /p (filesystem mounted at /, probe /p): "
                       "18.6 GB available (18600000000 bytes); "
                       "12.4 GB required (12400000000 bytes)"),
        Finding("FAIL", "scratch: /s (filesystem mounted at /s, probe /s): "
                        "0.4 GB available (400000000 bytes); "
                        "12.4 GB required (12400000000 bytes)",
                "export SABEROPS_GATE_TMP=/path/on/a/filesystem/with/free/space"),
    ]
    steps = _steps_from_findings(findings)
    assert len(steps) == 1
    disk = steps[0]
    assert disk.key == "disk"
    assert "0.4 GB available" in disk.detail
    assert "18.6 GB" not in disk.detail
    assert target not in disk.detail


# ---------------------------------------------------------------------------
# --- folded from tests/test_f19_scout_jobs.py (F19) ---
# ---------------------------------------------------------------------------

REPORT_TEXT = """\
## Summary
The retry helper is safe to reuse; no change is required.

## Findings
- `app.py:greet` already returns the greeting the task expects.
- No caller depends on the old signature.
"""


DECISION_REPORT_TEXT = """\
## Summary
Two storage layouts are plausible.

## Findings
- The current store keeps per-project evidence beside the owner database.

## Owner decisions
- Keep per-project evidence folders or move them under one shared root?
"""


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _tick(db: Database) -> None:
    from saberops.capacity.loop import run_scheduler_loop

    readiness = ReadinessService.for_owner_state(owner_state_dir())
    run_scheduler_loop(db, once=True, readiness_service=readiness)


def _run_scout(rig: RigEnvironment, *, report_text: str = REPORT_TEXT) -> tuple[str, str]:
    """Submit one scout, dispatch it, and wait for its run to finish."""
    rig.set_worker_mode("commit", report_text=report_text)
    db = rig.db()
    submitted = submit_job(db, repo=rig.repo, goal="Check the retry helper", kind="SCOUT")
    assert submitted.created is True
    assert submitted.job.kind is JobKind.SCOUT
    _tick(db)
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    run = rig.wait_for_run(job.current_run_id, timeout=30.0)
    assert run.status == RunStatus.COMPLETED, run.result_summary
    _tick(db)
    return submitted.job.job_id, run.id


def _scout_report(db: Database, job_id: str) -> dict[str, Any]:
    from saberops.scout import latest_report

    report = latest_report(db, job_id)
    assert report is not None
    return report


@pytest.mark.packaged_routing_default
def test_scout_job_finishes_with_a_report_and_no_commit(rig: RigEnvironment) -> None:
    """Read-only scout: report saved in the job folder, no commit, no accept."""
    db = rig.db()
    job_id, run_id = _run_scout(rig)

    job = get_job(db, job_id)
    assert job is not None
    # A scout enforces read-only itself: the caller did not have to ask.
    assert job.requirements.read_only is True
    assert "read_only" in job.requirements.required_capabilities
    assert job.state is JobState.SUCCEEDED

    assert db.get_run(run_id) is not None
    attempts = db.get_attempts_for_run(run_id)
    assert attempts and attempts[-1].commit_sha is None
    # Enforced read-only routing picked the provider whose CLI supports it.
    assert attempts[-1].provider == "codex"
    assert _git(rig.repo, "rev-parse", "HEAD") == rig.base_sha
    assert not (rig.repo / "fake_worker_output.txt").exists()
    assert db.get_reviews_for_run(run_id) == []

    report = _scout_report(db, job_id)
    path = Path(str(report["report_path"]))
    assert path.is_file()
    assert path.parent == db.db_path.parent / "jobs" / run_id
    body = path.read_text(encoding="utf-8")
    assert "The retry helper is safe to reuse" in body
    assert report["summary"]
    assert any("app.py:greet" in finding for finding in report["findings"])
    assert report["violations"] == []
    assert _run_event_kinds(db, run_id, "run_completed")


def _run_event_kinds(db: Database, run_id: str, kind: str) -> list[str]:
    return [event.event_type for event in db.get_events_by_type(run_id, kind)]


@pytest.mark.packaged_routing_default
def test_scout_attempted_edit_is_discarded_and_recorded(rig: RigEnvironment) -> None:
    """A write during a read-only scout is refused, discarded and recorded."""
    rig.set_worker_mode("commit", ignore_read_only=True, report_text=REPORT_TEXT)
    db = rig.db()
    submitted = submit_job(db, repo=rig.repo, goal="Check the retry helper", kind="SCOUT")
    _tick(db)
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    run = rig.wait_for_run(job.current_run_id, timeout=30.0)
    assert run.status == RunStatus.COMPLETED, run.result_summary
    _tick(db)

    # No commit reached the repository, and the scratch copy was reset.
    assert _git(rig.repo, "rev-parse", "HEAD") == rig.base_sha
    attempts = db.get_attempts_for_run(run.id)
    assert attempts and attempts[-1].commit_sha is None
    assert attempts[-1].worktree_path
    scratch = Path(attempts[-1].worktree_path)
    assert _git(scratch, "status", "--porcelain") == ""

    violations = db.get_events_by_type(run.id, "scout_write_violation")
    assert violations, "the attempted edit must be recorded as a violation"
    payload = violations[-1].payload
    assert payload is not None
    assert "fake_worker_output.txt" in payload["changed_paths"]

    report = _scout_report(db, submitted.job.job_id)
    assert report["violations"], "the job record keeps the violation"


@pytest.mark.packaged_routing_default
def test_scout_report_decision_becomes_an_owner_question(rig: RigEnvironment) -> None:
    """A report's decisions section is never lost in prose."""
    job_id, run_id = _run_scout(rig, report_text=DECISION_REPORT_TEXT)
    _ = run_id
    queue = OwnerQuestionQueue()
    questions = queue.questions(status=QuestionStatus.OPEN)
    matched = [q for q in questions if q.request.run_id is not None]
    assert matched, "the report's decision must become an owner question"
    question = matched[0]
    assert question.request.decision_class is DecisionClass.OTHER
    assert question.answerable_by.value == "OWNER"
    assert question.request.key.startswith(f"scout:{job_id}:")
    assert "evidence folders" in question.request.subject.lower()

    # Idempotent: a second identical report does not duplicate the question.
    report = _scout_report(rig.db(), job_id)
    from saberops.scout import raise_decision_questions

    again = raise_decision_questions(
        job_id=job_id,
        run_id=str(report["run_id"]),
        report_path=str(report["report_path"]),
        decisions=tuple(str(item) for item in report["decisions"]),
    )
    assert list(again) == [question.question_id]


@pytest.mark.packaged_routing_default
def test_catch_up_and_wait_job_show_the_report(rig: RigEnvironment) -> None:
    """A fresh session retrieves the scout report from saved records."""
    job_id, _run_id = _run_scout(rig)
    db = rig.db()
    context = ServerContext(
        db_path=db.db_path,
        questions_store=owner_state_dir() / "questions.json",
    )
    registry = build_default_registry(context)

    caught = registry.call("catch_up", {"job_id": job_id})
    report = caught["report"]
    assert report and Path(str(report["report_path"])).is_file()
    assert report["summary"]
    assert caught["next_action"]["action"] == "read_scout_report"
    assert caught["next_action"]["promote_command"] == f"orch promote-scout {job_id}"

    waited = registry.call("wait_job", {"job_id": job_id, "timeout_seconds": 0})
    assert waited["outcome"] == "final"
    assert waited["job"]["report"]["report_path"] == report["report_path"]

    fetched = registry.call("get_job", {"job_id": job_id})
    assert fetched["job"]["report"]["summary"] == report["summary"]
    assert fetched["result"]["candidate_sha"] is None
    assert fetched["result"]["owner_action"] is None


@pytest.mark.packaged_routing_default
def test_promotion_starts_a_build_job_carrying_the_report(rig: RigEnvironment) -> None:
    """Promotion copies the report into a new build job and records lineage."""
    job_id, _run_id = _run_scout(rig)
    db = rig.db()
    result = promote_scout(
        db,
        scout_job_id=job_id,
        goal="Apply the recommended reuse",
        idempotency_key="promote-once",
    )
    assert result.created is True
    promoted = result.job
    assert promoted.kind is JobKind.BUILD
    assert promoted.requirements.read_only is False
    assert "Apply the recommended reuse" in promoted.goal
    assert f"[SCOUT REPORT from job {job_id}]" in promoted.goal
    assert "The retry helper is safe to reuse" in promoted.goal

    from saberops.jobs import store

    new_events = store.list_events(db, promoted.job_id)
    lineage = [e for e in new_events if e["kind"] == "promoted_from_scout"]
    assert lineage and json.loads(lineage[-1]["payload_json"])["scout_job_id"] == job_id
    old_events = store.list_events(db, job_id)
    assert any(e["kind"] == "scout_promoted" for e in old_events)

    replay = promote_scout(
        db,
        scout_job_id=job_id,
        goal="Apply the recommended reuse",
        idempotency_key="promote-once",
    )
    assert replay.created is False and replay.job.job_id == promoted.job_id


@pytest.mark.packaged_routing_default
def test_a_succeeded_scout_satisfies_its_dependants(rig: RigEnvironment) -> None:
    """A scout has no candidate to accept, so completion unblocks dependants."""
    db = rig.db()
    scout_id, _run_id = _run_scout(rig)
    rig.set_worker_mode("commit", report_text=REPORT_TEXT)
    dependant = submit_job(
        db,
        repo=rig.repo,
        goal="Use the scout findings",
        depends_on=(scout_id,),
    )
    assert dependant.created is True
    scout = get_job(db, scout_id)
    assert scout is not None
    blockers = dependency_blockers(db, [dependant.job])
    assert blockers == {}, "a completed scout must not leave a dependant parked"


@pytest.mark.packaged_routing_default
def test_mcp_submit_job_accepts_the_scout_kind(rig: RigEnvironment) -> None:
    """The MCP surface exposes the job kind and enforces read-only at submit."""
    db = rig.db()
    lease = OrchestratorLease(rig.state_home / "saberops" / "scout-lease.json", holder="f19")
    lease.acquire()
    context = ServerContext(
        db_path=db.db_path,
        questions_store=owner_state_dir() / "questions.json",
        lease=lease,
    )
    registry = build_default_registry(context)
    submitted = registry.call(
        "submit_job",
        {"repo": str(rig.repo), "goal": "Investigate the greeting", "kind": "SCOUT"},
    )
    assert submitted["job"]["kind"] == "SCOUT"
    job = get_job(db, submitted["job_id"])
    assert job is not None and job.requirements.read_only is True
    assert "read_only" in job.requirements.required_capabilities


@pytest.mark.packaged_routing_default
def test_plan_lane_kind_scout_unblocks_its_dependant_with_the_report(
    rig: RigEnvironment,
) -> None:
    """A scout lane's report is attached to the lanes that depend on it."""
    from saberops.capacity.loop import run_scheduler_loop
    from saberops.mcp.lease import OrchestratorLease
    from saberops.plan_runner import get_plan, project_plan, submit_plan_file

    lease = OrchestratorLease()
    assert lease.acquire() is True
    try:
        rig.set_worker_mode("commit", report_text=REPORT_TEXT)
        plan_text = "\n".join(
            [
                "# SaberOps plan: f19-rig",
                "",
                "```plan",
                json.dumps({"format": "saberops-plan/1", "plan_id": "f19-rig", "base": "main"}),
                "```",
                "",
                "## Wave 0",
                "",
                "### A. Inspect the helper",
                "",
                "- **Why:** the dependant needs the answer.",
                "- **Do:** inspect the retry helper.",
                "- **Out of scope:** none",
                "- **Done when:**",
                "  - a report exists",
                "- **Needs:** none",
                "",
                "```plan",
                json.dumps(
                    {
                        "id": "A",
                        "wave": "0",
                        "depends_on": [],
                        "run": "job",
                        "kind": "scout",
                    },
                    sort_keys=True,
                ),
                "```",
                "",
                "### B. Use the findings",
                "",
                "- **Why:** apply what the scout learned.",
                "- **Do:** apply the recommendation.",
                "- **Out of scope:** none",
                "- **Done when:**",
                "  - the recommendation is applied",
                "- **Needs:** A",
                "",
                "```plan",
                json.dumps(
                    {
                        "id": "B",
                        "wave": "0",
                        "depends_on": ["A"],
                        "run": "job",
                        "size": "S",
                        "effort": "low",
                    },
                    sort_keys=True,
                ),
                "```",
                "",
            ]
        )
        plan_path = rig.repo / "PLAN.md"
        plan_path.write_text(plan_text, encoding="utf-8")
        _git(rig.repo, "add", "PLAN.md")
        _git(rig.repo, "commit", "-m", "plan: f19 rig")
        db = rig.db()
        submission = submit_plan_file(
            db, repo=rig.repo, plan_path=plan_path, owner_initiated=True
        )
        assert submission.submitted == ("A",)
        plan = get_plan(db, "f19-rig")
        assert plan is not None
        view = project_plan(db, plan).view("A")
        assert view is not None and view.job_id is not None
        scout = get_job(db, view.job_id)
        assert scout is not None and scout.kind is JobKind.SCOUT

        tick = run_scheduler_loop(
            db,
            once=True,
            readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
        )
        assert tick is not None and tick.ran
        scout = get_job(db, scout.job_id)
        assert scout is not None and scout.current_run_id is not None
        run = rig.wait_for_run(scout.current_run_id, timeout=30.0)
        assert run.status == RunStatus.COMPLETED, run.result_summary

        # The next tick reconciles the scout job and submits the dependant.
        tick = run_scheduler_loop(
            db,
            once=True,
            readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
            run_launcher=lambda job, decision, run_id: run_id,
        )
        assert tick is not None and tick.ran
        plan = get_plan(db, "f19-rig")
        assert plan is not None
        dependant_view = project_plan(db, plan).view("B")
        assert dependant_view is not None and dependant_view.job_id is not None
        dependant = get_job(db, dependant_view.job_id)
        assert dependant is not None and dependant.kind is JobKind.BUILD
        assert "The retry helper is safe to reuse" in dependant.goal
        assert f"[SCOUT REPORT from lane A (job {scout.job_id})]" in dependant.goal

        with db.owner_db._get_connection() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM plan_events WHERE plan_id = ?"
                " AND lane_id = 'B' AND kind = 'plan_lane_submitted'",
                ("f19-rig",),
            ).fetchall()
        assert rows
        payload = json.loads(str(rows[-1]["payload_json"]))
        assert payload["kind"] == "BUILD"
        assert payload["scout_reports"] == [
            {
                "lane_id": "A",
                "job_id": scout.job_id,
                "report_path": payload["scout_reports"][0]["report_path"],
                "report_digest": payload["scout_reports"][0]["report_digest"],
            }
        ]
    finally:
        lease.release()


@pytest.mark.packaged_routing_default
def test_plan_format_accepts_kind_scout_and_keeps_old_hashes() -> None:
    """The plan format carries `kind`, and a pre-F19 revision still verifies."""
    from saberops.plan_file import parse_plan_file, validate_plan
    from saberops.project_scope.plan_store import (
        PlanRevision,
        PlanTaskDef,
        compute_revision_hash,
    )

    text = "\n".join(
        [
            "# SaberOps plan: kinds",
            "",
            "```plan",
            json.dumps({"format": "saberops-plan/1", "plan_id": "kinds"}),
            "```",
            "",
            "### S. Scout lane",
            "",
            "- **Why:** answer a question.",
            "- **Do:** investigate.",
            "- **Out of scope:** none",
            "- **Done when:**",
            "  - a report exists",
            "- **Needs:** none",
            "",
            "```plan",
            json.dumps({"id": "S", "depends_on": [], "run": "job", "kind": "scout"}),
            "```",
            "",
        ]
    )
    parsed = parse_plan_file(text)
    validate_plan(parsed)
    assert parsed.lanes[0].kind == "scout"
    assert parsed.to_tasks()[0].kind == "scout"
    assert parsed.to_tasks()[0].as_dict()["kind"] == "scout"

    # A format-2 revision stored before F19 hashed no `kind` key; the default
    # job task must produce exactly that hash again.
    created = "2026-11-19T00:00:00+00:00"
    legacy_task = PlanTaskDef(task_id="A", title="Legacy")
    assert "kind" not in legacy_task.as_dict()
    legacy_hash = compute_revision_hash(
        "v1", "p", (legacy_task,), created, format_version=2, plan_id="p", base="main"
    )
    revision = PlanRevision(
        version="v1",
        project_id="p",
        tasks=(legacy_task,),
        created_at=created,
        sha256=legacy_hash,
        plan_id="p",
        base="main",
        format_version=2,
    )
    assert revision.verify() is True


@pytest.mark.packaged_routing_default
def test_empty_report_is_refused_and_a_report_indexes_its_sections(tmp_path: Path) -> None:
    """The completion rule is "non-empty report"; parsing is deterministic."""
    with pytest.raises(ValueError):
        write_report(
            tmp_path,
            run_id="run-1",
            job_id="job-1",
            goal="ask",
            provider="codex",
            model="m",
            body="   \n\n ",
        )
    parsed = parse_report(REPORT_TEXT)
    assert parsed["summary"].startswith("The retry helper")
    assert len(parsed["findings"]) == 2
    parsed_decisions = parse_report(DECISION_REPORT_TEXT)
    assert parsed_decisions["decisions"] == (
        "Keep per-project evidence folders or move them under one shared root?",
    )
    assert SCOUT_REPORT_EVENT == "scout_report"


# ---------------------------------------------------------------------------
# --- folded from tests/test_f27_cheap_scout.py (F27) ---
# ---------------------------------------------------------------------------

CHEAP_CODEX = "codex/gpt-5.6-luna"


NORMAL_CODEX = "codex/gpt-5.6-terra"


EXPLICIT_CODEX = "codex/gpt-5.6-sol"


_f27_REPORT_TEXT = """\
## Summary
The helper is safe to reuse.

## Findings
- It has one caller.
"""


@pytest.fixture()
def _f27_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _add_routes(*candidate_ids: str) -> None:
    payload = load_effective_routing_payload()
    for candidate_id in candidate_ids:
        payload = add_candidate_to_chain(payload, role="WORKER", candidate_id=candidate_id)
    save_user_routing(payload)


def _f27_tick(db: Database) -> object:
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    return run_scheduler_loop(db, once=True, readiness_service=readiness)


def _run_job(
    _f27_rig: RigEnvironment,
    *,
    kind: JobKind = JobKind.SCOUT,
    size_hint: str | None = None,
    effort: Effort | None = None,
) -> tuple[str, str, str, str]:
    """Submit and finish one job; return (job_id, run_id, provider, model)."""
    _f27_rig.set_worker_mode("commit", report_text=_f27_REPORT_TEXT)
    db = _f27_rig.db()
    submitted = submit_job(
        db,
        repo=_f27_rig.repo,
        goal="Check whether the helper is reusable",
        kind=kind,
        requirements=JobRequirements(size_hint=size_hint, effort=effort),
    )
    assert submitted.created is True
    _f27_tick(db)
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    run = _f27_rig.wait_for_run(job.current_run_id, timeout=90.0)
    assert run.status == RunStatus.COMPLETED, run.result_summary
    attempts = db.get_attempts_for_run(run.id)
    assert attempts
    attempt = attempts[-1]
    _f27_tick(db)
    return submitted.job.job_id, run.id, attempt.provider, attempt.model


def _queued_scout(
    _f27_rig: RigEnvironment,
    job_id: str,
    *,
    effort: Effort | None = None,
    size_hint: str | None = None,
) -> Job:
    now = datetime.now(UTC).isoformat()
    return Job(
        job_id=job_id,
        idempotency_key=None,
        caller_id="f27-test",
        repo=str(_f27_rig.repo),
        base_ref="HEAD",
        base_sha=_f27_rig.base_sha,
        goal="Cheap scout admission check",
        acceptance=None,
        requirements=JobRequirements(effort=effort, size_hint=size_hint),
        priority=Priority.NORMAL,
        kind=JobKind.SCOUT,
        state=JobState.QUEUED,
        waiting_reason=WaitingReason.NEW,
        created_at=now,
        updated_at=now,
        request_digest=f"f27-digest-{job_id}",
    )


@pytest.mark.packaged_routing_default
def test_default_scout_uses_the_cheapest_codex_model(_f27_rig: RigEnvironment) -> None:
    _add_routes(CHEAP_CODEX)
    job_id, _, provider, model = _run_job(_f27_rig)

    assert (provider, model) == ("codex", "gpt-5.6-luna")
    db = _f27_rig.db()
    job = get_job(db, job_id)
    assert job is not None and job.kind is JobKind.SCOUT
    usage = job_usage_view(db, job)
    assert usage["subscriptions"]
    assert usage["subscriptions"][0]["subscription"] == "codex"


@pytest.mark.packaged_routing_default
def test_scout_without_stated_effort_records_low(_f27_rig: RigEnvironment) -> None:
    """Covers: H8 (a scout's unstated effort is the cheap default ``low``)."""
    _add_routes(CHEAP_CODEX)
    db = _f27_rig.db()
    submitted = submit_job(
        db,
        repo=_f27_rig.repo,
        goal="Check whether the helper is reusable",
        kind=JobKind.SCOUT,
    )
    assert submitted.job.requirements.effort is Effort.low
    assert submitted.job.requirements.read_only is True


@pytest.mark.packaged_routing_default
def test_low_effort_build_job_prefers_the_cheapest_model(_f27_rig: RigEnvironment) -> None:
    """Covers: H8 (``effort: low`` prefers the cheap model on any job)."""
    _add_routes(CHEAP_CODEX)

    _, _, provider, model = _run_job(_f27_rig, kind=JobKind.BUILD, effort=Effort.low)

    # The rig's build chain keeps its ordinary head (codex/gpt-5.6-terra) and
    # the cheap model of each subscription as fallbacks.
    assert is_cheap_scout_model(provider, model)
    assert (provider, model) != ("codex", "gpt-5.6-terra")


@pytest.mark.packaged_routing_default
def test_medium_effort_build_job_keeps_the_ordinary_build_route(
    _f27_rig: RigEnvironment,
) -> None:
    """A job that does not state ``low`` never takes the cheap preference."""
    _add_routes(CHEAP_CODEX)

    _, _, _, model = _run_job(_f27_rig, kind=JobKind.BUILD, effort=Effort.medium)

    assert model == "gpt-5.6-terra"


@pytest.mark.packaged_routing_default
def test_high_effort_scout_keeps_the_ordinary_build_route(_f27_rig: RigEnvironment) -> None:
    """Covers: H8 (a scout with ``effort: high`` does not run cheap)."""
    _add_routes(CHEAP_CODEX)

    _, _, _, model = _run_job(_f27_rig, effort=Effort.high)

    assert model == "gpt-5.6-terra"


@pytest.mark.packaged_routing_default
def test_medium_effort_scout_keeps_the_ordinary_build_route(
    _f27_rig: RigEnvironment,
) -> None:
    """Only ``low`` opts in: an explicit higher effort is a planner judgment."""
    _add_routes(CHEAP_CODEX)

    _, _, _, model = _run_job(_f27_rig, effort=Effort.medium)

    assert model == "gpt-5.6-terra"


@pytest.mark.packaged_routing_default
def test_explicit_project_scout_route_wins(_f27_rig: RigEnvironment) -> None:
    _add_routes(CHEAP_CODEX, EXPLICIT_CODEX)
    set_project_scout_route(_f27_rig.repo, EXPLICIT_CODEX)

    _, _, provider, model = _run_job(_f27_rig)

    assert (provider, model) == ("codex", "gpt-5.6-sol")


@pytest.mark.packaged_routing_default
def test_build_route_override_disables_the_cheap_default(_f27_rig: RigEnvironment) -> None:
    _add_routes(CHEAP_CODEX)
    set_project_scout_route(_f27_rig.repo, "build")

    _, _, _, model = _run_job(_f27_rig)

    assert model == "gpt-5.6-terra"


@pytest.mark.packaged_routing_default
def test_large_scout_keeps_the_ordinary_build_route(_f27_rig: RigEnvironment) -> None:
    _add_routes(CHEAP_CODEX)

    _, _, _, model = _run_job(_f27_rig, size_hint="L")

    assert model == "gpt-5.6-terra"


@pytest.mark.packaged_routing_default
def test_parallel_scouts_respect_the_global_admission_ceiling(_f27_rig: RigEnvironment) -> None:
    _add_routes(CHEAP_CODEX)
    db = _f27_rig.db()
    queued = (
        _queued_scout(_f27_rig, "job-f27-a"),
        _queued_scout(_f27_rig, "job-f27-b"),
    )
    from saberops.capacity.scheduler import DispatchDecision, WaitDecision, schedule
    from saberops.capacity.snapshot import effective_quota_states
    from saberops.control_plane.policy import load_control_plane_policy

    decisions = schedule(
        now=datetime.now(UTC),
        queued=queued,
        routing_snapshot=load_effective_routing(),
        policy=load_control_plane_policy(),
        quota_states=effective_quota_states(db),
        global_slot_limit=1,
    )

    dispatched = [d for d in decisions if isinstance(d, DispatchDecision)]
    waited = [d for d in decisions if isinstance(d, WaitDecision)]
    assert len(dispatched) == 1
    assert len(waited) == 1
    assert waited[0].reason == WaitingReason.CONCURRENCY.value
    assert dispatched[0].candidate.model == "gpt-5.6-luna"

    # Without the ceiling, both scouts are admitted in the same tick and both
    # use the cheap model; no new admission path is involved.
    parallel = schedule(
        now=datetime.now(UTC),
        queued=queued,
        routing_snapshot=load_effective_routing(),
        policy=load_control_plane_policy(),
        quota_states=effective_quota_states(db),
    )
    parallel_dispatched = [d for d in parallel if isinstance(d, DispatchDecision)]
    assert len(parallel_dispatched) == 2
    assert [d.candidate.model for d in parallel_dispatched] == [
        "gpt-5.6-luna",
        "gpt-5.6-luna",
    ]


@pytest.mark.packaged_routing_default
def test_project_cli_sets_and_clears_the_scout_route(_f27_rig: RigEnvironment) -> None:
    from saberops.cli import main as cli_main
    from saberops.project_settings import load_project_settings

    assert (
        cli_main(
            ["project", "set-scout-route", "--repo", str(_f27_rig.repo), EXPLICIT_CODEX]
        )
        == 0
    )
    assert load_project_settings(_f27_rig.repo).scout_route == EXPLICIT_CODEX
    from saberops.run_creation import effective_policy_summary

    summary = effective_policy_summary(_f27_rig.repo)
    assert summary["scout_route"] == EXPLICIT_CODEX
    assert summary["scout_route_explicit"] is True
    assert cli_main(["project", "set-scout-route", "--repo", str(_f27_rig.repo), "nope"]) == 1
    assert load_project_settings(_f27_rig.repo).scout_route == EXPLICIT_CODEX
    assert cli_main(["project", "clear-scout-route", "--repo", str(_f27_rig.repo)]) == 0
    assert load_project_settings(_f27_rig.repo).scout_route is None


@pytest.mark.packaged_routing_default
def test_direct_scout_run_states_low_effort(_f27_rig: RigEnvironment) -> None:
    """Covers: H8 (a direct scout run defaults to ``effort: low``)."""
    from saberops.run_creation import RunRequest, resolve_effective_run_config

    scout = resolve_effective_run_config(
        RunRequest(task="Survey the helper", repo_path=_f27_rig.repo, kind="scout")
    )
    assert scout.effort == "low"
    build = resolve_effective_run_config(
        RunRequest(task="Change the helper", repo_path=_f27_rig.repo)
    )
    assert build.effort is None


@pytest.mark.packaged_routing_default
def test_cheap_family_matching_and_scout_order_are_deterministic() -> None:
    assert is_cheap_scout_model("codex", "gpt-6-luna")
    assert is_cheap_scout_model("codex", "gpt-5.6-luna")
    assert not is_cheap_scout_model("codex", "gpt-5.6-terra")
    assert is_cheap_scout_model("anthropic", "claude-haiku-5-5")
    assert is_cheap_scout_model("opencode", "opencode-go/deepseek-v4.1-flash")
    assert is_cheap_scout_model("opencode", "opencode-go/deepseek-v4-flash")
    assert not is_cheap_scout_model("opencode", "opencode/openai/gpt-5.6")
    assert not is_cheap_scout_model("opencode", "opencode-go/deepseek-v4-pro")
    assert subscription_key("opencode", "opencode-go/deepseek-v4-flash") == "opencode:opencode-go"
    assert subscription_key("opencode", "opencode/openai/gpt-5.6") == "opencode:opencode"
    assert subscription_key("codex", "gpt-5.6-luna") == "codex"

    from saberops.models import WorkerCandidate

    chain = [
        WorkerCandidate(provider="opencode", model="opencode-go/deepseek-v4-pro"),
        WorkerCandidate(provider="codex", model="gpt-5.6-terra"),
        WorkerCandidate(provider="opencode", model="opencode-go/deepseek-v4-flash"),
        WorkerCandidate(provider="codex", model="gpt-5.6-luna"),
    ]
    ordered = order_candidates_for_scout(
        chain, route="cheap", requirements=JobRequirements(effort=Effort.low)
    )
    assert [(c.provider, c.model) for c in ordered] == [
        ("opencode", "opencode-go/deepseek-v4-flash"),
        ("codex", "gpt-5.6-luna"),
        ("opencode", "opencode-go/deepseek-v4-pro"),
        ("codex", "gpt-5.6-terra"),
    ]
    # H8: a run that does not state ``low`` keeps the ordinary build route; a
    # direct run's frozen effort string stands in for the requirement.
    assert order_candidates_for_scout(chain, route="cheap") == chain
    assert order_candidates_for_scout(chain, route="cheap", effort="low") == ordered
    assert order_candidates_for_scout(chain, route="cheap", effort="high") == chain
    assert order_candidates_for_scout(chain, route="build") == chain


# ---------------------------------------------------------------------------
# --- folded from tests/test_h36_upgrade.py (H36) ---
# ---------------------------------------------------------------------------

JOB_TIMEOUT_SECONDS = 120.0


@pytest.mark.packaged_routing_default
@pytest.mark.slow
@dataclass(frozen=True)
class NoticeRow:
    """One migration notice an old store surface must print exactly once.

    ``probe`` runs on the restored store and returns every notice text it saw;
    ``expected`` is the fragment that identifies this row's notice.  A lane
    adds the row when it removes the surface, never before.
    """

    key: str
    lane: str
    surface: str
    expected: str
    probe: Callable[[Pre11Store], list[str]]


#: The stable fragment of H22's one-shot migration notice.
AUTHORITY_FOLD_NOTICE = "authority preset 'autonomous' is folded into the owner mode"


def _probe_authority_fold(store: Pre11Store) -> list[str]:
    """H22: the authority preset is folded into the owner mode, once."""
    del store
    settings = load_owner_mode_settings()
    notice = settings.notice or ""
    return [AUTHORITY_FOLD_NOTICE] if AUTHORITY_FOLD_NOTICE in notice else []


def _probe_orchestrator_retired(store: Pre11Store) -> list[str]:
    """H3: the in-engine orchestrator selection is ignored, once."""
    del store
    printed = io.StringIO()
    with redirect_stderr(printed):
        load_owner_bindings()
    text = printed.getvalue()
    return [RETIRED_SELECTION_NOTICE] if RETIRED_SELECTION_NOTICE in text else []


def _probe_cline_route(store: Pre11Store) -> list[str]:
    """H17: the retired Cline route is dropped on load, with one notice."""
    del store
    snapshot = load_effective_routing()
    return [RETIRED_ROUTE_NOTICE] if RETIRED_ROUTE_NOTICE in "\n".join(
        snapshot.notices
    ) else []


#: H22 (authority presets), H3 (orchestrator binding) and H17 (Cline route) add
#: their rows; H4 (review knobs), H7 (recovery verbs) and H9 (view names)
#: follow.
NOTICE_ROWS: tuple[NoticeRow, ...] = (
    NoticeRow(
        key="authority-fold",
        lane="H22",
        surface="config/saberops/authority.json",
        expected=AUTHORITY_FOLD_NOTICE,
        probe=_probe_authority_fold,
    ),
    NoticeRow(
        key="orchestrator-retired",
        lane="H3",
        surface="config/saberops/bindings.json",
        expected=RETIRED_SELECTION_NOTICE,
        probe=_probe_orchestrator_retired,
    ),
    NoticeRow(
        key="cline-route",
        lane="H17",
        surface="config/saberops/routing.json",
        expected=RETIRED_ROUTE_NOTICE,
        probe=_probe_cline_route,
    ),
)


def current_code_notices(store: Pre11Store) -> list[str]:
    """Return every migration notice the current code prints for this store.

    The owner-mode migration writes its v2 document on the first read, so this
    must run before the test reads the settings (the notice is one-shot).
    """
    notices: list[str] = []
    for row in NOTICE_ROWS:
        notices.extend(row.probe(store))
    return notices


def _run_job_to_acceptance(store: Pre11Store) -> None:
    db = store.db()
    submitted = submit_job(
        db,
        repo=str(store.repo),
        goal="Add a short greeting to the toy repository",
        acceptance="the check command passes and fake_worker_output.txt exists",
        idempotency_key="h36-upgrade-first-job",
    )
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        result = run_scheduler_loop(db, once=True, readiness_service=readiness)
        assert result is not None
        job = get_job(db, submitted.job.job_id)
        assert job is not None
        if job.state.value in {"SUCCEEDED", "FAILED", "CANCELLED"}:
            break
        time.sleep(0.05)
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.state.value == "SUCCEEDED", (
        None if job is None else (job.state, job.failure_reason)
    )
    assert job.current_run_id is not None
    accepted = AcceptEngine(db=db).accept_run(job.current_run_id)
    assert accepted.accepted, accepted
    assert (store.repo / "fake_worker_output.txt").is_file()


@pytest.mark.packaged_routing_default
@pytest.mark.slow
def test_pre_1_1_store_keeps_its_settings_and_runs_a_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = restore_pre_1_1_store(tmp_path, monkeypatch)

    # 0. The one-shot migration notices are collected on the first read.
    notices = current_code_notices(store)

    # 1. Every captured owner setting still reads back on the current code.
    mode_settings = load_owner_mode_settings()
    assert mode_settings.mode is OwnerMode.ASK_ME
    assert mode_settings.host_access is HostAccessMode.GOVERNED
    # The pre-1.1 effective permission was autonomous ∩ ask-me: start, gate,
    # review, and no autonomous recovery or acceptance.
    assert mode_settings.permissions.auto_start is True
    assert mode_settings.permissions.auto_retry is False
    assert mode_settings.permissions.auto_accept is False
    # H3 (ADR-0064) removed the in-engine orchestrator selection: the store
    # still loads and keeps its exact binding, and the ignored selection is
    # covered by the notice row collected above.
    bindings = load_owner_bindings()
    assert store.orchestrator_binding_id in {
        binding.binding_id for binding in bindings.registry.list_bindings()
    }
    settings = load_project_settings(store.repo)
    # H4 retires the review knobs: the store keeps its gate decision and the
    # retired review fields are ignored (review is mandatory on the new code).
    assert settings.gate_enabled is True
    assert not hasattr(settings, "review_mode")
    assert not hasattr(settings, "review_limit")
    routing = load_effective_routing_payload()
    routes = [
        route
        for group in routing["roles"].values()
        for entry in group
        for route in entry.get("routes", ())
    ]
    assert store.cline_route not in routes, routes

    # 2. The old store starts on the new code.  The scheduler is the one
    #    runtime item preflight reports; this test drives the same engine
    #    in-process (below), so it is the only expected FAIL here.
    failures = [
        finding
        for finding in collect_preflight(store.repo)
        if finding.severity == "FAIL" and not finding.message.startswith("scheduler:")
    ]
    assert failures == [], failures

    # 3. Each removed surface prints one notice; the table is the growth point.
    kinds = [row.key for row in NOTICE_ROWS]
    assert len(kinds) == len(set(kinds)), kinds
    for row in NOTICE_ROWS:
        assert notices.count(row.expected) == 1, (row.key, notices)

    # 4. And a rig job still runs to acceptance on the upgraded store.
    _run_job_to_acceptance(store)


@pytest.mark.packaged_routing_default
@pytest.mark.slow
def test_fixture_carries_every_surface_the_lanes_will_remove() -> None:
    """The fixture's own contents are the pre-1.1 surfaces, not code state."""
    import json

    from pre_1_1_store import FIXTURE_DIR

    manifest = json.loads((FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8"))
    surfaces = json.loads((FIXTURE_DIR / "surfaces.json").read_text(encoding="utf-8"))
    assert manifest["fake_mode"] is True
    assert manifest["contains"]["orchestrator_binding"]
    assert manifest["contains"]["cline_route"]
    assert manifest["contains"]["authority_preset"] == "autonomous"
    assert manifest["contains"]["review"]["limit"] == 5
    assert surfaces["old_views"]
    assert surfaces["old_recovery_verbs"]
    assert (FIXTURE_DIR / "state/saberops/orchestrator.db").is_file()
