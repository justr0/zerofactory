"""Prepare a native package or explicitly publish it for human-gated review."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from urllib.parse import quote

from native_broker_registry import _read_owner
from native_pipeline import PACKAGE_BUNDLE_NAME
from native_worker import _BINDING

from . import native_lane as lane
from .legacy_checkout_fence import _has_publication_reader
from .scheduler import _review_checkout_fence, _review_poll_snapshot
from .worktree import _get_board_repos_dir, _validate_worktree_component

_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
_ZERO = "0" * 40
_MAX_ARTIFACT = 128 * 1024 * 1024
_DIR = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW


def _require(condition, message):
    if not condition:
        raise lane.LaneRefused(message)


def _git(git_dir, *args, locks=(), check=True, stdin=None):
    env = {
        **lane._ENV,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if git_dir is None:
        prefix = []
    else:
        prefix = ["--bare", f"--git-dir={git_dir}"]
    return subprocess.run(
        [
            "/usr/bin/git",
            *prefix,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "gc.auto=0",
            "-c",
            "maintenance.auto=false",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.file.allow=always",
            *args,
        ],
        cwd=lane._ROOT,
        env=env,
        stdin=subprocess.DEVNULL if stdin is None else stdin,
        capture_output=True,
        check=check,
        timeout=30,
        pass_fds=locks,
    )


def _sha(output):
    value = output.decode("ascii").strip()
    _require(_SHA.fullmatch(value), "expected a full SHA-1 commit ID")
    return value


def _local_ref(git_dir, ref, *, locks):
    symbolic = _git(
        git_dir,
        "symbolic-ref",
        "--quiet",
        "--no-recurse",
        ref,
        locks=locks,
        check=False,
    )
    _require(symbolic.returncode == 1, f"unsafe or unreadable symbolic ref: {ref}")
    exact = _git(
        git_dir, "show-ref", "--verify", "--quiet", ref, locks=locks, check=False
    )
    if exact.returncode == 1:
        return None
    _require(exact.returncode == 0, f"could not inspect local ref: {ref}")
    return _sha(_git(git_dir, "rev-parse", "--verify", ref, locks=locks).stdout)


def _canonical_repo(url):
    for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/"):
        if url.startswith(prefix):
            repo = url.removeprefix(prefix).removesuffix(".git")
            if _REPO.fullmatch(repo) and repo.split("/")[1] not in {".", ".."}:
                return repo
    raise lane.LaneRefused(
        "repository URL must identify one canonical github.com owner/repo"
    )


def _trusted_repo(conn, job, board, link, *, locks):
    board_slug = _validate_worktree_component(board["slug"], "board")
    alias = _validate_worktree_component(link["repo_alias"], "repository alias")
    checkout = (_get_board_repos_dir(board_slug) / alias).absolute()
    git_dir = checkout / ".git"
    _require(
        git_dir.resolve(strict=True) == git_dir and git_dir.is_dir(),
        "configured board repository must have an ordinary, canonical .git directory",
    )
    _require(
        not any(
            lane._overlap(checkout, Path(job[key]))
            for key in ("workspace", "state", "cgroup")
        )
        and not lane.native_workspace_conflicts(conn.cursor(), checkout)
        and not lane.reserved_native_workspace(checkout),
        "configured board repository overlaps a native reservation",
    )
    for relative in (
        "commondir",
        "objects/info/alternates",
        "objects/info/http-alternates",
    ):
        _require(
            not os.path.lexists(git_dir / relative),
            "configured board repository must use independent Git storage",
        )
    for relative in ("objects", "objects/info", "objects/pack"):
        path = git_dir / relative
        _require(
            path.is_dir() and path.resolve(strict=True) == path,
            "configured board repository must use independent Git storage",
        )
    info = git_dir.stat()
    destination = _canonical_repo(link["git_url"])
    for opts in (("--all",), ("--push", "--all")):
        origins = _git(git_dir, "remote", "get-url", *opts, "origin", locks=locks)
        urls = origins.stdout.decode().splitlines()
        _require(
            len(urls) == 1 and _canonical_repo(urls[0]) == destination,
            "configured origin does not match the board repository",
        )
    _require(
        _git(git_dir, "rev-parse", "--show-object-format", locks=locks).stdout
        == b"sha1\n",
        "publication requires the SHA-1 Git object format",
    )
    lazy_fetch = _git(
        git_dir,
        "config",
        "--get-regexp",
        r"^(extensions\.partialclone|remote\..*\.promisor|fetch\.bundleuri)$",
        locks=locks,
        check=False,
    )
    _require(
        lazy_fetch.returncode == 1,
        "configured board repository must not fetch objects implicitly",
    )
    return git_dir, destination, (info.st_dev, info.st_ino)


def _copy_artifact(job, state, target):
    workspace = Path(job["workspace"])
    pinned = _read_owner(state, _BINDING)["workspace"]
    with _fd(workspace, _DIR) as workspace_fd:
        info = os.fstat(workspace_fd)
        _require(
            pinned == [str(workspace), info.st_dev, info.st_ino],
            "artifact workspace is not the broker-pinned checkout",
        )
        with _fd(".git", _DIR, at=workspace_fd) as git_fd:
            with _fd(
                PACKAGE_BUNDLE_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                at=git_fd,
            ) as artifact:
                before = os.fstat(artifact)
                _require(
                    stat.S_ISREG(before.st_mode)
                    and before.st_nlink == 1
                    and 0 < before.st_size <= _MAX_ARTIFACT,
                    "native artifact must be a bounded, singly linked regular file",
                )
                digest = hashlib.sha256()
                remaining = before.st_size
                with target.open("xb") as sink:
                    while remaining:
                        chunk = os.read(artifact, min(remaining, 1024 * 1024))
                        _require(chunk, "native artifact changed during copy")
                        sink.write(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
                after = os.fstat(artifact)
                _require(
                    (
                        after.st_size,
                        after.st_mtime_ns,
                        after.st_ctime_ns,
                        after.st_nlink,
                    )
                    == (before.st_size, before.st_mtime_ns, before.st_ctime_ns, 1),
                    "native artifact changed during copy",
                )
                return digest.hexdigest()


@contextmanager
def _fd(path, flags, *, at=None):
    fd = os.open(path, flags, dir_fd=at)
    try:
        yield fd
    finally:
        os.close(fd)


def _bundle_header(file, base):
    version = file.readline(32)
    _require(
        version in (b"# v2 git bundle\n", b"# v3 git bundle\n"),
        "invalid Git bundle header",
    )
    if version == b"# v3 git bundle\n":
        _require(
            file.readline(64) == b"@object-format=sha1\n",
            "unsupported Git bundle format",
        )
    prerequisite = file.readline(8192)
    _require(
        prerequisite.startswith(b"-" + base.encode() + b" ")
        and prerequisite.endswith(b"\n"),
        "bundle must declare the exact base as its sole prerequisite",
    )
    exported = file.readline(64)
    _require(
        re.fullmatch(rb"[0-9a-f]{40} HEAD\n", exported) and file.readline(2) == b"\n",
        "bundle must export only HEAD",
    )
    return exported[:40].decode()


def _empty_store(path, *, locks):
    _git(
        None,
        "init",
        "--bare",
        "--object-format=sha1",
        "--template=",
        str(path),
        locks=locks,
    )
    return path


def _fetch(git_dir, source, ref, *, locks):
    _git(
        git_dir,
        "-c",
        "fetch.fsckObjects=true",
        "-c",
        "receive.fsckObjects=true",
        "fetch",
        "--no-tags",
        "--no-write-fetch-head",
        "--no-recurse-submodules",
        str(source),
        ref,
        locks=locks,
    )


@contextmanager
def _verify_bundle(
    git_dir: Path,
    bundle: Path,
    base: str,
    *,
    expected_head: str | None = None,
    locks: tuple[int, ...] = (),
):
    """Verify against just the base graph; promote only an explicitly approved head."""
    ref = None
    try:
        _require(_SHA.fullmatch(base), "invalid approved base SHA")
        _require(
            _git(git_dir, "cat-file", "-t", base, locks=locks).stdout == b"commit\n",
            "exact base commit is not in the configured board repository",
        )
        with (
            bundle.open("rb", buffering=0) as source,
            tempfile.TemporaryDirectory() as tmp,
        ):
            head = _bundle_header(source, base)
            if expected_head is not None:
                _require(
                    head == expected_head, "bundle head differs from explicit approval"
                )
            strict = _empty_store(Path(tmp) / "strict.git", locks=locks)
            # No alternates: even locally available objects cannot satisfy a
            # missing object unless it belongs to the approved base's history.
            _fetch(strict, git_dir, base, locks=locks)
            _git(
                strict,
                "index-pack",
                "--stdin",
                "--fix-thin",
                "--strict",
                locks=locks,
                stdin=source,
            )
            _require(
                _git(strict, "cat-file", "-t", head, locks=locks).stdout == b"commit\n",
                "bundle HEAD must name the commit directly",
            )
            commit = _git(strict, "cat-file", "commit", head, locks=locks).stdout
            headers = commit.partition(b"\n\n")[0].splitlines()
            _require(
                head != base
                and [line for line in headers if line.startswith(b"parent ")]
                == [b"parent " + base.encode()],
                "package must have exactly the approved base as parent",
            )
            if expected_head is not None:
                # Repack the exact reachable delta. The original pack may
                # contain unrelated objects even when its advertised ref is valid.
                verified = "refs/zerofactory/native-verified"
                sanitized = Path(tmp) / "verified.bundle"
                _git(
                    strict,
                    "update-ref",
                    "--no-deref",
                    verified,
                    head,
                    _ZERO,
                    locks=locks,
                )
                _git(
                    strict,
                    "bundle",
                    "create",
                    "--version=2",
                    str(sanitized),
                    verified,
                    f"^{base}",
                    locks=locks,
                )
                _fetch(git_dir, sanitized, verified, locks=locks)
        if expected_head is not None:
            quarantine = f"refs/zerofactory/native-quarantine/{uuid.uuid4().hex}"
            _git(
                git_dir,
                "update-ref",
                "--no-deref",
                quarantine,
                head,
                _ZERO,
                locks=locks,
            )
            ref = quarantine
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise lane.LaneRefused(
            "could not validate or import native Git bundle"
        ) from exc
    try:
        yield head
    finally:
        if ref is not None:
            try:
                _git(git_dir, "update-ref", "--no-deref", "-d", ref, head, locks=locks)
            except (OSError, subprocess.SubprocessError) as exc:
                raise lane.LaneRefused(
                    f"could not clear publication quarantine ref {ref}"
                ) from exc


def _github_env():
    # Only operator credentials go to gh; no repository-derived or inherited Git
    # configuration, gh hostname overrides, extension commands, or prompts.
    env = {
        key: os.environ[key]
        for key in (
            "HOME",
            "XDG_CONFIG_HOME",
            "GH_CONFIG_DIR",
            "GH_TOKEN",
            "GITHUB_TOKEN",
        )
        if key in os.environ
    }
    return {**lane._ENV, **env, "GH_PROMPT_DISABLED": "1"}


def _github(method, endpoint, *, locks, fields=None):
    argv = [
        "/usr/bin/gh",
        "api",
        "--hostname",
        "github.com",
        "--method",
        method,
        endpoint,
    ]
    for key, value in (fields or {}).items():
        argv.extend(("--raw-field", f"{key}={value}"))
    result = subprocess.run(
        argv,
        cwd=lane._ROOT,
        env=_github_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=30,
        pass_fds=locks,
    )
    return json.loads(result.stdout)


def _remote_head(destination, branch, *, locks):
    ref = f"refs/heads/{branch}"
    endpoint = f"repos/{destination}/git/matching-refs/heads/{quote(branch, safe='/')}"
    refs = _github("GET", endpoint, locks=locks)
    _require(isinstance(refs, list), "invalid GitHub ref response")
    exact = [item for item in refs if item.get("ref") == ref]
    if not exact:
        return None
    _require(
        len(exact) == 1 and exact[0]["object"]["type"] == "commit",
        "GitHub ref did not identify one exact commit",
    )
    return _sha(exact[0]["object"]["sha"].encode())


def _push(git_dir, destination, ref, head, *, locks):
    with tempfile.TemporaryDirectory() as tmp:
        transport = _empty_store(Path(tmp) / "push.git", locks=locks)
        objects = os.fsencode(git_dir / "objects")
        _require(b"\n" not in objects, "Git object store path cannot contain a newline")
        (transport / "objects/info/alternates").write_bytes(objects + b"\n")
        # An empty expected value is a create-only lease, never an update to
        # an existing remote ref even if it could fast-forward.
        subprocess.run(
            [
                "/usr/bin/git",
                "--bare",
                f"--git-dir={transport}",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "http.followRedirects=false",
                "-c",
                "credential.helper=",
                "-c",
                "credential.helper=!/usr/bin/gh auth git-credential",
                "push",
                "--no-follow-tags",
                "--recurse-submodules=no",
                f"--force-with-lease={ref}:",
                f"https://github.com/{destination}.git",
                f"{head}:{ref}",
            ],
            cwd=lane._ROOT,
            env={
                **_github_env(),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_TERMINAL_PROMPT": "0",
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=60,
            pass_fds=locks,
        )


def _existing_pr(destination, branch, *, locks):
    prs = _github(
        "GET",
        f"repos/{destination}/pulls",
        locks=locks,
        fields={
            "state": "all",
            "head": f"{destination.split('/')[0]}:{branch}",
            "per_page": "100",
        },
    )
    _require(
        isinstance(prs, list) and len(prs) <= 1,
        "task branch has ambiguous pull request history",
    )
    return _pr_number(prs[0]) if prs else None


def _pr_number(pr):
    number = pr["number"]
    _require(type(number) is int and number > 0, "invalid GitHub pull request number")
    return number


def _verified_pr(destination, number, branch, target, head, *, locks):
    url = f"https://github.com/{destination}/pull/{number}"
    pr = _github("GET", f"repos/{destination}/pulls/{number}", locks=locks)
    _require(
        pr["number"] == number
        and pr["html_url"] == url
        and pr["state"] == "open"
        and pr["draft"] is False
        and pr["merged"] is False
        and pr["auto_merge"] is None,
        "pull request must be exact, open, ready for review, and not set to auto-merge",
    )
    for key, ref in (("head", branch), ("base", target)):
        _require(
            pr[key]["ref"] == ref and pr[key]["repo"]["full_name"] == destination,
            "pull request head or base repository/branch changed",
        )
    # The pull response base.sha can lag; the authoritative base ref is checked
    # independently. The PR head must match the approved object exactly.
    _require(pr["head"]["sha"] == head, "pull request head changed")

    node_id = pr["node_id"]
    _require(
        isinstance(node_id, str) and node_id, "GitHub pull request has no node identity"
    )
    query = """query($id: ID!) {
      node(id: $id) { ... on PullRequest {
        id url state headRefOid autoMergeRequest { enabledAt } mergeQueueEntry { id }
      } }
    }"""
    response = _github(
        "POST", "graphql", locks=locks, fields={"query": query, "id": node_id}
    )
    _require(
        "errors" not in response,
        "could not verify GitHub merge queue and auto-merge state",
    )
    node = response["data"]["node"]
    _require(
        node["id"] == node_id
        and node["url"] == url
        and node["state"] == "OPEN"
        and node["headRefOid"] == head,
        "GitHub pull request changed during merge gate verification",
    )
    _require(
        node["autoMergeRequest"] is None and node["mergeQueueEntry"] is None,
        "pull request is set to auto-merge or is in the GitHub merge queue",
    )
    return url


def _snapshot(conn, task, alias):
    row, board = lane._snapshot(conn, task)
    job = lane._job(conn, task)
    _require(
        job["board_slug"] == board["slug"]
        and job["phase"] == "packaged"
        and job["drained"] == 1
        and not job["cancel_requested"],
        "native job is not durably packaged and drained",
    )
    _require(
        all(
            row[key] is None
            for key in (
                "workspace_path",
                "branch_name",
                "pr_url",
                "worker_pid",
                "started_at",
            )
        )
        and not row["tenant"]
        and row["workspace_kind"] in (None, "worktree"),
        "native task is not an unbound human hold",
    )
    _require(row["repo_alias"] in (None, "", alias), "task repository alias changed")
    _require(board["automerge"] == 0, "board auto-merge must be off")
    link = conn.execute(
        "SELECT * FROM board_repositories WHERE board_slug = ? AND repo_alias = ?",
        (board["slug"], alias),
    ).fetchone()
    _require(
        link is not None, "repository alias is not linked to the native task board"
    )
    return row, board, job, link


def _review_fields(row):
    metadata = json.loads(row["metadata"])
    tags = json.loads(row["tags"] or "[]")
    _require(
        isinstance(metadata, dict)
        and isinstance(tags, list)
        and all(isinstance(tag, str) for tag in tags),
        "invalid task metadata or tags",
    )
    if "hitl" not in tags:
        tags.append("hitl")
    for key in ("blocked_reason", "blocked_reason_type"):
        metadata.pop(key, None)
    return json.dumps(tags), json.dumps(metadata)


def _route(conn, row, job, alias, branch, result, fields, *, current):
    url = result["pr_url"]
    now = int(time.time())
    with lane._write(conn):
        current()
        conn.execute("DELETE FROM zf_checkout_fences WHERE task_id = ?", (row["id"],))
        lane._archive_native_job(conn, job, 3, "packaged")
        conn.execute(
            "UPDATE tasks SET status = 'todo', assignee = 'zf-reviewer', pr_url = ?, repo_alias = ?, "
            "branch_name = ?, tags = ?, metadata = ?, workspace_kind = 'worktree', "
            "blocked_reason = NULL, updated_at = ? WHERE id = ?",
            (url, alias, branch, *fields, now, row["id"]),
        )
        conn.execute(
            "INSERT INTO main.native_publication_receipts (task_id, board_slug, repo_alias, repository, "
            "target_branch, task_branch, base_sha, head_sha, artifact_sha256, pr_url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["id"],
                row["board_slug"],
                alias,
                result["repo"],
                result["target_branch"],
                branch,
                result["base"],
                result["head"],
                result["artifact_sha256"],
                url,
            ),
        )
        conn.execute(
            "INSERT INTO task_activity (task_id, actor, action, details, created_at) "
            "VALUES (?, 'user', 'native_publication', ?, ?)",
            (row["id"], json.dumps(result), now),
        )


def _published(conn, task, alias, args):
    receipt = conn.execute(
        "SELECT publication.*, task.repo_alias AS current_alias, task.branch_name AS current_branch, "
        "task.pr_url AS current_pr, task.board_slug AS current_board, repo.git_url, "
        "repo.target_branch AS current_target, board.automerge "
        "FROM main.native_publications AS publication "
        "LEFT JOIN tasks AS task ON task.id = publication.task_id "
        "LEFT JOIN boards AS board ON board.slug = task.board_slug "
        "LEFT JOIN board_repositories AS repo ON repo.board_slug = task.board_slug "
        "AND repo.repo_alias = task.repo_alias WHERE publication.task_id = ?",
        (task,),
    ).fetchone()
    if receipt is None:
        return None
    _require(
        (
            receipt["repo_alias"],
            receipt["repository"],
            receipt["target_branch"],
            receipt["base_sha"],
            receipt["head_sha"],
            receipt["artifact_sha256"],
        )
        == (
            alias,
            args.destination,
            args.base_branch,
            args.base,
            args.head,
            args.artifact_sha256,
        ),
        "task already published with a different approval",
    )
    _require(
        (
            receipt["current_alias"],
            receipt["current_branch"],
            receipt["current_pr"],
            receipt["current_board"],
            receipt["current_target"],
            receipt["automerge"],
        )
        == (
            alias,
            receipt["task_branch"],
            receipt["pr_url"],
            receipt["board_slug"],
            args.base_branch,
            0,
        )
        and _canonical_repo(receipt["git_url"]) == args.destination,
        "committed publication no longer matches the task or configured destination",
    )
    return dict(
        repo=receipt["repository"],
        target_branch=receipt["target_branch"],
        base=receipt["base_sha"],
        head=receipt["head_sha"],
        artifact_sha256=receipt["artifact_sha256"],
        pr_url=receipt["pr_url"],
    )


def _run(conn, db, args):
    alias = _validate_worktree_component(args.repo_alias, "repository alias")
    task = _validate_worktree_component(args.task, "task")
    publishing = args.action == "publish"
    if publishing:
        _require(
            _SHA.fullmatch(args.base)
            and _SHA.fullmatch(args.head)
            and _DIGEST.fullmatch(args.artifact_sha256),
            "invalid publication approval SHA",
        )
        _require(
            _has_publication_reader(conn.cursor()),
            "publication requires migration 0005",
        )
        if (receipt := _published(conn, task, alias, args)) is not None:
            return receipt
    # Both actions finalize the broker. Only a committed receipt is read-only.
    _require(
        lane._runner_admission_ready(conn)
        and (
            not publishing
            or lane._has_table(conn.cursor(), "native_publication_receipts")
        ),
        "native publication requires database migration 0006",
    )
    snapshot = _snapshot(conn, task, alias)
    row, board, job, link = snapshot
    branch = f"task/{task}"
    target = link["target_branch"]
    _require(target and target != branch, "invalid publication target branch")
    for name in (branch, target):
        _git(None, "check-ref-format", f"refs/heads/{name}")
    if publishing:
        fields = _review_fields(row)
    db_identity = db.stat()
    with (
        lane._state_dir(job["state"]) as state,
        lane._runner_lock(state) as lock,
        ExitStack() as stack,
    ):
        busy = "task checkout or native pipeline is already in use"
        _require(lock is not None, busy)
        lane._check_runner_lock(job["state"], state, lock)
        lane._verify_job_owner(state, db, job)
        legacy_lock = stack.enter_context(
            _review_checkout_fence(
                conn, task, db, _review_poll_snapshot(row), native_runner_locked=True
            )
        )
        _require(legacy_lock is not None, busy)
        locks = (legacy_lock, lock)
        _require(
            _snapshot(conn, task, alias) == snapshot
            and os.path.samestat(db_identity, db.stat()),
            "publication task, board, repository, or native pin changed",
        )
        terminal = (job["incarnation"], 3, "packaged")
        _require(
            lane._pipeline(job, "status", lock=lock) == terminal,
            "native job does not match the exact packaged broker receipt",
        )
        _require(
            lane._pipeline(job, "finalize", terminal[:2], lock=lock) == terminal,
            "broker did not finalize the exact empty packaged generation",
        )
        repository = _trusted_repo(conn, job, board, link, locks=locks)
        git_dir, destination, _ = repository

        def current():
            _require(
                _snapshot(conn, task, alias) == snapshot
                and os.path.samestat(db_identity, db.stat())
                and os.path.samestat(
                    os.fstat(state), os.stat(job["state"], follow_symlinks=False)
                )
                and os.path.samestat(
                    os.fstat(lock),
                    os.stat(lane._LOCK, dir_fd=state, follow_symlinks=False),
                )
                and _trusted_repo(conn, job, board, link, locks=locks) == repository,
                "publication task, board, repository, or native pin changed",
            )
            lane._verify_job_owner(state, db, job)

        current()
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "package.bundle"
            digest = _copy_artifact(job, state, bundle)
            if publishing:
                _require(
                    (destination, target, digest)
                    == (args.destination, args.base_branch, args.artifact_sha256),
                    "package or configured destination differs from explicit approval",
                )
            base_ref = f"refs/remotes/origin/{target}"
            base = (
                _remote_head(destination, target, locks=locks)
                if publishing
                else _local_ref(git_dir, base_ref, locks=locks)
            )
            _require(
                base is not None,
                "exact target branch has no locally available base; fetch it in the trusted repo",
            )
            if publishing:
                _require(
                    base == args.base, "GitHub target branch differs from approved base"
                )
                _require(
                    _local_ref(git_dir, base_ref, locks=locks) == base,
                    "locally fetched target does not match the approved GitHub base",
                )
            with _verify_bundle(
                git_dir,
                bundle,
                base,
                expected_head=args.head if publishing else None,
                locks=locks,
            ) as head:
                result = dict(
                    repo=destination,
                    target_branch=target,
                    base=base,
                    head=head,
                    artifact_sha256=digest,
                )
                current()
                if not publishing:
                    _require(
                        _local_ref(git_dir, base_ref, locks=locks) == base,
                        "local target ref changed during preparation",
                    )
                    return result
                local_ref = f"refs/heads/{branch}"
                _require(
                    _local_ref(git_dir, local_ref, locks=locks) in (None, head),
                    "local task branch belongs to another head",
                )
                remote = _remote_head(destination, branch, locks=locks)
                _require(
                    remote in (None, head), "remote task branch belongs to another head"
                )
                number = _existing_pr(destination, branch, locks=locks)
                if number is not None:
                    _require(
                        remote == head,
                        "existing pull request has no exact published task branch",
                    )
                    _verified_pr(destination, number, branch, target, head, locks=locks)

                def refs_current(expected):
                    current()
                    _require(
                        _remote_head(destination, target, locks=locks) == base,
                        "GitHub target branch changed during publication",
                    )
                    _require(
                        _remote_head(destination, branch, locks=locks) == expected,
                        "GitHub task branch changed during publication",
                    )

                refs_current(remote)
                if remote is None:
                    _push(git_dir, destination, local_ref, head, locks=locks)
                if number is None:
                    refs_current(head)
                    number = _pr_number(
                        _github(
                            "POST",
                            f"repos/{destination}/pulls",
                            locks=locks,
                            fields={
                                "head": branch,
                                "base": target,
                                "title": row["title"],
                            },
                        )
                    )
                _verified_pr(destination, number, branch, target, head, locks=locks)
                refs_current(head)
                local = _local_ref(git_dir, local_ref, locks=locks)
                _require(
                    local in (None, head),
                    "local task branch changed during publication",
                )
                _git(
                    git_dir,
                    "update-ref",
                    "--no-deref",
                    local_ref,
                    head,
                    local or _ZERO,
                    locks=locks,
                )

        def ready_to_route():
            current()
            _require(
                _local_ref(git_dir, local_ref, locks=locks) == head
                and _local_ref(git_dir, base_ref, locks=locks) == base,
                "local task or target branch changed before handoff",
            )

        # Quarantine has been removed, and the guarded task ref now pins the
        # imported objects. Re-read the exact PR and both live refs last.
        result["pr_url"] = _verified_pr(
            destination, number, branch, target, head, locks=locks
        )
        refs_current(head)
        _route(conn, row, job, alias, branch, result, fields, current=ready_to_route)
        return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("prepare", "publish"):
        command = actions.add_parser(action, allow_abbrev=False)
        command.add_argument("--db", type=Path, required=True)
        command.add_argument("--task", required=True)
        command.add_argument("--repo-alias", required=True)
        if action == "publish":
            for option in (
                "artifact-sha256",
                "head",
                "base",
                "destination",
                "base-branch",
            ):
                command.add_argument(f"--{option}", required=True)
    args = parser.parse_args(argv)
    try:
        db = args.db.resolve(strict=True)
        with closing(lane._connect(db)) as conn:
            result = _run(conn, db, args)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as exc:
        print(f"Native publication refused: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
