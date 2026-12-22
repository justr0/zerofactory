"""Recoverable provisioning of a caller-owned primary Git checkout.

Callers hold a cooperating-operation fence across preparation, publication,
and finish. Git add still opens canonical pathnames; a non-cooperating process
can race its opens. The post-add proof never adopts a renamed-in directory.

Process-crash replay uses surviving Git metadata. Before branch ownership
and the registration are verified and synced, power loss can destroy the
evidence needed to resume; an unproven ref is preserved, not adopted.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from uuid import uuid4

from .config import _WORKTREE_ADD_TIMEOUT
from .git_ops import git_subprocess_env

_PROBE_TIMEOUT = 5
_METADATA_LIMIT = 1024 * 1024
_WITNESS_XATTR = "user.zerofactory.checkout-add"
_COMMON_WITNESS_XATTR = "user.zerofactory.git-common-dir"
_RECEIPT_FILE = "zerofactory-checkout-add"
_PROBE_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)
_SUPPORTS_DURABLE_CHECKOUT = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and {os.open, os.stat, os.mkdir, os.rename, os.link, os.unlink} <= os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
    and (hasattr(os.stat_result, "st_birthtime_ns") or hasattr(os, "setxattr"))
)
_RENAME_NOREPLACE = 1
_renameat2 = (
    getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if sys.platform == "linux"
    else None
)
if _renameat2 is not None:
    _renameat2.argtypes = (
        ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
    )
    _renameat2.restype = ctypes.c_int


@dataclass(frozen=True)
class CheckoutAddPlan:
    """JSON-safe plan to persist before creating the destination."""

    repo: str
    checkout: str
    branch_ref: str
    nonce: str
    stage: str
    common_dir: str
    common_dir_id: str
    common_dir_witness: str
    detached_oid: str | None = None
    start_oid: str | None = None


@dataclass(frozen=True)
class CheckoutAddIntent:
    """JSON-safe intent to persist before Git can touch the checkout."""

    repo: str
    checkout: str
    branch_ref: str
    nonce: str
    directory_id: str
    directory_witness: str
    common_dir: str
    common_dir_id: str
    common_dir_witness: str
    detached_oid: str | None = None
    start_oid: str | None = None


@dataclass(frozen=True)
class CheckoutAddProof:
    git_dir: str
    git_dir_id: str
    git_file_id: str
    locked: bool = field(compare=False)


def supports_durable_checkout_add(repo: Path | None = None, *, run_git=subprocess.run) -> bool:
    """Check platform capability, and the actual ref backend if given a repo."""
    return (
        _SUPPORTS_DURABLE_CHECKOUT
        and _renameat2 is not None
        and hasattr(os, "setxattr")
        and (repo is None or not _uses_reftable(repo, run_git))
    )


def _git(run_git, cwd: Path, *args: str, timeout: int = _PROBE_TIMEOUT) -> bytes:
    env = git_subprocess_env()
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    if args[0] in {"worktree", "update-ref", "read-tree"}:
        # Let Git flush reference backend and index writes; the checkout
        # gitfile, reciprocal links and containing directories need our sync.
        config_index = int(env.get("GIT_CONFIG_COUNT", "0"))
        for key, value in (("core.fsync", "reference,index"), ("core.preferSymlinkRefs", "false")):
            env[f"GIT_CONFIG_KEY_{config_index}"] = key
            env[f"GIT_CONFIG_VALUE_{config_index}"] = value
            config_index += 1
        env["GIT_CONFIG_COUNT"] = str(config_index)
    return run_git(
        ["git", *args], cwd=cwd, env=env, capture_output=True,
        check=True, timeout=timeout,
    ).stdout


def _git_line(run_git, cwd: Path, *args: str) -> bytes:
    output = _git(run_git, cwd, *args)
    if not output.endswith(b"\n"):
        raise ValueError(f"Missing Git record terminator: {args[0]}")
    return output[:-1]


def _git_path(run_git, cwd: Path, flag: str) -> Path:
    return Path(os.fsdecode(_git_line(run_git, cwd, "rev-parse", "--path-format=absolute", flag)))


def _commit_oid(run_git, cwd: Path, ref: str) -> str:
    oid = _git_line(run_git, cwd, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    if re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid) is None:
        raise ValueError(f"Invalid Git commit OID: {ref}")
    return oid.decode("ascii")


def _canonical(path: Path) -> Path:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError(f"Not a canonical path: {path}")
    return path


def _inode(info: os.stat_result) -> str:
    if info.st_ino <= 0:
        raise ValueError("Filesystem cannot identify the checkout inode")
    return f"{info.st_dev}:{info.st_ino}"


def _persistent_inode(fd: int, info: os.stat_result | None = None) -> str:
    info = os.fstat(fd) if info is None else info
    fsid = os.fstatvfs(fd).f_fsid
    if fsid == 0 or info.st_ino <= 0:
        raise ValueError("Filesystem cannot establish durable inode identity")
    # Normal Btrfs mounts derive this from the on-disk UUID and subvolume
    # root ID, unlike anonymous st_dev. Cloned/temporary-fsid mounts can
    # add device-derived salt; a changed fsid deliberately fails closed.
    return f"{fsid:x}:{info.st_ino}"


def _directory_id(path: Path, info: os.stat_result) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        if _inode(opened) != _inode(info):
            raise ValueError(f"Directory was replaced: {path}")
        return _persistent_inode(fd, opened)
    finally:
        os.close(fd)


def _directory(path: Path) -> os.stat_result:
    info = _canonical(path).lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Not a directory: {path}")
    return info


def _file_id(info: os.stat_result) -> str:
    return f"{_inode(info)}:{info.st_ctime_ns}"


def _read_regular(
    path: Path | str, *, dir_fd: int | None = None, persistent_id: bool = False,
) -> tuple[bytes, str]:
    before = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"Not a regular file: {path}")
    # Avoid following a replaced symlink or blocking on a replaced FIFO.
    fd = os.open(
        path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd,
    )
    with os.fdopen(fd, "rb") as file:
        current = os.fstat(file.fileno())
        if not stat.S_ISREG(current.st_mode) or _file_id(current) != _file_id(before):
            raise ValueError(f"File changed while opening: {path}")
        data = file.read(_METADATA_LIMIT + 1)
        after = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
        if len(data) > _METADATA_LIMIT or _file_id(after) != _file_id(current):
            raise ValueError(f"Invalid or replaced Git metadata: {path}")
        identity = (
            f"{_persistent_inode(file.fileno(), current)}:{current.st_ctime_ns}"
            if persistent_id else _file_id(current)
        )
        return data, identity


def _linked_path(base: Path, raw: bytes, *, allow_missing: bool = False) -> Path:
    value = raw.removesuffix(b"\n")
    if not value or b"\0" in value:
        raise ValueError("Invalid linked checkout path")
    target = base / os.fsdecode(value)
    canonical = Path(os.path.abspath(target))
    try:
        resolved = target.resolve(strict=True)
    except FileNotFoundError:
        if not allow_missing or os.path.lexists(target):
            raise
        resolved = target.parent.resolve(strict=True) / target.name
    if resolved != canonical:
        raise ValueError(f"Symlink in linked checkout registration: {target}")
    return canonical


def _common_dir(repo: Path, run_git) -> Path:
    _directory(repo)
    return _canonical(_git_path(run_git, repo, "--git-common-dir"))


def _directory_witness(
    path: Path, info: os.stat_result, attribute: str, *, initialize: str | None = None,
    shared: bool = False, require_xattr: bool = False,
) -> str:
    birthtime = getattr(info, "st_birthtime_ns", 0)
    if birthtime > 0 and not require_xattr:
        return f"birth:{birthtime}"
    if not hasattr(os, "setxattr"):
        raise ValueError("Filesystem cannot establish a checkout directory witness")
    # Inodes can be reused immediately. An xattr on the inode survives changes
    # to its ctime and, unlike a marker file, does not make a directory nonempty.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if _inode(os.fstat(fd)) != _inode(info):
            raise ValueError(f"Directory was replaced: {path}")
        if initialize is not None:
            if shared:
                # The common dir can serve several independent task fences.
                try:
                    os.getxattr(fd, attribute)
                except OSError as exc:
                    if exc.errno != errno.ENODATA:
                        raise
                    try:
                        os.setxattr(fd, attribute, initialize.encode(), os.XATTR_CREATE)
                    except FileExistsError:
                        pass
                # Also sync if another preparer won the xattr creation race.
            else:
                os.setxattr(fd, attribute, initialize.encode())
            os.fsync(fd)
        return "xattr:" + os.getxattr(fd, attribute).decode()
    finally:
        os.close(fd)


def _empty(path: Path, *, ignore: str | None = None) -> bool:
    with os.scandir(path) as entries:
        return next((entry for entry in entries if entry.name != ignore), None) is None


def _prepare_add_plan(
    repo: Path, checkout: Path, branch_ref: str, nonce: str, detached_oid: str | None,
    new_branch_from: str | None,
) -> CheckoutAddPlan:
    if detached_oid is not None:
        if (
            branch_ref != "HEAD"
            or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", detached_oid) is None
        ):
            raise ValueError("Expected a pinned detached checkout commit OID")
    elif not branch_ref.startswith("refs/heads/") or branch_ref == "refs/heads/":
        raise ValueError("Expected a full branch ref")
    if not supports_durable_checkout_add():
        raise ValueError("Platform cannot safely finish a durable Git checkout add")
    if (
        not nonce
        or len(nonce.encode()) > 256
        or nonce.strip() != nonce
        or any(ord(c) < 32 for c in nonce)
    ):
        raise ValueError("Invalid Git lock nonce")
    if detached_oid is not None and new_branch_from is not None:
        raise ValueError("A detached checkout cannot create a branch")
    common = _common_dir(repo, subprocess.run)
    if _uses_reftable(repo, subprocess.run):
        raise ValueError("Durable checkout add requires Git's files reference backend")
    if detached_oid is None:
        _git(subprocess.run, repo, "check-ref-format", branch_ref)
    common_info = _directory(common)
    common_witness = _directory_witness(
        common, common_info, _COMMON_WITNESS_XATTR, initialize=uuid4().hex, shared=True,
    )
    _directory(checkout.parent)
    start_oid = (
        _commit_oid(subprocess.run, repo, new_branch_from) if new_branch_from is not None else None
    )
    return CheckoutAddPlan(
        str(repo), str(checkout), branch_ref, nonce, str(_stage_path(checkout, nonce)),
        str(common), _directory_id(common, common_info), common_witness, detached_oid, start_oid,
    )


def _stage_path(checkout: Path, nonce: str) -> Path:
    digest = hashlib.sha256(os.fsencode(checkout) + b"\0" + nonce.encode()).hexdigest()
    return checkout.with_name(f".zf-checkout-add-{digest}")


def plan_checkout_add(
    repo: Path, checkout: Path, branch_ref: str, nonce: str, *, detached_oid: str | None = None,
    new_branch_from: str | None = None,
) -> CheckoutAddPlan:
    """Pin the repository and reserve the name of a private stage, without mkdir."""
    plan = _prepare_add_plan(repo, checkout, branch_ref, nonce, detached_oid, new_branch_from)
    if os.path.lexists(checkout) or os.path.lexists(plan.stage):
        raise FileExistsError(f"Checkout destination or stage already exists: {checkout}")
    return plan


def _intent_for_destination(
    plan: CheckoutAddPlan, directory_id: str, witness: str,
) -> CheckoutAddIntent:
    return CheckoutAddIntent(
        plan.repo, plan.checkout, plan.branch_ref, plan.nonce, directory_id, witness,
        plan.common_dir, plan.common_dir_id, plan.common_dir_witness, plan.detached_oid, plan.start_oid,
    )


def _rename_noreplace(source_fd: int, source: Path, dest_fd: int, dest: Path) -> None:
    if _renameat2 is None:
        raise ValueError("Platform does not provide atomic no-replace rename")
    if _renameat2(
        source_fd,
        os.fsencode(source.name),
        dest_fd,
        os.fsencode(dest.name),
        _RENAME_NOREPLACE,
    ):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(source), None, str(dest))


def _move_stage(parent_fd: int, stage: Path, checkout: Path) -> None:
    _rename_noreplace(parent_fd, stage, parent_fd, checkout)


def _stage_stamp(plan: CheckoutAddPlan, directory_id: str) -> str:
    return f"{plan.nonce}:{directory_id}"


def materialize_checkout_add(plan: CheckoutAddPlan) -> CheckoutAddIntent:
    """Replay a persisted plan; persist the returned inode witness before Git."""
    if not supports_durable_checkout_add() or not _same_repository(plan, subprocess.run):
        raise ValueError("Cannot materialize checkout for a different or unsupported repository")
    if _uses_reftable(Path(plan.repo), subprocess.run):
        raise ValueError("Cannot materialize a durable checkout with Git's reftable backend")
    checkout = Path(plan.checkout)
    stage = _stage_path(checkout, plan.nonce)
    if stage == checkout or stage != Path(plan.stage):
        raise ValueError(f"Invalid checkout stage: {plan.stage}")
    parent_id = _inode(_directory(checkout.parent))
    parent_fd = os.open(checkout.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if _inode(os.fstat(parent_fd)) != parent_id:
            raise ValueError(f"Checkout parent changed: {checkout.parent}")
        try:
            os.stat(checkout.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            # A crash after mkdir but before stamping may only leave this
            # empty, private name from the persisted random nonce.
            try:
                os.mkdir(stage.name, mode=0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            info = _directory(stage)
            directory_id = _directory_id(stage, info)
            if not _empty(stage):
                raise ValueError(f"Checkout stage is not empty: {stage}")
            witness = _directory_witness(
                stage, info, _WITNESS_XATTR, initialize=_stage_stamp(plan, directory_id),
                shared=True, require_xattr=True,
            )
            if witness != "xattr:" + _stage_stamp(plan, directory_id):
                raise ValueError(f"Checkout stage belongs to another intent: {stage}")
            _move_stage(parent_fd, stage, checkout)
            intent = _intent_for_destination(plan, directory_id, witness)
        else:
            # No Git may have run in the plan-only phase. An empty final
            # directory is ours only if the atomic move brought its stamp.
            info = _directory(checkout)
            directory_id = _directory_id(checkout, info)
            witness = _directory_witness(checkout, info, _WITNESS_XATTR, require_xattr=True)
            if witness != "xattr:" + _stage_stamp(plan, directory_id) or os.path.lexists(stage):
                raise ValueError(f"Checkout is not the materialized plan: {checkout}")
            intent = _intent_for_destination(plan, directory_id, witness)
        if not _same_common_directory(plan) or not _same_destination(intent) or not _empty(checkout):
            raise ValueError(f"Checkout changed during materialization: {checkout}")
        os.fsync(parent_fd)
        return intent
    finally:
        os.close(parent_fd)


def prepare_checkout_add(
    repo: Path, checkout: Path, branch_ref: str, nonce: str, *, require_absent: bool = False,
    detached_oid: str | None = None, new_branch_from: str | None = None,
) -> CheckoutAddIntent:
    """Pin a validated empty checkout when the caller already owns its path."""
    plan = _prepare_add_plan(repo, checkout, branch_ref, nonce, detached_oid, new_branch_from)
    checkout.mkdir(exist_ok=not require_absent)
    info = _directory(checkout)
    if not _empty(checkout):
        raise ValueError(f"Checkout directory is not empty: {checkout}")
    witness = _directory_witness(checkout, info, _WITNESS_XATTR, initialize=nonce)
    intent = _intent_for_destination(plan, _directory_id(checkout, info), witness)
    if not _same_common_directory(intent) or not _same_destination(intent) or not _empty(checkout):
        raise ValueError(f"Checkout directory changed during preparation: {checkout}")
    _sync_directory(checkout.parent)
    return intent


def _same_destination(intent: CheckoutAddIntent) -> bool:
    checkout = Path(intent.checkout)
    info = _directory(checkout)
    return (
        _directory_id(checkout, info) == intent.directory_id
        and _directory_witness(
            checkout, info, _WITNESS_XATTR,
            require_xattr=intent.directory_witness.startswith("xattr:"),
        ) == intent.directory_witness
    )


def _same_common_directory(intent: CheckoutAddPlan | CheckoutAddIntent) -> bool:
    common = Path(intent.common_dir)
    info = _directory(common)
    return (
        _directory_id(common, info) == intent.common_dir_id
        and _directory_witness(common, info, _COMMON_WITNESS_XATTR) == intent.common_dir_witness
    )


def _same_repository(intent: CheckoutAddPlan | CheckoutAddIntent, run_git) -> bool:
    common = _common_dir(Path(intent.repo), run_git)
    return str(common) == intent.common_dir and _same_common_directory(intent)


def _receipt(intent: CheckoutAddIntent, proof: CheckoutAddProof) -> bytes:
    identity = asdict(proof)
    del identity["locked"]
    return json.dumps({"intent": asdict(intent), "proof": identity}, sort_keys=True).encode()


def _registration(
    intent: CheckoutAddIntent, *, require_common: bool = True,
) -> tuple[Path, str, str]:
    checkout = Path(intent.checkout)
    common = Path(intent.common_dir)
    git_file = checkout / ".git"
    pointer, pointer_id = _read_regular(git_file, persistent_id=True)
    if not pointer.startswith(b"gitdir: "):
        raise ValueError(f"Expected a linked checkout gitfile: {git_file}")
    git_dir = _linked_path(checkout, pointer[8:])
    if git_dir.parent != common / "worktrees":
        raise ValueError(f"Unexpected linked checkout registration: {checkout}")
    admin_id = _directory_id(git_dir, _directory(git_dir))
    backlink, _ = _read_regular(git_dir / "gitdir")
    if _linked_path(git_dir, backlink) != git_file:
        raise ValueError(f"Git registration does not point back to checkout: {checkout}")
    if require_common:
        commondir, _ = _read_regular(git_dir / "commondir")
        if _linked_path(git_dir, commondir) != common:
            raise ValueError(f"Git registration has a different common directory: {checkout}")
    return git_dir, admin_id, pointer_id


def _same_checkout_ref(intent: CheckoutAddIntent, checkout: Path, run_git) -> bool:
    if intent.detached_oid is None:
        return _git_line(run_git, checkout, "symbolic-ref", "HEAD") == os.fsencode(intent.branch_ref)
    try:
        _git(run_git, checkout, "symbolic-ref", "-q", "HEAD")
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:  # Only Git's explicit "not a symbolic ref" is evidence.
            return False
        return _commit_oid(run_git, checkout, "HEAD") == intent.detached_oid
    return False


def _probe_registration(intent: CheckoutAddIntent, run_git) -> CheckoutAddProof:
    checkout = Path(intent.checkout)
    if not _same_destination(intent) or not _same_repository(intent, run_git):
        raise ValueError(f"Wrong checkout directory or repository: {checkout}")
    git_dir, admin_id, pointer_id = _registration(intent)
    if (
        _git_path(run_git, checkout, "--git-dir") != git_dir
        or _git_path(run_git, checkout, "--git-common-dir") != Path(intent.common_dir)
        or _git_path(run_git, checkout, "--show-toplevel") != checkout
        or not _same_checkout_ref(intent, checkout, run_git)
        or not _same_destination(intent)
        or not _same_common_directory(intent)
        or _registration(intent) != (git_dir, admin_id, pointer_id)
    ):
        raise ValueError(f"Git does not recognize the exact registered checkout: {checkout}")
    _require_unlocked_head(git_dir / "HEAD.lock")
    try:
        reason, _ = _read_regular(git_dir / "locked")
    except FileNotFoundError:
        return CheckoutAddProof(str(git_dir), admin_id, pointer_id, False)
    if not _matches_lock_nonce(reason, intent.nonce):
        raise ValueError(f"Git registration has a different lock: {checkout}")
    return CheckoutAddProof(str(git_dir), admin_id, pointer_id, True)


def load_checkout_add(intent: CheckoutAddIntent, *, run_git=subprocess.run) -> CheckoutAddProof | None:
    """Verify and sync the nonce-bearing registration, including its finalized index."""
    if not supports_durable_checkout_add():
        return None
    try:
        if _uses_reftable(Path(intent.repo), run_git):
            return None
        proof = _probe_registration(intent, run_git)
        if proof.locked:
            if intent.start_oid is not None:
                _verify_branch_claim(intent, run_git)
            _sync_checkout_registration(intent, proof)
        elif not _sync_finished_checkout_add(intent, proof):
            return None
        return proof
    except _PROBE_ERRORS:
        return None


def _require_unlocked_head(path: Path | str, *, dir_fd: int | None = None) -> None:
    try:
        os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError("Git registration still has a HEAD.lock; preserving it")


def _missing_admin_file(
    admin_fd: int, git_dir: Path, name: str, expected: bytes, *, path: Path | None = None,
) -> bool:
    try:
        actual, _ = _read_regular(name, dir_fd=admin_fd)
    except FileNotFoundError:
        return True
    if (_linked_path(git_dir, actual) == path if path is not None else actual == expected):
        return False
    raise ValueError(f"Conflicting existing Git registration metadata: {git_dir / name}")


def _install_missing_file(directory_fd: int, name: str, data: bytes, *, temp_fd: int | None = None) -> None:
    temp_fd = directory_fd if temp_fd is None else temp_fd
    temp = f".zf-checkout-add-{uuid4().hex}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666, dir_fd=temp_fd)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        # An interrupted write must not leave an incomplete standard file
        # or overwrite a file installed concurrently.
        os.link(temp, name, src_dir_fd=temp_fd, dst_dir_fd=directory_fd, follow_symlinks=False)
        os.fsync(directory_fd)
    finally:
        os.unlink(temp, dir_fd=temp_fd)


def _check_gitfile_admin(intent: CheckoutAddIntent, git_dir: Path, fd: int) -> bool:
    try:
        info = os.stat("locked", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_size > len(intent.nonce.encode()) + 2:
        return False
    reason, _ = _read_regular("locked", dir_fd=fd)
    if not _matches_lock_nonce(reason, intent.nonce):
        return False
    backlink, _ = _read_regular("gitdir", dir_fd=fd)
    if _linked_path(git_dir, backlink, allow_missing=True) != Path(intent.checkout) / ".git":
        raise ValueError(f"Nonce-owned Git registration has a conflicting backlink: {git_dir}")
    return True


def _find_gitfile_admin(intent: CheckoutAddIntent) -> tuple[Path, str] | None:
    worktrees = Path(intent.common_dir) / "worktrees"
    try:
        _directory(worktrees)
        root_fd = os.open(worktrees, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    match = None
    try:
        with os.scandir(root_fd) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                path = worktrees / entry.name
                try:
                    fd = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
                except FileNotFoundError:
                    continue
                try:
                    if _check_gitfile_admin(intent, path, fd):
                        if match is not None:
                            raise ValueError(f"Multiple nonce-owned Git registrations: {intent.checkout}")
                        match = path, _persistent_inode(fd)
                finally:
                    os.close(fd)
    finally:
        os.close(root_fd)
    return match


def _append_empty_file(fd: int, name: str, expected: os.stat_result, data: bytes) -> None:
    writable = os.open(
        name, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd,
    )
    try:
        opened = os.fstat(writable)
        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_size != 0
            or opened.st_nlink != 1
            or _file_id(current) != _file_id(opened)
            or _file_id(opened) != _file_id(expected)
        ):
            raise ValueError(f"Empty Git metadata changed before recovery: {name}")
        # Append to the proved inode; never truncate or replace a directory
        # entry. An external append can make the pointer invalid, not lose data.
        if os.write(writable, data) != len(data):
            raise OSError(f"Incomplete write repairing empty Git metadata: {name}")
        os.fsync(writable)
        os.fsync(fd)
    finally:
        os.close(writable)


def _repair_initial_gitfile(intent: CheckoutAddIntent, run_git) -> None:
    checkout = Path(intent.checkout)
    fd = os.open(checkout, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if _persistent_inode(fd) != intent.directory_id or not _same_destination(intent):
            raise ValueError(f"Checkout directory was replaced: {checkout}")
        try:
            existing = os.stat(".git", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and (not stat.S_ISREG(existing.st_mode) or existing.st_size):
            return
        if not _empty(checkout, ignore=".git"):
            return
        candidate = _find_gitfile_admin(intent)
        if candidate is None:
            return
        git_dir, admin_id = candidate
        admin_fd = os.open(git_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if intent.start_oid is not None:
                _verify_branch_claim(intent, run_git)
            if (
                _persistent_inode(admin_fd) != admin_id
                or not _same_repository(intent, run_git)
                or not _same_destination(intent)
                or not _check_gitfile_admin(intent, git_dir, admin_fd)
                or os.path.lexists(git_dir / "index")
                or os.path.lexists(git_dir / "index.lock")
                or not _empty(checkout, ignore=".git")
            ):
                raise ValueError(f"Cannot prove initial Git pointer belongs to checkout: {checkout}")
            _require_unlocked_head("HEAD.lock", dir_fd=admin_fd)
            data = b"gitdir: " + os.fsencode(git_dir) + b"\n"
            if existing is not None:
                _append_empty_file(fd, ".git", existing, data)
            else:
                # Keep any temp file from an interrupted no-replace install
                # outside the checkout so it cannot block the next retry.
                parent_fd = os.open(checkout.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    _install_missing_file(fd, ".git", data, temp_fd=parent_fd)
                finally:
                    os.close(parent_fd)
        finally:
            os.close(admin_fd)
    finally:
        os.close(fd)


def _repair_registration(intent: CheckoutAddIntent, run_git) -> None:
    checkout = Path(intent.checkout)
    git_dir, admin_id, pointer_id = _registration(intent, require_common=False)
    proof = CheckoutAddProof(str(git_dir), admin_id, pointer_id, True)
    fd = _open_proven_admin(intent, proof, require_common=False)
    try:
        reason, _ = _read_regular("locked", dir_fd=fd)
        if (
            not _matches_lock_nonce(reason, intent.nonce)
            or os.path.lexists(git_dir / "index")
            or os.path.lexists(git_dir / "index.lock")
            or not _empty(checkout, ignore=".git")
        ):
            # Partial working files or Git's index lock could be user writes.
            # Preserve them rather than reset, clean or remove.
            raise ValueError(f"Cannot safely resume Git checkout with existing files or index: {checkout}")
        _require_unlocked_head("HEAD.lock", dir_fd=fd)
        common = Path(intent.common_dir)
        try:
            common_info = os.stat("commondir", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            common_info = None
        empty_common = (
            common_info is not None and stat.S_ISREG(common_info.st_mode) and common_info.st_size == 0
        )
        needs_common = not empty_common and _missing_admin_file(
            fd, git_dir, "commondir", b"../..\n", path=common,
        )
        if intent.detached_oid is not None:
            oid = _commit_oid(run_git, Path(intent.repo), intent.detached_oid)
            if oid != intent.detached_oid:
                raise ValueError(f"Pinned detached commit is unavailable: {checkout}")
            head = oid.encode("ascii") + b"\n"
        else:
            _commit_oid(run_git, Path(intent.repo), intent.branch_ref)
            head = b"ref: " + os.fsencode(intent.branch_ref) + b"\n"
        needs_head = _missing_admin_file(fd, git_dir, "HEAD", head)
        if needs_common:
            _install_missing_file(fd, "commondir", b"../..\n")
        elif empty_common and common_info is not None:
            _append_empty_file(fd, "commondir", common_info, b"../..\n")
        if needs_head:
            _install_missing_file(fd, "HEAD", head)
    finally:
        os.close(fd)


def _resume_partial_checkout(intent: CheckoutAddIntent, run_git) -> None:
    checkout = Path(intent.checkout)
    if intent.start_oid is not None:
        _verify_branch_claim(intent, run_git)
    _repair_registration(intent, run_git)
    if not _probe_registration(intent, run_git).locked or not _empty(checkout, ignore=".git"):
        raise ValueError(f"Checkout changed during interrupted add: {checkout}")
    _git(run_git, checkout, "read-tree", "-m", "-u", "HEAD", timeout=_WORKTREE_ADD_TIMEOUT)


def _create_or_recover_branch(intent: CheckoutAddIntent, run_git) -> None:
    repo = Path(intent.repo)
    start = intent.start_oid
    if start is None:
        raise ValueError("New branch creation requires a pinned source commit")
    message = f"zerofactory checkout add {intent.nonce}"
    try:
        _git(run_git, repo, "show-ref", "--verify", "--quiet", intent.branch_ref)
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        _git(
            run_git, repo, "update-ref", "--create-reflog", "-m", message,
            "--no-deref", intent.branch_ref, start, "0" * len(start),
        )
    _verify_branch_claim(intent, run_git)


def _uses_reftable(repo: Path, run_git) -> bool:
    try:
        backend = _git_line(
            run_git, repo, "config", "--local", "--get", "extensions.refStorage",
        )
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        return False
    if backend not in (b"files", b"reftable"):
        raise ValueError("Unsupported Git reference backend")
    return backend == b"reftable"


def _sync_path_chain(path: Path, common: Path) -> None:
    if common not in path.parents:
        raise ValueError(f"Git reference file is outside the common directory: {path}")
    _directory(path.parent)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _sync_file(path.name, fd)
        os.fsync(fd)
    finally:
        os.close(fd)
    directory = path.parent
    while directory != common:
        directory = directory.parent
        _sync_directory(directory)


def _verify_branch_claim(intent: CheckoutAddIntent, run_git) -> None:
    repo = Path(intent.repo)
    common = Path(intent.common_dir)
    start = intent.start_oid
    if start is None or not _same_repository(intent, run_git):
        raise ValueError("Cannot verify branch creation without its pinned repository and source")
    _git(run_git, repo, "check-ref-format", intent.branch_ref)
    message = f"zerofactory checkout add {intent.nonce}"
    reflog = _git_line(
        run_git, repo, "reflog", "show", "-1", "--format=%H%x00%gs", intent.branch_ref, "--",
    )
    if reflog != start.encode("ascii") + b"\0" + message.encode() or (
        _commit_oid(run_git, repo, intent.branch_ref) != start
    ):
        raise ValueError(f"Cannot prove Git branch belongs to checkout intent: {intent.branch_ref}")
    # Reflog ownership may be lost if the host loses power before this
    # point. An existing same-OID ref alone is not safe evidence to adopt.
    ref = common / intent.branch_ref
    _sync_path_chain(ref if os.path.lexists(ref) else common / "packed-refs", common)
    _sync_path_chain(common / "logs" / intent.branch_ref, common)


def add_locked_checkout(
    intent: CheckoutAddIntent, ref_args: Sequence[str], *, run_git=subprocess.run,
) -> CheckoutAddProof:
    """Use Git only for the exact still-empty intent or recover an earlier add."""
    if not supports_durable_checkout_add(Path(intent.repo), run_git=run_git):
        raise ValueError("Platform or repository cannot safely finish a durable Git checkout add")
    proof = load_checkout_add(intent, run_git=run_git)
    if proof is not None:
        return proof
    checkout = Path(intent.checkout)
    if not _same_repository(intent, run_git) or not _same_destination(intent):
        raise ValueError(f"Checkout does not match the add intent: {checkout}")
    branch = intent.branch_ref.removeprefix("refs/heads/")
    if intent.detached_oid is not None:
        if list(ref_args) != ["--detach", intent.detached_oid]:
            raise ValueError("Git add arguments do not match the pinned detached commit")
        options, source = ["--detach"], intent.detached_oid
    elif intent.start_oid is None and list(ref_args) == [branch]:
        options, source = [], branch
    elif intent.start_oid is not None and list(ref_args) == ["-b", branch, intent.start_oid]:
        options, source = [], branch
    else:
        raise ValueError(f"Git add arguments do not match branch {intent.branch_ref}")
    _repair_initial_gitfile(intent, run_git)
    if not _empty(checkout):
        _resume_partial_checkout(intent, run_git)
    else:
        if intent.start_oid is not None:
            _create_or_recover_branch(intent, run_git)
        if not _same_common_directory(intent) or not _same_destination(intent) or not _empty(checkout):
            raise ValueError(f"Checkout changed before Git add: {checkout}")
        _git(
            run_git, Path(intent.repo), "worktree", "add", "--lock", "--reason", intent.nonce,
            *options, "--", str(checkout), source, timeout=_WORKTREE_ADD_TIMEOUT,
        )
    proof = load_checkout_add(intent, run_git=run_git)
    if proof is None or not proof.locked:
        raise ValueError(f"No exact locked Git add proof for {checkout}")
    return proof


def _sync_directory(directory: Path) -> None:
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _sync_file(
    name: str, directory_fd: int, *, expected_id: str | None = None, persistent_id: bool = False,
) -> None:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Cannot sync non-regular Git file: {name}")
        identity = (
            f"{_persistent_inode(fd, info)}:{info.st_ctime_ns}" if persistent_id else _file_id(info)
        )
        if expected_id is not None and identity != expected_id:
            raise ValueError(f"Cannot sync changed Git file: {name}")
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_checkout_registration(intent: CheckoutAddIntent, proof: CheckoutAddProof) -> None:
    """Sync registration metadata, not arbitrary tracked working-tree contents."""
    git_dir = Path(proof.git_dir)
    admin_fd = _open_proven_admin(intent, proof)
    try:
        reason, lock_id = _read_regular("locked", dir_fd=admin_fd)
        if not _matches_lock_nonce(reason, intent.nonce):
            raise ValueError(f"Git registration has a different lock: {git_dir}")
        _require_unlocked_head("HEAD.lock", dir_fd=admin_fd)
        _sync_file("locked", admin_fd, expected_id=lock_id)
        for name in ("HEAD", "index", "gitdir", "commondir"):
            _sync_file(name, admin_fd)
        os.fsync(admin_fd)
    finally:
        os.close(admin_fd)
    _sync_directory(git_dir.parent)
    _sync_directory(Path(intent.common_dir))
    checkout_fd = os.open(intent.checkout, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if _persistent_inode(checkout_fd) != intent.directory_id or not _same_destination(intent):
            raise ValueError(f"Checkout directory was replaced: {intent.checkout}")
        _sync_file(".git", checkout_fd, expected_id=proof.git_file_id, persistent_id=True)
        os.fsync(checkout_fd)
    finally:
        os.close(checkout_fd)


def _open_proven_admin(
    intent: CheckoutAddIntent, proof: CheckoutAddProof, *, require_common: bool = True,
) -> int:
    git_dir = Path(proof.git_dir)
    fd = os.open(git_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if (
            _persistent_inode(fd) != proof.git_dir_id
            or not _same_destination(intent)
            or not _same_common_directory(intent)
            or _registration(intent, require_common=require_common)
            != (git_dir, proof.git_dir_id, proof.git_file_id)
        ):
            raise ValueError(f"Git registration was replaced: {git_dir}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _matches_lock_nonce(reason: bytes, nonce: str) -> bool:
    token = nonce.encode()
    return reason in (token, token + b"\n", token + b"\r\n")


def _receipt_matches(intent: CheckoutAddIntent, proof: CheckoutAddProof, fd: int) -> bool:
    receipt, _ = _read_regular(_RECEIPT_FILE, dir_fd=fd)
    return receipt == _receipt(intent, proof)


def _sync_finished_checkout_add(intent: CheckoutAddIntent, proof: CheckoutAddProof) -> bool:
    fd = _open_proven_admin(intent, proof)
    try:
        if not _receipt_matches(intent, proof, fd):
            return False
        info = os.stat("index", dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return False
        try:
            os.stat("locked", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            # Replaying after unlink but before its fsync must make it durable.
            os.fsync(fd)
            return True
        return False
    finally:
        os.close(fd)


def _write_receipt(intent: CheckoutAddIntent, proof: CheckoutAddProof) -> None:
    fd = _open_proven_admin(intent, proof)
    temp = f".{_RECEIPT_FILE}.{uuid4().hex}"
    try:
        reason, _ = _read_regular("locked", dir_fd=fd)
        if not _matches_lock_nonce(reason, intent.nonce):
            raise ValueError(f"Git registration has a different lock: {proof.git_dir}")
        writable = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        try:
            with os.fdopen(writable, "wb") as file:
                file.write(_receipt(intent, proof))
                file.flush()
                os.fsync(file.fileno())
            os.rename(temp, _RECEIPT_FILE, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            os.unlink(temp, dir_fd=fd)
            raise
        os.fsync(fd)
    finally:
        os.close(fd)


def _unlink_checkout_lock(intent: CheckoutAddIntent, proof: CheckoutAddProof) -> None:
    fd = _open_proven_admin(intent, proof)
    try:
        if not _receipt_matches(intent, proof, fd):
            raise ValueError(f"Missing exact Git checkout receipt: {proof.git_dir}")
        reason, lock_id = _read_regular("locked", dir_fd=fd)
        if (
            not _matches_lock_nonce(reason, intent.nonce)
            or _file_id(os.stat("locked", dir_fd=fd, follow_symlinks=False)) != lock_id
        ):
            raise ValueError(f"Git registration has a different lock: {proof.git_dir}")
        # This pins the exact admin directory. POSIX does not have conditional
        # unlink, so a process outside the caller's fence can still replace
        # this directory entry between the last stat and unlink.
        os.unlink("locked", dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def finish_checkout_add(intent: CheckoutAddIntent, proof: CheckoutAddProof, *, run_git=subprocess.run) -> bool:
    """After publication, durably preserve proof before dropping only our lock."""
    current = load_checkout_add(intent, run_git=run_git)
    if current is None or current != proof:
        return False
    if not current.locked:
        return True
    try:
        _write_receipt(intent, current)
        current = load_checkout_add(intent, run_git=run_git)
        if current is None or current != proof or not current.locked:
            return False
        _unlink_checkout_lock(intent, current)
    except _PROBE_ERRORS:
        return False
    current = load_checkout_add(intent, run_git=run_git)
    return current is not None and current == proof and not current.locked
