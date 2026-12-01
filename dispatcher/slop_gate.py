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

_RE_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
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

    # Marker for a binding whose value is not statically a known helper:
    # it carries no assertion evidence and must not preserve a previous
    # helper binding under the same name.
    _UNRESOLVED = object()

    def _scope_nodes(statements: list[ast.stmt]) -> list[ast.AST]:
        """Statement-level nodes of this scope, in execution order.

        Full-subtree flattening — EXCEPT for assignments: calls nested
        inside an assignment's RHS execute before that assignment applies,
        so they are visited by the replay's explicit RHS walk at the
        pre-write bindings instead of here, where they would see the
        post-write bindings.
        """
        nodes: list[ast.AST] = []
        pending: list[ast.AST] = list(reversed(statements))
        while pending:
            node = pending.pop()
            nodes.append(node)
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
            ):
                continue
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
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
            # Bare assertion helpers use the snake-case convention
            # (assert_equal); ordinary names sharing the prefix
            # (assertion_count) are not assertions.
            return func.id == "expect" or func.id.startswith("assert_")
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
        """Per-scope (params, bindings) index, built once per scope.

        ``bindings`` is the program-order final-binding map: ``def`` and
        assignment statements both bind, and a later statement rebinds an
        earlier name. Alias assignments copy eagerly: ``b = a`` binds b to
        the object a refers to at that moment.
        """
        idx = scope_index.get(id(scope_node))
        if idx is not None:
            return idx
        if stats is not None:
            stats["scope_evaluations"] += 1
        params = _param_names(scope_node)
        bindings: dict[str, object] = {}
        for node in _scope_nodes(scope_node.body):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                bindings[node.name] = node
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and not (
                isinstance(node, ast.AnnAssign) and node.value is None
            ):
                value = node.value
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    # Snapshot all RHS resolutions before writing: unpacking
                    # is simultaneous (`a, b = b, a` swaps the old values).
                    resolved = []
                    for sub_name, sub_value in _unpack_targets(target, value):
                        if sub_value is None:
                            resolved.append((sub_name, _UNRESOLVED))
                        elif isinstance(sub_value, ast.Name):
                            bound: object = bindings.get(sub_value.id)
                            if bound is None:
                                bound = sub_value.id
                                if isinstance(bound, str):
                                    bound = bindings.get(bound, bound)
                            resolved.append((sub_name, bound))
                        elif isinstance(sub_value, ast.Lambda):
                            # The lambda's own body is the evidence source;
                            # callers chain through its edges.
                            resolved.append((sub_name, sub_value))
                        else:
                            resolved.append((sub_name, _UNRESOLVED))
                    for sub_name, bound in resolved:
                        bindings[sub_name] = bound
        idx = (params, bindings)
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
            params, bindings = _scope_defs(chain_node)
            target_name = name
            guard = 0
            while guard < 10:
                if target_name in params:
                    # Shadowed by a parameter of this scope: the call resolves
                    # to whatever the parameter is bound to at runtime, never
                    # to a static helper.
                    resolution_cache[cache_key] = None
                    return None
                bound = bindings.get(target_name)
                if isinstance(bound, ast.AST):
                    resolution_cache[cache_key] = bound
                    return bound
                if bound is None or bound == target_name:
                    break
                if target_name in seen:
                    break
                seen.add(target_name)
                target_name = bound
                guard += 1
            chain_node = parents.get(id(chain_node))
        resolution_cache[cache_key] = None
        return None

    base_evidence: dict[int, bool] = {}
    call_edges: dict[int, list[int]] = {}

    # Free call names per lambda: extracted once (the body walk), reused by
    # every resolution. Lambdas whose bodies directly execute an assertion
    # carry evidence at call time.
    lambda_free_calls: dict[int, list[str]] = {}
    lambda_asserting: dict[int, bool] = {}

    def _unpack_targets(target, value):
        """(name, value_expr) pairs for one assignment target.

        A value_expr of None marks an element the resolver cannot statically
        bind (mismatched unpacking, starred entries, non-sequence values).
        """
        if isinstance(target, ast.Name):
            return [(target.id, value)]
        if isinstance(target, ast.Starred):
            # *name collects leftovers into a list: never statically a
            # helper, so the binding invalidates.
            return _unpack_targets(target.value, None)
        if isinstance(target, (ast.Tuple, ast.List)):
            pairs = []
            if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(
                target.elts
            ):
                for sub_target, sub_value in zip(target.elts, value.elts):
                    pairs.extend(_unpack_targets(sub_target, sub_value))
            else:
                for sub_target in target.elts:
                    pairs.extend(_unpack_targets(sub_target, None))
            return pairs
        return []

    def _walk_eager(node):
        """Yield node and descendants that execute at this position.

        The RHS as a whole is a definition site: lambda bodies and generator
        expressions are deferred and skipped, UNLESS a lambda is the callee
        of a call in the expression (immediate invocation — its body runs
        now and is descended).
        """
        pending = [(node, False)]
        while pending:
            cur, invoked = pending.pop()
            yield cur
            if isinstance(cur, (ast.Lambda, ast.GeneratorExp)) and not invoked:
                continue
            for child in reversed(list(ast.iter_child_nodes(cur))):
                if (
                    isinstance(cur, ast.Call)
                    and child is cur.func
                    and isinstance(child, ast.Lambda)
                ):
                    pending.append((child, True))
                else:
                    pending.append((child, False))

    def _resolve_lambda(lam, bounds, scope_node, scope_keys):
        """Edges for eagerly executed lambda body calls against these bindings."""
        names = lambda_free_calls.get(id(lam))
        if names is None:
            names = []
            asserting = False
            lambda_params = _param_names(lam)
            for sub in _walk_eager(lam.body):
                if stats is not None:
                    stats["lambda_body_visits"] = stats.get("lambda_body_visits", 0) + 1
                if _is_assertion(sub):
                    asserting = True
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                    if sub.func.id not in lambda_params:
                        names.append(sub.func.id)
            lambda_free_calls[id(lam)] = names
            lambda_asserting[id(lam)] = asserting
        resolved: list[int] = []
        for sub_name in names:
            sub_bound = bounds.get(sub_name)
            if isinstance(sub_bound, ast.AST):
                resolved.append(id(sub_bound))
            elif sub_bound is None and sub_name not in scope_keys:
                helper = _lookup(sub_name, scope_node)
                if helper is not None:
                    resolved.append(id(helper))
        return resolved

    # Methods per class, so self.helper() attribute calls resolve like bare
    # helper calls; the enclosing class of a scope is found via the parents
    # chain.
    class_methods: dict[int, dict[str, ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            class_methods[id(node)] = {
                child.name: child
                for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            }

    def _enclosing_class(scope_node):
        walker = parents.get(id(scope_node))
        while walker is not None and not isinstance(walker, ast.ClassDef):
            walker = parents.get(id(walker))
        return walker

    for scope in scopes:
        if stats is not None:
            stats["scope_evaluations"] += 1
        nodes = _scope_nodes(scope.body)
        _, scope_bindings = _scope_defs(scope)
        params = _param_names(scope)
        # Replay the body in execution order: bindings exist only from
        # their binding statement onward. A name bound anywhere in the
        # scope is local; referencing it before its binding statement is
        # an UnboundLocalError path with no static evidence.
        local_keys = set(scope_bindings)
        local_bounds: dict[str, object] = {}
        referenced_lambdas: list[ast.Lambda] = []
        has_assertion = False
        edges: list[int] = []
        # Lambda edge cache with dependency-index invalidation: each lambda
        # registers as a watcher of its free names; a write to a name marks
        # its watchers stale in O(watchers), and validation is O(1). A
        # non-stale entry's edges are already merged into edge_seen, so a
        # clean call costs nothing at all.
        stale_lambdas: set[int] = set()
        name_watchers: dict[str, set[int]] = {}
        lambda_state: dict[int, list[int]] = {}
        active_lambda_bindings: dict[int, int] = {}

        def _same_binding(left, right) -> bool:
            return left is right or (
                isinstance(left, str) and isinstance(right, str) and left == right
            )

        def _unwatch_lambda(lam_id: int) -> None:
            for name in set(lambda_free_calls.get(lam_id, ())):
                watchers = name_watchers.get(name)
                if watchers is not None:
                    watchers.discard(lam_id)
                    if not watchers:
                        name_watchers.pop(name, None)
            stale_lambdas.discard(lam_id)
            lambda_state.pop(lam_id, None)

        def _bind_local(name: str, bound: object) -> None:
            old_bound = local_bounds.get(name)
            if _same_binding(old_bound, bound):
                return
            if isinstance(old_bound, ast.Lambda):
                old_id = id(old_bound)
                refs = active_lambda_bindings[old_id] - 1
                if refs:
                    active_lambda_bindings[old_id] = refs
                else:
                    active_lambda_bindings.pop(old_id)
                    _unwatch_lambda(old_id)
            local_bounds[name] = bound
            if isinstance(bound, ast.Lambda):
                bound_id = id(bound)
                active_lambda_bindings[bound_id] = (
                    active_lambda_bindings.get(bound_id, 0) + 1
                )
            _mark_written(name)

        def _mark_written(name: str) -> None:
            watchers = name_watchers.get(name)
            if watchers:
                if stats is not None:
                    stats["lambda_invalidations"] = stats.get(
                        "lambda_invalidations", 0
                    ) + len(watchers)
                stale_lambdas.update(watchers)

        def _merge_lambda_edges(lam):
            lam_id = id(lam)
            if lam_id not in stale_lambdas:
                entry = lambda_state.get(lam_id)
                if entry is not None:
                    if stats is not None:
                        stats["lambda_cache_hits"] = (
                            stats.get("lambda_cache_hits", 0) + 1
                        )
                    return  # clean and already merged: zero work per call
            resolved = _resolve_lambda(lam, local_bounds, scope, local_keys)
            for eid in resolved:
                _push_edge(eid)
            lambda_state[lam_id] = resolved
            stale_lambdas.discard(lam_id)
            for name in lambda_free_calls.get(lam_id, ()):
                name_watchers.setdefault(name, set()).add(lam_id)

        # Deduped edge accumulation: repeated lambda calls resolve to the
        # same helper set; appending every instance would make the callers
        # walk quadratic in call sites x body size.
        edge_seen: set[int] = set()

        def _push_edge(eid: int) -> None:
            if stats is not None:
                stats["edge_attempts"] = stats.get("edge_attempts", 0) + 1
            if eid not in edge_seen:
                edge_seen.add(eid)
                edges.append(eid)
                if stats is not None:
                    stats["edges_appended"] = stats.get("edges_appended", 0) + 1

        def _emit_call_evidence(call):
            """Add evidence edges for a helper call at this replay position."""
            nonlocal has_assertion
            func = call.func
            if isinstance(func, ast.Name):
                callee_name = func.id
                if callee_name in params:
                    return
                cb = local_bounds.get(callee_name)
                if isinstance(cb, ast.Lambda):
                    _merge_lambda_edges(cb)
                    if lambda_asserting.get(id(cb)):
                        has_assertion = True
                elif isinstance(cb, ast.AST):
                    _push_edge(id(cb))
                elif cb is not _UNRESOLVED and callee_name not in local_keys:
                    helper = _lookup(callee_name, scope)
                    if helper is not None:
                        _push_edge(id(helper))
                return
            if not isinstance(func, ast.Attribute):
                return
            recv = func.value
            if not (
                isinstance(recv, ast.Name)
                and recv.id in ("self", "cls")
                and recv.id in params
            ):
                return
            cls = _enclosing_class(scope)
            method = class_methods.get(id(cls), {}).get(func.attr) if cls else None
            if method is not None:
                _push_edge(id(method))

        for node in nodes:
            if _is_assertion(node):
                has_assertion = True
                break
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _bind_local(node.name, node)
                continue
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and not (
                isinstance(node, ast.AnnAssign) and node.value is None
            ):
                value = node.value
                # Every call inside the RHS executes now, against the
                # pre-assignment bindings — including calls nested in
                # arguments. Deferred scopes (lambda bodies, generator
                # expressions) are skipped; immediately invoked lambdas
                # execute and are descended. Assert-bearing RHS calls are
                # direct evidence.
                for sub in _walk_eager(value):
                    if _is_assertion(sub):
                        has_assertion = True
                    elif isinstance(sub, ast.Call):
                        _emit_call_evidence(sub)
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    # Snapshot all RHS resolutions before writing (unpacking
                    # is simultaneous); call elements emit evidence at this
                    # position during the snapshot phase.
                    resolved = []
                    for sub_name, sub_value in _unpack_targets(target, value):
                        if sub_value is None:
                            # Unresolvable write: discard any previous
                            # binding instead of carrying stale evidence.
                            bound: object = _UNRESOLVED
                        elif isinstance(sub_value, ast.Name):
                            bound = local_bounds.get(sub_value.id)
                            if bound is None:
                                if sub_value.id in local_keys:
                                    bound = sub_value.id
                                else:
                                    bound = _lookup(sub_value.id, scope) or _UNRESOLVED
                        elif isinstance(sub_value, ast.Lambda):
                            bound = sub_value
                            referenced_lambdas.append(sub_value)
                        elif isinstance(sub_value, ast.Call):
                            # Its nested calls were already walked for
                            # evidence before any write; the value itself is
                            # not statically a helper.
                            bound = _UNRESOLVED
                        else:
                            bound = _UNRESOLVED
                        resolved.append((sub_name, bound))
                    for sub_name, bound in resolved:
                        _bind_local(sub_name, bound)
                continue
            if isinstance(node, ast.Call):
                _emit_call_evidence(node)
                continue
        base_evidence[id(scope)] = has_assertion
        call_edges[id(scope)] = edges

        def _lambda_entry(lam):
            # Cross-scope references resolve against the scope's final
            # bindings; same-scope calls resolve at the call position.
            base_evidence[id(lam)] = bool(lambda_asserting.get(id(lam)))
            call_edges[id(lam)] = _resolve_lambda(lam, local_bounds, scope, local_keys)

        for bound in [*referenced_lambdas, *local_bounds.values()]:
            if isinstance(bound, ast.Lambda) and id(bound) not in call_edges:
                _lambda_entry(bound)

    _, module_bindings = _scope_defs(tree)
    module_keys = set(module_bindings)
    for bound in module_bindings.values():
        if isinstance(bound, ast.Lambda) and id(bound) not in call_edges:
            resolved = _resolve_lambda(bound, module_bindings, tree, module_keys)
            base_evidence[id(bound)] = bool(lambda_asserting.get(id(bound)))
            call_edges[id(bound)] = resolved

    # Walk callers back from assertion-bearing scopes. The visited set keeps
    # shared helpers and recursive call graphs linear.
    callers: dict[int, list[int]] = {scope_id: [] for scope_id in call_edges}
    for caller, callees in call_edges.items():
        for callee in callees:
            callers.setdefault(callee, []).append(caller)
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


def _python_test_definitions(
    source: str,
) -> dict[int, tuple[str, tuple[tuple[str, str], ...]]]:
    """Map test-definition lines to names and their lexical scope paths."""
    tree = ast.parse(source.removeprefix("\ufeff"))
    parents: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node

    definitions = {}
    scope_types = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not (
            node.name.startswith("test_")
        ):
            continue
        path = []
        parent = parents.get(id(node))
        while parent is not None:
            if isinstance(parent, scope_types):
                path.append((type(parent).__name__, parent.name))
            parent = parents.get(id(parent))
        definitions[node.lineno] = (node.name, tuple(reversed(path)))
    return definitions


def _baseline_test_lines(
    base_source: str,
    post_source: str,
    deleted_defs: list[tuple[int, int]],
    added_defs: list[tuple[int, int]],
) -> set[int]:
    """Match replaced test headers only within their diff hunk and lexical scope."""
    base_defs = _python_test_definitions(base_source)
    post_defs = _python_test_definitions(post_source)
    base_statuses = _python_test_statuses(base_source)
    old_by_hunk: dict[
        int, dict[tuple[str, tuple[tuple[str, str], ...]], list[int]]
    ] = {}
    new_by_hunk: dict[
        int, dict[tuple[str, tuple[tuple[str, str], ...]], list[int]]
    ] = {}
    for hunk, line in deleted_defs:
        definition = base_defs.get(line)
        if definition is not None:
            old_by_hunk.setdefault(hunk, {}).setdefault(definition, []).append(line)
    for hunk, line in added_defs:
        definition = post_defs.get(line)
        if definition is not None:
            new_by_hunk.setdefault(hunk, {}).setdefault(definition, []).append(line)

    matched = set()
    for hunk, new_definitions in new_by_hunk.items():
        old_definitions = old_by_hunk.get(hunk, {})
        for definition, new_lines in new_definitions.items():
            old_lines = old_definitions.get(definition, ())
            if (
                len(old_lines) == len(new_lines) == 1
                and base_statuses.get(old_lines[0]) is True
            ):
                matched.add(new_lines[0])
    return matched


def _read_merge_base_source(
    workspace_path: Path, merge_base: str, rel_path: str
) -> str | None:
    try:
        result = subprocess.run(
            ["git", "show", f"{merge_base}:{rel_path}"],
            cwd=str(workspace_path),
            capture_output=True,
            timeout=5,
        )
        if result.returncode == 0:
            return _decode_source(result.stdout, rel_path)
    except (OSError, UnicodeDecodeError, SyntaxError, RuntimeError):
        pass
    return None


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
    added_test_defs_by_file: dict[str, list[tuple[int, int]]] = {}
    deleted_test_defs_by_file: dict[str, list[tuple[int, int]]] = {}
    invalid_diff_files: set[str] = set()
    decoded_untracked_tests: dict[str, str] = {}

    current_file: str | None = None
    current_line = 0
    current_old_line = 0
    current_hunk = 0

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
            current_old_line = int(m.group(1))
            current_line = int(m.group(2))
            current_hunk += 1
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
                candidate = (
                    line_text.removeprefix("\ufeff") if current_line == 1 else line_text
                )
                if Path(current_file).suffix.lower() == ".py" and _RE_PY_TEST_DEF.match(
                    candidate
                ):
                    added_test_defs_by_file.setdefault(current_file, []).append(
                        (current_hunk, current_line)
                    )
            elif current_file in prod_code_files_seen:
                report.prod_code_lines_added += 1
            added_by_file.setdefault(current_file, []).append((current_line, line_text))
            current_line += 1
        elif raw_line.startswith("-"):
            line_text = raw_line[1:]
            report.deleted_lines += 1
            if current_file in test_files_seen:
                report.test_lines_deleted += 1
                candidate = (
                    line_text.removeprefix("\ufeff")
                    if current_old_line == 1
                    else line_text
                )
                if Path(current_file).suffix.lower() == ".py" and _RE_PY_TEST_DEF.match(
                    candidate
                ):
                    deleted_test_defs_by_file.setdefault(current_file, []).append(
                        (current_hunk, current_old_line)
                    )
            elif current_file in prod_code_files_seen:
                report.prod_code_lines_deleted += 1
            current_old_line += 1
        elif raw_line.startswith(" "):
            current_line += 1
            current_old_line += 1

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
                added_defs = added_test_defs_by_file.get(rel_path, [])
                deleted_defs = deleted_test_defs_by_file.get(rel_path, [])
                if added_defs and deleted_defs:
                    base_source = _read_merge_base_source(
                        workspace_path, merge_base, rel_path
                    )
                    if base_source is not None:
                        existing_lines = _baseline_test_lines(
                            base_source, source, deleted_defs, added_defs
                        )
                        statuses = {
                            line: has_assertion
                            for line, has_assertion in statuses.items()
                            if line not in existing_lines
                        }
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
