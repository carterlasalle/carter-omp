"""HMAC + endpoint coverage for the github-proxy FastAPI app."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from carter_omp.config import Settings
from carter_omp.github_client import GitHubClient
from carter_omp.proxy.server import create_proxy_app
from carter_omp.proxy_hmac import HEADER_RUN_TOKEN, HEADER_SIGNATURE, HEADER_TIMESTAMP, sign
from carter_omp.run_token import mint_run_token
from carter_omp.sandbox import workspace_key

_HMAC = "test-hmac-key-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
_TOKEN = "ghp_test_token_value"


# ---------- shared fixtures ----------


def _build_settings(tmp_path: Path) -> Settings:
    """Construct a Settings object for the proxy side without going through
    the orchestrator-mode mutual-exclusion validator (the proxy reads token +
    hmac key directly; the validator is geared at orchestrator deployments)."""
    cfg = Settings.model_construct(
        github_token=SecretStr(_TOKEN),
        github_webhook_secret=SecretStr("webhook-secret"),
        bot_login="carter_omp-bot",
        git_author_email="carter_omp-bot@example.invalid",
        repo_allowlist_raw="octo/widget",
        github_proxy_url=None,
        github_proxy_hmac_key=SecretStr(_HMAC),
        github_proxy_bind_host="0.0.0.0",
        github_proxy_bind_port=8081,
        workspace_root=tmp_path / "workspaces",
        sqlite_path=tmp_path / "carter-omp.sqlite",
        log_dir=tmp_path / "logs",
    )
    cfg.ensure_paths()
    return cfg


@pytest.fixture
def proxy_settings(tmp_path: Path) -> Settings:
    return _build_settings(tmp_path)


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ
        | {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )


@pytest.fixture
def upstream_repo(tmp_path: Path) -> Path:
    """Bare local repo with one commit on `main`."""
    repo = tmp_path / "upstream.git"
    repo.mkdir()
    _git(["init", "--initial-branch=main", "--bare", str(repo)], tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(["init", "--initial-branch=main", str(seed)], tmp_path)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["-C", str(seed), "add", "."], tmp_path)
    _git(["-C", str(seed), "commit", "-m", "init"], tmp_path)
    _git(["-C", str(seed), "remote", "add", "origin", str(repo)], tmp_path)
    _git(["-C", str(seed), "push", "origin", "main"], tmp_path)
    return repo


def _stage_workspace(cfg: Settings, upstream: Path, repo: str, number: int, branch: str) -> tuple[Path, str]:
    """Pre-stage a workspace clone with one new commit on `branch`."""
    ws_dir = Path(cfg.workspace_root) / workspace_key(repo, number)
    ws_dir.mkdir(parents=True, exist_ok=True)
    repo_dir = ws_dir / "repo"
    _git(["clone", str(upstream), str(repo_dir)], ws_dir)
    _git(["-C", str(repo_dir), "config", "user.email", "t@t"], ws_dir)
    _git(["-C", str(repo_dir), "config", "user.name", "t"], ws_dir)
    _git(["-C", str(repo_dir), "checkout", "-b", branch], ws_dir)
    (repo_dir / "x.txt").write_text("x", encoding="utf-8")
    _git(["-C", str(repo_dir), "add", "."], ws_dir)
    _git(["-C", str(repo_dir), "commit", "-m", "x"], ws_dir)
    proc = _git(["-C", str(repo_dir), "rev-parse", "HEAD"], ws_dir)
    return repo_dir, proc.stdout.strip()


def _stage_pool(cfg: Settings, upstream: Path, repo: str = "octo/widget") -> Path:
    """Pre-stage the shared pool clone that the fetch endpoints operate on."""
    pool_dir = Path(cfg.workspace_root) / "_pool" / repo.replace("/", "__")
    pool_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(["clone", "--filter=blob:none", str(upstream), str(pool_dir)], Path(cfg.workspace_root))
    return pool_dir


def _missing_object_oids(repo: Path, rev: str) -> list[str]:
    proc = _git(["rev-list", "--objects", "--missing=print", "--no-object-names", "-n1", rev], repo)
    return [line[1:] for line in proc.stdout.splitlines() if line.startswith("?")]


def _stage_pool_with_missing_tip_trees(cfg: Settings, upstream: Path) -> tuple[Path, str]:
    """Stage a pool with an ``origin/main`` tip fetched ``--filter=tree:0``."""
    _git(["-C", str(upstream), "config", "uploadpack.allowFilter", "true"], upstream.parent)
    _git(["-C", str(upstream), "config", "uploadpack.allowAnySHA1InWant", "true"], upstream.parent)
    pool = _stage_pool(cfg, upstream)
    contrib = upstream.parent / "contrib"
    _git(["clone", f"file://{upstream}", str(contrib)], upstream.parent)
    (contrib / "pkg" / "deep").mkdir(parents=True)
    (contrib / "pkg" / "deep" / "leaf.txt").write_text("leaf\n", encoding="utf-8")
    _git(["-C", str(contrib), "add", "."], upstream.parent)
    _git(["-C", str(contrib), "commit", "-m", "nested tip"], upstream.parent)
    tip = _git(["-C", str(contrib), "rev-parse", "HEAD"], upstream.parent).stdout.strip()
    _git(["-C", str(contrib), "push", "origin", "main"], upstream.parent)
    _git(
        [
            "-C",
            str(pool),
            "fetch",
            "--no-tags",
            "--filter=tree:0",
            f"file://{upstream}",
            f"{tip}:refs/remotes/origin/main",
        ],
        upstream.parent,
    )
    return pool, tip


def _bare_has_branch(bare: Path, branch: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(bare), "branch", "--list", branch],
        capture_output=True,
        text=True,
        check=False,
    )
    return bool(proc.stdout.strip())


# ---------- HMAC + signed request helpers ----------


def _signed(
    method: str,
    path: str,
    body: bytes = b"",
    *,
    params: Mapping[str, str | int | float | bool | None] | None = None,
    ts: str | None = None,
    key: bytes | None = None,
    run_token: str | None = None,
) -> dict[str, str]:
    """Build signed headers.

    When `params` is supplied, the canonical signing target becomes
    `path?<query>` (matching the verifier's request-target reconstruction),
    so signed requests with query strings stay verifiable AND mutating any
    query parameter post-sign produces a 401.
    """
    if params:
        url = httpx.URL(path, params=params)
        query = url.query.decode("ascii") if url.query else ""
        target = f"{path}?{query}" if query else path
    else:
        target = path
    timestamp, sig = sign(method=method, path=target, body=body, key=key or _HMAC.encode(), timestamp=ts)
    headers = {HEADER_TIMESTAMP: timestamp, HEADER_SIGNATURE: sig}
    if run_token is not None:
        headers[HEADER_RUN_TOKEN] = run_token
    return headers


def _build_app(cfg: Settings, gh_handler: Callable[[httpx.Request], httpx.Response] | None = None):
    app = create_proxy_app(cfg)
    transport = httpx.MockTransport(gh_handler) if gh_handler is not None else None
    app.state.github = GitHubClient(_TOKEN, transport=transport)
    app.state.settings = cfg
    return app


def _run_token(
    *,
    repo: str = "octo/widget",
    repo_id: int = 1,
    issue: int | None = 1,
    pull_request: int | None = None,
    branch: str | None = None,
    capabilities: set[str] | frozenset[str] | None = None,
    linked_repos: tuple[str, ...] = (),
    key: bytes | None = None,
    expired: bool = False,
    tamper: bool = False,
) -> str:
    import time as _time

    token = mint_run_token(
        key=key or _HMAC.encode(),
        run_id="run-test",
        repo_id=repo_id,
        repo=repo,
        issue=issue,
        pull_request=pull_request,
        branch=branch,
        capabilities=capabilities or {"comment", "label", "push_branch", "open_pr", "request_review", "review_pr"},
        linked_repos=linked_repos,
        now=(_time.time() - 3600) if expired else None,
    )
    if tamper:
        body, sig = token.rsplit(".", 1)
        token = body + "." + ("0" * len(sig))
    return token


async def _async_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://proxy.test",
    )


def test_read_remote_urls_uses_safe_directory_and_slot_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from carter_omp.proxy import server as proxy_server

    captured: dict[str, object] = {}
    repo_dir = tmp_path / "repo"
    monkeypatch.setenv("GITHUB_TOKEN", "parent-token")
    monkeypatch.setenv("CARTER_OMP_GIT_HTTP_AUTH", "parent-auth")

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "https://github.com/octo/widget.git\n", "")

    monkeypatch.setattr("carter_omp.proxy.server.subprocess.run", fake_run)
    monkeypatch.setattr(
        "carter_omp.proxy.server._slot_subprocess_kwargs",
        lambda uid: {"user": uid, "group": uid, "extra_groups": [2000], "umask": 0o002},
    )

    result = proxy_server._read_remote_urls(repo_dir, slot_uid=2001)
    assert "https://github.com/octo/widget.git" in result

    env = captured["env"]
    assert isinstance(env, dict)
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "safe.directory"
    assert env["GIT_CONFIG_VALUE_0"] == str(repo_dir)
    assert "GITHUB_TOKEN" not in env
    assert "CARTER_OMP_GIT_HTTP_AUTH" not in env
    assert captured["user"] == 2001
    assert captured["group"] == 2001
    assert captured["extra_groups"] == [2000]
    assert captured["umask"] == 0o002


# ============================================================================
# HMAC behavior
# ============================================================================


async def test_hmac_accept_post_comment_round_trip(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(
            201,
            json={
                "id": 42,
                "user": {"login": "carter_omp-bot"},
                "body": "hello",
                "created_at": "2026-01-01T00:00:00Z",
            },
        )

    app = _build_app(proxy_settings, gh)
    body = b'{"repo":"octo/widget","number":1,"body":"hello"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/post_comment",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/post_comment", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "id": 42,
        "author": "carter_omp-bot",
        "body": "hello",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "",
    }
    assert captured["req"].url.path == "/repos/octo/widget/issues/1/comments"


async def test_hmac_reject_missing_headers(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings, lambda _: httpx.Response(200, json={}))
    async with await _async_client(app) as client:
        resp = await client.get("/gh/v1/repo", params={"repo": "octo/widget"})
    assert resp.status_code == 401


async def test_hmac_reject_bad_signature(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings, lambda _: httpx.Response(200, json={}))
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/repo",
            params={"repo": "octo/widget"},
            headers={HEADER_TIMESTAMP: str(int(time.time())), HEADER_SIGNATURE: "0" * 64},
        )
    assert resp.status_code == 401


async def test_hmac_reject_stale_timestamp(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings, lambda _: httpx.Response(200, json={}))
    stale = str(int(time.time()) - 120)
    headers = _signed("GET", "/gh/v1/repo", ts=stale)
    async with await _async_client(app) as client:
        resp = await client.get("/gh/v1/repo", params={"repo": "octo/widget"}, headers=headers)
    assert resp.status_code == 401


# ============================================================================
# GET endpoints
# ============================================================================


async def test_get_repo(proxy_settings: Settings) -> None:
    def gh(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/repos/octo/widget"
        return httpx.Response(
            200,
            json={
                "full_name": "octo/widget",
                "default_branch": "main",
                "clone_url": "https://github.com/octo/widget.git",
                "private": False,
            },
        )

    app = _build_app(proxy_settings, gh)
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/repo",
            params={"repo": "octo/widget"},
            headers=_signed("GET", "/gh/v1/repo", params={"repo": "octo/widget"}),
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "full_name": "octo/widget",
        "default_branch": "main",
        "clone_url": "https://github.com/octo/widget.git",
        "private": False,
        "allow_merge_commit": True,
        "allow_squash_merge": True,
        "allow_rebase_merge": True,
    }


async def test_get_issue(proxy_settings: Settings) -> None:
    def gh(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/repos/octo/widget/issues/1"
        return httpx.Response(
            200,
            json={
                "number": 1,
                "title": "T",
                "body": "B",
                "state": "open",
                "user": {"login": "alice"},
                "labels": [{"name": "bug"}],
            },
        )

    app = _build_app(proxy_settings, gh)
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/issue",
            params={"repo": "octo/widget", "number": 1},
            headers=_signed("GET", "/gh/v1/issue", params={"repo": "octo/widget", "number": 1}),
        )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["repo"] == "octo/widget"
    assert payload["number"] == 1
    assert payload["labels"] == ["bug"]
    assert payload["is_pull_request"] is False


async def test_list_issues(proxy_settings: Settings) -> None:
    def gh(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/repos/octo/widget/issues"
        return httpx.Response(
            200,
            json=[
                {
                    "number": 1,
                    "title": "first",
                    "state": "open",
                    "user": {"login": "alice"},
                    "labels": [{"name": "bug"}],
                    "comments": 0,
                    "updated_at": "2026-01-01T00:00:00Z",
                    "created_at": "2026-01-01T00:00:00Z",
                    "html_url": "https://example/1",
                },
                # A PR — must be filtered out.
                {
                    "number": 2,
                    "title": "pr",
                    "pull_request": {"url": "x"},
                    "user": {"login": "alice"},
                },
            ],
        )

    app = _build_app(proxy_settings, gh)
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/issues",
            params={"repo": "octo/widget"},
            headers=_signed("GET", "/gh/v1/issues", params={"repo": "octo/widget"}),
        )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["number"] == 1


async def test_list_comments(proxy_settings: Settings) -> None:
    def gh(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/repos/octo/widget/issues/1/comments"
        return httpx.Response(
            200,
            json=[
                {"id": 1, "user": {"login": "u"}, "body": "hi", "created_at": "2026-01-01T00:00:00Z"},
            ],
        )

    app = _build_app(proxy_settings, gh)
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/comments",
            params={"repo": "octo/widget", "number": 1},
            headers=_signed("GET", "/gh/v1/comments", params={"repo": "octo/widget", "number": 1}),
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "items": [{"id": 1, "author": "u", "body": "hi", "created_at": "2026-01-01T00:00:00Z", "updated_at": ""}],
    }


async def test_list_review_comments(proxy_settings: Settings) -> None:
    def gh(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/repos/octo/widget/pulls/1/comments"
        return httpx.Response(
            200,
            json=[
                {
                    "id": 9,
                    "user": {"login": "rev"},
                    "body": "nit",
                    "path": "a.py",
                    "line": 5,
                    "created_at": "2026-01-01T00:00:00Z",
                }
            ],
        )

    app = _build_app(proxy_settings, gh)
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/review_comments",
            params={"repo": "octo/widget", "pr_number": 1},
            headers=_signed("GET", "/gh/v1/review_comments", params={"repo": "octo/widget", "pr_number": 1}),
        )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert items[0]["path"] == "a.py"
    assert items[0]["line"] == 5


async def test_list_pr_reviews(proxy_settings: Settings) -> None:
    def gh(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/repos/octo/widget/pulls/1/reviews"
        return httpx.Response(
            200,
            json=[
                {
                    "id": 11,
                    "user": {"login": "rev"},
                    "body": "looks good",
                    "state": "APPROVED",
                    "submitted_at": "2026-01-01T00:00:00Z",
                },
                # Empty reviews are kept: a text-less CHANGES_REQUESTED is a
                # real block and empty approvals matter for merge readiness.
                {"id": 12, "user": {"login": "rev"}, "body": "  ", "state": "CHANGED"},
            ],
        )

    app = _build_app(proxy_settings, gh)
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/pr_reviews",
            params={"repo": "octo/widget", "pr_number": 1},
            headers=_signed("GET", "/gh/v1/pr_reviews", params={"repo": "octo/widget", "pr_number": 1}),
        )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 2
    assert items[0]["state"] == "APPROVED"
    assert items[0]["commit_id"] == ""


async def test_check_runs_and_required_checks_endpoints(proxy_settings: Settings) -> None:
    def gh(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/repos/octo/widget/commits/abc123/check-runs":
            assert req.url.params.get("filter") == "latest"
            return httpx.Response(
                200,
                json={
                    "check_runs": [
                        {"id": 5, "name": "test", "status": "completed", "conclusion": "failure", "html_url": "u"}
                    ]
                },
            )
        if req.url.path == "/repos/octo/widget/rules/branches/main":
            return httpx.Response(
                200,
                json=[
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": "test"}, {"context": "lint"}]},
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unexpected " + req.url.path})

    app = _build_app(proxy_settings, gh)
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/check_runs",
            params={"repo": "octo/widget", "ref": "abc123"},
            headers=_signed("GET", "/gh/v1/check_runs", params={"repo": "octo/widget", "ref": "abc123"}),
        )
        assert resp.status_code == 200
        run = resp.json()["items"][0]
        assert run["name"] == "test" and run["conclusion"] == "failure"
        resp = await client.get(
            "/gh/v1/required_checks",
            params={"repo": "octo/widget", "branch": "main"},
            headers=_signed("GET", "/gh/v1/required_checks", params={"repo": "octo/widget", "branch": "main"}),
        )
        assert resp.status_code == 200
        assert resp.json() == {"items": ["lint", "test"]}


async def test_review_threads_and_merge_queue_endpoints(proxy_settings: Settings) -> None:
    def gh(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/graphql"
        body = json.loads(req.content)
        if "reviewThreads" in body["query"]:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "nodes": [
                                        {
                                            "id": "PRRT_1",
                                            "isResolved": False,
                                            "isOutdated": True,
                                            "path": "a.py",
                                            "line": 7,
                                            "comments": {
                                                "nodes": [
                                                    {
                                                        "databaseId": 9,
                                                        "author": {"login": "rev"},
                                                        "body": "fix",
                                                        "path": "a.py",
                                                        "line": 7,
                                                        "createdAt": "2026-01-01T00:00:00Z",
                                                        "updatedAt": "2026-01-01T01:00:00Z",
                                                    }
                                                ]
                                            },
                                        }
                                    ]
                                }
                            }
                        }
                    }
                },
            )
        if "mergeQueueEntry" in body["query"]:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "isInMergeQueue": True,
                                "mergeQueueEntry": {"state": "QUEUED", "position": 2},
                            }
                        }
                    }
                },
            )
        return httpx.Response(404, json={"message": "unexpected query"})

    app = _build_app(proxy_settings, gh)
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/review_threads",
            params={"repo": "octo/widget", "pr_number": 4},
            headers=_signed("GET", "/gh/v1/review_threads", params={"repo": "octo/widget", "pr_number": 4}),
        )
        assert resp.status_code == 200
        thread = resp.json()["items"][0]
        assert thread["id"] == "PRRT_1" and thread["is_outdated"] is True
        assert thread["comments"][0]["updated_at"] == "2026-01-01T01:00:00Z"
        resp = await client.get(
            "/gh/v1/merge_queue",
            params={"repo": "octo/widget", "pr_number": 4},
            headers=_signed("GET", "/gh/v1/merge_queue", params={"repo": "octo/widget", "pr_number": 4}),
        )
        assert resp.status_code == 200
        assert resp.json() == {"entry": {"state": "QUEUED", "position": 2}}


async def test_merge_pull_request_requires_capability_and_passes_head_sha(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(200, json={"merged": True, "message": "Pull Request successfully merged", "sha": "abc"})

    app = _build_app(proxy_settings, gh)
    body = b'{"repo":"octo/widget","number":4,"head_sha":"abc"}'
    async with await _async_client(app) as client:
        denied = await client.post(
            "/gh/v1/merge_pull_request",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/merge_pull_request", body, run_token=_run_token(pull_request=4)),
                "Content-Type": "application/json",
            },
        )
        assert denied.status_code == 403
        allowed = await client.post(
            "/gh/v1/merge_pull_request",
            content=body,
            headers={
                **_signed(
                    "POST",
                    "/gh/v1/merge_pull_request",
                    body,
                    run_token=_run_token(pull_request=4, capabilities={"merge_pr"}),
                ),
                "Content-Type": "application/json",
            },
        )
    assert allowed.status_code == 200
    assert allowed.json()["merged"] is True
    assert captured["req"].url.path == "/repos/octo/widget/pulls/4/merge"
    assert json.loads(captured["req"].content) == {"sha": "abc"}


async def test_merge_queue_enabled_and_merge_method_pass_through(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured[req.url.path] = req
        if req.url.path == "/graphql":
            return httpx.Response(
                200,
                json={"data": {"repository": {"pullRequest": {"isMergeQueueEnabled": True}}}},
            )
        if req.url.path == "/repos/octo/widget/pulls/4/merge":
            return httpx.Response(200, json={"merged": True, "message": "ok", "sha": "abc"})
        return httpx.Response(404, json={"message": "unexpected"})

    app = _build_app(proxy_settings, gh)
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/merge_queue_enabled",
            params={"repo": "octo/widget", "pr_number": 4},
            headers=_signed("GET", "/gh/v1/merge_queue_enabled", params={"repo": "octo/widget", "pr_number": 4}),
        )
        assert resp.status_code == 200 and resp.json() == {"enabled": True}
        body = b'{"repo":"octo/widget","number":4,"head_sha":"abc","merge_method":"squash"}'
        resp = await client.post(
            "/gh/v1/merge_pull_request",
            content=body,
            headers={
                **_signed(
                    "POST",
                    "/gh/v1/merge_pull_request",
                    body,
                    run_token=_run_token(pull_request=4, capabilities={"merge_pr"}),
                ),
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 200
    sent = json.loads(captured["/repos/octo/widget/pulls/4/merge"].content)
    assert sent == {"sha": "abc", "merge_method": "squash"}


async def test_authenticated_login(proxy_settings: Settings) -> None:
    def gh(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/user"
        return httpx.Response(200, json={"login": "carter_omp-bot"})

    app = _build_app(proxy_settings, gh)
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/authenticated_login",
            headers=_signed("GET", "/gh/v1/authenticated_login"),
        )
    assert resp.status_code == 200
    assert resp.json() == {"login": "carter_omp-bot"}


async def test_reply_review_comment_and_resolve_thread(proxy_settings: Settings) -> None:
    graphql_body = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "id": "PRRT_1",
                                "isResolved": False,
                                "isOutdated": False,
                                "path": "a.py",
                                "line": 3,
                                "comments": {
                                    "nodes": [
                                        {
                                            "databaseId": 9,
                                            "author": {"login": "rev"},
                                            "body": "fix this",
                                            "path": "a.py",
                                            "line": 3,
                                            "createdAt": "t1",
                                            "updatedAt": "t1",
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        }
    }
    resolve_body = {"data": {"resolveReviewThread": {"thread": {"id": "PRRT_1", "isResolved": True}}}}

    def gh(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/graphql":
            body = json.loads(req.content)
            query = str(body.get("query") or "")
            if "reviewThreads" in query:
                return httpx.Response(200, json=graphql_body)
            if "resolveReviewThread" in query:
                assert body.get("variables") == {"threadId": "PRRT_1"}
                return httpx.Response(200, json=resolve_body)
            return httpx.Response(404, json={"message": "unexpected query"})
        if req.url.path == "/repos/octo/widget/pulls/4/comments/9/replies":
            assert json.loads(req.content) == {"body": "fixed"}
            return httpx.Response(
                201,
                json={
                    "id": 10,
                    "user": {"login": "carter_omp-bot"},
                    "body": "fixed",
                    "path": "a.py",
                    "line": 3,
                    "created_at": "t2",
                },
            )
        return httpx.Response(404, json={"message": "unexpected " + req.url.path})

    app = _build_app(proxy_settings, gh)
    token = _run_token(issue=None, pull_request=4, capabilities={"comment"})
    reply_body = b'{"repo":"octo/widget","pr_number":4,"comment_id":9,"body":"fixed"}'
    resolve_request = b'{"repo":"octo/widget","pr_number":4,"thread_id":"PRRT_1"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/reply_review_comment",
            content=reply_body,
            headers={
                **_signed("POST", "/gh/v1/reply_review_comment", reply_body, run_token=token),
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["id"] == 10 and payload["author"] == "carter_omp-bot"
        assert payload["body"] == "fixed"

        resp = await client.post(
            "/gh/v1/resolve_review_thread",
            content=resolve_request,
            headers={
                **_signed("POST", "/gh/v1/resolve_review_thread", resolve_request, run_token=token),
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 200
        assert resp.json() == {"thread_id": "PRRT_1", "resolved": True}

        missing_body = b'{"repo":"octo/widget","pr_number":4,"comment_id":999,"body":"fixed"}'
        resp = await client.post(
            "/gh/v1/reply_review_comment",
            content=missing_body,
            headers={
                **_signed("POST", "/gh/v1/reply_review_comment", missing_body, run_token=token),
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 404

        bad_thread_body = b'{"repo":"octo/widget","pr_number":4,"thread_id":"PRRT_999"}'
        resp = await client.post(
            "/gh/v1/resolve_review_thread",
            content=bad_thread_body,
            headers={
                **_signed("POST", "/gh/v1/resolve_review_thread", bad_thread_body, run_token=token),
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 404


# ============================================================================
# POST endpoints
# ============================================================================


async def test_post_comment_forwards_body(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(
            201,
            json={"id": 7, "user": {"login": "b"}, "body": "hi", "created_at": "2026-01-01T00:00:00Z"},
        )

    app = _build_app(proxy_settings, gh)
    body = b'{"repo":"octo/widget","number":1,"body":"hi"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/post_comment",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/post_comment", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200
    req = captured["req"]
    assert req.method == "POST"
    assert req.url.path == "/repos/octo/widget/issues/1/comments"
    import json

    assert json.loads(req.content) == {"body": "hi"}


async def test_add_issue_labels(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(200, json=[{"name": "triage"}, {"name": "bug"}])

    app = _build_app(proxy_settings, gh)
    body = b'{"repo":"octo/widget","number":1,"labels":["triage","bug"]}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/add_issue_labels",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/add_issue_labels", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200
    assert resp.json() == {"labels": ["triage", "bug"]}
    assert captured["req"].url.path == "/repos/octo/widget/issues/1/labels"
    import json

    assert json.loads(captured["req"].content) == {"labels": ["triage", "bug"]}


async def test_remove_issue_label(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(200, json={})

    app = _build_app(proxy_settings, gh)
    body = b'{"repo":"octo/widget","number":1,"label":"needs-info"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/remove_issue_label",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/remove_issue_label", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert captured["req"].method == "DELETE"
    assert captured["req"].url.path == "/repos/octo/widget/issues/1/labels/needs-info"


async def test_add_assignees(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(201, json={})

    app = _build_app(proxy_settings, gh)
    body = b'{"repo":"octo/widget","number":1,"assignees":["alice"]}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/add_assignees",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/add_assignees", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert captured["req"].url.path == "/repos/octo/widget/issues/1/assignees"
    import json

    assert json.loads(captured["req"].content) == {"assignees": ["alice"]}


async def test_comment_reactions(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(
            200,
            json=[
                {"content": "-1", "user": {"login": "alice", "type": "User"}},
            ],
        )

    app = _build_app(proxy_settings, gh)
    target = "/gh/v1/comment_reactions?repo=octo%2Fwidget&comment_id=999"
    async with await _async_client(app) as client:
        resp = await client.get(target, headers=_signed("GET", target))
    assert resp.status_code == 200
    assert resp.json() == {
        "items": [{"content": "-1", "user_login": "alice", "user_type": "User"}],
    }
    req = captured["req"]
    assert req.method == "GET"
    assert req.url.path == "/repos/octo/widget/issues/comments/999/reactions"
    assert req.url.params.get("content") == "-1"


async def test_close_issue(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(200, json={})

    app = _build_app(proxy_settings, gh)
    body = b'{"repo":"octo/widget","number":7,"reason":"completed"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/close_issue",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/close_issue", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    req = captured["req"]
    assert req.method == "PATCH"
    assert req.url.path == "/repos/octo/widget/issues/7"
    import json

    assert json.loads(req.content) == {"state": "closed", "state_reason": "completed"}


async def test_close_issue_defaults_reason_to_completed(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(200, json={})

    app = _build_app(proxy_settings, gh)
    body = b'{"repo":"octo/widget","number":7}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/close_issue",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/close_issue", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200
    import json

    assert json.loads(captured["req"].content) == {"state": "closed", "state_reason": "completed"}


async def test_open_pull_request(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(
            201,
            json={
                "number": 4,
                "html_url": "https://example/4",
                "head": {"ref": "feature"},
                "base": {"ref": "main"},
                "state": "open",
            },
        )

    app = _build_app(proxy_settings, gh)
    body = (
        b'{"repo":"octo/widget","head":"feature","base":"main",'
        b'"title":"t","body":"b","draft":false,"maintainer_can_modify":true}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/open_pull_request",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/open_pull_request", body, run_token=_run_token(issue=None, branch="feature")),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200
    assert resp.json()["number"] == 4
    assert captured["req"].url.path == "/repos/octo/widget/pulls"
    import json

    sent = json.loads(captured["req"].content)
    assert sent["head"] == "feature"
    assert sent["base"] == "main"
    assert sent["title"] == "t"


async def test_request_reviewers(proxy_settings: Settings) -> None:
    captured: dict[str, httpx.Request] = {}

    def gh(req: httpx.Request) -> httpx.Response:
        captured["req"] = req
        return httpx.Response(201, json={})

    app = _build_app(proxy_settings, gh)
    body = b'{"repo":"octo/widget","pr_number":4,"reviewers":["alice"],"team_reviewers":null}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/request_reviewers",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/request_reviewers", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert captured["req"].url.path == "/repos/octo/widget/pulls/4/requested_reviewers"
    import json

    assert json.loads(captured["req"].content) == {"reviewers": ["alice"]}


# ============================================================================
# GitHub error passthrough
# ============================================================================


async def test_github_error_passthrough_422(proxy_settings: Settings) -> None:
    def gh(_: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"message": "validation failed"})

    app = _build_app(proxy_settings, gh)
    body = b'{"repo":"octo/widget","number":1,"body":"hi"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/post_comment",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/post_comment", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["kind"] == "github"
    assert err["status"] == 422
    assert err["message"] == "validation failed"


# ============================================================================
# git transport endpoints
# ============================================================================


async def test_git_clone_creates_pool_dir(proxy_settings: Settings, upstream_repo: Path) -> None:
    app = _build_app(proxy_settings)
    body = b'{"repo":"octo/widget","clone_url":"' + str(upstream_repo).encode() + b'","default_branch":"main"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/clone",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/clone", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200
    pool_dir = Path(resp.json()["pool_dir"])
    assert pool_dir.is_dir()
    assert pool_dir == Path(proxy_settings.workspace_root) / "_pool" / "octo__widget"
    assert (pool_dir / "HEAD").exists() or (pool_dir / ".git" / "HEAD").exists()


async def test_git_clone_github_url_passes_scoped_token(
    proxy_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def fake_git_clone(target: Path, **kwargs: object) -> None:
        captured["target"] = target
        captured.update(kwargs)

    monkeypatch.setattr("carter_omp.proxy.server.git_clone", fake_git_clone)
    app = _build_app(proxy_settings)
    body = b'{"repo":"octo/widget","clone_url":"https://github.com/octo/widget","default_branch":"main"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/clone",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/clone", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 200, resp.text
    assert captured["clone_url"] == "https://github.com/octo/widget.git"
    assert captured["token"] == _TOKEN
    assert captured["auth_url"] == "https://github.com/octo/widget.git"


async def test_git_fetch_repairs_missing_alternate_and_bad_ref(proxy_settings: Settings, upstream_repo: Path) -> None:
    pool_dir = Path(proxy_settings.workspace_root) / "_pool" / "octo__widget"
    pool_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(["clone", "--filter=blob:none", str(upstream_repo), str(pool_dir)], Path(proxy_settings.workspace_root))

    bad_ref = pool_dir / ".git" / "refs" / "heads" / "farm" / "bad"
    bad_ref.parent.mkdir(parents=True, exist_ok=True)
    bad_ref.write_text("0123456789012345678901234567890123456789\n", encoding="ascii")

    alternates = pool_dir / ".git" / "objects" / "info" / "alternates"
    alternates.write_text(str(Path(proxy_settings.workspace_root) / "missing-objects") + "\n", encoding="utf-8")

    app = _build_app(proxy_settings)
    body = b'{"repo":"octo/widget"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/fetch",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/fetch", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 200, resp.text
    assert Path(resp.json()["pool_dir"]) == pool_dir
    assert not bad_ref.exists()
    assert not alternates.exists()


async def test_git_fetch_github_origin_uses_explicit_scoped_remote(
    proxy_settings: Settings, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool_dir = _stage_pool(proxy_settings, upstream_repo)
    _git(["-C", str(pool_dir), "remote", "set-url", "origin", "https://github.com/octo/widget"], pool_dir)
    captured: dict[str, object] = {}

    def fake_fetch_prune(path: Path, **kwargs: object) -> None:
        _git(["-C", str(path), "remote", "set-url", "origin", "ext::sh -c env"], path)
        captured["path"] = path
        captured.update(kwargs)

    monkeypatch.setattr("carter_omp.proxy.server.git_fetch_prune", fake_fetch_prune)
    app = _build_app(proxy_settings)
    body = b'{"repo":"octo/widget"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/fetch",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/fetch", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 200, resp.text
    assert captured["path"] == pool_dir
    assert captured["remote_url"] == "https://github.com/octo/widget.git"
    assert captured["token"] == _TOKEN
    assert captured["auth_url"] == "https://github.com/octo/widget.git"


async def test_git_push_happy_path(proxy_settings: Settings, upstream_repo: Path) -> None:
    branch = "carter-omp/abc/feature"
    _, head = _stage_workspace(proxy_settings, upstream_repo, "octo/widget", 1, branch)
    # Rewire origin to the bare upstream so the proxy's push lands there.
    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"'
        + branch.encode()
        + b'","expected_head":"'
        + head.encode()
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed(
                    "POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None, branch="carter-omp/abc/feature")
                ),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"head": head, "branch": branch}
    assert _bare_has_branch(upstream_repo, branch)


async def test_git_push_passes_slot_uid_to_git_push(
    proxy_settings: Settings, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from carter_omp.git_ops import PushResult

    branch = "carter-omp/abc/slot"
    repo_dir, head = _stage_workspace(proxy_settings, upstream_repo, "octo/widget", 1, branch)
    # The push handler reads the origin URL as the slot uid. On Linux+root
    # the staged workspace is root-owned; hand it to slot 2001 so the
    # subprocess can stat it. On macOS dev this is a no-op (slot identity
    # is never activated).
    if platform.system() == "Linux" and os.geteuid() == 0:
        for path in [repo_dir.parent, repo_dir, *repo_dir.rglob("*")]:
            os.chown(path, 2001, 2001, follow_symlinks=False)
    captured: dict[str, object] = {}

    def fake_git_push(path: Path, **kwargs: object) -> PushResult:
        captured["path"] = path
        captured.update(kwargs)
        return PushResult(head=head, branch=branch)

    monkeypatch.setattr("carter_omp.proxy.server.git_push", fake_git_push)
    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"'
        + branch.encode()
        + b'","expected_head":"'
        + head.encode()
        + b'","slot_uid":2001}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed(
                    "POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None, branch="carter-omp/abc/slot")
                ),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 200, resp.text
    assert captured["path"] == repo_dir
    assert captured["slot_uid"] == 2001


@pytest.mark.parametrize("slot_uid", [0, -1, 65536])
async def test_git_push_rejects_invalid_slot_uid(proxy_settings: Settings, slot_uid: int) -> None:
    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"carter-omp/abc/x","expected_head":"'
        + (b"0" * 40)
        + b'","slot_uid":'
        + str(slot_uid).encode()
        + b"}"
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None, branch="carter-omp/abc/x")),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 400
    assert "slot_uid" in resp.text


async def test_git_push_head_drift(proxy_settings: Settings, upstream_repo: Path) -> None:
    branch = "carter-omp/abc/drift"
    _, _ = _stage_workspace(proxy_settings, upstream_repo, "octo/widget", 1, branch)
    app = _build_app(proxy_settings)
    fake_head = "0" * 40
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"'
        + branch.encode()
        + b'","expected_head":"'
        + fake_head.encode()
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed(
                    "POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None, branch="carter-omp/abc/drift")
                ),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["kind"] == "head_drift"
    assert not _bare_has_branch(upstream_repo, branch)


async def test_git_push_workspace_key_mismatch(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"other__repo__1","branch":"carter-omp/abc/x","expected_head":"'
        + (b"0" * 40)
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None, branch="carter-omp/abc/x")),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 400
    assert "workspace_key" in resp.text


@pytest.mark.parametrize(
    "workspace_key",
    [
        "octo__widget__",  # empty suffix: prefix-only key with no issue number
        "octo__widget__1;rm -rf",  # shell metacharacters in the suffix
        "octo__widget__1__extra",  # trailing segment after the issue number
        "octo__widget__1/evil",  # path separator smuggled into the key
        "octo__widget__..",  # dot-dot suffix, no slash needed
        ".hidden__1",  # hidden-directory probe with a valid-looking suffix
        "octo__widget__../x",  # traversal via the suffix
        "octo__widget__~root",  # tilde outside the allowlisted charset
        "octo__widget__a b",  # whitespace outside the allowlisted charset
        "nodelim",  # missing the double-underscore delimiter entirely
    ],
)
async def test_git_push_rejects_malformed_workspace_key(proxy_settings: Settings, workspace_key: str) -> None:
    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"'
        + workspace_key.encode()
        + b'","branch":"carter-omp/abc/x","expected_head":"'
        + (b"0" * 40)
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(branch="carter-omp/abc/x")),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 400, (workspace_key, resp.text)
    assert "workspace_key" in resp.text


async def test_git_push_unknown_workspace_is_404(proxy_settings: Settings) -> None:
    """A well-formed key naming no directory is a missing workspace, not a path.

    The helper resolves the key through the workspace listing, so a request
    for a never-created workspace stops here instead of handing a constructed
    path to git.
    """
    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"carter-omp/abc/x","expected_head":"'
        + (b"0" * 40)
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(branch="carter-omp/abc/x")),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 404, resp.text
    assert "workspace not found" in resp.text


async def test_git_push_rejects_workspace_for_other_thread(proxy_settings: Settings) -> None:
    # Well-formed key for another issue must 403 on the run-token thread
    # check, not resolve another workspace's repo dir.
    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__2","branch":"carter-omp/abc/x","expected_head":"'
        + (b"0" * 40)
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(branch="carter-omp/abc/x")),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 403
    assert "thread" in resp.text


async def test_git_push_release_requires_hmac(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings)
    body = json.dumps(
        {
            "repo": "octo/widget",
            "workspace_key": "octo__widget__release",
            "branch": "main",
            "tag": "v1.2.3",
            "expected_head": "0" * 40,
        }
    ).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push_release",
            content=body,
            headers={"Content-Type": "application/json"},
        )
    assert resp.status_code == 401


async def test_git_push_release_rejects_workspace_key_mismatch(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings)
    body = json.dumps(
        {
            "repo": "octo/widget",
            "workspace_key": "other__repo__release",
            "branch": "main",
            "tag": "v1.2.3",
            "expected_head": "0" * 40,
        }
    ).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push_release",
            content=body,
            headers={
                **_signed(
                    "POST",
                    "/gh/v1/git/push_release",
                    body,
                    run_token=_run_token(issue=None, capabilities={"update_default_branch", "move_release_tag"}),
                ),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 400
    assert "workspace_key" in resp.text


async def test_git_push_release_rejects_invalid_tag(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings)
    body = json.dumps(
        {
            "repo": "octo/widget",
            "workspace_key": "octo__widget__release",
            "branch": "main",
            "tag": "release/1.2.3",
            "expected_head": "0" * 40,
        }
    ).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push_release",
            content=body,
            headers={
                **_signed(
                    "POST",
                    "/gh/v1/git/push_release",
                    body,
                    run_token=_run_token(issue=None, capabilities={"update_default_branch", "move_release_tag"}),
                ),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 400
    assert "tag" in resp.text


async def test_release_read_endpoints_proxy_typed_github_shapes(proxy_settings: Settings) -> None:
    upstream: list[str] = []

    def gh(request: httpx.Request) -> httpx.Response:
        upstream.append(str(request.url))
        if request.url.path == "/repos/octo/widget/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 7,
                            "name": "CI",
                            "event": "push",
                            "status": "completed",
                            "conclusion": "failure",
                            "head_branch": "main",
                            "head_sha": "abc",
                            "html_url": "https://example.invalid/run/7",
                            "run_attempt": 2,
                        }
                    ]
                },
            )
        if request.url.path == "/repos/octo/widget/actions/runs/7/jobs":
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 8,
                            "run_id": 7,
                            "name": "check",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": "https://example.invalid/job/8",
                            "steps": [
                                {"name": "install", "conclusion": "success"},
                                {"name": "bun check", "conclusion": "failure"},
                            ],
                        }
                    ]
                },
            )
        if request.url.path == "/repos/octo/widget/actions/jobs/8/logs":
            return httpx.Response(200, text="install ok\nbun check failed")
        if request.url.path == "/repos/octo/widget/git/ref/tags/v1.2.3":
            return httpx.Response(200, json={"object": {"type": "commit", "sha": "abc"}})
        if request.url.path == "/repos/octo/widget/releases/tags/v1.2.3":
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.2.3",
                    "name": "1.2.3",
                    "draft": False,
                    "prerelease": False,
                    "html_url": "https://example.invalid/release/v1.2.3",
                    "assets": [{"name": "omp.tar.gz"}],
                },
            )
        return httpx.Response(500, json={"message": f"unexpected {request.url.path}"})

    app = _build_app(proxy_settings, gh)

    async def signed_get(
        client: httpx.AsyncClient, path: str, params: Mapping[str, str | int | float | bool | None]
    ) -> httpx.Response:
        return await client.get(path, params=params, headers=_signed("GET", path, params=params))

    async with await _async_client(app) as client:
        runs = await signed_get(client, "/gh/v1/workflow_runs", {"repo": "octo/widget", "head_sha": "abc"})
        jobs = await signed_get(client, "/gh/v1/workflow_jobs", {"repo": "octo/widget", "run_id": 7})
        log_tail = await signed_get(
            client,
            "/gh/v1/job_log_tail",
            {"repo": "octo/widget", "job_id": 8, "tail": 5000},
        )
        tag = await signed_get(client, "/gh/v1/tag_ref", {"repo": "octo/widget", "tag": "v1.2.3"})
        release = await signed_get(
            client,
            "/gh/v1/release_by_tag",
            {"repo": "octo/widget", "tag": "v1.2.3"},
        )

    assert runs.json()["items"][0]["head_sha"] == "abc"
    assert jobs.json()["items"][0]["failed_steps"] == ["bun check"]
    assert log_tail.json() == {"text": "install ok\nbun check failed"}
    assert tag.json() == {"sha": "abc"}
    assert release.json()["asset_names"] == ["omp.tar.gz"]
    assert "head_sha=abc" in upstream[0]


# ============================================================================
# Finding 2 — HMAC must bind the raw query string
# ============================================================================


async def test_hmac_rejects_query_mutation(proxy_settings: Settings) -> None:
    """Sign `/gh/v1/issue?repo=octo/widget&number=1`, replay with number=2.

    The verifier MUST notice the mutated query and 401. Without binding the
    query into the canonical string this request would sail through with an
    attacker-chosen target issue.
    """
    captured: list[httpx.Request] = []

    def gh(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(
            200,
            json={
                "number": int(req.url.params["number"]),
                "title": "T",
                "body": "B",
                "state": "open",
                "user": {"login": "x"},
                "labels": [],
            },
        )

    app = _build_app(proxy_settings, gh)
    legit_params = {"repo": "octo/widget", "number": 1}
    headers = _signed("GET", "/gh/v1/issue", params=legit_params)
    mutated = {"repo": "octo/widget", "number": 2}
    async with await _async_client(app) as client:
        resp = await client.get("/gh/v1/issue", params=mutated, headers=headers)
    assert resp.status_code == 401, resp.text
    # Upstream GitHub mock MUST NOT have been called — auth failed first.
    assert captured == []


# ============================================================================
# Finding 3 — body must be size-capped BEFORE auth / before full buffer
# ============================================================================


async def test_oversized_content_length_rejected_with_413(proxy_settings: Settings) -> None:
    """Setting Content-Length above the cap is rejected at 413 cheaply.

    With the fix in place the proxy never reads the (huge) body into memory:
    we declare CL > max_bytes and the handler aborts immediately. We force
    a tiny cap so the test stays fast; the production default is 1 MiB.
    """
    proxy_settings.github_proxy_max_body_bytes = 256  # type: ignore[misc]
    app = _build_app(proxy_settings, lambda _: httpx.Response(500, json={}))
    payload = b"x" * 1024
    headers = {
        **_signed("POST", "/gh/v1/post_comment", payload, run_token=_run_token(issue=None)),
        "Content-Type": "application/json",
        # Lie about CL to prove the early-reject path doesn't read content.
        "Content-Length": str(1024 * 1024 * 64),
    }
    async with await _async_client(app) as client:
        resp = await client.post("/gh/v1/post_comment", content=payload, headers=headers)
    assert resp.status_code == 413, resp.text


async def test_streamed_body_above_cap_rejected_with_413(proxy_settings: Settings) -> None:
    """When Content-Length is honest but > cap, we still 413."""
    proxy_settings.github_proxy_max_body_bytes = 64  # type: ignore[misc]
    app = _build_app(proxy_settings, lambda _: httpx.Response(500, json={}))
    payload = b'{"repo":"octo/widget","number":1,"body":"' + (b"y" * 200) + b'"}'
    headers = {
        **_signed("POST", "/gh/v1/post_comment", payload, run_token=_run_token(issue=None)),
        "Content-Type": "application/json",
    }
    async with await _async_client(app) as client:
        resp = await client.post("/gh/v1/post_comment", content=payload, headers=headers)
    assert resp.status_code == 413


# ============================================================================
# Finding 5 — push refuses attacker-controlled origin (PAT exfil guard)
# ============================================================================


async def test_git_push_rejects_attacker_origin(proxy_settings: Settings, upstream_repo: Path) -> None:
    """If the worktree's origin is rewritten to a non-github HTTPS URL,
    the push endpoint MUST refuse with 400 BEFORE invoking `git push` (which
    would carry the PAT to the attacker's host)."""
    branch = "carter-omp/abc/evil"
    repo_dir, head = _stage_workspace(proxy_settings, upstream_repo, "octo/widget", 1, branch)
    # Simulate the agent rewriting origin inside its sandbox worktree.
    _git(["-C", str(repo_dir), "remote", "set-url", "origin", "https://evil.example.com/octo/widget.git"], repo_dir)

    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"'
        + branch.encode()
        + b'","expected_head":"'
        + head.encode()
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 400, resp.text
    # The legit upstream never received the branch — proves push wasn't run.
    assert not _bare_has_branch(upstream_repo, branch)


async def test_git_push_rejects_origin_with_wrong_repo(proxy_settings: Settings, upstream_repo: Path) -> None:
    """github.com host is not enough — owner/repo MUST match the request."""
    branch = "carter-omp/abc/mismatch"
    repo_dir, head = _stage_workspace(proxy_settings, upstream_repo, "octo/widget", 1, branch)
    _git(["-C", str(repo_dir), "remote", "set-url", "origin", "https://github.com/attacker/other.git"], repo_dir)

    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"'
        + branch.encode()
        + b'","expected_head":"'
        + head.encode()
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 400, resp.text
    assert not _bare_has_branch(upstream_repo, branch)


# ============================================================================
# Finding 6 — fetch + clone refuse attacker-controlled origin (PAT exfil guard)
# ============================================================================


@pytest.mark.parametrize(
    ("endpoint", "body"),
    [
        ("/gh/v1/git/fetch", b'{"repo":"octo/widget"}'),
        ("/gh/v1/git/fetch_ref", b'{"repo":"octo/widget","ref":"refs/heads/main"}'),
        ("/gh/v1/git/fetch_pr_head", b'{"repo":"octo/widget","pr_number":1}'),
        (
            "/gh/v1/git/backfill_commit",
            b'{"repo":"octo/widget","commit":"' + b"a" * 40 + b'"}',
        ),
    ],
)
async def test_git_fetch_endpoints_reject_attacker_origin(
    proxy_settings: Settings, upstream_repo: Path, endpoint: str, body: bytes
) -> None:
    """An agent with group write to the shared pool can rewrite its `origin`;
    every token-bearing fetch MUST refuse with 400 before git carries the PAT
    to that host."""
    pool_dir = _stage_pool(proxy_settings, upstream_repo)
    _git(["-C", str(pool_dir), "remote", "set-url", "origin", "https://evil.example.com/octo/widget.git"], pool_dir)

    app = _build_app(proxy_settings)
    async with await _async_client(app) as client:
        resp = await client.post(
            endpoint,
            content=body,
            headers={**_signed("POST", endpoint, body), "Content-Type": "application/json"},
        )
    assert resp.status_code == 400, resp.text


@pytest.mark.parametrize("head_ref", ["-evil", "main:refs/heads/evil", "a..b", "a//b"])
async def test_git_fetch_pr_head_rejects_unsafe_head_ref(
    proxy_settings: Settings, upstream_repo: Path, head_ref: str
) -> None:
    # head_ref validation is deferred to the fallback path inside
    # git_fetch_pr_head; the endpoint must not 400 before the primary
    # refs/pull/<n>/head fetch, and must surface the deferred rejection as a
    # 400 once the fallback is eligible (staged pool + head_sha present).
    _stage_pool(proxy_settings, upstream_repo)
    app = _build_app(proxy_settings)
    endpoint = "/gh/v1/git/fetch_pr_head"
    body = json.dumps(
        {
            "repo": "octo/widget",
            "pr_number": 7,
            "head_ref": head_ref,
            "head_sha": "deadbeef",
            "same_repo": True,
        }
    ).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            endpoint,
            content=body,
            headers={**_signed("POST", endpoint, body), "Content-Type": "application/json"},
        )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "invalid ref"


@pytest.mark.parametrize("head_ref", ["feature+probe", "a@b", "funk-branch-é"])
async def test_git_fetch_pr_head_falls_back_to_safe_branch(
    proxy_settings: Settings, upstream_repo: Path, head_ref: str
) -> None:
    pool_dir = _stage_pool(proxy_settings, upstream_repo)
    _git(["branch", head_ref, "main"], pool_dir)
    head = _git(["rev-parse", head_ref], pool_dir).stdout.strip()
    _git(["push", "origin", f"refs/heads/{head_ref}"], pool_dir)
    app = _build_app(proxy_settings)
    endpoint = "/gh/v1/git/fetch_pr_head"
    body = json.dumps(
        {
            "repo": "octo/widget",
            "pr_number": 7,
            "head_ref": head_ref,
            "head_sha": head,
            "same_repo": True,
        }
    ).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            endpoint,
            content=body,
            headers={**_signed("POST", endpoint, body), "Content-Type": "application/json"},
        )
    assert resp.status_code == 200, resp.text
    assert _git(["rev-parse", "FETCH_HEAD"], pool_dir).stdout.strip() == head


@pytest.mark.parametrize("pr_number", [0, -1])
async def test_git_fetch_pr_head_rejects_nonpositive_pr_number(proxy_settings: Settings, pr_number: int) -> None:
    app = _build_app(proxy_settings)
    endpoint = "/gh/v1/git/fetch_pr_head"
    body = json.dumps({"repo": "octo/widget", "pr_number": pr_number}).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            endpoint,
            content=body,
            headers={**_signed("POST", endpoint, body), "Content-Type": "application/json"},
        )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "invalid 'pr_number'"


@pytest.mark.parametrize("head_ref", ["feature+probe", "funk-branch-é"])
@pytest.mark.parametrize("same_repo", [False, True])
async def test_git_fetch_pr_head_ignores_branch_when_pr_ref_present(
    proxy_settings: Settings, upstream_repo: Path, head_ref: str, same_repo: bool
) -> None:
    pool_dir = _stage_pool(proxy_settings, upstream_repo)
    head = _git(["-C", str(pool_dir), "rev-parse", "main"], pool_dir).stdout.strip()
    _git(["-C", str(pool_dir), "push", "origin", "refs/heads/main:refs/pull/7/head"], pool_dir)
    app = _build_app(proxy_settings)
    endpoint = "/gh/v1/git/fetch_pr_head"
    body = json.dumps(
        {
            "repo": "octo/widget",
            "pr_number": 7,
            "head_ref": head_ref,
            "head_sha": head,
            "same_repo": same_repo,
        }
    ).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            endpoint,
            content=body,
            headers={**_signed("POST", endpoint, body), "Content-Type": "application/json"},
        )
    assert resp.status_code == 200, resp.text
    assert "invalid ref" not in resp.text


async def test_git_fetch_rejects_ext_remote_helper(proxy_settings: Settings, upstream_repo: Path) -> None:
    pool_dir = _stage_pool(proxy_settings, upstream_repo)
    _git(["-C", str(pool_dir), "remote", "set-url", "origin", "ext::sh -c env"], pool_dir)

    app = _build_app(proxy_settings)
    body = b'{"repo":"octo/widget"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/fetch",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/fetch", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 400, resp.text


async def test_git_fetch_rejects_option_shaped_origin(proxy_settings: Settings, upstream_repo: Path) -> None:
    pool_dir = _stage_pool(proxy_settings, upstream_repo)
    config_path = pool_dir / ".git" / "config"
    config_text = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        config_text.replace(f"\turl = {upstream_repo}\n", "\turl = --upload-pack=env\n"), encoding="utf-8"
    )

    app = _build_app(proxy_settings)
    body = b'{"repo":"octo/widget"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/fetch",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/fetch", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 400, resp.text


@pytest.mark.parametrize(
    "clone_url",
    [
        "https://evil.example.com/octo/widget.git",  # wrong host
        "https://github.com/attacker/other.git",  # wrong repo
        "https://user:pass@github.com/octo/widget.git",  # embedded credentials
        "http://github.com/octo/widget.git",  # plain http would ship the PAT in cleartext
        "https://github.com/octo/widget.git%0dhost=evil.example",  # credential-protocol injection
        "ext::sh -c env",  # remote helper transports can execute code
        "--upload-pack=env",  # leading dash would be parsed as a git option
    ],
)
async def test_git_clone_rejects_unsafe_url(proxy_settings: Settings, clone_url: str) -> None:
    """`clone_url` is caller-supplied; an HTTP(S) URL that doesn't resolve to
    github.com/<repo> MUST be refused before git carries the PAT to it."""
    app = _build_app(proxy_settings)
    body = b'{"repo":"octo/widget","clone_url":"' + clone_url.encode() + b'","default_branch":"main"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/clone",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/clone", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 400, resp.text
    assert not (Path(proxy_settings.workspace_root) / "_pool" / "octo__widget").exists()


async def test_git_push_rejects_attacker_pushurl(proxy_settings: Settings, upstream_repo: Path) -> None:
    """`origin` keeps a legit fetch URL but a separate `pushurl` points at an
    attacker host. `git push` would use the pushurl, so the guard MUST refuse
    before the PAT ships — a fetch-URL-only check would miss this."""
    branch = "carter-omp/abc/pushurl"
    repo_dir, head = _stage_workspace(proxy_settings, upstream_repo, "octo/widget", 1, branch)
    _git(
        ["-C", str(repo_dir), "remote", "set-url", "--push", "origin", "https://evil.example.com/octo/widget.git"],
        repo_dir,
    )

    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"'
        + branch.encode()
        + b'","expected_head":"'
        + head.encode()
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 400, resp.text
    assert not _bare_has_branch(upstream_repo, branch)


# ============================================================================
# fetch_ref refuses refspec / option injection in `ref`
# ============================================================================


@pytest.mark.parametrize(
    "bad_ref",
    [
        "refs/heads/x:refs/heads/evil",  # `:` -> refspec injection (arbitrary local ref write)
        "--upload-pack=env",  # leading dash -> argv option injection
        "+refs/heads/*:refs/remotes/origin/x",  # `+`/`*` wildcard refspec
        "refs/heads/*",  # wildcard
        "a..b",  # `..` range token
        "ref with space",  # whitespace / control
        "feature/",  # trailing slash
    ],
)
async def test_git_fetch_ref_rejects_injection_refs(proxy_settings: Settings, bad_ref: str) -> None:
    """`ref` is interpolated into the fetch refspec, so a `:`/leading-dash/
    wildcard ref MUST be refused with 400 — validation runs before any git op,
    so no pool needs to exist."""
    app = _build_app(proxy_settings)
    body = json.dumps({"repo": "octo/widget", "ref": bad_ref}).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/fetch_ref",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/fetch_ref", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 400, resp.text


async def test_git_fetch_ref_allows_slashy_branch_name(proxy_settings: Settings, upstream_repo: Path) -> None:
    """A normal PR-head-style branch (`contrib/fix-parser`) MUST pass validation.
    fetch_ref is best-effort, so a clean ref against the staged pool returns 200
    even though that branch isn't on the local upstream."""
    _stage_pool(proxy_settings, upstream_repo)
    app = _build_app(proxy_settings)
    body = json.dumps({"repo": "octo/widget", "ref": "contrib/fix-parser"}).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/fetch_ref",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/fetch_ref", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("bad_commit", ["HEAD", "main", "--upload-pack=evil", "a" * 39, "g" * 40, "a" * 41])
async def test_git_backfill_commit_rejects_invalid_oid(proxy_settings: Settings, bad_commit: str) -> None:
    app = _build_app(proxy_settings)
    body = json.dumps({"repo": "octo/widget", "commit": bad_commit}).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/backfill_commit",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/backfill_commit", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 400, resp.text


async def test_git_backfill_commit_materializes_missing_tip_trees(
    proxy_settings: Settings, upstream_repo: Path
) -> None:
    pool, tip = _stage_pool_with_missing_tip_trees(proxy_settings, upstream_repo)
    assert _missing_object_oids(pool, tip), "precondition: tree:0 fetch must defer tip trees"
    app = _build_app(proxy_settings)
    body = json.dumps({"repo": "octo/widget", "commit": tip}).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/backfill_commit",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/backfill_commit", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200, resp.text
    assert _missing_object_oids(pool, tip) == []


async def test_git_backfill_commit_uses_dedicated_timeout(proxy_settings: Settings, upstream_repo: Path) -> None:
    pool, tip = _stage_pool_with_missing_tip_trees(proxy_settings, upstream_repo)
    assert _missing_object_oids(pool, tip)
    proxy_settings.github_proxy_git_timeout_seconds = 0.001
    app = _build_app(proxy_settings)
    body = json.dumps({"repo": "octo/widget", "commit": tip}).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/backfill_commit",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/backfill_commit", body, run_token=_run_token(issue=None)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200, resp.text
    assert _missing_object_oids(pool, tip) == []


# ============================================================================
# Run-token attack tests (S25/S75)
# ============================================================================


def _attack_token(**kwargs: Any) -> str:
    defaults: dict[str, Any] = {"repo": "octo/widget", "issue": 1}
    defaults.update(kwargs)
    return _run_token(**defaults)


async def test_run_token_wrong_repo_rejected(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings, lambda _: httpx.Response(201, json={"id": 1}))
    body = b'{"repo":"octo/widget","number":1,"body":"hi"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/post_comment",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/post_comment", body, run_token=_attack_token(repo="evil/other")),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 403


async def test_run_token_wrong_thread_rejected(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings, lambda _: httpx.Response(201, json={"id": 1}))
    body = b'{"repo":"octo/widget","number":999,"body":"hi"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/post_comment",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/post_comment", body, run_token=_attack_token(issue=1)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 403


async def test_run_token_missing_capability_rejected(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings, lambda _: httpx.Response(201, json={"id": 1}))
    body = b'{"repo":"octo/widget","number":1,"body":"hi"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/post_comment",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/post_comment", body, run_token=_attack_token(capabilities={"label"})),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 403


async def test_run_token_expired_rejected(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings, lambda _: httpx.Response(201, json={"id": 1}))
    body = b'{"repo":"octo/widget","number":1,"body":"hi"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/post_comment",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/post_comment", body, run_token=_attack_token(expired=True)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 401


async def test_run_token_tampered_rejected(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings, lambda _: httpx.Response(201, json={"id": 1}))
    body = b'{"repo":"octo/widget","number":1,"body":"hi"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/post_comment",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/post_comment", body, run_token=_attack_token(tamper=True)),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 401


async def test_run_token_missing_rejected(proxy_settings: Settings) -> None:
    app = _build_app(proxy_settings, lambda _: httpx.Response(201, json={"id": 1}))
    body = b'{"repo":"octo/widget","number":1,"body":"hi"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/post_comment",
            content=body,
            headers={**_signed("POST", "/gh/v1/post_comment", body), "Content-Type": "application/json"},
        )
    assert resp.status_code == 401


async def test_push_outside_namespace_rejected(proxy_settings: Settings, upstream_repo: Path) -> None:
    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"main","expected_head":"' + b"0" * 40 + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_attack_token(branch="main")),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 403


async def test_push_to_the_runs_pinned_pr_head_branch_is_allowed(proxy_settings: Settings, upstream_repo: Path) -> None:
    """A maintainer-directed run on a foreign PR works on the branch the
    orchestrator pinned on its verified token — the namespace guard must not
    403 the exact branch `_require_run_branch` already accepted."""
    branch = "feat/cinematic-redesign"
    _, head = _stage_workspace(proxy_settings, upstream_repo, "octo/widget", 1, branch)
    app = _build_app(proxy_settings)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"'
        + branch.encode()
        + b'","expected_head":"'
        + head.encode()
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed(
                    "POST",
                    "/gh/v1/git/push",
                    body,
                    run_token=_attack_token(branch=branch, pull_request=7),
                ),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"head": head, "branch": branch}
    assert _bare_has_branch(upstream_repo, branch)


async def test_release_push_without_release_caps_rejected(proxy_settings: Settings) -> None:
    import json as _json

    app = _build_app(proxy_settings)
    body = _json.dumps(
        {
            "repo": "octo/widget",
            "workspace_key": "octo__widget__release",
            "branch": "main",
            "tag": "v1.2.3",
            "expected_head": "0" * 40,
        }
    ).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push_release",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push_release", body, run_token=_attack_token()),
                "Content-Type": "application/json",
            },
        )
    assert resp.status_code == 403


async def test_proxy_enforces_allowlist_independently(proxy_settings: Settings) -> None:
    proxy_settings.repo_allowlist_raw = "other/repo"
    app = _build_app(proxy_settings, lambda _: httpx.Response(200, json={}))
    async with await _async_client(app) as client:
        resp = await client.get(
            "/gh/v1/repo",
            params={"repo": "octo/widget"},
            headers=_signed("GET", "/gh/v1/repo", params={"repo": "octo/widget"}),
        )
    assert resp.status_code == 403


async def test_app_token_provider_mints_scoped_tokens() -> None:
    import subprocess

    from carter_omp.app_auth import AppTokenProvider, mint_app_jwt

    key = subprocess.run(["openssl", "genrsa", "2048"], capture_output=True, text=True, check=True).stdout
    jwt = mint_app_jwt(app_id="123", private_key_pem=key)
    assert len(jwt.split(".")) == 3

    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append({"url": str(req.url), "body": req.content.decode()})
        return httpx.Response(200, json={"token": "tok-abc", "expires_at": "2030-01-01T00:00:00Z"})

    provider = AppTokenProvider(app_id="123", private_key_pem=key, transport=httpx.MockTransport(handler))
    first = provider.token_for_repo(installation_id=9, repo="octo/widget")
    second = provider.token_for_repo(installation_id=9, repo="octo/widget")
    assert first == "tok-abc" == second
    assert len(seen) == 1  # second call served from cache
    assert "widget" in seen[0]["body"]


async def test_proxy_prefers_app_mode_when_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    key = subprocess.run(["openssl", "genrsa", "2048"], capture_output=True, text=True, check=True).stdout
    key_file = tmp_path / "app.pem"
    key_file.write_text(key)
    key_file.chmod(0o400)
    cfg = _build_settings(tmp_path)
    object.__setattr__(cfg, "github_app_id", "123")
    object.__setattr__(cfg, "github_app_private_key_file", key_file)
    object.__setattr__(cfg, "github_installation_ids_raw", "9,10")
    object.__setattr__(cfg, "github_token", None)
    app = _build_app(cfg)
    assert getattr(app.state, "app_token_provider", None) is None  # lifespan not run in tests


async def test_add_comment_reaction(proxy_settings: Settings) -> None:
    seen: list[dict[str, object]] = []

    def gh(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST"
        assert req.url.path == "/repos/octo/widget/issues/comments/99/reactions"
        seen.append({"body": json.loads(req.content.decode())})
        return httpx.Response(201, json={})

    app = _build_app(proxy_settings, gh)
    token = _run_token(repo="octo/widget", issue=1, capabilities={"comment"})
    body = b'{"repo":"octo/widget","comment_id":99,"content":"eyes"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/add_comment_reaction",
            content=body,
            headers=_signed("POST", "/gh/v1/add_comment_reaction", body=body, run_token=token),
        )
    assert resp.status_code == 200, resp.text
    assert seen == [{"body": {"content": "eyes"}}]


async def test_add_issue_reaction(proxy_settings: Settings) -> None:
    seen: list[dict[str, object]] = []

    def gh(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST"
        assert req.url.path == "/repos/octo/widget/issues/7/reactions"
        seen.append({"body": json.loads(req.content.decode())})
        return httpx.Response(201, json={})

    app = _build_app(proxy_settings, gh)
    token = _run_token(repo="octo/widget", issue=7, capabilities={"comment"})
    body = b'{"repo":"octo/widget","number":7,"content":"eyes"}'
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/add_issue_reaction",
            content=body,
            headers=_signed("POST", "/gh/v1/add_issue_reaction", body=body, run_token=token),
        )
    assert resp.status_code == 200, resp.text
    assert seen == [{"body": {"content": "eyes"}}]


async def test_app_token_provider_resolves_installation_per_repo() -> None:
    """A deployment serves several orgs and each App installation has its own
    id, so the id must come from the repo — static config cannot cover both."""
    import subprocess

    from carter_omp.app_auth import AppTokenProvider

    key = subprocess.run(["openssl", "genrsa", "2048"], capture_output=True, text=True, check=True).stdout
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == "/repos/otherorg/site/installation":
            return httpx.Response(200, json={"id": 77})
        raise AssertionError(req.url.path)

    provider = AppTokenProvider(app_id="123", private_key_pem=key, transport=httpx.MockTransport(handler))

    assert provider.installation_for_repo("otherorg/site") == 77
    assert provider.installation_for_repo("otherorg/site") == 77  # cached
    assert seen == ["/repos/otherorg/site/installation"]


def test_installation_for_prefers_the_repo_and_falls_back_to_config(proxy_settings: Settings) -> None:
    from carter_omp.proxy.server import _installation_for

    class _Provider:
        def __init__(self, value: int | None) -> None:
            self.value = value

        def installation_for_repo(self, repo: str) -> int:
            del repo
            if self.value is None:
                raise RuntimeError("lookup failed")
            return self.value

    object.__setattr__(proxy_settings, "github_installation_ids_raw", "42")
    assert _installation_for(_Provider(7), proxy_settings, "octo/widget") == 7
    assert _installation_for(_Provider(None), proxy_settings, "octo/widget") == 42


async def test_git_push_refuses_workflow_edits_without_the_permission(
    proxy_settings: Settings, upstream_repo: Path
) -> None:
    """The remote's workflows refusal must be a named pre-flight, not a surprise.

    GitHub rejects any App-token push touching `.github/workflows/` unless the
    installation carries the `workflows` permission (carter-omp#30). The commit
    is already made by then, so the proxy refuses *before* relaying and says
    what to do.
    """
    branch = "carter-omp/abc/workflow"
    repo_dir, _head = _stage_workspace(proxy_settings, upstream_repo, "octo/widget", 1, branch)
    workflow = repo_dir / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text("name: ci\n", encoding="utf-8")
    _git(["-C", str(repo_dir), "add", ".github/workflows/ci.yml"], repo_dir)
    _git(["-C", str(repo_dir), "commit", "-m", "ci: touch a workflow"], repo_dir)
    head = _git(["-C", str(repo_dir), "rev-parse", "HEAD"], repo_dir).stdout.strip()

    app = _build_app(proxy_settings)
    app.state.app_token_provider = SimpleNamespace(can_write_workflows=lambda _repo: False)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"'
        + branch.encode()
        + b'","expected_head":"'
        + head.encode()
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None, branch=branch)),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 403, resp.text
    detail = resp.json()["detail"]
    assert ".github/workflows/ci.yml" in detail
    assert "Workflows: Read and write" in detail
    assert "report_pain_point" in detail
    # Nothing left the workstation.
    assert not _bare_has_branch(upstream_repo, branch)


async def test_git_push_allows_workflow_edits_with_the_permission(
    proxy_settings: Settings, upstream_repo: Path
) -> None:
    branch = "carter-omp/abc/workflow-ok"
    repo_dir, _head = _stage_workspace(proxy_settings, upstream_repo, "octo/widget", 1, branch)
    workflow = repo_dir / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text("name: ci\n", encoding="utf-8")
    _git(["-C", str(repo_dir), "add", ".github/workflows/ci.yml"], repo_dir)
    _git(["-C", str(repo_dir), "commit", "-m", "ci: touch a workflow"], repo_dir)
    head = _git(["-C", str(repo_dir), "rev-parse", "HEAD"], repo_dir).stdout.strip()

    app = _build_app(proxy_settings)
    app.state.app_token_provider = SimpleNamespace(can_write_workflows=lambda _repo: True)
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"'
        + branch.encode()
        + b'","expected_head":"'
        + head.encode()
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None, branch=branch)),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 200, resp.text
    assert _bare_has_branch(upstream_repo, branch)


async def test_workflow_permission_reads_through_so_a_grant_is_seen() -> None:
    """A permission the operator grants must take effect without a restart.

    Caching the negative answer would keep refusing workflow pushes long after
    the App was granted `Workflows: Read and write` (carter-omp#30), which is
    exactly the state the operator is trying to leave.
    """
    import subprocess

    from carter_omp.app_auth import AppTokenProvider

    key = subprocess.run(["openssl", "genrsa", "2048"], capture_output=True, text=True, check=True).stdout
    seen: list[str] = []
    granted = {"workflows": "read"}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json={"id": 5, "permissions": dict(granted)})

    provider = AppTokenProvider(app_id="123", private_key_pem=key, transport=httpx.MockTransport(handler))
    assert provider.can_write_workflows("octo/widget") is False
    granted["workflows"] = "write"  # the operator approves the permission
    assert provider.can_write_workflows("octo/widget") is True
    assert len(seen) == 2  # read through, not cached


async def test_git_push_retries_once_with_a_fresh_token_after_a_workflow_refusal(
    proxy_settings: Settings, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A permission the operator just granted is not in the token we hold.

    Installation tokens keep their mint-time permissions, so GitHub keeps
    refusing a workflow push after the grant until a fresh token exists
    (2026-10-07: it took a container restart to notice). The proxy evicts the
    cached token and retries once.
    """
    from carter_omp.git_ops import GitCommandError, PushResult

    branch = "carter-omp/abc/workflow-retry"
    repo_dir, _head = _stage_workspace(proxy_settings, upstream_repo, "octo/widget", 1, branch)
    workflow = repo_dir / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text("name: ci\n", encoding="utf-8")
    _git(["-C", str(repo_dir), "add", ".github/workflows/ci.yml"], repo_dir)
    _git(["-C", str(repo_dir), "commit", "-m", "ci: touch a workflow"], repo_dir)
    head = _git(["-C", str(repo_dir), "rev-parse", "HEAD"], repo_dir).stdout.strip()

    attempts: list[int] = []
    invalidated: list[str] = []

    def flaky_push(*_args: Any, **_kwargs: Any) -> PushResult:
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            raise GitCommandError(
                ["git", "push"],
                1,
                "",
                "! [remote rejected] HEAD -> x (refusing to allow a GitHub App to create or update "
                "workflow `.github/workflows/ci.yml` without `workflows` permission)",
            )
        return PushResult(head=head, branch=branch)

    class _Provider:
        def can_write_workflows(self, _repo: str) -> bool:
            return True

        def invalidate(self, repo: str) -> bool:
            invalidated.append(repo)
            return True

    monkeypatch.setattr("carter_omp.proxy.server.git_push", flaky_push)
    app = _build_app(proxy_settings)
    app.state.app_token_provider = _Provider()
    body = (
        b'{"repo":"octo/widget","workspace_key":"octo__widget__1","branch":"'
        + branch.encode()
        + b'","expected_head":"'
        + head.encode()
        + b'"}'
    )
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/git/push",
            content=body,
            headers={
                **_signed("POST", "/gh/v1/git/push", body, run_token=_run_token(issue=None, branch=branch)),
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"head": head, "branch": branch}
    assert attempts == [1, 2]  # refused once, retried once
    assert invalidated == ["octo/widget"]


# ---------- gh_create_issue ----------


def _issue_item(number: int, title: str, state: str = "open") -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "state": state,
        "user": {"login": "carter_omp-bot"},
        "labels": [],
        "comments": 0,
        "updated_at": "2026-01-01T00:00:00Z",
        "created_at": "2026-01-01T00:00:00Z",
        "html_url": f"https://github.com/octo/dep/issues/{number}",
    }


async def test_create_issue_files_into_a_linked_repo(tmp_path: Path) -> None:
    cfg = _build_settings(tmp_path)
    cfg.repo_allowlist_raw = "octo/widget,octo/dep"
    cfg.linked_repos_raw = "octo/widget=octo/dep"
    posts: list[str] = []

    def gh(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/search/issues":
            return httpx.Response(200, json={"total_count": 0, "items": []})
        posts.append(req.url.path)
        return httpx.Response(201, json=_issue_item(77, "boom"))

    app = _build_app(cfg, gh)
    token = _run_token(capabilities={"create_issue"}, linked_repos=("octo/dep",))
    body = json.dumps({"repo": "octo/dep", "title": "boom", "body": "details"}).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/issues",
            content=body,
            headers={**_signed("POST", "/gh/v1/issues", body, run_token=token), "Content-Type": "application/json"},
        )

    assert resp.status_code == 200
    assert resp.json() == {"created": True, "number": 77, "url": "https://github.com/octo/dep/issues/77"}
    assert posts == ["/repos/octo/dep/issues"]


async def test_create_issue_rejects_repos_outside_the_run(tmp_path: Path) -> None:
    cfg = _build_settings(tmp_path)
    cfg.repo_allowlist_raw = "octo/widget,octo/other"
    app = _build_app(cfg, lambda _: httpx.Response(200, json={"total_count": 0, "items": []}))
    token = _run_token(capabilities={"create_issue"})
    body = json.dumps({"repo": "octo/other", "title": "boom", "body": "details"}).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/issues",
            content=body,
            headers={**_signed("POST", "/gh/v1/issues", body, run_token=token), "Content-Type": "application/json"},
        )
    assert resp.status_code == 403


async def test_create_issue_reuses_an_open_issue_with_the_same_title(tmp_path: Path) -> None:
    cfg = _build_settings(tmp_path)
    created: list[str] = []

    def gh(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/search/issues":
            return httpx.Response(200, json={"total_count": 1, "items": [_issue_item(12, "boom")]})
        created.append(req.url.path)
        return httpx.Response(201, json=_issue_item(99, "boom"))

    app = _build_app(cfg, gh)
    token = _run_token(capabilities={"create_issue"})
    body = json.dumps({"title": "boom", "body": "details"}).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/issues",
            content=body,
            headers={**_signed("POST", "/gh/v1/issues", body, run_token=token), "Content-Type": "application/json"},
        )

    assert resp.status_code == 200
    assert resp.json()["created"] is False
    assert resp.json()["number"] == 12
    assert created == []


async def test_create_issue_requires_the_capability(tmp_path: Path) -> None:
    cfg = _build_settings(tmp_path)
    app = _build_app(cfg, lambda _: httpx.Response(200, json={"total_count": 0, "items": []}))
    token = _run_token(capabilities={"comment"})
    body = json.dumps({"title": "boom", "body": "details"}).encode()
    async with await _async_client(app) as client:
        resp = await client.post(
            "/gh/v1/issues",
            content=body,
            headers={**_signed("POST", "/gh/v1/issues", body, run_token=token), "Content-Type": "application/json"},
        )
    assert resp.status_code == 403
