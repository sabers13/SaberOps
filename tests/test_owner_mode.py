"""Phase 1.1 H22: one owner mode carries the authority presets (ADR-0082).

Covers the typed decision function, the v2 persisted document, the legacy
migration (the exact saved permission, never wider), the owner-only switch
surfaces, and the two integration points that consult the mode: the autonomous
supervisor and the scheduler dispatch decision.

The frozen table below is the pre-1.1 ``preset x mode`` effective permission,
captured from the old reader before it was removed.  Every migrated store must
land at or below its row.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from lifecycle_rig import (
    AcceptanceFixture,
    RigEnvironment,
    build_acceptance_fixture,
    build_lifecycle_rig,
)

from saberops import cli as cli_module
from saberops.accept import AcceptEngine
from saberops.attendance import (
    ATTENDANCE_DIR_ENV,
    attend,
    live_attendance,
    record_attendance,
    record_path,
)
from saberops.auto_accept import (
    ACCEPT_UNDONE_EVENT,
    AUTO_ACCEPT_EVENT,
    AUTO_ACCEPT_PARKED_EVENT,
    auto_accept_candidate,
    auto_accept_next_candidate,
    consequential_floor,
    evaluate_auto_accept,
    undo_auto_accept,
)
from saberops.autonomous_runtime import AutonomousSupervisor
from saberops.candidate_lifecycle import project_candidate_state
from saberops.capacity.loop import run_scheduler_loop
from saberops.capacity.scheduler import DispatchDecision
from saberops.cli import main
from saberops.db import Database, current_iso_timestamp
from saberops.gate_receipt import record_receipt, run_config_for_receipt
from saberops.jobs.models import JobRequirements, JobState, WaitingReason
from saberops.jobs.service import get_job, job_dispatch_spec, note_job, steering_notes, submit_job
from saberops.jobs.store import mark_dispatched, reconcile_transition
from saberops.mcp.errors import ForbiddenOperationError, InvalidParamsError, ToolError
from saberops.mcp.evidence import EvidenceRoots
from saberops.mcp.lease import LeaseRecord, OrchestratorLease
from saberops.mcp.ledger import EventLedger
from saberops.mcp.protocol import McpServer
from saberops.mcp.tools import (
    MUTATING_TOOLS,
    READ_TOOLS,
    TOOL_NAMES,
    ServerContext,
    _catch_up,
    _get_pause,
    build_default_registry,
)
from saberops.mode_switch import (
    CONFIRMATION_CODE_LENGTH,
    HOOK_SUPPORT,
    ModeSwitchError,
    confirm_mode_change,
    install_mode_hook,
    parse_mode_command,
    remove_mode_hook,
    request_mode_change,
    run_hook,
    tighten_from_planner,
)
from saberops.model_access.readiness_service import ReadinessService
from saberops.models import (
    CandidateState,
    DispatchEvidence,
    DispatchReason,
    DispatchRole,
    DispatchStage,
    ReviewResult,
    ReviewVerdict,
    Run,
    RunStatus,
    Tier,
)
from saberops.owner_mode import (
    ADVISORY_POLICY_FIELDS,
    ENFORCED_ACTIONS,
    ENFORCED_POLICY_FIELDS,
    MODE_CEILINGS,
    HostAccessMode,
    ModeAction,
    ModePermissions,
    OwnerMode,
    OwnerModeError,
    OwnerModeSettings,
    QuestionDisposition,
    _parse_host_access,
    _parse_max_jobs,
    _parse_permissions,
    _parse_until,
    _read_legacy_authority,
    _validate_document,
    _validate_mode_fields,
    clear_owner_mode,
    decide_owner_action,
    decide_question_answer,
    effective_owner_mode,
    load_effective_owner_mode,
    load_owner_mode_settings,
    mode_permissions,
    mode_view,
    normalize_until,
    parse_owner_mode,
    set_host_access,
    set_owner_mode,
)
from saberops.paths import (
    get_mode_confirmation_path,
    get_mode_switch_log_path,
    get_owner_mode_path,
    get_runtime_gate_path,
    owner_state_dir,
)
from saberops.pause_work import resume_work
from saberops.questions import (
    AnswerAuthority,
    AskRole,
    DecisionClass,
    Escalation,
    OwnerQuestion,
    OwnerQuestionQueue,
    QuestionRequest,
    QuestionStoreError,
    critical_reasons,
    is_critical_question,
    question_return_summary,
    question_view,
    request_from_payload,
)
from saberops.runtime_gate import (
    PauseReason,
    clear_pause,
    evaluate_gate,
    mark_presence_known,
    maybe_send_digest,
    presence,
    read_gate,
    refresh_gate,
    set_pause,
)
from saberops.supervisor import RunSupervisor

pytestmark = pytest.mark.packaged_routing_default

#: Permission fields in :class:`ModePermissions` order.
_FIELDS: tuple[str, ...] = tuple(ModePermissions.__dataclass_fields__)

#: Pre-1.1 effective permission for every ``(preset, mode)`` pair, as a bit
#: string in ``_FIELDS`` order.  Frozen from the old reader (authority.py).
_LEGACY_EFFECTIVE: dict[tuple[str, str], str] = {
    ("ask_before_actions", "ask-me"): "00000000001",
    ("ask_before_actions", "critical-only"): "00000000001",
    ("ask_before_actions", "away"): "00000000001",
    ("supervised", "ask-me"): "10001100001",
    ("supervised", "critical-only"): "10001100001",
    ("supervised", "away"): "10001100001",
    ("autonomous", "ask-me"): "10001100000",
    ("autonomous", "critical-only"): "11111101010",
    ("autonomous", "away"): "11111101010",
    ("full_autonomy", "ask-me"): "10001100000",
    ("full_autonomy", "critical-only"): "11111111010",
    ("full_autonomy", "away"): "11111111010",
    ("full_autonomy_publish", "ask-me"): "10001100000",
    ("full_autonomy_publish", "critical-only"): "11111111110",
    ("full_autonomy_publish", "away"): "11111111110",
}

_LEGACY_PRESETS = tuple(sorted({preset for preset, _mode in _LEGACY_EFFECTIVE}))


def _expected(preset: str, mode: str) -> dict[str, bool]:
    bits = _LEGACY_EFFECTIVE[(preset, mode)]
    return {field: bit == "1" for field, bit in zip(_FIELDS, bits, strict=True)}


def _legacy_store(
    root: Path,
    preset: str,
    mode: str,
    *,
    until: str | None = None,
    max_jobs: int | None = None,
) -> None:
    """Write the two pre-1.1 documents the removed readers left behind."""
    config = root / "config" / "saberops"
    config.mkdir(parents=True, exist_ok=True)
    (config / "authority.json").write_text(
        json.dumps({"version": 1, "mode": preset, "host_access": "governed"}),
        encoding="utf-8",
    )
    document: dict[str, object] = {"version": 1, "mode": mode}
    if until is not None:
        document["until"] = until
    if max_jobs is not None:
        document["max_jobs"] = max_jobs
    (config / "mode.json").write_text(json.dumps(document), encoding="utf-8")


@pytest.fixture()
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    config = tmp_path / "config"
    state.mkdir(parents=True, exist_ok=True)
    config.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.delenv("SABEROPS_PROFILE", raising=False)
    return tmp_path


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def test_conftest_guard_keeps_every_test_off_the_real_owner_store() -> None:
    """H22 postmortem: the autouse guard must isolate the owner XDG bases.

    This host leaves ``XDG_CONFIG_HOME`` unset, so the pre-1.1 fallback resolved
    ``~/.config/saberops`` and the migration wrote the owner's real store.  The
    guard in ``tests/conftest.py`` fills the XDG bases per test; this asserts it
    stayed in force.
    """
    from saberops.paths import saberops_config_dir

    assert os.environ.get("XDG_CONFIG_HOME"), "the autouse guard did not set XDG_CONFIG_HOME"
    resolved = saberops_config_dir().resolve()
    real = (Path.home() / ".config" / "saberops").resolve()
    assert resolved != real
    assert real not in resolved.parents


def test_conftest_guard_replaces_every_exported_xdg_base(tmp_path: Path) -> None:
    """H40: an *exported* real-home XDG base must not survive the guard.

    GitHub's Ubuntu runner exports ``XDG_CONFIG_HOME=/home/runner/.config``.
    While the guard filled only unset bases, every test resolved that real home
    and errored on the H22 assertion (32 passed, 3,162 errors).  Each of the
    four bases must now point inside this test's scratch tree even when the
    process environment carried a value in; run this file with the four
    variables exported to a scratch home to see the failure this guards.
    """
    scratch = tmp_path.parent.resolve()
    for variable in (
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
    ):
        value = os.environ.get(variable)
        assert value, f"the autouse guard did not set {variable}"
        assert Path(value).resolve().is_relative_to(scratch), (
            f"{variable}={value} kept a value from outside the test scratch tree; "
            "the guard must point every XDG base at the test-scoped tree"
        )


# --------------------------------------------------------------------------- #
# No widening: every legacy preset x mode pair
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("preset", "mode"), sorted(_LEGACY_EFFECTIVE))
def test_every_legacy_pair_migrates_to_an_equal_or_narrower_grant(
    isolated: Path, preset: str, mode: str
) -> None:
    """H22 done-when: the effective permission before equals the new one."""
    _legacy_store(isolated, preset, mode)
    settings = load_owner_mode_settings()
    assert settings.mode.value == mode
    assert settings.notice is not None and "ADR-0082" in settings.notice

    got = settings.permissions.as_dict()
    expected = _expected(preset, mode)
    # Nothing widens, ever.
    for field in _FIELDS:
        assert not (got[field] and not expected[field]), (preset, mode, field)
    # Everything is preserved exactly except the two publication grants: a
    # mode never pushes to a remote (ADR-0082); a run opts in explicitly.
    for field in _FIELDS:
        if field in {"auto_publish", "auto_publish_candidate"}:
            continue
        assert got[field] == expected[field], (preset, mode, field)
    assert got["auto_publish"] is False
    assert got["auto_publish_candidate"] is False

    for action in ENFORCED_ACTIONS:
        assert decide_owner_action(action).allowed is _expected_action(
            got, mode, action
        ), (preset, mode, action)


def _expected_action(
    expected: dict[str, bool], mode: str, action: ModeAction
) -> bool:
    if action is ModeAction.DISPATCH:
        return expected["auto_start"]
    if mode == "ask-me":
        return False
    field = {
        ModeAction.AUTONOMOUS_START: "auto_start",
        ModeAction.RETRY: "auto_retry",
        ModeAction.REPAIR: "auto_repair",
        ModeAction.ESCALATION: "auto_escalate_when_policy_justifies",
        ModeAction.ACCEPT: "auto_accept",
        ModeAction.PUBLISH: "auto_publish",
        ModeAction.PUBLISH_CANDIDATE: "auto_publish_candidate",
        ModeAction.SAFE_CLEANUP: "auto_safe_cleanup",
    }[action]
    return expected[field]


def test_mode_ceiling_never_exceeds_the_widest_legacy_pair() -> None:
    """No mode can permit more than the widest old store already could."""
    for mode, ceiling in MODE_CEILINGS.items():
        got = ceiling.as_dict()
        for field in _FIELDS:
            widest = any(
                _expected(preset, mode.value)[field] for preset in _LEGACY_PRESETS
            )
            assert not (got[field] and not widest), (mode, field)


def test_a_stored_grant_can_only_narrow_the_ceiling() -> None:
    crafted = replace(MODE_CEILINGS[OwnerMode.ASK_ME], auto_accept=True, auto_retry=True)
    narrowed = mode_permissions(OwnerMode.ASK_ME, crafted)
    assert narrowed.auto_accept is False
    assert narrowed.auto_retry is False
    assert narrowed.auto_start is True


# --------------------------------------------------------------------------- #
# The migration
# --------------------------------------------------------------------------- #


def test_migration_writes_one_v2_document_and_retires_the_old_one(
    isolated: Path,
) -> None:
    until = "2999-01-01T00:00:00Z"
    _legacy_store(isolated, "full_autonomy", "away", until=until)
    config = isolated / "config" / "saberops"

    settings = load_owner_mode_settings()
    assert settings.mode is OwnerMode.AWAY
    assert settings.until == until
    assert settings.host_access is HostAccessMode.GOVERNED
    assert settings.permissions.auto_accept is True
    assert settings.notice is not None

    document = json.loads(get_owner_mode_path().read_text(encoding="utf-8"))
    assert document["version"] == 2
    assert document["mode"] == "away"
    assert document["permissions"]["auto_accept"] is True
    assert not (config / "authority.json").exists()
    assert (config / "authority.json.migrated").is_file()

    again = load_owner_mode_settings()
    assert again.notice is None
    assert again.permissions == settings.permissions


def test_authority_only_store_migrates_into_ask_me(isolated: Path) -> None:
    """An owner who only ever picked a preset had no declared mode: it is ask-me."""
    _legacy_store(isolated, "full_autonomy", "ask-me")
    get_owner_mode_path().unlink()
    settings = load_owner_mode_settings()
    assert settings.mode is OwnerMode.ASK_ME
    assert settings.permissions.as_dict() == _expected("full_autonomy", "ask-me")
    assert settings.notice is not None


def test_mode_only_store_keeps_the_packaged_preset(isolated: Path) -> None:
    (isolated / "config" / "saberops").mkdir(parents=True, exist_ok=True)
    get_owner_mode_path().write_text(
        json.dumps({"version": 1, "mode": "away", "max_jobs": 2}), encoding="utf-8"
    )
    settings = load_owner_mode_settings()
    assert settings.mode is OwnerMode.AWAY
    assert settings.max_jobs == 2
    assert settings.permissions.as_dict() == _expected("supervised", "away")


def test_a_corrupt_legacy_authority_document_fails_closed(isolated: Path) -> None:
    config = isolated / "config" / "saberops"
    config.mkdir(parents=True, exist_ok=True)
    (config / "authority.json").write_text(
        json.dumps({"version": 1, "mode": "god_mode"}), encoding="utf-8"
    )
    with pytest.raises(OwnerModeError, match="unknown authority mode"):
        load_owner_mode_settings()


# --------------------------------------------------------------------------- #
# The persisted document
# --------------------------------------------------------------------------- #


def test_missing_document_is_ask_me_and_dispatch_stays_attended(isolated: Path) -> None:
    """A fresh install asks the owner; absence is never 'away'."""
    settings = load_owner_mode_settings()
    assert settings.mode is OwnerMode.ASK_ME
    assert settings.source == "package_default"
    assert load_effective_owner_mode() is OwnerMode.ASK_ME

    dispatch = decide_owner_action(ModeAction.DISPATCH)
    assert dispatch.allowed is True
    assert dispatch.mode is OwnerMode.ASK_ME
    retry = decide_owner_action(ModeAction.RETRY)
    assert retry.allowed is False
    assert "leaves retry decisions to the owner" in retry.reason


def test_mode_document_round_trips_and_fails_closed(isolated: Path) -> None:
    """The versioned document persists, and malformed input never selects a mode."""
    until = "2999-01-01T00:00:00Z"
    path = set_owner_mode(OwnerMode.AWAY, until=until, set_by="owner")
    assert path == get_owner_mode_path()
    settings = load_owner_mode_settings()
    assert settings.mode is OwnerMode.AWAY
    assert settings.until == until
    assert settings.set_by == "owner"

    path.write_text(json.dumps({"mode": "away"}), encoding="utf-8")
    with pytest.raises(OwnerModeError, match="missing 'version'"):
        load_owner_mode_settings()

    path.write_text(
        json.dumps(
            {"version": 2, "mode": "ask-me", "until": "2999-01-01T00:00:00Z"}
        ),
        encoding="utf-8",
    )
    with pytest.raises(OwnerModeError, match="only valid with away"):
        load_owner_mode_settings()

    path.write_text(json.dumps({"version": 2, "mode": "someday"}), encoding="utf-8")
    with pytest.raises(OwnerModeError, match="Unknown owner mode"):
        load_owner_mode_settings()

    path.write_text(
        json.dumps(
            {
                "version": 2,
                "mode": "ask-me",
                "permissions": {"auto_start": True},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(OwnerModeError, match="missing permission fields"):
        load_owner_mode_settings()


def test_set_until_requires_away_and_a_timezone(isolated: Path) -> None:
    with pytest.raises(OwnerModeError, match="only valid with away"):
        set_owner_mode("critical-only", until="2999-01-01T00:00:00Z")
    with pytest.raises(OwnerModeError, match="timezone"):
        set_owner_mode("away", until="2999-01-01T00:00:00")
    with pytest.raises(OwnerModeError, match="Unknown owner mode"):
        parse_owner_mode("afk")
    assert normalize_until("2999-01-01T00:00:00+02:00") == "2998-12-31T22:00:00Z"


def test_set_until_accepts_the_documented_duration_form(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """N15: `--until 30m` works exactly like the typed `/saberops-away 30m`."""
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    assert normalize_until("30m", now=now) == "2026-11-28T12:30:00Z"
    assert normalize_until("2h", now=now) == "2026-11-28T14:00:00Z"
    assert normalize_until("1d", now=now) == "2026-11-29T12:00:00Z"
    with pytest.raises(OwnerModeError, match="between"):
        normalize_until("0m", now=now)
    with pytest.raises(OwnerModeError, match="between"):
        normalize_until("31d", now=now)
    with pytest.raises(OwnerModeError, match="duration"):
        normalize_until("soon")

    # The CLI normalizes a duration before it is persisted and reported.
    before = datetime.now(UTC)
    assert main(["mode", "set", "away", "--until", "30m", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    stored_until = datetime.fromisoformat(payload["until"].replace("Z", "+00:00"))
    assert stored_until > before
    assert payload["until"].endswith("Z")
    assert load_owner_mode_settings().until == payload["until"]

    # A persisted document must carry the normalized absolute timestamp: a
    # relative duration would silently move every time the store is read.
    path = get_owner_mode_path()
    path.write_text(
        json.dumps({"version": 2, "mode": "away", "until": "30m"}),
        encoding="utf-8",
    )
    with pytest.raises(OwnerModeError, match="duration"):
        load_owner_mode_settings()


def test_clear_removes_the_document(isolated: Path) -> None:
    set_owner_mode("away", max_jobs=10)
    assert clear_owner_mode() == get_owner_mode_path()
    assert clear_owner_mode() is None
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME


def test_host_access_lives_in_the_one_document(isolated: Path) -> None:
    set_owner_mode("away", max_jobs=2)
    set_host_access(HostAccessMode.UNRESTRICTED)
    settings = load_owner_mode_settings()
    assert settings.mode is OwnerMode.AWAY
    assert settings.max_jobs == 2
    assert settings.host_access is HostAccessMode.UNRESTRICTED
    document = json.loads(get_owner_mode_path().read_text(encoding="utf-8"))
    assert document["host_access"] == "unrestricted"

    set_host_access("governed")
    assert load_owner_mode_settings().host_access is HostAccessMode.GOVERNED

    # Host access alone on a fresh store creates the one document, still ask-me.
    clear_owner_mode()
    set_host_access("governed")
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME


# --------------------------------------------------------------------------- #
# The narrowing decision
# --------------------------------------------------------------------------- #


def test_ask_me_parks_every_autonomous_action(isolated: Path) -> None:
    """Ask-me keeps every acceptance and recovery decision for the owner."""
    set_owner_mode("ask-me")
    for action in (
        ModeAction.RETRY,
        ModeAction.REPAIR,
        ModeAction.ESCALATION,
        ModeAction.ACCEPT,
        ModeAction.PUBLISH,
        ModeAction.PUBLISH_CANDIDATE,
        ModeAction.SAFE_CLEANUP,
    ):
        decision = decide_owner_action(action)
        assert decision.allowed is False, action
        assert decision.mode is OwnerMode.ASK_ME

    policy = load_owner_mode_settings().permissions
    assert policy.auto_retry is False
    assert policy.auto_repair is False
    assert policy.auto_escalate_when_policy_justifies is False
    # The attended start gate stays open: an explicit submission is not a
    # judgment about whether to act.
    assert policy.auto_start is True


def test_away_and_critical_only_converge_and_accept(isolated: Path) -> None:
    """F1 done-when (b): the unattended modes grant the recorded repair set."""
    for mode in (OwnerMode.CRITICAL_ONLY, OwnerMode.AWAY):
        if mode is OwnerMode.AWAY:
            set_owner_mode(mode, max_jobs=10)
        else:
            set_owner_mode(mode)
        for action in (
            ModeAction.RETRY,
            ModeAction.REPAIR,
            ModeAction.ESCALATION,
            ModeAction.ACCEPT,
            ModeAction.DISPATCH,
        ):
            assert decide_owner_action(action).allowed is True, (mode, action)
        # Publication is never a mode grant (ADR-0082).
        assert decide_owner_action(ModeAction.PUBLISH).allowed is False
        assert decide_owner_action(ModeAction.PUBLISH_CANDIDATE).allowed is False


def test_ask_me_never_auto_accepts(isolated: Path) -> None:
    """F1 done-when (c): acceptance is manual while the owner is present."""
    set_owner_mode("ask-me")
    assert decide_owner_action(ModeAction.ACCEPT).allowed is False
    assert load_owner_mode_settings().permissions.auto_accept is False
    set_owner_mode("away", max_jobs=10)
    assert decide_owner_action(ModeAction.ACCEPT).allowed is True


def test_expired_away_behaves_as_ask_me(isolated: Path) -> None:
    set_owner_mode("away", until="2026-01-01T00:00:00Z")
    later = datetime(2030, 1, 1, tzinfo=UTC)
    decision = decide_owner_action(ModeAction.RETRY, now=later)
    assert decision.expired is True
    assert decision.mode is OwnerMode.ASK_ME
    assert decision.allowed is False
    view = mode_view(now=later)
    assert view["declared_mode"] == "away"
    assert view["mode"] == "ask-me"
    assert view["expired"] is True
    settings = load_owner_mode_settings()
    assert effective_owner_mode(settings, now=later) == (OwnerMode.ASK_ME, True)


def test_decision_view_labels_unenforced_actions_advisory(isolated: Path) -> None:
    """F1 done-when (e) at the projection level: no live promise for unread work."""
    set_owner_mode("away", max_jobs=10)
    view = mode_view()
    assert view["decisions"]["accept"]["allowed"] is True
    assert view["decisions"]["accept"]["enforced"] is True
    for action in ENFORCED_ACTIONS:
        assert view["decisions"][action.value]["enforced"] is True
    assert "auto_accept" not in ADVISORY_POLICY_FIELDS
    assert "auto_accept" in ENFORCED_POLICY_FIELDS


# --------------------------------------------------------------------------- #
# Decision points: autonomous supervisor and scheduler dispatch
# --------------------------------------------------------------------------- #


def test_autonomous_supervisor_uses_the_effective_mode(
    rig: RigEnvironment, isolated: Path
) -> None:
    set_owner_mode("ask-me")
    supervisor = AutonomousSupervisor(db=rig.db())
    assert supervisor.allows_retry is False
    assert supervisor.allows_repair is False
    assert supervisor.allows_escalation is False

    set_owner_mode("away", max_jobs=10)
    supervisor = AutonomousSupervisor(db=rig.db())
    assert supervisor.allows_retry is True
    assert supervisor.allows_repair is True
    assert supervisor.allows_escalation is True


def test_a_migrated_narrow_store_parks_dispatch_it_never_earned(
    rig: RigEnvironment, isolated: Path
) -> None:
    """A store saved with no auto_start keeps parking dispatch in away mode."""
    _legacy_store(isolated, "ask_before_actions", "away", max_jobs=10)
    db = rig.db()
    job = submit_job(db, repo=rig.repo, goal="parked by the migrated grant").job

    tick = run_scheduler_loop(
        db,
        once=True,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
        run_launcher=lambda decision_job, dispatch, run_id: run_id,
    )
    assert tick is not None and tick.ran is True, tick
    assert tick.dispatched == 0
    parked = get_job(db, job.job_id)
    assert parked is not None
    assert parked.state is JobState.QUEUED
    assert parked.waiting_reason is WaitingReason.MODE_RESTRICTED


def test_ask_me_keeps_owner_submitted_dispatch_working(
    rig: RigEnvironment, isolated: Path
) -> None:
    """The attended mode does not turn an explicit submission into inert work."""
    set_owner_mode("ask-me")
    db = rig.db()
    job = submit_job(db, repo=rig.repo, goal="run while the owner is present").job
    tick = run_scheduler_loop(
        db,
        once=True,
        readiness_service=ReadinessService.for_owner_state(owner_state_dir()),
        run_launcher=lambda decision_job, dispatch, run_id: run_id,
    )
    assert tick is not None and tick.ran is True, tick
    dispatched = [
        decision.job.job_id
        for decision in tick.decisions
        if isinstance(decision, DispatchDecision)
    ]
    assert dispatched == [job.job_id]


# --------------------------------------------------------------------------- #
# Owner-only surfaces
# --------------------------------------------------------------------------- #


def test_cli_mode_show_set_clear_and_host_access(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["mode", "set", "away", "--until", "2999-01-01T00:00:00Z", "--json"])
    assert code == 0, capsys.readouterr().err
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "away"
    assert payload["until"] == "2999-01-01T00:00:00Z"

    assert main(["mode", "show", "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["mode"] == "away"
    assert view["decisions"]["retry"]["allowed"] is True
    assert "authority_mode" not in view
    assert "auto_accept" in view["enforced_fields"]
    assert "auto_retry" in view["enforced_fields"]

    assert main(["mode", "set", "ask-me", "--json"]) == 0
    capsys.readouterr()
    assert main(["mode", "show", "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["decisions"]["retry"]["allowed"] is False

    assert main(["mode", "set-host-access", "unrestricted", "--json"]) == 0
    capsys.readouterr()
    assert load_owner_mode_settings().host_access is HostAccessMode.UNRESTRICTED
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME

    assert main(["mode", "clear"]) == 0
    assert "ask-me" in capsys.readouterr().out
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME


def _context(tmp_path: Path) -> ServerContext:
    orch = tmp_path / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    return ServerContext(
        db_path=tmp_path / "mcp.db",
        questions_store=tmp_path / "questions.json",
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(orch,)),
        ledger=EventLedger(tmp_path / "events.jsonl"),
        lease=OrchestratorLease(tmp_path / "lease.json", holder="mode-test", pid=os.getpid()),
    )


def _server(tmp_path: Path) -> McpServer:
    server = McpServer(_context(tmp_path))
    server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return server


def _payload(server: McpServer, name: str, arguments: dict[str, object]) -> dict[str, Any]:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None and "result" in response, response
    result = response["result"]
    assert result["isError"] is False, result
    payload: dict[str, Any] = result["structuredContent"]
    return payload


def test_mcp_reads_mode_and_cannot_change_it(isolated: Path, tmp_path: Path) -> None:
    """F1 done-when (d): proposal raises an owner question, never a mode change."""
    set_owner_mode("ask-me")
    assert "get_mode" in READ_TOOLS and "get_mode" in TOOL_NAMES
    assert "propose_mode_change" in MUTATING_TOOLS
    assert "propose_mode_change" in TOOL_NAMES
    assert "set_mode" not in TOOL_NAMES
    assert "mode_set" not in TOOL_NAMES

    server = _server(tmp_path)
    current = _payload(server, "get_mode", {})
    assert current["mode"] == "ask-me"
    assert "authority_mode" not in current

    proposed = _payload(
        server,
        "propose_mode_change",
        {
            "mode": "away",
            "until": "2999-01-01T00:00:00Z",
            "rationale": "The owner asked for an unattended window.",
            "proposed_by": "planner-1",
        },
    )
    assert proposed["applied"] is False
    assert proposed["proposed_mode"] == "away"
    question = proposed["question"]
    assert question["answerable_by"] == "OWNER"
    assert question["decision_class"] == "OTHER"
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME

    after = _payload(server, "get_mode", {})
    assert after["mode"] == "ask-me"


# ---------------------------------------------------------------------------
# Mutation-testing gaps (H46): parser boundaries, fail-closed shapes, reasons.
# ---------------------------------------------------------------------------


def test_parse_max_jobs_refuses_a_bool_and_zero() -> None:
    """Covers: True is not a job budget and zero is not a budget."""
    with pytest.raises(OwnerModeError, match="positive integer"):
        _parse_max_jobs(True)
    with pytest.raises(OwnerModeError, match="positive integer"):
        _parse_max_jobs(0)
    assert _parse_max_jobs(1) == 1
    assert _parse_max_jobs(None) is None


def test_parse_permissions_reports_unknown_and_missing_fields() -> None:
    """Covers: the permission set algebra keeps unknown and missing distinct."""
    with pytest.raises(OwnerModeError, match="unknown permission fields"):
        _parse_permissions({"extra": True}, "test")
    with pytest.raises(OwnerModeError, match="missing permission fields"):
        _parse_permissions({}, "test")


def test_parse_until_and_host_access_raise_owner_mode_errors() -> None:
    """Covers: malformed values fail as OwnerModeError, never a raw exception."""
    with pytest.raises(OwnerModeError, match="ISO-8601"):
        _parse_until("not-a-date")
    with pytest.raises(OwnerModeError, match="ISO-8601 string"):
        _parse_until(7)
    with pytest.raises(OwnerModeError, match="Unknown host_access"):
        _parse_host_access("root")
    with pytest.raises(OwnerModeError, match="must be a string"):
        _parse_host_access(7)


def test_mode_fields_outside_away_are_refused() -> None:
    """Covers: away-only until/max_jobs never load under another mode."""
    with pytest.raises(OwnerModeError, match="only valid with away"):
        _validate_mode_fields({"mode": "critical-only", "until": "2999-01-01T00:00:00Z"}, "t")
    with pytest.raises(OwnerModeError, match="only valid with away"):
        _validate_mode_fields({"mode": "ask-me", "max_jobs": 2}, "t")


def test_document_version_must_be_the_exact_integer() -> None:
    """Covers: a wrong integer version fails closed (not only a wrong type)."""
    with pytest.raises(OwnerModeError, match="version must be integer 2"):
        _validate_document({"version": 3, "mode": "ask-me"}, "t")
    with pytest.raises(OwnerModeError, match="version must be integer 2"):
        _validate_document({"version": "2", "mode": "ask-me"}, "t")


def _legacy_authority(isolated: Path, payload: object) -> Path:
    config = isolated / "config" / "saberops"
    config.mkdir(parents=True, exist_ok=True)
    path = config / "authority.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_legacy_authority_wrong_version_type_fails_closed(isolated: Path) -> None:
    """Covers: a string version is a corrupt legacy document."""
    _legacy_authority(isolated, {"version": "1", "mode": "supervised"})
    with pytest.raises(OwnerModeError, match="version must be integer 1"):
        _read_legacy_authority()


def test_legacy_authority_wrong_versions_and_shapes_fail_closed(isolated: Path) -> None:
    """Covers: wrong version, top-level shape and unknown keys all fail closed."""
    _legacy_authority(isolated, {"version": 9, "mode": "supervised"})
    with pytest.raises(OwnerModeError, match="version must be integer 1"):
        _read_legacy_authority()
    _legacy_authority(isolated, [{"version": 1}])
    with pytest.raises(OwnerModeError, match="top-level must be a JSON object"):
        _read_legacy_authority()
    _legacy_authority(isolated, {"version": 1, "mode": "supervised", "extra": 1})
    with pytest.raises(OwnerModeError, match="unknown keys"):
        _read_legacy_authority()


def test_legacy_authority_read_and_json_errors_fail_closed(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: an unreadable file and invalid JSON are OwnerModeErrors."""
    path = _legacy_authority(isolated, {"version": 1, "mode": "supervised"})
    original = Path.read_text

    def boom(self: Path, *args: Any, **kwargs: Any) -> str:
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "read_text", boom)
    with pytest.raises(OwnerModeError, match="cannot read"):
        _read_legacy_authority()
    monkeypatch.setattr(Path, "read_text", original)

    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(OwnerModeError, match="invalid JSON"):
        _read_legacy_authority()


def _settings(**overrides: Any) -> OwnerModeSettings:
    fields: dict[str, Any] = {
        "mode": OwnerMode.ASK_ME,
        "until": None,
        "set_at": None,
        "set_by": None,
        "source": "owner",
        "source_path": None,
    }
    fields.update(overrides)
    return OwnerModeSettings(**fields)


def test_dispatch_reason_reports_the_real_ceiling() -> None:
    """Covers: the dispatch reason prints the decision, not its inverse."""
    decision = decide_owner_action(ModeAction.DISPATCH, mode_settings=_settings())
    assert decision.allowed is True
    assert "auto_start=true" in decision.reason


def test_expired_away_reason_says_the_grant_ended() -> None:
    """Covers: an expired away grant explains itself in the decision reason."""
    settings = _settings(mode=OwnerMode.AWAY, until="2026-01-01T00:00:00Z")
    decision = decide_owner_action(
        ModeAction.RETRY, mode_settings=settings, now=datetime(2026, 6, 1, tzinfo=UTC)
    )
    assert decision.expired is True
    assert decision.mode is OwnerMode.ASK_ME
    assert "away ended at 2026-01-01T00:00:00Z; ask-me applies." in decision.reason


def _question(decision_class: DecisionClass = DecisionClass.FIX_UP_CONTENT) -> OwnerQuestion:
    return OwnerQuestion(
        request=QuestionRequest(
            key="fixup",
            subject="May the fixup land?",
            kind="owner-decision",
            decision_class=decision_class,
            raised_by_role=AskRole.PLAN,
            raised_by="planner",
            escalation=Escalation(
                requirement="the owner's answer is required",
                proposed_expansion="do the wider thing",
                smallest_compliant="do the narrow thing",
                consequences="work stays parked",
                recommendation="do the narrow thing",
            ),
        ),
        raised_at="2026-01-01T00:00:00+00:00",
    )


def test_question_answer_reasons_are_the_contract() -> None:
    """Covers: critical, ask-me, no-planner and allowed branches and reasons."""
    critical = decide_question_answer(
        _question(DecisionClass.PUSH),
        planner_present=True,
        mode_settings=_settings(mode=OwnerMode.AWAY, until="2999-01-01T00:00:00Z"),
    )
    assert critical.disposition is QuestionDisposition.ASK_OWNER
    assert "the question is critical" in critical.reason

    ask_me = decide_question_answer(
        _question(), planner_present=True, mode_settings=_settings()
    )
    assert ask_me.disposition is QuestionDisposition.ASK_OWNER
    assert "ask-me leaves every question to the owner." in ask_me.reason

    no_planner = decide_question_answer(
        _question(),
        planner_present=False,
        mode_settings=_settings(mode=OwnerMode.CRITICAL_ONLY),
    )
    assert no_planner.disposition is QuestionDisposition.WAIT_FOR_PLANNER
    assert "no background planner runs" in no_planner.reason

    allowed = decide_question_answer(
        _question(),
        planner_present=True,
        mode_settings=_settings(mode=OwnerMode.CRITICAL_ONLY),
    )
    assert allowed.disposition is QuestionDisposition.PLANNER_MAY_ANSWER
    assert "critical-only lets the live planning session answer" in allowed.reason


def test_expired_away_question_answer_becomes_ask_me() -> None:
    """Covers: an expired away grant leaves questions to the owner with a note."""
    decision = decide_question_answer(
        _question(),
        planner_present=True,
        mode_settings=_settings(mode=OwnerMode.AWAY, until="2026-01-01T00:00:00Z"),
        now=datetime(2026, 6, 1, tzinfo=UTC),
    )
    assert decision.disposition is QuestionDisposition.ASK_OWNER
    assert decision.expired is True
    assert "away ended at 2026-01-01T00:00:00Z; ask-me applies." in decision.reason


def test_document_version_below_the_expected_one_fails_closed() -> None:
    """Covers: an older integer version is refused, not only a newer one."""
    with pytest.raises(OwnerModeError, match="version must be integer 2"):
        _validate_document({"version": 1, "mode": "ask-me"}, "t")


def test_non_dispatch_reason_reports_the_real_ceiling() -> None:
    """Covers: the permitted-action reason prints the decision, not its inverse."""
    decision = decide_owner_action(
        ModeAction.RETRY, mode_settings=_settings(mode=OwnerMode.CRITICAL_ONLY)
    )
    assert decision.allowed is True
    assert "auto_retry=true" in decision.reason


# ---------------------------------------------------------------------------
# --- folded from tests/test_f10_critical_only.py (F10) ---
# ---------------------------------------------------------------------------

@pytest.fixture()
def _f10_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    config = tmp_path / "config"
    state.mkdir(parents=True, exist_ok=True)
    config.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.delenv("SABEROPS_PROFILE", raising=False)
    return tmp_path


@pytest.fixture()
def _f10_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _request(
    key: str = "q-routine",
    *,
    decision_class: DecisionClass = DecisionClass.ROUTINE_QUESTION,
    kind: str = "routine",
    escalated: bool = False,
    run_id: str | None = None,
    blocks: tuple[str, ...] = (),
    raised_by_role: AskRole = AskRole.BUILD,
    raised_by: str = "worker-1",
) -> QuestionRequest:
    return QuestionRequest(
        key=key,
        subject="What should happen",
        kind=kind,
        decision_class=decision_class,
        raised_by_role=raised_by_role,
        raised_by=raised_by,
        escalation=Escalation(
            requirement="The worker needs one decision to continue",
            proposed_expansion="Take the recommended option",
            smallest_compliant="Answer only this question",
            consequences="The job stays parked until it is answered",
            recommendation="Take the routine option",
        ),
        run_id=run_id,
        blocks=blocks,
        options=("yes", "no"),
        escalated=escalated,
    )


def _ask(store: Path, request: QuestionRequest | None = None) -> OwnerQuestionQueue:
    queue = OwnerQuestionQueue(store)
    queue.ask(request or _request())
    return queue


def _planner_context(
    store: Path, tmp_path: Path, *, db_path: Path | None = None
) -> ServerContext:
    lease = OrchestratorLease(tmp_path / "lease.json", holder="fake-planner", pid=os.getpid())
    assert lease.acquire() is True
    evidence_root = tmp_path / ".orch"
    evidence_root.mkdir(exist_ok=True)
    return ServerContext(
        db_path=db_path if db_path is not None else tmp_path / "mcp.db",
        questions_store=store,
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(evidence_root,)),
        ledger=EventLedger(tmp_path / "events.jsonl"),
        lease=lease,
    )


def _answer(
    context: ServerContext,
    *,
    ref: str = "q-routine",
    words: str = "take the recommended option",
    evidence: str = "the previous gate passed",
    rejected: str = "escalate to the owner instead",
) -> dict[str, Any]:
    registry = build_default_registry(context)
    return registry.call(
        "answer_question",
        {
            "question_id_or_key": ref,
            "answer_text": words,
            "authority": "PLAN",
            "answered_by": "fake-planner",
            "evidence": evidence,
            "rejected_alternative": rejected,
        },
    )


# --------------------------------------------------------------------------- #
# The derived critical tag
# --------------------------------------------------------------------------- #


def test_critical_tag_is_the_additive_union(_f10_isolated: Path) -> None:
    """Owner-only, acceptance, never-delegable and escalation are all critical."""
    owner_only = _request(decision_class=DecisionClass.PUSH)
    assert is_critical_question(owner_only)
    assert "owner-only" in " ".join(critical_reasons(owner_only))

    acceptance = _request(decision_class=DecisionClass.ACCEPTANCE)
    assert is_critical_question(acceptance)
    assert acceptance.answerable_by.value == "OWNER"

    never_delegable = _request(kind="test_gate")
    assert is_critical_question(never_delegable)
    assert "never delegable" in " ".join(critical_reasons(never_delegable))

    escalated = _request(escalated=True)
    assert is_critical_question(escalated)
    assert "escalated" in " ".join(critical_reasons(escalated))

    routine = _request()
    assert not is_critical_question(routine)
    assert critical_reasons(routine) == ()


def test_escalation_can_only_add_never_remove(_f10_isolated: Path) -> None:
    """An owner-only class stays critical even when the payload says otherwise."""
    routine_but_owner_only = _request(decision_class=DecisionClass.MOVE_MAIN, escalated=False)
    assert is_critical_question(routine_but_owner_only)

    never_delegable_but_unflagged = _request(kind="publishing", escalated=False)
    assert is_critical_question(never_delegable_but_unflagged)


def test_escalation_tag_persists_and_is_exposed(_f10_isolated: Path) -> None:
    """A stored escalation survives reload and appears in every question view."""
    store = _f10_isolated / "questions.json"
    queue = _ask(store, _request("q-escalated", escalated=True))
    assert queue.orchestrator_alone_decisions() == ()

    reloaded = OwnerQuestionQueue(store).get("q-escalated")
    assert reloaded is not None
    assert reloaded.request.escalated is True
    assert reloaded.critical is True

    view = question_view(reloaded)
    assert view["critical"] is True
    assert view["escalated"] is True
    assert view["critical_reasons"]


def test_escalation_must_be_a_boolean() -> None:
    """A truthy string is refused rather than silently treated as escalation."""
    payload = _request().to_mapping()
    payload["escalated"] = "true"
    with pytest.raises(QuestionStoreError, match="boolean"):
        request_from_payload(payload)


# --------------------------------------------------------------------------- #
# The mode policy
# --------------------------------------------------------------------------- #


def test_ask_me_leaves_every_question_to_the_owner(_f10_isolated: Path) -> None:
    """The default mode is manual: a routine question still waits."""
    question = _ask(_f10_isolated / "questions.json").get("q-routine")
    assert question is not None
    decision = decide_question_answer(question, planner_present=True)
    assert decision.disposition is QuestionDisposition.ASK_OWNER
    assert decision.allowed is False
    assert "ask-me" in decision.reason


def test_critical_question_waits_in_every_mode(_f10_isolated: Path) -> None:
    """A critical question is never delegated, even in critical-only."""
    set_owner_mode(OwnerMode.CRITICAL_ONLY)
    queue = _ask(_f10_isolated / "questions.json", _request(escalated=True))
    question = queue.get("q-routine")
    assert question is not None
    decision = decide_question_answer(question, planner_present=True)
    assert decision.critical is True
    assert decision.disposition is QuestionDisposition.ASK_OWNER
    assert "critical" in decision.reason


def test_no_planner_waits_without_a_background_planner(_f10_isolated: Path) -> None:
    """Critical-only with no live planner parks the question and answers nothing."""
    set_owner_mode(OwnerMode.CRITICAL_ONLY)
    store = _f10_isolated / "questions.json"
    queue = _ask(store)
    question = queue.get("q-routine")
    assert question is not None

    decision = decide_question_answer(question, planner_present=False)
    assert decision.disposition is QuestionDisposition.WAIT_FOR_PLANNER
    assert decision.allowed is False
    assert "no background planner" in decision.reason

    # Closing the session loses no question: the durable document still holds it.
    reloaded = OwnerQuestionQueue(store).get("q-routine")
    assert reloaded is not None
    assert reloaded.status.value == "OPEN"
    assert queue.orchestrator_alone_decisions() == ()
    assert question_view(reloaded)["critical"] is False


def test_critical_only_with_a_live_planner_permits_a_routine_answer(_f10_isolated: Path) -> None:
    """The same routine question is answerable once a live planner is present."""
    set_owner_mode(OwnerMode.CRITICAL_ONLY)
    queue = _ask(_f10_isolated / "questions.json")
    question = queue.get("q-routine")
    assert question is not None
    decision = decide_question_answer(question, planner_present=True)
    assert decision.disposition is QuestionDisposition.PLANNER_MAY_ANSWER
    assert decision.allowed is True


# --------------------------------------------------------------------------- #
# The MCP surface
# --------------------------------------------------------------------------- #


def test_critical_only_answers_a_routine_question_and_logs_it(
    _f10_isolated: Path, tmp_path: Path
) -> None:
    """A fake planner answers a routine question; the answer is logged."""
    set_owner_mode(OwnerMode.CRITICAL_ONLY)
    store = _f10_isolated / "questions.json"
    _ask(store, _request(decision_class=DecisionClass.FIX_UP_CONTENT))
    context = _planner_context(store, tmp_path)

    payload = _answer(context)
    assert payload["question"]["status"] == "ANSWERED"
    assert payload["question"]["critical"] is False
    assert payload["answer_policy"]["mode"] == "critical-only"
    assert payload["answer_policy"]["disposition"] == "planner_may_answer"

    queue = OwnerQuestionQueue(store)
    audit = queue.orchestrator_alone_decisions()
    assert len(audit) == 1
    assert audit[0].words == "take the recommended option"
    assert audit[0].evidence == "the previous gate passed"
    assert audit[0].rejected_alternative == "escalate to the owner instead"


def test_ask_me_refuses_a_planner_self_answer(_f10_isolated: Path, tmp_path: Path) -> None:
    """Manual mode keeps the answer with the owner."""
    store = _f10_isolated / "questions.json"
    _ask(store, _request(decision_class=DecisionClass.FIX_UP_CONTENT))
    context = _planner_context(store, tmp_path)

    with pytest.raises(ForbiddenOperationError, match="ask-me"):
        _answer(context)

    question = OwnerQuestionQueue(store).get("q-routine")
    assert question is not None
    assert question.status.value == "OPEN"
    assert OwnerQuestionQueue(store).orchestrator_alone_decisions() == ()


def test_critical_question_is_refused_to_the_planner(
    _f10_isolated: Path, tmp_path: Path
) -> None:
    """An escalated routine question is refused even in critical-only."""
    set_owner_mode(OwnerMode.CRITICAL_ONLY)
    store = _f10_isolated / "questions.json"
    _ask(store, _request(decision_class=DecisionClass.FIX_UP_CONTENT, escalated=True))
    context = _planner_context(store, tmp_path)

    with pytest.raises(ForbiddenOperationError) as excinfo:
        _answer(context)
    assert excinfo.value.data["critical"] is True
    assert excinfo.value.data["disposition"] == "ask_owner"

    question = OwnerQuestionQueue(store).get("q-routine")
    assert question is not None
    assert question.status.value == "OPEN"
    assert OwnerQuestionQueue(store).orchestrator_alone_decisions() == ()


def test_owner_only_class_is_refused_before_the_mode_policy(
    _f10_isolated: Path, tmp_path: Path
) -> None:
    """The split still refuses an owner-only class outright."""
    set_owner_mode(OwnerMode.CRITICAL_ONLY)
    store = _f10_isolated / "questions.json"
    _ask(store, _request(decision_class=DecisionClass.MOVE_MAIN))
    context = _planner_context(store, tmp_path)

    with pytest.raises(ForbiddenOperationError, match="owner-only"):
        _answer(context)


# --------------------------------------------------------------------------- #
# catch_up, the return summary and notices
# --------------------------------------------------------------------------- #


def test_catch_up_shows_the_self_answer(_f10_rig: RigEnvironment, tmp_path: Path) -> None:
    """A job's self-answered decision is visible to a fresh session."""
    set_owner_mode(OwnerMode.CRITICAL_ONLY)
    db = _f10_rig.db()
    job = submit_job(db, repo=_f10_rig.repo, goal="show the self answer").job
    store = tmp_path / "questions.json"
    _ask(
        store,
        _request(
            decision_class=DecisionClass.FIX_UP_CONTENT,
            blocks=(job.job_id,),
        ),
    )
    context = _planner_context(store, tmp_path, db_path=db.db_path)
    _answer(context)

    payload = build_default_registry(context).call("catch_up", {"job_id": job.job_id})
    assert len(payload["self_answered"]) == 1
    entry = payload["self_answered"][0]
    assert entry["words"] == "take the recommended option"
    assert entry["evidence"] == "the previous gate passed"
    assert entry["rejected_alternative"] == "escalate to the owner instead"


def test_return_summary_lists_self_answers_and_open_critical(_f10_isolated: Path) -> None:
    """The reusable summary is derived from records and writes nothing."""
    store = _f10_isolated / "questions.json"
    queue = _ask(store)
    queue.ask(
        _request(
            "q-critical",
            decision_class=DecisionClass.BILLING_OR_POSTURE,
            run_id="run-a",
        )
    )
    queue.ask(_request("q-routine-a", run_id="run-a", decision_class=DecisionClass.FIX_UP_CONTENT))
    queue.answer(
        "q-routine-a",
        words="take the recommended option",
        authority=AnswerAuthority.PLAN,
        answered_by="fake-planner",
        answered_by_role=AskRole.PLAN,
        evidence="the previous gate passed",
        rejected_alternative="escalate to the owner instead",
    )
    before = queue.path.read_bytes()

    summary = question_return_summary(queue, run_ids=("run-a",))
    assert len(summary.self_answered) == 1
    assert summary.self_answered[0].run_id == "run-a"
    assert [item.key for item in summary.critical_open] == ["q-critical"]
    assert summary.routine_open == ()
    assert question_return_summary(queue, run_ids=("run-b",)).to_mapping() == {
        "self_answered": [],
        "critical_open": [],
        "routine_open": [],
    }
    assert queue.path.read_bytes() == before


def test_critical_question_sends_a_critical_notice(
    _f10_rig: RigEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The notifier labels a critical question as critical and a routine one plainly."""
    from saberops.notifications import deliver_pending

    queue = OwnerQuestionQueue()
    queue.ask(_request("q-critical", decision_class=DecisionClass.PUSH))
    queue.ask(_request("q-routine"))

    log = tmp_path / "notices"
    stub = tmp_path / "notify-send"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$NOTICE_LOG"\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("NOTICE_LOG", str(log))
    monkeypatch.setenv("SABEROPS_DESKTOP_NOTIFICATIONS", "1")

    deliver_pending(_f10_rig.db())
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert any(line.startswith("SaberOps critical question") for line in lines)
    assert any(line.startswith("SaberOps question asked") for line in lines)


# --------------------------------------------------------------------------- #
# The owner CLI can escalate a routine question
# --------------------------------------------------------------------------- #


def test_cli_escalate_marks_a_routine_question_critical(
    _f10_isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`orch questions ask --escalate` records the orchestrator's judgment."""
    code = main(
        [
            "questions",
            "ask",
            "--key",
            "q-cli-escalated",
            "--subject",
            "A routine question the planner judges critical",
            "--kind",
            "routine",
            "--decision-class",
            "ROUTINE_QUESTION",
            "--role",
            "BUILD",
            "--by",
            "worker-1",
            "--requirement",
            "r",
            "--expansion",
            "p",
            "--smallest",
            "s",
            "--consequences",
            "c",
            "--recommendation",
            "r",
            "--escalate",
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert (code, captured.err) == (0, "")
    view = json.loads(captured.out)
    assert view["critical"] is True
    assert view["escalated"] is True


# ---------------------------------------------------------------------------
# --- folded from tests/test_f15_auto_accept.py (F15) ---
# ---------------------------------------------------------------------------

FUTURE = "2999-01-01T00:00:00Z"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture()
def _f15_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


@pytest.fixture()
def acceptance_rig(_f15_rig: RigEnvironment) -> AcceptanceFixture:
    return build_acceptance_fixture(_f15_rig)


def _grant_auto_accept(mode: str = "away") -> None:
    if mode == "away":
        set_owner_mode(mode, until=FUTURE)
    else:
        set_owner_mode(mode)


def _f15_legacy_store(preset: str, mode: str) -> None:
    """Write a pre-1.1 store (preset + mode) so migration decides its grant."""
    import json

    path = get_owner_mode_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    (path.parent / "authority.json").write_text(
        json.dumps({"version": 1, "mode": preset}), encoding="utf-8"
    )
    path.write_text(
        json.dumps({"version": 1, "mode": mode, "until": FUTURE}), encoding="utf-8"
    )


def _record_review_for_b(
    fixture: AcceptanceFixture, verdict: ReviewVerdict
) -> str:
    """Record a candidate-linked review for replacement B with ``verdict``."""
    db = fixture.rig.db()
    review_id = f"rev_{fixture.run_id}_b_{verdict.value.lower()}"
    now = current_iso_timestamp()
    db.create_dispatch_evidence(
        DispatchEvidence(
            id=f"disp_{review_id}",
            run_id=fixture.run_id,
            association_id=review_id,
            review_id=review_id,
            stage=DispatchStage.REVIEW,
            role=DispatchRole.CHECK,
            tier=Tier.T1,
            dispatch_reason=DispatchReason.INDEPENDENT_REVIEW,
            requested_provider="anthropic",
            requested_model="claude-sonnet-4-6",
            candidate_sha=fixture.candidate_b_sha,
            started_at=now,
            completed_at=now,
        )
    )
    db.create_review(
        ReviewResult(
            id=review_id,
            run_id=fixture.run_id,
            provider="anthropic",
            model="claude-sonnet-4-6",
            verdict=verdict,
            summary=f"Candidate B review verdict {verdict.value}.",
            details="Recorded by the F15 test.",
            created_at=now,
        )
    )
    db.link_model_calls_to_review(fixture.run_id, [review_id], review_id)
    return review_id


def _recorder() -> tuple[list[tuple[Any, ...]], Any]:
    calls: list[tuple[Any, ...]] = []

    def notify(ledger: Path, key: str, title: str, body: str) -> None:
        calls.append((ledger, key, title, body))

    return calls, notify


def _tick(db: Any) -> Any:
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    return run_scheduler_loop(
        db,
        once=True,
        readiness_service=readiness,
        run_launcher=lambda job, decision, run_id: run_id,
    )


def test_eligible_candidate_auto_accepts_in_away_and_undo_keeps_it(
    acceptance_rig: AcceptanceFixture,
) -> None:
    """A gate-passed, candidate-reviewed candidate lands as one local commit."""
    db = acceptance_rig.rig.db()
    review_id = _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _grant_auto_accept("away")

    decision = evaluate_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert decision.allowed is True, decision.as_dict()
    assert decision.candidate_sha == acceptance_rig.candidate_b_sha
    assert decision.review_id == review_id

    calls, notify = _recorder()
    outcome = auto_accept_candidate(
        db=db, run_id=acceptance_rig.run_id, notifier=notify
    )
    assert outcome.applied is True, outcome.reason
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.candidate_b_sha
    assert outcome.undo_command == f"orch accept {acceptance_rig.run_id} --undo"

    events = db.get_events_by_type(acceptance_rig.run_id, AUTO_ACCEPT_EVENT)
    assert len(events) == 1
    payload = events[0].payload
    assert payload is not None
    assert payload["candidate_sha"] == acceptance_rig.candidate_b_sha
    assert payload["base_sha"] == acceptance_rig.base_sha
    assert payload["review_id"] == review_id
    assert payload["local_commit_only"] is True
    assert payload["pushed"] is False
    assert len(calls) == 1
    assert calls[0][1] == (
        f"auto-accept:{acceptance_rig.run_id}:{acceptance_rig.candidate_b_sha}"
    )
    accepted = db.get_events_by_type(acceptance_rig.run_id, "run_accepted")
    assert accepted and accepted[-1].payload is not None
    automatic = accepted[-1].payload["automatic"]
    assert automatic["base_sha"] == acceptance_rig.base_sha
    assert automatic["review_id"] == review_id
    assert automatic["pushed"] is False

    projection = project_candidate_state(db, acceptance_rig.run_id)
    assert projection.state is CandidateState.ACCEPTED

    undo = undo_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert undo.undone is True, undo.reason
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.base_sha
    # The candidate branch, attempt and projection record stay intact.
    assert (
        _git(acceptance_rig.rig.repo, "rev-parse", acceptance_rig.candidate_branch_b)
        == acceptance_rig.candidate_b_sha
    )
    assert db.get_attempts_for_run(acceptance_rig.run_id)
    assert project_candidate_state(db, acceptance_rig.run_id).state is not CandidateState.ACCEPTED
    undone = db.get_events_by_type(acceptance_rig.run_id, ACCEPT_UNDONE_EVENT)
    assert len(undone) == 1
    assert undone[0].payload is not None
    assert undone[0].payload["restored_sha"] == acceptance_rig.base_sha
    assert undone[0].payload["kept_branch"] == acceptance_rig.candidate_branch_b


def test_auto_accept_works_in_critical_only(acceptance_rig: AcceptanceFixture) -> None:
    """The owner's answer names critical-only as the second accepting mode."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _grant_auto_accept("critical-only")

    decision = evaluate_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert decision.allowed is True, decision.as_dict()
    assert decision.mode == "critical-only"


def test_auto_accept_never_runs_in_ask_me(acceptance_rig: AcceptanceFixture) -> None:
    """Ask-me keeps every accept manual."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    set_owner_mode("ask-me")

    decision = evaluate_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert decision.allowed is False
    assert "ask-me" in decision.reason

    outcome = auto_accept_candidate(db=db, run_id=acceptance_rig.run_id)
    assert outcome.applied is False
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.base_sha
    assert db.get_events_by_type(acceptance_rig.run_id, AUTO_ACCEPT_EVENT) == []


def test_auto_accept_never_accepts_without_candidate_bound_review(
    acceptance_rig: AcceptanceFixture,
) -> None:
    """Candidate A's passing review never qualifies replacement candidate B."""
    db = acceptance_rig.rig.db()
    _grant_auto_accept("away")

    decision = evaluate_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert decision.allowed is False
    assert "no candidate-linked independent review" in decision.reason
    assert auto_accept_candidate(db=db, run_id=acceptance_rig.run_id).applied is False
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.base_sha


def test_auto_accept_never_accepts_a_blocking_review(
    acceptance_rig: AcceptanceFixture,
) -> None:
    """A candidate-linked BLOCK is never a substantive approval."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.BLOCK)
    _grant_auto_accept("away")

    decision = evaluate_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert decision.allowed is False
    assert "not a substantive approval" in decision.reason
    assert auto_accept_candidate(db=db, run_id=acceptance_rig.run_id).applied is False
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.base_sha


def test_auto_accept_refuses_while_the_work_gate_is_closed(
    acceptance_rig: AcceptanceFixture,
) -> None:
    """Closing the planning session pauses auto-accept like every other start."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _grant_auto_accept("away")
    acceptance_rig.rig.end_attendance()

    decision = evaluate_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert decision.allowed is False
    assert "work gate is closed" in decision.reason
    assert auto_accept_candidate(db=db, run_id=acceptance_rig.run_id).applied is False
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.base_sha


def test_auto_accept_refuses_without_passing_gate_evidence(
    acceptance_rig: AcceptanceFixture,
) -> None:
    """Attempt success alone is not gate evidence; a passed check is required."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _grant_auto_accept("away")
    with db._get_connection() as conn:
        conn.execute(
            "DELETE FROM checks WHERE attempt_id = ?",
            (f"{acceptance_rig.run_id}_a2",),
        )
        conn.commit()

    decision = evaluate_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert decision.allowed is False
    assert "no passing gate evidence" in decision.reason


def test_auto_accept_never_pushes(acceptance_rig: AcceptanceFixture, tmp_path: Path) -> None:
    """The local acceptance path leaves a configured origin untouched."""
    root = acceptance_rig.rig
    db = root.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _grant_auto_accept("away")

    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    _git(root.repo, "remote", "add", "origin", str(remote))
    _git(root.repo, "push", "origin", "main")
    remote_before = _git(remote, "rev-parse", "refs/heads/main")
    refs_before = _git(remote, "for-each-ref", "--format=%(refname) %(objectname)")

    outcome = auto_accept_candidate(db=db, run_id=acceptance_rig.run_id)
    assert outcome.applied is True, outcome.reason

    assert _git(remote, "rev-parse", "refs/heads/main") == remote_before
    assert _git(remote, "for-each-ref", "--format=%(refname) %(objectname)") == refs_before


def test_auto_accept_uses_a_valid_receipt_and_reruns_a_stale_one(
    acceptance_rig: AcceptanceFixture,
) -> None:
    """ADR-0010: only a fresh exact receipt may skip the post-integration gate."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _grant_auto_accept("away")
    run = db.get_run(acceptance_rig.run_id)
    assert run is not None
    config = run_config_for_receipt(run)
    now = datetime.now(UTC)
    record_receipt(
        db,
        run_id=acceptance_rig.run_id,
        attempt_id=f"{acceptance_rig.run_id}_a2",
        config=config,
        base_sha=acceptance_rig.base_sha,
        candidate_sha=acceptance_rig.candidate_b_sha,
        started_at=(now - timedelta(minutes=1)).isoformat(),
        finished_at=now.isoformat(),
        passed=True,
    )

    outcome = auto_accept_candidate(db=db, run_id=acceptance_rig.run_id)
    assert outcome.applied is True, outcome.reason
    skipped = db.get_events_by_type(
        acceptance_rig.run_id, "post_integration_gate_skipped"
    )
    assert skipped, "a valid exact receipt should skip the duplicate gate"

    # Undo, then make the same receipt stale: the gate must run again.
    assert undo_auto_accept(db=db, run_id=acceptance_rig.run_id).undone is True
    with db._get_connection() as conn:
        conn.execute("DELETE FROM events WHERE event_type = 'run_accepted'")
        conn.execute("DELETE FROM events WHERE event_type = 'auto_accept_completed'")
        conn.execute("DELETE FROM events WHERE event_type = 'accept_undone'")
        conn.execute("DELETE FROM events WHERE event_type = 'full_gate_receipt'")
        conn.commit()
    old = datetime.now(UTC) - timedelta(days=2)
    record_receipt(
        db,
        run_id=acceptance_rig.run_id,
        attempt_id=f"{acceptance_rig.run_id}_a2",
        config=config,
        base_sha=acceptance_rig.base_sha,
        candidate_sha=acceptance_rig.candidate_b_sha,
        started_at=(old - timedelta(minutes=1)).isoformat(),
        finished_at=old.isoformat(),
        passed=True,
    )
    outcome = auto_accept_candidate(db=db, run_id=acceptance_rig.run_id)
    assert outcome.applied is True, outcome.reason
    accepted = db.get_events_by_type(acceptance_rig.run_id, "run_accepted")
    assert accepted and accepted[-1].payload is not None
    assert not accepted[-1].payload.get("gate_skipped")


def test_undo_refuses_when_later_work_moved_the_target(
    acceptance_rig: AcceptanceFixture,
) -> None:
    """Undo never overwrites a later commit; the candidate stays available."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _grant_auto_accept("away")
    assert auto_accept_candidate(db=db, run_id=acceptance_rig.run_id).applied is True

    (acceptance_rig.rig.repo / "later.txt").write_text("later work\n", encoding="utf-8")
    _git(acceptance_rig.rig.repo, "add", "later.txt")
    _git(acceptance_rig.rig.repo, "commit", "-m", "later work")
    later = _git(acceptance_rig.rig.repo, "rev-parse", "HEAD")

    undo = undo_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert undo.undone is False
    assert "refusing to overwrite later work" in undo.reason
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == later
    assert (
        _git(acceptance_rig.rig.repo, "rev-parse", acceptance_rig.candidate_branch_b)
        == acceptance_rig.candidate_b_sha
    )


def test_undo_refuses_a_manual_acceptance(acceptance_rig: AcceptanceFixture) -> None:
    """The undo command is scoped to automatic acceptance only."""
    db = acceptance_rig.rig.db()
    undo = undo_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert undo.undone is False
    assert "no durable acceptance record" in undo.reason


def test_undo_refuses_after_a_later_manual_acceptance(
    acceptance_rig: AcceptanceFixture,
) -> None:
    """A manual re-accept after an undo is a new owner decision, not auto work."""
    from saberops.accept import AcceptEngine

    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _grant_auto_accept("away")
    assert auto_accept_candidate(db=db, run_id=acceptance_rig.run_id).applied is True
    assert undo_auto_accept(db=db, run_id=acceptance_rig.run_id).undone is True
    assert AcceptEngine(db=db).accept_run(acceptance_rig.run_id).accepted is True

    undo = undo_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert undo.undone is False
    assert "not an automatic acceptance" in undo.reason
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.candidate_b_sha


def test_cli_undo_is_one_command(acceptance_rig: AcceptanceFixture) -> None:
    """`orch accept <run-id> --undo` restores the target and keeps the candidate."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _grant_auto_accept("away")
    assert auto_accept_candidate(db=db, run_id=acceptance_rig.run_id).applied is True

    result = acceptance_rig.rig.run_cli(
        "accept", acceptance_rig.run_id, "--undo", "--db", str(db.db_path)
    )
    assert result.returncode == 0, result.stderr
    assert "AUTO-ACCEPT UNDONE" in result.stdout
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.base_sha
    assert (
        _git(acceptance_rig.rig.repo, "rev-parse", acceptance_rig.candidate_branch_b)
        == acceptance_rig.candidate_b_sha
    )


def test_an_undone_candidate_is_not_auto_accepted_again(
    acceptance_rig: AcceptanceFixture,
) -> None:
    """Undo is an owner decision; the next tick must not silently re-apply it."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _grant_auto_accept("away")
    assert auto_accept_candidate(db=db, run_id=acceptance_rig.run_id).applied is True
    assert undo_auto_accept(db=db, run_id=acceptance_rig.run_id).undone is True

    decision = evaluate_auto_accept(db=db, run_id=acceptance_rig.run_id)
    assert decision.allowed is False
    assert "already accepted" in decision.reason
    assert auto_accept_candidate(db=db, run_id=acceptance_rig.run_id).applied is False
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.base_sha


def test_scheduler_tick_auto_accepts_only_when_the_mode_allows(
    acceptance_rig: AcceptanceFixture,
) -> None:
    """The tick is the trigger: ask-me leaves the candidate alone."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)

    set_owner_mode("ask-me")
    _tick(db)
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.base_sha

    set_owner_mode("away", until=FUTURE)
    _tick(db)
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.candidate_b_sha
    assert db.get_events_by_type(acceptance_rig.run_id, AUTO_ACCEPT_EVENT)


def test_scheduler_tick_skips_auto_accept_when_no_mode_grants_it(
    acceptance_rig: AcceptanceFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store without an acceptance grant never scans completed runs."""
    db = acceptance_rig.rig.db()
    _record_review_for_b(acceptance_rig, ReviewVerdict.PASS)
    _f15_legacy_store("supervised", "away")

    calls: list[str] = []

    def boom(*args: Any, **kwargs: Any) -> None:
        calls.append("scanned")
        raise AssertionError("auto-accept must not scan without an acceptance grant")

    monkeypatch.setattr("saberops.auto_accept.auto_accept_candidate", boom)
    assert auto_accept_next_candidate(db=db) is None
    assert calls == []
    assert _git(acceptance_rig.rig.repo, "rev-parse", "HEAD") == acceptance_rig.base_sha


# ---------------------------------------------------------------------------
# --- folded from tests/test_f17_pause.py (F17) ---
# ---------------------------------------------------------------------------

_SETUP_TIMEOUT = 180


@pytest.fixture()
def _f17_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RigEnvironment]:
    # F24: this file is about presence *ending*, so the rig must not hold an
    # attended terminal of its own.
    environment = build_lifecycle_rig(tmp_path, monkeypatch, attended=False)
    # The lifecycle rig already pins HOME/XDG under tmp_path; the gate document
    # must live there too.
    monkeypatch.delenv("SABEROPS_RUNTIME_GATE", raising=False)
    monkeypatch.setenv("SABEROPS_PLANNING_HEARTBEAT_TIMEOUT", "60")
    yield environment
    try:
        OrchestratorLease().release()
    except Exception:
        pass


def _wait(predicate: Callable[[], bool], timeout: float = _SETUP_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    pytest.fail(f"condition {predicate.__name__} did not become true within {timeout:g}s")


def _f17_tick(_f17_rig: RigEnvironment) -> Any:
    from saberops.capacity.loop import run_scheduler_loop

    readiness = ReadinessService.for_owner_state(owner_state_dir())
    return run_scheduler_loop(_f17_rig.db(), once=True, readiness_service=readiness)


def _live_session(_f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch) -> OrchestratorLease:
    """Simulate one connected planning session that turned SaberOps on."""
    lease = OrchestratorLease()
    lease.configure_database(Path(_f17_rig.db().db_path))
    assert lease.acquire() is True
    lease.touch()
    mark_presence_known()
    monkeypatch.setattr(
        "saberops.notifications.notify_once", lambda *args, **kwargs: None, raising=False
    )
    return lease


def _close_clean(lease: OrchestratorLease) -> None:
    assert lease.release() is True


def _close_killed(_f17_rig: RigEnvironment) -> None:
    """A CLI killed with the planning lease still recorded (dead pid)."""
    path = OrchestratorLease().path
    record = LeaseRecord(
        holder="orch-pid-999999",
        pid=999_999,
        acquired_at=datetime.now(UTC).isoformat(),
        session_id="dead-session",
        epoch=1,
        last_activity=time.time(),
        heartbeat_at=time.time(),
        db_path=str(_f17_rig.db().db_path),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record.to_mapping()) + "\n", encoding="utf-8")


def _close_lost_heartbeat(_f17_rig: RigEnvironment) -> None:
    """A live pid whose heartbeat stopped (crashed CLI / lost connection)."""
    path = OrchestratorLease().path
    stale = time.time() - 3600
    record = LeaseRecord(
        holder=f"orch-pid-{__import__('os').getpid()}",
        pid=__import__("os").getpid(),
        acquired_at=datetime.now(UTC).isoformat(),
        session_id="silent-session",
        epoch=1,
        last_activity=stale,
        heartbeat_at=stale,
        db_path=str(_f17_rig.db().db_path),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record.to_mapping()) + "\n", encoding="utf-8")


@pytest.mark.no_attendance
# --------------------------------------------------------------------------- #
# Presence
# --------------------------------------------------------------------------- #


def test_presence_requires_a_registered_session(_f17_rig: RigEnvironment) -> None:
    """F24: a fresh store with no session is closed but never sticky."""
    assert presence().live is False
    fresh = evaluate_gate(db=_f17_rig.db())
    assert fresh.closed is True
    assert fresh.reason == PauseReason.NO_PLANNING_SESSION.value
    assert fresh.transient is True
    # No session was ever live, so nothing was interrupted and no pause is
    # written by the engine.
    refresh_gate(_f17_rig.db())
    assert read_gate().pause is None

    mark_presence_known()
    state = evaluate_gate(db=_f17_rig.db())
    assert state.closed is True
    assert state.reason == PauseReason.NO_PLANNING_SESSION.value
    assert state.transient is False
    refresh_gate(_f17_rig.db())
    assert read_gate().pause is not None


@pytest.mark.no_attendance
def test_live_session_is_seen_through_its_heartbeat(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = _live_session(_f17_rig, monkeypatch)
    assert evaluate_gate(db=_f17_rig.db()).closed is False
    assert presence().live is True
    with lease.path.open("a", encoding="utf-8"):
        pass


@pytest.mark.no_attendance
# --------------------------------------------------------------------------- #
# New dispatch stops in every mode
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["ask-me", "critical-only", "away"])
@pytest.mark.parametrize("closing", ["clean", "killed", "heartbeat"])
def test_closing_the_last_session_stops_new_dispatch(
    _f17_rig: RigEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    closing: str,
) -> None:
    clear_owner_mode()
    if mode == "away":
        set_owner_mode("away", max_jobs=10)
    else:
        set_owner_mode(mode)
    lease = _live_session(_f17_rig, monkeypatch)
    assert evaluate_gate(db=_f17_rig.db()).closed is False

    if closing == "clean":
        _close_clean(lease)
    elif closing == "killed":
        _close_killed(_f17_rig)
    else:
        _close_lost_heartbeat(_f17_rig)

    db = _f17_rig.db()
    submitted = submit_job(db, repo=_f17_rig.repo, goal=f"paused in {mode}").job
    result = _f17_tick(_f17_rig)
    assert result is not None
    assert result.ran is True
    assert result.reason == "paused"
    assert result.pause_reason == PauseReason.NO_PLANNING_SESSION.value

    current = get_job(db, submitted.job_id)
    assert current is not None
    assert current.state is JobState.QUEUED
    assert current.current_run_id is None

    record = read_gate()
    assert record.pause is not None
    assert record.pause.reason == PauseReason.NO_PLANNING_SESSION.value
    # Exactly one pause record: a repeated tick keeps the original timestamp.
    since = record.pause.since
    _f17_tick(_f17_rig)
    repeated = read_gate().pause
    assert repeated is not None
    assert repeated.since == since


@pytest.mark.no_attendance
def test_nothing_resumes_without_confirmation(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = _live_session(_f17_rig, monkeypatch)
    db = _f17_rig.db()
    submitted = submit_job(db, repo=_f17_rig.repo, goal="resume needs confirmation").job
    _close_clean(lease)
    _f17_tick(_f17_rig)
    assert get_job(db, submitted.job_id).state is JobState.QUEUED  # type: ignore[union-attr]

    # A returning session alone never resumes anything.
    returning = _live_session(_f17_rig, monkeypatch)
    _f17_tick(_f17_rig)
    assert get_job(db, submitted.job_id).state is JobState.QUEUED  # type: ignore[union-attr]
    state = evaluate_gate(db=db)
    assert state.closed is True
    assert state.reason == PauseReason.NO_PLANNING_SESSION.value

    # One explicit owner confirmation does; the planning session cannot.
    resumed = resume_work(db, by="owner")
    assert resumed.closed is False

    def redispatch() -> bool:
        _f17_tick(_f17_rig)
        current = get_job(db, submitted.job_id)
        assert current is not None
        return bool(current.current_run_id) or current.state in (
            JobState.SUCCEEDED,
            JobState.FAILED,
        )

    _wait(redispatch)
    assert returning.writer is True


@pytest.mark.no_attendance
def test_owner_pause_pauses_immediately(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live_session(_f17_rig, monkeypatch)
    db = _f17_rig.db()
    submit_job(db, repo=_f17_rig.repo, goal="owner pause")
    assert main(["pause", "--json"]) == 0
    state = evaluate_gate(db=db)
    assert state.closed is True
    assert state.reason == PauseReason.OWNER.value
    assert main(["resume", "--json"]) == 0
    assert evaluate_gate(db=db).closed is False


@pytest.mark.no_attendance
# --------------------------------------------------------------------------- #
# Running workers are parked, not discarded
# --------------------------------------------------------------------------- #


def test_running_worker_is_parked_with_work_preserved(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live_session(_f17_rig, monkeypatch)
    _f17_rig.set_worker_mode("hang", hang_seconds=180)
    db = _f17_rig.db()
    submitted = submit_job(db, repo=_f17_rig.repo, goal="hold the work").job

    def dispatched() -> bool:
        _f17_tick(_f17_rig)
        current = get_job(db, submitted.job_id)
        return bool(current and current.current_run_id)

    _wait(dispatched)
    job = get_job(db, submitted.job_id)
    assert job is not None and job.current_run_id
    run_id = job.current_run_id

    def worker_started() -> bool:
        from saberops.supervisor import RunSupervisor

        owner, _ = RunSupervisor(db=db).owner_evidence(run_id)
        sup = db.get_supervision(run_id)
        return bool(owner and sup and sup.worker_pid and sup.worker_identity)

    _wait(worker_started)
    attempt = db.get_attempts_for_run(run_id)[-1]
    worktree = Path(attempt.worktree_path)
    assert worktree.exists()
    marker = worktree / "unfinished-work.txt"
    marker.write_text("preserved\n", encoding="utf-8")

    # The planning CLI goes away; the gate closes and the worker is stopped.
    set_pause(PauseReason.NO_PLANNING_SESSION, "lost the planning session")
    result = _f17_tick(_f17_rig)
    assert result is not None and result.ran is True
    assert result.reason == "paused"

    def parked_job() -> bool:
        _f17_tick(_f17_rig)  # a closed gate keeps retrying until the worker is stopped
        current = get_job(db, submitted.job_id)
        return current is not None and current.state is JobState.QUEUED

    _wait(parked_job)
    parked = get_job(db, submitted.job_id)
    assert parked is not None
    assert parked.waiting_reason is WaitingReason.PAUSED
    assert parked.resume_from is not None
    assert parked.resume_from.run_id == run_id
    assert parked.preemptions == 0  # a pause never consumes the preemption budget
    run = db.get_run(run_id)
    assert run is not None and run.status is RunStatus.PREEMPTED
    assert marker.read_text(encoding="utf-8") == "preserved\n"
    assert worktree.exists()
    assert db.get_worker_checkpoints_for_run(run_id)


@pytest.mark.no_attendance
def test_paused_job_redispatches_from_its_checkpoint(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live_session(_f17_rig, monkeypatch)
    _f17_rig.set_worker_mode("hang", hang_seconds=180)
    db = _f17_rig.db()
    submitted = submit_job(db, repo=_f17_rig.repo, goal="resume from checkpoint").job

    def dispatched() -> bool:
        _f17_tick(_f17_rig)
        current = get_job(db, submitted.job_id)
        return bool(current and current.current_run_id)

    _wait(dispatched)
    first_run = get_job(db, submitted.job_id).current_run_id  # type: ignore[union-attr]
    set_pause(PauseReason.OWNER, "owner stop")

    def parked() -> bool:
        _f17_tick(_f17_rig)  # a closed gate parks on every tick until the worker stops
        current = get_job(db, submitted.job_id)
        return current is not None and current.waiting_reason is WaitingReason.PAUSED

    _wait(parked)

    _f17_rig.set_worker_mode("commit", target_file="done.txt", content="ok\n")
    resume_work(db, by="owner")

    def redispatch() -> bool:
        _f17_tick(_f17_rig)
        current = get_job(db, submitted.job_id)
        assert current is not None
        return current.current_run_id not in (None, first_run)

    _wait(redispatch, timeout=240)
    resumed = get_job(db, submitted.job_id)
    assert resumed is not None
    assert resumed.current_run_id is not None
    assert resumed.current_run_id != first_run
    # Let the resumed run finish so the test leaves no live worker behind.
    _f17_rig.wait_for_run(resumed.current_run_id, timeout=240)


@pytest.mark.no_attendance
# --------------------------------------------------------------------------- #
# Away mode needs a bound
# --------------------------------------------------------------------------- #


def test_away_without_an_end_time_or_budget_is_refused(
    _f17_rig: RigEnvironment,
) -> None:
    with pytest.raises(OwnerModeError, match="end time or a job budget"):
        set_owner_mode("away")
    assert main(["mode", "set", "away", "--json"]) == 1
    assert load_owner_mode_settings().mode.value == "ask-me"
    # A pre-F17 document (away, no bounds) loads but never starts work.
    mark_presence_known()
    path = get_runtime_gate_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    from saberops.paths import get_owner_mode_path

    get_owner_mode_path().write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "away",
                "until": None,
                "set_at": datetime.now(UTC).isoformat(),
                "set_by": "owner",
            }
        ),
        encoding="utf-8",
    )
    state = evaluate_gate(db=_f17_rig.db())
    assert state.closed is True
    assert state.reason == PauseReason.AWAY_UNBOUNDED.value


@pytest.mark.no_attendance
def test_away_job_budget_pauses_once_with_a_notice(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_owner_mode("away", max_jobs=1)
    _live_session(_f17_rig, monkeypatch)
    notices: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "saberops.notifications.notify_once",
        lambda _ledger, key, title, body: notices.append((key, title, body)),
    )
    db = _f17_rig.db()
    submit_job(db, repo=_f17_rig.repo, goal="first away job")
    state = refresh_gate(db)
    assert state.closed is True
    assert state.reason == PauseReason.AWAY_CAP.value
    assert len(notices) == 1
    assert "paused" in notices[0][1].lower()
    refresh_gate(db)
    assert len(notices) == 1  # one notice per pause, never per tick


@pytest.mark.no_attendance
def test_expired_away_mode_ignores_its_own_sticky_pause(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legacy AWAY_ENDED record cannot keep work paused after the grant ends."""
    set_owner_mode("away", until="2026-01-01T00:00:00Z")
    _live_session(_f17_rig, monkeypatch)
    set_pause(PauseReason.AWAY_ENDED, "the away session ended")
    state = refresh_gate(_f17_rig.db())
    assert state.closed is False
    assert state.reason is None


@pytest.mark.no_attendance
def test_expired_away_mode_does_not_pause_work(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ended away grant narrows to ask-me; it never becomes a sticky pause."""
    set_owner_mode("away", until="2026-01-01T00:00:00Z")
    _live_session(_f17_rig, monkeypatch)
    state = refresh_gate(_f17_rig.db())
    assert state.closed is False
    assert state.reason is None
    assert state.mode.value == "ask-me"
    assert state.away is not None and state.away.expired is True


@pytest.mark.no_attendance
# --------------------------------------------------------------------------- #
# Digest
# --------------------------------------------------------------------------- #


def test_digest_lists_running_work_and_usage(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_owner_mode("critical-only")
    _live_session(_f17_rig, monkeypatch)
    db = _f17_rig.db()
    submitted = submit_job(db, repo=_f17_rig.repo, goal="digest job").job
    from saberops.jobs import store

    # Park it as a running job without launching a vendor CLI: the digest reads
    # durable records only.
    store.mark_dispatched(db, submitted.job_id, run_id="run_digest_0001")
    notices: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "saberops.notifications.notify_once",
        lambda _ledger, key, title, body: notices.append((key, title, body)),
    )
    state = evaluate_gate(db=db)
    key = maybe_send_digest(db, state)
    assert key is not None and key.startswith("digest:critical-only:")
    assert len(notices) == 1
    body = notices[0][2]
    assert submitted.job_id in body
    assert "running" in body


@pytest.mark.no_attendance
# --------------------------------------------------------------------------- #
# MCP surface
# --------------------------------------------------------------------------- #


def test_catch_up_and_mcp_show_the_pause_but_only_the_owner_resumes(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = _live_session(_f17_rig, monkeypatch)
    db = _f17_rig.db()
    submitted = submit_job(db, repo=_f17_rig.repo, goal="mcp pause").job
    set_pause(PauseReason.OWNER, "owner stop")

    context = ServerContext(db_path=Path(db.db_path), lease=lease)
    pause = _get_pause(context, {})
    assert pause["closed"] is True
    assert pause["reason"] == PauseReason.OWNER.value
    catch = _catch_up(context, {"job_id": submitted.job_id})
    assert catch["pause"]["closed"] is True

    # D16: an agent cannot clear a pause over MCP, even as the writer.
    assert "resume_work" not in TOOL_NAMES
    assert "resume_work" not in build_default_registry(context).names()
    with pytest.raises(ForbiddenOperationError):
        build_default_registry(context).call("resume_work", {})
    assert evaluate_gate(db=db).closed is True

    # The owner's own `orch resume` path still works.
    resumed = resume_work(db, by="owner")
    assert resumed.closed is False
    assert evaluate_gate(db=db).closed is False


@pytest.mark.no_attendance
def test_turn_on_and_job_reads_surface_the_paused_gate(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paused store is never silent: turn-on, get_job and wait_job all say so."""
    from saberops.mcp.protocol import McpServer
    from saberops.mcp.tools import build_default_registry

    monkeypatch.setenv("SABEROPS_DISABLE_AUTO_SCHEDULER", "1")
    lease = _live_session(_f17_rig, monkeypatch)
    db = _f17_rig.db()
    submitted = submit_job(db, repo=_f17_rig.repo, goal="paused gate").job
    set_pause(PauseReason.OWNER, "owner stop")

    context = ServerContext(db_path=Path(db.db_path), lease=lease)
    registry = build_default_registry(context)

    # get_job carries the gate facts, so a planner that reads before waiting
    # sees the same pause the resume tool clears.
    view = registry.call("get_job", {"job_id": submitted.job_id})
    assert view["pause"]["closed"] is True
    assert view["pause"]["reason"] == PauseReason.OWNER.value
    assert view["pause"]["resume_command"] == "orch resume"
    assert view["pause"]["resume_tool"] is None

    # wait_job must return the paused outcome immediately instead of burning
    # its timeout and reporting that nothing needs the owner.
    started = time.monotonic()
    waited = registry.call(
        "wait_job", {"job_id": submitted.job_id, "timeout_seconds": 30}
    )
    assert time.monotonic() - started < 5.0
    assert waited["outcome"] == "paused"
    assert waited["timed_out"] is False
    assert waited["resume"]["command"] == "orch resume"
    assert waited["resume"]["tool"] is None

    # Turning SaberOps on in a fresh session states the gate and the resume
    # action before the planner can submit anything else.
    server = McpServer(context, start_active=False)
    assert server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "planner"}},
        }
    ) is not None
    server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    turned_on = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "saberops_on", "arguments": {}},
        }
    )
    assert turned_on is not None
    text = turned_on["result"]["content"][0]["text"]
    assert "paused by the owner" in text
    assert "orch resume" in text
    assert "resume_work" not in text


@pytest.mark.no_attendance
def test_session_loss_records_one_event_and_one_notice(
    _f17_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pause is recorded once and noticed once, never once per tick."""
    from saberops.mcp.ledger import EventLedger

    mark_presence_known()
    notices: list[str] = []
    monkeypatch.setattr(
        "saberops.notifications.notify_once",
        lambda _ledger, key, _title, _body: notices.append(key),
    )
    refresh_gate(_f17_rig.db())
    refresh_gate(_f17_rig.db())
    assert len(notices) == 1
    paused_events = [event for event in EventLedger().events() if event.type == "work_paused"]
    assert len(paused_events) == 1
    assert paused_events[0].payload["reason"] == PauseReason.NO_PLANNING_SESSION.value


# ---------------------------------------------------------------------------
# --- folded from tests/test_f24_strict_pause.py (F24) ---
# ---------------------------------------------------------------------------

_f24_SETUP_TIMEOUT = 180


@pytest.fixture()
def _f24_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RigEnvironment]:
    """A fresh store that starts unattended; each test opens presence itself."""
    environment = build_lifecycle_rig(tmp_path, monkeypatch, attended=False)
    monkeypatch.setenv("SABEROPS_PLANNING_HEARTBEAT_TIMEOUT", "60")
    yield environment


def _f24_wait(predicate: Callable[[], bool], timeout: float = _f24_SETUP_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    pytest.fail(f"condition {predicate.__name__} did not become true within {timeout:g}s")


def _f24_tick(_f24_rig: RigEnvironment) -> Any:
    from saberops.capacity.loop import run_scheduler_loop

    readiness = ReadinessService.for_owner_state(owner_state_dir())
    return run_scheduler_loop(_f24_rig.db(), once=True, readiness_service=readiness)


@pytest.mark.no_attendance
# --------------------------------------------------------------------------- #
# A fresh store starts nothing
# --------------------------------------------------------------------------- #


def test_fresh_store_with_no_session_never_dispatches(_f24_rig: RigEnvironment) -> None:
    """Covers: F24 -- a never-attended store dispatches nothing."""
    db = _f24_rig.db()
    submitted = submit_job(db, repo=_f24_rig.repo, goal="no session, no work").job

    result = _f24_tick(_f24_rig)
    assert result is not None
    assert result.ran is True
    assert result.reason == "paused"
    assert result.pause_reason == PauseReason.NO_PLANNING_SESSION.value

    current = get_job(db, submitted.job_id)
    assert current is not None
    assert current.state is JobState.QUEUED
    assert current.current_run_id is None
    # Nothing was interrupted, so the engine records no sticky pause and no
    # notice yet: the gate is simply closed until somebody is present.
    state = evaluate_gate(db=db)
    assert state.closed is True
    assert state.transient is True
    assert read_gate().pause is None


@pytest.mark.no_attendance
def test_submit_queues_until_an_attended_terminal_opens(
    _f24_rig: RigEnvironment,
) -> None:
    """Covers: F24 -- `orch submit` queues; work starts when presence opens."""
    db = _f24_rig.db()
    completed = _f24_rig.run_cli(
        "job",
        "submit",
        "--repo",
        str(_f24_rig.repo),
        "--goal",
        "attended terminal starts me",
        "--json",
    )
    assert completed.returncode == 0, completed.stderr
    job_id = json.loads(completed.stdout)["job"]["job_id"]
    _f24_tick(_f24_rig)
    assert get_job(db, job_id).state is JobState.QUEUED  # type: ignore[union-attr]

    with attend("watch", label="orch watch test"):
        assert presence().live is True
        assert presence().source == "terminal"

        def dispatched() -> bool:
            _f24_tick(_f24_rig)
            current = get_job(db, job_id)
            assert current is not None
            return bool(current.current_run_id) or current.state in (
                JobState.SUCCEEDED,
                JobState.FAILED,
            )

        _f24_wait(dispatched)

    run_id = get_job(db, job_id).current_run_id  # type: ignore[union-attr]
    assert run_id is not None
    _f24_rig.wait_for_run(run_id, timeout=240)


@pytest.mark.no_attendance
# --------------------------------------------------------------------------- #
# Closing the attended terminal pauses within the heartbeat bound
# --------------------------------------------------------------------------- #


def test_closing_the_attended_terminal_pauses_the_run(
    _f24_rig: RigEnvironment,
) -> None:
    """Covers: F24 -- presence ends when the attended terminal closes."""
    _f24_rig.set_worker_mode("hang", hang_seconds=180)
    db = _f24_rig.db()
    submitted = submit_job(db, repo=_f24_rig.repo, goal="paused when I close watch").job

    with attend("watch", label="orch watch test"):
        def dispatched() -> bool:
            _f24_tick(_f24_rig)
            current = get_job(db, submitted.job_id)
            return bool(current and current.current_run_id)

        _f24_wait(dispatched)
        run_id = get_job(db, submitted.job_id).current_run_id  # type: ignore[union-attr]
        assert run_id is not None

        # The terminal closes: the record disappears and the next tick parks
        # the running worker at a safe point.
        def parked() -> bool:
            _f24_tick(_f24_rig)
            current = get_job(db, submitted.job_id)
            return current is not None and current.state is JobState.QUEUED

        # End presence before asking the scheduler to notice.
        assert live_attendance() is not None

    _f24_wait(parked)
    parked_job = get_job(db, submitted.job_id)
    assert parked_job is not None
    assert parked_job.waiting_reason is not None
    assert evaluate_gate(db=db).closed is True
    assert read_gate().pause is not None


@pytest.mark.no_attendance
def test_a_crashed_attended_terminal_is_stale_within_the_heartbeat_bound(
    _f24_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: F24 -- a killed attended terminal stops counting presence."""
    monkeypatch.setenv("SABEROPS_PLANNING_HEARTBEAT_TIMEOUT", "1")
    # A live pid (this process) with an old heartbeat: a terminal that stopped
    # heartbeating (crash, lost connection) is not presence after the bound.
    stale = record_attendance("watch", label="stale terminal")
    stale_path = record_path(stale.session_id)
    payload = json.loads(stale_path.read_text(encoding="utf-8"))
    payload["heartbeat_at"] = time.time() - 5
    stale_path.write_text(json.dumps(payload), encoding="utf-8")
    assert presence().live is False
    assert evaluate_gate(db=_f24_rig.db()).reason == PauseReason.NO_PLANNING_SESSION.value

    # A record whose process is gone is not presence even while it looks fresh.
    dead_payload = dict(payload)
    dead_payload["pid"] = 999_999
    dead_payload["heartbeat_at"] = time.time()
    stale_path.write_text(json.dumps(dead_payload), encoding="utf-8")
    assert presence().live is False


@pytest.mark.no_attendance
def test_watch_and_attended_run_both_grant_presence(
    _f24_rig: RigEnvironment,
) -> None:
    """Covers: F24 -- both attended terminal kinds count, in the same store."""
    for kind in ("watch", "attended-run"):
        record = record_attendance(kind, label=f"test {kind}")
        assert presence().live is True
        assert presence().source == "terminal"
        assert live_attendance() is not None
        record_path(record.session_id).unlink()
        assert presence().live is False


@pytest.mark.no_attendance
# --------------------------------------------------------------------------- #
# An F17-unarmed store is migrated on upgrade
# --------------------------------------------------------------------------- #


def test_f17_unarmed_store_becomes_armed_on_upgrade(
    _f24_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: F24 -- an F17 'presence_known: false' document is armed once."""
    path = get_runtime_gate_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "presence_known": False,
                "pause": None,
                "last_resume": None,
                "paused_runs": [],
            }
        ),
        encoding="utf-8",
    )
    notices: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "saberops.notifications.notify_once",
        lambda _ledger, key, title, body: notices.append((key, title, body)),
    )

    before = evaluate_gate(db=_f24_rig.db())
    assert before.closed is True
    assert before.migration_pending is True

    migrated = refresh_gate(_f24_rig.db())
    assert migrated.closed is True
    assert migrated.reason == PauseReason.NO_PLANNING_SESSION.value
    assert read_gate().presence_known is True
    assert read_gate().legacy_unarmed is False
    assert len(notices) == 1
    assert "requires a session" in notices[0][1]
    armed_events = [e for e in EventLedger().events() if e.type == "work_gate_armed"]
    assert len(armed_events) == 1

    # One migration only: repeated evaluation changes nothing and notifies once.
    refresh_gate(_f24_rig.db())
    assert len(notices) == 1
    assert len([e for e in EventLedger().events() if e.type == "work_gate_armed"]) == 1


@pytest.mark.no_attendance
def test_attendance_directory_is_isolated(
    _f24_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Presence records never escape the active profile/state directory."""
    override = tmp_path / "attendance-override"
    monkeypatch.setenv(ATTENDANCE_DIR_ENV, str(override))
    assert os.environ.get(ATTENDANCE_DIR_ENV) == str(override)
    with attend("attended-run", label="override"):
        assert presence().live is True
        assert list(override.glob("*.json"))
        assert Path(owner_state_dir()) != override


@pytest.mark.no_attendance
# --------------------------------------------------------------------------- #
# `orch run --attended` and `orch watch` hold presence
# --------------------------------------------------------------------------- #


def test_attended_run_flag_holds_presence(
    _f24_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: F24 -- `orch run --attended` is presence while it runs."""
    from types import SimpleNamespace

    from saberops.cli import main

    observed: list[bool] = []

    def fake_start(self: Any, config: Any) -> Any:
        observed.append(presence().live)
        return SimpleNamespace(run_id="run_f24_attended")

    monkeypatch.setattr(
        "saberops.cli.RunSupervisor.start_supervised_run", fake_start
    )
    assert (
        main(
            [
                "run",
                "--repo",
                str(_f24_rig.repo),
                "--task",
                "attended run test",
                "--attended",
            ]
        )
        == 1  # no execution owner is claimed by the fake supervisor
    )
    assert observed == [True]
    # The attendance record ends with the command, so presence is gone again.
    assert presence().live is False


@pytest.mark.no_attendance
def test_attended_run_cannot_detach(_f24_rig: RigEnvironment) -> None:
    """Covers: F24 -- an attended run must stay in the foreground."""
    from saberops.cli import main

    code = main(
        [
            "run",
            "--repo",
            str(_f24_rig.repo),
            "--task",
            "attended run test",
            "--attended",
            "--detach",
        ]
    )
    assert code == 2


@pytest.mark.no_attendance
def test_plain_run_requires_presence(
    _f24_rig: RigEnvironment, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: F24 -- a direct run without a session never starts work."""
    from saberops.cli import main

    code = main(
        [
            "run",
            "--repo",
            str(_f24_rig.repo),
            "--task",
            "unattended direct run",
        ]
    )
    assert code == 1
    assert "--attended" in capsys.readouterr().err


@pytest.mark.no_attendance
def test_attended_run_respects_an_owner_pause(
    _f24_rig: RigEnvironment, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers: F24 -- presence never clears an explicit pause."""
    from saberops.cli import main
    from saberops.runtime_gate import PauseReason, set_pause

    set_pause(PauseReason.OWNER, "owner stop")
    code = main(
        [
            "run",
            "--repo",
            str(_f24_rig.repo),
            "--task",
            "attended run under pause",
            "--attended",
        ]
    )
    assert code == 1
    assert "orch resume" in capsys.readouterr().err
    assert presence().live is False


@pytest.mark.no_attendance
def test_watch_presence_follows_an_attached_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: F24 -- `orch watch` is presence only while a terminal is attached."""
    from saberops.watch import _refresh_watch_attendance

    folder = tmp_path / "attendance"
    monkeypatch.setenv(ATTENDANCE_DIR_ENV, str(folder))

    class FakeTmux:
        def __init__(self, attached: bool) -> None:
            self.attached = attached

        def has_client(self, session: str) -> bool:
            return self.attached

    tmux = FakeTmux(False)
    stub = cast(Any, tmux)
    assert _refresh_watch_attendance(stub, "watch-session", None) is None
    assert presence().live is False

    tmux.attached = True
    keeper = _refresh_watch_attendance(stub, "watch-session", None)
    assert keeper is not None
    assert presence().live is True

    tmux.attached = False
    assert _refresh_watch_attendance(stub, "watch-session", keeper) is None
    assert presence().live is False


# ---------------------------------------------------------------------------
# --- folded from tests/test_h6_redirect.py (H6) ---
# ---------------------------------------------------------------------------

MARKER = "STEERING-H6: keep the public helper name; do not rename it."


_h6_FUTURE = "2999-01-01T00:00:00Z"


_h6_SETUP_TIMEOUT = 180


@pytest.fixture()
def _h6_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _h6_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _h6_tick(_h6_rig: RigEnvironment) -> Any:
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    return run_scheduler_loop(_h6_rig.db(), once=True, readiness_service=readiness)


def _h6_wait(predicate: Callable[[], bool], *, timeout: float = _h6_SETUP_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    pytest.fail(f"{getattr(predicate, '__name__', 'condition')} did not become true")


def _registry(tmp_path: Path, db: Database) -> Any:
    lease = OrchestratorLease(tmp_path / "h6-lease.json", holder="h6-test", pid=1)
    lease.acquire()
    context = ServerContext(
        db_path=db.db_path,
        questions_store=tmp_path / "questions.json",
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(tmp_path,)),
        ledger=EventLedger(tmp_path / "events.jsonl"),
        lease=lease,
    )
    return build_default_registry(context)


def _completed_job_for_run(_h6_rig: RigEnvironment, run_id: str, *, note: str | None = None) -> str:
    """Attach the fixture run to a real job, note it, then let the job succeed."""
    db = _h6_rig.db()
    submitted = submit_job(db, repo=_h6_rig.repo, goal="H6 undelivered note probe")
    job_id = submitted.job.job_id
    mark_dispatched(db, job_id, run_id)
    if note is not None:
        note_job(db, job_id, note)
    reconcile_transition(db, job_id, to=JobState.SUCCEEDED)
    return job_id


def _wait_for_logged_prompt(path: Path, *, timeout: float = _h6_SETUP_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return
        time.sleep(0.05)
    pytest.fail(f"no worker prompt logged to {path}")


# ---------------------------------------------------------------------------
# The engine rule: no acceptance past an undelivered note
# ---------------------------------------------------------------------------


def test_note_then_success_blocks_acceptance_with_a_clear_reason(_h6_rig: RigEnvironment) -> None:
    """A finished candidate with a pending note is not acceptable until resolved."""
    from saberops.jobs.service import discard_note, undelivered_steering_notes

    fixture = build_acceptance_fixture(_h6_rig)
    fixture.record_passing_review_for_b()
    job_id = _completed_job_for_run(_h6_rig, fixture.run_id, note=MARKER)
    db = _h6_rig.db()

    pending = undelivered_steering_notes(db, job_id)
    assert [item.body for item in pending] == [MARKER]

    eligibility = AcceptEngine(db).check_accept_eligibility(fixture.run_id)
    assert eligibility.eligible is False, eligibility
    note_check = next(check for check in eligibility.checks if check.key == "steering_notes")
    assert note_check.status == "fail"
    assert "undelivered steering note" in note_check.reason
    assert "redirect_job" in note_check.reason
    assert "discard_note" in note_check.reason

    with pytest.raises(RuntimeError) as refusal:
        _h6_rig.service().accept_run(fixture.run_id)
    message = str(refusal.value)
    assert "undelivered steering note" in message
    assert "redirect_job" in message
    assert "discard_note" in message
    # Nothing was integrated by the refused acceptance.
    assert _h6_git(_h6_rig.repo, "rev-parse", "HEAD") == fixture.base_sha

    discarded = discard_note(db, pending[0].note_id)
    assert discarded.discarded is True
    assert undelivered_steering_notes(db, job_id) == ()
    assert AcceptEngine(db).check_accept_eligibility(fixture.run_id).eligible is True

    accepted = _h6_rig.service().accept_run(fixture.run_id)
    assert accepted.accepted is True
    assert _h6_git(_h6_rig.repo, "rev-parse", "HEAD") == fixture.candidate_b_sha


def test_away_mode_never_auto_accepts_past_an_undelivered_note(
    _h6_rig: RigEnvironment,
) -> None:
    """The away-mode auto-accept pass refuses a candidate with a pending note."""
    fixture = build_acceptance_fixture(_h6_rig)
    fixture.record_passing_review_for_b()
    _completed_job_for_run(_h6_rig, fixture.run_id, note=MARKER)
    db = _h6_rig.db()
    set_owner_mode("away", until=_h6_FUTURE)

    from saberops.auto_accept import evaluate_auto_accept

    decision = evaluate_auto_accept(db=db, run_id=fixture.run_id)
    assert decision.allowed is False, decision.as_dict()
    assert "undelivered steering note" in decision.reason
    assert "redirect_job" in decision.reason

    outcome = auto_accept_candidate(db=db, run_id=fixture.run_id)
    assert outcome.applied is False
    assert "undelivered steering note" in outcome.reason
    assert auto_accept_next_candidate(db=db, now=datetime.now(UTC)) is None
    assert db.get_events_by_type(fixture.run_id, AUTO_ACCEPT_EVENT) == []
    assert _h6_git(_h6_rig.repo, "rev-parse", "HEAD") == fixture.base_sha


# ---------------------------------------------------------------------------
# Redirect: stop the attempt, keep the work, carry the note
# ---------------------------------------------------------------------------


def test_redirect_preserves_the_work_and_the_next_attempt_carries_the_note(
    _h6_rig: RigEnvironment,
) -> None:
    """A redirected running job continues from its WIP with the note in the prompt."""
    from lifecycle_rig import WORKER_CANDIDATE_OPENCODE

    from saberops.jobs.service import redirect_job, steering_notes, undelivered_steering_notes
    from saberops.routing_config import (
        load_effective_routing_payload,
        remove_candidate_from_chain,
        save_user_routing,
    )

    db = _h6_rig.db()
    # One worker harness keeps the continuation attempt's prompt observable.
    save_user_routing(
        remove_candidate_from_chain(
            load_effective_routing_payload(),
            role="BUILD",
            candidate_id=WORKER_CANDIDATE_OPENCODE,
        )
    )
    prompt_log = _h6_rig.root / "worker-prompts.jsonl"
    _h6_rig.set_worker_mode("hang", hang_seconds=180, prompt_log=prompt_log)
    submitted = submit_job(db, repo=_h6_rig.repo, goal="redirect a running job")

    def dispatched() -> bool:
        _h6_tick(_h6_rig)
        current = get_job(db, submitted.job.job_id)
        return bool(current and current.current_run_id)

    _h6_wait(dispatched)
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    first_run = job.current_run_id

    def worker_started() -> bool:
        owner, _ = RunSupervisor(db=db).owner_evidence(first_run)
        supervision = db.get_supervision(first_run)
        return bool(owner and supervision and supervision.worker_pid)

    _h6_wait(worker_started)

    def attempt_started() -> bool:
        return bool(db.get_attempts_for_run(first_run))

    _h6_wait(attempt_started)
    attempts = db.get_attempts_for_run(first_run)
    worktree = Path(attempts[-1].worktree_path)
    marker = worktree / "unfinished-work.txt"
    marker.write_text("preserved by redirect\n", encoding="utf-8")
    _wait_for_logged_prompt(prompt_log)

    result = redirect_job(db, job.job_id, MARKER)

    assert result.stopped_run_id == first_run
    assert result.note.delivered is False
    assert result.note.body == MARKER
    stopped = db.get_run(first_run)
    assert stopped is not None and stopped.status is RunStatus.PREEMPTED
    redirected = get_job(db, job.job_id)
    assert redirected is not None
    assert redirected.state is JobState.QUEUED
    assert redirected.waiting_reason is WaitingReason.REDIRECTED
    assert redirected.preemptions == 0  # a redirect never spends the preemption budget
    assert redirected.resume_from is not None
    assert redirected.resume_from.run_id == first_run
    assert result.checkpoint_sha is not None
    # The WIP is intact in the old worktree and captured by the checkpoint.
    assert marker.read_text(encoding="utf-8") == "preserved by redirect\n"
    preserved = _h6_git(
        _h6_rig.repo, "show", f"{result.checkpoint_sha}:unfinished-work.txt"
    )
    assert preserved == "preserved by redirect"
    assert [item.note_id for item in undelivered_steering_notes(db, job.job_id)] == [
        result.note.note_id
    ]

    _h6_rig.set_worker_mode(
        "commit", target_file="redirected.txt", content="redirected\n", prompt_log=prompt_log
    )

    def redispatched() -> bool:
        _h6_tick(_h6_rig)
        current = get_job(db, job.job_id)
        return bool(current and current.current_run_id not in (None, first_run))

    _h6_wait(redispatched)
    current = get_job(db, job.job_id)
    assert current is not None and current.current_run_id is not None
    second_run = current.current_run_id
    run = _h6_rig.wait_for_run(second_run, timeout=240)
    assert run.status is RunStatus.COMPLETED, run.result_summary

    prompts = [
        json.loads(line)["prompt"]
        for line in prompt_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert prompts
    assert sum(prompt.count(MARKER) for prompt in prompts) == 1
    assert MARKER in prompts[-1]

    recorded = steering_notes(db, job.job_id)
    assert len(recorded) == 1
    assert recorded[0].note_id == result.note.note_id
    assert recorded[0].delivered is True
    assert recorded[0].delivered_run_id == second_run
    assert recorded[0].delivered_attempt_id == db.get_attempts_for_run(second_run)[-1].id
    # The continuation candidate descends from the preserved checkpoint.
    candidate = db.get_attempts_for_run(second_run)[-1].commit_sha
    assert candidate is not None
    assert (
        subprocess.run(
            ["git", "-C", str(_h6_rig.repo), "merge-base", "--is-ancestor",
             str(result.checkpoint_sha), candidate],
            capture_output=True,
        ).returncode
        == 0
    )


def test_redirect_refuses_a_job_with_no_running_attempt(_h6_rig: RigEnvironment) -> None:
    """A queued job has no attempt to stop; the note tool is the right call."""
    from saberops.jobs.service import redirect_job

    db = _h6_rig.db()
    submitted = submit_job(db, repo=_h6_rig.repo, goal="queued redirect probe")
    with pytest.raises(ValueError, match="only a RUNNING job can be redirected"):
        redirect_job(db, submitted.job.job_id, MARKER)
    assert get_job(db, submitted.job.job_id).state is JobState.QUEUED  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Surfaces: MCP and CLI
# ---------------------------------------------------------------------------


def test_redirect_and_discard_are_exposed_over_mcp_and_cli(
    _h6_rig: RigEnvironment, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both verbs exist over MCP and the CLI and refuse with clear reasons."""
    from saberops.cli import main
    from saberops.jobs.service import steering_notes, undelivered_steering_notes

    assert "redirect_job" in TOOL_NAMES
    assert "discard_note" in TOOL_NAMES
    db = _h6_rig.db()
    submitted = submit_job(db, repo=_h6_rig.repo, goal="surface probes")
    job_id = submitted.job.job_id
    registry = _registry(tmp_path, db)

    with pytest.raises(InvalidParamsError, match="only a RUNNING job can be redirected"):
        registry.call("redirect_job", {"job_id": job_id, "text": MARKER})

    note = note_job(db, job_id, MARKER)
    discarded = registry.call("discard_note", {"note_id": note.note_id})
    assert discarded["note"]["discarded"] is True
    assert [item.note_id for item in steering_notes(db, job_id)] == [note.note_id]
    assert undelivered_steering_notes(db, job_id) == ()
    with pytest.raises(InvalidParamsError, match="discard"):
        registry.call("discard_note", {"note_id": note.note_id})

    code = main(["job", "redirect", job_id, "--text", MARKER, "--json"])
    captured = capsys.readouterr()
    assert code == 2
    assert "only a RUNNING job can be redirected" in captured.err

    second = note_job(db, job_id, "second note")
    code = main(["job", "note-discard", str(second.note_id), "--json"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert json.loads(captured.out)["discarded"] is True


def test_catch_up_names_redirect_or_discard_for_a_pending_note(
    _h6_rig: RigEnvironment, tmp_path: Path
) -> None:
    """The planner is told what to do about a note that never reached a worker."""
    fixture = build_acceptance_fixture(_h6_rig)
    fixture.record_passing_review_for_b()
    job_id = _completed_job_for_run(_h6_rig, fixture.run_id, note=MARKER)
    db = _h6_rig.db()
    registry = _registry(tmp_path, db)

    caught_up = registry.call("catch_up", {"job_id": job_id})
    assert caught_up["steering_notes"][0]["delivered"] is False
    next_action = caught_up["next_action"]
    assert next_action["action"] == "resolve_steering_note"
    assert "redirect_job" in next_action["detail"]
    assert "discard_note" in next_action["detail"]
    assert next_action["redirect"]["tool"] == "redirect_job"
    assert next_action["discard"]["tool"] == "discard_note"


def test_discard_is_refused_for_a_delivered_note(_h6_rig: RigEnvironment) -> None:
    """A note that already reached an attempt is not silently discarded."""
    from saberops.jobs.service import discard_note
    from saberops.jobs.store import mark_steering_notes_delivered

    db = _h6_rig.db()
    submitted = submit_job(db, repo=_h6_rig.repo, goal="delivered note probe")
    job_id = submitted.job.job_id
    note = note_job(db, job_id, MARKER)
    mark_steering_notes_delivered(
        db, [note.note_id], run_id="run_delivered", attempt_id="run_delivered_a1"
    )
    with pytest.raises(ValueError, match="already delivered"):
        discard_note(db, note.note_id)


# ---------------------------------------------------------------------------
# --- folded from tests/test_h13_mode_switch.py (H13) ---
# ---------------------------------------------------------------------------

@pytest.fixture()
def _h13_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    config = tmp_path / "config"
    state.mkdir(parents=True, exist_ok=True)
    config.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.delenv("SABEROPS_PROFILE", raising=False)
    return tmp_path


def _typed(prompt: str, *, event: str = "UserPromptSubmit") -> dict[str, Any]:
    return {"hook_event_name": event, "prompt": prompt}


def _log_lines() -> list[dict[str, Any]]:
    path = get_mode_switch_log_path()
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --------------------------------------------------------------------------- #
# The typed command switches the mode
# --------------------------------------------------------------------------- #


def test_a_typed_away_command_switches_and_records_the_path(
    _h13_isolated: Path,
) -> None:
    before = datetime.now(UTC).replace(microsecond=0)
    outcome = run_hook("claude", _typed("/saberops-away 2h"))

    assert outcome.status == "applied", outcome.detail
    settings = load_owner_mode_settings()
    assert settings.mode is OwnerMode.AWAY
    assert settings.set_by == "owner-via-claude-hook"
    assert settings.away_bounded is True
    assert settings.until is not None
    until = datetime.fromisoformat(settings.until.replace("Z", "+00:00"))
    assert before + timedelta(hours=2) <= until <= datetime.now(UTC) + timedelta(hours=2)

    log = _log_lines()
    assert [(row["source"], row["outcome"], row["mode"]) for row in log] == [
        ("hook:claude", "applied", "away")
    ]


def test_a_typed_command_can_tighten_to_ask_me(_h13_isolated: Path) -> None:
    set_owner_mode("away", until="2999-01-01T00:00:00Z")
    outcome = run_hook("claude", _typed("/saberops-ask-me"))

    assert outcome.status == "applied"
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME
    assert load_owner_mode_settings().set_by == "owner-via-claude-hook"


def test_the_away_command_carries_a_job_budget(_h13_isolated: Path) -> None:
    outcome = run_hook("claude", _typed("/saberops-away 30m --max-jobs 3"))

    assert outcome.status == "applied"
    settings = load_owner_mode_settings()
    assert settings.mode is OwnerMode.AWAY
    assert settings.max_jobs == 3


# --------------------------------------------------------------------------- #
# Text the AI reads cannot switch to away
# --------------------------------------------------------------------------- #


def test_tool_output_events_never_switch_the_mode(_h13_isolated: Path) -> None:
    """A PostToolUse payload carrying the command text is refused."""
    outcome = run_hook("claude", _typed("/saberops-away 2h", event="PostToolUse"))

    assert outcome.status == "refused"
    assert "typed prompt" in outcome.detail
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME
    assert _log_lines()[-1]["outcome"] == "refused"


def test_a_payload_without_the_owner_prompt_event_is_refused(_h13_isolated: Path) -> None:
    outcome = run_hook("claude", {"prompt": "/saberops-away 2h"})

    assert outcome.status == "refused"
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME


def test_a_file_quoted_into_the_prompt_does_not_switch_the_mode(_h13_isolated: Path) -> None:
    """The command must be the whole message, not a line inside pasted text."""
    quoted = "Here is what the repository says:\n\n/saberops-away 2h\n"
    outcome = run_hook("claude", _typed(quoted))

    assert outcome.status == "ignored"
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME


def test_a_command_embedded_in_a_sentence_is_refused(_h13_isolated: Path) -> None:
    outcome = run_hook(
        "claude", _typed("please apply this for me\n/saberops-away 2h")
    )

    assert outcome.status == "ignored"
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME


def test_an_unknown_command_is_refused_without_a_switch(_h13_isolated: Path) -> None:
    outcome = run_hook("claude", _typed("/saberops-release-the-hounds"))

    assert outcome.status == "refused"
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME


# --------------------------------------------------------------------------- #
# Per-CLI support
# --------------------------------------------------------------------------- #


def test_only_claude_documents_an_owner_prompt_hook() -> None:
    table = {row.cli: row for row in HOOK_SUPPORT}
    assert table["claude"].supported is True
    assert table["claude"].event == "UserPromptSubmit"
    for cli in ("codex", "opencode", "antigravity"):
        assert table[cli].supported is False, cli
        assert table[cli].reason, cli


def test_codex_is_unsupported_and_changes_nothing(_h13_isolated: Path) -> None:
    outcome = run_hook("codex", _typed("/saberops-away 2h"))

    assert outcome.status == "unsupported"
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME
    assert _log_lines()[-1]["outcome"] == "unsupported"


def test_an_unknown_cli_is_refused(_h13_isolated: Path) -> None:
    outcome = run_hook("cursor", _typed("/saberops-away 2h"))

    assert outcome.status == "refused"
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME


# --------------------------------------------------------------------------- #
# The planner may tighten, never loosen
# --------------------------------------------------------------------------- #


def test_the_planner_can_tighten_but_never_loosen(_h13_isolated: Path) -> None:
    set_owner_mode("away", until="2999-01-01T00:00:00Z")
    view, changed = tighten_from_planner()

    assert changed is True
    assert view["mode"] == "ask-me"
    assert load_owner_mode_settings().set_by == "planner:tighten-mode"
    assert _log_lines()[-1]["source"] == "planner"

    view, changed = tighten_from_planner()
    assert changed is False
    assert view["mode"] == "ask-me"


def _h13_context(tmp_path: Path) -> ServerContext:
    orch = tmp_path / ".orch"
    orch.mkdir(parents=True, exist_ok=True)
    return ServerContext(
        db_path=tmp_path / "mcp.db",
        questions_store=tmp_path / "questions.json",
        config_ledger_path=tmp_path / "config.jsonl",
        evidence=EvidenceRoots(roots=(orch,)),
        ledger=EventLedger(tmp_path / "events.jsonl"),
        lease=OrchestratorLease(tmp_path / "lease.json", holder="h13-test", pid=os.getpid()),
    )


def _h13_server(tmp_path: Path) -> McpServer:
    server = McpServer(_h13_context(tmp_path))
    server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return server


def _h13_payload(server: McpServer, name: str, arguments: dict[str, object]) -> dict[str, Any]:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None and "result" in response, response
    result = response["result"]
    assert result["isError"] is False, result
    payload: dict[str, Any] = result["structuredContent"]
    return payload


def test_mcp_tightens_directly_and_cannot_loosen(
    _h13_isolated: Path, tmp_path: Path
) -> None:
    assert "tighten_mode" in TOOL_NAMES
    assert "tighten_mode" in MUTATING_TOOLS
    assert "set_mode" not in TOOL_NAMES

    set_owner_mode("away", until="2999-01-01T00:00:00Z")
    server = _h13_server(tmp_path)
    tightened = _h13_payload(server, "tighten_mode", {"reason": "the owner is back"})
    assert tightened["applied"] is True
    assert tightened["mode"]["mode"] == "ask-me"
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME

    proposed = _h13_payload(
        server,
        "propose_mode_change",
        {
            "mode": "away",
            "until": "2999-01-01T00:00:00Z",
            "rationale": "The owner asked for an unattended window.",
            "proposed_by": "planner-1",
        },
    )
    assert proposed["applied"] is False
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME


# --------------------------------------------------------------------------- #
# The terminal confirmation code
# --------------------------------------------------------------------------- #


def test_a_confirmation_code_applies_a_loosening_once(_h13_isolated: Path) -> None:
    pending = request_mode_change(
        "away", until="2999-01-01T00:00:00Z", requested_by="planner"
    )
    assert len(pending.code) == CONFIRMATION_CODE_LENGTH
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME

    with pytest.raises(ModeSwitchError, match="does not match"):
        confirm_mode_change("WRONG1")
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME

    settings = confirm_mode_change(pending.code.lower())
    assert settings.mode is OwnerMode.AWAY
    assert settings.set_by == "owner-confirmation"
    assert not get_mode_confirmation_path().exists()

    with pytest.raises(ModeSwitchError, match="no pending"):
        confirm_mode_change(pending.code)


def test_an_expired_confirmation_code_changes_nothing(_h13_isolated: Path) -> None:
    started = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    pending = request_mode_change(
        "critical-only", requested_by="planner", now=started
    )
    with pytest.raises(ModeSwitchError, match="expired"):
        confirm_mode_change(pending.code, now=started + timedelta(minutes=16))
    assert load_owner_mode_settings().mode is OwnerMode.ASK_ME
    assert not get_mode_confirmation_path().exists()


def test_the_request_command_hides_the_code_without_a_terminal(
    _h13_isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_module, "_stdin_is_a_terminal", lambda: False)
    code = main(["mode", "request", "away", "--until", "2999-01-01T00:00:00Z"])

    captured = capsys.readouterr()
    assert code == 1
    assert "terminal" in captured.err
    assert not get_mode_confirmation_path().exists()
    assert "Confirmation code:" not in captured.out


def test_the_terminal_path_requests_and_confirms(
    _h13_isolated: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_module, "_stdin_is_a_terminal", lambda: True)
    assert main(["mode", "request", "away", "--until", "2999-01-01T00:00:00Z"]) == 0
    out = capsys.readouterr().out
    assert "Confirmation code:" in out
    pending_code = out.split("Confirmation code:", 1)[1].split()[0]

    assert main(["mode", "confirm", pending_code]) == 0
    assert "away" in capsys.readouterr().out
    settings = load_owner_mode_settings()
    assert settings.mode is OwnerMode.AWAY
    assert settings.set_by == "owner-confirmation"


# --------------------------------------------------------------------------- #
# Installing the hook
# --------------------------------------------------------------------------- #


def test_the_hook_installer_preserves_other_settings_and_removes_only_itself(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    settings_path = home / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "model": "sonnet",
                "hooks": {
                    "UserPromptSubmit": [
                        {"hooks": [{"type": "command", "command": "other-hook"}]}
                    ],
                    "PostToolUse": [
                        {"matcher": "Write", "hooks": [{"type": "command", "command": "x"}]}
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    installed = install_mode_hook("claude", home=home, orch="/usr/bin/orch")
    assert installed.action == "installed", installed.message
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert data["model"] == "sonnet"
    assert len(data["hooks"]["UserPromptSubmit"]) == 2
    assert "mode hook run --cli claude" in json.dumps(data["hooks"]["UserPromptSubmit"])
    assert data["hooks"]["PostToolUse"][0]["matcher"] == "Write"

    again = install_mode_hook("claude", home=home, orch="/usr/bin/orch")
    assert again.action == "unchanged"

    removed = remove_mode_hook("claude", home=home)
    assert removed.action == "removed"
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert data["model"] == "sonnet"
    assert data["hooks"]["UserPromptSubmit"] == [
        {"hooks": [{"type": "command", "command": "other-hook"}]}
    ]
    assert data["hooks"]["PostToolUse"][0]["matcher"] == "Write"


def test_the_hook_installer_refuses_a_file_it_does_not_own(tmp_path: Path) -> None:
    home = tmp_path / "home"
    settings_path = home / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text("{ // comments\n}\n", encoding="utf-8")

    result = install_mode_hook("claude", home=home)

    assert result.ok is False
    assert result.action == "refused"
    assert settings_path.read_text(encoding="utf-8") == "{ // comments\n}\n"


def test_an_unsupported_cli_installs_nothing(tmp_path: Path) -> None:
    result = install_mode_hook("codex", home=tmp_path / "home")

    assert result.action == "unsupported"
    assert not (tmp_path / "home" / ".claude").exists()


# --------------------------------------------------------------------------- #
# The command parser
# --------------------------------------------------------------------------- #


def test_the_command_parser_bounds_the_away_duration() -> None:
    assert parse_mode_command("hello") is None
    with pytest.raises(ModeSwitchError, match="needs a duration"):
        parse_mode_command("/saberops-away")
    with pytest.raises(ModeSwitchError, match="between"):
        parse_mode_command("/saberops-away 0m")
    with pytest.raises(ModeSwitchError, match="unexpected argument"):
        parse_mode_command("/saberops-away 2h 3h")
    with pytest.raises(ModeSwitchError, match="no arguments"):
        parse_mode_command("/saberops-ask-me now")
    with pytest.raises(ModeSwitchError, match="one line"):
        parse_mode_command("/saberops-away 2h\nextra")


# --------------------------------------------------------------------------- #
# Every path is logged
# --------------------------------------------------------------------------- #


def test_each_switch_path_appends_its_own_log_line(_h13_isolated: Path) -> None:
    set_owner_mode("away", until="2999-01-01T00:00:00Z")
    tighten_from_planner()
    run_hook("claude", _typed("/saberops-away 1h"))
    pending = request_mode_change("ask-me", requested_by="planner")
    confirm_mode_change(pending.code)

    rows = _log_lines()
    assert [row["source"] for row in rows] == [
        "planner",
        "hook:claude",
        "confirmation-request",
        "confirmation",
    ]
    assert all(row["outcome"] in {"applied", "pending"} for row in rows)
    # The log never stores the prompt text.
    assert "/saberops-" not in get_mode_switch_log_path().read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# --- folded from tests/test_h20_consequential_candidates.py (H20) ---
# ---------------------------------------------------------------------------

_h20_FUTURE = "2999-01-01T00:00:00Z"


_MIGRATION = ("db/migrations/0001_add_widgets.sql", "CREATE TABLE widgets (id INTEGER);\n")


def _h20_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _h20_recorder() -> tuple[list[tuple[Any, ...]], Any]:
    calls: list[tuple[Any, ...]] = []

    def notify(ledger: Path, key: str, title: str, body: str) -> None:
        calls.append((ledger, key, title, body))

    return calls, notify


@pytest.fixture()
def _h20_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _away_fixture(_h20_rig: RigEnvironment, **kwargs: Any) -> AcceptanceFixture:
    fixture = build_acceptance_fixture(_h20_rig, **kwargs)
    fixture.record_passing_review_for_b()
    set_owner_mode("away", until=_h20_FUTURE)
    return fixture


def test_a_migration_candidate_parks_and_notifies_in_away(
    _h20_rig: RigEnvironment,
) -> None:
    """The engine floor parks a migration even though the candidate is green."""
    fixture = _away_fixture(_h20_rig, candidate_files=(_MIGRATION,))
    db = _h20_rig.db()

    decision = evaluate_auto_accept(db=db, run_id=fixture.run_id)
    assert decision.allowed is False, decision.as_dict()
    assert decision.park_for_owner is True, decision.as_dict()
    assert "migration" in decision.consequence

    calls, notify = _h20_recorder()
    outcome = auto_accept_candidate(db=db, run_id=fixture.run_id, notifier=notify)
    assert outcome.applied is False
    assert "consequential" in outcome.reason

    # Nothing was accepted: the target stays at the base commit and the
    # candidate is still the owner's to accept or discard.
    assert _h20_git(_h20_rig.repo, "rev-parse", "HEAD") == fixture.base_sha
    assert project_candidate_state(db, fixture.run_id).state is not CandidateState.ACCEPTED
    assert db.get_events_by_type(fixture.run_id, AUTO_ACCEPT_EVENT) == []
    parked = db.get_events_by_type(fixture.run_id, AUTO_ACCEPT_PARKED_EVENT)
    assert len(parked) == 1
    assert parked[0].payload is not None
    assert parked[0].payload["candidate_sha"] == fixture.candidate_b_sha
    assert "migration" in parked[0].payload["reason"]
    assert len(calls) == 1
    assert calls[0][1] == f"auto-accept-parked:{fixture.run_id}:{fixture.candidate_b_sha}"
    assert "migration" in calls[0][3]


def test_an_ordinary_green_candidate_still_auto_accepts(_h20_rig: RigEnvironment) -> None:
    """The floor only stops consequential candidates."""
    fixture = _away_fixture(_h20_rig)
    db = _h20_rig.db()

    decision = evaluate_auto_accept(db=db, run_id=fixture.run_id)
    assert decision.allowed is True, decision.as_dict()
    assert decision.park_for_owner is False

    calls, notify = _h20_recorder()
    outcome = auto_accept_candidate(db=db, run_id=fixture.run_id, notifier=notify)
    assert outcome.applied is True, outcome.reason
    assert _h20_git(_h20_rig.repo, "rev-parse", "HEAD") == fixture.candidate_b_sha
    assert db.get_events_by_type(fixture.run_id, AUTO_ACCEPT_PARKED_EVENT) == []
    assert len(calls) == 1
    assert calls[0][1].startswith(f"auto-accept:{fixture.run_id}:")


def test_a_planner_marked_candidate_parks_without_a_floor_hit(
    _h20_rig: RigEnvironment,
) -> None:
    """The planner can add consequential for what the floor cannot see."""
    fixture = _away_fixture(_h20_rig, extra_config={"consequential": True})
    db = _h20_rig.db()

    decision = evaluate_auto_accept(db=db, run_id=fixture.run_id)
    assert decision.allowed is False, decision.as_dict()
    assert decision.park_for_owner is True
    assert "planner" in decision.consequence
    assert _h20_git(_h20_rig.repo, "rev-parse", "HEAD") == fixture.base_sha


def test_the_planner_cannot_unmark_an_engine_floor_hit(_h20_rig: RigEnvironment) -> None:
    """A recorded ``consequential: false`` never removes the engine's floor."""
    fixture = _away_fixture(
        _h20_rig,
        candidate_files=(_MIGRATION,),
        extra_config={"consequential": False},
    )
    db = _h20_rig.db()

    decision = evaluate_auto_accept(db=db, run_id=fixture.run_id)
    assert decision.allowed is False, decision.as_dict()
    assert decision.park_for_owner is True
    assert "migration" in decision.consequence


def test_the_deleted_files_floor_counts_a_mass_deletion(tmp_path: Path) -> None:
    """A large deletion is consequential; one deleted file is ordinary."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _h20_git(repo, "init", "-b", "main")
    _h20_git(repo, "config", "user.email", "h20@example.com")
    _h20_git(repo, "config", "user.name", "H20")
    for index in range(25):
        (repo / f"file_{index}.txt").write_text("data\n", encoding="utf-8")
    _h20_git(repo, "add", ".")
    _h20_git(repo, "commit", "-m", "base")
    base = _h20_git(repo, "rev-parse", "HEAD")

    (repo / "file_0.txt").unlink()
    _h20_git(repo, "add", "-A")
    _h20_git(repo, "commit", "-m", "delete one")
    one_deleted = _h20_git(repo, "rev-parse", "HEAD")
    assert consequential_floor(repo, base, one_deleted).hit is False

    for index in range(1, 25):
        (repo / f"file_{index}.txt").unlink()
    _h20_git(repo, "add", "-A")
    _h20_git(repo, "commit", "-m", "delete the rest")
    mass_deleted = _h20_git(repo, "rev-parse", "HEAD")
    floor = consequential_floor(repo, base, mass_deleted)
    assert floor.hit is True
    assert "deletes" in " ".join(floor.reasons)


_CONSEQUENTIAL_PLAN = """# SaberOps plan: h20

```plan
{"format": "saberops-plan/1", "plan_id": "h20", "base": "main"}
```

## Wave 0 — schema

### H20a. Replace the billing schema

- **Why:** the old schema cannot hold invoices.
- **Do:** add the migration and update the model.
- **Out of scope:** none
- **Done when:**
  - the migration applies
- **Needs:** none

```plan
{"id": "H20a", "wave": 0, "depends_on": [], "owns": ["db/migrations"],
 "consequential": true}
```
"""


def test_a_native_claim_keeps_the_consequential_marker(
    _h20_rig: RigEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A natively claimed job freezes the planner's marker on its run."""
    from saberops import native_workers

    monkeypatch.setenv("ORCH_NATIVE_WORKERS", "1")
    submitted = submit_job(
        _h20_rig.db(),
        repo=_h20_rig.repo,
        goal="apply the billing migration natively",
        requirements=JobRequirements(consequential=True),
    )
    claim = native_workers.claim_native_job(
        _h20_rig.db(),
        submitted.job.job_id,
        vendor="codex",
        model="codex-native-test-model",
    )
    run = _h20_rig.db().get_run(claim["run_id"])
    assert run is not None and run.config_json is not None
    assert json.loads(run.config_json)["consequential"] is True


def test_a_plan_lane_can_mark_its_candidate_consequential() -> None:
    """The planner's PLAN.md lane carries the marker through the plan store."""
    from saberops.plan_file import parse_plan_file
    from saberops.project_scope.plan_store import PlanTaskDef

    parsed = parse_plan_file(_CONSEQUENTIAL_PLAN)
    (lane,) = parsed.lanes
    assert lane.consequential is True
    task = lane.to_task()
    assert task.consequential is True
    stored = PlanTaskDef.from_dict(task.as_dict(format_version=2), format_version=2)
    assert stored.consequential is True


def test_a_planner_marked_job_freezes_consequential_on_the_run(
    tmp_path: Path,
) -> None:
    """submit_job carries the marker to the job and its dispatch spec."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _h20_git(repo, "init", "-b", "main")
    _h20_git(repo, "config", "user.email", "h20@example.com")
    _h20_git(repo, "config", "user.name", "H20")
    (repo / "README.md").write_text("# h20\n", encoding="utf-8")
    _h20_git(repo, "add", ".")
    _h20_git(repo, "commit", "-m", "base")

    db = Database(tmp_path / "jobs.db")
    submitted = submit_job(
        db,
        repo=repo,
        goal="replace the billing schema",
        requirements=JobRequirements(consequential=True),
        idempotency_key="h20-consequential",
    )
    assert submitted.job.requirements.consequential is True
    assert job_dispatch_spec(submitted.job).request.consequential is True

    from saberops.config import reconstruct_run_config, resolve_run_config

    frozen = resolve_run_config(
        task="replace the billing schema",
        repo_path=repo,
        consequential=True,
    )
    assert frozen.consequential is True
    assert reconstruct_run_config(frozen.as_dict()).consequential is True
    assert (
        reconstruct_run_config(
            resolve_run_config(task="tidy", repo_path=repo).as_dict()
        ).consequential
        is False
    )

    default = submit_job(
        db,
        repo=repo,
        goal="tidy a docstring",
        idempotency_key="h20-ordinary",
    )
    assert default.job.requirements.consequential is False
    assert job_dispatch_spec(default.job).request.consequential is False


def test_the_week_old_record_still_reads_as_ordinary() -> None:
    """A stored job written before H20 has no marker and means ordinary."""
    requirements = JobRequirements.from_dict({"role": "BUILD"})
    assert requirements.consequential is False
    assert "consequential" not in JobRequirements().to_dict()


# ---------------------------------------------------------------------------
# --- folded from tests/test_h55_reject_while_paused.py (H55) ---
# ---------------------------------------------------------------------------

_h55_MARKER = "H55 rejection: keep the public API unchanged."


@pytest.fixture()
def _h55_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RigEnvironment:
    return build_lifecycle_rig(tmp_path, monkeypatch)


def _succeed_job(_h55_rig: RigEnvironment, goal: str) -> tuple[Database, Any, Run]:
    db = _h55_rig.db()
    submitted = submit_job(db, repo=_h55_rig.repo, goal=goal)
    readiness = ReadinessService.for_owner_state(owner_state_dir())
    tick = run_scheduler_loop(db, once=True, readiness_service=readiness)
    assert tick is not None and tick.ran and tick.dispatched == 1

    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.current_run_id is not None
    run = _h55_rig.wait_for_run(job.current_run_id, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary

    run_scheduler_loop(db, once=True, readiness_service=readiness)
    job = get_job(db, submitted.job.job_id)
    assert job is not None and job.state is JobState.SUCCEEDED
    return db, job, run


def _h55_registry(_h55_rig: RigEnvironment) -> Any:
    db = _h55_rig.db()
    lease = OrchestratorLease(_h55_rig.root / "h55-lease.json", holder="h55-test", pid=1)
    lease.acquire()
    context = ServerContext(
        db_path=db.db_path,
        questions_store=_h55_rig.root / "questions.json",
        config_ledger_path=_h55_rig.root / "config.jsonl",
        evidence=EvidenceRoots(roots=(_h55_rig.root,)),
        ledger=EventLedger(_h55_rig.root / "events.jsonl"),
        lease=lease,
    )
    return build_default_registry(context)


def test_reject_while_paused_records_nothing_and_works_after_resume(
    _h55_rig: RigEnvironment, capsys: pytest.CaptureFixture[str]
) -> None:
    db, job, source = _succeed_job(_h55_rig, "Add the H55 paused rejection feature line")
    before = project_candidate_state(db, source.id)
    assert before.state is not None and before.candidate_sha is not None
    prompt_log = _h55_rig.root / "h55-prompts.jsonl"
    _h55_rig.set_worker_mode("commit", prompt_log=prompt_log)
    set_pause(PauseReason.NO_PLANNING_SESSION, "paused: no planning session")

    registry = _h55_registry(_h55_rig)
    with pytest.raises(ToolError, match="REJECT_PAUSED"):
        registry.call("reject_candidate", {"job_id": job.job_id, "note": _h55_MARKER})

    # A clean refusal: the note, the rejection and the job are all untouched.
    after = project_candidate_state(db, source.id)
    assert (after.state, after.candidate_sha) == (before.state, before.candidate_sha)
    unchanged = get_job(db, job.job_id)
    assert unchanged is not None and unchanged.state is JobState.SUCCEEDED
    assert unchanged.current_run_id == source.id
    assert steering_notes(db, job.job_id) == ()
    assert db.get_continuation(source.id) is None

    # The owner's CLI verb refuses the same way and names the next action.
    assert main(["reject", job.job_id, "--note", _h55_MARKER, "--json"]) == 1
    captured = capsys.readouterr()
    assert "REJECT_PAUSED" in captured.err
    assert "orch resume" in captured.err
    assert steering_notes(db, job.job_id) == ()

    # After the owner resumes, the same rejection records and corrects.
    clear_pause()
    payload = registry.call("reject_candidate", {"job_id": job.job_id, "note": _h55_MARKER})
    successor = payload["run_id"]
    assert project_candidate_state(db, source.id).state is CandidateState.REJECTED

    run = _h55_rig.wait_for_run(successor, timeout=90.0)
    assert run.status.value == "COMPLETED", run.result_summary
    notes = steering_notes(db, job.job_id)
    assert [note.body for note in notes] == [_h55_MARKER]
    assert notes[0].delivered_run_id == successor
