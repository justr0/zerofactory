"""Unauthenticated lookup of an exact public GitHub branch ref."""

import json
import re
import ssl
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

_GITHUB_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)/([A-Za-z0-9_.-]+)"
)
_REF_FORBIDDEN = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")
_SHA = re.compile(r"[0-9a-f]{40}")
_TIMEOUT = 5
_MAX_RESPONSE = 16 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_opener():
    # Use the system trust roots without opting into SSLKEYLOGFILE writes.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    return build_opener(ProxyHandler({}), _NoRedirect(), HTTPSHandler(context=context))


_OPENER = _build_opener()


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def target_head(
    git_url: str, target_branch: str, *, timeout: float = _TIMEOUT
) -> str | None:
    """Return the public branch's commit SHA, or None if not supported or available."""
    match = _GITHUB_URL.fullmatch(git_url)
    if not match:
        return None
    owner, repo = match.groups()
    repo = repo.removesuffix(".git")
    if repo in {"", ".", ".."}:
        return None
    if (
        _REF_FORBIDDEN.search(target_branch)
        or ".." in target_branch
        or "@{" in target_branch
        or target_branch.endswith(".")
        or any(
            not part or part.startswith(".") or part.endswith(".lock")
            for part in target_branch.split("/")
        )
    ):
        return None

    ref = f"heads/{target_branch}"
    try:
        request = Request(
            f"https://api.github.com/repos/{owner}/{repo}/git/ref/{quote(ref, safe='/')}",
            headers={"Accept": "application/vnd.github+json"},
            method="GET",
        )
        with _OPENER.open(request, timeout=min(_TIMEOUT, timeout)) as response:
            body = response.read(_MAX_RESPONSE + 1)
        if len(body) > _MAX_RESPONSE:
            return None
        payload = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except HTTPError as exc:
        exc.close()
        return None
    except (OSError, HTTPException, ValueError, RecursionError):
        return None

    if not isinstance(payload, dict) or payload.get("ref") != f"refs/{ref}":
        return None
    obj = payload.get("object")
    if not isinstance(obj, dict) or obj.get("type") != "commit":
        return None
    sha = obj.get("sha")
    return sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None
