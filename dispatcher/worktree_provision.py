"""Recoverable provisioning of a caller-owned primary Git checkout.

Callers hold a cooperating-operation fence across preparation, publication,
and finish. Git add still opens canonical pathnames; a non-cooperating process
can race its opens. The post-add proof never adopts a renamed-in directory.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import subprocess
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
    and {os.open, os.stat, os.rename, os.unlink} <= os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
    and (hasattr(os.stat_result, "st_birthtime_ns") or hasattr(os, "setxattr"))
)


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


@dataclass(frozen=True)
class CheckoutAddProof:
    git_dir: str
    git_dir_id: str
    git_file_id: str
    locked: bool = field(compare=False)


def supports_durable_checkout_add() -> bool:
    """Whether this platform can safely attempt durable checkout provisioning."""
    return _SUPPORTS_DURABLE_CHECKOUT


def _git(run_git, cwd: Path, *args: str, timeout: int = _PROBE_TIMEOUT) -> str:
    env = git_subprocess_env()
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    return run_git(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True,
        check=True, timeout=timeout,
    ).stdout


def _canonical(path: Path) -> Path:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError(f"Not a canonical path: {path}")
    return path


def _inode(info: os.stat_result) -> str:
    if info.st_ino <= 0:
        raise ValueError("Filesystem cannot identify the checkout inode")
    return f"{info.st_dev}:{info.st_ino}"


def _directory(path: Path) -> os.stat_result:
    info = _canonical(path).lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Not a directory: {path}")
    return info


def _file_id(info: os.stat_result) -> str:
    return f"{_inode(info)}:{info.st_ctime_ns}"


def _read_regular(path: Path | str, *, dir_fd: int | None = None) -> tuple[bytes, str]:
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
    return data, _file_id(current)


def _linked_path(base: Path, raw: bytes) -> Path:
    value = raw.rstrip(b"\r\n")
    if not value or b"\0" in value:
        raise ValueError("Invalid linked checkout path")
    target = base / os.fsdecode(value)
    canonical = Path(os.path.abspath(target))
    if target.resolve(strict=True) != canonical:
        raise ValueError(f"Symlink in linked checkout registration: {target}")
    return canonical


def _common_dir(repo: Path, run_git) -> Path:
    _directory(repo)
    output = _git(run_git, repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return _canonical(Path(output.removesuffix("\n")))


def _directory_witness(
    path: Path, info: os.stat_result, attribute: str, *, initialize: str | None = None,
    shared: bool = False,
) -> str:
    birthtime = getattr(info, "st_birthtime_ns", 0)
    if birthtime > 0:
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


def _empty(path: Path) -> bool:
    with os.scandir(path) as entries:
        return next(entries, None) is None


def prepare_checkout_add(
    repo: Path, checkout: Path, branch_ref: str, nonce: str, *, require_absent: bool = False,
    detached_oid: str | None = None,
) -> CheckoutAddIntent:
    """Pin an absent or empty validated destination before starting Git."""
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
    common = _common_dir(repo, subprocess.run)
    common_info = _directory(common)
    common_witness = _directory_witness(
        common, common_info, _COMMON_WITNESS_XATTR, initialize=uuid4().hex, shared=True,
    )
    _directory(checkout.parent)
    checkout.mkdir(exist_ok=not require_absent)
    info = _directory(checkout)
    if not _empty(checkout):
        raise ValueError(f"Checkout directory is not empty: {checkout}")
    intent = CheckoutAddIntent(
        str(repo), str(checkout), branch_ref, nonce, _inode(info),
        _directory_witness(checkout, info, _WITNESS_XATTR, initialize=nonce),
        str(common), _inode(common_info), common_witness, detached_oid,
    )
    if not _same_common_directory(intent) or not _same_destination(intent) or not _empty(checkout):
        raise ValueError(f"Checkout directory changed during preparation: {checkout}")
    _sync_directory(checkout.parent)
    return intent


def _same_destination(intent: CheckoutAddIntent) -> bool:
    checkout = Path(intent.checkout)
    info = _directory(checkout)
    return (
        _inode(info) == intent.directory_id
        and _directory_witness(checkout, info, _WITNESS_XATTR) == intent.directory_witness
    )


def _same_common_directory(intent: CheckoutAddIntent) -> bool:
    common = Path(intent.common_dir)
    info = _directory(common)
    return (
        _inode(info) == intent.common_dir_id
        and _directory_witness(common, info, _COMMON_WITNESS_XATTR) == intent.common_dir_witness
    )


def _same_repository(intent: CheckoutAddIntent, run_git) -> bool:
    common = _common_dir(Path(intent.repo), run_git)
    return str(common) == intent.common_dir and _same_common_directory(intent)


def _receipt(intent: CheckoutAddIntent, proof: CheckoutAddProof) -> bytes:
    identity = asdict(proof)
    del identity["locked"]
    return json.dumps({"intent": asdict(intent), "proof": identity}, sort_keys=True).encode()


def _registration(intent: CheckoutAddIntent) -> tuple[Path, str, str]:
    checkout = Path(intent.checkout)
    common = Path(intent.common_dir)
    git_file = checkout / ".git"
    pointer, pointer_id = _read_regular(git_file)
    if not pointer.startswith(b"gitdir: "):
        raise ValueError(f"Expected a linked checkout gitfile: {git_file}")
    git_dir = _linked_path(checkout, pointer[8:])
    if git_dir.parent != common / "worktrees":
        raise ValueError(f"Unexpected linked checkout registration: {checkout}")
    admin_id = _inode(_directory(git_dir))
    backlink, _ = _read_regular(git_dir / "gitdir")
    commondir, _ = _read_regular(git_dir / "commondir")
    if _linked_path(git_dir, backlink) != git_file or _linked_path(git_dir, commondir) != common:
        raise ValueError(f"Git registration does not point back to checkout: {checkout}")
    # Git writes the nonce and HEAD before checkout. Without the finalized
    # index, an interrupted add has not finished materializing the tree.
    if not stat.S_ISREG((git_dir / "index").lstat().st_mode):
        raise ValueError(f"Git registration has no finalized index: {checkout}")
    return git_dir, admin_id, pointer_id


def _same_checkout_ref(intent: CheckoutAddIntent, checkout: Path, run_git) -> bool:
    if intent.detached_oid is None:
        return _git(run_git, checkout, "symbolic-ref", "HEAD").removesuffix("\n") == intent.branch_ref
    try:
        _git(run_git, checkout, "symbolic-ref", "-q", "HEAD")
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:  # Only Git's explicit "not a symbolic ref" is evidence.
            return False
        oid = _git(run_git, checkout, "rev-parse", "--verify", "HEAD^{commit}").removesuffix("\n")
        return oid == intent.detached_oid
    return False


def load_checkout_add(intent: CheckoutAddIntent, *, run_git=subprocess.run) -> CheckoutAddProof | None:
    """Verify the same pre-Git directory and the exact nonce-bearing registration."""
    if not supports_durable_checkout_add():
        return None
    checkout = Path(intent.checkout)
    try:
        if not _same_destination(intent):
            return None
        git_dir, admin_id, pointer_id = _registration(intent)
        if not _same_repository(intent, run_git):
            return None
        directory, common, top = _git(
            run_git, checkout, "rev-parse", "--path-format=absolute", "--git-dir",
            "--git-common-dir", "--show-toplevel",
        ).splitlines()
        if Path(directory) != git_dir or Path(common) != Path(intent.common_dir) or Path(top) != checkout:
            return None
        if not _same_checkout_ref(intent, checkout, run_git):
            return None
        if (
            not _same_destination(intent)
            or not _same_common_directory(intent)
            or _registration(intent) != (git_dir, admin_id, pointer_id)
        ):
            return None
        try:
            reason, _ = _read_regular(git_dir / "locked")
        except FileNotFoundError:
            proof = CheckoutAddProof(str(git_dir), admin_id, pointer_id, False)
            return proof if _sync_finished_checkout_add(intent, proof) else None
        if _matches_lock_nonce(reason, intent.nonce):
            return CheckoutAddProof(str(git_dir), admin_id, pointer_id, True)
    except _PROBE_ERRORS:
        pass
    return None


def add_locked_checkout(
    intent: CheckoutAddIntent, ref_args: Sequence[str], *, run_git=subprocess.run,
) -> CheckoutAddProof:
    """Use Git only for the exact still-empty intent or recover an earlier add."""
    if not supports_durable_checkout_add():
        raise ValueError("Platform cannot safely finish a durable Git checkout add")
    proof = load_checkout_add(intent, run_git=run_git)
    if proof is not None:
        return proof
    checkout = Path(intent.checkout)
    if not _same_repository(intent, run_git) or not _same_destination(intent) or not _empty(checkout):
        raise ValueError(f"Checkout does not match the empty add intent: {checkout}")
    branch = intent.branch_ref.removeprefix("refs/heads/")
    if intent.detached_oid is not None:
        if list(ref_args) != ["--detach", intent.detached_oid]:
            raise ValueError("Git add arguments do not match the pinned detached commit")
        options, source = ["--detach"], intent.detached_oid
    elif list(ref_args) == [branch]:
        options, source = [], branch
    elif len(ref_args) == 3 and list(ref_args[:2]) == ["-b", branch]:
        options, source = ["-b", branch], ref_args[2]
    else:
        raise ValueError(f"Git add arguments do not match branch {intent.branch_ref}")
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


def _open_proven_admin(intent: CheckoutAddIntent, proof: CheckoutAddProof) -> int:
    git_dir = Path(proof.git_dir)
    fd = os.open(git_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if (
            _inode(os.fstat(fd)) != proof.git_dir_id
            or not _same_destination(intent)
            or not _same_common_directory(intent)
            or _registration(intent) != (git_dir, proof.git_dir_id, proof.git_file_id)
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
