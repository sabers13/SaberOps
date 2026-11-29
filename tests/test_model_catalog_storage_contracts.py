"""Retained evidence contracts that used to share the direct-API test module.

The direct-API worker was removed (H17); these catalog and storage contracts
guarded other modules and stay covered.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from saberops.capacity.admission import matches_model_family
from saberops.db import DB_SCHEMA_VERSION, Database
from saberops.jobs.feasibility import feasible
from saberops.jobs.models import (
    NO_ROUTE_FOR_REQUIREMENTS,
    Job,
    JobRequirements,
    JobState,
    WaitingReason,
)
from saberops.jobs.service import submit_job
from saberops.mcp.guide import AMBIGUOUS_FAMILY_TOKENS, FAMILY_TOKENS, GUIDE
from saberops.mcp.tools import _job_guidance, _job_result
from saberops.models import Attempt, AttemptStatus, Run, RunStatus, Tier, WorkerCandidate
from saberops.routing_config import RoutingSnapshot


def _synthetic_catalog_model() -> Any:
    """One synthetic, non-secret catalog entry (no provider/account call)."""
    from saberops.model_access.connections import TriState
    from saberops.model_access.discovery import DiscoveredModel, ExecutionSupport

    return DiscoveredModel(
        connection_id="local-catalog",
        provider="testapi",
        backend="openai-compatible-api",
        model_id="test-model",
        display_name="Test model",
        discovery_status=TriState.TRUE,
        execution_support=ExecutionSupport.SUPPORTED,
        capabilities=(("tools", TriState.TRUE),),
        discovered_at="2026-01-02T03:04:05+00:00",
    )


def test_model_catalog_digest_and_serialization_contract() -> None:
    """Catalog construction/serialization/digest identity is deterministic.

    Covers: D-0045 retained-behavior repair of ``ModelCatalog.digest`` and
    ``build_model_catalog`` (the deleted A35 test was their only cover).
    Synthetic entries only; never a real account or provider.
    """
    from dataclasses import replace

    from saberops.model_access.discovery import ModelCatalog, build_model_catalog

    model = _synthetic_catalog_model()
    plain = replace(model, model_id="test-model-2", discovered_at=None)
    first = build_model_catalog((model, plain))
    same = ModelCatalog(models=(model, plain))
    assert first.to_dict() == same.to_dict()
    assert model.digest == same.models[0].digest
    assert len(model.digest) == 64

    payload = first.to_dict()
    serialized = json.dumps(payload)
    assert "api_key" not in serialized.lower()
    assert "credential" not in serialized.lower()
    restored = ModelCatalog.from_mapping(payload)
    assert restored == first
    assert restored.models[0].digest == model.digest
    # An entry with no discovery timestamp stays absent, not an empty string.
    assert restored.models[1].discovered_at is None

    # Digest identity follows observable content: a changed flag changes it.
    assert replace(model, stale=True).digest != model.digest


def test_model_catalog_store_override_pins_explicit_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ORCH_ACCESS_MODELS_STORE`` pins the explicit store path.

    Covers: D-0045 retained-behavior repair of ``web._model_catalog_store``'s
    override path (the deleted A35 test was its only cover) and the concrete
    default location under the owner state dir.
    """
    from saberops.model_access.discovery import ModelCatalogStore, build_model_catalog
    from saberops.web import _model_catalog_store

    explicit = tmp_path / "pinned" / "models.json"
    monkeypatch.setenv("ORCH_ACCESS_MODELS_STORE", str(explicit))
    store = _model_catalog_store()
    assert isinstance(store, ModelCatalogStore)
    assert store.path == explicit

    catalog = build_model_catalog((_synthetic_catalog_model(),))
    store.save(catalog)
    assert store.path == explicit
    assert store.load() == catalog

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("ORCH_ACCESS_MODELS_STORE")
    default = _model_catalog_store()
    assert default.path == tmp_path / "state" / "saberops" / ModelCatalogStore.FILENAME


def test_storage_audit_events_round_trip(tmp_path: Path) -> None:
    """GS-1 storage audit persistence is additive and idempotent.

    Covers: (bounded write transaction) and Amendment 1 §4
    (durable audit with task/run/artifact identity, bytes and reason).
    """
    db = Database(tmp_path / "orch.db")
    assert DB_SCHEMA_VERSION == 1  # additive tables never bump the schema version
    first = db.record_storage_event(
        at="2026-10-17T12:00:00+00:00",
        phase="intent",
        action="remove-worktree",
        artifact_class="attempt-worktree",
        artifact_ref="/tmp/wt/a1",
        artifact_identity="/tmp/wt/a1",
        reason="worktree-terminal-eligible",
        run_id="run1",
        project_id="proj-1",
        sha="a" * 40,
        policy_ref="owner-file:1:/tmp/gc.json",
        estimated_bytes=1024,
        detail={"branch": "orch/run1/a1"},
    )
    second = db.record_storage_event(
        at="2026-10-17T12:00:01+00:00",
        phase="result",
        action="remove-worktree",
        artifact_class="attempt-worktree",
        artifact_ref="/tmp/wt/a1",
        artifact_identity="/tmp/wt/a1",
        reason="worktree-removed",
        run_id="run1",
        project_id="proj-1",
        sha="a" * 40,
        estimated_bytes=900,
        actual_bytes=900,
    )
    assert second == first + 1

    events = db.list_storage_events()
    assert [event["phase"] for event in events] == ["intent", "result"]
    assert events[0]["run_id"] == "run1" and events[0]["project_id"] == "proj-1"
    assert events[0]["sha"] == "a" * 40
    assert json.loads(events[0]["detail_json"]) == {"branch": "orch/run1/a1"}
    assert db.list_storage_events(run_id="other") == []
    assert len(db.list_storage_events(artifact_ref="/tmp/wt/a1")) == 2

    # The record is durable across reopen, and the DB still opens at version 1.
    reopened = Database(tmp_path / "orch.db")
    assert len(reopened.list_storage_events()) == 2
    assert reopened.get_storage_vacuum_at("owner") is None
    reopened.record_storage_vacuum("owner", __import__("datetime").datetime(
        2026, 10, 17, 12, 0, tzinfo=__import__("datetime").UTC
    ))
    assert reopened.get_storage_vacuum_at("owner") is not None


# ---------------------------------------------------------------------------
# --- folded from tests/test_f21_family_tokens.py (F21) ---
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)


CLAUDE = WorkerCandidate(provider="anthropic", model="claude-sonnet-4-6")


CODEX = WorkerCandidate(provider="codex", model="gpt-5.6-terra")


OPENCODE_GO = WorkerCandidate(provider="opencode", model="opencode-go/deepseek-v4-flash")


OPENCODE_CHATGPT = WorkerCandidate(
    provider="opencode", model="opencode/gpt-5.6-terra"
)


OPENCODE_GO_CLAUDE = WorkerCandidate(
    provider="opencode", model="opencode-go/claude-haiku-5-5"
)


def _snapshot(*candidates: WorkerCandidate) -> RoutingSnapshot:
    return RoutingSnapshot(
        schema_version=3,
        source="test",
        source_path=None,
        content_hash="f21",
        role_chains=(("BUILD", (tuple(candidates),)),),
    )


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "f21@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "F21"], cwd=path, check=True)
    (path / "README.md").write_text("# f21\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=path, check=True, capture_output=True)
    return path


# ---------------------------------------------------------------------------
# the vocabulary
# ---------------------------------------------------------------------------


def test_supported_tokens_are_exactly_the_three_documented_ones() -> None:
    assert FAMILY_TOKENS == ("anthropic", "codex", "opencode-go")
    assert AMBIGUOUS_FAMILY_TOKENS == ("claude", "opencode")


@pytest.mark.parametrize(
    ("family", "candidate", "expected"),
    [
        ("anthropic", CLAUDE, True),
        ("codex", CODEX, True),
        ("opencode-go", OPENCODE_GO, True),
        # The two traps: `claude` also selects a Go-hosted Claude model and
        # `opencode` selects a ChatGPT-plan OpenCode model.
        ("claude", CLAUDE, True),
        ("claude", OPENCODE_GO_CLAUDE, True),
        ("opencode", OPENCODE_CHATGPT, True),
        ("opencode-go", OPENCODE_CHATGPT, False),
        ("anthropic", OPENCODE_GO_CLAUDE, False),
    ],
)
def test_matcher_semantics_are_unchanged(
    family: str, candidate: WorkerCandidate, expected: bool
) -> None:
    """F21 reuses the matcher; it does not change what a token matches."""
    assert matches_model_family(candidate, family) is expected


# ---------------------------------------------------------------------------
# submit-time feasibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("family", FAMILY_TOKENS)
def test_supported_family_include_is_feasible(family: str) -> None:
    snapshot = _snapshot(CLAUDE, CODEX, OPENCODE_GO)
    ok, reason = feasible(JobRequirements(model_family_include=(family,)), snapshot)
    assert ok is True
    assert reason is None


def test_include_matching_nothing_is_not_feasible() -> None:
    snapshot = _snapshot(CLAUDE, CODEX)
    ok, reason = feasible(JobRequirements(model_family_include=("gemini",)), snapshot)
    assert ok is False
    assert reason == NO_ROUTE_FOR_REQUIREMENTS


def test_opencode_go_include_never_satisfied_by_chatgpt_plan_model() -> None:
    snapshot = _snapshot(OPENCODE_CHATGPT)
    ok, reason = feasible(
        JobRequirements(model_family_include=("opencode-go",)), snapshot
    )
    assert ok is False
    assert reason == NO_ROUTE_FOR_REQUIREMENTS


def test_include_and_capability_must_be_satisfied_together() -> None:
    """A matching family without the capability cannot make the include feasible."""
    snapshot = _snapshot(CLAUDE)
    ok, reason = feasible(
        JobRequirements(
            model_family_include=("anthropic",),
            required_capabilities=("tool_restriction",),
        ),
        snapshot,
    )
    assert ok is False
    assert reason == NO_ROUTE_FOR_REQUIREMENTS


def test_submit_refuses_unsatisfiable_include_with_supported_tokens(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "jobs.db")
    repo = _git_repo(tmp_path / "repo")
    result = submit_job(
        db,
        repo=repo,
        goal="run this on a family nothing provides",
        requirements=JobRequirements(model_family_include=("gemini",)),
        routing=_snapshot(CLAUDE, CODEX),
        now=_NOW,
    )
    assert result.job.state == JobState.FAILED
    assert result.job.failure_reason == NO_ROUTE_FOR_REQUIREMENTS
    guidance = _job_guidance(result.job)
    assert guidance is not None
    for token in FAMILY_TOKENS:
        assert f"`{token}`" in guidance
    assert "`claude`" in guidance and "not supported tokens" in guidance


def test_submit_accepts_supported_include_on_the_build_route(tmp_path: Path) -> None:
    db = Database(tmp_path / "jobs.db")
    repo = _git_repo(tmp_path / "repo")
    result = submit_job(
        db,
        repo=repo,
        goal="run this on Claude",
        requirements=JobRequirements(model_family_include=("anthropic",)),
        routing=_snapshot(CLAUDE, CODEX),
        now=_NOW,
    )
    assert result.job.state == JobState.QUEUED
    assert result.job.waiting_reason == WaitingReason.NEW
    assert result.job.failure_reason is None


# ---------------------------------------------------------------------------
# the result names the chosen worker
# ---------------------------------------------------------------------------


def test_job_result_names_the_chosen_provider_and_model(tmp_path: Path) -> None:
    db = Database(tmp_path / "jobs.db")
    repo = _git_repo(tmp_path / "repo")
    submitted = submit_job(
        db,
        repo=repo,
        goal="run this on Claude",
        requirements=JobRequirements(model_family_include=("anthropic",)),
        routing=_snapshot(CLAUDE, CODEX),
        now=_NOW,
    )
    run_id = "f21-run"
    db.create_run(
        Run(
            id=run_id,
            task=submitted.job.goal,
            target_repo=str(repo),
            base_commit=submitted.job.base_sha,
            tier=Tier.T1,
            training_allowed=True,
            gate_command="pytest -q",
            status=RunStatus.RUNNING,
            created_at="2026-11-19T12:00:00+00:00",
        )
    )
    db.create_attempt(
        Attempt(
            id="f21-attempt",
            run_id=run_id,
            attempt_number=1,
            provider="anthropic",
            model="claude-sonnet-4-6",
            worktree_path=str(tmp_path / "worktree"),
            branch_name=f"orch/{run_id}/a1",
            status=AttemptStatus.RUNNING,
            created_at="2026-11-19T12:01:00+00:00",
        )
    )
    job = Job(
        job_id=submitted.job.job_id,
        idempotency_key=None,
        caller_id="orchestrator",
        repo=submitted.job.repo,
        base_ref=submitted.job.base_ref,
        base_sha=submitted.job.base_sha,
        goal=submitted.job.goal,
        acceptance=None,
        requirements=submitted.job.requirements,
        state=JobState.RUNNING,
        current_run_id=run_id,
        run_ids=(run_id,),
        created_at="2026-11-19T12:00:00+00:00",
        updated_at="2026-11-19T12:01:00+00:00",
        request_digest="digest",
    )

    result = _job_result(db, job)
    assert result["worker"] == {
        "provider": "anthropic",
        "model": "claude-sonnet-4-6",
        "route": "anthropic/claude-sonnet-4-6",
    }


# ---------------------------------------------------------------------------
# the documentation stays honest
# ---------------------------------------------------------------------------


def _supported_paragraph(path: Path, anchor: str) -> str:
    text = path.read_text(encoding="utf-8")
    marker = text.index(anchor)
    end = text.find("\n\n", marker)
    return text[marker : end if end != -1 else len(text)]


def test_docs_list_only_the_three_supported_tokens() -> None:
    root = Path(__file__).resolve().parents[1]
    cases = {
        root / "docs" / "mcp.md": "Three family tokens are supported",
        root / "docs" / "operations.md": "Three tokens are supported",
    }
    for path, anchor in cases.items():
        paragraph = _supported_paragraph(path, anchor)
        listed = set()
        for token in FAMILY_TOKENS + AMBIGUOUS_FAMILY_TOKENS:
            if f"`{token}`" in paragraph:
                listed.add(token)
        assert listed == set(FAMILY_TOKENS), (path.name, listed)


def test_guide_names_supported_and_ambiguous_tokens() -> None:
    for token in FAMILY_TOKENS:
        assert f"`{token}`" in GUIDE
    flat = " ".join(GUIDE.split())
    assert "`claude` and `opencode` are ambiguous and are not supported tokens" in flat
    assert "NO_ROUTE_FOR_REQUIREMENTS" in flat
