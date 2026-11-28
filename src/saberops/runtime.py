"""Project-local runtime state resolution.

Every correctness-critical runtime store (run database, transcripts,
supervision/ownership records, per-run coordination locks) lives inside one
project-local directory::

    <state_home>/saberops/                        # canonical public root
        orchestrator.db                            # global store + owner-wide quota
        projects/<slug>-<project_id>/
            project.json                           # marker: which repository this is
            orchestrator.db                        # this project's runs
            transcripts/                           # this project's PTY transcripts

Owner-wide configuration is deliberately *not* duplicated per project: routing
policy and provider authentication already live in the owner's config, and
provider quota is delegated back to the single global database.

This is intentionally not a tenancy framework.  It is a cache of one
``ProjectRuntime`` per repository plus one lookup that answers "which project
does this run belong to?" from the run ID itself.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

from saberops.db import Database, get_default_db_path
from saberops.project import (
    ProjectIdentity,
    ProjectStateUnavailableError,
    bind_project_state_dir,
    compute_project_identity,
    find_project_state_dir,
    project_id_from_run_id,
    projects_state_root,
)
from saberops.service import OrchestratorService
from saberops.supervisor import RunSupervisor
from saberops.workers.registry import AdapterRegistry


@dataclass(frozen=True)
class ProjectRuntime:
    """The isolated runtime state of exactly one repository.

    ``identity`` is ``None`` only for the preserved global store, which holds
    runs created before project isolation existed.
    """

    identity: ProjectIdentity | None
    db: Database
    service: OrchestratorService
    supervisor: RunSupervisor

    @property
    def project_id(self) -> str | None:
        """Return the owning project ID, or ``None`` for the legacy store."""
        return self.identity.project_id if self.identity is not None else None


class ProjectRuntimeManager:
    """Resolves and caches one :class:`ProjectRuntime` per repository.

    When ``pinned_db_path`` is supplied every project resolves to that single
    database.  That is the explicit ``--db``/``db_path`` contract: the caller
    asked for one specific store and gets exactly it, with no implicit
    project-local redirection.
    """

    def __init__(
        self,
        registry: AdapterRegistry | None = None,
        worktree_base: Path | None = None,
        state_root: Path | str | None = None,
        pinned_db_path: Path | str | None = None,
        owner_db_path: Path | str | None = None,
    ) -> None:
        self.registry = registry if registry is not None else AdapterRegistry.default()
        self.worktree_base = Path(worktree_base) if worktree_base is not None else None
        self.pinned_db_path = Path(pinned_db_path).resolve() if pinned_db_path else None
        self._state_root = Path(state_root) if state_root is not None else None
        self._owner_db_path = Path(owner_db_path) if owner_db_path is not None else None
        self._lock = threading.Lock()
        self._runtimes: dict[str, ProjectRuntime] = {}
        self._owner_db: Database | None = None

    @property
    def state_root(self) -> Path:
        """Return the directory holding every project-local state directory."""
        return self._state_root if self._state_root is not None else projects_state_root()

    @property
    def owner_db(self) -> Database:
        """Return the global store holding owner-wide config and legacy runs."""
        with self._lock:
            if self._owner_db is None:
                path = self.pinned_db_path or self._owner_db_path or get_default_db_path()
                self._owner_db = Database(path)
            return self._owner_db

    def _worktree_base_for(self, identity: ProjectIdentity | None) -> Path | None:
        if self.worktree_base is None:
            return None
        if identity is None:
            return self.worktree_base
        # A single configured worktree root is still namespaced per project so
        # two same-named repositories can never share worktree paths.
        return self.worktree_base / identity.namespace

    def _build(self, identity: ProjectIdentity | None, db_path: Path) -> ProjectRuntime:
        owner = self.owner_db
        db = Database(db_path, owner_db=owner)
        worktree_base = self._worktree_base_for(identity)
        service = OrchestratorService(db=db, registry=self.registry, worktree_base=worktree_base)
        supervisor = RunSupervisor(db=db, worktree_base=worktree_base, registry=self.registry)
        return ProjectRuntime(identity=identity, db=db, service=service, supervisor=supervisor)

    def _cached(self, key: str, identity: ProjectIdentity | None, db_path: Path) -> ProjectRuntime:
        with self._lock:
            existing = self._runtimes.get(key)
            if existing is not None:
                return existing
        runtime = self._build(identity, db_path)
        with self._lock:
            # Another thread may have built the same runtime concurrently; keep
            # exactly one supervisor per project so process ownership is unique.
            return self._runtimes.setdefault(key, runtime)

    def legacy(self) -> ProjectRuntime:
        """Return the runtime for the preserved global store."""
        return self._cached("__legacy__", None, self.owner_db.db_path)

    def shutdown(self) -> None:
        """Detach every cached supervisor without cancelling durable workers."""
        with self._lock:
            runtimes = list(self._runtimes.values())
        for runtime in runtimes:
            runtime.supervisor.shutdown()


def project_db_path_for_repo(repo_path: Path | str, state_root: Path | str | None = None) -> Path:
    """Return the project-local database for a repository, binding it if new."""
    identity = compute_project_identity(repo_path)
    root = Path(state_root) if state_root is not None else projects_state_root()
    return bind_project_state_dir(identity, root) / "orchestrator.db"


def db_path_for_run(run_id: str, state_root: Path | str | None = None) -> Path | None:
    """Return the project-local database named by ``run_id``'s project segment.

    ``None`` means the run ID carries no project segment, i.e. it is a genuine
    legacy ID and the caller should use the preserved global store.  A
    project-scoped ID whose state cannot be resolved raises
    :class:`ProjectStateUnavailableError` instead: it must never be treated as
    a legacy run.

    This answers only where the ID *claims* to live.  Use
    :func:`run_store_path` to open the store that actually holds the row.
    """
    project_id = project_id_from_run_id(run_id)
    if project_id is None:
        return None
    root = Path(state_root) if state_root is not None else projects_state_root()
    state_dir = find_project_state_dir(project_id, root)
    if state_dir is None:
        raise ProjectStateUnavailableError(
            f"Run '{run_id}' belongs to project '{project_id}', whose runtime state "
            f"is not available under {root}"
        )
    return state_dir / "orchestrator.db"


def _store_holds_run(db_path: Path, run_id: str) -> bool:
    """Read-only probe: does the store at ``db_path`` contain this run row?"""
    path = Path(db_path)
    if not path.is_file():
        return False
    try:
        return Database(path, read_only=True).get_run(run_id) is not None
    except Exception:  # noqa: BLE001 - an unreadable store is simply not a match
        return False


def run_store_path(run_id: str, state_root: Path | str | None = None) -> Path:
    """Return the database file that actually holds ``run_id``.

    Runtime state is project-local, but a run's owning store is not decided by
    its ID alone: a scheduler-dispatched job, and every successor that
    ``resume_job`` or the reject-with-a-note flow starts for it, is written to
    the owner store that holds the job while still minting a project-scoped run
    ID.  The row is therefore looked up where it is stored: the owning
    project's store when it is there, otherwise the global owner store.

    Only an ID that neither store holds resolves to the project store its ID
    names, so the caller's not-found diagnostic still names that project.  A
    project-scoped ID whose state is gone stays fail-closed with
    :class:`ProjectStateUnavailableError` unless the global store really does
    hold the row.
    """
    owner_path = get_default_db_path()
    try:
        claimed = (
            db_path_for_run(run_id)
            if state_root is None
            else db_path_for_run(run_id, state_root)
        )
    except ProjectStateUnavailableError:
        if _store_holds_run(owner_path, run_id):
            return owner_path
        raise
    if claimed is None or claimed.resolve() == owner_path.resolve():
        return owner_path
    if _store_holds_run(claimed, run_id):
        return claimed
    if _store_holds_run(owner_path, run_id):
        return owner_path
    return claimed
