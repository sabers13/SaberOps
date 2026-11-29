"""MCP contract/adversarial tests: D7 tools and the never-exposed invariants.

Covers the Step 014 authority boundary from the outside: the never-exposed
operations refuse with a distinct JSON-RPC code, mutating tools require the
single-writer lease, job submission accepts requirements but never
provider/model/billing fields, ``answer_question`` enforces the D6 authority
split, and ``propose_config_change`` validates without applying anything.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from lifecycle_rig import RigEnvironment, build_lifecycle_rig

from saberops.advisor import (
    ADVISOR_ADVICE_EVENT,
    ADVISOR_CALL_EVENT,
    ADVISOR_SKIPPED_EVENT,
    ADVISOR_UNAVAILABLE_EVENT,
    DEFAULT_ADVISOR_TIMEOUT_SECONDS,
    MAX_ADVISOR_POLL_SECONDS,
    AdvisorRefused,
    advisor_route_path,
    advisor_view_for_job,
    ask_advisor,
    load_advisor_route,
    set_advisor_route,
)
from saberops.capacity.loop import run_scheduler_loop
from saberops.config import (
    ConfigLedger,
    approve_config_proposal,
    current_workflow_settings,
    propose_config_change,
)
from saberops.db import current_iso_timestamp
from saberops.git import GitManager
from saberops.jobs import service as job_service
from saberops.jobs.models import Job
from saberops.jobs.service import JobDispatchSpec, get_job, submit_job
from saberops.mcp.errors import ToolError
from saberops.mcp.evidence import EvidenceRoots
from saberops.mcp.lease import OrchestratorLease
from saberops.mcp.ledger import EventLedger
from saberops.mcp.protocol import McpServer
from saberops.mcp.tools import (
    FORBIDDEN_OPERATIONS,
    MUTATING_TOOLS,
    READ_TOOLS,
    TOOL_NAMES,
    ServerContext,
    build_default_registry,
)
from saberops.model_access.readiness_service import ReadinessService
from saberops.models import Attempt, AttemptStatus, DispatchStage, Run, RunStatus, Tier
from saberops.owner_mode import OwnerMode, set_owner_mode
from saberops.paths import owner_state_dir
from saberops.questions import (
    AskRole,
    DecisionClass,
    Escalation,
    OwnerQuestionQueue,
    QuestionRequest,
)
from saberops.runtime_gate import set_pause
from saberops.workers.registry import AdapterRegistry


@pytest.fixture(autouse=True)
def _isolated_owner_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never read or write the owner's real mode/state files from this module."""
    state = tmp_path / "owner-state"
    config = tmp_path / "owner-config"
    state.mkdir(parents=True, exist_ok=True)
    config.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.delenv("SABEROPS_PROFILE", raising=False)


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "mcp@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "MCP"], cwd=path, check=True)
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=path, check=True, capture_output=True)
    return path


def _context(tmp_path: Path, *, lease_pid: int | None = None) -> ServerContext:
    orch = tmp_path / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    return ServerContext(
        db_path=tmp_path / "mcp.db",
        questions_store=tmp_path / "questions.json",
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(orch,)),
        ledger=EventLedger(tmp_path / "events.jsonl"),
        lease=OrchestratorLease(
            tmp_path / "lease.json",
            holder="mcp-test",
            pid=os.getpid() if lease_pid is None else lease_pid,
        ),
    )


def _server(tmp_path: Path, *, read_only: bool = False) -> McpServer:
    if read_only:
        OrchestratorLease(tmp_path / "lease.json", holder="primary", pid=1).acquire()
        server = McpServer(_context(tmp_path, lease_pid=os.getpid()))
        assert server.read_only is True
    else:
        server = McpServer(_context(tmp_path))
    server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return server


def _call(server: McpServer, name: str, arguments: Mapping[str, object]) -> dict[str, Any]:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": dict(arguments)},
        }
    )
    assert response is not None
    return response


def _payload(server: McpServer, name: str, arguments: Mapping[str, object]) -> dict[str, Any]:
    response = _call(server, name, arguments)
    assert "result" in response, response
    result: dict[str, Any] = response["result"]
    assert result["isError"] is False, result
    structured: dict[str, Any] = result["structuredContent"]
    return structured


def _ask(
    store: Path,
    *,
    key: str = "q-1",
    decision_class: DecisionClass = DecisionClass.ROUTINE_QUESTION,
    raised_by_role: AskRole = AskRole.BUILD,
    raised_by: str = "worker-1",
) -> str:
    queue = OwnerQuestionQueue(store)
    question = queue.ask(
        QuestionRequest(
            key=key,
            subject="what should happen",
            kind="routine",
            decision_class=decision_class,
            raised_by_role=raised_by_role,
            raised_by=raised_by,
            escalation=Escalation(
                requirement="req",
                proposed_expansion="expand",
                smallest_compliant="smallest",
                consequences="consequences",
                recommendation="recommendation",
            ),
            options=("yes", "no"),
        )
    )
    return question.question_id


# --------------------------------------------------------------------------- #
# Never-exposed invariants
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("operation", sorted(FORBIDDEN_OPERATIONS))
def test_every_never_exposed_operation_is_refused(tmp_path: Path, operation: str) -> None:
    """Covers: 'Never exposed' + REHEARSAL §3 never-verbs."""
    server = _server(tmp_path)
    response = _call(server, operation, {})
    assert "error" in response, response
    assert response["error"]["code"] == -32010
    assert operation in response["error"]["message"]


def test_never_exposed_operations_are_absent_from_tools_list(tmp_path: Path) -> None:
    """Covers: no tool can reach the owner-only authority."""
    server = _server(tmp_path)
    response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert response is not None
    names = {tool["name"] for tool in response["result"]["tools"]}
    assert names.isdisjoint(set(FORBIDDEN_OPERATIONS))


def test_owner_only_authorities_cannot_be_reached_by_alias(tmp_path: Path) -> None:
    """Covers: synonyms cannot smuggle authority."""
    server = _server(tmp_path)
    for alias in ("approve_proposal", "git_push", "move_main", "gate_full", "read_token"):
        response = _call(server, alias, {})
        assert response["error"]["code"] == -32010, alias


def test_resume_work_is_never_exposed(tmp_path: Path) -> None:
    """D16: resuming paused work is the owner's `orch resume`, not an MCP tool."""
    server = _server(tmp_path)
    assert "resume_work" not in TOOL_NAMES
    response = _call(server, "resume_work", {})
    assert response["error"]["code"] == -32010, response
    assert "owner" in response["error"]["message"]


@pytest.mark.parametrize("tool", sorted(MUTATING_TOOLS))
def test_mutating_tools_require_the_writer_lease(tmp_path: Path, tool: str) -> None:
    """Covers: prompt section 'read-only second client' (mutating refusal)."""
    server = _server(tmp_path, read_only=True)
    response = _call(server, tool, {})
    assert response["error"]["code"] == -32020, response


def _read_only_server_with_live_planner(tmp_path: Path) -> McpServer:
    """One read-only MCP server beside a planning session that holds the lease."""
    lease_path = tmp_path / "lease.json"
    planner = OrchestratorLease(lease_path, holder="planner", pid=os.getpid())
    assert planner.acquire() is True
    server = McpServer(_context(tmp_path, lease_pid=os.getpid()))
    assert server.read_only is True
    server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return server


def test_proxy_submit_is_create_only_while_the_planner_lease_is_live(
    tmp_path: Path,
) -> None:
    """D13: a proxy's own MCP server may submit while the planner lease is live."""
    import sqlite3

    repo = _git_repo(tmp_path / "proxy-repo")
    server = _read_only_server_with_live_planner(tmp_path)
    result = _payload(
        server,
        "submit_job",
        {
            "repo": str(repo),
            "goal": "proxy handoff",
            "caller_id": "proxy:opencode-go-worker",
        },
    )
    assert result["created"] is True
    job_id = result["job_id"]

    # Ownership belongs to the live planning session, not the proxy's own
    # read-only session, so its running work still protects the lease.
    planner = OrchestratorLease(tmp_path / "lease.json").read()
    assert planner is not None
    with sqlite3.connect(tmp_path / "mcp.db") as conn:
        row = conn.execute(
            "SELECT session_id FROM mcp_job_owners WHERE job_id=?", (job_id,)
        ).fetchone()
    assert row is not None and row[0] == planner.session_id

    # Every other mutating call stays refused, and a proxy caller id is not a
    # general write grant.
    refused = _call(
        server,
        "submit_job",
        {"repo": str(repo), "goal": "not a proxy", "caller_id": "orchestrator"},
    )
    assert refused["error"]["code"] == -32020, refused
    cancelled = _call(server, "cancel_job", {"job_id": job_id, "reason": "proxy"})
    assert cancelled["error"]["code"] == -32020, cancelled


def test_proxy_submit_is_refused_without_a_live_planner(tmp_path: Path) -> None:
    """D13: the exception needs a live planning owner; a dead record never grants it."""
    from saberops.mcp.errors import LeaseReadOnlyError
    from saberops.mcp.tools import build_default_registry

    repo = _git_repo(tmp_path / "proxy-dead-repo")
    planner = OrchestratorLease(tmp_path / "lease.json", holder="planner", pid=os.getpid())
    assert planner.acquire() is True
    registry = build_default_registry(_context(tmp_path, lease_pid=os.getpid()))
    record = planner.read()
    assert record is not None
    (tmp_path / "lease.json").write_text(
        json.dumps({**record.to_mapping(), "pid": _dead_pid()}), encoding="utf-8"
    )
    with pytest.raises(LeaseReadOnlyError) as refused:
        registry.call(
            "submit_job",
            {
                "repo": str(repo),
                "goal": "dead planner",
                "caller_id": "proxy:opencode-go-worker",
            },
        )
    assert refused.value.code == -32020, refused.value


def test_read_tools_succeed_for_a_read_only_client(tmp_path: Path) -> None:
    """Covers: prompt section 'read-only second client' (reads keep working)."""
    server = _server(tmp_path, read_only=True)
    arguments: dict[str, dict[str, object]] = {
        "get_job": {"job_id": "unknown"},
        "catch_up": {"job_id": "unknown"},
        "plan_status": {"plan_id": "unknown"},
        "tail_job": {"job_id": "unknown"},
        "wait_job": {"job_id": "unknown", "timeout_seconds": 0},
        "preflight": {"repo": str(tmp_path)},
        "start_walkthrough": {"repo": str(tmp_path)},
        "list_jobs": {},
        "capacity": {},
        "read_evidence": {"path": "missing.md"},
        "list_questions": {},
        "list_proposals": {},
        "get_mode": {},
        "get_pause": {},
        "doctor": {},
    }
    for tool in sorted(READ_TOOLS):
        response = _call(server, tool, arguments[tool])
        assert "error" not in response, (tool, response)


# --------------------------------------------------------------------------- #
# submit_job / get_job / list_jobs / cancel_job / capacity
# --------------------------------------------------------------------------- #


def test_submit_job_returns_job_id_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: prompt section 'submit_job' (returns job_id and initial state)."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    repo = _git_repo(tmp_path / "repo")
    server = _server(tmp_path)
    payload = _payload(server, "submit_job", {"repo": str(repo), "goal": "ship the thing"})
    assert payload["job_id"].startswith("job-") or payload["job_id"]
    assert payload["state"] in {"QUEUED", "FAILED"}
    assert payload["job"]["goal"] == "ship the thing"
    assert payload["created"] is True


@pytest.mark.parametrize("field", ["provider", "model", "tier", "billing", "route", "quota"])
def test_submit_job_refuses_requirement_denylisted_fields(tmp_path: Path, field: str) -> None:
    """Covers: ADR-0001 invariant 3 (callers state requirements, not routes)."""
    server = _server(tmp_path)
    response = _call(server, "submit_job", {"repo": "/tmp", "goal": "g", field: "x"})
    assert "result" in response
    assert response["result"]["isError"] is True
    assert response["result"]["structuredContent"]["error"]["code"] == -32602


def test_submit_job_refuses_a_nested_denylisted_field(tmp_path: Path) -> None:
    """Covers: ADR-0001 invariant 3 (nested requirements are checked too)."""
    server = _server(tmp_path)
    response = _call(
        server,
        "submit_job",
        {"repo": "/tmp", "goal": "g", "requirements": {"provider": "openai"}},
    )
    assert response["result"]["isError"] is True


@pytest.mark.parametrize("field", ["model", "tier", "route"])
def test_submit_job_still_refuses_nested_route_fields_with_difficulty(
    tmp_path: Path, field: str
) -> None:
    """Covers: H1 (difficulty is allowed; model/tier/route stay refused)."""
    server = _server(tmp_path)
    response = _call(
        server,
        "submit_job",
        {
            "repo": "/tmp",
            "goal": "g",
            "requirements": {"difficulty": "hard", field: "T3"},
        },
    )
    assert response["result"]["isError"] is True


def test_submit_job_records_the_planner_difficulty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: H1 (difficulty travels from the planner to the durable job)."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    repo = _git_repo(tmp_path / "repo")
    server = _server(tmp_path)
    payload = _payload(
        server,
        "submit_job",
        {"repo": str(repo), "goal": "hard task", "requirements": {"difficulty": "hard"}},
    )
    assert payload["job"]["requirements"]["difficulty"] == "hard"
    missing = _payload(server, "submit_job", {"repo": str(repo), "goal": "plain task"})
    assert missing["job"]["requirements"]["difficulty"] == "routine"


def test_submit_job_is_idempotent_with_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: idempotent tools."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    repo = _git_repo(tmp_path / "repo")
    server = _server(tmp_path)
    args = {"repo": str(repo), "goal": "same goal", "idempotency_key": "k-1"}
    first = _payload(server, "submit_job", args)
    second = _payload(server, "submit_job", args)
    assert first["job_id"] == second["job_id"]
    assert second["created"] is False
    # The ledger recorded the logical submission exactly once.
    assert server.context.ledger.replay().counts.get("job_submitted") == 1


def test_get_job_and_list_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Covers: prompt section 'get_job / list_jobs'."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    repo = _git_repo(tmp_path / "repo")
    server = _server(tmp_path)
    submitted = _payload(server, "submit_job", {"repo": str(repo), "goal": "a job"})
    job_id = submitted["job_id"]
    got = _payload(server, "get_job", {"job_id": job_id})
    assert got["job"]["job_id"] == job_id
    listed = _payload(server, "list_jobs", {"limit": 10})
    assert any(job["job_id"] == job_id for job in listed["jobs"])


def test_get_job_refuses_an_unknown_job(tmp_path: Path) -> None:
    """Covers: prompt section 'get_job' (not found is explicit)."""
    server = _server(tmp_path)
    response = _call(server, "get_job", {"job_id": "job-nope"})
    assert response["result"]["isError"] is True
    assert response["result"]["structuredContent"]["error"]["code"] == -32040


def test_cancel_job_marks_a_queued_job_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: prompt section 'cancel_job'."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    repo = _git_repo(tmp_path / "repo")
    server = _server(tmp_path)
    job_id = _payload(server, "submit_job", {"repo": str(repo), "goal": "cancel me"})["job_id"]
    payload = _payload(server, "cancel_job", {"job_id": job_id, "reason": "owner change"})
    assert payload["cancelled"] is True
    assert payload["state"] == "CANCELLED"


def test_capacity_returns_the_read_model(tmp_path: Path) -> None:
    """Covers: prompt section 'capacity (pools, spare/hour, reset deadlines)'."""
    server = _server(tmp_path)
    payload = _payload(server, "capacity", {})
    assert set(payload["capacity"]) >= {"generated_at", "ledger_wired", "pools"}


def test_wave_tools_are_removed_from_mcp_surface(tmp_path: Path) -> None:
    """Wave tools are removed from TOOL_NAMES and tools/list (C4)."""
    assert "submit_wave" not in TOOL_NAMES
    assert "wave_status" not in TOOL_NAMES
    server = _server(tmp_path)
    response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert response is not None
    listed = {tool["name"] for tool in response["result"]["tools"]}
    assert "submit_wave" not in listed
    assert "wave_status" not in listed


# --------------------------------------------------------------------------- #
# questions
# --------------------------------------------------------------------------- #


def test_list_questions_returns_views(tmp_path: Path) -> None:
    """Covers: prompt section 'list_questions'."""
    store = tmp_path / "questions.json"
    _ask(store)
    server = _server(tmp_path)
    payload = _payload(server, "list_questions", {"status": "OPEN"})
    assert payload["count"] == 1
    assert payload["questions"][0]["answerable_by"] == "PLAN"


def test_answer_question_refuses_owner_authority(tmp_path: Path) -> None:
    """Covers: owner-only decisions refuse over MCP."""
    store = tmp_path / "questions.json"
    _ask(store)
    server = _server(tmp_path)
    response = _call(
        server,
        "answer_question",
        {"question_id_or_key": "q-1", "answer_text": "yes", "authority": "OWNER"},
    )
    assert response["error"]["code"] == -32010


def test_answer_question_refuses_an_owner_only_decision_class(tmp_path: Path) -> None:
    """Covers: owner-only classes are not Orchestrator-answerable."""
    store = tmp_path / "questions.json"
    _ask(store, decision_class=DecisionClass.MOVE_MAIN)
    server = _server(tmp_path)
    response = _call(
        server,
        "answer_question",
        {"question_id_or_key": "q-1", "answer_text": "yes", "authority": "PLAN"},
    )
    assert response["error"]["code"] == -32010


def test_answer_question_refuses_its_own_finding(tmp_path: Path) -> None:
    """Covers: prompt section 'implementer never answers its own finding'."""
    store = tmp_path / "questions.json"
    _ask(store, raised_by_role=AskRole.PLAN, raised_by="orch-1")
    server = _server(tmp_path)
    response = _call(
        server,
        "answer_question",
        {"question_id_or_key": "q-1", "answer_text": "yes", "authority": "PLAN"},
    )
    assert response["result"]["isError"] is True
    assert "own finding" in response["result"]["structuredContent"]["error"]["message"]


def test_answer_question_records_an_orchestrator_answer(tmp_path: Path) -> None:
    """Covers: prompt section 'answer_question' (answerable class succeeds)."""
    store = tmp_path / "questions.json"
    _ask(store, decision_class=DecisionClass.FIX_UP_CONTENT)
    set_owner_mode(OwnerMode.CRITICAL_ONLY)
    server = _server(tmp_path)
    payload = _payload(
        server,
        "answer_question",
        {
            "question_id_or_key": "q-1",
            "answer_text": "route it to the same worker",
            "authority": "PLAN",
            "answered_by": "orch-1",
            "evidence": "lane-check.txt",
            "rejected_alternative": "a Surgeon handoff",
        },
    )
    assert payload["question"]["status"] == "ANSWERED"
    assert payload["question"]["answer"]["authority"] == "PLAN"


def test_answer_question_is_idempotent(tmp_path: Path) -> None:
    """Covers: a repeated identical answer is a no-op."""
    store = tmp_path / "questions.json"
    _ask(store, decision_class=DecisionClass.FIX_UP_CONTENT)
    set_owner_mode(OwnerMode.CRITICAL_ONLY)
    server = _server(tmp_path)
    arguments = {
        "question_id_or_key": "q-1",
        "answer_text": "same words",
        "authority": "PLAN",
        "answered_by": "orch-1",
        "evidence": "e",
        "rejected_alternative": "r",
    }
    first = _payload(server, "answer_question", arguments)
    second = _payload(server, "answer_question", arguments)
    assert first["question"]["status"] == second["question"]["status"] == "ANSWERED"
    assert server.context.ledger.replay().counts.get("question_answered") == 1


# --------------------------------------------------------------------------- #
# config proposals
# --------------------------------------------------------------------------- #


def test_propose_config_change_validates_and_applies_nothing(tmp_path: Path) -> None:
    """Covers: a proposal changes nothing."""
    server = _server(tmp_path)
    payload = _payload(
        server,
        "propose_config_change",
        {
            "changes": {"max_worker_sessions_per_project": 4},
            "rationale": "more sessions per project",
            "proposed_by": "orchestrator",
        },
    )
    assert payload["applied"] is False
    assert payload["proposal"]["changed"] == ["max_worker_sessions_per_project"]
    assert ConfigLedger(tmp_path / "config.jsonl").entries() == ()


def test_propose_config_change_refuses_an_unknown_setting(tmp_path: Path) -> None:
    """Covers: one validating service layer, fail-closed."""
    server = _server(tmp_path)
    response = _call(
        server,
        "propose_config_change",
        {"changes": {"not_a_setting": 1}, "rationale": "r", "proposed_by": "o"},
    )
    assert response["result"]["isError"] is True


def test_list_proposals_lists_approved_decisions(tmp_path: Path) -> None:
    """Covers: prompt section 'list_proposals' (ConfigLedger entries)."""
    ledger_path = tmp_path / "config.jsonl"
    ledger = ConfigLedger(ledger_path)
    approve_config_proposal(
        propose_config_change(
            current_workflow_settings(ledger),
            {"max_worker_sessions_per_project": 4},
            rationale="approved change",
            proposed_by="orchestrator",
        ),
        ledger=ledger,
        approved_by="owner",
    )
    server = _server(tmp_path)
    payload = _payload(server, "list_proposals", {})
    assert payload["count"] == 1
    assert payload["proposals"][0]["approved_by"] == "owner"


def test_no_tool_can_approve_a_config_proposal(tmp_path: Path) -> None:
    """Covers: no MCP tool can apply a config change."""
    server = _server(tmp_path)
    for name in ("approve_config_proposal", "config_approve", "record_config_decision"):
        response = _call(server, name, {})
        assert response["error"]["code"] == -32010, name
    assert ConfigLedger(tmp_path / "config.jsonl").entries() == ()


def test_c5_schema_messages_and_guide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from saberops.mcp.guide import GUIDE
    from saberops.mcp.tools import build_default_registry

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    server = _server(tmp_path)
    repo = _git_repo(tmp_path / "repo")
    response = _call(server, "submit_job", {"repo": str(repo), "goal": "x", "priority": "bad"})
    assert "priority" in response["result"]["structuredContent"]["error"]["message"]
    payload = _payload(
        server, "submit_job", {"repo": str(repo), "goal": "x", "acceptance": ["one", "two"]}
    )
    assert payload["job"]["acceptance"] == "one\ntwo"
    failed = _payload(
        server,
        "submit_job",
        {"repo": str(repo), "goal": "unroutable", "requirements": {"role": "CHECK"}},
    )
    assert "set requirements.role to BUILD" in failed["guidance"]
    from types import SimpleNamespace

    from saberops.mcp.tools import _job_guidance

    unroutable = SimpleNamespace(
        failure_reason="NO_ROUTE_FOR_REQUIREMENTS",
        requirements=SimpleNamespace(role=SimpleNamespace(value="BUILD")),
    )
    guidance = _job_guidance(unroutable)
    assert guidance is not None and "orch routing add build <provider/model>" in guidance
    assert payload["result"]["run_id"] is None
    assert payload["state"] == "QUEUED"
    retrieved = _payload(server, "get_job", {"job_id": payload["job_id"]})
    assert retrieved["result"] == payload["result"]
    text_job = _payload(
        server, "submit_job", {"repo": str(repo), "goal": "text", "acceptance": "one"}
    )
    assert text_job["job"]["acceptance"] == "one"
    schema = build_default_registry(_context(tmp_path / "other")).get("submit_job")
    assert schema is not None
    properties = schema.input_schema["properties"]
    for field in properties:
        assert f"`{field}`" in GUIDE
    for field in properties["requirements"]["properties"]:
        assert f"`{field}`" in GUIDE
    for role in properties["requirements"]["properties"]["role"]["enum"]:
        assert role in GUIDE


def test_c5_result_identifies_eligible_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from saberops.accept import AcceptEngine
    from saberops.candidate_lifecycle import project_candidate_state
    from saberops.db import Database
    from saberops.mcp.tools import _job_result

    del project_candidate_state
    monkeypatch.setattr(
        "saberops.candidate_lifecycle.project_candidate_state",
        lambda db, run_id: SimpleNamespace(candidate_sha="a" * 40, state=None),
    )
    monkeypatch.setattr(
        AcceptEngine, "check_accept_eligibility",
        lambda self, run_id: SimpleNamespace(eligible=True),
    )
    job = SimpleNamespace(
        run_ids=("run-1",), current_run_id=None, repo="/repo", base_sha="b" * 40
    )
    result = _job_result(Database(tmp_path / "c5.db"), job)
    assert {key: result[key] for key in ("run_id", "candidate_sha", "diff", "owner_action")} == {
        "run_id": "run-1", "candidate_sha": "a" * 40,
        "diff": {"repo": "/repo", "base_sha": "b" * 40, "candidate_sha": "a" * 40},
        "owner_action": "orch accept run-1",
    }
    assert result["usage"]["attempts"] == []
    assert result["usage"]["coverage_complete"] is False


def test_c5_version(capsys: pytest.CaptureFixture[str]) -> None:
    from saberops import __version__
    from saberops.cli import build_parser

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"orch {__version__}"


def test_c5_read_only_jobs_on_fresh_database(tmp_path: Path) -> None:
    from saberops.db import Database
    from saberops.jobs.service import get_job, list_jobs

    path = tmp_path / "fresh.db"
    Database(path)
    reader = Database(path, read_only=True)
    assert list_jobs(reader) == []
    assert get_job(reader, "missing") is None


# ---------------------------------------------------------------------------
# --- folded from tests/test_f26_advisor.py (F26) ---
# ---------------------------------------------------------------------------

ADVICE = "ADVICE-MARKER-f26: verify the retry helper before adding a new one."


ADVISOR_MODEL = "gpt-5.6-sol"


QUESTION = "Should the retry helper be reused?"


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _run_job(
    rig: RigEnvironment,
    *,
    goal: str,
    max_attempts: int = 3,
    review_limit: int = 3,
) -> tuple[str, str]:
    """Submit one job and let the scheduler dispatch it with tuned limits."""
    original = job_service.job_dispatch_spec

    def tuned(job: Job) -> JobDispatchSpec:
        spec = original(job)
        return replace(
            spec,
            request=replace(
                spec.request,
                max_attempts=max_attempts,
                review_limit=review_limit,
                worker_timeout=20.0,
                gate_timeout=20.0,
                review_enabled=True,
                review_timeout=20.0,
            ),
        )

    rig.monkeypatch.setattr(job_service, "job_dispatch_spec", tuned)
    db = rig.db()
    submitted = submit_job(db, repo=rig.repo, goal=goal)
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    tick = run_scheduler_loop(db, once=True, readiness_service=readiness)
    assert tick is not None and tick.ran and tick.dispatched == 1
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    rig.wait_for_run(job.current_run_id, timeout=180.0)
    return job.job_id, job.current_run_id


def _prompts(path: Path) -> list[str]:
    return [
        json.loads(line)["prompt"]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _advisor_calls(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _registry_for(rig: RigEnvironment) -> Any:
    state_dir = rig.state_home / "saberops"
    context = ServerContext(
        db_path=rig.db().db_path,
        repo=rig.repo,
        questions_store=state_dir / "questions.json",
        config_ledger_path=state_dir / "config.jsonl",
        evidence=EvidenceRoots(roots=(rig.root,)),
        ledger=EventLedger(state_dir / "events.jsonl"),
        lease=OrchestratorLease(state_dir / "lease.json"),
    )
    return build_default_registry(context)


def _poll_advisor(
    registry: Any, job_id: str, call_id: str, *, wait_seconds: float = 10.0
) -> dict[str, Any]:
    """Poll one started call, bounded, exactly as a planner does (ADR-0114)."""
    result: dict[str, Any] = {"status": "running", "call_id": call_id}
    deadline = time.monotonic() + 60.0
    while result["status"] == "running":
        assert time.monotonic() < deadline, f"advisor call {call_id} never finished"
        result = registry.call(
            "ask_advisor",
            {"job_id": job_id, "call_id": call_id, "wait_seconds": wait_seconds},
        )
    return result


def _ask_over_mcp(
    registry: Any,
    job_id: str,
    question: str,
    *,
    wait_seconds: float = 10.0,
) -> dict[str, Any]:
    """Start one advisor call over MCP and poll it to an answer."""
    started = registry.call(
        "ask_advisor",
        {"job_id": job_id, "question": question, "wait_seconds": wait_seconds},
    )
    if started["status"] == "answered":
        return dict(started)
    assert started["status"] in {"started", "running"}, started
    return _poll_advisor(
        registry, job_id, started["call_id"], wait_seconds=wait_seconds
    )


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


@pytest.mark.packaged_routing_default
def test_worker_asks_and_gets_advice_within_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker asks from its worktree; three calls advise, the fourth refuses."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    prompt_log = rig.root / "worker-prompts.jsonl"
    advisor_log = rig.root / "advisor-calls.jsonl"
    rig.set_worker_mode(
        "commit",
        report_text=ADVICE,
        prompt_log=prompt_log,
        advisor_questions=["q1", "q2", "q3", "q4"],
        advisor_log=advisor_log,
    )
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, call_budget=3)

    job_id, run_id = _run_job(rig, goal="Ask the advisor", max_attempts=1, review_limit=1)
    run = db.get_run(run_id)
    assert run is not None and run.status is RunStatus.COMPLETED

    # The prompt names the command while the route is on.
    assert any("[ADVISOR]" in prompt for prompt in _prompts(prompt_log))

    # Calls one to three print the advice; the fourth is refused with a reason.
    calls = _advisor_calls(advisor_log)
    assert [entry["returncode"] for entry in calls] == [0, 0, 0, 3]
    assert all(entry["stdout"] == ADVICE for entry in calls[:3])
    assert "budget exhausted" in calls[3]["stderr"]
    assert "3 of 3" in calls[3]["stderr"]

    # Every call and every piece of advice is recorded on the run itself.
    recorded = db.get_events_by_type(run_id, ADVISOR_CALL_EVENT)
    assert len(recorded) == 3
    assert all((event.payload or {})["checkpoint"] == "on_demand" for event in recorded)
    advice_events = db.get_events_by_type(run_id, ADVISOR_ADVICE_EVENT)
    assert len(advice_events) == 3
    assert all((event.payload or {})["advice"] == ADVICE for event in advice_events)
    assert all((event.payload or {})["question"] for event in advice_events)
    assert all(event.attempt_id for event in advice_events)
    skipped = db.get_events_by_type(run_id, ADVISOR_SKIPPED_EVENT)
    assert len(skipped) == 1
    assert (skipped[0].payload or {})["reason"] == "budget exhausted"

    # Advisor calls are plan-limited usage rows (F2), separate from workers.
    usage = [
        row
        for row in db.get_model_call_usage(run_id)
        if row.stage is DispatchStage.ADVISOR
    ]
    assert len(usage) == 3
    assert all(row.provider == "codex" and row.model == ADVISOR_MODEL for row in usage)

    # The one projection reads the same durable records.
    job = get_job(db, job_id)
    assert job is not None
    view = advisor_view_for_job(db, job)
    assert view["enabled"] is True
    assert view["calls"] == 3
    assert len(view["advice"]) == 3
    assert view["call_budget"] == 3


@pytest.mark.packaged_routing_default
def test_off_means_no_tool_and_no_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a route there is no MCP tool, and the worker command refuses."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    advisor_log = rig.root / "off-advisor.jsonl"
    rig.set_worker_mode(
        "commit",
        advisor_questions=["is the advisor there?"],
        advisor_log=advisor_log,
    )
    assert load_advisor_route(rig.repo) is None

    # "Off means no tool": the project session cannot even list it.
    assert "ask_advisor" not in _registry_for(rig).names()

    job_id, run_id = _run_job(rig, goal="Ship without an advisor", max_attempts=1)
    run = db.get_run(run_id)
    assert run is not None and run.status is RunStatus.COMPLETED
    calls = _advisor_calls(advisor_log)
    assert len(calls) == 1
    assert calls[0]["returncode"] == 2
    assert "advisor is off" in calls[0]["stderr"]

    for event_type in (
        ADVISOR_CALL_EVENT,
        ADVISOR_ADVICE_EVENT,
        ADVISOR_SKIPPED_EVENT,
        ADVISOR_UNAVAILABLE_EVENT,
    ):
        assert db.get_events_by_type(run_id, event_type) == []
    assert [
        row for row in db.get_model_call_usage(run_id) if row.stage is DispatchStage.ADVISOR
    ] == []


@pytest.mark.packaged_routing_default
def test_planner_asks_over_mcp_and_the_run_records_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The planner's MCP call returns advice and appends the same evidence."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    rig.set_worker_mode("commit", report_text=ADVICE)
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, call_budget=3)

    job_id, run_id = _run_job(rig, goal="Plan an advice question", max_attempts=1)
    run = db.get_run(run_id)
    assert run is not None and run.status is RunStatus.COMPLETED

    registry = _registry_for(rig)
    assert "ask_advisor" in registry.names()
    result = _ask_over_mcp(registry, job_id, QUESTION)
    assert result["status"] == "answered"
    assert result["advice"] == ADVICE
    assert result["provider"] == "codex"
    advice = db.get_events_by_type(run_id, ADVISOR_ADVICE_EVENT)
    assert len(advice) == 1
    assert (advice[0].payload or {})["question"] == QUESTION
    # The start record carries what a poll needs to tell running from lost.
    started = db.get_events_by_type(run_id, ADVISOR_CALL_EVENT)
    assert len(started) == 1
    payload = started[0].payload or {}
    assert payload["started_at"]
    assert payload["timeout_seconds"] == DEFAULT_ADVISOR_TIMEOUT_SECONDS

    # The per-job budget is shared with the worker path.
    _ask_over_mcp(registry, job_id, "second")
    _ask_over_mcp(registry, job_id, "third")
    with pytest.raises(ToolError) as refused:
        registry.call("ask_advisor", {"job_id": job_id, "question": "fourth"})
    assert "ADVISOR_BUDGET_EXHAUSTED" in str(refused.value)


@pytest.mark.packaged_routing_default
def test_h56_a_slow_advisor_never_runs_inside_the_planner_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first call returns a handle; the advice arrives on a later poll.

    This is the shape that fixes H37 N7: a 5 s fake turn cannot finish inside
    the start call, so the planner gets ``started`` plus a ``call_id`` and a
    zero-wait poll reports it still running instead of an empty result.
    """
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    rig.set_worker_mode("commit", report_text=ADVICE, advisor_delay_seconds=5)
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL)
    job_id, run_id = _run_job(rig, goal="Poll a slow advisor", max_attempts=1)

    registry = _registry_for(rig)
    started = registry.call("ask_advisor", {"job_id": job_id, "question": QUESTION})
    assert started["status"] == "started"
    assert started["job_id"] == job_id and started["run_id"] == run_id
    assert started["call_id"] == "advisor_1"
    assert "advice" not in started
    assert "call_id" in started["next_action"]

    running = registry.call(
        "ask_advisor",
        {"job_id": job_id, "call_id": started["call_id"], "wait_seconds": 0},
    )
    assert running["status"] == "running"
    assert running["call_budget"] == 3

    result = _poll_advisor(registry, job_id, started["call_id"])
    assert result["status"] == "answered"
    assert result["advice"] == ADVICE
    advice = db.get_events_by_type(run_id, ADVISOR_ADVICE_EVENT)
    assert len(advice) == 1
    assert (advice[0].payload or {})["call_id"] == "advisor_1"


@pytest.mark.packaged_routing_default
def test_h56_a_refused_call_is_polled_to_its_typed_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that fails in the background still reports why, once."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    rig.set_worker_mode("commit", report_text=ADVICE, advisor_delay_seconds=3600)
    set_advisor_route(
        rig.repo, provider="codex", model=ADVISOR_MODEL, timeout_seconds=2
    )
    job_id, run_id = _run_job(rig, goal="Poll a hung advisor", max_attempts=1)

    registry = _registry_for(rig)
    started = registry.call("ask_advisor", {"job_id": job_id, "question": QUESTION})
    assert started["status"] == "started"
    with pytest.raises(ToolError) as refused:
        registry.call(
            "ask_advisor",
            {"job_id": job_id, "call_id": started["call_id"], "wait_seconds": 10},
        )
    message = str(refused.value)
    assert "ADVISOR_UNAVAILABLE" in message
    assert f"advisor route codex/{ADVISOR_MODEL} timed out after 2s" in message
    unavailable = db.get_events_by_type(run_id, ADVISOR_UNAVAILABLE_EVENT)
    assert len(unavailable) == 1
    assert (unavailable[0].payload or {})["call_id"] == "advisor_1"


@pytest.mark.packaged_routing_default
def test_h56_a_call_lost_with_its_engine_is_reported_not_polled_forever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll after the engine restarted says ask again, it never hangs."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    rig.set_worker_mode("commit", report_text=ADVICE)
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL)
    job_id, run_id = _run_job(rig, goal="A lost advisor call", max_attempts=1)

    old = datetime.now(UTC) - timedelta(hours=1)
    db.record_event(
        run_id,
        ADVISOR_CALL_EVENT,
        payload={
            "checkpoint": "on_demand",
            "call_id": "advisor_9",
            "provider": "codex",
            "model": ADVISOR_MODEL,
            "call_index": 9,
            "call_budget": 3,
            "timeout_seconds": 2.0,
            "started_at": old.isoformat(),
            "question": QUESTION,
        },
    )
    registry = _registry_for(rig)
    result = registry.call(
        "ask_advisor",
        {"job_id": job_id, "call_id": "advisor_9", "wait_seconds": 0},
    )
    assert result["status"] == "lost"
    assert "ask again" in str(result["reason"])

    with pytest.raises(ToolError):
        registry.call(
            "ask_advisor",
            {"job_id": job_id, "call_id": "advisor_does_not_exist", "wait_seconds": 0},
        )


@pytest.mark.packaged_routing_default
@pytest.mark.slow
@pytest.mark.timeout(420)
def test_h56_an_advisor_slower_than_the_client_cap_still_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H37 N7: a turn slower than Codex's 300 s cap answers through polls.

    The fake advisor takes 301 s, longer than the tightest measured client call
    cap (300 s).  Every tools/call stays under the poll bound, the handle comes
    back immediately, and the answer is recorded on the run.  H66/N18 added the
    tighter Antigravity cap (180 s): the bound and the clamp both stay under it.
    """
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    rig.set_worker_mode("commit", report_text=ADVICE, advisor_delay_seconds=301)
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL)
    job_id, run_id = _run_job(rig, goal="A very slow advisor", max_attempts=1)

    registry = _registry_for(rig)
    started = registry.call("ask_advisor", {"job_id": job_id, "question": QUESTION})
    assert started["status"] == "started"
    call_id = started["call_id"]
    durations = [0.0]
    status: dict[str, Any] = started
    while status["status"] in {"started", "running"}:
        tick = time.monotonic()
        status = registry.call(
            "ask_advisor",
            {
                "job_id": job_id,
                "call_id": call_id,
                "wait_seconds": MAX_ADVISOR_POLL_SECONDS,
            },
        )
        durations.append(time.monotonic() - tick)
        assert len(durations) <= 4, status
    assert status["status"] == "answered", status
    assert status["advice"] == ADVICE
    # No single tool call approached Codex's measured 300 s cap.
    assert max(durations) < 300.0
    assert all(duration <= MAX_ADVISOR_POLL_SECONDS + 5 for duration in durations)
    # N18: Antigravity cancels a tools/call at 180 s, so the bound is well under
    # it and a larger requested wait is clamped to the same bound.
    assert MAX_ADVISOR_POLL_SECONDS < 180.0
    from saberops.mcp.tools import _advisor_wait_seconds

    assert _advisor_wait_seconds({"wait_seconds": 10_000}, default=0.0) == (
        MAX_ADVISOR_POLL_SECONDS
    )
    advice = db.get_events_by_type(run_id, ADVISOR_ADVICE_EVENT)
    assert len(advice) == 1
    assert (advice[0].payload or {})["advice"] == ADVICE


@pytest.mark.packaged_routing_default
def test_paused_store_refuses_the_advisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A closed work gate refuses the advisor before any process starts."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, call_budget=3)
    set_pause("owner_pause", "test pause")
    db.create_run(
        Run(
            id="run_paused_advisor",
            task="paused task",
            target_repo=str(rig.repo),
            base_commit=rig.base_sha,
            tier=Tier.T1,
            training_allowed=True,
            gate_command=rig.gate_command,
            status=RunStatus.RUNNING,
            created_at=current_iso_timestamp(),
        )
    )
    db.create_attempt(
        Attempt(
            id="run_paused_advisor_a1",
            run_id="run_paused_advisor",
            attempt_number=1,
            provider="codex",
            model=ADVISOR_MODEL,
            worktree_path=str(rig.repo),
            branch_name="advisor-paused",
            status=AttemptStatus.RUNNING,
            created_at=current_iso_timestamp(),
            base_sha=rig.base_sha,
        )
    )
    with pytest.raises(AdvisorRefused) as refused:
        ask_advisor(
            db,
            repo=rig.repo,
            run_id="run_paused_advisor",
            registry=AdapterRegistry.default(),
            attempt_id="run_paused_advisor_a1",
            task="paused task",
            question=QUESTION,
            base_sha=rig.base_sha,
        )
    assert refused.value.code == "ADVISOR_PAUSED"
    assert db.get_events_by_type("run_paused_advisor", ADVISOR_CALL_EVENT) == []
    assert db.get_events_by_type("run_paused_advisor", ADVISOR_ADVICE_EVENT) == []
    skipped = db.get_events_by_type("run_paused_advisor", ADVISOR_SKIPPED_EVENT)
    assert len(skipped) == 1
    assert (skipped[0].payload or {})["reason"] == "paused"


@pytest.mark.packaged_routing_default
def test_unavailable_route_is_refused_and_the_job_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unavailable route is recorded, refused, and the job still completes."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    advisor_log = rig.root / "unavailable-advisor.jsonl"
    rig.set_worker_mode(
        "commit",
        advisor_questions=[QUESTION],
        advisor_log=advisor_log,
    )
    # ``gemini`` has no plan-subscription adapter, so the advisor is refused.
    set_advisor_route(rig.repo, provider="gemini", model="strong-model", call_budget=3)

    job_id, run_id = _run_job(rig, goal="Run without advisor availability", max_attempts=1)
    run = db.get_run(run_id)
    assert run is not None and run.status is RunStatus.COMPLETED
    calls = _advisor_calls(advisor_log)
    assert calls[0]["returncode"] == 2
    assert "plan subscription" in calls[0]["stderr"]
    assert db.get_events_by_type(run_id, ADVISOR_CALL_EVENT) == []
    assert db.get_events_by_type(run_id, ADVISOR_ADVICE_EVENT) == []
    unavailable = db.get_events_by_type(run_id, ADVISOR_UNAVAILABLE_EVENT)
    assert len(unavailable) == 1
    assert "plan subscription" in str((unavailable[0].payload or {})["reason"])

    job = get_job(db, job_id)
    assert job is not None
    view = advisor_view_for_job(db, job)
    assert view["enabled"] is True
    assert view["calls"] == 0
    assert len(view["unavailable"]) == 1


@pytest.mark.packaged_routing_default
def test_advisor_never_produces_a_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even a fake advisor that ignores read-only leaves no commit behind."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    advisor_log = rig.root / "readonly-advisor.jsonl"
    rig.set_worker_mode(
        "commit",
        report_text=ADVICE,
        ignore_read_only=True,
        advisor_questions=[QUESTION],
        advisor_log=advisor_log,
    )
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, call_budget=3)

    _job_id, run_id = _run_job(rig, goal="Advisor must not commit", max_attempts=1)
    run = db.get_run(run_id)
    assert run is not None and run.status is RunStatus.COMPLETED
    assert len(db.get_events_by_type(run_id, ADVISOR_ADVICE_EVENT)) == 1
    assert _advisor_calls(advisor_log)[0]["returncode"] == 0

    # The candidate holds exactly the worker's one commit: no advisor commit.
    attempts = db.get_attempts_for_run(run_id)
    candidate_sha = attempts[-1].commit_sha
    assert candidate_sha is not None
    count = _git(rig.repo, "rev-list", "--count", f"{rig.base_sha}..{candidate_sha}")
    assert count == "1", "the advisor produced an extra commit"

    # No advisor scratch worktree survives, and the target branch never moved.
    assert not [
        wt for wt in GitManager.list_worktrees(rig.repo) if "advisor-" in wt.path
    ]
    assert _git(rig.repo, "rev-parse", "main") == rig.base_sha


def _advisor_run(rig: RigEnvironment) -> tuple[Any, str, str]:
    """One run and attempt the advisor can answer about, without a dispatch."""
    db = rig.db()
    run_id = "run_h49_advisor"
    attempt_id = "run_h49_advisor_a1"
    db.create_run(
        Run(
            id=run_id,
            task="h49 advisor budget",
            target_repo=str(rig.repo),
            base_commit=rig.base_sha,
            tier=Tier.T1,
            training_allowed=True,
            gate_command=rig.gate_command,
            status=RunStatus.RUNNING,
            created_at=current_iso_timestamp(),
        )
    )
    db.create_attempt(
        Attempt(
            id=attempt_id,
            run_id=run_id,
            attempt_number=1,
            provider="codex",
            model=ADVISOR_MODEL,
            worktree_path=str(rig.repo),
            branch_name="h49-advisor-budget",
            status=AttemptStatus.RUNNING,
            created_at=current_iso_timestamp(),
            base_sha=rig.base_sha,
        )
    )
    return db, run_id, attempt_id


@pytest.mark.packaged_routing_default
@pytest.mark.slow
def test_h49_slow_advisor_answers_within_its_own_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An advisor turn past the old 120 s bound still answers (ADR-0107).

    H37 saw a real advisor turn outlive 120 s and be reported as
    ``ADVISOR_UNAVAILABLE: advisor call returned TIMEOUT``.  The advisor now
    carries its own 600 s bound, so a 121 s fake turn is advice, not a timeout.
    """
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db, run_id, attempt_id = _advisor_run(rig)
    rig.set_worker_mode("commit", report_text=ADVICE, advisor_delay_seconds=121)
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL)

    advice = ask_advisor(
        db,
        repo=rig.repo,
        run_id=run_id,
        registry=AdapterRegistry.default(),
        attempt_id=attempt_id,
        task="h49 advisor budget",
        question=QUESTION,
        base_sha=rig.base_sha,
    )
    assert advice.advice == ADVICE
    recorded = db.get_events_by_type(run_id, ADVISOR_ADVICE_EVENT)
    assert len(recorded) == 1


@pytest.mark.packaged_routing_default
def test_h49_hung_advisor_ends_naming_its_route_and_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hung advisor still ends, and the refusal names the route and the bound."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db, run_id, attempt_id = _advisor_run(rig)
    rig.set_worker_mode("commit", report_text=ADVICE, advisor_delay_seconds=3600)
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, timeout_seconds=2)

    with pytest.raises(AdvisorRefused) as refused:
        ask_advisor(
            db,
            repo=rig.repo,
            run_id=run_id,
            registry=AdapterRegistry.default(),
            attempt_id=attempt_id,
            task="h49 advisor bound",
            question=QUESTION,
            base_sha=rig.base_sha,
        )
    assert refused.value.code == "ADVISOR_UNAVAILABLE"
    expected = f"advisor route codex/{ADVISOR_MODEL} timed out after 2s"
    assert expected in str(refused.value)
    unavailable = db.get_events_by_type(run_id, ADVISOR_UNAVAILABLE_EVENT)
    assert len(unavailable) == 1
    payload = unavailable[0].payload or {}
    assert payload["reason"] == expected
    assert payload["route"] == f"codex/{ADVISOR_MODEL}"
    assert payload["timeout_seconds"] == 2.0
    assert db.get_events_by_type(run_id, ADVISOR_ADVICE_EVENT) == []


@pytest.mark.packaged_routing_default
def test_h49_route_timeout_is_configurable_and_old_documents_keep_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The call bound is a route setting, and a pre-ADR-0107 document still reads."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    route = set_advisor_route(
        rig.repo, provider="codex", model=ADVISOR_MODEL, timeout_seconds=90
    )
    assert route.timeout_seconds == 90.0
    loaded = load_advisor_route(rig.repo)
    assert loaded is not None and loaded.timeout_seconds == 90.0

    # An older document (schema v1, written before the field existed) keeps
    # working on the stated default, which is the bound the old code lacked.
    path = advisor_route_path(rig.repo)
    document = json.loads(path.read_text(encoding="utf-8"))
    del document["timeout_seconds"]
    path.write_text(json.dumps(document), encoding="utf-8")
    old = load_advisor_route(rig.repo)
    assert old is not None
    assert old.timeout_seconds == DEFAULT_ADVISOR_TIMEOUT_SECONDS
    assert old.timeout_seconds > 120.0

    set_result = rig.run_cli(
        "project",
        "advisor",
        "set",
        "codex",
        ADVISOR_MODEL,
        "--timeout",
        "45",
        "--repo",
        str(rig.repo),
    )
    assert set_result.returncode == 0, set_result.stderr
    shown = json.loads(
        rig.run_cli("project", "advisor", "show", "--repo", str(rig.repo), "--json").stdout
    )
    assert shown["timeout_seconds"] == 45.0
    assert shown["route"]["timeout_seconds"] == 45.0

    refused = rig.run_cli(
        "project",
        "advisor",
        "set",
        "codex",
        ADVISOR_MODEL,
        "--timeout",
        "0",
        "--repo",
        str(rig.repo),
    )
    assert refused.returncode == 1
    assert "timeout_seconds" in refused.stderr


@pytest.mark.packaged_routing_default
def test_cli_sets_shows_and_clears_the_advisor_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner-facing CLI is the one write path for the advisor route."""
    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    assert load_advisor_route(rig.repo) is None

    shown = rig.run_cli("project", "advisor", "show", "--repo", str(rig.repo), "--json")
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout)["enabled"] is False

    set_result = rig.run_cli(
        "project",
        "advisor",
        "set",
        "codex",
        ADVISOR_MODEL,
        "--calls",
        "2",
        "--repo",
        str(rig.repo),
    )
    assert set_result.returncode == 0, set_result.stderr
    route = load_advisor_route(rig.repo)
    assert route is not None
    assert (route.provider, route.model, route.call_budget) == ("codex", ADVISOR_MODEL, 2)

    shown = rig.run_cli("project", "advisor", "show", "--repo", str(rig.repo), "--json")
    assert shown.returncode == 0, shown.stderr
    payload = json.loads(shown.stdout)
    assert payload["enabled"] is True
    assert payload["route"]["route"] == f"codex/{ADVISOR_MODEL}"
    assert payload["call_budget"] == 2

    refused = rig.run_cli(
        "project", "advisor", "set", "gemini", "strong-model", "--repo", str(rig.repo)
    )
    assert refused.returncode == 2
    assert "plan subscription" in refused.stderr

    off = rig.run_cli("project", "advisor", "off", "--repo", str(rig.repo))
    assert off.returncode == 0, off.stderr
    assert load_advisor_route(rig.repo) is None


@pytest.mark.packaged_routing_default
def test_api_key_billing_route_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The advisor never runs on a provider the owner allowed for API billing."""
    from saberops.control_plane.policy import (
        get_control_plane_config_path,
        save_owner_control_plane,
    )

    rig = build_lifecycle_rig(tmp_path, monkeypatch)
    db = rig.db()
    advisor_log = rig.root / "api-billing-advisor.jsonl"
    rig.set_worker_mode(
        "commit",
        report_text=ADVICE,
        advisor_questions=[QUESTION],
        advisor_log=advisor_log,
    )
    set_advisor_route(rig.repo, provider="codex", model=ADVISOR_MODEL, call_budget=3)
    # Preserve the rig's postures/quota evidence and add only the API-billing
    # allow-list, the exact owner decision the advisor must refuse.
    document = json.loads(get_control_plane_config_path().read_text(encoding="utf-8"))
    document["api_billing"] = {"providers": ["codex"]}
    save_owner_control_plane(document)

    _job_id, run_id = _run_job(rig, goal="No advisor on API billing", max_attempts=1)
    assert db.get_events_by_type(run_id, ADVISOR_CALL_EVENT) == []
    assert db.get_events_by_type(run_id, ADVISOR_ADVICE_EVENT) == []
    unavailable = db.get_events_by_type(run_id, ADVISOR_UNAVAILABLE_EVENT)
    assert unavailable
    assert all(
        "API key" in str((event.payload or {})["reason"]) for event in unavailable
    )
    calls = _advisor_calls(advisor_log)
    assert calls[0]["returncode"] == 2
    assert "API key" in calls[0]["stderr"]
