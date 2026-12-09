"""Zero-token deterministic anti-slop gate and diff hygiene scorecard for Zero Factory."""

from __future__ import annotations

import ast
import codecs
import fnmatch
import hashlib
import io
import os
import re
import sqlite3
import subprocess
import tempfile
import tokenize
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import chain, pairwise
from pathlib import Path

from .config import DEFAULT_MAX_DIFF_LINES, _d, _log, get_db_path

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

_RE_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_PATCH_DIFF_ARGS = (
    "-c",
    "diff.suppressBlankEmpty=false",
    "-c",
    "diff.interHunkContext=0",
    "diff",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-relative",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--submodule=short",
    "--ignore-submodules=none",
    "--find-renames=50%",
)
_REGULAR_GIT_MODES = {b"100644", b"100755"}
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
# A malformed header may lack its parentheses; explicit continuations can
# still put `def` and the test name on different physical lines.
_RE_PLAUSIBLE_PY_TEST_DEF = re.compile(
    r"^[ \t\f]*(?:async(?:[ \t\f]|\\\n)+)?def(?:[ \t\f]|\\\n)+test_",
    re.MULTILINE,
)
_RE_PY_BLOCK_BOUNDARY = re.compile(r"^(\s*)(?:(?:async\s+)?def\s+|class\s+)")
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
DEFAULT_UNTESTED_PROD_LINE_THRESHOLD = 20

_DIFF_BUDGET_SETTING_KEY = "max_diff_lines"
_DIFF_BUDGET_ENV_VAR = "ZEROFACTORY_MAX_DIFF_LINES"


def resolve_max_diff_lines(db_path: str | Path | None = None) -> tuple[int, str]:
    """Resolve the effective net-LOC diff budget cap and its source.

    Precedence: an explicitly set ``ZEROFACTORY_MAX_DIFF_LINES`` environment
    variable wins (``"environment"``); otherwise the ``max_diff_lines`` global
    setting (``"settings"``); otherwise ``DEFAULT_MAX_DIFF_LINES``
    (``"default"``). A resolved cap of 0 or less disables the budget.
    """
    env_val = os.environ.get(_DIFF_BUDGET_ENV_VAR, "").strip()
    if env_val:
        try:
            return int(env_val), "environment"
        except ValueError:
            _log.warning(
                "Ignoring invalid %s=%r; falling back to the %s setting",
                _DIFF_BUDGET_ENV_VAR,
                env_val,
                _DIFF_BUDGET_SETTING_KEY,
            )
    try:
        path = Path(db_path) if db_path is not None else get_db_path()
        if path.exists():
            conn = sqlite3.connect(str(path), timeout=2.0)
            try:
                row = conn.execute(
                    "SELECT value FROM settings WHERE key = ?",
                    (_DIFF_BUDGET_SETTING_KEY,),
                ).fetchone()
            finally:
                conn.close()
            if row and row[0] is not None and str(row[0]).strip():
                return int(str(row[0]).strip()), "settings"
    except (OSError, ValueError, sqlite3.Error) as exc:
        _log.warning(
            "Failed to read %s setting from %s: %s; falling back to %s (default)",
            _DIFF_BUDGET_SETTING_KEY,
            db_path or "ambient db",
            exc,
            DEFAULT_MAX_DIFF_LINES,
        )
    return DEFAULT_MAX_DIFF_LINES, "default"


def _diagnostic_text(text: str) -> str:
    """Render repository text as printable, UTF-8-safe diagnostic data."""
    if not text or text.isprintable():
        return text
    return "".join(
        char
        if char.isprintable()
        else f"\\x{ord(char) - 0xDC00:02x}"
        if 0xDC80 <= ord(char) <= 0xDCFF
        else ascii(char)[1:-1]
        for char in text
    )


@dataclass
class SlopFinding:
    rule: str
    severity: str  # "error" | "warning"
    file: str
    line: int
    snippet: str
    message: str

    def __post_init__(self) -> None:
        self.file = _diagnostic_text(self.file)
        self.snippet = _diagnostic_text(self.snippet)
        self.message = _diagnostic_text(self.message)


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
    max_diff_cap: int = DEFAULT_MAX_DIFF_LINES
    max_diff_source: str = "default"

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
            norm = tok.replace("\\", "/") if os.name == "nt" else tok
            while norm.startswith("./"):
                norm = norm[2:]
            if not norm:
                continue
            looks_like_path = (
                "/" in norm
                or "\\" in norm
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
    if rel_path == pattern:
        return True
    return rel_path.startswith(pattern.rstrip("/") + "/") or fnmatch.fnmatch(
        rel_path, pattern
    )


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


def _is_code_file(rel_path: str) -> bool:
    return Path(rel_path).suffix.lower() in CODE_EXTENSIONS


def _is_excluded_untracked(rel_path: str) -> bool:
    name = Path(rel_path).name
    if rel_path.startswith("dashboard/dist/"):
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


_PYTHON_CODING_COOKIE = re.compile(br"^[ \t\f]*#.*?coding[:=][ \t]*[-\w.]+")


def _decode_source(
    raw: bytes, rel_path: str, git_encoding: bytes | None = None
) -> str:
    if Path(rel_path).suffix.lower() != ".py":
        return raw.decode("utf-8")
    # Normalize only the lines used for cookie detection, not the decoded
    # source: Git/Python line mapping needs the original terminators.
    lines = re.finditer(br"[^\r\n]*(?:\r\n?|\n|$)", raw)

    def readline() -> bytes:
        match = next(lines, None)
        if match is None:
            return b""
        line = match[0]
        return line[:-1] + b"\n" if line.endswith(b"\r") else line

    try:
        encoding, consumed = tokenize.detect_encoding(readline)
        if git_encoding is None:
            return raw.decode(encoding)
        # Git stores transcoded text in UTF-8 but leaves the source cookie
        # unchanged. Validate an explicit cookie without applying it again.
        if any(_PYTHON_CODING_COOKIE.match(line) for line in consumed):
            declared = codecs.lookup(encoding).name.removesuffix("-sig")
            worktree = git_encoding.decode("ascii")
            try:
                matches = declared == codecs.lookup(worktree).name
            except LookupError:
                matches = _git_single_byte_alias_matches(git_encoding, declared)
            if not matches:
                raise SyntaxError(
                    f"Python source encoding {encoding!r} conflicts with "
                    f"Git working-tree-encoding {worktree!r}"
                )
        return raw.decode("utf-8-sig")
    except LookupError as exc:
        raise SyntaxError(f"Unsupported Python source encoding: {exc}") from exc


def _git_source_attributes(
    workspace: Path, rel_path: str, *, tree: str | None = None, cached: bool = False
) -> dict[bytes, bytes]:
    query = ["-z", "--all", "--", rel_path]
    options = ["--source", tree] if tree is not None else ["--cached"] if cached else []
    attrs = subprocess.run(
        ["git", "check-attr", *options, *query],
        cwd=workspace,
        env=dict(os.environ, LC_ALL="C") if tree is not None else None,
        capture_output=True,
        timeout=5,
    )
    if (
        tree is not None
        and attrs.returncode == 129
        and attrs.stderr.partition(b"\n")[0]
        in (b"error: unknown option `source'", b"error: unknown option 'source'")
    ):
        # Git before 2.40 can read tree attributes through a private index.
        # Do not check out the tree or modify the developer's real index.
        with tempfile.TemporaryDirectory() as scratch:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / "index"))
            env.pop("GIT_ATTR_SOURCE", None)
            private_git = [
                "git",
                "-c",
                "core.splitIndex=false",
                "-c",
                "core.sparseCheckout=false",
            ]
            subprocess.run(
                [*private_git, "read-tree", tree],
                cwd=workspace,
                env=env,
                capture_output=True,
                check=True,
                timeout=5,
            )
            attrs = subprocess.run(
                [*private_git, "check-attr", "--cached", *query],
                cwd=workspace,
                env=env,
                capture_output=True,
                timeout=5,
            )
    attrs.check_returncode()
    fields = iter(attrs.stdout.split(b"\0")[:-1])
    return {name: value for _, name, value in zip(fields, fields, fields, strict=True)}


def _git_worktree_encoding(attrs: dict[bytes, bytes]) -> bytes | None:
    encoding = attrs.get(b"working-tree-encoding")
    if encoding in (b"set", b"unset"):
        raise RuntimeError("true/false are not valid working-tree-encodings")
    return encoding or None


def _git_conversion_options(workspace: Path, *, checkout: bool) -> list[str]:
    keys = (
        r"^core\.(checkroundtripencoding|autocrlf|eol|safecrlf)$"
        if checkout
        else r"^core\.checkroundtripencoding$"
    )
    config = subprocess.run(
        ["git", "config", "--null", "--get-regexp", keys],
        cwd=workspace,
        capture_output=True,
        timeout=5,
    )
    if config.returncode != 1 or config.stderr:
        config.check_returncode()
    options = []
    for entry in config.stdout.split(b"\0")[:-1]:
        key, _, value = os.fsdecode(entry).partition("\n")
        options.extend(("-c", f"{key}={value}"))
    return options


@contextmanager
def _git_text_converter(
    attrs: dict[bytes, bytes], options: list[str], *, index_blob: bytes | None = None
) -> Iterator[Callable[[bytes], tuple[bytes | None, bytes]]]:
    # Reproduce only Git's built-in text transformations, never choose a
    # configured clean command or write into the inspected repository.
    tokens = [b"source.py"]
    for key in (b"working-tree-encoding", b"text", b"crlf", b"eol", b"ident"):
        value = attrs.get(key)
        if value == b"set":
            tokens.append(key)
        elif value == b"unset":
            tokens.append(b"-" + key)
        elif value:
            if not re.fullmatch(br"[!-~]+", value):
                raise RuntimeError(f"Invalid Git attribute value for {os.fsdecode(key)}")
            tokens.append(key + b"=" + value)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ATTR_NOSYSTEM="1",
        LC_ALL="C",
    )
    with tempfile.TemporaryDirectory() as scratch:
        repo = Path(scratch)
        subprocess.run(
            ["git", "init", "--quiet", "--template="],
            cwd=repo,
            env=env,
            capture_output=True,
            check=True,
            timeout=5,
        )
        (repo / ".gitattributes").write_bytes(b" ".join(tokens) + b"\n")
        preserve_index_eol = index_blob is not None and b"\r\n" in index_blob
        if preserve_index_eol:
            # text=auto consults the indexed bytes before stripping CRLF.
            # Seed only the stage-0 blob whose OID matched the diff postimage.
            stored = subprocess.run(
                ["git", "hash-object", "-w", "--no-filters", "--stdin"],
                cwd=repo,
                env=env,
                input=index_blob,
                capture_output=True,
                check=True,
                timeout=5,
            )
            oid = stored.stdout.strip().decode("ascii")
            subprocess.run(
                ["git", "update-index", "--add", "--cacheinfo", f"100644,{oid},source.py"],
                cwd=repo,
                env=env,
                capture_output=True,
                check=True,
                timeout=5,
            )

        def convert(raw: bytes) -> tuple[bytes | None, bytes]:
            if preserve_index_eol:
                # hash-object does not load the index. A scratch add must
                # see the indexed CRLF when deciding whether to normalize.
                (repo / "source.py").write_bytes(raw)
                operation = ["add", "--", "source.py"]
            else:
                operation = ["hash-object", "-w", "--path=source.py", "--stdin"]
            encoded = subprocess.run(
                [
                    "git",
                    "-c",
                    f"core.attributesFile={os.devnull}",
                    *options,
                    *operation,
                ],
                cwd=repo,
                env=env,
                input=None if preserve_index_eol else raw,
                capture_output=True,
                timeout=5,
            )
            if encoded.returncode:
                return None, encoded.stderr
            if preserve_index_eol:
                stored = subprocess.run(
                    ["git", "rev-parse", "--verify", ":source.py"],
                    cwd=repo,
                    env=env,
                    capture_output=True,
                    check=True,
                    timeout=5,
                )
                oid = stored.stdout.strip().decode("ascii")
            else:
                oid = encoded.stdout.strip().decode("ascii")
            return _read_git_blob(repo, oid, env=env), encoded.stderr

        yield convert


def _git_single_byte_alias_matches(git_encoding: bytes, declared: str) -> bool:
    # If Python cannot resolve an iconv alias, compare the complete byte
    # mapping using Git itself. Partial/stateful decoders require more than
    # a byte table and are not guessed from the characters in this file.
    b"".decode(declared)  # Reject non-text codecs.
    decoder = codecs.getincrementaldecoder(declared)(errors="strict")
    initial_state = decoder.getstate()
    valid = bytearray()
    decoded = []
    invalid = []
    for value in range(256):
        byte = bytes((value,))
        decoder.reset()
        try:
            char = decoder.decode(byte)
        except UnicodeDecodeError:
            invalid.append(byte)
            continue
        if len(char) != 1 or decoder.getstate() != initial_state:
            return False
        valid.append(value)
        decoded.append(char)

    attrs = {b"working-tree-encoding": git_encoding}
    with _git_text_converter(attrs, []) as convert:
        if convert(bytes(valid))[0] != "".join(decoded).encode("utf-8"):
            return False
        expected = b"fatal: failed to encode 'source.py' from " + git_encoding + b" to UTF-8"
        for byte in invalid:
            normalized, stderr = convert(byte)
            if normalized is not None or expected not in stderr.splitlines():
                return False
        return True


def _normalize_git_text(
    workspace: Path,
    raw: bytes,
    attrs: dict[bytes, bytes],
    *,
    checkout: bool,
    index_blob: bytes | None = None,
) -> bytes:
    options = _git_conversion_options(workspace, checkout=checkout)
    with _git_text_converter(attrs, options, index_blob=index_blob) as convert:
        normalized, stderr = convert(raw)
        if normalized is None:
            raise RuntimeError(stderr.decode("utf-8", "surrogateescape").strip())
        return normalized


def _matches_checkout_normalization(
    workspace: Path,
    rel_path: str,
    attrs: dict[bytes, bytes],
    blob: bytes,
    *,
    require_change: bool,
) -> bool:
    # An index entry records the blob, not the attributes that produced it.
    # Use unstaged attributes only with byte-for-byte checkout evidence.
    path = workspace / rel_path
    try:
        if path.is_symlink() or not path.is_file():
            return False
        raw = path.read_bytes()
        if raw == blob:
            if require_change:
                return False
            if _git_worktree_encoding(attrs) is None:
                return True
        return _normalize_git_text(workspace, raw, attrs, checkout=True, index_blob=blob) == blob
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False


def _read_git_blob(
    workspace: Path, object_name: str, env: dict[str, str] | None = None
) -> bytes:
    result = subprocess.run(
        ["git", "cat-file", "blob", object_name],
        cwd=str(workspace),
        env=env,
        capture_output=True,
        timeout=5,
    )
    if result.returncode:
        raise RuntimeError(
            f"git cat-file blob {object_name} failed with status {result.returncode}"
        )
    return result.stdout


def _index_blob_oid(workspace: Path, rel_path: str) -> bytes | None:
    index = subprocess.run(
        ["git", "--literal-pathspecs", "ls-files", "--stage", "-z", "--", rel_path],
        cwd=str(workspace),
        capture_output=True,
        timeout=5,
    )
    if index.returncode:
        raise RuntimeError(f"git ls-files --stage failed with status {index.returncode}")
    metadata, _, path = index.stdout.removesuffix(b"\0").partition(b"\t")
    fields = metadata.split()
    if path == os.fsencode(rel_path) and len(fields) == 3 and fields[2] == b"0":
        return fields[1]
    return None


def _is_unstored_worktree_blob(
    workspace: Path, oid: bytes, rel_path: str, local_env: dict[str, str]
) -> bool | None:
    """Distinguish a synthetic hash from an index hash, or an inconclusive probe."""
    missing = subprocess.run(
        ["git", "cat-file", "--batch-check"],
        cwd=str(workspace),
        env=local_env,
        input=oid + b"\n",
        capture_output=True,
        timeout=5,
    )
    stderr = missing.stderr.removesuffix(
        b"warning: lazy fetching disabled; some objects may not be available\n"
    )
    if missing.returncode or stderr or missing.stdout != oid + b" missing\n":
        return None
    # Rename detection can hash dirty files without storing the result. An
    # index entry that references this hash, however, must have a real blob.
    index_oid = _index_blob_oid(workspace, rel_path)
    if index_oid is None:
        raise RuntimeError("Git index entry unavailable for diff postimage")
    return index_oid != oid


@dataclass
class _DiffPostImage:
    old_oid: bytes | None
    new_oid: bytes | None
    may_have_unstored_oid: bool
    added: list[tuple[int, bytes]] = field(default_factory=list)
    deleted: set[int] = field(default_factory=set)

    def decode(
        self, raw: bytes, workspace: Path, rel_path: str, include_working_tree: bool
    ) -> str:
        if not rel_path.lower().endswith(".py"):
            return _decode_source(raw, rel_path)
        if not include_working_tree:
            encoding = _git_worktree_encoding(
                _git_source_attributes(workspace, rel_path, tree="HEAD")
            )
        else:
            checkout_attrs = _git_source_attributes(workspace, rel_path)
            encoding = _git_worktree_encoding(checkout_attrs)
            if self.new_oid is not None:
                # A combined diff can contain staged bytes instead of the
                # current worktree's clean-converted bytes.
                staged = _git_worktree_encoding(
                    _git_source_attributes(workspace, rel_path, cached=True)
                )
                if (
                    staged != encoding
                    and _index_blob_oid(workspace, rel_path) == self.new_oid
                ):
                    if staged is not None and encoding is not None:
                        # Both declarations expect UTF-8; prefer a coherent
                        # indexed declaration over a merely possible checkout.
                        try:
                            return _decode_source(raw, rel_path, staged)
                        except SyntaxError:
                            if not _matches_checkout_normalization(
                                workspace, rel_path, checkout_attrs, raw, require_change=False
                            ):
                                raise
                    elif not _matches_checkout_normalization(
                        workspace, rel_path, checkout_attrs, raw, require_change=staged is None
                    ):
                        encoding = staged
        return _decode_source(raw, rel_path, encoding)

    def read(self, workspace: Path, rel_path: str) -> bytes:
        if self.new_oid is not None:
            oid = self.new_oid.decode("ascii")
            if not self.may_have_unstored_oid:
                return _read_git_blob(workspace, oid)
            # A worktree-only hash was never sent to a promisor remote.
            # Only allow fetching after proving the index references it.
            local_env = dict(os.environ, GIT_NO_LAZY_FETCH="1", LC_ALL="C")
            try:
                return _read_git_blob(workspace, oid, env=local_env)
            except RuntimeError:
                unstored = _is_unstored_worktree_blob(
                    workspace, self.new_oid, rel_path, local_env
                )
                if unstored is None:
                    raise
                if not unstored:
                    return _read_git_blob(workspace, oid)

        # The patch already contains Git's clean-converted worktree bytes.
        # Fill its unchanged spans from the old blob rather than re-reading
        # the worktree or running a configured clean filter a second time.
        old = (
            _read_git_blob(workspace, self.old_oid.decode("ascii"))
            if self.old_oid is not None
            else b""
        )
        unchanged = (
            line
            for number, line in enumerate(io.BytesIO(old), 1)
            if number not in self.deleted
        )
        result = io.BytesIO()
        next_line = 1
        for number, payload in self.added:
            while next_line < number:
                line = next(unchanged, None)
                if line is None:
                    raise RuntimeError("Git patch is missing postimage lines")
                result.write(line)
                next_line += 1
            result.write(payload)
            next_line += 1
        result.writelines(unchanged)
        data = result.getvalue()
        if self.new_oid is not None:
            header = f"blob {len(data)}\0".encode("ascii")
            digest = (
                hashlib.sha1(header, usedforsecurity=False)
                if len(self.new_oid) == 40
                else hashlib.sha256(header)
            )
            digest.update(data)
            if digest.hexdigest().encode("ascii") != self.new_oid:
                raise RuntimeError("Reconstructed Git postimage does not match its hash")
        return data

    def unchanged_lines(self, old: bytes, added: set[int]) -> dict[int, int]:
        # -U0 omits context, but every line not added or deleted is an
        # unchanged anchor in this same patch. Don't run the diff again.
        old_count = old.count(b"\n") + bool(old and not old.endswith(b"\n"))
        new_line = 1
        mapping = {}
        for old_line in range(1, old_count + 1):
            if old_line in self.deleted:
                continue
            while new_line in added:
                new_line += 1
            mapping[old_line] = new_line
            new_line += 1
        return mapping


def _git_paths(raw: bytes) -> Iterator[str]:
    for path in raw.split(b"\0"):
        if path:
            yield os.fsdecode(path)


def _raw_diff_entries(
    raw: bytes,
) -> Iterator[tuple[bytes, bytes, bytes, bytes, bytes, str, str]]:
    """Read NUL-delimited --raw records preceding the patch."""
    if not raw:
        return
    fields = iter(raw.removesuffix(b"\0").split(b"\0"))
    for header in fields:
        old_mode, new_mode, old_oid, new_oid, status = header[1:].split()
        old_path = os.fsdecode(next(fields))
        new_path = os.fsdecode(next(fields)) if status[:1] in (b"R", b"C") else old_path
        yield old_mode, new_mode, old_oid, new_oid, status[:1], old_path, new_path


def _diff_header_path(header: bytes) -> str | None:
    # Git appends a tab to ---/+++ names containing spaces, inside or outside
    # C quotes. All literal tabs in names are C-quoted.
    path = header.removesuffix(b"\t")
    if path == b"/dev/null":
        return None
    if path.startswith(b'"'):
        path = codecs.escape_decode(path[1:-1])[0]
    return os.fsdecode(path[2:])  # explicit a/ or b/ prefix


def _patch_hunk_lines(
    patch: bytes,
) -> Iterator[tuple[str | None, str | None, int, int | None, int | None, bytes]]:
    """Yield payload with its original line ending and exact hunk coordinates."""
    old_path = new_path = None
    old_line = new_line = old_remaining = new_remaining = hunk = 0
    for raw, following in pairwise(chain(io.BytesIO(patch), (b"",))):
        line = raw.removesuffix(b"\n")
        if old_remaining or new_remaining:
            marker = line[:1]
            if marker in (b"+", b"-", b" "):
                pre = old_line if marker != b"+" else None
                post = new_line if marker != b"-" else None
                if pre is not None:
                    old_line += 1
                    old_remaining -= 1
                if post is not None:
                    new_line += 1
                    new_remaining -= 1
                payload = line[1:] if following.startswith(b"\\ ") else raw[1:]
                yield old_path, new_path, hunk, pre, post, payload
            continue  # "\ No newline at end of file" is not payload
        if line.startswith(b"diff --git "):
            old_path = new_path = None
        elif line.startswith(b"--- "):
            old_path = _diff_header_path(line[4:])
        elif line.startswith(b"+++ "):
            new_path = _diff_header_path(line[4:])
        elif match := _RE_HUNK.match(line):
            old_start, old_count, new_start, new_count = match.groups()
            old_line, new_line = int(old_start), int(new_start)
            old_remaining = int(old_count or b"1")
            new_remaining = int(new_count or b"1")
            hunk += 1


def _suite_end_line(statements: list[ast.stmt], fallback: int) -> int:
    return max(
        (
            getattr(statement, "end_lineno", statement.lineno)
            for statement in statements
        ),
        default=fallback,
    )


def _normalize_python_source(source: str) -> str:
    return source.replace("\r\n", "\n").replace("\r", "\n")


def _is_non_test_python_fixture(rel_path: str, source: str) -> bool:
    path = Path(rel_path)
    return (
        any(part.lower() == "fixtures" for part in path.parts[:-1])
        and not is_test_file(path.name)
        and not _RE_PLAUSIBLE_PY_TEST_DEF.search(
            _normalize_python_source(source.removeprefix("\ufeff"))
        )
    )


def _python_git_changed_lines(
    source: str, changed_lines_by_hunk: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Translate Git's LF-delimited line numbers to Python physical lines."""
    source_lines = source.split("\n")
    if source.endswith("\n"):
        source_lines.pop()
    git_line_ranges: list[tuple[int, int]] = []
    next_source_line = 1
    for line in source_lines:
        lone_crs = line.count("\r") - line.endswith("\r")
        line_end = next_source_line + lone_crs
        git_line_ranges.append((next_source_line, line_end))
        next_source_line = line_end + 1

    translated: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for hunk, git_line in changed_lines_by_hunk:
        if 1 <= git_line <= len(git_line_ranges):
            first, last = git_line_ranges[git_line - 1]
            for source_line in range(first, last + 1):
                change = (hunk, source_line)
                if change not in seen:
                    seen.add(change)
                    translated.append(change)
    return translated


def _tokenize_python(source: str) -> list[tokenize.TokenInfo]:
    return list(tokenize.generate_tokens(io.StringIO(source).readline))


@dataclass(frozen=True)
class _PythonTokenIndex:
    tokens: list[tokenize.TokenInfo]
    positions: dict[tuple[int, int], int]
    next_colons: list[int | None]
    by_keyword: dict[str, list[tuple[int, int, int]]]
    decorator_markers: dict[int, list[tuple[int, int]]]


def _index_python_tokens(source: str) -> _PythonTokenIndex:
    """Index token positions and logical-header endings in linear time."""
    tokens = _tokenize_python(source)
    positions: dict[tuple[int, int], int] = {}
    by_keyword: dict[str, list[tuple[int, int, int]]] = {}
    decorator_markers: dict[int, list[tuple[int, int]]] = {}
    depths: list[int] = []
    lambda_stacks: dict[int, list[int]] = {}
    lambda_colons: set[int] = set()
    delimiter_depth = 0

    for index, token in enumerate(tokens):
        positions[token.start] = index
        if token.type == tokenize.OP and token.string == "@":
            decorator_markers.setdefault(token.start[1], []).append(
                (token.start[0], index)
            )
        if token.type == tokenize.NAME:
            by_keyword.setdefault(token.string, []).append(
                (token.start[0], token.start[1], index)
            )
        depths.append(delimiter_depth)
        if token.type == tokenize.NAME and token.string == "lambda":
            lambda_stacks.setdefault(delimiter_depth, []).append(index)
        elif token.type == tokenize.OP:
            if token.string == ":":
                stack = lambda_stacks.get(delimiter_depth)
                if stack:
                    stack.pop()
                    lambda_colons.add(index)
            elif token.string in "([{":
                delimiter_depth += 1
            elif token.string in ")]}":
                delimiter_depth -= 1

    next_by_depth: dict[int, int] = {}
    next_colons: list[int | None] = [None] * len(tokens)
    for index in range(len(tokens) - 1, -1, -1):
        depth = depths[index]
        next_colons[index] = next_by_depth.get(depth)
        token = tokens[index]
        if (
            index not in lambda_colons
            and token.type == tokenize.OP
            and token.string == ":"
        ):
            next_by_depth[depth] = index

    return _PythonTokenIndex(
        tokens, positions, next_colons, by_keyword, decorator_markers
    )


def _logical_header_anchor(
    token_index: _PythonTokenIndex, start_index: int
) -> tuple[int, ...] | None:
    """Return every physical line of a compound statement's logical header."""
    colon_index = token_index.next_colons[start_index]
    if colon_index is None:
        return None
    start_line = token_index.tokens[start_index].start[0]
    return tuple(range(start_line, token_index.tokens[colon_index].end[0] + 1))


def _header_anchor_at(
    token_index: _PythonTokenIndex,
    line: int,
    column: int,
    keywords: tuple[str, ...],
) -> tuple[int, ...] | None:
    index = token_index.positions.get((line, column))
    if index is None:
        return None
    token = token_index.tokens[index]
    if token.type == tokenize.NAME and token.string in keywords:
        return _logical_header_anchor(token_index, index)
    return None


def _statement_header_anchor(
    token_index: _PythonTokenIndex, node: ast.AST
) -> tuple[int, ...] | None:
    keywords: tuple[str, ...]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        keywords = ("async", "def")
    elif isinstance(node, ast.ClassDef):
        keywords = ("class",)
    elif isinstance(node, ast.If):
        keywords = ("if", "elif")
    elif isinstance(node, ast.For):
        keywords = ("for",)
    elif isinstance(node, ast.AsyncFor):
        keywords = ("async",)
    elif isinstance(node, ast.While):
        keywords = ("while",)
    elif isinstance(node, ast.With):
        keywords = ("with",)
    elif isinstance(node, ast.AsyncWith):
        keywords = ("async",)
    elif isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
        keywords = ("try",)
    elif isinstance(node, ast.Match):
        keywords = ("match",)
    elif isinstance(node, ast.ExceptHandler):
        keywords = ("except",)
    else:
        return None
    return _header_anchor_at(token_index, node.lineno, node.col_offset, keywords)


def _suite_header_anchor(
    token_index: _PythonTokenIndex,
    after_line: int,
    suite: list[ast.stmt],
    keywords: tuple[str, ...],
    *,
    column: int | None = None,
    min_column: int | None = None,
) -> tuple[int, ...] | None:
    """Find a complete tokenized branch header immediately preceding a suite."""
    if not suite:
        return None
    first_line = suite[0].lineno
    first_index: int | None = None
    for keyword in keywords:
        entries = token_index.by_keyword.get(keyword, ())
        start = bisect_left(entries, (after_line + 1, 0, 0))
        end = bisect_left(entries, (first_line + 1, 0, 0))
        for candidate in range(start, end):
            line, token_column, index = entries[candidate]
            if column is not None and token_column != column:
                continue
            if min_column is not None and token_column < min_column:
                continue
            if first_index is None or index < first_index:
                first_index = index
            break
    if first_index is None:
        return None
    return _logical_header_anchor(token_index, first_index)


def _is_pytest_helper(node: ast.AST, names: set[str]) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "pytest"
        and node.func.attr in names
    )


def _python_assertion_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id.startswith("assert_")
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr.startswith("assert_"):
        return True
    if (
        func.attr.startswith("assert")
        and isinstance(func.value, ast.Name)
        and func.value.id == "self"
    ):
        return True
    if isinstance(func.value, ast.Name) and func.value.id == "pytest":
        return func.attr in {"raises", "warns", "deprecated_call", "fail"}
    if func.attr.startswith(("to_", "not_to_")) and isinstance(func.value, ast.Call):
        callee = func.value.func
        if (isinstance(callee, ast.Name) and callee.id == "expect") or (
            isinstance(callee, ast.Attribute) and callee.attr == "expect"
        ):
            return True
    return func.attr == "match" and _is_pytest_helper(func.value, {"raises"})


def _python_function_has_assertion(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    added_lines: set[int] | None = None,
) -> bool:
    """Return whether the function body has an assertion on an added line."""
    pending = list(reversed(function.body))
    while pending:
        node = pending.pop()
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and node.name.startswith("test_"):
            continue
        if isinstance(node, ast.Assert):
            if added_lines is None or node.lineno in added_lines:
                return True
        if isinstance(node, ast.Call) and _python_assertion_call(node):
            # The call begins at its receiver, which may be added while the
            # assertion method/name remains unchanged on a later line.
            assertion_line = getattr(node.func, "end_lineno", node.func.lineno)
            if added_lines is None or assertion_line in added_lines:
                return True
        pending.extend(reversed(list(ast.iter_child_nodes(node))))
    return False


def _python_function_has_added_body_line(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    added_body_lines: list[int],
    token_index: _PythonTokenIndex,
) -> bool:
    if not function.body:
        return False

    def statement_body_start(statement: ast.stmt) -> int:
        decorators = getattr(statement, "decorator_list", ())
        if not decorators:
            return statement.lineno
        markers = token_index.decorator_markers.get(statement.col_offset, ())
        start_lines = []
        for decorator in decorators:
            marker_index = (
                bisect_right(markers, (decorator.lineno, len(token_index.tokens))) - 1
            )
            start_lines.append(
                markers[marker_index][0] if marker_index >= 0 else decorator.lineno
            )
        return min(start_lines)

    body_start = min(statement_body_start(statement) for statement in function.body)
    body_end = max(
        getattr(statement, "end_lineno", statement.lineno)
        for statement in function.body
    )
    candidate = bisect_left(added_body_lines, body_start)
    return candidate < len(added_body_lines) and added_body_lines[candidate] <= body_end


PythonScopeComponent = tuple[str, str, tuple[int, ...], tuple[int, ...] | None]
PythonScopeAnchor = tuple[PythonScopeComponent, ...]
PythonTestDefinition = tuple[str, PythonScopeAnchor, bool | None, tuple[int, ...], bool]


def _python_test_definitions(
    source: str,
    added_lines: set[int] | None = None,
    scope_lines: set[int] | None = None,
) -> dict[int, PythonTestDefinition]:
    """Parse tests once, recording anchored lexical scopes and assertion syntax."""
    normalized_source = _normalize_python_source(source.removeprefix("\ufeff"))
    tree = ast.parse(normalized_source)
    tokens = _index_python_tokens(normalized_source)
    source_lines = normalized_source.split("\n")
    comment_columns = {
        token.start[0]: token.start[1]
        for token in tokens.tokens
        if token.type == tokenize.COMMENT
    }
    added_body_lines = (
        sorted(
            line
            for line in added_lines
            if 1 <= line <= len(source_lines)
            and source_lines[line - 1].strip()
            and comment_columns.get(line)
            != len(source_lines[line - 1]) - len(source_lines[line - 1].lstrip())
        )
        if added_lines is not None
        else None
    )
    definitions: dict[int, PythonTestDefinition] = {}
    scope_records: list[tuple[int | None, PythonScopeComponent]] = []
    pending: list[tuple[ast.AST, int | None]] = [(tree, None)]

    def child_scope(parent: int | None, component: PythonScopeComponent) -> int:
        scope_records.append((parent, component))
        return len(scope_records) - 1

    def materialize_scope(scope: int | None) -> PythonScopeAnchor:
        path: list[PythonScopeComponent] = []
        while scope is not None:
            scope, component = scope_records[scope]
            path.append(component)
        path.reverse()
        return tuple(path)

    def push_suite(statements: list[ast.stmt], scope: int | None) -> None:
        pending.extend((statement, scope) for statement in reversed(statements))

    while pending:
        node, scope = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                has_assertion = _python_function_has_assertion(node)
                if added_lines is None:
                    assertion_status: bool | None = has_assertion
                elif added_body_lines and _python_function_has_added_body_line(
                    node, added_body_lines, tokens
                ):
                    assertion_status = has_assertion and _python_function_has_assertion(
                        node, added_lines
                    )
                else:
                    assertion_status = None
                test_scope = (
                    materialize_scope(scope)
                    if scope_lines is None or node.lineno in scope_lines
                    else ()
                )
                definitions[node.lineno] = (
                    node.name,
                    test_scope,
                    assertion_status,
                    tuple(
                        statement.lineno
                        for statement in node.body
                        if not isinstance(statement, ast.Pass)
                    )
                    if any(component[0] == "ClassDef" for component in test_scope)
                    else (),
                    has_assertion,
                )
            owner = _statement_header_anchor(tokens, node) or ()
            function_scope = child_scope(
                scope, (type(node).__name__, node.name, owner, None)
            )
            push_suite(node.body, function_scope)
            continue
        if isinstance(node, ast.ClassDef):
            owner = _statement_header_anchor(tokens, node) or ()
            class_scope = child_scope(scope, ("ClassDef", node.name, owner, None))
            push_suite(node.body, class_scope)
            continue
        if isinstance(node, ast.If):
            owner = _statement_header_anchor(tokens, node) or ()
            body_scope = child_scope(scope, ("If", "body", owner, None))
            push_suite(node.body, body_scope)
            if node.orelse:
                branch = (
                    _suite_header_anchor(
                        tokens,
                        _suite_end_line(node.body, node.lineno),
                        node.orelse,
                        ("else", "elif"),
                        column=node.col_offset,
                    )
                    or ()
                )
                orelse_scope = child_scope(scope, ("If", "orelse", owner, branch))
                push_suite(node.orelse, orelse_scope)
            continue
        if isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            try_kind = type(node).__name__
            owner = _statement_header_anchor(tokens, node) or ()
            try_scope = child_scope(scope, (try_kind, "body", owner, None))
            push_suite(node.body, try_scope)
            for handler in reversed(node.handlers):
                branch = _statement_header_anchor(tokens, handler) or ()
                handler_scope = child_scope(scope, (try_kind, "handler", owner, branch))
                push_suite(handler.body, handler_scope)
            if node.orelse:
                previous = node.handlers[-1].body if node.handlers else node.body
                branch = (
                    _suite_header_anchor(
                        tokens,
                        _suite_end_line(previous, node.lineno),
                        node.orelse,
                        ("else",),
                        column=node.col_offset,
                    )
                    or ()
                )
                else_scope = child_scope(scope, (try_kind, "else", owner, branch))
                push_suite(node.orelse, else_scope)
            if node.finalbody:
                previous = node.orelse or (
                    node.handlers[-1].body if node.handlers else node.body
                )
                branch = (
                    _suite_header_anchor(
                        tokens,
                        _suite_end_line(previous, node.lineno),
                        node.finalbody,
                        ("finally",),
                        column=node.col_offset,
                    )
                    or ()
                )
                finally_scope = child_scope(scope, (try_kind, "finally", owner, branch))
                push_suite(node.finalbody, finally_scope)
            continue
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            loop_kind = type(node).__name__
            owner = _statement_header_anchor(tokens, node) or ()
            body_scope = child_scope(scope, (loop_kind, "body", owner, None))
            push_suite(node.body, body_scope)
            if node.orelse:
                branch = (
                    _suite_header_anchor(
                        tokens,
                        _suite_end_line(node.body, node.lineno),
                        node.orelse,
                        ("else",),
                        column=node.col_offset,
                    )
                    or ()
                )
                else_scope = child_scope(scope, (loop_kind, "else", owner, branch))
                push_suite(node.orelse, else_scope)
            continue
        if isinstance(node, (ast.With, ast.AsyncWith)):
            owner = _statement_header_anchor(tokens, node) or ()
            with_kind = type(node).__name__
            with_scope = child_scope(scope, (with_kind, "body", owner, None))
            push_suite(node.body, with_scope)
            continue
        if isinstance(node, ast.Match):
            owner = _statement_header_anchor(tokens, node) or ()
            after_line = owner[-1] if owner else node.lineno
            case_anchors: list[tuple[ast.match_case, tuple[int, ...]]] = []
            for case in node.cases:
                branch = (
                    _suite_header_anchor(
                        tokens,
                        after_line,
                        case.body,
                        ("case",),
                        min_column=node.col_offset + 1,
                    )
                    or ()
                )
                case_anchors.append((case, branch))
                after_line = _suite_end_line(case.body, after_line)
            for case, branch in reversed(case_anchors):
                case_scope = child_scope(scope, ("Match", "case", owner, branch))
                push_suite(case.body, case_scope)
            continue
        pending.extend(
            (child, scope) for child in reversed(list(ast.iter_child_nodes(node)))
        )
    return definitions


def _python_test_definition_hunks(
    source: str, changed_lines_by_hunk: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Map changed logical test headers to their AST definition line and hunk."""
    normalized_source = _normalize_python_source(source.removeprefix("\ufeff"))
    tree = ast.parse(normalized_source)
    tokens = _index_python_tokens(normalized_source)
    hunks_by_line: dict[int, set[int]] = {}
    for hunk, line in _python_git_changed_lines(source, changed_lines_by_hunk):
        hunks_by_line.setdefault(line, set()).add(hunk)

    definitions: list[tuple[int, int]] = []
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                header = _statement_header_anchor(tokens, node) or ()
                for hunk in sorted(
                    {hunk for line in header for hunk in hunks_by_line.get(line, ())}
                ):
                    definitions.append((hunk, node.lineno))
        pending.extend(ast.iter_child_nodes(node))
    return definitions


def _paired_python_test_lines(
    base_source: str,
    post_definitions: dict[int, PythonTestDefinition],
    deleted_defs: list[tuple[int, int]],
    added_defs: list[tuple[int, int]],
    unchanged_line_mapping: dict[int, int],
) -> dict[int, bool]:
    """Return assertion statuses for tests with a uniquely anchored preimage."""
    post_to_pre: dict[int, int] = {}
    ambiguous_post_lines: set[int] = set()
    for old_line, new_line in unchanged_line_mapping.items():
        if new_line in post_to_pre:
            ambiguous_post_lines.add(new_line)
        else:
            post_to_pre[new_line] = old_line
    for new_line in ambiguous_post_lines:
        post_to_pre.pop(new_line)

    candidate_lines = {line for _, line in added_defs}
    base_scope_lines = {line for _, line in deleted_defs} | {
        post_to_pre[line] for line in candidate_lines if line in post_to_pre
    }
    base_definitions = _python_test_definitions(
        base_source, scope_lines=base_scope_lines
    )

    def test_key(
        definition: PythonTestDefinition | None, postimage: bool
    ) -> tuple[str, PythonScopeAnchor] | None:
        if definition is None:
            return None

        def map_anchor(anchor: tuple[int, ...]) -> tuple[int, ...] | None:
            if not anchor:
                return None
            if not postimage:
                return anchor
            if any(line not in post_to_pre for line in anchor):
                return None
            return tuple(post_to_pre[line] for line in anchor)

        name, scope, _, _, _ = definition
        mapped: list[PythonScopeComponent] = []
        for kind, branch, owner, branch_anchor in scope:
            if not owner:
                return None
            if kind == "ClassDef":
                # Identify a surviving class by its declaration, not its name.
                # Two rewritten declarations require independent body evidence.
                line = owner[0]
                if postimage:
                    anchor = post_to_pre.get(line)
                else:
                    anchor = line if line in unchanged_line_mapping else None
                mapped.append((kind, "", (anchor,) if anchor is not None else (), None))
                continue
            mapped_owner = map_anchor(owner)
            if mapped_owner is None:
                return None
            mapped_branch = (
                map_anchor(branch_anchor) if branch_anchor is not None else None
            )
            if branch_anchor is not None and mapped_branch is None:
                return None
            mapped.append((kind, branch, mapped_owner, mapped_branch))
        return name, tuple(mapped)

    old_keys = {
        line: test_key(base_definitions.get(line), False) for line in base_scope_lines
    }
    new_keys = {
        line: test_key(post_definitions.get(line), True) for line in candidate_lines
    }
    candidates = {
        (old_line, new_line)
        for new_line, new_key in new_keys.items()
        if new_key is not None
        and (old_line := post_to_pre.get(new_line)) is not None
        and old_keys.get(old_line) == new_key
    }

    old_by_hunk: dict[tuple[int, str, PythonScopeAnchor], list[int]] = {}
    new_by_hunk: dict[tuple[int, str, PythonScopeAnchor], list[int]] = {}
    for hunk, line in deleted_defs:
        key = old_keys[line]
        if key is not None and line not in unchanged_line_mapping:
            old_by_hunk.setdefault((hunk, *key), []).append(line)
    for hunk, line in added_defs:
        key = new_keys[line]
        if (
            key is not None
            and line not in post_to_pre
            and line not in ambiguous_post_lines
        ):
            new_by_hunk.setdefault((hunk, *key), []).append(line)
    for key, new_lines in new_by_hunk.items():
        old_lines = old_by_hunk.get(key, [])
        if len(old_lines) == len(new_lines) == 1:
            candidates.add((old_lines[0], new_lines[0]))

    old_matches: dict[int, set[int]] = {}
    new_matches: dict[int, set[int]] = {}
    for old_line, new_line in candidates:
        old_matches.setdefault(old_line, set()).add(new_line)
        new_matches.setdefault(new_line, set()).add(old_line)

    statuses: dict[int, bool] = {}
    for old_line, new_line in candidates:
        if len(old_matches[old_line]) != 1 or len(new_matches[new_line]) != 1:
            continue
        _, old_scope, _, old_body, old_assertion = base_definitions[old_line]
        _, new_scope, _, new_body, new_assertion = post_definitions[new_line]
        if any(
            kind == "ClassDef"
            and (old_owner[0] not in unchanged_line_mapping or old_name != new_name)
            for (kind, old_name, old_owner, _), (_, new_name, _, _) in zip(
                old_scope, new_scope
            )
        ):
            old_body_lines = set(old_body)
            if not any(post_to_pre.get(line) in old_body_lines for line in new_body):
                continue
        statuses[new_line] = new_assertion or not old_assertion
    return statuses


def _inspection_error(report: DiffHygieneReport, rel_path: str, exc: Exception) -> None:
    report.errors.append(
        SlopFinding(
            "diff_inspection_failed",
            "error",
            rel_path,
            0,
            "",
            f"{type(exc).__name__}: {exc}",
        )
    )


def _scan_added_lines(
    rel_path: str,
    lines_with_nums: list[tuple[int, str]],
    report: DiffHygieneReport,
    python_test_statuses: dict[int, bool] | None = None,
    display_lines: list[str] | None = None,
) -> None:
    if not _is_code_file(rel_path):
        return

    test_file = is_test_file(rel_path)
    suffix = Path(rel_path).suffix.lower()
    is_python = suffix == ".py"
    is_js_ts = suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
    prev_was_except = False
    prev_line_num = -1

    def snippet_at(line: int, fallback: str) -> str:
        if display_lines is not None and 0 < line <= len(display_lines):
            return display_lines[line - 1].strip()[:120]
        return fallback[:120]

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
                        snippet=snippet_at(active_test_line, active_test_snippet),
                        message="Newly added test function contains no assertions; add behavioural assertions.",
                    )
                )
            active_test_line = 0
            active_has_body = False
            active_has_assert = False

        added_line_numbers = {line_num for line_num, _ in lines_with_nums}
        if is_python and python_test_statuses is not None:
            for test_line, has_assert in python_test_statuses.items():
                if has_assert is False and test_line not in added_line_numbers:
                    report.errors.append(
                        SlopFinding(
                            rule="assertion_free_test",
                            severity="error",
                            file=rel_path,
                            line=test_line,
                            snippet="",
                            message="Newly added test function contains no assertions; add behavioural assertions.",
                        )
                    )
        for line_num, content in lines_with_nums:
            stripped = content.strip()
            if _RE_TEST_SKIP.search(content):
                report.errors.append(
                    SlopFinding(
                        rule="test_disabled",
                        severity="error",
                        file=rel_path,
                        line=line_num,
                        snippet=snippet_at(line_num, stripped),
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
            if (
                is_python
                and python_test_statuses is not None
                and line_num in python_test_statuses
            ):
                if python_test_statuses[line_num] is False:
                    report.errors.append(
                        SlopFinding(
                            rule="assertion_free_test",
                            severity="error",
                            file=rel_path,
                            line=line_num,
                            snippet=snippet_at(line_num, stripped),
                            message="Newly added test function contains no assertions; add behavioural assertions.",
                        )
                    )
                continue

            candidate_content = (
                content.removeprefix("\ufeff") if line_num == 1 else content
            )
            test_def_m = (
                _RE_PY_TEST_DEF.match(candidate_content)
                if is_python
                else (_RE_JS_TEST_DEF.match(content) if is_js_ts else None)
            )
            if test_def_m:
                if is_python and python_test_statuses is not None:
                    if python_test_statuses.get(line_num) is False:
                        report.errors.append(
                            SlopFinding(
                                rule="assertion_free_test",
                                severity="error",
                                file=rel_path,
                                line=line_num,
                                snippet=snippet_at(line_num, stripped),
                                message="Newly added test function contains no assertions; add behavioural assertions.",
                            )
                        )
                    continue
                _finalize_active_test()
                active_test_line = line_num
                active_test_indent = len(test_def_m.group(1))
                active_test_snippet = stripped
                # Handle single-line JS/Python test blocks that include an assertion on the header line
                if is_js_ts and has_assert_on_line:
                    active_has_body = True
                    active_has_assert = True
                continue

            if active_test_line > 0:
                if not stripped or stripped.startswith(("#", "//", "/*", "*")):
                    continue
                curr_indent = len(content) - len(content.lstrip())
                if is_python:
                    if curr_indent <= active_test_indent and not stripped.startswith(
                        (")", "]", "}")
                    ):
                        _finalize_active_test()
                        continue
                elif is_js_ts:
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
                    snippet=snippet_at(line_num, stripped),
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
                    snippet=snippet_at(line_num, stripped),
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
                    snippet=snippet_at(line_num, stripped),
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
                        snippet=snippet_at(line_num, stripped),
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


_GIT_DIFF_ENCODING_ERRORS = (
    b"error: failed to encode ",
    b"error: BOM is prohibited in ",
    b"error: BOM is required in ",
)


def analyze_workspace_diff(
    workspace_path: Path,
    target_branch: str | None = None,
    include_working_tree: bool = False,
    spec_text: str | None = None,
    skip_untested_check: bool = False,
    db_path: str | Path | None = None,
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
    diff_cmd = [
        "git",
        *_PATCH_DIFF_ARGS,
        "--raw",
        "--no-abbrev",
        "-z",
        "-U0",
        diff_ref,
        "--",
        *EXCLUDED_DIFF_PATHSPECS,
    ]

    raw_diff = b""
    try:
        res = subprocess.run(
            diff_cmd,
            cwd=str(workspace_path),
            env=dict(os.environ, LC_ALL="C"),
            capture_output=True,
            timeout=15,
        )
        if res.returncode == 0:
            # A non-writing conversion can fail while Git emits the original
            # bytes and exits successfully. Those bytes are not UTF-8 blobs.
            encoding_errors = [
                line
                for line in res.stderr.split(b"\n")
                if line.startswith(_GIT_DIFF_ENCODING_ERRORS)
            ]
            if encoding_errors:
                detail = b"\n".join(encoding_errors).decode("utf-8", "surrogateescape")
                _inspection_error(report, "(diff)", RuntimeError(detail))
            else:
                raw_diff = res.stdout
        else:
            stderr = res.stderr.decode("utf-8", "surrogateescape").strip()
            report.errors.append(
                SlopFinding(
                    rule="diff_inspection_failed",
                    severity="error",
                    file="(diff)",
                    line=0,
                    snippet=f"git diff exited {res.returncode}",
                    message=f"Unable to inspect workspace diff: git diff exited with status {res.returncode}. {stderr}",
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
    added_python_changes_by_file: dict[str, list[tuple[int, int]]] = {}
    deleted_python_changes_by_file: dict[str, list[tuple[int, int]]] = {}
    invalid_diff_files: set[str] = set()
    decoded_untracked_tests: dict[str, str] = {}
    post_images: dict[str, _DiffPostImage] = {}
    old_path_by_file: dict[str, str | None] = {}

    # Git prefixes the patch with exact paths and modes in --raw -z format.
    # A type change can emit two distinct patches, so track modes by side.
    raw_entries, _, patch = raw_diff.partition(b"\0\0")
    regular_old_paths: set[str] = set()
    regular_new_paths: set[str] = set()
    old_tests: set[str] = set()
    old_prod: set[str] = set()
    entries = _raw_diff_entries(raw_entries)
    for old_mode, new_mode, old_oid, new_oid, status, old_path, new_path in entries:
        files_seen.add(new_path)
        all_unexcluded_files.add(new_path)
        if old_mode in _REGULAR_GIT_MODES:
            regular_old_paths.add(old_path)
            if is_test_file(old_path):
                old_tests.add(old_path)
            elif _is_code_file(old_path):
                old_prod.add(old_path)
        if new_mode in _REGULAR_GIT_MODES:
            regular_new_paths.add(new_path)
            if _is_code_file(new_path):
                post_images[new_path] = _DiffPostImage(
                    old_oid if old_mode in _REGULAR_GIT_MODES else None,
                    new_oid if new_oid.strip(b"0") else None,
                    include_working_tree and status in (b"A", b"C", b"R"),
                )
            old_path_by_file[new_path] = (
                old_path
                if old_mode in _REGULAR_GIT_MODES and status in (b"M", b"R")
                else None
            )
        file_is_regular = new_mode in _REGULAR_GIT_MODES or (
            new_mode == b"000000" and old_mode in _REGULAR_GIT_MODES
        )
        if file_is_regular:
            if is_test_file(new_path):
                test_files_seen.add(new_path)
            elif _is_code_file(new_path):
                prod_code_files_seen.add(new_path)
            if is_dependency_file(new_path):
                dep_files_seen.add(new_path)

    for old_path, new_path, hunk, pre, post, payload in _patch_hunk_lines(patch):
        if post is not None:
            if pre is not None or new_path is None or new_path not in regular_new_paths:
                continue
            image = post_images.get(new_path)
            if image is not None and (
                image.new_oid is None or image.may_have_unstored_oid
            ):
                image.added.append((post, payload))
            line_text = payload.removesuffix(b"\n").decode("utf-8", "surrogateescape")
            if any(0xDC80 <= ord(char) <= 0xDCFF for char in line_text):
                invalid_diff_files.add(new_path)
            report.added_lines += 1
            if new_path in test_files_seen:
                report.test_lines_added += 1
                if new_path.lower().endswith(".py"):
                    added_python_changes_by_file.setdefault(new_path, []).append(
                        (hunk, post)
                    )
            elif new_path in prod_code_files_seen:
                report.prod_code_lines_added += 1
            added_by_file.setdefault(new_path, []).append((post, line_text))
        elif pre is not None and old_path is not None and old_path in regular_old_paths:
            image = post_images.get(new_path) if new_path is not None else None
            if image is not None:
                image.deleted.add(pre)
            report.deleted_lines += 1
            if old_path in old_tests:
                report.test_lines_deleted += 1
                if (
                    new_path is not None
                    and new_path in test_files_seen
                    and old_path.lower().endswith(".py")
                    and new_path.lower().endswith(".py")
                ):
                    deleted_python_changes_by_file.setdefault(new_path, []).append(
                        (hunk, pre)
                    )
            elif old_path in old_prod:
                report.prod_code_lines_deleted += 1

    decoded_post_images: dict[str, str | None] = {}
    diagnostic_lines: dict[str, list[str]] = {}
    for rel_path in invalid_diff_files:
        if not _is_code_file(rel_path):
            continue
        try:
            image = post_images[rel_path]
            raw = image.read(workspace_path, rel_path)
            source = image.decode(raw, workspace_path, rel_path, include_working_tree)
            decoded_post_images[rel_path] = source
            if rel_path in added_by_file and raw.count(b"\n") == source.count("\n"):
                # Use the real encoding for human-facing snippets only.
                # Diff coordinates and rule matching still use the patch lines.
                diagnostic_lines[rel_path] = source.split("\n")
        except (
            OSError,
            UnicodeError,
            SyntaxError,
            RuntimeError,
            subprocess.SubprocessError,
        ) as exc:
            _inspection_error(report, rel_path, exc)
            decoded_post_images[rel_path] = None

    # Also inspect untracked files during packaging (before `git add .`)
    if include_working_tree:
        try:
            untracked_res = subprocess.run(
                ["git", "ls-files", "-z", "--others", "--exclude-standard"],
                cwd=str(workspace_path),
                capture_output=True,
                timeout=10,
            )
            if untracked_res.returncode == 0:
                for rel in _git_paths(untracked_res.stdout):
                    all_unexcluded_files.add(rel)
                    if rel in regular_new_paths or _is_excluded_untracked(rel):
                        continue
                    fp = workspace_path / rel
                    if not fp.is_file() or fp.is_symlink():
                        continue
                    is_tf = is_test_file(rel)
                    is_python = Path(rel).suffix.lower() == ".py"
                    try:
                        if fp.stat().st_size > 512 * 1024:
                            continue
                        raw_bytes = fp.read_bytes()
                        encoding = (
                            _git_worktree_encoding(_git_source_attributes(workspace_path, rel))
                            if is_python
                            else None
                        )
                        if encoding is not None:
                            raw_bytes = _normalize_git_text(
                                workspace_path,
                                raw_bytes,
                                {b"working-tree-encoding": encoding},
                                checkout=False,
                            )
                        if b"\x00" in raw_bytes[:1024]:
                            continue
                        text = (
                            _decode_source(raw_bytes, rel, encoding)
                            if is_tf and is_python
                            else raw_bytes.decode("utf-8", errors="replace")
                        )
                    except Exception as exc:
                        if is_python:
                            _inspection_error(report, rel, exc)
                            files_seen.add(rel)
                            if is_tf:
                                test_files_seen.add(rel)
                        continue
                    files_seen.add(rel)
                    is_prod = _is_code_file(rel) and not is_tf
                    if is_tf:
                        test_files_seen.add(rel)
                        if is_python:
                            decoded_untracked_tests[rel] = text
                    elif is_prod:
                        prod_code_files_seen.add(rel)
                    if is_dependency_file(rel):
                        dep_files_seen.add(rel)
                    file_lines = re.split(r"\r\n|\r|\n", text) if text else []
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
        display_lines = diagnostic_lines.get(rel_path)
        if is_test_file(rel_path) and Path(rel_path).suffix.lower() == ".py":
            if rel_path in decoded_post_images and decoded_post_images[rel_path] is None:
                _scan_added_lines(rel_path, lines_with_nums, report, {}, display_lines)
                continue
            added_changes = added_python_changes_by_file.get(rel_path, [])
            deleted_changes = deleted_python_changes_by_file.get(rel_path, [])
            added_defs: list[tuple[int, int]] = []
            try:
                source = decoded_untracked_tests.get(rel_path)
                is_untracked_test = source is not None
                if source is None:
                    source = decoded_post_images.get(rel_path)
                    if source is None:
                        image = post_images[rel_path]
                        source = image.decode(
                            image.read(workspace_path, rel_path),
                            workspace_path,
                            rel_path,
                            include_working_tree,
                        )
                base_path = (
                    None
                    if is_untracked_test
                    else old_path_by_file.get(rel_path, rel_path)
                )
                raw_added_lines = {line for line, _ in lines_with_nums}
                added_lines = (
                    raw_added_lines
                    if is_untracked_test
                    else {
                        line
                        for _, line in _python_git_changed_lines(
                            source, [(0, line) for line in raw_added_lines]
                        )
                    }
                )
                try:
                    added_defs = _python_test_definition_hunks(source, added_changes)
                except SyntaxError:
                    if not _is_non_test_python_fixture(rel_path, source):
                        raise
                    _scan_added_lines(rel_path, lines_with_nums, report, {}, display_lines)
                    continue
                candidate_definition_lines = {line for _, line in added_defs}
                can_pair = (
                    bool(candidate_definition_lines)
                    and base_path is not None
                    and is_test_file(base_path)
                    and Path(base_path).suffix.lower() == ".py"
                )
                scope_lines = candidate_definition_lines if can_pair else set()
                definitions = _python_test_definitions(
                    source, added_lines, scope_lines=scope_lines
                )
                statuses = (
                    {line: definition[2] for line, definition in definitions.items()}
                    if is_untracked_test
                    else {
                        line: (
                            definitions[line][2]
                            if definitions[line][2] is not None
                            else definitions[line][4]
                        )
                        for line in candidate_definition_lines
                        if line in definitions
                    }
                )
                # A passing postimage cannot lose an existing assertion. Keep
                # all candidates for unambiguous pairing when an exemption is
                # needed, but don't inspect historical syntax otherwise.
                if can_pair and base_path is not None and not all(statuses.values()):
                    base_raw = _read_git_blob(workspace_path, f"{merge_base}:{base_path}")
                    base_encoding = _git_worktree_encoding(
                        _git_source_attributes(workspace_path, base_path, tree=merge_base)
                    )
                    base_source = _decode_source(base_raw, base_path, base_encoding)
                    deleted_defs = (
                        _python_test_definition_hunks(base_source, deleted_changes)
                        if deleted_changes
                        else []
                    )
                    git_line_mapping = post_images[rel_path].unchanged_lines(
                        base_raw, raw_added_lines
                    )
                    old_source_lines = _python_git_changed_lines(
                        base_source, [(old, old) for old in git_line_mapping]
                    )
                    new_source_lines = _python_git_changed_lines(
                        source, list(git_line_mapping.items())
                    )
                    unchanged_line_mapping = {
                        old_line: new_line
                        for (old_git_line, old_line), (new_git_line, new_line) in zip(
                            old_source_lines, new_source_lines, strict=True
                        )
                        if old_git_line == new_git_line
                    }
                    paired_lines = _paired_python_test_lines(
                        base_source,
                        definitions,
                        deleted_defs,
                        added_defs,
                        unchanged_line_mapping,
                    )
                    statuses.update(paired_lines)
            except Exception as exc:
                _inspection_error(report, rel_path, exc)
                statuses = {line: True for _, line in added_defs}
        _scan_added_lines(rel_path, lines_with_nums, report, statuses, display_lines)

    # Spec "Do Not Touch" file boundary enforcement (including paths filtered by EXCLUDED_DIFF_PATHSPECS)
    dnt_patterns = extract_do_not_touch_patterns(spec_text)
    if dnt_patterns:
        try:
            names_res = subprocess.run(
                [
                    "git",
                    "diff",
                    "--name-only",
                    "-z",
                    "--no-renames",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-relative",
                    "--ignore-submodules=none",
                    diff_ref,
                    "--",
                ],
                cwd=str(workspace_path),
                capture_output=True,
                timeout=5,
            )
            if names_res.returncode == 0:
                all_unexcluded_files.update(_git_paths(names_res.stdout))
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

    # Aggregate budget & test-integrity checks (resolved cap <= 0 disables)
    max_diff_cap, max_diff_source = resolve_max_diff_lines(db_path)
    report.max_diff_cap = max_diff_cap
    report.max_diff_source = max_diff_source
    if max_diff_cap > 0 and report.net_lines > max_diff_cap:
        report.errors.append(
            SlopFinding(
                rule="diff_budget_exceeded",
                severity="error",
                file="(diff)",
                line=0,
                snippet=f"+{report.added_lines}/-{report.deleted_lines} (net +{report.net_lines})",
                message=f"Net added lines (+{report.net_lines}) exceeds diff budget cap {max_diff_cap} (source: {max_diff_source}). Split or simplify the diff.",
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
    db_path: str | Path | None = None,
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
        db_path=db_path,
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
        "Fix all violations above (remove debuggers/TODOs, unskip or add assertions/tests, revert Do Not Touch files, or trim diff below the diff budget cap) before handoff."
    )
    return False, "\n".join(lines), 1


def build_diff_hygiene_scorecard(
    workspace_path: Path,
    target_branch: str | None = None,
    is_diff_truncated: bool = False,
    spec_text: str | None = None,
    skip_untested_check: bool = False,
    db_path: str | Path | None = None,
) -> str:
    """Build a compact Diff Hygiene Scorecard markdown block for zf-reviewer."""
    report = analyze_workspace_diff(
        workspace_path,
        target_branch=target_branch,
        include_working_tree=False,
        spec_text=spec_text,
        skip_untested_check=skip_untested_check,
        db_path=db_path,
    )
    if not report.files_changed and not report.errors:
        return ""

    net_sign = "+" if report.net_lines >= 0 else ""
    budget_note = (
        f"disabled (source: {report.max_diff_source})"
        if report.max_diff_cap <= 0
        else f"net cap `{report.max_diff_cap}` (source: {report.max_diff_source})"
    )
    lines = [
        "#### 🛡️ Diff Hygiene Scorecard (Zero-Token Deterministic Check):",
        f"- **Scope:** {len(report.files_changed)} file(s) changed (`+{report.added_lines} / -{report.deleted_lines}`, net `{net_sign}{report.net_lines}`)",
        f"- **Tests:** {len(report.test_files_changed)} test file(s) (`+{report.test_lines_added} / -{report.test_lines_deleted}` lines)",
        f"- **Diff Budget:** {budget_note}",
    ]

    if report.dependency_files_touched:
        deps = ", ".join(
            f"`{_diagnostic_text(f)}`" for f in report.dependency_files_touched
        )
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
