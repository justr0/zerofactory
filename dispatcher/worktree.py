"""Git worktree provisioning, teardown, and merge conflict routing for Zero Factory."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import time
from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from functools import partial
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from secrets import token_hex
from tempfile import NamedTemporaryFile
from typing import Any, Literal
from uuid import uuid4

from . import legacy_checkout_fence as _legacy_fence
from .config import (
    _REMOTE_BRANCH_DELETE_TIMEOUT,
    _WORKTREE_ADD_TIMEOUT,
    _WORKTREE_REMOVE_TIMEOUT,
    VALID_PROFILES,
    StepTracker,
    _d,
    _log,
    _paths,
    normalize_assignee,
)
from .git_ops import git_subprocess_env
from .process_manager import (
    WorkerTeardownUnconfirmed,
    _identity_matches_database,
    _identity_pid,
    database_path_for_connection,
)
from .state_machine import transition_task
from .worktree_provision import (
    CheckoutAddIntent,
    CheckoutAddPlan,
    CheckoutAddProof,
    _inode,
    _same_repository,
    add_locked_checkout,
    finish_checkout_add,
    load_checkout_add,
    materialize_checkout_add,
    plan_checkout_add,
    supports_durable_checkout_add,
)

if __package__ == "dispatcher":
    from paths import resolve_local_git_checkout
else:
    from ..paths import resolve_local_git_checkout


def _find_checked_out_worktree(repo_path: Path, branch_name: str) -> Path | None:
    """Check git worktree list to find if a branch is already checked out."""
    if not repo_path or not repo_path.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return None
        cur_wt = None
        target_ref = f"refs/heads/{branch_name}"
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line.startswith("worktree "):
                cur_wt = line[len("worktree ") :].strip()
            elif line.startswith("branch "):
                ref = line[len("branch ") :].strip()
                if ref == target_ref or ref == branch_name:
                    if cur_wt:
                        p = Path(cur_wt)
                        if p.exists() and (p / ".git").exists():
                            return p
    except Exception:
        pass
    return None


def _validate_worktree_component(value: str, name: str) -> str:
    """Reject values that could escape a single worktree path component."""
    if (
        not isinstance(value, str)
        or not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or PureWindowsPath(value).drive
    ):
        raise ValueError(f"{name} must be a single safe path component")
    return value


def _validate_worktree_destination(
    path: Path, task_root: Path, worktree_base: Path
) -> Path:
    """Resolve a worktree path and require it to remain in its task root."""
    resolved_base = worktree_base.resolve()
    expected_task_root = resolved_base / task_root.name
    resolved_path = path.resolve()
    if not expected_task_root.is_relative_to(
        resolved_base
    ) or not resolved_path.is_relative_to(expected_task_root):
        raise ValueError(
            "resolved worktree destination must remain beneath its task root"
        )
    return resolved_path


def _get_board_repos_dir(board_slug: str) -> Path:
    """Return a board's repository directory."""
    return _paths.get_board_repos_dir(board_slug)


def resolve_board_repo_path(board: dict[str, Any]) -> Path | None:
    """Resolve the local repository path for a given Kanban board."""
    slug = (board.get("slug") or "").strip()
    git_url = (board.get("git_url") or "").strip()
    repo_alias = (board.get("repo_alias") or "").strip()
    if not git_url and board.get("repositories"):
        git_url = (board["repositories"][0].get("git_url") or "").strip()
        if not repo_alias and board["repositories"][0].get("repo_alias"):
            repo_alias = (board["repositories"][0].get("repo_alias") or "").strip()
    if not git_url and board.get("description"):
        match = re.search(r"(?:https?://|git@)[^\s)]+", board["description"])
        if match:
            git_url = match.group(0)

    repo = ""
    if git_url:
        repo = _paths.repository_name_from_git_url(git_url)
    elif "-" in slug:
        parts = slug.split("-", 1)
        repo = parts[1]

    candidate_names = set()
    for n in (repo_alias, slug, repo):
        if n:
            candidate_names.add(n)
            candidate_names.add(n.lower())

    # 0. Check if git_url is an existing local directory
    if git_url:
        local_checkout = resolve_local_git_checkout(git_url)
        if local_checkout:
            return local_checkout

    candidates: list[Path] = []
    if slug:
        board_repos_dir = _get_board_repos_dir(slug)
        for cname in candidate_names:
            candidates.append(board_repos_dir / cname)

    for cand in candidates:
        if checkout := resolve_local_git_checkout(cand):
            return checkout

    return None


def resolve_task_repo_path(
    cursor: sqlite3.Cursor | None,
    board_slug: str | None,
    tenant: str | None,
    repo_alias: str | None = None,
) -> Path:
    """Resolve the git repository root for a task given its board_slug, tenant, and repo_alias."""
    if repo_alias:
        repo_alias = _validate_worktree_component(repo_alias, "repo_alias")
        if not board_slug or cursor is None:
            raise ValueError("repository alias must be linked to a configured board")
    # 0. Check board_repositories if board_slug and cursor are provided
    if board_slug and cursor:
        try:
            repo_row = None
            if repo_alias:
                try:
                    cursor.execute(
                        "SELECT repo_alias, git_url, target_branch FROM board_repositories WHERE board_slug = ? AND repo_alias = ?",
                        (board_slug, repo_alias),
                    )
                    repo_row = cursor.fetchone()
                except Exception as exc:
                    raise ValueError(
                        f"repository alias '{repo_alias}' is not linked to board '{board_slug}'"
                    ) from exc
                if not repo_row:
                    raise ValueError(
                        f"repository alias '{repo_alias}' is not linked to board '{board_slug}'"
                    )
            else:
                try:
                    cursor.execute(
                        "SELECT repo_alias, git_url, target_branch FROM board_repositories WHERE board_slug = ? ORDER BY id ASC LIMIT 1",
                        (board_slug,),
                    )
                    repo_row = cursor.fetchone()
                except Exception:
                    pass
            if not repo_row:
                try:
                    cursor.execute(
                        "SELECT slug, git_url FROM boards WHERE slug = ?", (board_slug,)
                    )
                    b_row = cursor.fetchone()
                    if b_row and dict(b_row).get("git_url"):
                        repo_row = {
                            "repo_alias": dict(b_row)["slug"],
                            "git_url": dict(b_row)["git_url"],
                        }
                except Exception:
                    pass

            if repo_row:
                r_dict = dict(repo_row)
                alias = (r_dict.get("repo_alias") or "").strip()
                url = (r_dict.get("git_url") or "").strip()
                if url:
                    local_checkout = resolve_local_git_checkout(url)
                    if local_checkout:
                        return local_checkout
                if repo_alias:
                    alias_checkout = _get_board_repos_dir(board_slug) / repo_alias
                    if checkout := resolve_local_git_checkout(alias_checkout):
                        return checkout
                    raise ValueError(
                        f"repository alias '{repo_alias}' is linked to board "
                        f"'{board_slug}' but has no usable checkout"
                    )
                resolved_r = resolve_board_repo_path(
                    {"git_url": url, "slug": board_slug or alias, "repo_alias": alias}
                )
                if (
                    resolved_r
                    and resolved_r.exists()
                    and (resolved_r / ".git").exists()
                ):
                    return resolved_r

                if board_slug and alias:
                    w_repo = _get_board_repos_dir(board_slug) / alias
                    if checkout := resolve_local_git_checkout(w_repo):
                        return checkout
        except ValueError:
            raise
        except Exception:
            pass

    # 2. If tenant path is provided
    if tenant:
        t_path = Path(os.path.expanduser(tenant))
        if t_path.is_absolute() and (checkout := resolve_local_git_checkout(t_path)):
            return checkout

    # 3. Check ~/.zerofactory/workspaces/<board_slug>/repos if board_slug provided
    if board_slug:
        b_repos = _get_board_repos_dir(board_slug)
        if repo_alias:
            w_repo = b_repos / repo_alias
            if checkout := resolve_local_git_checkout(w_repo):
                return checkout
        if b_repos.is_dir():
            for sub in b_repos.iterdir():
                if checkout := resolve_local_git_checkout(sub):
                    return checkout


_PENDING_CHECKOUT_ADD = "pending_checkout_add"
_PENDING_PRECOMMIT_FAILURE = _paths._PENDING_PRECOMMIT_FAILURE
_REVIEW_CAP_CHECKOUT = "review_cap_checkout"
_CheckoutRepositoryBinding = tuple[str | None, str | None, tuple | None]
_CHECKOUT_OWNER_COLUMNS = (
    "status",
    "assignee",
    "tenant",
    "board_slug",
    "repo_alias",
    "pr_url",
    "worker_pid",
    "started_at",
    "workspace_kind",
    "workspace_path",
    "branch_name",
)
_GUARDED_CHECKOUT_COLUMNS = (
    *_CHECKOUT_OWNER_COLUMNS[:-3],
    "created_at", "updated_at", "tags", "title", "description", "blocked_reason",
    *_CHECKOUT_OWNER_COLUMNS[-3:],
)
_CHECKOUT_OWNER_MATCH = " AND ".join(f"{column} IS ?" for column in _CHECKOUT_OWNER_COLUMNS)
_GUARDED_CHECKOUT_OWNER_MATCH = " AND ".join(
    f"{column} IS ?" for column in _GUARDED_CHECKOUT_COLUMNS
)


def _checkout_owner_match(owner: list) -> str:
    if len(owner) == len(_GUARDED_CHECKOUT_COLUMNS):
        return _GUARDED_CHECKOUT_OWNER_MATCH
    return _CHECKOUT_OWNER_MATCH


def _task_checkout_lock_path(conn: sqlite3.Connection, db_path: Path, task_id: str) -> Path:
    db = database_path_for_connection(conn, db_path)
    return db.with_name(f".{db.name}.checkout-locks") / sha256(task_id.encode()).hexdigest()


@contextmanager
def _checkout_file_lock(path: Path):
    """Hold a stable task lock that also survives in an in-flight Git child."""
    fd = None
    try:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if path.parent.resolve(strict=True) != path.parent:
            raise ValueError("checkout lock directory cannot be a symlink")
        if os.name == "nt":
            # Share denial remains until the last inherited handle closes.
            import ctypes
            import msvcrt
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            create_file = kernel32.CreateFileW
            create_file.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ]
            create_file.restype = wintypes.HANDLE
            handle = create_file(str(path), 0xC0000000, 0, None, 4, 0x80, None)
            if handle == ctypes.c_void_p(-1).value:
                error = ctypes.get_last_error()
                if error == 32:  # ERROR_SHARING_VIOLATION
                    raise BlockingIOError
                raise ctypes.WinError(error)
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDWR)
            except BaseException:
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle(handle)
                raise
        else:
            import fcntl

            fd = os.open(
                path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600
            )
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if fd is not None:
            os.close(fd)
            fd = None
        if not isinstance(exc, BlockingIOError):
            _log.warning("Cannot lock task checkout at %s: %s", path, exc)
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise
    try:
        yield fd
    finally:
        if fd is not None:
            os.close(fd)



def _checkout_owner_snapshot(
    row: sqlite3.Row | dict[str, Any], *, guarded: bool = False
) -> list:
    columns = _GUARDED_CHECKOUT_COLUMNS if guarded else _CHECKOUT_OWNER_COLUMNS
    return [row[column] for column in columns]


def _checkout_owner(cursor: sqlite3.Cursor, task_id: str, *, guarded: bool = False):
    columns = _GUARDED_CHECKOUT_COLUMNS if guarded else _CHECKOUT_OWNER_COLUMNS
    row = cursor.execute(
        f"SELECT {', '.join(columns)}, metadata FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if row is None:
        raise ValueError("checkout has no task owner")
    owner = list(row[:-1])
    raw = row[-1]
    meta = json.loads(raw) if raw else {}
    if not isinstance(meta, dict):
        raise ValueError("invalid checkout owner metadata")
    return owner, raw, meta


def _checkout_repository_link(cursor, board_slug, repo_alias):
    if not board_slug:
        return None
    try:
        if repo_alias:
            row = cursor.execute(
                "SELECT id, repo_alias, git_url, target_branch FROM board_repositories "
                "WHERE board_slug = ? AND repo_alias = ?", (board_slug, repo_alias),
            ).fetchone()
        else:
            row = cursor.execute(
                "SELECT id, repo_alias, git_url, target_branch FROM board_repositories "
                "WHERE board_slug = ? ORDER BY id ASC LIMIT 1", (board_slug,),
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if repo_alias or "no such table" not in str(exc):
            raise
        row = None
    if repo_alias and row is None:
        raise ValueError(
            f"repository alias '{repo_alias}' is not linked to board '{board_slug}'"
        )
    return tuple(row) if row is not None else None


def _checkout_repository_matches(
    cursor: sqlite3.Cursor, binding: _CheckoutRepositoryBinding | None,
) -> bool:
    if binding is None:
        return True
    board, alias, link = binding
    try:
        return _checkout_repository_link(cursor, board, alias) == link
    except (sqlite3.Error, ValueError):
        return False


def _commit_checkout_owner(
    cursor: sqlite3.Cursor,
    task_id: str,
    owner: list,
    raw: str | None,
    meta: dict,
    *,
    publication: tuple[str, str] | None = None,
    claim_repository: _CheckoutRepositoryBinding | None = None,
    normalization: tuple[str, bool] | None = None,
    followup: Callable[[str], None] | None = None,
) -> None:
    """Commit only our row CAS; never commit or roll back a caller transaction."""
    conn = cursor.connection
    if conn.in_transaction:
        raise ValueError("checkout publication requires an idle connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if claim_repository is not None:
            board_slug, repo_alias, expected_link = claim_repository
            if _checkout_repository_link(cursor, board_slug, repo_alias) != expected_link:
                raise ValueError("linked repository changed before checkout claim")
        assignment = "metadata = ?"
        values = [json.dumps(meta)]
        if publication is not None:
            assignment += ", workspace_kind = 'dir', workspace_path = ?, branch_name = ?"
            values.extend(publication)
        if normalization is not None:
            assignee, fallback = normalization
            assignment += ", assignee = ?"
            values.append(assignee)
            if fallback:
                assignment += ", skills = '[]'"
        cursor.execute(
            f"UPDATE tasks SET {assignment} WHERE id = ? AND {_checkout_owner_match(owner)} "
            "AND metadata IS ?",
            (*values, task_id, *owner, raw),
        )
        if cursor.rowcount != 1:
            raise ValueError("checkout owner changed during provisioning")
        if followup is not None:
            followup(values[0])
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _checkout_metadata_digest(meta):
    stable = {key: value for key, value in meta.items() if key != _PENDING_CHECKOUT_ADD}
    return sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()


def _require_checkout_attempt(cursor, task_id, owner, pending):
    guarded = _REVIEW_CAP_CHECKOUT in pending
    strict = pending.get("purpose") in ("fresh_checkout", "pr_conflict")
    current, raw, meta = _checkout_owner(cursor, task_id, guarded=strict)
    if current != owner or meta.get(_PENDING_CHECKOUT_ADD) != pending:
        raise ValueError("checkout owner changed during provisioning")
    source_metadata = meta
    if guarded and pending.get("phase") == "published":
        if _REVIEW_CAP_CHECKOUT in meta:
            raise ValueError("published checkout must not retain review-cap authority")
        source_metadata = {**meta, _REVIEW_CAP_CHECKOUT: pending[_REVIEW_CAP_CHECKOUT]}
    elif guarded:
        if _REVIEW_CAP_CHECKOUT not in meta or meta[_REVIEW_CAP_CHECKOUT] != pending[_REVIEW_CAP_CHECKOUT]:
            raise ValueError("pending checkout no longer owns the review-cap fact")
    elif _REVIEW_CAP_CHECKOUT in meta or pending.get("purpose") == "fresh_checkout":
        raise ValueError("checkout add has no matching review-cap authority")
    if strict and pending.get("metadata_digest") != _checkout_metadata_digest(source_metadata):
        raise ValueError("protected checkout metadata changed during provisioning")
    return raw, meta


def _checkout_target_branch(cursor, board_slug, repo_alias):
    if not board_slug:
        return None
    lookups = []
    if repo_alias:
        lookups.append((
            "SELECT target_branch FROM board_repositories WHERE board_slug = ? AND repo_alias = ?",
            (board_slug, repo_alias),
        ))
    lookups.extend((
        (
            "SELECT target_branch FROM board_repositories WHERE board_slug = ? ORDER BY id ASC LIMIT 1",
            (board_slug,),
        ),
        ("SELECT target_branch FROM boards WHERE slug = ?", (board_slug,)),
    ))
    for query, params in lookups:
        try:
            row = cursor.execute(query, params).fetchone()
        except sqlite3.OperationalError:
            continue
        if row and row[0] and (target := str(row[0]).strip()):
            return target
    return None


@dataclass(frozen=True)
class _NativeReviewPublication:
    repository: tuple[str, str, str]
    branch: str
    head: str
    pr_url: str
    pull_number: int
    target: str
    ownership_digest: str


def _native_review_publication(cursor, row) -> _NativeReviewPublication | None:
    """Load the immutable publication, refusing to adopt a different PR or repository."""
    from .scheduler import _github_pr_identity, _remote_repository_identity

    try:
        receipt = cursor.execute(
            "SELECT board_slug, repo_alias, repository, target_branch, task_branch, "
            "head_sha, pr_url, base_sha, artifact_sha256 FROM native_publications WHERE task_id = ?",
            (row["id"],),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) == "no such table: native_publications":
            return None
        raise
    if receipt is None:
        return None

    board, alias, repository, target, branch, head, pr_url, *_ = receipt
    identity = _github_pr_identity(pr_url)
    if (
        (board, alias, branch, pr_url)
        != (row["board_slug"], row["repo_alias"], row["branch_name"], row["pr_url"])
        or branch != f"task/{row['id']}"
        or re.fullmatch(r"[0-9a-f]{40}", head) is None
        or identity is None
        or "/".join(identity[:2]) != repository.lower()
    ):
        raise ValueError("task no longer matches the approved native publication")
    link = _checkout_repository_link(cursor, board, alias)
    remote = ("github.com", *identity[:2])
    if link is None or link[3] != target or _remote_repository_identity(link[2]) != remote:
        raise ValueError("board repository no longer matches the approved native publication")
    # Bind all approval and repository-link fields without putting the raw
    # repository URL into the on-disk attempt receipt.
    ownership_digest = sha256(json.dumps([*receipt, *link]).encode()).hexdigest()
    return _NativeReviewPublication(
        remote, branch, head, pr_url, identity[2], target, ownership_digest
    )


def owns_native_review_snapshot(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row | dict[str, Any],
    publication: _NativeReviewPublication,
) -> bool:
    """Check the exact task row and publication before committing an ownership change."""
    from .native_lane import native_owned

    task_id = row["id"]
    current = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if current is None or native_owned(cursor, task_id):
        return False
    if (dict(current) if isinstance(row, dict) else current) != row:
        return False
    try:
        return _native_review_publication(cursor, row) == publication
    except ValueError:
        return False


def _require_native_review_ref(
    repo: Path, publication: _NativeReviewPublication, run_git=subprocess.run,
) -> None:
    from .scheduler import _remote_repository_identity

    ref = f"refs/heads/{publication.branch}"
    options = {
        "cwd": repo, "capture_output": True, "text": True, "timeout": 5,
        "env": {**git_subprocess_env(), "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"},
    }
    origin = run_git(["git", "remote", "get-url", "--all", "origin"], **options)
    urls = origin.stdout.splitlines()
    if (
        origin.returncode or len(urls) != 1
        or _remote_repository_identity(urls[0]) != publication.repository
    ):
        raise ValueError("local repository does not match the approved native publication")
    symbolic = run_git(["git", "symbolic-ref", "--quiet", "--no-recurse", ref], **options)
    current = run_git(["git", "show-ref", "--verify", "--hash", ref], **options)
    if symbolic.returncode != 1 or current.returncode or current.stdout.strip() != publication.head:
        raise ValueError("local task branch is missing or moved from the approved native head")
    kind = run_git(["git", "cat-file", "-t", publication.head], **options)
    if kind.returncode or kind.stdout.strip() != "commit":
        raise ValueError("approved native head is not a local commit")


def _require_native_review_checkout(
    repo: Path, checkout: Path, publication: _NativeReviewPublication, run_git=subprocess.run,
) -> None:
    _require_native_review_ref(repo, publication, run_git)
    if not _reusable_primary_checkout(repo, checkout, publication.branch, head=publication.head):
        raise ValueError("review checkout HEAD does not match the approved native publication")


def _run_native_review_add(
    repo, publication, run_git, command, *, disable_hooks=False, **options
):
    adding = command[:3] == ["git", "worktree", "add"]
    if adding or command[:2] == ["git", "read-tree"]:
        _require_native_review_ref(repo, publication, run_git)
        options["env"] = {
            **options["env"], "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
        }
    if adding:
        # Git must never create a branch by guessing a remote-tracking ref.
        command = [*command[:3], "--no-guess-remote", *command[3:]]
        if disable_hooks:
            # A shared repository's post-checkout hook is not part of this grant.
            command = [command[0], "-c", f"core.hooksPath={os.devnull}", *command[1:]]
    return run_git(command, **options)


def _checkout_base_commit(repo, default_branch, run_git):
    for ref in (
        f"refs/remotes/origin/{default_branch}",
        f"refs/heads/{default_branch}",
        "HEAD",
    ):
        result = run_git(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
            cwd=repo, env=git_subprocess_env(), capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    raise ValueError("cannot resolve a base commit for the task branch")


def _checkout_add_ref_args(repo, branch, default_branch, run_git):
    branch_exists = run_git(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo,
        env=git_subprocess_env(),
        timeout=5,
    ).returncode == 0
    if branch_exists:
        return [branch]
    return ["-b", branch, _checkout_base_commit(repo, default_branch, run_git)]


def _checkout_proof_identity(proof):
    return {
        "git_dir": proof.git_dir,
        "git_dir_id": proof.git_dir_id,
        "git_file_id": proof.git_file_id,
    }


def _provision_primary_checkout(
    cursor,
    task_id,
    owner,
    raw,
    meta,
    repo,
    checkout,
    branch,
    target_branch,
    claim_repository,
    run_git,
    *,
    purpose=None,
    native_review=None,
 ):
    if cursor.connection.in_transaction:
        raise ValueError("new primary checkout deferred until caller commits")
    ref = f"refs/heads/{branch}"

    def require_repository():
        board_slug, repo_alias, expected_link = claim_repository
        if _checkout_repository_link(cursor, board_slug, repo_alias) != expected_link:
            raise ValueError("linked repository changed during checkout provisioning")

    default_branch = None
    if _PENDING_CHECKOUT_ADD not in meta:
        plan = plan_checkout_add(repo, checkout, ref, f"zerofactory:{uuid4().hex}")
        pending = {
            "phase": "claimed", "owner": owner,
            "destination": [str(repo), str(checkout), ref],
            "plan": asdict(plan),
        }
        if purpose is not None:
            pending.update(metadata_digest=_checkout_metadata_digest(meta), purpose=purpose)
        if _REVIEW_CAP_CHECKOUT in meta:
            pending[_REVIEW_CAP_CHECKOUT] = meta[_REVIEW_CAP_CHECKOUT]
        meta = {**meta, _PENDING_CHECKOUT_ADD: pending}
        _commit_checkout_owner(
            cursor, task_id, owner, raw, meta, claim_repository=claim_repository
        )
    else:
        pending = meta[_PENDING_CHECKOUT_ADD]
        if not isinstance(pending, dict) or pending.get("owner") != owner:
            raise ValueError("checkout owner no longer matches its pending add")
        if pending.get("purpose") != purpose:
            raise ValueError("pending checkout has a different provisioning purpose")

    phase = pending.get("phase")
    if phase == "claimed":
        if pending.get("destination") != [str(repo), str(checkout), ref]:
            raise ValueError("claimed checkout no longer matches the primary destination")
        plan = CheckoutAddPlan(**pending["plan"])
        if (plan.repo, plan.checkout, plan.branch_ref) != (str(repo), str(checkout), ref):
            raise ValueError("claimed checkout plan no longer matches the primary destination")
        if not _same_repository(plan, run_git):
            raise ValueError("claimed checkout repository was replaced")
        _require_checkout_attempt(cursor, task_id, owner, pending)
        require_repository()
        if native_review is None:
            default_branch = _d().sync_repo_main(repo, default_branch=target_branch)
            if not _same_repository(plan, run_git):
                raise ValueError("claimed checkout repository changed during synchronization")
            ref_args = _checkout_add_ref_args(repo, branch, default_branch, run_git)
            plan = replace(plan, start_oid=ref_args[2] if len(ref_args) == 3 else None)
        raw, meta = _require_checkout_attempt(cursor, task_id, owner, pending)
        pending = {key: value for key, value in pending.items() if key != "destination"}
        pending.update(plan=asdict(plan), phase="preparing")
        meta[_PENDING_CHECKOUT_ADD] = pending
        _commit_checkout_owner(cursor, task_id, owner, raw, meta, claim_repository=claim_repository)
        phase = "preparing"
    if phase == "preparing":
        plan = CheckoutAddPlan(**pending["plan"])
        if (plan.repo, plan.checkout, plan.branch_ref) != (str(repo), str(checkout), ref):
            raise ValueError("pending checkout plan no longer matches the primary destination")
        _require_checkout_attempt(cursor, task_id, owner, pending)
        require_repository()
        intent = materialize_checkout_add(plan)
        raw, meta = _require_checkout_attempt(cursor, task_id, owner, pending)
        pending = {key: value for key, value in pending.items() if key != "plan"}
        pending.update(intent=asdict(intent), phase="adding")
        meta[_PENDING_CHECKOUT_ADD] = pending
        _commit_checkout_owner(cursor, task_id, owner, raw, meta, claim_repository=claim_repository)
        phase = "adding"
    if phase not in ("adding", "published"):
        raise ValueError("invalid pending checkout add phase")

    intent = CheckoutAddIntent(**pending["intent"])
    if (intent.repo, intent.checkout, intent.branch_ref) != (str(repo), str(checkout), ref) or intent.detached_oid:
        raise ValueError("pending checkout no longer matches the primary destination")
    if native_review is not None and intent.start_oid is not None:
        raise ValueError("native reviewer cannot create the task branch")
    if phase == "adding":
        _require_checkout_attempt(cursor, task_id, owner, pending)
        require_repository()
        ref_args = ["-b", branch, intent.start_oid] if intent.start_oid else [branch]
        proof = add_locked_checkout(intent, ref_args, run_git=run_git)
        if not proof.locked:
            raise ValueError("unpublished checkout add has already lost its lock")
        if native_review is not None and (
            _review_git_output(checkout, "rev-parse", "--verify", "HEAD") != native_review.head
        ):
            raise ValueError("new review checkout HEAD does not match the approved native publication")
        raw, meta = _require_checkout_attempt(cursor, task_id, owner, pending)
        published_owner = [*owner[:-3], "dir", str(checkout), branch]
        pending = {
            **pending,
            "owner": published_owner,
            "phase": "published",
            "proof": _checkout_proof_identity(proof),
        }
        if _REVIEW_CAP_CHECKOUT in pending:
            del meta[_REVIEW_CAP_CHECKOUT]
        meta[_PENDING_CHECKOUT_ADD] = pending
        _commit_checkout_owner(
            cursor, task_id, owner, raw, meta, publication=(str(checkout), branch),
            claim_repository=claim_repository,
        )
        owner = published_owner
    elif phase == "published" and owner[-3:] == ["dir", str(checkout), branch]:
        proof = load_checkout_add(intent, run_git=run_git)
        if proof is None or _checkout_proof_identity(proof) != pending.get("proof"):
            raise ValueError("published checkout no longer has exact add proof")
    else:
        raise ValueError("invalid pending checkout add phase")

    _require_checkout_attempt(cursor, task_id, owner, pending)
    return owner, pending, default_branch, intent, proof


def _checkout_setup_assignee(assignee: str | None) -> tuple[str, bool]:
    valid_profiles = getattr(_d(), "VALID_PROFILES", VALID_PROFILES)
    if not assignee or assignee == "unassigned" or assignee not in valid_profiles:
        return "zf-builder", True
    return normalize_assignee(assignee), False


def _normalize_checkout_assignee(cursor, task_id, owner, raw, assignee, *, fallback):
    if fallback or owner[1] != assignee:
        skills = ", skills = '[]'" if fallback else ""
        cursor.execute(
            f"UPDATE tasks SET assignee = ?{skills} WHERE id = ? "
            f"AND {_checkout_owner_match(owner)} AND metadata IS ?",
            (assignee, task_id, *owner, raw),
        )
        if cursor.rowcount != 1:
            raise ValueError("checkout owner changed before assignee normalization")


def _reusable_primary_checkout(
    repo: Path, checkout: Path, branch: str, *, head: str | None = None,
) -> bool:
    if (checkout / ".git").is_symlink() or not (checkout / ".git").is_file():
        return False
    result = subprocess.run(
        [
            "git", "rev-parse", "--path-format=absolute", "--show-toplevel",
            "--absolute-git-dir", "--git-common-dir", *(["HEAD"] if head is not None else []),
            "--symbolic-full-name", "HEAD",
        ],
        cwd=checkout,
        env=git_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=5,
    )
    lines = result.stdout.splitlines()
    if result.returncode != 0 or len(lines) != (4 if head is None else 5):
        return False
    top, git_dir, common, *actual_head, actual_branch = lines
    if head is not None and actual_head != [head]:
        return False
    shared = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=repo,
        env=git_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=5,
    )
    return (
        shared.returncode == 0
        and Path(top) == checkout
        and Path(common) == Path(shared.stdout.strip())
        and Path(git_dir).parent == Path(common) / "worktrees"
        and actual_branch == f"refs/heads/{branch}"
        and not os.path.lexists(Path(git_dir) / "locked")
        and (Path(git_dir) / (Path(git_dir) / "gitdir").read_text().rstrip("\r\n")).resolve()
        == checkout / ".git"
    )


def setup_worktree(
    cursor: sqlite3.Cursor,
    task_id: str,
    title: str,
    assignee: str,
    tenant: str | None,
    db_path: Path,
    board_slug: str | None = None,
    repo_path: Path | None = None,
    repo_alias: str | None = None,
    *,
    expected_task: sqlite3.Row | dict[str, Any] | None = None,
    expected_repository: _CheckoutRepositoryBinding | None = None,
    persist: bool = True,
    checkout_fence_fd: int | None = None,
    review_refresh_owner: str | None = None,
    review_refresh_journal: _ReviewCheckoutJournal | None = None,
    review_provisioned: dict[str, dict[str, str]] | None = None,
    _before_finish: Callable[[Path, dict[str, str]], Callable[[str], None]] | None = None,
    _fresh_review: _legacy_fence.FreshNativeReview | None = None,
) -> str | None:
    """Provision an ordinary checkout or refresh under the caller's review fence."""
    from .native_lane import native_owned

    fenced = _fresh_review is not None or _legacy_fence.active()
    if fenced and _fresh_review is None:
        _log.info("Refusing checkout setup for %s: %s", task_id, _legacy_fence.REFUSAL)
        return None
    if (review_refresh_owner is None) != (review_refresh_journal is None) or (
        review_refresh_owner is not None and (checkout_fence_fd is None or persist)
    ) or (checkout_fence_fd is not None and persist):
        return None
    try:
        task_id = _validate_worktree_component(task_id, "task_id")
        if repo_alias:
            repo_alias = _validate_worktree_component(repo_alias, "repo_alias")
        if not repo_alias and cursor:
            try:
                cursor.execute("SELECT repo_alias FROM tasks WHERE id = ?", (task_id,))
                t_row = cursor.fetchone()
            except sqlite3.OperationalError:
                t_row = None
            if t_row and t_row[0]:
                repo_alias = _validate_worktree_component(
                    str(t_row[0]).strip(), "repo_alias"
                )
        repository_link = _checkout_repository_link(cursor, board_slug, repo_alias)
        if expected_repository is not None and expected_repository != (
            board_slug, repo_alias, repository_link,
        ):
            raise ValueError("linked repository changed before checkout setup")
        if repo_alias and not board_slug:
            raise ValueError("repository alias must be linked to a configured board")
        if cursor.connection.in_transaction and not os.environ.get("ZEROFACTORY_SKIP_GIT"):
            return None
        eligible = expected_task
        if eligible is None:
            eligible = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if eligible is None or eligible["id"] != task_id:
            raise ValueError("checkout eligibility snapshot belongs to a different task")
        native_review = (
            _native_review_publication(cursor, eligible)
            if eligible["assignee"] == "zf-reviewer" or assignee == "zf-reviewer" else None
        )
        if native_review is not None and (
            not persist or assignee != "zf-reviewer" or eligible["assignee"] != "zf-reviewer"
        ):
            raise ValueError("native publication requires an ordinary reviewer checkout")
        expected_metadata = eligible["metadata"]
        eligible_meta = json.loads(expected_metadata or "{}")
        if not isinstance(eligible_meta, dict):
            raise ValueError("invalid checkout eligibility metadata")
        pending = eligible_meta.get(_PENDING_CHECKOUT_ADD)
        has_pending = _PENDING_CHECKOUT_ADD in eligible_meta
        if (
            (has_pending and not isinstance(pending, dict))
            or (not persist and (has_pending or _REVIEW_CAP_CHECKOUT in eligible_meta))
            or (_before_finish is not None and not persist)
        ):
            raise ValueError("invalid pending checkout add for setup purpose")
        needs_fresh_checkout = _REVIEW_CAP_CHECKOUT in eligible_meta
        if fenced:
            if (
                not _fresh_review.matches(task_id, native_review)
                or eligible["status"] != "todo"
                or eligible["worker_pid"] is not None
                or eligible["started_at"] is not None
                or not persist
                or _before_finish is not None
            ):
                return None
            if (
                eligible["workspace_path"] is not None
                or has_pending
                or needs_fresh_checkout
            ):
                raise ValueError("Native review cannot adopt a checkout or intent")
            if os.environ.get("ZEROFACTORY_SKIP_GIT"):
                raise ValueError("Native review requires Git checkout provisioning")
        guarded = needs_fresh_checkout or (has_pending and _REVIEW_CAP_CHECKOUT in pending)
        if _before_finish is not None:
            purpose = "pr_conflict"
        else:
            purpose = "fresh_checkout" if guarded else None
        if has_pending and pending.get("purpose") != purpose:
            raise ValueError("pending checkout has a different provisioning purpose")
        strict_owner = purpose is not None
        expected_owner = _checkout_owner_snapshot(eligible, guarded=strict_owner)
    except (IndexError, KeyError, sqlite3.Error, TypeError, ValueError) as exc:
        if fenced and isinstance(exc, ValueError):
            _fresh_review.refusal = str(exc)
        _log.warning("Worktree setup rejected for task %s: %s", task_id, exc)
        return None

    assignee, fallback_assignee = _checkout_setup_assignee(assignee)

    if os.environ.get("ZEROFACTORY_SKIP_GIT"):
        if persist and not has_pending and not guarded and _before_finish is None:
            try:
                if native_owned(cursor, task_id):
                    return None
                _normalize_checkout_assignee(
                    cursor, task_id, expected_owner, expected_metadata, assignee,
                    fallback=fallback_assignee,
                )
            except (sqlite3.Error, ValueError) as exc:
                _log.warning("Worktree setup rejected for task %s: %s", task_id, exc)
        return None

    steps = StepTracker(task_id)
    steps.start("worktree.setup", f"assignee={assignee}")

    # Resolve primary repo path
    try:
        if not repo_path:
            repo_path = _d().resolve_task_repo_path(
                cursor, board_slug, tenant, repo_alias=repo_alias
            )
        if not repo_path or not repo_path.exists():
            raise ValueError("Primary repository is not present locally")
    except (TypeError, ValueError) as exc:
        if fenced:
            _fresh_review.refusal = str(exc)
        steps.end("fail", str(exc))
        _log.warning("Worktree setup rejected for task %s: %s", task_id, exc)
        return None

    target_name = _validate_worktree_component(
        repo_alias or repo_path.name, "repo_alias"
    )
    try:
        if board_slug:
            worktree_base = _paths.get_board_worktrees_dir(board_slug)
        else:
            worktree_base = repo_path.parent / f"{repo_path.name}-worktrees"
        task_root = worktree_base / str(task_id)
        worktree_base = worktree_base.resolve()
        task_root = _validate_worktree_destination(task_root, task_root, worktree_base)
        destination = task_root / target_name
        worktree_dir = _validate_worktree_destination(destination, task_root, worktree_base)
        if worktree_dir != destination:
            raise ValueError("primary worktree destination cannot be a symlink")
    except (OSError, TypeError, ValueError) as exc:
        if fenced:
            _fresh_review.refusal = (
                "Native review checkout destination is unsafe or inaccessible"
            )
        steps.end("fail", str(exc))
        _log.warning("Worktree setup rejected for task %s: %s", task_id, exc)
        return None

    branch_name = f"task/{task_id}"
    branch_ref = f"refs/heads/{branch_name}"
    fences = ExitStack()
    try:
        repo_path = repo_path.resolve(strict=True)
        acquire_checkout_fence = checkout_fence_fd is None
        if acquire_checkout_fence:
            fence = _task_checkout_lock_path(cursor.connection, db_path, task_id)
            checkout_fence_fd = fences.enter_context(_checkout_file_lock(fence))
            if checkout_fence_fd is None:
                if fenced:
                    return None
                raise ValueError("task checkout is already being provisioned")
        # Enrollment shares this fence without changing the legacy task snapshot.
        if native_owned(cursor, task_id):
            return None
        if acquire_checkout_fence and cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'zf_checkout_fences'"
        ).fetchone() and cursor.execute(
            "SELECT 1 FROM zf_checkout_fences WHERE task_id = ?", (task_id,)
        ).fetchone():
            return None
        owner, raw, meta = _checkout_owner(cursor, task_id, guarded=strict_owner)
        if owner != expected_owner or raw != expected_metadata:
            raise ValueError("task eligibility changed before checkout setup")
        if (owner[2], owner[3], (owner[4] or "").strip() or None) != (
            tenant, board_slug, repo_alias,
        ):
            raise ValueError("task repository binding changed before checkout setup")
        if _checkout_repository_link(cursor, board_slug, repo_alias) != repository_link:
            raise ValueError("linked repository changed before checkout setup")
        run_checkout_git = partial(_run_fenced_checkout_git, checkout_fence_fd)
        run_primary_git = run_checkout_git
        if native_review is not None:
            _require_native_review_ref(repo_path, native_review, run_checkout_git)
            run_primary_git = partial(
                _run_native_review_add,
                repo_path,
                native_review,
                run_checkout_git,
                disable_hooks=fenced,
            )
        if (
            (has_pending or strict_owner or review_refresh_journal is not None)
            and not supports_durable_checkout_add(repo_path)
        ):
            raise ValueError("this repository cannot safely provision the guarded checkout")
        if fenced:
            if not supports_durable_checkout_add(repo_path):
                raise ValueError(
                    "Native review requires durable fresh checkout provisioning"
                )
            if not owns_native_review_snapshot(cursor, eligible, native_review):
                return None
            if (
                cursor.execute(
                    "SELECT 1 FROM task_activity WHERE task_id = ? AND action = 'start' LIMIT 1",
                    (task_id,),
                ).fetchone()
                is not None
            ):
                raise ValueError("Native reviewer has already started")
            inventory = run_checkout_git(
                ["git", "worktree", "list", "--porcelain", "-z"],
                cwd=repo_path,
                env=git_subprocess_env(),
                capture_output=True,
                text=True,
                timeout=5,
            )
            if inventory.returncode or not inventory.stdout.startswith("worktree "):
                raise ValueError("Cannot verify the existing worktree registrations")
            if f"branch {branch_ref}" in inventory.stdout.split("\0"):
                raise ValueError("Native publication branch is already checked out")
            # Never adopt an existing root (including siblings) or resume an
            # incomplete add. Reserve before creating a previously unused path.
            try:
                task_root.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("Native review checkout root already exists")
            try:
                _fresh_review.reserve()
            except FileExistsError as exc:
                raise ValueError(
                    "Native reviewer provisioning was already attempted"
                ) from exc
            task_root.parent.mkdir(parents=True, exist_ok=True)
            task_root.mkdir()
            worktree_dir = task_root / f"{target_name}.native-review-{token_hex(16)}"
            # The receipt is the journal for this one-shot operation. Never expose
            # a resumable checkout intent, even if Git fails or the process dies.
            plan = plan_checkout_add(
                repo_path, worktree_dir, branch_ref, f"zerofactory:{uuid4().hex}"
            )
            intent = materialize_checkout_add(plan)
            if not owns_native_review_snapshot(cursor, eligible, native_review):
                return None
            proof = add_locked_checkout(intent, [branch_name], run_git=run_primary_git)
            if not owns_native_review_snapshot(cursor, eligible, native_review):
                return None
            if (
                not proof.locked
                or _review_git_output(worktree_dir, "rev-parse", "--verify", "HEAD")
                != native_review.head
            ):
                raise ValueError(
                    "Fresh native checkout does not have the exact locked approval"
                )
            if not finish_checkout_add(intent, proof, run_git=run_checkout_git):
                raise ValueError(
                    "Cannot confirm the exact fresh native checkout unlock"
                )

            def verify_fresh_add() -> bool:
                actual = load_checkout_add(intent)
                return actual is not None and not actual.locked and actual == proof

            _fresh_review.provisioned(worktree_dir, verify_fresh_add)
            with cursor.connection:
                cursor.execute("BEGIN IMMEDIATE")
                if not owns_native_review_snapshot(cursor, eligible, native_review):
                    return None
                cursor.execute(
                    "UPDATE tasks SET workspace_kind = 'dir', workspace_path = ?, "
                    "branch_name = ? WHERE id = ?",
                    (str(worktree_dir), branch_name, task_id),
                )
            steps.end("ok", f"{worktree_dir} branch={branch_name}")
            return str(worktree_dir)
        provisioned = {} if review_provisioned is None else review_provisioned
        provision_inventory = review_refresh_owner is not None or (
            persist and meta.get("terminal_pr_cleanup") is False
        )
        refresh_git_dir = None
        merge_git = run_checkout_git
        if review_refresh_owner is not None:
            merge_git = partial(
                _run_review_refresh_git, checkout_fence_fd, review_refresh_owner,
                repo_path, branch_ref, provisioned,
            )

        def _remember_provision(path: Path, identity: dict[str, str] | None = None) -> None:
            if provision_inventory:
                if identity is None:
                    identity = _terminal_worktree_identity(str(path))
                if identity is not None:
                    if refresh_git_dir is not None:
                        marker = json.loads(
                            (refresh_git_dir / _REVIEW_REFRESH_MARKER).read_text(encoding="utf-8")
                        )
                        marker["inventory"] = {**provisioned, str(path): identity}
                        _write_review_refresh_marker(refresh_git_dir, marker)
                    provisioned[str(path)] = identity

        target_branch = (
            (repository_link[3] or "").strip() if repository_link is not None else ""
        ) or _checkout_target_branch(cursor, board_slug, repo_alias)
        default_branch = None
        durable = False
        followup = None
        review_primary = None
        if review_refresh_journal is not None:
            review_refresh_journal.require_primary_repository(repo_path)
            default_branch = _d().sync_repo_main(repo_path, default_branch=target_branch)
            if expected_repository is not None and (
                _checkout_repository_link(cursor, board_slug, repo_alias) != repository_link
            ):
                raise ValueError("linked repository changed before checkout add")
            res = run_checkout_git(
                ["git", "show-ref", "--verify", "--quiet", branch_ref],
                cwd=repo_path, env=git_subprocess_env(), timeout=5,
            )
            if res.returncode not in (0, 1):
                return None
            if os.path.lexists(task_root / ".git"):
                raise ValueError("review checkout root is occupied by another checkout")
            worktree_dir.parent.mkdir(parents=True, exist_ok=True)
            intent = review_refresh_journal.add_intent(
                repo_path, worktree_dir, branch_ref,
                new_branch_from=(
                    _checkout_base_commit(repo_path, default_branch, run_checkout_git)
                    if res.returncode == 1 and not review_refresh_journal.has_primary() else None
                ),
            )
            ref = ["-b", branch_name, intent.start_oid] if intent.start_oid else [branch_name]
            review_primary = _finish_review_checkout_add(intent, ref, run_checkout_git)
            if review_primary is None:
                return None
        else:
            if not has_pending:
                exists = os.path.lexists(worktree_dir)
                checked_out = None if exists else _find_checked_out_worktree(repo_path, branch_name)
                if needs_fresh_checkout:
                    fact = eligible_meta[_REVIEW_CAP_CHECKOUT]
                    retained_path = fact.get("path") if isinstance(fact, dict) else None
                    if not isinstance(fact, dict) or (
                        retained_path is not None and not isinstance(retained_path, str)
                    ):
                        raise ValueError("invalid review-cap checkout fact")
                    if (
                        exists or checked_out is not None
                        or any(path and os.path.lexists(path) for path in (owner[-2], retained_path))
                        or os.path.lexists(task_root / ".git")
                        or (task_root.is_dir() and any(
                            os.path.lexists(candidate / ".git") for candidate in task_root.iterdir()
                        ))
                    ):
                        raise ValueError("retained review-cap checkout cannot be adopted")
                elif checked_out is not None:
                    worktree_dir = _validate_worktree_destination(
                        checked_out, task_root, worktree_base,
                    )
            new_checkout = not os.path.lexists(worktree_dir)
            if new_checkout and not persist:
                return None
            durable = has_pending or (
                new_checkout and (guarded or supports_durable_checkout_add(repo_path))
            )
            expected_head = native_review.head if native_review is not None else None
            if not has_pending and not new_checkout and not _reusable_primary_checkout(
                repo_path, worktree_dir, branch_name, head=expected_head,
            ):
                raise ValueError("existing primary destination is not a live task checkout")
            if durable:
                if not has_pending:
                    if _validate_worktree_destination(worktree_dir, task_root, worktree_base) != worktree_dir:
                        raise ValueError("primary worktree destination changed before planning")
                    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
                owner, journal, default_branch, intent, proof = _provision_primary_checkout(
                    cursor, task_id, owner, raw, meta, repo_path, worktree_dir,
                    branch_name, target_branch, (board_slug, repo_alias, repository_link),
                    run_primary_git, purpose=purpose, native_review=native_review,
                )
                primary_identity = None
                if provision_inventory or _before_finish is not None:
                    primary_identity = _checkout_add_inventory_identity(intent, proof, run_checkout_git)
                    if primary_identity is None:
                        raise ValueError("cannot bind exact checkout add to terminal inventory")
                if strict_owner:
                    _require_checkout_attempt(cursor, task_id, owner, journal)
                if _checkout_repository_link(cursor, board_slug, repo_alias) != repository_link:
                    raise ValueError("linked repository changed before checkout unlock")
                # A locked add can still depend on the branch creation reflog.
                # Finalize its receipt before merging can advance that branch.
                if not finish_checkout_add(intent, proof, run_git=run_checkout_git):
                    raise ValueError("cannot confirm unlock of the exact published checkout")
                _remember_provision(worktree_dir, primary_identity)
            if native_review is None and default_branch is None and (
                assignee == "zf-builder" or not durable
            ):
                default_branch = _d().sync_repo_main(repo_path, default_branch=target_branch)
            if new_checkout and not durable:
                # The platform cannot release a locked add by proven identity.
                worktree_dir.parent.mkdir(parents=True, exist_ok=True)
                if native_review is None:
                    *options, ref = _checkout_add_ref_args(
                        repo_path, branch_name, default_branch, run_checkout_git,
                    )
                else:
                    options, ref = [], branch_name
                if os.path.lexists(worktree_dir):
                    raise ValueError("primary destination appeared during setup")
                run_primary_git(
                    ["git", "worktree", "add", *options, "--", str(worktree_dir), ref],
                    check=True, cwd=repo_path, env=git_subprocess_env(), timeout=_WORKTREE_ADD_TIMEOUT,
                )
                if not _reusable_primary_checkout(
                    repo_path, worktree_dir, branch_name, head=expected_head,
                ):
                    raise ValueError("Git did not create a live primary task checkout")
                _remember_provision(worktree_dir)
            if expected_repository is not None and (
                _checkout_repository_link(cursor, board_slug, repo_alias) != repository_link
            ):
                raise ValueError("linked repository changed before checkout update")
            if durable and strict_owner:
                _require_checkout_attempt(cursor, task_id, owner, journal)
            if persist and assignee == "zf-builder":
                _d().pull_and_merge_main(
                    worktree_dir, repo_path, default_branch, run_checkout_git=merge_git,
                )
            if durable and strict_owner:
                current = load_checkout_add(intent, run_git=run_checkout_git)
                if current is None or current.locked or current != proof:
                    raise ValueError("updated checkout no longer has its exact add receipt")
            if _before_finish is not None:
                followup = _before_finish(worktree_dir, primary_identity)
            if durable:
                _require_checkout_attempt(cursor, task_id, owner, journal)
        resuming = False
        replaced_siblings = frozenset()
        pending_merge = None
        dirty = False
        fresh_primary = provisioned.get(str(worktree_dir))
        if not persist:
            identity = _review_checkout_identity(worktree_dir, repo_path, branch_ref)
            if identity is None:
                _log.warning("Review setup deferred; unexpected checkout %s", worktree_dir)
                return None
            dirty = _review_checkout_dirty(worktree_dir)
            if review_refresh_owner is not None:
                git_dir, _ = identity
                if review_primary is None or review_primary != _terminal_worktree_identity(str(worktree_dir)):
                    return None
                if os.path.lexists(git_dir / _REVIEW_REFRESH_MARKER):
                    proof = _review_refresh_proof(
                        worktree_dir, repo_path, branch_ref, review_refresh_owner,
                        provisioned=provisioned,
                    )
                    if proof is None:
                        _log.warning("Review setup deferred; no refresh proof for %s", worktree_dir)
                        return None
                    resuming = True
                    pending_merge = proof.pending_merge
                    replaced_siblings = proof.replaced_siblings
                elif dirty:
                    return None
                else:
                    fresh_primary = provisioned[str(worktree_dir)] = review_primary
                refresh_git_dir = git_dir
            if dirty and not resuming:
                _log.warning("Review setup deferred; preserving %s", worktree_dir)
                return None
        if not persist and expected_repository is not None and (
            _checkout_repository_link(cursor, board_slug, repo_alias) != repository_link
        ):
            raise ValueError("linked repository changed before checkout update")
        if pending_merge is not None:
            if checkout_fence_fd is None or review_refresh_owner is None:
                return None
            before, base = pending_merge
            _run_review_refresh_git(
                checkout_fence_fd, review_refresh_owner, repo_path, branch_ref, provisioned,
                ["git", "merge", base, "-m", "Merge pinned base into task branch"],
                resume_head=before, cwd=str(worktree_dir), capture_output=True, text=True, timeout=15,
            )
            proof = _review_refresh_proof(worktree_dir, repo_path, branch_ref, review_refresh_owner)
            if proof is None or proof.pending_merge is not None:
                return None
            dirty = _review_checkout_dirty(worktree_dir)
            resuming = False
            fresh_primary = provisioned[str(worktree_dir)]
        elif not persist and assignee == "zf-builder" and not resuming:
            _d().pull_and_merge_main(worktree_dir, repo_path, default_branch, run_checkout_git=merge_git)
            dirty = _review_checkout_dirty(worktree_dir)
            if dirty and not (
                review_refresh_owner is not None and _review_refresh_proof(
                    worktree_dir, repo_path, branch_ref, review_refresh_owner,
                ) is not None
            ):
                _log.warning("Review setup could not verify its merge in %s", worktree_dir)
                return None

        if refresh_git_dir is not None and not resuming and not dirty:
            identity = _review_checkout_identity(worktree_dir, repo_path, branch_ref)
            if (
                identity is None or identity[0] != refresh_git_dir
                or fresh_primary != _terminal_worktree_identity(str(worktree_dir))
            ):
                return None
            git_dir, head = identity
            # Record the primary before the first sibling add, even when
            # merging was unnecessary. Each later sibling extends this proof.
            _write_review_refresh_marker(git_dir, {
                "owner": review_refresh_owner, "path": str(worktree_dir),
                "repo": str(git_dir.parent.parent), "branch": branch_ref, "head": head,
                "inventory": provisioned,
            })

        if board_slug and _before_finish is None:
            primary_alias = repository_link[1] if repository_link is not None else target_name
            try:
                cursor.execute(
                    "SELECT repo_alias, git_url, target_branch FROM board_repositories WHERE board_slug = ? AND repo_alias != ?",
                    (board_slug, primary_alias),
                )
                sibling_rows = [dict(r) for r in cursor.fetchall()]
                for s in sibling_rows:
                    s_alias = (s.get("repo_alias") or "").strip()
                    if not s_alias:
                        continue
                    s_alias = _validate_worktree_component(s_alias, "repo_alias")
                    s_dir = _validate_worktree_destination(
                        task_root / s_alias, task_root, worktree_base
                    )
                    if str(s_dir) in replaced_siblings:
                        continue
                    sibling_saved = (
                        review_refresh_journal is not None
                        and review_refresh_journal.has_sibling(s_dir)
                    )
                    missing = not os.path.lexists(s_dir)
                    if not missing and not sibling_saved:
                        continue
                    s_repo = _d().resolve_task_repo_path(
                        cursor, board_slug, tenant, repo_alias=s_alias
                    )
                    if not s_repo or not s_repo.exists():
                        if sibling_saved:
                            return None
                        continue
                    if review_refresh_journal is not None and not supports_durable_checkout_add(s_repo):
                        return None
                    try:
                        s_ref = None
                        if missing and not sibling_saved:
                            s_branch = (s.get("target_branch") or "main").strip()
                            try:
                                _d().sync_repo_main(s_repo, default_branch=s_branch)
                            except Exception:
                                pass
                            s_ref = f"origin/{s_branch}"
                            v = run_checkout_git(
                                ["git", "show-ref", "--verify", "--quiet", f"refs/remotes/{s_ref}"],
                                cwd=s_repo, timeout=5,
                            )
                            if v.returncode != 0:
                                v2 = run_checkout_git(
                                    ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{s_branch}"],
                                    cwd=s_repo, timeout=5,
                                )
                                s_ref = s_branch if v2.returncode == 0 else "HEAD"
                        if review_refresh_journal is None:
                            run_checkout_git(
                                ["git", "worktree", "add", "--detach", str(s_dir), s_ref],
                                check=True, cwd=s_repo, timeout=10, capture_output=True,
                            )
                            _remember_provision(s_dir)
                        else:
                            intent = review_refresh_journal.add_intent(
                                s_repo, s_dir, "HEAD", detached_ref=s_ref,
                            )
                            if intent.detached_oid is None:
                                return None
                            identity = _finish_review_checkout_add(
                                intent, ["--detach", intent.detached_oid], run_checkout_git,
                                remember=_remember_provision,
                            )
                            if identity is None:
                                return None
                    except Exception as sib_err:
                        _log.debug("Could not provision sibling worktree %s: %s", s_alias, sib_err)
                        if review_refresh_journal is not None and (
                            review_refresh_journal.has_sibling(s_dir) or os.path.lexists(s_dir)
                        ):
                            return None
            except Exception as e:
                if refresh_git_dir is not None:
                    return None
                _log.debug(
                    "Error provisioning sibling worktrees for %s: %s", board_slug, e
                )

        worktree_dir = _validate_worktree_destination(
            worktree_dir, task_root, worktree_base
        )
        if native_review is not None:
            _require_native_review_checkout(repo_path, worktree_dir, native_review, run_checkout_git)
        if persist:
            normalization = (assignee, fallback_assignee) if (
                followup is None and (fallback_assignee or owner[1] != assignee)
            ) else None
            if followup is None and str(worktree_dir) in provisioned:
                def record_inventory(_metadata):
                    from .scheduler import _has_registered_worker_for_db

                    db = database_path_for_connection(cursor.connection, db_path)
                    if not _has_registered_worker_for_db(task_id, db):
                        cursor.execute(
                            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                            "SELECT id, 'dispatcher', 'worktree_provisioned', ?, ? FROM tasks "
                            "WHERE id = ? AND worker_pid IS NULL AND status <> 'done'",
                            (json.dumps(provisioned), int(time.time()), task_id),
                        )
                followup = record_inventory

            if not durable and followup is not None:
                _commit_checkout_owner(
                    cursor, task_id, owner, raw, meta,
                    publication=(str(worktree_dir), branch_name),
                    claim_repository=expected_repository, normalization=normalization, followup=followup,
                )
            elif not durable:
                cursor.execute(
                    "UPDATE tasks SET workspace_kind = 'dir', workspace_path = ?, branch_name = ? "
                    f"WHERE id = ? AND {_checkout_owner_match(owner)} AND metadata IS ?",
                    (str(worktree_dir), branch_name, task_id, *owner, raw),
                )
                if cursor.rowcount != 1:
                    raise ValueError("checkout owner changed during setup")
                owner = [*owner[:-3], "dir", str(worktree_dir), branch_name]
                _normalize_checkout_assignee(
                    cursor, task_id, owner, raw, assignee, fallback=fallback_assignee,
                )
            else:
                raw, meta = _require_checkout_attempt(cursor, task_id, owner, journal)
                del meta[_PENDING_CHECKOUT_ADD]
                _commit_checkout_owner(
                    cursor, task_id, owner, raw, meta,
                    claim_repository=(board_slug, repo_alias, repository_link),
                    normalization=normalization, followup=followup,
                )
        steps.end("ok", f"{worktree_dir} branch={branch_name}")
        return str(worktree_dir)
    except Exception as e:
        if fenced:
            _fresh_review.refusal = (
                "Git could not provision the exact fresh native checkout"
                if isinstance(e, subprocess.SubprocessError)
                else str(e)[:500]
            )
        steps.end("error", f"{type(e).__name__}: {e}")
        _log.warning(
            "Worktree setup skipped or failed for task %s (%s): %s",
            task_id,
            repo_path,
            e,
        )
        if (
            not fenced
            and checkout_fence_fd is not None
            and review_refresh_owner is None
            and not guarded
            and not has_pending
            and task_root.exists()
        ):
            try:
                if not any(task_root.iterdir()):
                    task_root.rmdir()
            except Exception:
                pass
        return None
    finally:
        fences.close()


def _matches_validated_checkout(
    persisted: str | None, validated: str | None
) -> bool:
    """Compare spellings for filesystem work; ownership still uses the raw row."""
    if persisted == validated:
        return True
    if not persisted or not validated:
        return False
    try:
        return Path(persisted).resolve() == Path(validated)
    except (OSError, RuntimeError, ValueError):
        return False


def _confirm_packaging_worker_stop(
    cursor: sqlite3.Cursor,
    expected_row: sqlite3.Row | dict[str, Any],
    meta: dict[str, Any],
    db_path: Path | None,
    *,
    require_target: bool = False,
) -> bool:
    from .scheduler import (
        _has_confirmed_reaped_builder,
        _has_detached_worker_fields,
        _has_registered_worker_for_db,
        _has_unresolved_worker_evidence,
        _owns_committed_snapshot,
        _review_poll_snapshot,
        _stop_polled_review_worker,
    )

    if not _owns_committed_snapshot(
        cursor.connection, *_review_poll_snapshot(expected_row)
    ):
        return False
    if _has_confirmed_reaped_builder(expected_row, meta):
        if not _has_registered_worker_for_db(
            expected_row["id"],
            db_path.resolve() if db_path else database_path_for_connection(cursor.connection),
        ):
            return True
    if require_target:
        identity = meta.get("worker_process_identity")
        execution = meta.get("worker_execution_id")
        if (
            not isinstance(execution, str)
            or not execution
            or not _identity_matches_database(identity, db_path)
        ):
            return False
        pid = _identity_pid(identity)
        if any(
            evidence is not None and evidence != pid
            for evidence in (expected_row["worker_pid"], meta.get("worker_pid"))
        ) or any(
            isinstance(session, dict)
            and session.get("status") == "ongoing"
            and (
                session.get("pid") != pid
                or session.get("worker_execution_id") not in (None, execution)
            )
            for session in meta.get("sessions") or ()
        ):
            return False
    return _stop_polled_review_worker(
        cursor,
        expected_row,
        "package.failure",
        require_target=(
            require_target
            or not _has_detached_worker_fields(expected_row, meta)
            or _has_unresolved_worker_evidence(expected_row, meta, db_path)
        ),
    )


def _load_retry_metadata(
    cursor: sqlite3.Cursor, task_id: str, row: sqlite3.Row | dict[str, Any] | None
) -> dict[str, Any]:
    if row is None:
        stored = cursor.execute(
            "SELECT metadata FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        raw_meta = stored[0] if stored is not None else None
    else:
        raw_meta = row["metadata"]
    try:
        return json.loads(raw_meta or "{}")
    except (TypeError, ValueError):
        return {}


def _retry_exhausted_destination(
    meta: dict[str, Any], manual_purpose: str
) -> tuple[str, str, str]:
    if int(meta.get("orchestrator_recovery_count", 0)) < 1:
        meta["triage_phase"] = "recovery"
        return "todo", "zf-orchestrator", "for zf-orchestrator recovery"
    meta["blocked_reason_type"] = "stuck"
    return "blocked", "human", manual_purpose


def _transition_retry(
    cursor: sqlite3.Cursor,
    task_id: str,
    status: str,
    assignee: str,
    reason: str | None,
    meta: dict[str, Any],
    *,
    worker_snapshot: dict[str, Any] | None,
    expected_assignee: str | None = None,
    finalize_worker_session: bool = False,
) -> None:
    """Transition within the transaction and ownership scope set by the caller."""
    guarded = worker_snapshot is not None
    transition_task(
        cursor.connection,
        task_id,
        status,
        target_assignee=assignee,
        blocked_reason=reason,
        metadata_patch=meta,
        actor="dispatcher",
        worker_teardown_done=guarded,
        worker_teardown_snapshot=worker_snapshot,
        worker_execution_id=meta.get("worker_execution_id") if guarded else None,
        expected_assignee=expected_assignee,
        caller_managed_transaction=guarded,
        finalize_worker_session=finalize_worker_session,
    )


def _record_retry_activity(
    cursor: sqlite3.Cursor,
    task_id: str,
    now: int,
    action: str,
    details: str,
    comment: str,
    *,
    warn_on_comment_error: bool = False,
) -> None:
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', ?, ?, ?)",
        (task_id, action, details, now),
    )
    try:
        cursor.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'dispatcher', ?, ?)",
            (task_id, comment, now),
        )
    except sqlite3.Error as exc:
        if warn_on_comment_error:
            _log.warning(
                "Failed to insert precommit failure comment for task %s: %s", task_id, exc
            )
        else:
            _log.debug("Failed to record task comment for conflict: %s", exc)


def _handle_local_merge_conflict(
    cursor: sqlite3.Cursor,
    task_id: str,
    conflict_files: list[str],
    now: int,
    *,
    expected_row: sqlite3.Row | dict[str, Any] | None = None,
    db_path: Path | None = None,
) -> None:
    """Handle a local merge conflict when syncing task branch with main before push."""
    if _legacy_fence.active():
        return
    max_conflict_retries = int(os.environ.get("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3"))

    from .scheduler import _lock_packaging_snapshot

    conn = cursor.connection
    guarded = expected_row is not None
    try:
        if guarded and expected_row["id"] != task_id:
            return
        meta = _load_retry_metadata(cursor, task_id, expected_row)

        retries = int(meta.get("conflict_retries", 0))
        if retries > max_conflict_retries:
            _log.debug(
                "Task %s has already reached conflict retries limit (%d > %d); skipping duplicate conflict failure handling",
                task_id,
                retries,
                max_conflict_retries,
            )
            return
        if guarded and not _confirm_packaging_worker_stop(
            cursor, expected_row, meta, db_path
        ):
            return
        retries += 1
        meta["conflict_retries"] = retries
        meta.pop("awaiting_pr", None)

        file_msg = f" in: {', '.join(conflict_files)}" if conflict_files else ""
        reason = None
        if retries > max_conflict_retries:
            reason = f"Merge conflict resolution exceeded {max_conflict_retries} attempts{file_msg}"
            meta.update(blocked_reason=reason, failure_summary=reason)
            status, assignee, purpose = _retry_exhausted_destination(
                meta, "for manual review and resolution"
            )
            action = "pr_conflict_failed"
            details = f"{reason}. Moved to {status} {purpose}."
            comment = (
                f"🚨 **Merge Conflict Resolution Failed**: Pulling latest main branch encountered conflicts{file_msg}. "
                f"Automatic resolution was attempted {retries - 1} times without success. "
                f"Task has been moved to **{status}** {purpose}."
            )
        else:
            status, assignee = "todo", "zf-builder"
            action = "pr_conflict"
            details = f"Merge conflict with main branch detected{file_msg}. Routed back to zf-builder for resolution."
            comment = (
                f"🚨 **Merge Conflict Detected**: Pulling latest main branch encountered conflicts{file_msg}. "
                "Worktree has been left with conflict markers for resolution. "
                "Please reconcile conflict markers, verify tests pass, and commit."
            )

        with conn if guarded else nullcontext():
            if guarded and _lock_packaging_snapshot(cursor, expected_row) is None:
                return
            _transition_retry(
                cursor, task_id, status, assignee, reason, meta,
                worker_snapshot=dict(expected_row) if guarded else None,
            )
            _record_retry_activity(cursor, task_id, now, action, details, comment)
    except sqlite3.Error as exc:
        if not guarded:
            raise
        _log.warning("Task %s could not record conflict retry: %s", task_id, exc)


def _delete_remote_branch(task_id: str, repo_path: Path) -> None:
    """Best-effort deletion of the remote ``task/<task_id>`` branch on origin."""
    if _legacy_fence.active() or not task_id:
        return
    if not repo_path or not Path(repo_path).exists():
        return
    branch = f"task/{task_id}"
    try:
        res = subprocess.run(
            ["git", "push", "origin", "--delete", branch],
            check=False,
            cwd=str(repo_path),
            capture_output=True,
            timeout=_REMOTE_BRANCH_DELETE_TIMEOUT,
            env=git_subprocess_env(),
        )
    except subprocess.TimeoutExpired:
        _log.warning(
            "Remote branch delete timed out after %ss for %s; leaving remote branch for manual cleanup",
            _REMOTE_BRANCH_DELETE_TIMEOUT,
            branch,
        )
        return
    except Exception as e:
        _log.warning("Remote branch delete failed for %s: %s", branch, e)
        return
    if res.returncode != 0:
        _log.warning(
            "Remote branch delete failed for %s (rc=%s): %s",
            branch,
            res.returncode,
            (res.stderr or res.stdout or "").strip(),
        )
    else:
        _log.info("Deleted remote branch %s (PR archived)", branch)


@contextmanager
def _inherit_checkout_lock(fd: int):
    if os.name != "nt":
        yield {"pass_fds": (fd,)}
        return

    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    startupinfo = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})
    os.set_handle_inheritable(handle, True)
    try:
        yield {"startupinfo": startupinfo, "close_fds": True}
    finally:
        os.set_handle_inheritable(handle, False)


def _run_fenced_checkout_git(fd: int, *args, **kwargs) -> subprocess.CompletedProcess:
    with _inherit_checkout_lock(fd) as options:
        return subprocess.run(*args, **kwargs, **options)


_REVIEW_REFRESH_MARKER = "zerofactory-review-refresh.json"


def _review_git_output(checkout: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=checkout, env=git_subprocess_env(),
        capture_output=True, text=True, check=True, timeout=5,
    ).stdout.strip()


class _TerminalInventoryInconclusive(OSError):
    """Capture failed; only a complete filesystem candidate set can be retried."""

    def __init__(
        self, workspace: str, cause: Exception,
        candidates: dict[str, dict[str, str]] | None = None,
    ):
        super().__init__(f"Cannot verify terminal checkout {workspace}: {cause}")
        self.candidates = candidates


def _terminal_worktree_candidate(workspace: Path) -> dict[str, str] | None:
    """Pin a registered linked checkout without trusting a Git subprocess."""
    git_file = workspace / ".git"
    try:
        directory = workspace.lstat()
        if not stat.S_ISDIR(directory.st_mode):
            return None
        pointer = git_file.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(pointer.st_mode):
        return None
    with git_file.open("rb") as file:
        if file.read(8) != b"gitdir: ":
            return None
        # Git does not accept gitfiles larger than 1 MiB.
        target = file.read(1024 * 1024 - 7)
    if len(target) > 1024 * 1024 - 8:
        return None
    target = target.rstrip(b"\r\n")
    if not target or b"\0" in target:
        return None
    target_dir = workspace / os.fsdecode(target)
    try:
        git_dir = target_dir.resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError):
        if target_dir.parent.name == "worktrees":
            raise  # A linked-looking registration may be temporarily unavailable.
        return None
    admin = git_dir.stat()
    if not stat.S_ISDIR(admin.st_mode) or git_dir.parent.name != "worktrees":
        return None
    try:
        backlink = (git_dir / "gitdir").read_text(encoding="utf-8").rstrip("\r\n")
    except FileNotFoundError:
        # A standalone gitdir has neither of the linked registration files.
        try:
            (git_dir / "commondir").lstat()
        except FileNotFoundError:
            return None
        raise
    if not backlink or (git_dir / backlink).resolve() != git_file:
        return None

    common_dir = git_dir.parent.parent
    common = common_dir.stat()
    head = (git_dir / "HEAD").read_text(encoding="utf-8").rstrip("\r\n")
    if head.startswith("ref: refs/heads/"):
        branch = head.removeprefix("ref: ")
    elif re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        branch = "HEAD"
    else:
        raise ValueError(f"Invalid linked checkout HEAD at {workspace}")
    return {
        "workspace": str(workspace),
        "workspace_inode": f"{directory.st_dev}:{directory.st_ino}",
        "git_file": f"{pointer.st_dev}:{pointer.st_ino}:{pointer.st_ctime_ns}",
        "git_dir": str(git_dir),
        "git_dir_inode": f"{admin.st_dev}:{admin.st_ino}",
        "common_dir": str(common_dir),
        "common_dir_inode": f"{common.st_dev}:{common.st_ino}",
        "branch": branch,
    }


def _confirm_terminal_worktree_candidate(candidate: dict[str, str]) -> None:
    workspace = Path(candidate["workspace"])
    top, directory, common, branch = _review_git_output(
        workspace, "rev-parse", "--path-format=absolute", "--show-toplevel",
        "--absolute-git-dir", "--git-common-dir", "--symbolic-full-name", "HEAD",
    ).splitlines()
    git_paths = Path(top), Path(directory), Path(common)
    if (
        not all(path.is_absolute() for path in git_paths)
        or git_paths[0].resolve(strict=True) != workspace
        or str(git_paths[1].resolve(strict=True)) != candidate["git_dir"]
        or str(git_paths[2].resolve(strict=True)) != candidate["common_dir"]
        or branch != candidate["branch"]
    ):
        raise ValueError(f"Git resolved a different checkout at {workspace}")


def _terminal_worktree_identity(
    workspace_path: str, *, strict: bool = False,
) -> dict[str, str] | None:
    """Identify a linked checkout independently of its HEAD commit."""
    try:
        workspace = Path(workspace_path)
        if stat.S_ISLNK(workspace.lstat().st_mode):
            return None
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if strict:
            raise _TerminalInventoryInconclusive(workspace_path, exc) from exc
        return None
    try:
        candidate = _terminal_worktree_candidate(workspace.resolve(strict=True))
        if candidate is not None:
            _confirm_terminal_worktree_candidate(candidate)
        return candidate
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        if strict:
            raise _TerminalInventoryInconclusive(workspace_path, exc) from exc
        return None


def _provisioned_terminal_inventory(
    cursor: sqlite3.Cursor, task_id: str, workspace_path: str,
) -> dict[str, dict[str, str]] | None:
    """Find exact checkouts provisioned after the last cleanup retirement."""
    # Retention keeps the last task-local boundary. Without one, no activity
    # row can prove a checkout was provisioned after retirement.
    event = cursor.execute(
        "SELECT details FROM task_activity WHERE task_id = ? AND actor = 'dispatcher' "
        "AND action = 'worktree_provisioned' AND id > ("
        "SELECT MAX(id) FROM task_activity WHERE task_id = ? AND ("
        "action IN ('review_park_cleanup_retired', 'terminal_checkout_cleanup_retired') OR "
        "(action = 'move' AND details LIKE 'Moved from done to %'))) "
        "ORDER BY id DESC LIMIT 1",
        (task_id, task_id),
    ).fetchone()
    if event is not None:
        try:
            inventory = json.loads(event[0])
        except (TypeError, ValueError):
            return None
        if isinstance(inventory, dict) and inventory.get(workspace_path):
            return inventory
    return None


def _record_review_checkout_provision(
    cursor: sqlite3.Cursor, row: sqlite3.Row | dict[str, Any], checkout: str,
    provisioned: dict[str, dict[str, str]], now: int,
) -> None:
    """Record exact replacement ownership inside the successful handoff transaction."""
    if checkout in provisioned:
        cursor.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'dispatcher', 'worktree_provisioned', ?, ?)",
            (row["id"], json.dumps(provisioned), now),
        )


def _review_checkout_identity(
    checkout: Path, repo_path: Path, branch: str,
) -> tuple[Path, str] | None:
    """Identify a linked checkout of this branch and this repository."""
    try:
        top, directory, common, head, actual_branch = _review_git_output(
            checkout, "rev-parse", "--path-format=absolute", "--show-toplevel",
            "--absolute-git-dir", "--git-common-dir", "HEAD", "--symbolic-full-name", "HEAD",
        ).splitlines()
        repo_common = _review_git_output(
            repo_path, "rev-parse", "--path-format=absolute", "--git-common-dir",
        )
        git_dir = Path(directory).resolve()
        common_dir = Path(common).resolve()
        if (
            Path(top).resolve() == checkout
            and git_dir.parent == common_dir / "worktrees"
            and common_dir == Path(repo_common).resolve()
            and actual_branch == branch
        ):
            return git_dir, head
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _run_review_refresh_git(
    fence_fd: int, owner: str, repo_path: Path, branch: str,
    provisioned: dict[str, dict[str, str]], command: list[str], *,
    resume_head: str | None = None, **kwargs,
) -> subprocess.CompletedProcess:
    if command[:2] != ["git", "merge"]:
        # A refresh may start a merge, not commit a preexisting one.
        raise ValueError("review checkout already has a merge in progress")
    checkout = Path(kwargs["cwd"])
    identity = _review_checkout_identity(checkout, repo_path, branch)
    if (
        identity is None
        or not provisioned.get(str(checkout))
        or provisioned[str(checkout)] != _terminal_worktree_identity(str(checkout))
        or _review_checkout_dirty(checkout)
    ):
        raise ValueError(f"review checkout changed before merging: {checkout}")
    git_dir, head = identity
    if resume_head is not None:
        if head != resume_head:
            raise ValueError(f"review checkout moved before resuming merge: {checkout}")
        return _run_fenced_checkout_git(fence_fd, command, **kwargs)
    base = _review_git_output(checkout, "rev-parse", "--verify", f"{command[2]}^{{commit}}")
    marker_data: dict[str, Any] = {
        "owner": owner, "path": str(checkout), "repo": str(git_dir.parent.parent),
        "branch": branch, "head": head, "base": base, "inventory": provisioned,
    }
    # Publish the intent before Git mutates the checkout, and pin the merge
    # to the recorded commit even if another fetch moves the base ref.
    _write_review_refresh_marker(git_dir, marker_data)
    return _run_fenced_checkout_git(fence_fd, [*command[:2], base, *command[3:]], **kwargs)


def _write_review_refresh_marker(git_dir: Path, marker_data: dict[str, Any]) -> None:
    temp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=git_dir, delete=False) as file:
            temp = Path(file.name)
            json.dump(marker_data, file)
            file.flush()
            os.fsync(file.fileno())
        temp.replace(git_dir / _REVIEW_REFRESH_MARKER)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _checkout_add_inventory_identity(
    intent: CheckoutAddIntent, proof: CheckoutAddProof, run_git,
) -> dict[str, str] | None:
    """Translate verified registration into the existing terminal inventory format."""
    checkout = Path(intent.checkout)
    identity = _terminal_worktree_identity(intent.checkout)
    if (
        identity is None
        or (identity["workspace"], identity["git_dir"], identity["common_dir"], identity["branch"])
        != (intent.checkout, proof.git_dir, intent.common_dir, intent.branch_ref)
        or load_checkout_add(intent, run_git=run_git) != proof
        or _terminal_worktree_candidate(checkout) != identity
    ):
        return None
    return identity


def _finish_review_checkout_add(
    intent: CheckoutAddIntent, ref: list[str], run_git, *, remember=None,
) -> dict[str, str] | None:
    proof = add_locked_checkout(intent, ref, run_git=run_git)
    checkout = Path(intent.checkout)
    identity = _checkout_add_inventory_identity(intent, proof, run_git)
    if identity is None or (proof.locked and _review_checkout_dirty(checkout)):
        return None
    if remember is not None:
        # This is terminal inventory, not authorization to unlock. Only
        # the shared receipt can resume a completed unlock.
        remember(checkout, identity)
    return identity if finish_checkout_add(intent, proof, run_git=run_git) else None


@dataclass(frozen=True)
class _ReviewRefreshProof:
    pending_merge: tuple[str, str] | None = None
    replaced_siblings: frozenset[str] = frozenset()


def _review_refresh_proof(
    checkout: Path, repo_path: Path, branch: str, owner: str, *,
    provisioned: dict[str, dict[str, str]] | None = None,
) -> _ReviewRefreshProof | None:
    identity = _review_checkout_identity(checkout, repo_path, branch)
    if identity is None:
        return None
    git_dir, head = identity
    try:
        marker = json.loads((git_dir / _REVIEW_REFRESH_MARKER).read_text(encoding="utf-8"))
        if not isinstance(marker, dict):
            return None
        inventory = marker.pop("inventory", None)
        path = str(checkout)
        if not isinstance(inventory, dict) or (
            not inventory.get(path) or inventory[path] != _terminal_worktree_identity(path)
        ):
            return None
        expected = {
            "owner": owner, "path": str(checkout), "repo": str(git_dir.parent.parent),
            "branch": branch, "head": head,
        }
        pending_merge = None
        if "base" not in marker:
            matched = marker == expected and not _review_checkout_dirty(checkout)
        elif (git_dir / "MERGE_HEAD").exists():
            base = _review_git_output(checkout, "rev-parse", "--verify", "MERGE_HEAD^{commit}")
            matched = (
                marker == dict(expected, base=base)
                and (git_dir / "MERGE_HEAD").read_text(encoding="ascii").split() == [base]
                and _review_git_output(checkout, "rev-parse", "--verify", "ORIG_HEAD^{commit}") == head
            )
        else:
            base, before = marker["base"], marker.get("head")
            if (
                not isinstance(base, str) or not isinstance(before, str)
                or marker != dict(expected, head=before, base=base)
                or _review_checkout_dirty(checkout)
            ):
                return None
            if head == before:
                # Git may not yet have started. Replay the pinned commit, not
                # the current base ref, if it still needs to be merged.
                if _review_git_output(checkout, "rev-parse", "--verify", f"{base}^{{commit}}") != base:
                    return None
                if _review_git_output(checkout, "merge-base", head, base) != base:
                    pending_merge = (before, base)
                matched = True
            else:
                # A completed merge removes MERGE_HEAD before the caller can
                # replace its intent. Accept only that exact clean outcome.
                matched = (
                    _review_git_output(checkout, "rev-parse", "--verify", "ORIG_HEAD^{commit}") == before
                    and (
                        (
                            head == base
                            and _review_git_output(checkout, "merge-base", before, head) == before
                        )
                        or _review_git_output(
                            checkout, "rev-list", "--parents", "-n", "1", head,
                        ).split() == [head, before, base]
                    )
                )
        if not matched:
            return None
        replaced_siblings = set()
        if provisioned is not None:
            verified = {path: inventory[path]}
            for sibling, proof in inventory.items():
                if (
                    sibling != path and Path(sibling).parent == checkout.parent
                    and isinstance(proof, dict) and proof.get("workspace") == sibling
                ):
                    # An inconclusive probe defers handoff; a replacement is
                    # neither part of the inventory nor eligible for recovery.
                    if _terminal_worktree_identity(sibling, strict=True) == proof:
                        verified[sibling] = proof
                    else:
                        replaced_siblings.add(sibling)
            provisioned.update(verified)
        return _ReviewRefreshProof(pending_merge, frozenset(replaced_siblings))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _review_checkout_status(checkout: Path, *, ignored: str = "traditional", strict: bool = False) -> bytes:
    command = ["git"]
    if strict:
        command += ["-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"]
    result = subprocess.run(
        [*command, "status", "--porcelain=v1", "-z", "--untracked-files=all",
         f"--ignored={ignored}", "--ignore-submodules=none"],
        cwd=checkout, capture_output=True, check=True, timeout=5,
        env=git_subprocess_env(),
    )
    if strict and result.stderr:
        raise ValueError(f"Git could not confirm checkout status: {os.fsdecode(result.stderr).strip()}")
    return result.stdout


def _review_checkout_merging(checkout: Path) -> bool:
    return Path(_review_git_output(
        checkout, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD",
    )).exists()


def _review_checkout_dirty(checkout: Path, *, strict: bool = False) -> bool:
    return bool(_review_checkout_status(checkout, strict=strict)) or _review_checkout_merging(checkout)


def _remove_clean_review_worktrees(
    workspace: Path, repo_path: Path, task_root: Path | None, fence_fd: int,
) -> bool:
    """Preflight all checkouts before dropping any, and never force or sweep."""
    if _legacy_fence.active():
        return False
    checkouts = []
    try:
        try:
            workspace.lstat()
        except FileNotFoundError:
            primary_exists = False
        else:
            primary_exists = True
            common = _linked_review_worktree_common(workspace)
            if common is None or common != Path(_review_git_output(
                repo_path, "rev-parse", "--path-format=absolute", "--git-common-dir",
            )).resolve(strict=True):
                return False
            if task_root is not None and _review_git_output(
                workspace, "symbolic-ref", "--quiet", "HEAD",
            ) != f"refs/heads/task/{task_root.name}":
                _log.warning("Review checkout refresh deferred; unexpected branch at %s", workspace)
                return False
        if task_root is not None and workspace.parent == task_root and task_root.is_dir():
            checkouts.extend(_sibling_worktrees(workspace, task_root))
        if primary_exists:
            checkouts.append((workspace, repo_path))
        for checkout, _ in checkouts:
            if _review_checkout_dirty(checkout):
                _log.warning("Review checkout refresh deferred; uncommitted files in %s", checkout)
                return False
        # A retry may provision a missing primary but must not retire siblings
        # without a valid original primary to establish the cleanup scope.
        if not primary_exists:
            return True
        for checkout, repo in checkouts:
            _run_fenced_checkout_git(
                fence_fd, ["git", "worktree", "remove", str(checkout)],
                cwd=repo, capture_output=True, check=True, timeout=_WORKTREE_REMOVE_TIMEOUT,
                env=git_subprocess_env(),
            )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _log.warning("Review checkout refresh deferred for %s: %s", workspace, exc)
        return False
    return True


def _is_sibling_worktree(path: Path) -> bool:
    return not path.is_symlink() and (path / ".git").is_file()


def _worktree_removal_repo(common_dir: Path) -> Path:
    return common_dir.parent if common_dir.name == ".git" else common_dir


def _linked_review_worktree_common(checkout: Path) -> Path | None:
    """Recognize a linked registration before invoking Git on an arbitrary gitfile."""
    gitfile = checkout / ".git"
    try:
        pointer = gitfile.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(pointer.st_mode):
        return None
    with gitfile.open("rb") as file:
        if file.read(8) != b"gitdir: ":
            return None
        # Git itself only accepts gitfiles up to 1 MiB.
        target = file.read(1024 * 1024).rstrip(b"\r\n")
    if not target or b"\0" in target or len(target) > 1024 * 1024 - 8:
        return None
    try:
        git_dir = (checkout / os.fsdecode(target)).resolve(strict=True)
        if git_dir.parent.name != "worktrees" or not stat.S_ISDIR(git_dir.stat().st_mode):
            return None
    except (FileNotFoundError, NotADirectoryError):
        return None
    try:
        backlink = (git_dir / "gitdir").read_text(encoding="utf-8").rstrip("\r\n")
    except FileNotFoundError:
        # Neither linked-worktree administrative file exists in an empty or
        # standalone gitdir. A broken registration must instead defer refresh.
        try:
            (git_dir / "commondir").lstat()
        except FileNotFoundError:
            return None
        raise
    if not backlink or (git_dir / backlink).resolve() != gitfile:
        return None

    top, directory, common = _review_git_output(
        checkout, "rev-parse", "--path-format=absolute", "--show-toplevel",
        "--absolute-git-dir", "--git-common-dir",
    ).splitlines()
    common_dir = Path(common).resolve(strict=True)
    if Path(top).resolve(strict=True) != checkout or Path(directory).resolve(strict=True) != git_dir:
        raise ValueError(f"Git resolved a different worktree for {checkout}")
    if git_dir.parent != common_dir / "worktrees":
        raise ValueError(f"Git resolved a different worktree registry for {checkout}")
    return common_dir


def _sibling_worktrees(workspace: Path, task_root: Path):
    """Enumerate only direct linked checkouts in a validated per-task root."""
    for sibling in task_root.iterdir():
        if sibling != workspace and not stat.S_ISLNK(sibling.lstat().st_mode):
            common = _linked_review_worktree_common(sibling)
            if common is not None:
                yield sibling, _worktree_removal_repo(common)


def _remove_worktree(
    workspace_path: str | None, repo_path: Path, *, task_root: Path | None = None,
    checkout_fence_fd: int | None = None,
    park_fence_fd: int | None = None,
) -> bool | None:
    """Remove the exact checkout, or also its siblings outside a first-park fence."""
    if _legacy_fence.active():
        return False
    parking = park_fence_fd is not None
    if not workspace_path:
        return True if checkout_fence_fd is not None or parking else None
    workspace = Path(workspace_path)
    if workspace.is_symlink():
        return False
    try:
        workspace = workspace.resolve()
        if task_root is not None and (
            task_root.resolve() != task_root or not workspace.is_relative_to(task_root)
        ):
            return False
    except (OSError, RuntimeError):
        return False
    if checkout_fence_fd is not None:
        return _remove_clean_review_worktrees(workspace, repo_path, task_root, checkout_fence_fd)
    if not parking and task_root is not None and workspace.parent == task_root and task_root.is_dir():
        try:
            for sibling in task_root.iterdir():
                if sibling == workspace:
                    continue
                try:
                    if not _is_sibling_worktree(sibling):
                        continue
                    common = _review_git_output(
                        sibling, "rev-parse", "--path-format=absolute", "--git-common-dir",
                    )
                    subprocess.run(
                        ["git", "worktree", "remove", str(sibling), "--force"],
                        cwd=_worktree_removal_repo(Path(common)), capture_output=True,
                        check=True, timeout=_WORKTREE_REMOVE_TIMEOUT, env=git_subprocess_env(),
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    _log.warning("Could not cleanly remove sibling worktree %s: %s", sibling, exc)
        except OSError as exc:
            _log.warning("Could not enumerate sibling worktrees in %s: %s", task_root, exc)
    run_checkout_git = subprocess.run
    if park_fence_fd is not None:
        run_checkout_git = partial(_run_fenced_checkout_git, park_fence_fd)
        try:
            workspace.lstat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
    elif not workspace.exists():
        return None

    workspace_path = str(workspace)
    try:
        result = run_checkout_git(
            ["git", "worktree", "remove", workspace_path, "--force"],
            check=False,
            cwd=str(repo_path),
            capture_output=True,
            timeout=_WORKTREE_REMOVE_TIMEOUT,
            env=git_subprocess_env(),
        )
    except subprocess.TimeoutExpired:
        _log.warning(
            "Worktree remove timed out after %ss for %s; falling back to 'git worktree prune'",
            _WORKTREE_REMOVE_TIMEOUT,
            workspace_path,
        )
        try:
            run_checkout_git(
                ["git", "worktree", "prune"],
                check=False,
                cwd=str(repo_path),
                capture_output=True,
                timeout=_WORKTREE_REMOVE_TIMEOUT,
            )
        except subprocess.TimeoutExpired as e:
            _log.warning(
                "Worktree prune also timed out after %ss for %s: %s",
                _WORKTREE_REMOVE_TIMEOUT,
                workspace_path,
                e.cmd,
            )
        except OSError:
            if not parking:
                raise
        return False if parking else None
    except Exception as e:
        _log.warning("Worktree remove failed for %s: %s", workspace_path, e)
        if parking:
            return False

    if Path(workspace_path).exists():
        try:
            run_checkout_git(
                ["git", "worktree", "prune"],
                check=False,
                cwd=str(repo_path),
                capture_output=True,
                timeout=_WORKTREE_REMOVE_TIMEOUT,
            )
        except subprocess.TimeoutExpired as e:
            _log.warning(
                "Worktree prune timed out after %ss for %s: %s",
                _WORKTREE_REMOVE_TIMEOUT,
                workspace_path,
                e.cmd,
            )
        except OSError:
            if not parking:
                raise
        if Path(workspace_path).exists():
            _log.warning(
                "Worktree directory still present after cleanup attempts: %s",
                workspace_path,
            )

    if parking:
        try:
            workspace.lstat()
        except FileNotFoundError:
            return result.returncode == 0
        except OSError:
            pass
        return False

    if task_root is not None and workspace.parent == task_root:
        try:
            task_root.rmdir()
        except OSError:
            pass


def _terminal_workspace_boundary(
    workspace_path: str, repo_path: Path, board_slug: str | None, task_id: str, *,
    strict: bool = False,
) -> tuple[Path, Path] | None:
    from .scheduler import _task_worktree_boundary

    try:
        workspace = Path(workspace_path)
        try:
            if stat.S_ISLNK(workspace.lstat().st_mode):
                return None
        except (FileNotFoundError, NotADirectoryError):
            pass
        base, task_root = _task_worktree_boundary(board_slug, task_id, repo_path)
        workspace = _validate_worktree_destination(workspace, task_root, base)
        if task_root.resolve() == task_root:
            return workspace, task_root
    except (OSError, RuntimeError):
        if strict:
            raise
    except ValueError:
        pass  # An unsafe destination grants no cleanup authority.
    return None


def _terminal_worktree_inventory(
    workspace_path: str, repo_path: Path, board_slug: str | None, task_id: str, *,
    expected_candidates: dict[str, dict[str, str]] | None = None,
) -> dict[str, dict[str, str]] | None:
    """Verify the entire captured set, or retry exactly the original candidates."""
    pinned = expected_candidates
    try:
        boundary = _terminal_workspace_boundary(
            workspace_path, repo_path, board_slug, task_id, strict=True,
        )
        if boundary is None:
            return None
        workspace, task_root = boundary
        primary_path = str(workspace)
        primary = _terminal_worktree_candidate(workspace)
        if primary is None or (pinned is not None and primary != pinned.get(primary_path)):
            return None

        if pinned is None:
            candidates = {primary_path: primary}
            if workspace.parent == task_root:
                for sibling in task_root.iterdir():
                    if sibling != workspace:
                        candidate = _terminal_worktree_candidate(sibling)
                        if candidate is not None:
                            candidates[str(sibling)] = candidate
            # No identity failure can leave a truncated candidate list.
            pinned = candidates
        else:
            for path, candidate in pinned.items():
                if path == primary_path:
                    continue
                sibling = Path(path)
                if (
                    workspace.parent != task_root or sibling.parent != task_root
                    or candidate is None or _terminal_worktree_candidate(sibling) != candidate
                ):
                    return None
        repo_common = _review_git_output(
            repo_path, "rev-parse", "--path-format=absolute", "--git-common-dir",
        )
        if not Path(repo_common).is_absolute():
            raise ValueError(f"Git did not report an absolute common directory for {repo_path}")
        if primary["common_dir"] != str(Path(repo_common).resolve(strict=True)):
            return None

        for candidate in pinned.values():
            _confirm_terminal_worktree_candidate(candidate)
        return pinned
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise _TerminalInventoryInconclusive(workspace_path, exc, pinned) from exc


def _review_artifact_roots(status: bytes) -> set[tuple[bytes, ...]]:
    """Accept only ignored entries inside explicit disposable-directory names."""
    records = status.split(b"\0")
    if records.pop() != b"":
        return set()
    roots = set()
    for record in records:
        if not record.startswith(b"!! "):
            return set()  # Includes tracked changes, unmerged paths, and renames.
        parts = tuple(record[3:].removesuffix(b"/").split(b"/"))
        if any(part in {b"", b".", b".."} for part in parts):
            return set()
        if parts[0] in {b".pytest_cache", b".ruff_cache", b"node_modules"}:
            roots.add(parts[:1])
        elif b"__pycache__" in parts:
            roots.add(parts[:parts.index(b"__pycache__") + 1])
        else:
            return set()
    return roots


@contextmanager
def _open_review_directory(fd: int, parts: Iterable[str | bytes], *, create: bool = False):
    """Walk from a pinned directory descriptor without following a symlink."""
    with ExitStack() as stack:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass  # Open below still requires a real directory.
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def _review_checkout_index_safe(checkout: Path, roots: set[tuple[bytes, ...]]) -> bool:
    index = subprocess.run(
        ["git", "ls-files", "-v", "--cached", "--full-name", "-z"],
        cwd=checkout, capture_output=True, check=True, timeout=5, env=git_subprocess_env(),
    )
    # The index still contains clean, skip-worktree, and assume-unchanged paths.
    # A tracked ancestor (including a gitlink) also forbids the move.
    ancestors = {root[:depth] for root in roots for depth in range(1, len(root))}
    tracked = index.stdout.split(b"\0")
    if index.stderr or tracked.pop() != b"":
        return False
    for record in tracked:
        if not record.startswith(b"H "):
            return False  # Status cannot prove skip-worktree/assume-unchanged entries clean.
        if not roots:
            continue
        parts = tuple(record[2:].split(b"/"))
        if parts in ancestors or any(parts[:depth] in roots for depth in range(1, len(parts) + 1)):
            return False
    return True


def _retain_review_artifact_roots(
    workspace: Path, task_root: Path, board_slug: str | None, task_id: str,
    inventory: dict[str, dict[str, str]], roots: set[tuple[bytes, ...]],
    verify_before_retirement: Callable[[], bool] | None,
) -> bool:
    if not board_slug or os.open not in os.supports_dir_fd:
        return False
    identity = inventory[str(workspace)]
    if identity["branch"] != f"refs/heads/task/{task_id}":
        return False
    if workspace.parent == task_root and any(
        str(sibling) not in inventory for sibling, _ in _sibling_worktrees(workspace, task_root)
    ):
        return False

    board = _validate_worktree_component(board_slug, "board_slug")
    board_root = _paths.get_workspaces_root().resolve(strict=True) / board
    worktrees = board_root / "worktrees"
    if not task_root.is_relative_to(worktrees) or not workspace.is_relative_to(task_root):
        return False

    archive_root = "review-refresh-artifacts"
    batch = f"{task_id}-{uuid4().hex}"
    relative = workspace.relative_to(board_root)
    root_fd = os.open(board_root.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with (
            _open_review_directory(root_fd, board_root.parts[1:]) as board_fd,
            _open_review_directory(board_fd, relative.parts) as checkout_fd,
        ):
            checkout = os.fstat(checkout_fd)
            device = os.fstat(board_fd).st_dev
            if checkout.st_dev != device or f"{checkout.st_dev}:{checkout.st_ino}" != identity["workspace_inode"]:
                return False
            # Reject unsafe sources before making any move.
            for parts in roots:
                with _open_review_directory(checkout_fd, parts) as artifact_fd:
                    if os.fstat(artifact_fd).st_dev != device:
                        return False
            if verify_before_retirement is not None and not verify_before_retirement():
                return False
            with _open_review_directory(board_fd, (archive_root,), create=True) as archive_fd:
                if os.fstat(archive_fd).st_dev != device:
                    return False
                # Never reuse an old destination: a partial prior attempt is
                # already safely retained and the next status sees only leftovers.
                os.mkdir(batch, 0o700, dir_fd=archive_fd)
                _log.info(
                    "Task %s retaining review checkout artifacts at %s",
                    task_id, board_root / archive_root / batch,
                )
                with _open_review_directory(archive_fd, (batch,)) as batch_fd:
                    for parts in sorted(roots):
                        with (
                            _open_review_directory(checkout_fd, parts[:-1]) as src_fd,
                            _open_review_directory(batch_fd, parts[:-1], create=True) as dst_fd,
                        ):
                            os.rename(parts[-1], parts[-1], src_dir_fd=src_fd, dst_dir_fd=dst_fd)
    finally:
        os.close(root_fd)
    return True


def _remove_terminal_task_checkout(
    workspace_path: str | None, repo_path: Path, board_slug: str | None,
    task_id: str, lock_fd: int, *, expected_inventory: dict[str, dict[str, str]],
    retain_review_artifacts: bool = False,
    verify_before_retirement: Callable[[], bool] | None = None,
) -> bool:
    """Retire only the saved inventory; only opted-in feedback can retain artifacts."""
    if _legacy_fence.active():
        return False
    if not workspace_path:
        return not expected_inventory
    boundary = _terminal_workspace_boundary(workspace_path, repo_path, board_slug, task_id)
    if boundary is None:
        return False
    workspace, task_root = boundary
    if str(workspace) not in expected_inventory:
        return False

    checkouts = []
    artifact_roots = set()
    try:
        for path, identity in expected_inventory.items():
            checkout = Path(path)
            if checkout != workspace and (
                workspace.parent != task_root or checkout.parent != task_root
            ):
                return False
            try:
                checkout.lstat()
            except FileNotFoundError:
                continue  # An earlier cleanup attempt may already have removed it.
            if _terminal_worktree_identity(path) != identity or identity["workspace"] != path:
                return False
            if checkout == workspace and retain_review_artifacts:
                # Matching mode reports ignored directory boundaries rather
                # than hiding an unknown ignored ancestor among its contents.
                status = _review_checkout_status(checkout, ignored="matching", strict=True)
                artifact_roots = _review_artifact_roots(status) if status else set()
                dirty = (bool(status) and not artifact_roots) or _review_checkout_merging(checkout)
            else:
                dirty = _review_checkout_dirty(checkout, strict=retain_review_artifacts)
            if dirty:
                _log.warning("Terminal checkout cleanup deferred; uncommitted files in %s", checkout)
                return False
            if retain_review_artifacts and not _review_checkout_index_safe(
                checkout, artifact_roots if checkout == workspace else set(),
            ):
                _log.warning("Terminal checkout cleanup deferred; unsafe index in %s", checkout)
                return False
            repo = (
                repo_path if checkout == workspace else _worktree_removal_repo(Path(identity["common_dir"]))
            )
            checkouts.append((checkout, repo, identity))
        if artifact_roots:
            if not _retain_review_artifact_roots(
                workspace, task_root, board_slug, task_id, expected_inventory, artifact_roots,
                verify_before_retirement,
            ):
                return False
            verify_before_retirement = None  # Already checked before archiving.

        for checkout, repo, identity in checkouts:
            if _terminal_worktree_identity(str(checkout)) != identity:
                return False
            if retain_review_artifacts and (
                _review_checkout_dirty(checkout, strict=True)
                or not _review_checkout_index_safe(checkout, set())
            ):
                return False
            if verify_before_retirement is not None:
                if not verify_before_retirement():
                    return False
                verify_before_retirement = None
            _run_fenced_checkout_git(
                lock_fd, ["git", "worktree", "remove", str(checkout)],
                cwd=repo, capture_output=True, check=True, timeout=_WORKTREE_REMOVE_TIMEOUT,
                env=git_subprocess_env(),
            )
            try:
                checkout.lstat()
            except FileNotFoundError:
                continue
            return False
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _log.warning("Terminal checkout cleanup deferred for %s: %s", workspace, exc)
        return False
    return True


def _review_refresh_owner(
    row: sqlite3.Row | dict[str, Any], db_path: Path, board_slug: str | None,
    tenant: str | None, author: str, intent: tuple,
) -> str:
    # Full row snapshots fence writes; checkout ownership follows the
    # accepted feedback or conflict across harmless edits.
    return sha256(json.dumps([
        str(db_path.resolve()), row["id"], dict(row).get("created_at"),
        board_slug or "", tenant or "", author, intent,
    ]).encode()).hexdigest()


def _review_refresh_action(fix: bool) -> str:
    return "review_fix_checkout_captured" if fix else "review_refresh_checkout_captured"


def _active_review_journal_key(*, fix: bool) -> str:
    return "review_fix_checkout_journal" if fix else "pr_conflict_checkout_journal"


def _active_review_journal_binding(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    from .scheduler import _terminal_checkout_owner

    return dict(
        _terminal_checkout_owner(row), status=row["status"], workspace_kind=row["workspace_kind"],
    )


def _conflict_repository_identity(repo_path: Path) -> dict[str, str] | None:
    from .scheduler import _git_common_dir

    try:
        common_dir = _git_common_dir(repo_path)
        return {"common_dir": str(common_dir), "common_dir_inode": _inode(common_dir.stat())}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _owns_conflict_journal_repository(source: dict[str, Any], repo_path: Path) -> bool:
    actual = _conflict_repository_identity(repo_path)
    if actual is None:
        return False
    if "repository" in source:
        return source["repository"] == actual
    # Old journals can reuse the original primary's repository proof, never
    # learn today's identity from an empty or lost source.
    workspace = source.get("workspace")
    if isinstance(workspace, str):
        for key in ("inventory", "candidates"):
            captured = source.get(key)
            primary = captured.get(workspace) if isinstance(captured, dict) else None
            if isinstance(primary, dict) and primary.get("workspace") == workspace:
                return all(primary.get(key) == value for key, value in actual.items())
    # An interrupted add-only journal has no retirement authority. Its
    # already-persisted engine witness can authorize resuming that exact add.
    entry = source.get("checkout_add")
    if source.get("inventory") != {} or source.get("capture_lost") or not isinstance(entry, dict):
        return False
    try:
        add = CheckoutAddPlan(**entry["plan"]) if "plan" in entry else CheckoutAddIntent(**entry)
        return add.repo == str(repo_path.resolve()) and _same_repository(add, subprocess.run)
    except (OSError, TypeError, ValueError, subprocess.SubprocessError):
        return False


def _active_review_journal_event(
    cursor: sqlite3.Cursor, row: sqlite3.Row | dict[str, Any], ref: object,
    repo_path: Path, *, fix: bool, owner: str | None = None,
) -> sqlite3.Row | None:
    if (
        not isinstance(ref, dict) or ref.get("binding") != _active_review_journal_binding(row)
        or ref.get("repo_path") != str(repo_path.resolve())
        or type(ref.get("id")) is not int or not isinstance(ref.get("owner"), str)
        or (owner is not None and ref["owner"] != owner)
    ):
        return None
    event = cursor.execute(
        "SELECT id, details FROM task_activity WHERE id = ? AND task_id = ? "
        "AND actor = 'dispatcher' AND action = ? AND "
        "json_extract(CASE WHEN json_valid(details) THEN details END, '$.owner') = ?",
        (ref["id"], row["id"], _review_refresh_action(fix), ref["owner"]),
    ).fetchone()
    if event is not None and not fix and not _owns_conflict_journal_repository(json.loads(event[1]), repo_path):
        return None
    return event


def _accept_active_review_journal(
    cursor: sqlite3.Cursor, row: sqlite3.Row | dict[str, Any], repo_path: Path,
    board_slug: str | None, tenant: str | None, db_path: Path, author: str,
    intent: tuple, *, pr_id: str | None = None,
    expected_repository: _CheckoutRepositoryBinding | None = None,
    expected_checkout: tuple[int, int, int] | None | Literal[False] = False,
    expected_repo_identity: dict[str, str] | None = None,
    expected_source: dict[str, Any] | None = None,
    require_source: bool = False,
) -> sqlite3.Row | dict[str, Any] | None:
    """Checkpoint the exact journal inside the already-held checkout fence."""
    from .scheduler import _checkout_revision, _pin_checkout_inode, _review_poll_snapshot

    task_id = row["id"]
    fix = intent[0] == "arbitration_fix"
    key = _active_review_journal_key(fix=fix)
    meta = _load_retry_metadata(cursor, task_id, row)
    owner = _review_refresh_owner(row, db_path, board_slug, tenant, author, intent)
    if key in meta:
        ref = meta[key]
        event = _active_review_journal_event(cursor, row, ref, repo_path, fix=fix, owner=owner)
        return row if event is not None and ref.get("pr_id") in (None, pr_id) else None

    event = _review_refresh_event(cursor, task_id, owner, fix=fix)
    if event is None:
        workspace = row["workspace_path"]
        if not fix:
            repo_identity = _conflict_repository_identity(repo_path)
            if repo_identity is None or (
                expected_repo_identity is not None and repo_identity != expected_repo_identity
            ):
                return None
            # An existing event has its own proof. A new polled conflict may
            # validate only the primary and sibling candidates seen before GitHub.
            candidates = None
            if expected_source is not None:
                candidates = expected_source.get("inventory", expected_source.get("candidates"))
                if expected_source.get("capture_lost") or not isinstance(candidates, dict):
                    return None
            elif require_source:
                return None
            if workspace is None and expected_checkout is not False and expected_checkout is not None:
                return None
            try:
                pin = (
                    _pin_checkout_inode(workspace, expected_checkout)
                    if workspace is not None and expected_checkout is not False else nullcontext(True)
                )
                with pin as pinned:
                    if not pinned:
                        return None
                    source = _capture_review_refresh_source(
                        workspace, repo_path, board_slug, task_id, expected_candidates=candidates,
                    )
                    if expected_checkout is not False and _checkout_revision(workspace) != expected_checkout:
                        return None
                    if expected_source is not None and (
                        "workspace" not in expected_source or source["workspace"] != expected_source["workspace"]
                        or source.get("inventory", source.get("candidates")) != candidates
                    ):
                        return None
            except OSError:
                return None
            if _conflict_repository_identity(repo_path) != repo_identity:
                return None
            source["repository"] = repo_identity
        else:
            from .review_cap_arbitration import state_of

            source = state_of(meta).get("decision_checkout_source")
            if source is None and (workspace is None or not os.path.lexists(workspace)):
                # Older FIX checkpoints cannot acquire new removal authority.
                source = {"workspace": workspace, "inventory": {}}
        if not isinstance(source, dict):
            return None
    elif not fix and not _owns_conflict_journal_repository(json.loads(event[1]), repo_path):
        return None
    where, expected = _review_poll_snapshot(row)
    conn = cursor.connection
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        if not _checkout_repository_matches(cursor, expected_repository):
            return None
        if cursor.execute(
            "SELECT 1 FROM zf_checkout_fences WHERE task_id = ?", (task_id,),
        ).fetchone() is None or cursor.execute(f"SELECT 1 FROM tasks WHERE {where}", expected).fetchone() is None:
            return None
        if event is None:
            event_id, _ = _record_review_refresh_source(cursor, task_id, owner, source, fix=fix)
        else:
            event_id, _ = event
        meta[key] = {
            "id": event_id, "owner": owner, "binding": _active_review_journal_binding(row),
            "repo_path": str(repo_path.resolve()), "pr_url": intent[1], "pr_id": pr_id,
        }
        encoded = json.dumps(meta)
        # Keep the file lock and SQLite writer throughout. No other connection
        # sees the fence absent while the checkpoint and its journal commit.
        cursor.execute("DELETE FROM zf_checkout_fences WHERE task_id = ?", (task_id,))
        cursor.execute(f"UPDATE tasks SET metadata = ? WHERE {where}", (encoded, *expected))
        if cursor.rowcount != 1:
            conn.rollback()
            return None
        cursor.execute("INSERT INTO zf_checkout_fences (task_id) VALUES (?)", (task_id,))
    if event is None and not fix and "candidates" in source:
        return None  # Retry only after the original candidate set is durable.
    return dict(row, metadata=encoded)


def _active_review_journal_source(
    cursor: sqlite3.Cursor, row: sqlite3.Row | dict[str, Any], meta: dict[str, Any],
    repo_path: Path, *, fix: bool, owner: str | None = None,
) -> dict[str, Any] | None:
    ref = meta.get(_active_review_journal_key(fix=fix))
    event = _active_review_journal_event(cursor, row, ref, repo_path, fix=fix, owner=owner)
    return json.loads(event[1]) if event is not None else None


def _review_refresh_event(
    cursor: sqlite3.Cursor, task_id: str, owner: str, *, fix: bool = False,
) -> sqlite3.Row | None:
    return cursor.execute(
        "SELECT id, details FROM task_activity WHERE task_id = ? AND actor = 'dispatcher' "
        "AND action = ? AND "
        "json_extract(CASE WHEN json_valid(details) THEN details END, '$.owner') = ? "
        "ORDER BY id DESC LIMIT 1",
        (task_id, _review_refresh_action(fix), owner),
    ).fetchone()


def _record_review_refresh_source(
    cursor: sqlite3.Cursor, task_id: str, owner: str, source: dict[str, Any], *, fix: bool,
) -> tuple[int, dict[str, Any]]:
    saved = dict(source, owner=owner)
    cursor.execute(
        "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
        "VALUES (?, 'dispatcher', ?, ?, ?)",
        (task_id, _review_refresh_action(fix), json.dumps(saved), int(time.time())),
    )
    return cursor.lastrowid, saved


def _review_refresh_terminal_capture(
    source: dict[str, Any] | None, workspace: str | None,
) -> dict[str, Any]:
    """Transfer only source proof; a replacement add does not own terminal cleanup."""
    if (
        source is not None and workspace is not None and source.get("workspace") == workspace
        and "add_token" not in source and "checkout_add" not in source
        and not source.get("capture_lost")
    ):
        for key in ("inventory", "candidates"):
            proof = source.get(key)
            if isinstance(proof, dict) and workspace in proof:
                return {f"worktree_{key}": proof}
    return {"worktree_capture_lost": True}


def _capture_review_refresh_source(
    workspace_path: str | None, repo_path: Path, board_slug: str | None, task_id: str, *,
    expected_candidates: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Capture the primary and siblings, or validate only previously observed candidates."""
    if not workspace_path:
        return {"workspace": None, "inventory": {}}
    boundary = _terminal_workspace_boundary(workspace_path, repo_path, board_slug, task_id)
    if boundary is None:
        return {"workspace": workspace_path, "capture_lost": True}
    workspace = str(boundary[0])
    if not os.path.lexists(workspace):
        return {"workspace": workspace, "inventory": {}}
    try:
        captured = _terminal_worktree_inventory(
            workspace, repo_path, board_slug, task_id, expected_candidates=expected_candidates,
        )
        key = "inventory"
    except _TerminalInventoryInconclusive as exc:
        _log.warning("Review checkout inventory deferred for %s: %s", workspace, exc)
        captured = exc.candidates
        key = "candidates"
    if captured is not None:
        primary = captured[workspace]
        if primary["branch"] == f"refs/heads/task/{task_id}":
            # Keep the primary until the other recorded removals finish.
            ordered = {path: identity for path, identity in captured.items() if path != workspace}
            ordered[workspace] = primary
            return {"workspace": workspace, key: ordered}
        _log.warning("Review checkout refresh deferred; unexpected branch at %s", workspace)
    return {"workspace": workspace, "capture_lost": True}


def _capture_reauthorized_review_source(
    cursor: sqlite3.Cursor, workspace_path: str | None, repo_path: Path,
    board_slug: str | None, task_id: str,
) -> dict[str, Any]:
    """Only a checkout provisioned after legacy retirement can be refreshed."""
    if not workspace_path:
        return {"workspace": None, "capture_lost": True}
    boundary = _terminal_workspace_boundary(workspace_path, repo_path, board_slug, task_id)
    if boundary is None:
        return {"workspace": workspace_path, "capture_lost": True}
    workspace = str(boundary[0])
    inventory = _provisioned_terminal_inventory(cursor, task_id, workspace)
    primary = inventory.get(workspace) if inventory else None
    if isinstance(primary, dict) and primary.get("branch") == f"refs/heads/task/{task_id}":
        ordered = {path: proof for path, proof in inventory.items() if path != workspace}
        ordered[workspace] = primary
        return {"workspace": workspace, "inventory": ordered}
    return {"workspace": workspace, "capture_lost": True}


def _retire_review_source(
    cursor: sqlite3.Cursor, task_id: str, workspace: str | None,
    repo_path: Path, board_slug: str | None, fence_fd: int, *,
    event: sqlite3.Row,
    retain_review_artifacts: bool = False,
    verify_before_retirement: Callable[[], bool] | None = None,
) -> tuple[int, dict[str, Any]] | None:
    """Use only the first captured inventory, including across a failed Git probe."""
    if _legacy_fence.active():
        return None
    conn = cursor.connection
    event_id, details = event
    saved = json.loads(details)
    if saved["workspace"] != workspace or saved.get("capture_lost"):
        return None
    if "add_token" in saved:
        return None
    if "checkout_add" in saved:
        return event_id, saved
    if "candidates" in saved:
        candidates = saved["candidates"]
        if workspace is None or not isinstance(candidates, dict) or workspace not in candidates:
            return None
        try:
            inventory = _terminal_worktree_inventory(
                workspace, repo_path, board_slug, task_id, expected_candidates=candidates,
            )
        except _TerminalInventoryInconclusive as exc:
            _log.warning("Review checkout inventory deferred for %s: %s", workspace, exc)
            return None
        del saved["candidates"]
        if inventory is None:
            saved["capture_lost"] = True
        else:
            saved["inventory"] = inventory
        with conn:
            cursor.execute(
                "UPDATE task_activity SET details = ? WHERE id = ?", (json.dumps(saved), event_id),
            )
        if inventory is None:
            return None
    inventory = saved.get("inventory")
    if not isinstance(inventory, dict):
        return None
    if inventory:
        if not saved.get("refresh_started"):
            saved["refresh_started"] = True
            with conn:
                cursor.execute(
                    "UPDATE task_activity SET details = ? WHERE id = ?", (json.dumps(saved), event_id),
                )
        if not _remove_terminal_task_checkout(
            workspace, repo_path, board_slug, task_id, fence_fd, expected_inventory=inventory,
            **({
                "retain_review_artifacts": True,
                "verify_before_retirement": verify_before_retirement,
            } if retain_review_artifacts else {}),
        ):
            _log.info("Task %s review refresh deferred; pinned checkout cleanup incomplete", task_id)
            return None
    elif workspace is not None and os.path.lexists(workspace):
        return None
    return event_id, saved


@dataclass
class _ReviewCheckoutJournal:
    cursor: sqlite3.Cursor
    event_id: int
    source: dict[str, Any]
    pin_repository: bool

    def require_primary_repository(self, repo: Path, plan: CheckoutAddPlan | None = None) -> None:
        if self.pin_repository and (
            not _owns_conflict_journal_repository(self.source, repo)
            or (plan is not None and not _same_repository(plan, subprocess.run))
        ):
            raise ValueError("review conflict repository changed before checkout add")

    def has_primary(self) -> bool:
        return "checkout_add" in self.source

    def has_sibling(self, checkout: Path) -> bool:
        return str(checkout) in self.source.get("sibling_checkout_adds", {})

    def add_intent(
        self, repo: Path, checkout: Path, branch_ref: str, *, detached_ref: str | None = None,
        new_branch_from: str | None = None,
    ) -> CheckoutAddIntent:
        repo = repo.resolve(strict=True)
        sibling = branch_ref == "HEAD"
        key = str(checkout) if sibling else "checkout_add"
        entries = self.source.setdefault("sibling_checkout_adds", {}) if sibling else self.source
        entry = entries.get(key, {})
        binding = (str(repo), str(checkout), branch_ref)
        if key in entries and "plan" not in entry:
            intent = CheckoutAddIntent(**entry)
            if (intent.repo, intent.checkout, intent.branch_ref) != binding:
                raise ValueError(f"Review checkout add intent changed for {checkout}")
            return intent
        if key in entries:
            plan = CheckoutAddPlan(**entry["plan"])
            if (plan.repo, plan.checkout, plan.branch_ref) != binding:
                raise ValueError(f"Review checkout add plan changed for {checkout}")
        else:
            detached_oid = None
            if sibling:
                if detached_ref is None:
                    raise ValueError(f"No source commit for sibling checkout {checkout}")
                detached_oid = _review_git_output(
                    repo, "rev-parse", "--verify", f"{detached_ref}^{{commit}}",
                )
            else:
                self.require_primary_repository(repo)
            plan = plan_checkout_add(
                repo, checkout, branch_ref, "zerofactory-review-" + token_hex(24),
                detached_oid=detached_oid,
                new_branch_from=new_branch_from,
            )
            if not sibling:
                self.require_primary_repository(repo, plan)
            entries[key] = {"plan": asdict(plan)}
            self.source["refresh_started"] = True
            self._save()
        # The plan makes materialization recoverable. Git may run only after
        # the resulting destination inode witness has also been committed.
        intent = materialize_checkout_add(plan)
        entries[key] = asdict(intent)
        self._save()
        return intent

    def _save(self) -> None:
        with self.cursor.connection:
            self.cursor.execute(
                "UPDATE task_activity SET details = ? WHERE id = ?",
                (json.dumps(self.source), self.event_id),
            )
            if self.cursor.rowcount != 1:
                raise ValueError("Accepted review checkout journal disappeared")


def _refresh_review_checkout(
    cursor: sqlite3.Cursor, row: sqlite3.Row | dict[str, Any], repo_path: Path,
    workspace_path: str | None, tenant: str | None, db_path: Path,
    board_slug: str | None, author: str, fence_fd: int, *, intent: tuple,
    provisioned: dict[str, dict[str, str]] | None = None,
    expected_repository: _CheckoutRepositoryBinding | None = None,
    retain_review_artifacts: bool = False,
    verify_before_retirement: Callable[[], bool] | None = None,
) -> str | None:
    from .native_lane import native_owned
    from .scheduler import _safe_task_workspace_path

    if _legacy_fence.active():
        return None
    if cursor.connection.in_transaction:
        raise RuntimeError("review checkout refresh requires a committed connection")
    task_id = row["id"]
    if native_owned(cursor, task_id):
        return None
    if (row["tenant"] or "", row["board_slug"] or "") != (tenant or "", board_slug or ""):
        return None
    if not supports_durable_checkout_add(repo_path):
        return None
    branch = f"task/{task_id}"
    owner = _review_refresh_owner(row, db_path, board_slug, tenant, author, intent)
    if not _checkout_repository_matches(cursor, expected_repository):
        return None
    fix = intent[0] == "arbitration_fix"
    saved_workspace = row["workspace_path"]
    if not fix and not _matches_validated_checkout(saved_workspace, workspace_path):
        _log.warning("Task %s review refresh deferred; checkout path differs from the task row", task_id)
        return None
    # A checkout discovered during polling is not the saved source.
    workspace_path = saved_workspace
    meta = _load_retry_metadata(cursor, task_id, row)
    if _PENDING_CHECKOUT_ADD in meta or _REVIEW_CAP_CHECKOUT in meta:
        return None
    if intent[0] == "review_feedback":
        event = _review_feedback_refresh_event(
            cursor, row, repo_path, owner, meta, intent,
        )
        if event is None:
            return None
        # A replacement marker belongs to this acceptance, not an earlier
        # handoff that happened to have the same verdict.
        owner = sha256(f"{owner}:{event[0]}".encode()).hexdigest()
    else:
        event = _active_review_journal_event(
            cursor, row, meta.get(_active_review_journal_key(fix=fix)), repo_path,
            fix=fix, owner=owner,
        )
        if event is None:
            return None
    saved = json.loads(event[1])
    if fix and workspace_path is None and saved.get("workspace_cleared") is True:
        workspace_path = saved.get("workspace")
    legacy_root = None
    if workspace_path:
        boundary = _terminal_workspace_boundary(workspace_path, repo_path, board_slug, task_id)
        if boundary is None:
            return None
        workspace_path = str(boundary[0])
        if boundary[0] == boundary[1]:
            legacy_root = boundary[0]
    old = Path(workspace_path) if workspace_path else None
    if "add_token" in saved or ("sibling_checkout_adds" in saved and "checkout_add" not in saved):
        # A legacy token or merge marker cannot identify the pre-add directory.
        return None
    journal = _ReviewCheckoutJournal(cursor, event[0], saved, pin_repository=intent[0] == "pr_conflict")
    if not journal.has_primary():
        existing = _find_checked_out_worktree(repo_path, branch)
        if existing is not None:
            checked = (
                _safe_task_workspace_path(existing, board_slug, task_id, repo_path, "pr_poll")
                if not existing.is_symlink() else None
            )
            if checked is None or Path(checked) != old:
                _log.warning(
                    "Task %s review refresh deferred; no source or refresh proof for %s",
                    task_id, existing,
                )
                return None
        if legacy_root is not None and saved.get("legacy_root_retired") is True:
            if saved.get("workspace") != workspace_path:
                return None
            # The old checkout was removed before the parent directory was
            # recreated. Before the add plan, only an empty parent may remain.
            try:
                if (
                    not stat.S_ISDIR(legacy_root.lstat().st_mode)
                    or next(legacy_root.iterdir(), None) is not None
                ):
                    return None
            except FileNotFoundError:
                pass
            except OSError:
                return None
        else:
            retired = _retire_review_source(
                cursor, task_id, workspace_path, repo_path, board_slug, fence_fd,
                event=event,
                retain_review_artifacts=retain_review_artifacts and intent[0] == "review_feedback",
                verify_before_retirement=verify_before_retirement,
            )
            if retired is None:
                return None
            _, journal.source = retired
            if legacy_root is not None:
                journal.source["legacy_root_retired"] = True
                journal._save()
    repo_alias = row["repo_alias"] if "repo_alias" in row.keys() else None
    proofs = None
    if provisioned is not None and (fix or meta.get("terminal_pr_cleanup") is False):
        proofs = {}
    checkout = _d().setup_worktree(
        cursor, row["id"], row["title"], author, row["tenant"], db_path,
        board_slug=row["board_slug"], repo_path=repo_path,
        repo_alias=str(repo_alias).strip() if repo_alias else None, persist=False,
        checkout_fence_fd=fence_fd, review_refresh_owner=owner,
        review_refresh_journal=journal, review_provisioned=proofs, expected_task=row,
        expected_repository=expected_repository,
    )
    if checkout and Path(checkout).is_dir():
        if proofs is not None:
            provisioned.update(proofs)
        return checkout
    return None


def _review_feedback_refresh_intent(pending: dict[str, Any]) -> tuple:
    """Identify an accepted feedback handoff independently of mergeability."""
    verdict = pending["verdict"]
    return (
        "review_feedback", verdict.get("pr_url"), pending["head"], pending["round"],
        verdict.get("approval_id"), verdict.get("approval_at"),
        verdict.get("decision"), verdict.get("updated_at"),
    )


def _review_feedback_refresh_event(
    cursor: sqlite3.Cursor, row: sqlite3.Row | dict[str, Any], repo_path: Path,
    owner: str, meta: dict[str, Any], intent: tuple,
) -> sqlite3.Row | None:
    from .scheduler import _pending_review_builder_route

    pending = _pending_review_builder_route(row, meta)
    if (
        pending is None or pending.get("repo_path") != str(repo_path.resolve())
        or _review_feedback_refresh_intent(pending) != intent
    ):
        return None
    return cursor.execute(
        "SELECT id, details FROM task_activity WHERE id = ? AND task_id = ? "
        "AND actor = 'dispatcher' AND action = 'review_refresh_checkout_captured' AND "
        "json_extract(CASE WHEN json_valid(details) THEN details END, '$.owner') = ?",
        (pending.get("checkout_journal_id"), row["id"], owner),
    ).fetchone()


def _review_refresh_source_for_pending(
    cursor: sqlite3.Cursor, row: sqlite3.Row | dict[str, Any], repo_path: Path, db_path: Path,
    board_slug: str | None, tenant: str | None, meta: dict[str, Any], pending: dict[str, Any],
) -> dict[str, Any] | None:
    intent = _review_feedback_refresh_intent(pending)
    owner = _review_refresh_owner(row, db_path, board_slug, tenant, pending["builder"], intent)
    event = _review_feedback_refresh_event(cursor, row, repo_path, owner, meta, intent)
    return json.loads(event[1]) if event is not None else None


def _pr_conflict_refresh_intent(
    row: sqlite3.Row | dict[str, Any], meta: dict[str, Any], pending: dict[str, Any] | None,
    pr_url: str | None, pr_head: str | None, retries: int,
) -> tuple[str, tuple]:
    feedback = pending["verdict"] if pending is not None else {}
    if (
        pending is not None and pr_url and pr_head
        and feedback.get("pr_url") == pr_url and pending["head"] == pr_head
    ):
        # Mergeability can change without changing ownership of the accepted feedback.
        return pending["builder"], _review_feedback_refresh_intent(pending)
    # PR author lives in metadata (set at packaging); titles carry no state.
    author = normalize_assignee(meta.get("packaged_by") or "zf-builder")
    if author == "zf-reviewer" or author not in getattr(_d(), "VALID_PROFILES", VALID_PROFILES):
        author = "zf-builder"
    return author, (
        "pr_conflict", pr_url or row["pr_url"], pr_head, retries,
        pending["head"] if pending is not None else None,
        pending["round"] if pending is not None else None,
        feedback.get("pr_url"), feedback.get("approval_id"), feedback.get("approval_at"),
    )


def _retire_exhausted_conflict_checkout(
    cursor: sqlite3.Cursor, row: sqlite3.Row, repo_path: Path, board_slug: str | None,
    tenant: str | None, db_path: Path, author: str, intent: tuple, fence_fd: int,
) -> bool:
    meta = _load_retry_metadata(cursor, row["id"], row)
    owner = _review_refresh_owner(row, db_path, board_slug, tenant, author, intent)
    if intent[0] == "review_feedback":
        event = _review_feedback_refresh_event(cursor, row, repo_path, owner, meta, intent)
    else:
        event = _active_review_journal_event(
            cursor, row, meta.get(_active_review_journal_key(fix=False)), repo_path,
            fix=False, owner=owner,
        )
    if event is None:
        return False
    workspace = row["workspace_path"]
    if workspace:
        boundary = _terminal_workspace_boundary(workspace, repo_path, board_slug, row["id"])
        if boundary is None:
            return False
        workspace = str(boundary[0])
    return _retire_review_source(
        cursor, row["id"], workspace, repo_path, board_slug, fence_fd,
        event=event,
    ) is not None


def _pr_conflict_worker_present(cursor: sqlite3.Cursor, task_id: str, owner_db: Path) -> bool:
    from .scheduler import _has_registered_worker_for_db

    if _has_registered_worker_for_db(task_id, owner_db):
        return True
    # A worker can have a durable reservation before its process is registered.
    return cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'superseded_worker_stops'"
    ).fetchone() is not None and cursor.execute(
        "SELECT 1 FROM superseded_worker_stops WHERE task_id = ? LIMIT 1", (task_id,)
    ).fetchone() is not None


def _resume_pending_pr_conflict_checkout(
    cursor: sqlite3.Cursor, row: sqlite3.Row, title: str,
    db_path: Path, repo_path: Path, now: int, meta: dict[str, Any],
    *, expected_repository: _CheckoutRepositoryBinding | None,
) -> None:
    """Publish or replay a parent-style checkout after teardown authorization."""
    if _legacy_fence.active():
        return
    task_id = row["id"]
    owner_db = database_path_for_connection(cursor.connection, db_path)
    if _pr_conflict_worker_present(cursor, task_id, owner_db):
        return
    author = normalize_assignee(meta.get("packaged_by") or "zf-builder")
    if author == "zf-reviewer" or author not in getattr(_d(), "VALID_PROFILES", VALID_PROFILES):
        author = "zf-builder"
    retry_meta = {
        "conflict_retries": int(meta.get("conflict_retries", 0)) + 1,
        "awaiting_pr": None,
    }
    worker_snapshot = {
        key: row[key] for key in ("status", "assignee", "worker_pid", "started_at")
    }

    def finish_route(checkout, identity):
        _verified, files, _error = _d().check_unresolved_conflicts_safe(checkout)
        file_msg = f" in {', '.join(files)}" if files else ""

        def record_route(final_metadata):
            if _pr_conflict_worker_present(cursor, task_id, owner_db):
                raise ValueError("a worker registered or reserved during conflict checkout provisioning")
            _transition_retry(
                cursor, task_id, "todo", author, None, retry_meta,
                worker_snapshot={**worker_snapshot, "metadata": final_metadata},
                expected_assignee=row["assignee"],
            )
            if meta.get("terminal_pr_cleanup") is False:
                _record_review_checkout_provision(cursor, row, str(checkout), {str(checkout): identity}, now)
            _record_retry_activity(
                cursor, task_id, now, "pr_conflict",
                f"GitHub PR is conflicting with main branch{file_msg}. Routed to {author} to resolve conflicts.",
                "🚨 **PR Conflict Detected**: GitHub reports mergeable state is CONFLICTING. "
                "Please resolve all conflict markers, verify tests pass, and commit.",
            )

        return record_route

    _d().setup_worktree(
        cursor, task_id, title, author, row["tenant"], db_path,
        board_slug=row["board_slug"], repo_path=repo_path,
        expected_task=row, expected_repository=expected_repository, _before_finish=finish_route,
    )


def _handle_pr_conflict_from_github(
    cursor: sqlite3.Cursor,
    task_id: str,
    title: str,
    workspace_path: str | None,
    repo_path: Path,
    tenant: str | None,
    db_path: Path,
    board_slug: str | None,
    now: int,
    *,
    expected_checkout: tuple[int, int, int] | None | Literal[False] = False,
    expected_source: dict[str, Any] | None = None,
    expected_task: sqlite3.Row | dict[str, Any] | None = None,
    expected_repository: _CheckoutRepositoryBinding | None = None,
    expected_snapshot: tuple[str, tuple] | None = None,
    pr_url: str | None = None,
    pr_head: str | None = None,
    pr_id: str | None = None,
) -> None:
    """Route an observed conflict using pre-poll source proof or its accepted journal."""
    if _legacy_fence.active():
        return
    from .block_reason import _OPERATOR_PR_REVIEW, _legacy_operator_review_hold
    from .native_lane import native_owned
    from .scheduler import (
        _checkout_revision,
        _git_common_dir,
        _github_pr_identity,
        _owns_committed_snapshot,
        _pending_review_builder_route,
        _pin_checkout_inode,
        _read_pr_response,
        _recover_review_checkout_fence,
        _require_missing_checkout_pr_repository,
        _review_checkout_fence,
        _review_poll_snapshot,
        _safe_task_workspace_path,
        _stop_polled_review_worker,
        _stop_worker_for_cleanup,
        _view_pr,
    )

    if native_owned(cursor, task_id):
        return
    conn = cursor.connection
    owner_db = database_path_for_connection(conn, db_path)
    if not _recover_review_checkout_fence(conn, task_id, db_path):
        return
    # Use the raw row to fence ownership, even when its validated filesystem
    # spelling differs from the stored path.
    if expected_task is not None:
        if expected_task["id"] != task_id or expected_snapshot is not None:
            return
        expected_snapshot = _review_poll_snapshot(expected_task)
    where, expected = expected_snapshot or ("id = ?", (task_id,))
    row = cursor.execute(f"SELECT * FROM tasks WHERE {where}", expected).fetchone()
    if row is None or row["id"] != task_id:
        return
    if (row["tenant"] or "", row["board_slug"] or "") != (tenant or "", board_slug or ""):
        return None
    checkout_rejected = bool(row["workspace_path"] and workspace_path is None)
    if not checkout_rejected and not _matches_validated_checkout(row["workspace_path"], workspace_path):
        return

    repo_identity = None
    observed_conflict = bool(pr_url or pr_head or pr_id)
    exact_cleanup = expected_repository is not None and expected_repository[2] is not None
    if exact_cleanup or observed_conflict:
        repo_identity = _conflict_repository_identity(repo_path)
        if repo_identity is None:
            return

    def owns_repository() -> bool:
        if expected_repository is not None:
            alias = (row["repo_alias"] or "").strip() or None
            if expected_repository[:2] != (row["board_slug"], alias) or not _checkout_repository_matches(
                cursor, expected_repository,
            ):
                return False
        return repo_identity is None or _conflict_repository_identity(repo_path) == repo_identity

    if not owns_repository():
        return
    # Only a supplied path can authorize removal. Compare canonical spellings
    # for Git, while retaining the exact raw path for all row ownership checks.
    if workspace_path:
        workspace_path = _safe_task_workspace_path(
            workspace_path, board_slug, task_id, repo_path, "pr_conflict",
        )
        if not workspace_path or not _matches_validated_checkout(row["workspace_path"], workspace_path):
            return
    max_conflict_retries = int(os.environ.get("ZEROFACTORY_MAX_CONFLICT_RETRIES", "3"))
    meta = _load_retry_metadata(cursor, task_id, row)
    if _PENDING_CHECKOUT_ADD in meta:
        checkout_add = meta[_PENDING_CHECKOUT_ADD]
        if (
            isinstance(checkout_add, dict)
            and checkout_add.get("purpose") == "pr_conflict"
            and _owns_committed_snapshot(conn, where, expected)
        ):
            _resume_pending_pr_conflict_checkout(
                cursor, row, title, db_path, repo_path, now, meta,
                expected_repository=expected_repository,
            )
        return
    if _REVIEW_CAP_CHECKOUT in meta:
        return  # A parent checkout fact cannot authorize a child inventory.
    pending = _pending_review_builder_route(row, meta)
    if (
        meta.get("operator_pr_hold") is True
        or _legacy_operator_review_hold(cursor, task_id, row, meta)
        or (_OPERATOR_PR_REVIEW in meta and pending is None)
        or (
            isinstance(meta.get("pending_review_builder_route"), dict)
            and (
                pending is None or pending.get("repo_path") != str(repo_path.resolve())
            )
        )
    ):
        return

    released_review = _OPERATOR_PR_REVIEW in meta

    def matches_released_head() -> bool:
        if not pr_url or not pr_head:
            return False
        try:
            observed = _read_pr_response(_view_pr(pr_url, repo_path))
        except (OSError, subprocess.SubprocessError):
            return False
        return (
            observed is not None
            and observed.get("state") == "OPEN"
            and observed.get("mergeable") == "CONFLICTING"
            and _github_pr_identity(observed.get("url")) == _github_pr_identity(pr_url)
            and observed.get("id") == pr_id
            and observed.get("headRefOid") == pr_head
        )

    retries = int(meta.get("conflict_retries", 0))
    if retries > max_conflict_retries:
        _log.debug(
            "Task %s has already reached conflict retries limit (%d > %d); skipping duplicate PR conflict failure handling",
            task_id,
            retries,
            max_conflict_retries,
        )
        return
    retries += 1
    if retries <= max_conflict_retries and not supports_durable_checkout_add(repo_path):
        return
    meta["conflict_retries"] = retries
    journal_key = _active_review_journal_key(fix=False)
    if checkout_rejected and (
        retries <= max_conflict_retries or pending is not None or journal_key in meta
        or _terminal_workspace_boundary(row["workspace_path"], repo_path, board_slug, task_id) is not None
    ):
        return
    meta.pop("awaiting_pr", None)

    author, intent = _pr_conflict_refresh_intent(row, meta, pending, pr_url, pr_head, retries)
    if pending is not None and (
        intent[0] != "review_feedback"
        or _review_refresh_source_for_pending(
            cursor, row, repo_path, db_path, board_slug, tenant, meta, pending,
        ) is None
    ):
        return
    if pending is None:
        if journal_key in meta:
            ref = meta[journal_key]
            owner = _review_refresh_owner(row, db_path, board_slug, tenant, author, intent)
            if (
                row["status"] == "running"
                or _pr_conflict_worker_present(cursor, task_id, owner_db)
                or _active_review_journal_event(cursor, row, ref, repo_path, fix=False, owner=owner) is None
                or ref.get("pr_id") not in (None, pr_id)
            ):
                return
        elif "review_checkout_journal_retired_at" in meta:
            return

    if expected_snapshot is None:
        where, expected = _review_poll_snapshot(row)
    worker_snapshot = {
        key: row[key]
        for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
        if key in row.keys()
    }
    if not _owns_committed_snapshot(conn, where, expected):
        return
    stopped = (
        _stop_polled_review_worker(cursor, row, "pr_poll") if pending is not None
        else _stop_worker_for_cleanup(task_id, cursor, "pr_poll", worker_teardown_snapshot=worker_snapshot)
    )
    if not stopped or not _owns_committed_snapshot(conn, where, expected) or not owns_repository():
        return

    def worker_present() -> bool:
        return _pr_conflict_worker_present(cursor, task_id, owner_db)

    # Parent callers without an observed GitHub event can use the plain add
    # checkpoint, but cannot supersede a child journal or a feedback verdict.
    plain = (
        pending is None and journal_key not in meta and not observed_conflict and expected_source is None
        and (bool(expected_checkout) or (not row["workspace_path"] and retries <= max_conflict_retries))
    )
    if plain:
        fence = _task_checkout_lock_path(conn, db_path, task_id)
        with _checkout_file_lock(fence) as fd:
            if fd is None or native_owned(cursor, task_id):
                return
            # A retarget or execution reservation must not slip between the
            # final check and the parent's synchronous, exact local removal.
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if (
                    cursor.execute(f"SELECT 1 FROM tasks WHERE {where}", expected).fetchone() is None
                    or not owns_repository()
                    or worker_present()
                    or expected_checkout == ()
                    or _checkout_revision(workspace_path) != (expected_checkout or None)
                ):
                    return
                if workspace_path and expected_checkout:
                    if exact_cleanup:
                        try:
                            if str(_git_common_dir(Path(workspace_path))) != repo_identity["common_dir"]:
                                return
                        except (OSError, ValueError, subprocess.SubprocessError):
                            return
                    try:
                        with _pin_checkout_inode(workspace_path, expected_checkout) as pinned:
                            if not pinned:
                                return
                            _d()._remove_worktree(workspace_path, repo_path)
                            if _checkout_revision(workspace_path) is not None:
                                return
                    except (OSError, ValueError, subprocess.SubprocessError) as exc:
                        _log.warning("Exact conflict checkout cleanup failed for %s: %s", task_id, exc)
                        return
                elif exact_cleanup and row["pr_url"]:
                    try:
                        _require_missing_checkout_pr_repository(
                            cursor, repo_path, expected_repository, row["pr_url"],
                        )
                    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                        return
        if retries <= max_conflict_retries:
            _resume_pending_pr_conflict_checkout(
                cursor, row, title, db_path, repo_path, now, _load_retry_metadata(cursor, task_id, row),
                expected_repository=expected_repository,
            )
            return
    else:
        provisioned: dict[str, dict[str, str]] = {}
        with _review_checkout_fence(conn, task_id, db_path, (where, expected)) as fd:
            if (
                fd is None
                or native_owned(cursor, task_id)
                or not owns_repository()
                or worker_present()
                or released_review
                and not matches_released_head()
            ):
                return
            # The accepted source, not an unfenced Git probe, proves that the
            # primary belongs to this repository. Retries use that same journal.
            if pending is None and not checkout_rejected:
                accepted = _accept_active_review_journal(
                    cursor, row, repo_path, board_slug, tenant, db_path, author, intent,
                    pr_id=pr_id, expected_repository=expected_repository,
                    expected_checkout=expected_checkout,
                    expected_repo_identity=repo_identity,
                    expected_source=expected_source, require_source=observed_conflict,
                )
                if accepted is None or not owns_repository() or worker_present():
                    return
                row = accepted
                where, expected = _review_poll_snapshot(row)
                worker_snapshot["metadata"] = row["metadata"]
                meta[journal_key] = None
            if retries > max_conflict_retries:
                # A rejected checkout cannot block exhaustion routing, but grants
                # no authority to capture or retire anything at that path.
                if not checkout_rejected and not _retire_exhausted_conflict_checkout(
                    cursor, row, repo_path, board_slug, tenant, db_path, author, intent, fd,
                ):
                    return
            else:
                wt_path = _refresh_review_checkout(
                    cursor, row, repo_path, workspace_path, tenant, db_path, board_slug, author, fd,
                    intent=intent,
                    provisioned=provisioned,
                    expected_repository=expected_repository,
                    verify_before_retirement=matches_released_head
                    if released_review
                    else None,
                )
                if not wt_path:
                    return
            if released_review and not matches_released_head():
                return

    if pending is not None:
        # Retain the verdict watermark, not a second runnable review handoff.
        meta["pending_review_builder_route"] = meta["reviewer_orphan_recovered"] = None
        if _OPERATOR_PR_REVIEW in meta:
            meta[_OPERATOR_PR_REVIEW] = None
        meta["conflict_review_feedback"] = pending.get("feedback_verdict", pending["verdict"])
        meta["review_round"] = meta["commit_review_count"] = pending["round"]
        meta["last_reviewed_commit"] = pending["head"]

    transition_options = {
        "worker_snapshot": worker_snapshot,
        "expected_assignee": row["assignee"],
    }
    if retries > max_conflict_retries:
        reason = f"GitHub PR conflict resolution exceeded {max_conflict_retries} attempts"
        status, assignee, purpose = _retry_exhausted_destination(
            meta, "for manual review and resolution"
        )
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if native_owned(cursor, task_id) or worker_present() or not owns_repository() or cursor.execute(
                f"SELECT 1 FROM tasks WHERE {where}", expected,
            ).fetchone() is None:
                return
            _transition_retry(
                cursor, task_id, status, assignee, reason, meta, **transition_options,
            )
            _record_retry_activity(
                cursor, task_id, now, "pr_conflict_failed",
                f"{reason}. Moved to {status} {purpose}.",
                "🚨 **PR Conflict Resolution Failed**: GitHub reports mergeable state is CONFLICTING. "
                f"Automatic resolution was attempted {retries - 1} times without success. "
                f"Task has been moved to **{status}** {purpose}.",
            )
        return

    # Refresh leaves the task row untouched. Claim the replacement under the
    # original snapshot so an operator edit after fence release wins.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if native_owned(cursor, task_id) or worker_present() or not owns_repository():
            return
        cursor.execute(
            f"UPDATE tasks SET workspace_kind = 'dir', workspace_path = ?, branch_name = ? WHERE {where}",
            (wt_path, f"task/{task_id}", *expected),
        )
        if cursor.rowcount != 1:
            return
        _transition_retry(
            cursor, task_id, "todo", author, None, meta, **transition_options,
        )
        _record_review_checkout_provision(cursor, row, wt_path, provisioned, now)
        if pending is not None:
            cursor.execute(
                "INSERT INTO task_activity (task_id, actor, action, details, created_at) VALUES (?, 'dispatcher', 'changes_requested', ?, ?)",
                (task_id, pending["detail"], now),
            )

    # The Git checkout was already replaced and the retry is durable. This
    # diagnostic must not be part of the status/reason/history transaction.
    conflict_files = []
    if wt_path and Path(wt_path).exists():
        _verified, conflict_files, _err = _d().check_unresolved_conflicts_safe(
            Path(wt_path)
        )
    file_msg = f" in {', '.join(conflict_files)}" if conflict_files else ""
    with conn:
        _record_retry_activity(
            cursor, task_id, now, "pr_conflict",
            f"GitHub PR is conflicting with main branch{file_msg}. Routed to {author} to resolve conflicts.",
            "🚨 **PR Conflict Detected**: GitHub reports mergeable state is CONFLICTING. "
            f"The worktree has been synced with latest main branch{file_msg}. "
            "Please resolve all conflict markers, verify tests pass, and commit.",
        )


def _resolve_precommit_base(workspace_path: Path, target_branch: str | None) -> str:
    """Prove a comparison commit before the scoped formatter can mutate files."""
    env = git_subprocess_env()

    def git(
        *args: str, absent: int | None = None, reject_warnings: bool = False
    ) -> str | None:
        result = subprocess.run(
            ["git", *args],
            cwd=workspace_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == absent:
            return None
        if result.returncode or (reject_warnings and result.stderr.strip()):
            detail = result.stderr.strip() or f"exit {result.returncode}"
            raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
        return result.stdout.strip()

    def ref_exists(ref: str) -> bool:
        # Git can warn and omit a malformed ref. Do not fall back on that.
        refs = git("for-each-ref", "--format=%(refname)", "--", ref, reject_warnings=True)
        if ref in (refs or "").splitlines():
            return True
        # Enumeration silently omits dangling symrefs. Detect them without
        # resolving the referent so strict verification can reject them.
        return git("symbolic-ref", "--quiet", "--no-recurse", ref, absent=1) is not None

    remote_head = "refs/remotes/origin/HEAD"
    remote_prefix = "refs/remotes/origin/"
    branch = (target_branch or "").strip()
    if not branch and ref_exists(remote_head):
        default_ref = git("symbolic-ref", "--quiet", "--no-recurse", remote_head, absent=1)
        if default_ref:
            if not default_ref.startswith(remote_prefix):
                raise RuntimeError(f"Unexpected default branch ref {default_ref}")
            git("show-ref", "--verify", "--hash", remote_head)
            branch = default_ref.removeprefix(remote_prefix)

    prefixes = (remote_prefix, "refs/heads/")
    branches = (branch,) if branch else ("main", "master")
    refs = (prefix + name for prefix in prefixes for name in branches)
    target_ref = next((ref for ref in refs if ref_exists(ref)), None)
    if target_ref is None:
        raise RuntimeError(
            f"Missing precommit target branch: {branch or 'main or master'}"
        )

    target = git("show-ref", "--verify", "--hash", target_ref)
    if not target or git("rev-parse", "--verify", f"{target}^{{commit}}") != target:
        raise RuntimeError(f"Precommit target is not a commit: {target_ref}")
    base = git("merge-base", "HEAD", target, absent=1)
    if not base:
        raise RuntimeError(
            f"Precommit target {target_ref} has no common ancestor with HEAD"
        )

    merge_path = git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")
    if not merge_path:
        raise RuntimeError("Could not locate MERGE_HEAD")
    merge_head = Path(merge_path)
    try:
        mode = merge_head.lstat().st_mode
    except FileNotFoundError:
        return base

    # HEAD has not moved yet, but Git already applied the incoming side to
    # the index. Diff the resolved worktree against that side, not the fork.
    invalid_merge = f"MERGE_HEAD does not identify a single merge of {target_ref}"
    if not stat.S_ISREG(mode):
        raise RuntimeError(invalid_merge)
    expected = target.encode("ascii") + b"\n"
    with merge_head.open("rb") as marker:
        if marker.read(len(expected) + 1) != expected:
            raise RuntimeError(invalid_merge)
    return target


def run_deterministic_precommit(
    workspace_path: Path, *, target_branch: str | None = None
) -> tuple[bool, str, int]:
    """Execute .zerofactory/precommit.sh in the workspace if present.

    Supply a verified base or a diagnostic to opt-in scoped formatters.

    Returns:
        (passed, output_or_error, exit_code)
    """
    if _legacy_fence.active():
        return False, _legacy_fence.REFUSAL, 1
    if os.environ.get("ZEROFACTORY_SKIP_PRECOMMIT"):
        return True, "ZEROFACTORY_SKIP_PRECOMMIT enabled", 0

    script_path = workspace_path / ".zerofactory" / "precommit.sh"
    if not script_path.is_file():
        return True, "No .zerofactory/precommit.sh found", 0

    try:
        current_mode = script_path.stat().st_mode
        script_path.chmod(current_mode | 0o755)
    except Exception:
        pass

    timeout = int(os.environ.get("ZEROFACTORY_PRECOMMIT_TIMEOUT_SECONDS", "300"))
    # Hermetic gate: drop interpreter-path overrides leaked from the host
    # process (e.g. hermes runtime PYTHONPATH). The precommit script's own
    # dependency check would otherwise pass via the leaked paths while the
    # test suite's subprocesses (which reset PYTHONPATH) fail to import deps.
    env = {
        **{
            k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")
        },
        "CI": "1",
        "ZEROFACTORY_PRECOMMIT": "1",
        "ZEROFACTORY_PRECOMMIT_BASE": "",
        "ZEROFACTORY_PRECOMMIT_BASE_ERROR": "",
    }
    try:
        env["ZEROFACTORY_PRECOMMIT_BASE"] = _resolve_precommit_base(
            workspace_path, target_branch
        )
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError) as exc:
        # Custom scripts that don't use changed-path formatting still run.
        env["ZEROFACTORY_PRECOMMIT_BASE_ERROR"] = str(exc)

    try:
        script_arg = str(script_path)
        bash_exe = "bash"
        if os.name == "nt":
            # git-bash (MSYS) strips backslashes from Windows paths passed as
            # argv ("C:\x\y" arrives as "C:xy"); hand it a POSIX-style path.
            normalized = script_arg.replace("\\", "/")
            drive, _, rest = normalized.partition("/")
            script_arg = f"/{drive[:1].lower()}/{rest}"
            # Bare "bash" on PATH is often the WSL launcher (System32\bash.exe),
            # which cannot see /c/... paths; prefer Git for Windows' bash.
            import shutil as _shutil

            _git = _shutil.which("git")
            if _git:
                for _gdir in Path(_git).resolve().parents[:3]:
                    _cand = _gdir / "bin" / "bash.exe"
                    if not _cand.exists():
                        _cand = _gdir / "usr" / "bin" / "bash.exe"
                    if _cand.exists():
                        bash_exe = str(_cand)
        res = subprocess.run(
            [bash_exe, script_arg],
            cwd=str(workspace_path),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        out = res.stdout or ""
        if res.stderr:
            out += "\n" + res.stderr if out else res.stderr
        # Diagnostic: persist the full precommit output so repeated gate
        # failures can be root-caused (DB fields truncate the output).
        try:
            task_root = workspace_path.parent
            log_path = task_root / f"precommit-gate-{int(time.time())}.log"
            hdr = (
                f"# task_root={task_root}\n# returncode={res.returncode}\n"
                f"# CI={env.get('CI')} ZEROFACTORY_PRECOMMIT={env.get('ZEROFACTORY_PRECOMMIT')}\n\n"
            )
            log_path.write_text(hdr + out, encoding="utf-8")
        except Exception:
            pass
        if res.returncode == 0:
            return True, out.strip(), 0
        return (
            False,
            out.strip() or f"Precommit script exited with code {res.returncode}",
            res.returncode,
        )
    except subprocess.TimeoutExpired as te:
        out = te.stdout or ""
        if te.stderr:
            out += "\n" + te.stderr if out else te.stderr
        return False, f"Precommit script timed out after {timeout}s.\n{out}".strip(), -1
    except Exception as e:
        return False, f"Precommit script execution failed: {e}", -1


def _handle_precommit_failure(
    cursor: sqlite3.Cursor,
    task_id: str,
    workspace_path: str,
    err_output: str,
    now: int,
    code: int = 0,
    *,
    expected_row: sqlite3.Row | dict[str, Any] | None = None,
    db_path: Path | None = None,
) -> None:
    """Account for a rejected gate once, without releasing an unconfirmed writer."""
    if _legacy_fence.active():
        return
    from .scheduler import _has_pending_worker_outcome, _lock_packaging_snapshot

    conn = cursor.connection
    if expected_row is not None and (
        conn.in_transaction
        or expected_row["id"] != task_id
        or not _matches_validated_checkout(
            expected_row["workspace_path"], workspace_path
        )
    ):
        return
    try:
        meta = _load_retry_metadata(cursor, task_id, expected_row)
        if _has_pending_worker_outcome(meta):
            return
        retries = int(meta.get("precommit_retries", 0)) + 1
        snippet = err_output.strip()[-1500:]
        if expected_row is not None and not _confirm_packaging_worker_stop(
            cursor, expected_row, meta, db_path
        ):
            # Commit the result and accounting together against the original
            # gate snapshot, not whatever task now happens to have this ID.
            with conn:
                if _lock_packaging_snapshot(cursor, expected_row) is None:
                    return
                meta["precommit_retries"] = retries
                meta["last_precommit_error"] = err_output[:2500]
                meta[_PENDING_PRECOMMIT_FAILURE] = {
                    "owner": _precommit_failure_owner(expected_row, meta),
                    "snippet": snippet,
                    "cleanup_timeout": code == -1,
                }
                cursor.execute(
                    "UPDATE tasks SET metadata = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(meta), now, task_id),
                )
                cursor.execute(
                    "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
                    "VALUES (?, 'dispatcher', 'precommit_retry_deferred', ?, ?)",
                    (
                        task_id,
                        "Deterministic gate rejected packaging; retry is waiting for "
                        "confirmed worker teardown.",
                        now,
                    ),
                )
            return

        meta["precommit_retries"] = retries
        meta["last_precommit_error"] = err_output[:2500]
        _route_precommit_failure(
            cursor, task_id, workspace_path, snippet, now, code, meta, expected_row
        )
    except sqlite3.Error as exc:
        if expected_row is None:
            raise
        _log.warning("Task %s could not record precommit retry: %s", task_id, exc)


def _precommit_failure_owner(
    row: sqlite3.Row | dict[str, Any], meta: dict[str, Any]
) -> dict[str, Any]:
    return {
        "row": {
            key: row[key]
            for key in (*_CHECKOUT_OWNER_COLUMNS, "created_at")
            if key in row.keys()
        },
        "metadata": {
            key: meta.get(key)
            for key in (
                "worker_execution_id",
                "worker_process_identity",
                "worker_pid",
                "session_id",
                "started_at",
                "spawning_at",
                "last_recovered_at",
                "awaiting_pr",
                "precommit_retries",
                "last_precommit_error",
                "orchestrator_recovery_count",
            )
        },
    }


def _resume_precommit_failure(
    cursor: sqlite3.Cursor,
    row: sqlite3.Row,
    meta: dict[str, Any],
    db_path: Path,
    now: int,
) -> bool:
    """Resume only the rejection that still owns this task and worker."""
    if _legacy_fence.active():
        return False
    receipt = meta[_PENDING_PRECOMMIT_FAILURE]
    if not isinstance(receipt, dict) or receipt.get(
        "owner"
    ) != _precommit_failure_owner(row, meta):
        return False
    try:
        # The receipt itself is not evidence of an attached worker.
        del meta[_PENDING_PRECOMMIT_FAILURE]
        if not _confirm_packaging_worker_stop(
            cursor, row, meta, db_path, require_target=True
        ):
            return False
        meta.update(
            {
                _PENDING_PRECOMMIT_FAILURE: None,
                "legacy_packaging_worker_detached": None,
                "worker_teardown_unconfirmed": None,
                "spawning_at": None,
            }
        )
        return _route_precommit_failure(
            cursor,
            row["id"],
            row["workspace_path"],
            receipt["snippet"],
            now,
            -1 if receipt["cleanup_timeout"] else 0,
            meta,
            row,
        )
    except (sqlite3.Error, WorkerTeardownUnconfirmed) as exc:
        _log.warning("Task %s could not resume precommit retry: %s", row["id"], exc)
        return False


def _route_precommit_failure(
    cursor: sqlite3.Cursor,
    task_id: str,
    workspace_path: str | None,
    snippet: str,
    now: int,
    code: int,
    meta: dict[str, Any],
    expected_row: sqlite3.Row | dict[str, Any] | None,
) -> bool:
    from .scheduler import (
        _lock_packaging_snapshot,
        _owns_committed_snapshot,
        _review_poll_snapshot,
    )

    if _legacy_fence.active():
        return False
    max_retries = int(os.environ.get("ZEROFACTORY_MAX_PRECOMMIT_RETRIES", "3"))
    retries = meta["precommit_retries"]
    conn = cursor.connection
    guarded = expected_row is not None

    # A timeout may leave partial build output. Clean it after confirming
    # the worker stopped but before taking the SQLite writer lock.
    if retries <= max_retries and code == -1 and workspace_path:
        if guarded and (
            not _matches_validated_checkout(
                expected_row["workspace_path"], workspace_path
            )
            or not _owns_committed_snapshot(conn, *_review_poll_snapshot(expected_row))
        ):
            return False
        stale_build = Path(workspace_path) / "build"
        try:
            if stale_build.exists():
                shutil.rmtree(stale_build)
                _log.info(
                    "Task %s: cleared stale %s after precommit timeout",
                    task_id,
                    stale_build,
                )
        except OSError as exc:
            _log.warning(
                "Task %s: failed to clear stale build dir %s: %s",
                task_id,
                stale_build,
                exc,
            )

    reason = None
    if retries > max_retries:
        reason = f"Deterministic precommit failed after {max_retries} attempts"
        meta["blocked_reason"] = reason
        status, assignee, purpose = _retry_exhausted_destination(meta, "for inspection")
        action = "precommit_failed"
        details = f"{reason}. Moved to {status} {purpose}."
        comment = (
            "🚨 **Deterministic Precommit Failed**: Execution of `.zerofactory/precommit.sh` "
            f"failed after {max_retries} attempts.\n\n```\n{snippet}\n```\n"
            f"Moved task to **{status}** {purpose}."
        )
    else:
        status, assignee = "todo", "zf-builder"
        action = "precommit_failed_retry"
        details = f"Deterministic precommit failed (attempt {retries}/{max_retries}); routing back to zf-builder"
        comment = (
            f"🚨 **Deterministic Precommit Failed** (Attempt {retries}/{max_retries})\n\n"
            f"Execution of `.zerofactory/precommit.sh` failed with output:\n```\n{snippet}\n```\n"
            "Please fix the formatting, build, or test failures and mark done."
        )

    resuming = _PENDING_PRECOMMIT_FAILURE in meta
    if status == "todo" or resuming:
        meta["awaiting_pr"] = None

    with conn if guarded else nullcontext():
        if guarded and _lock_packaging_snapshot(cursor, expected_row) is None:
            return False
        _transition_retry(
            cursor,
            task_id,
            status,
            assignee,
            reason,
            meta,
            worker_snapshot=dict(expected_row) if guarded else None,
            finalize_worker_session=resuming,
        )
        _record_retry_activity(
            cursor,
            task_id,
            now,
            action,
            details,
            comment,
            warn_on_comment_error=True,
        )
    return True
