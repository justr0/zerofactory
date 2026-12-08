"""Terminal branch deletion requires current GitHub head-ref evidence and a pinned push."""

import json
import subprocess
from unittest.mock import Mock, patch

import pytest

from dispatcher.scheduler import _delete_terminal_pr_branch, _terminal_branch_lease


_PR = "https://github.com/org/repo/pull/1"
_REMOTE = "https://github.com/org/repo.git"
_HEAD = "a" * 40
_REF = "refs/heads/task/zf-task"
_REPO_ID = "R_original"
_LEASE = {"remote": _REMOTE, "head": _HEAD, "repo_id": _REPO_ID}


def _github_response(*, open_count=0, has_next=False, oid=_HEAD, repo="Org/Repo", repo_id=_REPO_ID):
    return {
        "data": {
            "repository": {
                "id": repo_id,
                "nameWithOwner": repo,
                "ref": {
                    "name": "task/zf-task",
                    "prefix": "refs/heads/",
                    "target": {"oid": oid},
                    "associatedPullRequests": {
                        "totalCount": open_count,
                        "pageInfo": {"hasNextPage": has_next},
                    },
                },
            },
        },
    }


@pytest.fixture
def cleanup(tmp_path):
    def invoke(api_response, push_urls="", *, api_exit=0, push_result=0, lease=None, pr_url=_PR):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            assert kwargs["cwd"] == tmp_path
            if cmd == ["git", "remote", "get-url", "--push", "--all", "origin"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=push_urls)
            assert cmd[:5] == ["gh", "api", "graphql", "--hostname", "github.com"]
            if isinstance(api_response, Exception):
                raise api_response
            stdout = api_response if isinstance(api_response, str) else json.dumps(api_response)
            return subprocess.CompletedProcess(cmd, api_exit, stdout=stdout)

        if isinstance(push_result, Exception):
            push = Mock(side_effect=push_result)
        else:
            push = Mock(return_value=subprocess.CompletedProcess([], push_result))
        with (
            patch("dispatcher.scheduler.subprocess.run", side_effect=run),
            patch("dispatcher.worktree._run_fenced_checkout_git", push),
        ):
            retired = _delete_terminal_pr_branch(
                "zf-task", pr_url, _LEASE if lease is None else lease,
                tmp_path, 101,
            )
        return retired, calls, push

    return invoke


@pytest.mark.parametrize(
    "suffix",
    [
        "", "/", "/files", "/commits", "/checks/", "?diff=split", "#issuecomment-9",
        "/files?diff=split#diff-abcd", f"/files/{_HEAD}?diff=split#diff-abcd",
        f"/commits/{_HEAD}", "/changes", f"/changes/{_HEAD}",
        f"/files/{_HEAD}..HEAD", f"/changes/{_HEAD}..{'b' * 40}",
    ],
)
def test_stored_pr_links_preserve_exact_lease_identity(suffix):
    stored_url = f"https://GitHub.com/Org/Repo/pull/1{suffix}"
    pr_data = {
        "url": _PR, "isCrossRepository": False, "headRefName": "task/zf-task", "headRefOid": _HEAD,
        "headRepository": {"id": _REPO_ID},
    }
    assert _terminal_branch_lease("zf-task", stored_url, pr_data) == _LEASE
    assert _terminal_branch_lease("zf-task", stored_url, {**pr_data, "url": f"{_PR}0"}) is None


@pytest.mark.parametrize("head_repo", [None, {}, {"id": ""}, {"id": 123}])
def test_unidentifiable_head_repository_never_grants_a_lease(head_repo):
    assert _terminal_branch_lease("zf-task", _PR, {
        "url": _PR, "isCrossRepository": False, "headRefName": "task/zf-task", "headRefOid": _HEAD,
        "headRepository": head_repo,
    }) is None


@pytest.mark.parametrize(
    "pr_url",
    [
        "http://github.com/org/repo/pull/1",
        "https://github.com.evil.example/org/repo/pull/1",
        "https://gıthub.com/org/repo/pull/1",
        "https://gİthub.com/org/repo/pull/1",
        "https://github.com@evil.example/org/repo/pull/1",
        "https://user:secret@github.com/org/repo/pull/1",
        "https://github.com:443/org/repo/pull/1",
        "https://github.com/org/../pull/1",
        "https://github.com/org/repo/issues/1",
        "https://github.com/org/repo/pull/0",
        "https://github.com/org/repo/pull/1evil",
        "https://github.com/org/repo/pull/1/files/extra",
        f"https://github.com/org/repo/pull/1/checks/{_HEAD}",
        f"https://github.com/org/repo/pull/1/files/{_HEAD}/extra",
        "https://github.com/org/repo/pull/1/%66iles",
        "https://github.com/org/repo/pull/1//files",
        "https://github.com/org/repo/pull/1?diff=split\n",
    ],
)
def test_invalid_stored_pr_links_never_query_or_push(cleanup, pr_url):
    retired, calls, push = cleanup(_github_response(), pr_url=pr_url)
    assert retired is True
    assert not calls
    push.assert_not_called()


def test_open_replacement_pr_at_same_sha_preserves_head(cleanup):
    retired, calls, push = cleanup(_github_response(open_count=1))
    assert retired is True
    args = calls[-1]
    query = next(arg for arg in args if arg.startswith("query="))
    # No base filters: GitHub matches the exact source ref even for a PR into a fork.
    assert "followRenames: false" in query
    assert "\n            id\n" in query
    assert "ref(qualifiedName: $ref)" in query
    assert "associatedPullRequests(first: 1, states: [OPEN])" in query
    assert "baseRefName" not in query
    assert {"owner=org", "repo=repo", f"ref={_REF}"} <= set(args)
    push.assert_not_called()


def test_reused_slug_with_same_unused_head_retires_without_pushing(cleanup):
    retired, calls, push = cleanup(_github_response(repo_id="R_replacement"))
    assert retired is True
    assert calls[-1][:3] == ["gh", "api", "graphql"]
    push.assert_not_called()


@pytest.mark.parametrize("repo_id", [None, "", "  ", 123])
def test_legacy_lease_without_original_repository_id_never_queries_or_pushes(cleanup, repo_id):
    lease = {"remote": _REMOTE, "head": _HEAD}
    if repo_id is not None:
        lease["repo_id"] = repo_id
    retired, calls, push = cleanup(_github_response(), lease=lease)
    assert retired is True
    assert calls == []
    push.assert_not_called()


@pytest.mark.parametrize(
    ("api_response", "api_exit"),
    [
        (_github_response(), 1),
        (_github_response(has_next=True), 0),
        (_github_response(has_next=None), 0),
        (_github_response(open_count=False), 0),
        (_github_response(oid="invalid"), 0),
        (_github_response(repo_id=None), 0),
        (_github_response(repo_id=123), 0),
        ({**_github_response(), "errors": [{"message": "partial response"}]}, 0),
        ({"data": {"repository": {"nameWithOwner": "org/repo"}}}, 0),
        ({"data": {"repository": None}}, 0),
        (_github_response(repo="org/other"), 0),
        ({}, 0),
        ("not json", 0),
        (subprocess.TimeoutExpired("gh", 10), 0),
    ],
)
def test_incomplete_evidence_defers_without_pushing(cleanup, api_response, api_exit):
    retired, _, push = cleanup(api_response, api_exit=api_exit)
    assert retired is False
    push.assert_not_called()


@pytest.mark.parametrize(
    "api_response",
    [
        _github_response(oid="b" * 40),
        {"data": {"repository": {"id": _REPO_ID, "nameWithOwner": "org/repo", "ref": None}}},
    ],
)
def test_stale_or_absent_head_retires_without_pushing(cleanup, api_response):
    retired, _, push = cleanup(api_response)
    assert retired is True
    push.assert_not_called()


@pytest.mark.parametrize(
    ("push_urls", "expected"),
    [
        ("git@github.com:Org/Repo.git\n", "git@github.com:Org/Repo.git"),
        ("ssh://git@github.com/org/repo\n", "ssh://git@github.com/org/repo"),
        ("ssh://git@ssh.github.com:443/org/repo.git\n", "ssh://git@ssh.github.com:443/org/repo.git"),
        ("git@github.com:org/wrong.git\ngit@github.com:org/repo.git\n", "git@github.com:org/repo.git"),
        ("git@github.com:org/repo.git\ngit@github.com:org/wrong.git\n", "git@github.com:org/repo.git"),
        ("git@github-alias:org/repo.git\n", _REMOTE),
        ("git@github.com:wrong/repo.git\n", _REMOTE),
        ("https://github.com.example/org/repo.git\n", _REMOTE),
        ("https://github.com@unrelated.example/org/repo.git\n", _REMOTE),
        ("", _REMOTE),
    ],
)
def test_unused_head_pushes_one_verified_endpoint_with_exact_lease(cleanup, push_urls, expected):
    retired, _, push = cleanup(_github_response(), push_urls)
    assert retired is True
    push.assert_called_once()
    fd, cmd = push.call_args.args
    target = cmd[-2]
    assert fd == 101
    assert target.startswith("zf-terminal-")
    assert cmd == [
        "git", "-c", f"url.{expected}.insteadOf={target}",
        "-c", f"url.{expected}.pushInsteadOf={target}",
        "-c", "http.followRedirects=false",
        "push", "--no-follow-tags", "--no-recurse-submodules",
        f"--force-with-lease={_REF}:{_HEAD}", target, f":{_REF}",
    ]


@pytest.mark.parametrize(
    "push_result", [1, OSError("network unreachable"), subprocess.TimeoutExpired("git", 30)],
)
def test_failed_push_defers_with_only_the_original_lease(cleanup, push_result):
    lease = dict(_LEASE)
    retired, _, push = cleanup(_github_response(), lease=lease, push_result=push_result)
    assert retired is False
    push.assert_called_once()
    assert f"--force-with-lease={_REF}:{_HEAD}" in push.call_args.args[1]
    assert lease == _LEASE

    retired, _, push = cleanup(_github_response(oid="b" * 40), lease=lease)
    assert retired is True
    push.assert_not_called()


def test_mismatched_lease_never_queries_or_pushes(cleanup):
    retired, calls, push = cleanup(
        _github_response(), lease=dict(_LEASE, remote="https://github.com/other/repo.git"),
    )
    assert retired is True
    assert calls == []
    push.assert_not_called()
