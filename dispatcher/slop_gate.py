"""Zero-token deterministic anti-slop gate and diff hygiene scorecard for Zero Factory."""

from __future__ import annotations

import ast
from bisect import bisect_right
import fnmatch
import os
import re
import subprocess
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


def _python_test_statuses(lines: list[str]) -> dict[int, tuple[bool, bool]]:
    """Parse a test file once and map test-definition lines to body/assertion status."""
    source = "\n".join(lines).removeprefix("\ufeff")
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}

    statuses: dict[int, tuple[bool, bool]] = {}
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) or not node.name.startswith("test_"):
            continue
        has_assertion = False
        for statement in node.body:
            for body_node in ast.walk(statement):
                if isinstance(body_node, ast.Assert):
                    has_assertion = True
                    break
                if isinstance(body_node, ast.Call):
                    func = body_node.func
                    if isinstance(func, ast.Name) and (
                        func.id.startswith("assert_") or func.id in {"expect", "should"}
                    ):
                        has_assertion = True
                        break
                    if isinstance(func, ast.Attribute):
                        if (
                            func.attr.startswith("assert")
                            or (
                                func.attr
                                in {"raises", "warns", "deprecated_call", "fail"}
                                and isinstance(func.value, ast.Name)
                                and func.value.id == "pytest"
                            )
                            or func.attr.startswith("to_")
                        ):
                            has_assertion = True
                            break
            if has_assertion:
                break
        statuses[node.lineno] = (bool(node.body), has_assertion)
    return statuses


@dataclass(frozen=True)
class _JSToken:
    kind: str
    value: str
    line: int
    offset: int


def _lex_javascript(source: str) -> list[_JSToken]:
    """Tokenize enough JavaScript syntax to bound test callbacks safely."""
    tokens: list[_JSToken] = []
    line_starts = [0] + [i + 1 for i, char in enumerate(source) if char == "\n"]
    regex_prefixes = {
        "await",
        "case",
        "delete",
        "else",
        "in",
        "instanceof",
        "new",
        "of",
        "return",
        "throw",
        "typeof",
        "void",
        "yield",
    }
    control_parens = {"catch", "for", "if", "switch", "while", "with"}
    operators = (
        "===",
        "!==",
        ">>>",
        "**=",
        "=>",
        "==",
        "!=",
        "<=",
        ">=",
        "&&",
        "||",
        "??",
        "?.",
        "++",
        "--",
        "+=",
        "-=",
        "*=",
        "/=",
        "%=",
        "**",
        "<<",
        ">>",
        "&=",
        "|=",
        "^=",
    )

    def emit(kind: str, value: str, offset: int) -> None:
        tokens.append(_JSToken(kind, value, bisect_right(line_starts, offset), offset))

    def scan_template(index: int) -> int:
        segment_start = index
        index += 1
        while index < len(source):
            if source[index] == "\\":
                index += 2
            elif source[index] == "`":
                emit("string", "", segment_start)
                return index + 1
            elif source.startswith("${", index):
                emit("string", "", segment_start)
                emit("punct", "{", index)
                index = scan_code(index + 2, interpolation=True)
                emit("punct", "}", index - 1)
                segment_start = index
            else:
                index += 1
        emit("string", "", segment_start)
        return index

    def scan_code(index: int, interpolation: bool = False) -> int:
        brace_depth = 0
        parens: list[bool] = []
        can_start_regex = True
        while index < len(source):
            char = source[index]
            if char.isspace():
                index += 1
                continue
            if source.startswith("//", index):
                newline = source.find("\n", index + 2)
                if newline < 0:
                    return len(source)
                index = newline + 1
                continue
            if source.startswith("/*", index):
                end = source.find("*/", index + 2)
                index = len(source) if end < 0 else end + 2
                continue
            if char in "'\"":
                quote = char
                start = index
                index += 1
                while index < len(source):
                    if source[index] == "\\":
                        index += 2
                    elif source[index] == quote:
                        index += 1
                        break
                    else:
                        index += 1
                emit("string", "", start)
                can_start_regex = False
                continue
            if char == "`":
                index = scan_template(index)
                can_start_regex = False
                continue
            if char == "/" and can_start_regex:
                start = index
                index += 1
                in_class = False
                while index < len(source) and source[index] != "\n":
                    if source[index] == "\\":
                        index += 2
                    elif source[index] == "[":
                        in_class = True
                        index += 1
                    elif source[index] == "]":
                        in_class = False
                        index += 1
                    elif source[index] == "/" and not in_class:
                        index += 1
                        while index < len(source) and source[index].isalpha():
                            index += 1
                        break
                    else:
                        index += 1
                emit("regex", "", start)
                can_start_regex = False
                continue
            if char == "}" and interpolation:
                if brace_depth == 0:
                    return index + 1
                brace_depth -= 1
            if char.isalpha() or char in "_$":
                start = index
                index += 1
                while index < len(source) and (
                    source[index].isalnum() or source[index] in "_$"
                ):
                    index += 1
                value = source[start:index]
                emit("identifier", value, start)
                can_start_regex = value in regex_prefixes
                continue

            operator = next(
                (op for op in operators if source.startswith(op, index)), None
            )
            value = operator or char
            start = index
            index += len(value)
            previous = tokens[-1].value if tokens else ""
            if value == "(":
                parens.append(previous in control_parens)
            elif value == ")":
                can_start_regex = parens.pop() if parens else False
                emit("punct", value, start)
                continue
            elif value == "{" and interpolation:
                brace_depth += 1
            emit("punct", value, start)
            if value == "(":
                can_start_regex = True
            elif value in {
                ")",
                "]",
                "}",
                ".",
                "++",
                "--",
            }:
                can_start_regex = False
            elif value in {
                "(",
                "[",
                "{",
                ",",
                ";",
                ":",
                "=",
                "=>",
                "!",
                "?",
                "&",
                "|",
                "+",
                "-",
                "*",
                "%",
                "^",
                "~",
                "<",
                ">",
                "/",
            }:
                can_start_regex = True
            else:
                can_start_regex = False
        return index

    scan_code(0)
    return tokens


def _javascript_test_statuses(lines: list[str]) -> dict[int, tuple[bool, bool]]:
    """Map JS test-call lines to callback-body and assertion status."""
    tokens = _lex_javascript("\n".join(lines))
    pairs: dict[int, int] = {}
    stack: list[int] = []
    closing = {")": "(", "]": "[", "}": "{"}
    for index, token in enumerate(tokens):
        if token.kind != "punct":
            continue
        if token.value in {"(", "[", "{"}:
            stack.append(index)
        elif (
            token.value in closing
            and stack
            and tokens[stack[-1]].value == closing[token.value]
        ):
            opening = stack.pop()
            pairs[opening] = index
            pairs[index] = opening

    statuses: dict[int, tuple[bool, bool]] = {}
    for index, token in enumerate(tokens[:-1]):
        if token.kind != "identifier" or token.value not in {"it", "test", "xit"}:
            continue
        open_call = index + 1
        if tokens[open_call].value != "(" or open_call not in pairs:
            continue
        close_call = pairs[open_call]
        callback_start = open_call + 1
        cursor = callback_start
        while cursor < close_call:
            if tokens[cursor].value in {"(", "[", "{"} and cursor in pairs:
                cursor = pairs[cursor] + 1
                continue
            if tokens[cursor].value == ",":
                if cursor + 1 < close_call:
                    callback_start = cursor + 1
            cursor += 1

        callback_end = close_call
        arrow = None
        cursor = callback_start
        while cursor < callback_end:
            if tokens[cursor].value in {"(", "[", "{"} and cursor in pairs:
                cursor = pairs[cursor] + 1
                continue
            if tokens[cursor].value == "=>":
                arrow = cursor
                break
            cursor += 1
        body_start: int | None = None
        body_end = callback_end
        if arrow is not None:
            body_start = arrow + 1
            if (
                body_start < callback_end
                and tokens[body_start].value == "{"
                and body_start in pairs
            ):
                body_end = pairs[body_start]
                body_start += 1
        else:
            function = next(
                (
                    pos
                    for pos in range(callback_start, callback_end)
                    if tokens[pos].value == "function"
                ),
                None,
            )
            if function is not None:
                params = next(
                    (
                        pos
                        for pos in range(function + 1, callback_end)
                        if tokens[pos].value == "(" and pos in pairs
                    ),
                    None,
                )
                if params is not None:
                    body = pairs[params] + 1
                    if (
                        body < callback_end
                        and tokens[body].value == "{"
                        and body in pairs
                    ):
                        body_start = body + 1
                        body_end = pairs[body]
        if body_start is None:
            continue
        has_assertion = any(
            item.kind == "identifier"
            and (
                item.value.startswith("assert")
                or item.value in {"expect", "should"}
                or item.value.startswith("called")
            )
            for item in tokens[body_start:body_end]
        )
        statuses[token.line] = (True, has_assertion)
    return statuses


def _split_git_lines(text: str) -> list[str]:
    """Split LF-delimited Git/source text without treating Unicode separators as new lines."""
    if not text:
        return []
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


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
    post_image_lines: list[str] | None = None,
) -> None:
    if not _is_code_file(rel_path):
        return

    test_file = is_test_file(rel_path)
    suffix = Path(rel_path).suffix.lower()
    is_python = suffix == ".py"
    is_js_ts = suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
    python_test_statuses = (
        _python_test_statuses(post_image_lines)
        if test_file and is_python and post_image_lines is not None
        else {}
    )
    javascript_test_statuses = (
        _javascript_test_statuses(post_image_lines)
        if test_file and is_js_ts and post_image_lines is not None
        else {}
    )
    prev_was_except = False
    prev_line_num = -1

    if test_file:
        mock_count = 0
        assert_count = 0
        first_mock_line = 0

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
                content.removeprefix("\ufeff")
                if is_python and line_num == 1
                else content
            )
            if is_python and _RE_PY_TEST_DEF.match(candidate_content):
                has_body, has_assert = python_test_statuses.get(
                    line_num, (False, False)
                )
                if has_body and not has_assert:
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
            elif is_js_ts and line_num in javascript_test_statuses:
                has_body, has_assert = javascript_test_statuses[line_num]
                if has_body and not has_assert:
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

    current_file: str | None = None
    current_line = 0

    for raw_line in _split_git_lines(raw_diff):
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
                    try:
                        if fp.stat().st_size > 512 * 1024:
                            continue
                        raw_bytes = fp.read_bytes()
                        if b"\x00" in raw_bytes[:1024]:
                            continue
                        is_test_source = is_test_file(rel) and _is_code_file(rel)
                        text = raw_bytes.decode(
                            "utf-8",
                            errors="strict" if is_test_source else "replace",
                        )
                    except UnicodeDecodeError as exc:
                        if is_test_file(rel) and _is_code_file(rel):
                            report.errors.append(
                                SlopFinding(
                                    rule="diff_inspection_failed",
                                    severity="error",
                                    file=rel,
                                    line=0,
                                    snippet=type(exc).__name__,
                                    message=f"Unable to decode workspace file as UTF-8: {exc}",
                                )
                            )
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
                    file_lines = _split_git_lines(text)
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
        suffix = Path(rel_path).suffix.lower()
        has_added_python_test = suffix == ".py" and any(
            _RE_PY_TEST_DEF.match(
                line.removeprefix("\ufeff") if line_num == 1 else line
            )
            for line_num, line in lines_with_nums
        )
        is_javascript_test = suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
        post_image_lines = None
        if is_test_file(rel_path) and (has_added_python_test or is_javascript_test):
            try:
                if include_working_tree:
                    post_image_bytes = (workspace_path / rel_path).read_bytes()
                else:
                    source_res = subprocess.run(
                        ["git", "show", f"HEAD:{rel_path}"],
                        cwd=str(workspace_path),
                        capture_output=True,
                        timeout=10,
                    )
                    if source_res.returncode != 0:
                        stderr = source_res.stderr.decode(
                            "utf-8", errors="replace"
                        ).strip()
                        raise RuntimeError(
                            f"git show HEAD:{rel_path} exited {source_res.returncode}: {stderr}"
                        )
                    post_image_bytes = source_res.stdout
                post_image_lines = _split_git_lines(post_image_bytes.decode("utf-8"))
            except (
                OSError,
                UnicodeDecodeError,
                subprocess.SubprocessError,
                RuntimeError,
            ) as exc:
                report.errors.append(
                    SlopFinding(
                        rule="diff_inspection_failed",
                        severity="error",
                        file=rel_path,
                        line=0,
                        snippet=type(exc).__name__,
                        message=f"Unable to inspect post-image test file: {type(exc).__name__}: {exc}",
                    )
                )
        _scan_added_lines(rel_path, lines_with_nums, report, post_image_lines)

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
