"""ReviewEngine reviewer fallback ladder (ported production path).

Ported from the removed test_r3e1 reviewer-fallback chain checks: the
engine resolves the owner reviewer binding chain and honours the review
budget through the real registry seam."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from saberops.control_plane import (
    BindingRole,
    OwnerBindings,
    load_owner_bindings,
    materialize_discovered_binding,
    save_owner_bindings,
    upsert_owner_binding,
)
from saberops.db import Database
from saberops.models import (
    Attempt,
    AttemptStatus,
    DispatchStage,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
    Tier,
    WorkerCandidate,
    WorkerRequest,
    WorkerResult,
)
from saberops.review_binding import bound_review
from saberops.workers.base import WorkerAdapter
from saberops.workers.registry import AdapterRegistry

_CREATED = "2026-09-25T00:00:00+00:00"


def _seed_verified_opencode_posture(config_home: Path) -> None:
    """Seed an isolated owner config with a verified class-A posture for the
    synthetic ``opencode`` provider used by this module's dispatch fixtures.

    Covers: authorized setup-only fixture migration.
    The R3E1 fixtures dispatch synthetic ``opencode/<model>`` candidates with no
    matching posture record, so the accepted M2-4b admission seam rightfully
    returns ``quota_blocked`` (POSTURE_UNVERIFIED fails closed).  This seeds
    ONLY the synthetic provider identity those fixtures use; no assertion,
    parameter or expected model list changes, no real vendor receives an
    attestation, and no production posture/admission/billing logic is touched.
    ``verified_on`` is stamped at run time with a 90-day TTL so replay never
    expires.  The drawn pool is the non-overage synthetic ``opencode`` default,
    so no quota evidence is required.
    """
    cfg_dir = config_home / "saberops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    today_iso = datetime.now(UTC).date().isoformat()
    cp_doc = {
        "version": 2,
        "providers": {
            "opencode": {"state": "ALLOWED"},
            "codex": {"state": "ALLOWED"},
            "cline": {"state": "ALLOWED"},
        },
        "quota_pools": {},
        "postures": {
            "opencode": {
                "class": "A",
                "policy_urls": ["https://example.com/synthetic-test-posture"],
                "ttl_days": 90,
                "verified_on": today_iso,
                "note": "synthetic verified test posture for ported dispatch fixtures",
            }
        },
    }
    (cfg_dir / "control_plane.json").write_text(json.dumps(cp_doc), encoding="utf-8")

@pytest.fixture()
def dispatch_posture(isolated: Path) -> Path:
    """Hermetic verified class-A posture for the synthetic ``opencode``
    dispatch fixtures in this module (setup-only fixture migration)."""
    _seed_verified_opencode_posture(isolated / "config")
    return isolated

def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t7@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "T-007"], cwd=path, check=True)
    (path / "Makefile").write_text("gate:\n\t@echo ok\n", encoding="utf-8")
    (path / "README.md").write_text("# t7\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=path, check=True, capture_output=True)
    return path

_R3E1_PROVIDER = "opencode"
_R3E1_WORKER_MODEL = "r3e1-worker-model"
_R3E1_REVIEWER_MODEL = "r3e1-reviewer-model"
_R3E1_CONNECTION = "r3e1-conn"


class _ScriptedAdapter(WorkerAdapter):
    """Hermetic adapter: implementer writes a file, reviewer passes."""

    def __init__(self, call_log: list[str], env_log: list[dict[str, str]]) -> None:
        self._call_log = call_log
        self._env_log = env_log

    @property
    def provider_name(self) -> str:
        return _R3E1_PROVIDER

    def is_available(self) -> bool:
        return True

    def run(self, request: WorkerRequest) -> WorkerResult:
        if request.read_only:
            self._call_log.append(f"review:{request.model}")
            self._env_log.append(dict(request.env) if request.env else {})
            return WorkerResult(
                provider=self.provider_name,
                model=request.model,
                status=AttemptStatus.SUCCESS,
                summary="Scripted reviewer approved",
                stdout="VERDICT: PASS\n",
                stderr="",
                changed_paths=[],
                has_changes=False,
            )
        self._call_log.append(request.model)
        (request.worktree_path / "r3e1.txt").write_text("r3e1 candidate\n", encoding="utf-8")
        return WorkerResult(
            provider=self.provider_name,
            model=request.model,
            status=AttemptStatus.SUCCESS,
            summary="Wrote r3e1.txt",
            stdout="",
            stderr="",
            changed_paths=["r3e1.txt"],
            has_changes=True,
        )

def _seed_reviewable_run(db: Database, repo: Path, run_id: str) -> None:
    """Seed one reviewable run bound to the isolated owner control plane.

    Covers: authorized setup-only fixture migration
    for the synthetic r3e1 reviewable run.  Attaching the frozen owner
    control-plane snapshot (with the ``dispatch_posture`` fixture's verified
    synthetic ``opencode`` posture) is setup only: the run's frozen contract now
    reflects the same isolated owner policy the reviewer dispatch is evaluated
    against, exactly as ``tests/test_r3e1_reviewer_dispatch_authority.py`` does.
    No assertion, candidate, or expected model list changes.
    """
    from saberops.control_plane.policy import freeze_control_plane_policy, load_control_plane_policy

    frozen = freeze_control_plane_policy(load_control_plane_policy())
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    db.create_run(
        Run(
            id=run_id,
            task="r3e1 dispatch authority probe",
            target_repo=str(repo),
            base_commit=base,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="true",
            status=RunStatus.RUNNING,
            created_at=_CREATED,
            control_plane_snapshot_json=frozen.as_json(),
            control_plane_snapshot_digest=frozen.digest,
        )
    )
    db.create_attempt(
        Attempt(
            id=f"{run_id}-a1",
            run_id=run_id,
            attempt_number=1,
            provider=_R3E1_PROVIDER,
            model=_R3E1_WORKER_MODEL,
            worktree_path=str(repo),
            branch_name="main",
            status=AttemptStatus.SUCCESS,
            commit_sha=base,
            created_at=_CREATED,
        )
    )

@pytest.mark.parametrize(
    "first_outcome,limit,expected_models",
    [
        ("failed", 2, ["review-first", "review-second"]),
        ("failed", 1, ["review-first"]),
        ("block", 2, ["review-first"]),
    ],
)
def test_ported_owner_reviewer_chain_respects_fallback_budget(
    isolated: Path,
    dispatch_posture: Path,
    tmp_path: Path,
    first_outcome: str,
    limit: int,
    expected_models: list[str],
) -> None:
    """Ported from test_owner_reviewer_chain_respects_fallback_budget_and_substantive_block."""
    from saberops.models import ReviewVerdict
    from saberops.review import ReviewEngine

    owner = OwnerBindings()
    ids: list[str] = []
    for model in ("review-first", "review-second", "unpicked-review"):
        binding, profile, pool = materialize_discovered_binding(
            connection_id=_R3E1_CONNECTION,
            provider=_R3E1_PROVIDER,
            model=model,
            binding_role=BindingRole.CHECK,
        )
        owner = upsert_owner_binding(owner, binding=binding, profile=profile, pool=pool)
        ids.append(binding.binding_id)
    save_owner_bindings(owner.with_role_order("reviewer", ids[:2]))
    repo = _git_repo(tmp_path / "repo")
    db = Database(tmp_path / "review.db")
    _seed_reviewable_run(db, repo, "fallback-review")
    calls: list[str] = []
    envs: list[dict[str, str]] = []
    scripted = _ScriptedAdapter(calls, envs)
    real_run = _ScriptedAdapter.run

    def scripted_run(self: _ScriptedAdapter, request: WorkerRequest) -> WorkerResult:
        result = real_run(self, request)
        if request.model == "review-first" and first_outcome == "failed":
            return replace(result, status=AttemptStatus.FAILED, stdout="", error="down")
        if request.model == "review-first" and first_outcome == "block":
            return replace(result, stdout="VERDICT: BLOCK\nSUMMARY: Missing work\n")
        return result

    scripted.run = scripted_run.__get__(scripted)  # type: ignore[method-assign]
    engine = ReviewEngine(db=db, registry=AdapterRegistry([scripted]), readiness_service=None)
    result = engine.review_run(
        "fallback-review",
        review_limit=limit,
        reviewer_override=WorkerCandidate(
            provider=_R3E1_PROVIDER, model="review-first", binding_id=ids[0]
        ),
    )
    assert calls == [f"review:{model}" for model in expected_models]
    assert [env["ORCH_EXECUTION_BINDING_ID"] for env in envs] == ids[: len(expected_models)]
    if first_outcome == "block":
        assert result.verdict is ReviewVerdict.BLOCK
    elif limit == 2:
        assert result.verdict is ReviewVerdict.PASS


def test_ported_reviewer_selection_uses_injected_registry(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ported from test_reviewer_surfaces_use_injected_registry (no HTTP)."""
    from saberops.service import OrchestratorService

    reviewer, profile, pool = materialize_discovered_binding(
        connection_id=_R3E1_CONNECTION,
        provider=_R3E1_PROVIDER,
        model=_R3E1_REVIEWER_MODEL,
        binding_role=BindingRole.CHECK,
    )
    save_owner_bindings(
        upsert_owner_binding(OwnerBindings(), binding=reviewer, profile=profile, pool=pool)
    )

    def _empty_default(cls: Any) -> AdapterRegistry:
        return AdapterRegistry(adapters=[])

    monkeypatch.setattr(AdapterRegistry, "default", classmethod(_empty_default))
    injected = AdapterRegistry([_ScriptedAdapter([], [])])
    service = OrchestratorService(registry=injected)
    # Resolution goes through the injected registry, never a fresh default:
    # with an empty default this would raise NO_ADAPTER otherwise.
    result = service.set_reviewer_binding(reviewer.binding_id)
    assert result["selected_binding_id"] == reviewer.binding_id
    assert load_owner_bindings().role_binding_ids("reviewer") == (reviewer.binding_id,)


def test_structured_findings_accept_absent_optional_fields() -> None:
    """The production findings protocol accepts omitted optional fields.

    Covers: D-0045 retained-behavior repair of the surviving
    ``review_policy._optional_string`` ``None`` branch through the live
    ``parse_review_findings`` seam.  The payload is a real reviewer-shaped
    answer; the parsed evidence semantics and computed disposition are
    asserted, not the private helper call.
    """
    from saberops.review_policy import ReviewPolicyVerdict, parse_review_findings

    answer = (
        "VERDICT: PASS_WITH_BACKLOG\n"
        "Review notes only.\n\n"
        "```json\n"
        '{"findings": [{"id": "N1", "classification": "N1", '
        '"title": "Cosmetic naming", "severity": "low", '
        '"invariant_or_requirement": "Names stay readable", '
        '"failure_scenario": "None", '
        '"evidence": "cosmetic only; non-blocking backlog note", '
        '"minimum_correction": "Rename the local variable", '
        '"repair_scope": "LOCAL_MECHANICAL"}]}\n'
        "```\n"
    )
    parsed = parse_review_findings(answer)
    assert parsed.verdict is ReviewPolicyVerdict.PASS_WITH_BACKLOG
    assert parsed.summary == ""
    assert len(parsed.findings) == 1
    finding = parsed.findings[0]
    # Absent optional fields are retained as ``None``; required evidence is intact.
    assert finding.contract_reference is None
    assert finding.code_location is None
    assert finding.evidence == "cosmetic only; non-blocking backlog note"
    assert finding.blocking is False


# ---------------------------------------------------------------------------
# --- grouped review sessions (R2, ADR-0126) ---
# ---------------------------------------------------------------------------


class _SessionAdapter(WorkerAdapter):
    """Hermetic session reviewer: returns scripted outputs, one call each."""

    def __init__(self, outputs: list[str], provider: str = _R3E1_PROVIDER) -> None:
        self._outputs = list(outputs)
        self._provider = provider
        self.calls: list[str] = []

    @property
    def provider_name(self) -> str:
        return self._provider

    def is_available(self) -> bool:
        return True

    def run(self, request: WorkerRequest) -> WorkerResult:
        self.calls.append(request.task)
        output = self._outputs.pop(0) if len(self._outputs) > 1 else self._outputs[0]
        return WorkerResult(
            provider=self._provider,
            model=request.model,
            status=AttemptStatus.SUCCESS,
            summary="Scripted session review",
            stdout=output,
            stderr="",
            changed_paths=[],
            has_changes=False,
        )


def _session_commits(tmp_path: Path, count: int) -> tuple[Path, str, list[str]]:
    """One base plus ``count`` disjoint lane commits on their own branches."""
    repo = _git_repo(tmp_path / "session-repo")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    shas: list[str] = []
    for index in range(count):
        subprocess.run(
            ["git", "checkout", "-q", "-b", f"lane-{index}", base],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        (repo / f"lane-{index}.txt").write_text(f"lane {index}\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", f"lane {index}"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        shas.append(
            subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )
        subprocess.run(
            ["git", "checkout", "-q", "main"], cwd=repo, check=True, capture_output=True
        )
    return repo, base, shas


def _seed_session_lanes(
    db: Database,
    repo: Path,
    base: str,
    shas: list[str],
    frozen: Any,
) -> list[Any]:
    from saberops.models import Attempt, AttemptStatus
    from saberops.review_session import session_lane

    lanes = []
    for index, sha in enumerate(shas):
        run_id = f"session-run-{index}"
        db.create_run(
            Run(
                id=run_id,
                task=f"lane {index}\n\nAcceptance:\n- the lane file exists\n",
                target_repo=str(repo),
                base_commit=base,
                tier=Tier.T1,
                training_allowed=True,
                gate_command="true",
                status=RunStatus.COMPLETED,
                created_at=_CREATED,
                control_plane_snapshot_json=frozen.as_json(),
                control_plane_snapshot_digest=frozen.digest,
            )
        )
        db.create_attempt(
            Attempt(
                id=f"{run_id}-a1",
                run_id=run_id,
                attempt_number=1,
                provider=_R3E1_PROVIDER,
                model=f"worker-{index}",
                worktree_path=str(repo),
                branch_name=f"lane-{index}",
                status=AttemptStatus.SUCCESS,
                commit_sha=sha,
                created_at=_CREATED,
            )
        )
        lanes.append(
            session_lane(
                db,
                lane_id=f"L{index}",
                run_id=run_id,
                candidate_sha=sha,
                repo=repo,
            )
        )
    return lanes


def _session_answer(shas: list[str], *, skip: set[str] | None = None) -> str:
    skip = skip or set()
    lines: list[str] = []
    for index in range(len(shas)):
        lane = f"L{index}"
        if lane in skip:
            continue
        lines.append(f"LANE {lane} VERDICT: PASS")
        lines.append(f"LANE {lane} CLAUSE 1: PASS — lane-{index}.txt exists")
    lines.append("")
    lines.append("CROSS-LANE: NONE")
    return "\n".join(lines) + "\n"


def test_session_plan_is_off_by_default_and_oversized_lane_goes_solo(
    isolated: Path, tmp_path: Path
) -> None:
    """Closest: ``test_ported_owner_reviewer_chain_respects_fallback_budget``.

    That is the only existing dispatch-budget test in this module and it covers
    one run's reviewer ladder, so it has no lanes to plan and no session limit
    to apply.  Planning is the new deterministic seam: a lane over a limit, on a
    different admission policy, or beyond the cap must be reviewed alone.
    """
    from saberops.review_session import (
        DEFAULT_REVIEW_SESSION_MAX_LANES,
        ReviewSessionError,
        SessionMember,
        load_review_session_max_lanes,
        plan_session,
        review_session_max_lanes,
        set_review_session_max_lanes,
    )

    members = [
        SessionMember(lane_id="L0", run_id="r0", candidate_sha="a" * 40, policy_key="p"),
        SessionMember(
            lane_id="L1",
            run_id="r1",
            candidate_sha="b" * 40,
            diff_bytes=90_000,
            policy_key="p",
        ),
        SessionMember(lane_id="L2", run_id="r2", candidate_sha="c" * 40, policy_key="p"),
        SessionMember(
            lane_id="L3",
            run_id="r3",
            candidate_sha="d" * 40,
            changed_lines=2000,
            policy_key="p",
        ),
        SessionMember(lane_id="L4", run_id="r4", candidate_sha="e" * 40, policy_key="q"),
    ]

    off = plan_session(members, 1)
    assert off.grouped == ()
    assert {lane.member.lane_id for lane in off.solo} == {"L0", "L1", "L2", "L3", "L4"}
    assert {lane.reason for lane in off.solo} == {"grouped_review_off"}

    planned = plan_session(members, 4)
    assert [member.lane_id for member in planned.grouped] == ["L0", "L2"]
    solo = {lane.member.lane_id: lane.reason for lane in planned.solo}
    assert solo["L1"] == "session_too_large"
    assert solo["L3"] == "session_too_large"
    assert solo["L4"] == "session_mixed_policy"

    setting = tmp_path / "review-session.json"
    assert load_review_session_max_lanes(setting) == DEFAULT_REVIEW_SESSION_MAX_LANES
    set_review_session_max_lanes(4, setting)
    assert load_review_session_max_lanes(setting) == 4
    assert review_session_max_lanes(2) == 2
    setting.write_text('{"version": 1, "max_lanes": 9}', encoding="utf-8")
    with pytest.raises(ReviewSessionError):
        load_review_session_max_lanes(setting)


def test_session_parser_binds_each_lane_and_blocks_only_the_offender() -> None:
    """Closest: ``test_ported_owner_reviewer_chain_respects_fallback_budget``.

    That test proves one run's reviewer can return a substantive BLOCK, but it
    has one run and one verdict, so it cannot assert per-lane parsing, a
    single-lane missing section, or a cross-lane finding.  The session answer is
    a new grammar and is checked here without any model call.
    """
    from saberops.review_session import SessionMember, parse_session_output

    members = [
        SessionMember(lane_id=f"L{index}", run_id=f"r{index}", candidate_sha=str(index) * 40)
        for index in range(4)
    ]
    clauses = {member.lane_id: ("the lane file exists",) for member in members}
    answer = (
        "LANE L0 VERDICT: PASS\n"
        "LANE L0 CLAUSE 1: PASS — lane-0.txt exists\n"
        "LANE L2 VERDICT: PASS\n"
        "LANE L2 CLAUSE 1: PASS — lane-2.txt exists\n"
        "LANE L3 VERDICT: PASS\n"
        "LANE L3 CLAUSE 1: PASS — lane-3.txt exists\n"
        "CROSS-LANE FINDING: high | lanes: L0,L3 | offender: L0 | "
        "shared.py:helper — duplicated helper\n"
    )
    parsed = parse_session_output(answer, members=members, clauses=clauses)

    assert [verdict.verdict.value for verdict in parsed.verdicts] == [
        "BLOCK",
        "BLOCK",
        "PASS",
        "PASS",
    ]
    # A lane with no section is blocked for that lane only, with one re-ask.
    assert parsed.verdicts[1].format_retry_eligible is True
    assert parsed.verdicts[2].format_retry_eligible is False
    # A stated offender blocks only itself, even though L3 was named too.
    assert parsed.verdicts[0].findings
    assert parsed.verdicts[3].findings == ()
    assert parsed.cross_lane_ok is True
    assert parsed.format_reask_eligible is True

    no_offender = parse_session_output(
        "LANE L0 VERDICT: PASS\nLANE L0 CLAUSE 1: PASS — ok\n"
        "LANE L1 VERDICT: PASS\nLANE L1 CLAUSE 1: PASS — ok\n"
        "CROSS-LANE FINDING: low | lanes: L0,L1 | duplicated helper\n",
        members=members[:2],
        clauses=clauses,
    )
    assert [verdict.verdict.value for verdict in no_offender.verdicts] == [
        "BLOCK",
        "BLOCK",
    ]

    unreadable = parse_session_output(
        "LANE L0 VERDICT: PASS\nLANE L0 CLAUSE 1: PASS — ok\n"
        "CROSS-LANE: MAYBE\n",
        members=members[:1],
        clauses=clauses,
    )
    assert unreadable.cross_lane_ok is False
    assert unreadable.verdicts[0].verdict.value == "PASS"
    assert unreadable.format_reask_eligible is True

    # The one re-ask's cross-lane section replaces the unreadable first one.
    repaired = parse_session_output(
        "LANE L0 VERDICT: PASS\nLANE L0 CLAUSE 1: PASS — ok\n"
        "CROSS-LANE: MAYBE\n",
        members=members[:1],
        clauses=clauses,
        cross_lane_text="CROSS-LANE: NONE\n",
    )
    assert repaired.cross_lane_ok is True
    assert repaired.format_reask_eligible is False


def test_session_review_records_one_bound_verdict_per_lane(
    isolated: Path, dispatch_posture: Path, tmp_path: Path
) -> None:
    """Closest: ``test_ported_owner_reviewer_chain_respects_fallback_budget``.

    That test drives the ordinary single-run review engine end to end.  A
    session has no single run to assert against: it must call the reviewer once,
    write one review row and one binding event per lane, and bind through the
    seam.  The fake adapter below is the only reviewer; no vendor CLI runs.
    """
    from saberops.control_plane.policy import (
        freeze_control_plane_policy,
        load_control_plane_policy,
    )
    from saberops.review_session import (
        SESSION_COMPLETED_EVENT,
        SESSION_STARTED_EVENT,
        SESSION_VERDICT_EVENT,
        ReviewSessionEngine,
        build_session_tree,
    )
    from saberops.workers.registry import AdapterRegistry

    repo, base, shas = _session_commits(tmp_path, 4)
    frozen = freeze_control_plane_policy(load_control_plane_policy())
    db = Database(tmp_path / "session.db")
    lanes = _seed_session_lanes(db, repo, base, shas, frozen)
    adapter = _SessionAdapter([_session_answer(shas)])

    engine = ReviewSessionEngine(registry=AdapterRegistry([adapter]))
    outcome = engine.run_session(
        repo=repo,
        base_sha=base,
        lanes=lanes,
        reviewer_override=WorkerCandidate(
            provider=_R3E1_PROVIDER, model="session-reviewer"
        ),
    )

    assert outcome.error is None
    assert len(outcome.reviews) == 4
    assert {review.verdict.value for _, review in outcome.reviews} == {"PASS"}
    assert len(adapter.calls) == 1
    assert outcome.format_reask_used is False

    tree = build_session_tree(
        repo,
        base_sha=base,
        members=[lane.member for lane in lanes],
        session_id=outcome.session_id,
        created_at=datetime.fromisoformat(outcome.tree_created_at),
    )
    assert tree.combined_sha is not None
    assert outcome.tree_sha == tree.combined_sha
    assert outcome.tree_sha not in shas

    for index, sha in enumerate(shas):
        bound = bound_review(db, f"session-run-{index}", sha)
        assert bound is not None
        assert bound.provenance == "session"
        assert bound.review.verdict.value == "PASS"
        assert bound.source_ids[0] == outcome.session_id
        assert bound.source_ids[1]
        events = db.get_events_by_type(f"session-run-{index}", SESSION_VERDICT_EVENT)
        assert len(events) == 1
        payload = events[0].payload
        assert isinstance(payload, dict)
        assert payload["session_tree_sha"] == outcome.tree_sha
        assert payload["candidate_sha"] == sha
        assert payload["dispatch_evidence_id"] == bound.source_ids[1]

    anchor_events = db.get_events_by_type("session-run-0", SESSION_STARTED_EVENT)
    assert len(anchor_events) == 1
    completed = db.get_events_by_type("session-run-0", SESSION_COMPLETED_EVENT)
    assert len(completed) == 1
    dispatches = [
        dispatch
        for dispatch in db.get_dispatch_evidence_for_run("session-run-0")
        if dispatch.stage is DispatchStage.REVIEW
    ]
    assert len(dispatches) == 1
    assert dispatches[0].candidate_sha == outcome.tree_sha
    assert dispatches[0].association_id == outcome.session_id


@pytest.mark.parametrize("complete", [True, False])
def test_session_partial_answer_gets_exactly_one_format_reask(
    isolated: Path,
    dispatch_posture: Path,
    tmp_path: Path,
    complete: bool,
) -> None:
    """Closest: ``test_ported_owner_reviewer_chain_respects_fallback_budget``.

    That test bounds the reviewer *ladder*, one call per reviewer.  This one
    bounds the session's *format* re-ask: a partial answer is asked exactly once
    for the missing lane lines; a complete second answer passes, a still
    incomplete one blocks only the lane it could not read.
    """
    from saberops.control_plane.policy import (
        freeze_control_plane_policy,
        load_control_plane_policy,
    )
    from saberops.review_session import ReviewSessionEngine
    from saberops.workers.registry import AdapterRegistry

    repo, base, shas = _session_commits(tmp_path, 3)
    frozen = freeze_control_plane_policy(load_control_plane_policy())
    db = Database(tmp_path / "session.db")
    lanes = _seed_session_lanes(db, repo, base, shas, frozen)
    first = _session_answer(shas, skip={"L2"}).replace(
        "CROSS-LANE: NONE", "CROSS-LANE: MAYBE"
    )
    second = _session_answer(shas) if complete else _session_answer(shas, skip={"L2"})
    adapter = _SessionAdapter([first, second])

    outcome = ReviewSessionEngine(registry=AdapterRegistry([adapter])).run_session(
        repo=repo,
        base_sha=base,
        lanes=lanes,
        reviewer_override=WorkerCandidate(
            provider=_R3E1_PROVIDER, model="session-reviewer"
        ),
    )

    assert outcome.error is None
    assert outcome.format_reask_used is True
    assert len(adapter.calls) == 2
    assert outcome.parse is not None
    assert outcome.parse.cross_lane_ok is True
    verdicts = {lane_id: review.verdict.value for lane_id, review in outcome.reviews}
    assert verdicts["L0"] == "PASS"
    assert verdicts["L1"] == "PASS"
    assert verdicts["L2"] == ("PASS" if complete else "BLOCK")
    retries = db.get_events_by_type("session-run-0", "review_session_format_retry")
    assert len(retries) == 1
    payload = retries[0].payload
    assert isinstance(payload, dict)
    assert payload["usable"] is complete


def test_review_value_report_compares_grouped_and_solo_block_rates(
    isolated: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Closest: ``test_session_review_records_one_bound_verdict_per_lane``.

    That test proves a session writes one bound verdict per lane; it has no
    solo baseline and no history, so it cannot measure whether grouping lowered
    the block rate.  The report is the deterministic rule the owner accepted
    (design report §6): a grouped block rate more than ten points below the
    measured solo baseline drops the session cap to 3, and too few samples
    never guess.
    """
    from saberops.cli import main as cli_main
    from saberops.review_session import (
        MAX_SESSION_LANES,
        MEASURED_SESSION_CAP,
        REVIEW_VALUE_MARGIN,
        SESSION_VERDICT_EVENT,
        effective_session_cap,
        review_value_report,
    )

    run_id = "run_0123456789ab_abcdef1234"

    def build_store(name: str, solo_blocks: int, grouped_blocks: int) -> Database:
        db = Database(tmp_path / f"{name}.db")
        db.create_run(
            Run(
                id=run_id,
                task=f"review value {name}",
                target_repo=str(tmp_path),
                base_commit="0" * 40,
                tier=Tier.T1,
                training_allowed=True,
                gate_command="true",
                status=RunStatus.COMPLETED,
                created_at=_CREATED,
            )
        )
        for index in range(10):
            db.create_review(
                ReviewResult(
                    id=f"rev_solo_{name}_{index}",
                    run_id=run_id,
                    provider="fake",
                    model="fake-reviewer",
                    verdict=(
                        ReviewVerdict.BLOCK
                        if index < solo_blocks
                        else ReviewVerdict.PASS
                    ),
                    summary="solo lane",
                    created_at=_CREATED,
                )
            )
        for index in range(10):
            review_id = f"rev_session_{name}_{index}"
            verdict = (
                ReviewVerdict.BLOCK
                if index < grouped_blocks
                else ReviewVerdict.PASS
            )
            db.create_review(
                ReviewResult(
                    id=review_id,
                    run_id=run_id,
                    provider="fake",
                    model="session-reviewer",
                    verdict=verdict,
                    summary="session lane",
                    created_at=_CREATED,
                )
            )
            db.record_event(
                run_id,
                SESSION_VERDICT_EVENT,
                payload={
                    "review_id": review_id,
                    "verdict": verdict.value,
                    "session_id": f"session_{name}",
                    "candidate_sha": "1" * 40,
                },
            )
        # A derived batch verdict is a conjunction, never an independent
        # sample, so the report must ignore it even when it is a BLOCK.
        db.create_review(
            ReviewResult(
                id=f"rev_batch_{name}",
                run_id=run_id,
                provider="batch",
                model="derived",
                verdict=ReviewVerdict.PASS,
                summary="derived batch verdict",
                created_at=_CREATED,
            )
        )
        return db

    degraded = build_store("degraded", solo_blocks=5, grouped_blocks=2)
    report = review_value_report(degraded)
    assert (report.solo_reviews, report.solo_blocks) == (10, 5)
    assert (report.session_reviews, report.session_blocks) == (10, 2)
    assert report.sample_sufficient is True
    assert report.within_margin is False
    assert report.recommended_max_lanes == MEASURED_SESSION_CAP == 3
    assert effective_session_cap(degraded, MAX_SESSION_LANES) == 3
    assert effective_session_cap(degraded, 2) == 2

    within = build_store("within", solo_blocks=5, grouped_blocks=5)
    assert review_value_report(within).within_margin is True
    assert review_value_report(within).recommended_max_lanes == MAX_SESSION_LANES
    assert effective_session_cap(within, MAX_SESSION_LANES) == MAX_SESSION_LANES

    empty = Database(tmp_path / "empty.db")
    thin = review_value_report(empty)
    assert thin.sample_sufficient is False
    assert thin.within_margin is True
    assert thin.recommended_max_lanes == MAX_SESSION_LANES
    assert effective_session_cap(empty, MAX_SESSION_LANES) == MAX_SESSION_LANES
    assert REVIEW_VALUE_MARGIN == 0.10

    code = cli_main(
        ["batch", "review-value", "--db", str(degraded.db_path), "--json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["ok"] is True
    assert payload["recommended_max_lanes"] == 3
    assert payload["session_block_rate"] == 0.2
    assert payload["solo_block_rate"] == 0.5
