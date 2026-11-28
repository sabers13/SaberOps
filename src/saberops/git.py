"""Git worktree manager ensuring safe isolation for worker attempts."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

try:
    import fcntl
except ImportError:  # pragma: no cover - SaberOps runs on Linux; no POSIX locks here.
    fcntl = None  # type: ignore[assignment]

from saberops.process import run_process
from saberops.project import ProjectIdentityError, compute_project_identity


class CandidatePublicationError(RuntimeError):
    """Fail-closed error for a rejected or unverified candidate publication.

    This is an infrastructure/publication failure, never a worker capability,
    model, review, or gate failure.  Callers must not spend worker retry or
    escalation budget in response.
    """


class RevisionRaceError(RuntimeError):
    """The repository moved during project-graph analysis (scope TOCTOU).

    ``build_project_graph`` reads the working tree while ``base_revision`` is
    caller-supplied metadata; a run's frozen graph must never be labeled with
    a revision the repository was not actually at throughout analysis.  This
    is raised, never repaired, when the pre- or post-analysis check fails.
    """


class GitRefRaceError(RuntimeError):
    """A compare-and-swap target ref no longer has its expected value."""


def assert_repository_at_revision(
    repo_path: Path | str, expected_revision: str, *, when: str
) -> None:
    """Fail-closed guard that ``repo_path`` is still clean at ``expected_revision``.

    Called both immediately before and immediately after project-graph
    construction so a repository move during analysis is never silently
    labeled as the revision the analysis started at.  ``when`` names the
    checkpoint (e.g. ``"before project-graph analysis"``) for the error
    message; this is a single shared helper so the two checkpoints -- and
    every call site that freezes a run's scope -- can never drift apart.
    """
    head = GitManager.get_head_commit(repo_path)
    if head != expected_revision:
        raise RevisionRaceError(
            f"repository HEAD moved {when}: expected base revision "
            f"{expected_revision!r}, found {head!r}"
        )
    if not GitManager.is_clean(repo_path):
        raise RevisionRaceError(f"repository is not clean {when}")


@dataclass(frozen=True)
class CandidatePublication:
    """Durable, credential-free evidence of one successful publication."""

    remote_name: str
    remote_branch: str  # fully qualified, e.g. refs/heads/orch/<run>/a1
    candidate_branch: str
    candidate_sha: str
    verified_remote_sha: str

    def as_dict(self) -> dict[str, str]:
        """Serialize for durable event payloads (never contains secrets)."""
        return {
            "remote_name": self.remote_name,
            "remote_branch": self.remote_branch,
            "candidate_branch": self.candidate_branch,
            "candidate_sha": self.candidate_sha,
            "verified_remote_sha": self.verified_remote_sha,
        }


# SaberOps-generated candidate branches only: ``orch/<run_id>/a<n>``.  Anything
# else is rejected before a refspec is ever constructed, so a user-controlled
# string can never become an arbitrary remote ref update.
_CANDIDATE_BRANCH_RE: Final = re.compile(r"^orch/[A-Za-z0-9._-]+/a[0-9]+$")

# Dangerous Git ref components/patterns beyond the shape check above.
_REF_DANGEROUS_RE: Final = re.compile(r"(\.\.|@{|[\\^:~?*\[\]\s\x00-\x1f\x7f])")

# Credential-bearing URL segment (scheme://user:password@host/...).  Git error
# output may echo the remote URL; these fragments must never reach logs or
# durable event payloads.
_CREDENTIAL_URL_RE: Final = re.compile(r"(?<=//)[^/@\s:?#]+:[^@\s/?#]+@")


def redact_remote_secrets(text: str) -> str:
    """Scrub credential-bearing URL fragments from Git output before storage."""
    return _CREDENTIAL_URL_RE.sub("***@", text)


def validate_candidate_branch(branch: object) -> str:
    """Validate that *branch* is an Orch-owned candidate branch, failing closed.

    Only branches shaped like ``orch/<run_id>/a<n>`` are accepted, and only
    when the value is also a syntactically safe single Git ref.  This happens
    *before* any refspec is constructed, so a malformed or unexpected ref can
    never reach ``git push``.
    """
    if not isinstance(branch, str):
        raise CandidatePublicationError(
            f"Candidate branch must be a string, got {type(branch).__name__}"
        )
    value = branch
    if not value or not _CANDIDATE_BRANCH_RE.match(value):
        raise CandidatePublicationError(
            f"Refusing to publish: '{value[:64]}' is not a SaberOps candidate "
            "branch of the form 'orch/<run_id>/a<n>'"
        )
    if value.startswith("-") or value.endswith((".", ".lock", "/")) or "//" in value:
        raise CandidatePublicationError(
            f"Refusing to publish: malformed candidate ref '{value[:64]}'"
        )
    if _REF_DANGEROUS_RE.search(value):
        raise CandidatePublicationError(
            f"Refusing to publish: unsafe characters in candidate ref '{value[:64]}'"
        )
    return value


def validate_candidate_sha(sha: object) -> str:
    """Validate that *sha* is a full 40-character hex commit SHA."""
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise CandidatePublicationError(
            "Refusing to publish: candidate SHA must be a full 40-character "
            f"hex commit SHA, got {str(sha)[:64]!r}"
        )
    return sha


# Engine-owned WIP checkpoint refs:
# ``refs/saberops/checkpoints/<job_id>/<n>``.  Anchoring the preemption
# checkpoint under this exact namespace keeps the WIP commit reachable
# after worktree retirement plus ``git gc``.  The ref is engine-owned and
# never a branch: nothing ever checks it out, merges it, or pushes it, and
# it is never deleted before the approved retention window.
CHECKPOINT_REF_PREFIX: Final = "refs/saberops/checkpoints/"

# Job identities admitted into a checkpoint ref name.  The ref is built by
# exact interpolation of a validated job_id and a bounded integer index --
# never by embedding caller-supplied ref text -- so symlink/ref injection
# (``..``, ``@{``, ``:``, whitespace, control characters) cannot smuggle an
# unrelated user ref or branch into the update.
_JOB_ID_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Upper bound for the monotonic per-job checkpoint index.  The preemption
# bound (default 5) makes this unreachable in normal operation; the cap
# exists so a malformed index can never spray unbounded refs.
MAX_CHECKPOINT_INDEX: Final = 64

# Expected-old sentinel for a create-only checkpoint ref transaction: the
# all-zero object id means "this exact ref must not exist yet".  Combined with
# ``git update-ref --no-deref`` it turns anchoring into an atomic
# create-or-nothing compare-and-swap instead of an unconditional overwrite, so
# a ref (or symbolic ref) injected at the allocated name can never be silently
# replaced.
_NULL_OID: Final = "0" * 40


def validate_checkpoint_ref(job_id: object, index: object) -> str:
    """Build the exact engine-owned checkpoint ref for a job, failing closed.

    Only ``refs/saberops/checkpoints/<job_id>/<n>`` with a validated
    job_id and a bounded integer ``n`` is ever produced.  Any other shape
    -- including a caller-supplied full ref, a negative/oversized index,
    or a job_id outside ``[A-Za-z0-9_-]{1,64}`` -- raises instead of
    touching Git.
    """
    if not isinstance(job_id, str) or not _JOB_ID_RE.match(job_id):
        raise CandidatePublicationError(
            "Refusing checkpoint ref: job_id must match "
            f"[A-Za-z0-9_-]{{1,64}}, got {str(job_id)[:64]!r}"
        )
    if isinstance(index, bool) or not isinstance(index, int):
        raise CandidatePublicationError(
            "Refusing checkpoint ref: index must be an int, "
            f"got {str(index)[:64]!r}"
        )
    if not 0 <= index <= MAX_CHECKPOINT_INDEX:
        raise CandidatePublicationError(
            "Refusing checkpoint ref: index out of bounds "
            f"[0, {MAX_CHECKPOINT_INDEX}], got {index!r}"
        )
    ref = f"{CHECKPOINT_REF_PREFIX}{job_id}/{index}"
    if _REF_DANGEROUS_RE.search(ref):
        raise CandidatePublicationError(
            f"Refusing checkpoint ref: unsafe characters in {ref!r}"
        )
    return ref


class WorktreeMetadataLockError(RuntimeError):
    """Repository worktree-metadata serialization could not be established.

    Raised fail-closed when the per-repository worktree-metadata lock cannot
    be acquired: callers must never proceed with an unserialized
    ``git worktree add`` / ``git worktree remove``.  A subclass of
    :class:`RuntimeError` so existing fail-closed handlers keep working.
    """


# Coordination file for repository-global Git worktree metadata mutation.
# It lives in the repository's common Git directory (``<repo>/.git`` for a
# standard repository): invisible to ``git status --porcelain`` (so it never
# dirties the authoritative checkout), keyed by repository identity rather
# than by branch or worktree path, and tied to the repository lifecycle.
# The file itself is never deleted: removing lock files races with live
# lock holders.  Only ``fcntl.flock`` exclusion is used for mutual
# exclusion; the file stays as an empty coordination inode.
_WORKTREE_METADATA_LOCK_FILENAME: Final = "orch-worktree-metadata.lock"


def _worktree_metadata_lock_path(repo: Path) -> Path:
    """Return the coordination-file path serializing this repository's worktree metadata.

    Resolved through ``git rev-parse --git-common-dir`` so every path spelling
    of the same repository (main checkout or linked worktree) maps to one
    authority.  Falls back to ``<repo>/.git`` when the plumbing query fails;
    that fallback only affects where the lock file lives, never whether
    locking happens.
    """
    res = run_process(["git", "rev-parse", "--git-common-dir"], cwd=repo)
    if res.passed and res.stdout.strip():
        common = Path(res.stdout.strip())
        if not common.is_absolute():
            common = repo / common
        return common.resolve() / _WORKTREE_METADATA_LOCK_FILENAME
    return (repo / ".git").resolve() / _WORKTREE_METADATA_LOCK_FILENAME


@contextmanager
def _serialized_worktree_metadata_mutation(repo_path: Path | str) -> Iterator[None]:
    """Serialize one repository-global Git worktree metadata mutation.

    Holds an exclusive ``fcntl.flock`` on the repository's coordination file
    for the duration of exactly one mutating Git invocation
    (``git worktree add`` / ``git worktree remove``).  The lock is:

    - keyed by authoritative repository (common Git dir): mutations against
      repo A serialize with each other; repo B remains independent;
    - cross-process safe: ``flock`` locks are kernel-managed, so a dead
      holder's lock is released automatically -- there is no stale-lock
      takeover, no force-unlock, and no lock-file deletion;
    - thread safe: each acquisition opens its own file description, and
      ``flock`` serializes those even within one process;
    - fail-closed: any acquisition failure raises
      :class:`WorktreeMetadataLockError` before Git is invoked, never a
      silent unserialized fallback.

    Only the mutating Git subprocess runs under the lock.  Read-only checks
    (branch existence, path validation) and the actual replay
    process/check bodies stay outside it, so deterministic parallel
    execution remains genuinely concurrent.
    """
    if fcntl is None:  # pragma: no cover - POSIX-only primitive.
        raise WorktreeMetadataLockError(
            "Cannot serialize worktree metadata mutation: no fcntl flock "
            "primitive on this platform; refusing to proceed unserialized."
        )
    repo = Path(repo_path).resolve()
    lock_path = _worktree_metadata_lock_path(repo)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WorktreeMetadataLockError(
            f"Cannot serialize worktree metadata mutation for repository '{repo}': "
            f"lock directory '{lock_path.parent}' is unusable: {exc}"
        ) from exc
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as exc:
        raise WorktreeMetadataLockError(
            f"Cannot serialize worktree metadata mutation for repository '{repo}': "
            f"lock file '{lock_path}' cannot be opened: {exc}"
        ) from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            raise WorktreeMetadataLockError(
                f"Cannot serialize worktree metadata mutation for repository '{repo}': "
                f"exclusive lock on '{lock_path}' failed: {exc}"
            ) from exc
        try:
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                # Closing the descriptor below releases the kernel lock
                # unconditionally; a failed explicit unlock loses nothing.
                pass
    finally:
        os.close(fd)


class BranchDeletionRefused(RuntimeError):
    """Native ``git branch -d`` refused to delete a local branch.

    A refusal is a safety outcome, never something to bypass: the branch is
    still referenced by a worktree, is not reachable from the approved tip, or
    was not fully merged.  The GC executor reports it and keeps the branch.
    """


@dataclass(frozen=True)
class WorktreeRegistration:
    """One ``git worktree list --porcelain`` entry (read-only registration)."""

    path: str
    head: str | None
    branch: str | None
    detached: bool
    locked: bool
    lock_reason: str | None
    prunable: bool


def parse_worktree_porcelain(text: str) -> tuple[WorktreeRegistration, ...]:
    """Parse ``git worktree list --porcelain`` output deterministically.

    Records are separated by blank lines; keys are ``worktree``, ``HEAD``,
    ``branch``, ``detached``, ``locked [reason]`` and ``prunable [reason]``.
    Unknown keys are ignored.  An entry with no ``worktree`` line is skipped
    rather than guessed at.
    """
    entries: list[WorktreeRegistration] = []
    current: dict[str, str] = {}
    flags: set[str] = set()

    def _flush() -> None:
        path = current.get("worktree")
        if not path:
            return
        branch_ref = current.get("branch")
        entries.append(
            WorktreeRegistration(
                path=path,
                head=current.get("HEAD"),
                branch=branch_ref[len("refs/heads/"):] if branch_ref else None,
                detached="detached" in flags,
                locked="locked" in flags,
                lock_reason=current.get("locked"),
                prunable="prunable" in flags,
            )
        )

    for raw_line in text.splitlines():
        line = raw_line.rstrip("\n")
        if line.strip() == "":
            _flush()
            current = {}
            flags = set()
            continue
        key, _, value = line.partition(" ")
        if key in ("locked", "prunable"):
            flags.add(key)
            if value:
                current[key] = value
            continue
        if value == "":
            flags.add(key)
            continue
        current[key] = value
    _flush()
    return tuple(entries)


class GitManager:
    """Operations for Git repositories and isolated worktrees."""

    @staticmethod
    def is_git_repo(repo_path: Path | str) -> bool:
        """Check if target path is a valid Git repository."""
        path = Path(repo_path).resolve()
        if not path.exists() or not path.is_dir():
            return False
        res = run_process(["git", "rev-parse", "--git-dir"], cwd=path)
        return res.passed

    @staticmethod
    def get_head_commit(repo_path: Path | str) -> str:
        """Get the full SHA of HEAD."""
        res = run_process(["git", "rev-parse", "HEAD"], cwd=repo_path)
        if not res.passed:
            raise RuntimeError(f"Failed to get HEAD commit in {repo_path}: {res.stderr}")
        return res.stdout.strip()

    @staticmethod
    def get_current_branch(repo_path: Path | str) -> str | None:
        """Get current branch name or None if in detached HEAD."""
        res = run_process(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_path)
        if not res.passed:
            return None
        branch = res.stdout.strip()
        return branch if branch and branch != "HEAD" else None

    @staticmethod
    def is_clean(repo_path: Path | str) -> bool:
        """Return True if working tree and index have no modified/untracked files."""
        res = run_process(["git", "status", "--porcelain"], cwd=repo_path)
        return res.passed and len(res.stdout.strip()) == 0

    @staticmethod
    def unclean_entries(
        repo_path: Path | str, *, limit: int = 10
    ) -> tuple[tuple[str, ...], int] | None:
        """The first ``limit`` dirty entries and the total count, or ``None``.

        ``None`` means the status could not be read at all (not a Git
        repository, or ``git`` failed), which is different from a clean tree
        (``((), 0)``).  Only the display is bounded; no entry is ever dropped
        from the count.
        """
        res = run_process(["git", "status", "--porcelain"], cwd=repo_path)
        if not res.passed:
            return None
        lines = [line.rstrip() for line in res.stdout.splitlines() if line.strip()]
        return tuple(lines[:limit]), len(lines)

    @staticmethod
    def get_default_worktree_base(repo_path: Path | str) -> Path:
        """Compute the default root directory for isolated worktrees.

        The namespace segment carries the canonical project ID, not just the
        repository basename, so two same-named checkouts can never share a
        worktree root even when a common worktree base is configured.
        """
        resolved = Path(repo_path).resolve()
        try:
            namespace = compute_project_identity(resolved).namespace
        except ProjectIdentityError:
            namespace = resolved.name
        return resolved.parent / ".orch-worktrees" / namespace

    @staticmethod
    def create_worktree(
        repo_path: Path | str,
        branch_name: str,
        worktree_path: Path | str,
        start_point: str | None = None,
    ) -> Path:
        """Create an isolated worktree checked out to a new branch."""
        repo = Path(repo_path).resolve()
        wt = Path(worktree_path).resolve()

        if wt.exists():
            raise FileExistsError(f"Target worktree path already exists: {wt}")

        # Check if branch exists - FAIL CLOSED rather than force-deleting
        branch_check = run_process(["git", "rev-parse", "--verify", branch_name], cwd=repo)
        if branch_check.passed:
            raise FileExistsError(f"Branch already exists in repository: {branch_name}")

        wt.parent.mkdir(parents=True, exist_ok=True)

        base_ref = start_point or "HEAD"
        args = ["git", "worktree", "add", "-b", branch_name, str(wt), base_ref]
        # Mutates repository-global worktree metadata under
        # ``<repo>/.git/worktrees/`` shared with every concurrent workspace
        # on this repository: serialize against sibling mutations.  The
        # read-only checks above stay outside the lock.
        with _serialized_worktree_metadata_mutation(repo):
            res = run_process(args, cwd=repo)
        if not res.passed:
            raise RuntimeError(f"Failed to create git worktree at {wt}: {res.stderr}")

        return wt

    @staticmethod
    def create_detached_worktree(
        repo_path: Path | str,
        worktree_path: Path | str,
        start_point: str,
    ) -> Path:
        """Create a scratch worktree checked out detached at ``start_point``.

        Used for read-only work (advisor calls) that must never create a
        branch or move any ref.  The same repository-global worktree metadata
        lock as :meth:`create_worktree` serializes the mutation.
        """
        repo = Path(repo_path).resolve()
        wt = Path(worktree_path).resolve()
        if wt.exists():
            raise FileExistsError(f"Target worktree path already exists: {wt}")
        wt.parent.mkdir(parents=True, exist_ok=True)
        args = ["git", "worktree", "add", "--detach", str(wt), start_point]
        with _serialized_worktree_metadata_mutation(repo):
            res = run_process(args, cwd=repo)
        if not res.passed:
            raise RuntimeError(f"Failed to create detached worktree at {wt}: {res.stderr}")
        return wt

    @staticmethod
    def remove_worktree(
        repo_path: Path | str,
        worktree_path: Path | str,
        force: bool = True,
        worktree_base: Path | str | None = None,
    ) -> None:
        """Safely remove a single worktree verified to be within orchestrator worktree root.

        Uses ``git worktree remove --force`` to remove the exact worktree.
        Does NOT run ``git worktree prune`` because that repository-global
        operation can destroy linked-worktree metadata belonging to other
        concurrently active workspaces whose ``.git`` pointer may be
        temporarily quarantined.
        """
        repo = Path(repo_path).resolve()
        wt = Path(worktree_path).resolve()

        base = (
            Path(worktree_base).resolve()
            if worktree_base is not None
            else GitManager.get_default_worktree_base(repo).resolve()
        )
        try:
            is_subpath = wt.is_relative_to(base) and wt != base
        except (ValueError, AttributeError):
            is_subpath = False

        if not is_subpath:
            raise RuntimeError(
                f"Refusing to delete unverified worktree path outside worktree base: {wt}"
            )

        if not wt.exists():
            return

        cmd = ["git", "worktree", "remove"]
        if force:
            cmd.append("--force")
        cmd.append(str(wt))

        # Mutates the same shared ``<repo>/.git/worktrees/`` metadata as
        # creation: serialize against sibling mutations.  No ``git worktree
        # prune`` is performed here -- that repository-global operation can
        # destroy linked-worktree metadata belonging to concurrently active
        # workspaces.
        with _serialized_worktree_metadata_mutation(repo):
            res = run_process(cmd, cwd=repo)
        if not res.passed:
            raise RuntimeError(
                f"Git refused to remove worktree '{wt}' (exit code {res.exit_code}). "
                f"Worktree preserved for inspection. stderr: {res.stderr.strip()}"
            )

    @staticmethod
    def get_changed_paths(worktree_path: Path | str) -> list[str]:
        """Return list of modified or untracked file paths in the worktree."""
        res = run_process(["git", "status", "--porcelain=v1"], cwd=worktree_path)
        if not res.passed:
            return []
        paths: list[str] = []
        for raw_line in res.stdout.splitlines():
            if not raw_line or len(raw_line) < 4:
                continue
            path_part = raw_line[3:]
            if " -> " in path_part:
                path = path_part.split(" -> ")[-1]
            else:
                path = path_part
            path = path.strip()
            if path.startswith('"') and path.endswith('"'):
                path = path[1:-1]
            if path:
                paths.append(path)
        return paths

    @staticmethod
    def commit_changes(
        worktree_path: Path | str,
        message: str,
        author_name: str = "Orchestrator MVP",
        author_email: str = "orch@localhost",
    ) -> str | None:
        """Stage all changes and commit in the worktree if dirty. Returns new HEAD SHA."""
        wt = Path(worktree_path).resolve()

        changed = GitManager.get_changed_paths(wt)
        if not changed:
            head_res = run_process(["git", "rev-parse", "HEAD"], cwd=wt)
            return head_res.stdout.strip() if head_res.passed else None

        add_res = run_process(["git", "add", "-A"], cwd=wt)
        if not add_res.passed:
            raise RuntimeError(f"Failed to git add in worktree: {add_res.stderr}")

        env = {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        }

        commit_res = run_process(["git", "commit", "-m", message], cwd=wt, env=env)
        if not commit_res.passed and "nothing to commit" not in commit_res.stdout:
            raise RuntimeError(f"Failed to commit in worktree: {commit_res.stderr}")

        head_res = run_process(["git", "rev-parse", "HEAD"], cwd=wt)
        return head_res.stdout.strip() if head_res.passed else None

    @staticmethod
    def create_checkpoint_commit(
        worktree_path: Path | str,
        message: str,
        author_name: str = "Orchestrator MVP",
        author_email: str = "orch@localhost",
    ) -> str | None:
        """Stage all changes and create a durable checkpoint commit in the worktree.

        Returns new commit SHA, or None if there are no workspace changes to checkpoint.
        """
        wt = Path(worktree_path).resolve()
        changed = GitManager.get_changed_paths(wt)
        if not changed:
            return None

        add_res = run_process(["git", "add", "-A"], cwd=wt)
        if not add_res.passed:
            raise RuntimeError(f"Failed to git add in worktree for checkpoint: {add_res.stderr}")

        env = {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        }

        commit_res = run_process(["git", "commit", "-m", message], cwd=wt, env=env)
        if not commit_res.passed and "nothing to commit" not in commit_res.stdout:
            err = commit_res.stderr
            raise RuntimeError(f"Failed to create checkpoint commit in worktree: {err}")

        head_res = run_process(["git", "rev-parse", "HEAD"], cwd=wt)
        return head_res.stdout.strip() if head_res.passed else None

    @staticmethod
    def get_diff(worktree_path: Path | str, base_commit: str | None = None) -> str:
        """Get git diff against a base commit or previous commit."""
        cmd = ["git", "diff"]
        if base_commit:
            cmd.append(base_commit)
        res = run_process(cmd, cwd=worktree_path)
        return res.stdout if res.passed else ""

    @staticmethod
    def has_diff_against_base(repo_or_wt_path: Path | str, base_commit: str) -> bool:
        """Check if HEAD or working tree has any changes compared to base_commit."""
        path = Path(repo_or_wt_path).resolve()
        # Check committed diff
        res_commit = run_process(["git", "diff", "--quiet", base_commit, "HEAD"], cwd=path)
        if res_commit.exit_code != 0:
            return True
        # Check uncommitted diff
        res_uncommitted = run_process(["git", "status", "--porcelain"], cwd=path)
        if res_uncommitted.passed and res_uncommitted.stdout.strip():
            return True
        return False

    @staticmethod
    def is_ancestor(repo_or_wt_path: Path | str, ancestor_sha: str, descendant_sha: str) -> bool:
        """Check if ancestor_sha is an ancestor of descendant_sha."""
        path = Path(repo_or_wt_path).resolve()
        res = run_process(
            ["git", "merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
            cwd=path,
        )
        return res.exit_code == 0

    @staticmethod
    def get_changed_paths_between(
        repo_or_wt_path: Path | str, base_sha: str, target_sha: str
    ) -> list[str]:
        """Get list of changed file paths between two commit SHAs."""
        path = Path(repo_or_wt_path).resolve()
        res = run_process(["git", "diff", "--name-only", base_sha, target_sha], cwd=path)
        if not res.passed or not res.stdout.strip():
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]

    @staticmethod
    def get_ref_commit(repo_path: Path | str, ref: str) -> str | None:
        """Get the commit SHA that a ref points to, or None if invalid."""
        res = run_process(["git", "rev-parse", "--verify", ref], cwd=repo_path)
        return res.stdout.strip() if res.passed else None

    @staticmethod
    def commit_message(repo_path: Path | str, rev: str) -> str:
        """Return the raw commit message of ``rev`` (raises for an unknown revision)."""
        res = run_process(["git", "log", "-1", "--format=%B", rev, "--"], cwd=repo_path)
        if not res.passed:
            raise RuntimeError(
                f"Cannot read commit {rev!r} in {repo_path}: {res.stderr.strip()[:500]}"
            )
        return res.stdout

    @staticmethod
    def blame_commit(repo_path: Path | str, path: str, line: int) -> str:
        """Return the commit SHA that last touched ``path`` at 1-based ``line``."""
        if line < 1:
            raise ValueError(f"line must be 1 or greater, got {line}")
        res = run_process(
            ["git", "blame", "--porcelain", "-L", f"{line},{line}", "--", path],
            cwd=repo_path,
        )
        first = res.stdout.splitlines()[0].split() if res.passed and res.stdout else []
        if not first or len(first[0]) < 7:
            raise RuntimeError(
                f"Cannot blame {path}:{line} in {repo_path}: {res.stderr.strip()[:500]}"
            )
        return first[0]

    @staticmethod
    def add_note(repo_path: Path | str, rev: str, message: str, *, ref: str) -> None:
        """Write one note onto ``rev`` under ``ref`` (idempotent, replaces an old note).

        The note is a commit on the notes ref, so it never changes ``rev`` itself.
        An explicit author identity keeps it independent of the host's Git config.
        """
        env = {
            "GIT_AUTHOR_NAME": "SaberOps",
            "GIT_AUTHOR_EMAIL": "saberops@localhost",
            "GIT_COMMITTER_NAME": "SaberOps",
            "GIT_COMMITTER_EMAIL": "saberops@localhost",
        }
        res = run_process(
            ["git", "notes", "--ref", ref, "add", "-f", "-m", message, rev],
            cwd=Path(repo_path).resolve(),
            env=env,
        )
        if not res.passed:
            raise RuntimeError(
                f"Failed to write note {ref} on {rev}: "
                f"{redact_remote_secrets(res.stderr).strip()[:500]}"
            )

    @staticmethod
    def show_note(repo_path: Path | str, rev: str, *, ref: str) -> str | None:
        """Return the note text on ``rev`` under ``ref``, or None when there is none."""
        res = run_process(["git", "notes", "--ref", ref, "show", rev], cwd=repo_path)
        return res.stdout if res.passed and res.stdout.strip() else None

    @staticmethod
    def compare_and_swap_ref(
        repo_path: Path | str,
        ref: str,
        *,
        expected_old_sha: str,
        new_target_sha: str,
    ) -> str:
        """Atomically update one safe ref only when it still equals ``expected_old_sha``."""
        if not isinstance(ref, str) or (
            ref != "HEAD" and not ref.startswith("refs/heads/")
        ):
            raise ValueError(f"Refusing compare-and-swap on unsafe ref {ref!r}")
        if _REF_DANGEROUS_RE.search(ref):
            raise ValueError(f"Refusing compare-and-swap on unsafe ref {ref!r}")
        expected = validate_candidate_sha(expected_old_sha)
        target = validate_candidate_sha(new_target_sha)
        result = run_process(
            ["git", "update-ref", ref, target, expected],
            cwd=Path(repo_path).resolve(),
        )
        if not result.passed:
            raise GitRefRaceError(
                f"ref '{ref}' changed before compare-and-swap: "
                f"{redact_remote_secrets(result.stderr).strip()[:500]}"
            )
        return target

    @staticmethod
    def _checkpoint_ref_state(repo: Path, ref: str) -> tuple[str, str | None]:
        """Classify *ref* WITHOUT ever dereferencing a symbolic ref.

        Returns ``("absent", None)`` when the exact ref does not exist,
        ``("symbolic", <referent>)`` when it is a symbolic ref (including a
        dangling one), and ``("direct", <commit-sha>)`` when it is a direct ref
        that resolves to a commit object.

        ``git symbolic-ref`` is consulted first on purpose: ``for-each-ref``
        reports a symbolic ref's *dereferenced* object name (and omits a
        dangling one entirely), and ``rev-parse`` follows the symlink.  Either
        would let an injected ref laundering a user branch masquerade as an
        engine checkpoint anchor, so classification must never follow it.
        """
        symbolic = run_process(["git", "symbolic-ref", "--quiet", ref], cwd=repo)
        if symbolic.exit_code == 0:
            return ("symbolic", symbolic.stdout.strip() or None)
        if symbolic.exit_code != 1:
            raise CandidatePublicationError(
                f"Refusing checkpoint: cannot classify ref '{ref}': "
                f"{redact_remote_secrets(symbolic.stderr).strip()[:500]}"
            )
        resolved = run_process(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=repo,
        )
        if resolved.passed and resolved.stdout.strip():
            return ("direct", resolved.stdout.strip())
        return ("absent", None)

    @staticmethod
    def anchor_checkpoint_ref(
        repo_path: Path | str, job_id: str, index: int, sha: str
    ) -> str:
        """Anchor a verified checkpoint SHA under the engine-owned ref, safely.

        Writes exactly ``refs/saberops/checkpoints/<job_id>/<n>`` (see
        :func:`validate_checkpoint_ref`) as a *direct* ref using an atomic
        create-only compare-and-swap::

            git update-ref --no-deref <ref> <sha> <all-zero-oid>

        which Git accepts only when the exact ref name does not already exist.
        This replaces the previous unconditional ``git update-ref <ref> <sha>``,
        under which an injected ref at the allocated name was silently
        overwritten and a symbolic ref was transparently followed into an
        unrelated user branch.

        Properties, all fail-closed and with no partial mutation:

        - the target must be a commit object resolving to the exact ``sha``;
        - a symbolic ref at the name is refused (never dereferenced, never
          rewritten), including a dangling one;
        - a pre-existing *direct* ref at the name with a different SHA is
          refused and left untouched;
        - a pre-existing *direct* ref with the identical SHA is reused
          idempotently -- reuse is never permission to overwrite;
        - a concurrent create between classification and the update loses the
          compare-and-swap and raises;
        - the anchor is re-read (direct kind, exact SHA) before being reported
          durable.

        Raises:
            CandidatePublicationError: malformed job/index/SHA, a missing or
                non-commit target, or a symbolic / otherwise non-direct ref.
            GitRefRaceError: the create-only compare-and-swap lost a race with
                a concurrent writer that installed or changed the ref.
        """
        ref = validate_checkpoint_ref(job_id, index)
        target = validate_candidate_sha(sha)
        repo = Path(repo_path).resolve()

        exists = run_process(
            ["git", "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}"],
            cwd=repo,
        )
        if not exists.passed or exists.stdout.strip() != target:
            raise CandidatePublicationError(
                f"Refusing checkpoint: target {target[:8]} does not resolve to "
                "that exact commit object"
            )

        kind, current = GitManager._checkpoint_ref_state(repo, ref)
        if kind == "symbolic":
            raise CandidatePublicationError(
                f"Refusing checkpoint: '{ref}' is a symbolic ref to "
                f"{str(current)[:64]!r}; engine checkpoint refs must be direct"
            )
        if kind == "direct":
            if current == target:
                return ref
            raise GitRefRaceError(
                f"Refusing checkpoint: '{ref}' already anchors "
                f"{str(current)[:8]}, not {target[:8]}; refusing to overwrite"
            )

        created = run_process(
            ["git", "update-ref", "--no-deref", ref, target, _NULL_OID], cwd=repo
        )
        if not created.passed:
            raise GitRefRaceError(
                f"Refusing checkpoint: create-only update of '{ref}' failed: "
                f"{redact_remote_secrets(created.stderr).strip()[:500]}"
            )
        kind, current = GitManager._checkpoint_ref_state(repo, ref)
        if kind != "direct" or current != target:
            raise CandidatePublicationError(
                f"Refusing checkpoint: ref '{ref}' did not settle as a durable "
                f"direct anchor (kind={kind!r}, value={str(current)[:64]!r})"
            )
        return ref

    @staticmethod
    def read_checkpoint_ref(
        repo_path: Path | str, job_id: str, index: int
    ) -> str | None:
        """Read one engine-owned direct checkpoint ref, or None when absent.

        A symbolic ref at the name is never dereferenced: an injected symlink
        must never be reported as a verified checkpoint anchor, so it fails
        closed with :class:`CandidatePublicationError` rather than returning
        the referent branch's commit.
        """
        ref = validate_checkpoint_ref(job_id, index)
        kind, value = GitManager._checkpoint_ref_state(Path(repo_path).resolve(), ref)
        if kind == "symbolic":
            raise CandidatePublicationError(
                f"Refusing checkpoint read: '{ref}' is a symbolic ref to "
                f"{str(value)[:64]!r}, not a direct anchor"
            )
        return value if kind == "direct" else None

    @staticmethod
    def list_checkpoint_refs(repo_path: Path | str, job_id: str) -> dict[int, str]:
        """List ``{index: sha}`` for every direct checkpoint ref owned by *job_id*.

        The listing is fail-closed: any symbolic ref inside the job's checkpoint
        namespace raises instead of being dereferenced into a plausible-looking
        anchor, so a symlink injection can never be reused -- or reported -- as
        a durable direct checkpoint ref.
        """
        if not isinstance(job_id, str) or not _JOB_ID_RE.match(job_id):
            raise CandidatePublicationError(
                "Refusing checkpoint listing: job_id must match "
                f"[A-Za-z0-9_-]{{1,64}}, got {str(job_id)[:64]!r}"
            )
        repo = Path(repo_path).resolve()
        pattern = f"{CHECKPOINT_REF_PREFIX}{job_id}/"
        result = run_process(
            [
                "git",
                "for-each-ref",
                "--format=%(refname) %(objectname) %(symref)",
                pattern,
            ],
            cwd=repo,
        )
        if not result.passed:
            raise CandidatePublicationError(
                "Checkpoint listing failed: "
                f"{redact_remote_secrets(result.stderr).strip()[:500]}"
            )
        out: dict[int, str] = {}
        for line in result.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) < 2 or not parts[0].startswith(pattern):
                continue
            refname, sha = parts[0], parts[1]
            if len(parts) >= 3:
                raise CandidatePublicationError(
                    f"Refusing checkpoint listing: '{refname}' is a symbolic ref "
                    f"to '{parts[2]}'; engine checkpoint refs must be direct"
                )
            try:
                index = int(refname[len(pattern):])
            except ValueError:
                continue
            if 0 <= index <= MAX_CHECKPOINT_INDEX and re.fullmatch(
                r"[0-9a-f]{40}", sha
            ):
                out[index] = sha
        return out

    @staticmethod
    def list_worktrees(repo_path: Path | str) -> tuple[WorktreeRegistration, ...]:
        """Enumerate every registered worktree of the repository (read-only)."""
        repo = Path(repo_path).resolve()
        res = run_process(["git", "worktree", "list", "--porcelain"], cwd=repo)
        if not res.passed:
            raise RuntimeError(
                f"Failed to list git worktrees in {repo}: "
                f"{redact_remote_secrets(res.stderr).strip()[:500]}"
            )
        return parse_worktree_porcelain(res.stdout)

    @staticmethod
    def list_local_branches(repo_path: Path | str) -> dict[str, str]:
        """Return ``{branch_name: sha}`` for every local branch (read-only)."""
        repo = Path(repo_path).resolve()
        res = run_process(
            [
                "git",
                "for-each-ref",
                "--format=%(refname:short) %(objectname)",
                "refs/heads/",
            ],
            cwd=repo,
        )
        if not res.passed:
            raise RuntimeError(
                f"Failed to list local branches in {repo}: "
                f"{redact_remote_secrets(res.stderr).strip()[:500]}"
            )
        out: dict[str, str] = {}
        for line in res.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) != 2:
                continue
            name, sha = parts
            if name and len(sha) == 40:
                out[name] = sha
        return out

    @staticmethod
    def branch_tip(repo_path: Path | str, branch: str) -> str | None:
        """Return the commit SHA a local branch points at, or None if absent."""
        repo = Path(repo_path).resolve()
        res = run_process(
            ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo
        )
        return res.stdout.strip() if res.passed and res.stdout.strip() else None

    @staticmethod
    def validate_local_branch_name(branch: object) -> str:
        """Validate a local branch name with Git's own rules, failing closed."""
        if not isinstance(branch, str) or not branch:
            raise BranchDeletionRefused(f"invalid branch name: {str(branch)[:64]!r}")
        if _REF_DANGEROUS_RE.search(branch) or branch.startswith("-"):
            raise BranchDeletionRefused(f"unsafe branch name: {branch[:64]!r}")
        return branch

    @staticmethod
    def delete_branch(repo_path: Path | str, branch: str, *, force: bool = False) -> None:
        """Delete one local branch with native Git, refusing unless fully merged.

        Defaults to ``git branch -d`` (no force): Git itself refuses a branch
        that is not merged and a branch checked out in any worktree, and that
        refusal is propagated unchanged.  ``force=True`` uses ``git branch -D``
        and is only ever passed from a call path that has already independently
        proven the exact approved reachability.  No remote branch or history
        rewrite is involved.
        """
        name = GitManager.validate_local_branch_name(branch)
        repo = Path(repo_path).resolve()
        flag = "-D" if force else "-d"
        with _serialized_worktree_metadata_mutation(repo):
            res = run_process(["git", "branch", flag, name], cwd=repo)
        if not res.passed:
            raise BranchDeletionRefused(
                f"Git refused to delete local branch '{name}' (exit {res.exit_code}): "
                f"{redact_remote_secrets(res.stderr).strip()[:500]}"
            )

    @staticmethod
    def delete_checkpoint_ref(
        repo_path: Path | str, ref: str, *, expected_sha: str | None = None
    ) -> None:
        """Delete one engine-owned direct checkpoint ref, optionally CAS-checked.

        Refuses a symbolic or otherwise non-direct ref so deletion can never
        remove a user branch masquerading inside the checkpoint namespace.  When
        ``expected_sha`` is supplied the ref is deleted with
        ``git update-ref -d <ref> <old>``, which succeeds only if the ref still
        points at that exact commit -- so a ref moved between preview and apply
        is refused rather than silently deleted.
        """
        if not ref.startswith(CHECKPOINT_REF_PREFIX) or _REF_DANGEROUS_RE.search(ref):
            raise CandidatePublicationError(f"Refusing to delete unsafe checkpoint ref {ref!r}")
        repo = Path(repo_path).resolve()
        kind, value = GitManager._checkpoint_ref_state(repo, ref)
        if kind == "symbolic":
            raise CandidatePublicationError(
                f"Refusing to delete symbolic checkpoint ref {ref!r}"
            )
        if kind == "absent":
            return
        if expected_sha is not None and value != expected_sha:
            raise CandidatePublicationError(
                f"Refusing to delete checkpoint ref {ref!r}: expected {expected_sha[:8]}, "
                f"found {str(value)[:8]}"
            )
        cmd = ["git", "update-ref", "-d", ref]
        if expected_sha is not None:
            cmd.append(expected_sha)
        with _serialized_worktree_metadata_mutation(repo):
            res = run_process(cmd, cwd=repo)
        if not res.passed:
            raise CandidatePublicationError(
                f"Refusing/deletion failed for checkpoint ref {ref!r}: "
                f"{redact_remote_secrets(res.stderr).strip()[:500]}"
            )

    @staticmethod
    def commit_exists(repo_path: Path | str, sha: str) -> bool:
        """Return True iff *sha* resolves to an existing commit object."""
        target = validate_candidate_sha(sha)
        res = run_process(
            ["git", "cat-file", "-e", f"{target}^{{commit}}"],
            cwd=Path(repo_path).resolve(),
        )
        return res.passed

    @staticmethod
    def sync_index_worktree(repo_path: Path | str) -> None:
        """Synchronize the index and worktree to HEAD WITHOUT a branch-ref update.

        The AcceptEngine's compare-and-swap has already selected the target
        branch commit with expected-old semantics; this helper performs the
        remaining index/worktree synchronization while never performing
        another ref update, so an external writer that advanced the branch
        inside the post-compare-and-swap window is never overwritten by a
        later unconditional branch-ref move.

        ``git read-tree -u --reset HEAD`` is pure index/worktree plumbing:
        unlike ``git reset --hard`` (which rewrites the current branch ref
        unconditionally), it never mutates any ref.  Tracked files are
        reset to HEAD's tree and index entries that disappear from that
        tree are removed; untracked files are left untouched.
        """
        repo = Path(repo_path).resolve()
        result = run_process(["git", "read-tree", "-u", "--reset", "HEAD"], cwd=repo)
        if not result.passed:
            raise RuntimeError(
                "index/worktree synchronization from HEAD failed: "
                f"{redact_remote_secrets(result.stderr).strip()[:500]}"
            )

    @staticmethod
    def publish_candidate(
        repo_path: Path | str,
        candidate_sha: str,
        candidate_branch: str,
        remote_name: str = "origin",
    ) -> CandidatePublication:
        """Publish an exact candidate SHA as a candidate branch to a remote.

        The smallest governed remote-mutation primitive: a create-only,
        fast-forward-only, non-force push of the exact candidate commit to the
        exact validated Orch candidate branch, followed by an independent
        ``ls-remote`` verification that the remote ref resolves to the exact
        candidate SHA.  Success is never inferred from the push exit code
        alone.

        Semantics:
          - refspec is ``<candidate_sha>:refs/heads/<candidate_branch>``, so
            the result never depends on whatever happens to be checked out;
          - no force flags exist on this code path; a non-fast-forward or
            already-existing divergent remote branch is a FAIL CLOSED error
            and the remote branch is left untouched;
          - no remote branch is ever deleted;
          - only the remote *name* is used in diagnostics; credential-bearing
            URLs are scrubbed from any Git output before it can be raised or
            persisted.

        Raises:
            CandidatePublicationError: on a malformed/unowned ref, a missing
                or unusable remote, a rejected push, or a remote SHA that
                does not match the candidate SHA.
        """
        repo = Path(repo_path).resolve()
        sha = validate_candidate_sha(candidate_sha)
        branch = validate_candidate_branch(candidate_branch)
        remote = remote_name if isinstance(remote_name, str) and remote_name.strip() else "origin"
        remote_branch = f"refs/heads/{branch}"

        # The candidate commit must exist locally before anything is pushed.
        sha_res = run_process(["git", "rev-parse", "--verify", f"{sha}^{{commit}}"], cwd=repo)
        if not sha_res.passed or sha_res.stdout.strip() != sha:
            raise CandidatePublicationError(
                f"Refusing to publish: candidate commit {sha[:8]} does not resolve "
                f"in repository {repo.name}"
            )

        # Local evidence consistency: if the local candidate branch exists it
        # must already point at the candidate commit.
        local_branch_res = run_process(
            ["git", "rev-parse", "--verify", branch], cwd=repo
        )
        if local_branch_res.passed and local_branch_res.stdout.strip() != sha:
            raise CandidatePublicationError(
                f"Refusing to publish: local branch '{branch}' points to "
                f"{local_branch_res.stdout.strip()[:8]}, not candidate {sha[:8]}"
            )

        # Fail clearly when the remote is absent or unusable -- never pretend
        # success.  Only the remote name is echoed, never its URL.
        url_res = run_process(["git", "remote", "get-url", remote], cwd=repo)
        if not url_res.passed:
            raise CandidatePublicationError(
                f"Candidate publication failed: remote '{remote}' does not exist "
                f"in repository {repo.name}"
            )

        # Create-only / fast-forward-only push.  No force flags are passed,
        # and none exist anywhere on this code path: Git itself rejects a
        # non-fast-forward update, which surfaces as a fail-closed error.
        push_res = run_process(
            ["git", "push", remote, f"{sha}:{remote_branch}"], cwd=repo
        )
        if not push_res.passed:
            raise CandidatePublicationError(
                "Candidate publication failed: remote rejected candidate push to "
                f"'{remote_branch}' on '{remote}': "
                f"{redact_remote_secrets(push_res.stderr.strip())[:400] or 'unknown git error'}"
            )

        # Independent verification with an exact ls-remote lookup.
        verify_res = run_process(
            ["git", "ls-remote", remote, remote_branch], cwd=repo
        )
        if not verify_res.passed:
            raise CandidatePublicationError(
                "Candidate publication failed: could not verify remote branch "
                f"'{remote_branch}' on '{remote}': "
                f"{redact_remote_secrets(verify_res.stderr.strip())[:400]}"
            )
        remote_sha = verify_res.stdout.strip().split()[0] if verify_res.stdout.strip() else ""
        if remote_sha != sha:
            raise CandidatePublicationError(
                "Candidate publication failed: remote branch "
                f"'{remote_branch}' on '{remote}' resolves to '{remote_sha[:8] or 'nothing'}', "
                f"not the candidate SHA {sha[:8]}"
            )

        return CandidatePublication(
            remote_name=remote,
            remote_branch=remote_branch,
            candidate_branch=branch,
            candidate_sha=sha,
            verified_remote_sha=remote_sha,
        )
