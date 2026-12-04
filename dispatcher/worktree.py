"""Git worktree provisioning, teardown, and merge conflict routing for Zero Factory."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, replace
from functools import partial
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from typing import Any
from uuid import uuid4

from .config import (
    _REMOTE_BRANCH_DELETE_TIMEOUT,
    _WORKTREE_ADD_TIMEOUT,
    _WORKTREE_REMOVE_TIMEOUT,
    VALID_PROFILES,
    StepTracker,
    _d,
    _log,
    normalize_assignee,
)
from .git_ops import git_subprocess_env
from .process_manager import database_path_for_connection
from .state_machine import transition_task
from .worktree_provision import (
    CheckoutAddIntent,
    CheckoutAddPlan,
    _same_repository,
    add_locked_checkout,
    finish_checkout_add,
    load_checkout_add,
    materialize_checkout_add,
    plan_checkout_add,
    supports_durable_checkout_add,
)
from paths import resolve_local_git_checkout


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
    """Return a board's repository directory across package and flat imports."""
    try:
        from paths import get_board_repos_dir  # type: ignore
    except Exception:
        try:
            from ..paths import get_board_repos_dir  # type: ignore
        except Exception:
            return Path.home() / ".zerofactory" / "workspaces" / board_slug / "repos"
    return get_board_repos_dir(board_slug)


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
        from paths import repository_name_from_git_url

        repo = repository_name_from_git_url(git_url)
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
        if cand.is_dir() and (cand / ".git").exists():
            return cand.resolve()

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
                    if alias_checkout.is_dir() and (alias_checkout / ".git").exists():
                        return alias_checkout.resolve()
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
                    if w_repo.exists() and (w_repo / ".git").exists():
                        return w_repo
        except ValueError:
            raise
        except Exception:
            pass

    # 2. If tenant path is provided
    if tenant:
        t_path = Path(os.path.expanduser(tenant))
        if t_path.is_absolute() and t_path.exists() and (t_path / ".git").exists():
            return t_path

    # 3. Check ~/.zerofactory/workspaces/<board_slug>/repos if board_slug provided
    if board_slug:
        b_repos = _get_board_repos_dir(board_slug)
        if repo_alias:
            w_repo = b_repos / repo_alias
            if w_repo.is_dir() and (w_repo / ".git").exists():
                return w_repo
        if b_repos.is_dir():
            for sub in b_repos.iterdir():
                if sub.is_dir() and (sub / ".git").exists():
                    return sub


_PENDING_CHECKOUT_ADD = "pending_checkout_add"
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


def _run_fenced_checkout_git(fd, *args, **kwargs):
    if os.name != "nt":
        return subprocess.run(*args, **kwargs, pass_fds=(fd,))
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})
    os.set_handle_inheritable(handle, True)
    try:
        return subprocess.run(*args, **kwargs, startupinfo=startup, close_fds=True)
    finally:
        os.set_handle_inheritable(handle, False)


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
):
    if cursor.connection.in_transaction:
        raise ValueError("new primary checkout deferred until caller commits")
    ref = f"refs/heads/{branch}"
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
        default_branch = _d().sync_repo_main(repo, default_branch=target_branch)
        if not _same_repository(plan, run_git):
            raise ValueError("claimed checkout repository changed during synchronization")
        ref_args = _checkout_add_ref_args(repo, branch, default_branch, run_git)
        plan = replace(plan, start_oid=ref_args[2] if len(ref_args) == 3 else None)
        raw, meta = _require_checkout_attempt(cursor, task_id, owner, pending)
        pending = {key: value for key, value in pending.items() if key != "destination"}
        pending.update(plan=asdict(plan), phase="preparing")
        meta[_PENDING_CHECKOUT_ADD] = pending
        _commit_checkout_owner(cursor, task_id, owner, raw, meta)
        phase = "preparing"
    if phase == "preparing":
        plan = CheckoutAddPlan(**pending["plan"])
        if (plan.repo, plan.checkout, plan.branch_ref) != (str(repo), str(checkout), ref):
            raise ValueError("pending checkout plan no longer matches the primary destination")
        _require_checkout_attempt(cursor, task_id, owner, pending)
        intent = materialize_checkout_add(plan)
        raw, meta = _require_checkout_attempt(cursor, task_id, owner, pending)
        pending = {key: value for key, value in pending.items() if key != "plan"}
        pending.update(intent=asdict(intent), phase="adding")
        meta[_PENDING_CHECKOUT_ADD] = pending
        _commit_checkout_owner(cursor, task_id, owner, raw, meta)
        phase = "adding"
    if phase not in ("adding", "published"):
        raise ValueError("invalid pending checkout add phase")

    intent = CheckoutAddIntent(**pending["intent"])
    if (intent.repo, intent.checkout, intent.branch_ref) != (str(repo), str(checkout), ref):
        raise ValueError("pending checkout no longer matches the primary destination")
    if phase == "adding":
        ref_args = ["-b", branch, intent.start_oid] if intent.start_oid else [branch]
        _require_checkout_attempt(cursor, task_id, owner, pending)
        proof = add_locked_checkout(intent, ref_args, run_git=run_git)
        if not proof.locked:
            raise ValueError("unpublished checkout add has already lost its lock")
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
            cursor, task_id, owner, raw, meta, publication=(str(checkout), branch)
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


def _reusable_primary_checkout(repo: Path, checkout: Path, branch: str) -> bool:
    if (checkout / ".git").is_symlink() or not (checkout / ".git").is_file():
        return False
    result = subprocess.run(
        [
            "git", "rev-parse", "--path-format=absolute", "--show-toplevel",
            "--absolute-git-dir", "--git-common-dir", "--symbolic-full-name", "HEAD",
        ],
        cwd=checkout,
        env=git_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0 or len(result.stdout.splitlines()) != 4:
        return False
    top, git_dir, common, head = result.stdout.splitlines()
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
        and head == f"refs/heads/{branch}"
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
    _before_finish: Callable[[Path], Callable[[str], None]] | None = None,
) -> str | None:
    """Ensure git worktree and branch exist for task execution."""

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
        expected_metadata = eligible["metadata"]
        eligible_meta = json.loads(expected_metadata or "{}")
        if not isinstance(eligible_meta, dict):
            raise ValueError("invalid checkout eligibility metadata")
        pending = eligible_meta.get(_PENDING_CHECKOUT_ADD)
        has_pending = _PENDING_CHECKOUT_ADD in eligible_meta
        if has_pending and not isinstance(pending, dict):
            raise ValueError("invalid pending checkout add")
        needs_fresh_checkout = _REVIEW_CAP_CHECKOUT in eligible_meta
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
        _log.warning("Worktree setup rejected for task %s: %s", task_id, exc)
        return None

    assignee, fallback_assignee = _checkout_setup_assignee(assignee)

    if os.environ.get("ZEROFACTORY_SKIP_GIT"):
        if not has_pending and not guarded and _before_finish is None:
            try:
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
    except (TypeError, ValueError) as exc:
        steps.end("fail", str(exc))
        _log.warning("Worktree setup rejected for task %s: %s", task_id, exc)
        return None
    if not repo_path or not repo_path.exists():
        steps.end("fail", f"repo path unresolvable: {repo_path}")
        return None

    target_name = _validate_worktree_component(
        repo_alias or repo_path.name, "repo_alias"
    )
    try:
        if board_slug:
            try:
                from paths import get_board_worktrees_dir  # type: ignore
            except Exception:
                try:
                    from ..paths import get_board_worktrees_dir  # type: ignore
                except Exception:
                    get_board_worktrees_dir = lambda b: (
                        Path.home() / ".zerofactory" / "workspaces" / b / "worktrees"
                    )  # type: ignore
            worktree_base = get_board_worktrees_dir(board_slug)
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
        steps.end("fail", str(exc))
        _log.warning("Worktree setup rejected for task %s: %s", task_id, exc)
        return None

    branch_name = f"task/{task_id}"

    fences = ExitStack()
    try:
        repo_path = repo_path.resolve(strict=True)
        fence = _task_checkout_lock_path(cursor.connection, db_path, task_id)
        fence_fd = fences.enter_context(_checkout_file_lock(fence))
        if fence_fd is None:
            raise ValueError("task checkout is already being provisioned")
        run_git = partial(_run_fenced_checkout_git, fence_fd)
        owner, raw, meta = _checkout_owner(cursor, task_id, guarded=strict_owner)
        if owner != expected_owner or raw != expected_metadata:
            raise ValueError("task eligibility changed before checkout setup")
        if (owner[2], owner[3], (owner[4] or "").strip() or None) != (
            tenant, board_slug, repo_alias,
        ):
            raise ValueError("task repository binding changed before checkout setup")
        if _checkout_repository_link(cursor, board_slug, repo_alias) != repository_link:
            raise ValueError("linked repository changed before checkout setup")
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
                    checked_out, task_root, worktree_base
                )
        new_checkout = not os.path.lexists(worktree_dir)
        supported = (has_pending or guarded or new_checkout) and supports_durable_checkout_add(repo_path)
        if (has_pending or guarded) and not supported:
            raise ValueError("repository does not support durable guarded checkout provisioning")
        durable = has_pending or (new_checkout and supported)
        if not has_pending and not new_checkout and not _reusable_primary_checkout(
            repo_path, worktree_dir, branch_name,
        ):
            raise ValueError("existing primary destination is not a live task checkout")
        target_branch = (
            (repository_link[3] or "").strip() if repository_link is not None else ""
        ) or _checkout_target_branch(cursor, board_slug, repo_alias)
        default_branch = None
        if durable:
            if not has_pending:
                worktree_dir.parent.mkdir(parents=True, exist_ok=True)
            owner, journal, default_branch, intent, proof = _provision_primary_checkout(
                cursor, task_id, owner, raw, meta, repo_path, worktree_dir,
                branch_name, target_branch, (board_slug, repo_alias, repository_link),
                run_git, purpose=purpose,
            )
            # A locked add may still require the original branch creation reflog.
            # Persist its exact receipt before merging, and retain the DB journal
            # until setup and any follow-up route commit together.
            if not finish_checkout_add(intent, proof, run_git=run_git):
                raise ValueError("cannot confirm unlock of the exact published checkout")
        if default_branch is None and (assignee == "zf-builder" or not durable):
            default_branch = _d().sync_repo_main(repo_path, default_branch=target_branch)
        if new_checkout and not durable:
            # Keep ordinary setup available when exact recovery is unsupported.
            worktree_dir.parent.mkdir(parents=True, exist_ok=True)
            *options, ref = _checkout_add_ref_args(repo_path, branch_name, default_branch, run_git)
            if os.path.lexists(worktree_dir):
                raise ValueError("primary destination appeared during setup")
            run_git(
                ["git", "worktree", "add", *options, "--", str(worktree_dir), ref],
                check=True, cwd=repo_path, env=git_subprocess_env(), timeout=_WORKTREE_ADD_TIMEOUT,
            )
            if not _reusable_primary_checkout(repo_path, worktree_dir, branch_name):
                raise ValueError("Git did not create a live primary task checkout")
        if expected_repository is not None and (
            _checkout_repository_link(cursor, board_slug, repo_alias) != repository_link
        ):
            raise ValueError("linked repository changed before checkout update")
        if durable and strict_owner:
            _require_checkout_attempt(cursor, task_id, owner, journal)
        if assignee == "zf-builder":
            _d().pull_and_merge_main(worktree_dir, repo_path, default_branch)
        if durable and strict_owner:
            current = load_checkout_add(intent, run_git=run_git)
            if current is None or current.locked or current != proof:
                raise ValueError("updated checkout no longer has its exact add receipt")
        followup = _before_finish(worktree_dir) if _before_finish is not None else None
        if durable:
            _require_checkout_attempt(cursor, task_id, owner, journal)

        # Provision side-by-side sibling repositories
        if cursor and board_slug:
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
                    if not s_dir.exists():
                        s_repo = _d().resolve_task_repo_path(
                            cursor, board_slug, tenant, repo_alias=s_alias
                        )
                        if s_repo and s_repo.exists():
                            s_branch = (s.get("target_branch") or "main").strip()
                            try:
                                _d().sync_repo_main(s_repo, default_branch=s_branch)
                            except Exception:
                                pass
                            s_ref = f"origin/{s_branch}"
                            v = run_git(
                                [
                                    "git",
                                    "show-ref",
                                    "--verify",
                                    "--quiet",
                                    f"refs/remotes/{s_ref}",
                                ],
                                cwd=s_repo,
                                timeout=5,
                            )
                            if v.returncode != 0:
                                v2 = run_git(
                                    [
                                        "git",
                                        "show-ref",
                                        "--verify",
                                        "--quiet",
                                        f"refs/heads/{s_branch}",
                                    ],
                                    cwd=s_repo,
                                    timeout=5,
                                )
                                s_ref = s_branch if v2.returncode == 0 else "HEAD"
                            try:
                                run_git(
                                    [
                                        "git",
                                        "worktree",
                                        "add",
                                        "--detach",
                                        str(s_dir),
                                        s_ref,
                                    ],
                                    check=True,
                                    cwd=s_repo,
                                    timeout=10,
                                    capture_output=True,
                                )
                            except Exception as sib_err:
                                _log.debug(
                                    "Could not add detached worktree for sibling %s: %s",
                                    s_alias,
                                    sib_err,
                                )
            except Exception as e:
                _log.debug(
                    "Error provisioning sibling worktrees for %s: %s", board_slug, e
                )

        worktree_dir = _validate_worktree_destination(
            worktree_dir, task_root, worktree_base
        )
        normalization = (assignee, fallback_assignee) if (
            followup is None and (fallback_assignee or owner[1] != assignee)
        ) else None
        if not durable and followup is not None:
            _commit_checkout_owner(
                cursor, task_id, owner, raw, meta,
                publication=(str(worktree_dir), branch_name), followup=followup,
                claim_repository=expected_repository,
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
                cursor, task_id, owner, raw, assignee, fallback=fallback_assignee
            )
        else:
            raw, meta = _require_checkout_attempt(cursor, task_id, owner, journal)
            del meta[_PENDING_CHECKOUT_ADD]
            _commit_checkout_owner(
                cursor, task_id, owner, raw, meta,
                claim_repository=expected_repository, normalization=normalization, followup=followup,
            )
        steps.end("ok", f"{worktree_dir} branch={branch_name}")
        return str(worktree_dir)
    except Exception as e:
        steps.end("error", f"{type(e).__name__}: {e}")
        _log.warning(
            "Worktree setup skipped or failed for task %s (%s): %s",
            task_id,
            repo_path,
            e,
        )
        if not guarded and not has_pending and task_root.exists():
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
) -> bool:
    from .scheduler import (
        _has_confirmed_reaped_builder,
        _has_detached_worker_fields,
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
        return True
    return _stop_polled_review_worker(
        cursor,
        expected_row,
        "package.failure",
        require_target=(
            not _has_detached_worker_fields(expected_row, meta)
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


def _record_retry(
    cursor: sqlite3.Cursor,
    task_id: str,
    now: int,
    status: str,
    assignee: str,
    reason: str | None,
    meta: dict[str, Any],
    action: str,
    details: str,
    comment: str,
    *,
    worker_snapshot: dict[str, Any] | None,
    warn_on_comment_error: bool = False,
) -> None:
    """Write retry results within the transaction and ownership scope set by the caller."""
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
        caller_managed_transaction=guarded,
    )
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
            _record_retry(
                cursor, task_id, now, status, assignee, reason, meta, action, details, comment,
                worker_snapshot=dict(expected_row) if guarded else None,
            )
    except sqlite3.Error as exc:
        if not guarded:
            raise
        _log.warning("Task %s could not record conflict retry: %s", task_id, exc)


def _delete_remote_branch(task_id: str, repo_path: Path) -> None:
    """Best-effort deletion of the remote ``task/<task_id>`` branch on origin."""
    if not task_id:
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


def _remove_worktree(workspace_path: str | None, repo_path: Path) -> None:
    """Safely remove a git worktree and any sibling worktrees without hanging the dispatch cycle."""
    if not workspace_path or not Path(workspace_path).exists():
        return

    ws_path = Path(workspace_path)
    task_root = ws_path.parent

    # 1. Clean up any sibling worktrees in task_root if under a -worktrees or workspaces/.../worktrees directory
    try:
        is_managed_worktree = (
            "-worktrees" in str(task_root) or "worktrees" in task_root.parts
        )
        if task_root.exists() and is_managed_worktree:
            for item in task_root.iterdir():
                if item.is_dir() and item != ws_path and (item / ".git").is_file():
                    try:
                        rev_res = subprocess.run(
                            [
                                "git",
                                "rev-parse",
                                "--path-format=absolute",
                                "--git-common-dir",
                            ],
                            cwd=str(item),
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        sib_main = None
                        if rev_res.returncode == 0:
                            c_dir = Path(rev_res.stdout.strip())
                            sib_main = c_dir.parent if c_dir.name == ".git" else c_dir
                        if sib_main and sib_main.exists():
                            subprocess.run(
                                ["git", "worktree", "remove", str(item), "--force"],
                                cwd=str(sib_main),
                                capture_output=True,
                                timeout=_WORKTREE_REMOVE_TIMEOUT,
                            )
                            subprocess.run(
                                ["git", "worktree", "prune"],
                                cwd=str(sib_main),
                                capture_output=True,
                                timeout=_WORKTREE_REMOVE_TIMEOUT,
                            )
                    except Exception as e:
                        _log.debug(
                            "Could not cleanly remove sibling worktree %s: %s", item, e
                        )
    except Exception as e:
        _log.debug("Could not inspect siblings in task_root %s: %s", task_root, e)

    # 2. Remove primary worktree
    try:
        subprocess.run(
            ["git", "worktree", "remove", workspace_path, "--force"],
            check=False,
            cwd=str(repo_path),
            capture_output=True,
            timeout=_WORKTREE_REMOVE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        _log.warning(
            "Worktree remove timed out after %ss for %s; falling back to 'git worktree prune'",
            _WORKTREE_REMOVE_TIMEOUT,
            workspace_path,
        )
        try:
            subprocess.run(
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
        return
    except Exception as e:
        _log.warning("Worktree remove failed for %s: %s", workspace_path, e)

    if Path(workspace_path).exists():
        try:
            subprocess.run(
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
        if Path(workspace_path).exists():
            _log.warning(
                "Worktree directory still present after cleanup attempts: %s",
                workspace_path,
            )

    # 3. Clean up task_root directory if empty or under -worktrees / workspaces/.../worktrees
    try:
        import shutil

        is_managed_task_root = "-worktrees" in str(task_root) or (
            "worktrees" in task_root.parts
            and task_root.name == str(ws_path.parent.name)
        )
        if (
            task_root.exists()
            and is_managed_task_root
            and task_root != repo_path.parent
            and task_root != Path.home()
            and task_root != Path.home() / "git"
            and task_root != Path.home() / ".zerofactory"
        ):
            shutil.rmtree(str(task_root), ignore_errors=True)
    except Exception:
        pass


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
    expected_checkout: tuple[int, int, int] | None = None,
    expected_task: sqlite3.Row | dict[str, Any] | None = None,
    expected_repository: _CheckoutRepositoryBinding | None = None,
) -> None:
    """Handle a PR that has merge conflicts on GitHub by routing back to builder."""
    from .scheduler import (
        _checkout_revision,
        _git_common_dir,
        _has_registered_worker_for_db,
        _owns_committed_snapshot,
        _remove_observed_pr_checkout,
        _review_poll_snapshot,
        _safe_task_workspace_path,
    )

    conn = cursor.connection
    if expected_task is None:
        row = cursor.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    elif expected_task["id"] == task_id and _owns_committed_snapshot(
        conn, *_review_poll_snapshot(expected_task)
    ):
        row = expected_task
    else:
        return
    if row is None:
        return

    def owns_repository() -> bool:
        if expected_repository is None:
            return True
        alias = (row["repo_alias"] or "").strip() or None
        if expected_repository[:2] != (board_slug, alias):
            return False
        try:
            return _checkout_repository_link(cursor, board_slug, alias) == expected_repository[2]
        except (sqlite3.Error, ValueError):
            return False

    if not owns_repository():
        return
    exact_cleanup = expected_repository is not None and expected_repository[2] is not None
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
    pending = meta.get(_PENDING_CHECKOUT_ADD)
    resuming = isinstance(pending, dict) and pending.get("purpose") == "pr_conflict"
    if _PENDING_CHECKOUT_ADD in meta and not resuming:
        return
    cap_checkout = _REVIEW_CAP_CHECKOUT in meta
    if cap_checkout and not resuming:
        fact = meta[_REVIEW_CAP_CHECKOUT]
        if not (
            isinstance(fact, dict) and fact.get("recovery") is not True
            and fact.get("path") == row["workspace_path"]
            and fact.get("pr_url") == row["pr_url"]
            and _matches_validated_checkout(row["workspace_path"], workspace_path)
            and "revision" in fact
            and expected_checkout != ()
        ):
            return
        original = fact["revision"]
        if original is not None and (
            not isinstance(original, list) or len(original) != 3
            or any(type(part) is not int for part in original)
        ):
            return
        # A poll after interruption can prove the old path is now absent,
        # but cannot grant authority over a different checkout incarnation.
        if expected_checkout is not None and list(expected_checkout) != original:
            return

    retries = int(meta.get("conflict_retries", 0))
    owner_db = database_path_for_connection(conn, db_path)
    if not resuming and retries > max_conflict_retries:
        _log.debug(
            "Task %s has already reached conflict retries limit (%d > %d); skipping duplicate PR conflict failure handling",
            task_id,
            retries,
            max_conflict_retries,
        )
        return
    retries += 1
    meta["conflict_retries"] = retries
    meta.pop("awaiting_pr", None)

    where, expected = _review_poll_snapshot(row)
    worker_snapshot = {
        key: row[key]
        for key in ("status", "assignee", "metadata", "worker_pid", "started_at")
        if key in row.keys()
    }
    if not _owns_committed_snapshot(conn, where, expected):
        return
    setup_retry = resuming or retries <= max_conflict_retries
    if (resuming or (cap_checkout and setup_retry)) and not supports_durable_checkout_add(repo_path):
        return
    if not resuming:
        try:
            worker_stopped = _d().stop_task_worker(
                task_id, cursor, worker_teardown_snapshot=worker_snapshot
            )
        except Exception as exc:
            if getattr(exc, "is_stop_marker_error", False) is not True:
                raise
            _log.warning(
                "PR conflict handling for task %s deferred because its worker stop "
                "could not be confirmed: %s",
                task_id, exc,
            )
            return
        if not worker_stopped:
            return

    def worker_present() -> bool:
        if _has_registered_worker_for_db(task_id, owner_db):
            return True
        # A reservation can be committed before a process is registered.
        return cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'superseded_worker_stops'"
        ).fetchone() is not None and cursor.execute(
            "SELECT 1 FROM superseded_worker_stops WHERE task_id = ? LIMIT 1", (task_id,)
        ).fetchone() is not None

    if resuming:
        if worker_present():
            return
    else:
        if conn.in_transaction:
            return
        fence = _task_checkout_lock_path(conn, db_path, task_id)
        with _checkout_file_lock(fence) as fd:
            if fd is None:
                return
            # Serialize the final authorization and local removal against
            # Dashboard repository retargets and dispatcher reservations.
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if (
                    cursor.execute(f"SELECT 1 FROM tasks WHERE {where}", expected).fetchone() is None
                    or not owns_repository()
                    or worker_present()
                ):
                    return
                if cap_checkout or exact_cleanup:
                    if (
                        expected_checkout == ()
                        or _checkout_revision(workspace_path) != expected_checkout
                    ):
                        return
                    if workspace_path and expected_checkout:
                        if exact_cleanup:
                            try:
                                if _git_common_dir(Path(workspace_path)) != _git_common_dir(repo_path):
                                    return
                            except (OSError, ValueError, subprocess.SubprocessError):
                                return
                        removed, remaining = _remove_observed_pr_checkout(
                            workspace_path, repo_path, expected_checkout,
                        )
                        if removed is None and remaining is not None and cap_checkout:
                            # Preserve the revision of the exact inode pinned by the remover.
                            updated = json.loads(row["metadata"])
                            updated[_REVIEW_CAP_CHECKOUT]["revision"] = remaining
                            cursor.execute(
                                f"UPDATE tasks SET metadata = ? WHERE {where}",
                                (json.dumps(updated), *expected),
                            )
                        if not removed:
                            return
                elif workspace_path and Path(workspace_path).exists():
                    _d()._remove_worktree(workspace_path, repo_path)

    reason = None
    if not resuming and retries > max_conflict_retries:
        reason = f"GitHub PR conflict resolution exceeded {max_conflict_retries} attempts"
        status, assignee, purpose = _retry_exhausted_destination(
            meta, "for manual review and resolution"
        )
        action = "pr_conflict_failed"
        details = f"{reason}. Moved to {status} {purpose}."
        comment = (
            "🚨 **PR Conflict Resolution Failed**: GitHub reports mergeable state is CONFLICTING. "
            f"Automatic resolution was attempted {retries - 1} times without success. "
            f"Task has been moved to **{status}** {purpose}."
        )
    else:
        assignee = normalize_assignee(meta.get("packaged_by") or "zf-builder")
        if assignee == "zf-reviewer":
            assignee = "zf-builder"
        status, action = "todo", "pr_conflict"
        details = f"GitHub PR is conflicting with main branch. Routed to {assignee} to resolve conflicts."
        comment = (
            "🚨 **PR Conflict Detected**: GitHub reports mergeable state is CONFLICTING. "
            "Please resolve all conflict markers, verify tests pass, and commit."
        )
        if setup_retry:
            meta.pop(_PENDING_CHECKOUT_ADD, None)
            if cap_checkout:
                meta.pop(_REVIEW_CAP_CHECKOUT)
            routed = False

            def finish_route(checkout):
                _verified, files, _error = _d().check_unresolved_conflicts_safe(checkout)
                file_details = f"Conflicts in {', '.join(files)}. " if files else ""

                def record_route(final_metadata):
                    nonlocal routed
                    if _has_registered_worker_for_db(task_id, owner_db):
                        raise ValueError("a worker registered during conflict checkout provisioning")
                    _record_retry(
                        cursor, task_id, now, status, assignee, reason, meta, action,
                        file_details + details, comment,
                        worker_snapshot={**worker_snapshot, "metadata": final_metadata},
                    )
                    routed = True

                return record_route

            # The durable add owns this route until unlock and retry recording
            # commit together. Resume never removes the old or new checkout.
            wt_path = _d().setup_worktree(
                cursor, task_id, title, assignee, tenant, db_path,
                board_slug=board_slug, repo_path=repo_path,
                expected_task=row, expected_repository=expected_repository,
                _before_finish=finish_route,
            )
            if routed or cap_checkout or resuming:
                return
            if wt_path is not None:
                # A setup provider that publishes without the follow-up still
                # has to prove the original row plus the new path before routing.
                where, expected = _review_poll_snapshot(
                    dict(row, workspace_path=wt_path, branch_name=f"task/{task_id}")
                )
                if Path(wt_path).exists():
                    _verified, files, _error = _d().check_unresolved_conflicts_safe(Path(wt_path))
                    if files:
                        details = f"Conflicts in {', '.join(files)}. " + details

    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if (
            worker_present()
            or not owns_repository()
            or cursor.execute(f"SELECT 1 FROM tasks WHERE {where}", expected).fetchone() is None
        ):
            conn.rollback()
            return
        _record_retry(
            cursor, task_id, now, status, assignee, reason, meta, action, details, comment,
            worker_snapshot=worker_snapshot,
        )


def run_deterministic_precommit(workspace_path: Path) -> tuple[bool, str, int]:
    """Execute .zerofactory/precommit.sh in the workspace if present.

    Returns:
        (passed, output_or_error, exit_code)
    """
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
    }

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
    """Handle deterministic precommit check failure before git commit/push."""
    max_retries = int(os.environ.get("ZEROFACTORY_MAX_PRECOMMIT_RETRIES", "3"))

    from .scheduler import (
        _lock_packaging_snapshot,
        _owns_committed_snapshot,
        _review_poll_snapshot,
    )

    conn = cursor.connection
    guarded = expected_row is not None
    try:
        if guarded and expected_row["id"] != task_id:
            return
        meta = _load_retry_metadata(cursor, task_id, expected_row)
        if guarded and not _confirm_packaging_worker_stop(
            cursor, expected_row, meta, db_path
        ):
            return

        retries = int(meta.get("precommit_retries", 0)) + 1
        meta["precommit_retries"] = retries
        meta["last_precommit_error"] = err_output[:2500]

        # A timeout may leave partial build output. Clean it after confirming
        # the worker stopped but before taking the SQLite writer lock.
        if retries <= max_retries and code == -1 and workspace_path:
            if guarded and (
                not _matches_validated_checkout(
                    expected_row["workspace_path"], workspace_path
                )
                or not _owns_committed_snapshot(
                    conn, *_review_poll_snapshot(expected_row)
                )
            ):
                return
            stale_build = Path(workspace_path) / "build"
            try:
                if stale_build.exists():
                    shutil.rmtree(stale_build)
                    _log.info(
                        "Task %s: cleared stale %s after precommit timeout", task_id, stale_build
                    )
            except OSError as exc:
                _log.warning(
                    "Task %s: failed to clear stale build dir %s: %s", task_id, stale_build, exc
                )

        snippet = err_output.strip()[-1500:]
        reason = None
        if retries > max_retries:
            reason = f"Deterministic precommit failed after {max_retries} attempts"
            meta["blocked_reason"] = reason
            status, assignee, purpose = _retry_exhausted_destination(meta, "for inspection")
            if status == "todo":
                meta.pop("awaiting_pr", None)
            action = "precommit_failed"
            details = f"{reason}. Moved to {status} {purpose}."
            comment = (
                "🚨 **Deterministic Precommit Failed**: Execution of `.zerofactory/precommit.sh` "
                f"failed after {max_retries} attempts.\n\n```\n{snippet}\n```\n"
                f"Moved task to **{status}** {purpose}."
            )
        else:
            # Builder work again, not the packaging phase.
            meta.pop("awaiting_pr", None)
            status, assignee = "todo", "zf-builder"
            action = "precommit_failed_retry"
            details = (
                f"Deterministic precommit failed (attempt {retries}/{max_retries}); routing back to zf-builder"
            )
            comment = (
                f"🚨 **Deterministic Precommit Failed** (Attempt {retries}/{max_retries})\n\n"
                f"Execution of `.zerofactory/precommit.sh` failed with output:\n```\n{snippet}\n```\n"
                "Please fix the formatting, build, or test failures and mark done."
            )

        with conn if guarded else nullcontext():
            if guarded and _lock_packaging_snapshot(cursor, expected_row) is None:
                return
            _record_retry(
                cursor, task_id, now, status, assignee, reason, meta, action, details, comment,
                worker_snapshot=dict(expected_row) if guarded else None,
                warn_on_comment_error=True,
            )
    except sqlite3.Error as exc:
        if not guarded:
            raise
        _log.warning("Task %s could not record precommit retry: %s", task_id, exc)
