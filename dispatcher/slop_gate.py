"""Zero-token deterministic anti-slop gate and diff hygiene scorecard for Zero Factory."""

from __future__ import annotations

import ast
import fnmatch
import io
import os
import re
import subprocess
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

from .config import _d

EXCLUDED_DIFF_PATHSPECS = (
    ":!*.lock",
    ":!*package-lock.json",
    ":!*pnpm-lock.yaml",
    ":!*yarn.lock",
    ":!*.min.*",
    ":!*.map",
    ":!*.svg",
    ":!dashboard/dist/*",
)

CODE_EXTENSIONS = frozenset(
    {
        ".py",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".mjs",
        ".cjs",
        ".go",
        ".rs",
        ".java",
        ".rb",
        ".sh",
    }
)

DEPENDENCY_FILENAMES = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "Cargo.toml",
        "go.mod",
        "Gemfile",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
    }
)

_RE_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_RE_DEBUG = re.compile(
    r"\b(?:breakpoint\s*\(|pdb\.set_trace\s*\(|import\s+pdb\b|debugger\s*;)"
)
_RE_PLACEHOLDER = re.compile(r"(?:#|//|/\*)\s*(?:TODO|FIXME|XXX|HACK)\b")
_RE_TEST_SKIP = re.compile(
    r"^\s*(?:@pytest\.mark\.skip\b|@unittest\.skip\b|(?:it|test|describe)\.skip\s*\(|x(?:it|test|describe)\s*\()"
)
_RE_SUPPRESSOR = re.compile(
    r"#\s*noqa\b|#\s*type:\s*ignore\b|@ts-(?:ignore|expect-error)\b|eslint-disable\b"
)
_RE_INLINE_EMPTY_EXCEPT = re.compile(r"\bexcept\b[^:]*:\s*pass\b")
_RE_EXCEPT_HEADER = re.compile(r"^\s*except\b[^:]*:\s*(?:#.*)?$")
_RE_BARE_PASS = re.compile(r"^\s*pass\s*(?:#.*)?$")

_RE_PY_TEST_DEF = re.compile(r"^(\s*)(?:async\s+)?def\s+(test_[A-Za-z0-9_]*)\s*\(")
_RE_JS_TEST_DEF = re.compile(r"^(\s*)(?:it|test)\s*\(\s*['\"`]")
_RE_JS_BLOCK_BOUNDARY = re.compile(r"^(\s*)(?:it|test|describe)\s*\(")
_RE_ASSERTION = re.compile(
    r"\bassert\b|self\.assert|pytest\.(?:raises|warns|deprecated_call|fail)\b"
    r"|\bexpect\s*\(|\.to(?:Be|Equal|Throw|Have|Match|Contain)\b"
    r"|\.assert_called|\bassert_[A-Za-z0-9_]+\s*\(|\bmock\.assert"
)
_RE_MOCK_USAGE = re.compile(
    r"(?:@patch\b|\b(?:MagicMock|AsyncMock|NonCallableMock"
    r"|patch(?:\.object|\.dict|\.multiple)?|monkeypatch\.setattr|mocker\.patch"
    r"|jest\.fn|jest\.spyOn|vi\.fn|vi\.spyOn|sinon\.(?:stub|mock|spy))\b)"
)
_RE_DNT_HEADER = re.compile(
    r"^\s*(?:#{1,4}\s*|\*\*|[-*]\s*\*\*)[^*\n]*"
    r"(?:do\s+not\s+touch|non-goals|out\s+of\s+scope|negative\s+scope)"
    r"[^*\n]*(?:\*\*)?:?\s*(.*)$",
    re.IGNORECASE,
)
_RE_SECTION_END = re.compile(r"^\s*(?:#{1,4}\s+\S|\*\*[A-Z][^*\n]+?\*\*:?)")
_DNT_FILE_EXTS = tuple(CODE_EXTENSIONS) + (
    ".md",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".css",
    ".html",
    ".sql",
    ".lock",
    ".cfg",
    ".ini",
    ".txt",
)

DEFAULT_WARN_NET_LINES = 400
DEFAULT_WARN_FILES = 12
DEFAULT_MAX_DIFF_LINES = 800
DEFAULT_UNTESTED_PROD_LINE_THRESHOLD = 20


@dataclass
class SlopFinding:
    rule: str
    severity: str  # "error" | "warning"
    file: str
    line: int
    snippet: str
    message: str


@dataclass
class DiffHygieneReport:
    files_changed: list[str] = field(default_factory=list)
    added_lines: int = 0
    deleted_lines: int = 0
    prod_code_lines_added: int = 0
    prod_code_lines_deleted: int = 0
    test_files_changed: list[str] = field(default_factory=list)
    test_lines_added: int = 0
    test_lines_deleted: int = 0
    dependency_files_touched: list[str] = field(default_factory=list)
    errors: list[SlopFinding] = field(default_factory=list)
    warnings: list[SlopFinding] = field(default_factory=list)

    @property
    def net_lines(self) -> int:
        return self.added_lines - self.deleted_lines

    @property
    def prod_code_net_lines(self) -> int:
        return self.prod_code_lines_added - self.prod_code_lines_deleted


def extract_do_not_touch_patterns(spec_text: str | None) -> list[str]:
    """Extract file, directory, and glob patterns from a spec's Do Not Touch / Non-Goals section."""
    if not spec_text:
        return []

    section_lines: list[str] = []
    in_section = False
    for raw_line in spec_text.splitlines():
        hdr_m = _RE_DNT_HEADER.match(raw_line)
        if hdr_m:
            in_section = True
            tail = (hdr_m.group(1) or "").strip()
            if tail:
                section_lines.append(tail)
            continue
        if in_section:
            if _RE_SECTION_END.match(raw_line):
                in_section = False
                continue
            section_lines.append(raw_line)

    patterns: list[str] = []
    seen: set[str] = set()
    for line in section_lines:
        for raw_token in re.findall(r"`([^`\n]+)`", line):
            tok = raw_token.strip()
            if not tok or any(ch.isspace() for ch in tok):
                continue
            if "(" in tok or ")" in tok or tok.startswith("-"):
                continue
            norm = tok.replace("\\", "/")
            while norm.startswith("./"):
                norm = norm[2:]
            if not norm:
                continue
            looks_like_path = (
                "/" in norm
                or "*" in norm
                or "?" in norm
                or norm.lower().endswith(_DNT_FILE_EXTS)
                or norm in DEPENDENCY_FILENAMES
            )
            if looks_like_path and norm not in seen:
                seen.add(norm)
                patterns.append(norm)
    return patterns


def _matches_do_not_touch(rel_path: str, pattern: str) -> bool:
    norm_rel = rel_path.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").lstrip("./")
    if not norm_rel or not norm_pat:
        return False
    if norm_rel == norm_pat:
        return True
    dir_prefix = norm_pat.rstrip("/") + "/"
    if norm_rel.startswith(dir_prefix):
        return True
    return fnmatch.fnmatch(norm_rel, norm_pat)


def is_test_file(rel_path: str) -> bool:
    """Return True if rel_path looks like an automated test file."""
    p = Path(rel_path)
    parts_lower = {part.lower() for part in p.parts[:-1]}
    if parts_lower & {"tests", "test", "__tests__", "spec", "specs"}:
        return True
    name = p.name.lower()
    if name == "conftest.py" or name.startswith("test_"):
        return True
    if name.endswith(("_test.py", "_test.go", "_test.rs")):
        return True
    return ".test." in name or ".spec." in name


def is_dependency_file(rel_path: str) -> bool:
    """Return True if rel_path is a package/dependency manifest."""
    name = Path(rel_path).name
    if name in DEPENDENCY_FILENAMES:
        return True
    return name.startswith("requirements") and name.endswith(".txt")


def _decode_source(raw: bytes, rel_path: str) -> str:
    if Path(rel_path).suffix.lower() != ".py":
        return raw.decode("utf-8")
    return raw.decode(tokenize.detect_encoding(io.BytesIO(raw).readline)[0])


def _read_post_image_bytes(workspace: Path, rel_path: str, working_tree: bool) -> bytes:
    if working_tree:
        return (workspace / rel_path).read_bytes()
    result = subprocess.run(
        ["git", "show", f"HEAD:{rel_path}"], cwd=str(workspace), capture_output=True
    )
    if result.returncode:
        raise RuntimeError(f"git show HEAD:{rel_path} failed")
    return result.stdout


def _inspection_error(report: DiffHygieneReport, rel_path: str, exc: Exception) -> None:
    report.errors.append(
        SlopFinding("diff_inspection_failed", "error", rel_path, 0, "", str(exc))
    )


def _python_test_statuses(
    source: str, stats: dict[str, int] | None = None
) -> dict[int, bool]:
    parse_source = source.removeprefix("\ufeff")
    tree = ast.parse(parse_source)
    statuses: dict[int, bool] = {}

    def _scope_nodes(statements: list[ast.stmt]) -> list[ast.AST]:
        nodes: list[ast.AST] = []
        pending: list[ast.AST] = list(reversed(statements))
        while pending:
            node = pending.pop()
            nodes.append(node)
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
            ):
                continue
            pending.extend(reversed(list(ast.iter_child_nodes(node))))
        return nodes

    def _is_assertion(node: ast.AST) -> bool:
        if isinstance(node, ast.Assert):
            return True
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Name):
            return func.id == "expect" or func.id.startswith("assert")
        if not isinstance(func, ast.Attribute):
            return False
        return (
            func.attr.startswith("assert_")
            or (
                func.attr.startswith("assert")
                and isinstance(func.value, ast.Name)
                and func.value.id == "self"
            )
            or (
                func.attr in {"raises", "warns", "deprecated_call", "fail"}
                and isinstance(func.value, ast.Name)
                and func.value.id == "pytest"
            )
            or func.attr
            in {"toBe", "toEqual", "toThrow", "toHave", "toMatch", "toContain"}
        )

    parents: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node

    def _local_defs(scope_node):
        return {
            node.name: node
            for node in _scope_nodes(scope_node.body)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def _param_names(scope_node):
        args = getattr(scope_node, "args", None)
        if args is None:
            return set()
        names = {a.arg for a in getattr(args, "posonlyargs", [])}
        names |= {a.arg for a in getattr(args, "args", [])}
        names |= {a.arg for a in getattr(args, "kwonlyargs", [])}
        for extra in (getattr(args, "vararg", None), getattr(args, "kwarg", None)):
            if extra is not None:
                names.add(extra.arg)
        return names

    scopes = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]

    if stats is not None:
        stats["scope_evaluations"] = 0

    scope_index: dict[int, tuple[dict, dict]] = {}

    def _scope_defs(scope_node):
        """Per-scope (defs, params, aliases) index, built once per scope.

        Aliases copy eagerly: ``b = a`` binds b to the object a refers to at
        that moment (Python assignment semantics), so a later rebinding of a
        must not change b.
        """
        idx = scope_index.get(id(scope_node))
        if idx is not None:
            return idx
        if stats is not None:
            stats["scope_evaluations"] += 1
        local = _local_defs(scope_node)
        params = _param_names(scope_node)
        aliases: dict[str, object] = {}
        for node in _scope_nodes(scope_node.body):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
                value = node.value.id
                bound: object = local.get(value)
                if bound is None:
                    bound = aliases.get(value, value)
                    if isinstance(bound, str):
                        bound = local.get(bound, bound)
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        aliases[target.id] = bound
        idx = (local, params, aliases)
        scope_index[id(scope_node)] = idx
        return idx

    resolution_cache: dict[tuple[int, str], ast.AST | None] = {}

    def _lookup(name, scope_node):
        """Resolve a helper name from scope_node's lexical chain (final bindings).

        Memoized per (scope, name); per-scope indexes are built once, so
        repeated and distinct unresolved call sites stay linear.
        """
        cache_key = (id(scope_node), name)
        if cache_key in resolution_cache:
            return resolution_cache[cache_key]
        seen: set[str] = set()
        chain_node = scope_node
        while chain_node is not None:
            # Only lexical scopes carry bindings; control-flow parents such as
            # match statements have no scope body to resolve names against.
            if not isinstance(
                chain_node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                chain_node = parents.get(id(chain_node))
                continue
            local, params, aliases = _scope_defs(chain_node)
            target_name = name
            guard = 0
            while guard < 10:
                if target_name in params:
                    # Shadowed by a parameter of this scope: the call resolves
                    # to whatever the parameter is bound to at runtime, never
                    # to a static helper.
                    resolution_cache[cache_key] = None
                    return None
                resolved = local.get(target_name)
                if resolved is not None:
                    resolution_cache[cache_key] = resolved
                    return resolved
                alias_target = aliases.get(target_name)
                if alias_target is None or alias_target in seen:
                    break
                if isinstance(alias_target, ast.AST):
                    resolution_cache[cache_key] = alias_target
                    return alias_target
                seen.add(target_name)
                target_name = alias_target
                guard += 1
            chain_node = parents.get(id(chain_node))
        resolution_cache[cache_key] = None
        return None

    base_evidence: dict[int, bool] = {}
    call_edges: dict[int, list[int]] = {}
    for scope in scopes:
        if stats is not None:
            stats["scope_evaluations"] += 1
        nodes = _scope_nodes(scope.body)
        local_defs = _local_defs(scope)
        params = _param_names(scope)
        bound_names: dict[str, object] = {}
        has_assertion = False
        edges: list[int] = []
        for node in nodes:
            if _is_assertion(node):
                has_assertion = True
                break
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
                value = node.value.id
                bound: object = local_defs.get(value)
                if bound is None:
                    bound = bound_names.get(value, value)
                    if isinstance(bound, str):
                        bound = local_defs.get(bound, bound)
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        bound_names[target.id] = bound
                continue
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                target_name = node.func.id
                if target_name in params:
                    # Shadowed by a parameter of this scope: no static edge.
                    continue
                bound = bound_names.get(target_name)
                if bound is None:
                    helper = local_defs.get(target_name) or _lookup(
                        target_name, scope
                    )
                elif isinstance(bound, ast.AST):
                    helper = bound
                else:
                    helper = local_defs.get(bound) or _lookup(bound, scope)
                if helper is not None:
                    edges.append(id(helper))
        base_evidence[id(scope)] = has_assertion
        call_edges[id(scope)] = edges

    # Walk callers back from assertion-bearing scopes. The visited set keeps
    # shared helpers and recursive call graphs linear.
    callers: dict[int, list[int]] = {scope_id: [] for scope_id in call_edges}
    for caller, callees in call_edges.items():
        for callee in callees:
            callers[callee].append(caller)
    evidence = {scope_id for scope_id, has in base_evidence.items() if has}
    pending = list(evidence)
    while pending:
        for caller in callers[pending.pop()]:
            if caller not in evidence:
                evidence.add(caller)
                pending.append(caller)

    for test in ast.walk(tree):
        if not isinstance(test, (ast.FunctionDef, ast.AsyncFunctionDef)) or not (
            test.name.startswith("test_")
        ):
            continue
        statuses[test.lineno] = id(test) in evidence
    if stats is not None:
        stats["visited_scopes"] = len(evidence)
    return statuses


def _is_code_file(rel_path: str) -> bool:
    return Path(rel_path).suffix.lower() in CODE_EXTENSIONS


def _is_excluded_untracked(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    name = Path(norm).name
    if norm.startswith("dashboard/dist/"):
        return True
    if name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock"):
        return True
    if name.endswith((".lock", ".map", ".svg")) or ".min." in name:
        return True
    return False


def _resolve_merge_base(workspace_path: Path, target_branch: str | None = None) -> str:
    default_branch = (target_branch or "").strip() or _d().get_default_branch(
        workspace_path
    )
    base_ref = f"origin/{default_branch}"
    try:
        r = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/remotes/{base_ref}"],
            cwd=str(workspace_path),
            timeout=5,
        )
        if r.returncode != 0:
            r2 = subprocess.run(
                [
                    "git",
                    "show-ref",
                    "--verify",
                    "--quiet",
                    f"refs/heads/{default_branch}",
                ],
                cwd=str(workspace_path),
                timeout=5,
            )
            base_ref = default_branch if r2.returncode == 0 else "HEAD~1"
    except Exception:
        base_ref = "HEAD~1"

    try:
        mb = subprocess.run(
            ["git", "merge-base", "HEAD", base_ref],
            cwd=str(workspace_path),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if mb.returncode == 0 and mb.stdout.strip():
            return mb.stdout.strip()
    except Exception:
        pass
    return base_ref


def _scan_added_lines(
    rel_path: str,
    lines_with_nums: list[tuple[int, str]],
    report: DiffHygieneReport,
    python_test_statuses: dict[int, bool] | None = None,
) -> None:
    if not _is_code_file(rel_path):
        return

    test_file = is_test_file(rel_path)
    suffix = Path(rel_path).suffix.lower()
    is_python = suffix == ".py"
    is_js_ts = suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
    prev_was_except = False
    prev_line_num = -1

    if test_file:
        mock_count = 0
        assert_count = 0
        first_mock_line = 0

        active_test_line = 0
        active_test_indent = 0
        active_test_snippet = ""
        active_has_body = False
        active_has_assert = False

        def _finalize_active_test() -> None:
            nonlocal active_test_line, active_has_body, active_has_assert
            if active_test_line > 0 and active_has_body and not active_has_assert:
                report.errors.append(
                    SlopFinding(
                        rule="assertion_free_test",
                        severity="error",
                        file=rel_path,
                        line=active_test_line,
                        snippet=active_test_snippet[:120],
                        message="Newly added test function contains no assertions; add behavioural assertions.",
                    )
                )
            active_test_line = 0
            active_has_body = False
            active_has_assert = False

        for line_num, content in lines_with_nums:
            stripped = content.strip()
            if _RE_TEST_SKIP.search(content):
                report.errors.append(
                    SlopFinding(
                        rule="test_disabled",
                        severity="error",
                        file=rel_path,
                        line=line_num,
                        snippet=stripped[:120],
                        message="Skipped/disabled test added; fix the test instead of skipping it.",
                    )
                )

            if not stripped.startswith(("import ", "from ")) and _RE_MOCK_USAGE.search(
                content
            ):
                mock_count += 1
                if first_mock_line == 0:
                    first_mock_line = line_num
            has_assert_on_line = bool(_RE_ASSERTION.search(content))
            if has_assert_on_line:
                assert_count += 1

            candidate_content = (
                content.removeprefix("\ufeff") if line_num == 1 else content
            )
            if is_python and _RE_PY_TEST_DEF.match(candidate_content):
                if (
                    python_test_statuses is not None
                    and line_num in python_test_statuses
                    and not python_test_statuses[line_num]
                ):
                    report.errors.append(
                        SlopFinding(
                            rule="assertion_free_test",
                            severity="error",
                            file=rel_path,
                            line=line_num,
                            snippet=stripped[:120],
                            message="Newly added test function contains no assertions; add behavioural assertions.",
                        )
                    )

            test_def_m = _RE_JS_TEST_DEF.match(content) if is_js_ts else None
            if test_def_m:
                _finalize_active_test()
                active_test_line = line_num
                active_test_indent = len(test_def_m.group(1))
                active_test_snippet = stripped
                # Handle single-line JS test blocks with an assertion on the header line.
                if has_assert_on_line:
                    active_has_body = True
                    active_has_assert = True
                continue

            if active_test_line:
                if not stripped or stripped.startswith(("//", "/*", "*")):
                    continue
                boundary_m = _RE_JS_BLOCK_BOUNDARY.match(content)
                if boundary_m and len(boundary_m.group(1)) <= active_test_indent:
                    _finalize_active_test()
                    continue

                active_has_body = True
                if has_assert_on_line:
                    active_has_assert = True

        _finalize_active_test()

        if mock_count >= 4 and mock_count > assert_count:
            report.warnings.append(
                SlopFinding(
                    rule="mock_heavy_test",
                    severity="warning",
                    file=rel_path,
                    line=first_mock_line,
                    snippet=f"{mock_count} mocks vs {assert_count} assertions",
                    message="Mock-heavy test additions detected; verify tests exercise real code paths rather than tautological mocks.",
                )
            )
        return

    for line_num, content in lines_with_nums:
        stripped = content.strip()

        # Non-test code checks
        if _RE_DEBUG.search(content):
            report.errors.append(
                SlopFinding(
                    rule="debug_leftover",
                    severity="error",
                    file=rel_path,
                    line=line_num,
                    snippet=stripped[:120],
                    message="Debugger statement left in production code.",
                )
            )
        if _RE_PLACEHOLDER.search(content):
            report.errors.append(
                SlopFinding(
                    rule="placeholder_todo",
                    severity="error",
                    file=rel_path,
                    line=line_num,
                    snippet=stripped[:120],
                    message="Unfinished placeholder comment added in production code.",
                )
            )
        if _RE_SUPPRESSOR.search(content):
            report.warnings.append(
                SlopFinding(
                    rule="suppressor_added",
                    severity="warning",
                    file=rel_path,
                    line=line_num,
                    snippet=stripped[:120],
                    message="Lint or type-check suppressor added; verify it is justified.",
                )
            )
        if is_python:
            if _RE_INLINE_EMPTY_EXCEPT.search(content):
                report.warnings.append(
                    SlopFinding(
                        rule="empty_except",
                        severity="warning",
                        file=rel_path,
                        line=line_num,
                        snippet=stripped[:120],
                        message="Silent `except: pass` added; verify failure is not swallowed.",
                    )
                )
            elif (
                prev_was_except
                and line_num == prev_line_num + 1
                and _RE_BARE_PASS.match(content)
            ):
                report.warnings.append(
                    SlopFinding(
                        rule="empty_except",
                        severity="warning",
                        file=rel_path,
                        line=line_num,
                        snippet="except ...: pass",
                        message="Silent `except: pass` added; verify failure is not swallowed.",
                    )
                )
            prev_was_except = bool(_RE_EXCEPT_HEADER.match(content))
            prev_line_num = line_num


def analyze_workspace_diff(
    workspace_path: Path,
    target_branch: str | None = None,
    include_working_tree: bool = False,
    spec_text: str | None = None,
    skip_untested_check: bool = False,
) -> DiffHygieneReport:
    """Analyze git diff (and optionally untracked/working-tree files) for slop & hygiene metrics."""
    report = DiffHygieneReport()
    if not workspace_path.exists():
        return report

    try:
        git_check = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(workspace_path),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if git_check.returncode != 0 or git_check.stdout.strip() != "true":
            return report
    except Exception:
        return report

    merge_base = _resolve_merge_base(workspace_path, target_branch=target_branch)
    diff_ref = merge_base if include_working_tree else f"{merge_base}..HEAD"
    # Do not let diff.mnemonicPrefix rewrite the standard b/<path> header;
    # the parser below relies on that stable format for worktree paths.
    diff_cmd = [
        "git",
        "-c",
        "diff.mnemonicPrefix=false",
        "diff",
        "-U0",
        diff_ref,
        "--",
        *EXCLUDED_DIFF_PATHSPECS,
    ]

    raw_diff = ""
    try:
        res = subprocess.run(
            diff_cmd,
            cwd=str(workspace_path),
            capture_output=True,
            text=True,
            errors="surrogateescape",
            timeout=15,
        )
        if res.returncode == 0:
            raw_diff = res.stdout
        else:
            report.errors.append(
                SlopFinding(
                    rule="diff_inspection_failed",
                    severity="error",
                    file="(diff)",
                    line=0,
                    snippet=f"git diff exited {res.returncode}",
                    message=f"Unable to inspect workspace diff: git diff exited with status {res.returncode}. {res.stderr.strip()}",
                )
            )
    except Exception as exc:
        report.errors.append(
            SlopFinding(
                rule="diff_inspection_failed",
                severity="error",
                file="(diff)",
                line=0,
                snippet=type(exc).__name__,
                message=f"Unable to inspect workspace diff: {type(exc).__name__}: {exc}",
            )
        )

    files_seen: set[str] = set()
    all_unexcluded_files: set[str] = set()
    test_files_seen: set[str] = set()
    prod_code_files_seen: set[str] = set()
    dep_files_seen: set[str] = set()
    added_by_file: dict[str, list[tuple[int, str]]] = {}
    invalid_diff_files: set[str] = set()
    decoded_untracked_tests: dict[str, str] = {}

    current_file: str | None = None
    current_line = 0

    for raw_line in raw_diff.split("\n"):
        if raw_line.startswith("+++ "):
            target = raw_line[4:].strip()
            if target == "/dev/null":
                current_file = None
                continue
            if target.startswith("b/"):
                target = target[2:]
            current_file = target
            files_seen.add(current_file)
            all_unexcluded_files.add(current_file)
            if is_test_file(current_file):
                test_files_seen.add(current_file)
            elif _is_code_file(current_file):
                prod_code_files_seen.add(current_file)
            if is_dependency_file(current_file):
                dep_files_seen.add(current_file)
            continue

        if raw_line.startswith("--- ") or raw_line.startswith("diff --git "):
            continue

        m = _RE_HUNK.match(raw_line)
        if m:
            current_line = int(m.group(1))
            continue

        if current_file is None:
            continue

        if any(0xDC80 <= ord(char) <= 0xDCFF for char in raw_line):
            invalid_diff_files.add(current_file)

        if raw_line.startswith("+"):
            line_text = raw_line[1:]
            report.added_lines += 1
            if current_file in test_files_seen:
                report.test_lines_added += 1
            elif current_file in prod_code_files_seen:
                report.prod_code_lines_added += 1
            added_by_file.setdefault(current_file, []).append((current_line, line_text))
            current_line += 1
        elif raw_line.startswith("-"):
            report.deleted_lines += 1
            if current_file in test_files_seen:
                report.test_lines_deleted += 1
            elif current_file in prod_code_files_seen:
                report.prod_code_lines_deleted += 1
        elif raw_line.startswith(" "):
            current_line += 1

    for rel_path in invalid_diff_files:
        if not _is_code_file(rel_path):
            continue
        try:
            _decode_source(
                _read_post_image_bytes(workspace_path, rel_path, include_working_tree),
                rel_path,
            )
        except (OSError, UnicodeDecodeError, SyntaxError, RuntimeError) as exc:
            _inspection_error(report, rel_path, exc)

    # Also inspect untracked files during packaging (before `git add .`)
    if include_working_tree:
        try:
            untracked_res = subprocess.run(
                ["git", "ls-files", "--others", "--exclude-standard"],
                cwd=str(workspace_path),
                capture_output=True,
                text=True,
                timeout=10,
            )
            if untracked_res.returncode == 0:
                for rel in untracked_res.stdout.splitlines():
                    rel = rel.strip()
                    if not rel:
                        continue
                    all_unexcluded_files.add(rel)
                    if rel in files_seen or _is_excluded_untracked(rel):
                        continue
                    fp = workspace_path / rel
                    if not fp.is_file() or fp.is_symlink():
                        continue
                    is_python_test = (
                        is_test_file(rel) and Path(rel).suffix.lower() == ".py"
                    )
                    try:
                        if fp.stat().st_size > 512 * 1024:
                            continue
                        raw_bytes = fp.read_bytes()
                        if b"\x00" in raw_bytes[:1024]:
                            continue
                        text = (
                            _decode_source(raw_bytes, rel)
                            if is_python_test
                            else raw_bytes.decode("utf-8", errors="replace")
                        )
                    except (UnicodeDecodeError, SyntaxError) as exc:
                        if is_python_test:
                            _inspection_error(report, rel, exc)
                            files_seen.add(rel)
                            test_files_seen.add(rel)
                        continue
                    except Exception:
                        continue
                    files_seen.add(rel)
                    is_tf = is_test_file(rel)
                    is_prod = _is_code_file(rel) and not is_tf
                    if is_tf:
                        test_files_seen.add(rel)
                    elif is_prod:
                        prod_code_files_seen.add(rel)
                    if is_dependency_file(rel):
                        dep_files_seen.add(rel)
                    if is_python_test:
                        decoded_untracked_tests[rel] = text
                    file_lines = text.split("\n")
                    if file_lines and not file_lines[-1]:
                        file_lines.pop()
                    report.added_lines += len(file_lines)
                    if is_tf:
                        report.test_lines_added += len(file_lines)
                    elif is_prod:
                        report.prod_code_lines_added += len(file_lines)
                    added_by_file[rel] = [
                        (idx, ln) for idx, ln in enumerate(file_lines, start=1)
                    ]
        except Exception:
            pass

    report.files_changed = sorted(files_seen)
    report.test_files_changed = sorted(test_files_seen)
    report.dependency_files_touched = sorted(dep_files_seen)

    for rel_path, lines_with_nums in added_by_file.items():
        statuses = None
        is_python_test = (
            is_test_file(rel_path) and Path(rel_path).suffix.lower() == ".py"
        )
        if is_python_test and any(
            _RE_PY_TEST_DEF.match(
                line.removeprefix("\ufeff") if line_num == 1 else line
            )
            for line_num, line in lines_with_nums
        ):
            try:
                source = decoded_untracked_tests.get(rel_path)
                if source is None:
                    source = _decode_source(
                        _read_post_image_bytes(
                            workspace_path, rel_path, include_working_tree
                        ),
                        rel_path,
                    )
                statuses = _python_test_statuses(source)
            except (OSError, UnicodeDecodeError, SyntaxError, RuntimeError) as exc:
                _inspection_error(report, rel_path, exc)
        _scan_added_lines(rel_path, lines_with_nums, report, statuses)

    # Spec "Do Not Touch" file boundary enforcement (including paths filtered by EXCLUDED_DIFF_PATHSPECS)
    dnt_patterns = extract_do_not_touch_patterns(spec_text)
    if dnt_patterns:
        try:
            names_res = subprocess.run(
                ["git", "diff", "--name-only", diff_ref],
                cwd=str(workspace_path),
                capture_output=True,
                text=True,
                timeout=5,
            )
            if names_res.returncode == 0:
                for p in names_res.stdout.splitlines():
                    if p.strip():
                        all_unexcluded_files.add(p.strip())
        except Exception:
            pass
        for rel_path in sorted(all_unexcluded_files):
            for pat in dnt_patterns:
                if _matches_do_not_touch(rel_path, pat):
                    report.errors.append(
                        SlopFinding(
                            rule="do_not_touch_violation",
                            severity="error",
                            file=rel_path,
                            line=0,
                            snippet=pat,
                            message=f"Modified file '{rel_path}' violates spec Do Not Touch boundary '{pat}'. Revert changes to this file.",
                        )
                    )
                    break

    # Aggregate budget & test-integrity checks (default cap: DEFAULT_MAX_DIFF_LINES = 800; <= 0 disables)
    max_diff_env = os.environ.get("ZEROFACTORY_MAX_DIFF_LINES", "").strip()
    max_diff_cap = DEFAULT_MAX_DIFF_LINES
    if max_diff_env:
        try:
            max_diff_cap = int(max_diff_env)
        except ValueError:
            max_diff_cap = DEFAULT_MAX_DIFF_LINES
    if max_diff_cap > 0 and report.net_lines > max_diff_cap:
        report.errors.append(
            SlopFinding(
                rule="diff_budget_exceeded",
                severity="error",
                file="(diff)",
                line=0,
                snippet=f"+{report.added_lines}/-{report.deleted_lines} (net +{report.net_lines})",
                message=f"Net added lines (+{report.net_lines}) exceeds ZEROFACTORY_MAX_DIFF_LINES={max_diff_cap}. Split or simplify the diff.",
            )
        )

    if (
        not skip_untested_check
        and not os.environ.get("ZEROFACTORY_SKIP_UNTESTED_CHECK")
        and report.prod_code_net_lines > DEFAULT_UNTESTED_PROD_LINE_THRESHOLD
        and report.test_lines_added == 0
    ):
        report.errors.append(
            SlopFinding(
                rule="untested_production_diff",
                severity="error",
                file="(tests)",
                line=0,
                snippet=f"prod code net +{report.prod_code_net_lines} lines, +0 test lines",
                message=f"Added net +{report.prod_code_net_lines} production code lines with 0 test lines added. Add unit or integration test coverage.",
            )
        )

    if (
        report.net_lines > DEFAULT_WARN_NET_LINES
        or len(report.files_changed) > DEFAULT_WARN_FILES
    ):
        report.warnings.append(
            SlopFinding(
                rule="large_diff",
                severity="warning",
                file="(diff)",
                line=0,
                snippet=f"{len(report.files_changed)} files, net +{report.net_lines} lines",
                message="Large diff — scrutinize for scope creep or over-engineering.",
            )
        )

    if (
        report.test_lines_deleted > report.test_lines_added
        and report.test_lines_deleted >= 10
    ):
        report.warnings.append(
            SlopFinding(
                rule="net_test_deletion",
                severity="warning",
                file="(tests)",
                line=0,
                snippet=f"+{report.test_lines_added}/-{report.test_lines_deleted} test lines",
                message="More test lines were deleted than added; verify existing tests were not weakened.",
            )
        )

    return report


def run_deterministic_slop_gate(
    workspace_path: Path,
    target_branch: str | None = None,
    spec_text: str | None = None,
    skip_untested_check: bool = False,
) -> tuple[bool, str, int]:
    """Run zero-token deterministic anti-slop checks before commit/PR creation.

    Returns:
        (passed, summary_or_error, exit_code)
    """
    if os.environ.get("ZEROFACTORY_SKIP_SLOP_GATE"):
        return True, "ZEROFACTORY_SKIP_SLOP_GATE enabled", 0

    report = analyze_workspace_diff(
        workspace_path,
        target_branch=target_branch,
        include_working_tree=True,
        spec_text=spec_text,
        skip_untested_check=skip_untested_check,
    )
    if not report.errors:
        return (
            True,
            f"Slop gate passed ({len(report.files_changed)} files, +{report.added_lines}/-{report.deleted_lines})",
            0,
        )

    lines = [
        f"Deterministic anti-slop gate failed with {len(report.errors)} violation(s):"
    ]
    for err in report.errors[:15]:
        loc = f"{err.file}:{err.line}" if err.line > 0 else err.file
        lines.append(f"- [{err.rule}] {loc}: {err.message} (`{err.snippet}`)")
    if len(report.errors) > 15:
        lines.append(f"... and {len(report.errors) - 15} more violation(s).")
    lines.append(
        "Fix all violations above (remove debuggers/TODOs, unskip or add assertions/tests, revert Do Not Touch files, or trim diff below ZEROFACTORY_MAX_DIFF_LINES) before handoff."
    )
    return False, "\n".join(lines), 1


def build_diff_hygiene_scorecard(
    workspace_path: Path,
    target_branch: str | None = None,
    is_diff_truncated: bool = False,
    spec_text: str | None = None,
    skip_untested_check: bool = False,
) -> str:
    """Build a compact Diff Hygiene Scorecard markdown block for zf-reviewer."""
    report = analyze_workspace_diff(
        workspace_path,
        target_branch=target_branch,
        include_working_tree=False,
        spec_text=spec_text,
        skip_untested_check=skip_untested_check,
    )
    if not report.files_changed and not report.errors:
        return ""

    net_sign = "+" if report.net_lines >= 0 else ""
    lines = [
        "#### 🛡️ Diff Hygiene Scorecard (Zero-Token Deterministic Check):",
        f"- **Scope:** {len(report.files_changed)} file(s) changed (`+{report.added_lines} / -{report.deleted_lines}`, net `{net_sign}{report.net_lines}`)",
        f"- **Tests:** {len(report.test_files_changed)} test file(s) (`+{report.test_lines_added} / -{report.test_lines_deleted}` lines)",
    ]

    if report.dependency_files_touched:
        deps = ", ".join(f"`{f}`" for f in report.dependency_files_touched)
        lines.append(
            f"- **⚠️ Dependency Manifests Modified:** {deps} (verify Rung 3/5 — no unnecessary packages)"
        )

    if is_diff_truncated:
        lines.append(
            "- **⚠️ Truncated Preview:** The inline diff below was truncated; run `git diff` in the workspace to inspect all changed files before approving."
        )

    # Summarize warnings compactly
    warning_bullets: list[str] = []
    suppressors = [w for w in report.warnings if w.rule == "suppressor_added"]
    empty_excepts = [w for w in report.warnings if w.rule == "empty_except"]
    other_warnings = [
        w for w in report.warnings if w.rule not in ("suppressor_added", "empty_except")
    ]

    for w in other_warnings:
        warning_bullets.append(f"[{w.rule}] {w.message} ({w.snippet})")
    if suppressors:
        locs = ", ".join(f"`{w.file}:{w.line}`" for w in suppressors[:5])
        extra = f" (+{len(suppressors) - 5} more)" if len(suppressors) > 5 else ""
        warning_bullets.append(
            f"[suppressor_added] {len(suppressors)} lint/type suppressor(s) added at {locs}{extra}"
        )
    if empty_excepts:
        locs = ", ".join(f"`{w.file}:{w.line}`" for w in empty_excepts[:5])
        extra = f" (+{len(empty_excepts) - 5} more)" if len(empty_excepts) > 5 else ""
        warning_bullets.append(
            f"[empty_except] {len(empty_excepts)} silent `except: pass` block(s) added at {locs}{extra}"
        )
    for err in report.errors[:5]:
        loc = f"`{err.file}:{err.line}`" if err.line > 0 else f"`{err.file}`"
        warning_bullets.append(f"[{err.rule}] {err.message} at {loc}")

    if warning_bullets:
        lines.append("- **Flags to Verify:**")
        for wb in warning_bullets:
            lines.append(f"  - {wb}")

    return "\n".join(lines)
