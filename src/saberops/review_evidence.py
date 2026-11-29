"""Engine-produced evidence for an acceptance-clause review (ADR-0055).

The acceptance protocol requires a reviewer to answer every clause, and a
clause it cannot verify is a FAIL.  A candidate diff alone cannot show the
content of an unchanged implementation file, the output of the gate, or a
repository-wide absence.  Without that evidence honest work was rejected by a
contract that could only see the diff (false negatives).

This module builds the missing, *trusted* material from the candidate tree
itself: the full content of every touched file, the in-repository modules they
import, the recorded gate output, and - for a clause that is repository-wide -
the engine's own ``git grep`` result.  The reviewer receives it as
engine-verified evidence; worker and reviewer prose never enters this text.

It is deliberately small and bounded.  Every read is against the candidate
commit (``HEAD:path`` / ``git grep ... HEAD``), never the mutable working tree,
so the evidence describes exactly the revision under review.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from saberops.caller_evidence import render_caller_evidence
from saberops.gate_scope import (
    GateScopeError,
    check_test_retirement,
    check_write_scope,
    collect_tests_from_sources,
    scan_weakening_directives,
)
from saberops.git import GitManager
from saberops.process import run_process

#: Per-file and whole-block limits: enough for a small touched module and its
#: direct imports, never an unbounded repository dump.
_PER_FILE_CHARS = 12_000
_TOTAL_CHARS = 48_000
_GATE_CHARS = 8_000
_SEARCH_CHARS = 4_000
_MAX_SEARCH_TERMS = 3

_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+(?P<from_module>[A-Za-z_][\w.]*)\s+import"
    r"|import\s+(?P<import_module>[A-Za-z_][\w.]*))",
    re.MULTILINE,
)
_REFERENCE_RE = re.compile(
    r"reference\s+to\s+[`'\"]?(?P<term>[A-Za-z_][\w.]{0,63})", re.IGNORECASE
)
_RENAME_RE = re.compile(
    r"rename\s+[`'\"]?(?P<term>[A-Za-z_][\w.]{0,63})[`'\"]?\s+to\b", re.IGNORECASE
)
_BACKTICK_RE = re.compile(r"`(?P<term>[A-Za-z_][\w.]{0,63})`")
_QUOTED_RE = re.compile(r"[\"'](?P<term>[A-Za-z_][\w.]{0,63})[\"']")
_REPO_WIDE_RE = re.compile(
    r"\b(repository|repo-wide|anywhere|everywhere|all occurrences"
    r"|no reference|no remaining|remaining reference)\b",
    re.IGNORECASE,
)


def _git_show(worktree: Path, path: str) -> str | None:
    result = run_process(["git", "show", f"HEAD:{path}"], cwd=worktree, timeout=10.0)
    if not result.passed or "\x00" in result.stdout:
        return None
    return result.stdout


def _bounded(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars by the engine]"


def _resolve_module(worktree: Path, module: str) -> str | None:
    """Map an imported module to a readable in-repository file path."""
    top = module.split(".", 1)[0]
    if not top or top.startswith("_"):
        return None
    for candidate in (f"{top}.py", f"{top}/__init__.py"):
        if (worktree / candidate).is_file():
            return candidate
    return None


def _imported_modules(worktree: Path, path: str, content: str) -> tuple[str, ...]:
    if not path.endswith(".py"):
        return ()
    found: list[str] = []
    for match in _IMPORT_RE.finditer(content):
        module = match.group("from_module") or match.group("import_module") or ""
        resolved = _resolve_module(worktree, module)
        if resolved is not None and resolved != path and resolved not in found:
            found.append(resolved)
    return tuple(found)


def _repository_wide_terms(task: str, clauses: tuple[str, ...]) -> tuple[str, ...]:
    """Return identifiers a repository-wide clause asks the engine to search.

    Only clauses (and the goal) that explicitly talk about the repository,
    "anywhere"/"everywhere", all occurrences or "no reference ... remains"
    trigger a search; ordinary behaviour clauses do not.
    """
    terms: list[str] = []
    for text in (*clauses, task):
        if not _REPO_WIDE_RE.search(text):
            continue
        for pattern in (_REFERENCE_RE, _RENAME_RE, _BACKTICK_RE, _QUOTED_RE):
            for match in pattern.finditer(text):
                term = match.group("term").strip(".")
                if term and term not in terms:
                    terms.append(term)
    return tuple(terms[:_MAX_SEARCH_TERMS])


def _search_evidence(worktree: Path, term: str) -> str:
    result = run_process(
        ["git", "grep", "-n", "-I", "-i", "-e", term, "HEAD", "--", "."],
        cwd=worktree,
        timeout=10.0,
    )
    command = f"$ git grep -n -I -i -e {term} HEAD -- ."
    if result.exit_code == 1 and not result.stdout.strip():
        return f"{command}\nexit 1 (no matches)"
    if result.passed:
        matches = result.stdout.splitlines()
        body = _bounded("\n".join(matches), _SEARCH_CHARS)
        return f"{command}\nexit 0 ({len(matches)} matching lines)\n{body}"
    return f"{command}\nexit {result.exit_code}\n{_bounded(result.stderr, _SEARCH_CHARS)}"


_CATCH_ALL_RE = re.compile(r"except\s*(?:\(\s*)?(?:BaseException|Exception)\b|except\s*:")
_REMOVED_ASSERT_RE = re.compile(r"^\s*assert\b")
_HUNK_START_RE = re.compile(r"^@@ -(?P<start>\d+)")


def _is_test_path(path: str) -> bool:
    name = PurePosixPath(path).name
    return (
        path.startswith("tests/")
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def _diff_lines(
    worktree: Path, base_commit: str, paths: Sequence[str] = ()
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Added and removed lines per changed path from the candidate diff."""
    command = ["git", "diff", "--unified=0", f"{base_commit}..HEAD"]
    if paths:
        command.extend(["--", *paths])
    result = run_process(command, cwd=worktree, timeout=30.0)
    if not result.passed:
        return {}, {}
    added: dict[str, list[str]] = {}
    removed: dict[str, list[str]] = {}
    current = ""
    for line in result.stdout.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else ""
            continue
        if not current:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added.setdefault(current, []).append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            removed.setdefault(current, []).append(line[1:])
    return added, removed


def _removed_line_numbers(
    worktree: Path, base_commit: str, paths: Sequence[str] = ()
) -> dict[str, list[tuple[int, str]]]:
    """Removed lines per path with their old-side line number."""
    command = ["git", "diff", "--unified=0", f"{base_commit}..HEAD"]
    if paths:
        command.extend(["--", *paths])
    result = run_process(command, cwd=worktree, timeout=30.0)
    if not result.passed:
        return {}
    removed: dict[str, list[tuple[int, str]]] = {}
    current = ""
    old_line = 0
    for line in result.stdout.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else ""
            continue
        if line.startswith("@@"):
            match = _HUNK_START_RE.match(line)
            old_line = int(match.group("start")) if match else 0
            continue
        if not current:
            continue
        if line.startswith("-") and not line.startswith("---"):
            removed.setdefault(current, []).append((old_line, line[1:]))
            old_line += 1
    return removed


def _test_spans(source: str, path: str) -> dict[str, tuple[int, int]]:
    """Old-side line span of every collected test node in one source."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    spans: dict[str, tuple[int, int]] = {}
    for node in tree.body:
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and node.name.startswith("test_"):
            spans[f"{path}::{node.name}"] = (node.lineno, node.end_lineno or node.lineno)
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and child.name.startswith("test_"):
                    spans[f"{path}::{node.name}::{child.name}"] = (
                        child.lineno,
                        child.end_lineno or child.lineno,
                    )
    return spans


def _added_test_list(
    added_tests: Sequence[str], base_sources: dict[str, str]
) -> str:
    listed: list[str] = []
    for node in added_tests:
        path = node.split("::", 1)[0]
        if path not in base_sources:
            listed.append(f"{node} (new test file {path})")
        else:
            listed.append(node)
    return ", ".join(listed)


def _source_at(worktree: Path, revision: str, path: str) -> str | None:
    result = run_process(
        ["git", "show", f"{revision}:{path}"], cwd=worktree, timeout=10.0
    )
    return result.stdout if result.passed else None


def _matching_lines(
    lines_by_path: dict[str, list[str]],
    pattern: re.Pattern[str],
    paths: Sequence[str] = (),
) -> list[str]:
    wanted = set(paths)
    matches: list[str] = []
    for path, lines in lines_by_path.items():
        if wanted and path not in wanted:
            continue
        for line in lines:
            if pattern.search(line):
                matches.append(f"{path}: {line.strip()}")
    return matches


def _directive_evidence(lines: list[str]) -> str:
    return "; ".join(lines[:20])


def _scope_evidence(
    changed: tuple[str, ...], touches: Sequence[str], must_not_touch: Sequence[str]
) -> str:
    if not touches and not must_not_touch:
        return (
            "Write scope: the lane declared no write scope (empty owns or a "
            "legacy plan); no write-scope evidence."
        )
    try:
        scope = check_write_scope(changed, touches, must_not_touch)
    except GateScopeError as exc:
        return f"Write scope: the declaration is unreadable ({exc}); no verdict."
    if scope.allowed:
        return (
            "Write scope: every changed path is inside the lane's declared "
            "area and outside its must-not-touch paths."
        )
    return (
        "Write scope: changed paths outside the lane's declared area "
        f"(evidence only; the reviewer decides): {scope.reason}"
    )


def _retirement_evidence(
    worktree: Path, base_commit: str, changed: tuple[str, ...]
) -> str:
    test_paths = tuple(path for path in changed if _is_test_path(path))
    if not test_paths:
        return "Test retirement: no test file changed."
    base_sources: dict[str, str] = {}
    head_sources: dict[str, str] = {}
    for path in test_paths:
        before = _source_at(worktree, base_commit, path)
        after = _source_at(worktree, "HEAD", path)
        if before is not None:
            base_sources[path] = before
        if after is not None:
            head_sources[path] = after
    try:
        retirement = check_test_retirement(base_sources, head_sources)
    except GateScopeError as exc:
        return f"Test retirement: could not parse a changed test file ({exc})."
    parts = ["Test retirement (evidence only; ordinary fixes edit tests):"]
    weakened = retirement.rewritten
    extended: tuple[str, ...] = ()
    if retirement.rewritten:
        removed_lines = _removed_line_numbers(worktree, base_commit, test_paths)
        weakening: set[str] = set()
        for path, source in base_sources.items():
            spans = _test_spans(source, path)
            for node in retirement.rewritten:
                span = spans.get(node)
                if span is None:
                    continue
                start, end = span
                if any(
                    start <= line_no <= end and _REMOVED_ASSERT_RE.search(text)
                    for line_no, text in removed_lines.get(path, [])
                ):
                    weakening.add(node)
        weakened = tuple(node for node in retirement.rewritten if node in weakening)
        extended = tuple(node for node in retirement.rewritten if node not in weakening)
    if retirement.removed:
        parts.append(f"- deleted tests: {', '.join(retirement.removed)}")
    if weakened:
        parts.append(
            "- rewritten test bodies (possible weakening): "
            + ", ".join(weakened)
        )
    if extended:
        parts.append(
            "- extended test bodies (no assert line removed): " + ", ".join(extended)
        )
    added_tests = tuple(
        sorted(
            set(collect_tests_from_sources(head_sources))
            - set(collect_tests_from_sources(base_sources))
        )
    )
    if added_tests:
        parts.append(
            "- added tests (each must name its closest existing test and why it "
            "cannot be extended, in the worker report): "
            + _added_test_list(added_tests, base_sources)
        )
    if not retirement.removed and not retirement.rewritten:
        parts.append("- no test was deleted or rewritten")
    added, _removed = _diff_lines(worktree, base_commit, test_paths)
    directives = scan_weakening_directives(added)
    skips = [item.as_text() for item in directives if item.kind == "skip"]
    if skips:
        parts.append("- new skip/xfail markers: " + _directive_evidence(skips))
    return "\n".join(parts)


def _diff_scan_evidence(
    worktree: Path, base_commit: str, changed: tuple[str, ...]
) -> str:
    added, removed = _diff_lines(worktree, base_commit)
    directives = scan_weakening_directives(added)
    suppressions = [
        item.as_text() for item in directives if item.kind != "skip"
    ]
    catch_alls = _matching_lines(added, _CATCH_ALL_RE)
    deleted_assertions = _matching_lines(removed, _REMOVED_ASSERT_RE)
    parts = ["Added-line scan (evidence only; the reviewer decides):"]
    parts.append(
        "- new suppression comments: "
        + (_directive_evidence(suppressions) if suppressions else "none")
    )
    parts.append(
        "- new catch-all exception handlers: "
        + (_directive_evidence(catch_alls) if catch_alls else "none")
    )
    parts.append(
        f"- deleted assertions: {len(deleted_assertions)}"
        + ("; " + _directive_evidence(deleted_assertions) if deleted_assertions else "")
    )
    if any(path.startswith(("src/", "scripts/")) and path.endswith(".py") for path in changed):
        parts.append(render_caller_evidence(worktree, base_commit))
    return "\n".join(parts)


def build_review_evidence(
    *,
    worktree: Path,
    base_commit: str,
    task: str,
    clauses: tuple[str, ...],
    gate_command: str | None = None,
    gate_exit_code: int | None = None,
    gate_stdout: str = "",
    gate_stderr: str = "",
    touches: Sequence[str] = (),
    must_not_touch: Sequence[str] = (),
) -> str:
    """Render the engine-verified evidence block for one review prompt.

    Returns an empty string only when there is nothing to describe at all.
    A candidate with an empty diff still yields a block that says so, because
    "the engine saw no changed file" is itself evidence.
    """
    changed = tuple(
        GitManager.get_changed_paths_between(worktree, base_commit, "HEAD")
    )
    sections: list[str] = []
    total = 0

    file_blocks: list[str] = []
    included: set[str] = set()
    pending = list(changed)
    index = 0
    while index < len(pending) and total < _TOTAL_CHARS:
        path = pending[index]
        index += 1
        if path in included:
            continue
        included.add(path)
        content = _git_show(worktree, path)
        if content is None:
            file_blocks.append(f"--- {path} (binary or unreadable; content not shown) ---")
            continue
        for module in _imported_modules(worktree, path, content):
            if module not in included and module not in pending:
                pending.append(module)
        body = _bounded(content, _PER_FILE_CHARS)
        block = f"--- {path} (candidate HEAD content) ---\n{body}"
        if total + len(block) > _TOTAL_CHARS:
            file_blocks.append("... [further files omitted: evidence size limit]")
            break
        total += len(block)
        file_blocks.append(block)

    if changed:
        sections.append(
            "Changed files and imported modules at the candidate commit:\n"
            + ("\n\n".join(file_blocks) if file_blocks else "(no file content read)")
        )
    else:
        sections.append(
            "Changed files at the candidate commit: none. The candidate diff is "
            "empty; the engine found no file changed between the base commit and "
            "the candidate."
        )

    if changed:
        sections.append(
            _scope_evidence(changed, touches, must_not_touch)
            + "\n\n"
            + _retirement_evidence(worktree, base_commit, changed)
            + "\n\n"
            + _diff_scan_evidence(worktree, base_commit, changed)
        )

    if gate_command:
        exit_text = "not recorded" if gate_exit_code is None else str(gate_exit_code)
        gate_body = _bounded(
            (gate_stdout or "").strip() or "(no stdout recorded)", _GATE_CHARS
        )
        gate_err = (gate_stderr or "").strip()
        if gate_err:
            gate_body += "\n[stderr]\n" + _bounded(gate_err, _GATE_CHARS)
        sections.append(
            "Gate command output (engine-run; exact command below):\n"
            f"$ {gate_command}\nexit {exit_text}\n{gate_body}"
        )

    terms = _repository_wide_terms(task, clauses)
    if terms:
        searches = "\n\n".join(_search_evidence(worktree, term) for term in terms)
        sections.append(
            "Repository-wide search run by the engine against the candidate tree:\n"
            + searches
        )

    header = (
        "Engine-verified evidence (trusted; produced by the engine from the "
        "candidate tree, not by the worker or the reviewer):\n"
        f"Candidate commit: HEAD ({base_commit} is the base)\n"
    )
    return header + "\n\n".join(sections)
