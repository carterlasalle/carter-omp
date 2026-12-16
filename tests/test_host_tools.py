"""Host tool tests against a mocked GitHub via httpx.MockTransport."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from omp_rpc import HostToolContext, HostToolResultValue, RpcCommandError

from carter_omp import host_tools
from carter_omp.capabilities import ISSUE_RUN_CAPABILITIES as ALL_CAPS
from carter_omp.capabilities import PR_REVIEW_CAPABILITIES as REVIEW_CAPS
from carter_omp.capabilities import RELEASE_RUN_CAPABILITIES as RELEASE_CAPS
from carter_omp.capabilities import Capability
from carter_omp.config import Settings
from carter_omp.db import Database
from carter_omp.git_ops import PushResult
from carter_omp.github_client import GitHubClient, IssueIndexEntry, IssueInfo, RepoInfo
from carter_omp.host_tools import AbortController, ReleaseToolContext, ToolBindings, build
from carter_omp.sandbox import LocalGitTransport, Workspace


def _stub_workspace(tmp_path: Path) -> Workspace:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    session_dir = root / ".omp-session"
    context_dir = root / "context"
    artifacts_dir = root / "artifacts"
    for p in (root, repo_dir, session_dir, context_dir, context_dir / "repro", artifacts_dir):
        p.mkdir(parents=True, exist_ok=True)
    return Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=session_dir,
        context_dir=context_dir,
        artifacts_dir=artifacts_dir,
        branch="carter-omp/abc12345/some-issue",
        repo_full_name="octo/widget",
        issue_number=42,
    )


def _stub_issue() -> IssueInfo:
    return IssueInfo(
        repo="octo/widget",
        number=42,
        title="boom",
        body="b",
        state="open",
        author="alice",
        labels=("bug",),
        is_pull_request=False,
    )


def _stub_repo() -> RepoInfo:
    return RepoInfo(
        full_name="octo/widget",
        default_branch="main",
        clone_url="https://x/octo/widget.git",
        private=False,
    )


# Unified diff whose anchorable lines are RIGHT {10..14} / LEFT {9..12};
# line 15+ is a gap (unanchorable) and RIGHT line 9 is before the hunk.
_PATCH = "@@ -9,5 +10,6 @@ def f():\n ctx1\n-old10\n+new11\n ctx2\n+new13\n ctx3\n"


def _pr_files_response(request: httpx.Request, patch: str = _PATCH, *, status: int = 200) -> httpx.Response:
    if status != 200:
        return httpx.Response(status, json={"message": "files fetch failed"})
    return httpx.Response(
        200,
        json=[{"filename": "src/app.py", "status": "modified", "additions": 1, "deletions": 1, "patch": patch}],
    )


def _make_loop_in_background() -> tuple[asyncio.AbstractEventLoop, threading.Thread]:
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    return loop, t


def _stop_loop(loop: asyncio.AbstractEventLoop, t: threading.Thread) -> None:
    loop.call_soon_threadsafe(loop.stop)
    t.join(timeout=2.0)
    loop.close()


def _bindings(
    db: Database, tmp_path: Path, transport: httpx.MockTransport, *, slot_uid: int | None = None
) -> tuple[ToolBindings, asyncio.AbstractEventLoop, threading.Thread]:
    github = GitHubClient("token", transport=transport)
    loop, thread = _make_loop_in_background()
    bindings = ToolBindings(
        db=db,
        github=github,
        git_transport=LocalGitTransport(token=None),
        repo=_stub_repo(),
        issue=_stub_issue(),
        workspace=_stub_workspace(tmp_path),
        loop=loop,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
        slot_uid=slot_uid,
        capabilities=ALL_CAPS,
    )
    db.upsert_issue(
        key=bindings.issue_key,
        repo="octo/widget",
        number=42,
        state="reproducing",
        branch=bindings.workspace.branch,
        session_dir=str(bindings.workspace.session_dir),
    )
    return bindings, loop, thread


def _issue_repo(bindings: ToolBindings) -> str:
    """The bindings' issue repo; every caller is inside an issue run."""
    assert bindings.issue is not None
    return bindings.issue.repo


def _text(result: HostToolResultValue) -> str:
    """Tool output as text — every host tool in this suite returns a string."""
    assert isinstance(result, str)
    return result


def _ctx() -> HostToolContext[Any]:
    return HostToolContext(tool_call_id="tc-1", _cancel_event=threading.Event(), _send_update=lambda _payload: None)


def test_repo_command_env_scrubs_secrets_and_uses_workspace_cache(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret-token")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "secret-webhook")
    monkeypatch.setenv("CARTER_OMP_GH_PROXY_HMAC_KEY", "secret-proxy")
    monkeypatch.setenv("BUN_INSTALL_CACHE_DIR", "/data/cache/bun-cache")

    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)), slot_uid=2001)
    try:
        env = host_tools._repo_command_env(bindings)
    finally:
        _stop_loop(loop, thread)

    # The allowlist omits credentials entirely; absence is stronger than an
    # empty value because a later-added secret cannot leak by omission.
    assert "GITHUB_TOKEN" not in env
    assert "GITHUB_WEBHOOK_SECRET" not in env
    assert "CARTER_OMP_GH_PROXY_HMAC_KEY" not in env
    assert env["BUN_INSTALL_CACHE_DIR"] == str(bindings.workspace.root / ".omp-xdg" / "cache" / "bun-install")
    assert env["XDG_CACHE_HOME"] == str(bindings.workspace.root / ".omp-xdg" / "cache")
    assert env["TMPDIR"] == str(bindings.workspace.root / ".omp-tmp")
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "safe.directory"
    assert env["GIT_CONFIG_VALUE_0"] == str(bindings.workspace.repo_dir)
    assert env["GIT_AUTHOR_NAME"] == bindings.author_name
    assert env["GIT_AUTHOR_EMAIL"] == bindings.author_email
    assert env["GIT_COMMITTER_NAME"] == bindings.author_name
    assert env["GIT_COMMITTER_EMAIL"] == bindings.author_email
    assert (bindings.workspace.root / ".omp-tmp").is_dir()


def test_run_repo_command_uses_slot_identity_kwargs(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)), slot_uid=2001)
    captured: dict[str, Any] = {}

    monkeypatch.setattr(
        host_tools,
        "_slot_subprocess_kwargs",
        lambda uid: {"user": uid, "group": uid, "extra_groups": [2000], "umask": 0o002},
    )

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(host_tools.subprocess, "run", fake_run)  # type: ignore[attr-defined]
    try:
        proc = host_tools._run_repo_command(bindings, ["git", "status"])
    finally:
        _stop_loop(loop, thread)

    assert proc.stdout == "ok"
    assert captured["cmd"] == ["git", "status"]
    kwargs = captured["kwargs"]
    assert kwargs["cwd"] == str(bindings.workspace.repo_dir)
    assert kwargs["user"] == 2001
    assert kwargs["group"] == 2001
    assert kwargs["extra_groups"] == [2000]
    assert kwargs["umask"] == 0o002
    assert kwargs["env"]["BUN_INSTALL_CACHE_DIR"].endswith("/.omp-xdg/cache/bun-install")


def _write_bun_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "package.json").write_text('{"name":"x"}', encoding="utf-8")
    (repo_dir / "bun.lock").write_text("{}", encoding="utf-8")


def test_ensure_workspace_dependencies_installs_when_missing(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    _write_bun_repo(bindings.workspace.repo_dir)
    captured: list[tuple[str, ...]] = []

    def fake_run_repo_command(
        _b: ToolBindings, cmd: list[str] | tuple[str, ...], *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        captured.append(tuple(cmd))
        return subprocess.CompletedProcess(list(cmd), 0, "449 packages installed", "")

    monkeypatch.setattr(host_tools, "_run_repo_command", fake_run_repo_command)
    try:
        host_tools.ensure_workspace_dependencies(bindings)
    finally:
        _stop_loop(loop, thread)

    assert captured == [("bun", "install", "--frozen-lockfile", "--ignore-scripts")]


def test_ensure_workspace_dependencies_reinstalls_when_node_modules_present(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A bare node_modules/ dir is NOT a "fully installed" sentinel: a prior
    # install that timed out or crashed half-way leaves a partial tree. The
    # frozen install must still run so bun re-links anything missing, instead
    # of skipping forever and leaving the resolver broken.
    import subprocess

    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    _write_bun_repo(bindings.workspace.repo_dir)
    (bindings.workspace.repo_dir / "node_modules").mkdir()
    captured: list[tuple[str, ...]] = []

    def fake_run_repo_command(
        _b: ToolBindings, cmd: list[str] | tuple[str, ...], *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        captured.append(tuple(cmd))
        return subprocess.CompletedProcess(list(cmd), 0, "Checked 449 packages", "")

    monkeypatch.setattr(host_tools, "_run_repo_command", fake_run_repo_command)
    try:
        host_tools.ensure_workspace_dependencies(bindings)
    finally:
        _stop_loop(loop, thread)

    assert captured == [("bun", "install", "--frozen-lockfile", "--ignore-scripts")]


def test_ensure_workspace_dependencies_skips_non_bun_repo(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # repo_dir exists (created by _stub_workspace) but has no package.json/bun.lock.
    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    called = False

    def fail_run(*_a: Any, **_k: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("must not install in a non-bun repo")

    monkeypatch.setattr(host_tools, "_run_repo_command", fail_run)
    try:
        host_tools.ensure_workspace_dependencies(bindings)
    finally:
        _stop_loop(loop, thread)

    assert called is False


def test_ensure_workspace_dependencies_swallows_install_failure(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    _write_bun_repo(bindings.workspace.repo_dir)

    def failing_run(
        _b: ToolBindings, cmd: list[str] | tuple[str, ...], *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(cmd), 1, "", "lockfile out of date")

    monkeypatch.setattr(host_tools, "_run_repo_command", failing_run)
    try:
        # A stale frozen lockfile (e.g. a PR that bumped deps) must not raise —
        # the agent can still install itself or report the gap.
        host_tools.ensure_workspace_dependencies(bindings)
    finally:
        _stop_loop(loop, thread)

    assert not (bindings.workspace.repo_dir / "node_modules").exists()


def test_guarded_push_branch_rev_parse_runs_via_repo_command_and_passes_slot_uid(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from dataclasses import replace

    from carter_omp.git_ops import PushResult

    class RecordingTransport:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def push_branch(self, **kwargs: Any) -> PushResult:
            self.calls.append(kwargs)
            return PushResult(head=str(kwargs["expected_head"]), branch=str(kwargs["branch"]))

    transport = RecordingTransport()
    bindings, loop, thread = _bindings(
        db,
        tmp_path,
        httpx.MockTransport(lambda _r: httpx.Response(500)),
        slot_uid=2001,
    )
    bindings = replace(bindings, git_transport=transport)
    commands: list[list[str]] = []

    def fake_run_repo_command(
        command_bindings: ToolBindings, cmd: list[str] | tuple[str, ...], *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        del timeout
        assert command_bindings.slot_uid == 2001
        command = list(cmd)
        commands.append(command)
        if command == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(command, 0, "abc123\n", "")
        if command[:3] == ["git", "log", "--format=%H%x09%ae%x09%an"]:
            return subprocess.CompletedProcess(
                command,
                0,
                "abc123\tcarter_omp-bot@example.invalid\tcarter_omp-bot\n",
                "",
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(host_tools, "_run_repo_command", fake_run_repo_command)
    monkeypatch.setattr(host_tools, "_share_git_metadata_with_slots", lambda *_: None)
    try:
        head = host_tools._guarded_push_branch(bindings, {}, "gh_push_branch", bindings.workspace.branch)
    finally:
        _stop_loop(loop, thread)

    assert head == "abc123"
    assert ["git", "rev-parse", "HEAD"] in commands
    assert transport.calls == [
        {
            "repo": "octo/widget",
            "workspace_key": "octo__widget__42",
            "repo_dir": bindings.workspace.repo_dir,
            "branch": bindings.workspace.branch,
            "expected_head": "abc123",
            "slot_uid": 2001,
        }
    ]


def test_gh_post_comment_happy_path(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(
            201, json={"id": 999, "user": {"login": "carter_omp-bot"}, "body": "hi", "created_at": "t"}
        )

    transport = httpx.MockTransport(handler)
    bindings, loop, t = _bindings(db, tmp_path, transport)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        result = tool.execute({"body": "hi"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert _text(result).startswith("comment posted")
    assert captured["url"].endswith("/repos/octo/widget/issues/42/comments")
    assert captured["body"] == {"body": "hi"}
    assert captured["auth"] == "Bearer token"


def test_gh_post_comment_validates_body(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        with pytest.raises(RpcCommandError):
            tool.execute({"body": ""}, _ctx())
    finally:
        _stop_loop(loop, t)


def test_gh_post_comment_defaults_to_inbound_pr_thread(db: Database, tmp_path: Path) -> None:
    """PR conversation/review tasks set inbound_thread_number to the PR; the
    agent's reply must land on that PR by default, not the originating issue."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(201, json={"id": 7, "user": {"login": "carter_omp-bot"}, "body": "hi", "created_at": "t"})

    transport = httpx.MockTransport(handler)
    github = GitHubClient("token", transport=transport)
    loop, thread = _make_loop_in_background()
    bindings = ToolBindings(
        db=db,
        github=github,
        git_transport=LocalGitTransport(token=None),
        repo=_stub_repo(),
        issue=_stub_issue(),  # issue #42
        workspace=_stub_workspace(tmp_path),
        loop=loop,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
        inbound_thread_number=99,  # PR #99 that fixes issue #42
        capabilities=ALL_CAPS,
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        tool.execute({"body": "hi"}, _ctx())
    finally:
        _stop_loop(loop, thread)

    assert captured["url"].endswith("/repos/octo/widget/issues/99/comments"), captured["url"]


def test_gh_post_comment_explicit_number_overrides_inbound(db: Database, tmp_path: Path) -> None:
    """An explicit `number` arg still wins over the inbound default."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(201, json={"id": 7, "user": {"login": "carter_omp-bot"}, "body": "hi", "created_at": "t"})

    transport = httpx.MockTransport(handler)
    github = GitHubClient("token", transport=transport)
    loop, thread = _make_loop_in_background()
    bindings = ToolBindings(
        db=db,
        github=github,
        git_transport=LocalGitTransport(token=None),
        repo=_stub_repo(),
        issue=_stub_issue(),
        workspace=_stub_workspace(tmp_path),
        loop=loop,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
        inbound_thread_number=99,
        capabilities=ALL_CAPS,
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        tool.execute({"body": "hi", "number": 42}, _ctx())
    finally:
        _stop_loop(loop, thread)

    assert captured["url"].endswith("/repos/octo/widget/issues/42/comments"), captured["url"]


def test_gh_post_comment_propagates_github_error(db: Database, tmp_path: Path) -> None:
    transport = httpx.MockTransport(lambda *_: httpx.Response(422, json={"message": "Validation failed"}))
    bindings, loop, t = _bindings(db, tmp_path, transport)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"body": "hi"}, _ctx())
        assert "422" in str(exc.value)
    finally:
        _stop_loop(loop, t)


def _review_thread_transport() -> tuple[httpx.MockTransport, list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/graphql":
            body = json.loads(request.content or b"{}")
            query = str(body.get("query") or "")
            if "reviewThreads" in query:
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
                                                "isOutdated": False,
                                                "path": "src/app.py",
                                                "line": 12,
                                                "comments": {
                                                    "nodes": [
                                                        {
                                                            "databaseId": 9,
                                                            "author": {"login": "rev"},
                                                            "body": "fix this",
                                                            "path": "src/app.py",
                                                            "line": 12,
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
                    },
                )
            if "resolveReviewThread" in query:
                assert body.get("variables") == {"threadId": "PRRT_1"}
                return httpx.Response(
                    200,
                    json={"data": {"resolveReviewThread": {"thread": {"id": "PRRT_1", "isResolved": True}}}},
                )
            return httpx.Response(404, json={"message": "unexpected query"})
        if request.url.path == "/repos/octo/widget/pulls/99/comments/9/replies":
            assert json.loads(request.content) == {"body": "fixed"}
            return httpx.Response(
                201,
                json={
                    "id": 10,
                    "user": {"login": "carter_omp-bot"},
                    "body": "fixed",
                    "path": "src/app.py",
                    "line": 12,
                    "created_at": "t2",
                },
            )
        return httpx.Response(404, json={"message": "unexpected " + request.url.path})

    return httpx.MockTransport(handler), calls


def test_gh_reply_review_comment_posts_inline_and_resolves_thread(db: Database, tmp_path: Path) -> None:
    transport, calls = _review_thread_transport()
    bindings, loop, t = _bindings(db, tmp_path, transport)
    pr_bindings = replace(bindings, inbound_thread_number=99, inbound_is_pr=True)
    try:
        tools = {tool.name: tool for tool in build(pr_bindings)}
        result = tools["gh_reply_review_comment"].execute({"comment_id": 9, "body": "fixed"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert _text(result) == "inline reply posted: id=10; thread PRRT_1 resolved"
    assert [request.url.path for request in calls] == [
        "/graphql",
        "/repos/octo/widget/pulls/99/comments/9/replies",
        "/graphql",
    ]


def test_gh_resolve_review_thread_resolves_open_thread(db: Database, tmp_path: Path) -> None:
    transport, calls = _review_thread_transport()
    bindings, loop, t = _bindings(db, tmp_path, transport)
    pr_bindings = replace(bindings, inbound_thread_number=99, inbound_is_pr=True)
    try:
        tools = {tool.name: tool for tool in build(pr_bindings)}
        result = tools["gh_resolve_review_thread"].execute({"thread_id": "PRRT_1"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert _text(result) == "review thread PRRT_1 resolved"
    assert [request.url.path for request in calls] == ["/graphql", "/graphql"]


def test_gh_open_pr_requires_template_sections(db: Database, tmp_path: Path) -> None:
    transport = httpx.MockTransport(lambda *_: httpx.Response(500))
    bindings, loop, t = _bindings(db, tmp_path, transport)
    db.set_issue_classification(bindings.issue_key, "bug")
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"title": "t", "body": "no sections"}, _ctx())
        assert "Repro" in str(exc.value)
    finally:
        _stop_loop(loop, t)


def test_repro_record_writes_transcript(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    try:
        tool = next(x for x in build(bindings) if x.name == "repro_record")
        result = tool.execute(
            {
                "title": "panic on empty input",
                "command": "bun test foo.test.ts",
                "output": "Error: boom",
                "exit_code": 1,
                "reproduced": True,
            },
            _ctx(),
        )
        assert result == "recorded"
        files = list(bindings.workspace.repro_dir.iterdir())
        assert len(files) == 1
        assert "exit_code: 1" in files[0].read_text()
    finally:
        _stop_loop(loop, t)


def test_repro_record_clears_needs_info_after_actionable_reply(db: Database, tmp_path: Path) -> None:
    removed: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        removed.append((request.method, request.url.path))
        return httpx.Response(204)

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    db.set_issue_state(bindings.issue_key, "needs_info")
    try:
        tool = next(x for x in build(bindings) if x.name == "repro_record")
        result = tool.execute(
            {
                "title": "panic on empty input",
                "command": "bun test foo.test.ts",
                "output": "Error: boom",
                "exit_code": 1,
            },
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)

    assert result == "recorded"
    assert removed == [("DELETE", "/repos/octo/widget/issues/42/labels/needs-info")]
    issue = db.get_issue(bindings.issue_key)
    assert issue and issue.state == "reproducing"


def test_repro_record_advances_needs_info_when_label_is_missing(db: Database, tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/repos/octo/widget/issues/42/labels/needs-info"
        return httpx.Response(404, json={"message": "Label does not exist"})

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    db.set_issue_state(bindings.issue_key, "needs_info")
    try:
        tool = next(x for x in build(bindings) if x.name == "repro_record")
        tool.execute(
            {
                "title": "panic on empty input",
                "command": "bun test foo.test.ts",
                "output": "Error: boom",
                "exit_code": 1,
            },
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)

    issue = db.get_issue(bindings.issue_key)
    assert issue and issue.state == "reproducing"


def test_repro_record_advances_needs_info_when_cleanup_transport_fails(db: Database, tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection dropped", request=request)

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    db.set_issue_state(bindings.issue_key, "needs_info")
    try:
        tool = next(x for x in build(bindings) if x.name == "repro_record")
        result = tool.execute(
            {
                "title": "panic on empty input",
                "command": "bun test foo.test.ts",
                "output": "Error: boom",
                "exit_code": 1,
            },
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)

    assert result == "recorded"
    issue = db.get_issue(bindings.issue_key)
    assert issue and issue.state == "reproducing"


def test_repro_record_chowns_to_slot_when_root(db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chowns: list[tuple[Path, int, int]] = []
    monkeypatch.setattr(host_tools, "_slot_permissions_active", lambda slot_uid: slot_uid is not None)
    monkeypatch.setattr(
        "carter_omp.host_tools.os.chown",
        lambda path, uid, gid: chowns.append((Path(path), uid, gid)),
        raising=False,
    )

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)), slot_uid=2001)
    try:
        tool = next(x for x in build(bindings) if x.name == "repro_record")
        result = tool.execute(
            {
                "title": "panic on empty input",
                "command": "bun test foo.test.ts",
                "output": "Error: boom",
                "exit_code": 1,
            },
            _ctx(),
        )
        assert result == "recorded"
        files = list(bindings.workspace.repro_dir.iterdir())
        assert len(files) == 1
        assert chowns == [(files[0], 2001, 2001)]
    finally:
        _stop_loop(loop, t)


def test_repro_record_rejects_bad_args(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    try:
        tool = next(x for x in build(bindings) if x.name == "repro_record")
        with pytest.raises(RpcCommandError):
            tool.execute({"title": "", "command": "x", "output": "y", "exit_code": 1}, _ctx())
        with pytest.raises(RpcCommandError):
            tool.execute({"title": "t", "command": "x", "output": "y", "exit_code": "bad"}, _ctx())
    finally:
        _stop_loop(loop, t)


def test_mark_unable_posts_comment_marks_needs_info_and_labels_issue(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/labels"):
            captured["labels"] = json.loads(request.content)
            return httpx.Response(200, json=[{"name": "bug"}, {"name": "needs-info"}])
        captured["comment"] = json.loads(request.content)
        return httpx.Response(
            201, json={"id": 321, "user": {"login": "carter_omp-bot"}, "body": "x", "created_at": "t"}
        )

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "mark_unable_to_reproduce")
        result = tool.execute({"diagnosis": "needed exact version", "info_needed": "post bun --version"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "needs-info comment" in result
    assert captured["labels"] == {"labels": ["needs-info"]}
    assert "resume from this context" in captured["comment"]["body"]
    issue = db.get_issue(bindings.issue_key)
    assert issue and issue.state == "needs_info"


def test_mark_unable_keeps_needs_info_when_label_is_missing(db: Database, tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/labels"):
            return httpx.Response(422, json={"message": "Label does not exist"})
        return httpx.Response(
            201, json={"id": 321, "user": {"login": "carter_omp-bot"}, "body": "x", "created_at": "t"}
        )

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "mark_unable_to_reproduce")
        tool.execute({"diagnosis": "needed exact version", "info_needed": "post bun --version"}, _ctx())
    finally:
        _stop_loop(loop, t)

    issue = db.get_issue(bindings.issue_key)
    assert issue and issue.state == "needs_info"


def test_mark_unable_keeps_needs_info_when_label_transport_fails(db: Database, tmp_path: Path) -> None:
    comments = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal comments
        if request.url.path.endswith("/labels"):
            raise httpx.ConnectError("connection dropped", request=request)
        comments += 1
        return httpx.Response(
            201, json={"id": 321, "user": {"login": "carter_omp-bot"}, "body": "x", "created_at": "t"}
        )

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "mark_unable_to_reproduce")
        tool.execute({"diagnosis": "needed exact version", "info_needed": "post bun --version"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert comments == 1
    issue = db.get_issue(bindings.issue_key)
    assert issue and issue.state == "needs_info"
    row = db._conn.execute(
        "SELECT result_json FROM tool_calls WHERE tool='mark_unable_to_reproduce' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    result = json.loads(row["result_json"])
    assert "ConnectError" in result["label_error"]


def test_abort_task_signals_controller_and_abandons_without_comment(db: Database, tmp_path: Path) -> None:
    # Any HTTP call is a regression: abort_task MUST NOT touch GitHub.
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"abort_task issued an HTTP request to {request.url}")

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    controller = AbortController()
    stops: list[None] = []
    controller.stop = lambda: stops.append(None)
    # Frozen dataclass — rebuild with the controller attached.
    bindings = ToolBindings(
        db=bindings.db,
        github=bindings.github,
        git_transport=bindings.git_transport,
        repo=bindings.repo,
        issue=bindings.issue,
        workspace=bindings.workspace,
        loop=bindings.loop,
        author_name=bindings.author_name,
        author_email=bindings.author_email,
        settings=bindings.settings,
        inbound_thread_number=bindings.inbound_thread_number,
        inbound_is_pr=bindings.inbound_is_pr,
        slot_uid=bindings.slot_uid,
        abort=controller,
        capabilities=ALL_CAPS,
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "abort_task")
        result = tool.execute({"reason": "ref dir owned by foreign uid; git commit cannot lock HEAD"}, _ctx())
    finally:
        _stop_loop(loop, t)
    assert result == "aborted"
    assert controller.triggered
    assert "foreign uid" in controller.reason
    assert len(stops) == 1, "stop callback must fire exactly once"
    issue = db.get_issue(bindings.issue_key)
    assert issue and issue.state == "abandoned"
    # Audit row records the call. Use raw SQL because `Database` exposes a
    # writer but no reader for `tool_calls` — the dashboard reads via SQL too.
    with db._lock:  # noqa: SLF001 - test-only inspection
        row = db._conn.execute(  # noqa: SLF001
            "SELECT tool, args_json FROM tool_calls WHERE issue_key=? AND tool=?",
            (bindings.issue_key, "abort_task"),
        ).fetchone()
    assert row is not None
    assert "foreign uid" in row["args_json"]


def test_abort_task_rejects_empty_reason(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    try:
        tool = next(x for x in build(bindings) if x.name == "abort_task")
        with pytest.raises(RpcCommandError):
            tool.execute({"reason": "   "}, _ctx())
    finally:
        _stop_loop(loop, t)
    # No state change on rejected validation.
    issue = db.get_issue(bindings.issue_key)
    assert issue and issue.state == "reproducing"


def test_abort_task_signal_is_idempotent() -> None:
    controller = AbortController()
    fires: list[None] = []
    controller.stop = lambda: fires.append(None)
    controller.signal("first")
    controller.signal("second")
    assert controller.triggered
    assert controller.reason == "first"  # second call must not overwrite
    assert len(fires) == 1, "stop must not be called again after the first abort"


def test_fetch_issue_thread_returns_markdown(db: Database, tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/comments"):
            return httpx.Response(
                200,
                json=[
                    {"id": 1, "user": {"login": "alice"}, "body": "still broken", "created_at": "t1"},
                ],
            )
        return httpx.Response(
            200,
            json={
                "number": 42,
                "title": "boom",
                "body": "b",
                "state": "open",
                "user": {"login": "alice"},
                "labels": [{"name": "bug"}],
            },
        )

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "fetch_issue_thread")
        result = tool.execute({}, _ctx())
    finally:
        _stop_loop(loop, t)
    assert "octo/widget#42" in result
    assert "@alice" in result
    assert "still broken" in result


def test_classify_issue_applies_labels_and_persists_primary(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json=[{"name": n} for n in captured["body"]["labels"]],
        )

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        result = tool.execute(
            {
                "primary": "bug",
                "priority": "prio:p1",
                "functional": ["tool", "agent"],
                "provider": "provider:openai",
                "platform": "platform:macos",
                "rationale": "tool call panics on empty arg on macOS",
            },
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)

    assert "classified as bug" in result
    assert "reproduce" in _text(result).lower()
    assert captured["path"].endswith("/issues/42/labels")
    assert captured["body"]["labels"] == [
        "bug",
        "prio:p1",
        "tool",
        "agent",
        "providers",
        "provider:openai",
        "platform:macos",
        "triaged",
    ]
    row = db.get_issue(bindings.issue_key)
    assert row is not None and row.classification == "bug"


def test_classify_issue_question_skips_repro_path(db: Database, tmp_path: Path) -> None:
    transport = httpx.MockTransport(lambda *_: httpx.Response(200, json=[{"name": "question"}, {"name": "triaged"}]))
    bindings, loop, t = _bindings(db, tmp_path, transport)
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        result = tool.execute(
            {"primary": "question", "rationale": "how-to about config"},
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)
    assert "question" in result
    assert "no PR" in result
    row = db.get_issue(bindings.issue_key)
    assert row is not None and row.classification == "question"


def test_classify_issue_wontfix_takes_comment_only_path(db: Database, tmp_path: Path) -> None:
    """`wontfix` is a non-PR primary: labels land, classification persists, and the
    echoed next step routes to a single explanatory comment — no repro, no PR."""
    transport = httpx.MockTransport(lambda *_: httpx.Response(200, json=[{"name": "wontfix"}, {"name": "triaged"}]))
    bindings, loop, t = _bindings(db, tmp_path, transport)
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        result = tool.execute(
            {"primary": "wontfix", "rationale": "intentional design tradeoff, no demonstrated impact"},
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)
    assert "wontfix" in result
    assert "no PR" in result
    row = db.get_issue(bindings.issue_key)
    assert row is not None and row.classification == "wontfix"


def test_gh_search_issues_scopes_repo_and_renders_matches(db: Database, tmp_path: Path) -> None:
    """Search auto-prefixes the repo scope, surfaces PR/state_reason so triage can
    spot prior fixes and not-planned precedents, and filters the inbound issue."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["q"] = request.url.params["q"]
        return httpx.Response(
            200,
            json={
                "total_count": 3,
                "items": [
                    {
                        "number": 42,  # the inbound issue itself — must be filtered
                        "title": "boom",
                        "state": "open",
                        "user": {"login": "alice"},
                        "labels": [],
                        "comments": 0,
                        "updated_at": "2026-07-01T00:00:00Z",
                        "created_at": "2026-07-01T00:00:00Z",
                        "html_url": "https://example/42",
                    },
                    {
                        "number": 30,
                        "title": "same crash on resize",
                        "state": "closed",
                        "state_reason": "not_planned",
                        "user": {"login": "bob"},
                        "labels": [{"name": "wontfix"}],
                        "comments": 3,
                        "updated_at": "2026-06-01T00:00:00Z",
                        "created_at": "2026-05-01T00:00:00Z",
                        "html_url": "https://example/30",
                    },
                    {
                        "number": 31,
                        "title": "fix: resize crash",
                        "state": "closed",
                        "state_reason": "completed",
                        "user": {"login": "bot"},
                        "labels": [],
                        "comments": 1,
                        "updated_at": "2026-06-02T00:00:00Z",
                        "created_at": "2026-06-02T00:00:00Z",
                        "html_url": "https://example/pull/31",
                        "pull_request": {"url": "https://example/pull/31"},
                    },
                ],
            },
        )

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_search_issues")
        result = tool.execute({"query": "resize crash"}, _ctx())
    finally:
        _stop_loop(loop, t)
    assert captured["q"] == "repo:octo/widget resize crash"
    assert "#42" not in result  # inbound issue filtered out
    assert "#30 (issue, closed (not_planned))" in result
    assert "#31 (PR, closed (completed))" in result


def test_gh_search_issues_rejects_repo_qualifier_and_empty_query(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_search_issues")
        with pytest.raises(RpcCommandError):
            tool.execute({"query": "repo:evil/elsewhere secrets"}, _ctx())
        with pytest.raises(RpcCommandError):
            tool.execute({"query": "   "}, _ctx())
    finally:
        _stop_loop(loop, t)


def test_gh_search_issues_serves_from_local_index_once_synced(db: Database, tmp_path: Path) -> None:
    """With a sync watermark present the tool answers from SQLite: qualifiers
    become filters, merged PRs render as `merged`, and NO GitHub call happens."""

    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("local-index search must not call GitHub")

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    db.set_issue_index_watermark("octo/widget", "2026-07-01T00:00:00Z")
    db.upsert_issue_index(
        IssueIndexEntry(
            repo="octo/widget",
            number=31,
            is_pull_request=True,
            title="fix: resize crash",
            body="handles narrow terminals",
            state="closed",
            state_reason="",
            merged_at="2026-06-02T00:00:00Z",
            author="bot",
            labels=(),
            comments=1,
            created_at="2026-06-02T00:00:00Z",
            updated_at="2026-06-02T00:00:00Z",
            html_url="https://example/pull/31",
        )
    )
    db.upsert_issue_index(
        IssueIndexEntry(
            repo="octo/widget",
            number=30,
            is_pull_request=False,
            title="resize crash report",
            body="",
            state="closed",
            state_reason="not_planned",
            merged_at="",
            author="bob",
            labels=("wontfix",),
            comments=3,
            created_at="2026-05-01T00:00:00Z",
            updated_at="2026-06-01T00:00:00Z",
            html_url="https://example/30",
        )
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_search_issues")
        result = tool.execute({"query": "resize crash"}, _ctx())
        pr_only = tool.execute({"query": "resize crash is:merged"}, _ctx())
    finally:
        _stop_loop(loop, t)
    assert "#30 (issue, closed (not_planned))" in result
    assert "#31 (PR, merged)" in result
    assert "#31" in pr_only and "#30" not in pr_only


def _git_repo_with_commits(bindings) -> None:
    """Turn the stub workspace repo_dir into a git repo with two commits."""
    repo = str(bindings.workspace.repo_dir)
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
    Path(repo, "a.txt").write_text("plain start\n", encoding="utf-8")
    subprocess.run(["git", "-C", repo, "add", "."], check=True)
    subprocess.run(["git", "-C", repo, *ident, "commit", "-q", "-m", "feat: initial import"], check=True)
    Path(repo, "a.txt").write_text("plain start\nsplitPathAndSel guard\n", encoding="utf-8")
    subprocess.run(["git", "-C", repo, "add", "."], check=True)
    subprocess.run(
        ["git", "-C", repo, *ident, "commit", "-q", "-m", "fix(tools): colon selector literal paths"],
        check=True,
    )


def test_search_commits_message_and_patch_modes(db: Database, tmp_path: Path) -> None:
    """message mode greps commit messages; patch mode pickaxes diff content.
    Without an origin ref the search falls back to HEAD instead of failing."""
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    _git_repo_with_commits(bindings)
    try:
        tool = next(x for x in build(bindings) if x.name == "search_commits")
        by_message = tool.execute({"query": "colon selector"}, _ctx())
        by_patch = tool.execute({"query": "splitPathAndSel", "mode": "patch"}, _ctx())
        none = tool.execute({"query": "nonexistent-topic"}, _ctx())
        with pytest.raises(RpcCommandError):
            tool.execute({"query": "x", "mode": "bogus"}, _ctx())
    finally:
        _stop_loop(loop, t)
    assert "fix(tools): colon selector literal paths" in by_message
    assert "feat: initial import" not in by_message
    assert "fix(tools): colon selector literal paths" in by_patch
    assert _text(none).startswith("No commits")


def _close_duplicate_github(**live: Any) -> tuple[httpx.MockTransport, list[tuple[str, str, Any]]]:
    """GitHub double for gh_close_duplicate: #42 is the inbound issue in state `live`, #7 exists."""
    calls: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        calls.append((request.method, path, body))
        if request.method == "GET" and path.endswith("/issues/42"):
            issue = {"number": 42, "title": "boom", "body": "b", "user": {"login": "alice"}, "labels": []}
            return httpx.Response(200, json={**issue, **live})
        if request.method == "GET" and path.endswith("/issues/7"):
            issue = {"number": 7, "title": "orig", "body": "", "state": "open", "user": {"login": "bob"}, "labels": []}
            return httpx.Response(200, json=issue)
        if request.method == "GET":
            return httpx.Response(404, json={"message": "Not Found"})
        if path.endswith("/comments"):
            return httpx.Response(
                201, json={"id": 99, "user": {"login": "bot"}, "body": body["body"], "created_at": "t"}
            )
        if path.endswith("/labels"):
            return httpx.Response(200, json=[{"name": n} for n in body["labels"]])
        return httpx.Response(200, json={})

    return httpx.MockTransport(handler), calls


def test_gh_close_duplicate_links_original_then_closes_as_duplicate(db: Database, tmp_path: Path) -> None:
    transport, calls = _close_duplicate_github(state="open", labels=[{"name": "duplicate"}])
    bindings, loop, t = _bindings(db, tmp_path, transport)
    db.set_issue_classification(bindings.issue_key, "duplicate")
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_close_duplicate")
        tool.execute({"duplicate_of": 7, "fixed_in": "", "body": "Same Ctrl+C crash; #7 tracks it."}, _ctx())
    finally:
        _stop_loop(loop, t)

    mutations = [(m, p, b) for m, p, b in calls if m != "GET"]
    assert [m for m, _, _ in mutations] == ["POST", "PATCH"]  # label already present: no re-label
    comment = mutations[0][2]["body"]
    assert comment.splitlines()[0] == "Duplicate of #7"  # GitHub's duplicate-marking syntax leads
    assert "Same Ctrl+C crash; #7 tracks it." in comment
    assert mutations[1] == ("PATCH", "/repos/octo/widget/issues/42", {"state": "closed", "state_reason": "duplicate"})


def test_gh_close_duplicate_fixed_in_commit_closes_completed(db: Database, tmp_path: Path) -> None:
    transport, calls = _close_duplicate_github(state="open")
    bindings, loop, t = _bindings(db, tmp_path, transport)
    _git_repo_with_commits(bindings)
    sha = subprocess.run(
        ["git", "-C", str(bindings.workspace.repo_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    db.set_issue_classification(bindings.issue_key, "bug")
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_close_duplicate")
        tool.execute({"fixed_in": sha[:8], "body": "Fixed on main; ships in the next release."}, _ctx())
    finally:
        _stop_loop(loop, t)

    mutations = [(m, p, b) for m, p, b in calls if m != "GET"]
    assert mutations[0][2]["body"].splitlines()[0] == f"Fixed in {sha[:12]}"
    assert mutations[1] == ("POST", "/repos/octo/widget/issues/42/labels", {"labels": ["duplicate"]})
    assert mutations[2][2] == {"state": "closed", "state_reason": "completed"}
    row = db.get_issue(bindings.issue_key)
    assert row is not None and row.classification == "duplicate"


@pytest.mark.parametrize(
    ("classification", "live", "args"),
    [
        pytest.param(None, {"state": "open"}, {"duplicate_of": 7}, id="before-classify"),
        pytest.param(
            "duplicate", {"state": "open", "state_reason": "reopened"}, {"duplicate_of": 7}, id="human-reopened"
        ),
        pytest.param("duplicate", {"state": "open"}, {"duplicate_of": 8}, id="unknown-original"),
        pytest.param("duplicate", {"state": "open"}, {"duplicate_of": 42}, id="self-reference"),
        pytest.param("duplicate", {"state": "open"}, {"fixed_in": "deadbeef"}, id="commit-not-on-default"),
    ],
)
def test_gh_close_duplicate_refusals_leave_issue_untouched(
    db: Database, tmp_path: Path, classification: str | None, live: dict[str, Any], args: dict[str, Any]
) -> None:
    transport, calls = _close_duplicate_github(**live)
    bindings, loop, t = _bindings(db, tmp_path, transport)
    if classification is not None:
        db.set_issue_classification(bindings.issue_key, classification)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_close_duplicate")
        with pytest.raises(RpcCommandError):
            tool.execute({**args, "body": "same problem"}, _ctx())
    finally:
        _stop_loop(loop, t)
    assert [c for c in calls if c[0] != "GET"] == []


def test_fetch_issue_thread_reads_other_issue_by_number(db: Database, tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/issues/7/comments"):
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/issues/7"):
            issue = {"number": 7, "title": "orig", "body": "ctrl c kills subagents", "user": {"login": "bob"}}
            return httpx.Response(200, json={**issue, "state": "closed", "state_reason": "completed", "labels": []})
        return httpx.Response(404, json={"message": "Not Found"})

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "fetch_issue_thread")
        result = tool.execute({"number": 7}, _ctx())
    finally:
        _stop_loop(loop, t)
    assert result.splitlines()[0] == "# octo/widget#7 (issue, closed, completed)"
    assert "ctrl c kills subagents" in result


def test_classify_issue_rejects_bug_without_priority(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        with pytest.raises(RpcCommandError):
            tool.execute({"primary": "bug", "rationale": "yes a bug"}, _ctx())
    finally:
        _stop_loop(loop, t)


def test_classify_issue_drops_priority_on_non_bug(db: Database, tmp_path: Path) -> None:
    """Non-bug primaries silently drop a stray `priority` rather than rejecting.

    Some models treat every tool-schema property as required and would loop
    forever if a non-empty optional value triggered a hard validation error.
    """
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=[{"name": "question"}, {"name": "triaged"}])

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        result = tool.execute(
            {"primary": "question", "priority": "prio:p3", "rationale": "how-to"},
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)
    assert "question" in result
    # priority must NOT be applied as a label on non-bug classifications.
    assert "prio:p3" not in (captured["body"].get("labels") or [])
    row = db.get_issue(bindings.issue_key)
    assert row is not None and row.classification == "question"


def test_classify_issue_rejects_unknown_primary(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        with pytest.raises(RpcCommandError):
            tool.execute({"primary": "nonsense", "rationale": "x"}, _ctx())
    finally:
        _stop_loop(loop, t)


def _pr_bindings(
    db: Database, tmp_path: Path, transport: httpx.MockTransport
) -> tuple[ToolBindings, asyncio.AbstractEventLoop, threading.Thread]:
    """Same as _bindings but with `inbound_is_pr=True` — webhook arrived on a PR."""
    github = GitHubClient("token", transport=transport)
    loop, thread = _make_loop_in_background()
    bindings = ToolBindings(
        db=db,
        github=github,
        git_transport=LocalGitTransport(token=None),
        repo=_stub_repo(),
        issue=_stub_issue(),
        workspace=_stub_workspace(tmp_path),
        loop=loop,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
        inbound_thread_number=99,
        inbound_is_pr=True,
        capabilities=ALL_CAPS,
    )
    db.upsert_issue(
        key=bindings.issue_key,
        repo="octo/widget",
        number=42,
        state="opened",
        branch=bindings.workspace.branch,
        session_dir=str(bindings.workspace.session_dir),
        pr_number=99,
    )
    db.set_issue_classification(bindings.issue_key, "bug")
    return bindings, loop, thread


def _review_bindings(
    db: Database,
    tmp_path: Path,
    transport: httpx.MockTransport,
    *,
    platform: str = "github",
    classified: bool = True,
) -> tuple[ToolBindings, asyncio.AbstractEventLoop, threading.Thread]:
    github = GitHubClient("token", transport=transport, platform=platform)
    loop, thread = _make_loop_in_background()
    issue = IssueInfo(
        repo="octo/widget",
        number=99,
        title="contributor PR",
        body="body",
        state="open",
        author="alice",
        labels=(),
        is_pull_request=True,
    )
    workspace = _stub_workspace(tmp_path)
    workspace.issue_number = 99
    bindings = ToolBindings(
        db=db,
        github=github,
        git_transport=LocalGitTransport(token=None),
        repo=_stub_repo(),
        issue=issue,
        workspace=workspace,
        loop=loop,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
        inbound_thread_number=99,
        inbound_is_pr=True,
        review_mode=True,
        capabilities=REVIEW_CAPS,
    )
    db.upsert_issue(
        key=bindings.issue_key,
        repo="octo/widget",
        number=99,
        state="reviewing",
        branch=bindings.workspace.branch,
        session_dir=str(bindings.workspace.session_dir),
        pr_number=99,
    )
    if classified:
        # `submit_pr_review` requires a persisted `classify_pr` first.
        db.log_tool_call(issue_key=bindings.issue_key, tool="classify_pr", args={"rank": "review:p2"})
    return bindings, loop, thread


def test_fetch_pr_returns_premise_and_changed_files(db: Database, tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99":
            return httpx.Response(
                200,
                json={
                    "number": 99,
                    "html_url": "https://github.com/octo/widget/pull/99",
                    "title": "Fix crash",
                    "body": "Fixes #42",
                    "head": {"ref": "fix-crash", "repo": {"full_name": "alice/widget"}},
                    "base": {"ref": "main"},
                    "state": "open",
                    "user": {"login": "alice"},
                },
            )
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return httpx.Response(
                200,
                json=[{"filename": "src/app.py", "status": "modified", "additions": 5, "deletions": 2}],
            )
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "fetch_pr")
        result = tool.execute({}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "Fix crash" in result
    assert "#42" in result
    assert "`src/app.py` (modified, +5/-2)" in result


def test_classify_pr_applies_review_labels_and_persists_rank(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=[{"name": label} for label in captured["body"]["labels"]])

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_pr")
        result = tool.execute(
            {
                "rank": "review:p1",
                "type": "fix",
                "area": ["tool", "unknown"],
                "provider": "provider:openai",
                "rationale": "fixes the tool crash with a scoped guard",
            },
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)

    assert "review:p1" in result
    assert captured["path"].endswith("/issues/99/labels")
    assert captured["body"]["labels"] == ["triaged", "review:p1", "fix", "tool", "providers", "provider:openai"]
    row = db.get_issue(bindings.issue_key)
    assert row is not None and row.classification == "review:p1"


def test_classify_pr_rejects_bad_rank(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_pr")
        with pytest.raises(RpcCommandError):
            tool.execute({"rank": "prio:p1", "type": "fix", "rationale": "wrong namespace"}, _ctx())
    finally:
        _stop_loop(loop, t)


def test_submit_pr_review_requires_prior_classify_pr(db: Database, tmp_path: Path) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(500, json={"message": "unexpected"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler), classified=False)
    try:
        tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        with pytest.raises(RpcCommandError, match="classify_pr"):
            tool.execute({"body": "lgtm"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert requests == []
    row = db._conn.execute(  # noqa: SLF001
        "SELECT error FROM tool_calls WHERE issue_key=? AND tool='submit_pr_review'", (bindings.issue_key,)
    ).fetchone()
    assert row is not None and "classify_pr" in row[0]
    assert not db.has_successful_tool_call(bindings.issue_key, "submit_pr_review")


def test_pr_review_comment_stages_and_submit_flushes_one_comment_review(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            captured["path"] = request.url.path
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": 44,
                    "user": {"login": "carter_omp-bot"},
                    "body": captured["body"]["body"],
                    "state": "COMMENTED",
                    "submitted_at": "t",
                },
            )
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        staged = stage_tool.execute(
            {
                "path": "src/app.py",
                "line": 12,
                "side": "RIGHT",
                "start_line": 10,
                "start_side": "RIGHT",
                "body": "blocking: this dereferences cfg before the guard.",
            },
            _ctx(),
        )
        assert "staged_count=1" in staged
        rows = db.list_staged_review_comments(bindings.issue_key)
        assert len(rows) == 1
        assert rows[0].path == "src/app.py"

        result = submit_tool.execute({"body": "review:p1 — one blocking issue", "event": "APPROVE"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "submitted PR review" in result
    assert captured["path"].endswith("/pulls/99/reviews")
    assert captured["body"] == {
        "body": "review:p1 — one blocking issue",
        "event": "COMMENT",
        "comments": [
            {
                "path": "src/app.py",
                "line": 12,
                "side": "RIGHT",
                "body": "blocking: this dereferences cfg before the guard.",
                "start_line": 10,
                "start_side": "RIGHT",
            }
        ],
    }
    assert db.list_staged_review_comments(bindings.issue_key) == []


def test_submit_pr_review_posts_summary_only_when_no_staged_comments(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": 45,
                "user": {"login": "carter_omp-bot"},
                "body": "ok",
                "state": "COMMENTED",
                "submitted_at": "t",
            },
        )

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        result = tool.execute({"body": "lgtm — scoped fix"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "comments=0" in result
    assert captured["body"]["event"] == "COMMENT"
    assert captured["body"]["comments"] == []


def test_submit_pr_review_failure_keeps_staged_comments_and_review_unrecorded(db: Database, tmp_path: Path) -> None:
    """A rejected review must not satisfy the review-once ledger, even when an
    unanchorable comment was dropped before the POST (#14859)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        return httpx.Response(403, json={"message": "forbidden"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        stage_tool.execute({"path": "src/app.py", "line": 12, "body": "finding"}, _ctx())
        # Stale-row seed: staging-time anchor validation rejects the line-15 gap;
        # rows that went stale after staging still exercise the submit filter.
        db.stage_review_comment(issue_key=bindings.issue_key, path="src/app.py", line=15, body="gap finding")
        with pytest.raises(RpcCommandError):
            submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    rows = db.list_staged_review_comments(bindings.issue_key)
    assert [(r.path, r.line) for r in rows] == [("src/app.py", 12), ("src/app.py", 15)]
    assert not db.has_successful_tool_call(bindings.issue_key, "submit_pr_review")


def test_submit_pr_review_drops_unanchorable_comment_and_folds_into_summary(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": 44,
                    "user": {"login": "carter_omp-bot"},
                    "body": captured["body"]["body"],
                    "state": "COMMENTED",
                    "submitted_at": "t",
                },
            )
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        stage_tool.execute({"path": "src/app.py", "line": 12, "body": "in-hunk finding"}, _ctx())
        # Stale-row seed: staging-time anchor validation rejects the line-15 gap;
        # rows that went stale after staging still exercise the submit filter.
        db.stage_review_comment(issue_key=bindings.issue_key, path="src/app.py", line=15, body="gap finding")
        result = submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert captured["body"]["body"] == "summary\n\n## Not anchored to diff\n- **`src/app.py:15`** — gap finding"
    assert captured["body"]["comments"] == [
        {"path": "src/app.py", "line": 12, "side": "RIGHT", "body": "in-hunk finding"}
    ]
    assert "submitted PR review" in result
    assert "dropped=1" in result
    assert db.list_staged_review_comments(bindings.issue_key) == []


def test_submit_pr_review_drops_all_comments_submits_summary_only(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": 44,
                    "user": {"login": "carter_omp-bot"},
                    "body": "ok",
                    "state": "COMMENTED",
                    "submitted_at": "t",
                },
            )
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        # Stale-row seed: staging-time anchor validation rejects the line-15 gap;
        # rows that went stale after staging still exercise the submit filter.
        db.stage_review_comment(issue_key=bindings.issue_key, path="src/app.py", line=15, body="gap finding")
        result = submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert captured["body"]["comments"] == []
    assert captured["body"]["body"].endswith("## Not anchored to diff\n- **`src/app.py:15`** — gap finding")
    assert "comments=0" in result
    assert "dropped=1" in result
    assert db.list_staged_review_comments(bindings.issue_key) == []


def test_submit_pr_review_drops_comment_for_path_not_in_diff(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": 44,
                    "user": {"login": "carter_omp-bot"},
                    "body": "ok",
                    "state": "COMMENTED",
                    "submitted_at": "t",
                },
            )
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        # Stale-row seed: staging-time anchor validation rejects unknown paths;
        # rows that went stale after staging still exercise the submit filter.
        db.stage_review_comment(issue_key=bindings.issue_key, path="src/other.py", line=3, body="stale path finding")
        result = submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert captured["body"]["comments"] == []
    assert captured["body"]["body"].endswith("## Not anchored to diff\n- **`src/other.py:3`** — stale path finding")
    assert "dropped=1" in result
    assert db.list_staged_review_comments(bindings.issue_key) == []


def test_submit_pr_review_skips_validation_when_files_fetch_fails(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request, status=500)
        if request.url.path.endswith("/reviews"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": 44,
                    "user": {"login": "carter_omp-bot"},
                    "body": "ok",
                    "state": "COMMENTED",
                    "submitted_at": "t",
                },
            )
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        # Stale-row seed: with the files fetch failing, staging-time validation
        # is a recoverable error, so seed directly to exercise submit fail-open.
        db.stage_review_comment(issue_key=bindings.issue_key, path="src/app.py", line=15, body="gap finding")
        result = submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert captured["body"]["comments"] == [{"path": "src/app.py", "line": 15, "side": "RIGHT", "body": "gap finding"}]
    assert captured["body"]["body"] == "summary"
    assert "comments=1" in result
    assert "dropped" not in result


def test_submit_pr_review_422_falls_back_to_issue_comments(db: Database, tmp_path: Path) -> None:
    comment_bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            return httpx.Response(422, json={"message": "Validation failed"})
        if request.url.path == "/repos/octo/widget/issues/99/comments":
            body = json.loads(request.content)["body"]
            comment_bodies.append(body)
            return httpx.Response(200, json={"id": len(comment_bodies), "body": body})
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        stage_tool.execute({"path": "src/app.py", "line": 12, "body": "finding"}, _ctx())
        result = submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "1 finding(s) as issue comments, not inline" in result
    assert comment_bodies == ["summary", "**`src/app.py:12`**\n\nfinding"]
    assert db.list_staged_review_comments(bindings.issue_key) == []


def test_submit_pr_review_500_falls_back_to_issue_comments(db: Database, tmp_path: Path) -> None:
    """A 500 from Forgejo's reviews endpoint triggers the same fallback as 422.

    Without this, the 500 propagates to the model, causing a retry-and-degrade
    loop where the model strips newlines from subsequent review bodies.
    """
    comment_bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            return httpx.Response(500, json={"message": "github error"})
        if request.url.path == "/repos/octo/widget/issues/99/comments":
            body = json.loads(request.content)["body"]
            comment_bodies.append(body)
            return httpx.Response(200, json={"id": len(comment_bodies), "body": body})
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        stage_tool.execute({"path": "src/app.py", "line": 12, "body": "finding"}, _ctx())
        result = submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "1 finding(s) as issue comments, not inline" in result
    assert comment_bodies == ["summary", "**`src/app.py:12`**\n\nfinding"]
    assert db.list_staged_review_comments(bindings.issue_key) == []


def test_submit_pr_review_range_requires_both_endpoints_anchorable(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": 44,
                    "user": {"login": "carter_omp-bot"},
                    "body": "ok",
                    "state": "COMMENTED",
                    "submitted_at": "t",
                },
            )
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        # Reversed range: start_line (15) > line (14) — dropped.
        # Stale-row seed: staging-time validation rejects reversed ranges now;
        # rows that went stale after staging still exercise the submit filter.
        db.stage_review_comment(
            issue_key=bindings.issue_key,
            path="src/app.py",
            line=14,
            side="RIGHT",
            start_line=15,
            start_side="RIGHT",
            body="reversed range",
        )
        # Valid range: both endpoints (10, 12) are context lines in the hunk — kept.
        stage_tool.execute(
            {
                "path": "src/app.py",
                "line": 12,
                "start_line": 10,
                "start_side": "RIGHT",
                "side": "RIGHT",
                "body": "valid range",
            },
            _ctx(),
        )
        # Cross-side range: start_side LEFT with side RIGHT — dropped.
        # Stale-row seed: staging-time validation rejects cross-side ranges now;
        # rows that went stale after staging still exercise the submit filter.
        db.stage_review_comment(
            issue_key=bindings.issue_key,
            path="src/app.py",
            line=11,
            side="RIGHT",
            start_line=10,
            start_side="LEFT",
            body="cross-side range",
        )
        result = submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert captured["body"]["comments"] == [
        {
            "path": "src/app.py",
            "line": 12,
            "side": "RIGHT",
            "body": "valid range",
            "start_line": 10,
            "start_side": "RIGHT",
        }
    ]
    assert "src/app.py:14" in captured["body"]["body"]
    assert "src/app.py:11" in captured["body"]["body"]
    assert "dropped=2" in result


def test_submit_pr_review_forgejo_fetches_commit_id(db: Database, tmp_path: Path) -> None:
    """Forgejo anchors inline comments by commit: submit must fetch the PR and
    include the head sha as commit_id in the reviews POST body."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99":
            return httpx.Response(
                200,
                json={
                    "number": 99,
                    "html_url": "https://x/octo/widget/pull/99",
                    "head": {"ref": "fix-crash", "sha": "abc123456789"},
                    "base": {"ref": "main"},
                    "state": "open",
                    "user": {"login": "alice"},
                },
            )
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": 44,
                    "user": {"login": "carter_omp-bot"},
                    "body": "ok",
                    "state": "COMMENTED",
                    "submitted_at": "t",
                },
            )
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler), platform="forgejo")
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        stage_tool.execute({"path": "src/app.py", "line": 12, "body": "in-hunk finding"}, _ctx())
        result = submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "submitted PR review" in result
    assert captured["body"]["commit_id"] == "abc123456789"


def test_submit_pr_review_forgejo_commit_id_fetch_failure_is_swallowed(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the PR fetch fails the commit_id is omitted (fail open) and the
    review still submits without it."""
    monkeypatch.setattr(GitHubClient, "_TRANSIENT_RETRY_DELAYS", (0.01, 0.01))
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99":
            return httpx.Response(500, json={"message": "internal error"})
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": 44,
                    "user": {"login": "carter_omp-bot"},
                    "body": "ok",
                    "state": "COMMENTED",
                    "submitted_at": "t",
                },
            )
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler), platform="forgejo")
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        stage_tool.execute({"path": "src/app.py", "line": 12, "body": "in-hunk finding"}, _ctx())
        result = submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "submitted PR review" in result
    assert "commit_id" not in captured["body"]


def test_submit_pr_review_422_and_fallback_comment_failure_raises_and_keeps_staged(
    db: Database,
    tmp_path: Path,
) -> None:
    """When the reviews endpoint AND the issue-comments fallback both fail, the
    tool raises and the staged comments survive for a later retry."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            return httpx.Response(422, json={"message": "Validation failed"})
        if request.url.path == "/repos/octo/widget/issues/99/comments":
            return httpx.Response(500, json={"message": "internal error"})
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        stage_tool.execute({"path": "src/app.py", "line": 12, "body": "finding"}, _ctx())
        with pytest.raises(RpcCommandError, match="fallback comment posting failed"):
            submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    rows = db.list_staged_review_comments(bindings.issue_key)
    assert len(rows) == 1
    assert rows[0].path == "src/app.py"


def test_pr_review_comment_rejects_an_anchor_on_a_file_without_a_patch(db: Database, tmp_path: Path) -> None:
    """A file with no patch has no line to anchor to. One such comment 422s the
    whole review (observed: a 0-byte .lock file turned five inline findings into
    five issue comments), so it is refused at stage time instead."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request, patch="")
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        with pytest.raises(RpcCommandError) as exc:
            stage_tool.execute({"path": "src/app.py", "line": 12, "body": "binary finding"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "no diff to anchor to" in str(exc.value)
    assert "review body" in str(exc.value)


def test_submit_pr_review_left_side_single_line_anchoring(db: Database, tmp_path: Path) -> None:
    """LEFT-side comments anchor against the old file's hunk lines
    (_PATCH: LEFT {9..12}): an in-hunk line is kept, an out-of-hunk line is
    dropped and folded into the summary."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/99/files":
            return _pr_files_response(request)
        if request.url.path.endswith("/reviews"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": 44,
                    "user": {"login": "carter_omp-bot"},
                    "body": "ok",
                    "state": "COMMENTED",
                    "submitted_at": "t",
                },
            )
        return httpx.Response(404, json={"message": "unrouted"})

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        stage_tool = next(x for x in build(bindings) if x.name == "pr_review_comment")
        submit_tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        stage_tool.execute({"path": "src/app.py", "line": 10, "side": "LEFT", "body": "old line finding"}, _ctx())
        # Stale-row seed: staging-time validation rejects the LEFT line-13 gap;
        # rows that went stale after staging still exercise the submit filter.
        db.stage_review_comment(
            issue_key=bindings.issue_key, path="src/app.py", line=13, side="LEFT", body="gap finding"
        )
        result = submit_tool.execute({"body": "summary"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "dropped=1" in result
    assert captured["body"]["comments"] == [
        {"path": "src/app.py", "line": 10, "side": "LEFT", "body": "old line finding"}
    ]
    assert "## Not anchored to diff" in captured["body"]["body"]
    assert "**`src/app.py:13`** — gap finding" in captured["body"]["body"]


def test_diff_anchorable_lines_parses_hunk_sides() -> None:
    right, left = host_tools._diff_anchorable_lines(_PATCH)
    assert right == frozenset({10, 11, 12, 13, 14})
    assert left == frozenset({9, 10, 11, 12})

    # Gap between hunks: line 30 in the old file / 29..30 in the new file are
    # unanchorable (the PR 1111 smtp.go:106 failure shape).
    right, left = host_tools._diff_anchorable_lines("@@ -1,2 +1,3 @@\n a\n+x\n b\n@@ -30,2 +31,2 @@\n c\n d\n")
    assert right >= frozenset({1, 2, 3, 31, 32})
    assert right.isdisjoint(range(4, 31))

    assert host_tools._diff_anchorable_lines("") == (frozenset(), frozenset())
    assert host_tools._diff_anchorable_lines("\0Binary files differ") == (frozenset(), frozenset())

    right, left = host_tools._diff_anchorable_lines("@@ -9 +10 @@ x\n+a\n b\n")
    assert right == frozenset({10, 11})
    assert left == frozenset({9})

    # `\ No newline at end of file` markers are ignored.
    right, _ = host_tools._diff_anchorable_lines("@@ -1,2 +1,3 @@\n a\n+b\n\\ No newline at end of file\n")
    assert right == frozenset({1, 2})

    # File-creation hunk boundary: everything is added, nothing exists on the
    # LEFT; file-deletion hunk: everything is removed, RIGHT is empty.
    right, left = host_tools._diff_anchorable_lines("@@ -0,0 +1,2 @@\n+a\n+b\n")
    assert right == frozenset({1, 2})
    assert left == frozenset()

    right, left = host_tools._diff_anchorable_lines("@@ -5,3 +5,0 @@\n-a\n-b\n-c\n")
    assert right == frozenset()
    assert left == frozenset({5, 6, 7})


def test_diff_anchorable_lines_in_hunk_plus_minus_content() -> None:
    """Added lines whose content starts with `++` and removed lines starting
    with `--` must be treated as diff content, not file headers — otherwise
    the line counters desync (the `+++ b/...` skip used to swallow them)."""
    patch = "+++ b/src/app.py\n--- a/src/app.py\n@@ -1,2 +1,3 @@\n ctx\n tail\n--- removed\n+++ added\n"
    # Old file: ctx(1), tail(2), --- removed(3). New file: ctx(1), tail(2), +++ added(3).
    right, left = host_tools._diff_anchorable_lines(patch)
    assert right == frozenset({1, 2, 3})
    assert left == frozenset({1, 2, 3})


def test_review_tools_reject_outside_review_mode(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    try:
        tool = host_tools._build_pr_review_comment(bindings)
        with pytest.raises(RpcCommandError):
            tool.execute({"path": "x.py", "line": 1, "body": "nit"}, _ctx())
    finally:
        _stop_loop(loop, t)


def test_review_mode_rejects_push_and_open_pr_before_repo_commands(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str] | tuple[str, ...]] = []

    def record_repo_command(
        bindings: ToolBindings,
        cmd: list[str] | tuple[str, ...],
        *,
        timeout: float | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del timeout, extra_env
        calls.append(cmd)
        raise AssertionError(f"repo command must not run in review mode ({bindings.issue_key})")

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    try:
        monkeypatch.setattr(host_tools, "_run_repo_command", record_repo_command)
        push = host_tools._build_push_branch(bindings)
        open_pr = host_tools._build_open_pr(bindings)
        with pytest.raises(RpcCommandError):
            push.execute({}, _ctx())
        with pytest.raises(RpcCommandError):
            open_pr.execute({"title": "t", "body": "invalid"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert calls == []


@pytest.mark.parametrize("classification", ["enhancement", "proposal"])
def test_impl_gate_rejects_unauthorized_non_auto_classification_before_repo_commands(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, classification: str
) -> None:
    calls: list[list[str] | tuple[str, ...]] = []

    def record_repo_command(_bindings: ToolBindings, cmd: list[str] | tuple[str, ...], *, timeout: float | None = None):
        del timeout
        calls.append(cmd)
        raise AssertionError("repo command must not run before implementation authorization")

    from dataclasses import replace

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    bindings = replace(bindings, capabilities=frozenset())
    db.set_issue_classification(bindings.issue_key, classification)
    monkeypatch.setattr(host_tools, "_run_repo_command", record_repo_command)
    try:
        push = host_tools._build_push_branch(bindings)
        open_pr = host_tools._build_open_pr(bindings)
        with pytest.raises(RpcCommandError) as push_exc:
            push.execute({}, _ctx())
        with pytest.raises(RpcCommandError) as pr_exc:
            open_pr.execute({"title": "fix: x", "body": "invalid"}, _ctx())
    finally:
        _stop_loop(loop, t)

    for msg in (str(push_exc.value), str(pr_exc.value)):
        assert "lacks capability" in msg
    assert calls == []
    rows = db._conn.execute(
        "SELECT tool, error FROM tool_calls WHERE tool IN ('gh_push_branch', 'gh_open_pr') ORDER BY id"
    ).fetchall()
    assert [row["tool"] for row in rows] == ["gh_push_branch", "gh_open_pr"]
    assert all("lacks capability" in row["error"] for row in rows)


@pytest.mark.parametrize("classification", ["enhancement", "proposal", "question"])
def test_impl_gate_rejects_unauthorized_non_auto_classification_with_capabilities(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, classification: str
) -> None:
    # The capability check alone cannot enforce the workflow rule: an
    # authorized trigger grants PUSH_BRANCH/OPEN_PR for every issue run, so
    # without the implementation gate a non-bug/doc issue given a go-ahead-less
    # run could publish uninvited. Classification lives only in the DB here.
    calls: list[list[str] | tuple[str, ...]] = []

    def record_repo_command(_bindings: ToolBindings, cmd: list[str] | tuple[str, ...], *, timeout: float | None = None):
        del timeout
        calls.append(cmd)
        raise AssertionError("repo command must not run before implementation authorization")

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    db.set_issue_classification(bindings.issue_key, classification)
    monkeypatch.setattr(host_tools, "_run_repo_command", record_repo_command)
    try:
        push = host_tools._build_push_branch(bindings)
        open_pr = host_tools._build_open_pr(bindings)
        with pytest.raises(RpcCommandError) as push_exc:
            push.execute({}, _ctx())
        with pytest.raises(RpcCommandError) as pr_exc:
            open_pr.execute({"title": "fix: x", "body": "invalid"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "refusing to push branch" in str(push_exc.value)
    assert "refusing to open PR" in str(pr_exc.value)
    assert calls == []


@pytest.mark.parametrize("classification", ["enhancement", "proposal"])
def test_impl_gate_allows_authorized_non_auto_classification_to_reach_pr_validation(
    db: Database, tmp_path: Path, classification: str
) -> None:
    from dataclasses import replace

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    db.set_issue_classification(bindings.issue_key, classification)
    bindings = replace(bindings, impl_authorized=True)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"title": "fix: x", "body": ""}, _ctx())
    finally:
        _stop_loop(loop, t)

    msg = str(exc.value)
    assert "requires a non-empty 'body'" in msg
    assert "OWNER or allowlisted maintainer" not in msg


@pytest.mark.parametrize("classification", ["enhancement", "proposal"])
def test_impl_gate_allows_authorized_non_auto_classification_push_to_reach_repo_commands(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, classification: str
) -> None:
    from dataclasses import replace

    calls: list[list[str] | tuple[str, ...]] = []

    def record_repo_command(_bindings: ToolBindings, cmd: list[str] | tuple[str, ...], *, timeout: float | None = None):
        del timeout
        calls.append(cmd)
        raise RuntimeError("authorized non-auto issue reached gh_push_branch repo command")

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    db.set_issue_classification(bindings.issue_key, classification)
    bindings = replace(bindings, impl_authorized=True)
    monkeypatch.setattr(host_tools, "_run_repo_command", record_repo_command)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        with pytest.raises(RuntimeError, match="authorized non-auto issue reached gh_push_branch repo command"):
            tool.execute({}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert calls


def test_impl_gate_allows_later_authorized_event_to_reach_repo_commands(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str] | tuple[str, ...]] = []

    def record_repo_command(_bindings: ToolBindings, cmd: list[str] | tuple[str, ...], *, timeout: float | None = None):
        del timeout
        calls.append(cmd)
        raise RuntimeError("later authorized event reached gh_push_branch repo command")

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    db.set_issue_classification(bindings.issue_key, "enhancement")
    db.record_event(
        delivery_id="auth-event",
        event_type="issue_comment",
        repo=_issue_repo(bindings),
        issue_key=bindings.issue_key,
        payload={
            "_carter_omp_directive": {
                "body": "go ahead",
                "author": "can1357",
                "pragmas": [],
                "authorizes_impl": True,
            }
        },
    )
    monkeypatch.setattr(host_tools, "_run_repo_command", record_repo_command)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        with pytest.raises(RuntimeError, match="later authorized event reached gh_push_branch repo command"):
            tool.execute({}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert calls


def test_impl_gate_ignores_skipped_authorized_event(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str] | tuple[str, ...]] = []

    def record_repo_command(_bindings: ToolBindings, cmd: list[str] | tuple[str, ...], *, timeout: float | None = None):
        del timeout
        calls.append(cmd)
        raise AssertionError("skipped authorization must not reach repo command")

    from dataclasses import replace

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    bindings = replace(bindings, capabilities=frozenset())
    db.set_issue_classification(bindings.issue_key, "enhancement")
    db.record_event(
        delivery_id="skipped-auth-event",
        event_type="issue_comment",
        repo=_issue_repo(bindings),
        issue_key=bindings.issue_key,
        payload={
            "_carter_omp_directive": {
                "body": "go ahead",
                "author": "can1357",
                "pragmas": [],
                "authorizes_impl": True,
            }
        },
        state="skipped",
    )
    monkeypatch.setattr(host_tools, "_run_repo_command", record_repo_command)
    try:
        tool = host_tools._build_push_branch(bindings)
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert "lacks capability" in str(exc.value)
    assert calls == []


def test_impl_gate_allows_bug_without_directive_to_reach_pr_validation(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    db.set_issue_classification(bindings.issue_key, "bug")
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"title": "fix: x", "body": ""}, _ctx())
    finally:
        _stop_loop(loop, t)

    msg = str(exc.value)
    assert "requires a non-empty 'body'" in msg
    assert "OWNER or allowlisted maintainer" not in msg


def test_impl_gate_allows_existing_proposal_pr_to_reach_pr_validation(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    db.set_issue_classification(bindings.issue_key, "proposal")
    db.set_issue_pr(bindings.issue_key, 7)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"title": "fix: x", "body": ""}, _ctx())
    finally:
        _stop_loop(loop, t)

    msg = str(exc.value)
    assert "requires a non-empty 'body'" in msg
    assert "OWNER or allowlisted maintainer" not in msg


def test_classify_issue_on_pr_thread_is_noop(db: Database, tmp_path: Path) -> None:
    """On PR threads the tool must not hit GitHub and must not raise."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500)

    bindings, loop, t = _pr_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        result = tool.execute(
            {"primary": "documentation", "rationale": "docs only"},
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)
    assert "no-op" in _text(result).lower()
    assert calls == []  # no GitHub label mutation
    # Classification must remain whatever it was before — not overwritten.
    row = db.get_issue(bindings.issue_key)
    assert row is not None and row.classification == "bug"


def test_classify_issue_already_classified_is_noop(db: Database, tmp_path: Path) -> None:
    """Re-classifying an already-classified issue is rejected without GitHub side effects."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500)

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    db.set_issue_classification(bindings.issue_key, "bug")
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        result = tool.execute(
            {"primary": "question", "rationale": "actually a question"},
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)
    assert "no-op" in _text(result).lower()
    assert "already classified" in _text(result).lower()
    assert calls == []
    row = db.get_issue(bindings.issue_key)
    assert row is not None and row.classification == "bug"  # unchanged


def test_set_issue_labels_on_pr_thread_is_noop(db: Database, tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500)

    bindings, loop, t = _pr_bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "set_issue_labels")
        result = tool.execute({"labels": ["wontfix"]}, _ctx())
    finally:
        _stop_loop(loop, t)
    assert "no-op" in _text(result).lower()
    assert calls == []


def _init_git_repo(repo_dir: Path, branch: str) -> None:
    """Initialize a minimal git repo at `repo_dir` with `branch` checked out."""
    import os as _os
    import subprocess as _sp

    repo_dir.mkdir(parents=True, exist_ok=True)
    _sp.run(
        ["git", "init", f"--initial-branch={branch}", str(repo_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    (repo_dir / "README.md").write_text("hi\n", encoding="utf-8")
    _sp.run(["git", "-C", str(repo_dir), "add", "."], check=True, capture_output=True, text=True)
    _sp.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
        env=_os.environ
        | {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )


def test_classify_issue_renames_branch_when_slug_provided(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(
        db,
        tmp_path,
        httpx.MockTransport(
            lambda *_: httpx.Response(200, json=[{"name": "bug"}, {"name": "prio:p1"}, {"name": "triaged"}])
        ),
    )
    # The stub workspace's initial branch matches `_stub_workspace`.
    _init_git_repo(bindings.workspace.repo_dir, bindings.workspace.branch)
    # The run token pinned this branch at mint time; the rename must hand the
    # proxy the branch the run is actually on (issue #14).
    refreshes: list[tuple[str | None, int | None]] = []
    object.__setattr__(bindings, "refresh_run_token", lambda branch, pr: refreshes.append((branch, pr)))
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        result = tool.execute(
            {
                "primary": "bug",
                "priority": "prio:p1",
                "rationale": "powershell env colon-var parsing on win is broken",
                "branch_slug": "fix-windows-env-colon-vars",
            },
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)

    assert "branch renamed to" in _text(result).lower()
    assert refreshes == [("carter-omp/abc12345/fix-windows-env-colon-vars", None)]
    assert bindings.workspace.branch == "carter-omp/abc12345/fix-windows-env-colon-vars"
    row = db.get_issue(bindings.issue_key)
    assert row is not None and row.branch == "carter-omp/abc12345/fix-windows-env-colon-vars"
    import subprocess as _sp

    head = _sp.run(
        ["git", "symbolic-ref", "HEAD"],
        cwd=str(bindings.workspace.repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == "refs/heads/carter-omp/abc12345/fix-windows-env-colon-vars"


def test_classify_issue_rejects_invalid_branch_slug(db: Database, tmp_path: Path) -> None:
    """Bad slug is rejected BEFORE GitHub is contacted (no labels applied)."""
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(500)

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        with pytest.raises(RpcCommandError):
            tool.execute(
                {
                    "primary": "bug",
                    "priority": "prio:p1",
                    "rationale": "x",
                    "branch_slug": "Has-Caps",
                },
                _ctx(),
            )
    finally:
        _stop_loop(loop, t)

    assert requests == []  # no GitHub call attempted
    # Branch unchanged; issue row unchanged.
    assert bindings.workspace.branch == "carter-omp/abc12345/some-issue"


def test_classify_issue_rename_failure_does_not_apply_labels_or_classification(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, json=[])

    def fail_rename(*_args: object, **_kwargs: object) -> str:
        raise host_tools.GitCommandError(["git", "branch", "-m"], 128, "", "fatal: detected dubious ownership")

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    monkeypatch.setattr(host_tools, "rename_workspace_branch", fail_rename)
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        with pytest.raises(RpcCommandError):
            tool.execute(
                {
                    "primary": "bug",
                    "priority": "prio:p1",
                    "rationale": "x",
                    "branch_slug": "fix-orphan-tool-output",
                },
                _ctx(),
            )
    finally:
        _stop_loop(loop, t)

    assert requests == []
    row = db.get_issue(bindings.issue_key)
    assert row is not None
    assert row.classification is None
    assert row.branch == "carter-omp/abc12345/some-issue"
    assert bindings.workspace.branch == "carter-omp/abc12345/some-issue"


def test_classify_issue_omitting_branch_slug_is_a_noop(db: Database, tmp_path: Path) -> None:
    """Existing callers that don't pass branch_slug must keep the original branch."""
    bindings, loop, t = _bindings(
        db,
        tmp_path,
        httpx.MockTransport(lambda *_: httpx.Response(200, json=[{"name": "question"}, {"name": "triaged"}])),
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "classify_issue")
        result = tool.execute(
            {"primary": "question", "rationale": "how-to"},
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)

    assert "branch renamed" not in _text(result).lower()
    assert bindings.workspace.branch == "carter-omp/abc12345/some-issue"


def test_set_issue_labels_appends(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=[{"name": n} for n in captured["body"]["labels"]])

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "set_issue_labels")
        result = tool.execute({"labels": ["wontfix"]}, _ctx())
    finally:
        _stop_loop(loop, t)
    assert "wontfix" in result
    assert captured["body"]["labels"] == ["wontfix"]


def test_set_issue_labels_rejects_empty(db: Database, tmp_path: Path) -> None:
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    try:
        tool = next(x for x in build(bindings) if x.name == "set_issue_labels")
        with pytest.raises(RpcCommandError):
            tool.execute({"labels": []}, _ctx())
        with pytest.raises(RpcCommandError):
            tool.execute({"labels": ["   ", ""]}, _ctx())
    finally:
        _stop_loop(loop, t)


def test_gh_push_branch_rejects_wrong_identity(db: Database, tmp_path: Path) -> None:
    """Pre-push gate refuses to push commits authored by anyone other than the configured identity."""
    import os
    import subprocess

    # Build a real local upstream + worktree so git operations actually work.
    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "seed",
        "GIT_AUTHOR_EMAIL": "seed@x",
        "GIT_COMMITTER_NAME": "seed",
        "GIT_COMMITTER_EMAIL": "seed@x",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        ["git", "-C", str(seed), "-c", "user.email=seed@x", "-c", "user.name=seed", "commit", "-m", "init"],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="identity test",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    # Commit with a different identity to provoke the gate.
    bad_env = os.environ | {
        "GIT_AUTHOR_NAME": "wrong",
        "GIT_AUTHOR_EMAIL": "wrong@nope",
        "GIT_COMMITTER_NAME": "wrong",
        "GIT_COMMITTER_EMAIL": "wrong@nope",
    }
    (ws.repo_dir / "x.txt").write_text("hi\n")
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(ws.repo_dir), "-c", "user.email=wrong@nope", "-c", "user.name=wrong", "commit", "-m", "bad"],
        check=True,
        capture_output=True,
        env=bad_env,
    )

    github = GitHubClient("tok", transport=httpx.MockTransport(lambda *_: httpx.Response(500)))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({}, _ctx())
        msg = str(exc.value)
        assert "identity mismatch" in msg
        assert "wrong <wrong@nope>" in msg
        assert "carter_omp-bot <carter_omp-bot@example.invalid>" in msg
        # Branch must NOT have been pushed.
        refs = subprocess.run(
            ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert not any(r.startswith("refs/heads/carter-omp/") for r in refs.stdout.splitlines()), refs.stdout
    finally:
        _stop_loop(loop, thread)


def test_gh_open_pr_rejects_wrong_identity_before_push_or_pr(db: Database, tmp_path: Path) -> None:
    """gh_open_pr uses the guarded push path before creating the pull request."""
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "seed",
        "GIT_AUTHOR_EMAIL": "seed@x",
        "GIT_COMMITTER_NAME": "seed",
        "GIT_COMMITTER_EMAIL": "seed@x",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        ["git", "-C", str(seed), "-c", "user.email=seed@x", "-c", "user.name=seed", "commit", "-m", "init"],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="identity test",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    bad_env = os.environ | {
        "GIT_AUTHOR_NAME": "wrong",
        "GIT_AUTHOR_EMAIL": "wrong@nope",
        "GIT_COMMITTER_NAME": "wrong",
        "GIT_COMMITTER_EMAIL": "wrong@nope",
    }
    (ws.repo_dir / "x.txt").write_text("hi\n")
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(ws.repo_dir), "-c", "user.email=wrong@nope", "-c", "user.name=wrong", "commit", "-m", "bad"],
        check=True,
        capture_output=True,
        env=bad_env,
    )

    opened_pr = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal opened_pr
        opened_pr = True
        return httpx.Response(
            201,
            json={
                "number": 7,
                "html_url": "https://github.com/octo/widget/pull/7",
                "head": {"ref": ws.branch},
                "base": {"ref": "main"},
            },
        )

    github = GitHubClient("tok", transport=httpx.MockTransport(handler))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        body = "## Repro\nrepro\n\n## Cause\napp/module.py:1 — cause\n\n## Fix\nfix\n\n## Verification\nran tests\n\nFixes #42\n"
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"title": "fix: x", "body": body}, _ctx())
        assert "identity mismatch" in str(exc.value)
        assert not opened_pr
        refs = subprocess.run(
            ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert not any(r.startswith("refs/heads/carter-omp/") for r in refs.stdout.splitlines()), refs.stdout
    finally:
        _stop_loop(loop, thread)


@pytest.mark.parametrize("tool_name", ["gh_open_pr", "gh_push_branch"])
def test_publish_scopes_identity_gate_to_requested_base(db: Database, tmp_path: Path, tool_name: str) -> None:
    """`base` override: only commits beyond `origin/<base>` must be bot-authored.

    Gitflow repo: default `main`, integration branch `develop` carries a
    maintainer commit. A bot fix on top of `develop` published with
    `base="develop"` must push (and open the PR against `develop`).
    """
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "maintainer",
        "GIT_AUTHOR_EMAIL": "maintainer@x",
        "GIT_COMMITTER_NAME": "maintainer",
        "GIT_COMMITTER_EMAIL": "maintainer@x",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        ["git", "-C", str(seed), "commit", "-m", "init"],
        ["git", "-C", str(seed), "checkout", "-b", "develop"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)
    (seed / "feature.txt").write_text("integration work\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        # Literal `\n` escape: the message repair must not rewrite this
        # already-published integration-branch commit.
        ["git", "-C", str(seed), "commit", "-m", "feat: develop work\\n\\nbody"],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main", "develop"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)
    develop_sha = subprocess.run(
        ["git", "-C", str(seed), "rev-parse", "develop"], check=True, capture_output=True, text=True
    ).stdout.strip()

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="gitflow base",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    bot_env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(
        ["git", "-C", str(ws.repo_dir), "reset", "--hard", "origin/develop"], check=True, capture_output=True
    )
    (ws.repo_dir / "fix.txt").write_text("fix\n")
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(ws.repo_dir), "commit", "-m", "fix: x"], check=True, capture_output=True, env=bot_env
    )

    pr_bases: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        pr_bases.append(json.loads(request.content)["base"])
        return httpx.Response(
            201,
            json={
                "number": 7,
                "html_url": "https://github.com/octo/widget/pull/7",
                "head": {"ref": ws.branch},
                "base": {"ref": "develop"},
            },
        )

    github = GitHubClient("tok", transport=httpx.MockTransport(handler))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == tool_name)
        if tool_name == "gh_open_pr":
            body = "## Repro\nrepro\n\n## Cause\napp/module.py:1 — cause\n\n## Fix\nfix\n\n## Verification\nran tests\n\nFixes #42\n"
            tool.execute({"title": "fix: x", "body": body, "base": "develop"}, _ctx())
            assert pr_bases == ["develop"]
        else:
            tool.execute({"base": "develop"}, _ctx())
            assert pr_bases == []
        pushed_parent = subprocess.run(
            ["git", "-C", str(bare), "rev-parse", f"refs/heads/{ws.branch}^"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert pushed_parent == develop_sha
    finally:
        _stop_loop(loop, thread)


def test_gh_push_branch_rejects_invalid_identity_scan_range(db: Database, tmp_path: Path) -> None:
    """A failing git-log author scan is a push rejection, not an empty successful scan."""
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="missing base ref",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    subprocess.run(
        ["git", "-C", str(ws.repo_dir), "update-ref", "-d", "refs/remotes/origin/main"], check=True, capture_output=True
    )
    (ws.repo_dir / "x.txt").write_text("hi\n")
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "x.txt"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "ok",
        ],
        check=True,
        capture_output=True,
        env=env,
    )

    github = GitHubClient("tok", transport=httpx.MockTransport(lambda *_: httpx.Response(500)))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({}, _ctx())
        # A failed author scan is a refusal, not a silently empty scan: the
        # message names the refusal and git's own error, and nothing is pushed.
        msg = str(exc.value)
        assert msg.startswith("refusing to push:")
        assert "could not inspect" in msg
        refs = subprocess.run(
            ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert not any(r.startswith("refs/heads/carter-omp/") for r in refs.stdout.splitlines()), refs.stdout
        row = db._conn.execute(
            "SELECT error FROM tool_calls WHERE tool='gh_push_branch' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        # The audit row carries the same refusal, so the failure is inspectable
        # after the fact instead of only in the run's output.
        assert row is not None
        assert row["error"].startswith("refusing to push:")
        assert "could not inspect" in row["error"]
    finally:
        _stop_loop(loop, thread)


def test_gh_open_pr_requires_closes_keyword(db: Database, tmp_path: Path) -> None:
    """gh_open_pr refuses if the body has the four sections but no Fixes/Closes/Resolves keyword."""
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    db.set_issue_classification(bindings.issue_key, "bug")
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        body = "## Repro\nrepro\n\n## Cause\napp/module.py:1 — cause\n\n## Fix\nfix\n\n## Verification\nran tests\n"
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"title": "fix: x", "body": body}, _ctx())
        assert "Fixes #42" in str(exc.value)
    finally:
        _stop_loop(loop, t)


def test_gh_open_pr_refuses_failed_bun_check_before_push_or_pr(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gh_open_pr sends a failing pre-PR check back to the agent without creating a PR."""
    import os

    opened_pr = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal opened_pr
        opened_pr = True
        return httpx.Response(
            201,
            json={
                "number": 7,
                "html_url": "https://github.com/octo/widget/pull/7",
                "head": {"ref": "carter-omp/abc12345/some-issue"},
                "base": {"ref": "main"},
            },
        )

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    db.set_issue_classification(bindings.issue_key, "bug")
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_bun = fakebin / "bun"
    fake_bun.write_text(
        "#!/bin/sh\n"
        'if [ "$1" != "check" ]; then printf "wrong command: %s\\n" "$1" >&2; exit 2; fi\n'
        'printf "TypeError: property missing\\n" >&2\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake_bun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}{os.environ['PATH']}")
    (bindings.workspace.repo_dir / "package.json").write_text(
        json.dumps({"scripts": {"check": "tsc --noEmit"}}) + "\n",
        encoding="utf-8",
    )

    try:
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        body = "## Repro\nrepro\n\n## Cause\napp/module.py:1 — cause\n\n## Fix\nfix\n\n## Verification\nran tests\n\nFixes #42\n"
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"title": "fix: x", "body": body}, _ctx())
    finally:
        _stop_loop(loop, t)

    msg = str(exc.value)
    assert "refusing to open PR" in msg
    assert "`bun check` failed before open PR" in msg
    assert "TypeError: property missing" in msg
    assert not opened_pr
    row = db._conn.execute("SELECT error FROM tool_calls WHERE tool='gh_open_pr' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None
    assert "TypeError: property missing" in row["error"]


def test_gh_open_pr_refuses_failed_bun_run_test_before_push_or_pr(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A red suite aborts PR creation: `bun run test` runs after `bun check`,
    and its failure output comes back to the agent instead of becoming a PR."""
    import os

    opened_pr = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal opened_pr
        opened_pr = True
        return httpx.Response(
            201,
            json={
                "number": 7,
                "html_url": "https://github.com/octo/widget/pull/7",
                "head": {"ref": "carter-omp/abc12345/some-issue"},
                "base": {"ref": "main"},
            },
        )

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    db.set_issue_classification(bindings.issue_key, "bug")
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_bun = fakebin / "bun"
    fake_bun.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "check" ]; then exit 0; fi\n'
        'if [ "$1" = "run" ] && [ "$2" = "test" ]; then\n'
        '    printf "1 fail\\nexpect(received).toBe(expected)\\n" >&2\n'
        "    exit 1\n"
        "fi\n"
        'printf "unexpected bun call: %s\\n" "$*" >&2\n'
        "exit 2\n",
        encoding="utf-8",
    )
    fake_bun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}{os.environ['PATH']}")
    (bindings.workspace.repo_dir / "package.json").write_text(
        json.dumps({"scripts": {"check": "tsc --noEmit", "test": "bun test"}}) + "\n",
        encoding="utf-8",
    )

    try:
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        body = "## Repro\nrepro\n\n## Cause\napp/module.py:1 — cause\n\n## Fix\nfix\n\n## Verification\nran tests\n\nFixes #42\n"
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"title": "fix: x", "body": body}, _ctx())
    finally:
        _stop_loop(loop, t)

    msg = str(exc.value)
    assert "refusing to open PR" in msg
    assert "`bun run test` failed before open PR" in msg
    assert "expect(received).toBe(expected)" in msg
    assert not opened_pr
    row = db._conn.execute("SELECT error FROM tool_calls WHERE tool='gh_open_pr' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None
    assert "expect(received).toBe(expected)" in row["error"]


def test_gh_push_branch_rejects_dirty_worktree(db: Database, tmp_path: Path) -> None:
    """Pre-push gate refuses if the working tree has uncommitted changes."""
    import os
    import subprocess

    # Real upstream + worktree so git status works.
    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="dirty test",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    # Make a proper commit (so the identity gate passes).
    (ws.repo_dir / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "a.txt"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "ok",
        ],
        check=True,
        capture_output=True,
        env=env,
    )
    # Now dirty the worktree — uncommitted edit.
    (ws.repo_dir / "a.txt").write_text("a-modified\n")

    github = GitHubClient("tok", transport=httpx.MockTransport(lambda *_: httpx.Response(500)))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({}, _ctx())
        assert "working tree is dirty" in str(exc.value)
        # Nothing pushed.
        refs = subprocess.run(
            ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert not any(r.startswith("refs/heads/carter-omp/") for r in refs.stdout.splitlines()), refs.stdout
    finally:
        _stop_loop(loop, thread)


def test_gh_push_branch_runs_fix_and_check_before_pushing(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gh_push_branch must run `bun run fix` then `bun check` (when defined)
    before the push reaches the remote. Same gate as `gh_open_pr` so a
    follow-up commit can't break CI."""
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="push gate",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    fix_calls = tmp_path / "fix-calls"
    check_calls = tmp_path / "check-calls"
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_bun = fakebin / "bun"
    fake_bun.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "run" ] && [ "$2" = "fix" ]; then\n'
        f"    printf called >> {fix_calls}\n"
        '    printf "formatted\\n" > src.txt\n'
        "    exit 0\n"
        "fi\n"
        'if [ "$1" = "check" ]; then\n'
        f"    printf called >> {check_calls}\n"
        "    exit 0\n"
        "fi\n"
        'printf "unexpected bun call: %s\\n" "$*" >&2\n'
        "exit 2\n"
    )
    fake_bun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}{os.environ['PATH']}")

    (ws.repo_dir / "package.json").write_text(
        json.dumps({"scripts": {"fix": "...", "check": "..."}}) + "\n",
        encoding="utf-8",
    )
    (ws.repo_dir / "src.txt").write_text("original\n")
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "package.json", "src.txt"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "feat: follow-up",
        ],
        check=True,
        capture_output=True,
        env=env,
    )

    github = GitHubClient("tok", transport=httpx.MockTransport(lambda *_: httpx.Response(500)))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        result = tool.execute({}, _ctx())
    finally:
        _stop_loop(loop, thread)

    # Both gates ran, and fix preceded check (both have one call recorded).
    assert fix_calls.read_text() == "called"
    assert check_calls.read_text() == "called"
    # The formatter's diff was amended into the agent's HEAD commit — no
    # standalone `style:` commit; subject and author are retained.
    log = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "log", "--format=%an <%ae> %s", "-n", "2"],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = log.stdout.strip().splitlines()
    assert lines[0] == "carter_omp-bot <carter_omp-bot@example.invalid> feat: follow-up", lines
    assert lines[1] == "carter_omp-bot <carter_omp-bot@example.invalid> init", lines
    assert (ws.repo_dir / "src.txt").read_text() == "formatted\n"
    # HEAD's tree contains the formatter output (not just the worktree).
    show = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "show", "HEAD:src.txt"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert show.stdout == "formatted\n"
    # And the branch ended up on the remote at the new head.
    assert _text(result).startswith(f"pushed {ws.branch} ")
    refs = subprocess.run(
        ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"refs/heads/{ws.branch}" in refs.stdout.splitlines()


def test_gh_push_branch_force_with_lease_recovers_after_amend(db: Database, tmp_path: Path) -> None:
    """A divergent local history (amended commit) must push successfully.

    Plain `git push` rejects this as non-fast-forward, leaving the agent stuck.
    `--force-with-lease` accepts the rewrite because origin still matches the
    ref we last fetched."""
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="amend recover",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    # First commit + push — fast-forward path.
    (ws.repo_dir / "feature.txt").write_text("original\n")
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "feature.txt"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "feat: original",
        ],
        check=True,
        capture_output=True,
        env=env,
    )

    github = GitHubClient("tok", transport=httpx.MockTransport(lambda *_: httpx.Response(500)))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        tool.execute({}, _ctx())

        # Confirm origin received the original commit.
        first_remote = subprocess.run(
            ["git", "-C", str(bare), "rev-parse", f"refs/heads/{ws.branch}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        # Now amend the commit (simulates an agent reset-author rebase, or a
        # code change applied via `git commit --amend`).
        (ws.repo_dir / "feature.txt").write_text("amended\n")
        subprocess.run(["git", "-C", str(ws.repo_dir), "add", "feature.txt"], check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(ws.repo_dir),
                "-c",
                "user.email=carter_omp-bot@example.invalid",
                "-c",
                "user.name=carter_omp-bot",
                "commit",
                "--amend",
                "--no-edit",
            ],
            check=True,
            capture_output=True,
            env=env,
        )
        new_local = subprocess.run(
            ["git", "-C", str(ws.repo_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert new_local != first_remote, "amend must rewrite the SHA"

        # Second push — divergent. Plain `git push` would reject; we expect success.
        result = tool.execute({}, _ctx())
    finally:
        _stop_loop(loop, thread)

    assert _text(result).startswith(f"pushed {ws.branch} ")
    final_remote = subprocess.run(
        ["git", "-C", str(bare), "rev-parse", f"refs/heads/{ws.branch}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert final_remote == new_local, (final_remote, new_local)


def test_gh_push_branch_aborts_on_failed_bun_check(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing `bun check` aborts the push and leaves the remote untouched."""
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="push aborted",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_bun = fakebin / "bun"
    fake_bun.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "check" ]; then\n'
        '    printf "TypeError: property missing\\n" >&2\n'
        "    exit 1\n"
        "fi\n"
        "exit 0\n"
    )
    fake_bun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}{os.environ['PATH']}")

    (ws.repo_dir / "package.json").write_text(
        json.dumps({"scripts": {"check": "tsc --noEmit"}}) + "\n",
        encoding="utf-8",
    )
    (ws.repo_dir / "feature.txt").write_text("feature\n")
    subprocess.run(
        ["git", "-C", str(ws.repo_dir), "add", "package.json", "feature.txt"], check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "ok",
        ],
        check=True,
        capture_output=True,
        env=env,
    )

    github = GitHubClient("tok", transport=httpx.MockTransport(lambda *_: httpx.Response(500)))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({}, _ctx())
    finally:
        _stop_loop(loop, thread)

    msg = str(exc.value)
    assert "refusing to push" in msg
    assert "`bun check` failed before push" in msg
    assert "TypeError: property missing" in msg
    # The branch must not have reached the remote.
    refs = subprocess.run(
        ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert not any(r.startswith("refs/heads/carter-omp/") for r in refs.stdout.splitlines()), refs.stdout
    # Audit row attributes the failure to gh_push_branch, not gh_open_pr.
    row = db._conn.execute(
        "SELECT tool, error FROM tool_calls WHERE tool='gh_push_branch' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert "TypeError: property missing" in row["error"]


def test_gh_push_branch_skip_capability_bypasses_failing_bun_check(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SKIP_CHECKS capability bypasses a failing `bun check` and pushes anyway.

    Models the scenario where `main` itself is broken (e.g. an unrelated
    formatter/typecheck failure) and the agent has verified that the
    failure is pre-existing — re-running the gate forever would never
    succeed.
    """
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="skip checks",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    bun_invocations = fakebin / "bun.log"
    fake_bun = fakebin / "bun"
    fake_bun.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{bun_invocations}"\n'
        # Both `fix` and `check` would fail — but skip_checks must short-circuit
        # so this script is never invoked for them.
        "exit 1\n"
    )
    fake_bun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}{os.environ['PATH']}")

    (ws.repo_dir / "package.json").write_text(
        json.dumps({"scripts": {"fix": "ruff format", "check": "tsc --noEmit"}}) + "\n",
        encoding="utf-8",
    )
    (ws.repo_dir / "feature.txt").write_text("feature\n")
    subprocess.run(
        ["git", "-C", str(ws.repo_dir), "add", "package.json", "feature.txt"], check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "ok",
        ],
        check=True,
        capture_output=True,
        env=env,
    )

    github = GitHubClient("tok", transport=httpx.MockTransport(lambda *_: httpx.Response(500)))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        from dataclasses import replace

        bindings = replace(bindings, capabilities=bindings.capabilities | {Capability.SKIP_CHECKS})
        tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        result = tool.execute({}, _ctx())
    finally:
        _stop_loop(loop, thread)

    assert "pushed" in result
    assert "pre-push checks skipped" in result
    # Bun was never invoked — both `fix` and `check` were short-circuited.
    assert not bun_invocations.exists(), bun_invocations.read_text()
    # The branch DID reach the remote.
    refs = subprocess.run(
        ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert any(r.startswith("refs/heads/carter-omp/") for r in refs.stdout.splitlines()), refs.stdout
    # Audit row records the skip.
    rows = db._conn.execute(
        "SELECT tool, result_json FROM tool_calls WHERE tool='gh_push_branch' ORDER BY id"
    ).fetchall()
    skipped = [json.loads(r["result_json"] or "{}") for r in rows]
    assert any(s.get("skipped") == "bun_run_fix" for s in skipped)
    assert any(s.get("skipped") == "bun_check" for s in skipped)


def test_gh_push_branch_skip_capability_still_refuses_dirty_worktree(db: Database, tmp_path: Path) -> None:
    """SKIP_CHECKS capability MUST still refuse when there are uncommitted changes —
    we never let uncommitted diff leak into a remote ref."""
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="dirty",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    # package.json declares scripts.fix so the dirty-tree gate inside
    # _run_pre_publish_bun_fix actually runs (the helper short-circuits to
    # a no-op when there is no scripts.fix entry).
    (ws.repo_dir / "package.json").write_text(
        json.dumps({"scripts": {"fix": "ruff format"}}) + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "package.json"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "wip",
        ],
        check=True,
        capture_output=True,
        env=env,
    )
    # Now leave an uncommitted edit on disk.
    (ws.repo_dir / "dirty.txt").write_text("uncommitted\n")

    github = GitHubClient("tok", transport=httpx.MockTransport(lambda *_: httpx.Response(500)))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({}, _ctx())
    finally:
        _stop_loop(loop, thread)

    msg = str(exc.value)
    assert "dirty worktree" in msg
    # Branch did NOT reach the remote.
    refs = subprocess.run(
        ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert not any(r.startswith("refs/heads/carter-omp/") for r in refs.stdout.splitlines()), refs.stdout


def test_gh_open_pr_runs_fix_then_check_and_amends_formatter_diff(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gh_open_pr runs `bun run fix`, amends any diff into HEAD, then runs `bun check`."""
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="fix runs before check",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    # The fake bun:
    #   `bun run fix` → rewrite src.txt and emit a small marker the test asserts on
    #   `bun check`   → exit 0
    #   anything else → fail
    fix_calls = tmp_path / "fix-calls"
    check_calls = tmp_path / "check-calls"
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_bun = fakebin / "bun"
    fake_bun.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "run" ] && [ "$2" = "fix" ]; then\n'
        f"    printf called >> {fix_calls}\n"
        '    printf "formatted\\n" > src.txt\n'
        "    exit 0\n"
        "fi\n"
        'if [ "$1" = "check" ]; then\n'
        f"    printf called >> {check_calls}\n"
        "    exit 0\n"
        "fi\n"
        'printf "unexpected bun call: %s\\n" "$*" >&2\n'
        "exit 2\n"
    )
    fake_bun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}{os.environ['PATH']}")

    (ws.repo_dir / "package.json").write_text(
        json.dumps({"scripts": {"fix": "...", "check": "..."}}) + "\n",
        encoding="utf-8",
    )
    (ws.repo_dir / "src.txt").write_text("original\n")
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "package.json", "src.txt"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "feat: initial change",
        ],
        check=True,
        capture_output=True,
        env=env,
    )

    opened_pr: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        opened_pr["url"] = str(request.url)
        return httpx.Response(
            201,
            json={
                "number": 7,
                "html_url": "https://github.com/octo/widget/pull/7",
                "head": {"ref": ws.branch},
                "base": {"ref": "main"},
                "state": "open",
            },
        )

    github = GitHubClient("tok", transport=httpx.MockTransport(handler))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        # `bug` is an auto-publish class; this test covers the fix/check/amend
        # mechanics, not the implementation-authorization gate.
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        body = "## Repro\nrepro\n\n## Cause\napp/module.py:1 — cause\n\n## Fix\nfix\n\n## Verification\nran tests\n\nFixes #42\n"
        result = tool.execute({"title": "fix: x", "body": body}, _ctx())
    finally:
        _stop_loop(loop, thread)

    # Both bun stages ran, and fix preceded check.
    assert fix_calls.read_text() == "called"
    assert check_calls.read_text() == "called"
    # The formatter diff was amended into HEAD — subject and author retained,
    # no standalone "style:" commit, and HEAD's tree holds the formatted file.
    log = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "log", "--format=%an|%ae|%s", "-2"],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = log.stdout.strip().splitlines()
    assert lines[0] == "carter_omp-bot|carter_omp-bot@example.invalid|feat: initial change"
    assert lines[1].endswith("|init")
    show = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "show", "HEAD:src.txt"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert show.stdout == "formatted\n"
    # Worktree is clean again (gate before push would have rejected otherwise).
    status = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert status.stdout == ""
    # The PR actually opened.
    assert "opened #7" in result
    assert opened_pr["url"].endswith("/repos/octo/widget/pulls")
    refs = subprocess.run(
        ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"refs/heads/{ws.branch}" in refs.stdout.splitlines()


def test_gh_open_pr_skip_capability_bypasses_failing_bun_run_test(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SKIP_CHECKS capability bypasses the suite alongside fix/check.

    Models pre-existing breakage on `main`: every bun stage would fail, yet the
    PR opens and each skipped gate is recorded in the audit trail.
    """
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="skip checks bypasses tests",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    bun_invocations = fakebin / "bun.log"
    fake_bun = fakebin / "bun"
    fake_bun.write_text(f'#!/bin/sh\necho "$@" >> "{bun_invocations}"\nexit 1\n', encoding="utf-8")
    fake_bun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}{os.environ['PATH']}")

    (ws.repo_dir / "package.json").write_text(
        json.dumps({"scripts": {"fix": "biome", "check": "tsc --noEmit", "test": "bun test"}}) + "\n",
        encoding="utf-8",
    )
    (ws.repo_dir / "feature.txt").write_text("feature\n")
    subprocess.run(
        ["git", "-C", str(ws.repo_dir), "add", "package.json", "feature.txt"], check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "fix: something",
        ],
        check=True,
        capture_output=True,
        env=env,
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={
                "number": 7,
                "html_url": "https://github.com/octo/widget/pull/7",
                "head": {"ref": ws.branch},
                "base": {"ref": "main"},
                "state": "open",
            },
        )

    github = GitHubClient("tok", transport=httpx.MockTransport(handler))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        body = "## Repro\nrepro\n\n## Cause\napp/module.py:1 — cause\n\n## Fix\nfix\n\n## Verification\n`bun run test` red on main\n\nFixes #42\n"
        from dataclasses import replace

        bindings = replace(bindings, capabilities=bindings.capabilities | {Capability.SKIP_CHECKS})
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        result = tool.execute({"title": "fix: x", "body": body}, _ctx())
    finally:
        _stop_loop(loop, thread)

    assert "opened #7" in result
    # No bun stage ran at all — fix, check and test were all short-circuited.
    assert not bun_invocations.exists(), bun_invocations.read_text()
    rows = db._conn.execute("SELECT result_json FROM tool_calls WHERE tool='gh_open_pr' ORDER BY id").fetchall()
    skipped = [json.loads(r["result_json"] or "{}") for r in rows]
    assert any(s.get("skipped") == "bun_run_fix" for s in skipped)
    assert any(s.get("skipped") == "bun_check" for s in skipped)
    assert any(s.get("skipped") == "bun_run_test" for s in skipped)


def test_gh_open_pr_refuses_dirty_worktree_before_fix(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-existing uncommitted edit MUST cause gh_open_pr (and gh_push_branch)
    to refuse BEFORE `bun run fix` runs — otherwise `git add -A` after fix
    would silently amend the unrelated edit into the agent's HEAD commit
    and ship it in the PR."""
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="dirty before fix",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    # `bun run fix` is a no-op; `bun check` would also pass. The bug being
    # tested is the staging order, not the formatter's behavior.
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_bun = fakebin / "bun"
    fake_bun.write_text("#!/bin/sh\nexit 0\n")
    fake_bun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}{os.environ['PATH']}")

    # Commit a clean package.json + tracked source; then leave an UNRELATED
    # uncommitted edit sitting in the worktree (the kind of thing the agent
    # forgot to commit).
    (ws.repo_dir / "package.json").write_text(
        json.dumps({"scripts": {"fix": "...", "check": "..."}}) + "\n",
        encoding="utf-8",
    )
    (ws.repo_dir / "src.txt").write_text("clean\n")
    subprocess.run(
        ["git", "-C", str(ws.repo_dir), "add", "package.json", "src.txt"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "feat: committed work",
        ],
        check=True,
        capture_output=True,
        env=env,
    )
    head_before = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    # Now plant the stowaway edit that the agent forgot.
    (ws.repo_dir / "src.txt").write_text("STOWAWAY uncommitted edit\n")

    github = GitHubClient("tok", transport=httpx.MockTransport(lambda *_: httpx.Response(500)))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        push_tool = next(x for x in build(bindings) if x.name == "gh_push_branch")
        with pytest.raises(RpcCommandError) as exc:
            push_tool.execute({}, _ctx())
        assert "dirty worktree" in str(exc.value).lower()

        pr_tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        body = "## Repro\nr\n\n## Cause\napp/module.py:1 — c\n\n## Fix\nf\n\n## Verification\nv\n\nFixes #42\n"
        with pytest.raises(RpcCommandError) as exc2:
            pr_tool.execute({"title": "fix: x", "body": body}, _ctx())
        assert "dirty worktree" in str(exc2.value).lower()
    finally:
        _stop_loop(loop, thread)

    # HEAD is unchanged: the unrelated edit was NEVER committed.
    head_after = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head_after == head_before
    # The stowaway edit is still sitting uncommitted in the worktree.
    status = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "src.txt" in status.stdout
    # Origin's carter-omp/* branch was never created — push refused before reaching the network.
    refs = subprocess.run(
        ["git", "-C", str(bare), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert not any(r.startswith("refs/heads/carter-omp/") for r in refs.stdout.splitlines())


def test_gh_open_pr_skips_fix_when_no_script(db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No `scripts.fix` entry → fix stage is a no-op even if `scripts.check` exists."""
    import os
    import subprocess

    bare = tmp_path / "upstream.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "carter_omp-bot",
        "GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "GIT_COMMITTER_NAME": "carter_omp-bot",
        "GIT_COMMITTER_EMAIL": "carter_omp-bot@example.invalid",
    }
    subprocess.run(["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("init\n")
    for cmd in (
        ["git", "-C", str(seed), "add", "."],
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "init",
        ],
        ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
        ["git", "-C", str(seed), "push", "origin", "main"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, env=env)

    from carter_omp.sandbox import SandboxManager

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="no fix script",
        clone_url=str(bare),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    fix_calls = tmp_path / "fix-calls"
    check_calls = tmp_path / "check-calls"
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_bun = fakebin / "bun"
    fake_bun.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "run" ] && [ "$2" = "fix" ]; then\n'
        f"    printf called >> {fix_calls}\n"
        "    exit 0\n"
        "fi\n"
        'if [ "$1" = "check" ]; then\n'
        f"    printf called >> {check_calls}\n"
        "    exit 0\n"
        "fi\n"
        "exit 2\n"
    )
    fake_bun.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}{os.environ['PATH']}")

    (ws.repo_dir / "package.json").write_text(
        json.dumps({"scripts": {"check": "..."}}) + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(ws.repo_dir), "add", "package.json"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(ws.repo_dir),
            "-c",
            "user.email=carter_omp-bot@example.invalid",
            "-c",
            "user.name=carter_omp-bot",
            "commit",
            "-m",
            "feat: x",
        ],
        check=True,
        capture_output=True,
        env=env,
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={
                "number": 7,
                "html_url": "https://github.com/octo/widget/pull/7",
                "head": {"ref": ws.branch},
                "base": {"ref": "main"},
                "state": "open",
            },
        )

    github = GitHubClient("tok", transport=httpx.MockTransport(handler))
    loop, thread = _make_loop_in_background()
    try:
        bindings = ToolBindings(
            db=db,
            github=github,
            git_transport=LocalGitTransport(token=None),
            repo=_stub_repo(),
            issue=IssueInfo(
                repo="octo/widget",
                number=42,
                title="t",
                body="",
                state="open",
                author="alice",
                labels=(),
                is_pull_request=False,
            ),
            workspace=ws,
            loop=loop,
            author_name="carter_omp-bot",
            author_email="carter_omp-bot@example.invalid",
            capabilities=ALL_CAPS,
        )
        db.upsert_issue(
            key=bindings.issue_key,
            repo="octo/widget",
            number=42,
            state="reproducing",
            branch=ws.branch,
            session_dir=str(ws.session_dir),
        )
        db.set_issue_classification(bindings.issue_key, "bug")
        # The run owns the PR it just opened: re-mint so review requests and
        # replies on that thread clear the proxy's thread check (issue #14).
        refreshes: list[tuple[str | None, int | None]] = []
        object.__setattr__(bindings, "refresh_run_token", lambda branch, pr: refreshes.append((branch, pr)))
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        body = "## Repro\nrepro\n\n## Cause\napp/module.py:1 — cause\n\n## Fix\nfix\n\n## Verification\nran tests\n\nFixes #42\n"
        result = tool.execute({"title": "fix: x", "body": body}, _ctx())
    finally:
        _stop_loop(loop, thread)

    assert not fix_calls.exists()
    assert check_calls.read_text() == "called"
    assert "opened #7" in result
    assert refreshes == [(None, 7)]


# -------- gh_post_comment + question auto-close ---------------------------


def _stub_settings(*, enabled: bool = True, hours: float = 4.0):
    """Construct a Settings stub with question_autoclose knobs only.

    `model_construct` skips field validation, which lets us avoid wiring up
    every required env var just to set the autoclose fields a test needs.
    """
    from pydantic import SecretStr

    from carter_omp.config import Settings

    return Settings.model_construct(
        github_token=None,
        github_webhook_secret=SecretStr("x"),
        bot_login="carter_omp-bot",
        git_author_email="bot@example.invalid",
        repo_allowlist_raw="octo/widget",
        github_proxy_url="http://proxy.invalid",
        github_proxy_hmac_key=SecretStr("k" * 32),
        question_autoclose_enabled=enabled,
        question_autoclose_hours=hours,
        question_autoclose_scan_seconds=60.0,
    )


def _question_handler(captured: dict[str, Any]):
    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={"id": 4242, "user": {"login": "carter_omp-bot"}, "body": "x", "created_at": "t"},
        )

    return handler


def test_gh_post_comment_appends_suffix_and_schedules_for_question(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}
    transport = httpx.MockTransport(_question_handler(captured))
    bindings, loop, t = _bindings(db, tmp_path, transport)
    db.set_issue_classification(bindings.issue_key, "question")
    bindings = ToolBindings(
        db=bindings.db,
        github=bindings.github,
        git_transport=bindings.git_transport,
        repo=bindings.repo,
        issue=bindings.issue,
        workspace=bindings.workspace,
        loop=bindings.loop,
        author_name=bindings.author_name,
        author_email=bindings.author_email,
        settings=_stub_settings(),
        capabilities=ALL_CAPS,
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        tool.execute({"body": "Here's the answer"}, _ctx())
    finally:
        _stop_loop(loop, t)

    body = captured["body"]["body"]
    assert body.startswith("Here's the answer")
    # Suffix appended exactly once.
    assert body.count("react 👎") == 1
    assert "auto-close in 4 hours" in body
    row = db.get_pending_closure(bindings.issue_key)
    assert row is not None
    assert row.state == "pending"
    assert row.comment_id == 4242
    # `_stub_issue()` opens the issue as `alice`.
    assert row.issue_author == "alice"


def test_gh_post_comment_skips_suffix_for_non_question(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}
    transport = httpx.MockTransport(_question_handler(captured))
    bindings, loop, t = _bindings(db, tmp_path, transport)
    db.set_issue_classification(bindings.issue_key, "bug")
    bindings = ToolBindings(
        db=bindings.db,
        github=bindings.github,
        git_transport=bindings.git_transport,
        repo=bindings.repo,
        issue=bindings.issue,
        workspace=bindings.workspace,
        loop=bindings.loop,
        author_name=bindings.author_name,
        author_email=bindings.author_email,
        settings=_stub_settings(),
        capabilities=ALL_CAPS,
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        tool.execute({"body": "Here's the diagnosis"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert captured["body"] == {"body": "Here's the diagnosis"}
    assert db.get_pending_closure(bindings.issue_key) is None


def test_gh_post_comment_skips_suffix_when_target_differs_from_origin(db: Database, tmp_path: Path) -> None:
    """Posting to a different `number` (e.g. cross-issue reply) must not schedule."""
    captured: dict[str, Any] = {}
    transport = httpx.MockTransport(_question_handler(captured))
    bindings, loop, t = _bindings(db, tmp_path, transport)
    db.set_issue_classification(bindings.issue_key, "question")
    bindings = ToolBindings(
        db=bindings.db,
        github=bindings.github,
        git_transport=bindings.git_transport,
        repo=bindings.repo,
        issue=bindings.issue,
        workspace=bindings.workspace,
        loop=bindings.loop,
        author_name=bindings.author_name,
        author_email=bindings.author_email,
        settings=_stub_settings(),
        capabilities=ALL_CAPS,
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        tool.execute({"body": "see other issue", "number": 99}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert captured["body"] == {"body": "see other issue"}
    assert db.get_pending_closure(bindings.issue_key) is None


def test_gh_post_comment_skips_suffix_when_feature_disabled(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}
    transport = httpx.MockTransport(_question_handler(captured))
    bindings, loop, t = _bindings(db, tmp_path, transport)
    db.set_issue_classification(bindings.issue_key, "question")
    bindings = ToolBindings(
        db=bindings.db,
        github=bindings.github,
        git_transport=bindings.git_transport,
        repo=bindings.repo,
        issue=bindings.issue,
        workspace=bindings.workspace,
        loop=bindings.loop,
        author_name=bindings.author_name,
        author_email=bindings.author_email,
        settings=_stub_settings(enabled=False),
        capabilities=ALL_CAPS,
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        tool.execute({"body": "Here's the answer"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert captured["body"] == {"body": "Here's the answer"}
    assert db.get_pending_closure(bindings.issue_key) is None


class _RecordingReleaseTransport(LocalGitTransport):
    """Local release transport that records publication attempts."""

    __slots__ = ("calls",)

    def __init__(self) -> None:
        super().__init__(token=None)
        self.calls: list[dict[str, Any]] = []

    def push_release(
        self,
        *,
        repo: str,
        workspace_key: str,
        repo_dir: Path,
        branch: str,
        tag: str,
        expected_head: str,
        slot_uid: int | None = None,
    ) -> PushResult:
        self.calls.append(
            {
                "repo": repo,
                "workspace_key": workspace_key,
                "repo_dir": repo_dir,
                "branch": branch,
                "tag": tag,
                "expected_head": expected_head,
                "slot_uid": slot_uid,
            }
        )
        return super().push_release(
            repo=repo,
            workspace_key=workspace_key,
            repo_dir=repo_dir,
            branch=branch,
            tag=tag,
            expected_head=expected_head,
            slot_uid=slot_uid,
        )


def _release_git(*args: str, cwd: Path | None = None) -> str:
    command = ["git"]
    if cwd is not None:
        command.extend(["-C", str(cwd)])
    command.extend(args)
    proc = subprocess.run(command, check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _release_bindings(
    db: Database,
    tmp_path: Path,
    settings: Settings,
    *,
    subject: str = "chore: bump version to 1.2.3",
    author_name: str = "carter_omp-bot",
    author_email: str = "carter_omp-bot@example.invalid",
    dirty: bool = False,
    remote_tag_sha: str | None = None,
    create_fix: bool = True,
) -> tuple[
    ToolBindings,
    asyncio.AbstractEventLoop,
    threading.Thread,
    _RecordingReleaseTransport,
    str,
    Path,
]:
    bare = tmp_path / "release-origin.git"
    seed = tmp_path / "release-seed"
    _release_git("init", "--bare", "--initial-branch=main", str(bare))
    _release_git("init", "--initial-branch=main", str(seed))
    (seed / "README.md").write_text("release\n", encoding="utf-8")
    _release_git("add", "README.md", cwd=seed)
    _release_git(
        "-c",
        "user.name=release-owner",
        "-c",
        "user.email=release-owner@example.invalid",
        "commit",
        "-m",
        "chore: bump version to 1.2.3",
        cwd=seed,
    )
    expected_sha = _release_git("rev-parse", "HEAD", cwd=seed)
    _release_git("remote", "add", "origin", str(bare), cwd=seed)
    _release_git("push", "origin", "main", f"{expected_sha}:refs/tags/v1.2.3", cwd=seed)

    root = tmp_path / "release-workspace"
    root.mkdir()
    repo_dir = root / "repo"
    _release_git("clone", "--branch", "main", str(bare), str(repo_dir))
    _release_git("config", "user.name", "carter_omp-bot", cwd=repo_dir)
    _release_git("config", "user.email", "carter_omp-bot@example.invalid", cwd=repo_dir)
    if create_fix:
        (repo_dir / "fix.txt").write_text("fixed\n", encoding="utf-8")
        _release_git("add", "fix.txt", cwd=repo_dir)
        _release_git(
            "-c",
            f"user.name={author_name}",
            "-c",
            f"user.email={author_email}",
            "commit",
            "-m",
            subject,
            cwd=repo_dir,
        )
    if dirty:
        (repo_dir / "fix.txt").write_text("uncommitted\n", encoding="utf-8")

    session_dir = root / ".omp-session-v1.2.3"
    context_dir = root / "context"
    artifacts_dir = root / "artifacts"
    for directory in (session_dir, context_dir, context_dir / "repro", artifacts_dir):
        directory.mkdir(parents=True, exist_ok=True)
    workspace = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=session_dir,
        context_dir=context_dir,
        artifacts_dir=artifacts_dir,
        branch="main",
        repo_full_name="octo/widget",
        issue_number="release",
    )
    key = "octo/widget#v1.2.3"
    db.upsert_release(
        repo="octo/widget",
        tag="v1.2.3",
        version="1.2.3",
        current_sha=expected_sha,
        session_dir=str(session_dir),
    )
    db.bump_release_round(key, failed_sha=expected_sha)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/git/ref/tags/v1.2.3":
            return httpx.Response(
                200,
                json={
                    "object": {
                        "type": "commit",
                        "sha": expected_sha if remote_tag_sha is None else remote_tag_sha,
                    }
                },
            )
        return httpx.Response(500, json={"message": f"unexpected {request.url.path}"})

    loop, thread = _make_loop_in_background()
    transport = _RecordingReleaseTransport()
    release = ReleaseToolContext(
        repo="octo/widget",
        tag="v1.2.3",
        version="1.2.3",
        key=key,
        expected_sha=expected_sha,
        default_branch="main",
    )
    bindings = ToolBindings(
        db=db,
        github=GitHubClient("token", transport=httpx.MockTransport(handler)),
        git_transport=transport,
        repo=RepoInfo(
            full_name="octo/widget",
            default_branch="main",
            clone_url=str(bare),
            private=False,
        ),
        issue=None,
        workspace=workspace,
        loop=loop,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
        settings=settings,
        abort=AbortController(),
        release=release,
        capabilities=RELEASE_CAPS,
    )
    return bindings, loop, thread, transport, expected_sha, bare


def test_release_retag_refuses_dirty_tree(db: Database, tmp_path: Path, settings: Settings) -> None:
    bindings, loop, thread, transport, _, _ = _release_bindings(db, tmp_path, settings, dirty=True)
    try:
        tool = next(item for item in build(bindings) if item.name == "release_retag")
        with pytest.raises(RpcCommandError, match="working tree is dirty"):
            tool.execute({"summary": "fixed release"}, _ctx())
    finally:
        _stop_loop(loop, thread)
    assert transport.calls == []


def test_release_retag_requires_release_subject_prefix(db: Database, tmp_path: Path, settings: Settings) -> None:
    bindings, loop, thread, transport, _, _ = _release_bindings(
        db,
        tmp_path,
        settings,
        subject="fix(ci): repair release",
    )
    try:
        tool = next(item for item in build(bindings) if item.name == "release_retag")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"summary": "fixed release"}, _ctx())
    finally:
        _stop_loop(loop, thread)
    assert str(exc.value).startswith("refusing to retag: HEAD subject must start with 'chore: bump version to '")
    assert "#2564" in str(exc.value)
    assert transport.calls == []


def test_release_retag_refuses_wrong_author(db: Database, tmp_path: Path, settings: Settings) -> None:
    bindings, loop, thread, transport, _, _ = _release_bindings(
        db,
        tmp_path,
        settings,
        author_name="wrong",
        author_email="wrong@example.invalid",
    )
    try:
        tool = next(item for item in build(bindings) if item.name == "release_retag")
        with pytest.raises(RpcCommandError, match="commit author identity mismatch"):
            tool.execute({"summary": "fixed release"}, _ctx())
    finally:
        _stop_loop(loop, thread)
    assert transport.calls == []


def test_release_retag_refuses_remote_tag_drift(db: Database, tmp_path: Path, settings: Settings) -> None:
    bindings, loop, thread, transport, _, _ = _release_bindings(
        db,
        tmp_path,
        settings,
        remote_tag_sha="human-retagged-sha",
    )
    try:
        tool = next(item for item in build(bindings) if item.name == "release_retag")
        with pytest.raises(RpcCommandError, match="tag moved remotely"):
            tool.execute({"summary": "fixed release"}, _ctx())
    finally:
        _stop_loop(loop, thread)
    assert transport.calls == []


def test_release_retag_atomically_publishes_and_awaits_ci(db: Database, tmp_path: Path, settings: Settings) -> None:
    bindings, loop, thread, transport, expected_sha, bare = _release_bindings(db, tmp_path, settings)
    new_head = _release_git("rev-parse", "HEAD", cwd=bindings.workspace.repo_dir)
    assert new_head != expected_sha
    try:
        tool = next(item for item in build(bindings) if item.name == "release_retag")
        result = tool.execute({"summary": "fixed the failing check"}, _ctx())
    finally:
        _stop_loop(loop, thread)

    # Text, not a bare dict: a dict normalizes to a payload with no `content`
    # block, so the agent would see an empty tool result.
    assert isinstance(result, str)
    assert f"to {new_head[:12]}" in result
    assert "v1.2.3" in result
    assert "awaiting CI" in result
    assert len(transport.calls) == 1
    assert transport.calls[0]["workspace_key"] == "octo__widget__release"
    row = db.get_release("octo/widget#v1.2.3")
    assert row is not None
    assert row.state == "awaiting_ci"
    assert row.current_sha == new_head
    assert _release_git("--git-dir", str(bare), "rev-parse", "refs/heads/main") == new_head
    assert _release_git("--git-dir", str(bare), "rev-parse", "refs/tags/v1.2.3") == new_head


def test_abort_task_marks_release_failed(db: Database, tmp_path: Path, settings: Settings) -> None:
    bindings, loop, thread, _, _, _ = _release_bindings(
        db,
        tmp_path,
        settings,
        create_fix=False,
    )
    try:
        tool = next(item for item in build(bindings) if item.name == "abort_task")
        assert tool.execute({"reason": "runner credentials require human repair"}, _ctx()) == "aborted"
    finally:
        _stop_loop(loop, thread)

    row = db.get_release("octo/widget#v1.2.3")
    assert row is not None
    assert row.state == "failed"
    assert row.last_error == "runner credentials require human repair"
    assert bindings.abort is not None and bindings.abort.triggered


def test_release_status_and_job_log_are_scoped_to_expected_sha(
    db: Database, tmp_path: Path, settings: Settings
) -> None:
    expected_sha = "a" * 40
    seen: list[tuple[str, str]] = []
    log_lines = [f"line-{index}" for index in range(1005)]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.url.query.decode()))
        if request.url.path == "/repos/octo/widget/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 10,
                            "name": "CI",
                            "event": "push",
                            "status": "completed",
                            "conclusion": "failure",
                            "head_branch": "main",
                            "head_sha": expected_sha,
                            "html_url": "https://example.invalid/runs/10",
                            "run_attempt": 1,
                        }
                    ]
                },
            )
        if request.url.path == "/repos/octo/widget/actions/runs/10/jobs":
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 20,
                            "run_id": 10,
                            "name": "check",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": "https://example.invalid/jobs/20",
                            "steps": [
                                {"name": "install", "conclusion": "success"},
                                {"name": "bun check", "conclusion": "failure"},
                            ],
                        }
                    ]
                },
            )
        if request.url.path == "/repos/octo/widget/actions/jobs/20/logs":
            return httpx.Response(200, text="\n".join(log_lines))
        return httpx.Response(500, json={"message": f"unexpected {request.url.path}"})

    workspace = _stub_workspace(tmp_path)
    workspace.branch = "main"
    workspace.issue_number = "release"
    key = "octo/widget#v1.2.3"
    db.upsert_release(
        repo="octo/widget",
        tag="v1.2.3",
        version="1.2.3",
        current_sha=expected_sha,
        session_dir=str(workspace.session_dir),
    )
    loop, thread = _make_loop_in_background()
    bindings = ToolBindings(
        db=db,
        github=GitHubClient("token", transport=httpx.MockTransport(handler)),
        git_transport=LocalGitTransport(token=None),
        repo=_stub_repo(),
        issue=None,
        workspace=workspace,
        loop=loop,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
        settings=settings,
        release=ReleaseToolContext(
            repo="octo/widget",
            tag="v1.2.3",
            version="1.2.3",
            key=key,
            expected_sha=expected_sha,
            default_branch="main",
        ),
        capabilities=ALL_CAPS,
    )
    try:
        status_tool = next(item for item in build(bindings) if item.name == "release_ci_status")
        log_tool = next(item for item in build(bindings) if item.name == "release_job_log")
        status = json.loads(_text(status_tool.execute({}, _ctx())))
        log_tail = log_tool.execute({"job_id": 20, "tail_lines": 5000}, _ctx())
    finally:
        _stop_loop(loop, thread)

    assert status["sha"] == expected_sha
    assert status["runs"][0]["failed_jobs"][0]["failed_steps"] == ["bun check"]
    assert seen[0] == (
        "/repos/octo/widget/actions/runs",
        f"head_sha={expected_sha}&per_page=100",
    )
    assert _text(log_tail).splitlines() == log_lines[-1000:]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (("package.json", "bun.lock"), ("bun", "install", "--frozen-lockfile", "--ignore-scripts")),
        (("package.json", "bun.lockb"), ("bun", "install", "--frozen-lockfile", "--ignore-scripts")),
        (("package.json", "package-lock.json"), ("bun", "install", "--ignore-scripts")),
        (("package.json", "yarn.lock"), ("bun", "install", "--ignore-scripts")),
        (("package.json",), None),
        (("bun.lock",), None),
    ],
)
def test_install_command_picks_the_lockfile_install(
    tmp_path: Path, files: tuple[str, ...], expected: tuple[str, ...] | None
) -> None:
    """Bun imports npm/yarn/pnpm lockfiles, so one installer covers every JS
    repo the sandbox serves. An npm repo used to get no install at all, so its
    own `check` script died at the first binary (`prettier: command not found`
    → exit 127) and every push was refused."""
    for name in files:
        (tmp_path / name).write_text("{}", encoding="utf-8")

    picked = host_tools._install_command(tmp_path)

    assert (picked[0] if picked else None) == expected


def test_ensure_workspace_dependencies_installs_for_npm_repo_and_cleans_lockfile(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Importing an npm lockfile makes bun write `bun.lock`; it must not be left
    behind as an untracked change for the pre-publish dirty check."""
    import subprocess

    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    repo_dir = bindings.workspace.repo_dir
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "package.json").write_text('{"name":"x"}', encoding="utf-8")
    (repo_dir / "package-lock.json").write_text("{}", encoding="utf-8")
    captured: list[tuple[str, ...]] = []

    def fake_run_repo_command(
        _b: ToolBindings, cmd: list[str] | tuple[str, ...], *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        captured.append(tuple(cmd))
        (repo_dir / "bun.lock").write_text("{}", encoding="utf-8")
        return subprocess.CompletedProcess(list(cmd), 0, "820 packages installed", "")

    monkeypatch.setattr(host_tools, "_run_repo_command", fake_run_repo_command)
    try:
        host_tools.ensure_workspace_dependencies(bindings)
    finally:
        _stop_loop(loop, thread)

    assert captured == [("bun", "install", "--ignore-scripts")]
    assert not (repo_dir / "bun.lock").exists()


def test_format_duration_boundaries() -> None:
    assert host_tools._format_duration(0) == "0s"
    assert host_tools._format_duration(42.9) == "42s"
    assert host_tools._format_duration(252) == "4m12s"
    assert host_tools._format_duration(3900) == "1h05m"


def test_run_stats_footer_reports_model_duration_and_cost() -> None:
    """Readers of a bot message can see which model wrote it, how long the run
    had been going, and what it had spent."""
    stats = host_tools.RunStats(model="opencode-go/muse-spark", started_monotonic=time.monotonic() - 30)

    footer = stats.footer()

    assert footer.startswith("\n\n---\n<sub>")
    assert "`opencode-go/muse-spark`" in footer
    assert ("30s" in footer) or ("31s" in footer)
    assert "run `" not in footer  # no run id threaded in: footer renders nothing


def test_run_stats_footer_renders_the_run_id_when_threaded() -> None:
    """A bot message must identify the exact run that wrote it, so a reader can
    match the comment to one run's logs."""
    stats = host_tools.RunStats(
        model="opencode-go/muse-spark", started_monotonic=time.monotonic() - 30, run_id="abc123"
    )

    footer = stats.footer()

    assert "`opencode-go/muse-spark`" in footer
    assert "run `abc123`" in footer


def test_run_stats_accumulates_usage_and_ignores_junk() -> None:
    stats = host_tools.RunStats(model="m", started_monotonic=time.monotonic())
    stats.add_usage({"cost": {"total": 0.0312}, "input": 10, "output": 5})
    stats.add_usage({"cost": {"total": 0.0025}})
    assert stats.cost_usd == pytest.approx(0.0337)
    assert "$0.0337" in stats.footer()

    for junk in (None, {}, {"cost": "nope"}, {"cost": {"total": True}}, {"cost": {"total": None}}):
        stats.add_usage(junk)
    assert stats.cost_usd == pytest.approx(0.0337)


def test_gh_post_comment_appends_run_stats_footer(db: Database, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": 999, "user": {"login": "b"}, "body": "hi", "created_at": "t"})

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    object.__setattr__(
        bindings,
        "stats",
        host_tools.RunStats(model="opencode-go/muse-spark", started_monotonic=time.monotonic()),
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        tool.execute({"body": "Looking into this."}, _ctx())
    finally:
        _stop_loop(loop, t)

    body = captured["body"]["body"]
    assert body.startswith("Looking into this.")
    assert body.rstrip().endswith("</sub>")
    assert "`opencode-go/muse-spark`" in body


def test_format_tokens_boundaries() -> None:
    assert host_tools._format_tokens(842) == "842"
    assert host_tools._format_tokens(62_100) == "62.1k"
    assert host_tools._format_tokens(1_100_000) == "1.1M"


def test_run_stats_footer_reports_tokens_cache_and_fallback() -> None:
    """The footer must say who actually answered (omp switches providers on
    its own), and break spend down by cache bucket."""
    stats = host_tools.RunStats(model="opencode-go/muse-spark", started_monotonic=time.monotonic())
    stats.add_usage(
        {
            "input": 62_100,
            "output": 14_300,
            "cacheRead": 1_100_000,
            "cacheWrite": 84_000,
            "cost": {"total": 0.1832, "cacheRead": 0.0041},
        }
    )
    stats.note_answered_model("openrouter", "deepseek/deepseek-v4.1-flash")

    footer = stats.footer()

    assert "`opencode-go/muse-spark` → `openrouter/deepseek/deepseek-v4.1-flash`" in footer
    assert "$0.1832" in footer
    assert "miss 62.1k" in footer
    assert "out 14.3k" in footer
    assert "cache r 1.1M w 84.0k" in footer
    assert "cache $0.0041" in footer


def test_run_stats_answered_model_ignores_the_configured_one() -> None:
    stats = host_tools.RunStats(model="opencode-go/muse-spark-1.3-contributor", started_monotonic=time.monotonic())

    # The configured model answering is not a fallback.
    stats.note_answered_model("opencode-go", "muse-spark-1.3-contributor")
    assert stats.fallback_model is None

    stats.note_answered_model("openrouter", "deepseek/deepseek-v4.1-flash")
    assert stats.fallback_model == "openrouter/deepseek/deepseek-v4.1-flash"

    # Junk and repeats never overwrite the first observation.
    stats.note_answered_model(None, None)
    stats.note_answered_model("openrouter", "other/model")
    assert stats.fallback_model == "openrouter/deepseek/deepseek-v4.1-flash"


def test_review_body_carries_the_telemetry_footer(db: Database, tmp_path: Path) -> None:
    """PR reviews are bot-authored text too: the review summary must show the
    model, duration and spend, not just issue comments and PR bodies."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": 46,
                "user": {"login": "carter_omp-bot"},
                "body": "ok",
                "state": "COMMENTED",
                "submitted_at": "t",
            },
        )

    bindings, loop, t = _review_bindings(db, tmp_path, httpx.MockTransport(handler))
    object.__setattr__(
        bindings,
        "stats",
        host_tools.RunStats(model="opencode-go/muse-spark-1.3-contributor", started_monotonic=time.monotonic()),
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "submit_pr_review")
        tool.execute({"body": "one correctness note"}, _ctx())
    finally:
        _stop_loop(loop, t)

    body = captured["body"]["body"]
    assert body.startswith("one correctness note")
    assert body.rstrip().endswith("</sub>")
    assert "`opencode-go/muse-spark-1.3-contributor`" in body


def test_footer_suffix_is_empty_outside_a_run() -> None:
    bindings = SimpleNamespace(stats=None)
    assert host_tools._footer_suffix(bindings) == ""  # type: ignore[arg-type]


def test_push_gate_adds_the_coauthor_trailer_hooks_cannot(db: Database, tmp_path: Path, settings: Settings) -> None:
    """A repo that replaces `core.hooksPath` still ships the trailer.

    `personal_website#82` published commits with no `Co-authored-by:` because
    the repo sets `core.hooksPath=.husky/_` (husky), so Git never runs the
    `commit-msg` hook the sandbox installs in the clone. The push is the last
    point where the invariant can be guaranteed, so it is enforced there.
    """
    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    settings.git_coauthor = "Someone Else <someone@example.com>"
    object.__setattr__(bindings, "settings", settings)
    repo = bindings.workspace.repo_dir

    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
        return done.stdout

    try:
        git("init", "-q", "-b", "main")
        git("config", "user.email", "bot@example.com")
        git("config", "user.name", "bot")
        # The bypass under test: our clone hook in `.git/hooks` is ignored.
        git("config", "core.hooksPath", ".husky/_")
        (repo / "a.txt").write_text("a")
        git("add", "-A")
        git("commit", "-q", "-m", "chore: base")
        git("update-ref", "refs/remotes/origin/main", "HEAD")

        (repo / "b.txt").write_text("b")
        git("add", "-A")
        git("commit", "-q", "-m", "feat: no trailer at all")

        host_tools._normalize_unpushed_messages(bindings, {}, tool_name="gh_push_branch")
    finally:
        _stop_loop(loop, thread)

    message = git("log", "-1", "--format=%B")
    assert "Co-authored-by: Someone Else <someone@example.com>" in message
    # Commits that are already on the base branch are not rewritten.
    assert "Co-authored-by" not in git("log", "-1", "--format=%B", "refs/remotes/origin/main")


def test_push_gate_leaves_published_foreign_history_alone(db: Database, tmp_path: Path, settings: Settings) -> None:
    """Only the commits this push publishes are rewritten.

    A branch starting at a PR head someone else authored carries that author's
    commits inside `origin/<base>..HEAD` — `alert3d#1`'s review branch sits on a
    `cursor/…` head. Rewriting those commits (adding our trailer to them) would
    alter work the bot did not write, so the range excludes anything already
    reachable from a remote; the run's own commits are still normalized.
    """
    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    settings.git_coauthor = "Someone Else <someone@example.com>"
    object.__setattr__(bindings, "settings", settings)
    repo = bindings.workspace.repo_dir

    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
        return done.stdout

    try:
        git("init", "-q", "-b", "main")
        git("config", "user.email", "bot@example.com")
        git("config", "user.name", "bot")
        (repo / "a.txt").write_text("a")
        git("add", "-A")
        git("commit", "-q", "-m", "chore: base")
        git("update-ref", "refs/remotes/origin/main", "HEAD")

        # A foreign commit, already published on its own remote branch.
        git("config", "user.email", "cursor@example.com")
        git("config", "user.name", "cursor")
        (repo / "b.txt").write_text("b")
        git("add", "-A")
        git("commit", "-q", "-m", "feat: foreign work")
        git("update-ref", "refs/remotes/origin/topic", "HEAD")
        foreign_sha = git("rev-parse", "HEAD").strip()

        # The run's own unpublished commit.
        git("config", "user.email", "bot@example.com")
        git("config", "user.name", "bot")
        (repo / "c.txt").write_text("c")
        git("add", "-A")
        git("commit", "-q", "-m", "fix: mine, no trailer")

        host_tools._normalize_unpushed_messages(bindings, {}, tool_name="gh_push_branch")
    finally:
        _stop_loop(loop, thread)

    assert "Co-authored-by: Someone Else <someone@example.com>" in git("log", "-1", "--format=%B")
    # The published commit is still the parent of HEAD: untouched, not rewritten
    # into a new SHA carrying our trailer.
    assert git("rev-parse", "HEAD~1").strip() == foreign_sha
    parent_message = git("log", "-1", "--format=%B", "HEAD~1")
    assert "feat: foreign work" in parent_message
    assert "Co-authored-by" not in parent_message


def test_push_gate_excludes_adopted_base_without_remote_cover(db: Database, tmp_path: Path, settings: Settings) -> None:
    """An adopted fork head is judged on the run's commits only.

    A PR head from a fork arrives via `FETCH_HEAD` only: no `origin/*` ref
    reaches it, so the `--not --remotes=origin` exclusion from the earlier
    fix (`alert3d#1`) has nothing to exclude and the identity gate would
    demand the bot's authorship on the human-authored base — the
    `mockingbird#413` refusal this fixes. `adopt_review_workspace` records
    the inherited head in `refs/carter-omp/base/<branch>`; the gate anchors
    there instead.
    """
    from carter_omp.sandbox import _adopted_base_ref

    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    settings.git_coauthor = "Someone Else <someone@example.com>"
    object.__setattr__(bindings, "settings", settings)
    repo = bindings.workspace.repo_dir

    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
        return done.stdout

    try:
        git("init", "-q", "-b", "main")
        git("config", "user.email", "bot@example.com")
        git("config", "user.name", "bot")
        (repo / "a.txt").write_text("a")
        git("add", "-A")
        git("commit", "-q", "-m", "chore: base")
        git("update-ref", "refs/remotes/origin/main", "HEAD")

        # A human-authored base with no remote cover (fork head via FETCH_HEAD).
        git("config", "user.email", "human@example.com")
        git("config", "user.name", "human")
        (repo / "b.txt").write_text("b")
        git("add", "-A")
        git("commit", "-q", "-m", "feat: human base")
        base_sha = git("rev-parse", "HEAD").strip()
        git("update-ref", _adopted_base_ref(bindings.workspace.branch), base_sha)

        # The run's own unpublished commits.
        git("config", "user.email", "bot@example.com")
        git("config", "user.name", "bot")
        (repo / "c.txt").write_text("c")
        git("add", "-A")
        git("commit", "-q", "-m", "fix: mine, no trailer")

        host_tools._normalize_unpushed_messages(bindings, {}, tool_name="gh_push_branch")
    finally:
        _stop_loop(loop, thread)

    assert "Co-authored-by: Someone Else <someone@example.com>" in git("log", "-1", "--format=%B")
    # The adopted base is untouched: same SHA, no trailer appended.
    assert git("rev-parse", "HEAD~1").strip() == base_sha
    parent_message = git("log", "-1", "--format=%B", "HEAD~1")
    assert "feat: human base" in parent_message
    assert "Co-authored-by" not in parent_message


def test_unpushed_range_ignores_stale_adopted_base(db: Database, tmp_path: Path, settings: Settings) -> None:
    """A marker that no longer ancestors HEAD is not honored.

    A rebase may move the branch past the recorded base; anchoring there
    would sweep base-branch history into the scan. The range falls back to
    the remote-reachability form instead.
    """
    from carter_omp.sandbox import _adopted_base_ref

    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(lambda _r: httpx.Response(500)))
    object.__setattr__(bindings, "settings", settings)
    repo = bindings.workspace.repo_dir

    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
        return done.stdout

    try:
        git("init", "-q", "-b", "main")
        git("config", "user.email", "bot@example.com")
        git("config", "user.name", "bot")
        (repo / "a.txt").write_text("a")
        git("add", "-A")
        git("commit", "-q", "-m", "chore: base")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        (repo / "b.txt").write_text("b")
        git("add", "-A")
        git("commit", "-q", "-m", "fix: mine")
        # A stale marker pointing at a side branch, not an ancestor of HEAD.
        git("checkout", "-q", "-b", "side", "HEAD~1")
        (repo / "side.txt").write_text("side")
        git("add", "-A")
        git("commit", "-q", "-m", "feat: unrelated side work")
        side_sha = git("rev-parse", "HEAD").strip()
        git("checkout", "-q", "main")
        git("update-ref", _adopted_base_ref(bindings.workspace.branch), side_sha)

        rev_range = host_tools._unpushed_rev_range(bindings)
    finally:
        _stop_loop(loop, thread)

    assert rev_range == [f"origin/{bindings.repo.default_branch}..HEAD", "--not", "--remotes=origin"]


def test_similar_open_report_merges_a_rewording(db: Database) -> None:
    """#59 and #60 were one gate fault under two titles; the second must merge.

    Exact-title dedupe filed both and dispatched two triage runs.
    """
    db.upsert_issue_index(
        IssueIndexEntry(
            repo="octo/self",
            number=59,
            is_pull_request=False,
            title="[bot-report] gate: gh_push_branch refuses workflow files, splitting bug fix from its enforcement gate",
            body="",
            state="open",
            state_reason="",
            merged_at="",
            author="carter-omp[bot]",
            labels=(),
            comments=0,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
            html_url="https://example/59",
        )
    )

    reworded = "gate: gh_push_branch cannot push workflow files (App lacks Workflows permission)"
    assert host_tools._similar_open_report(db, "octo/self", reworded) == 59
    # A different fault under the same prefix must not merge.
    assert host_tools._similar_open_report(db, "octo/self", "web search providers are all blocked") is None


def test_repo_command_env_omits_model_and_mcp_credentials(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repository-executed code never sees provider or org-MCP credentials.

    The allowlist (not a scrub list) is what makes this hold for credentials
    added later — an unknown provider key cannot leak by omission.
    """
    for key, value in {
        "OPENROUTER_API_KEY": "or-secret",
        "ANTHROPIC_API_KEY": "anthropic-secret",
        "SENTRY_ACCESS_TOKEN": "sentry-secret",
        "BRAVE_API_KEY": "brave-secret",
        "GITHUB_TOKEN": "gh-secret",
        "CARTER_OMP_GH_PROXY_HMAC_KEY": "hmac-secret",
        "SOME_FUTURE_PROVIDER_KEY": "future-secret",
    }.items():
        monkeypatch.setenv(key, value)
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    try:
        env = host_tools._repo_command_env(bindings)
    finally:
        _stop_loop(loop, t)

    for key in (
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "SENTRY_ACCESS_TOKEN",
        "BRAVE_API_KEY",
        "GITHUB_TOKEN",
        "CARTER_OMP_GH_PROXY_HMAC_KEY",
        "SOME_FUTURE_PROVIDER_KEY",
    ):
        assert key not in env, key
    assert env["PATH"]


def test_revise_issue_assessment_records_the_correction(db: Database, tmp_path: Path) -> None:
    """wontfix → bug is a documented correction, not a silent re-label."""
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(200, json=[])
        body = json.loads(request.content)
        return httpx.Response(200, json=[{"name": n} for n in body["labels"]])

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    db.upsert_issue(key=bindings.issue_key, repo="octo/widget", number=42, state="opened")
    db.set_issue_classification(bindings.issue_key, "wontfix")
    try:
        tool = next(x for x in build(bindings) if x.name == "revise_issue_assessment")
        result = tool.execute(
            {
                "primary": "bug",
                "rationale": "the client silently drops the provider error instead of retrying",
                "evidence": "reproduced a 502 then an unhandled KeyError in our response parser",
            },
            _ctx(),
        )
    finally:
        _stop_loop(loop, t)

    assert "revised wontfix" in _text(result)
    assert "bug" in _text(result)
    row = db.get_issue(bindings.issue_key)
    assert row is not None and row.classification == "bug"
    revisions = db.assessment_revisions(bindings.issue_key)
    assert revisions and revisions[0]["old_primary"] == "wontfix" and revisions[0]["new_primary"] == "bug"
    assert ("DELETE", "/repos/octo/widget/issues/42/labels/wontfix") in calls


def test_run_reproduction_executes_and_records_real_output(db: Database, tmp_path: Path) -> None:
    """The transcript comes from the process, not from the model."""
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    subprocess.run(["git", "init", "-q"], cwd=bindings.workspace.repo_dir, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "--allow-empty", "-qm", "init"],
        cwd=bindings.workspace.repo_dir,
        check=True,
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "run_reproduction")
        result = json.loads(_text(tool.execute({"command": "printf 'boom\\n'; exit 3", "title": "boom"}, _ctx())))
    finally:
        _stop_loop(loop, t)

    assert result["exit_code"] == 3
    assert result["timed_out"] is False
    assert "boom" in result["output_tail"]
    assert len(result["head_sha"]) == 40
    transcript = bindings.workspace.root / result["path"]
    assert "exit_code: 3" in transcript.read_text()


def test_post_comment_idempotent_dedupes_a_retry(db: Database, tmp_path: Path) -> None:
    """A retried comment is evidence on the ledger, not a duplicate post."""
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        body = json.loads(request.content)["body"]
        posts.append(body)
        return httpx.Response(
            201,
            json={"id": 7, "body": body, "user": {"login": "bot"}, "created_at": "", "html_url": ""},
        )

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        first = host_tools._post_comment_idempotent(bindings, 42, "hello", logical_prefix="comment")
        second = host_tools._post_comment_idempotent(bindings, 42, "hello", logical_prefix="comment")
    finally:
        _stop_loop(loop, t)

    assert first == (7, False)
    assert second == (7, True)
    assert posts == ["hello"]


def test_require_verification_receipt_blocks_missing_evidence(db: Database, tmp_path: Path) -> None:
    from carter_omp.verification import VerificationPolicy

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    try:
        policy = VerificationPolicy(fast=("ruff",), require_fast=True)
        with pytest.raises(RpcCommandError):
            host_tools._require_verification_receipt(bindings, policy, stage="open PR")
        head, base = host_tools._head_and_base(bindings)
        db.record_verification_receipt(
            issue_key=bindings.issue_key,
            head_sha=head,
            base_sha=base,
            source="policy",
            phases=[{"phase": "fast", "command": "ruff", "exit_code": 0}],
        )
        host_tools._require_verification_receipt(bindings, policy, stage="open PR")
    finally:
        _stop_loop(loop, t)


def _issue_response(number: int, title: str) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "state": "open",
        "user": {"login": "carter_omp-bot"},
        "labels": [],
        "html_url": f"https://github.com/octo/widget/issues/{number}",
    }


def test_gh_create_issue_files_with_the_finding_label(db: Database, tmp_path: Path) -> None:
    """An out-of-scope defect becomes a real issue instead of a lost remark."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(201, json=_issue_response(77, "boom"))

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_create_issue")
        result = tool.execute({"title": "boom", "body": "details"}, _ctx())
    finally:
        _stop_loop(loop, t)

    assert _text(result) == "filed octo/widget#77"
    assert captured["url"].endswith("/repos/octo/widget/issues")
    assert captured["body"]["labels"] == ["carter-omp-finding"]


def test_gh_create_issue_is_capped_per_issue(db: Database, tmp_path: Path) -> None:
    """Three findings per issue; beyond that it is noise on the tracker."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(201, json=_issue_response(100 + calls["n"], f"finding {calls['n']}"))

    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_create_issue")
        for n in range(3):
            tool.execute({"title": f"finding {n}", "body": "details"}, _ctx())
        with pytest.raises(RpcCommandError):
            tool.execute({"title": "finding 4", "body": "details"}, _ctx())
    finally:
        _stop_loop(loop, t)
    assert calls["n"] == 3


def test_gh_open_pr_rejects_a_cause_that_names_no_code(db: Database, tmp_path: Path) -> None:
    """'It's an intentional telemetry signal' is not a cause — nothing fires itself."""
    bindings, loop, t = _bindings(db, tmp_path, httpx.MockTransport(lambda *_: httpx.Response(500)))
    db.set_issue_classification(bindings.issue_key, "bug")
    body = (
        "## Repro\nx\n\n## Cause\nthis error is expected; it is a telemetry signal by design\n\n"
        "## Fix\nf\n\n## Verification\nv\n\nFixes #42\n"
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_open_pr")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"title": "t", "body": body}, _ctx())
        assert "cite the code" in str(exc.value)
    finally:
        _stop_loop(loop, t)


def test_cause_section_accepts_a_file_and_line() -> None:
    from carter_omp.host_tools import _CAUSE_LOCATION_RE, _cause_section

    section = _cause_section("## Repro\nx\n\n## Cause\n`api/geo_layer_sync.py:120` holds one lock\n\n## Fix\nf\n")
    assert _CAUSE_LOCATION_RE.search(section)
    assert _CAUSE_LOCATION_RE.search("web/src/state.ts")
    assert not _CAUSE_LOCATION_RE.search("expected behavior from the upstream API")


def test_filter_drops_comments_on_files_without_a_patch() -> None:
    """GitHub rejects the whole review for one bad anchor — fail closed."""
    from types import SimpleNamespace

    from carter_omp.github_client import PullRequestFileInfo
    from carter_omp.host_tools import _filter_anchorable_comments

    files = [
        PullRequestFileInfo(path="empty.lock", status="added", additions=0, deletions=0, patch=""),
        PullRequestFileInfo(
            path="code.py", status="modified", additions=1, deletions=0, patch="@@ -1,0 +1,1 @@\n+x = 1"
        ),
    ]
    staged = [
        SimpleNamespace(id=1, path="empty.lock", line=1, side="RIGHT", start_line=None, start_side=None, body="x"),
        SimpleNamespace(id=2, path="code.py", line=1, side="RIGHT", start_line=None, start_side=None, body="y"),
    ]
    anchorable, dropped = _filter_anchorable_comments(staged, files)
    assert [c.path for c in anchorable] == ["code.py"]
    assert [c.path for c in dropped] == ["empty.lock"]


# -------- gh_merge_pr ------------------------------------------------------


def _merge_pr_json(
    *, head_sha: str = "abc123", state: str = "open", draft: bool = False, mergeable_state: str = "clean"
) -> dict[str, Any]:
    return {
        "number": 4,
        "html_url": "https://github.com/octo/widget/pull/4",
        "user": {"login": "carter_omp-bot"},
        "head": {"ref": "carter-omp/abc12345/fix", "sha": head_sha, "repo": {"full_name": "octo/widget"}},
        "base": {"ref": "main", "sha": "base999"},
        "state": state,
        "title": "Fix it",
        "body": "body",
        "draft": draft,
        "mergeable": True,
        "mergeable_state": mergeable_state,
    }


def _merge_repo_json(
    *, allow_merge_commit: bool = True, allow_squash_merge: bool = True, allow_rebase_merge: bool = True
) -> dict[str, Any]:
    return {
        "full_name": "octo/widget",
        "default_branch": "main",
        "clone_url": "https://github.com/octo/widget.git",
        "private": False,
        "allow_merge_commit": allow_merge_commit,
        "allow_squash_merge": allow_squash_merge,
        "allow_rebase_merge": allow_rebase_merge,
    }


def _merge_pr_bindings(
    db: Database, tmp_path: Path, settings: Settings, handler: Any, *, capabilities: frozenset[Capability] | None = None
) -> tuple[ToolBindings, asyncio.AbstractEventLoop, threading.Thread]:
    bindings, loop, thread = _bindings(db, tmp_path, httpx.MockTransport(handler))
    return (
        ToolBindings(
            db=bindings.db,
            github=bindings.github,
            git_transport=bindings.git_transport,
            repo=bindings.repo,
            issue=bindings.issue,
            workspace=bindings.workspace,
            loop=bindings.loop,
            author_name=bindings.author_name,
            author_email=bindings.author_email,
            settings=settings,
            inbound_thread_number=4,
            inbound_is_pr=True,
            capabilities=capabilities or (ALL_CAPS | {Capability.MERGE_PR}),
        ),
        loop,
        thread,
    )


def test_gh_merge_pr_merges_after_verifying_every_gate(db: Database, tmp_path: Path, settings: Settings) -> None:
    calls: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        if request.url.path == "/repos/octo/widget" and request.method == "GET":
            return httpx.Response(200, json=_merge_repo_json())
        if request.url.path == "/repos/octo/widget/pulls/4" and request.method == "GET":
            return httpx.Response(200, json=_merge_pr_json())
        if request.url.path == "/repos/octo/widget/commits/abc123/check-runs":
            return httpx.Response(
                200,
                json={"check_runs": [{"id": 1, "name": "test", "status": "completed", "conclusion": "success"}]},
            )
        if request.url.path == "/repos/octo/widget/rules/branches/main":
            return httpx.Response(
                200,
                json=[
                    {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "test"}]}}
                ],
            )
        if request.url.path == "/repos/octo/widget/pulls/4/reviews":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 7,
                        "user": {"login": "alice"},
                        "body": "lgtm",
                        "state": "APPROVED",
                        "submitted_at": "t",
                        "commit_id": "abc123",
                    }
                ],
            )
        if request.url.path == "/graphql":
            return httpx.Response(
                200,
                json={"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}},
            )
        if request.url.path == "/repos/octo/widget/pulls/4/merge" and request.method == "PUT":
            return httpx.Response(200, json={"merged": True, "message": "Merged", "sha": "abc123"})
        return httpx.Response(404, json={"message": f"unexpected {request.method} {request.url.path}"})

    bindings, loop, thread = _merge_pr_bindings(db, tmp_path, settings, handler)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_merge_pr")
        result = _text(tool.execute({"head_sha": "abc123"}, _ctx()))
    finally:
        _stop_loop(loop, thread)

    assert result.startswith("merged octo/widget#4")
    merge_call = next(c for c in calls if c[1] == "/repos/octo/widget/pulls/4/merge")
    assert merge_call[0] == "PUT"
    assert merge_call[2] == {"sha": "abc123", "merge_method": "merge"}
    assert db.pr_followup_handled_keys("octo/widget#42") == {
        ("merge_ready", "abc123:main"),
        ("queue_entered", "abc123:main"),
    }


def test_gh_merge_pr_reports_enqueued_and_refuses_when_gate_fails(
    db: Database, tmp_path: Path, settings: Settings
) -> None:
    def queued_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget":
            return httpx.Response(200, json=_merge_repo_json())
        if request.url.path == "/repos/octo/widget/pulls/4":
            return httpx.Response(200, json=_merge_pr_json())
        if request.url.path == "/repos/octo/widget/commits/abc123/check-runs":
            return httpx.Response(
                200,
                json={"check_runs": [{"id": 1, "name": "test", "status": "completed", "conclusion": "success"}]},
            )
        if request.url.path == "/repos/octo/widget/rules/branches/main":
            return httpx.Response(200, json=[])
        if request.url.path == "/repos/octo/widget/pulls/4/reviews":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 7,
                        "user": {"login": "alice"},
                        "body": "lgtm",
                        "state": "APPROVED",
                        "submitted_at": "t",
                        "commit_id": "abc123",
                    }
                ],
            )
        if request.url.path == "/graphql":
            return httpx.Response(
                200,
                json={"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}},
            )
        if request.url.path == "/repos/octo/widget/pulls/4/merge":
            return httpx.Response(200, json={"merged": False, "message": "Pull request successfully queued to merge"})
        return httpx.Response(404, json={"message": "unexpected"})

    bindings, loop, thread = _merge_pr_bindings(db, tmp_path, settings, queued_handler)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_merge_pr")
        result = _text(tool.execute({"head_sha": "abc123"}, _ctx()))
    finally:
        _stop_loop(loop, thread)
    assert result.startswith("enqueued octo/widget#4")

    def failing_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget":
            return httpx.Response(200, json=_merge_repo_json())
        if request.url.path == "/repos/octo/widget/pulls/4":
            return httpx.Response(200, json=_merge_pr_json(mergeable_state="behind"))
        if request.url.path == "/repos/octo/widget/commits/abc123/check-runs":
            return httpx.Response(
                200,
                json={"check_runs": [{"id": 1, "name": "test", "status": "completed", "conclusion": "failure"}]},
            )
        if request.url.path == "/repos/octo/widget/rules/branches/main":
            return httpx.Response(200, json=[])
        if request.url.path == "/repos/octo/widget/branches/main/protection/required_status_checks":
            return httpx.Response(404, json={"message": "not protected"})
        if request.url.path == "/repos/octo/widget/pulls/4/reviews":
            return httpx.Response(
                200,
                json=[{"id": 7, "user": {"login": "alice"}, "body": "", "state": "APPROVED", "commit_id": "oldsha"}],
            )
        if request.url.path == "/graphql":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "nodes": [
                                        {
                                            "id": "T1",
                                            "isResolved": False,
                                            "isOutdated": False,
                                            "path": "a.py",
                                            "line": 1,
                                            "comments": {"nodes": []},
                                        }
                                    ]
                                }
                            }
                        }
                    }
                },
            )
        raise AssertionError("merge must not be called when gates fail")

    bindings, loop, thread = _merge_pr_bindings(db, tmp_path / "b2", settings, failing_handler)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_merge_pr")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"head_sha": "abc123"}, _ctx())
    finally:
        _stop_loop(loop, thread)
    msg = str(exc.value)
    assert (
        "behind" in msg and "failing checks" in msg and "no human approval" in msg and "unresolved review thread" in msg
    )


def test_gh_merge_pr_requires_capability_and_exact_head(db: Database, tmp_path: Path, settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/octo/widget/pulls/4":
            return httpx.Response(200, json=_merge_pr_json(head_sha="newsha"))
        raise AssertionError("gate reads other than PR must not happen for head mismatch")

    bindings, loop, thread = _merge_pr_bindings(db, tmp_path, settings, handler)
    try:
        assert "gh_merge_pr" not in {t.name for t in build(replace(bindings, capabilities=ALL_CAPS))}
        tool = next(x for x in build(bindings) if x.name == "gh_merge_pr")
        with pytest.raises(RpcCommandError) as exc:
            tool.execute({"head_sha": "abc123"}, _ctx())
    finally:
        _stop_loop(loop, thread)
    assert "head moved" in str(exc.value)


def test_gh_merge_pr_skips_only_explicit_optional_checks(db: Database, tmp_path: Path, settings: Settings) -> None:
    def make_handler(*, checks_payload: list[dict[str, Any]], rules_payload: list[dict[str, Any]]):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/repos/octo/widget":
                return httpx.Response(200, json=_merge_repo_json())
            if request.url.path == "/repos/octo/widget/pulls/4":
                return httpx.Response(200, json=_merge_pr_json())
            if request.url.path == "/repos/octo/widget/commits/abc123/check-runs":
                return httpx.Response(200, json={"check_runs": checks_payload})
            if request.url.path == "/repos/octo/widget/rules/branches/main":
                return httpx.Response(200, json=rules_payload)
            if request.url.path == "/repos/octo/widget/pulls/4/reviews":
                return httpx.Response(
                    200,
                    json=[
                        {"id": 7, "user": {"login": "alice"}, "body": "", "state": "APPROVED", "commit_id": "abc123"}
                    ],
                )
            if request.url.path == "/graphql":
                return httpx.Response(
                    200, json={"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}}
                )
            if request.url.path == "/repos/octo/widget/pulls/4/merge":
                return httpx.Response(200, json={"merged": True, "message": "Merged", "sha": "abc123"})
            return httpx.Response(404, json={"message": "unexpected"})

        return handler

    checks = [
        {"id": 1, "name": "test", "status": "completed", "conclusion": "success"},
        {"id": 2, "name": "ReviewFoundry", "status": "completed", "conclusion": "failure"},
    ]
    rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "test"}]}}]
    bindings, loop, thread = _merge_pr_bindings(
        db, tmp_path / "ok", settings, make_handler(checks_payload=checks, rules_payload=rules)
    )
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_merge_pr")
        with pytest.raises(RpcCommandError) as optional_err:
            tool.execute({"head_sha": "abc123"}, _ctx())
        assert "failing checks: ReviewFoundry" in str(optional_err.value)
        assert "merged" in _text(
            tool.execute({"head_sha": "abc123", "skip_optional_checks": ["ReviewFoundry"]}, _ctx())
        )
        with pytest.raises(RpcCommandError) as required_err:
            tool.execute({"head_sha": "abc123", "skip_optional_checks": ["test"]}, _ctx())
        with pytest.raises(RpcCommandError) as unknown_err:
            tool.execute({"head_sha": "abc123", "skip_optional_checks": ["Nope"]}, _ctx())
    finally:
        _stop_loop(loop, thread)
    assert "required checks can never be skipped" in str(required_err.value)
    assert "unknown checks" in str(unknown_err.value)


def test_gh_merge_pr_selects_allowed_method_and_omits_method_for_merge_queue(
    db: Database, tmp_path: Path, settings: Settings
) -> None:
    def make_handler(merge_bodies: list[dict[str, Any]], *, queue_enabled: bool, repo_json: dict[str, Any]):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/repos/octo/widget":
                return httpx.Response(200, json=repo_json)
            if request.url.path == "/repos/octo/widget/pulls/4":
                return httpx.Response(200, json=_merge_pr_json())
            if request.url.path == "/repos/octo/widget/commits/abc123/check-runs":
                return httpx.Response(
                    200,
                    json={"check_runs": [{"id": 1, "name": "test", "status": "completed", "conclusion": "success"}]},
                )
            if request.url.path == "/repos/octo/widget/rules/branches/main":
                return httpx.Response(200, json=[])
            if request.url.path == "/repos/octo/widget/pulls/4/reviews":
                return httpx.Response(
                    200,
                    json=[
                        {"id": 7, "user": {"login": "alice"}, "body": "", "state": "APPROVED", "commit_id": "abc123"}
                    ],
                )
            if request.url.path == "/graphql":
                body = json.loads(request.content)
                if "isMergeQueueEnabled" in body["query"]:
                    return httpx.Response(
                        200,
                        json={"data": {"repository": {"pullRequest": {"isMergeQueueEnabled": queue_enabled}}}},
                    )
                return httpx.Response(
                    200, json={"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}}
                )
            if request.url.path == "/repos/octo/widget/pulls/4/merge":
                merge_bodies.append(json.loads(request.content))
                if queue_enabled:
                    return httpx.Response(200, json={"merged": False, "message": "queued to merge"})
                return httpx.Response(200, json={"merged": True, "message": "Merged", "sha": "abc123"})
            return httpx.Response(404, json={"message": "unexpected"})

        return handler

    # Only squash is allowed: auto picks squash.
    bodies: list[dict[str, Any]] = []
    handler = make_handler(
        bodies,
        queue_enabled=False,
        repo_json=_merge_repo_json(allow_merge_commit=False, allow_squash_merge=True, allow_rebase_merge=False),
    )
    bindings, loop, thread = _merge_pr_bindings(db, tmp_path / "squash", settings, handler)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_merge_pr")
        assert "merged" in _text(tool.execute({"head_sha": "abc123"}, _ctx()))
    finally:
        _stop_loop(loop, thread)
    assert bodies[-1] == {"sha": "abc123", "merge_method": "squash"}

    # Merge queue enabled: no custom merge_method is sent; the queue picks it.
    queue_bodies: list[dict[str, Any]] = []
    queue_handler = make_handler(
        queue_bodies,
        queue_enabled=True,
        repo_json=_merge_repo_json(allow_merge_commit=False, allow_squash_merge=False, allow_rebase_merge=False),
    )
    bindings, loop, thread = _merge_pr_bindings(db, tmp_path / "queue", settings, queue_handler)
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_merge_pr")
        assert "enqueued" in _text(tool.execute({"head_sha": "abc123"}, _ctx()))
    finally:
        _stop_loop(loop, thread)
    assert queue_bodies[-1] == {"sha": "abc123"}


def test_gh_post_comment_redacts_secrets_and_enforces_github_length(
    db: Database, tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)["body"]
        return httpx.Response(
            201, json={"id": 999, "user": {"login": "carter_omp-bot"}, "body": "x", "created_at": "t"}
        )

    monkeypatch.setenv("CARTER_OMP_TEST_SECRET_TOKEN", "super-secret-value-12345")
    bindings, loop, thread = _bindings(db, tmp_path / "redact", httpx.MockTransport(handler))
    try:
        tool = next(x for x in build(bindings) if x.name == "gh_post_comment")
        token = "ghp_" + "a" * 30
        result = _text(tool.execute({"body": f"see {token} and super-secret-value-12345"}, _ctx()))
        assert "comment posted" in result
        assert "ghp_" not in captured["body"]
        assert "super-secret-value-12345" not in captured["body"]
        assert "[REDACTED GITHUB TOKEN]" in captured["body"]
        with pytest.raises(RpcCommandError) as too_long:
            tool.execute({"body": "x" * 65_537}, _ctx())
        assert "character limit" in str(too_long.value)
    finally:
        _stop_loop(loop, thread)
