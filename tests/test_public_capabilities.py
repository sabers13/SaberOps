"""Public, offline capability checks for the SaberOps package.

Every check here is hermetic: deterministic fake adapters stand in for
provider CLIs, so no real provider or model is contacted and no credentials
are required.  The suite covers the capabilities SaberOps v0.3.0 advertises:
model identity preservation, exact binding and role separation, routing
through exact worker identity, and the deterministic lifecycle result.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import importlib.util
import json
import sys
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import saberops.ready_frontier as ready_frontier
from saberops import agent_sessions, db, review_policy, runtime, supervisor
from saberops.cli import build_parser
from saberops.config import RunConfig
from saberops.control_plane import (
    BindingRole,
    build_binding_registry,
    materialize_discovered_binding,
)
from saberops.control_plane.bindings import resolve_execution_binding
from saberops.db import Database
from saberops.model_access import (
    ReadinessService,
    ReadinessStore,
    build_access_registry,
    default_account_connections,
)
from saberops.models import (
    AttemptStatus,
    RunStatus,
    Tier,
    WorkerRequest,
    WorkerResult,
)
from saberops.process import run_process
from saberops.routing_config import format_candidate_id
from saberops.run_creation import RunRequest
from saberops.service import OrchestratorService
from saberops.workers.base import WorkerAdapter
from saberops.workers.instruction_compat import (
    InstructionCompatibility,
    instruction_compatibility_for_opencode_model,
)
from saberops.workers.registry import AdapterRegistry


@pytest.fixture(autouse=True, scope="module")
def _isolate_xdg(tmp_path_factory: pytest.TempPathFactory) -> Generator[None, None, None]:
    """Keep this suite away from any real SaberOps state on the machine."""
    patch = pytest.MonkeyPatch()
    for variable in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        patch.setenv(variable, str(tmp_path_factory.mktemp(f"hermetic-{variable}")))
    yield
    patch.undo()


# ---------------------------------------------------------------------------
# Hermetic fakes
# ---------------------------------------------------------------------------


@dataclass
class _FakeAdapter(WorkerAdapter):
    """A deterministic stand-in for a provider CLI adapter."""

    provider: str
    output_text: str = "bounded guidance"
    call_count: int = 0
    observed_models: list[str] = field(default_factory=list)
    observed_efforts: list[Any] = field(default_factory=list)
    observed_envs: list[dict[str, str]] = field(default_factory=list)

    @property
    def provider_name(self) -> str:
        return self.provider

    def is_available(self) -> bool:
        return True

    def run(self, request: WorkerRequest) -> WorkerResult:
        self.call_count += 1
        self.observed_models.append(request.model)
        self.observed_efforts.append(request.reasoning_effort)
        self.observed_envs.append(dict(request.env or {}))
        return WorkerResult(
            provider=self.provider,
            model=request.model,
            status=AttemptStatus.SUCCESS,
            summary="ok",
            stdout=self.output_text,
            stderr="",
            changed_paths=[],
            has_changes=False,
        )


# ---------------------------------------------------------------------------
# Package and CLI
# ---------------------------------------------------------------------------


def test_cli_exposes_local_commands() -> None:
    parser = build_parser()
    assert parser.parse_args(["models"]).command == "models"
    assert parser.parse_args(["ui"]).command == "ui"


def test_packaged_runtime_resources_are_present() -> None:
    package = Path(__file__).resolve().parents[1] / "src" / "saberops"
    for template in ("setup.html", "accounts.html", "questions.html"):
        assert (package / "templates" / template).is_file(), template
    assert (package / "static" / "css" / "app.css").is_file()
    assert (package / "static" / "js" / "console.js").is_file()
    assert (package / "templates" / "base.html").is_file()
    assert (package / "defaults" / "routing.json").is_file()


# ---------------------------------------------------------------------------
# Model identity preservation
# ---------------------------------------------------------------------------


def test_discovered_identities_stay_distinct() -> None:
    """Same short model name on different upstreams keeps distinct identity."""
    opencode, _, _ = materialize_discovered_binding(
        connection_id="opencode-account",
        provider="opencode",
        model="opencode/gemini-3.5-flash-lite",
    )
    google, _, _ = materialize_discovered_binding(
        connection_id="opencode-account",
        provider="opencode",
        model="google/gemini-3.5-flash-lite",
    )
    go, _, _ = materialize_discovered_binding(
        connection_id="opencode-account",
        provider="opencode",
        model="opencode-go/deepseek-v4-pro",
    )
    assert opencode.model == "opencode/gemini-3.5-flash-lite"
    assert google.model == "google/gemini-3.5-flash-lite"
    assert go.model == "opencode-go/deepseek-v4-pro"
    assert len({opencode.binding_id, google.binding_id, go.binding_id}) == 3
    assert format_candidate_id("opencode", opencode.model) == (
        "opencode/opencode/gemini-3.5-flash-lite"
    )
    assert format_candidate_id("opencode", google.model) == (
        "opencode/google/gemini-3.5-flash-lite"
    )


def test_instruction_compatibility_distinguishes_upstreams() -> None:
    """Verified upstreams are FULL; siblings are UNKNOWN; GC is INCOMPATIBLE."""
    assert (
        instruction_compatibility_for_opencode_model("opencode/gemini-3.5-flash-lite")
        is InstructionCompatibility.FULL
    )
    assert (
        instruction_compatibility_for_opencode_model("google/gemini-3.5-flash-lite")
        is InstructionCompatibility.UNKNOWN
    )
    assert (
        instruction_compatibility_for_opencode_model("generalcompute/deepseek-v3.1")
        is InstructionCompatibility.INCOMPATIBLE
    )
    assert (
        instruction_compatibility_for_opencode_model("some-new-lab/model-1")
        is InstructionCompatibility.UNKNOWN
    )


# ---------------------------------------------------------------------------
# Exact binding and role separation
# ---------------------------------------------------------------------------


def test_binding_roles_share_resource_but_stay_distinct() -> None:
    """Role splits the binding id, never the account or quota resource."""
    worker, w_profile, w_pool = materialize_discovered_binding(
        connection_id="opencode-account",
        provider="opencode",
        model="opencode/gemini-3.5-flash-lite",
        binding_role=BindingRole.BUILD,
    )
    orchestrator, o_profile, o_pool = materialize_discovered_binding(
        connection_id="opencode-account",
        provider="opencode",
        model="opencode/gemini-3.5-flash-lite",
        binding_role=BindingRole.PLAN,
    )
    assert worker.binding_role is BindingRole.BUILD
    assert orchestrator.binding_role is BindingRole.PLAN
    assert worker.binding_id != orchestrator.binding_id
    assert w_profile.profile_id == o_profile.profile_id
    assert w_pool.pool_id == o_pool.pool_id


def test_exact_worker_binding_resolves_to_selected_identity() -> None:
    """The resolver returns the exact binding id, not a first match."""
    worker_a, profile_a, pool_a = materialize_discovered_binding(
        connection_id="opencode-account",
        provider="opencode",
        model="opencode/gemini-3.5-flash-lite",
        binding_role=BindingRole.BUILD,
    )
    adapter = _FakeAdapter(provider="opencode")
    registry = build_binding_registry(
        bindings=(worker_a,), profiles=(profile_a,), pools=(pool_a,)
    )
    resolved = resolve_execution_binding(
        registry=registry, binding_id=worker_a.binding_id, adapter=adapter
    )
    assert resolved.binding_id == worker_a.binding_id
    assert resolved.binding.model == "opencode/gemini-3.5-flash-lite"
    assert resolved.binding.binding_role is BindingRole.BUILD


# ---------------------------------------------------------------------------
# Deterministic lifecycle result
# ---------------------------------------------------------------------------


class _MockWorker(WorkerAdapter):
    @property
    def provider_name(self) -> str:
        return "opencode"

    def is_available(self) -> bool:
        return True

    def run(self, request: WorkerRequest) -> WorkerResult:
        if request.read_only:
            return WorkerResult(
                provider=self.provider_name,
                model=request.model,
                status=AttemptStatus.SUCCESS,
                summary="Scripted reviewer approved",
                stdout="VERDICT: PASS\n",
                stderr="",
            )
        (request.worktree_path / "calc.py").write_text("def add(a, b): return a + b\n")
        return WorkerResult(
            provider=self.provider_name,
            model=request.model,
            status=AttemptStatus.SUCCESS,
            summary="implemented add",
            stdout="done",
            stderr="",
            changed_paths=["calc.py"],
            has_changes=True,
        )


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    run_process(["git", "init", "-b", "main"], cwd=path)
    run_process(["git", "config", "user.name", "Test Runner"], cwd=path)
    run_process(["git", "config", "user.email", "test@localhost"], cwd=path)
    (path / "calc.py").write_text("# placeholder\n")
    run_process(["git", "add", "."], cwd=path)
    run_process(["git", "commit", "-m", "init"], cwd=path)


def _ready_readiness_service(tmp_path: Path) -> ReadinessService:
    service = ReadinessService(
        build_access_registry(default_account_connections()),
        ReadinessStore(tmp_path / "access-readiness.json"),
        which=lambda _name: "/fake/bin",
        max_age=timedelta(days=36500),
    )
    service.record_success("opencode-account")
    service.record_success("codex-chatgpt-account")
    return service


def _seed_verified_worker_posture(config_home: Path) -> None:
    """Seed an isolated owner config with a verified Class-A posture for the
    fake adapter's exact candidate identity used by the lifecycle test.

    Covers: explicitly authorized SETUP-ONLY
    fixture addition (orchestrator disposition `orch-f561e-disposition.md`,
    finding B1). This adds ONLY a synthetic, test-only policy record for the
    deterministic fake route; no production default, packaged policy, existing
    assertion, test name, skip marker or workflow semantics are changed, and no
    real vendor receives an attestation.
    """
    cfg_dir = config_home / "saberops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    today_iso = datetime.now(UTC).date().isoformat()
    cp_doc = {
        "version": 2,
        "providers": {"opencode": {"state": "ALLOWED"}},
        # Test-only UNENFORCED pools so the fake adapter's routes need no
        # capacity evidence; mirrors the authorized fixture pattern used by
        # the other migrated suites. No production/packaged policy is touched.
        "quota_pools": {
            "opencode-go": {"mode": "UNENFORCED", "overage_possible": False},
            "opencode-zen": {"mode": "UNENFORCED", "overage_possible": False},
        },
        "postures": {
            # Provider identity of the deterministic fake adapter
            # (`_MockWorker.provider_name == "opencode"`), covering the
            # packaged WORKER chain head and the reviewer ladder candidates
            # that the same fake adapter serves.
            "opencode": {
                "class": "A",
                "policy_urls": ["https://example.com/opencode-policy"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for lifecycle fake worker",
            }
        },
    }
    (cfg_dir / "control_plane.json").write_text(json.dumps(cp_doc), encoding="utf-8")


def test_worker_success_and_passing_gate_reaches_completed_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    _seed_verified_worker_posture(tmp_path / "xdg-config")
    repo = tmp_path / "repo"
    _init_repo(repo)
    db = Database(tmp_path / "orch.db")
    service = OrchestratorService(
        db=db,
        registry=AdapterRegistry([_MockWorker()]),
        worktree_base=tmp_path / "worktrees",
        readiness_service=_ready_readiness_service(tmp_path),
    )
    result = service.run_sync(
        task="Add function",
        repo_path=repo,
        gate_command=f"{sys.executable} -c pass",
        tier=Tier.T1,
    )
    assert result.passed is True
    assert result.status == RunStatus.COMPLETED


# ---------------------------------------------------------------------------
# --- folded from tests/test_h10_web_leftovers.py (H10) ---
# ---------------------------------------------------------------------------

REMOVED_MODULES = (
    "saberops.project_mode",
    "saberops.wave_admission",
    "saberops.wave_models",
    "saberops.wave_plan_optimizer",
)


@pytest.mark.parametrize("module", REMOVED_MODULES)
def test_removed_planning_modules_stay_deleted(module: str) -> None:
    assert importlib.util.find_spec(module) is None


def test_orchestrator_has_no_wave_admission_seam() -> None:
    from saberops.orchestrator import Orchestrator

    assert not hasattr(Orchestrator, "admit_wave")


def test_ready_frontier_keeps_no_wave_records() -> None:
    for name in ("ScheduledTask", "ScheduledWave", "WaveScheduleError"):
        assert not hasattr(ready_frontier, name)


# ---------------------------------------------------------------------------
# --- folded from tests/test_h19_plan_and_tool_layers.py (H19) ---
# ---------------------------------------------------------------------------

def test_chained_wave_scheduler_and_run_report_are_absent() -> None:
    for name in (
        "schedule_chained_waves",
        "build_plan_run_report",
        "PlanRunReport",
        "HeldSummary",
    ):
        assert not hasattr(ready_frontier, name)


def test_run_config_and_request_carry_no_tool_refs() -> None:
    assert "tool_refs" not in {field.name for field in dataclasses.fields(RunConfig)}
    assert "tool_refs" not in {field.name for field in dataclasses.fields(RunRequest)}


def test_logical_tool_registry_modules_are_absent() -> None:
    for module in (
        "saberops.tooling.contracts",
        "saberops.tooling.generator",
        "saberops.tooling.invocation",
        "saberops.tooling.registry",
    ):
        assert importlib.util.find_spec(module) is None


def test_cli_refuses_the_tool_flag_and_tools_command() -> None:
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["run", "--task", "task", "--tool", "bundle.tool"])
    with pytest.raises(SystemExit):
        parser.parse_args(["tools", "list"])


# ---------------------------------------------------------------------------
# --- folded from tests/test_h21_dead_code_sweep.py (H21) ---
# ---------------------------------------------------------------------------

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_core.py"


def test_review_round_state_machine_and_codec_are_absent() -> None:
    for name in (
        "ReviewRoundState",
        "initial_review_round_state",
        "next_review_round",
        "final_repair_allowed",
        "review_round_state_to_json",
        "review_round_state_from_json",
        "_POLICY_VERDICT_ALIASES",
    ):
        assert not hasattr(review_policy, name)


def test_inbox_store_enumerators_are_absent() -> None:
    for name in (
        "InboxStore",
        "list_inbox_stores",
        "list_known_runtimes",
        "_owner_db_resolved_path",
    ):
        assert not hasattr(runtime, name)
        assert not hasattr(runtime.ProjectRuntimeManager, name)


def test_supervisor_and_store_helpers_are_absent() -> None:
    assert not hasattr(supervisor.RunSupervisor, "observe_long_worker")
    assert not hasattr(db.Database, "mark_worker_stalled")
    assert not hasattr(db.Database, "update_attempt_trace")
    assert not hasattr(agent_sessions, "legacy_session")


def test_benchmark_rig_defines_no_blocked_candidate_sha_helper() -> None:
    tree = ast.parse(SCRIPT.read_text())
    defined = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    assert "first_blocked_candidate_sha" not in defined


# ---------------------------------------------------------------------------
# --- folded from tests/test_h31_second_dead_code_pass.py (H31) ---
# ---------------------------------------------------------------------------

def _absent(module_name: str, *names: str) -> None:
    module = importlib.import_module(module_name)
    for name in names:
        assert not hasattr(module, name), f"{module_name}.{name} came back"


def _method_absent(module_name: str, owner: str, *names: str) -> None:
    module = importlib.import_module(module_name)
    cls = getattr(module, owner)
    for name in names:
        assert not hasattr(cls, name), f"{module_name}.{owner}.{name} came back"


def test_removed_plan_and_slicing_surface_is_absent() -> None:
    """Covers: in-run plan/package writers and the deleted projections are gone."""
    for module in ("saberops.candidate_diff", "saberops.gate_outcome_projection"):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(module)
    _method_absent(
        "saberops.db",
        "Database",
        "inherit_continuation_plan",
        "list_run_plans",
        "update_run_plan",
        "create_run_plan",
        "create_plan_step",
        "update_plan_step",
        "create_work_package",
        "set_work_package_scope",
        "get_work_package",
        "update_work_package_candidate",
    )
    _absent(
        "saberops.models",
        "IndependentWorkDecision",
        "DeterministicIntegration",
        "PostIntegrationValidation",
        "IndependenceState",
        "IntegrationDisposition",
        "PostIntegrationValidationState",
        "IndependentWorkBranch",
        "IntegrationParticipant",
    )


def test_removed_routing_and_dispatch_helpers_are_absent() -> None:
    """Covers: dead routing, effort, quota and projection helpers stay deleted."""
    _absent("saberops.dispatch", "refresh_quota_evidence")
    _absent("saberops.control_plane.policy", "effective_global_slot_limit")
    _absent(
        "saberops.control_plane.bindings",
        "_indexed",
        "_RESERVED_PROFILE_OVERLAY_KEYS",
    )
    _method_absent("saberops.control_plane.bindings", "ExecutionBinding", "supports_role")
    _method_absent(
        "saberops.control_plane.effort", "OrchestratorExecutionConfig", "bounds_for"
    )
    _absent("saberops.ready_frontier", "_STRUCTURAL_REASONS")
    _absent("saberops.routing_config", "_is_muse_id")
    _method_absent("saberops.routing_config", "ValidatedRouting", "role_groups")
    _absent("saberops.models", "GATE_SCRATCH_MODE_ORDER")


def test_removed_observability_and_scheduling_helpers_are_absent() -> None:
    """Covers: unused trace, report, supervisor and runtime readers stay deleted."""
    _method_absent(
        "saberops.observability.trace",
        "AttemptTraceRecorder",
        "record_failure",
        "ingest_native_event",
    )
    _absent("saberops.observability.trace", "_summary_digest")
    _absent("saberops.observability.run_report", "_routing_digest")
    _method_absent(
        "saberops.supervisor",
        "RunSupervisor",
        "get_transcript_bytes",
        "is_execution_live",
        "get_process",
    )
    _method_absent(
        "saberops.runtime",
        "ProjectRuntimeManager",
        "for_active",
        "for_repo",
        "for_run",
        "for_identity",
    )
    _absent("saberops.runtime_gate", "_digest_seconds")
    _absent("saberops.pause_work", "paused_run_paths")
    _absent("saberops.project", "project_db_path")


def test_removed_acceptance_and_store_helpers_are_absent() -> None:
    """Covers: dead acceptance markers, listeners and usage readers stay deleted."""
    _absent(
        "saberops.autonomous_runtime",
        "_accept_marker",
        "_parse_accept_marker",
        "ACCEPT_EVIDENCE_PREFIX",
    )
    _method_absent(
        "saberops.autonomous_runtime", "AutonomousSupervisor", "_policy_bindings"
    )
    _method_absent("saberops.orchestrator", "Orchestrator", "_autonomous_pre_accept_valid")
    _method_absent(
        "saberops.db",
        "Database",
        "add_event_listener",
        "remove_event_listener",
        "aggregate_provider_usage",
        "get_latest_review",
        "get_worker_checkpoint_for_attempt",
    )
    _absent("saberops.validation_policy", "with_validation_policy")
    _absent("saberops.owner_actions", "now_iso_timestamp")


def test_removed_web_and_adapter_leftovers_are_absent() -> None:
    """Covers: web-only constants and dead adapter/usage helpers stay deleted."""
    _absent(
        "saberops.web",
        "_PROVIDERS",
        "_TIERS",
        "_DEFAULT_GATE_COMMAND",
        "TERMINAL_EVENT_TYPES",
        "OWNER_ACTION_SSE_EVENT_TYPES",
        "_ACCOUNT_LABELS",
        "_UPSTREAM_LABELS",
    )
    _absent(
        "saberops.cli_usage",
        "CLIS",
        "MAX_LOG_BYTES",
        "MAX_LOG_FILES",
        "LIMIT_PROVIDERS",
    )
    _absent("saberops.capacity.probes", "ProbeWindow")
    _method_absent("saberops.workers.registry", "AdapterRegistry", "get_available_providers")
    _absent("saberops.native_workers", "_ClaimFields")
    _absent("saberops.attendance", "heartbeat_age")
    _absent("saberops.auto_accept", "_latest_event_id")
    _absent("saberops.run_titles", "chat_title")
    _absent("saberops.control_plane.binding_store", "_BINDING_STORE_DIR")
    _absent("saberops.control_plane.quota_policy", "_candidate_ids")
    _method_absent(
        "saberops.session_journal", "SessionJournal", "last_turn"
    )


def test_kept_safety_and_evidence_surfaces_are_present() -> None:
    """Covers: check protection, admission, review/acceptance and teardown stay."""
    from saberops import (
        gate_runner,
        gate_scope,
        job_evidence,
        paths,
        questions,
        routing_config,
        session_control,
        session_runtime,
    )
    from saberops.capacity import loop
    from saberops.control_plane import policy
    from saberops.db import Database
    from saberops.gate_profiles import GateProfile
    from saberops.jobs import service as jobs_service
    from saberops.owner_actions import OwnerActionSupervisor
    from saberops.sandbox.isolation import WorkerIsolationPolicy
    from saberops.storage_budget import StorageLedger
    from saberops.storage_cleanup import Inventory
    from saberops.validation_policy import MAX_WORKER_INSTRUCTION_LINES
    from saberops.workers.registry import AdapterRegistry

    # Check protection stays first-class, not test-only.
    assert callable(gate_scope.check_gate_protection)
    assert gate_scope.PROTECTED_GATE_SCRIPT_PATHS
    # Gate admission and its drill surface stay.
    assert callable(gate_runner.host_disk_admission)
    assert hasattr(gate_runner, "GateSlotPoolProtocol")
    assert hasattr(gate_runner.GateSlotPool, "current_lease")
    assert hasattr(GateProfile, "render_commands")
    # Review and acceptance evidence stay reachable.
    assert hasattr(Database, "get_findings_for_review")
    assert hasattr(Database, "get_findings_for_run")
    assert hasattr(OwnerActionSupervisor, "request_review")
    assert hasattr(OwnerActionSupervisor, "request_accept")
    assert hasattr(Database, "get_active_owner_action")
    # Steering and its undelivered-note guard stay.
    assert callable(jobs_service.undelivered_steering_notes)
    # Worker instruction budget, storage drills, question and session reads stay.
    assert MAX_WORKER_INSTRUCTION_LINES > 0
    assert hasattr(StorageLedger, "active_reservations")
    assert hasattr(Inventory, "by_class")
    assert hasattr(questions.OwnerQuestionQueue, "questions_for_run")
    assert hasattr(paths, "is_legacy_path")
    assert hasattr(paths, "get_projects_registry_path")
    assert hasattr(AdapterRegistry, "get_registered_providers")
    assert hasattr(session_control.SessionControls, "link_chat")
    assert session_runtime.REQUIRED_SERVER_ROUTES
    assert callable(job_evidence.read_attempt_manifest)
    assert routing_config.ROUTED_ROLES
    assert hasattr(Database, "set_run_title")
    assert hasattr(Database, "journal_record_started")
    # The live isolation check (not the unused convenience predicate) stays.
    assert hasattr(WorkerIsolationPolicy, "location_of")
    # Test teardown for schedulers started by tests stays.
    assert callable(loop.stop_scheduler)
    # Policy load/parsing stays even though its dead helper went.
    assert callable(policy.load_control_plane_policy)
