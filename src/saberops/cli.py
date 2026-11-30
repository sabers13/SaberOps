"""Command-line interface for SaberOps (`orch`)."""
# ruff: noqa: E501

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import tomllib
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from saberops.config import RunConfig, reconstruct_run_config
from saberops.db import Database, get_default_db_path
from saberops.dispatch import READINESS_AUTHORITY_UNAVAILABLE
from saberops.doctor import CHECK_STATUSES, DoctorFinding, detect_platform
from saberops.gate_runner import GateScratchPolicyError
from saberops.gate_status import gate_summary_label
from saberops.git import GitManager
from saberops.jobs.models import JobRole
from saberops.mode_switch import HOOK_SUPPORT
from saberops.model_access import ReadinessService
from saberops.models import (
    TERMINAL_RUN_STATUSES,
    AttemptStatus,
    GateScratchMode,
    Handoff,
    ProviderReadiness,
    QuotaState,
    RoutingState,
    RunStatus,
)
from saberops.observability.run_report import (
    build_run_report,
    canonical_report_json,
    is_terminal_report,
    render_monitor_frame,
    render_report_text,
)
from saberops.owner_mode import (
    ENFORCED_POLICY_FIELDS,
    OWNER_MODE_ORDER,
    HostAccessMode,
    OwnerMode,
    OwnerModeError,
    clear_owner_mode,
    load_owner_mode_settings,
    mode_view,
    parse_owner_mode,
    set_host_access,
    set_owner_mode,
)
from saberops.ownership import (
    OWNER_ENV_ID,
    Liveness,
    OwnershipError,
    ProcessIdentity,
    parse_owner_reservation,
)
from saberops.project import (
    ProjectIdentityError,
    ProjectRegistry,
    ProjectStateConflictError,
    RegisteredProject,
    owner_state_dir,
)
from saberops.project_scope.plan_store import PlanStore
from saberops.questions import (
    STANDING_RULE_THRESHOLD,
    AnswerAuthority,
    AskRole,
    DecisionClass,
    Escalation,
    OwnerQuestion,
    OwnerQuestionQueue,
    QuestionError,
    QuestionRequest,
    QuestionStatus,
    coerce_answer_authority,
    coerce_ask_role,
    question_view,
)
from saberops.routing_config import (
    RoutingConfigError,
    get_user_routing_path,
    init_user_config,
    load_effective_routing,
)
from saberops.run_creation import (
    RunCreationError,
    RunRequest,
    effective_policy_summary,
    resolve_effective_run_config,
)
from saberops.runtime import project_db_path_for_repo, run_store_path
from saberops.service import OrchestratorService
from saberops.storage_cleanup import (
    ArtifactClass,
    GcPolicyError,
    GcPreview,
    Inventory,
    apply_gc,
    build_inventory,
    database_audit_sink,
    default_gc_policy_path,
    load_gc_policy,
    preview_gc,
    retire_landed_worktrees,
)
from saberops.supervisor import RunSupervisor
from saberops.tooling.context_cli import CONTEXT_REFS as _CONTEXT_REFS
from saberops.tooling.context_cli import context_json, list_context_refs
from saberops.wake import subscribe_run
from saberops.workers.registry import AdapterRegistry

_BIN_ATTR: dict[str, str] = {
    "opencode": "opencode_bin",
    "codex": "codex_bin",
    "antigravity": "agy_bin",
}

_DOCTOR_PROVIDERS: tuple[str, ...] = ("opencode", "codex", "antigravity")

#: Runtime imports necessary to use SaberOps (from ``pyproject.toml``
#: ``dependencies``).  Missing entries are a genuine readiness failure.
_RUNTIME_MODULES: tuple[str, ...] = ("fastapi", "uvicorn", "jinja2", "multipart", "websockets")

#: Development-only imports relevant to a source checkout.  Never a
#: runtime readiness blocker for an installed package.
_DEV_MODULES: tuple[str, ...] = ("httpx", "pytest")

#: Development-only executables relevant to a source checkout.
_DEV_TOOLS: tuple[str, ...] = ("ruff", "mypy", "pytest")

_SPECIFIER_PATTERN = re.compile(r"^(>=|<=|==|!=|>|<|~=)\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?$")





def _resolve_cli_run_config(args: argparse.Namespace, repo: Path | str) -> RunConfig:
    """Resolve one frozen RunConfig through the shared project-settings authority.

    This is the CLI's only run-creation path: Web's ``POST /runs``
    calls the same :func:`resolve_effective_run_config` with the same
    precedence, so identical project settings plus equivalent run
    requests freeze identical policy.  Raises :class:`RunCreationError`
    (fail-closed, before any worker/model execution) when the project
    has no usable gate or the policy is invalid.
    """
    tier_raw = getattr(args, "tier", "auto")
    max_tier_raw = getattr(args, "max_tier", "T3")
    full = RunRequest(
        task=str(args.task),
        repo_path=repo,
        gate_command=getattr(args, "gate", None),
        training_allowed=getattr(args, "training_allowed", None),
        routing_mode="auto" if tier_raw == "auto" else "manual",
        manual_tier=None if tier_raw == "auto" else tier_raw,
        max_auto_tier=max_tier_raw,
        difficulty=getattr(args, "difficulty", None),
        provider_override=args.provider,
        model_override=args.model,
        reserve_override=args.reserve_override,
        required_capabilities=tuple(args.required_capabilities),
        max_attempts=args.max_attempts,
        worker_timeout=args.worker_timeout,
        gate_timeout=args.gate_timeout,
        review_disabled=bool(getattr(args, "no_review", False)),
        review_focus=getattr(args, "review_focus", None),
        review_timeout=args.review_timeout,
        publish_candidate=getattr(args, "publish_candidate", None),
    )
    config: RunConfig = resolve_effective_run_config(full)
    return config


def _warn_deprecated_routing_flags(args: argparse.Namespace) -> None:
    """Print one deprecation line per explicitly given routing flag."""
    if hasattr(args, "tier"):
        print(
            "[!] --tier is deprecated: "
            "--tier T1|T2 runs the build route without escalation, "
            "--tier T3 starts on the build route's strong_start setting.",
            file=sys.stderr,
        )
    if hasattr(args, "max_tier"):
        print(
            "[!] --max-tier is deprecated: "
            "--max-tier T1|T2 disables escalation to the strong_start setting, "
            "--max-tier T3 (default) allows it.",
            file=sys.stderr,
        )


def _orch_project_root() -> Path:
    """Return the candidate SaberOps project root for a source checkout."""
    return Path(__file__).resolve().parents[2]


def _is_source_checkout(project_root: Path) -> bool:
    """Return True only for a developer source checkout layout.

    An installed (non-editable) package lives under site-packages and has
    no ``pyproject.toml`` / ``src/saberops`` siblings; development
    diagnostics apply only to a real checkout.
    """
    return (project_root / "pyproject.toml").is_file() and (
        project_root / "src" / "saberops"
    ).is_dir()


def _installed_package_metadata() -> tuple[str | None, str | None]:
    """Return ``(version, requires_python)`` from installed metadata, if any."""
    try:
        from importlib.metadata import metadata as _metadata
        from importlib.metadata import version as _version
    except Exception:
        return None, None
    try:
        dist_version = _version("saberops")
    except Exception:
        return None, None
    try:
        requires_python = _metadata("saberops").get("Requires-Python")
    except Exception:
        requires_python = None
    return dist_version, str(requires_python) if requires_python else None


def _version_clause_satisfied(
    current: tuple[int, int, int], op: str, reference: tuple[int, int, int], components: int
) -> bool:
    if op == ">=":
        return current >= reference
    if op == "<=":
        return current <= reference
    if op == ">":
        return current > reference
    if op == "<":
        return current < reference
    if op == "==":
        return current == reference
    if op == "!=":
        return current != reference
    upper = (reference[0] + 1, 0, 0) if components == 2 else (reference[0], reference[1] + 1, 0)
    return reference <= current < upper


def _requires_python_satisfied(specifier: str, current: tuple[int, int, int]) -> bool | None:
    """Evaluate a PEP 508 version specifier against the running interpreter.

    Returns None when any clause cannot be parsed (unknown syntax).
    """
    for clause in specifier.split(","):
        match = _SPECIFIER_PATTERN.match(clause.strip())
        if match is None:
            return None
        op, major_s, minor_s, patch_s = match.groups()
        reference = (
            int(major_s),
            int(minor_s) if minor_s is not None else 0,
            int(patch_s) if patch_s is not None else 0,
        )
        components = sum(part is not None for part in (minor_s, patch_s)) + 1
        if op == "~=" and components < 2:
            return None
        if not _version_clause_satisfied(current, op, reference, components):
            return False
    return True


def _check_python_requires(project_root: Path) -> DoctorFinding:
    """Check the running interpreter against the declared requires-python.

    Uses installed package metadata when available (the installed-package
    path) and falls back to the checkout ``pyproject.toml`` only for a
    source checkout without installed metadata.
    """
    current_version = (sys.version_info[0], sys.version_info[1], sys.version_info[2])
    current_str = ".".join(str(part) for part in current_version)
    dist_version, requires_python = _installed_package_metadata()
    if requires_python:
        verdict = _requires_python_satisfied(requires_python.strip(), current_version)
        if verdict is None:
            return DoctorFinding(
                "WARN",
                f"saberops {dist_version}: could not evaluate "
                f"requires-python '{requires_python}' against python {current_str}",
            )
        if verdict:
            return DoctorFinding(
                "OK",
                f"saberops {dist_version}: python {current_str} satisfies "
                f"requires-python '{requires_python}'",
            )
        return DoctorFinding(
            "FAIL",
            f"saberops {dist_version}: python {current_str} does NOT satisfy "
            f"requires-python '{requires_python}'",
        )
    pyproject = project_root / "pyproject.toml"
    if not pyproject.is_file():
        return DoctorFinding(
            "WARN", f"pyproject.toml not found at {pyproject}; cannot verify requires-python"
        )
    try:
        with pyproject.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return DoctorFinding("WARN", f"could not parse {pyproject}: {exc}")
    project_section = data.get("project")
    raw = project_section.get("requires-python") if isinstance(project_section, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return DoctorFinding(
            "WARN", f"pyproject.toml at {project_root} has no requires-python constraint"
        )
    verdict = _requires_python_satisfied(raw.strip(), current_version)
    if verdict is None:
        return DoctorFinding(
            "WARN",
            f"could not evaluate requires-python '{raw}' against python {current_str}",
        )
    if verdict:
        return DoctorFinding("OK", f"python {current_str} satisfies requires-python '{raw}'")
    return DoctorFinding("FAIL", f"python {current_str} does NOT satisfy requires-python '{raw}'")


def _check_venv_tools(project_root: Path) -> DoctorFinding:
    """Check developer bootstrap tools; informational for installed packages.

    A normal installed package must never fail readiness merely because
    development-only executables (ruff/mypy/pytest) are absent.  This check
    fails only inside a source checkout where the developer environment is
    genuinely expected.
    """
    required = _DEV_TOOLS
    if not _is_source_checkout(project_root):
        return DoctorFinding(
            "OK",
            "installed package: developer-tool check skipped "
            f"({', '.join(required)} not required at runtime)",
        )
    # Candidate worktrees intentionally do not contain their own environment.
    # Prefer a colocated environment, but accept the active interpreter's
    # environment when it provides the exact developer tools.  This remains
    # read-only and makes ``orch doctor`` useful from isolated worktrees.
    # Do not resolve ``sys.executable``: venv's python is commonly a symlink
    # to the system interpreter, while its sibling development tools live in
    # the original ``.venv/bin`` directory.
    candidates = (project_root / ".venv" / "bin", Path(sys.executable).parent)
    venv_bin = next(
        (
            candidate
            for candidate in candidates
            if candidate.is_dir() and all((candidate / tool).is_file() for tool in required)
        ),
        None,
    )
    if venv_bin is not None:
        return DoctorFinding("OK", f".venv bootstrap tools present ({', '.join(required)})")
    expected = project_root / ".venv" / "bin"
    if not expected.is_dir():
        return DoctorFinding(
            "FAIL",
            f".venv not found at {project_root / '.venv'} "
            "(bootstrap with: python3 -m venv .venv && .venv/bin/pip install -e '.[dev]')",
        )
    missing = [tool for tool in required if not (expected / tool).is_file()]
    if missing:
        return DoctorFinding(
            "FAIL",
            f".venv bootstrap tools missing: {', '.join(missing)} "
            f"(expected under {expected}; repair with: .venv/bin/pip install -e '.[dev]')",
        )
    return DoctorFinding("OK", f".venv bootstrap tools present ({', '.join(required)})")


def _check_core_imports() -> DoctorFinding:
    """Check runtime imports necessary to use SaberOps (genuine blockers)."""
    missing = [name for name in _RUNTIME_MODULES if importlib.util.find_spec(name) is None]
    if missing:
        return DoctorFinding("FAIL", f"runtime modules unresolvable: {', '.join(missing)}")
    return DoctorFinding("OK", f"runtime modules resolvable: {', '.join(_RUNTIME_MODULES)}")


def _check_dev_imports(project_root: Path) -> DoctorFinding:
    """Report development-only imports without ever blocking readiness."""
    if not _is_source_checkout(project_root):
        return DoctorFinding(
            "OK",
            "installed package: development-only modules "
            f"({', '.join(_DEV_MODULES)}) not required at runtime",
        )
    missing = [name for name in _DEV_MODULES if importlib.util.find_spec(name) is None]
    if missing:
        return DoctorFinding(
            "WARN",
            f"development-only modules unresolvable: {', '.join(missing)} "
            "(source checkout; not a runtime blocker)",
        )
    return DoctorFinding("OK", f"development-only modules resolvable: {', '.join(_DEV_MODULES)}")


def _check_git_binary() -> DoctorFinding:
    git_path = shutil.which("git")
    if git_path is None:
        return DoctorFinding("FAIL", "git binary not found on PATH")
    return DoctorFinding("OK", f"git binary available: {git_path}")


def _quota_rows_readonly(resolved_db_path: Path) -> list[QuotaState]:
    """Read quota_state rows through a strictly read-only SQLite connection."""
    conn = sqlite3.connect(f"{resolved_db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM quota_state ORDER BY provider ASC, pool ASC").fetchall()
    finally:
        conn.close()
    return [
        QuotaState(
            provider=str(row["provider"]),
            pool=str(row["pool"]),
            remaining_percent=float(row["remaining_percent"]),
            reset_at=str(row["reset_at"]) if row["reset_at"] else None,
            routing_state=RoutingState(str(row["routing_state"])),
            updated_at=str(row["updated_at"]),
        )
        for row in rows
    ]


def _check_database(db_path: Path) -> tuple[DoctorFinding, list[QuotaState]]:
    resolved = db_path.resolve()
    if not resolved.exists():
        return (
            DoctorFinding(
                "WARN",
                f"database not initialized yet (expected at {resolved}); "
                "it will be created on first orchestrator write command",
                check_id="database",
                status="ok",
            ),
            [],
        )
    try:
        conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=5.0)
        try:
            row = conn.execute("SELECT COUNT(*) FROM runs").fetchone()
            count = int(row[0]) if row is not None else 0
            integrity = str(conn.execute("PRAGMA quick_check").fetchone()[0])
            indexes = {
                str(index_row[0])
                for index_row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return (
            DoctorFinding(
                "FAIL",
                f"database unreadable/corrupt at {resolved}: {exc}",
                check_id="database",
                status="human",
                steps=(
                    "Back up the file, then restore the newest backup or start a "
                    "fresh store; SaberOps never guesses at an unreadable database."
                ),
            ),
            [],
        )
    if integrity.lower() != "ok":
        return (
            DoctorFinding(
                "FAIL",
                f"database integrity check reports '{integrity}' at {resolved}",
                check_id="database",
                status="human",
                steps="Back up the file, then restore the newest backup.",
            ),
            [],
        )
    try:
        version_row_conn = sqlite3.connect(
            f"{resolved.as_uri()}?mode=ro", uri=True, timeout=5.0
        )
        try:
            version_row = version_row_conn.execute("PRAGMA user_version").fetchone()
            schema_version = int(version_row[0]) if version_row is not None else 0
        finally:
            version_row_conn.close()
    except sqlite3.Error as exc:
        return (
            DoctorFinding(
                "FAIL",
                f"database schema unreadable at {resolved}: {exc}",
                check_id="database",
                status="human",
                steps="Back up the file, then restore the newest backup.",
            ),
            [],
        )
    from saberops.db import DB_SCHEMA_VERSION
    from saberops.doctor import REQUIRED_INDEXES

    if schema_version != DB_SCHEMA_VERSION:
        return (
            DoctorFinding(
                "FAIL",
                f"database schema unsupported at {resolved}: "
                f"user_version={schema_version}, expected {DB_SCHEMA_VERSION}",
                check_id="database",
                status="human",
                steps=(
                    "Back up the file first. A legacy or future schema is never "
                    "migrated automatically: restore a compatible backup or start a "
                    "fresh store."
                ),
            ),
            [],
        )
    quota_rows: list[QuotaState]
    try:
        quota_rows = _quota_rows_readonly(resolved)
    except sqlite3.Error as exc:
        return (
            DoctorFinding(
                "FAIL",
                f"database quota table unreadable at {resolved}: {exc}",
                check_id="database",
                status="human",
                steps="Back up the file, then restore the newest backup.",
            ),
            [],
        )
    missing = [name for name in REQUIRED_INDEXES if name not in indexes]
    if missing:
        return (
            DoctorFinding(
                "WARN",
                f"database at {resolved} is missing indexes: {', '.join(missing)}",
                check_id="database",
                status="fixable",
                action="run additive schema migrations and rebuild indexes",
            ),
            quota_rows,
        )
    return (
        DoctorFinding(
            "OK",
            f"database readable (read-only) at {resolved} "
            f"({count} runs, schema v{schema_version})",
            check_id="database",
            status="ok",
        ),
        quota_rows,
    )


def _provider_status_line(
    registry: AdapterRegistry, provider: str, quota_rows: list[QuotaState]
) -> str:
    adapter = registry.get(provider)
    if adapter is None:
        return "NOT INSTALLED"
    bin_attr = _BIN_ATTR.get(provider)
    configured = getattr(adapter, bin_attr, None) if bin_attr else None
    resolved = shutil.which(configured) if configured else None
    if resolved is None:
        return "NOT INSTALLED"
    for row in quota_rows:
        if row.provider == provider and row.routing_state == RoutingState.BLOCKED:
            return "BLOCKED BY QUOTA"
    # Append the durable readiness projection.  The leading
    # "AVAILABLE (<path>)" wording is preserved for existing operator
    # tooling; the suffix distinguishes READY / NOT READY /
    # READINESS UNKNOWN.  Strictly read-only: never mutates state.
    # A lookup failure is itself UNKNOWN -- never plain
    # AVAILABLE -- with the fixed sanitized reason.  No exception text
    # (paths, secrets) is rendered.
    try:
        readiness = ReadinessService.for_owner_state(
            owner_state_dir()
        ).admission_for(provider=provider)
    except Exception:
        return (
            f"AVAILABLE ({resolved}) / READINESS UNKNOWN "
            f"({READINESS_AUTHORITY_UNAVAILABLE})"
        )
    if readiness.state is ProviderReadiness.READY:
        return f"AVAILABLE ({resolved}) / READY"
    if readiness.state is ProviderReadiness.NOT_READY:
        return f"AVAILABLE ({resolved}) / NOT READY ({readiness.reason})"
    return f"AVAILABLE ({resolved}) / READINESS UNKNOWN ({readiness.reason})"


def _check_providers(quota_rows: list[QuotaState]) -> list[DoctorFinding]:
    registry = AdapterRegistry.default()
    findings: list[DoctorFinding] = []
    any_available = False
    for provider in _DOCTOR_PROVIDERS:
        status = _provider_status_line(registry, provider, quota_rows)
        if status.startswith("AVAILABLE"):
            any_available = True
            findings.append(DoctorFinding("OK", f"provider '{provider}': {status}"))
        else:
            findings.append(DoctorFinding("WARN", f"provider '{provider}': {status}"))
    if not any_available:
        findings.append(
            DoctorFinding(
                "FAIL",
                "no worker provider is AVAILABLE "
                f"(install at least one of: {', '.join(_DOCTOR_PROVIDERS)})",
            )
        )
    return findings


def _check_target_repo(repo_path: Path) -> DoctorFinding:
    repo = repo_path.resolve()
    if not GitManager.is_git_repo(repo):
        return DoctorFinding("FAIL", f"target repo '{repo}' is not a valid git repository")
    if not GitManager.is_clean(repo):
        return DoctorFinding("WARN", f"target repo '{repo}' has uncommitted changes")
    return DoctorFinding("OK", f"target repo '{repo}' is a clean git repository")


def _check_legacy_manager_state() -> DoctorFinding | None:
    """Report a leftover manager-session dir as legacy/unused state, if present.

    Strictly read-only: never creates, mutates, or deletes owner files.
    """
    from saberops.paths import saberops_state_dir

    legacy_dir = saberops_state_dir() / "manager-session"
    try:
        if legacy_dir.is_dir():
            return DoctorFinding(
                "WARN",
                f"legacy unused state at {legacy_dir} "
                "(removed Manager capability; left untouched)",
            )
    except OSError:
        return None
    return None


def _positive_int_arg(value: str) -> int:
    """argparse type for a strictly positive integer (used by --max-concurrent)."""
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"invalid integer value: {value!r}") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer (>= 1)")
    return parsed


def _percent_arg(value: str) -> float:
    """argparse type for a 0-100 percentage, accepting an optional ``%``.

    An owner answering "94%" must not turn into an argparse error; the percent
    sign carries no information the value does not already have.
    """
    text = str(value).strip()
    if text.endswith("%"):
        text = text[:-1].strip()
    try:
        parsed = float(text)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            f"invalid percentage value: {value!r} (give a number from 0 to 100)"
        ) from exc
    if not 0.0 <= parsed <= 100.0:
        raise argparse.ArgumentTypeError("percentage must be between 0 and 100")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="orch",
        description=(
            "Local control plane for supervised multi-model AI engineering workflows with "
            "Git worktree isolation and deterministic gate verification."
        ),
    )
    from saberops import __version__

    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    context_parser = subparsers.add_parser(
        "orch-context", help="Deprecated alias of `orch report <run-id> --context [REF]`."
    )
    context_parser.add_argument("run_id", type=str)
    context_parser.add_argument("ref", nargs="?", default=None)
    context_parser.add_argument("--db", type=str, default=None)
    context_parser.add_argument("--json", action="store_true", help="Emit JSON (default).")

    # orch run
    run_parser = subparsers.add_parser(
        "run",
        help="Execute a task end-to-end on a target repository.",
    )
    run_parser.add_argument(
        "--repo",
        type=str,
        default=".",
        help="Path to target Git repository (default: current directory).",
    )
    run_parser.add_argument(
        "--task",
        type=str,
        required=False,
        default=None,
        help="Task description for the worker.",
    )
    run_parser.add_argument(
        "--run-id",
        type=str,
        default=None,
        help="Adopt an existing PENDING run by id instead of creating a new one.",
    )
    run_parser.add_argument(
        "--gate",
        type=str,
        default=None,
        help=(
            "Explicit gate command for this run (default: follow the project "
            "gate setting; run creation fails before dispatch when the "
            "project has no gate configured or detected)."
        ),
    )
    run_parser.add_argument(
        "--tier",
        type=str,
        choices=["auto", "T1", "T2", "T3"],
        default=argparse.SUPPRESS,
        help="Deprecated: routing mode auto (default) or a manual tier override.",
    )
    run_parser.add_argument(
        "--difficulty",
        type=str,
        choices=["routine", "hard"],
        default=None,
        help=(
            "How hard the task is (default: routine). 'hard' starts on the "
            "build route's strong-start chain, still under quota and --max-tier."
        ),
    )
    run_parser.add_argument(
        "--max-tier",
        choices=["T1", "T2", "T3"],
        default=argparse.SUPPRESS,
        help="Deprecated: maximum automatic routing tier (default: T3).",
    )
    run_parser.add_argument(
        "--provider",
        type=str,
        default=None,
        help="Explicit worker provider override (e.g. 'codex', 'opencode', 'antigravity').",
    )
    run_parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Explicit model override (e.g. 'gpt-5.6-terra', 'opencode-go/deepseek-v4-flash').",
    )
    run_parser.add_argument(
        "--reserve",
        dest="reserve_override",
        action="store_true",
        default=False,
        help="Explicit owner emergency override for RESERVE quota pools only.",
    )
    run_parser.add_argument(
        "--require-capability",
        dest="required_capabilities",
        action="append",
        default=[],
        metavar="CAPABILITY",
        help="Require a factual provider capability; repeat for multiple requirements.",
    )
    training_group = run_parser.add_mutually_exclusive_group()
    training_group.add_argument(
        "--training-allowed",
        action="store_true",
        default=None,
        dest="training_allowed",
        help=argparse.SUPPRESS,
    )
    training_group.add_argument(
        "--training-denied",
        action="store_false",
        dest="training_allowed",
        help=argparse.SUPPRESS,
    )
    # No implicit default.  ``None`` means "follow the persisted
    # project data policy" (unset project policy resolves conservatively
    # to Denied); the shared run-creation authority owns the default.
    run_parser.set_defaults(training_allowed=None)
    run_parser.add_argument(
        "--max-attempts",
        type=int,
        default=2,
        help="Maximum worker retry attempts (default: 2).",
    )
    run_parser.add_argument(
        "--no-review",
        action="store_true",
        default=False,
        help=(
            "Owner switch for a direct manual run only: skip independent review "
            "for this run. Scheduler jobs, plan lanes and MCP submissions are "
            "always reviewed."
        ),
    )
    run_parser.add_argument(
        "--review-focus",
        type=str,
        default=None,
        help=(
            "Optional text the independent reviewer must pay attention to "
            "(for example new suppressions or broad handlers). It never turns "
            "review off."
        ),
    )
    run_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help=(
            "Path to SQLite database (default: "
            "$XDG_STATE_HOME/saberops/orchestrator.db or "
            "~/.local/state/saberops/orchestrator.db)."
        ),
    )
    run_parser.add_argument("--owner-db", default=None, help=argparse.SUPPRESS)
    run_parser.add_argument(
        "--worker-timeout",
        type=float,
        default=None,
        help="Worker timeout in seconds (default: build role 1800).",
    )
    run_parser.add_argument(
        "--gate-timeout",
        type=float,
        default=300.0,
        help="Gate timeout in seconds (default: 300).",
    )
    run_parser.add_argument(
        "--review-timeout",
        type=float,
        default=1200.0,
        help="Review timeout in seconds (default: 1200).",
    )
    run_parser.add_argument(
        "--detach",
        action="store_true",
        default=False,
        help=(
            "Start the detached execution owner and return immediately instead of "
            "following the run. The run continues either way if this shell exits."
        ),
    )
    run_parser.add_argument(
        "--attended",
        action="store_true",
        default=False,
        help=(
            "Hold an attended-terminal heartbeat for as long as this command "
            "runs, so the engine never pauses the run while you watch it. "
            "Closing the terminal or Ctrl-C ends presence and the run pauses "
            "at a safe point. Conflicts with --detach."
        ),
    )
    publish_group = run_parser.add_mutually_exclusive_group()
    publish_group.add_argument(
        "--publish-candidate",
        dest="publish_candidate",
        action="store_true",
        default=None,
        help=(
            "Explicitly enable candidate publication for this run: every "
            "gate-passed candidate is pushed (never force) to the candidate "
            "branch on origin for external review. Overrides the mode default."
        ),
    )
    publish_group.add_argument(
        "--no-publish-candidate",
        dest="publish_candidate",
        action="store_false",
        help=(
            "Explicitly disable candidate publication for this run, even in "
            "even in away and critical-only. Overrides the mode default."
        ),
    )

    # orch review <run-id>
    review_parser = subparsers.add_parser(
        "review",
        help="Run independent read-only code review on a completed run.",
    )
    review_parser.add_argument("run_id", type=str, help="Run identifier (e.g. run_abc123).")
    review_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )
    review_parser.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Reviewer timeout in seconds (default: 300).",
    )
    review_parser.add_argument(
        "--action-id",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )
    review_parser.add_argument(
        "--expected-candidate",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )

    # orch accept <run-id>
    accept_parser = subparsers.add_parser(
        "accept",
        help="Safely fast-forward integrate a verified candidate run into the source repository.",
    )
    accept_parser.add_argument("run_id", type=str, help="Run identifier (e.g. run_abc123).")
    accept_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )
    accept_parser.add_argument(
        "--gate-timeout",
        type=float,
        default=300.0,
        help="Post-integration gate timeout in seconds (default: 300).",
    )
    accept_parser.add_argument(
        "--undo",
        action="store_true",
        help=(
            "Undo an automatic auto-accept: restore the target branch to the "
            "candidate's base and keep the candidate branch and evidence."
        ),
    )
    accept_parser.add_argument(
        "--action-id",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )
    accept_parser.add_argument(
        "--expected-candidate",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )

    # orch cleanup [<run-id>] [--landed]
    cleanup_parser = subparsers.add_parser(
        "cleanup",
        help=(
            "Safely remove clean attempt worktrees for a completed or failed run, "
            "or (--landed) only verified-landed clean worktrees for this repository."
        ),
    )
    cleanup_parser.add_argument(
        "run_id",
        nargs="?",
        type=str,
        default=None,
        help="Run identifier (e.g. run_abc123). Required unless --landed is given.",
    )
    cleanup_parser.add_argument(
        "--landed",
        action="store_true",
        help=(
            "Opt-in sweep: retire only clean attempt worktrees whose candidate is "
            "accepted and still present in the target branch. Failed, dirty and "
            "unlanded copies are kept and reported."
        ),
    )
    cleanup_parser.add_argument(
        "--repo",
        dest="project_repo",
        type=str,
        default=None,
        help="Repository root for --landed (defaults to the current directory).",
    )
    cleanup_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )

    # orch gc [--dry-run|--apply] [--class ...] [--json]
    gc_parser = subparsers.add_parser(
        "gc",
        help="Inventory owned storage artifacts and preview/apply the exact scoped GC.",
    )
    gc_mode = gc_parser.add_mutually_exclusive_group()
    gc_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview only: no schema creation, no write, no deletion (default).",
    )
    gc_mode.add_argument(
        "--apply",
        action="store_true",
        help="Execute the exact previewed scope; requires a validated standing owner policy.",
    )
    gc_parser.add_argument(
        "--class",
        dest="artifact_class",
        action="append",
        default=None,
        choices=[cls.value for cls in ArtifactClass],
        help="Restrict to an artifact class (repeatable).",
    )
    gc_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    gc_parser.add_argument(
        "--repo",
        dest="project_repo",
        type=str,
        default=None,
        help="Repository root to inventory (defaults to the current directory).",
    )
    gc_parser.add_argument(
        "--policy",
        type=str,
        default=None,
        help="Path to the standing GC policy file (defaults to the owner settings path).",
    )
    gc_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )

    # orch status <run-id>
    status_parser = subparsers.add_parser(
        "status",
        help="Show details, checks, and reviews for a specific run.",
    )
    status_parser.add_argument("run_id", type=str, help="Run identifier (e.g. run_abc123).")
    status_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )

    plan_parser = subparsers.add_parser(
        "plan", help="Deprecated alias of `orch status <run-id>`; shows the run plan as JSON."
    )
    plan_parser.add_argument("run_id", type=str)
    plan_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    plan_store_parser = subparsers.add_parser(
        "plan-store",
        help="Show or validate a stored versioned plan revision (Step 015 plan store).",
    )
    plan_store_sub = plan_store_parser.add_subparsers(dest="plan_store_command", required=True)
    plan_show = plan_store_sub.add_parser(
        "show", help="Show a stored versioned plan revision (Step 015 plan store)."
    )
    plan_show.add_argument("--project", type=str, required=True, help="Stable project ID.")
    plan_show.add_argument("--version", type=str, default=None, help="Plan version (default: active).")
    plan_show.add_argument("--store", type=str, default=None, help="Plan-store root directory.")
    plan_show.add_argument("--json", action="store_true", help="JSON output")
    plan_validate = plan_store_sub.add_parser(
        "validate", help="Validate a stored plan revision (Step 015 plan store)."
    )
    plan_validate.add_argument("--project", type=str, default=None, help="Stable project ID.")
    plan_validate.add_argument(
        "--all", action="store_true", help="Validate every project with an active revision."
    )
    plan_validate.add_argument("--version", type=str, default=None, help="Plan version (default: active).")
    plan_validate.add_argument("--store", type=str, default=None, help="Plan-store root directory.")
    plan_validate.add_argument("--json", action="store_true", help="JSON output")
    plan_file_parser = subparsers.add_parser(
        "plan-file",
        help="Validate, create, export or activate a tracked PLAN.md (lane format).",
    )
    plan_file_sub = plan_file_parser.add_subparsers(
        dest="plan_file_command", required=True
    )
    plan_file_validate = plan_file_sub.add_parser(
        "validate", help="Validate a PLAN.md file (exit 2 when invalid)."
    )
    plan_file_validate.add_argument("path", type=str, help="Plan file to validate.")
    plan_file_validate.add_argument(
        "--project", type=str, default=None, help="Project ID used for cross-project refs."
    )
    plan_file_validate.add_argument("--json", action="store_true", help="JSON output")
    plan_file_init = plan_file_sub.add_parser(
        "init", help="Write a valid starting PLAN.md template."
    )
    plan_file_init.add_argument(
        "--out", type=str, default="PLAN.md", help="Output path (default: PLAN.md)."
    )
    plan_file_init.add_argument(
        "--plan-id", type=str, default="example", help="Plan ID for the template."
    )
    plan_file_init.add_argument(
        "--force", action="store_true", help="Overwrite an existing file."
    )
    plan_file_export = plan_file_sub.add_parser(
        "export", help="Render a stored plan revision back to PLAN.md format."
    )
    plan_file_export.add_argument(
        "--project", type=str, required=True, help="Stable project ID."
    )
    plan_file_export.add_argument(
        "--version", type=str, default=None, help="Plan version (default: active)."
    )
    plan_file_export.add_argument(
        "--store", type=str, default=None, help="Plan-store root directory."
    )
    plan_file_export.add_argument(
        "--out", type=str, default=None, help="Output path (default: stdout)."
    )
    plan_file_export.add_argument(
        "--force", action="store_true", help="Overwrite an existing file."
    )
    plan_file_activate = plan_file_sub.add_parser(
        "activate",
        help="Validate a PLAN.md file and make it the active stored revision.",
    )
    plan_file_activate.add_argument("path", type=str, help="Plan file to activate.")
    plan_file_activate.add_argument(
        "--project", type=str, required=True, help="Stable project ID."
    )
    plan_file_activate.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Checkout whose clean tree gates activation (default: the plan file's).",
    )
    plan_file_activate.add_argument(
        "--store", type=str, default=None, help="Plan-store root directory."
    )
    plan_file_activate.add_argument("--json", action="store_true", help="JSON output")
    plan_file_submit = plan_file_sub.add_parser(
        "submit",
        help="Activate a PLAN.md and submit every lane whose dependencies are accepted.",
    )
    plan_file_submit.add_argument("path", type=str, help="Plan file to activate and submit.")
    plan_file_submit.add_argument(
        "--project", type=str, default=None, help="Stable project ID (default: derive it)."
    )
    plan_file_submit.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Checkout that owns the plan and receives the jobs (default: the file's).",
    )
    plan_file_submit.add_argument(
        "--base-ref", type=str, default=None, help="Base ref for lane jobs (default: plan base)."
    )
    plan_file_submit.add_argument(
        "--store", type=str, default=None, help="Plan-store root directory."
    )
    plan_file_submit.add_argument("--json", action="store_true", help="JSON output")
    plan_file_done = plan_file_sub.add_parser(
        "done",
        help='Record owner completion of one run: "owner" lane.',
    )
    plan_file_done.add_argument("lane", type=str, help="Owner lane id to mark done.")
    plan_file_done.add_argument(
        "--plan", type=str, required=True, help="Plan ID that owns the lane."
    )
    plan_file_done.add_argument(
        "--evidence", type=str, required=True, help="What the owner did or decided."
    )
    plan_file_done.add_argument("--json", action="store_true", help="JSON output")
    plan_file_status = plan_file_sub.add_parser(
        "status",
        help="Show the record-derived plan state (the same projection as STATE.md).",
    )
    plan_file_status.add_argument(
        "--plan", type=str, default=None, help="Plan ID (default: the only active plan)."
    )
    plan_file_status.add_argument(
        "--project", type=str, default=None, help="Project whose active plan to show."
    )
    plan_file_status.add_argument("--json", action="store_true", help="JSON output")
    plan_file_render = plan_file_sub.add_parser(
        "render", help="Force-render the canonical plan state file."
    )
    plan_file_render.add_argument(
        "--plan", type=str, default=None, help="Plan ID (default: the only active plan)."
    )
    plan_file_render.add_argument(
        "--out", type=str, default=None, help="Write here instead of the canonical state file."
    )
    plan_file_render.add_argument("--json", action="store_true", help="JSON output")
    plan_file_adopt = plan_file_sub.add_parser(
        "adopt",
        help="Create the git-ignored STATE.md symlink in the canonical checkout.",
    )
    plan_file_adopt.add_argument(
        "--plan", type=str, default=None, help="Plan ID (default: the only active plan)."
    )
    plan_file_adopt.add_argument("--json", action="store_true", help="JSON output")
    plan_file_auto_refresh = plan_file_sub.add_parser(
        "auto-refresh",
        help="Turn automatic refresh of stale sibling candidates on or off (owner only).",
    )
    plan_file_auto_refresh.add_argument(
        "setting", choices=["on", "off"], help="Enable or disable automatic refresh."
    )
    plan_file_auto_refresh.add_argument(
        "--plan", type=str, default=None, help="Plan ID (default: the only active plan)."
    )
    plan_file_auto_refresh.add_argument(
        "--project", type=str, default=None, help="Project whose active plan to update."
    )
    plan_file_auto_refresh.add_argument("--json", action="store_true", help="JSON output")
    batch_parser = subparsers.add_parser(
        "batch",
        help="Stack, gate and land several reviewed lanes as one batch.",
    )
    batch_sub = batch_parser.add_subparsers(dest="batch_command", required=True)
    batch_create = batch_sub.add_parser(
        "create",
        help="Record a batch of completed lane candidates on one base (owner only).",
    )
    batch_create.add_argument(
        "--repo", type=str, default=".", help="Target Git repository (default: .)."
    )
    batch_create.add_argument(
        "--base",
        type=str,
        default=None,
        help="Base SHA all members descend from (default: the target's current HEAD).",
    )
    batch_create.add_argument(
        "--target-branch",
        type=str,
        default=None,
        help="Target branch the batch would land on (default: the checked-out branch).",
    )
    batch_create.add_argument(
        "--member",
        action="append",
        required=True,
        metavar="RUN_ID[:LANE_ID]",
        help=(
            "One completed run's candidate; repeat for every member (at least 3). "
            "The lane id defaults to the run's plan lane, else its job, else the run id."
        ),
    )
    batch_create.add_argument(
        "--project", type=str, default=None, help="Stable project id (default: derived)."
    )
    batch_create.add_argument(
        "--plan", type=str, default=None, help="Optional plan id this batch belongs to."
    )
    batch_create.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    batch_create.add_argument("--json", action="store_true", help="JSON output")
    batch_stack = batch_sub.add_parser(
        "stack",
        help="Stack the batch's candidates deterministically (no gate, no accept).",
    )
    batch_stack.add_argument("batch_id", type=str, help="Batch identifier.")
    batch_stack.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    batch_stack.add_argument("--json", action="store_true", help="JSON output")
    batch_review = batch_sub.add_parser(
        "review",
        help=(
            "Run one grouped review session over the batch's stacked tree, or over "
            "an ad-hoc set of lane candidates (owner only)."
        ),
    )
    batch_review.add_argument(
        "batch_id",
        nargs="?",
        type=str,
        default=None,
        help="Stacked batch identifier (omit when passing --member).",
    )
    batch_review.add_argument(
        "--member",
        action="append",
        default=None,
        metavar="RUN_ID[:LANE_ID]",
        help=(
            "One completed lane run for an ad-hoc session; repeat for every lane. "
            "Requires --repo and --base."
        ),
    )
    batch_review.add_argument(
        "--repo", type=str, default=".", help="Target Git repository (default: .)."
    )
    batch_review.add_argument(
        "--base",
        type=str,
        default=None,
        help="Shared base SHA for an ad-hoc session (required with --member).",
    )
    batch_review.add_argument(
        "--max-lanes",
        type=int,
        default=None,
        help=(
            "Override the owner setting for this run (1 keeps today's per-run "
            "review; a session needs at least 2 lanes)."
        ),
    )
    batch_review.add_argument(
        "--timeout",
        type=float,
        default=1200.0,
        help="Reviewer call timeout in seconds (default: 1200).",
    )
    batch_review.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    batch_review.add_argument("--json", action="store_true", help="JSON output")
    batch_configure = batch_sub.add_parser(
        "configure",
        help="Show or set the owner setting review_session_max_lanes (default 1).",
    )
    batch_configure.add_argument(
        "--max-lanes",
        type=int,
        default=None,
        help="Persist the maximum lanes one grouped review session may cover (1..4).",
    )
    batch_configure.add_argument("--json", action="store_true", help="JSON output")
    batch_review_value = batch_sub.add_parser(
        "review-value",
        help=(
            "Compare grouped-session and solo per-lane block rates; a measured "
            "drop lowers the session cap to 3."
        ),
    )
    batch_review_value.add_argument(
        "--db", type=str, default=None, help="Path to SQLite database."
    )
    batch_review_value.add_argument("--json", action="store_true", help="JSON output")
    batch_list = batch_sub.add_parser(
        "list", help="List recorded batches, newest first."
    )
    batch_list.add_argument("--project", type=str, default=None, help="Only this project id.")
    batch_list.add_argument("--limit", type=int, default=50, help="Maximum batches to show.")
    batch_list.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    batch_list.add_argument("--json", action="store_true", help="JSON output")
    batch_show = batch_sub.add_parser(
        "show", help="Show one batch's members, derived review, receipt and events."
    )
    batch_show.add_argument("batch_id", type=str, help="Batch identifier.")
    batch_show.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    batch_show.add_argument("--json", action="store_true", help="JSON output")
    batch_accept = batch_sub.add_parser(
        "accept",
        help="Gate the combined commit once and land the whole batch (owner only).",
    )
    batch_accept.add_argument("batch_id", type=str, help="Batch identifier.")
    batch_accept.add_argument(
        "--gate-timeout", type=float, default=None, help="Override the gate timeout."
    )
    batch_accept.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    batch_accept.add_argument("--json", action="store_true", help="JSON output")
    batch_reject = batch_sub.add_parser(
        "reject", help="Abandon a batch; every member stays candidate-ready."
    )
    batch_reject.add_argument("batch_id", type=str, help="Batch identifier.")
    batch_reject.add_argument("--note", type=str, default=None, help="Why the batch was rejected.")
    batch_reject.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    batch_reject.add_argument("--json", action="store_true", help="JSON output")
    batch_undo = batch_sub.add_parser(
        "undo", help="Restore the target to the batch base; whole batch only."
    )
    batch_undo.add_argument("batch_id", type=str, help="Batch identifier.")
    batch_undo.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    batch_undo.add_argument("--json", action="store_true", help="JSON output")
    handoff_parser = subparsers.add_parser(
        "handoff", help="Deprecated alias of `orch status <run-id>`; shows the latest handoff."
    )
    handoff_parser.add_argument("run_id", type=str)
    handoff_parser.add_argument(
        "--capsule", action="store_true", help="Show compact resume capsule."
    )
    handoff_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    wait_parser = subparsers.add_parser(
        "wait", help="Block until a persisted meaningful state change."
    )
    wait_parser.add_argument("run_id", type=str)
    wait_parser.add_argument("--after", type=int, default=0, help="Last event id already observed.")
    wait_parser.add_argument("--timeout", type=float, default=300.0, help="Maximum wait seconds.")
    wait_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    reconcile_parser = subparsers.add_parser(
        "reconcile", help="Reconcile persisted run state with supervisor evidence."
    )
    reconcile_parser.add_argument("run_id", type=str)
    reconcile_parser.add_argument(
        "--dry-run", action="store_true", help="Report orphan action without changing state."
    )
    reconcile_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")

    # orch recover <run-id>: dedicated supervisor cold-takeover child invocation.
    # Reached only from the supervisor's fenced-recovery launch path (see
    # ``RunSupervisor.ensure_recovery_running``); ``--db`` is the only knob
    # a human could conceivably pass, and even that is primarily for tests.
    recover_parser = subparsers.add_parser(
        "recover",
        help=(
            "Dedicated cold-takeover execution owner.  Internal: invoked "
            "by the supervisor with a fenced execution-owner reservation.  "
            "Requires ORCH_EXECUTION_OWNER_GENERATION to match the durable "
            "record; otherwise fails closed before any mutation."
        ),
    )
    recover_parser.add_argument("run_id", type=str)
    recover_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    recover_parser.add_argument("--owner-db", default=None, help=argparse.SUPPRESS)

    cancel_parser = subparsers.add_parser(
        "cancel",
        help=(
            "Explicitly cancel a run (or a job id from `orch job list`) and "
            "terminate its execution owner."
        ),
    )
    cancel_parser.add_argument("run_id", type=str, help="Run id or job id.")
    cancel_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")

    # orch promote-scout <job-id>
    promote_scout_parser = subparsers.add_parser(
        "promote-scout",
        help=(
            "Start a build job whose starting context is a completed scout's "
            "report; the lineage is recorded on both jobs."
        ),
    )
    promote_scout_parser.add_argument("job_id", type=str, help="Scout job identifier.")
    promote_scout_parser.add_argument(
        "--goal", type=str, default=None, help="Build goal (defaults to the scout's goal)."
    )
    promote_scout_parser.add_argument(
        "--acceptance", type=str, default=None, help="Acceptance text for the build job."
    )
    promote_scout_parser.add_argument(
        "--base-ref", type=str, default="HEAD", help="Base ref resolved to a commit."
    )
    promote_scout_parser.add_argument("--idempotency-key", type=str, default=None)
    promote_scout_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    promote_scout_parser.add_argument("--json", action="store_true", help="JSON output")

    # orch events <run-id>
    events_parser = subparsers.add_parser(
        "events",
        help="Deprecated alias of `orch status <run-id>`; shows the run's latest events.",
    )
    events_parser.add_argument("run_id", type=str, help="Run identifier (e.g. run_abc123).")
    events_parser.add_argument(
        "--limit",
        type=int,
        default=200,
        help="Maximum events to display (default: 200).",
    )
    events_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )

    # orch observability <run-id>
    observability_parser = subparsers.add_parser(
        "observability",
        help="Deprecated alias of `orch report <run-id> --json`.",
    )
    observability_parser.add_argument("run_id", type=str)
    observability_parser.add_argument(
        "--json", action="store_true", help="Emit canonical JSON (the default)."
    )
    observability_parser.add_argument(
        "--db", type=str, default=None, help="Path to SQLite database."
    )

    # orch report <run-id> [--json] [--context [REF]] [--follow]
    report_parser = subparsers.add_parser(
        "report",
        help="Show the full read-only run evidence (absorbs observability, orch-context, monitor).",
    )
    report_parser.add_argument("run_id", type=str, help="Run identifier (e.g. run_abc123).")
    report_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit canonical deterministic JSON instead of human-readable text.",
    )
    report_parser.add_argument(
        "--context",
        nargs="?",
        const="",
        default=None,
        metavar="REF",
        help=(
            "Emit one bounded durable evidence ref "
            f"({', '.join(_CONTEXT_REFS)}); bare --context lists the refs."
        ),
    )
    report_parser.add_argument(
        "--follow",
        action="store_true",
        help="Follow a run live, re-rendering the report until it reaches a terminal state.",
    )
    report_parser.add_argument(
        "--once",
        action="store_true",
        help="With --follow: render a single frame and exit.",
    )
    report_parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="With --follow: refresh interval in seconds (default: 2.0).",
    )
    report_parser.add_argument(
        "--timeout",
        type=float,
        default=0.0,
        help="With --follow: maximum follow time in seconds (default: 0 = no limit).",
    )
    report_parser.add_argument(
        "--db", type=str, default=None, help="Path to SQLite database."
    )

    # orch monitor <run-id>
    monitor_parser = subparsers.add_parser(
        "monitor",
        help="Deprecated alias of `orch report <run-id> --follow`.",
    )
    monitor_parser.add_argument("run_id", type=str, help="Run identifier (e.g. run_abc123).")
    monitor_parser.add_argument(
        "--db", type=str, default=None, help="Path to SQLite database."
    )
    monitor_parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Refresh interval in seconds (default: 2.0).",
    )
    monitor_parser.add_argument(
        "--once",
        action="store_true",
        help="Render a single frame and exit instead of following the run.",
    )
    monitor_parser.add_argument(
        "--timeout",
        type=float,
        default=0.0,
        help="Maximum follow time in seconds (default: 0 = no limit).",
    )

    # orch watch [--repo] [--job ID] [--session NAME]
    watch_parser = subparsers.add_parser(
        "watch",
        help=(
            "Open a read-only tmux view: one window per running job plus a summary "
            "(falls back to `orch monitor` without tmux)."
        ),
    )
    watch_parser.add_argument(
        "--repo", type=str, default=None, help="Only jobs for this git work tree."
    )
    watch_parser.add_argument(
        "--job", dest="job_id", type=str, default=None, help="Only this job id."
    )
    watch_parser.add_argument(
        "--session",
        type=str,
        default=None,
        help="tmux session name (default: a stable `saberops-watch-*` name).",
    )
    watch_parser.add_argument(
        "--db", type=str, default=None, help="Path to SQLite database."
    )
    watch_parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Refresh interval in seconds (default: 2.0).",
    )
    watch_parser.add_argument(
        "--timeout",
        type=float,
        default=0.0,
        help="Monitor-fallback follow time in seconds (default: 0 = no limit).",
    )
    watch_parser.add_argument(
        "--once",
        action="store_true",
        help="Print the summary once and exit without opening tmux.",
    )
    watch_parser.add_argument(
        "--follow", action="store_true", help=argparse.SUPPRESS
    )
    watch_parser.add_argument(
        "--summary", action="store_true", help=argparse.SUPPRESS
    )

    # orch list
    list_parser = subparsers.add_parser("list", help="List recent SaberOps runs.")
    list_parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum runs to display (default: 20).",
    )
    list_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )
    list_parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Project whose runs to list (default: current directory).",
    )

    # orch provenance <rev> [--repo PATH] [--json]
    provenance_parser = subparsers.add_parser(
        "provenance",
        help=(
            "Resolve a commit (or a path:line blame target) to the job, run, "
            "attempt and acceptance evidence recorded for it."
        ),
    )
    provenance_parser.add_argument(
        "rev",
        type=str,
        help="Commit SHA, revision, or path:line to resolve through git blame.",
    )
    provenance_parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Repository to read (default: current directory).",
    )
    provenance_parser.add_argument(
        "--json", action="store_true", help="Emit machine-readable JSON."
    )
    provenance_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to the SQLite store (default: the run's own project store).",
    )

    # orch models
    models_parser = subparsers.add_parser(
        "models",
        help="List configured tiers, routing chains, and provider availability.",
    )
    models_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )

    # orch doctor
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Check SaberOps readiness; --fix repairs only findings labelled fixable.",
    )
    doctor_parser.add_argument(
        "--repo",
        type=str,
        default=".",
        help="Path to target Git repository to validate (default: current directory).",
    )
    doctor_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help=(
            "Path to SQLite database (default: "
            "$XDG_STATE_HOME/saberops/orchestrator.db or "
            "~/.local/state/saberops/orchestrator.db)."
        ),
    )
    doctor_parser.add_argument(
        "--fix",
        action="store_true",
        help=(
            "Repair only findings labelled fixable, then run every check again; "
            "the recheck decides. Without this flag doctor is strictly read-only."
        ),
    )
    doctor_parser.add_argument(
        "--json", action="store_true", help="Print the report as JSON."
    )
    doctor_parser.add_argument(
        "--delete-legacy",
        action="store_true",
        help=(
            "With --fix, also delete legacy SaberOps state directories after "
            "the check has previewed their paths and size."
        ),
    )

    preflight_parser = subparsers.add_parser("preflight", help="Check project readiness and show setup commands.")
    preflight_parser.add_argument("--repo", default=".", help="Project Git repository.")
    preflight_parser.add_argument("--db", default=None, help="Owner database path.")
    preflight_parser.add_argument("--json", action="store_true", help="Output structured findings.")

    welcome_parser = subparsers.add_parser(
        "welcome",
        help="Introduce SaberOps in plain words and show the next setup step.",
    )
    welcome_parser.add_argument("--repo", default=".", help="Project Git repository.")
    welcome_parser.add_argument("--db", default=None, help="Owner database path.")
    welcome_parser.add_argument(
        "--json", action="store_true", help="Output the structured walkthrough."
    )

    # orch ui
    ui_parser = subparsers.add_parser(
        "ui",
        help="Start the local owner web pages (setup, accounts, questions).",
    )
    ui_parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Bind host for the web pages (default: 127.0.0.1, localhost-only).",
    )
    ui_parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port to listen on (default: 8765).",
    )
    ui_parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Optional initial target repository. Omit for an empty first-run UI.",
    )
    ui_parser.add_argument(
        "--profile",
        type=str,
        default=None,
        help=(
            "Optional isolated SaberOps owner profile. The profile gets its own "
            "state/config/cache namespace; project and model setup then happens in the UI."
        ),
    )
    ui_parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )

    # orch quota set|list|enable
    quota_parser = subparsers.add_parser(
        "quota",
        help="Manage owner-supplied quota state for quota-aware routing.",
    )
    quota_sub = quota_parser.add_subparsers(dest="quota_command", required=True)

    quota_set = quota_sub.add_parser("set", help="Set quota state for a provider pool.")
    quota_set.add_argument("provider", type=str, help="Provider name (e.g. 'codex').")
    quota_set.add_argument("pool", type=str, help="Pool name (e.g. 'weekly').")
    quota_set.add_argument(
        "--remaining",
        type=_percent_arg,
        required=True,
        help="Remaining quota percentage (0-100; a trailing %% is accepted).",
    )
    quota_set.add_argument(
        "--reset-at",
        type=str,
        default=None,
        help="Optional quota reset timestamp.",
    )
    quota_set.add_argument(
        "--window",
        type=str,
        default=None,
        help=(
            "Window the reading measures (e.g. 'weekly' or '5h'). Without it a "
            "window-named pool records its own window; otherwise the reading "
            "applies to every window."
        ),
    )
    quota_set.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )

    quota_list = quota_sub.add_parser("list", help="List quota state.")
    quota_list.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )

    quota_enable = quota_sub.add_parser(
        "enable",
        help="Explicitly re-enable automatic routing for a provider pool.",
    )
    quota_enable.add_argument("provider", type=str, help="Provider name (e.g. 'codex').")
    quota_enable.add_argument("pool", type=str, help="Pool name (e.g. 'weekly').")
    quota_enable.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database.",
    )

    notifications_parser = subparsers.add_parser("notifications", help="Manage desktop notices.")
    notifications_sub = notifications_parser.add_subparsers(dest="notifications_command", required=True)
    notifications_show = notifications_sub.add_parser("show", help="Show desktop notice settings.")
    notifications_show.add_argument("--json", action="store_true", help="JSON output")
    notifications_set = notifications_sub.add_parser("set", help="Set desktop notices on or off.")
    notifications_set.add_argument("value", choices=("on", "off"))

    # orch routing show|validate|init|migrate|add|remove|move|reorder
    routing_parser = subparsers.add_parser(
        "routing",
        help="Manage routing configuration (show/validate/init/migrate/add/remove/move/reorder).",
    )
    routing_sub = routing_parser.add_subparsers(dest="routing_command", required=True)
    routing_show = routing_sub.add_parser("show", help="Show effective routing.")
    routing_show.add_argument("--json", action="store_true", help="JSON output")
    routing_sub.add_parser("validate", help="Validate routing config.")
    routing_init = routing_sub.add_parser("init", help="Initialize user routing config.")
    routing_init.add_argument("--force", action="store_true", help="Overwrite existing file.")
    routing_migrate = routing_sub.add_parser(
        "migrate", help="Migrate an old routing file (schema 1/2 or retired roles) to the build route."
    )
    routing_migrate.add_argument(
        "--write", action="store_true", help="Write the migrated schema-3 file (with backup)."
    )
    routing_add = routing_sub.add_parser("add", help="Add a candidate to a role chain.")
    routing_add.add_argument("role", type=str, help="Role: build or strong_start (a retired name migrates to build).")
    routing_add.add_argument("candidate_id", type=str, help="Candidate id (provider/model).")
    routing_add.add_argument(
        "--group", type=int, default=None, help="1-based group to append into."
    )
    routing_remove = routing_sub.add_parser(
        "remove", help="Remove a candidate from a role chain."
    )
    routing_remove.add_argument("role", type=str, help="Role: build or strong_start (a retired name migrates to build).")
    routing_remove.add_argument("candidate_id", type=str, help="Candidate id (provider/model).")
    routing_move = routing_sub.add_parser("move", help="Move a fallback group one place.")
    routing_move.add_argument("role", type=str, help="Role: build or strong_start (a retired name migrates to build).")
    routing_move.add_argument("group", type=int, help="1-based group number.")
    routing_move.add_argument("direction", type=str, choices=["up", "down"])
    routing_reorder = routing_sub.add_parser(
        "reorder", help="Reorder a role's fallback groups (a permutation)."
    )
    routing_reorder.add_argument("role", type=str, help="Role: build or strong_start (a retired name migrates to build).")
    routing_reorder.add_argument("order", type=int, nargs="+", help="1-based group numbers.")
    routing_suggest = routing_sub.add_parser(
        "suggest",
        help="Suggest a default build route per discovered, billing-confirmed provider.",
    )
    routing_suggest.add_argument(
        "--provider", type=str, default=None, help="Filter suggestions to one provider."
    )
    routing_suggest.add_argument("--json", action="store_true", help="JSON output")
    routing_accept_default = routing_sub.add_parser(
        "accept-default",
        help="Accept the suggested default build route(s) into the BUILD chain.",
    )
    routing_accept_default.add_argument(
        "--provider", type=str, default=None, help="Accept only the named provider's default."
    )
    routing_accept_default.add_argument("--json", action="store_true", help="JSON output")

    # orch mode show|set|clear|set-host-access
    mode_parser = subparsers.add_parser(
        "mode",
        help="Show or switch the owner mode (ask-me, critical-only, away).",
    )
    mode_sub = mode_parser.add_subparsers(dest="mode_command", required=True)

    mode_show = mode_sub.add_parser(
        "show", help="Show the effective owner mode, its limits and each decision."
    )
    mode_show.add_argument("--json", action="store_true", help="JSON output")

    mode_set = mode_sub.add_parser(
        "set", help="Persist the owner mode (owner-only; it never widens a permission)."
    )
    mode_set.add_argument(
        "mode",
        choices=[mode.value for mode in OWNER_MODE_ORDER],
        type=str,
        help="Exact owner mode id: " + ", ".join(m.value for m in OWNER_MODE_ORDER) + ".",
    )
    mode_set.add_argument(
        "--until",
        default=None,
        help=(
            "Optional ISO-8601 end time with timezone or a duration such as "
            "30m, 2h or 1d; away only."
        ),
    )
    mode_set.add_argument(
        "--max-jobs",
        dest="max_jobs",
        type=int,
        default=None,
        help="Optional away-mode job budget; away needs this or --until.",
    )
    mode_set.add_argument("--json", action="store_true", help="JSON output")

    mode_clear = mode_sub.add_parser(
        "clear", help="Remove the saved owner mode (ask-me applies)."
    )
    mode_clear.add_argument("--json", action="store_true", help="JSON output")

    mode_host = mode_sub.add_parser(
        "set-host-access", help="Persist governed or unrestricted technical host access."
    )
    mode_host.add_argument("mode", choices=[mode.value for mode in HostAccessMode], type=str)
    mode_host.add_argument("--json", action="store_true", help="JSON output")

    mode_request = mode_sub.add_parser(
        "request",
        help=(
            "Create a pending mode change and print its confirmation code on this "
            "terminal (a looser switch without a chat hook)."
        ),
    )
    mode_request.add_argument(
        "mode",
        choices=[mode.value for mode in OWNER_MODE_ORDER],
        type=str,
        help="Exact owner mode id: " + ", ".join(m.value for m in OWNER_MODE_ORDER) + ".",
    )
    mode_request.add_argument(
        "--until",
        default=None,
        help=(
            "Optional ISO-8601 end time with timezone or a duration such as "
            "30m, 2h or 1d; away only."
        ),
    )
    mode_request.add_argument(
        "--max-jobs", dest="max_jobs", type=int, default=None,
        help="Optional away-mode job budget; away needs this or --until.",
    )

    mode_confirm = mode_sub.add_parser(
        "confirm", help="Apply a pending mode change with the code shown on this terminal."
    )
    mode_confirm.add_argument("code", help="The code `orch mode request` printed.")

    mode_hook = mode_sub.add_parser(
        "hook", help="Run or install the typed-command hook on the owner's chat message."
    )
    mode_hook_sub = mode_hook.add_subparsers(dest="mode_hook_command", required=True)
    hook_run = mode_hook_sub.add_parser(
        "run", help="Handle one hook payload from stdin (installed in the CLI's settings)."
    )
    hook_run.add_argument(
        "--cli", required=True, choices=[row.cli for row in HOOK_SUPPORT], type=str
    )
    hook_install = mode_hook_sub.add_parser(
        "install", help="Merge SaberOps's hook into the CLI's own settings file."
    )
    hook_install.add_argument(
        "--cli", required=True, choices=[row.cli for row in HOOK_SUPPORT], type=str
    )
    hook_install.add_argument("--dry-run", action="store_true", help="Show the change without writing.")
    hook_remove = mode_hook_sub.add_parser(
        "remove", help="Remove only SaberOps's hook entry from the CLI's settings file."
    )
    hook_remove.add_argument(
        "--cli", required=True, choices=[row.cli for row in HOOK_SUPPORT], type=str
    )
    hook_support_parser = mode_hook_sub.add_parser(
        "support", help="Show which planner CLIs have an owner-prompt hook."
    )
    hook_support_parser.add_argument("--json", action="store_true", help="JSON output")

    # orch away show|grant|revoke|policy|summary|reset-breaker
    away_parser = subparsers.add_parser(
        "away",
        help="Owner-authored standing decisions, away preflight and return summary.",
    )
    away_sub = away_parser.add_subparsers(dest="away_command", required=True)

    away_show = away_sub.add_parser(
        "show", help="Show the away policy, standing decisions and return summary."
    )
    away_show.add_argument("--json", action="store_true", help="JSON output")

    away_grant = away_sub.add_parser(
        "grant", help="Author one exact-scope, bounded standing decision (owner only)."
    )
    away_grant.add_argument("--repo", default=".", help="Repository the task belongs to.")
    away_grant.add_argument("--task", required=True, help="Exact task (job) id.")
    away_grant.add_argument("--key", default=None, help="Exact decision key identifier.")
    away_grant.add_argument(
        "--question-key", default=None, help="Owner question key to answer exactly."
    )
    away_grant.add_argument("--words", required=True, help="The owner's exact words.")
    away_grant.add_argument("--id", default=None, help="Optional standing decision id.")
    away_grant.add_argument(
        "--path",
        action="append",
        default=[],
        help="Repository-relative path (repeatable; never absolute and never '.')",
    )
    away_grant.add_argument("--expires-at", default=None, help="Absolute ISO-8601 end time.")
    away_grant.add_argument("--ttl-turns", type=int, default=None, help="Turn-bounded grant.")
    away_grant.add_argument(
        "--granted-at-turn", type=int, default=None, help="Turn the ttl window starts from."
    )
    away_grant.add_argument("--json", action="store_true", help="JSON output")

    away_revoke = away_sub.add_parser("revoke", help="Revoke one standing decision (owner only).")
    away_revoke.add_argument("standing_decision_id", help="Exact standing decision id.")
    away_revoke.add_argument("--json", action="store_true", help="JSON output")

    away_policy = away_sub.add_parser(
        "policy", help="Show, set or clear the away preflight limits (owner only)."
    )
    away_policy_sub = away_policy.add_subparsers(dest="away_policy_command", required=True)
    away_policy_show = away_policy_sub.add_parser("show", help="Show the away preflight policy.")
    away_policy_show.add_argument("--json", action="store_true", help="JSON output")
    away_policy_set = away_policy_sub.add_parser(
        "set", help="Persist the budget, wall clock, worker cap and authorized paths."
    )
    away_policy_set.add_argument("--budget-units", type=int, required=True)
    away_policy_set.add_argument("--wall-clock-seconds", type=int, required=True)
    away_policy_set.add_argument("--worker-cap", type=int, required=True)
    away_policy_set.add_argument(
        "--path",
        action="append",
        default=[],
        required=True,
        help=(
            "Repository-relative path the run may touch, e.g. src (repeatable; "
            "never absolute and never '.')"
        ),
    )
    away_policy_set.add_argument("--json", action="store_true", help="JSON output")
    away_policy_clear = away_policy_sub.add_parser("clear", help="Remove the away policy.")
    away_policy_clear.add_argument("--json", action="store_true", help="JSON output")

    away_summary = away_sub.add_parser(
        "summary", help="Print the durable 'while you were away' summary."
    )
    away_summary.add_argument("--json", action="store_true", help="JSON output")

    away_reset = away_sub.add_parser(
        "reset-breaker", help="Owner-only clear of a halted away circuit breaker."
    )
    away_reset.add_argument("--project", default=None, help="Exact away project scope id.")
    away_reset.add_argument("--repo", default=None, help="Repository to resolve instead.")
    away_reset.add_argument("--json", action="store_true", help="JSON output")
    # orch pause / orch resume
    pause_parser = subparsers.add_parser(
        "pause",
        help="Stop all work now: start nothing new and park running workers.",
    )
    pause_parser.add_argument(
        "--reason", default=None, help="Optional short reason recorded with the pause."
    )
    pause_parser.add_argument(
        "--show", action="store_true", help="Show the work gate instead of pausing."
    )
    pause_parser.add_argument("--json", action="store_true", help="JSON output")

    resume_parser = subparsers.add_parser(
        "resume",
        help="Confirm resume: clear the pause and hand parked work back to the scheduler.",
    )
    resume_parser.add_argument("--json", action="store_true", help="JSON output")

    # orch reviewer show|select|clear
    reviewer_parser = subparsers.add_parser(
        "reviewer",
        help="Manage the owner-selected exact reviewer binding (show/select/clear).",
    )
    reviewer_sub = reviewer_parser.add_subparsers(dest="reviewer_command", required=True)
    reviewer_show = reviewer_sub.add_parser(
        "show", help="Show the reviewer selection and the eligible bindings."
    )
    reviewer_show.add_argument("--json", action="store_true", help="JSON output")
    reviewer_select = reviewer_sub.add_parser(
        "select", help="Persist the owner's exact reviewer binding choice."
    )
    reviewer_select.add_argument(
        "binding_id",
        type=str,
        help="Exact REVIEWER-role binding id from 'orch reviewer show'.",
    )
    reviewer_select.add_argument("--json", action="store_true", help="JSON output")
    reviewer_clear = reviewer_sub.add_parser(
        "clear", help="Remove the reviewer selection (legacy review ladder applies)."
    )
    reviewer_clear.add_argument("--json", action="store_true", help="JSON output")

    # orch access list|show|add|test|discover|verify-model
    access_parser = subparsers.add_parser(
        "access",
        help="Manage CLI account connections (list/show/test/discover/verify-model).",
    )
    access_sub = access_parser.add_subparsers(dest="access_command", required=True)
    access_list = access_sub.add_parser("list", help="List connections with readiness.")
    access_list.add_argument("--json", action="store_true", help="JSON output")
    access_show = access_sub.add_parser("show", help="Show one connection and its evidence.")
    access_show.add_argument("connection_id", type=str, help="Connection id.")
    access_show.add_argument("--json", action="store_true", help="JSON output")
    access_test = access_sub.add_parser(
        "test", help="Verify one connection (non-inference status check only)."
    )
    access_test.add_argument("connection_id", type=str, help="Connection id.")
    access_test.add_argument("--json", action="store_true", help="JSON output")
    access_discover = access_sub.add_parser(
        "discover", help="Discover the models one connection enumerates (evidence only)."
    )
    access_discover.add_argument("connection_id", type=str, help="Connection id.")
    access_discover.add_argument("--json", action="store_true", help="JSON output")
    access_verify = access_sub.add_parser(
        "verify-model",
        help="Explicit bounded model check for one account connection (owner-authorized).",
    )
    access_verify.add_argument("connection_id", type=str, help="Connection id.")
    access_verify.add_argument(
        "--model", type=str, required=True, help="Exact current catalog model id."
    )
    access_verify.add_argument("--json", action="store_true", help="JSON output")

    # orch plans show|validate + orch posture show|verify
    plans_parser = subparsers.add_parser(
        "plans",
        help="Show or validate the plan registry (accounts, pools, postures).",
    )
    plans_sub = plans_parser.add_subparsers(dest="plans_command", required=True)
    plans_show = plans_sub.add_parser("show", help="Show effective plans with sources.")
    plans_show.add_argument("--json", action="store_true", help="JSON output")
    plans_validate = plans_sub.add_parser("validate", help="Validate plans.")
    plans_validate.add_argument(
        "--file", type=str, default=None, help="Control-plane document to validate."
    )
    plans_validate.add_argument("--json", action="store_true", help="JSON output")

    posture_parser = subparsers.add_parser(
        "posture",
        help="Show or verify billing posture (show/verify).",
    )
    posture_sub = posture_parser.add_subparsers(dest="posture_command", required=True)
    posture_show = posture_sub.add_parser(
        "show", help="Show per-selector posture state."
    )
    posture_show.add_argument("--json", action="store_true", help="JSON output")
    posture_verify = posture_sub.add_parser(
        "verify", help="Record the owner's re-verification of one selector."
    )
    posture_verify.add_argument("selector", type=str, help="Posture selector.")
    posture_verify.add_argument(
        "--url",
        dest="urls",
        action="append",
        default=[],
        metavar="URL",
        help="Policy URL; repeat for multiple URLs.",
    )
    posture_verify.add_argument("--note", type=str, default=None, help="Owner note.")
    posture_verify.add_argument(
        "--class",
        dest="posture_class",
        type=str,
        choices=["A", "B", "C", "D", "X"],
        default=None,
        help="Posture class (required for a new selector or a class change).",
    )
    posture_verify.add_argument(
        "--date",
        type=str,
        default=None,
        help="Verification date YYYY-MM-DD (default: today, local).",
    )
    posture_verify.add_argument(
        "--ttl-days",
        dest="ttl_days",
        type=int,
        default=None,
        help="Make this confirmation expire after N days (1-90). Default: never expires.",
    )
    posture_verify.add_argument("--json", action="store_true", help="JSON output")

    provider_parser = subparsers.add_parser(
        "provider",
        help="Show, allow, or block worker providers (show/allow/block).",
    )
    provider_sub = provider_parser.add_subparsers(dest="provider_command", required=True)
    provider_show = provider_sub.add_parser(
        "show", help="Show effective provider allow/block policy."
    )
    provider_show.add_argument("--json", action="store_true", help="JSON output")
    provider_allow = provider_sub.add_parser(
        "allow", help="Allow a worker provider in the owner control-plane policy."
    )
    provider_allow.add_argument("provider", type=str, help="Provider name (e.g. 'codex', 'anthropic').")
    provider_allow.add_argument("--json", action="store_true", help="JSON output")
    provider_block = provider_sub.add_parser(
        "block", help="Block (disable) a worker provider in the owner control-plane policy."
    )
    provider_block.add_argument("provider", type=str, help="Provider name (e.g. 'codex', 'anthropic').")
    provider_block.add_argument(
        "--reason",
        type=str,
        default=None,
        help="Optional owner reason recorded alongside the disabled state.",
    )
    provider_block.add_argument("--json", action="store_true", help="JSON output")

    # orch vendor status|check|smoke|pin|unpin|smoke-model (ADR-0031).
    vendor_parser = subparsers.add_parser(
        "vendor",
        help="Vendor CLI health after an update: status, check, smoke, pin.",
    )
    vendor_parser.add_argument("--db", type=str, default=None, help="Owner database path.")
    vendor_sub = vendor_parser.add_subparsers(dest="vendor_command", required=True)
    vendor_status = vendor_sub.add_parser("status", help="Show each vendor CLI's verdict.")
    vendor_status.add_argument("--db", type=str, default=argparse.SUPPRESS)
    vendor_status.add_argument("--json", action="store_true", help="JSON output")
    vendor_check = vendor_sub.add_parser(
        "check", help="Run the allowlisted interface check and the smoke prompt now."
    )
    vendor_check.add_argument("--db", type=str, default=argparse.SUPPRESS)
    vendor_check.add_argument(
        "--vendor", choices=("codex", "claude", "opencode"), default=None
    )
    vendor_check.add_argument(
        "--force", action="store_true", help="Re-check an already verified vendor."
    )
    vendor_check.add_argument("--json", action="store_true", help="JSON output")
    vendor_smoke = vendor_sub.add_parser(
        "smoke", help="Turn the automatic smoke prompt on or off."
    )
    vendor_smoke.add_argument("state", choices=("on", "off"))
    vendor_smoke.add_argument("--db", type=str, default=argparse.SUPPRESS)
    vendor_pin = vendor_sub.add_parser(
        "pin", help="Pin a vendor CLI version (warn instead of adapting)."
    )
    vendor_pin.add_argument("vendor", choices=("codex", "claude", "opencode"))
    vendor_pin.add_argument("version", type=str)
    vendor_pin.add_argument("--db", type=str, default=argparse.SUPPRESS)
    vendor_unpin = vendor_sub.add_parser("unpin", help="Clear a vendor CLI version pin.")
    vendor_unpin.add_argument("vendor", choices=("codex", "claude", "opencode"))
    vendor_unpin.add_argument("--db", type=str, default=argparse.SUPPRESS)
    vendor_smoke_model = vendor_sub.add_parser(
        "smoke-model", help="Name the plan model the smoke prompt uses for a vendor."
    )
    vendor_smoke_model.add_argument("vendor", choices=("codex", "claude", "opencode"))
    vendor_smoke_model.add_argument("model", type=str)
    vendor_smoke_model.add_argument("--db", type=str, default=argparse.SUPPRESS)

    # orch self-update: reinstall only from an accepted, green commit.
    self_update_parser = subparsers.add_parser(
        "self-update",
        help="Reinstall orch from an accepted commit that passed the full gate.",
    )
    self_update_parser.add_argument("--repo", type=str, default=None)
    self_update_parser.add_argument("--target", type=str, default="main")
    self_update_parser.add_argument("--commit", type=str, default=None)
    self_update_parser.add_argument("--db", type=str, default=None)
    self_update_parser.add_argument("--json", action="store_true", help="JSON output")

    # orch questions ask|list|show|answer|defer|moot|standing-rules|audit
    # (Q-1 owner question queue).
    questions_parser = subparsers.add_parser(
        "questions",
        help="Owner question queue: ask, answer (verbatim), defer, moot and report (Q-1).",
    )
    questions_sub = questions_parser.add_subparsers(dest="questions_command", required=True)

    def _add_store_arg(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--store",
            type=str,
            default=None,
            help=(
                "Path to the question document (default: "
                "$XDG_STATE_HOME/saberops/questions.json)."
            ),
        )

    questions_ask = questions_sub.add_parser(
        "ask",
        help="Raise one keyed question with its five-part escalation.",
    )
    questions_ask.add_argument("--key", type=str, required=True, help="Idempotency key.")
    questions_ask.add_argument("--subject", type=str, required=True, help="The question.")
    questions_ask.add_argument(
        "--kind", type=str, required=True, help="Question kind (groups standing rules)."
    )
    questions_ask.add_argument(
        "--decision-class",
        dest="decision_class",
        type=str,
        required=True,
        choices=[item.value for item in DecisionClass],
        help="Decision class; the answerable authority is derived from it.",
    )
    questions_ask.add_argument(
        "--role",
        type=str,
        required=True,
        choices=[item.value for item in AskRole],
        help="Role raising the question.",
    )
    questions_ask.add_argument(
        "--by", dest="raised_by", type=str, required=True, help="Actor raising it."
    )
    questions_ask.add_argument("--scope", type=str, default=None, help="Scope it belongs to.")
    questions_ask.add_argument("--run-id", dest="run_id", type=str, default=None)
    questions_ask.add_argument(
        "--blocks",
        action="append",
        default=[],
        metavar="SCOPE",
        help="What the question blocks; repeat for multiple.",
    )
    questions_ask.add_argument(
        "--option",
        dest="options",
        action="append",
        default=[],
        metavar="OPTION",
        help="An allowed answer option; repeat for multiple.",
    )
    questions_ask.add_argument("--default-option", dest="default_option", type=str, default=None)
    questions_ask.add_argument(
        "--supersedes", type=str, default=None, help="Question id/key this one supersedes."
    )
    questions_ask.add_argument(
        "--escalate",
        action="store_true",
        help=(
            "Mark this otherwise-routine question critical; the orchestrator can "
            "add criticality but never remove it."
        ),
    )
    questions_ask.add_argument(
        "--requirement", type=str, required=True, help="Escalation 1/5: forcing requirement."
    )
    questions_ask.add_argument(
        "--expansion",
        dest="proposed_expansion",
        type=str,
        required=True,
        help="Escalation 2/5: proposed expansion.",
    )
    questions_ask.add_argument(
        "--smallest",
        dest="smallest_compliant",
        type=str,
        required=True,
        help="Escalation 3/5: smallest compliant option.",
    )
    questions_ask.add_argument(
        "--consequences",
        type=str,
        required=True,
        help="Escalation 4/5: concrete consequences.",
    )
    questions_ask.add_argument(
        "--recommendation",
        type=str,
        required=True,
        help="Escalation 5/5: Orchestrator recommendation.",
    )
    questions_ask.add_argument("--json", action="store_true", help="JSON output")
    _add_store_arg(questions_ask)

    questions_list = questions_sub.add_parser("list", help="List questions with their status.")
    questions_list.add_argument(
        "--status",
        type=str,
        default=None,
        choices=[item.value for item in QuestionStatus],
        help="Restrict to one status.",
    )
    questions_list.add_argument(
        "--as-of",
        dest="as_of",
        type=str,
        default=None,
        help="Reference date YYYY-MM-DD (default: today) for deferred resurfacing.",
    )
    questions_list.add_argument("--run-id", dest="run_id", type=str, default=None)
    questions_list.add_argument("--json", action="store_true", help="JSON output")
    _add_store_arg(questions_list)

    questions_show = questions_sub.add_parser("show", help="Show one question in full.")
    questions_show.add_argument("ref", type=str, help="Question key or id.")
    questions_show.add_argument(
        "--as-of", dest="as_of", type=str, default=None, help="Reference date YYYY-MM-DD."
    )
    questions_show.add_argument("--json", action="store_true", help="JSON output")
    _add_store_arg(questions_show)

    questions_answer = questions_sub.add_parser(
        "answer", help="Answer a question, storing the owner's exact words."
    )
    questions_answer.add_argument("ref", type=str, help="Question key or id.")
    questions_answer.add_argument(
        "--words", type=str, required=True, help="The owner's exact words (stored verbatim)."
    )
    questions_answer.add_argument(
        "--authority",
        type=str,
        default="owner",
        choices=["owner", "plan"],
        help="Answer authority (default: owner; 'plan' is the planning session).",
    )
    questions_answer.add_argument("--by", dest="answered_by", type=str, default=None)
    questions_answer.add_argument(
        "--role", type=str, default=None, choices=[item.value for item in AskRole]
    )
    questions_answer.add_argument("--chosen-option", dest="chosen_option", type=str, default=None)
    questions_answer.add_argument(
        "--evidence", type=str, default=None, help="Required for a planner-alone answer."
    )
    questions_answer.add_argument(
        "--rejected-alternative",
        dest="rejected_alternative",
        type=str,
        default=None,
        help="Required for a planner-alone answer.",
    )
    questions_answer.add_argument(
        "--cost-if-wrong",
        dest="cost_if_wrong",
        type=str,
        default=None,
        help="Optional: what a wrong answer would cost.",
    )
    questions_answer.add_argument("--json", action="store_true", help="JSON output")
    _add_store_arg(questions_answer)

    questions_defer = questions_sub.add_parser(
        "defer", help="Defer a question until a date; it resurfaces then."
    )
    questions_defer.add_argument("ref", type=str, help="Question key or id.")
    questions_defer.add_argument("--until", type=str, required=True, help="Resurface date YYYY-MM-DD.")
    questions_defer.add_argument("--by", dest="deferred_by", type=str, default="owner")
    questions_defer.add_argument(
        "--role",
        type=str,
        default="OWNER",
        choices=[AskRole.OWNER.value, AskRole.PLAN.value],
    )
    questions_defer.add_argument("--note", type=str, default="")
    questions_defer.add_argument("--json", action="store_true", help="JSON output")
    _add_store_arg(questions_defer)

    questions_moot = questions_sub.add_parser(
        "moot", help="Close a question as moot on explicit evidence."
    )
    questions_moot.add_argument("ref", type=str, help="Question key or id.")
    questions_moot.add_argument(
        "--evidence", type=str, required=True, help="Evidence proving the question is moot."
    )
    questions_moot.add_argument("--by", dest="closed_by", type=str, default="owner")
    questions_moot.add_argument(
        "--role",
        type=str,
        default=AskRole.OWNER.value,
        choices=[
            AskRole.OWNER.value,
            AskRole.PLAN.value,
            AskRole.ENGINE.value,
        ],
    )
    questions_moot.add_argument("--json", action="store_true", help="JSON output")
    _add_store_arg(questions_moot)

    questions_standing = questions_sub.add_parser(
        "standing-rules",
        help="Propose CFG-1 standing rules from repeated same-kind owner answers.",
    )
    questions_standing.add_argument(
        "--threshold", type=int, default=STANDING_RULE_THRESHOLD, help="Repeat count (default: 3)."
    )
    questions_standing.add_argument("--json", action="store_true", help="JSON output")
    _add_store_arg(questions_standing)

    questions_audit = questions_sub.add_parser(
        "audit", help="Audit list of every Orchestrator-alone decision."
    )
    questions_audit.add_argument("--json", action="store_true", help="JSON output")
    _add_store_arg(questions_audit)

    # orch job submit|get|list|cancel (job queue; each command calls
    # exactly one service function in saberops.jobs.service).
    job_parser = subparsers.add_parser(
        "job",
        help="Submit and inspect durable jobs (queue until the scheduler lands).",
    )
    job_sub = job_parser.add_subparsers(dest="job_command", required=True)
    job_submit = job_sub.add_parser("submit", help="Submit one job.")
    job_submit.add_argument("--repo", type=str, required=True, help="Path to git work tree.")
    job_submit.add_argument("--goal", type=str, required=True, help="Work to be done.")
    job_submit.add_argument("--acceptance", type=str, default=None, help="Acceptance text.")
    job_submit.add_argument(
        "--base-ref", type=str, default="HEAD", help="Base ref resolved to a commit."
    )
    job_submit.add_argument(
        "--role",
        type=str,
        default="WORKER",
        choices=["PLAN", "BUILD", "CHECK"],
        help="Job role (only BUILD is dispatchable; repair runs on the build route).",
    )
    job_submit.add_argument(
        "--kind",
        type=str,
        default="BUILD",
        choices=["BUILD", "SCOUT"],
        help=(
            "Job kind: BUILD (default) delivers a candidate; SCOUT investigates "
            "read-only and delivers a report with no gate, review or acceptance."
        ),
    )
    job_submit.add_argument(
        "--effort", type=str, default=None, choices=["low", "medium", "high"]
    )
    job_submit.add_argument(
        "--capability",
        dest="capabilities",
        action="append",
        default=[],
        metavar="NAME",
        help="Required capability; repeat for multiple.",
    )
    job_submit.add_argument("--read-only", action="store_true", help="Require read-only.")
    job_submit.add_argument(
        "--family-include",
        dest="family_include",
        action="append",
        default=[],
        metavar="F",
        help="Model family allowlist entry; repeat for multiple.",
    )
    job_submit.add_argument(
        "--family-exclude",
        dest="family_exclude",
        action="append",
        default=[],
        metavar="F",
        help="Model family denylist entry; repeat for multiple.",
    )
    job_submit.add_argument("--size", type=str, default=None, choices=["S", "M", "L"])
    job_submit.add_argument(
        "--difficulty",
        type=str,
        default=None,
        choices=["routine", "hard"],
        help=(
            "How hard the task is (default: routine). 'hard' starts on the "
            "build route's strong-start chain, under quota and the routing ceiling."
        ),
    )
    job_submit.add_argument(
        "--priority",
        type=str,
        default="NORMAL",
        choices=["URGENT", "NORMAL", "BACKGROUND"],
    )
    job_submit.add_argument("--deadline", type=str, default=None, help="Aware ISO-8601.")
    job_submit.add_argument("--not-before", type=str, default=None, help="Aware ISO-8601.")
    job_submit.add_argument(
        "--depends-on",
        dest="depends_on",
        action="append",
        default=[],
        metavar="JOB_ID",
        help="Start only after this job is accepted; repeat for multiple.",
    )
    job_submit.add_argument("--idempotency-key", type=str, default=None)
    job_submit.add_argument(
        "--owns",
        dest="owns",
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "Declared edit scope: a repository-relative path the owner allows; "
            "repeat for multiple. Evidence only, like a plan lane's owns."
        ),
    )
    job_submit.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    job_submit.add_argument("--json", action="store_true", help="JSON output")
    job_get = job_sub.add_parser("get", help="Show one job.")
    job_get.add_argument("job_id", type=str, help="Job identifier.")
    job_get.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    job_get.add_argument("--json", action="store_true", help="JSON output")
    job_list = job_sub.add_parser("list", help="List jobs in queue order.")
    job_list.add_argument(
        "--state",
        type=str,
        default=None,
        choices=["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"],
    )
    job_list.add_argument("--limit", type=int, default=50, help="Max jobs (default: 50).")
    job_list.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    job_list.add_argument("--json", action="store_true", help="JSON output")
    job_cancel = job_sub.add_parser("cancel", help="Cancel one job.")
    job_cancel.add_argument("job_id", type=str, help="Job identifier.")
    job_cancel.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    job_cancel.add_argument("--json", action="store_true", help="JSON output")
    job_note = job_sub.add_parser(
        "note",
        help="Send one durable steering note; delivered at the next worker attempt.",
    )
    job_note.add_argument("job_id", type=str, help="Job identifier.")
    job_note.add_argument(
        "--text",
        type=str,
        required=True,
        help="Correction for the worker; delivered at the next attempt boundary.",
    )
    job_note.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    job_note.add_argument("--json", action="store_true", help="JSON output")
    job_notes = job_sub.add_parser("notes", help="List steering notes recorded for a job.")
    job_notes.add_argument("job_id", type=str, help="Job identifier.")
    job_notes.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    job_notes.add_argument("--json", action="store_true", help="JSON output")
    job_redirect = job_sub.add_parser(
        "redirect",
        help=(
            "Stop the running attempt, keep its work and continue with your correction "
            "(the note travels in the continuation attempt's prompt)."
        ),
    )
    job_redirect.add_argument("job_id", type=str, help="Job identifier (must be RUNNING).")
    job_redirect.add_argument(
        "--text",
        type=str,
        required=True,
        help="Correction for the continuation attempt.",
    )
    job_redirect.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    job_redirect.add_argument("--json", action="store_true", help="JSON output")
    job_note_discard = job_sub.add_parser(
        "note-discard",
        help="Drop one undelivered steering note so it no longer blocks acceptance.",
    )
    job_note_discard.add_argument("note_id", type=int, help="Steering note identifier.")
    job_note_discard.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    job_note_discard.add_argument("--json", action="store_true", help="JSON output")

    # orch scheduler run [--once] [--interval-seconds INT]
    scheduler_parser = subparsers.add_parser(
        "scheduler",
        help="Run the pacing scheduler loop.",
    )
    scheduler_sub = scheduler_parser.add_subparsers(
        dest="scheduler_command", required=True
    )
    scheduler_run = scheduler_sub.add_parser("run", help="Run the pacing scheduler loop.")
    scheduler_run.add_argument(
        "--once", action="store_true", help="Run one scheduler tick and exit."
    )
    scheduler_run.add_argument(
        "--interval-seconds",
        type=float,
        default=2.0,
        help="Seconds between ticks (default: 2.0).",
    )
    scheduler_run.add_argument(
        "--max-concurrent",
        type=_positive_int_arg,
        default=None,
        metavar="N",
        help=(
            "Lower the effective owner global ceiling on concurrently RUNNING"
            " top-level jobs for this run (aggregate admission only; cannot"
            " raise the owner-configured ceiling)."
        ),
    )
    scheduler_run.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    scheduler_run.add_argument("--json", action="store_true", help="JSON output")
    scheduler_start = scheduler_sub.add_parser(
        "start",
        help="Start the scheduler in the background and return.",
    )
    scheduler_start.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    scheduler_start.add_argument("--json", action="store_true", help="JSON output")
    scheduler_status = scheduler_sub.add_parser(
        "status",
        help="Report whether the scheduler runs, its last tick and its last error.",
    )
    scheduler_status.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    scheduler_status.add_argument("--json", action="store_true", help="JSON output")

    # orch config show | set NAME=VALUE ... | clear NAME ...
    config_parser = subparsers.add_parser(
        "config",
        help="Show or change owner-approved workflow settings.",
    )
    config_sub = config_parser.add_subparsers(dest="config_command", required=True)
    config_show = config_sub.add_parser(
        "show", help="Show the effective owner-approved workflow settings."
    )
    config_show.add_argument("--json", action="store_true", help="JSON output")
    config_set = config_sub.add_parser(
        "set",
        help=(
            "Set workflow settings (NAME=VALUE; NAME=none clears an optional"
            " ceiling) and record the owner approval."
        ),
    )
    config_set.add_argument(
        "changes",
        nargs="+",
        metavar="NAME=VALUE",
        help="One or more setting assignments, e.g. max_concurrent_tasks=2.",
    )
    config_set.add_argument(
        "--rationale",
        type=str,
        default="owner workflow setting change",
        help="Recorded rationale for the approved decision.",
    )
    config_set.add_argument("--json", action="store_true", help="JSON output")
    config_clear = config_sub.add_parser(
        "clear", help="Clear one or both optional concurrency ceilings."
    )
    config_clear.add_argument(
        "settings",
        nargs="+",
        choices=list(_OPTIONAL_CONCURRENCY_SETTINGS),
        metavar="NAME",
        help="Optional ceiling to clear.",
    )
    config_clear.add_argument(
        "--rationale",
        type=str,
        default="owner cleared an optional concurrency ceiling",
        help="Recorded rationale for the approved decision.",
    )
    config_clear.add_argument("--json", action="store_true", help="JSON output")

    # orch capacity show [--json]
    capacity_parser = subparsers.add_parser(
        "capacity",
        help="Inspect ledger capacity pools and estimates (read-only).",
    )
    capacity_sub = capacity_parser.add_subparsers(
        dest="capacity_command", required=True
    )
    capacity_show = capacity_sub.add_parser(
        "show", help="Show capacity pools and ledger estimates."
    )
    capacity_show.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    capacity_show.add_argument("--json", action="store_true", help="JSON output")

    # orch retry|refresh|continue|try-worker
    retry_parser = subparsers.add_parser(
        "retry", help="Start a fresh attempt of a run's frozen task and policy."
    )
    retry_parser.add_argument("run_id", type=str, help="Run identifier (e.g. run_abc123).")
    retry_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    retry_parser.add_argument("--json", action="store_true", help="JSON output")
    refresh_parser = subparsers.add_parser(
        "refresh", help="Refresh a stale candidate onto the current target."
    )
    refresh_parser.add_argument("run_id", type=str, help="Source run identifier.")
    refresh_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    refresh_parser.add_argument("--json", action="store_true", help="JSON output")
    continue_parser = subparsers.add_parser(
        "continue", help="Continue a failed run from its immutable saved candidate."
    )
    continue_parser.add_argument("run_id", type=str, help="Run identifier (e.g. run_abc123).")
    continue_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    continue_parser.add_argument("--json", action="store_true", help="JSON output")
    try_worker_parser = subparsers.add_parser(
        "try-worker",
        help="Explicitly retry a failed run with one blocked UNKNOWN worker.",
    )
    try_worker_parser.add_argument("run_id", type=str, help="Run identifier (e.g. run_abc123).")
    try_worker_parser.add_argument(
        "--binding", type=str, required=True, help="Exact blocked worker binding id."
    )
    try_worker_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    try_worker_parser.add_argument("--json", action="store_true", help="JSON output")
    resume_job_parser = subparsers.add_parser(
        "resume-job",
        help=(
            "Resume one failed job from scratch or from its saved candidate: the one "
            "recovery verb (retry, continue and try-worker are aliases for one release)."
        ),
    )
    resume_job_parser.add_argument(
        "target_id", type=str, help="Job id, or a run id (also resumes the job that owns it)."
    )
    resume_job_parser.add_argument(
        "--from",
        dest="resume_from",
        type=str,
        choices=("scratch", "last_candidate", "last-candidate"),
        default=None,
        help="scratch: fresh attempt of the frozen task; last_candidate: continue the saved candidate.",
    )
    resume_job_parser.add_argument(
        "--note", type=str, default=None, help="Note for the next attempt (optional)."
    )
    resume_job_parser.add_argument(
        "--binding",
        type=str,
        default=None,
        help="Exact blocked UNKNOWN worker binding (the folded-in try-worker option).",
    )
    resume_job_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    resume_job_parser.add_argument("--json", action="store_true", help="JSON output")
    reject_parser = subparsers.add_parser(
        "reject",
        help=(
            "Reject a succeeded job's candidate with a note and start the corrected "
            "attempt from the saved candidate; the note is its resume note."
        ),
    )
    reject_parser.add_argument(
        "target_id", type=str, help="Job id, or a run id (also resumes the job that owns it)."
    )
    reject_parser.add_argument(
        "--note",
        type=str,
        default=None,
        help=(
            "Rejection note for the next attempt (a note already recorded on the job "
            "is delivered too). A rejection without any note is refused."
        ),
    )
    reject_parser.add_argument("--db", type=str, default=None, help="Path to SQLite database.")
    reject_parser.add_argument("--json", action="store_true", help="JSON output")

    # orch project gate-scratch show|set
    #
    # ``--repo`` is registered ONLY on the leaf subparsers
    # (``orch project gate-scratch show --repo X`` /
    # ``orch project gate-scratch set --repo X MODE``).  Registering
    # the same ``dest`` on multiple ancestor parsers shadows the
    # ancestor value at parse time and the dispatcher loses the
    # earlier parse, so the supported syntax is the leaf-position
    # form.  The accepted CLI syntax is documented accordingly.
    project_parser = subparsers.add_parser(
        "project",
        help="Project-scoped settings (gate, data policy, target branch, gate-scratch).",
    )
    project_sub = project_parser.add_subparsers(dest="project_command", required=True)

    def _add_repo_arg(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--repo",
            dest="project_repo",
            type=str,
            default=None,
            help="Absolute path to the target Git repository.",
        )

    def _add_json_arg(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--json", action="store_true", help="JSON output")

    project_show = project_sub.add_parser(
        "show",
        help="Show the effective project settings (gate, data policy, target branch, gate storage).",
    )
    _add_repo_arg(project_show)
    _add_json_arg(project_show)

    project_list = project_sub.add_parser(
        "list",
        help="List explicitly registered stable projects (Step 015 registry).",
    )
    project_list.add_argument(
        "--registry", type=str, default=None, help="Registry file path."
    )
    _add_json_arg(project_list)

    project_register = project_sub.add_parser(
        "register",
        help="Register one stable project with explicit identity (Step 015 registry).",
    )
    project_register.add_argument("--id", type=str, required=True, help="Stable project slug.")
    project_register.add_argument("--name", type=str, required=True, help="Display name.")
    project_register.add_argument("--repo", type=str, required=True, help="Repository root path.")
    project_register.add_argument("--state-dir", type=str, required=True, help="State root path.")
    project_register.add_argument(
        "--active", action="store_true", help="Activate immediately (enforces the 3-project cap)."
    )
    project_register.add_argument(
        "--registry", type=str, default=None, help="Registry file path."
    )
    _add_json_arg(project_register)

    project_active = project_sub.add_parser(
        "active",
        help="List currently active registered projects (Step 015 registry).",
    )
    project_active.add_argument(
        "--registry", type=str, default=None, help="Registry file path."
    )
    _add_json_arg(project_active)

    project_activate = project_sub.add_parser(
        "activate",
        help="Mark a registered project active (enforces the 3-project cap).",
    )
    project_activate.add_argument("--id", type=str, required=True, help="Stable project slug.")
    project_activate.add_argument(
        "--registry", type=str, default=None, help="Registry file path."
    )
    _add_json_arg(project_activate)

    project_deactivate = project_sub.add_parser(
        "deactivate",
        help="Mark a registered project inactive.",
    )
    project_deactivate.add_argument("--id", type=str, required=True, help="Stable project slug.")
    project_deactivate.add_argument(
        "--registry", type=str, default=None, help="Registry file path."
    )
    _add_json_arg(project_deactivate)

    project_set_gate = project_sub.add_parser(
        "set-gate",
        help="Persist the project's gate command (explicit owner decision).",
    )
    _add_repo_arg(project_set_gate)
    project_set_gate.add_argument(
        "gate_command",
        metavar="command",
        type=str,
        help="Exact gate command to freeze into future runs (e.g. 'make gate').",
    )

    project_clear_gate = project_sub.add_parser(
        "clear-gate",
        help="Remove the project's explicit gate command (returns to unset).",
    )
    _add_repo_arg(project_clear_gate)

    project_set_data = project_sub.add_parser(
        "set-data-policy",
        help="Persist the project's training/data-use policy (allowed|denied).",
    )
    _add_repo_arg(project_set_data)
    project_set_data.add_argument(
        "policy",
        type=str,
        choices=["allowed", "denied"],
        help="Owner decision for training/data use in future runs.",
    )

    project_set_branch = project_sub.add_parser(
        "set-target-branch",
        help="Persist the owner-selectable accept target branch.",
    )
    _add_repo_arg(project_set_branch)
    project_set_branch.add_argument(
        "branch",
        type=str,
        help="Branch name frozen as the accept target of future runs.",
    )

    project_clear_branch = project_sub.add_parser(
        "clear-target-branch",
        help="Remove the explicit accept target branch (returns to unset).",
    )
    _add_repo_arg(project_clear_branch)

    project_set_scout_route = project_sub.add_parser(
        "set-scout-route",
        help="Persist the scout-job route (cheap|build|provider/model).",
    )
    _add_repo_arg(project_set_scout_route)
    project_set_scout_route.add_argument(
        "route",
        type=str,
        help=(
            "cheap (default; each subscription's cheapest plan model), "
            "build (ordinary build route), or an exact provider/model."
        ),
    )

    project_clear_scout_route = project_sub.add_parser(
        "clear-scout-route",
        help="Remove the explicit scout route (returns to the cheap default).",
    )
    _add_repo_arg(project_clear_scout_route)

    project_notes = project_sub.add_parser(
        "notes",
        help="Show, set or clear the per-project note handed to every worker attempt.",
    )
    project_notes_sub = project_notes.add_subparsers(
        dest="project_notes_command", required=True
    )
    project_notes_show = project_notes_sub.add_parser(
        "show",
        help="Show the note that the next worker attempt will receive.",
    )
    _add_repo_arg(project_notes_show)
    _add_json_arg(project_notes_show)
    project_notes_set = project_notes_sub.add_parser(
        "set",
        help="Replace the note from a file or inline text.",
    )
    _add_repo_arg(project_notes_set)
    project_notes_set.add_argument(
        "text",
        nargs="?",
        default=None,
        help="Inline note text (omit when using --file).",
    )
    project_notes_set.add_argument(
        "--file",
        dest="notes_file",
        type=str,
        default=None,
        help="Read the note from this file ('-' reads stdin).",
    )
    project_notes_clear = project_notes_sub.add_parser(
        "clear",
        help="Remove the project note.",
    )
    _add_repo_arg(project_notes_clear)

    # Optional advisor route (off by default): a stronger plan model
    # consulted read-only on demand and never used to write code.
    project_advisor = project_sub.add_parser(
        "advisor",
        help="Show, set or turn off the optional read-only advisor route (F26).",
    )
    project_advisor_sub = project_advisor.add_subparsers(
        dest="project_advisor_command", required=True
    )
    project_advisor_show = project_advisor_sub.add_parser(
        "show",
        help="Show the advisor route and its per-job call budget.",
    )
    _add_repo_arg(project_advisor_show)
    _add_json_arg(project_advisor_show)
    project_advisor_set = project_advisor_sub.add_parser(
        "set",
        help="Set the advisor route from a plan-subscription provider and model.",
    )
    _add_repo_arg(project_advisor_set)
    project_advisor_set.add_argument(
        "provider",
        type=str,
        help="Plan-subscription provider (codex, opencode, anthropic).",
    )
    project_advisor_set.add_argument(
        "model",
        type=str,
        help="Model on that subscription (for example the strongest available model).",
    )
    project_advisor_set.add_argument(
        "--calls",
        dest="advisor_calls",
        type=int,
        default=3,
        help="Per-job advisor call budget (default 3).",
    )
    project_advisor_set.add_argument(
        "--timeout",
        dest="advisor_timeout",
        type=float,
        default=None,
        help="Per-call advisor timeout in seconds (default 600).",
    )
    _add_json_arg(project_advisor_set)
    project_advisor_off = project_advisor_sub.add_parser(
        "off",
        help="Turn the advisor off for this project (the default).",
    )
    _add_repo_arg(project_advisor_off)

    project_set_gate_state = project_sub.add_parser(
        "set-gate-state",
        help="Enable or disable the project's authoritative gate for future runs.",
    )
    _add_repo_arg(project_set_gate_state)
    project_set_gate_state.add_argument(
        "state",
        type=str,
        choices=["enabled", "disabled"],
        help="Whether the authoritative gate runs for future runs.",
    )
    _add_json_arg(project_set_gate_state)
    project_gate_scratch = project_sub.add_parser(
        "gate-scratch",
        help="Project gate temporary storage (DISK / RAM_PREFERRED / RAM_REQUIRED).",
    )
    project_gate_scratch_sub = project_gate_scratch.add_subparsers(
        dest="project_gate_scratch_command", required=True
    )
    project_gate_scratch_show = project_gate_scratch_sub.add_parser(
        "show",
        help="Show the project's persisted gate-scratch mode.",
    )
    project_gate_scratch_show.add_argument(
        "--repo",
        dest="project_repo",
        type=str,
        default=None,
        help="Absolute path to the target Git repository.",
    )
    project_gate_scratch_show.add_argument("--json", action="store_true", help="JSON output")
    project_gate_scratch_set = project_gate_scratch_sub.add_parser(
        "set",
        help="Persist the project's gate-scratch mode.",
    )
    project_gate_scratch_set.add_argument(
        "--repo",
        dest="project_repo",
        type=str,
        default=None,
        help="Absolute path to the target Git repository.",
    )
    project_gate_scratch_set.add_argument(
        "mode",
        type=str,
        choices=[mode.value for mode in GateScratchMode],
        help="Exact mode id: " + ", ".join(mode.value for mode in GateScratchMode) + ".",
    )

    # orch mcp [serve|tools] --transport stdio
    mcp_parser = subparsers.add_parser(
        "mcp",
        help="Expose the Orchestrator contract tools over MCP (stdio transport).",
        description=(
            "Serve the SaberOps Orchestrator contract tools (submit_job, get_job, "
            "catch_up, list_jobs, cancel_job, note_job, capacity, read_evidence, "
            "list_questions, answer_question, propose_config_change, list_proposals) "
            "over the Model Context Protocol. Owner-only operations are never exposed."
        ),
    )
    mcp_parser.add_argument(
        "mcp_action",
        nargs="?",
        default="serve",
        choices=["serve", "tools", "on", "off", "status", "release"],
        help=(
            "serve the MCP server (default), list the exposed tools, or switch agent "
            "access on/off (off keeps every agent registered but SaberOps offers nothing)."
        ),
    )
    mcp_parser.add_argument(
        "--profile", type=str, default=None, help="SaberOps profile whose switch/lease to use."
    )
    mcp_parser.add_argument(
        "--active",
        action="store_true",
        help="Start the session with SaberOps on (default: off until the user turns it on).",
    )
    mcp_parser.add_argument(
        "--transport",
        type=str,
        default="stdio",
        choices=["stdio"],
        help="Transport to serve (only stdio is implemented).",
    )
    mcp_parser.add_argument(
        "--holder", type=str, default=None, help="Holder PID or session id for targeted release."
    )
    mcp_parser.add_argument("--db", type=str, default=None, help="Owner database path.")
    mcp_parser.add_argument(
        "--lease", type=str, default=None, help="Orchestrator lease file path."
    )
    mcp_parser.add_argument(
        "--ledger", type=str, default=None, help="Append-only event ledger path."
    )
    mcp_parser.add_argument(
        "--questions-store", dest="questions_store", type=str, default=None
    )
    mcp_parser.add_argument(
        "--config-ledger", dest="config_ledger", type=str, default=None
    )
    mcp_parser.add_argument(
        "--cwd",
        type=str,
        default=None,
        help="Base directory used to discover the .orch/.saberops evidence roots.",
    )
    mcp_parser.add_argument("--json", action="store_true", help="JSON output (tools).")

    # orch advisor ask --question ... (worker-facing on-demand advisor, ADR-0034).
    advisor_parser = subparsers.add_parser(
        "advisor",
        help="Ask the project's on-demand advisor from a worker worktree (F26).",
        description=(
            "Worker-facing advisor call. The engine passes ORCH_RUN_ID, "
            "ORCH_ATTEMPT_ID and ORCH_DB_PATH to each worker; run this from the "
            "attempt worktree, off by default until the owner sets an advisor route."
        ),
    )
    advisor_sub = advisor_parser.add_subparsers(dest="advisor_command", required=True)
    advisor_ask = advisor_sub.add_parser(
        "ask",
        help="Ask one bounded question and print the advice.",
    )
    advisor_ask.add_argument(
        "--question",
        type=str,
        required=True,
        help="The question for the advisor (bounded; the engine records it).",
    )
    advisor_ask.add_argument(
        "--run-id",
        dest="advisor_run_id",
        type=str,
        default=None,
        help="Run id (default: ORCH_RUN_ID from the worker environment).",
    )
    advisor_ask.add_argument(
        "--attempt-id",
        dest="advisor_attempt_id",
        type=str,
        default=None,
        help="Attempt id (default: ORCH_ATTEMPT_ID from the worker environment).",
    )
    advisor_ask.add_argument(
        "--db", type=str, default=None, help="Owner database path (default: ORCH_DB_PATH)."
    )
    advisor_ask.add_argument("--json", action="store_true", help="JSON output.")

    # orch connect [agent ...] (register SaberOps as an MCP server in agent CLIs).
    connect_parser = subparsers.add_parser(
        "connect",
        help="Connect SaberOps to coding-agent CLIs (Claude Code, Codex, ...) over MCP.",
        description=(
            "Register `orch mcp serve` with each agent's own MCP settings. With no agent "
            "named, lists the agents found on this computer and whether each is connected."
        ),
    )
    connect_parser.add_argument(
        "agents", nargs="*", help="claude, codex, antigravity, opencode, cursor, or all."
    )
    connect_parser.add_argument(
        "--remove", action="store_true", help="Disconnect instead of connect."
    )
    connect_parser.add_argument(
        "--project",
        nargs="?",
        const=".",
        default=None,
        help=(
            "Connect only for this project folder (default: current folder). "
            "Skills and agent files go under that folder too."
        ),
    )
    connect_parser.add_argument(
        "--dry-run", action="store_true", help="Show what would change; change nothing."
    )
    connect_parser.add_argument(
        "--skill",
        action="store_true",
        help=(
            "Also install the SaberOps instruction skill (the turn-on, preflight, "
            "submit, wait, accept loop) where the agent supports one."
        ),
    )
    connect_parser.add_argument(
        "--agents",
        dest="agents_mode",
        action="store_true",
        help=(
            "Install the SaberOps proxy subagent definitions for each named CLI "
            "(or all supported CLIs) and change nothing else."
        ),
    )
    connect_parser.add_argument(
        "--profile",
        type=str,
        default=None,
        help=(
            "Isolated SaberOps profile the registered MCP server should run as. "
            "The entry also pins the resolved state/config/cache paths, so an "
            "agent CLI that filters the child environment cannot fall back to "
            "the default store."
        ),
    )
    connect_parser.add_argument("--json", action="store_true", help="JSON output.")

    # orch disconnect [agent ...] (remove SaberOps from agent CLIs).
    disconnect_parser = subparsers.add_parser(
        "disconnect",
        help="Remove SaberOps from agent CLIs (the same as `orch connect --remove`).",
        description=(
            "Disconnect each agent and remove the SaberOps skill it owns. With --agents, "
            "remove only the generated proxy subagent definitions."
        ),
    )
    disconnect_parser.add_argument(
        "agents", nargs="*", help="claude, codex, antigravity, opencode, cursor, or all."
    )
    disconnect_parser.add_argument(
        "--agents",
        dest="agents_mode",
        action="store_true",
        help="Remove only the SaberOps proxy subagent definitions.",
    )
    disconnect_parser.add_argument(
        "--project",
        nargs="?",
        const=".",
        default=None,
        help="Disconnect only for this project folder (default: current folder).",
    )
    disconnect_parser.add_argument("--json", action="store_true", help="JSON output.")

    return parser


def _explicit_db(args: argparse.Namespace) -> str | None:
    """Return an explicitly requested database path, if the caller gave one."""
    raw = getattr(args, "db", None)
    return str(raw) if raw else None


def db_for_repo(args: argparse.Namespace, repo_path: Path | str) -> Database:
    """Open the runtime state store for a repository.

    An explicit ``--db`` always wins: it is a request for one specific store.
    Otherwise runtime state is project-local, so two repositories never share
    runs, transcripts, or supervision records.
    """
    explicit = _explicit_db(args)
    if explicit is not None:
        return Database(explicit)
    return Database(project_db_path_for_repo(repo_path), owner_db=Database(get_default_db_path()))


def db_for_run(args: argparse.Namespace, run_id: str) -> Database:
    """Open the runtime state store that actually holds an existing run.

    The store is found by looking the run up where it is stored (see
    :func:`saberops.runtime.run_store_path`): the project store its ID names
    when the row is there, otherwise the global owner store that holds
    scheduler-dispatched runs and the successors resume/reject start for
    them.  A current working directory or selected project is never consulted.
    A project-scoped ID whose project state is missing raises
    :class:`ProjectStateUnavailableError` rather than being retried there,
    unless the global store really does hold that run.
    """
    explicit = _explicit_db(args)
    if explicit is not None:
        # A detached execution owner is handed an explicit project ``--db`` so
        # it can never be retargeted.  Quota is owner-wide, so the supervisor
        # also forwards the exact owner store; without it the child would
        # silently evaluate review admission against its project store alone
        # and refuse a reviewer whose owner evidence is fresh and sufficient.
        owner_path = getattr(args, "owner_db", None)
        return Database(explicit, owner_db=Database(owner_path) if owner_path else None)
    return Database(run_store_path(run_id), owner_db=Database(get_default_db_path()))


def handle_run(args: argparse.Namespace) -> int:
    """Handle `orch run` command."""
    _warn_deprecated_routing_flags(args)
    # Adoption path: --run-id adopts an EXISTING PENDING run atomically.
    run_id_arg = getattr(args, "run_id", None)
    if run_id_arg is not None:
        run_id_clean = str(run_id_arg).strip()
        if run_id_clean:
            db = db_for_run(args, run_id_clean)
            service = OrchestratorService(db=db)
            existing = db.get_run(run_id_clean)
            if existing is None:
                print(
                    f"[!] Cannot adopt run '{run_id_clean}': run not found",
                    file=sys.stderr,
                )
                return 1
            if existing.status != RunStatus.PENDING:
                print(
                    f"[!] Cannot adopt run '{run_id_clean}': "
                    f"status is {existing.status.value}, expected PENDING",
                    file=sys.stderr,
                )
                return 1
            # Use the persisted config for the PENDING run when available
            try:
                if existing.config_json:
                    cfg_data = json.loads(existing.config_json)
                    config = reconstruct_run_config(cfg_data)
                else:
                    if not args.task or not str(args.task).strip():
                        print("[!] Task is required", file=sys.stderr)
                        return 1
                    try:
                        config = _resolve_cli_run_config(args, args.repo)
                    except RunCreationError as exc:
                        print(f"[!] {exc}", file=sys.stderr)
                        return 1
            except RunCreationError as exc:
                print(f"[!] {exc}", file=sys.stderr)
                return 1
            except Exception as exc:
                print(f"[!] Error during run execution: {exc}", file=sys.stderr)
                return 1
            print(f"[*] Adopting PENDING run : {run_id_clean}")
            print(f"[*] Target repository : {config.target_repo}")
            print(f"[*] Task              : {config.task}")
            print(f"[*] Gate command      : {config.gate_command}")
            print(f"[*] Routing           : {config.routing_mode} ({config.initial_tier.value})")
            print(
                "[*] Review            : "
                + (
                    "off (manual owner switch)"
                    if getattr(config, "review_disabled", False)
                    else "independent, always on"
                )
            )
            print(f"[*] Gate storage      : {config.gate_scratch_mode.value}")
            print(
                f"[*] Target branch     : {config.accept_target_branch or '(unknown legacy)'}"
            )
            print(
                f"[*] Candidate publish : {'enabled' if config.publish_candidate else 'disabled'}"
            )
            if config.provider_override:
                print(f"[*] Provider override : {config.provider_override}")
            if config.model_override:
                print(f"[*] Model override    : {config.model_override}")
            print("─" * 60)
            # This process IS the durable execution owner from here on.  The
            # claim is atomic and rejects a second live owner before any worker
            # is launched; the fencing token adopts a reservation made for us.
            reservation = parse_owner_reservation()
            if reservation is None and (os.environ.get(OWNER_ENV_ID) or "").strip():
                # A reservation id without a usable generation is a half token.
                # It adopts nothing; fencing is never weakened silently.
                db.record_event(
                    run_id_clean,
                    "execution_owner_token_rejected",
                    payload={"reason": "missing_or_malformed_generation"},
                )
            try:
                owner = db.claim_execution_owner(
                    run_id_clean,
                    identity=ProcessIdentity.for_self(),
                    expect_owner_id=reservation.owner_id if reservation else None,
                    expect_generation=reservation.generation if reservation else None,
                )
            except OwnershipError as exc:
                print(f"[!] Cannot execute run '{run_id_clean}': {exc}", file=sys.stderr)
                return 1
            try:
                result = service.run_sync(
                    task=config.task,
                    repo_path=config.target_repo,
                    config=config,
                    run_id=run_id_clean,
                )
            except Exception as exc:
                # A detached owner that dies before it adopts its PENDING run
                # (a dirty tree, an unreadable policy, a config change) used
                # to leave the run PENDING and the job RUNNING until the
                # scheduler guessed "no live execution owner".  Keep the real
                # cause on the run so the next tick settles it with the fix.
                try:
                    from saberops.capacity.loop import record_launch_failure

                    unsettled = db.get_run(run_id_clean)
                    if unsettled is not None and unsettled.status == RunStatus.PENDING:
                        record_launch_failure(db, run_id_clean, exc)
                except Exception:  # noqa: BLE001 - never mask the launch error
                    pass
                db.release_execution_owner(
                    run_id_clean,
                    owner_id=owner.owner_id,
                    generation=owner.generation,
                    reason="execution_error",
                )
                print(f"[!] Error during run execution: {exc}", file=sys.stderr)
                return 1
            db.release_execution_owner(
                run_id_clean,
                owner_id=owner.owner_id,
                generation=owner.generation,
                reason="execution_finished",
            )
            # A direct run has no job row, so the scheduler's job scan can
            # never deliver its terminal notice.  Record the same durable
            # once-per-key attempt here; job-owned runs are skipped inside.
            try:
                from saberops.notifications import notify_run_terminal

                notify_run_terminal(
                    db,
                    run_id=result.run_id,
                    status=result.status.value,
                    summary=result.summary,
                )
            except Exception:  # noqa: BLE001 - a notice never changes the run outcome
                pass
            print("─" * 60)
            print(f"Run ID      : {result.run_id}")
            print(f"Status      : {result.status.value}")
            print(f"Gate Passed : {gate_summary_label(db, run_id_clean)}")
            print(f"Summary     : {result.summary}")
            if result.branch_name:
                print(f"Branch      : {result.branch_name}")
            if result.commit_sha:
                print(f"Commit SHA  : {result.commit_sha}")
            if result.worktree_path:
                print(f"Worktree    : {result.worktree_path}")
            if result.candidate_published:
                print(
                    f"Candidate   : PUBLISHED to '{result.candidate_remote}' as "
                    f"{result.candidate_remote_branch}"
                )
                print(f"Verified    : remote SHA {result.candidate_verified_remote_sha}")
            elif config.publish_candidate:
                print("Candidate   : not published")
            if result.reviews:
                for rev in result.reviews:
                    rev_summary = (
                        f"Review      : [{rev.provider}/{rev.model}] -> {rev.verdict.value}"  # noqa: E501
                    )
                    print(f"{rev_summary} ({rev.summary})")
            return 0 if result.passed else 1
    if not args.task or not str(args.task).strip():
        print("[!] Task is required", file=sys.stderr)
        return 1
    try:
        service = OrchestratorService(db=db_for_repo(args, args.repo))
    except ProjectIdentityError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    # The CLI resolves run policy exclusively through the shared
    # run-creation authority (same precedence as Web's POST /runs).
    try:
        config = _resolve_cli_run_config(args, args.repo)
    except RunCreationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"[*] Target repository : {config.target_repo}")
    print(f"[*] Task              : {config.task}")
    print(f"[*] Gate command      : {config.gate_command}")
    print(f"[*] Routing           : {config.routing_mode} ({config.initial_tier.value})")
    print(
        "[*] Review            : "
        + ("off (manual owner switch)" if config.review_disabled else "independent, always on")
    )
    print(f"[*] Gate storage      : {config.gate_scratch_mode.value}")
    print(f"[*] Target branch     : {config.accept_target_branch or '(unknown legacy)' }")
    print(f"[*] Candidate publish : {'enabled' if config.publish_candidate else 'disabled'}")
    if args.provider:
        print(f"[*] Provider override : {args.provider}")
    if args.model:
        print(f"[*] Model override    : {args.model}")
    print("─" * 60)

    # Execution is delegated to a detached per-run owner in its own session, so
    # losing this shell (hangup, Ctrl-C, terminal close) never stops the run.
    attended = bool(getattr(args, "attended", False))
    if attended and getattr(args, "detach", False):
        print("[!] --attended cannot be combined with --detach", file=sys.stderr)
        return 2
    attendance: Any | None = None
    if attended:
        # This command is the attended terminal session.  Its heartbeat is
        # what keeps the work gate open; closing the terminal or Ctrl-C ends
        # presence and the engine pauses the run at a safe point.
        from saberops.attendance import start_attendance

        attendance = start_attendance("attended-run", label="orch run --attended")
        from saberops.runtime_gate import evaluate_gate, note_presence_seen

        note_presence_seen()
        gate = evaluate_gate(db=service.db)
        if gate.closed:
            # Presence does not clear an owner pause, an away bound or a sticky
            # pause; those need one explicit confirmation.
            attendance.stop()
            print(f"[!] {gate.label}: run `orch resume` first", file=sys.stderr)
            return 1
    else:
        from saberops.runtime_gate import evaluate_gate

        gate = evaluate_gate(db=service.db)
        if gate.closed:
            # No presence, no work.  A detached run would keep spending
            # after this terminal closes; --attended holds presence instead.
            print(
                f"[!] {gate.label}: nothing starts. Run `orch run --attended` in "
                "this terminal, open `orch watch`, or connect an AI CLI session"
                + ("; an explicit `orch resume` clears the pause" if gate.since else ""),
                file=sys.stderr,
            )
            return 1
    try:
        supervisor = RunSupervisor(db=service.db)
        try:
            started = supervisor.start_supervised_run(config)
        except Exception as exc:
            print(f"[!] Error during run execution: {exc}", file=sys.stderr)
            return 1
        run_id = started.run_id
        spawned_owner = service.db.get_execution_owner(run_id)
        print(f"[*] Run ID            : {run_id}")
        if spawned_owner is None or not spawned_owner.is_active:
            launched = service.db.get_run(run_id)
            summary = launched.result_summary if launched is not None else "owner was not claimed"
            print(f"[!] Execution owner was not started: {summary}", file=sys.stderr)
            return 1
        print(f"[*] Execution owner   : pid {spawned_owner.identity.pid} (detached session)")
        if getattr(args, "detach", False):
            print("[*] Detached. The run continues independently of this shell.")
            print(f"    orch wait {run_id} | orch status {run_id} | orch cancel {run_id}")
            return 0
        return _follow_run(service.db, run_id)
    finally:
        if attendance is not None:
            attendance.stop()


# Lifecycle edges worth echoing while following a detached run.
_FOLLOW_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "run_started",
        "worker_started",
        "worker_completed",
        "worker_failed",
        "gate_passed",
        "gate_failed",
        "gate_completed",
        "review_completed",
        "plan_step_completed",
        "plan_step_blocked",
        "plan_step_failed",
        "orphan_detected",
        "run_cancelled",
        "run_completed",
        "run_failed",
    }
)

# Coarse safety fallback only.  The wake FIFO, not this timeout, is the normal
# mechanism by which a follower learns that something happened.
FOLLOW_FALLBACK_SECONDS: float = 30.0


def _follow_run(db: Database, run_id: str) -> int:
    """Print lifecycle edges until the run is terminal; never polls a model.

    The follower blocks on the run's cross-process wake channel and re-reads the
    durable event log when woken.  Interrupting it detaches the follower only:
    the execution owner keeps running, because caller loss is not cancellation.
    """
    after = 0
    supervisor = RunSupervisor(db=db)
    try:
        with subscribe_run(db.db_path, run_id) as wake:
            while True:
                for event in db.get_events(run_id, after_id=after, limit=200):
                    after = event.id
                    if event.event_type in _FOLLOW_EVENT_TYPES:
                        print(f"[{event.event_type}]")
                run = db.get_run(run_id)
                if run is not None and run.status in TERMINAL_RUN_STATUSES:
                    break
                if not wake.wait(FOLLOW_FALLBACK_SECONDS):
                    # Fallback tick: only used to notice an owner that died
                    # without being able to record its own terminal event.
                    if supervisor.execution_liveness(run_id) is Liveness.DEAD:
                        print(
                            f"[!] Execution owner for {run_id} is no longer alive; "
                            f"run 'orch reconcile {run_id}' to recover.",
                            file=sys.stderr,
                        )
                        return 1
    except KeyboardInterrupt:
        print(
            f"\n[*] Detached from {run_id}; the execution owner keeps running.\n"
            f"    orch wait {run_id} | orch status {run_id} | orch cancel {run_id}"
        )
        return 0

    final = db.get_run(run_id)
    print("─" * 60)
    print(f"Run ID      : {run_id}")
    if final is None:
        return 1
    print(f"Status      : {final.status.value}")
    print(f"Gate Passed : {gate_summary_label(db, run_id)}")
    print(f"Summary     : {final.result_summary or ''}")
    attempts = db.get_attempts_for_run(run_id)
    if attempts:
        last = attempts[-1]
        print(f"Branch      : {last.branch_name}")
        if last.commit_sha:
            print(f"Commit SHA  : {last.commit_sha}")
        print(f"Worktree    : {last.worktree_path}")
    for rev in db.get_reviews_for_run(run_id):
        print(f"Review      : [{rev.provider}/{rev.model}] -> {rev.verdict.value} ({rev.summary})")
    return 0 if final.status == RunStatus.COMPLETED else 1


def handle_cancel(args: argparse.Namespace) -> int:
    """Handle `orch cancel <run-id|job-id>`: the sole deliberate stop authority.

    The owner-facing lists show job ids, while runs are the cancellation unit.
    A job reference resolves to its live (or newest recorded) run so the owner
    never has to translate the id by hand.  A job that has no run yet (QUEUED)
    is cancelled as a job record, exactly like `orch job cancel`.
    """
    reference = str(args.run_id).strip()
    run_id, job, db = _resolve_cancel_reference(args, reference)
    if run_id is None:
        if job is None:
            print(f"Error: unknown run or job: {reference}", file=sys.stderr)
            return 1
        # A QUEUED job has no run to cancel; cancel the job record itself
        # through the jobs service so it never starts.  Any other run-less job
        # reports its unchanged state (`cancelled: false`) instead of failing.
        from saberops.jobs.service import cancel_job as _cancel_job

        try:
            result = _cancel_job(db, job.job_id, run_canceller=lambda _run_id: False)
        except ValueError as exc:
            print(f"[!] Invalid job cancel: {exc}", file=sys.stderr)
            return 2
        payload: dict[str, object] = {
            "job_id": result.job.job_id,
            "cancelled": result.cancelled,
            "status": result.job.state.value,
            "owner_state": None,
        }
        print(json.dumps(payload, sort_keys=True))
        return 0
    run = db.get_run(run_id)
    if run is None:
        print(f"Error: unknown run: {run_id}", file=sys.stderr)
        return 1
    cancelled = RunSupervisor(db=db).cancel(run_id)
    after = db.get_run(run_id)
    owner = db.get_execution_owner(run_id)
    payload = {
        "run_id": run_id,
        "cancelled": cancelled,
        "status": after.status.value if after is not None else None,
        "owner_state": owner.state if owner is not None else None,
    }
    if reference != run_id:
        payload["job_id"] = reference
    print(json.dumps(payload, sort_keys=True))
    return 0


def _resolve_cancel_reference(
    args: argparse.Namespace, reference: str
) -> tuple[str | None, Any | None, Database]:
    """Resolve a run id or the job id printed by `orch job list`.

    A direct run reference keeps the existing project-store lookup.  A job
    reference is resolved from the owner job store to its current run, or the
    newest recorded run when the job is no longer RUNNING.  The resolved job is
    returned too so a run-less (still QUEUED) job can be cancelled as a job
    record rather than reported as unknown.
    """
    from saberops.jobs.store import get_job

    db = db_for_run(args, reference)
    if db.get_run(reference) is not None:
        return reference, None, db
    try:
        jobs_db = Database(_explicit_db(args))
    except Exception:
        jobs_db = db
    job = get_job(jobs_db, reference)
    if job is None and jobs_db.db_path != db.db_path:
        job = get_job(db, reference)
        if job is not None:
            jobs_db = db
    if job is None:
        return None, None, db
    resolved = job.current_run_id or (job.run_ids[-1] if job.run_ids else None)
    if not resolved:
        return None, job, jobs_db
    return resolved, job, db_for_run(args, resolved)


def handle_review(args: argparse.Namespace) -> int:
    """Handle `orch review <run-id>` command."""
    action_id = getattr(args, "action_id", None)
    expected_candidate = getattr(args, "expected_candidate", None)
    if action_id:
        # Detached owner-action child: fence on the exact requested
        # candidate, then delegate to the existing service authority.
        # The explicit --db (handed by the launcher) always wins so the
        # child can never be retargeted to another project store.
        from saberops.owner_actions import run_review_action_child

        return run_review_action_child(
            db=db_for_run(args, args.run_id),
            action_id=str(action_id),
            expected_candidate_sha=str(expected_candidate or ""),
            run_id=str(args.run_id),
            timeout=args.timeout,
        )
    service = OrchestratorService(db=db_for_run(args, args.run_id))

    print(f"[*] Initiating independent review for run '{args.run_id}'...")
    try:
        review = service.review_run(run_id=args.run_id, timeout=args.timeout)
    except Exception as exc:
        print(f"[!] Review failed: {exc}", file=sys.stderr)
        return 1

    print("─" * 60)
    print(f"Review ID : {review.id}")
    print(f"Run ID    : {review.run_id}")
    print(f"Reviewer  : {review.provider} / {review.model}")
    print(f"Verdict   : {review.verdict.value}")
    print(f"Summary   : {review.summary}")
    if review.details:
        print(f"\nFeedback:\n{review.details}")

    return 0 if review.verdict.value == "PASS" else 1


def handle_accept(args: argparse.Namespace) -> int:
    """Handle `orch accept <run-id>` command."""
    if getattr(args, "undo", False):
        from saberops.merge_queue import get_batch_for_run, undo_batch

        batch_db = db_for_run(args, args.run_id)
        batch = get_batch_for_run(batch_db, args.run_id)
        if batch is not None:
            undo = undo_batch(batch_db, batch.batch_id)
            if not undo.undone:
                print(f"[!] Undo refused: {undo.reason}", file=sys.stderr)
                return 1
            print("─" * 60)
            print("BATCH UNDONE")
            print(f"Target branch : {undo.final_branch}")
            print(f"Restored SHA  : {undo.restored_sha}")
            print(f"Kept branch   : {undo.kept_branch}")
            print(f"Detail        : {undo.reason}")
            return 0
        from saberops.auto_accept import undo_auto_accept

        auto_undo = undo_auto_accept(db=db_for_run(args, args.run_id), run_id=args.run_id)
        if not auto_undo.undone:
            print(f"[!] Undo refused: {auto_undo.reason}", file=sys.stderr)
            return 1
        print("─" * 60)
        print("AUTO-ACCEPT UNDONE")
        print(f"Target Repo  : {auto_undo.target_repo}")
        print(f"Restored SHA : {auto_undo.restored_sha}")
        print(f"Kept Branch  : {auto_undo.kept_branch or '(none)'}")
        print(f"Kept SHA     : {auto_undo.candidate_sha}")
        print(f"Detail       : {auto_undo.reason}")
        return 0
    from saberops.merge_queue import get_batch_for_run

    batch_run_batch = get_batch_for_run(db_for_run(args, args.run_id), args.run_id)
    if batch_run_batch is not None:
        print(
            f"[!] run '{args.run_id}' is the combined commit of batch "
            f"{batch_run_batch.batch_id}; land or undo the whole batch with "
            f"`orch batch accept {batch_run_batch.batch_id}` or "
            f"`orch batch undo {batch_run_batch.batch_id}`",
            file=sys.stderr,
        )
        return 1
    action_id = getattr(args, "action_id", None)
    expected_candidate = getattr(args, "expected_candidate", None)
    if action_id:
        # Detached owner-action child: fence on the exact requested
        # candidate, then delegate to the existing service authority.
        # The AcceptEngine re-checks every canonical condition immediately
        # before mutation; the Web pre-check stays advisory only.
        from saberops.owner_actions import run_accept_action_child

        return run_accept_action_child(
            db=db_for_run(args, args.run_id),
            action_id=str(action_id),
            expected_candidate_sha=str(expected_candidate or ""),
            run_id=str(args.run_id),
            gate_timeout=args.gate_timeout,
        )
    service = OrchestratorService(db=db_for_run(args, args.run_id))

    print(f"[*] Integrating candidate from run '{args.run_id}'...")
    try:
        result = service.accept_run(run_id=args.run_id, gate_timeout=args.gate_timeout)
    except Exception as exc:
        print(f"[!] Integration failed: {exc}", file=sys.stderr)
        return 1

    print("─" * 60)
    print("INTEGRATION SUCCESSFUL")
    print(f"Target Repo  : {result.target_repo}")
    print(f"Final Branch : {result.final_branch}")
    print(f"Final SHA    : {result.final_sha}")
    print(f"Summary      : {result.summary}")
    return 0


def _format_output_tail(
    raw: str,
    max_lines: int = 15,
    max_line_length: int = 500,
) -> list[str]:
    """Extract a bounded tail of non-empty lines from stored output."""
    if not raw or not raw.strip():
        return []
    lines = [line.rstrip() for line in raw.splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return []
    tail = lines[-max_lines:]
    return [
        (line[:max_line_length] + "..." if len(line) > max_line_length else line) for line in tail
    ]


def _print_view_alias_notice(name: str, replacement: str) -> None:
    """One notice per call: the old view name survives for one release."""
    print(
        f"[!] 'orch {name}' is a deprecated alias of '{replacement}'; "
        "the alias is kept for one release.",
        file=sys.stderr,
    )


def _run_plan_payload(db: Database, run_id: str) -> dict[str, Any]:
    """Persisted run plan as the JSON payload ``orch plan <run-id>`` emitted."""
    plan = db.get_run_plan(run_id)
    if plan is None:
        return {"run_id": run_id, "plan": None, "legacy": True}
    packages = {package.id: package for package in db.get_work_packages(run_id)}
    steps = []
    for step in db.get_plan_steps(run_id):
        package = packages.get(step.work_package_id or "")
        steps.append(
            {
                "id": step.id,
                "kind": step.kind,
                "title": step.title,
                "goal": step.goal,
                "status": step.status.value,
                "ordering": step.ordering,
                "dependency_ids": list(step.dependency_ids),
                "work_package_id": step.work_package_id,
                "attempt_id": step.attempt_id,
                "package": {
                    "base_candidate_sha": package.base_candidate_sha,
                    "long_running": package.long_running,
                    "long_running_reason": package.long_running_reason,
                }
                if package
                else None,
            }
        )
    return {
        "run_id": run_id,
        "plan": {"id": plan.id, "status": plan.status.value, "version": plan.version},
        "steps": steps,
    }


def handle_plan(args: argparse.Namespace) -> int:
    """Deprecated alias: ``orch status`` shows the run plan."""
    _print_view_alias_notice("plan", "orch status <run-id>")
    if not getattr(args, "run_id", None):
        print("[!] orch plan requires a run_id (or the show|validate subcommand)", file=sys.stderr)
        return 2
    payload = _run_plan_payload(db_for_run(args, args.run_id), args.run_id)
    print(json.dumps(payload, sort_keys=True))
    return 0


def _plan_store_for(args: argparse.Namespace) -> PlanStore:
    """Resolve the plan store for CLI args."""
    raw = str(getattr(args, "store", "") or "").strip()
    if raw:
        return PlanStore(Path(raw).expanduser())
    return PlanStore()


def handle_plan_show(args: argparse.Namespace) -> int:
    """Handle ``orch plan show`` (stored versioned plan revision)."""
    from saberops.project_scope.plan_store import PlanNotFoundError, PlanTamperError

    try:
        store = _plan_store_for(args)
        project_id = str(args.project)
        version = str(args.version) if getattr(args, "version", None) else None
        revision = (
            store.load_active(project_id) if version is None else store.get_revision(project_id, version)
        )
    except (PlanNotFoundError, PlanTamperError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(revision.as_dict(), indent=2, sort_keys=True))
        return 0
    print(f"project: {revision.project_id}  version: {revision.version}")
    print(f"created: {revision.created_at}  sha256: {revision.sha256[:16]}...")
    if not revision.tasks:
        print("  (no tasks)")
        return 0
    for task in revision.tasks:
        print(f"  {task.task_id} [{task.phase}] {task.title}")
        for dep in task.start_dependencies:
            print(f"    needs: {dep}")
        for prereq in task.integration_prerequisites:
            print(f"    integrates-after: {prereq}")
    return 0


def handle_plan_validate(args: argparse.Namespace) -> int:
    """Handle ``orch plan validate`` (exit 2 on validation errors)."""
    from saberops.project_scope.plan_store import (
        PlanNotFoundError,
        PlanStoreError,
        PlanTamperError,
        PlanValidationError,
        plan_revisions_to_snapshot,
    )
    from saberops.ready_frontier import FrontierRequest, project_ready_frontier

    try:
        store = _plan_store_for(args)
        if getattr(args, "all", False):
            root_entries = (
                sorted(entry.name for entry in store.root.iterdir() if entry.is_dir())
                if store.root.is_dir()
                else []
            )
            targets = [
                project_id
                for project_id in root_entries
                if store.active_version(project_id) is not None
            ]
            if not targets:
                raise PlanNotFoundError("no project has an active plan revision")
            revisions = [store.load_active(project_id) for project_id in targets]
            snapshot = plan_revisions_to_snapshot(revisions, owner_id="cli")
            projection = project_ready_frontier(FrontierRequest(snapshot=snapshot))
            ok = projection.projected
            errors = [] if ok else list(projection.reason_codes())
        else:
            project_id = str(getattr(args, "project", "") or "").strip()
            if not project_id:
                raise PlanValidationError("--project is required (or pass --all)")
            version = str(args.version) if getattr(args, "version", None) else None
            revision = (
                store.load_active(project_id)
                if version is None
                else store.get_revision(project_id, version)
            )
            snapshot = plan_revisions_to_snapshot([revision], owner_id="cli")
            projection = project_ready_frontier(FrontierRequest(snapshot=snapshot))
            ok = revision.verify()
            errors = (
                []
                if ok and projection.projected
                else ([f"hash mismatch for {revision.version!r}"] if not ok else [])
                + ([] if projection.projected else list(projection.reason_codes()))
            )
    except (PlanNotFoundError, PlanTamperError, PlanValidationError, PlanStoreError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps({"ok": ok, "errors": errors}, indent=2, sort_keys=True))
        return 0 if ok else 2
    if ok:
        print("Plan valid.")
        return 0
    for error in errors:
        print(f"[!] {error}", file=sys.stderr)
    return 2


def _plan_file_summary(parsed: Any) -> dict[str, Any]:
    """Return the machine-readable summary of a parsed plan."""
    return {
        "plan_id": parsed.plan_id,
        "base": parsed.base,
        "lanes": [
            {
                "id": lane.lane_id,
                "title": lane.title,
                "wave": lane.wave,
                "depends_on": list(lane.depends_on),
                "run": lane.run,
            }
            for lane in parsed.lanes
        ],
        "count": len(parsed.lanes),
    }


def handle_plan_file_validate(args: argparse.Namespace) -> int:
    """Handle ``orch plan-file validate`` (exit 2 on validation errors)."""
    from saberops.plan_file import PlanFileError, load_plan_file

    try:
        parsed = load_plan_file(args.path, project_id=getattr(args, "project", None))
    except PlanFileError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 2
    summary = _plan_file_summary(parsed)
    if getattr(args, "json", False):
        print(json.dumps({"ok": True, **summary}, indent=2, sort_keys=True))
        return 0
    print(f"plan: {parsed.plan_id}  lanes: {len(parsed.lanes)}")
    for lane in parsed.lanes:
        needs = ", ".join(lane.depends_on) if lane.depends_on else "none"
        print(f"  {lane.lane_id} [{lane.wave or '-'}] {lane.title}  needs: {needs}")
    return 0


def handle_plan_file_init(args: argparse.Namespace) -> int:
    """Handle ``orch plan-file init`` (never overwrites without --force)."""
    from saberops.plan_file import render_init_plan

    path = Path(str(args.out)).expanduser()
    if path.exists() and not getattr(args, "force", False):
        print(f"[!] {path} already exists; pass --force to overwrite", file=sys.stderr)
        return 1
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_init_plan(str(args.plan_id)), encoding="utf-8")
    except OSError as exc:
        print(f"[!] cannot write {path}: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {path}")
    return 0


def handle_plan_file_export(args: argparse.Namespace) -> int:
    """Handle ``orch plan-file export`` (render a stored revision)."""
    from saberops.plan_file import render_plan_markdown
    from saberops.project_scope.plan_store import PlanNotFoundError, PlanTamperError

    try:
        store = _plan_store_for(args)
        project_id = str(args.project)
        version = str(args.version) if getattr(args, "version", None) else None
        revision = (
            store.load_active(project_id)
            if version is None
            else store.get_revision(project_id, version)
        )
    except (PlanNotFoundError, PlanTamperError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    text = render_plan_markdown(revision)
    out = str(getattr(args, "out", "") or "").strip()
    if not out:
        print(text, end="")
        return 0
    path = Path(out).expanduser()
    if path.exists() and not getattr(args, "force", False):
        print(f"[!] {path} already exists; pass --force to overwrite", file=sys.stderr)
        return 1
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        print(f"[!] cannot write {path}: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {path}")
    return 0


def handle_plan_file_activate(args: argparse.Namespace) -> int:
    """Handle ``orch plan-file activate`` (dirty tree refused with the remedy)."""
    from saberops.plan_file import (
        PlanFileError,
        activate_plan_file,
        load_plan_file,
        resolve_repo_root,
    )

    try:
        parsed = load_plan_file(args.path, project_id=str(args.project))
        repo = resolve_repo_root(args.path, getattr(args, "repo", None))
        revision = activate_plan_file(
            _plan_store_for(args), parsed, str(args.project), repo=repo
        )
    except PlanFileError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "ok": True,
                    "project": revision.project_id,
                    "plan_id": revision.plan_id,
                    "version": revision.version,
                    "sha256": revision.sha256,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(
        f"activated plan {revision.plan_id} as {revision.project_id} "
        f"{revision.version} (sha256 {revision.sha256[:16]}...)"
    )
    return 0


def handle_plan_file_submit(args: argparse.Namespace) -> int:
    """Handle ``orch plan-file submit`` (activate + submit ready lanes)."""
    from saberops.plan_file import PlanFileError, resolve_repo_root
    from saberops.plan_runner import PlanRunnerError, submit_plan_file
    from saberops.project_scope.plan_store import PlanStore
    from saberops.runtime_gate import register_lane_submit_gate

    # An owner-invoked activation skips only the planning-session check;
    # an explicit pause still stops every lane submission.
    register_lane_submit_gate()
    path = str(args.path)
    try:
        repo = resolve_repo_root(path, getattr(args, "repo", None))
        store = PlanStore(Path(args.store).expanduser()) if getattr(args, "store", None) else None
        submission = submit_plan_file(
            Database(),
            repo=repo,
            plan_path=Path(path).expanduser().resolve(),
            project_id=getattr(args, "project", None),
            base_ref=getattr(args, "base_ref", None),
            store=store,
            owner_initiated=True,
        )
    except (PlanFileError, PlanRunnerError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 2
    lanes = [
        {"id": view.lane_id, "state": view.state, "job_id": view.job_id}
        for view in submission.lanes
    ]
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "ok": True,
                    "plan_id": submission.plan.plan_id,
                    "project": submission.plan.project_id,
                    "version": submission.revision.version,
                    "sha256": submission.revision.sha256,
                    "submitted": list(submission.submitted),
                    "paused": submission.paused,
                    "lanes": lanes,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(
        f"activated plan {submission.plan.plan_id} as {submission.plan.project_id} "
        f"{submission.revision.version} (sha256 {submission.revision.sha256[:16]}...)"
    )
    if submission.submitted:
        print("submitted: " + ", ".join(submission.submitted))
    if submission.paused:
        print(f"paused: {submission.paused}")
    if submission.error:
        print(f"warning: reconciler error: {submission.error}")
    for view in submission.lanes:
        if view.state in {"held", "owner"}:
            reason = ", ".join(view.reasons) if view.reasons else view.state
            print(f"  {view.lane_id} [{view.wave or '-'}] {view.state}: {reason}")
    return 0


def handle_plan_file_done(args: argparse.Namespace) -> int:
    """Handle ``orch plan-file done`` (owner-lane completion)."""
    from saberops.plan_runner import PlanRunnerError, mark_owner_lane_done

    try:
        view = mark_owner_lane_done(
            Database(),
            plan_id=str(args.plan),
            lane_id=str(args.lane),
            evidence=str(args.evidence),
        )
    except PlanRunnerError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "ok": True,
                    "lane": view.lane_id,
                    "state": view.state,
                    "status": view.status,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"owner lane {view.lane_id} marked done ({view.state})")
    return 0


def handle_plan_file_status(args: argparse.Namespace) -> int:
    """Handle ``orch plan-file status`` (read-only plan ledger)."""
    from saberops.plan_runner import PlanRunnerError
    from saberops.plan_state import (
        project_plan_state,
        render_plan_state_markdown,
        resolve_plan,
    )

    db_path = get_default_db_path()
    if not db_path.exists():
        print("[!] no SaberOps store yet; activate a plan first", file=sys.stderr)
        return 1
    db = Database(db_path, read_only=True)
    try:
        plan = resolve_plan(
            db,
            plan_id=getattr(args, "plan", None),
            project_id=getattr(args, "project", None),
        )
        state = project_plan_state(db, plan)
    except (PlanRunnerError, sqlite3.OperationalError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(state.to_dict(), indent=2, sort_keys=True))
        return 0
    print(render_plan_state_markdown(state), end="")
    return 0


def handle_plan_file_render(args: argparse.Namespace) -> int:
    """Handle ``orch plan-file render`` (explicit force render)."""
    from saberops.plan_runner import PlanRunnerError
    from saberops.plan_state import (
        PlanStateError,
        plan_state_path,
        project_plan_state,
        resolve_plan,
        write_plan_state,
    )

    db = Database()
    try:
        plan = resolve_plan(db, plan_id=getattr(args, "plan", None))
        state = project_plan_state(db, plan)
        out = str(getattr(args, "out", "") or "").strip()
        path = Path(out).expanduser() if out else plan_state_path(plan)
        write_plan_state(state, path, force=True)
    except (PlanRunnerError, PlanStateError, OSError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "ok": True,
                    "plan_id": plan.plan_id,
                    "path": str(path),
                    "digest": state.digest,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"wrote {path}")
    return 0


def handle_plan_file_adopt(args: argparse.Namespace) -> int:
    """Handle ``orch plan-file adopt`` (git-ignored STATE.md link)."""
    from saberops.plan_runner import PlanRunnerError
    from saberops.plan_state import PlanStateError, adopt_state_file, resolve_plan

    db = Database()
    try:
        plan = resolve_plan(db, plan_id=getattr(args, "plan", None))
        result = adopt_state_file(db, plan)
    except (PlanRunnerError, PlanStateError, OSError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"ok": True, **result}, indent=2, sort_keys=True))
        return 0
    print(f"adopted {result['link']} -> {result['canonical']}")
    return 0


def handle_plan_file_auto_refresh(args: argparse.Namespace) -> int:
    """Handle ``orch plan-file auto-refresh on|off`` (owner-only, ADR-0015)."""
    from saberops.plan_runner import PlanRunnerError, set_auto_refresh
    from saberops.plan_state import resolve_plan

    db = Database()
    try:
        plan = resolve_plan(
            db,
            plan_id=getattr(args, "plan", None),
            project_id=getattr(args, "project", None),
        )
        updated = set_auto_refresh(
            db, plan_id=plan.plan_id, enabled=str(args.setting) == "on"
        )
    except (PlanRunnerError, sqlite3.OperationalError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "ok": True,
                    "plan_id": updated.plan_id,
                    "auto_refresh": updated.auto_refresh,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if updated.auto_refresh:
        print(
            f"auto-refresh on for plan {updated.plan_id}: stale sibling candidates "
            "refresh in landing order (wave, then lane id), one lane per tick; "
            "nothing is accepted or pushed"
        )
    else:
        print(
            f"auto-refresh off for plan {updated.plan_id}: STATE.md names the exact "
            "`orch refresh <run>` command for each stale candidate"
        )
    return 0


def _batch_member_from_run(db: Database, spec: str) -> Any:
    """Resolve one ``RUN_ID[:LANE_ID]`` batch member from its completed run."""
    from saberops.accept import _select_final_candidate
    from saberops.jobs import store
    from saberops.merge_queue import (
        BatchMemberRequest,
        MergeQueueError,
        lane_for_run,
    )
    from saberops.plan_runner import run_store

    run_id, _, explicit_lane = spec.partition(":")
    run_id = run_id.strip()
    if not run_id:
        raise MergeQueueError("every --member needs a run id")
    run_db = run_store(db, run_id)
    run = run_db.get_run(run_id)
    if run is None:
        raise MergeQueueError(f"unknown run {run_id!r}")
    if run.status != RunStatus.COMPLETED:
        raise MergeQueueError(
            f"run {run_id} is {run.status.value.lower()}; only a completed "
            "run has a candidate to batch"
        )
    attempt = _select_final_candidate(run_db.get_attempts_for_run(run_id))
    if attempt is None or attempt.commit_sha is None:
        raise MergeQueueError(f"run {run_id} has no successful candidate")
    job = store.find_job_for_run(db, run_id)
    job_id = job.job_id if job is not None else None
    lane_id = (
        explicit_lane.strip()
        or lane_for_run(db, run_id, job_id=job_id)
        or job_id
        or run_id
    )
    return BatchMemberRequest(
        lane_id=lane_id,
        run_id=run_id,
        candidate_sha=attempt.commit_sha,
        job_id=job_id,
    )


def _batch_payload(result: Any) -> dict[str, Any]:
    """JSON-safe projection of one stack result."""
    from dataclasses import asdict

    return {
        "ok": result.ok,
        "batch": asdict(result.batch),
        "members": [asdict(member) for member in result.members],
        "combined_sha": result.combined_sha,
        "conflicts": [
            {"run_id": conflict.run_id, "paths": list(conflict.paths)}
            for conflict in result.conflicts
        ],
        "owner_question": result.owner_question,
        "notes": list(result.notes),
    }


def handle_batch_create(args: argparse.Namespace) -> int:
    """Handle ``orch batch create``: record ordered lane candidates."""
    from saberops.merge_queue import MergeQueueError, create_batch
    from saberops.project import compute_project_identity

    db = Database(args.db)
    repo = Path(args.repo).expanduser().resolve()
    try:
        if not GitManager.is_git_repo(repo):
            raise MergeQueueError(f"not a Git repository: {repo}")
        if not GitManager.is_clean(repo):
            raise MergeQueueError(
                "the target worktree has uncommitted changes; commit or stash "
                "them before recording a batch base"
            )
        base = args.base or GitManager.get_head_commit(repo)
        branch = args.target_branch or GitManager.get_current_branch(repo)
        if not branch:
            raise MergeQueueError(
                "the target is not on a branch; pass --target-branch"
            )
        project_id = args.project or compute_project_identity(repo).project_id
        members = [_batch_member_from_run(db, spec) for spec in args.member]
        batch = create_batch(
            db,
            project_id=project_id,
            target_repo=repo,
            target_branch=branch,
            base_sha=base,
            members=members,
            plan_id=args.plan,
        )
    except (MergeQueueError, sqlite3.OperationalError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        from dataclasses import asdict

        print(
            json.dumps(
                {
                    "ok": True,
                    "batch": asdict(batch),
                    "members": [
                        {
                            "lane_id": member.lane_id,
                            "job_id": member.job_id,
                            "run_id": member.run_id,
                            "candidate_sha": member.candidate_sha,
                        }
                        for member in members
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"batch {batch.batch_id} recorded on {batch.base_sha[:12]} ({branch})")
    for member in members:
        print(f"  {member.lane_id:<12} {member.run_id}  {member.candidate_sha[:12]}")
    print(f"next: orch batch stack {batch.batch_id}")
    return 0


def handle_batch_stack(args: argparse.Namespace) -> int:
    """Handle ``orch batch stack``: deterministic stacking, no gate, no accept."""
    from saberops.merge_queue import MergeQueueError, stack_batch

    db = Database(args.db)
    try:
        result = stack_batch(db, str(args.batch_id))
    except (MergeQueueError, sqlite3.OperationalError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(_batch_payload(result), indent=2, sort_keys=True))
        return 0 if result.ok else 1
    print(f"batch {result.batch.batch_id}: {result.batch.status.value}")
    for member in result.members:
        detail = f"  ({member.drop_reason})" if member.drop_reason else ""
        print(f"  {member.position}. {member.lane_id:<12} {member.run_id}  {member.status.value}{detail}")
    if result.combined_sha:
        print(f"combined {result.combined_sha} on {result.batch.branch}")
    if result.owner_question:
        print(result.owner_question, file=sys.stderr)
    return 0 if result.ok else 1


def handle_batch_configure(args: argparse.Namespace) -> int:
    """Handle ``orch batch configure``: the grouped-review owner setting."""
    from saberops.review_session import (
        DEFAULT_REVIEW_SESSION_MAX_LANES,
        MAX_SESSION_LANES,
        ReviewSessionError,
        load_review_session_max_lanes,
        review_session_settings_path,
        set_review_session_max_lanes,
    )

    path = review_session_settings_path()
    try:
        if args.max_lanes is not None:
            path = set_review_session_max_lanes(int(args.max_lanes))
        value = load_review_session_max_lanes(path)
    except ReviewSessionError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    payload = {
        "ok": True,
        "setting": "review_session_max_lanes",
        "value": value,
        "default": DEFAULT_REVIEW_SESSION_MAX_LANES,
        "max": MAX_SESSION_LANES,
        "path": str(path),
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"review_session_max_lanes = {value} (default {DEFAULT_REVIEW_SESSION_MAX_LANES}, max {MAX_SESSION_LANES})")
    print(f"setting: {path}")
    if value <= 1:
        print("grouped review is off; every candidate is reviewed on its own run")
    return 0


def handle_batch_review_value(args: argparse.Namespace) -> int:
    """Handle ``orch batch review-value``: grouped vs solo block rates."""
    from saberops.db import Database
    from saberops.review_session import ReviewSessionError, review_value_report

    try:
        report = review_value_report(Database(args.db))
    except ReviewSessionError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"ok": True, **report.to_dict()}, indent=2, sort_keys=True))
        return 0
    print(report.render())
    return 0


def _session_verdict_payload(
    lane_id: str, run_id: str, review: Any, *, via: str, reason: str | None = None
) -> dict[str, Any]:
    return {
        "lane_id": lane_id,
        "run_id": run_id,
        "review_id": review.id,
        "verdict": review.verdict.value,
        "summary": review.summary,
        "via": via,
        "reason": reason,
    }


def handle_batch_review(args: argparse.Namespace) -> int:
    """Handle ``orch batch review``: one grouped session plus any solo lanes.

    Grouped review is off unless the owner setting (or ``--max-lanes``) asks
    for at least two lanes.  A lane over the size limits, on a different
    admission policy, or beyond the session cap is reviewed alone through the
    ordinary per-run engine, exactly as today.
    """
    from saberops.merge_queue import (
        BatchStatus,
        MemberStatus,
        MergeQueueError,
        batch_members,
        get_batch,
    )
    from saberops.plan_runner import run_store
    from saberops.review_session import (
        ReviewSessionEngine,
        ReviewSessionError,
        SessionMember,
        plan_session,
        review_session_max_lanes,
        session_lane,
    )
    from saberops.service import OrchestratorService

    db = Database(args.db)
    specs: list[str] = list(args.member or [])
    batch = None
    members: list[SessionMember]
    repo = Path(args.repo).expanduser().resolve()
    base = args.base
    try:
        if args.batch_id:
            if specs:
                raise MergeQueueError(
                    "pass either a batch id or --member lanes, not both"
                )
            batch = get_batch(db, str(args.batch_id))
            if batch is None:
                raise MergeQueueError(f"unknown batch {args.batch_id!r}")
            if batch.status != BatchStatus.STACKED or not batch.combined_sha:
                raise MergeQueueError(
                    f"batch {batch.batch_id} is {batch.status.value.lower()}; "
                    f"run `orch batch stack {batch.batch_id}` first"
                )
            repo = Path(batch.target_repo).expanduser().resolve()
            base = batch.base_sha
            stacked = [
                member
                for member in batch_members(db, batch.batch_id)
                if member.status is MemberStatus.STACKED
            ]
            if not stacked:
                raise MergeQueueError(
                    f"batch {batch.batch_id} has no stacked members to review"
                )
            specs = []
            members = [
                SessionMember(
                    lane_id=member.lane_id,
                    run_id=member.run_id,
                    candidate_sha=member.candidate_sha,
                    job_id=member.job_id,
                )
                for member in stacked
            ]
        else:
            if not specs:
                raise MergeQueueError(
                    "pass a stacked batch id or at least one --member RUN_ID[:LANE_ID]"
                )
            if not base:
                raise MergeQueueError(
                    "an ad-hoc session needs the shared --base commit"
                )
            requested = [_batch_member_from_run(db, spec) for spec in specs]
            members = [
                SessionMember(
                    lane_id=member.lane_id,
                    run_id=member.run_id,
                    candidate_sha=member.candidate_sha,
                    job_id=member.job_id,
                )
                for member in requested
            ]
        lanes = [
            session_lane(
                run_store(db, member.run_id),
                lane_id=member.lane_id,
                run_id=member.run_id,
                candidate_sha=member.candidate_sha,
                repo=repo,
                job_id=member.job_id,
            )
            for member in members
        ]
        max_lanes = (
            int(args.max_lanes)
            if args.max_lanes is not None
            else review_session_max_lanes()
        )
        from saberops.review_session import effective_session_cap

        max_lanes = effective_session_cap(db, max_lanes)
        plan = plan_session([lane.member for lane in lanes], max_lanes)
        grouped_members = set(plan.grouped)
        grouped = [lane for lane in lanes if lane.member in grouped_members]
        solo = list(plan.solo)
    except (MergeQueueError, ReviewSessionError, ValueError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1

    results: list[dict[str, Any]] = []
    errors: list[str] = []
    session_payload: dict[str, Any] | None = None
    if grouped:
        service = OrchestratorService(db=db)
        engine = ReviewSessionEngine(
            registry=service.registry,
            readiness_service=service.readiness_service,
            db_for_run=lambda run_id: run_store(db, run_id),
        )
        try:
            outcome = engine.run_session(
                repo=repo,
                base_sha=str(base),
                lanes=grouped,
                tree_sha=batch.combined_sha if batch is not None else None,
                session_id=None,
                timeout=float(args.timeout),
            )
            if outcome.ok and outcome.parse is not None:
                by_lane = dict(outcome.reviews)
                for lane in grouped:
                    review = by_lane.get(lane.member.lane_id)
                    if review is not None:
                        results.append(
                            _session_verdict_payload(
                                lane.member.lane_id,
                                lane.member.run_id,
                                review,
                                via="session",
                            )
                        )
            else:
                errors.append(outcome.error or "grouped review session failed")
                for lane_id, review in outcome.reviews:
                    results.append(
                        _session_verdict_payload(
                            lane_id,
                            "",
                            review,
                            via="session",
                            reason=outcome.error,
                        )
                    )
            session_payload = {
                "session_id": outcome.session_id,
                "tree_sha": outcome.tree_sha,
                "ok": outcome.ok,
                "format_reask_used": outcome.format_reask_used,
                "cross_lane_ok": (
                    outcome.parse.cross_lane_ok if outcome.parse is not None else None
                ),
                "error": outcome.error,
            }
        except Exception as exc:  # noqa: BLE001 - a refusal is a reported result
            errors.append(str(exc))
    for solo_lane in solo:
        member = solo_lane.member
        try:
            service = OrchestratorService(db=run_store(db, member.run_id))
            review = service.review_run(
                run_id=member.run_id, timeout=float(args.timeout)
            )
            results.append(
                _session_verdict_payload(
                    member.lane_id,
                    member.run_id,
                    review,
                    via="solo",
                    reason=solo_lane.reason,
                )
            )
        except Exception as exc:  # noqa: BLE001 - one lane never hides the rest
            errors.append(f"{member.lane_id}: {exc}")

    ok = not errors and all(
        result["verdict"] in ("PASS", "PASS_WITH_BACKLOG") for result in results
    )
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "ok": ok,
                    "session": session_payload,
                    "results": results,
                    "errors": errors,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0 if ok else 1
    if session_payload is not None:
        state = "ok" if session_payload["ok"] else "failed"
        print(
            f"session {session_payload['session_id']} ({state}) on "
            f"{str(session_payload['tree_sha'])[:12]}"
        )
    for result in results:
        via = result["via"]
        print(
            f"  {result['lane_id']:<12} {result['verdict']:<18} {via:<7} "
            f"{result['run_id']}"
        )
    for error in errors:
        print(f"[!] {error}", file=sys.stderr)
    return 0 if ok else 1


def _batch_accept_payload(result: Any) -> dict[str, Any]:
    """JSON-safe projection of one batch acceptance."""
    from dataclasses import asdict

    return {
        "ok": result.accepted,
        "batch": asdict(result.batch),
        "members": [asdict(member) for member in result.members],
        "accepted": result.accepted,
        "final_sha": result.final_sha,
        "final_branch": result.final_branch,
        "gate_passed": result.gate_passed,
        "receipt_digest": result.receipt_digest,
        "summary": result.summary,
        "error": result.error,
        "attribution": (
            asdict(result.attribution)
            if getattr(result, "attribution", None) is not None
            else None
        ),
    }


def _batch_undo_payload(result: Any) -> dict[str, Any]:
    """JSON-safe projection of one whole-batch undo."""
    from dataclasses import asdict

    return {
        "ok": result.undone,
        "batch": asdict(result.batch),
        "members": [asdict(member) for member in result.members],
        "undone": result.undone,
        "reason": result.reason,
        "restored_sha": result.restored_sha,
        "final_branch": result.final_branch,
        "kept_branch": result.kept_branch,
    }


def handle_batch_list(args: argparse.Namespace) -> int:
    """Handle ``orch batch list``: recorded batches, newest first."""
    from dataclasses import asdict

    from saberops.merge_queue import list_batches

    db = Database(args.db)
    try:
        batches = list_batches(
            db, project_id=args.project, limit=int(args.limit)
        )
    except (sqlite3.OperationalError, ValueError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(
            json.dumps(
                {"ok": True, "batches": [asdict(batch) for batch in batches]},
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if not batches:
        print("no batches recorded")
        return 0
    for batch in batches:
        print(
            f"{batch.batch_id}  {batch.status.value:<10} "
            f"base {batch.base_sha[:12]}  {batch.target_branch}  "
            f"project {batch.project_id}"
        )
        if batch.combined_sha:
            print(f"  combined {batch.combined_sha}")
    return 0


def handle_batch_show(args: argparse.Namespace) -> int:
    """Handle ``orch batch show``: members, review, receipt and events."""
    from saberops.merge_queue import batch_projection

    db = Database(args.db)
    try:
        projection = batch_projection(db, str(args.batch_id))
    except (sqlite3.OperationalError, ValueError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if projection is None:
        message = f"unknown batch {args.batch_id!r}"
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [message]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {message}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"ok": True, **projection}, indent=2, sort_keys=True))
        return 0
    batch = projection["batch"]
    print(
        f"batch {batch['batch_id']}: {batch['status']}  "
        f"base {str(batch['base_sha'])[:12]}  {batch['target_branch']}"
    )
    if batch.get("combined_sha"):
        print(
            f"combined {batch['combined_sha']}  branch merge/{batch['batch_id']}"
        )
    print(f"project {batch['project_id']}  plan {batch.get('plan_id') or '(none)'}")
    for member in projection["members"]:
        detail = f"  ({member['drop_reason']})" if member.get("drop_reason") else ""
        print(
            f"  {member['position']}. {member['lane_id']:<12} {member['run_id']}  "
            f"{member['status']}{detail}"
        )
    review = projection.get("review")
    if review:
        print(
            f"review {review['review_id']} {review['verdict']} (derived from "
            f"{len(review['member_review_ids'])} member reviews)"
        )
    receipt = projection.get("gate_receipt")
    if receipt:
        print(f"gate receipt {receipt.get('receipt_digest')} for {receipt.get('candidate_sha')}")
    print(f"events: {len(projection['events'])}")
    return 0


def handle_batch_accept(args: argparse.Namespace) -> int:
    """Handle ``orch batch accept``: one stack gate, one CAS, all members."""
    from saberops.merge_queue import MergeQueueError, accept_batch

    db = Database(args.db)
    try:
        result = accept_batch(
            db,
            str(args.batch_id),
            gate_timeout=args.gate_timeout,
        )
    except (MergeQueueError, sqlite3.OperationalError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(_batch_accept_payload(result), indent=2, sort_keys=True))
        return 0 if result.accepted else 1
    if not result.accepted:
        print(f"[!] batch {result.batch.batch_id} was not accepted: {result.error}", file=sys.stderr)
        for member in result.members:
            print(f"  {member.lane_id:<12} {member.run_id}  {member.status.value}")
        return 1
    print(f"batch {result.batch.batch_id}: LANDED")
    print(f"target branch : {result.final_branch}")
    print(f"target HEAD   : {result.final_sha}")
    print(f"gate receipt  : {result.receipt_digest}")
    for member in result.members:
        print(f"  {member.lane_id:<12} {member.run_id}  {member.candidate_sha[:12]}  LANDED")
    print("one compare-and-swap moved the target once; every member is accepted")
    return 0


def handle_batch_reject(args: argparse.Namespace) -> int:
    """Handle ``orch batch reject``: abandon the batch, keep every candidate."""
    from dataclasses import asdict

    from saberops.merge_queue import MergeQueueError, reject_batch

    db = Database(args.db)
    try:
        batch = reject_batch(db, str(args.batch_id), note=args.note)
    except (MergeQueueError, sqlite3.OperationalError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"ok": True, "batch": asdict(batch)}, indent=2, sort_keys=True))
        return 0
    print(
        f"batch {batch.batch_id}: {batch.status.value}; every member candidate "
        "is preserved and can be accepted or rejected individually"
    )
    return 0


def handle_batch_undo(args: argparse.Namespace) -> int:
    """Handle ``orch batch undo``: restore the base; whole batch only."""
    from saberops.merge_queue import MergeQueueError, undo_batch

    db = Database(args.db)
    try:
        result = undo_batch(db, str(args.batch_id))
    except (MergeQueueError, sqlite3.OperationalError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2, sort_keys=True))
        else:
            print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(_batch_undo_payload(result), indent=2, sort_keys=True))
        return 0 if result.undone else 1
    if not result.undone:
        print(f"[!] Undo refused: {result.reason}", file=sys.stderr)
        return 1
    print("BATCH UNDONE")
    print(f"Target branch : {result.final_branch}")
    print(f"Restored SHA  : {result.restored_sha}")
    print(f"Kept branch   : {result.kept_branch}")
    print(f"Detail        : {result.reason}")
    return 0


def _latest_handoff(db: Database, run_id: str, capsule: bool = True) -> tuple[str, Handoff | None]:
    """Return ``(kind, latest resume capsule)``.

    ``--capsule`` is accepted for one release; the capsule is the one handoff.
    """
    from saberops.handoff import CAPSULE_KIND

    return CAPSULE_KIND, db.get_latest_handoff(run_id, CAPSULE_KIND)


def handle_handoff(args: argparse.Namespace) -> int:
    """Deprecated alias: ``orch status`` shows the latest handoff."""
    _print_view_alias_notice("handoff", "orch status <run-id>")
    kind, handoff = _latest_handoff(db_for_run(args, args.run_id), args.run_id, args.capsule)
    if handoff is None:
        print(json.dumps({"run_id": args.run_id, "kind": kind, "handoff": None}))
        return 0
    print(handoff.content)
    return 0


def handle_wait(args: argparse.Namespace) -> int:
    """Block on the durable event log; no model/status polling is involved."""
    db = db_for_run(args, args.run_id)
    deadline = time.monotonic() + max(0.0, args.timeout)
    after = max(0, args.after)
    meaningful = {
        "worker_completed",
        "worker_failed",
        "gate_passed",
        "gate_failed",
        "gate_completed",
        "review_completed",
        "manager_suspended",
        "manager_wake_requested",
        "manager_resumed",
        "manager_attention_required",
        "plan_step_ready",
        "plan_step_started",
        "plan_step_completed",
        "plan_step_blocked",
        "plan_step_failed",
        "orphan_detected",
        "run_cancelled",
        "run_completed",
        "run_failed",
        "run_ready",
    }
    # Subscribe before the first read so an event recorded by the detached
    # execution owner between the read and the wait cannot be missed.
    with subscribe_run(db.db_path, args.run_id) as wake:
        while True:
            events = db.get_events(args.run_id, after_id=after, limit=100)
            for event in events:
                after = event.id
                if event.event_type in meaningful:
                    print(
                        json.dumps(
                            {
                                "timeout": False,
                                "event": {
                                    "id": event.id,
                                    "type": event.event_type,
                                    "run_id": event.run_id,
                                    "attempt_id": event.attempt_id,
                                    "payload": event.payload,
                                    "created_at": event.created_at,
                                },
                            },
                            sort_keys=True,
                        )
                    )
                    return 0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(
                    json.dumps(
                        {"timeout": True, "run_id": args.run_id, "after": after}, sort_keys=True
                    )
                )
                return 0
            # Blocks on the run's cross-process wake channel; the only timeout
            # here is the caller's own --timeout budget.
            wake.wait(remaining)


def handle_reconcile(args: argparse.Namespace) -> int:
    """Handle explicit owner-invoked orphan reconciliation."""
    from saberops.supervisor import RunSupervisor

    db = db_for_run(args, args.run_id)
    try:
        result = RunSupervisor(db=db).reconcile(args.run_id, dry_run=args.dry_run)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


def handle_recover(args: argparse.Namespace) -> int:
    """Handle ``orch recover`` -- the dedicated supervisor cold-takeover owner.

    This CLI is intentionally distinct from ``orch run --run-id``: ordinary
    PENDING adoption stays PENDING-only.  Cold takeover of a RUNNING run
    requires a fenced execution-owner reservation handed down from the
    supervisor that pre-claimed the new generation.  Lacking that
    reservation (no env token, stale token, or no matching durable record)
    this entry fails closed before any checkpoint or attempt mutation.

    The :class:`OrchestratorService.recover_sync` invocation reads the
    environment reservation; the underlying orchestrator re-verifies the
    fenced generation against the durable execution owner row and confirms
    the predecessor is provably DEAD.
    """
    run_id = str(args.run_id).strip()
    if not run_id:
        print("[!] Run id is required", file=sys.stderr)
        return 1
    db = db_for_run(args, run_id)
    reservation = parse_owner_reservation()
    child_identity = ProcessIdentity.for_self()
    if reservation is None:
        db.record_event(
            run_id,
            "recovery_refused_no_authority",
            payload={"reason": "missing_complete_owner_reservation"},
        )
        print("[!] Recovery refused: missing complete owner reservation", file=sys.stderr)
        return 1
    try:
        # This is an atomic adoption, not an advisory identity update.  It
        # replaces the launcher's ProcessIdentity only when *both* halves of
        # the reservation still name the durable claim.
        db.claim_execution_owner(
            run_id,
            identity=child_identity,
            expect_owner_id=reservation.owner_id,
            expect_generation=reservation.generation,
        )
    except OwnershipError as exc:
        db.record_event(
            run_id,
            "recovery_refused_no_authority",
            payload={"reason": "reservation_adoption_failed", "error": str(exc)},
        )
        print(f"[!] Recovery refused: {exc}", file=sys.stderr)
        return 1
    service = OrchestratorService(db=db)
    try:
        result = service.recover_sync(run_id=run_id)
    except OwnershipError as exc:
        db.record_event(
            run_id,
            "recovery_refused_no_authority",
            payload={
                "reason": "fenced_authority_missing",
                "error": str(exc),
            },
        )
        print(f"[!] Recovery refused: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        db.record_event(
            run_id,
            "recovery_failed",
            payload={"error": str(exc)},
        )
        print(f"[!] Recovery failed: {exc}", file=sys.stderr)
        return 1
    finally:
        # Release this child process's owner claim so the orchestrator may
        # release the reservation made on its behalf by the supervisor.
        owner = db.get_execution_owner(run_id)
        if (
            owner is not None
            and owner.is_active
            and owner.owner_id == reservation.owner_id
            and owner.generation == reservation.generation
            and owner.identity == child_identity
        ):
            try:
                db.release_execution_owner(
                    run_id,
                    owner_id=reservation.owner_id,
                    generation=reservation.generation,
                    reason="recovery_finished",
                )
            except Exception:
                pass
    print("─" * 60)
    print(f"Run ID      : {result.run_id}")
    print(f"Status      : {result.status.value}")
    print(f"Gate Passed : {gate_summary_label(db, run_id)}")
    print(f"Summary     : {result.summary}")
    if result.branch_name:
        print(f"Branch      : {result.branch_name}")
    if result.commit_sha:
        print(f"Commit SHA  : {result.commit_sha}")
    if result.worktree_path:
        print(f"Worktree    : {result.worktree_path}")
    return 0 if result.passed else 1


def handle_status(args: argparse.Namespace) -> int:
    """Handle `orch status <run-id>` command."""
    service = OrchestratorService(db=db_for_run(args, args.run_id))
    run = service.get_run(args.run_id)
    if not run:
        print(f"Error: Run '{args.run_id}' not found in {service.db.db_path}", file=sys.stderr)
        return 1
    try:
        report = build_run_report(service.db, run.id)
    except ValueError as exc:
        # A tampered or unreadable frozen evidence row fails closed, exactly
        # as ``orch report`` does; the status view never silently drops it.
        print(f"Error: Could not read report for '{args.run_id}': {exc}", file=sys.stderr)
        return 1

    print(f"Run ID           : {run.id}")
    print(f"Task             : {run.task}")
    print(f"Target Repo      : {run.target_repo}")
    print(f"Base Commit      : {run.base_commit}")
    print(f"Tier             : {run.tier.value}")
    print(f"Role             : {service.run_routing_role(run.id)}")
    print(f"Training Allowed : {run.training_allowed}")
    print(f"Gate Command     : {run.gate_command}")
    print(f"Status           : {run.status.value}")
    print(f"Created At       : {run.created_at}")
    print(f"Completed At     : {run.completed_at or 'N/A'}")
    print(f"Summary          : {run.result_summary or 'N/A'}")
    supervision = service.db.get_supervision(run.id)
    if supervision is not None:
        print(f"Supervisor       : {supervision.supervisor_state or 'UNKNOWN'}")
        print(f"Worker PID       : {supervision.worker_pid or 'UNKNOWN'}")
        print(
            f"Worker Health    : {supervision.health_state.value} ({supervision.health_reason or 'UNKNOWN'})"
        )
        if (
            supervision.manager_state.value == "ATTENTION_REQUIRED"
            # A terminal run has already produced its outcome; an older stall
            # projection on its supervision row must not keep asking the owner
            # to review it (the job owns any continuation).
            and run.status not in TERMINAL_RUN_STATUSES
        ):
            print("Needs attention : yes — this run needs owner review")

    attempts = service.db.get_attempts_for_run(run.id)
    # Gate and review facts come from the one run-report projection; the
    # per-attempt worker text below stays raw because the canonical report
    # deliberately does not copy worker output.
    checks_by_attempt: dict[str, list[dict[str, Any]]] = {}
    for check_row in report["gate"]["checks"]:
        checks_by_attempt.setdefault(str(check_row["attempt_id"]), []).append(check_row)
    # Candidate-publication evidence comes from the durable event log so the
    # status surface stays consistent with what actually happened.
    publication_events = [
        event
        for event in service.get_events(run.id, limit=1000)
        if event.event_type == "candidate_published"
    ]
    if publication_events:
        latest = publication_events[-1]
        payload = latest.payload or {}
        print("\nCandidate Publication:")
        print("  Published : yes")
        print(f"  Remote    : {payload.get('remote_name', 'origin')}")
        print(f"  Branch    : {payload.get('remote_branch', payload.get('candidate_branch', ''))}")
        print(f"  Candidate : {payload.get('candidate_sha', '')}")
        print(f"  Verified  : {payload.get('verified_remote_sha', '')}")
    else:
        cfg_data: dict[str, object] = {}
        if run.config_json:
            try:
                loaded = json.loads(run.config_json)
                if isinstance(loaded, dict):
                    cfg_data = loaded
            except json.JSONDecodeError:
                pass
        if cfg_data.get("publish_candidate"):
            print("\nCandidate Publication: enabled, but no candidate was published")

    print(f"\nAttempts ({len(attempts)}):")

    for att in attempts:
        print(f"  Attempt #{att.attempt_number} [{att.provider} / {att.model}]")
        print(f"    Status   : {att.status.value}")
        print(f"    Branch   : {att.branch_name}")
        print(f"    Commit   : {att.commit_sha or 'N/A'}")
        print(f"    Worktree : {att.worktree_path}")
        if att.worker_error:
            print(f"    Error    : {att.worker_error}")

        if att.status != AttemptStatus.SUCCESS or att.worker_error:
            stderr_tail = _format_output_tail(att.worker_stderr)
            if stderr_tail:
                print("    Stderr tail:")
                for line in stderr_tail:
                    print(f"      {line}")
            else:
                stdout_tail = _format_output_tail(att.worker_stdout)
                if stdout_tail:
                    print("    Stdout tail:")
                    for line in stdout_tail:
                        print(f"      {line}")

        checks = checks_by_attempt.get(att.id, [])
        for chk in checks:
            pass_str = "PASS" if chk["passed"] else "FAIL"
            print(
                f"    Check    : Gate '{chk['gate_command']}' -> {pass_str} "
                f"(exit {chk['exit_code']})"
            )

    reviews = report["evidence"]["review_evidence"]
    if reviews:
        print(f"\nReviews ({len(reviews)}):")
        for rev in reviews:
            print(f"  Review [{rev['provider']} / {rev['model']}] -> {rev['verdict']}")
            print(f"    Summary  : {rev['summary']}")
            details_tail = _format_output_tail(
                rev["details"], max_lines=200, max_line_length=1000
            )
            if details_tail:
                print("    Feedback:")
                for line in details_tail:
                    print(f"      {line}")

    # The plan, handoff and event views emptied into status; ``report`` holds
    # the full evidence and ``--context`` prints any single durable ref.
    plan_payload = _run_plan_payload(service.db, run.id)
    print("\nPlan:")
    if plan_payload.get("legacy"):
        print("  (none persisted: no in-run plan rows for this run)")
    else:
        plan = plan_payload["plan"]
        print(f"  {plan['id']}  status {plan['status']}  version {plan['version']}")
        for step in plan_payload["steps"]:
            print(f"  {step['ordering']}. [{step['kind']}] {step['title']} - {step['status']}")

    kind, handoff = _latest_handoff(service.db, run.id)
    print("\nHandoff:")
    if handoff is None:
        print("  (none recorded)")
    else:
        print(f"  {kind}  created {handoff.created_at}")
        for line in (handoff.content or "").splitlines():
            print(f"  {line}")

    events = _event_tail(service.db.db_path, run.id, limit=20)
    print(f"\nRecent events (last {len(events)}; `orch report --context` for bounded refs):")
    if not events:
        print("  (none recorded)")
    for row in events:
        attempt = row["attempt_id"] if row["attempt_id"] else "-"
        print(f"  #{row['id']} {row['created_at']} {row['event_type']} (attempt {attempt})")
        payload_text = " ".join(_format_event_payload(row["payload_json"], 400).split())
        if payload_text and payload_text != "{}":
            print(f"      {payload_text[:400]}")

    return 0


def _bound_payload_strings(data: Any, max_length: int = 8000) -> Any:
    """Recursively bound all string values in data to their last max_length characters."""
    if isinstance(data, str):
        return data[-max_length:] if len(data) > max_length else data
    if isinstance(data, dict):
        return {k: _bound_payload_strings(v, max_length) for k, v in data.items()}
    if isinstance(data, list):
        return [_bound_payload_strings(item, max_length) for item in data]
    return data


def _format_event_payload(payload_raw: str | None, max_string_len: int = 8000) -> str:
    """Format and bound event JSON payload for display."""
    if payload_raw is None or not payload_raw.strip():
        return "{}"
    try:
        parsed = json.loads(payload_raw)
        bounded = _bound_payload_strings(parsed, max_length=max_string_len)
        return json.dumps(bounded, indent=2)
    except Exception:
        return payload_raw[-max_string_len:] if len(payload_raw) > max_string_len else payload_raw


def _event_tail(db_path: Path | str, run_id: str, limit: int) -> list[Any]:
    """Return the newest ``limit`` events for a run in chronological order."""
    resolved = Path(db_path).resolve()
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            """
            SELECT id, attempt_id, event_type, payload_json, created_at
            FROM (
                SELECT id, attempt_id, event_type, payload_json, created_at
                FROM events
                WHERE run_id = ?
                ORDER BY id DESC
                LIMIT ?
            )
            ORDER BY id ASC
            """,
            (run_id, max(1, limit)),
        ).fetchall()
    finally:
        conn.close()


def handle_events(args: argparse.Namespace) -> int:
    """Deprecated alias: ``orch status`` shows the run's recent events."""
    _print_view_alias_notice("events", "orch status <run-id>")
    db = _open_read_only_report_db(args)
    if db is None:
        return 1
    if db.get_run(args.run_id) is None:
        print(f"Error: Run '{args.run_id}' not found in {db.db_path}", file=sys.stderr)
        return 1
    limit = args.limit if args.limit is not None and args.limit > 0 else 200
    try:
        rows = _event_tail(db.db_path, args.run_id, limit)
    except sqlite3.Error as exc:
        print(f"Error: Database query failed: {exc}", file=sys.stderr)
        return 1
    if not rows:
        print(f"No events found for run '{args.run_id}'.")
        return 0
    for i, row in enumerate(rows):
        if i > 0:
            print()
        attempt_id = row["attempt_id"] if row["attempt_id"] else "-"
        print(f"Event ID   : {row['id']}")
        print(f"Created At : {row['created_at']}")
        print(f"Attempt ID : {attempt_id}")
        print(f"Event Type : {row['event_type']}")
        print(f"Payload    :\n{_format_event_payload(row['payload_json'])}")
    return 0


def handle_observability(args: argparse.Namespace) -> int:
    """Deprecated alias: ``orch report --json`` prints the same evidence."""
    _print_view_alias_notice("observability", "orch report <run-id> --json")
    args.json = True
    return handle_report(args)


def _open_read_only_report_db(args: argparse.Namespace) -> Database | None:
    """Open the run's store read-only for the report/monitor surface.

    Returns ``None`` (after printing a diagnostic) when no store exists.
    The projection never mutates the run: refreshes re-open the store
    read-only on every iteration.
    """
    explicit = _explicit_db(args)
    path = Path(explicit) if explicit else run_store_path(args.run_id)
    resolved = path.resolve()
    if not resolved.is_file():
        print(f"Error: Database not found at {resolved}", file=sys.stderr)
        return None
    return Database(resolved, read_only=True)


def handle_report(args: argparse.Namespace) -> int:
    """Handle the strictly read-only canonical run evidence command.

    One view over one run: the canonical report (``report``), one bounded
    durable evidence ref or the ref list (``--context``), and the live
    follow frames (``--follow``) that replaced ``orch monitor``.
    """
    if getattr(args, "follow", False):
        return _follow_report(args)
    db = _open_read_only_report_db(args)
    if db is None:
        return 1
    context = getattr(args, "context", None)
    if context is not None:
        try:
            if context:
                print(context_json(db, args.run_id, context))
            else:
                print(json.dumps(list_context_refs(db, args.run_id), separators=(",", ":")))
        except (OSError, sqlite3.Error, ValueError) as exc:
            print(f"[!] Context operation failed: {exc}", file=sys.stderr)
            return 1
        return 0
    try:
        report = build_run_report(db, args.run_id)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Error: Could not read report for '{args.run_id}': {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        sys.stdout.buffer.write(canonical_report_json(report) + b"\n")
    else:
        print(render_report_text(report))
    return 0


def _follow_report(args: argparse.Namespace) -> int:
    """Follow one run live with the canonical projection (read-only polling).

    Each refresh re-opens the store read-only and rebuilds the same
    canonical report that ``orch report`` emits, so the live view and
    the post-run report can never disagree on semantics.  Terminal
    states exit 0 after rendering the final frame; ``--timeout``
    exits 2 while the run is still active; ``--once`` renders one
    frame and exits 0.
    """
    interval = max(0.5, float(getattr(args, "interval", 2.0) or 2.0))
    timeout = max(0.0, float(getattr(args, "timeout", 0.0) or 0.0))
    once = bool(getattr(args, "once", False))
    deadline = time.monotonic() + timeout if timeout > 0 else None
    try:
        while True:
            db = _open_read_only_report_db(args)
            if db is None:
                return 1
            try:
                report = build_run_report(db, args.run_id)
            except (OSError, sqlite3.Error, ValueError) as exc:
                print(
                    f"Error: Could not read report for '{args.run_id}': {exc}",
                    file=sys.stderr,
                )
                return 1
            print(render_monitor_frame(report))
            print("", flush=True)
            if once or is_terminal_report(report):
                return 0
            if deadline is not None and time.monotonic() >= deadline:
                print(
                    f"Follow timeout after {timeout:.0f}s; run '{args.run_id}' "
                    "is still active.",
                    file=sys.stderr,
                )
                return 2
            sleep_for = interval
            if deadline is not None:
                sleep_for = max(0.0, min(interval, deadline - time.monotonic()))
            time.sleep(sleep_for)
    except KeyboardInterrupt:
        print("Follow interrupted; run is untouched.", file=sys.stderr)
        return 130


def handle_monitor(args: argparse.Namespace) -> int:
    """Deprecated alias: ``orch report --follow`` renders the same frames."""
    _print_view_alias_notice("monitor", "orch report <run-id> --follow")
    args.follow = True
    return handle_report(args)


def _owner_store_runs(repo_arg: Path | str, limit: int) -> tuple[Any, list[Any]] | None:
    """Runs for one project from the owner store the scheduler writes to.

    Jobs and their runs are owned by the owner store (``orch scheduler run``
    and the MCP server both open it), so a project-local listing alone can miss
    every scheduled run.  Returns ``(owner_db, runs)`` or ``None`` when there is
    no owner store yet or the path is not a repository.
    """
    from saberops.db import get_default_db_path
    from saberops.project import ProjectIdentityError, compute_project_identity

    owner_path = get_default_db_path()
    if not Path(owner_path).exists():
        return None
    try:
        project_id = compute_project_identity(repo_arg).project_id
    except ProjectIdentityError:
        return None
    owner_db = Database(owner_path, read_only=True)
    return owner_db, owner_db.list_runs(limit=limit, project_id=project_id)


def handle_list(args: argparse.Namespace) -> int:
    """Handle `orch list` command.

    Without an explicit ``--db`` the listing is project-local so runs from
    unrelated repositories are never presented together.  Scheduled runs live
    in the owner store, so that store is read for this project's runs too and
    both stores are named in the output: a run the scheduler created must never
    look missing.
    """
    repo_arg = getattr(args, "repo", None) or Path.cwd()
    owner_runs: list[Any] = []
    owner_db: Database | None = None
    if _explicit_db(args) is not None:
        db = Database(_explicit_db(args))
    else:
        try:
            db = db_for_repo(args, repo_arg)
        except ProjectStateConflictError:
            raise
        except ProjectIdentityError:
            # Not a repository at all: show the preserved global store.
            db = Database(get_default_db_path())
        else:
            found = _owner_store_runs(repo_arg, args.limit)
            if found is not None and Path(found[0].db_path) != Path(db.db_path):
                owner_db, owner_runs = found
    service = OrchestratorService(db=db)
    project_runs = service.list_runs(limit=args.limit)
    merged: dict[str, Any] = {run.id: run for run in project_runs}
    run_services: dict[str, OrchestratorService] = {run.id: service for run in project_runs}
    if owner_db is not None:
        owner_service = OrchestratorService(db=owner_db)
        for run in owner_runs:
            if run.id not in merged:
                merged[run.id] = run
                run_services[run.id] = owner_service
    runs = sorted(merged.values(), key=lambda run: run.created_at, reverse=True)[: args.limit]
    if not runs:
        print(f"No runs found in database {service.db.db_path}.")
        if owner_db is not None:
            print(f"Also checked the owner database {owner_db.db_path}: no runs for this project.")
        return 0

    header = f"{'RUN ID':<16} {'STATUS':<12} {'ROLE':<10} {'CREATED AT':<24} {'TASK'}"
    print(header)
    print("─" * len(header))
    for r in runs:
        task_snippet = (r.task[:40] + "...") if len(r.task) > 40 else r.task
        # Each row is read from the store that owns it: a merged listing must
        # not ask one store about another store's run.
        try:
            role = run_services[r.id].run_routing_role(r.id)
        except Exception:  # noqa: BLE001 - a role label never hides a run
            role = ""
        print(
            f"{r.id:<16} {r.status.value:<12} {role:<10} "
            f"{r.created_at[:19]:<24} {task_snippet}"
        )
    print(f"Database: {service.db.db_path}")
    if owner_db is not None:
        print(f"Owner database: {owner_db.db_path}")
    return 0


def handle_provenance(args: argparse.Namespace) -> int:
    """Handle `orch provenance <rev>` (H44, ADR-0102).

    Reads only Git and the store that owns the run named by the commit, so a
    fresh clone with the trailer resolves even when its notes ref was never
    fetched.  The note adds the gate and review facts when present.
    """
    from saberops.provenance import ProvenanceError, resolve_commit_provenance

    repo = Path(args.repo).resolve() if args.repo else Path.cwd()
    explicit = _explicit_db(args)
    db = Database(explicit) if explicit is not None else None
    try:
        record = resolve_commit_provenance(repo, str(args.rev), db=db)
    except (ProvenanceError, RuntimeError, ValueError, OSError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    payload = record.as_dict()
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    run = payload["run"] or {}
    attempt = payload["attempt"] or {}
    job = payload["job"] or {}
    review = payload["review"] or {}
    transcript = payload["transcript"] or {}
    note = payload["note"]
    print(f"Commit: {record.commit}")
    print(f"Repository: {record.repo}")
    print(
        f"Note: {'present' if note else 'not fetched or absent'} "
        f"under {record.note_ref} (notes stay local until the owner fetches "
        "or pushes that ref)"
    )
    print(f"  Run        : {run.get('run_id') or record.trailers.get('SaberOps-Run') or 'unknown'}")
    print(f"  Job        : {job.get('job_id') or record.trailers.get('SaberOps-Job') or 'none'}")
    print(
        "  Attempt    : "
        f"{attempt.get('attempt_id') or record.trailers.get('SaberOps-Attempt') or 'unknown'}"
    )
    print(f"  Base       : {record.trailers.get('SaberOps-Base') or 'unknown'}")
    print(
        "  Worker     : "
        f"{attempt.get('provider') or record.trailers.get('SaberOps-Worker') or 'unknown'}"
        "/"
        f"{attempt.get('model') or record.trailers.get('SaberOps-Model') or 'unknown'}"
    )
    if note:
        print(
            f"  Gate       : {note.get('SaberOps-Gate')} "
            f"({note.get('SaberOps-Gate-Receipt')})"
        )
        print(
            f"  Review     : {note.get('SaberOps-Review')} "
            f"{note.get('SaberOps-Review-Verdict')} "
            f"({note.get('SaberOps-Review-Findings')} findings)"
        )
        print(
            f"  Accepted   : {note.get('SaberOps-Accepted-At')} "
            f"on {note.get('SaberOps-Final-Branch')}"
        )
    elif review:
        print(
            f"  Review     : {review.get('review_id')} {review.get('verdict')} "
            f"({review.get('findings')} findings; no acceptance note)"
        )
    print(f"  Transcript : {transcript.get('path') or 'none'} [{transcript.get('state')}]")
    if transcript.get("message"):
        print(f"               {transcript['message']}")
    if record.verified is False:
        print(
            "  WARNING    : the commit does not match the stored attempt's candidate "
            "commit; the trailer/note names records that do not bind to this commit"
        )
    if record.store_error:
        print(f"  Store      : unavailable ({record.store_error})")
    if job.get("goal"):
        print(f"  Job goal   : {job['goal']}")
    return 0


def handle_cleanup(args: argparse.Namespace) -> int:
    """Handle `orch cleanup <run-id>` and the opt-in `orch cleanup --landed` sweep."""
    run_id = getattr(args, "run_id", None)
    landed = bool(getattr(args, "landed", False))
    if landed and run_id:
        print("[!] Use either a run id or --landed, not both.", file=sys.stderr)
        return 2
    if landed:
        return _handle_cleanup_landed(args)
    if not run_id:
        print("[!] cleanup requires a run id, or --landed.", file=sys.stderr)
        return 2
    service = OrchestratorService(db=db_for_run(args, run_id))

    print(f"[*] Cleaning up attempt worktrees for run '{run_id}'...")
    try:
        res = service.cleanup_run(run_id)
    except Exception as exc:
        print(f"[!] Cleanup failed: {exc}", file=sys.stderr)
        return 1

    print("─" * 60)
    if res["removed"]:
        print(f"Removed clean worktree(s) ({len(res['removed'])}):")
        for path in res["removed"]:
            print(f"  ✓ {path}")

    if res["skipped_dirty"]:
        print(f"\nSkipped dirty worktree(s) for inspection ({len(res['skipped_dirty'])}):")
        for path in res["skipped_dirty"]:
            print(f"  ! {path}")

    if res["skipped_missing"]:
        print(f"\nAlready removed / missing ({len(res['skipped_missing'])}):")
        for path in res["skipped_missing"]:
            print(f"  - {path}")

    return 0


def _handle_cleanup_landed(args: argparse.Namespace) -> int:
    """Retire clean attempt worktrees whose candidate is verified landed."""
    repo = (
        Path(args.project_repo).resolve() if args.project_repo else Path.cwd().resolve()
    )
    if not repo.exists() or not GitManager.is_git_repo(repo):
        print(f"[!] Not a Git repository: {repo}", file=sys.stderr)
        return 1
    db = db_for_repo(args, repo)
    print(f"[*] Retiring verified-landed clean worktrees for '{repo}'...")
    report = retire_landed_worktrees(
        db,
        repo_root=repo,
        audit=database_audit_sink(db),
    )

    print("─" * 60)
    if report.removed:
        print(f"Removed clean landed worktree(s) ({len(report.removed)}):")
        for path in report.removed:
            print(f"  ✓ {path}")
    else:
        print("No clean verified-landed worktrees to remove.")
    if report.kept:
        reasons: dict[str, list[str]] = {}
        for kept in report.kept:
            reasons.setdefault(kept.reason, []).append(kept.path)
        print(f"\nKept ({len(report.kept)}), reasons:")
        for reason, paths in sorted(reasons.items()):
            print(f"  · {reason}: {len(paths)}")
            for path in paths:
                print(f"      {path}")
        overdue = [kept for kept in report.kept if kept.beyond_retention]
        if overdue:
            print(
                f"\n{len(overdue)} kept worktree(s) are older than the "
                f"{report.retention_days}-day retention bound; inspect before "
                "any explicit per-run cleanup."
            )
    print(
        f"\nScanned {report.scanned_runs} run(s) with existing worktrees; "
        f"removed {len(report.removed)}, kept {len(report.kept)}."
    )
    return 0


def _gc_read_only_db(args: argparse.Namespace, repo: Path) -> Database | None:
    """Open the most specific existing store read-only, or None when absent.

    A dry run must not create a database, WAL file or schema, so a missing
    store yields ``None`` and the inventory reports every Git artifact as
    UNKNOWN/KEEP rather than adopting it.
    """
    explicit = _explicit_db(args)
    candidates = (
        [Path(explicit)]
        if explicit is not None
        else [Path(project_db_path_for_repo(repo)), Path(get_default_db_path())]
    )
    for candidate in candidates:
        if candidate.exists():
            return Database(candidate, read_only=True)
    return None


def _gc_inventory_payload(inventory: Inventory, preview: GcPreview) -> dict[str, Any]:
    return {
        "repo_root": inventory.repo_root,
        "project_id": inventory.project_id,
        "generated_at": inventory.generated_at.isoformat(),
        "warnings": list(inventory.warnings),
        "policy_ref": preview.policy_ref,
        "approved": preview.approved,
        "preview_id": preview.preview_id,
        "candidates": [
            {
                "artifact_class": c.artifact_class.value,
                "action": c.action.value,
                "reference": c.reference,
                "identity": c.identity,
                "owner": c.owner,
                "reason": c.reason,
                "estimated_bytes": c.estimated_bytes,
            }
            for c in preview.candidates
        ],
        "exclusions": [
            {
                "artifact_class": e.artifact_class.value,
                "reference": e.reference,
                "reason": e.reason,
            }
            for e in preview.exclusions
        ],
        "estimated_reclaimable_bytes": preview.estimated_reclaimable_bytes,
        "inventory": [
            {
                "artifact_class": item.artifact_class.value,
                "reference": item.reference,
                "identity": item.identity,
                "owner": item.owner,
                "ownership": item.ownership.value,
                "reason": item.reason,
                "size_bytes": item.size_bytes,
                "reclaimable_bytes": item.reclaimable_bytes,
            }
            for item in inventory.items
        ],
    }


def _print_gc_report(inventory: Inventory, preview: GcPreview) -> None:
    print(f"[*] Storage inventory for {inventory.repo_root} ({len(inventory.items)} artifacts)")
    for item in inventory.items:
        size = "?" if item.size_bytes is None else str(item.size_bytes)
        print(
            f"  {item.artifact_class.value:<16} {item.ownership.value:<14} "
            f"{size:>12}B  {item.reference}  [{item.reason}]"
        )
    for warning in inventory.warnings:
        print(f"  ! {warning}")
    print("─" * 60)
    if preview.policy_ref is None:
        print("[*] No validated standing owner policy: inventory/report only (nothing eligible).")
    else:
        print(f"[*] Standing policy: {preview.policy_ref}")
    if preview.candidates:
        print(f"[*] Eligible candidates ({len(preview.candidates)}):")
        for candidate in preview.candidates:
            size = "unknown" if candidate.estimated_bytes is None else str(candidate.estimated_bytes)
            print(
                f"  → {candidate.action.value}: {candidate.reference} "
                f"[{candidate.reason}] est={size}B"
            )
    if preview.exclusions:
        print(f"[*] Kept ({len(preview.exclusions)}), reasons:")
        reasons: dict[str, int] = {}
        for exclusion in preview.exclusions:
            reasons[exclusion.reason] = reasons.get(exclusion.reason, 0) + 1
        for reason, count in sorted(reasons.items()):
            print(f"  · {reason}: {count}")


def handle_gc(args: argparse.Namespace) -> int:
    """Handle `orch gc [--dry-run|--apply] [--class ...] [--json]`."""
    repo = (
        Path(args.project_repo).resolve() if args.project_repo else Path.cwd().resolve()
    )
    if not repo.exists() or not GitManager.is_git_repo(repo):
        print(f"[!] Not a Git repository: {repo}", file=sys.stderr)
        return 1
    classes: tuple[ArtifactClass, ...] | None = (
        tuple(ArtifactClass(value) for value in args.artifact_class)
        if args.artifact_class
        else None
    )
    policy_path = Path(args.policy) if args.policy else default_gc_policy_path()
    try:
        policy = load_gc_policy(policy_path)
    except GcPolicyError as exc:
        print(f"[!] Invalid GC policy: {exc}", file=sys.stderr)
        return 1
    effective_policy_path = policy_path if policy_path.exists() else None

    if not args.apply:
        db = _gc_read_only_db(args, repo)
        inventory = build_inventory(db, repo_root=repo)
        preview = preview_gc(
            inventory,
            policy=policy,
            policy_path=effective_policy_path,
            classes=classes,
        )
        if args.json:
            print(json.dumps(_gc_inventory_payload(inventory, preview), indent=2, sort_keys=True))
        else:
            _print_gc_report(inventory, preview)
        return 0

    if not policy.approved:
        print(
            "[!] Refusing --apply: no validated standing owner policy authorizes "
            "destructive GC.",
            file=sys.stderr,
        )
        return 1
    db = db_for_repo(args, repo)
    inventory = build_inventory(db, repo_root=repo)
    preview = preview_gc(
        inventory,
        policy=policy,
        policy_path=effective_policy_path,
        classes=classes,
    )
    result = apply_gc(
        preview,
        preview.candidates,
        db=db,
        repo_root=repo,
        audit=database_audit_sink(db),
    )
    payload = _gc_inventory_payload(inventory, preview)
    payload["apply"] = {
        "applied": [
            {
                "reference": outcome.candidate.reference,
                "action": outcome.candidate.action.value,
                "reason": outcome.reason,
                "actual_bytes": outcome.actual_bytes,
            }
            for outcome in result.applied
        ],
        "refused": [
            {
                "reference": outcome.candidate.reference,
                "action": outcome.candidate.action.value,
                "reason": outcome.reason,
            }
            for outcome in result.refused
        ],
        "audit_uncertain": result.audit_uncertain,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        if result.audit_uncertain:
            return 1
    else:
        _print_gc_report(inventory, preview)
        print("─" * 60)
        print(f"[*] Applied {len(result.applied)} action(s); refused {len(result.refused)}.")
        for outcome in result.applied:
            if outcome.reason == "audit-uncertain":
                print(
                    f"  ! {outcome.candidate.action.value}: "
                    f"{outcome.candidate.reference} (audit uncertain)"
                )
            else:
                print(f"  ✓ {outcome.candidate.action.value}: {outcome.candidate.reference}")
        for outcome in result.refused:
            print(f"  ! kept {outcome.candidate.reference} [{outcome.reason}]")
        if result.audit_uncertain:
            print("[!] Audit persistence failed after a completed action; reconcile required.")
            return 1
    return 0


def handle_models(
    args: argparse.Namespace,
    *,
    registry: AdapterRegistry | None = None,
    db: Database | None = None,
) -> int:
    """Handle `orch models` command."""
    if registry is None:
        registry = AdapterRegistry.default()
    if db is None:
        db = Database(getattr(args, "db", None))
    service = OrchestratorService(db=db, registry=registry)
    try:
        snap = load_effective_routing()
    except RoutingConfigError as exc:
        print(f"[!] Routing config invalid: {exc}", file=sys.stderr)
        return 1
    print("Configured Multi-Provider Execution Roles & Routing Chains:\n")
    print(f"Routing Source: {snap.source} {snap.source_path or '(packaged default)'}")
    print(f"Content Hash: {snap.content_hash}\n")
    for notice in snap.notices:
        print(f"Note: {notice}")
    print("BUILD:\n")
    for number, group in enumerate(snap.groups_for(JobRole.BUILD), start=1):
        for c in group:
            avail = "✓ available" if registry.is_available(c.provider) else "✗ unavailable"
            print(f"  {number}. → [{c.provider}] {c.model} ({avail})")
    if snap.strong_start:
        print("\nBUILD strong start (stronger-model setting):")
        for number, group in enumerate(snap.strong_start, start=1):
            for c in group:
                avail = "✓ available" if registry.is_available(c.provider) else "✗ unavailable"
                print(f"  {number}. → [{c.provider}] {c.model} ({avail})")

    print("\nLocal Provider Status:")
    quota_rows = service.list_quota()
    for prov in _DOCTOR_PROVIDERS:
        status = _provider_status_line(registry, prov, quota_rows)
        print(f"  • {prov:<12}: {status}")

    return 0


def handle_routing_show(args: argparse.Namespace) -> int:
    try:
        snap = load_effective_routing()
    except RoutingConfigError as exc:
        print(f"[!] Routing config invalid: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        payload = {
            "source": snap.source,
            "source_path": snap.source_path,
            "content_hash": snap.content_hash,
            "schema_version": snap.schema_version,
            "migrated_from": snap.migrated_from,
            "roles": {
                "BUILD": [
                    [f"{c.provider}/{c.model}" for c in group]
                    for group in snap.groups_for(JobRole.BUILD)
                ],
                "strong_start": [
                    [f"{c.provider}/{c.model}" for c in group]
                    for group in snap.strong_start
                ],
            },
            "migrated_roles": list(snap.migrated_roles),
            "notices": list(snap.notices),
            "managed_elsewhere": {
                "PLAN": "orch mcp status",
                "CHECK": "orch reviewer show",
            },
        }
        print(json.dumps(payload, indent=2))
        return 0
    print(f"Source: {snap.source} {snap.source_path or '(packaged default)'}")
    print(f"Hash: {snap.content_hash}")
    print(f"Schema: {snap.schema_version}")
    if snap.migrated_from is not None:
        print(
            f"Note: migrated in memory from schema {snap.migrated_from}; "
            "run `orch routing migrate --write` to persist"
        )
    if snap.migrated_roles:
        print(
            "Note: retired roles migrated in memory: "
            f"{', '.join(snap.migrated_roles)} -> BUILD/strong_start; "
            "run `orch routing migrate --write` to persist"
        )
    for notice in snap.notices:
        print(f"Note: {notice}")
    print("BUILD:")
    for number, group in enumerate(snap.groups_for(JobRole.BUILD), start=1):
        print(f"  {number}.", [f"{c.provider}/{c.model}" for c in group])
    print("strong_start (build route's stronger-model setting):")
    for number, group in enumerate(snap.strong_start, start=1):
        print(f"  {number}.", [f"{c.provider}/{c.model}" for c in group])
    print("PLAN: your connected agent plans the work (see 'orch mcp status')")
    print("CHECK: see 'orch reviewer show'")
    return 0


def handle_routing_validate(args: argparse.Namespace) -> int:  # noqa: ARG001
    user_path = get_user_routing_path()
    if not user_path.is_file():
        print(f"No user routing config at {user_path}; packaged defaults are effective.")
        try:
            snap = load_effective_routing()
            print(f"Packaged default valid (hash {snap.content_hash})")
        except RoutingConfigError as exc:
            print(f"[!] Packaged default invalid: {exc}", file=sys.stderr)
            return 1
        return 0
    try:
        snap = load_effective_routing()
        print(f"Routing config valid at {snap.source_path} (hash {snap.content_hash})")
        for notice in snap.notices:
            print(f"Note: {notice}")
        return 0
    except RoutingConfigError as exc:
        print(f"[!] Routing config invalid: {exc}", file=sys.stderr)
        return 1


def handle_routing_init(args: argparse.Namespace) -> int:
    try:
        dest = init_user_config(force=bool(getattr(args, "force", False)))
        print(f"Routing config initialized at {dest}")
        return 0
    except RoutingConfigError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1


def _routing_role_or_refuse(role_raw: str) -> str | None:
    """Return the normalized routed role, or print a pointer and return None."""
    cleaned = str(role_raw).strip().upper()
    if cleaned in ("ORCHESTRATOR", "REVIEWER", "PLAN", "CHECK"):
        pointer = (
            "orch mcp status" if cleaned in ("ORCHESTRATOR", "PLAN")
            else "orch reviewer show"
        )
        print(f"[!] Role {cleaned!r} is managed elsewhere; see '{pointer}'", file=sys.stderr)
        return None
    if cleaned in ("BUILD", "WORKER", "SURGEON", "INTEGRATOR"):
        # Load-time migration aliases for stored role names.
        return "BUILD"
    if cleaned in ("STRONG_START", "STRONG-START"):
        return "STRONG_START"
    print(
        f"[!] Unknown routing role {role_raw!r}: expected build or strong_start",
        file=sys.stderr,
    )
    return None


def _read_raw_user_routing() -> tuple[Path | None, dict[str, Any] | None, str | None]:
    """Return (path, raw document, error) for the user routing file.

    The third element is an error string when the file exists but cannot
    be read as a JSON object; the document is None when no user file exists.
    """
    from saberops.routing_config import get_user_routing_path as _user_path

    user_path = _user_path()
    if not user_path.is_file():
        return None, None, None
    try:
        raw_text = user_path.read_text(encoding="utf-8")
    except OSError as exc:
        return user_path, None, f"Routing config at {user_path}: cannot read: {exc}"
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return user_path, None, f"Routing config at {user_path}: invalid JSON: {exc}"
    if not isinstance(data, dict):
        return user_path, None, f"Routing config at {user_path}: top-level must be JSON object"
    return user_path, data, None


def handle_routing_migrate(args: argparse.Namespace) -> int:
    from saberops.routing_config import canonical_routing_payload, save_user_routing

    user_path, data, error = _read_raw_user_routing()
    if error is not None:
        print(f"[!] {error}", file=sys.stderr)
        return 1
    if data is None:
        print("Packaged default is schema 3; no user routing file to migrate.")
        return 0
    raw_version = data.get("schema_version")
    roles_obj_raw = data.get("roles")
    roles_obj: dict[str, Any] = roles_obj_raw if isinstance(roles_obj_raw, dict) else {}
    retired = [role for role in ("WORKER", "SURGEON", "INTEGRATOR") if role in roles_obj]
    if raw_version == 3 and not retired:
        print(f"User routing config at {user_path} is current; nothing to do.")
        return 0
    if raw_version not in (1, 2, 3):
        print(f"[!] Routing config at {user_path}: unsupported schema_version {raw_version!r}",
              file=sys.stderr)
        return 1
    try:
        migrated = canonical_routing_payload(data)
    except RoutingConfigError as exc:
        print(f"[!] Routing config invalid: {exc}", file=sys.stderr)
        return 1
    print(f"User routing config at {user_path} needs migration; preview:")
    if raw_version in (1, 2):
        for tier in ("T1", "T2", "T3"):
            section = data.get(tier)
            if isinstance(section, dict):
                for sub, chain in section.items():
                    print(
                        f"  old {tier}.{sub}:",
                        list(chain) if isinstance(chain, list) else chain,
                    )
    for role in retired:
        groups = roles_obj.get(role) or []
        print(f"  old {role}:", [list(group.get("routes", ())) for group in groups])
        if role == "SURGEON":
            print("    -> BUILD strong_start (the build route's stronger-model setting)")
        elif role == "INTEGRATOR":
            print("    -> dropped (landing is a deterministic engine stage, not a role)")
        else:
            print("    -> BUILD")
    for role, groups in migrated["roles"].items():
        print(f"  new {role}:")
        for number, group in enumerate(groups, start=1):
            print(f"    {number}.", list(group["routes"]))
    print("  new strong_start:")
    for number, group in enumerate(migrated.get("strong_start", []), start=1):
        print(f"    {number}.", list(group["routes"]))
    if not bool(getattr(args, "write", False)):
        print("Dry run: nothing written. Re-run with --write to persist (with backup).")
        return 0
    from datetime import datetime

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    assert user_path is not None
    backup = user_path.with_name(f"{user_path.name}.bak-{stamp}")
    counter = 0
    while backup.exists():
        counter += 1
        backup = user_path.with_name(f"{user_path.name}.bak-{stamp}.{counter}")
    try:
        backup.write_bytes(user_path.read_bytes())
    except OSError as exc:
        print(f"[!] Cannot back up {user_path}: {exc}", file=sys.stderr)
        return 1
    try:
        dest = save_user_routing(migrated)
    except RoutingConfigError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Backed up {user_path} to {backup}")
    print(f"Wrote schema-3 routing config to {dest}")
    return 0


def _edit_role_chain(args: argparse.Namespace, op: str) -> int:
    from saberops.routing_config import (
        add_candidate_to_chain,
        canonical_routing_payload,
        load_effective_routing_payload,
        move_group_in_chain,
        remove_candidate_from_chain,
        reorder_chain_groups,
        save_user_routing,
    )

    role = _routing_role_or_refuse(str(getattr(args, "role", "")))
    if role is None:
        return 1
    user_path, data, error = _read_raw_user_routing()
    if error is not None:
        print(f"[!] {error}", file=sys.stderr)
        return 1
    if data is not None and data.get("schema_version") in (1, 2):
        print("[!] User routing file is schema 1/2; run `orch routing migrate` first",
              file=sys.stderr)
        return 1
    try:
        payload = load_effective_routing_payload()
        if op == "add":
            payload = add_candidate_to_chain(
                payload,
                role=role,
                candidate_id=str(getattr(args, "candidate_id", "")),
                group=getattr(args, "group", None),
            )
        elif op == "remove":
            payload = remove_candidate_from_chain(
                payload,
                role=role,
                candidate_id=str(getattr(args, "candidate_id", "")),
            )
        elif op == "move":
            payload = move_group_in_chain(
                payload,
                role=role,
                group=int(args.group),
                direction=str(getattr(args, "direction", "")),
            )
        elif op == "reorder":
            payload = reorder_chain_groups(
                payload,
                role=role,
                order=[int(entry) for entry in args.order],
            )
        else:
            print(f"[!] Unknown routing edit {op!r}", file=sys.stderr)
            return 1
        canonical_routing_payload(payload)
        dest = save_user_routing(payload)
    except RoutingConfigError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Updated {role} chain in {dest}:")
    for number, group in enumerate(payload["roles"][role], start=1):
        print(f"  {number}.", list(group["routes"]))
    return 0


def handle_routing_add(args: argparse.Namespace) -> int:
    return _edit_role_chain(args, "add")


def handle_routing_remove(args: argparse.Namespace) -> int:
    return _edit_role_chain(args, "remove")


def handle_routing_move(args: argparse.Namespace) -> int:
    return _edit_role_chain(args, "move")


def handle_routing_reorder(args: argparse.Namespace) -> int:
    return _edit_role_chain(args, "reorder")


def handle_routing_suggest(args: argparse.Namespace) -> int:
    """Handle `orch routing suggest`."""
    from saberops.routing_config import suggest_default_routes

    suggestions = suggest_default_routes(provider=getattr(args, "provider", None))
    if getattr(args, "json", False):
        print(json.dumps({"suggestions": suggestions}, indent=2, sort_keys=True))
        return 0
    if not suggestions:
        print(
            "No suggested default routes available; run `orch access discover <connection-id>` "
            "and `orch posture verify <provider>` first."
        )
        return 0
    for item in suggestions:
        print(f"{item['provider']}: {item['candidate_id']} (connection {item['connection_id']})")
    return 0


def handle_routing_accept_default(args: argparse.Namespace) -> int:
    """Handle `orch routing accept-default`."""
    from saberops.jobs.models import JobRole
    from saberops.routing_config import (
        RoutingConfigError,
        add_candidate_to_chain,
        canonical_routing_payload,
        load_effective_routing_payload,
        save_user_routing,
        suggest_default_routes,
    )

    suggestions = suggest_default_routes(provider=getattr(args, "provider", None))
    if not suggestions:
        print(
            "[!] No suggested default routes available; run "
            "`orch access discover <connection-id>` and `orch posture verify <provider>` first.",
            file=sys.stderr,
        )
        return 1
    try:
        payload = load_effective_routing_payload()
        if payload.get("schema_version") in (1, 2):
            payload = canonical_routing_payload(payload)
        added: list[str] = []
        for item in suggestions:
            cid = item["candidate_id"]
            payload = add_candidate_to_chain(payload, role=JobRole.BUILD, candidate_id=cid)
            added.append(cid)
        canonical_routing_payload(payload)
        dest = save_user_routing(payload)
    except RoutingConfigError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(
            json.dumps(
                {"accepted": added, "path": str(dest), "build_chain": payload["roles"]["BUILD"]},
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"Accepted default BUILD route(s) in {dest}: {', '.join(added)}")
    return 0


def _resolve_repo_for_project_settings(args: argparse.Namespace) -> Path:
    """Return the explicit ``--repo`` arg as a resolved Path.

    Project-scoped settings always need an explicit repository; the
    existing orch surfaces already converge on a ``--repo`` flag for
    this purpose.  The argument is registered with
    ``dest='project_repo'`` on both the parent and the leaf subparsers
    so it can appear before or after the leaf command.
    """
    raw = str(getattr(args, "project_repo", "") or "").strip()
    if not raw:
        print("[!] --repo is required for project-scoped settings", file=sys.stderr)
        raise SystemExit(2)
    return Path(raw).expanduser().resolve()


def handle_project_gate_scratch_show(args: argparse.Namespace) -> int:
    """Handle ``orch project gate-scratch show``."""
    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        payload = OrchestratorService.get_project_gate_scratch_policy(repo)
    except GateScratchPolicyError as exc:
        print(f"[!] Project gate-scratch policy is invalid: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
        return 0
    print(f"Mode          : {payload['mode']}")
    print(f"Label         : {payload['label']}")
    print(f"Default (DISK): {'yes' if payload['is_default'] else 'no'}")
    return 0


def handle_project_gate_scratch_set(args: argparse.Namespace) -> int:
    """Handle ``orch project gate-scratch set <mode>``."""
    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        path = OrchestratorService.set_project_gate_scratch_policy(repo, str(args.mode))
    except GateScratchPolicyError as exc:
        print(f"[!] Project gate-scratch policy is invalid: {exc}", file=sys.stderr)
        return 1
    print(f"Project gate-scratch mode set to '{args.mode}' at {path}")
    return 0


def handle_project_show(args: argparse.Namespace) -> int:
    """Handle ``orch project show`` (effective owner-facing settings)."""
    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    summary = effective_policy_summary(repo)
    if "error" in summary:
        print(f"[!] {summary['error']}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    print(f"Gate            : {summary['gate_effective'] or '(not configured)'}")
    print(f"  configured    : {'yes' if summary['gate_configured'] else 'no'}")
    print(f"Data policy     : {summary['data_policy_label']}")
    print(f"  explicit      : {'yes' if summary['data_policy_explicit'] else 'no (Denied default)'}")
    print("Review          : independent, always on for accepted candidates")
    print(f"Gate storage    : {summary['gate_scratch_mode']}")
    print(f"Target branch   : {summary['accept_target_branch_effective'] or '(unknown)'}")
    print(
        "  explicit      : "
        f"{'yes' if summary['accept_target_branch_explicit'] else 'no (live branch)'}"
    )
    print(f"Scout route     : {summary['scout_route']}")
    print(
        "  explicit      : "
        f"{'yes' if summary['scout_route_explicit'] else 'no (cheap default)'}"
    )
    return 0


def _project_registry_for(args: argparse.Namespace) -> ProjectRegistry:
    """Resolve the stable project registry for CLI args."""
    raw = str(getattr(args, "registry", "") or "").strip()
    if raw:
        return ProjectRegistry(Path(raw).expanduser())
    return ProjectRegistry()


def _print_registered_projects(projects: tuple[RegisteredProject, ...], as_json: bool) -> int:
    """Render registered projects as JSON or human text."""
    records = [item.as_dict() for item in projects]
    if as_json:
        print(json.dumps({"projects": records}, indent=2, sort_keys=True))
        return 0
    if not records:
        print("(no registered projects)")
        return 0
    for record in records:
        flag = "active" if record["active"] else "inactive"
        print(f"{record['project_id']} [{flag}] {record['display_name']}")
        print(f"  repo : {record['repository_root']}")
        print(f"  state: {record['state_root']}")
    return 0


def handle_project_list(args: argparse.Namespace) -> int:
    """Handle ``orch project list`` (stable registry)."""
    from saberops.project import ProjectRegistrationError

    try:
        registry = _project_registry_for(args)
        projects = registry.list_projects()
    except ProjectRegistrationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    return _print_registered_projects(projects, bool(getattr(args, "json", False)))


def handle_project_register(args: argparse.Namespace) -> int:
    """Handle ``orch project register`` (explicit identity only)."""
    from saberops.project import ProjectCapError, ProjectRegistrationError

    try:
        registry = _project_registry_for(args)
        project = registry.register(
            str(args.id),
            str(args.name),
            str(args.repo),
            str(args.state_dir),
            active=bool(getattr(args, "active", False)),
        )
    except (ProjectRegistrationError, ProjectCapError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(project.as_dict(), indent=2, sort_keys=True))
        return 0
    print(f"registered {project.project_id} ({project.display_name})")
    return 0


def handle_project_active(args: argparse.Namespace) -> int:
    """Handle ``orch project active`` (currently active registrations)."""
    from saberops.project import ProjectRegistrationError

    try:
        registry = _project_registry_for(args)
        projects = registry.active_projects()
    except ProjectRegistrationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    return _print_registered_projects(projects, bool(getattr(args, "json", False)))


def handle_project_activate(args: argparse.Namespace) -> int:
    """Handle ``orch project activate`` (enforces the 3-project cap)."""
    from saberops.project import ProjectCapError, ProjectRegistrationError

    try:
        registry = _project_registry_for(args)
        project = registry.activate(str(args.id))
    except (ProjectRegistrationError, ProjectCapError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(project.as_dict(), indent=2, sort_keys=True))
        return 0
    print(f"activated {project.project_id}")
    return 0


def handle_project_deactivate(args: argparse.Namespace) -> int:
    """Handle ``orch project deactivate``."""
    from saberops.project import ProjectRegistrationError

    try:
        registry = _project_registry_for(args)
        project = registry.deactivate(str(args.id))
    except ProjectRegistrationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(project.as_dict(), indent=2, sort_keys=True))
        return 0
    print(f"deactivated {project.project_id}")
    return 0


def handle_project_set_gate(args: argparse.Namespace) -> int:
    """Handle ``orch project set-gate <command>``."""
    from saberops.project_settings import ProjectSettingsError, set_project_gate_command

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        path = set_project_gate_command(repo, str(args.gate_command))
    except ProjectSettingsError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Project gate set to '{str(args.gate_command).strip()}' at {path}")
    return 0


def handle_project_clear_gate(args: argparse.Namespace) -> int:
    """Handle ``orch project clear-gate``."""
    from saberops.project_settings import ProjectSettingsError, clear_project_gate_command

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        path = clear_project_gate_command(repo)
    except ProjectSettingsError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Project gate cleared (unset) at {path}")
    return 0


def handle_project_set_data_policy(args: argparse.Namespace) -> int:
    """Handle ``orch project set-data-policy <allowed|denied>``."""
    from saberops.project_settings import ProjectSettingsError, set_project_data_policy

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        path = set_project_data_policy(repo, str(args.policy))
    except ProjectSettingsError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Project data policy set to '{str(args.policy).strip().upper()}' at {path}")
    return 0


def handle_project_set_target_branch(args: argparse.Namespace) -> int:
    """Handle ``orch project set-target-branch <branch>``."""
    from saberops.project_settings import (
        ProjectSettingsError,
        set_project_accept_target_branch,
    )

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        path = set_project_accept_target_branch(repo, str(args.branch))
    except ProjectSettingsError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Project target branch set to '{str(args.branch).strip()}' at {path}")
    return 0


def handle_project_set_scout_route(args: argparse.Namespace) -> int:
    """Handle ``orch project set-scout-route <cheap|build|provider/model>``."""
    from saberops.project_settings import ProjectSettingsError, set_project_scout_route

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        path = set_project_scout_route(repo, str(args.route))
    except ProjectSettingsError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Project scout route set to '{str(args.route).strip()}' at {path}")
    return 0


def handle_project_clear_scout_route(args: argparse.Namespace) -> int:
    """Handle ``orch project clear-scout-route``."""
    from saberops.project_settings import ProjectSettingsError, clear_project_scout_route

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        path = clear_project_scout_route(repo)
    except ProjectSettingsError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Project scout route cleared (cheap default) at {path}")
    return 0


def handle_project_clear_target_branch(args: argparse.Namespace) -> int:
    """Handle ``orch project clear-target-branch``."""
    from saberops.project_settings import (
        ProjectSettingsError,
        clear_project_accept_target_branch,
    )

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        path = clear_project_accept_target_branch(repo)
    except ProjectSettingsError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Project target branch cleared (unset) at {path}")
    return 0


def handle_project_notes_show(args: argparse.Namespace) -> int:
    """Handle ``orch project notes show``."""
    from saberops.job_evidence import project_notes_path
    from saberops.project_settings import (
        ProjectSettingsError,
        load_project_notes,
        project_state_dir,
    )

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        text = load_project_notes(repo)
        path = project_notes_path(project_state_dir(repo))
    except (OSError, ProjectSettingsError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"path": str(path), "note": text}, indent=2, sort_keys=True))
        return 0
    print(f"Notes file: {path}")
    print("")
    print(text if text is not None else "(no project note)")
    return 0


def handle_project_notes_set(args: argparse.Namespace) -> int:
    """Handle ``orch project notes set`` from inline text or a file."""
    from saberops.project_settings import ProjectSettingsError, set_project_notes

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    inline = getattr(args, "text", None)
    source = getattr(args, "notes_file", None)
    if source is not None and inline is not None:
        print("[!] pass either inline text or --file, not both", file=sys.stderr)
        return 2
    if source is None and inline is None:
        print("[!] provide inline text or --file", file=sys.stderr)
        return 2
    try:
        if source is not None:
            text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        else:
            text = str(inline)
        path = set_project_notes(repo, text)
    except (OSError, ProjectSettingsError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Project notes saved at {path}")
    return 0


def handle_project_notes_clear(args: argparse.Namespace) -> int:
    """Handle ``orch project notes clear``."""
    from saberops.project_settings import ProjectSettingsError, set_project_notes

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        path = set_project_notes(repo, None)
    except (OSError, ProjectSettingsError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Project notes cleared at {path}")
    return 0


def handle_project_advisor_show(args: argparse.Namespace) -> int:
    """Handle ``orch project advisor show``."""
    from saberops.advisor import AdvisorConfigError, load_advisor_route

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        route = load_advisor_route(repo)
    except (OSError, AdvisorConfigError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    payload = {
        "repo": str(repo),
        "enabled": route is not None,
        "route": route.as_dict() if route is not None else None,
        "call_budget": route.call_budget if route is not None else None,
        "timeout_seconds": route.timeout_seconds if route is not None else None,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if route is None:
        print("Advisor: off (the default)")
        return 0
    print(
        f"Advisor: {route.route_id} (up to {route.call_budget} calls per job, "
        f"{route.timeout_seconds:g}s per call)"
    )
    return 0


def handle_project_advisor_set(args: argparse.Namespace) -> int:
    """Handle ``orch project advisor set PROVIDER MODEL``."""
    from saberops.advisor import (
        DEFAULT_ADVISOR_TIMEOUT_SECONDS,
        PLAN_ROUTE_PROVIDERS,
        AdvisorConfigError,
        set_advisor_route,
    )

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    provider = str(getattr(args, "provider", "") or "").strip().lower()
    if provider not in PLAN_ROUTE_PROVIDERS:
        known = ", ".join(sorted(PLAN_ROUTE_PROVIDERS))
        print(
            f"[!] the advisor runs on a plan subscription only; expected one of {known}",
            file=sys.stderr,
        )
        return 2
    try:
        route = set_advisor_route(
            repo,
            provider=provider,
            model=str(getattr(args, "model", "") or ""),
            call_budget=int(getattr(args, "advisor_calls", 3)),
            timeout_seconds=(
                DEFAULT_ADVISOR_TIMEOUT_SECONDS
                if getattr(args, "advisor_timeout", None) is None
                else float(args.advisor_timeout)
            ),
        )
    except (OSError, AdvisorConfigError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(route.as_dict(), indent=2, sort_keys=True))
        return 0
    print(
        f"Advisor set to {route.route_id} (up to {route.call_budget} calls per job, "
        f"{route.timeout_seconds:g}s per call)"
    )
    return 0


def handle_project_advisor_off(args: argparse.Namespace) -> int:
    """Handle ``orch project advisor off``."""
    from saberops.advisor import AdvisorConfigError, clear_advisor_route

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    try:
        path = clear_advisor_route(repo)
    except (OSError, AdvisorConfigError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    print(f"Advisor off (removed {path})")
    return 0


def handle_advisor(args: argparse.Namespace) -> int:
    """Handle ``orch advisor ask`` (on-demand advisor, ADR-0034)."""
    from saberops.advisor import AdvisorRefused, ask_advisor
    from saberops.db import Database, get_default_db_path
    from saberops.workers.registry import AdapterRegistry

    if str(getattr(args, "advisor_command", "") or "") != "ask":
        print("[!] unknown advisor command", file=sys.stderr)
        return 2
    question = str(getattr(args, "question", "") or "").strip()
    run_id = (
        str(getattr(args, "advisor_run_id", "") or "").strip()
        or os.environ.get("ORCH_RUN_ID", "").strip()
    )
    attempt_id = (
        str(getattr(args, "advisor_attempt_id", "") or "").strip()
        or os.environ.get("ORCH_ATTEMPT_ID", "").strip()
        or None
    )
    db_path = (
        str(getattr(args, "db", "") or "").strip()
        or os.environ.get("ORCH_DB_PATH", "").strip()
    )
    if not question:
        print("[!] --question is required", file=sys.stderr)
        return 2
    if not run_id:
        print(
            "[!] no run id: run this from the worker worktree (ORCH_RUN_ID) "
            "or pass --run-id",
            file=sys.stderr,
        )
        return 2
    db = Database(Path(db_path)) if db_path else Database(get_default_db_path())
    run = db.get_run(run_id)
    if run is None:
        print(f"[!] unknown run: {run_id}", file=sys.stderr)
        return 2
    attempts = db.get_attempts_for_run(run_id)
    attempt = db.get_attempt(attempt_id) if attempt_id else None
    if attempt is None and attempts:
        attempt = attempts[-1]
    if attempt is None or not attempt.worktree_path:
        print(
            "[!] this run has no worker attempt worktree; the advisor is refused",
            file=sys.stderr,
        )
        return 2
    worktree = Path(attempt.worktree_path).resolve()
    try:
        inside_worktree = Path.cwd().resolve().is_relative_to(worktree)
    except (OSError, ValueError):
        inside_worktree = False
    if not inside_worktree:
        print(
            f"[!] ask from the worker's own worktree ({worktree}); the advisor "
            "only answers a worker about its own run",
            file=sys.stderr,
        )
        return 2
    try:
        advice = ask_advisor(
            db,
            repo=run.target_repo,
            run_id=run_id,
            registry=AdapterRegistry.default(),
            attempt_id=attempt.id,
            task=run.task,
            question=question,
            attempts=attempts,
            base_sha=attempt.base_sha or run.base_commit,
            prior_worktree=worktree,
        )
    except AdvisorRefused as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 3 if exc.code == "ADVISOR_BUDGET_EXHAUSTED" else 2
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "run_id": run_id,
                    "call_id": advice.call_id,
                    "provider": advice.provider,
                    "model": advice.model,
                    "advice": advice.advice,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(advice.advice)
    return 0


def handle_mode_set_host_access(args: argparse.Namespace) -> int:
    """Handle `orch mode set-host-access <mode>`."""
    try:
        mode = HostAccessMode(str(args.mode))
        path = set_host_access(mode)
    except (ValueError, OSError, OwnerModeError) as exc:
        print(f"[!] Could not persist host access: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"host_access": mode.value, "config_path": str(path)}, indent=2))
    else:
        print(f"Host access set to '{mode.value}' at {path}")
    return 0


def _print_mode_view(view: dict[str, Any]) -> None:
    """Print the effective owner mode and each decision reason."""
    mode = view["mode"]
    print(f"Owner mode    : {mode} ({view['label']})")
    if view.get("declared_mode") != mode:
        print(f"Declared      : {view['declared_mode']}")
    if view.get("until"):
        suffix = " (expired: ask-me applies)" if view.get("expired") else ""
        print(f"Until         : {view['until']}{suffix}")
    if view.get("max_jobs") is not None:
        print(f"Job budget    : {view['max_jobs']}")
    print(f"Host access   : {view['host_access']}")
    if view.get("set_by"):
        print(f"Set by        : {view['set_by']}")
    print(f"Source        : {view['source']} {view['source_path'] or '(packaged default)'}")
    print(f"Config path   : {view['config_path']}")
    print("Decisions:")
    for action, decision in view["decisions"].items():
        verdict = "allowed" if decision["allowed"] else "parked"
        print(f"  {action}: {verdict} - {decision['reason']}")
    print("Permissions (effective):")
    for key, value in view["effective_policy"].items():
        marker = "" if key in ENFORCED_POLICY_FIELDS else "  (advisory: not enforced yet)"
        print(f"  {key}: {'true' if value else 'false'}{marker}")
    if view.get("notice"):
        print(f"[!] {view['notice']}")


def handle_mode_show(args: argparse.Namespace) -> int:
    """Handle `orch mode show`."""
    try:
        view = mode_view()
    except OwnerModeError as exc:
        print(f"[!] Owner mode unavailable: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(view, indent=2, sort_keys=True))
        return 0
    _print_mode_view(view)
    return 0


AWAY_POLICY_COMMAND = (
    "orch away policy set --budget-units 20 --wall-clock-seconds 36000 "
    "--worker-cap 2 --path src"
)


def _away_policy_warning() -> tuple[str, str | None]:
    """Return ``(state, warning)`` for the away preflight policy.

    ``state`` is ``set``, ``not-set`` or ``unreadable``.  The warning is the
    plain sentence the owner sees; it is ``None`` only when the policy can let
    away dispatch start work.
    """
    from saberops import away as away_module

    try:
        policy = away_module.load_away_policy()
    except (away_module.AwayError, OSError) as exc:
        return "unreadable", (
            "Away dispatch of every job is refused: the away preflight policy "
            f"cannot be read ({exc}). Fix it with: {AWAY_POLICY_COMMAND}"
        )
    if policy is None:
        return "not-set", (
            "Away dispatch of every job is refused until an away preflight "
            "policy sets its limits. A bounded away window keeps the work gate "
            "open (dispatch is allowed) and parks owner decisions such as "
            "accept/retry/repair; the preflight policy governs whether away "
            "dispatch itself may start work. Add one now with: "
            f"{AWAY_POLICY_COMMAND}"
        )
    return "set", None


def handle_mode_set(args: argparse.Namespace) -> int:
    """Handle `orch mode set <mode> [--until ISO-8601|DURATION]`."""
    try:
        mode = parse_owner_mode(args.mode)
        path = set_owner_mode(
            mode, until=args.until, max_jobs=args.max_jobs, set_by="owner"
        )
    except (OwnerModeError, OSError) as exc:
        print(f"[!] Could not persist owner mode: {exc}", file=sys.stderr)
        return 1
    away_state, away_warning = ("not-set", None)
    if mode is OwnerMode.AWAY:
        away_state, away_warning = _away_policy_warning()
    from saberops.mode_switch import record_mode_switch

    saved = load_owner_mode_settings()
    record_mode_switch(
        source="cli",
        outcome="applied",
        mode=saved.mode.value,
        until=saved.until,
        max_jobs=saved.max_jobs,
        detail="the owner ran `orch mode set`",
    )
    if getattr(args, "json", False):
        payload: dict[str, Any] = {
            "mode": mode.value,
            "until": saved.until,
            "max_jobs": args.max_jobs,
            "config_path": str(path),
            "note": "the selected mode applies its permission ceiling",
        }
        if mode is OwnerMode.AWAY:
            payload["away_policy"] = away_state
            if away_warning:
                payload["away_warning"] = away_warning
                payload["away_policy_command"] = AWAY_POLICY_COMMAND
        print(json.dumps(payload, indent=2))
        return 0
    until = f" until {saved.until}" if saved.until else ""
    if args.max_jobs:
        until += f", up to {args.max_jobs} job(s)"
    print(f"Owner mode set to '{mode.value}'{until} at {path}")
    print("The selected mode applies its permission ceiling; nothing can widen it.")
    if away_warning:
        print(f"[!] {away_warning}")
    return 0


def handle_mode_clear(args: argparse.Namespace) -> int:
    """Handle `orch mode clear`."""
    try:
        path = clear_owner_mode()
    except OSError as exc:
        print(f"[!] Could not clear owner mode: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(
            json.dumps(
                {"cleared": path is not None, "config_path": str(path) if path else None},
                indent=2,
            )
        )
        return 0
    if path is None:
        print("No saved owner mode; ask-me already applies.")
    else:
        print(f"Owner mode cleared at {path}; ask-me applies.")
    return 0


def _stdin_is_a_terminal() -> bool:
    """True only when stdin is the owner's terminal, never an agent pipe."""
    return bool(getattr(sys.stdin, "isatty", lambda: False)())


def handle_mode_request(args: argparse.Namespace) -> int:
    """Handle `orch mode request <mode>`: a pending change plus its code."""
    from saberops.mode_switch import ModeSwitchError, request_mode_change

    if not _stdin_is_a_terminal():
        print(
            "[!] Run `orch mode request` in the owner's terminal: the confirmation "
            "code is shown only there, never in a chat or a tool result.",
            file=sys.stderr,
        )
        return 1
    try:
        pending = request_mode_change(
            args.mode, until=args.until, max_jobs=args.max_jobs
        )
    except (ModeSwitchError, OwnerModeError, OSError) as exc:
        print(f"[!] Could not request the mode change: {exc}", file=sys.stderr)
        return 1
    until = f" until {pending.until}" if pending.until else ""
    jobs = f", up to {pending.max_jobs} job(s)" if pending.max_jobs else ""
    print(f"Pending owner mode: {pending.mode.value}{until}{jobs}")
    print(f"Confirmation code: {pending.code}")
    print("Apply it on this terminal within 15 minutes:")
    print(f"  orch mode confirm {pending.code}")
    return 0


def handle_mode_confirm(args: argparse.Namespace) -> int:
    """Handle `orch mode confirm <code>`: apply the pending change once."""
    from saberops.mode_switch import ModeSwitchError, confirm_mode_change

    try:
        settings = confirm_mode_change(args.code)
    except (ModeSwitchError, OwnerModeError, OSError) as exc:
        print(f"[!] Could not confirm the mode change: {exc}", file=sys.stderr)
        return 1
    until = f" until {settings.until}" if settings.until else ""
    print(f"Owner mode set to '{settings.mode.value}'{until} (owner confirmation code)")
    print("The selected mode applies its permission ceiling; nothing can widen it.")
    return 0


def handle_mode_hook(args: argparse.Namespace) -> int:
    """Handle `orch mode hook run|install|remove|support`."""
    from saberops.mode_switch import (
        describe_hook_support,
        install_mode_hook,
        remove_mode_hook,
        run_hook,
    )

    if args.mode_hook_command == "support":
        rows = describe_hook_support()
        if getattr(args, "json", False):
            print(json.dumps(rows, indent=2))
            return 0
        for row in rows:
            state = "supported" if row["supported"] else "unsupported"
            print(f"{row['cli']:<12} {state:<12} hint: {row['reason']}")
        return 0
    if args.mode_hook_command == "install":
        result = install_mode_hook(args.cli, dry_run=args.dry_run)
        print(result.message)
        return 0 if result.ok else 1
    if args.mode_hook_command == "remove":
        result = remove_mode_hook(args.cli)
        print(result.message)
        return 0 if result.ok else 1
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[!] Hook payload is not JSON: {exc}", file=sys.stderr)
        return 0
    outcome = run_hook(args.cli, payload)
    if outcome.status == "applied":
        print(f"SaberOps: {outcome.detail}")
    elif outcome.status in {"refused", "unsupported"}:
        print(f"SaberOps: mode unchanged: {outcome.detail}", file=sys.stderr)
    return 0


def _away_stack() -> Any:
    """Import the away-mode surface lazily, keeping CLI startup cheap."""
    from saberops import away

    return away


def _normalize_cli_instant(value: str | None) -> str | None:
    if value is None:
        return None
    from datetime import UTC, datetime

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"not a valid ISO-8601 timestamp: {exc}") from exc
    if parsed.tzinfo is None:
        raise ValueError("the timestamp must include a timezone offset or Z")
    return parsed.astimezone(UTC).isoformat()


def _return_summary_for_cli(away: Any) -> Any:
    """Read the plan and awaiting-acceptance sections without creating a store."""
    from saberops.plan_state import plan_return_summaries

    path = get_default_db_path()
    if not path.exists():
        return away.build_return_summary()
    try:
        db = Database(path, read_only=True)
        return away.build_return_summary(
            plans=plan_return_summaries(db), db=db
        )
    except Exception:
        return away.build_return_summary()


def handle_away_show(args: argparse.Namespace) -> int:
    """Handle `orch away show`."""
    away = _away_stack()
    try:
        decisions = away.render_standing_decisions()
        policy = away.load_away_policy()
        summary = _return_summary_for_cli(away)
    except (away.AwayError, OSError) as exc:
        print(f"[!] Away state unavailable: {exc}", file=sys.stderr)
        return 1
    payload = {
        "standing_decisions_path": str(away.get_standing_decisions_path()),
        "journal_path": str(away.get_away_journal_path()),
        "policy_path": str(away.get_away_policy_path()),
        "policy": None if policy is None else policy.as_dict(),
        "standing_decisions": decisions,
        "return_summary": summary.as_dict(),
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"Standing decisions: {payload['standing_decisions_path']}")
    if not decisions:
        print("  (none: away mode cannot answer anything autonomously)")
    for row in decisions:
        state = "live" if row["live"] else "EXPIRED"
        print(
            f"  {row['standing_decision_id']} [{state}] {row['decision_key']} "
            f"project={row['scope']['project_id']} task={row['scope']['task_id']}"
        )
        print(f"    owner words: {row['owner_words']}")
    if policy is None:
        print("Away preflight: NOT SET (away dispatch parks every job)")
    else:
        print(
            "Away preflight: "
            f"budget={policy.budget_units} wall={policy.wall_clock_seconds}s "
            f"worker_cap={policy.worker_cap} paths={', '.join(policy.paths)}"
        )
    print(f"Journal: {payload['journal_path']} ({summary.records} record(s))")
    if summary.has_items:
        print(f"While you were away: {summary.one_line()}")
    return 0


def handle_away_grant(args: argparse.Namespace) -> int:
    """Handle `orch away grant` (owner-only authoring)."""
    away = _away_stack()

    if (args.key is None) == (args.question_key is None):
        print("[!] give exactly one of --key or --question-key", file=sys.stderr)
        return 1
    if args.expires_at is None and args.ttl_turns is None:
        print("[!] a standing decision must be bounded: --expires-at or --ttl-turns",
              file=sys.stderr)
        return 1
    if args.ttl_turns is not None and args.granted_at_turn is None:
        print("[!] --ttl-turns requires --granted-at-turn", file=sys.stderr)
        return 1
    try:
        project_id = away.project_scope_id(args.repo)
        decision_key = (
            args.key
            if args.key is not None
            else away.decision_key_for_question(args.question_key)
        )
        identifier = args.id or (
            "sd-"
            + hashlib.sha256(f"{project_id}|{args.task}|{decision_key}".encode())
            .hexdigest()[:12]
        )
        decision = away.StandingDecision(
            standing_decision_id=identifier,
            scope=away.DecisionScope(
                project_id=project_id,
                task_id=args.task,
                paths=tuple(args.path),
            ),
            decision_key=decision_key,
            owner_words=args.words,
            answered_by="owner",
            granted_at_turn=args.granted_at_turn,
            ttl_turns=args.ttl_turns,
            expires_at=_normalize_cli_instant(args.expires_at),
        )
        path = away.StandingDecisionStore().add(decision)
    except (ValueError, OSError) as exc:
        print(f"[!] Could not save the standing decision: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"saved": decision.as_dict(), "path": str(path)}, indent=2))
    else:
        print(f"Saved standing decision {identifier} at {path}")
        print("It applies only on this exact scope and decision key, and only while live.")
    return 0


def handle_away_revoke(args: argparse.Namespace) -> int:
    """Handle `orch away revoke`."""
    away = _away_stack()
    try:
        path = away.StandingDecisionStore().remove(args.standing_decision_id)
    except (away.AwayError, OSError) as exc:
        print(f"[!] Could not revoke: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"revoked": args.standing_decision_id, "path": str(path)}, indent=2))
    else:
        print(f"Revoked {args.standing_decision_id} at {path}")
    return 0


def handle_away_policy_show(args: argparse.Namespace) -> int:
    """Handle `orch away policy show`."""
    away = _away_stack()
    try:
        policy = away.load_away_policy()
    except (away.AwayError, OSError) as exc:
        print(f"[!] Away policy unavailable: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"policy": None if policy is None else policy.as_dict()}, indent=2))
        return 0
    if policy is None:
        print("Away preflight policy: not set; away dispatch parks every job.")
        return 0
    print(json.dumps(policy.as_dict(), indent=2))
    return 0


def _scheduler_running() -> bool:
    """True when the scheduler that would dispatch parked work is alive."""
    from types import SimpleNamespace

    from saberops.capacity.loop import scheduler_alive
    from saberops.db import get_default_db_path

    try:
        return scheduler_alive(SimpleNamespace(db_path=get_default_db_path()))
    except Exception:  # noqa: BLE001 - a read-only convenience for the message
        return False


def handle_away_policy_set(args: argparse.Namespace) -> int:
    """Handle `orch away policy set`."""
    away = _away_stack()
    from datetime import UTC, datetime

    try:
        policy = away.AwayPolicy(
            budget_units=args.budget_units,
            wall_clock_seconds=args.wall_clock_seconds,
            worker_cap=args.worker_cap,
            paths=tuple(args.path),
            set_at=datetime.now(UTC).isoformat(),
            set_by="owner",
        )
        path = away.save_away_policy(policy)
    except (ValueError, OSError) as exc:
        print(f"[!] Could not save the away policy: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "policy": policy.as_dict(),
                    "path": str(path),
                    "scheduler_running": _scheduler_running(),
                },
                indent=2,
            )
        )
    else:
        print(f"Saved the away preflight policy at {path}")
        print("Away dispatch now refuses to start when any of these limits are unmet.")
        # Jobs the preflight parked are still queued: the next tick re-evaluates
        # them against this policy, so say exactly that and what to do when no
        # scheduler is alive to tick.
        if _scheduler_running():
            print("Jobs parked by the away preflight resume on the next scheduler tick.")
        else:
            print(
                "Jobs parked by the away preflight resume once a scheduler runs; "
                "start one with: orch scheduler start"
            )
    return 0


def handle_away_policy_clear(args: argparse.Namespace) -> int:
    """Handle `orch away policy clear`."""
    away = _away_stack()
    path = away.get_away_policy_path()
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"[!] Could not clear the away policy: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"cleared": True, "path": str(path)}, indent=2))
    else:
        print(f"Away preflight policy cleared at {path}; away dispatch parks every job.")
    return 0


def handle_away_summary(args: argparse.Namespace) -> int:
    """Handle `orch away summary`."""
    away = _away_stack()
    try:
        summary = _return_summary_for_cli(away)
    except (away.AwayError, OSError) as exc:
        print(f"[!] Away journal unavailable: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(summary.as_dict(), indent=2, sort_keys=True))
        return 0
    print(f"While you were away ({summary.records} record(s)): {summary.one_line()}")
    for entry in summary.standing_decision_actions:
        print(f"  standing decision: {entry.get('decision_id')} -> {entry.get('owner_words')}")
    for entry in summary.parked_branches:
        print(f"  parked: {entry.get('decision_id')} ({entry.get('never_delegable')})")
    for entry in summary.escalations:
        print(f"  escalated: {entry.get('decision_id')} ({entry.get('reason')})")
    for entry in summary.awaiting_acceptance:
        sha = str(entry.get("candidate_sha") or "")
        commit = f" ({sha[:12]})" if sha else ""
        command = entry.get("owner_action")
        if command:
            print(
                f"  candidate: {entry.get('job_id')}{commit}: `{command}`"
            )
        else:
            print(
                f"  candidate: {entry.get('job_id')}{commit} is not acceptable yet "
                f"({entry.get('reason')})"
            )
    for plan in summary.plans:
        waiting = ", ".join(plan.get("waiting_for_owner") or ()) or "none"
        print(
            f"  plan {plan.get('plan_id')}: waiting on you: {waiting}; "
            f"next: {plan.get('next_action')}"
        )
    for entry in summary.halts:
        print(f"  HALTED: {entry.get('reason')}")
    return 0


def handle_away_reset_breaker(args: argparse.Namespace) -> int:
    """Handle `orch away reset-breaker`."""
    away = _away_stack()
    project_id = args.project
    if project_id is None:
        if not args.repo:
            print("[!] give --project or --repo", file=sys.stderr)
            return 1
        project_id = away.project_scope_id(args.repo)
    try:
        record = away.AwayJournal().reset_breaker(project_id, set_by="owner")
    except (away.AwayError, OSError) as exc:
        print(f"[!] Could not reset the breaker: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps({"record": record}, indent=2))
    else:
        print(f"Away circuit breaker reset for {project_id}.")
    return 0


def handle_pause(args: argparse.Namespace) -> int:
    """Handle `orch pause [--show]` (owner-only instant stop)."""
    from saberops.db import Database as _Database
    from saberops.pause_work import pause_now
    from saberops.runtime_gate import gate_view

    db = _Database(getattr(args, "db", None))
    if getattr(args, "show", False):
        view = gate_view(db=db)
        if getattr(args, "json", False):
            print(json.dumps(view, indent=2, sort_keys=True))
            return 0
        _print_gate_view(view)
        return 0
    reason = (args.reason or "the owner paused all work").strip()
    try:
        state = pause_now(db, detail=reason, by="owner")
    except OSError as exc:
        print(f"[!] Could not pause work: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(state.as_dict(), indent=2, sort_keys=True))
        return 0
    print(f"Work paused: {state.label}.")
    if state.paused_jobs:
        print(f"Stopped and parked: {', '.join(state.paused_jobs)}")
    print("Nothing starts and nothing resumes until `orch resume`.")
    return 0


def handle_resume(args: argparse.Namespace) -> int:
    """Handle `orch resume` (explicit confirmation)."""
    from saberops.db import Database as _Database
    from saberops.pause_work import resume_work

    db = _Database(getattr(args, "db", None))
    try:
        state = resume_work(db, by="owner")
    except OSError as exc:
        print(f"[!] Could not resume work: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(state.as_dict(), indent=2, sort_keys=True))
        return 0
    print("Work resumed. Parked jobs return to the scheduler; nothing else changes.")
    if not state.presence.live:
        print(
            "Note: no planning session is connected, so the next tick pauses "
            "again until one is open."
        )
    return 0


def _print_gate_view(view: dict[str, Any]) -> None:
    """Print the work gate, its reason and what it is holding."""
    print(f"Work gate     : {view['label']}")
    if view.get("since"):
        print(f"Since         : {view['since']}")
    if view.get("detail"):
        print(f"Detail        : {view['detail']}")
    print(f"Owner mode    : {view['mode']}")
    presence = view.get("presence") or {}
    print(f"Planning      : {'connected' if presence.get('live') else 'absent'}")
    if presence.get("detail"):
        print(f"              : {presence['detail']}")
    if view.get("paused_jobs"):
        print(f"Paused jobs   : {', '.join(view['paused_jobs'])}")
    print(f"Resume with   : {view['resume_command']} (owner confirmation only)")


def _render_bindings_human(title: str, bindings: list[dict[str, Any]]) -> None:
    """Print one eligible-binding row per line (human-readable selection help)."""
    if not bindings:
        print(f"{title}: (none eligible)")
        return
    print(f"{title}:")
    for binding in bindings:
        print(
            f"  {binding.get('binding_id')} "
            f"[{binding.get('provider')}/{binding.get('model')}] "
            f"role={binding.get('binding_role')}"
        )


def handle_reviewer_show(args: argparse.Namespace) -> int:
    """Handle `orch reviewer show`."""
    from saberops.service import OwnerSelectionError

    service = OrchestratorService()
    try:
        status = service.get_reviewer_status()
    except OwnerSelectionError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(status, indent=2, sort_keys=True))
        return 0
    selected = status["selected_binding_id"] or "(none: legacy review ladder applies)"
    print(f"Reviewer selection: {selected}")
    print(f"Status            : {status['status']}")
    if status["reason"]:
        print(f"Reason            : {status['reason']}")
    _render_bindings_human("Eligible REVIEWER bindings", status["eligible"])
    return 0


def handle_reviewer_select(args: argparse.Namespace) -> int:
    """Handle `orch reviewer select <binding-id>`."""
    from saberops.service import OwnerSelectionError

    service = OrchestratorService()
    try:
        result = service.set_reviewer_binding(str(args.binding_id))
    except (OwnerSelectionError, ValueError) as exc:
        print(f"[!] Reviewer selection refused: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    print(
        f"Reviewer selection saved: {result['selected_binding_id']} "
        f"[{result['provider']}/{result['model']}]"
    )
    return 0


def handle_reviewer_clear(args: argparse.Namespace) -> int:
    """Handle `orch reviewer clear`."""
    from saberops.service import OwnerSelectionError

    service = OrchestratorService()
    try:
        result = service.clear_reviewer_binding()
    except (OwnerSelectionError, ValueError) as exc:
        print(f"[!] Reviewer selection not cleared: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    print("Reviewer selection cleared (legacy review ladder applies).")
    return 0


def handle_access_list(args: argparse.Namespace) -> int:
    """Handle `orch access list`."""
    from saberops.access_ops import AccessOperationError, list_access_connections

    try:
        payload = list_access_connections()
    except AccessOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    rows = payload["connections"]
    if not rows:
        print("No model-access connections configured.")
        return 0
    header = f"{'CONNECTION':<28} {'PROVIDER':<12} {'BACKEND':<16} {'READINESS':<10} {'REASON'}"
    print(header)
    print("─" * len(header))
    for row in rows:
        print(
            f"{row['connection_id']:<28} {row['provider']:<12} {row['backend']:<16} "
            f"{row['readiness_state']:<10} {row['readiness_reason']}"
        )
    return 0


def handle_access_show(args: argparse.Namespace) -> int:
    """Handle `orch access show <connection-id>`."""
    from saberops.access_ops import AccessOperationError, show_access_connection

    try:
        payload = show_access_connection(str(args.connection_id))
    except AccessOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"Connection  : {payload['connection_id']}")
    print(f"Provider    : {payload['provider']} (backend {payload['backend']})")
    print(f"Protocol    : {payload['protocol']} (auth {payload['auth_mode']})")
    print(f"Credential  : {payload['credential_display'] or '(none)'}")
    print(f"Readiness   : {payload['readiness_state']} ({payload['readiness_reason']})")
    if payload["observed_at"]:
        print(f"Observed at : {payload['observed_at']}")
    print(f"Catalog     : {len(payload['catalog_models'])} model(s) last enumerated")
    return 0


def handle_access_test(args: argparse.Namespace) -> int:
    """Handle `orch access test <connection-id>`."""
    from saberops.access_ops import AccessOperationError, test_access_connection

    try:
        probe = test_access_connection(str(args.connection_id))
    except AccessOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(probe, indent=2, sort_keys=True))
        return 0
    print(f"Connection: {probe['connection_id']}")
    print(f"Reachable : {probe['ok']}")
    print(f"Reason    : {probe['reason']}")
    print(f"Detail    : {probe['detail']}")
    if probe.get("missing_evidence"):
        print(f"Missing   : {', '.join(probe['missing_evidence'])}")
    if probe.get("remedy"):
        print(f"Next step : {probe['remedy']}")
    return 0


def handle_access_discover(args: argparse.Namespace) -> int:
    """Handle `orch access discover <connection-id>`."""
    from saberops.access_ops import AccessOperationError, discover_access_models

    try:
        result = discover_access_models(str(args.connection_id))
    except AccessOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    print(f"Connection: {result['connection_id']}")
    print(f"Enumerated: {'yes' if result['ok'] else 'no'} ({result['reason']})")
    print(f"Detail    : {result.get('detail', '')}")
    print(f"Models    : {len(result.get('models', []))}")
    return 0


def handle_access_verify_model(args: argparse.Namespace) -> int:
    """Handle `orch access verify-model <connection-id> --model <model>`."""
    from saberops.access_ops import AccessOperationError, verify_access_model

    try:
        probe = verify_access_model(str(args.connection_id), str(args.model))
    except AccessOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(probe, indent=2, sort_keys=True))
        return 0
    print(f"Connection: {probe['connection_id']}")
    print(f"Model     : {probe['model_id']}")
    print(f"Access    : {probe['ok']}")
    print(f"Reason    : {probe['reason']}")
    print(f"Detail    : {probe['detail']}")
    return 0


def handle_plans_show(args: argparse.Namespace) -> int:
    """Handle `orch plans show`."""
    from saberops.plans_ops import PlansOperationError, show_plans

    try:
        payload = show_plans()
    except PlansOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    for section in ("accounts", "quota_pools", "postures"):
        print(f"[{section}]")
        entries = payload[section]
        if not entries:
            print("  (none)")
            continue
        for key in sorted(entries):
            entry = entries[key]
            sources = entry.pop("sources", {})
            for field in sorted(entry):
                source = sources.get(field, "packaged")
                print(f"  {key}.{field} = {entry[field]!r} ({source})")
            entry["sources"] = sources
    print(f"[reserves] ({payload['reserves_source']})")
    for reserve in payload["reserves"]:
        print(f"  {reserve}")
    return 0


def handle_plans_validate(args: argparse.Namespace) -> int:
    """Handle `orch plans validate` (exit 2 on validation errors)."""
    from pathlib import Path as _Path

    from saberops.plans_ops import validate_plans

    raw_file = getattr(args, "file", None)
    result = validate_plans(_Path(str(raw_file)) if raw_file else None)
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["ok"] else 2
    if result["ok"]:
        print(f"Plans valid ({result['path']}).")
        return 0
    for error in result["errors"]:
        print(f"[!] {error}", file=sys.stderr)
    return 2


def handle_posture_show(args: argparse.Namespace) -> int:
    """Handle `orch posture show`."""
    from datetime import date as _date

    from saberops.plans_ops import PlansOperationError, show_postures

    try:
        payload = show_postures(_date.today())
    except PlansOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    header = f"{'SELECTOR':<32} {'CLASS':<6} {'VERIFIED':<12} {'EXPIRES':<12} {'STATUS'}"
    print(header)
    print("─" * len(header))
    for row in payload["postures"]:
        print(
            f"{row['selector']:<32} {row['class']:<6} "
            f"{row['verified_on'] or '-':<12} {row['expires_on'] or '-':<12} "
            f"{row['status']}"
        )
    return 0


def handle_posture_verify(args: argparse.Namespace) -> int:
    """Handle `orch posture verify SELECTOR ...`."""
    from saberops.plans_ops import PlansOperationError, verify_posture

    try:
        result = verify_posture(
            str(args.selector),
            tuple(str(url) for url in (args.urls or [])),
            str(args.note) if args.note is not None else None,
            str(args.posture_class) if args.posture_class is not None else None,
            str(args.date) if args.date is not None else None,
            ttl_days=getattr(args, "ttl_days", None),
        )
    except PlansOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    print(
        f"Posture verified: {result['selector']} "
        f"(class {result['class']}, verified {result['verified_on']}, "
        f"expires {result['expires_on'] or 'never'}, status {result['status']})"
    )
    return 0


def handle_provider_show(args: argparse.Namespace) -> int:
    """Handle `orch provider show`."""
    from saberops.control_plane.policy import load_control_plane_policy

    try:
        policy = load_control_plane_policy()
    except ValueError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    providers = [
        {
            "provider": name,
            "state": entry.state,
            **({"warning": entry.warning} if entry.warning else {}),
        }
        for name, entry in sorted(policy.provider_policies.items())
    ]
    if getattr(args, "json", False):
        print(json.dumps({"providers": providers}, indent=2, sort_keys=True))
        return 0
    if not providers:
        print("(no provider policies configured)")
        return 0
    header = f"{'PROVIDER':<20} {'STATE':<24} {'NOTE'}"
    print(header)
    print("─" * len(header))
    for row in providers:
        print(f"{row['provider']:<20} {row['state']:<24} {row.get('warning', '')}")
    return 0


def _handle_provider_state_change(
    args: argparse.Namespace, *, state: str, warning: str | None = None
) -> int:
    from saberops.control_plane.policy import set_provider_policy

    provider = str(args.provider).strip().lower()
    try:
        path = set_provider_policy(provider, state, warning=warning)
    except ValueError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    payload = {
        "provider": provider,
        "state": state,
        "path": str(path),
        **({"warning": warning} if warning else {}),
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    action = "allowed" if state == "ALLOWED" else "blocked"
    print(f"Provider {provider} {action} ({state}) at {path}")
    return 0


def handle_provider_allow(args: argparse.Namespace) -> int:
    """Handle `orch provider allow <provider>`."""
    from saberops.control_plane.policy import ProviderPolicyState

    return _handle_provider_state_change(args, state=ProviderPolicyState.ALLOWED)


def handle_provider_block(args: argparse.Namespace) -> int:
    """Handle `orch provider block <provider>`."""
    from saberops.control_plane.policy import ProviderPolicyState

    reason = str(args.reason).strip() if getattr(args, "reason", None) else None
    return _handle_provider_state_change(
        args, state=ProviderPolicyState.DISABLED, warning=reason or None
    )


def _questions_queue(args: argparse.Namespace) -> OwnerQuestionQueue:
    """Resolve the question document the command should act on."""
    return OwnerQuestionQueue(getattr(args, "store", None))


def _questions_fail(exc: Exception) -> int:
    print(f"[!] {exc}", file=sys.stderr)
    return 1


def _questions_reference_date(raw: str | None) -> date:
    """Resolve the reference date for deferred resurfacing (default: today)."""
    if raw is None or not str(raw).strip():
        return datetime.now(UTC).date()
    return date.fromisoformat(str(raw).strip())


def _print_question(question: OwnerQuestion, *, as_json: bool) -> int:
    view = question_view(question)
    if as_json:
        print(json.dumps(view, sort_keys=True))
        return 0
    print(f"Question : {view['question_id']} ({view['key']}) [{view['status']}]")
    print(f"Subject  : {view['subject']}")
    print(f"Class    : {view['decision_class']} — answerable by {view['answerable_by']}")
    print(
        "Critical : "
        + ("yes — " + "; ".join(view["critical_reasons"]) if view["critical"] else "no")
    )
    print(f"Raised   : {view['raised_by_role']} {view['raised_by']} at {view['raised_at']}")
    if view["scope"] or view["run_id"]:
        print(f"Scope    : {view['scope'] or '-'} run {view['run_id'] or '-'}")
    if view["blocks"]:
        print(f"Blocks   : {', '.join(view['blocks'])}")
    if view["defer_until"]:
        print(f"Deferred : until {view['defer_until']}")
    if view["answer"] is not None:
        answer = view["answer"]
        print(f"Answer   : {answer['words']}")
        print(f"Authority: {answer['authority']} ({answer['answered_by']})")
        if answer.get("cost_if_wrong"):
            print(f"Cost if wrong: {answer['cost_if_wrong']}")
    if view["moot_evidence"]:
        print(f"Moot     : {view['moot_evidence']}")
    return 0


def handle_questions_ask(args: argparse.Namespace) -> int:
    """Handle `orch questions ask` (raises one keyed escalatable question)."""
    try:
        request = QuestionRequest(
            key=str(args.key),
            subject=str(args.subject),
            kind=str(args.kind),
            decision_class=DecisionClass(str(args.decision_class)),
            raised_by_role=AskRole(str(args.role)),
            raised_by=str(args.raised_by),
            escalation=Escalation(
                requirement=str(args.requirement),
                proposed_expansion=str(args.proposed_expansion),
                smallest_compliant=str(args.smallest_compliant),
                consequences=str(args.consequences),
                recommendation=str(args.recommendation),
            ),
            scope=args.scope,
            run_id=args.run_id,
            blocks=tuple(str(item) for item in args.blocks),
            options=tuple(str(item) for item in args.options),
            default_option=args.default_option,
            supersedes=args.supersedes,
            escalated=bool(args.escalate),
        )
        question = _questions_queue(args).ask(request)
    except QuestionError as exc:
        return _questions_fail(exc)
    return _print_question(question, as_json=bool(args.json))


def handle_questions_list(args: argparse.Namespace) -> int:
    """Handle `orch questions list`."""
    try:
        as_of = _questions_reference_date(args.as_of)
        queue = _questions_queue(args)
        questions = queue.questions(status=args.status, run_id=args.run_id)
        views = [question_view(question, as_of) for question in questions]
    except (QuestionError, ValueError) as exc:
        return _questions_fail(exc)
    if args.json:
        print(
            json.dumps(
                {
                    "as_of": as_of.isoformat(),
                    "questions": views,
                    "pending": [
                        view["question_id"]
                        for view in views
                        if view["status"] == QuestionStatus.OPEN.value or view["due"]
                    ],
                },
                sort_keys=True,
            )
        )
        return 0
    if not views:
        print("No questions.")
        return 0
    for view in views:
        marker = "DUE" if view["due"] else view["status"]
        critical = "CRITICAL" if view["critical"] else "-"
        print(
            f"{view['question_id']}  {marker:<9} {critical:<8} "
            f"{view['decision_class']:<32} {view['key']}  {view['subject']}"
        )
    return 0


def handle_questions_show(args: argparse.Namespace) -> int:
    """Handle `orch questions show REF`."""
    try:
        as_of = _questions_reference_date(args.as_of)
        question = _questions_queue(args).get(str(args.ref))
    except (QuestionError, ValueError) as exc:
        return _questions_fail(exc)
    if question is None:
        print(f"[!] unknown question: {args.ref!r}", file=sys.stderr)
        return 1
    if args.as_of and not args.json:
        print(f"Reference date: {as_of.isoformat()}")
    return _print_question(question, as_json=bool(args.json))


def handle_questions_answer(args: argparse.Namespace) -> int:
    """Handle `orch questions answer REF --words ...` (verbatim owner words)."""
    authority = coerce_answer_authority(str(args.authority).strip().upper())
    role_raw = getattr(args, "role", None)
    role = (
        coerce_ask_role(str(role_raw))
        if role_raw
        else (
            AskRole.OWNER
            if authority is AnswerAuthority.OWNER
            else AskRole.PLAN
        )
    )
    actor = str(args.answered_by) if args.answered_by else (
        "owner" if authority is AnswerAuthority.OWNER else ""
    )
    if not actor:
        print(
            "[!] --by is required for an Orchestrator answer (the actor is audited)",
            file=sys.stderr,
        )
        return 1
    try:
        question = _questions_queue(args).answer(
            str(args.ref),
            words=str(args.words),
            authority=authority,
            answered_by=actor,
            answered_by_role=role,
            chosen_option=args.chosen_option,
            evidence=args.evidence,
            rejected_alternative=args.rejected_alternative,
            cost_if_wrong=getattr(args, "cost_if_wrong", None),
        )
    except QuestionError as exc:
        return _questions_fail(exc)
    return _print_question(question, as_json=bool(args.json))


def handle_questions_defer(args: argparse.Namespace) -> int:
    """Handle `orch questions defer REF --until DATE`."""
    try:
        question = _questions_queue(args).defer(
            str(args.ref),
            until=str(args.until),
            deferred_by=str(args.deferred_by),
            deferred_by_role=AskRole(str(args.role)),
            note=str(args.note or ""),
        )
    except QuestionError as exc:
        return _questions_fail(exc)
    return _print_question(question, as_json=bool(args.json))


def handle_questions_moot(args: argparse.Namespace) -> int:
    """Handle `orch questions moot REF --evidence ...` (evidence-backed close)."""
    try:
        question = _questions_queue(args).mark_moot(
            str(args.ref),
            evidence=str(args.evidence),
            closed_by=str(args.closed_by),
            closed_by_role=AskRole(str(args.role)),
        )
    except QuestionError as exc:
        return _questions_fail(exc)
    return _print_question(question, as_json=bool(args.json))


def handle_questions_standing_rules(args: argparse.Namespace) -> int:
    """Handle `orch questions standing-rules` (proposals for the workflow configuration)."""
    try:
        proposals = _questions_queue(args).standing_rule_proposals(int(args.threshold))
    except QuestionError as exc:
        return _questions_fail(exc)
    if args.json:
        print(
            json.dumps(
                {"threshold": int(args.threshold), "proposals": [p.to_mapping() for p in proposals]},
                sort_keys=True,
            )
        )
        return 0
    if not proposals:
        print("No standing-rule proposal yet.")
        return 0
    print("Standing-rule proposals for CFG-1 (proposals only; nothing is applied):")
    for proposal in proposals:
        print(
            f"  {proposal.kind} x{proposal.occurrences} -> {proposal.chosen_answer} "
            f"({', '.join(proposal.question_ids)})"
        )
    return 0


def handle_questions_audit(args: argparse.Namespace) -> int:
    """Handle `orch questions audit` (every Orchestrator-alone decision)."""
    try:
        decisions = _questions_queue(args).orchestrator_alone_decisions()
    except QuestionError as exc:
        return _questions_fail(exc)
    if args.json:
        print(json.dumps([item.to_mapping() for item in decisions], sort_keys=True))
        return 0
    if not decisions:
        print("No Orchestrator-alone decision recorded.")
        return 0
    for item in decisions:
        print(
            f"{item.answered_at}  {item.question_id}  {item.decision_class.value}  "
            f"{item.words}"
        )
        print(f"    evidence : {item.evidence}")
        print(f"    rejected : {item.rejected_alternative}")
        if item.cost_if_wrong:
            print(f"    cost     : {item.cost_if_wrong}")
    return 0


def _job_payload(job: object) -> dict[str, Any]:
    from saberops.jobs.models import Job as _Job

    assert isinstance(job, _Job)
    return job.to_dict()


def handle_job_submit(args: argparse.Namespace) -> int:
    """Handle `orch job submit` (exit 3 when stored FAILED at submit)."""
    from saberops.db import Database as _Database
    from saberops.jobs.models import Effort as _Effort
    from saberops.jobs.models import JobRequirements as _Requirements
    from saberops.jobs.models import Priority as _Priority
    from saberops.jobs.models import coerce_job_role
    from saberops.jobs.service import (
        DirtyRepositoryError as _DirtyRepository,
    )
    from saberops.jobs.service import (
        IdempotencyConflictError as _IdempotencyConflict,
    )
    from saberops.jobs.service import (
        submit_job as _submit,
    )

    try:
        requirements = _Requirements(
            role=coerce_job_role(str(args.role)),
            effort=_Effort(str(args.effort).lower()) if args.effort else None,
            required_capabilities=tuple(args.capabilities or ()),
            read_only=bool(args.read_only),
            model_family_include=tuple(args.family_include or ()),
            model_family_exclude=tuple(args.family_exclude or ()),
            size_hint=args.size,
            difficulty=args.difficulty,
        )
    except ValueError as exc:
        print(f"[!] Invalid job requirements: {exc}", file=sys.stderr)
        return 2
    try:
        result = _submit(
            _Database(args.db),
            repo=str(args.repo),
            goal=str(args.goal),
            acceptance=args.acceptance,
            base_ref=str(args.base_ref),
            requirements=requirements,
            priority=_Priority(str(args.priority)),
            kind=str(args.kind),
            deadline=args.deadline,
            not_before=args.not_before,
            depends_on=tuple(args.depends_on or ()),
            idempotency_key=args.idempotency_key,
            routing=None,
            owns=tuple(args.owns or ()),
        )
    except _DirtyRepository as exc:
        # The tree cannot start a run: explain the entries and the fix now
        # instead of queueing a job that is guaranteed to fail at launch.
        print(f"[!] {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"[!] Invalid job: {exc}", file=sys.stderr)
        return 2
    except _IdempotencyConflict as exc:
        print(f"[!] Idempotency conflict: {exc}", file=sys.stderr)
        return 1
    payload = {"job": _job_payload(result.job), "created": result.created}
    failed = result.job.state.value == "FAILED"
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 3 if failed else 0
    print(f"Job        : {result.job.job_id}")
    print(f"State      : {result.job.state.value}")
    print(f"Created    : {'yes' if result.created else 'no (idempotent replay)'}")
    if result.job.depends_on:
        print(f"Depends on : {', '.join(result.job.depends_on)}")
    if failed:
        print(f"Reason     : {result.job.failure_reason}")
        return 3
    return 0


def handle_job_get(args: argparse.Namespace) -> int:
    """Handle `orch job get`."""
    from saberops.db import Database as _Database
    from saberops.jobs.service import get_job as _get
    from saberops.jobs.service import owner_action_view as _owner_view
    from saberops.jobs.service import steering_notes as _notes

    db = _Database(args.db)
    try:
        job = _get(db, str(args.job_id))
    except ValueError as exc:
        print(f"[!] Invalid job get: {exc}", file=sys.stderr)
        return 2
    if job is None:
        print(f"Error: unknown job: {args.job_id}", file=sys.stderr)
        return 1
    notes = _notes(db, job.job_id)
    owner = _owner_view(db, job)
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    **_job_payload(job),
                    "steering_notes": [n.to_dict() for n in notes],
                    "result": owner,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"Job        : {job.job_id}")
    print(f"Kind       : {job.kind.value}")
    print(f"State      : {job.state.value}")
    current_run = db.get_run(job.current_run_id) if job.current_run_id else None
    reason = (current_run.result_summary if current_run is not None else None) or (
        job.failure_reason
    )
    if reason:
        # The failed-run summary (for example a failed launch and the owner
        # action) is the owner-facing reason, not just internal evidence.
        print(f"Reason     : {reason}")
    if job.kind.value == "SCOUT":
        from saberops.scout import latest_report as _report

        report = _report(db, job.job_id)
        if report:
            print(f"Report     : {report.get('report_path')}")
            if report.get("summary"):
                print(f"Summary    : {report['summary']}")
            for finding in report.get("findings") or ():
                print(f"Finding    : {finding}")
            for decision in report.get("decisions") or ():
                print(f"Decision   : {decision}")
            for violation in report.get("violations") or ():
                print(f"Violation  : {violation}")
        else:
            print("Report     : (not written yet)")
    print(f"Goal       : {job.goal}")
    print(f"Repo       : {job.repo} @ {job.base_ref} ({job.base_sha})")
    if owner["candidate_sha"]:
        run_label = f" ({owner['run_id']})" if owner["run_id"] else ""
        print(f"Candidate  : {owner['candidate_sha']}{run_label}")
    if owner.get("candidate_state"):
        print(f"Candidate state: {owner['candidate_state']}")
    if owner["owner_action"]:
        print(f"Owner action: {owner['owner_action']}")
    elif owner.get("candidate_state") == "ACCEPTED":
        print("Owner action: accepted; nothing to do")
    elif owner.get("candidate_state") == "REJECTED":
        print("Owner action: rejected by the owner; nothing to do")
    elif owner["candidate_sha"]:
        print("Owner action: none yet; this candidate is not eligible right now")
    if job.waiting_reason is not None:
        print(f"Waiting    : {job.waiting_reason.value}")
    if job.depends_on:
        print(f"Depends on : {', '.join(job.depends_on)}")
    for note in notes:
        status = (
            f"delivered to attempt {note.delivered_attempt_id}"
            if note.delivered
            else "pending"
        )
        print(f"Note {note.note_id}  : [{status}] {note.body}")
    for notice in owner.get("scope_notices") or ():
        print(f"Notice     : {notice.get('detail') or notice}")
    return 0


def handle_promote_scout(args: argparse.Namespace) -> int:
    """Handle `orch promote-scout` (start a build job from a scout report)."""
    from saberops.db import Database as _Database
    from saberops.jobs.service import (
        IdempotencyConflictError as _IdempotencyConflict,
    )
    from saberops.jobs.service import JobNotFoundError as _NotFound
    from saberops.jobs.service import promote_scout as _promote

    try:
        result = _promote(
            _Database(args.db),
            scout_job_id=str(args.job_id),
            goal=args.goal,
            acceptance=args.acceptance,
            base_ref=str(args.base_ref),
            idempotency_key=args.idempotency_key,
        )
    except _NotFound:
        print(f"Error: unknown job: {args.job_id}", file=sys.stderr)
        return 1
    except _IdempotencyConflict as exc:
        print(f"[!] Idempotency conflict: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"[!] Cannot promote scout: {exc}", file=sys.stderr)
        return 2
    payload = {"job": _job_payload(result.job), "created": result.created}
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"Job        : {result.job.job_id}")
    print(f"State      : {result.job.state.value}")
    print(f"Promoted   : {args.job_id}")
    print(f"Created    : {'yes' if result.created else 'no (idempotent replay)'}")
    return 0


def handle_job_list(args: argparse.Namespace) -> int:
    """Handle `orch job list`."""
    from saberops.db import Database as _Database
    from saberops.jobs.service import list_jobs as _list

    try:
        jobs = _list(_Database(args.db), state=args.state, limit=int(args.limit))
    except ValueError as exc:
        print(f"[!] Invalid job list: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps({"jobs": [_job_payload(job) for job in jobs]}, indent=2))
        return 0
    if not jobs:
        print("No jobs.")
        return 0
    for job in jobs:
        print(f"{job.job_id} {job.state.value:<9} {job.priority.value:<10} {job.goal}")
    return 0


def handle_job_cancel(args: argparse.Namespace) -> int:
    """Handle `orch job cancel` (RUNNING cancels the live run first)."""
    from saberops.db import Database as _Database
    from saberops.jobs.service import JobNotFoundError as _NotFound
    from saberops.jobs.service import cancel_job as _cancel

    def _run_canceller(run_id: str) -> bool:
        return RunSupervisor(db=db_for_run(args, run_id)).cancel(run_id)

    try:
        result = _cancel(
            _Database(args.db), str(args.job_id), run_canceller=_run_canceller
        )
    except _NotFound:
        print(f"Error: unknown job: {args.job_id}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"[!] Invalid job cancel: {exc}", file=sys.stderr)
        return 2
    payload = {"job": _job_payload(result.job), "cancelled": result.cancelled}
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"Job        : {result.job.job_id}")
    print(f"State      : {result.job.state.value}")
    print(f"Cancelled  : {'yes' if result.cancelled else 'no'}")
    return 0


def handle_job_note(args: argparse.Namespace) -> int:
    """Handle `orch job note` (durable; delivered at the next attempt)."""
    from saberops.db import Database as _Database
    from saberops.jobs.service import JobNotFoundError as _NotFound
    from saberops.jobs.service import note_job as _note

    try:
        note = _note(_Database(args.db), str(args.job_id), str(args.text))
    except _NotFound:
        print(f"Error: unknown job: {args.job_id}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"[!] Invalid steering note: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps(note.to_dict(), indent=2, sort_keys=True))
        return 0
    print(f"Note       : {note.note_id}")
    print(f"Job        : {note.job_id}")
    print("Delivery   : pending the job's next worker attempt")
    return 0


def handle_job_notes(args: argparse.Namespace) -> int:
    """Handle `orch job notes` (read-only list, oldest first)."""
    from saberops.db import Database as _Database
    from saberops.jobs.service import JobNotFoundError as _NotFound
    from saberops.jobs.service import get_job as _get
    from saberops.jobs.service import steering_notes as _notes

    db = _Database(args.db)
    try:
        if _get(db, str(args.job_id)) is None:
            raise _NotFound(f"unknown job: {args.job_id}")
        notes = _notes(db, str(args.job_id))
    except _NotFound:
        print(f"Error: unknown job: {args.job_id}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps([note.to_dict() for note in notes], indent=2, sort_keys=True))
        return 0
    if not notes:
        print("No steering notes recorded.")
        return 0
    for note in notes:
        if note.delivered:
            status = f"delivered to attempt {note.delivered_attempt_id}"
        elif note.discarded:
            status = f"discarded at {note.discarded_at}"
        else:
            status = "pending"
        print(f"{note.note_id}: [{status}] {note.body}")
    return 0


def handle_job_redirect(args: argparse.Namespace) -> int:
    """Handle `orch job redirect` (stop, keep the work, continue with the note)."""
    from saberops.db import Database as _Database
    from saberops.jobs.service import JobNotFoundError as _NotFound
    from saberops.jobs.service import redirect_job as _redirect

    try:
        result = _redirect(_Database(args.db), str(args.job_id), str(args.text))
    except _NotFound:
        print(f"Error: unknown job: {args.job_id}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"[!] Cannot redirect job: {exc}", file=sys.stderr)
        return 2
    payload = {
        "job_id": result.job.job_id,
        "note_id": result.note.note_id,
        "note": result.note.to_dict(),
        "stopped_run_id": result.stopped_run_id,
        "checkpoint_sha": result.checkpoint_sha,
        "handoff_id": result.handoff_id,
        "state": result.job.state.value,
        "waiting_reason": (
            result.job.waiting_reason.value
            if result.job.waiting_reason is not None
            else None
        ),
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"Job        : {result.job.job_id}")
    print(f"State      : {result.job.state.value}")
    print(f"Stopped    : {result.stopped_run_id}")
    print(f"Checkpoint : {result.checkpoint_sha or 'none'}")
    print(f"Note       : {result.note.note_id} (carried by the continuation attempt)")
    return 0


def handle_job_note_discard(args: argparse.Namespace) -> int:
    """Handle `orch job note-discard` (drop an undelivered note deliberately)."""
    from saberops.db import Database as _Database
    from saberops.jobs.service import discard_note as _discard

    try:
        note = _discard(_Database(args.db), int(args.note_id))
    except ValueError as exc:
        print(f"[!] Cannot discard note: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps(note.to_dict(), indent=2, sort_keys=True))
        return 0
    print(f"Note       : {note.note_id}")
    print(f"Job        : {note.job_id}")
    print("State      : discarded (no longer blocks acceptance)")
    return 0


def _scheduler_storage_callbacks(
    db: Database,
) -> tuple[Any, Any]:
    """Build the storage-maintenance and launch-guard callbacks for the scheduler.

    On construction failure neither callback is ``None`` silently: the
    maintenance callback degrades to a typed reason and the guard degrades to
    the same, so mandatory storage checks are never quietly disabled.
    """
    try:
        from saberops.service import OrchestratorService
        from saberops.storage_cleanup import MaintenanceTrigger, StorageMaintenance

        service: StorageMaintenance = OrchestratorService(db=db).storage_maintenance(
            repo_root=Path.cwd().resolve()
        )
    except Exception:
        def _degraded(_trigger: str) -> str | None:
            return "STORAGE_MAINTENANCE_UNAVAILABLE"

        def _guarded() -> str | None:
            return "STORAGE_MAINTENANCE_UNAVAILABLE"

        return _degraded, _guarded

    def _maintenance(trigger: str) -> str | None:
        return service.run(MaintenanceTrigger(trigger)).infra_reason

    def _guard() -> str | None:
        return service.launch_guard_reason()

    return _maintenance, _guard


def handle_scheduler_start(args: argparse.Namespace) -> int:
    """Handle `orch scheduler start`: one detached scheduler, then return.

    This is the same non-blocking engine start the web UI performs, so an
    agent step can start the background helper without holding a terminal.
    """
    from types import SimpleNamespace

    from saberops.capacity.loop import ensure_scheduler_running, scheduler_alive
    from saberops.db import Database as _Database

    db_path = getattr(args, "db", None)
    db = _Database(db_path) if db_path else _Database()
    was_alive = scheduler_alive(SimpleNamespace(db_path=db.db_path))
    started = False
    if not was_alive:
        try:
            started = ensure_scheduler_running(db, respect_disable=False)
        except (OSError, RuntimeError, TimeoutError) as exc:
            print(f"[!] Could not start the scheduler: {exc}", file=sys.stderr)
            return 1
    alive = started or was_alive or scheduler_alive(SimpleNamespace(db_path=db.db_path))
    if getattr(args, "json", False):
        print(
            json.dumps(
                {"started": started, "running": alive, "db": str(db.db_path)}, indent=2
            )
        )
        return 0 if alive else 1
    if started:
        print("Scheduler started in the background; it keeps running after this command.")
    elif alive:
        print("The scheduler is already running.")
    else:
        print("[!] The scheduler did not acquire its lease", file=sys.stderr)
        return 1
    print(f"Database: {db.db_path}")
    return 0


def _owner_ceiling_view() -> tuple[dict[str, int | None], str | None, str | None]:
    """Return the two optional ceilings, the config error, and the tip id."""
    from saberops.config import ConfigError, current_workflow_settings, owner_config_ledger

    ledger = owner_config_ledger()
    try:
        settings = current_workflow_settings(ledger)
    except ConfigError as exc:
        return {}, str(exc), None
    tip = ledger.tip_for("config")
    return (
        {
            "max_concurrent_tasks": settings.max_concurrent_tasks,
            "max_worker_sessions_per_project": settings.max_worker_sessions_per_project,
        },
        None,
        tip.decision_id if tip is not None else None,
    )


def handle_scheduler_status(args: argparse.Namespace) -> int:
    """Handle `orch scheduler status`: liveness, last tick, last error, ceilings."""
    from types import SimpleNamespace

    from saberops.capacity.loop import read_scheduler_status
    from saberops.db import Database as _Database

    db_path = getattr(args, "db", None)
    db = _Database(db_path) if db_path else _Database()
    status = read_scheduler_status(SimpleNamespace(db_path=db.db_path))
    ceilings, config_error, config_decision = _owner_ceiling_view()
    payload = {
        **status,
        "db": str(db.db_path),
        "ceilings": ceilings,
        "config_decision": config_decision,
    }
    if config_error is not None:
        payload["config_error"] = config_error
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if status["running"]:
        state = "running"
    elif status.get("starting"):
        state = "starting (the helper holds its startup lock; no lease yet)"
    else:
        state = "not running"
    print(f"Scheduler  : {state}")
    last_tick = status.get("last_tick_at")
    outcome = status.get("last_outcome")
    if last_tick:
        suffix = f" ({outcome})" if outcome else ""
        print(f"Last tick  : {last_tick}{suffix}")
    else:
        print("Last tick  : never recorded")
    if status.get("last_error"):
        at = status.get("last_error_at")
        suffix = f" at {at}" if at else ""
        print(f"Last error : {status['last_error']}{suffix}")
        jobs = status.get("last_error_jobs") or []
        if jobs:
            print(f"Blocked    : {', '.join(str(job) for job in jobs)}")
    elif not status["running"]:
        print("Last error : none recorded")
    if status.get("stopped_at"):
        print(f"Stopped    : {status['stopped_at']}")
    if config_error is not None:
        print(f"Ceilings   : unreadable ({config_error})")
    elif all(value is None for value in ceilings.values()):
        print("Ceilings   : none (memory-based admission alone)")
    else:
        rendered = ", ".join(
            f"{name}={'unset' if value is None else value}"
            for name, value in ceilings.items()
        )
        print(f"Ceilings   : {rendered}")
        print(
            "Ceiling rule: a job past a set ceiling waits (CEILING); "
            "running work is never stopped"
        )
    print(f"Database   : {db.db_path}")
    return 0


_OPTIONAL_CONCURRENCY_SETTINGS = (
    "max_concurrent_tasks",
    "max_worker_sessions_per_project",
)


def _parse_config_value(raw: str) -> object:
    """Parse one CLI ``NAME=VALUE`` token; ``none``/``unset`` clears a ceiling."""
    text = raw.strip()
    if text.lower() in {"none", "unset", "null"}:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        # Config validation names the field and reports the bad type.
        return text


def _render_workflow_settings(settings: Any) -> list[tuple[str, str]]:
    from dataclasses import fields

    rendered: list[tuple[str, str]] = []
    for field_info in fields(settings):
        value = getattr(settings, field_info.name)
        rendered.append((field_info.name, "unset" if value is None else str(value)))
    return rendered


def _record_config_change(
    changes: dict[str, object], *, rationale: str, as_json: bool
) -> int:
    from saberops.config import (
        ConfigError,
        approve_config_proposal,
        current_workflow_settings,
        owner_config_ledger,
        propose_config_change,
    )

    ledger = owner_config_ledger()
    try:
        proposal = propose_config_change(
            current_workflow_settings(ledger),
            changes,
            rationale=rationale,
            proposed_by="owner",
        )
        decision = approve_config_proposal(
            proposal, ledger=ledger, approved_by="owner"
        )
    except ConfigError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 2
    if as_json:
        print(
            json.dumps(
                {
                    "changed": list(proposal.changed),
                    "settings": proposal.settings.as_dict(),
                    "decision_id": decision.decision_id,
                    "rationale": rationale,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"Changed    : {', '.join(proposal.changed)}")
    for name, value in _render_workflow_settings(proposal.settings):
        print(f"  {name:38s} {value}")
    print(f"Decision   : {decision.decision_id}")
    return 0


def handle_config_show(args: argparse.Namespace) -> int:
    """Handle `orch config show`: the effective owner-approved settings."""
    from saberops.config import ConfigError, current_workflow_settings, owner_config_ledger

    ledger = owner_config_ledger()
    try:
        settings = current_workflow_settings(ledger)
    except ConfigError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 2
    tip = ledger.tip_for("config")
    decision_id = tip.decision_id if tip is not None else None
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "settings": settings.as_dict(),
                    "decision_id": decision_id,
                    "ceilings": {
                        name: getattr(settings, name)
                        for name in _OPTIONAL_CONCURRENCY_SETTINGS
                    },
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print("Workflow settings (owner-approved config ledger):")
    for name, value in _render_workflow_settings(settings):
        print(f"  {name:38s} {value}")
    if decision_id is not None:
        print(f"Decision   : {decision_id}")
    else:
        print("Decision   : none recorded (canonical defaults)")
    if all(getattr(settings, name) is None for name in _OPTIONAL_CONCURRENCY_SETTINGS):
        print("Ceilings   : none (memory-based admission alone)")
    else:
        print(
            "Ceilings   : a job past a set ceiling waits (CEILING); "
            "running work is never stopped"
        )
    return 0


def handle_config_set(args: argparse.Namespace) -> int:
    """Handle `orch config set NAME=VALUE ...` as one owner-approved change."""
    changes: dict[str, object] = {}
    for token in args.changes:
        name, separator, raw = token.partition("=")
        if not separator or not name.strip():
            print(
                f"[!] expected NAME=VALUE, got {token!r}; use NAME=none to clear",
                file=sys.stderr,
            )
            return 2
        changes[name.strip()] = _parse_config_value(raw)
    return _record_config_change(
        changes, rationale=str(args.rationale), as_json=bool(getattr(args, "json", False))
    )


def handle_config_clear(args: argparse.Namespace) -> int:
    """Handle `orch config clear NAME ...` for the optional concurrency ceilings."""
    unknown = sorted(set(args.settings) - set(_OPTIONAL_CONCURRENCY_SETTINGS))
    if unknown:
        print(
            "[!] only optional ceilings can be cleared: "
            f"{', '.join(_OPTIONAL_CONCURRENCY_SETTINGS)} (got {', '.join(unknown)})",
            file=sys.stderr,
        )
        return 2
    changes: dict[str, object] = {}
    for name in args.settings:
        changes[str(name)] = None
    return _record_config_change(
        changes, rationale=str(args.rationale), as_json=bool(getattr(args, "json", False))
    )


def handle_scheduler_run(args: argparse.Namespace) -> int:
    """Handle `orch scheduler run [--once] [--interval-seconds INT]`."""
    from saberops.capacity.loop import run_scheduler_loop
    from saberops.db import Database as _Database

    db_path = getattr(args, "db", None)
    db = _Database(db_path) if db_path else _Database()
    run_once = bool(getattr(args, "once", False))
    interval = float(getattr(args, "interval_seconds", 2.0) or 2.0)
    max_concurrent = getattr(args, "max_concurrent", None)

    readiness_svc: Any = None
    try:
        from saberops.model_access.readiness_service import ReadinessService
        from saberops.project import owner_state_dir

        readiness_svc = ReadinessService.for_owner_state(owner_state_dir())
    except Exception:
        readiness_svc = None

    try:
        storage_maintenance_cb, launch_guard_cb = _scheduler_storage_callbacks(db)
        from saberops.self_update import marker_revision

        result = run_scheduler_loop(
            db,
            tick_interval=interval,
            once=run_once,
            readiness_service=readiness_svc,
            max_concurrent_override=max_concurrent,
            storage_maintenance=storage_maintenance_cb,
            launch_guard=launch_guard_cb,
            revision_probe=marker_revision,
        )
        if result is not None and result.reason == "engine_updated" and not run_once:
            # Re-exec into the just-installed engine; the lease was released.
            os.execv(sys.executable, [sys.executable, *sys.argv])
        if result is None or (not result.ran and result.reason in ("lease_held_by_other", "lost_lease")):
            reason = result.reason if result is not None else "lease_held_by_other"
            print(f"[!] Scheduler lease held by another instance ({reason})", file=sys.stderr)
            return 2
        if not result.ran and result.reason == "invalid_global_concurrency":
            print(
                "[!] Scheduler aborted: invalid global concurrency configuration",
                file=sys.stderr,
            )
            return 2

        if result.storage_infra_reason is not None:
            # Typed storage/SQLite INFRA: park, never a code failure, never a pass.
            print(
                f"[!] Storage infrastructure park: {result.storage_infra_reason} "
                "(no worker or gate launched)",
                file=sys.stderr,
            )
            return 3
        if not result.ran:
            print(
                f"[!] Scheduler exited with error: {result.reason or 'unknown'}",
                file=sys.stderr,
            )
            return 1

        if getattr(args, "json", False):
            payload: list[dict[str, Any]] = []
            if result is not None:
                for d in result.decisions:
                    job = getattr(d, "job", None)
                    entry: dict[str, Any] = {
                        "type": type(d).__name__,
                        "job_id": job.job_id if job is not None else None,
                    }
                    pool_id = getattr(d, "pool_id", None)
                    if pool_id is not None:
                        entry["pool_id"] = str(pool_id)
                    cand = getattr(d, "candidate", None)
                    if cand is not None:
                        entry["candidate"] = f"{cand.provider}/{cand.model}"
                    reason = getattr(d, "reason", None)
                    if reason is not None:
                        entry["reason"] = str(reason)
                    payload.append(entry)
            print(json.dumps(payload, indent=2))
        return 0
    except Exception as exc:
        print(f"[!] Scheduler loop failed: {exc}", file=sys.stderr)
        return 1


def handle_vendor(args: argparse.Namespace) -> int:
    """Handle `orch vendor status|check|smoke|pin|unpin|smoke-model`."""
    from saberops import vendor_health
    from saberops.db import Database as _Database
    from saberops.vendor_cli_fixtures import ManifestUnavailable

    db_path = getattr(args, "db", None)
    command = str(getattr(args, "vendor_command", ""))
    if command == "status":
        db = _Database(db_path) if db_path else _Database()
        health = vendor_health.load_health(db)
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "vendors": {
                            vendor: record.to_dict()
                            for vendor, record in sorted(health.items())
                        },
                        "smoke_enabled": vendor_health.smoke_enabled(db),
                        "pins": {
                            vendor: vendor_health.pinned_version(db, vendor)
                            for vendor in vendor_health.VENDORS
                            if vendor_health.pinned_version(db, vendor)
                        },
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0
        print(vendor_health.render_status(db))
        return 0
    db = _Database(db_path) if db_path else _Database()
    if command == "smoke":
        enabled = str(args.state) == "on"
        vendor_health.set_smoke_enabled(db, enabled)
        print(f"automatic smoke prompt: {'on' if enabled else 'off'}")
        return 0
    if command == "pin":
        vendor_health.set_pin(db, str(args.vendor), str(args.version))
        try:
            vendor_health.detect_changes(db)
        except ManifestUnavailable as exc:
            print(f"[!] {exc}", file=sys.stderr)
            return 1
        print(f"pinned {args.vendor} to {args.version}")
        return 0
    if command == "unpin":
        vendor_health.clear_pin(db, str(args.vendor))
        try:
            vendor_health.detect_changes(db)
        except ManifestUnavailable as exc:
            print(f"[!] {exc}", file=sys.stderr)
            return 1
        print(f"pin cleared for {args.vendor}")
        return 0
    if command == "smoke-model":
        vendor_health.set_smoke_model(db, str(args.vendor), str(args.model))
        print(f"smoke model for {args.vendor}: {args.model}")
        return 0
    if command == "check":
        selected = getattr(args, "vendor", None)
        try:
            vendor_health.detect_changes(db)
            results = vendor_health.run_checks(
                db,
                vendors=(selected,) if selected else None,
                force=bool(getattr(args, "force", False)),
            )
        except ManifestUnavailable as exc:
            print(f"[!] {exc}", file=sys.stderr)
            return 1
        if getattr(args, "json", False):
            print(
                json.dumps(
                    [result.to_dict() for result in results],
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            if not results:
                print("nothing to check: every vendor CLI is verified")
            for result in results:
                suffix = f" repair_job={result.repair_job_id}" if result.repair_job_id else ""
                print(f"{result.vendor}: {result.state.value}: {result.detail}{suffix}")
        return 0 if all(result.state is vendor_health.VendorState.VERIFIED for result in results) else 1
    print(f"[!] unknown vendor command: {command}", file=sys.stderr)
    return 2


def handle_self_update(args: argparse.Namespace) -> int:
    """Handle `orch self-update`: reinstall only from an accepted green commit."""
    from saberops import vendor_health
    from saberops.db import Database as _Database
    from saberops.self_update import perform_self_update
    from saberops.vendor_cli_fixtures import ManifestUnavailable

    db_path = getattr(args, "db", None)
    db = _Database(db_path) if db_path else _Database()

    def recheck() -> list[dict[str, object]]:
        try:
            vendor_health.detect_changes(db)
            return [item.to_dict() for item in vendor_health.run_checks(db)]
        except ManifestUnavailable:
            # A build without a dated capture cannot re-verify vendor health;
            # self-update still reports its own result.
            return []

    result = perform_self_update(
        db,
        repo=getattr(args, "repo", None),
        target_ref=str(getattr(args, "target", "main") or "main"),
        commit=getattr(args, "commit", None),
        recheck=recheck,
    )
    if getattr(args, "json", False):
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        if result.ok:
            print(f"{result.summary}")
            print(f"commit : {result.commit}")
            print(f"orch   : {result.old_version or 'unknown'} -> {result.new_version or 'unknown'}")
            if result.paused_jobs:
                print(f"parked while reinstalling: {', '.join(result.paused_jobs)}")
        else:
            print(f"[!] self-update refused ({result.code}): {result.summary}", file=sys.stderr)
    return 0 if result.ok else 1


def handle_capacity_show(args: argparse.Namespace) -> int:
    """Handle `orch capacity show [--json]` (read-only)."""
    from saberops.db import Database as _Database
    from saberops.jobs.service import capacity as _capacity
    from saberops.jobs.service import serialize_capacity_view as _serialize_capacity

    db_path = getattr(args, "db", None)
    # Open read-only to honour the lifecycle rule: create nothing, write nothing on read
    db = _Database(db_path, read_only=True) if db_path else _Database(read_only=True)

    try:
        cap_view = _capacity(db)
        payload = _serialize_capacity(cap_view)
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
            return 0
        print(f"Generated at : {payload['generated_at']}")
        print(f"Ledger wired : {payload['ledger_wired']}")
        if not cap_view.pools:
            print("No capacity pools recorded.")
        pools_data = payload["pools"]
        if not pools_data:
            return 0
        header = (
            f"{'Pool':<20} {'Window':<11} {'Remaining':<10} {'Uncertainty':<12}"
            f" {'Source':<11} {'Age':<9} {'Stale':<6} {'Excluded Until'}"
        )
        print(header)
        print("-" * len(header))
        for p in pools_data:
            rem = str(p["remaining"])
            unc = f"±{float(p['uncertainty']):.1f}%" if p.get("uncertainty") is not None else "0.0%"
            src = str(p["source"])
            age = str(p["age"])
            stl = "yes" if p["stale"] else "no"
            exc = str(p["excluded_until"] or "-")
            print(
                f"{p['pool_id']:<20} {p['window_id']:<11} {rem:<10} {unc:<12}"
                f" {src:<11} {age:<9} {stl:<6} {exc}"
            )
        return 0
    except Exception as exc:
        print(f"[!] Capacity inspection failed: {exc}", file=sys.stderr)
        return 1


def handle_mcp(args: argparse.Namespace) -> int:
    """Handle `orch mcp [serve|tools]` (stdio MCP server for the tools)."""
    from saberops.mcp.protocol import McpServer
    from saberops.mcp.stdio import build_server_context, serve_stdio

    action = str(getattr(args, "mcp_action", "serve") or "serve")
    if action in ("on", "off", "status", "release"):
        return _handle_mcp_switch(args, action)
    transport = str(getattr(args, "transport", "stdio") or "stdio")
    if transport != "stdio":
        print(f"[!] unsupported MCP transport: {transport}", file=sys.stderr)
        return 2
    context = build_server_context(
        db_path=getattr(args, "db", None),
        lease_path=getattr(args, "lease", None),
        ledger_path=getattr(args, "ledger", None),
        questions_store=getattr(args, "questions_store", None),
        config_ledger=getattr(args, "config_ledger", None),
        cwd=getattr(args, "cwd", None),
    )
    if action == "tools":
        # Read-only inspection: never acquires the writer lease.
        server = McpServer(context, acquire_lease=False)
        descriptors = server.registry.descriptors()
        if getattr(args, "json", False):
            print(json.dumps({"tools": descriptors}, indent=2, sort_keys=True))
            return 0
        for descriptor in descriptors:
            print(f"{descriptor['name']:<22} {descriptor['description']}")
        return 0
    # Agent sessions start with SaberOps off; the user turns it on in the agent
    # ("turn on saberops" -> saberops_on). --active starts it on.
    server = McpServer(context, start_active=bool(getattr(args, "active", False)))
    if not server.active:
        print(
            "[i] SaberOps MCP ready and OFF for this session; ask the agent to turn it on.",
            file=sys.stderr,
        )
    elif not server.read_only:
        print(
            "[i] MCP writer lease acquired; owner-only operations stay unavailable.",
            file=sys.stderr,
        )
    else:
        print(
            "[i] MCP read-only session: another Orchestrator holds the writer lease.",
            file=sys.stderr,
        )
    return serve_stdio(server)


def _handle_mcp_switch(args: argparse.Namespace, action: str) -> int:
    """`orch mcp on|off|status`: the owner's agent-access switch."""
    from saberops.mcp.lease import OrchestratorLease, pid_is_alive
    from saberops.mcp.switch import mcp_enabled, set_mcp_enabled

    lease_path = Path(args.lease).expanduser() if getattr(args, "lease", None) else None
    if action in ("on", "off"):
        set_mcp_enabled(action == "on", lease_path)
    enabled = mcp_enabled(lease_path)
    lease = OrchestratorLease(lease_path) if lease_path else OrchestratorLease()
    if action == "release":
        target = getattr(args, "holder", None)
        if not target:
            print("[!] Specify the holder PID or session id with --holder.", file=sys.stderr)
            return 2
        released, message = lease.release_target(target)
        print(message, file=sys.stdout if released else sys.stderr)
        return 0 if released else 1
    record = lease.read()
    status = lease.status()
    planner = (
        record.client or record.holder
        if enabled and record is not None and pid_is_alive(record.pid)
        else None
    )
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "enabled": enabled,
                    "planner": planner,
                    "chat_activation": "unknown (CLI is outside the chat)",
                    "ownership": status,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if enabled:
        print("SaberOps agent access: ON")
    else:
        print("SaberOps agent access: OFF (agents stay registered but see no SaberOps tools)")
        print("Turn it back on with : orch mcp on")
    print("This chat activation : unknown (CLI runs outside the chat)")
    print(f"Planning agent       : {planner or 'none connected'}")
    print(f"Planning ownership   : {status['holder'] or 'none'}")
    if record is not None:
        print(f"Holder PID/session   : {record.pid} / {record.session_id or 'unavailable'}")
        print(f"Epoch / scope        : {record.epoch} / {lease.path}")
        print(f"Live / idle seconds  : {pid_is_alive(record.pid)} / {status['idle_seconds']:.1f}")
        print(f"Last activity        : {record.last_activity or 'unavailable'}")
        print(f"Active work          : {status['active_work']}")
        print(f"Takeover eligible    : {status['takeover_eligible']}")
        print(f"Targeted handoff     : orch mcp release --holder {record.pid}")
    return 0


def handle_connect(args: argparse.Namespace) -> int:
    """`orch connect [agent ...] [--remove] [--project [DIR]] [--dry-run]`."""
    from dataclasses import asdict

    from saberops.agent_connect import AGENTS, agent_rows, connect, disconnect
    from saberops.paths import validate_profile

    wanted = [a.strip().lower() for a in (getattr(args, "agents", None) or []) if a.strip()]
    project = Path(args.project).expanduser().resolve() if args.project else None
    if getattr(args, "agents_mode", False):
        return _handle_agent_definitions(args, wanted, project)
    try:
        profile = validate_profile(getattr(args, "profile", None) or "")
    except ValueError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 2
    if not wanted:
        rows = agent_rows()
        if args.json:
            print(json.dumps({"agents": rows}, indent=2, sort_keys=True))
            return 0
        for row in rows:
            state = (
                "connected" if row["connected"]
                else "not connected" if row["installed"] else "not installed"
            )
            print(f"{row['name']:<12} {state}")
        print("\nConnect one with:  orch connect claude   (or: orch connect all)")
        return 0
    if wanted == ["all"]:
        wanted = [row["slug"] for row in agent_rows() if row["installed"]]
    unknown = [slug for slug in wanted if slug not in {a.slug for a in AGENTS}]
    if unknown:
        print(f"[!] Unknown agent(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    results = [
        disconnect(slug, project=project) if args.remove
        else connect(
            slug,
            project=project,
            dry_run=args.dry_run,
            skill=args.skill,
            profile=profile or None,
        )
        for slug in wanted
    ]
    if args.json:
        print(json.dumps({"results": [asdict(r) for r in results]}, indent=2, sort_keys=True))
    else:
        for result in results:
            print(("✓ " if result.ok else "✗ ") + result.message)
            for command in result.commands:
                print(f"    $ {command}")
            if result.skill_files:
                for skill in result.skill_files:
                    if skill.content:
                        print(f"    Skill file: {skill.path}")
                        print("    " + skill.content.replace("\n", "\n    "))
            elif result.skill_content:
                print(f"    Skill file: {result.skill_path}")
                print("    " + result.skill_content.replace("\n", "\n    "))
            if result.snippet and not result.ok:
                print("    Add this by hand:")
                print("    " + result.snippet.replace("\n", "\n    "))
        if any(r.ok for r in results) and not args.remove and not args.dry_run:
            print("\nStart a new session in that agent; it becomes the agent that plans the work.")
            skill_capable = any(a.skill_dir for a in AGENTS if a.slug in wanted)
            if not args.skill and skill_capable:
                print(
                    "Add --skill to also install the instruction file that makes "
                    "\"turn on saberops\" discoverable."
                )
    return 0 if all(r.ok for r in results) else 1


def _handle_agent_definitions(
    args: argparse.Namespace, wanted: list[str], project: Path | None = None
) -> int:
    """`orch connect --agents`: write or remove proxy subagent definitions only.

    ``--project`` keeps the definitions beside that project's MCP entry; a CLI
    without project scope is refused instead of writing at the user scope.
    """
    from dataclasses import asdict

    from saberops.agent_connect import AGENTS, install_agents, is_connected, remove_agents

    supported = [agent.slug for agent in AGENTS if agent.agent_dir]
    hosts = list(supported) if not wanted or wanted == ["all"] else wanted
    known = {agent.slug for agent in AGENTS}
    unknown = [slug for slug in hosts if slug not in known]
    if unknown:
        print(f"[!] Unknown agent(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    if args.remove:
        results = [remove_agents(slug, project=project) for slug in hosts]
    else:
        results = [install_agents(slug, dry_run=args.dry_run, project=project) for slug in hosts]
    if args.json:
        print(json.dumps({"results": [asdict(r) for r in results]}, indent=2, sort_keys=True))
    else:
        for result in results:
            print(("✓ " if result.ok else "✗ ") + result.message)
            for item in result.agent_files:
                if item.content:
                    print(f"    Agent file: {item.path}")
                    print("    " + item.content.replace("\n", "\n    "))
                else:
                    print(f"    Agent file: {item.path}")
    if not args.remove and not args.dry_run:
        agents_by_slug = {agent.slug: agent for agent in AGENTS}
        missing = [
            agents_by_slug[slug]
            for slug in hosts
            if slug in agents_by_slug
            and agents_by_slug[slug].agent_dir
            and not is_connected(agents_by_slug[slug], project=project)
        ]
        if missing:
            names = " ".join(agent.slug for agent in missing)
            scope = f" --project {project}" if project is not None else ""
            print(
                "\nConnect the SaberOps MCP server first for: "
                + ", ".join(agent.name for agent in missing)
                + f".\nRun: orch connect {names}{scope}"
            )
    return 0 if all(r.ok for r in results) else 1


def handle_project_set_gate_state(args: argparse.Namespace) -> int:
    """Handle ``orch project set-gate-state <enabled|disabled>``."""
    from saberops.project_settings import ProjectSettingsError, set_project_gate_enabled

    try:
        repo = _resolve_repo_for_project_settings(args)
    except SystemExit:
        return 2
    enabled = str(args.state).strip().lower() == "enabled"
    try:
        path = set_project_gate_enabled(repo, enabled)
    except ProjectSettingsError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    summary = effective_policy_summary(repo)
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    print(f"Project gate {'enabled' if enabled else 'disabled'} at {path}")
    return 0


_RESUME_ALIASES: dict[str, tuple[str, str]] = {
    # legacy verb -> (resume from, the one-verb replacement)
    "retry": ("scratch", "orch resume-job <id> --from scratch"),
    "continue": ("last_candidate", "orch resume-job <id> --from last_candidate"),
    "try-worker": ("scratch", "orch resume-job <id> --from scratch --binding ID"),
}


def _handle_run_operation(
    args: argparse.Namespace, operation: str, binding_id: str | None = None
) -> int:
    """Thin wrapper for the legacy verbs; each is an alias of ``orch resume-job``."""
    from saberops.service import RunOperationError

    db = db_for_run(args, args.run_id)
    service = OrchestratorService(db=db)
    try:
        if operation == "refresh":
            result = service.refresh_run(str(args.run_id))
        else:
            from_, replacement = _RESUME_ALIASES[operation]
            print(
                f"[!] 'orch {operation}' is a deprecated alias of '{replacement}'; "
                "the alias is kept for one release.",
                file=sys.stderr,
            )
            result = service.resume_job(
                str(args.run_id),
                from_=from_,
                worker_binding=binding_id,
            )
            # The alias keeps its historical result vocabulary for one release.
            result["operation"] = operation
            if binding_id is not None:
                result.setdefault("binding_id", binding_id)
    except RunOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if result.get("already_continued") or result.get("already_resumed"):
        print(f"Run {args.run_id} already has its successor: {result['run_id']}")
        return 0
    print(f"Started {operation}: {result['run_id']} (from {result['source_run_id']})")
    print(f"    orch wait {result['run_id']} | orch status {result['run_id']}")
    return 0


def handle_resume_job(args: argparse.Namespace) -> int:
    """Handle `orch resume-job <job-or-run-id> [--from ...] [--note ...]`."""
    from saberops.service import RunOperationError

    target = str(args.target_id)
    db = db_for_run(args, target)
    service = OrchestratorService(db=db)
    try:
        result = service.resume_job(
            target,
            from_=str(args.resume_from or "scratch"),
            note=str(args.note) if args.note else None,
            worker_binding=str(args.binding) if args.binding else None,
        )
    except RunOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if result.get("already_resumed"):
        print(f"Already resumed: {result['run_id']} (from {result.get('from')}).")
        return 0
    print(
        f"Resumed {result.get('job_id') or result['source_run_id']}: "
        f"{result['run_id']} (from {result.get('from')})"
    )
    print(f"    orch wait {result['run_id']} | orch status {result['run_id']}")
    return 0


def handle_reject(args: argparse.Namespace) -> int:
    """Handle `orch reject <job-or-run-id> [--note ...]` (H50)."""
    from saberops.service import RunOperationError

    target = str(args.target_id)
    service = OrchestratorService(db=db_for_run(args, target))
    try:
        result = service.reject_job(
            target, note=str(args.note) if args.note else None
        )
    except RunOperationError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    short = str(result.get("rejected_sha") or "")[:8]
    print(f"Rejected {short} on {result.get('job_id') or result['source_run_id']}.")
    print(f"Resumed  : {result['run_id']} (from {result.get('from')})")
    print(f"    orch wait {result['run_id']} | orch status {result['run_id']}")
    return 0


def handle_retry(args: argparse.Namespace) -> int:
    """Handle `orch retry <run-id>`."""
    return _handle_run_operation(args, "retry")


def handle_continue(args: argparse.Namespace) -> int:
    """Handle `orch continue <run-id>`."""
    return _handle_run_operation(args, "continue")


def handle_try_worker(args: argparse.Namespace) -> int:
    """Handle `orch try-worker <run-id> --binding <id>`."""
    return _handle_run_operation(args, "try-worker", binding_id=str(args.binding))


def handle_quota_set(args: argparse.Namespace) -> int:
    """Handle `orch quota set` command."""
    service = OrchestratorService(db=Database(args.db))
    try:
        state = service.set_quota(
            provider=args.provider,
            pool=args.pool,
            remaining_percent=args.remaining,
            reset_at=args.reset_at,
            window=args.window,
        )
    except ValueError as exc:
        print(f"[!] Invalid quota: {exc}", file=sys.stderr)
        return 1

    from saberops.capacity.ledger import recorded_quota_key

    _pool_id, recorded_window = recorded_quota_key(
        args.provider, args.pool, args.window
    )
    reset_str = state.reset_at or "N/A"
    print(f"Quota set: {state.provider}/{state.pool}")
    print(f"  window        : {recorded_window}")
    print(f"  remaining     : {state.remaining_percent:g}%")
    print(f"  reset         : {reset_str}")
    print(f"  routing state : {state.routing_state.value}")
    return 0


def handle_quota_list(args: argparse.Namespace) -> int:
    """Handle `orch quota list` command."""
    from datetime import UTC, datetime

    from saberops.capacity.freshness import format_age
    from saberops.capacity.snapshot import effective_quota_states
    from saberops.control_plane.plans import effective_pool_plans
    from saberops.control_plane.policy import load_control_plane_policy

    moment = datetime.now(UTC)
    db = Database(args.db)
    states = effective_quota_states(db, now=moment, run_probes=False)
    if not states:
        print(
            "No quota state recorded. Providers without quota evidence are refused "
            "(QUOTA_EVIDENCE_REQUIRED) until a safe probe succeeds or you run "
            "`orch quota set <provider> <remaining_percent>`."
        )

    header = (
        f"{'PROVIDER':<12} {'POOL':<20} {'WINDOW':<11} {'REMAINING':<10}"
        f" {'SOURCE':<10} {'AGE':<9} {'FRESHNESS':<10} {'RESET':<26} {'ROUTING STATE'}"
    )
    print(header)
    print("─" * len(header))

    seen_windows: set[tuple[str, str]] = set()
    pools_with_all: set[str] = set()
    for state in states:
        pool_key = str(getattr(state, "pool_id", None) or state.pool or "")
        win_key = str(getattr(state, "window_id", None) or state.pool or "ALL")
        seen_windows.add((pool_key, win_key))
        if win_key == "ALL":
            pools_with_all.add(pool_key)
        reset_str = state.reset_at or "N/A"
        src = str(getattr(state, "source", None) or "unknown")
        age = format_age(getattr(state, "updated_at", None), moment)
        fresh = str(getattr(state, "freshness", None) or "unknown")
        rem_str = f"{state.remaining_percent:g}%"
        print(
            f"{state.provider:<12} {pool_key:<20} {win_key:<11} {rem_str:<10}"
            f" {src:<10} {age:<9} {fresh:<10} {reset_str:<26} {state.routing_state.value}"
        )

    try:
        pool_plans = effective_pool_plans(load_control_plane_policy())
    except Exception:
        pool_plans = {}
    for pool_id, plan in sorted(pool_plans.items()):
        if pool_id in pools_with_all:
            continue
        prov = (
            plan.members[0].route.split("/")[0]
            if plan.members and plan.members[0].route
            else pool_id
        )
        for win in plan.windows:
            if (pool_id, win.id) in seen_windows:
                continue
            print(
                f"{prov:<12} {pool_id:<20} {win.id:<11} {'unknown':<10}"
                f" {'unknown':<10} {'unknown':<9} {'unknown':<10} {'N/A':<26} QUOTA_EVIDENCE_REQUIRED"
            )
    return 0


def handle_ui(args: argparse.Namespace) -> int:
    """Handle `orch ui` command."""
    import uvicorn

    from saberops.cli_environment import prepare_cli_environment

    prepare_cli_environment()

    # Profile selection must happen before any SaberOps path/store is resolved.
    # It is a launch-time namespace choice only; every substantive owner choice
    # (providers, models, routing, Orchestrator, project and policy) stays in UI.
    profile = (getattr(args, "profile", None) or "").strip()
    if profile:
        os.environ["SABEROPS_PROFILE"] = profile
        from saberops.paths import active_profile

        active_profile()  # fail closed before constructing any state path

    from saberops.db import Database
    from saberops.model_access import AccessStoreError, ReadinessStoreError
    from saberops.web import create_app, initialize_account_readiness

    try:
        initialize_account_readiness()
    except (AccessStoreError, ReadinessStoreError):
        # Preserve unreadable owner state for repair; the Access page explains
        # unavailable evidence. Never reset it or block the owner pages from opening.
        print("Provider discovery could not read or save owner state; see Access.")
    app = create_app(db_path=args.db, repo_path=args.repo, seed_cwd_if_empty=False)
    if args.db:
        startup_db = Database(args.db)
    elif args.repo:
        startup_db = Database(project_db_path_for_repo(args.repo))
    else:
        startup_db = Database(get_default_db_path())
    url = f"http://{args.host}:{args.port}"
    from saberops.observability.run_report import saberops_version

    print("─" * 60)
    print(f"SaberOps {saberops_version()}")
    print(f"  URL      : {url}")
    print(f"  Database : {startup_db.db_path}")
    print(f"  Profile  : {profile or 'default'}")
    print(f"  Target   : {Path(args.repo).resolve() if args.repo else 'none (select in UI)'}")
    print("─" * 60)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def handle_quota_enable(args: argparse.Namespace) -> int:
    """Handle `orch quota enable` command."""
    service = OrchestratorService(db=Database(args.db))
    state = service.enable_quota(provider=args.provider, pool=args.pool)
    print(
        f"Quota enabled: {state.provider}/{state.pool} "
        f"(remaining={state.remaining_percent:g}%, routing state=NORMAL)"
    )
    return 0


def _doctor_finding(
    finding: DoctorFinding,
    check_id: str,
    *,
    steps: str = "",
) -> DoctorFinding:
    """Label one legacy finding with its check id and the owner's next step."""
    return DoctorFinding(
        finding.severity,
        finding.message,
        check_id=finding.check_id or check_id,
        status=finding.status,
        steps=(
            finding.steps
            or (steps if finding.state in ("human", "fixable") else "")
        ),
        action=finding.action,
    )


def _pinned_reinstall_step() -> str:
    """The exact command that reinstalls this same pinned SaberOps version."""
    try:
        from importlib.metadata import version

        pinned = f"saberops=={version('saberops')}"
    except Exception:  # noqa: BLE001 - a source checkout may carry no metadata
        pinned = "saberops"
    return f"{sys.executable} -m pip install --upgrade '{pinned}'"


def collect_doctor_findings(repo: Path, db_path: Path) -> list[DoctorFinding]:
    """Run the original read-only checks (shared by the CLI, web page and MCP).

    The doctor appends its own repair-labelled checks in
    :func:`saberops.doctor.collect_all`; this function stays the single place
    the Python, import, tool, database, provider and target-repository checks
    live so every surface reports the same facts.
    """
    project_root = _orch_project_root()
    host = detect_platform()
    install_hint = (
        "brew install git" if host == "macos" else "sudo apt install git (or your OS package manager)"
    )
    findings: list[DoctorFinding] = []

    findings.append(
        _doctor_finding(
            _check_python_requires(project_root),
            "python_requires",
            steps="Install Python 3.12 or newer, recreate the environment, then run `orch doctor`.",
        )
    )
    findings.append(
        _doctor_finding(
            _check_core_imports(),
            "core_imports",
            steps=f"Reinstall the same pinned version: {_pinned_reinstall_step()}",
        )
    )
    findings.append(
        _doctor_finding(
            _check_dev_imports(project_root),
            "dev_imports",
            steps="Development extras are missing; in a source checkout run `uv pip install -e '.[dev]'`.",
        )
    )
    findings.append(
        _doctor_finding(
            _check_venv_tools(project_root),
            "venv_tools",
            steps="Recreate the checkout environment: `uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e '.[dev]'`.",
        )
    )
    findings.append(
        _doctor_finding(
            _check_git_binary(),
            "git",
            steps=f"Install git ({install_hint}), then reopen the terminal.",
        )
    )
    db_finding, quota_rows = _check_database(db_path)
    # The label-bearing database check lives in saberops.doctor; this call is
    # kept only for the quota rows the provider check needs.
    _ = db_finding
    findings.extend(
        _doctor_finding(
            finding,
            "providers",
            steps="Sign in with each provider's own command in your terminal; SaberOps never asks for a password or key.",
        )
        for finding in _check_providers(quota_rows)
    )
    findings.append(
        _doctor_finding(
            _check_target_repo(repo),
            "target_repo",
            steps="Commit, stash or move the target repository's uncommitted changes before a run.",
        )
    )
    legacy_manager = _check_legacy_manager_state()
    if legacy_manager is not None:
        findings.append(
            _doctor_finding(
                legacy_manager,
                "legacy_manager_state",
                steps=(
                    "Remove the legacy manager-session document yourself after "
                    "checking it; SaberOps preserves it for repair."
                ),
            )
        )
    return findings


def handle_doctor(args: argparse.Namespace) -> int:
    """Handle `orch doctor`.

    No flag is strictly read-only.  ``--fix`` repairs only findings labelled
    fixable and prints the recheck, which alone decides the outcome.
    """
    from saberops.doctor import run_doctor

    db_arg = getattr(args, "db", None)
    db_path = Path(db_arg) if db_arg else get_default_db_path()
    fix = bool(getattr(args, "fix", False))
    report = run_doctor(
        Path(getattr(args, "repo", ".")),
        db_path,
        fix=fix,
        allow_legacy_delete=bool(getattr(args, "delete_legacy", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(report.as_dict(), indent=2, sort_keys=True))
    else:
        for action in report.actions:
            print(
                f"[repair] {action.check_id}: {action.detail} "
                f"(before={action.before}, after={action.after or 'n/a'})"
            )
        for finding in report.findings:
            label = f"{finding.check_id}: " if finding.check_id else ""
            print(f"[{finding.state}] {label}{finding.message}")
            if finding.state == "human" and finding.steps:
                print(f"  steps: {finding.steps}")
            elif finding.state == "fixable" and finding.action:
                print(f"  fix: {finding.action} (run `orch doctor --fix`)")
        counts = report.counts()
        print(
            "Doctor summary: "
            + ", ".join(f"{counts[state]} {state}" for state in CHECK_STATUSES)
            + (" - READY" if _doctor_ready(report) else " - NOT READY")
        )

    fail_count = sum(1 for finding in report.findings if finding.severity == "FAIL")
    if fix:
        return 0 if fail_count == 0 and not report.remaining_fixable else 1
    return 0 if fail_count == 0 else 1


def _doctor_ready(report: Any) -> bool:
    return not report.remaining_fixable and not any(
        finding.severity == "FAIL" for finding in report.findings
    )



def main(argv: list[str] | None = None) -> int:
    """Main CLI entrypoint."""
    parser = build_parser()
    normalized = list(sys.argv[1:] if argv is None else argv)
    # `orch plan show|validate ...` addresses the plan store, while
    # `orch plan <run_id>` keeps its legacy run-plan contract. argparse cannot
    # mix an optional positional with subparsers (a run ID would be mistaken
    # for a subcommand), so the store verbs live on the `plan-store`
    # group and this shim rewrites only the exact `plan show|validate` prefix.
    # `orch plan --db X show` still means run ID "show" (escape hatch).
    if len(normalized) >= 2 and normalized[0] == "plan" and normalized[1] in ("show", "validate"):
        normalized = ["plan-store", *normalized[1:]]
    args = parser.parse_args(normalized)
    try:
        return _dispatch(args)
    except ProjectIdentityError as exc:
        # Project identity/state problems fail closed with a plain message
        # rather than a traceback or a silent fallback to another project.
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def handle_orch_context(args: argparse.Namespace) -> int:
    """Deprecated alias: ``orch report --context`` prints the same evidence."""
    _print_view_alias_notice("orch-context", "orch report <run-id> --context [REF]")
    args.context = args.ref or ""
    return handle_report(args)


def _dispatch(args: argparse.Namespace) -> int:
    """Route a parsed command to its handler."""
    if args.command == "orch-context":
        return handle_orch_context(args)
    elif args.command == "run":
        return handle_run(args)
    elif args.command == "review":
        return handle_review(args)
    elif args.command == "accept":
        return handle_accept(args)
    elif args.command == "cleanup":
        return handle_cleanup(args)
    elif args.command == "gc":
        return handle_gc(args)
    elif args.command == "status":
        return handle_status(args)
    elif args.command == "plan":
        return handle_plan(args)
    elif args.command == "plan-store":
        if args.plan_store_command == "show":
            return handle_plan_show(args)
        elif args.plan_store_command == "validate":
            return handle_plan_validate(args)
    elif args.command == "plan-file":
        if args.plan_file_command == "validate":
            return handle_plan_file_validate(args)
        elif args.plan_file_command == "init":
            return handle_plan_file_init(args)
        elif args.plan_file_command == "export":
            return handle_plan_file_export(args)
        elif args.plan_file_command == "activate":
            return handle_plan_file_activate(args)
        elif args.plan_file_command == "submit":
            return handle_plan_file_submit(args)
        elif args.plan_file_command == "done":
            return handle_plan_file_done(args)
        elif args.plan_file_command == "status":
            return handle_plan_file_status(args)
        elif args.plan_file_command == "render":
            return handle_plan_file_render(args)
        elif args.plan_file_command == "adopt":
            return handle_plan_file_adopt(args)
        elif args.plan_file_command == "auto-refresh":
            return handle_plan_file_auto_refresh(args)
    elif args.command == "batch":
        if args.batch_command == "create":
            return handle_batch_create(args)
        elif args.batch_command == "stack":
            return handle_batch_stack(args)
        elif args.batch_command == "review":
            return handle_batch_review(args)
        elif args.batch_command == "configure":
            return handle_batch_configure(args)
        elif args.batch_command == "review-value":
            return handle_batch_review_value(args)
        elif args.batch_command == "list":
            return handle_batch_list(args)
        elif args.batch_command == "show":
            return handle_batch_show(args)
        elif args.batch_command == "accept":
            return handle_batch_accept(args)
        elif args.batch_command == "reject":
            return handle_batch_reject(args)
        elif args.batch_command == "undo":
            return handle_batch_undo(args)
    elif args.command == "handoff":
        return handle_handoff(args)
    elif args.command == "wait":
        return handle_wait(args)
    elif args.command == "reconcile":
        return handle_reconcile(args)
    elif args.command == "recover":
        return handle_recover(args)
    elif args.command == "cancel":
        return handle_cancel(args)
    elif args.command == "events":
        return handle_events(args)
    elif args.command == "observability":
        return handle_observability(args)
    elif args.command == "report":
        return handle_report(args)
    elif args.command == "monitor":
        return handle_monitor(args)
    elif args.command == "watch":
        from saberops.watch import handle_watch

        return handle_watch(args)
    elif args.command == "list":
        return handle_list(args)
    elif args.command == "provenance":
        return handle_provenance(args)
    elif args.command == "models":
        return handle_models(args)
    elif args.command == "preflight":
        from dataclasses import asdict

        from saberops.preflight import collect_preflight

        findings = collect_preflight(Path(args.repo), Path(args.db) if args.db else None)
        if args.json:
            print(json.dumps({"ready": all(f.severity != "FAIL" for f in findings),
                              "findings": [asdict(f) for f in findings]}, indent=2))
        else:
            for finding in findings:
                print(f"[{finding.severity}] {finding.message}")
                if finding.remedy:
                    print(f"  Fix: {finding.remedy}")
        return 1 if any(f.severity == "FAIL" for f in findings) else 0
    elif args.command == "welcome":
        from saberops.walkthrough import build_walkthrough, render_text

        walkthrough = build_walkthrough(Path(args.repo), Path(args.db) if args.db else None)
        if args.json:
            print(json.dumps(walkthrough.as_dict(), indent=2))
        else:
            print(render_text(walkthrough))
        return 0
    elif args.command == "doctor":
        return handle_doctor(args)
    elif args.command == "ui":
        return handle_ui(args)
    elif args.command == "quota":
        if args.quota_command == "set":
            return handle_quota_set(args)
        elif args.quota_command == "list":
            return handle_quota_list(args)
        elif args.quota_command == "enable":
            return handle_quota_enable(args)
    elif args.command == "reviewer":
        if args.reviewer_command == "show":
            return handle_reviewer_show(args)
        elif args.reviewer_command == "select":
            return handle_reviewer_select(args)
        elif args.reviewer_command == "clear":
            return handle_reviewer_clear(args)
    elif args.command == "access":
        if args.access_command == "list":
            return handle_access_list(args)
        elif args.access_command == "show":
            return handle_access_show(args)
        elif args.access_command == "test":
            return handle_access_test(args)
        elif args.access_command == "discover":
            return handle_access_discover(args)
        elif args.access_command == "verify-model":
            return handle_access_verify_model(args)
    elif args.command == "plans":
        if args.plans_command == "show":
            return handle_plans_show(args)
        elif args.plans_command == "validate":
            return handle_plans_validate(args)
    elif args.command == "posture":
        if args.posture_command == "show":
            return handle_posture_show(args)
        elif args.posture_command == "verify":
            return handle_posture_verify(args)
    elif args.command == "provider":
        if args.provider_command == "show":
            return handle_provider_show(args)
        elif args.provider_command == "allow":
            return handle_provider_allow(args)
        elif args.provider_command == "block":
            return handle_provider_block(args)
    elif args.command == "questions":
        if args.questions_command == "ask":
            return handle_questions_ask(args)
        elif args.questions_command == "list":
            return handle_questions_list(args)
        elif args.questions_command == "show":
            return handle_questions_show(args)
        elif args.questions_command == "answer":
            return handle_questions_answer(args)
        elif args.questions_command == "defer":
            return handle_questions_defer(args)
        elif args.questions_command == "moot":
            return handle_questions_moot(args)
        elif args.questions_command == "standing-rules":
            return handle_questions_standing_rules(args)
        elif args.questions_command == "audit":
            return handle_questions_audit(args)
    elif args.command == "job":
        if args.job_command == "submit":
            return handle_job_submit(args)
        elif args.job_command == "get":
            return handle_job_get(args)
        elif args.job_command == "list":
            return handle_job_list(args)
        elif args.job_command == "cancel":
            return handle_job_cancel(args)
        elif args.job_command == "note":
            return handle_job_note(args)
        elif args.job_command == "notes":
            return handle_job_notes(args)
        elif args.job_command == "redirect":
            return handle_job_redirect(args)
        elif args.job_command == "note-discard":
            return handle_job_note_discard(args)
    elif args.command == "scheduler":
        if args.scheduler_command == "run":
            return handle_scheduler_run(args)
        elif args.scheduler_command == "start":
            return handle_scheduler_start(args)
        elif args.scheduler_command == "status":
            return handle_scheduler_status(args)
    elif args.command == "config":
        if args.config_command == "show":
            return handle_config_show(args)
        elif args.config_command == "set":
            return handle_config_set(args)
        elif args.config_command == "clear":
            return handle_config_clear(args)
    elif args.command == "capacity":
        if args.capacity_command == "show":
            return handle_capacity_show(args)
    elif args.command == "vendor":
        return handle_vendor(args)
    elif args.command == "self-update":
        return handle_self_update(args)
    elif args.command == "mcp":
        return handle_mcp(args)
    elif args.command == "connect":
        return handle_connect(args)
    elif args.command == "disconnect":
        args.remove = True
        args.dry_run = False
        args.skill = True
        return handle_connect(args)
    elif args.command == "retry":
        return handle_retry(args)
    elif args.command == "promote-scout":
        return handle_promote_scout(args)
    elif args.command == "refresh":
        return _handle_run_operation(args, "refresh")
    elif args.command == "continue":
        return handle_continue(args)
    elif args.command == "try-worker":
        return handle_try_worker(args)
    elif args.command == "resume-job":
        return handle_resume_job(args)
    elif args.command == "reject":
        return handle_reject(args)
    elif args.command == "routing":
        if args.routing_command == "show":
            return handle_routing_show(args)
        elif args.routing_command == "validate":
            return handle_routing_validate(args)
        elif args.routing_command == "init":
            return handle_routing_init(args)
        elif args.routing_command == "migrate":
            return handle_routing_migrate(args)
        elif args.routing_command == "add":
            return handle_routing_add(args)
        elif args.routing_command == "remove":
            return handle_routing_remove(args)
        elif args.routing_command == "move":
            return handle_routing_move(args)
        elif args.routing_command == "reorder":
            return handle_routing_reorder(args)
        elif args.routing_command == "suggest":
            return handle_routing_suggest(args)
        elif args.routing_command == "accept-default":
            return handle_routing_accept_default(args)
    elif args.command == "mode":
        if args.mode_command == "show":
            return handle_mode_show(args)
        elif args.mode_command == "set":
            return handle_mode_set(args)
        elif args.mode_command == "clear":
            return handle_mode_clear(args)
        elif args.mode_command == "set-host-access":
            return handle_mode_set_host_access(args)
        elif args.mode_command == "request":
            return handle_mode_request(args)
        elif args.mode_command == "confirm":
            return handle_mode_confirm(args)
        elif args.mode_command == "hook":
            return handle_mode_hook(args)
    elif args.command == "away":
        if args.away_command == "show":
            return handle_away_show(args)
        elif args.away_command == "grant":
            return handle_away_grant(args)
        elif args.away_command == "revoke":
            return handle_away_revoke(args)
        elif args.away_command == "policy":
            if args.away_policy_command == "show":
                return handle_away_policy_show(args)
            elif args.away_policy_command == "set":
                return handle_away_policy_set(args)
            elif args.away_policy_command == "clear":
                return handle_away_policy_clear(args)
        elif args.away_command == "summary":
            return handle_away_summary(args)
        elif args.away_command == "reset-breaker":
            return handle_away_reset_breaker(args)
    elif args.command == "pause":
        return handle_pause(args)
    elif args.command == "resume":
        return handle_resume(args)
    elif args.command == "notifications":
        from saberops.notifications import (
            notification_settings_path,
            notifications_enabled,
            saved_notifications_enabled,
            set_notifications_enabled,
        )

        try:
            if args.notifications_command == "set":
                set_notifications_enabled(args.value == "on")
            payload = {
                "enabled": saved_notifications_enabled(),
                "effective": notifications_enabled(),
                "config_path": str(notification_settings_path()),
            }
        except (OSError, ValueError) as exc:
            print(f"[!] Notification settings: {exc}", file=sys.stderr)
            return 1
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
        else:
            print(f"Desktop notifications: {'on' if payload['enabled'] else 'off'} "
                  f"(effective: {'on' if payload['effective'] else 'off'})")
        return 0
    elif args.command == "advisor":
        return handle_advisor(args)
    elif args.command == "project":
        if args.project_command == "gate-scratch":
            if args.project_gate_scratch_command == "show":
                return handle_project_gate_scratch_show(args)
            elif args.project_gate_scratch_command == "set":
                return handle_project_gate_scratch_set(args)
        elif args.project_command == "show":
            return handle_project_show(args)
        elif args.project_command == "set-gate":
            return handle_project_set_gate(args)
        elif args.project_command == "clear-gate":
            return handle_project_clear_gate(args)
        elif args.project_command == "set-data-policy":
            return handle_project_set_data_policy(args)
        elif args.project_command == "set-target-branch":
            return handle_project_set_target_branch(args)
        elif args.project_command == "clear-target-branch":
            return handle_project_clear_target_branch(args)
        elif args.project_command == "set-scout-route":
            return handle_project_set_scout_route(args)
        elif args.project_command == "clear-scout-route":
            return handle_project_clear_scout_route(args)
        elif args.project_command == "notes":
            if args.project_notes_command == "show":
                return handle_project_notes_show(args)
            elif args.project_notes_command == "set":
                return handle_project_notes_set(args)
            elif args.project_notes_command == "clear":
                return handle_project_notes_clear(args)
        elif args.project_command == "advisor":
            if args.project_advisor_command == "show":
                return handle_project_advisor_show(args)
            elif args.project_advisor_command == "set":
                return handle_project_advisor_set(args)
            elif args.project_advisor_command == "off":
                return handle_project_advisor_off(args)
        elif args.project_command == "set-gate-state":
            return handle_project_set_gate_state(args)
        elif args.project_command == "list":
            return handle_project_list(args)
        elif args.project_command == "register":
            return handle_project_register(args)
        elif args.project_command == "active":
            return handle_project_active(args)
        elif args.project_command == "activate":
            return handle_project_activate(args)
        elif args.project_command == "deactivate":
            return handle_project_deactivate(args)

    return 0


if __name__ == "__main__":
    sys.exit(main())
