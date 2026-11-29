"""Vendor CLI fixtures: manifest, redaction, drift detection, capture (HV-1).

Every test runs against stub binaries on a temporary PATH.  No test resolves a
real vendor CLI, sends a prompt, or contacts a vendor.
"""

from __future__ import annotations

import getpass
import io
import json
import sqlite3
import stat
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from saberops import preflight, vendor_health
from saberops import vendor_cli_fixtures as vcf
from saberops.capacity.scheduler import DispatchDecision, WaitDecision, schedule
from saberops.control_plane.plans import PlanSet, PoolMember, PoolPlan, PostureRecord, Window
from saberops.control_plane.policy import ControlPlanePolicy, ProviderPolicy, ProviderPolicyState
from saberops.db import Database
from saberops.jobs.models import JobRequirements, JobRole
from saberops.models import QuotaState, RoutingState, WorkerCandidate
from saberops.routing_config import RoutingSnapshot
from saberops.vendor_cli_fixtures import (
    CHECK_INVALID_MANIFEST_EXIT,
    HELP_COMMANDS,
    MANIFEST_PATH,
    MISSING,
    UNKNOWN_VERSION,
    FakeOnly,
    Fixture,
    Manifest,
    RedactionError,
    VersionCheck,
    VersionSupport,
    assert_redacted,
    capture,
    check_version_support,
    detect_drift,
    load_manifest,
    main,
    read_installed_version,
    redact,
    run_check,
    validate_manifest,
)


def _stub_binary(directory: Path, name: str) -> Path:
    """Write an executable that logs its argv and prints a stub version."""
    path = directory / name
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['HV1_ARGV_LOG'], 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print(os.path.basename(sys.argv[0]) + ' 1.0')\n"
        "else:\n"
        "    print('stub help for ' + ' '.join(sys.argv[1:]))\n"
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_committed_manifest_is_valid_and_every_file_exists() -> None:
    """Covers: HV-1 manifest validation (required fields + real files)."""
    manifest = load_manifest(MANIFEST_PATH)
    assert validate_manifest(manifest) == []
    assert manifest.fixtures, "at least one real fixture must be committed"
    for fixture in manifest.fixtures:
        assert (vcf.FIXTURES_ROOT / fixture.file).is_file()
        assert fixture.cli_version
        assert fixture.redacted is True


def test_manifest_records_visible_fake_only_gaps() -> None:
    """Covers: HV-1 fake-only gap listing."""
    manifest = load_manifest(MANIFEST_PATH)
    consumers = {gap.consumer for gap in manifest.fake_only}
    # The usage and exhaustion parsers for every installed CLI are recorded fake-only.
    assert "saberops.cli_usage.parse_limits" in consumers
    assert "saberops.native_usage_panel.parse_panel" in consumers
    assert "saberops.opencode_go_usage.parse_go_limits" in consumers
    for vendor, consumer in (
        ("codex", "saberops.workers.exhaustion.classify_codex"),
        ("claude", "saberops.workers.exhaustion.classify_claude"),
        ("opencode", "saberops.workers.exhaustion.classify_opencode"),
    ):
        matches = [
            gap
            for gap in manifest.fake_only
            if gap.vendor == vendor and gap.kind == "exhaustion" and gap.consumer == consumer
        ]
        assert len(matches) == 1
        assert ".orch/R-001/findings.md" in matches[0].reason
        assert "D-0016" in matches[0].reason
    # Antigravity has no installed CLI, so it stays fake-only.
    assert any(gap.vendor == "antigravity" for gap in manifest.fake_only)


def test_validate_reports_missing_file_and_bad_kind(tmp_path: Path) -> None:
    """Covers: HV-1 manifest validation errors."""
    manifest = Manifest(
        fixtures=(
            Fixture(
                vendor="codex",
                cli="codex",
                cli_version="codex-cli 0.0.1",
                captured_on="2026-10-16",
                kind="not-a-kind",
                source="real-capture",
                redacted=True,
                file="codex/nope/missing.txt",
                consumer="saberops.cli_usage.parse_limits",
                expect={},
            ),
        ),
        fake_only=(),
    )
    errors = validate_manifest(manifest, fixtures_root=tmp_path)
    assert any("unknown kind" in e for e in errors)
    assert any("missing fixture file" in e for e in errors)


def test_load_manifest_reads_fake_only(tmp_path: Path) -> None:
    """Covers: HV-1 manifest loader."""
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "fixtures": [],
                "fake_only": [
                    {
                        "vendor": "antigravity",
                        "kind": "exhaustion",
                        "consumer": "saberops.workers.exhaustion.classify_antigravity",
                        "reason": "no exact signal",
                    }
                ],
            }
        )
    )
    manifest = load_manifest(path)
    assert manifest.fake_only == (
        FakeOnly(
            vendor="antigravity",
            kind="exhaustion",
            consumer="saberops.workers.exhaustion.classify_antigravity",
            reason="no exact signal",
        ),
    )
    assert manifest.checked_clis() == ()


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "reach me at owner@example.com",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
        "key sk-abcdefghijklmnopqrstuvwx",
        "org token ghp_abcdefghijklmnopqrstuvwxyz01",
        "hex 0123456789abcdef0123456789abcdef",
        "uuid 12345678-1234-1234-1234-123456789abc",
        "account org-abcdefghijklmnop",
        "session ses_abcdefghijklmnop",
        'api_key: "abcdefghijklmnop"',
    ],
)
def test_assert_redacted_rejects_identity_and_secrets(text: str) -> None:
    """Covers: HV-1 redaction rejection of emails, tokens, ids."""
    with pytest.raises(RedactionError):
        assert_redacted(text, user="")


def test_assert_redacted_accepts_help_text_and_preserves_words() -> None:
    """Covers: HV-1 redaction accepts ordinary CLI text."""
    sample = (
        "Resets Oct 9, 9am (Europe/Berlin)\n"
        "Created 22% used\n"
        "-c, --config <key=value>  Override ~/.codex/config.toml\n"
        "disk-full-read-access is a sandbox permission\n"
    )
    assert_redacted(sample)  # must not raise
    # A product word containing the username must not be flagged.
    assert_redacted("saberops console", user="saber")


def test_redact_replaces_but_keeps_numbers_and_labels() -> None:
    """Covers: HV-1 redaction placeholders keep parser-visible content."""
    assert redact("mail a@b.com", user="") == "mail <EMAIL>"
    assert redact("token sk-abcdefghijklmnopqrstuvwx", user="") == "token <TOKEN>"
    assert redact("/home/owner/projects", home="/home/owner", user="") == "<HOME>/projects"
    keep = "Resets Oct 9, 9am (Europe/Berlin)\nCreated 22% used"
    assert redact(keep, home="/home/owner", user="owner") == keep
    once = redact("a@b.com 0123456789abcdef0123456789abcdef", user="")
    assert redact(once, user="") == once


def test_redact_masks_owner_username_and_home() -> None:
    """Covers: HV-1 redaction of the owner's home path and username."""
    home = str(Path.home())
    user = getpass.getuser()
    masked = redact(f"cwd={home}/x user={user}", home=home, user=user)
    assert home not in masked and user not in masked
    assert "<HOME>" in masked and "<USER>" in masked
    assert_redacted(masked, home=home, user=user)


# ---------------------------------------------------------------------------
# Installed-version reader
# ---------------------------------------------------------------------------


def test_read_installed_version_missing_and_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: HV-1 installed-version reader (present and missing)."""
    assert read_installed_version("codex", which=lambda _name: None) == MISSING
    stub = _stub_binary(tmp_path, "codex")
    monkeypatch.setenv("HV1_ARGV_LOG", str(tmp_path / "argv.log"))
    assert read_installed_version("codex", which=lambda _name: str(stub)) == "codex 1.0"


# ---------------------------------------------------------------------------
# Drift detector and check command
# ---------------------------------------------------------------------------


def _fixture(cli: str, version: str, file: str = "x/y.txt") -> Fixture:
    return Fixture(
        vendor=cli,
        cli=cli,
        cli_version=version,
        captured_on="2026-10-16",
        kind="config_help",
        source="real-capture",
        redacted=True,
        file=file,
        consumer="saberops.workers.codex:CodexAdapter",
        expect={},
    )


def test_detect_drift_match_differ_and_missing() -> None:
    """Covers: HV-1 drift detector match/differ/missing."""
    manifest = Manifest(fixtures=(_fixture("codex", "codex 1.0"),), fake_only=())
    assert detect_drift(manifest, {"codex": "codex 1.0"}) == []
    drift = detect_drift(manifest, {"codex": "codex 2.0"})
    assert len(drift) == 1
    assert drift[0].vendor == "codex"
    assert drift[0].installed_version == "codex 2.0"
    assert drift[0].expected_versions == ("codex 1.0",)
    missing = detect_drift(manifest, {})
    assert missing[0].installed_version == MISSING


def test_detect_drift_skips_unknown_versions() -> None:
    """Covers: HV-1 drift detector ignores unversioned owner logs."""
    manifest = Manifest(
        fixtures=(_fixture("codex", UNKNOWN_VERSION),),
        fake_only=(),
    )
    assert detect_drift(manifest, {}) == []
    assert manifest.checked_clis() == ()


def _write_manifest(tmp_path: Path, version: str) -> Path:
    """Write a *valid* manifest and the fixture file it names.

    ``run_check`` validates the manifest first (HV-2), so the drift tests need
    a manifest whose fixture file exists and is redaction-clean.
    """
    fixture = tmp_path / "help" / "x" / "config_help.txt"
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text("$ codex --help (exit 0)\nstub help for codex\n", encoding="utf-8")
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "fixtures": [
                    {
                        "vendor": "codex",
                        "cli": "codex",
                        "cli_version": version,
                        "captured_on": "2026-10-16",
                        "kind": "config_help",
                        "source": "real-capture",
                        "redacted": True,
                        "file": "help/x/config_help.txt",
                        "consumer": "saberops.workers.codex:CodexAdapter",
                        "expect": {"flags": []},
                    }
                ],
                "fake_only": [],
            }
        )
    )
    return path


def test_check_exit_codes_for_match_and_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: HV-1 `check` exit codes on match and drift."""
    monkeypatch.setenv("HV1_ARGV_LOG", str(tmp_path / "argv.log"))
    stub = _stub_binary(tmp_path, "codex")  # prints "codex 1.0"
    which = lambda _name: str(stub)  # noqa: E731
    match = run_check(_write_manifest(tmp_path, "codex 1.0"), which=which, stream=_Null())
    assert match == 0
    drift = run_check(_write_manifest(tmp_path, "codex 0.9"), which=which, stream=_Null())
    assert drift == 1


def test_check_refuses_an_invalid_manifest_without_running_drift(
    tmp_path: Path,
) -> None:
    """Covers: HV-2 `check` validates the manifest before the drift run."""
    probes: list[str] = []

    def which(name: str) -> str | None:
        probes.append(name)
        return None

    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "fixtures": [
                    {
                        "vendor": "codex",
                        "cli": "codex",
                        "cli_version": "codex 1.0",
                        "captured_on": "2026-10-16",
                        "kind": "not-a-kind",
                        "source": "real-capture",
                        "redacted": True,
                        "file": "codex/x/config_help.txt",
                        "consumer": "saberops.workers.codex:CodexAdapter",
                        "expect": {"flags": []},
                    }
                ],
                "fake_only": [],
            }
        )
    )
    stream = io.StringIO()
    exit_code = run_check(path, which=which, stream=stream)
    assert exit_code == CHECK_INVALID_MANIFEST_EXIT
    assert exit_code != 0
    assert "INVALID manifest" in stream.getvalue()
    assert probes == [], "drift must not probe versions for an invalid manifest"


class _Null:
    def write(self, _text: str) -> int:  # pragma: no cover - trivial
        return 0


# ---------------------------------------------------------------------------
# Owner-run capture (against stubs only)
# ---------------------------------------------------------------------------


def _run_capture_against_stubs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[vcf.CaptureRecord], list[list[str]], Path]:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    for name in ("codex", "claude", "opencode"):
        _stub_binary(stub_dir, name)
    argv_log = tmp_path / "argv.log"
    monkeypatch.setenv("HV1_ARGV_LOG", str(argv_log))

    reader_calls: list[list[str]] = []

    def fake_reader(exe: str, provider: str) -> list[dict[str, Any]]:
        reader_calls.append(["reader", exe, provider])
        return [{"label": f"{provider} · primary", "remaining": 60.0}]

    out = tmp_path / "capture-out"
    records = capture(
        "all",
        out,
        which=lambda name: str(stub_dir / name) if (stub_dir / name).exists() else None,
        read_limits=fake_reader,
    )
    logged = [json.loads(line) for line in argv_log.read_text().splitlines()]
    return records, logged + reader_calls, out


def test_capture_runs_only_allowlisted_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: HV-1 capture allowlist (stub argv log)."""
    records, logged, out = _run_capture_against_stubs(tmp_path, monkeypatch)
    allow: set[tuple[str, ...]] = {("--version",)}
    for commands in HELP_COMMANDS.values():
        allow.update(commands)
    for argv in logged:
        if argv and argv[0] == "reader":
            continue
        assert tuple(argv) in allow, f"capture ran a non-allowlisted command: {argv}"
    assert all(record.status == "captured" for record in records)
    assert out.is_dir()


def test_capture_writes_raw_and_redacted_only_under_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: HV-1 capture writes only to --out (raw + redacted + log)."""
    before = sorted(p.name for p in vcf.FIXTURES_ROOT.iterdir())
    records, _logged, out = _run_capture_against_stubs(tmp_path, monkeypatch)
    after = sorted(p.name for p in vcf.FIXTURES_ROOT.iterdir())
    assert before == after  # nothing was written into the repository
    for record in records:
        assert Path(record.out_dir).resolve().is_relative_to(out.resolve())
    produced = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert any("/raw/version.txt" in name for name in produced)
    assert any("/redacted/config_help.txt" in name for name in produced)
    assert any("capture_log.txt" in name for name in produced)
    for path in out.rglob("redacted/*"):
        if path.is_file():
            assert_redacted(path.read_text())


def test_capture_refuses_a_repository_out_dir(tmp_path: Path) -> None:
    """Covers: HV-1 capture never writes into the repository."""
    with pytest.raises(ValueError, match="outside the repository"):
        capture("codex", vcf.REPO_ROOT / "capture-should-fail", read_limits=lambda *_: [])


def test_capture_missing_executable_is_reported(tmp_path: Path) -> None:
    """Covers: HV-1 capture records a missing CLI instead of failing."""
    records = capture(
        "codex",
        tmp_path / "out",
        which=lambda _name: None,
        read_limits=lambda *_: [],
    )
    assert records[0].status == MISSING
    assert not (tmp_path / "out" / "codex").exists()


def test_main_dispatches_capture_and_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: HV-1 module CLI wiring."""
    calls: list[tuple[str, str]] = []

    def fake_capture(vendor: str, out: str, **_kwargs: Any) -> list[vcf.CaptureRecord]:
        calls.append((vendor, out))
        return []

    monkeypatch.setattr(vcf, "capture", fake_capture)
    assert main(["capture", "--vendor", "codex", "--out", str(tmp_path)]) == 0
    assert calls == [("codex", str(tmp_path))]


def test_usage_providers_and_help_commands_are_declared() -> None:
    """Covers: HV-1 capture mapping matches the readers' provider names."""
    assert vcf.USAGE_PROVIDER == {"codex": "codex", "claude": "anthropic", "opencode": "opencode"}
    assert set(vcf.HELP_COMMANDS) == set(vcf.VENDOR_CLI)


# ---------------------------------------------------------------------------
# Server API shape pin
# ---------------------------------------------------------------------------


def test_server_api_drift_reports_missing_required_and_forbidden_routes() -> None:
    """Covers: the route pin that makes server-surface drift visible."""
    problems = vcf.server_api_drift(
        {"paths": {"/api/info": {}}},
        {"paths": {"/api/info": {}, "/global/health": {}}},
        required_paths=["/api/info", "/api/session"],
        forbidden_paths=["/global/health"],
    )
    assert any("/api/session" in problem for problem in problems)
    assert any("/global/health" in problem for problem in problems)
    assert not vcf.server_api_drift(
        {"paths": {"/api/info": {}}}, {"paths": {"/api/info": {}}}, required_paths=["/api/info"]
    )


def _write_server_manifest(tmp_path: Path) -> Path:
    (tmp_path / "fixtures" / "opencode").mkdir(parents=True)
    (tmp_path / "fixtures" / "opencode" / "openapi.json").write_text(
        json.dumps({"paths": {"/api/info": {"get": "server.info"}, "/api/session": {}}})
    )
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "fixtures": [
                    {
                        "vendor": "opencode",
                        "cli": "opencode",
                        "cli_version": "opencode 1.0",
                        "captured_on": "2026-11-20",
                        "kind": "server_openapi",
                        "source": "real-capture",
                        "redacted": True,
                        "file": "fixtures/opencode/openapi.json",
                        "consumer": "saberops.vendor_cli_fixtures:server_api_drift",
                        "expect": {"required_paths": ["/api/info", "/api/session"]},
                    }
                ],
                "fake_only": [],
            }
        )
    )
    return path


def test_check_pins_the_server_api_shape_and_fails_on_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: `check` fails when the installed server drops a pinned route."""
    monkeypatch.setenv("HV1_ARGV_LOG", str(tmp_path / "argv.log"))
    stub = _stub_binary(tmp_path, "opencode")
    which = lambda _name: str(stub)  # noqa: E731
    manifest = _write_server_manifest(tmp_path)

    def matching(_executable: str) -> dict[str, Any]:
        return {"paths": {"/api/info": {}, "/api/session": {}}}

    out = io.StringIO()
    assert (
        run_check(manifest, which=which, stream=out, fetch_openapi=matching) == 0
    )
    assert "SERVER-API OK opencode" in out.getvalue()

    def drifted(_executable: str) -> dict[str, Any]:
        return {"paths": {"/api/info": {}, "/global/health": {}}}

    out = io.StringIO()
    assert run_check(manifest, which=which, stream=out, fetch_openapi=drifted) == 1
    text = out.getvalue()
    assert "SERVER-API DRIFT opencode" in text
    assert "/api/session" in text

    out = io.StringIO()
    assert (
        run_check(manifest, which=which, stream=out, probe_server_api=False) == 0
    )
    assert "SERVER-API" not in out.getvalue()


# ---------------------------------------------------------------------------
# --- folded from tests/test_f18_vendor_self_healing.py (F18) ---
# ---------------------------------------------------------------------------

OLD_VERSION = "codex-cli 1.0.0"


NEW_VERSION = "codex-cli 1.1.0"


FLAGS = ["--format", "exec", "--model"]


def _f18_fixture(
    cli: str = "codex",
    *,
    version: str = OLD_VERSION,
    vendor: str | None = None,
    flags: Sequence[str] = FLAGS,
) -> Fixture:
    return Fixture(
        vendor=vendor or cli,
        cli=cli,
        cli_version=version,
        captured_on="2026-11-19",
        kind="config_help",
        source="real-capture",
        redacted=True,
        file=f"{cli}/x/config_help.txt",
        consumer=f"saberops.workers.{cli}",
        expect={"flags": list(flags)},
    )


def _manifest(*fixtures: Fixture) -> Manifest:
    return Manifest(
        fixtures=fixtures or (_f18_fixture(),),
        fake_only=(),
    )


def _help_run(fail: bool = False, text: str | None = None) -> Any:
    def run(command: Sequence[str], _timeout: float) -> tuple[int, str, str]:
        if fail:
            return 1, "", "boom"
        return 0, text if text is not None else "Usage: codex exec --format --model\n", ""

    return run


def _passing_smoke(calls: list[tuple[str, str | None]]) -> vendor_health.SmokeRunner:
    def smoke(vendor: str, model: str | None) -> vendor_health.SmokeResult:
        calls.append((vendor, model))
        return vendor_health.SmokeResult(
            passed=True,
            detail="exit=0 status=success usage_rows=1 known_rows=1",
            provider="codex",
            model=model or "gpt-5.6-terra",
            usage_rows=1,
        )

    return smoke


def _failing_smoke(calls: list[tuple[str, str | None]]) -> vendor_health.SmokeRunner:
    def smoke(vendor: str, model: str | None) -> vendor_health.SmokeResult:
        calls.append((vendor, model))
        return vendor_health.SmokeResult(
            passed=False,
            detail="exit=1 status=failed usage_rows=0 known_rows=0",
            provider="codex",
            model=model or "gpt-5.6-terra",
        )

    return smoke


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Database]:
    for name in ("state", "config", "cache", "data", "home"):
        (tmp_path / name).mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    yield Database(tmp_path / "owner.db")


@pytest.fixture()
def engine_repo(tmp_path: Path) -> Path:
    import subprocess

    repo = tmp_path / "engine"
    repo.mkdir()
    env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@localhost",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@localhost",
        "PATH": "/usr/bin:/bin",
    }
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True, env=env)
    (repo / "README.md").write_text("engine\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "engine"], cwd=repo, check=True, env=env)
    return repo


def _script(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    *,
    installed: str,
    help_run: Any = None,
    smoke: vendor_health.SmokeRunner | None = None,
    work_allowed: bool = True,
    manifest: Manifest | None = None,
) -> list[tuple[str, str, str]]:
    notices: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "saberops.vendor_health.notify_once",
        lambda _ledger, key, title, body: notices.append((key, title, body)),
    )
    assert not vendor_health.detect_changes(
        db,
        manifest=manifest or _manifest(),
        installed={"codex": OLD_VERSION},
        now=datetime(2026, 11, 19, 12, 0, tzinfo=UTC),
    )
    changes = vendor_health.detect_changes(
        db,
        manifest=manifest or _manifest(),
        installed={"codex": installed},
        now=datetime(2026, 11, 19, 12, 5, tzinfo=UTC),
    )
    assert [change.vendor for change in changes] == ["codex"]
    vendor_health.run_checks(
        db,
        vendors=("codex",),
        manifest=manifest or _manifest(),
        which=lambda _cli: "/usr/bin/codex",
        help_run=help_run if help_run is not None else _help_run(),
        smoke=smoke,
        work_allowed=lambda: work_allowed,
        now=datetime(2026, 11, 19, 12, 6, tzinfo=UTC),
    )
    return notices


# ---------------------------------------------------------------------------
# Detection and containment
# ---------------------------------------------------------------------------


def test_first_pass_seeds_the_manifest_version_without_parking(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "saberops.vendor_health.notify_once", lambda *args, **kwargs: None
    )
    changes = vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": OLD_VERSION}
    )
    assert changes == []
    health = vendor_health.load_health(db)["codex"]
    assert health.state is vendor_health.VendorState.VERIFIED
    assert health.verified_version == OLD_VERSION
    assert vendor_health.blocked_providers(db) == {}


def test_a_version_change_marks_the_vendor_unverified_and_parks_it(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    notices = _script(db, monkeypatch, installed=NEW_VERSION, work_allowed=False)
    health = vendor_health.load_health(db)["codex"]
    assert health.state is vendor_health.VendorState.UNVERIFIED
    assert health.installed_version == NEW_VERSION
    assert health.verified_version == OLD_VERSION
    assert "unverified" in vendor_health.blocked_providers(db)["codex"]
    assert vendor_health.blocked_providers(db) == {
        "codex": f"codex {NEW_VERSION} is unverified: {health.reason}"
    }
    unverified = [notice for notice in notices if "parked" in notice[1].lower()]
    assert len(unverified) == 1
    assert NEW_VERSION in unverified[0][2]


def test_unchanged_interface_is_reverified_and_routing_resumes(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str | None]] = []
    notices = _script(db, monkeypatch, installed=NEW_VERSION, smoke=_passing_smoke(calls))
    health = vendor_health.load_health(db)["codex"]
    assert health.state is vendor_health.VendorState.VERIFIED
    assert health.verified_version == NEW_VERSION
    assert health.smoke_version == NEW_VERSION
    assert health.repair_job_id is None
    assert vendor_health.blocked_providers(db) == {}
    assert len(calls) == 1
    healed = [notice for notice in notices if "resumed" in notice[1].lower()]
    assert len(healed) == 1
    # The next interface change is compared with the *new* verified version.
    changes = vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": NEW_VERSION}
    )
    assert changes == []


def test_removed_flag_parks_the_vendor_and_files_exactly_one_repair_job(
    db: Database, monkeypatch: pytest.MonkeyPatch, engine_repo: Path
) -> None:
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        "saberops.vendor_health.notify_once", lambda *args, **kwargs: None
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": OLD_VERSION}
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": NEW_VERSION}
    )
    first = vendor_health.run_checks(
        db,
        vendors=("codex",),
        manifest=_manifest(),
        which=lambda _cli: "/usr/bin/codex",
        help_run=_help_run(text="Usage: codex exec --model\n"),
        smoke=_passing_smoke(calls),
        engine_repo=engine_repo,
        work_allowed=lambda: True,
    )
    assert first[0].state is vendor_health.VendorState.FAILED
    assert first[0].repair_job_id
    assert calls == []  # the smoke never runs after a failed interface check
    health = vendor_health.load_health(db)["codex"]
    assert health.state is vendor_health.VendorState.FAILED
    assert health.detail["missing_flags"] == ["--format"]
    assert vendor_health.blocked_providers(db)["codex"].startswith("codex")

    from saberops.jobs import store
    from saberops.jobs.service import get_job

    jobs = store.list_jobs_tolerant(db, limit=1000)[0]
    repair = [job for job in jobs if job.job_id == first[0].repair_job_id]
    assert len(repair) == 1
    job = get_job(db, repair[0].job_id)
    assert job is not None
    assert str(engine_repo) == job.repo
    assert "--format" in job.goal
    assert NEW_VERSION in job.goal
    assert "requires the owner" in job.goal or "owner accepts" in job.goal
    assert job.requirements.model_family_exclude == ("codex",)
    assert vendor_health.is_repair_job(db, job.job_id)

    # A repeated check never files a second job for the same version.
    second = vendor_health.run_checks(
        db,
        vendors=("codex",),
        manifest=_manifest(),
        which=lambda _cli: "/usr/bin/codex",
        help_run=_help_run(text="Usage: codex exec --model\n"),
        smoke=_passing_smoke(calls),
        engine_repo=engine_repo,
        work_allowed=lambda: True,
    )
    assert second[0].repair_job_id == first[0].repair_job_id
    jobs = store.list_jobs_tolerant(db, limit=1000)[0]
    assert len([item for item in jobs if item.job_id == first[0].repair_job_id]) == 1
    assert len(jobs) == 1


def test_unreadable_help_never_files_a_repair_job(
    db: Database, monkeypatch: pytest.MonkeyPatch, engine_repo: Path
) -> None:
    monkeypatch.setattr(
        "saberops.vendor_health.notify_once", lambda *args, **kwargs: None
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": OLD_VERSION}
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": NEW_VERSION}
    )
    result = vendor_health.run_checks(
        db,
        vendors=("codex",),
        manifest=_manifest(),
        which=lambda _cli: "/usr/bin/codex",
        help_run=_help_run(fail=True),
        engine_repo=engine_repo,
    )
    # An unreadable help capture is never evidence of a removed flag.
    assert result[0].state is vendor_health.VendorState.UNVERIFIED
    assert result[0].repair_job_id is None
    from saberops.jobs import store

    assert store.list_jobs_tolerant(db, limit=100)[0] == []


def test_smoke_runs_once_per_version(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str | None]] = []
    _script(db, monkeypatch, installed=NEW_VERSION, smoke=_passing_smoke(calls))
    for _ in range(3):
        vendor_health.detect_changes(
            db, manifest=_manifest(), installed={"codex": NEW_VERSION}
        )
        vendor_health.run_checks(
            db,
            vendors=("codex",),
            manifest=_manifest(),
            which=lambda _cli: "/usr/bin/codex",
            help_run=_help_run(),
            smoke=_passing_smoke(calls),
        )
    assert len(calls) == 1


def test_smoke_is_off_when_the_owner_turns_it_off(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str | None]] = []
    vendor_health.set_smoke_enabled(db, False)
    assert vendor_health.smoke_enabled(db) is False
    _script(
        db,
        monkeypatch,
        installed=NEW_VERSION,
        smoke=_failing_smoke(calls),
        work_allowed=False,
    )
    health = vendor_health.load_health(db)["codex"]
    assert health.state is vendor_health.VendorState.VERIFIED
    assert calls == []
    assert health.detail["smoke"] == "disabled"


def test_a_failing_smoke_parks_the_vendor_and_files_the_evidence(
    db: Database, monkeypatch: pytest.MonkeyPatch, engine_repo: Path
) -> None:
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        "saberops.vendor_health.notify_once", lambda *args, **kwargs: None
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": OLD_VERSION}
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": NEW_VERSION}
    )
    result = vendor_health.run_checks(
        db,
        vendors=("codex",),
        manifest=_manifest(),
        which=lambda _cli: "/usr/bin/codex",
        help_run=_help_run(),
        smoke=_failing_smoke(calls),
        engine_repo=engine_repo,
    )
    assert result[0].state is vendor_health.VendorState.FAILED
    health = vendor_health.load_health(db)["codex"]
    assert health.state is vendor_health.VendorState.FAILED
    assert "smoke prompt failed" in health.reason
    assert health.detail["smoke"]["passed"] is False
    assert len(calls) == 1

    from saberops.jobs.service import get_job

    job = get_job(db, health.repair_job_id or "")
    assert job is not None
    assert "usage_rows=0" in job.goal


def test_gate_closed_defers_the_smoke_until_the_gate_opens(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str | None]] = []
    _script(
        db,
        monkeypatch,
        installed=NEW_VERSION,
        smoke=_passing_smoke(calls),
        work_allowed=False,
    )
    health = vendor_health.load_health(db)["codex"]
    assert health.state is vendor_health.VendorState.UNVERIFIED
    assert "work gate" in health.reason
    assert calls == []
    result = vendor_health.run_checks(
        db,
        vendors=("codex",),
        manifest=_manifest(),
        which=lambda _cli: "/usr/bin/codex",
        help_run=_help_run(),
        smoke=_passing_smoke(calls),
        work_allowed=lambda: True,
    )
    assert result[0].state is vendor_health.VendorState.VERIFIED
    assert len(calls) == 1


def test_pin_mismatch_warns_instead_of_adapting(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str | None]] = []
    notices: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "saberops.vendor_health.notify_once",
        lambda _ledger, key, title, body: notices.append((key, title, body)),
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": OLD_VERSION}
    )
    vendor_health.set_pin(db, "codex", OLD_VERSION)
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": NEW_VERSION}
    )
    result = vendor_health.run_checks(
        db,
        vendors=("codex",),
        manifest=_manifest(),
        which=lambda _cli: "/usr/bin/codex",
        help_run=_help_run(),
        smoke=_passing_smoke(calls),
    )
    assert result[0].state is vendor_health.VendorState.PINNED_MISMATCH
    assert calls == []
    assert vendor_health.blocked_providers(db)["codex"].startswith("codex")
    assert any("pinned version changed" in notice[1].lower() for notice in notices)
    assert vendor_health.load_health(db)["codex"].state is (
        vendor_health.VendorState.PINNED_MISMATCH
    )


# ---------------------------------------------------------------------------
# Containment in the pacing scheduler
# ---------------------------------------------------------------------------


def _routes() -> RoutingSnapshot:
    return RoutingSnapshot(
        schema_version=3,
        source="test",
        source_path=None,
        content_hash="test",
        role_chains=(
            (
                "BUILD",
                (
                    (WorkerCandidate("codex", "gpt-5.6-terra"),),
                    (WorkerCandidate("opencode", "opencode-go/deepseek-v4-flash"),),
                ),
            ),
        ),
    )


def _policy() -> ControlPlanePolicy:
    from datetime import timedelta

    today = (datetime(2026, 11, 19, tzinfo=UTC).date() - timedelta(days=5)).isoformat()
    return ControlPlanePolicy(
        provider_policies={
            name: ProviderPolicy(name, ProviderPolicyState.ALLOWED)
            for name in ("codex", "opencode", "anthropic")
        },
        quota_pools={},
        content_hash="test-policy",
        plans=PlanSet(
            accounts={},
            pool_plans={
                "chatgpt-plus": PoolPlan(
                    pool_id="chatgpt-plus",
                    members=(PoolMember(route="codex", multiplier=1.0),),
                    windows=(Window(id="5h", duration_min=300),),
                    mode="STRICT",
                    red_line_pct=10.0,
                    overage_possible=False,
                ),
                "opencode-go": PoolPlan(
                    pool_id="opencode-go",
                    members=(PoolMember(route="opencode", multiplier=1.0),),
                    windows=(Window(id="5h", duration_min=300),),
                    mode="STRICT",
                    red_line_pct=10.0,
                    overage_possible=False,
                ),
            },
            postures={
                "codex": PostureRecord(
                    "codex", "A", ttl_days=30, verified_on=today
                ),
                "opencode": PostureRecord(
                    "opencode", "A", ttl_days=30, verified_on=today
                ),
            },
        ),
    )


def _quota() -> list[QuotaState]:
    from datetime import timedelta

    reset = (datetime(2026, 11, 19, 12, 0, tzinfo=UTC) + timedelta(hours=3)).isoformat()
    return [
        QuotaState(
            provider="codex",
            pool="chatgpt-plus",
            remaining_percent=80.0,
            reset_at=reset,
            routing_state=RoutingState.NORMAL,
            updated_at=datetime(2026, 11, 19, 11, 0, tzinfo=UTC).isoformat(),
        ),
        QuotaState(
            provider="opencode",
            pool="opencode-go",
            remaining_percent=80.0,
            reset_at=reset,
            routing_state=RoutingState.NORMAL,
            updated_at=datetime(2026, 11, 19, 11, 0, tzinfo=UTC).isoformat(),
        ),
    ]


def _job(job_id: str = "job_1") -> Any:
    from saberops.jobs.models import Job, JobState, Priority, WaitingReason

    return Job(
        job_id=job_id,
        idempotency_key=None,
        caller_id="test",
        repo="/repo",
        base_ref="main",
        base_sha="abc1234",
        goal="work",
        acceptance=None,
        requirements=JobRequirements(role=JobRole.BUILD),
        priority=Priority.NORMAL,
        deadline=None,
        not_before=None,
        state=JobState.QUEUED,
        waiting_reason=WaitingReason.NEW,
        failure_reason=None,
        eta=None,
        eta_confidence=None,
        current_run_id=None,
        run_ids=(),
        created_at="2026-11-19T10:00:00+00:00",
        updated_at="2026-11-19T10:00:00+00:00",
        request_digest="digest",
    )


def test_schedule_routes_work_to_the_other_vendor_when_one_is_parked() -> None:
    decisions = schedule(
        now=datetime(2026, 11, 19, 12, 0, tzinfo=UTC),
        queued=[_job()],
        routing_snapshot=_routes(),
        policy=_policy(),
        quota_states=_quota(),
        blocked_providers={"codex": "codex 1.1.0 is unverified: version changed"},
    )
    dispatch = [item for item in decisions if isinstance(item, DispatchDecision)]
    assert len(dispatch) == 1
    assert dispatch[0].candidate.provider == "opencode"


def test_schedule_waits_and_names_the_vendor_when_every_route_is_parked() -> None:
    decisions = schedule(
        now=datetime(2026, 11, 19, 12, 0, tzinfo=UTC),
        queued=[_job()],
        routing_snapshot=_routes(),
        policy=_policy(),
        quota_states=_quota(),
        blocked_providers={
            "codex": "codex 1.1.0 is unverified: version changed",
            "opencode": "opencode x is unverified: version changed",
        },
    )
    waits = [item for item in decisions if isinstance(item, WaitDecision)]
    assert len(waits) == 1
    wait = waits[0]
    assert isinstance(wait, WaitDecision)
    assert wait.details["diagnostic"] == "VENDOR_CLI_UNVERIFIED"
    assert set(wait.details["vendor_unverified"]) == {"codex", "opencode"}


def test_scheduler_tick_reports_and_respects_a_parked_vendor(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tick reads durable health and never dispatches to a parked provider."""
    from saberops.capacity import loop as loop_module

    captured: dict[str, object] = {}

    def fake_schedule(**kwargs: object) -> list[object]:
        captured.update(kwargs)
        return []

    monkeypatch.setattr(loop_module, "schedule", fake_schedule)
    monkeypatch.setattr(loop_module, "deliver_pending", lambda _db: None, raising=False)
    vendor_health.save_health(
        db,
        vendor_health.VendorHealth(
            vendor="codex",
            cli="codex",
            installed_version=NEW_VERSION,
            verified_version=OLD_VERSION,
            state=vendor_health.VendorState.UNVERIFIED,
            reason="version changed",
        ),
    )
    # `maybe_check` is disabled in tests; the durable verdict alone must apply.
    from saberops.capacity.loop import acquire_lease, scheduler_tick

    lease = acquire_lease(db, "test_holder", ttl_seconds=30.0)
    assert lease is not None
    result = scheduler_tick(db, lease, now=datetime(2026, 11, 19, 12, 0, tzinfo=UTC))
    assert result.ran is True
    assert result.vendor_unverified == ("codex",)
    assert captured["blocked_providers"] == {
        "codex": "codex codex-cli 1.1.0 is unverified: version changed"
    }


def test_maybe_check_spawns_one_detached_check_per_change(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SABEROPS_VENDOR_CHECKS", raising=False)
    monkeypatch.setattr(
        "saberops.vendor_health.notify_once", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "saberops.vendor_health.read_installed_version",
        lambda cli, which=None: NEW_VERSION,
    )
    spawns: list[int] = []

    def spawn(_db: object) -> bool:
        spawns.append(1)
        return True

    changes = vendor_health.maybe_check(db, background=True, spawn=spawn)
    assert "codex" in {change.vendor for change in changes}
    vendor_health.maybe_check(db, background=True, spawn=spawn)
    assert len(spawns) == 1


# ---------------------------------------------------------------------------
# The smoke prompt through the fake worker CLI (no real vendor)
# ---------------------------------------------------------------------------


def test_smoke_prompt_runs_through_the_adapter_in_a_throwaway_repository(
    tmp_path: Path,
) -> None:
    """One fake-worker prompt: the adapter parses usage and exit, nothing else."""
    from saberops.workers.codex import CodexAdapter

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "codex"
    shim.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': "
        "{'input_tokens': 12, 'output_tokens': 2, 'total_tokens': 14}}))\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    result = vendor_health.run_smoke_prompt(
        "codex",
        "gpt-5.6-terra",
        worktree_root=tmp_path / "smoke",
        timeout_seconds=30.0,
        adapter=CodexAdapter(codex_bin=str(shim)),
    )
    assert result.passed is True
    assert result.usage_rows == 1
    assert "exit=0" in result.detail


def test_smoke_prompt_fails_closed_when_the_output_shape_is_gone(
    tmp_path: Path,
) -> None:
    from saberops.workers.codex import CodexAdapter

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "codex"
    shim.write_text(
        "#!/usr/bin/env python3\n"
        "print('this is not the json stream the adapter parses')\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    result = vendor_health.run_smoke_prompt(
        "codex",
        "gpt-5.6-terra",
        worktree_root=tmp_path / "smoke",
        timeout_seconds=30.0,
        adapter=CodexAdapter(codex_bin=str(shim)),
    )
    assert result.passed is False


def test_a_failed_smoke_is_not_resent_and_the_next_check_can_heal(
    db: Database, monkeypatch: pytest.MonkeyPatch, engine_repo: Path
) -> None:
    """At most one smoke per installed version, including a failed one."""
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        "saberops.vendor_health.notify_once", lambda *args, **kwargs: None
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": OLD_VERSION}
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": NEW_VERSION}
    )
    first = vendor_health.run_checks(
        db,
        vendors=("codex",),
        manifest=_manifest(),
        which=lambda _cli: "/usr/bin/codex",
        help_run=_help_run(),
        smoke=_failing_smoke(calls),
        engine_repo=engine_repo,
    )
    assert first[0].state is vendor_health.VendorState.FAILED
    assert len(calls) == 1
    # The accepted repair updates the engine; the next check re-verifies the
    # interface without spending a second prompt for the same version.
    second = vendor_health.run_checks(
        db,
        vendors=("codex",),
        manifest=_manifest(),
        which=lambda _cli: "/usr/bin/codex",
        help_run=_help_run(),
        smoke=_passing_smoke(calls),
        engine_repo=engine_repo,
    )
    assert second[0].state is vendor_health.VendorState.VERIFIED
    assert second[0].repair_job_id is None
    assert len(calls) == 1
    assert vendor_health.blocked_providers(db) == {}


def test_cli_surface_is_wired(
    db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json as _json

    from saberops.cli import main

    monkeypatch.setattr(
        "saberops.vendor_health.notify_once", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        vendor_health,
        "read_installed_version",
        lambda cli, which=None: OLD_VERSION if cli == "codex" else "missing",
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": OLD_VERSION}
    )
    assert main(["vendor", "status", "--db", str(db.db_path), "--json"]) == 0
    payload = _json.loads(capsys.readouterr().out)
    assert payload["vendors"]["codex"]["state"] == "verified"
    assert payload["smoke_enabled"] is True

    assert main(["vendor", "smoke", "off", "--db", str(db.db_path)]) == 0
    assert vendor_health.smoke_enabled(db) is False
    assert main(
        ["vendor", "pin", "codex", "codex-cli 1.0.0", "--db", str(db.db_path)]
    ) == 0
    assert vendor_health.pinned_version(db, "codex") == "codex-cli 1.0.0"
    assert main(["vendor", "unpin", "codex", "--db", str(db.db_path)]) == 0
    assert vendor_health.pinned_version(db, "codex") is None
    assert main(["vendor", "status", "--db", str(db.db_path)]) == 0
    assert "codex" in capsys.readouterr().out


def test_a_vendor_with_no_routed_plan_model_heals_on_the_interface_check(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "saberops.vendor_health.notify_once", lambda *args, **kwargs: None
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": OLD_VERSION}
    )
    vendor_health.detect_changes(
        db, manifest=_manifest(), installed={"codex": NEW_VERSION}
    )

    def skipped(_vendor: str, _model: str | None) -> vendor_health.SmokeResult:
        return vendor_health.SmokeResult(
            passed=True, skipped=True, detail="no plan model is routed"
        )

    result = vendor_health.run_checks(
        db,
        vendors=("codex",),
        manifest=_manifest(),
        which=lambda _cli: "/usr/bin/codex",
        help_run=_help_run(),
        smoke=skipped,
    )
    assert result[0].state is vendor_health.VendorState.VERIFIED
    assert vendor_health.blocked_providers(db) == {}


def test_status_renders_each_vendor_and_the_smoke_setting(db: Database) -> None:
    vendor_health.detect_changes(db, manifest=_manifest(), installed={"codex": OLD_VERSION})
    text = vendor_health.render_status(db)
    assert "codex" in text
    assert "verified" in text
    vendor_health.set_smoke_enabled(db, False)
    assert "automatic smoke prompt: off" in vendor_health.render_status(db)


def test_store_is_readable_across_processes(db: Database, tmp_path: Path) -> None:
    """The verdict lives in the owner DB, not in process memory."""
    vendor_health.detect_changes(db, manifest=_manifest(), installed={"codex": OLD_VERSION})
    with sqlite3.connect(str(db.db_path)) as conn:
        row = conn.execute(
            "SELECT state FROM vendor_cli_health WHERE vendor = 'codex'"
        ).fetchone()
    assert row is not None and row[0] == "verified"


# ---------------------------------------------------------------------------
# --- folded from tests/test_f5_vendor_cli_update_guard.py (F5) ---
# ---------------------------------------------------------------------------

CODEX_FIXTURE_VERSION = "codex-cli 1.0.0"


CODEX_NEW_VERSION = "codex-cli 1.1.0"


def _f5_fixture(cli: str = "codex", version: str = CODEX_FIXTURE_VERSION) -> Fixture:
    return Fixture(
        vendor=cli,
        cli=cli,
        cli_version=version,
        captured_on="2026-11-19",
        kind="config_help",
        source="real-capture",
        redacted=True,
        file=f"{cli}/x/config_help.txt",
        consumer="saberops.workers.codex:CodexAdapter",
        expect={"flags": ["--model", "--format", "exec"]},
    )


def _f5_manifest(*fixtures: Fixture) -> Manifest:
    return Manifest(fixtures=fixtures or (_f5_fixture(),), fake_only=())


def _recording_run(
    outputs: dict[tuple[str, ...], tuple[int, str, str]]
) -> tuple[vcf.RunFn, list[tuple[str, ...]]]:
    calls: list[tuple[str, ...]] = []

    def run(command: Sequence[str], _timeout: float) -> tuple[int, str, str]:
        calls.append(tuple(command[1:]))
        return outputs.get(tuple(command[1:]), (0, "help text", ""))

    return run, calls


# ---------------------------------------------------------------------------
# check_version_support
# ---------------------------------------------------------------------------


def test_version_change_with_documented_flags_is_supported() -> None:
    """Covers: F5 a real version change that keeps pinned flags is SUPPORTED."""
    outputs = dict.fromkeys(
        HELP_COMMANDS["codex"], (0, "codex help --model --format exec\n", "")
    )
    run, calls = _recording_run(outputs)
    check = check_version_support(
        _f5_manifest(), "codex", CODEX_NEW_VERSION, which=lambda _cli: "/usr/bin/codex", run=run
    )
    assert check.state is VersionSupport.SUPPORTED
    assert check.missing == ()
    assert check.commands == tuple(" ".join(item) for item in HELP_COMMANDS["codex"])
    assert set(calls) == set(HELP_COMMANDS["codex"]), "only allowlisted help may run"


def test_version_change_missing_pinned_flag_is_unsupported() -> None:
    """Covers: F5 a complete help capture without a pinned flag is UNSUPPORTED."""
    outputs = dict.fromkeys(HELP_COMMANDS["codex"], (0, "codex help --format exec\n", ""))
    run, _calls = _recording_run(outputs)
    check = check_version_support(
        _f5_manifest(), "codex", CODEX_NEW_VERSION, which=lambda _cli: "/usr/bin/codex", run=run
    )
    assert check.state is VersionSupport.UNSUPPORTED
    assert check.missing == ("--model",)
    assert "absent" in check.detail


def test_incomplete_help_capture_is_unverified_never_unsupported() -> None:
    """Covers: F5 a failed help probe never becomes an unsupported guess."""
    failed = HELP_COMMANDS["codex"][1]

    def run(command: Sequence[str], _timeout: float) -> tuple[int, str, str]:
        if tuple(command[1:]) == failed:
            return 1, "", "boom"
        return 0, "codex help --model --format exec\n", ""

    check = check_version_support(
        _f5_manifest(), "codex", CODEX_NEW_VERSION, which=lambda _cli: "/usr/bin/codex", run=run
    )
    assert check.state is VersionSupport.UNVERIFIED
    assert check.missing == ()
    assert "help capture failed" in check.detail


def test_probe_exception_is_unverified() -> None:
    """Covers: F5 a probe exception is UNVERIFIED, not UNSUPPORTED."""

    def run(_command: Sequence[str], _timeout: float) -> tuple[int, str, str]:
        raise OSError("cannot execute")

    check = check_version_support(
        _f5_manifest(), "codex", CODEX_NEW_VERSION, which=lambda _cli: "/usr/bin/codex", run=run
    )
    assert check.state is VersionSupport.UNVERIFIED
    assert "OSError" in check.detail


def test_matching_version_probes_nothing() -> None:
    """Covers: F5 no help runs when the fixtures already match the CLI."""

    def run(_command: Sequence[str], _timeout: float) -> tuple[int, str, str]:
        raise AssertionError("no help probe for a matching version")

    check = check_version_support(
        _f5_manifest(),
        "codex",
        CODEX_FIXTURE_VERSION,
        which=lambda _cli: "/usr/bin/codex",
        run=run,
    )
    assert check.state is VersionSupport.SUPPORTED
    assert check.commands == ()


def test_missing_cli_is_unverified() -> None:
    """Covers: F5 a missing CLI is UNVERIFIED."""
    check = check_version_support(
        _f5_manifest(), "codex", MISSING, which=lambda _cli: None, run=None
    )
    assert check.state is VersionSupport.UNVERIFIED
    assert "not installed" in check.detail


@pytest.mark.parametrize("reported", ["codex fake", "codex 0.0.0-fake", "0.0.0"])
def test_foreign_version_shape_is_never_probed(reported: str) -> None:
    """Covers: F5 a shim answering --version is not mistaken for an update."""
    probed: list[str] = []

    def which(_cli: str) -> str:
        probed.append("which")
        return "/tmp/fake-codex"

    def run(_command: Sequence[str], _timeout: float) -> tuple[int, str, str]:
        raise AssertionError("a foreign version shape must not be probed")

    check = check_version_support(_f5_manifest(), "codex", reported, which=which, run=run)
    assert check.state is VersionSupport.UNVERIFIED
    assert probed == []
    assert "help probe skipped" in check.detail


def test_pipe_truncating_help_still_reads_the_full_text(tmp_path: Path) -> None:
    """Covers: F5 a vendor that truncates piped --help is still read fully.

    Claude Code 2.1.328 emits only a pipe-buffer prefix of its ``--help`` text
    when stdout is a pipe.  The guard therefore captures into a regular file;
    a pipe would hide ``--model`` and wrongly report ``UNSUPPORTED``.
    """
    stub = tmp_path / "codex"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import os, stat, sys\n"
        "text = 'x' * 9000 + ' --model --format exec\\n'\n"
        "if stat.S_ISFIFO(os.fstat(1).st_mode):\n"
        "    sys.stdout.write(text[:8192])\n"
        "else:\n"
        "    sys.stdout.write(text)\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    check = check_version_support(
        _f5_manifest(), "codex", CODEX_NEW_VERSION, which=lambda _cli: str(stub)
    )
    assert check.state is VersionSupport.SUPPORTED
    assert check.missing == ()


# ---------------------------------------------------------------------------
# The `check` command reports the state for a fake CLI
# ---------------------------------------------------------------------------


def _f5_write_manifest(tmp_path: Path, version: str) -> Path:
    fixture = tmp_path / "codex" / "x" / "config_help.txt"
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text("$ codex --help (exit 0)\nstub help\n", encoding="utf-8")
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "fixtures": [
                    {
                        "vendor": "codex",
                        "cli": "codex",
                        "cli_version": version,
                        "captured_on": "2026-11-19",
                        "kind": "config_help",
                        "source": "real-capture",
                        "redacted": True,
                        "file": "codex/x/config_help.txt",
                        "consumer": "saberops.workers.codex:CodexAdapter",
                        "expect": {"flags": ["--model"]},
                    }
                ],
                "fake_only": [],
            }
        ),
        encoding="utf-8",
    )
    return path


def _stub_cli(directory: Path, version: str, help_text: str) -> Path:
    path = directory / "codex"
    path.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$F5_ARGV_LOG"\n'
        'if [ "$1" = "--version" ]; then\n'
        f'  echo "{version}"\n'
        "  exit 0\n"
        "fi\n"
        f'echo "{help_text}"\n',
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_fake_cli_with_new_version_triggers_the_check_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: F5 completion — a fake CLI reporting a new version shows the state."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    log = tmp_path / "argv.log"
    monkeypatch.setenv("F5_ARGV_LOG", str(log))
    stub = _stub_cli(stub_dir, "codex-cli 9.9.9", "codex stub help without the pinned flag")
    stream = io.StringIO()
    exit_code = run_check(
        _f5_write_manifest(tmp_path, CODEX_FIXTURE_VERSION),
        which=lambda _cli: str(stub),
        stream=stream,
    )
    output = stream.getvalue()
    assert exit_code == 1, "drift still reports exit 1"
    assert "DRIFT codex (codex)" in output
    assert "UNSUPPORTED codex (codex)" in output
    assert "--model" in output

    logged = [tuple(line.split()) for line in log.read_text().splitlines()]
    allow = {("--version",)} | set(HELP_COMMANDS["codex"])
    assert set(logged) <= allow, f"non-allowlisted command ran: {set(logged) - allow}"
    assert ("--version",) in logged
    assert ("--help",) in logged


def test_check_reports_unverified_when_the_version_shape_is_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers: F5 the check never probes a shim reporting a foreign version."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    log = tmp_path / "argv.log"
    monkeypatch.setenv("F5_ARGV_LOG", str(log))
    stub = _stub_cli(stub_dir, "codex 0.0.0-fake", "stub help")
    stream = io.StringIO()
    exit_code = run_check(
        _f5_write_manifest(tmp_path, "codex 1.0.0"),
        which=lambda _cli: str(stub),
        stream=stream,
    )
    output = stream.getvalue()
    assert exit_code == 1
    assert "UNVERIFIED codex (codex)" in output
    assert "UNSUPPORTED" not in output
    assert log.read_text().splitlines() == ["--version"]


# ---------------------------------------------------------------------------
# Preflight surfaces the state without blocking on a guess
# ---------------------------------------------------------------------------


def _manifest_with_version(version: str = CODEX_FIXTURE_VERSION) -> Manifest:
    return _f5_manifest(_f5_fixture(version=version))


def test_preflight_match_has_no_version_findings() -> None:
    """Covers: F5 preflight stays silent when fixtures match."""
    findings = preflight.vendor_cli_version_findings(
        "codex", "codex", CODEX_FIXTURE_VERSION, _manifest_with_version()
    )
    assert findings == []


def test_preflight_drift_with_unsupported_flags_is_a_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers: F5 preflight reports the clear unsupported-version state."""
    check = VersionCheck(
        cli="codex",
        vendor="codex",
        installed_version=CODEX_NEW_VERSION,
        fixture_versions=(CODEX_FIXTURE_VERSION,),
        state=VersionSupport.UNSUPPORTED,
        missing=("--model",),
        detail="recorded adapter flags are absent from --help",
    )
    monkeypatch.setattr(vcf, "check_version_support", lambda *a, **k: check)
    findings = preflight.vendor_cli_version_findings(
        "codex", "codex", CODEX_NEW_VERSION, _manifest_with_version()
    )
    assert findings[0].severity == "WARN"
    assert "differs from recorded fixtures" in findings[0].message
    assert findings[1].severity == "FAIL"
    assert "unsupported" in findings[1].message
    assert "--model" in findings[1].message


def test_preflight_drift_unverified_stays_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers: F5 preflight never escalates an unverifiable probe."""
    check = VersionCheck(
        cli="codex",
        vendor="codex",
        installed_version=CODEX_NEW_VERSION,
        fixture_versions=(CODEX_FIXTURE_VERSION,),
        state=VersionSupport.UNVERIFIED,
        detail="help capture failed: codex --help (exit 2)",
    )
    monkeypatch.setattr(vcf, "check_version_support", lambda *a, **k: check)
    findings = preflight.vendor_cli_version_findings(
        "codex", "codex", CODEX_NEW_VERSION, _manifest_with_version()
    )
    assert [finding.severity for finding in findings] == ["WARN", "WARN"]
    assert "not verified" in findings[1].message


def test_preflight_drift_with_supported_flags_is_a_guard_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers: F5 preflight reports that a drifted CLI still documents the flags."""
    check = VersionCheck(
        cli="codex",
        vendor="codex",
        installed_version=CODEX_NEW_VERSION,
        fixture_versions=(CODEX_FIXTURE_VERSION,),
        state=VersionSupport.SUPPORTED,
        detail="recorded adapter flags are still documented",
    )
    monkeypatch.setattr(vcf, "check_version_support", lambda *a, **k: check)
    findings = preflight.vendor_cli_version_findings(
        "codex", "codex", CODEX_NEW_VERSION, _manifest_with_version()
    )
    assert [finding.severity for finding in findings] == ["WARN", "OK"]
    assert "still documented" in findings[1].message


# ---------------------------------------------------------------------------
# The checked-in fixtures were refreshed from token-free captures
# ---------------------------------------------------------------------------


def test_committed_fixtures_are_refreshed_to_the_installed_versions() -> None:
    """Covers: F5 fixture refresh (2026-11-19 installed versions)."""
    manifest = load_manifest()
    recorded = {fixture.cli: fixture.cli_version for fixture in manifest.fixtures}
    assert recorded == {
        "codex": "codex-cli 0.170.0",
        "claude": "2.1.328 (Claude Code)",
        "opencode": "opencode v2.3.2",
    }
    for fixture in manifest.fixtures:
        # The v2.3 server-route fixture was added 2026-11-20 (ADR-0039).
        expected = "2026-11-20" if fixture.kind == "server_openapi" else "2026-11-19"
        assert fixture.captured_on == expected
        assert (vcf.FIXTURES_ROOT / fixture.file).is_file()
    assert detect_drift(manifest, recorded) == []
    assert UNKNOWN_VERSION not in recorded.values()


def test_no_stale_fixture_directory_survives_the_refresh() -> None:
    """Covers: F5 the pre-refresh fixture directories are gone."""
    stale_tokens = ("2.1.301", "0.162.1", "2.0.29")
    stale = sorted(
        path.relative_to(vcf.FIXTURES_ROOT).as_posix()
        for path in vcf.FIXTURES_ROOT.rglob("*")
        if path.is_file() and any(token in path.as_posix() for token in stale_tokens)
    )
    assert stale == []


def test_guard_helpers_are_part_of_the_module_surface() -> None:
    """Covers: F5 the version guard is available through the module surface."""
    assert "check_version_support" in vcf.__all__
    assert "VersionSupport" in vcf.__all__
    assert set(HELP_COMMANDS) == set(vcf.VENDOR_CLI)


# ---------------------------------------------------------------------------
# D6: an installed build has no ``tests/`` tree
# ---------------------------------------------------------------------------


def _fake_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_package_data: bool,
) -> Path:
    """Simulate a wheel layout: ``lib/python3.12/site-packages/saberops``.

    The module's own ``__file__`` decides where it looks, so pointing it at a
    directory with no repository ``tests/`` tree reproduces an installed build
    exactly.  The installed package never contains ``tests/``.
    """
    package = tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "saberops"
    package.mkdir(parents=True)
    (package / "vendor_cli_fixtures.py").write_text("", encoding="utf-8")
    if with_package_data:
        data = package / "fixtures" / "vendor_cli"
        data.mkdir(parents=True)
        (data / "manifest.json").write_text(
            json.dumps({"version": 1, "fixtures": [], "fake_only": []}), encoding="utf-8"
        )
    monkeypatch.setattr(vcf, "__file__", str(package / "vendor_cli_fixtures.py"))
    monkeypatch.delenv(vcf.FIXTURES_ENV, raising=False)
    return package


def test_installed_build_without_a_manifest_is_a_typed_unavailable_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D6: a wheel has no ``tests/fixtures``; that is typed, never a traceback."""
    _fake_install(tmp_path, monkeypatch, with_package_data=False)
    assert vcf.resolve_fixtures_root() is None
    with pytest.raises(vcf.ManifestUnavailable) as caught:
        vcf.load_manifest()
    assert "vendor CLI fixture manifest unavailable" in str(caught.value)
    # The typed error names what it searched, so a bug report is actionable.
    assert any("site-packages" in str(path) for path in caught.value.searched)
    with pytest.raises(vcf.ManifestUnavailable):
        vcf.run_check(stream=io.StringIO())


def test_manifest_resolves_from_shipped_package_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D6: a build that ships the captures finds them without a checkout."""
    package = _fake_install(tmp_path, monkeypatch, with_package_data=True)
    assert vcf.resolve_fixtures_root() == package / "fixtures" / "vendor_cli"
    assert vcf.load_manifest().fixtures == ()
    # The environment override wins over both defaults.
    override = tmp_path / "elsewhere"
    override.mkdir()
    (override / "manifest.json").write_text(
        json.dumps({"version": 1, "fixtures": [], "fake_only": [
            {"vendor": "codex", "kind": "usage_panel", "consumer": "c", "reason": "r"}
        ]}),
        encoding="utf-8",
    )
    monkeypatch.setenv(vcf.FIXTURES_ENV, str(override))
    assert vcf.resolve_fixtures_root() == override
    assert len(vcf.load_manifest().fake_only) == 1


def test_preflight_reports_a_missing_manifest_as_one_plain_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """D6: the owner sees one WARN with the remedy, never one traceback per tick."""
    _fake_install(tmp_path, monkeypatch, with_package_data=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    findings = preflight.collect_preflight(repo)
    warnings = [
        item for item in findings if item.message == "vendor CLI fixture manifest unavailable"
    ]
    assert len(warnings) == 1
    assert warnings[0].severity == "WARN"
    assert vcf.FIXTURES_ENV in warnings[0].remedy
