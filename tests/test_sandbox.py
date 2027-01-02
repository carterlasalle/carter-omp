from __future__ import annotations

import os
import platform
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from carter_omp.git_ops import (
    GitCommandError,
    PushResult,
)
from carter_omp.git_ops import (
    backfill_commit as git_backfill_commit,
)
from carter_omp.git_ops import (
    fetch_pr_head as git_fetch_pr_head,
)
from carter_omp.git_ops import (
    fetch_prune as git_fetch_prune,
)
from carter_omp.git_ops import (
    fetch_ref as git_fetch_ref,
)
from carter_omp.github_client import GitHubError
from carter_omp.sandbox import (
    _DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT,
    LocalGitTransport,
    SandboxManager,
    Workspace,
    _chown_workspace,
    _prepare_slot_runtime_env,
    _prepare_slot_tmpdir,
    _provision_runtime_dirs,
    _reap_slot,
    _safe_directory_env,
    _share_git_metadata_with_slots,
    _slot_pids,
    _slot_subprocess_kwargs,
    _sweep_slot_tmp,
    install_coauthor_hook,
    make_branch,
    rename_workspace_branch,
    with_coauthor_trailer,
    workspace_key,
)


class _RecordingTransport:
    """`GitTransport` stand-in that records calls instead of touching a remote.

    A real implementation of the protocol (rather than a `SimpleNamespace`)
    keeps these tests type-clean; the push paths raise so an unexpected remote
    write fails loudly instead of silently no-op'ing.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def clone_pool(self, *, repo: str, clone_url: str, default_branch: str, target: Path) -> None:
        self.calls.append(
            ("clone_pool", {"repo": repo, "clone_url": clone_url, "default_branch": default_branch, "target": target})
        )

    def fetch_pool(self, *, repo: str, pool_dir: Path) -> None:
        self.calls.append(("fetch_pool", {"repo": repo, "pool_dir": pool_dir}))

    def fetch_base_ref(self, *, repo: str, pool_dir: Path, ref: str) -> None:
        self.calls.append(("fetch_base_ref", {"repo": repo, "pool_dir": pool_dir, "ref": ref}))

    def backfill_commit(self, *, repo: str, pool_dir: Path, commit: str) -> None:
        self.calls.append(("backfill_commit", {"repo": repo, "pool_dir": pool_dir, "commit": commit}))

    def fetch_pr_head(
        self,
        *,
        repo: str,
        pool_dir: Path,
        pr_number: int,
        head_ref: str | None = None,
        head_sha: str | None = None,
        same_repo: bool = False,
    ) -> None:
        self.calls.append(
            (
                "fetch_pr_head",
                {
                    "repo": repo,
                    "pool_dir": pool_dir,
                    "pr_number": pr_number,
                    "head_ref": head_ref,
                    "head_sha": head_sha,
                    "same_repo": same_repo,
                },
            )
        )

    def push_branch(
        self,
        *,
        repo: str,
        workspace_key: str,
        repo_dir: Path,
        branch: str,
        expected_head: str,
        slot_uid: int | None = None,
    ) -> PushResult:
        del repo, workspace_key, repo_dir, branch, expected_head, slot_uid
        raise AssertionError("push_branch is not expected in sandbox tests")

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
        del repo, workspace_key, repo_dir, branch, tag, expected_head, slot_uid
        raise AssertionError("push_release is not expected in sandbox tests")


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def _workspace(root: Path) -> Workspace:
    return Workspace(
        root=root,
        repo_dir=root / "repo",
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch="carter-omp/test/topic",
        repo_full_name="octo/widget",
        issue_number=1,
    )


@pytest.fixture
def upstream_repo(tmp_path: Path) -> Path:
    """Create a local --bare-ish remote with one commit on main."""
    repo = tmp_path / "upstream.git"
    repo.mkdir()
    _git(["init", "--initial-branch=main", "--bare", str(repo)], cwd=tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(["init", "--initial-branch=main", str(seed)], cwd=tmp_path)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["-C", str(seed), "add", "."], cwd=tmp_path)
    env = os.environ | {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(seed),
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    _git(["-C", str(seed), "remote", "add", "origin", str(repo)], cwd=tmp_path)
    _git(["-C", str(seed), "push", "origin", "main"], cwd=tmp_path)
    return repo


def test_workspace_key_and_branch_shape() -> None:
    assert workspace_key("oven-sh/bun", 30654) == "oven-sh__bun__30654"
    assert workspace_key("oven-sh/bun", "release") == "oven-sh__bun__release"
    branch = make_branch(issue_number=30654, title="JSON.parse crashes on BOM", seed="oven-sh/bun#30654")
    assert branch.startswith("carter-omp/")
    parts = branch.split("/")
    assert len(parts) == 3 and len(parts[1]) == 8
    assert "json-parse-crashes" in parts[2]


def _init_worktree_repo(repo_dir: Path, branch: str) -> None:
    """Stand up a minimal local git repo with `branch` checked out."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(["init", f"--initial-branch={branch}", str(repo_dir)], cwd=repo_dir.parent)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["-C", str(repo_dir), "add", "."], cwd=repo_dir.parent)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo_dir),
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


def test_rename_workspace_branch_renames_local_branch(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    initial = "carter-omp/abc12345/some-issue"
    _init_worktree_repo(repo_dir, initial)
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    new_branch = rename_workspace_branch(ws, "fix-json-bom")
    assert new_branch == "carter-omp/abc12345/fix-json-bom"
    assert ws.branch == "carter-omp/abc12345/fix-json-bom"
    head = subprocess.run(
        ["git", "symbolic-ref", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == "refs/heads/carter-omp/abc12345/fix-json-bom"


def test_rename_workspace_branch_refreshes_shared_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    initial = "carter-omp/abc12345/some-issue"
    _init_worktree_repo(repo_dir, initial)
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    # On Linux+root the rename runs `git branch -m` as the slot uid (2004),
    # so the worktree needs to be readable by that uid before the call.
    # On macOS dev `_slot_permissions_active` returns False and this
    # whole block is a no-op.
    if platform.system() == "Linux" and os.geteuid() == 0:
        for path in [root, repo_dir, *repo_dir.rglob("*")]:
            os.chown(path, 2004, 2004, follow_symlinks=False)
    calls: list[tuple[Path, int | None]] = []
    monkeypatch.setattr(
        "carter_omp.sandbox._share_git_metadata_with_slots",
        lambda repo_dir, slot_uid: calls.append((repo_dir, slot_uid)),
    )

    rename_workspace_branch(ws, "fix-json-bom", slot_uid=2004)

    assert calls == [(repo_dir, 2004)]


def test_rename_workspace_branch_runs_git_as_slot_when_permissions_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    repo_dir.mkdir(parents=True)
    initial = "carter-omp/abc12345/some-issue"
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("carter_omp.sandbox.subprocess.run", fake_run)
    monkeypatch.setattr("carter_omp.sandbox._share_git_metadata_with_slots", lambda _repo_dir, _slot_uid: None)

    new_branch = rename_workspace_branch(ws, "fix-json-bom", slot_uid=2004)

    assert new_branch == "carter-omp/abc12345/fix-json-bom"
    assert captured["cmd"] == ["git", "branch", "-m", initial, "carter-omp/abc12345/fix-json-bom"]
    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["cwd"] == str(repo_dir)
    assert kwargs["user"] == 2004
    assert kwargs["group"] == 2004
    assert kwargs["extra_groups"] == [2000]


def test_rename_workspace_branch_is_idempotent_when_slug_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    initial = "carter-omp/abc12345/keep-me"
    _init_worktree_repo(repo_dir, initial)
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    # No git operation should run; nothing to rename. We assert that by
    # passing a non-existent repo_dir — the helper must not touch git.
    ws.repo_dir = tmp_path / "does-not-exist"
    out = rename_workspace_branch(ws, "keep-me")
    assert out == initial
    assert ws.branch == initial


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "Has-Caps",
        "-leading",
        "trailing-",
        "double--hyphen",
        "has/slash",
        "has_underscore",
        "a" * 51,
        None,
        123,
    ],
)
def test_rename_workspace_branch_rejects_bad_slug(tmp_path: Path, bad: object) -> None:
    ws = _workspace(tmp_path / "ws")
    with pytest.raises(ValueError):
        # Deliberately not a str: the list includes None and an int.
        rename_workspace_branch(ws, cast("str", bad))


def test_rename_workspace_branch_noop_when_pr_open(tmp_path: Path) -> None:
    """A non-None ``pr_number`` makes rename a no-op: an open PR on origin
    still tracks the current branch, and renaming would orphan it."""
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    initial = "carter-omp/abc12345/old-slug"
    _init_worktree_repo(repo_dir, initial)
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    out = rename_workspace_branch(ws, "new-slug", pr_number=42)
    assert out == initial
    assert ws.branch == initial
    head = subprocess.run(
        ["git", "symbolic-ref", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == f"refs/heads/{initial}"
    # An invalid slug must still be rejected even when pr_number suppresses the rename.
    with pytest.raises(ValueError):
        rename_workspace_branch(ws, "Bad Slug", pr_number=42)


def test_rename_workspace_branch_rejects_non_farm_branch(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws")
    ws.branch = "main"
    with pytest.raises(ValueError):
        rename_workspace_branch(ws, "ok-slug")


def test_rename_workspace_branch_surfaces_git_failure(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    repo_dir = root / "repo"
    initial = "carter-omp/abc12345/old"
    _init_worktree_repo(repo_dir, initial)
    # Create a second branch that collides with the rename target.
    _git(["-C", str(repo_dir), "branch", "carter-omp/abc12345/new"], cwd=repo_dir.parent)
    ws = Workspace(
        root=root,
        repo_dir=repo_dir,
        session_dir=root / ".omp-session",
        context_dir=root / "context",
        artifacts_dir=root / "artifacts",
        branch=initial,
        repo_full_name="octo/widget",
        issue_number=1,
    )
    with pytest.raises(GitCommandError):
        rename_workspace_branch(ws, "new")
    # Original branch must remain on failure.
    assert ws.branch == initial


def test_delete_bad_refs_removes_worktree_holding_the_ref(tmp_path: Path) -> None:
    """When a bad-object ref is still checked out by a worktree, the worktree's
    stale ``HEAD`` keeps fetch failing even after ``update-ref -d`` succeeds.
    The repair MUST also tear down that worktree before deleting the ref."""
    from carter_omp.git_ops import _delete_bad_refs

    pool = tmp_path / "pool"
    _init_worktree_repo(pool, "main")

    # Create a worktree on `carter-omp/badhex/bad-branch`.
    work_dir = tmp_path / "worktree"
    subprocess.run(
        ["git", "worktree", "add", "-b", "carter-omp/badhex/bad-branch", str(work_dir), "main"],
        cwd=str(pool),
        check=True,
        capture_output=True,
        text=True,
    )
    assert (work_dir / ".git").exists()

    fetch_output = (
        "error: object directory /tmp/git-objects-aux does not exist; check .git/objects/info/alternates\n"
        "fatal: bad object refs/heads/carter-omp/badhex/bad-branch\n"
        "error: did not send all necessary objects\n"
    )
    changed = _delete_bad_refs(pool, fetch_output)
    assert changed is True
    # Ref must be gone from the pool's refs store.
    rp = subprocess.run(
        ["git", "rev-parse", "--verify", "refs/heads/carter-omp/badhex/bad-branch"],
        cwd=str(pool),
        capture_output=True,
        text=True,
    )
    assert rp.returncode != 0
    # And the worktree's `.git` link must be cleared so the next fetch can
    # validate connectivity without re-tripping over the dead HEAD.
    assert not (work_dir / ".git").exists()


def test_delete_bad_refs_noop_when_no_bad_ref_in_output(tmp_path: Path) -> None:
    from carter_omp.git_ops import _delete_bad_refs

    pool = tmp_path / "pool"
    _init_worktree_repo(pool, "main")
    # Output that doesn't match the bad-object regex.
    assert _delete_bad_refs(pool, "fatal: unrelated failure\n") is False


def test_ensure_workspace_creates_worktree(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=42,
        title="something is wrong",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    assert ws.repo_dir.is_dir()
    assert (ws.repo_dir / "README.md").read_text() == "hello\n"
    # Branch is checked out.
    result = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == ws.branch
    assert ws.branch.startswith("carter-omp/")
    # Session and context dirs exist.
    assert ws.session_dir.is_dir()
    assert ws.context_dir.is_dir()
    assert ws.repro_dir.is_dir()
    assert ws.artifacts_dir.is_dir()


def test_release_workspace_resets_to_remote_main_and_uses_tag_session(
    tmp_path: Path,
    upstream_repo: Path,
) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    workspace = mgr.ensure_release_workspace(
        repo="octo/widget",
        clone_url=str(upstream_repo),
        default_branch="main",
        tag="v1.2.3",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    assert workspace.branch == "main"
    assert workspace.issue_number == "release"
    assert workspace.workspace_key == "octo__widget__release"
    assert workspace.session_dir.name == ".omp-session-v1.2.3"

    (workspace.repo_dir / "local.txt").write_text("discard me\n", encoding="utf-8")
    _git(["-C", str(workspace.repo_dir), "add", "local.txt"], cwd=tmp_path)
    _git(["-C", str(workspace.repo_dir), "commit", "-m", "local crash residue"], cwd=tmp_path)
    (workspace.repo_dir / "untracked.txt").write_text("discard me too\n", encoding="utf-8")

    seed = tmp_path / "seed"
    (seed / "remote.txt").write_text("new remote state\n", encoding="utf-8")
    _git(["-C", str(seed), "add", "remote.txt"], cwd=tmp_path)
    subprocess.run(
        ["git", "commit", "-m", "advance remote"],
        cwd=str(seed),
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
    _git(["-C", str(seed), "push", "origin", "main"], cwd=tmp_path)
    remote_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(seed),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    resumed = mgr.ensure_release_workspace(
        repo="octo/widget",
        clone_url=str(upstream_repo),
        default_branch="main",
        tag="v1.2.3",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(resumed.repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == remote_head
    assert not (resumed.repo_dir / "local.txt").exists()
    assert not (resumed.repo_dir / "untracked.txt").exists()
    assert (resumed.repo_dir / "remote.txt").read_text(encoding="utf-8") == "new remote state\n"

    next_release = mgr.ensure_release_workspace(
        repo="octo/widget",
        clone_url=str(upstream_repo),
        default_branch="main",
        tag="v1.2.4",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    assert next_release.repo_dir == resumed.repo_dir
    assert next_release.session_dir.name == ".omp-session-v1.2.4"


def test_ensure_workspace_pr_head_uses_detached_pr_ref(tmp_path: Path, upstream_repo: Path) -> None:
    contributor = tmp_path / "contributor"
    _git(["clone", str(upstream_repo), str(contributor)], cwd=tmp_path)
    (contributor / "README.md").write_text("hello from pr\n", encoding="utf-8")
    _git(["-C", str(contributor), "add", "README.md"], cwd=tmp_path)
    subprocess.run(
        ["git", "commit", "-m", "pr change"],
        cwd=str(contributor),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ
        | {
            "GIT_AUTHOR_NAME": "c",
            "GIT_AUTHOR_EMAIL": "c@t",
            "GIT_COMMITTER_NAME": "c",
            "GIT_COMMITTER_EMAIL": "c@t",
        },
    )
    pr_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(contributor),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _git(["-C", str(contributor), "push", "origin", "HEAD:refs/pull/9/head"], cwd=tmp_path)

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=9,
        title="incoming PR",
        clone_url=str(upstream_repo),
        default_branch="main",
        pr_head=9,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(ws.repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    symbolic = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=str(ws.repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    pushurl = subprocess.run(
        ["git", "config", "--get", "remote.origin.pushurl"],
        cwd=str(ws.repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert head == pr_head
    assert symbolic.returncode != 0
    assert ws.branch == "review/pr-9"
    assert pushurl.returncode != 0


def test_chown_workspace_noops_when_not_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], bool]] = []

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 1000)
    monkeypatch.setattr(
        "carter_omp.sandbox.subprocess.run",
        lambda cmd, *, check: calls.append((cmd, check)),
    )

    _chown_workspace(tmp_path, 2001)

    assert calls == []


def test_chown_workspace_noops_off_linux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], bool]] = []

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Darwin")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr(
        "carter_omp.sandbox.subprocess.run",
        lambda cmd, *, check: calls.append((cmd, check)),
    )

    _chown_workspace(tmp_path, 2001)

    assert calls == []


def test_chown_workspace_runs_chown_and_chmod_as_root_on_linux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], bool]] = []

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)

    def fake_run(cmd, *, check, timeout):
        assert timeout == _DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT
        calls.append((cmd, check))

    monkeypatch.setattr("carter_omp.sandbox.subprocess.run", fake_run)

    _chown_workspace(tmp_path, 2001)

    # 2001 is the slot-private GID matching the slot UID, not the shared omp group.
    assert calls == [
        (["chown", "-R", "2001:2001", str(tmp_path)], True),
        (["chmod", "-R", "u=rwX,g=rwX,o=", str(tmp_path)], True),
    ]


def test_chown_workspace_makes_workspace_slot_owned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subdir = tmp_path / "subdir"
    subdir.mkdir()
    file_path = subdir / "file.txt"
    file_path.write_text("data\n", encoding="utf-8")
    tmp_path.chmod(0o777)
    subdir.chmod(0o777)
    file_path.chmod(0o777)
    owned: dict[Path, tuple[int, int]] = {}

    def fake_run(cmd: list[str], *, check: bool, timeout: float) -> None:
        assert check
        assert timeout == _DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT
        if cmd[:2] == ["chown", "-R"]:
            uid_text, gid_text = cmd[2].split(":", 1)
            root = Path(cmd[3])
            uid = int(uid_text)
            gid = int(gid_text)
            owned[root] = (uid, gid)
            for current_root, dirs, files in os.walk(root):
                current = Path(current_root)
                owned[current] = (uid, gid)
                for dirname in dirs:
                    owned[current / dirname] = (uid, gid)
                for filename in files:
                    owned[current / filename] = (uid, gid)
        elif cmd[:3] == ["chmod", "-R", "u=rwX,g=rwX,o="]:
            root = Path(cmd[3])
            root.chmod(0o770)
            for current_root, dirs, files in os.walk(root):
                current = Path(current_root)
                current.chmod(0o770)
                for dirname in dirs:
                    (current / dirname).chmod(0o770)
                for filename in files:
                    (current / filename).chmod(0o660)
        else:
            raise AssertionError(f"unexpected command: {cmd!r}")

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("carter_omp.sandbox.subprocess.run", fake_run)

    _chown_workspace(tmp_path, 2001)

    assert owned[tmp_path] == (2001, 2001)
    assert owned[subdir] == (2001, 2001)
    assert owned[file_path] == (2001, 2001)
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o770
    assert stat.S_IMODE(subdir.stat().st_mode) == 0o770
    assert stat.S_IMODE(file_path.stat().st_mode) == 0o660


def test_slot_pids_reads_proc_status_and_skips_zombies(tmp_path: Path) -> None:
    nonnumeric = tmp_path / "self"
    nonnumeric.mkdir()

    live = tmp_path / "123"
    live.mkdir()
    (live / "status").write_text(
        "Name:\tomp\nState:\tS (sleeping)\nUid:\t0\t2001\t2001\t2001\n",
        encoding="utf-8",
    )

    zombie = tmp_path / "124"
    zombie.mkdir()
    (zombie / "status").write_text(
        "Name:\tomp\nState:\tZ (zombie)\nUid:\t2001\t2001\t2001\t2001\n",
        encoding="utf-8",
    )

    other = tmp_path / "125"
    other.mkdir()
    (other / "status").write_text(
        "Name:\troot\nState:\tS (sleeping)\nUid:\t0\t0\t0\t0\n",
        encoding="utf-8",
    )

    assert _slot_pids(2001, tmp_path) == (123,)


def test_reap_slot_noops_when_permissions_inactive(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Darwin")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("carter_omp.sandbox.os.kill", lambda pid, sig: calls.append((pid, sig)))

    _reap_slot(2001)

    assert calls == []


def test_reap_slot_kills_slot_uid_on_linux_root(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("carter_omp.sandbox._slot_pids", lambda _uid: (111, 222))
    monkeypatch.setattr("carter_omp.sandbox.os.kill", lambda pid, sig: calls.append((pid, sig)))
    swept: list[int] = []
    monkeypatch.setattr("carter_omp.sandbox._sweep_slot_tmp", swept.append)

    _reap_slot(2001)

    assert calls == [(111, signal.SIGKILL), (222, signal.SIGKILL)]
    assert swept == [2001]


def test_sweep_slot_tmp_removes_only_owner_entries_without_following_symlinks(tmp_path: Path) -> None:
    shared_tmp = tmp_path / "tmp"
    (shared_tmp / "draft-dir").mkdir(parents=True)
    (shared_tmp / "c.md").write_text("stale draft", encoding="utf-8")
    (shared_tmp / "draft-dir" / "pr-body.md").write_text("stale body", encoding="utf-8")
    outside = tmp_path / "workspace"
    outside.mkdir()
    (outside / "keep.txt").write_text("not in /tmp", encoding="utf-8")
    (shared_tmp / "escape").symlink_to(outside, target_is_directory=True)

    _sweep_slot_tmp(os.getuid() + 1, shared_tmp)
    assert sorted(p.name for p in shared_tmp.iterdir()) == ["c.md", "draft-dir", "escape"]

    _sweep_slot_tmp(os.getuid(), shared_tmp)
    assert shared_tmp.is_dir()
    assert list(shared_tmp.iterdir()) == []
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "not in /tmp"


def test_prepare_slot_tmpdir_mkdirs_without_chown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chowns: list[tuple[Path, int, int]] = []

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("carter_omp.sandbox.os.chown", lambda path, uid, gid: chowns.append((Path(path), uid, gid)))

    tmpdir = _prepare_slot_tmpdir(_workspace(tmp_path), 2001)

    assert tmpdir == tmp_path / ".omp-tmp"
    assert tmpdir.is_dir()
    assert stat.S_IMODE(tmpdir.stat().st_mode) == 0o700
    assert chowns == []


def test_prepare_slot_tmpdir_replaces_symlink_without_touching_target(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    tmpdir = tmp_path / ".omp-tmp"
    tmpdir.symlink_to(target, target_is_directory=True)

    prepared = _prepare_slot_tmpdir(_workspace(tmp_path), None)

    assert prepared == tmpdir
    assert prepared.is_dir()
    assert not prepared.is_symlink()
    assert target.is_dir()


def test_provision_runtime_dirs_replaces_tmpdir_symlink_and_creates_xdg_tree(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    tmpdir = tmp_path / ".omp-tmp"
    tmpdir.symlink_to(target, target_is_directory=True)

    _provision_runtime_dirs(tmp_path)

    assert tmpdir.is_dir()
    assert not tmpdir.is_symlink()
    assert target.is_dir()
    assert stat.S_IMODE(tmpdir.stat().st_mode) == 0o700
    for base in (
        tmp_path / ".omp-xdg" / "data",
        tmp_path / ".omp-xdg" / "state",
        tmp_path / ".omp-xdg" / "cache",
        tmp_path / ".omp-xdg" / "config",
    ):
        assert base.is_dir()
        assert (base / "omp").is_dir()
    for runtime_cache in ("bun-install", "corepack", "npm"):
        path = tmp_path / ".omp-xdg" / "cache" / runtime_cache
        assert path.is_dir()
        assert not path.is_symlink()


def test_provision_runtime_dirs_replaces_symlinked_cache_roots_without_touching_targets(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_text("keep\n", encoding="utf-8")
    cache = tmp_path / ".omp-xdg" / "cache"
    cache.mkdir(parents=True)
    for runtime_cache in ("bun-install", "corepack", "npm"):
        (cache / runtime_cache).symlink_to(outside, target_is_directory=True)

    _provision_runtime_dirs(tmp_path)

    for runtime_cache in ("bun-install", "corepack", "npm"):
        path = cache / runtime_cache
        assert path.is_dir()
        assert not path.is_symlink()
    assert sorted(p.name for p in outside.iterdir()) == ["keep.txt"]
    assert keep.read_text(encoding="utf-8") == "keep\n"


def test_provision_runtime_dirs_replaces_symlinked_xdg_root_without_touching_target(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_text("keep\n", encoding="utf-8")
    (tmp_path / ".omp-xdg").symlink_to(outside, target_is_directory=True)

    _provision_runtime_dirs(tmp_path)

    xdg_root = tmp_path / ".omp-xdg"
    assert xdg_root.is_dir()
    assert not xdg_root.is_symlink()
    assert (xdg_root / "cache" / "npm").is_dir()
    assert sorted(p.name for p in outside.iterdir()) == ["keep.txt"]


def test_safe_directory_env_scopes_single_repo_path(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"

    assert _safe_directory_env(repo_dir) == {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": str(repo_dir),
    }


def test_review_worktree_refresh_whitelists_the_pool_as_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The refresh resolves FETCH_HEAD inside the root-owned shared pool.

    A slot uid cannot use a repository owned by another user without declaring
    it safe, so the probe's overlay must name the pool as well as the worktree;
    naming only the worktree makes git abort with "detected dubious ownership in
    repository at .../_pool/<repo>" and no review ever starts.
    """
    from carter_omp import sandbox as sandbox_mod
    from carter_omp.sandbox import SandboxManager

    pool = tmp_path / "_pool" / "octo__widget"
    repo_dir = tmp_path / "octo__widget__4" / "repo"
    pool.mkdir(parents=True)
    repo_dir.mkdir(parents=True)

    seen: list[dict[str, object]] = []

    def fake_safe_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append({"cwd": kwargs.get("cwd"), "env": kwargs.get("env")})
        return subprocess.CompletedProcess(cmd, 0, "a" * 40 + "\n", "")

    monkeypatch.setattr(sandbox_mod, "_safe_run", fake_safe_run)

    manager = SandboxManager(tmp_path / "ws")
    manager.transport = _RecordingTransport()
    manager._refresh_review_worktree(repo="octo/widget", pool=pool, repo_dir=repo_dir, pr_head=7, slot_uid=None)

    probe = seen[0]
    assert probe["cwd"] == pool
    env = probe["env"]
    assert isinstance(env, dict)
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert {env["GIT_CONFIG_VALUE_0"], env["GIT_CONFIG_VALUE_1"]} == {str(repo_dir), str(pool)}


def test_slot_subprocess_kwargs_run_as_slot_on_linux_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)

    assert _slot_subprocess_kwargs(2001) == {
        "user": 2001,
        "group": 2001,
        "extra_groups": [2000],
        "umask": 0o002,
    }


def test_chown_workspace_normalizes_to_root_when_slots_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], bool | None]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        check = kwargs.get("check")
        calls.append((cmd, check if isinstance(check, bool) else None))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("carter_omp.sandbox.os.getegid", lambda: 0)
    monkeypatch.setattr("carter_omp.sandbox.subprocess.run", fake_run)

    _chown_workspace(tmp_path, None)

    assert calls == [
        (["chown", "-R", "0:0", str(tmp_path)], True),
        (["chmod", "-R", "u=rwX,g=rwX,o=", str(tmp_path)], True),
    ]


def test_prepare_slot_runtime_env_returns_workspace_private_paths_without_chown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chowns: list[tuple[Path, int, int]] = []
    calls: list[list[str]] = []

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("carter_omp.sandbox.os.chown", lambda path, uid, gid: chowns.append((Path(path), uid, gid)))
    monkeypatch.setattr("carter_omp.sandbox.subprocess.run", lambda cmd, **_kwargs: calls.append(cmd))

    ws = _workspace(tmp_path)
    bun_cache = ws.root / ".omp-xdg" / "cache" / "bun-install"

    env = _prepare_slot_runtime_env(ws, 2001)

    assert env["TMPDIR"] == str(ws.root / ".omp-tmp")
    assert env["XDG_CACHE_HOME"] == str(ws.root / ".omp-xdg" / "cache")
    assert env["XDG_CONFIG_HOME"] == str(ws.root / ".omp-xdg" / "config")
    assert env["BUN_INSTALL_CACHE_DIR"] == str(bun_cache)
    # Tools that hard-code `$HOME` (corepack, npm) must not write into the
    # read-only root-owned template home; their caches stay workspace-private.
    assert env["COREPACK_HOME"] == str(ws.root / ".omp-xdg" / "cache" / "corepack")
    assert env["NPM_CONFIG_CACHE"] == str(ws.root / ".omp-xdg" / "cache" / "npm")
    # Cargo's build-directory lock is exclusive per target dir; sharing one
    # across slots serializes builds, so each workspace gets its own target.
    assert env["CARGO_TARGET_DIR"] == str(ws.root / "cargo-target")
    for base in (
        ws.root / ".omp-xdg" / "data",
        ws.root / ".omp-xdg" / "state",
        ws.root / ".omp-xdg" / "cache",
        ws.root / ".omp-xdg" / "config",
    ):
        assert base.is_dir()
        assert (base / "omp").is_dir()
    # The HOME-hardcoding caches exist, but (unlike the XDG roots) carry no
    # `omp` subdirectory.
    assert (ws.root / ".omp-xdg" / "cache" / "corepack").is_dir()
    assert (ws.root / ".omp-xdg" / "cache" / "npm").is_dir()
    assert bun_cache.is_dir()
    assert chowns == []
    assert calls == []


def test_share_git_metadata_keeps_pool_writable_for_retry_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = tmp_path / "workspaces" / "octo__widget__43" / "repo"
    repo_dir.mkdir(parents=True)
    common_dir = tmp_path / "workspaces" / "_pool" / "octo__widget" / ".git"
    git_dir = common_dir / "worktrees" / "repo"
    git_dir.mkdir(parents=True)
    (repo_dir / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")

    object_dir = common_dir / "objects" / "ab"
    object_dir.mkdir(parents=True)
    object_file = object_dir / "object"
    object_file.write_text("object\n", encoding="utf-8")
    object_file.chmod(0o600)

    ref_dir = common_dir / "refs" / "heads"
    ref_dir.mkdir(parents=True)
    ref_file = ref_dir / "farm"
    ref_file.write_text("sha\n", encoding="utf-8")
    ref_file.chmod(0o600)

    log_dir = common_dir / "logs" / "refs" / "heads"
    log_dir.mkdir(parents=True)
    log_file = log_dir / "farm"
    log_file.write_text("sha sha bot <bot@example.invalid> commit\n", encoding="utf-8")
    log_file.chmod(0o600)

    index_file = git_dir / "index"
    index_file.write_text("index\n", encoding="utf-8")
    index_file.chmod(0o600)

    chowns: list[tuple[Path, int, int]] = []
    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("carter_omp.sandbox.os.chown", lambda path, uid, gid: chowns.append((Path(path), uid, gid)))

    _share_git_metadata_with_slots(repo_dir, 2002)

    assert object_dir.stat().st_mode & stat.S_IWGRP
    assert object_dir.stat().st_mode & stat.S_ISGID
    assert object_file.stat().st_mode & stat.S_IRGRP
    assert not object_file.stat().st_mode & stat.S_IWGRP
    assert ref_file.stat().st_mode & stat.S_IWGRP
    assert log_file.stat().st_mode & stat.S_IWGRP
    assert index_file.stat().st_mode & stat.S_IWGRP
    assert (git_dir, -1, 2000) in chowns


def test_ensure_workspace_refreshes_permissions_for_retry_slot_and_session(
    tmp_path: Path, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chowns: list[tuple[Path, int | None]] = []
    shared: list[tuple[Path, int | None]] = []
    real_chown = _chown_workspace
    real_share = _share_git_metadata_with_slots

    def record_chown(root: Path, slot_uid: int | None) -> None:
        chowns.append((root, slot_uid))
        # Delegate so subsequent slot-identity git ops can stat the tree.
        real_chown(root, slot_uid)

    def record_share(repo_dir: Path, slot_uid: int | None) -> None:
        shared.append((repo_dir, slot_uid))
        real_share(repo_dir, slot_uid)

    monkeypatch.setattr("carter_omp.sandbox._chown_workspace", record_chown)
    monkeypatch.setattr("carter_omp.sandbox._share_git_metadata_with_slots", record_share)

    mgr = SandboxManager(tmp_path / "workspaces")
    ws1 = mgr.ensure_workspace(
        repo="octo/widget",
        number=44,
        title="retry me",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=2001,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    transcript = ws1.session_dir / "turn.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    ws2 = mgr.ensure_workspace(
        repo="octo/widget",
        number=44,
        title="retry me",
        clone_url=str(upstream_repo),
        default_branch="main",
        existing_branch=ws1.branch,
        slot_uid=2002,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    assert ws2.repo_dir == ws1.repo_dir
    assert ws2.session_dir == ws1.session_dir
    assert transcript.is_file()
    assert ws2.branch == ws1.branch
    assert shared == [
        (ws1.repo_dir, 2001),
        (ws1.repo_dir, 2001),
        (ws1.repo_dir, 2002),
        (ws1.repo_dir, 2002),
    ]
    assert chowns == [(ws1.root, 2001), (ws1.root, 2002)]


def test_ensure_workspace_preserves_checked_out_branch_on_replay(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws1 = mgr.ensure_workspace(
        repo="octo/widget",
        number=45,
        title="retry me",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=None,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    renamed = "carter-omp/abc12345/renamed"
    _git(["-C", str(ws1.repo_dir), "branch", "-m", ws1.branch, renamed], cwd=ws1.repo_dir.parent)

    ws2 = mgr.ensure_workspace(
        repo="octo/widget",
        number=45,
        title="retry me",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=None,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    assert ws2.branch == renamed


def test_ensure_workspace_runs_existing_worktree_git_as_slot_after_chown(
    tmp_path: Path, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws1 = mgr.ensure_workspace(
        repo="octo/widget",
        number=47,
        title="retry me",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=None,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    events: list[tuple[str, int | None]] = []
    git_calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        git_calls.append((cmd, kwargs))
        if cmd[:3] == ["git", "remote", "get-url"]:
            return subprocess.CompletedProcess(cmd, 0, f"{upstream_repo}\n", "")
        if cmd[:4] == ["git", "symbolic-ref", "--quiet", "--short"]:
            user = kwargs.get("user")
            events.append(("symbolic-ref", user if isinstance(user, int) else None))
            return subprocess.CompletedProcess(cmd, 0, f"{ws1.branch}\n", "")
        if cmd[:2] == ["git", "config"]:
            user = kwargs.get("user")
            events.append(("config", user if isinstance(user, int) else None))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def record_chown(_ws_root: Path, slot_uid: int | None) -> None:
        events.append(("chown", slot_uid))

    monkeypatch.setattr("carter_omp.sandbox.platform.system", lambda: "Linux")
    monkeypatch.setattr("carter_omp.sandbox.os.geteuid", lambda: 0)
    monkeypatch.setattr("carter_omp.sandbox.subprocess.run", fake_run)
    monkeypatch.setattr("carter_omp.sandbox._chown_workspace", record_chown)
    monkeypatch.setattr("carter_omp.sandbox._share_git_metadata_with_slots", lambda _repo_dir, _slot_uid: None)

    ws2 = mgr.ensure_workspace(
        repo="octo/widget",
        number=47,
        title="retry me",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=2002,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    assert ws2.branch == ws1.branch
    assert events[0] == ("chown", 2002)
    assert ("symbolic-ref", 2002) in events
    assert events.index(("chown", 2002)) < events.index(("symbolic-ref", 2002))
    assert events.count(("config", 2002)) == 2
    worktree_git = [kwargs for cmd, kwargs in git_calls if cmd[:2] in (["git", "symbolic-ref"], ["git", "config"])]
    assert worktree_git
    assert all(kwargs["user"] == 2002 and kwargs["group"] == 2002 for kwargs in worktree_git)


def test_ensure_workspace_invokes_slot_chown(
    tmp_path: Path, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, int | None]] = []
    real_chown = _chown_workspace

    def record_chown(ws_root: Path, slot_uid: int | None) -> None:
        calls.append((ws_root, slot_uid))
        # Delegate to the real chown so the subsequent `git config` as the
        # slot can stat the tree. On macOS dev (uid != 0) the real chown is
        # itself a no-op; on Linux+root in CI it hands the tree to the slot.
        real_chown(ws_root, slot_uid)

    monkeypatch.setattr("carter_omp.sandbox._chown_workspace", record_chown)
    mgr = SandboxManager(tmp_path / "workspaces")

    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=43,
        title="something is wrong",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=2001,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    assert calls == [(ws.root, 2001)]


def test_ensure_workspace_provisions_and_slot_owns_runtime_dirs(
    tmp_path: Path, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owned: dict[Path, tuple[int, int]] = {}
    runtime_paths: list[Path] = []
    real_chown = _chown_workspace

    def record_chown(ws_root: Path, slot_uid: int | None) -> None:
        assert slot_uid is not None
        paths = [
            ws_root / ".omp-tmp",
            ws_root / ".omp-xdg" / "data",
            ws_root / ".omp-xdg" / "data" / "omp",
            ws_root / ".omp-xdg" / "state",
            ws_root / ".omp-xdg" / "state" / "omp",
            ws_root / ".omp-xdg" / "cache",
            ws_root / ".omp-xdg" / "cache" / "omp",
            ws_root / ".omp-xdg" / "cache" / "bun-install",
        ]
        runtime_paths.extend(paths)
        for path in paths:
            assert path.is_dir()
            owned[path] = (slot_uid, slot_uid)
        # Same rationale as test_ensure_workspace_invokes_slot_chown: hand
        # the tree to the slot so the subsequent `git config` works under
        # real slot permissions in CI.
        real_chown(ws_root, slot_uid)

    monkeypatch.setattr("carter_omp.sandbox._chown_workspace", record_chown)
    mgr = SandboxManager(tmp_path / "workspaces")

    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=46,
        title="runtime perms",
        clone_url=str(upstream_repo),
        default_branch="main",
        slot_uid=2001,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    assert runtime_paths
    assert set(runtime_paths) == {
        ws.root / ".omp-tmp",
        ws.root / ".omp-xdg" / "data",
        ws.root / ".omp-xdg" / "data" / "omp",
        ws.root / ".omp-xdg" / "state",
        ws.root / ".omp-xdg" / "state" / "omp",
        ws.root / ".omp-xdg" / "cache",
        ws.root / ".omp-xdg" / "cache" / "omp",
        ws.root / ".omp-xdg" / "cache" / "bun-install",
    }
    assert set(owned.values()) == {(2001, 2001)}


def test_ensure_workspace_is_idempotent(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws1 = mgr.ensure_workspace(
        repo="octo/widget",
        number=5,
        title="t",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    ws2 = mgr.ensure_workspace(
        repo="octo/widget",
        number=5,
        title="t",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    assert ws1.repo_dir == ws2.repo_dir
    assert ws1.branch == ws2.branch


def test_ensure_workspace_existing_branch_starts_from_remote_head(tmp_path: Path, upstream_repo: Path) -> None:
    branch = "carter-omp/abc12345/existing-pr"
    seed = tmp_path / "remote-branch-seed"
    _git(["clone", str(upstream_repo), str(seed)], cwd=tmp_path)
    _git(["-C", str(seed), "checkout", "-b", branch], cwd=tmp_path)
    (seed / "README.md").write_text("from pr branch\n", encoding="utf-8")
    _git(["-C", str(seed), "add", "README.md"], cwd=tmp_path)
    subprocess.run(
        ["git", "commit", "-m", "pr branch"],
        cwd=str(seed),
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
    _git(["-C", str(seed), "push", "origin", branch], cwd=tmp_path)

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=77,
        title="follow up",
        clone_url=str(upstream_repo),
        default_branch="main",
        existing_branch=branch,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    assert ws.branch == branch
    assert (ws.repo_dir / "README.md").read_text(encoding="utf-8") == "from pr branch\n"


def test_remove_workspace(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=12,
        title="t",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    assert ws.repo_dir.exists()
    mgr.remove_workspace(repo="octo/widget", number=12)
    assert not ws.repo_dir.exists()
    assert not ws.root.exists()


def test_remove_workspace_prunes_pool_after_failed_worktree_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = SandboxManager(tmp_path)
    # Create a real repo_dir on disk so `repo_dir.exists()` is True on entry.
    ws_root = mgr.workspace_root("o/r", 7)
    repo_dir = ws_root / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    pool = mgr.pool_path("o/r")
    pool.mkdir(parents=True, exist_ok=True)
    (pool / ".git").mkdir(exist_ok=True)  # mark as a real git pool for the cleanup gate

    calls: list[tuple[list[str], object]] = []

    def fake_safe_run(cmd, **k):
        calls.append((list(cmd), k.get("cwd")))
        # The `worktree remove` "times out" (124) and does NOT delete repo_dir,
        # so the code must fall back to rmtree + prune. `prune` succeeds (0).
        if cmd[:3] == ["git", "worktree", "remove"]:
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)

    mgr.remove_workspace(repo="o/r", number=7)

    cmds = [c for c, _ in calls]
    # The dangling registration must have been pruned, in the correct pool.
    assert ["git", "worktree", "prune"] in cmds, (
        "remove_workspace did not prune pool metadata after a failed worktree remove"
    )
    prune_idx = next(i for i, (c, _) in enumerate(calls) if c == ["git", "worktree", "prune"])
    assert calls[prune_idx][1] == pool, "prune did not run in the repo's pool dir"
    # And the remove was attempted first (ordering: remove before prune).
    remove_idx = next(i for i, (c, _) in enumerate(calls) if c[:3] == ["git", "worktree", "remove"])
    assert remove_idx < prune_idx
    # The real checkout dir was cleaned up.
    assert not repo_dir.exists()


def test_remove_workspace_prunes_when_failed_remove_already_deleted_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The reviewer's case: `git worktree remove` deletes the checkout dir but is
    # killed (124) before clearing the pool's worktree registration. `repo_dir`
    # is gone by the time we check, so a guard on `repo_dir.exists()` would skip
    # the prune and leave dangling metadata; guarding on the return code must not.
    mgr = SandboxManager(tmp_path)
    ws_root = mgr.workspace_root("o/r", 9)
    repo_dir = ws_root / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    pool = mgr.pool_path("o/r")
    pool.mkdir(parents=True, exist_ok=True)
    (pool / ".git").mkdir(exist_ok=True)  # mark as a real git pool for the cleanup gate

    calls: list[tuple[list[str], object]] = []

    def fake_safe_run(cmd, **k):
        calls.append((list(cmd), k.get("cwd")))
        if cmd[:3] == ["git", "worktree", "remove"]:
            # Simulate git deleting the checkout, then dying before it could
            # unregister the worktree from the pool.
            repo_dir.rmdir()
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)

    mgr.remove_workspace(repo="o/r", number=9)

    cmds = [c for c, _ in calls]
    assert ["git", "worktree", "prune"] in cmds, (
        "prune was skipped after a failed remove that had already deleted the checkout"
    )
    prune_idx = next(i for i, (c, _) in enumerate(calls) if c == ["git", "worktree", "prune"])
    assert calls[prune_idx][1] == pool, "prune did not run in the repo's pool dir"


def test_redact_credentials_strips_userinfo() -> None:
    from carter_omp.sandbox import redact_credentials

    assert (
        redact_credentials("Cloning into 'x' from https://bot:ghp_secret@github.com/o/r.git failed")
        == "Cloning into 'x' from https://***@github.com/o/r.git failed"
    )
    # Multiple URLs in one string.
    assert (
        redact_credentials("a https://x:y@example.com b https://q:z@example.org c")
        == "a https://***@example.com b https://***@example.org c"
    )
    # No-op on strings without credentials.
    assert redact_credentials("plain message") == "plain message"
    assert redact_credentials(None) == ""


def test_git_command_error_redacts_url_in_args_and_stderr(tmp_path: Path) -> None:
    """An ENOENT-style git failure on a credentialed clone URL must not echo the token."""
    import pytest as _pytest

    from carter_omp.sandbox import _run

    cred_url = "https://bot:ghp_abc123secret@example.invalid/o/r.git"
    with _pytest.raises(Exception) as exc:
        _run(["git", "clone", cred_url, str(tmp_path / "out")])
    text = str(exc.value)
    assert "ghp_abc123secret" not in text
    assert "bot" not in text or "https://bot:" not in text
    assert "***" in text or "example.invalid" in text


def test_ensure_workspace_rewrites_credentialed_origin(tmp_path: Path, upstream_repo: Path) -> None:
    """A pool clone created by an older deploy with `https://user:pass@…` in
    `.git/config` must have its `origin` URL rewritten to the credential-free
    URL before the next fetch — credentials NEVER persist on disk."""
    mgr = SandboxManager(tmp_path / "workspaces")
    # Pre-seed the pool by hand, simulating an older deploy: clone, then
    # rewrite `origin` to a credentialed URL pointing at the same local bare.
    pool = mgr.pool_path("octo/widget")
    pool.parent.mkdir(parents=True, exist_ok=True)
    _git(["clone", "--filter=blob:none", str(upstream_repo), str(pool)], cwd=tmp_path)
    credentialed = "https://bot:ghp_seekrit@example.invalid/octo/widget.git"
    _git(["-C", str(pool), "remote", "set-url", "origin", credentialed], cwd=tmp_path)
    config = (pool / ".git" / "config").read_text()
    assert "ghp_seekrit" in config  # sanity: precondition

    # Now resolve through ensure_workspace using the clean URL we now own.
    # The fetch step itself will fail against the bogus example.invalid host,
    # so route through a clean local URL by setting it as the canonical
    # clone_url; the remote MUST be rewritten BEFORE fetch.
    mgr.ensure_workspace(
        repo="octo/widget",
        number=7,
        title="t",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    config_after = (pool / ".git" / "config").read_text()
    assert "ghp_seekrit" not in config_after, config_after
    assert "bot:" not in config_after, config_after
    # Origin now points at the clean URL.
    url = subprocess.run(
        ["git", "-C", str(pool), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert url == str(upstream_repo)


def test_push_force_with_lease_succeeds_after_local_amend(tmp_path: Path, upstream_repo: Path) -> None:
    """An agent amending an already-pushed commit (e.g. `--reset-author`) must
    still be able to push: `--force-with-lease` allows the local rewrite as
    long as origin still matches what we last fetched."""
    from carter_omp.git_ops import push as git_push

    # Clone, make a commit, push, then amend and push again.
    work = tmp_path / "work"
    _git(["clone", str(upstream_repo), str(work)], cwd=tmp_path)
    _git(["-C", str(work), "config", "user.email", "t@t"], cwd=tmp_path)
    _git(["-C", str(work), "config", "user.name", "t"], cwd=tmp_path)
    _git(["-C", str(work), "checkout", "-b", "carter-omp/abc/topic"], cwd=tmp_path)
    (work / "x.txt").write_text("a\n")
    _git(["-C", str(work), "add", "x.txt"], cwd=tmp_path)
    _git(["-C", str(work), "commit", "-m", "initial"], cwd=tmp_path)
    git_push(work, branch="carter-omp/abc/topic", expected_head=None, token=None)

    # Amend (rewrites the SHA at origin/carter-omp/abc/topic).
    (work / "x.txt").write_text("a-amended\n")
    _git(["-C", str(work), "add", "x.txt"], cwd=tmp_path)
    _git(["-C", str(work), "commit", "--amend", "--no-edit"], cwd=tmp_path)
    amended = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    result = git_push(work, branch="carter-omp/abc/topic", expected_head=None, token=None)
    assert result.head == amended

    # Origin's branch ref now matches the amended SHA.
    on_origin = subprocess.run(
        ["git", "-C", str(upstream_repo), "rev-parse", "refs/heads/carter-omp/abc/topic"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert on_origin == amended


def test_push_force_with_lease_refuses_when_origin_moved(tmp_path: Path, upstream_repo: Path) -> None:
    """If origin's branch ref has been moved by some other writer between our
    last fetch and this push, the lease MUST refuse — even though we're
    force-pushing."""
    from carter_omp.git_ops import GitCommandError
    from carter_omp.git_ops import push as git_push

    work = tmp_path / "work"
    _git(["clone", str(upstream_repo), str(work)], cwd=tmp_path)
    _git(["-C", str(work), "config", "user.email", "t@t"], cwd=tmp_path)
    _git(["-C", str(work), "config", "user.name", "t"], cwd=tmp_path)
    _git(["-C", str(work), "checkout", "-b", "carter-omp/abc/topic"], cwd=tmp_path)
    (work / "x.txt").write_text("a\n")
    _git(["-C", str(work), "add", "x.txt"], cwd=tmp_path)
    _git(["-C", str(work), "commit", "-m", "initial"], cwd=tmp_path)
    git_push(work, branch="carter-omp/abc/topic", expected_head=None, token=None)

    # A "sneaky" second writer publishes a different SHA to the same ref on
    # origin — pushed from an independent worktree, NOT seen by `work`'s
    # remote-tracking ref.
    intruder = tmp_path / "intruder"
    _git(["clone", str(upstream_repo), str(intruder)], cwd=tmp_path)
    _git(["-C", str(intruder), "config", "user.email", "i@i"], cwd=tmp_path)
    _git(["-C", str(intruder), "config", "user.name", "i"], cwd=tmp_path)
    _git(["-C", str(intruder), "checkout", "-b", "carter-omp/abc/topic", "origin/carter-omp/abc/topic"], cwd=tmp_path)
    (intruder / "x.txt").write_text("from-intruder\n")
    _git(["-C", str(intruder), "add", "x.txt"], cwd=tmp_path)
    _git(["-C", str(intruder), "commit", "--amend", "--no-edit"], cwd=tmp_path)
    _git(["-C", str(intruder), "push", "--force", "origin", "carter-omp/abc/topic"], cwd=tmp_path)

    # Now `work` tries to push another amended commit. The lease pins the
    # expected origin SHA to whatever `work`'s remote-tracking ref still
    # records — which is now stale — so origin's actual SHA differs and the
    # push must be refused.
    (work / "x.txt").write_text("from-us\n")
    _git(["-C", str(work), "add", "x.txt"], cwd=tmp_path)
    _git(["-C", str(work), "commit", "--amend", "--no-edit"], cwd=tmp_path)
    with pytest.raises(GitCommandError) as exc:
        git_push(work, branch="carter-omp/abc/topic", expected_head=None, token=None)
    assert (
        "stale info" in (exc.value.stderr + exc.value.stdout).lower()
        or "rejected" in (exc.value.stderr + exc.value.stdout).lower()
    )


def test_run_git_injects_safe_directory_and_subprocess_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from carter_omp.git_ops import _run_git

    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.git_ops.subprocess.run", fake_run)

    _run_git(
        ["status"],
        cwd=tmp_path,
        token=None,
        safe_directory=Path("/x"),
        user=2001,
        group=2001,
        extra_groups=[2000],
        umask=0o002,
    )

    env = captured["env"]
    assert isinstance(env, dict)
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "safe.directory"
    assert env["GIT_CONFIG_VALUE_0"] == "/x"
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert "protocol.ext.allow=never" in cmd
    assert captured["user"] == 2001
    assert captured["group"] == 2001
    assert captured["extra_groups"] == [2000]
    assert captured["umask"] == 0o002


def test_run_git_scopes_token_and_scrubs_parent_auth_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from carter_omp.git_ops import AUTH_ENV_VAR, _run_git

    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setenv("GITHUB_TOKEN", "parent-token")
    monkeypatch.setenv(AUTH_ENV_VAR, "parent-auth")
    monkeypatch.setattr("carter_omp.git_ops.subprocess.run", fake_run)
    auth_url = "https://github.com/octo/widget.git"

    _run_git(["ls-remote", auth_url], cwd=tmp_path, token="scoped-token", auth_url=auth_url)

    env = captured["env"]
    cmd = captured["cmd"]
    assert isinstance(env, dict)
    assert isinstance(cmd, list)
    assert env[AUTH_ENV_VAR].startswith("Authorization: Basic ")
    assert env[AUTH_ENV_VAR] != "parent-auth"
    assert "GITHUB_TOKEN" not in env
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert "--config-env" in cmd
    assert f"http.{auth_url}.extraHeader={AUTH_ENV_VAR}" in cmd
    assert "protocol.allow=never" in cmd
    assert "protocol.https.allow=always" in cmd
    assert "protocol.ext.allow=never" in cmd
    assert "core.hooksPath=/dev/null" in cmd
    assert "http.proxy=" in cmd
    assert "http.sslVerify=true" in cmd
    assert f"http.{auth_url}.proxy=" in cmd
    assert f"http.{auth_url}.sslVerify=true" in cmd
    assert f"http.{auth_url}.extraHeader=" in cmd


def test_run_git_kills_hung_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A `git` invocation that hangs past the timeout must be killed and
    raised as `GitCommandError(124)` rather than pinning the calling
    thread. The proxy already bounds the async caller via
    `asyncio.wait_for`, but the OS process only goes away because of this
    timeout."""
    from carter_omp.git_ops import GitCommandError, _run_git

    sleep = shutil.which("sleep")
    assert sleep is not None

    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    fake_git = fakebin / "git"
    # Use `exec` with an absolute path so the kill from `subprocess.run`'s
    # timeout actually terminates the wait — `sh` with a non-exec `sleep`
    # would keep the parent alive on SIGTERM, and the shim must not depend on
    # PATH (we point PATH at fakebin so `git` itself resolves to our shim).
    fake_git.write_text(f"#!/bin/sh\nexec {shlex.quote(sleep)} 30\n")
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", str(fakebin))

    with pytest.raises(GitCommandError) as exc:
        _run_git(["status"], cwd=tmp_path, token=None, timeout=0.5)
    assert exc.value.returncode == 124
    assert "timed out" in exc.value.stderr.lower()


# ---------------------------------------------------------------------------
# Partial-clone blob backfill (oh-my-pi#1818)
# ---------------------------------------------------------------------------


def _partial_clone_upstream(tmp_path: Path) -> Path:
    """Bare upstream that advertises ``uploadpack.allowFilter`` so partial
    clones over ``file://`` actually skip blobs (local-protocol clones
    otherwise ignore ``--filter``)."""
    repo = tmp_path / "partial-upstream.git"
    repo.mkdir()
    _git(["init", "--initial-branch=main", "--bare", str(repo)], cwd=tmp_path)
    _git(["-C", str(repo), "config", "uploadpack.allowFilter", "true"], cwd=tmp_path)
    _git(["-C", str(repo), "config", "uploadpack.allowAnySHA1InWant", "true"], cwd=tmp_path)
    seed = tmp_path / "partial-seed"
    seed.mkdir()
    _git(["init", "--initial-branch=main", str(seed)], cwd=tmp_path)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["-C", str(seed), "add", "."], cwd=tmp_path)
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "init"],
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
    _git(["-C", str(seed), "remote", "add", "origin", str(repo)], cwd=tmp_path)
    _git(["-C", str(seed), "push", "origin", "main"], cwd=tmp_path)
    return repo


def _commit_new_blob_upstream(upstream: Path, tmp_path: Path, *, path: str, content: str, ref: str = "main") -> str:
    """Add a fresh blob upstream and return the new commit SHA."""
    contrib = Path(tempfile.mkdtemp(dir=tmp_path, prefix=f"contrib-{path.replace('/', '_')}-"))
    _git(["clone", f"file://{upstream}", str(contrib)], cwd=tmp_path)
    (contrib / path).write_text(content, encoding="utf-8")
    _git(["-C", str(contrib), "add", path], cwd=tmp_path)
    subprocess.run(
        ["git", "-C", str(contrib), "commit", "-m", f"add {path}"],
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
    sha = subprocess.run(
        ["git", "-C", str(contrib), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _git(["-C", str(contrib), "push", "origin", f"HEAD:{ref}"], cwd=tmp_path)
    return sha


def _missing_object_oids(repo: Path, rev: str, *, history: bool = False) -> list[str]:
    """OIDs of promisor-deferred objects in ``rev``'s tree (or its whole history)."""
    depth = [] if history else ["-n1"]
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--objects", "--missing=print", *depth, rev],
        check=True,
        capture_output=True,
        text=True,
    )
    return [line[1:].split()[0] for line in proc.stdout.splitlines() if line.startswith("?")]


def test_fetch_ref_backfills_missing_blobs_into_partial_clone(tmp_path: Path) -> None:
    """Regression for oh-my-pi#1818: ``fetch_ref`` is called immediately before
    ``git worktree add origin/<ref>``. On a ``--filter=blob:none`` pool whose
    periodic ``fetch --prune`` inherited that filter, the ref's blobs are
    absent and the worktree-add triggers a promisor lazy fetch that — under
    proxy transport — has no PAT and dies. ``fetch_ref`` MUST materialize
    every reachable blob so the checkout never hits the lazy path."""
    upstream = _partial_clone_upstream(tmp_path)
    pool = tmp_path / "pool"
    _git(
        [
            "clone",
            "--filter=blob:none",
            "--no-tags",
            "--branch",
            "main",
            f"file://{upstream}",
            str(pool),
        ],
        cwd=tmp_path,
    )

    # Two new upstream commits → fresh blobs not yet pulled into the pool; the
    # first one's blob is history only (the tip replaces it).
    _commit_new_blob_upstream(upstream, tmp_path, path="payload.txt", content="v1 contents here\n")
    _commit_new_blob_upstream(upstream, tmp_path, path="payload.txt", content="v2 contents here\n")
    v1_blob = subprocess.run(
        ["git", "hash-object", "--stdin"], input="v1 contents here\n", check=True, capture_output=True, text=True
    ).stdout.strip()

    # Pool refresh mirrors `SandboxManager.ensure_clone` → inherits filter.
    git_fetch_prune(pool, token=None)
    missing_before = _missing_object_oids(pool, "origin/main")
    assert missing_before, (
        "test precondition broken: partial-clone fetch should leave at least one blob promisor-deferred"
    )

    # Pool config must show the partial-clone state we're recovering from.
    cfg_before = (pool / ".git" / "config").read_text(encoding="utf-8")
    assert "partialclonefilter = blob:none" in cfg_before
    assert "promisor = true" in cfg_before

    # The fix: fetch_ref backfills the tip tree's missing objects…
    git_fetch_ref(pool, "main", token=None)

    missing_after = _missing_object_oids(pool, "origin/main")
    assert missing_after == [], f"fetch_ref left missing objects: {missing_after}"
    # …and only those: re-downloading history (the old `--refetch`) cost a
    # full pack of the repo and minutes of index-pack CPU on every task.
    assert v1_blob in _missing_object_oids(pool, "origin/main", history=True)

    # And the partial-clone config is intact — `fetch_prune` stays cheap on
    # the next pool refresh; only the explicit pre-checkout fetch eagerly
    # fills blobs.
    cfg_after = (pool / ".git" / "config").read_text(encoding="utf-8")
    assert "partialclonefilter = blob:none" in cfg_after
    assert "promisor = true" in cfg_after

    # End-to-end: worktree add must succeed even if origin is unreachable —
    # the blobs are local now, no lazy fetch can fire.
    _git(["-C", str(pool), "remote", "set-url", "origin", "https://example.invalid/missing.git"], cwd=tmp_path)
    ws_dir = tmp_path / "ws"
    subprocess.run(
        ["git", "-C", str(pool), "worktree", "add", "-b", "verify-1818", str(ws_dir), "origin/main"],
        check=True,
        capture_output=True,
        text=True,
        env=os.environ | {"GIT_TERMINAL_PROMPT": "0"},
    )
    assert (ws_dir / "payload.txt").read_text(encoding="utf-8") == "v2 contents here\n"


def test_fetch_pr_head_backfills_missing_blobs_into_partial_clone(tmp_path: Path) -> None:
    """Same regression as ``test_fetch_ref_backfills…`` but on the PR-review
    path: ``fetch_pr_head`` precedes ``git worktree add --detach FETCH_HEAD``
    and so MUST eagerly fetch blobs reachable from the PR head."""
    upstream = _partial_clone_upstream(tmp_path)
    pool = tmp_path / "pool"
    _git(
        [
            "clone",
            "--filter=blob:none",
            "--no-tags",
            "--branch",
            "main",
            f"file://{upstream}",
            str(pool),
        ],
        cwd=tmp_path,
    )

    # Publish a PR head with a fresh blob.
    pr_sha = _commit_new_blob_upstream(
        upstream, tmp_path, path="pr.txt", content="pr blob payload\n", ref="refs/pull/7/head"
    )

    git_fetch_pr_head(pool, 7, token=None)
    missing_after = _missing_object_oids(pool, pr_sha)
    assert missing_after == [], f"fetch_pr_head left missing objects: {missing_after}"

    # End-to-end: a detached worktree add against the freshly-fetched PR head
    # succeeds without lazy-fetching against (now-broken) origin.
    _git(["-C", str(pool), "remote", "set-url", "origin", "https://example.invalid/missing.git"], cwd=tmp_path)
    ws_dir = tmp_path / "pr-ws"
    subprocess.run(
        ["git", "-C", str(pool), "worktree", "add", "--detach", str(ws_dir), "FETCH_HEAD"],
        check=True,
        capture_output=True,
        text=True,
        env=os.environ | {"GIT_TERMINAL_PROMPT": "0"},
    )
    assert (ws_dir / "pr.txt").read_text(encoding="utf-8") == "pr blob payload\n"


def _pool_with_tree_deferred_tip(tmp_path: Path) -> tuple[Path, Path, str]:
    """Partial-clone pool whose ``origin/main`` tip was fetched with ``tree:0``.

    Mirrors the corrupted/partial pool state behind carter-omp#151: the commit
    and ref are present, but the tip's tree objects (and their blobs) are
    missing locally.
    """
    upstream = _partial_clone_upstream(tmp_path)
    pool = tmp_path / "pool"
    _git(
        ["clone", "--filter=blob:none", "--no-tags", "--branch", "main", f"file://{upstream}", str(pool)],
        cwd=tmp_path,
    )
    contrib = Path(tempfile.mkdtemp(dir=tmp_path, prefix="nested-tip-"))
    _git(["clone", f"file://{upstream}", str(contrib)], cwd=tmp_path)
    (contrib / "pkg" / "deep").mkdir(parents=True)
    (contrib / "pkg" / "deep" / "leaf.txt").write_text("leaf\n", encoding="utf-8")
    (contrib / "pkg" / "README.md").write_text("pkg\n", encoding="utf-8")
    _git(["-C", str(contrib), "add", "."], cwd=tmp_path)
    subprocess.run(
        ["git", "-C", str(contrib), "commit", "-m", "nested tip"],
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
    tip = subprocess.run(
        ["git", "-C", str(contrib), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _git(["-C", str(contrib), "push", "origin", "main"], cwd=tmp_path)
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
        cwd=tmp_path,
    )
    return upstream, pool, tip


def test_fetch_ref_recursively_backfills_missing_trees_into_partial_clone(tmp_path: Path) -> None:
    """carter-omp#151: a missing tree hides its descendants from one
    ``rev-list --missing=print`` pass, so backfill must loop until the whole
    tip tree (trees + blobs) is local. An offline checkout proves no promisor
    lazy fetch remains."""
    _, pool, tip = _pool_with_tree_deferred_tip(tmp_path)
    assert _missing_object_oids(pool, "origin/main"), "precondition: tree:0 fetch must defer tip trees"

    git_fetch_ref(pool, "main", token=None)

    assert _missing_object_oids(pool, tip) == []
    _git(["-C", str(pool), "remote", "set-url", "origin", "https://example.invalid/missing.git"], cwd=tmp_path)
    ws_dir = tmp_path / "ws-tree-backfill"
    subprocess.run(
        ["git", "-C", str(pool), "worktree", "add", "-b", "verify-tree-backfill", str(ws_dir), tip],
        check=True,
        capture_output=True,
        text=True,
        env=os.environ | {"GIT_TERMINAL_PROMPT": "0"},
    )
    assert (ws_dir / "pkg" / "deep" / "leaf.txt").read_text(encoding="utf-8") == "leaf\n"


def test_backfill_commit_materializes_missing_head_tree(tmp_path: Path) -> None:
    _, pool, tip = _pool_with_tree_deferred_tip(tmp_path)
    assert _missing_object_oids(pool, tip)

    git_backfill_commit(pool, tip, token=None)

    assert _missing_object_oids(pool, tip) == []


@pytest.mark.parametrize("bad_commit", ["HEAD", "main", "--upload-pack=evil", "a" * 39, "g" * 40, "a" * 41])
def test_backfill_commit_rejects_non_oid(tmp_path: Path, bad_commit: str) -> None:
    with pytest.raises(ValueError, match="invalid commit id"):
        git_backfill_commit(tmp_path, bad_commit, token=None)


def test_ensure_workspace_backfills_missing_trees_before_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With lazy promisor fetching disabled (the sandbox has no credentials),
    a pool whose start tip lacks tree objects must be repaired before
    ``git worktree add`` runs."""
    upstream, pool, _ = _pool_with_tree_deferred_tip(tmp_path)
    mgr = SandboxManager(tmp_path / "workspaces", transport=LocalGitTransport(token=None))
    staged_pool = mgr.pool_path("octo/widget")
    staged_pool.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(pool), str(staged_pool))
    monkeypatch.setenv("GIT_NO_LAZY_FETCH", "1")

    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=151,
        title="missing head trees",
        clone_url=f"file://{upstream}",
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    assert (ws.repo_dir / "pkg" / "deep" / "leaf.txt").read_text(encoding="utf-8") == "leaf\n"
    assert _missing_object_oids(ws.repo_dir, "HEAD") == []


def test_ensure_workspace_repairs_existing_worktree_missing_head_tree(tmp_path: Path) -> None:
    """A resumed worktree whose HEAD references a missing subtree is repaired
    through the transport before the agent runs (carter-omp#151)."""
    upstream, pool, tip = _pool_with_tree_deferred_tip(tmp_path)
    mgr = SandboxManager(tmp_path / "workspaces", transport=LocalGitTransport(token=None))
    staged_pool = mgr.pool_path("octo/widget")
    staged_pool.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(pool), str(staged_pool))
    ws_root = mgr.workspace_root("octo/widget", 153)
    repo_dir = ws_root / "repo"
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    branch = "carter-omp/abc12345/missing-head-tree"
    _git(
        ["-C", str(staged_pool), "worktree", "add", "--no-checkout", "-b", branch, str(repo_dir), tip],
        cwd=tmp_path,
    )
    assert _missing_object_oids(repo_dir, "HEAD"), "precondition: worktree HEAD tree must be missing"

    mgr.ensure_workspace(
        repo="octo/widget",
        number=153,
        title="resume missing head tree",
        clone_url=f"file://{upstream}",
        default_branch="main",
        existing_branch=branch,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    assert _missing_object_oids(repo_dir, "HEAD") == []


def test_ensure_workspace_skips_backfill_for_legacy_transport(tmp_path: Path, upstream_repo: Path) -> None:
    """Consumer transports written before `backfill_commit` existed must still
    work: the optional repair is skipped instead of raising AttributeError."""
    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=154,
        title="legacy transport",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    class _LegacyTransport:
        def fetch_pool(self, *, repo: str, pool_dir: Path) -> None:
            del repo, pool_dir

    mgr.transport = _LegacyTransport()  # type: ignore[assignment]
    resumed = mgr.ensure_workspace(
        repo="octo/widget",
        number=154,
        title="legacy transport",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    assert resumed.repo_dir == ws.repo_dir


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: GitHubError(504, "git backfill_commit timed out"),
        lambda: httpx.ConnectTimeout("connect timeout"),
    ],
)
def test_ensure_workspace_logs_proxy_backfill_failures(tmp_path: Path, upstream_repo: Path, exc_factory: Any) -> None:
    """Proxy HTTP/timeout failures in backfill stay best-effort."""
    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=155,
        title="proxy backfill error",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    class _FailingTransport(_RecordingTransport):
        def backfill_commit(self, *, repo: str, pool_dir: Path, commit: str) -> None:
            del repo, pool_dir, commit
            raise exc_factory()

    mgr.transport = _FailingTransport()
    resumed = mgr.ensure_workspace(
        repo="octo/widget",
        number=155,
        title="proxy backfill error",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    assert resumed.repo_dir == ws.repo_dir


class _AdvancingMainTransport(LocalGitTransport):
    """Advance ``refs/remotes/origin/main`` during the first backfill call.

    Simulates a concurrent fetch updating the remote-tracking ref after
    ``_backfill_pool_rev`` resolved the old tip.
    """

    def __init__(self) -> None:
        super().__init__(token=None)
        self.advanced = False

    def backfill_commit(self, *, repo: str, pool_dir: Path, commit: str) -> None:
        super().backfill_commit(repo=repo, pool_dir=pool_dir, commit=commit)
        if not self.advanced:
            _git(
                ["-C", str(pool_dir), "fetch", "origin", "+refs/heads/race:refs/remotes/origin/main"],
                cwd=pool_dir,
            )
            self.advanced = True


def _push_race_branch(upstream: Path, tmp_path: Path) -> tuple[str, str]:
    main_head = subprocess.run(
        ["git", "-C", str(upstream), "rev-parse", "main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    contrib = tmp_path / "race-contrib"
    _git(["clone", str(upstream), str(contrib)], cwd=tmp_path)
    (contrib / "race.txt").write_text("raced tip\n", encoding="utf-8")
    _git(["-C", str(contrib), "add", "race.txt"], cwd=tmp_path)
    subprocess.run(
        ["git", "-C", str(contrib), "commit", "-m", "race tip"],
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
    _git(["-C", str(contrib), "push", "origin", "HEAD:refs/heads/race"], cwd=tmp_path)
    return main_head, str(contrib)


def test_ensure_workspace_pins_backfilled_commit_when_origin_ref_advances(tmp_path: Path, upstream_repo: Path) -> None:
    main_head, _ = _push_race_branch(upstream_repo, tmp_path)
    mgr = SandboxManager(tmp_path / "workspaces", transport=_AdvancingMainTransport())
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=156,
        title="ref race",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    head = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == main_head
    assert not (ws.repo_dir / "race.txt").exists()


def test_ensure_release_workspace_pins_backfilled_commit_when_origin_ref_advances(
    tmp_path: Path, upstream_repo: Path
) -> None:
    main_head, _ = _push_race_branch(upstream_repo, tmp_path)
    mgr = SandboxManager(tmp_path / "workspaces", transport=_AdvancingMainTransport())
    ws = mgr.ensure_release_workspace(
        repo="octo/widget",
        clone_url=str(upstream_repo),
        default_branch="main",
        tag="v1.2.5",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    head = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head == main_head
    assert not (ws.repo_dir / "race.txt").exists()


def test_ensure_workspace_backfills_existing_worktree_head_on_resume(tmp_path: Path, upstream_repo: Path) -> None:
    """Resumed worktrees are repaired too: the existing checkout's HEAD sha is
    sent to the credential-bearing transport before the agent starts."""
    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=152,
        title="resume backfill",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    head = subprocess.run(
        ["git", "-C", str(ws.repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    recording = _RecordingTransport()
    mgr.transport = recording
    mgr.ensure_workspace(
        repo="octo/widget",
        number=152,
        title="resume backfill",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    assert (
        "backfill_commit",
        {"repo": "octo/widget", "pool_dir": mgr.pool_path("octo/widget"), "commit": head},
    ) in recording.calls


# ---------------------------------------------------------------------------
# NativesCache integration into ensure_workspace
# ---------------------------------------------------------------------------


def _seed_native_dir(repo_dir: Path) -> Path:
    native_dir = repo_dir / "packages" / "natives" / "native"
    native_dir.mkdir(parents=True, exist_ok=True)
    return native_dir


def test_ensure_workspace_without_cache_leaves_native_dir_untouched(tmp_path: Path, upstream_repo: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=10,
        title="no cache",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    assert mgr.natives_cache is None
    # No `packages/natives/native/` was tracked in the upstream, and no cache
    # is configured → the directory wasn't created by populate.
    assert not (ws.repo_dir / "packages" / "natives" / "native").exists()


def test_ensure_workspace_populates_from_natives_cache(tmp_path: Path, upstream_repo: Path) -> None:
    from carter_omp.natives_cache import NativesCache, compute_key, target_triple

    cache = NativesCache(tmp_path / "natives-cache")
    mgr = SandboxManager(tmp_path / "workspaces", natives_cache=cache)

    # First workspace: stage built artifacts, capture under the workspace's key.
    ws1 = mgr.ensure_workspace(
        repo="octo/widget",
        number=11,
        title="producer",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    native_dir1 = _seed_native_dir(ws1.repo_dir)
    # Mirror the napi build output set. The filename must match the live
    # `target_triple()` value or the populate path won't recognize it.
    triple = target_triple()
    (native_dir1 / f"pi_natives.{triple}.node").write_bytes(b"ELFx")
    (native_dir1 / "index.d.ts").write_text("export const X: number;\n")
    (native_dir1 / "index.js").write_text("export const X = 1;\n")
    (native_dir1 / "embedded-addon.js").write_text("export const embeddedAddon = null;\n")
    key = compute_key(ws1.repo_dir)  # default target = target_triple()
    assert cache.capture("octo/widget", key, native_dir1) is not None

    # Second workspace on the same source HEAD: ensure_workspace auto-populates.
    # compute_key uses target_triple() at call time. To make the test
    # platform-independent, override populate to use the same key explicitly.
    ws2 = mgr.ensure_workspace(
        repo="octo/widget",
        number=12,
        title="consumer",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    native_dir2 = ws2.repo_dir / "packages" / "natives" / "native"
    # The auto-populate path used the real target_triple() — which matches
    # the host that just captured. So the same key applies and files appear.
    assert native_dir2.is_dir(), "populate should have created native/ on hit"
    node_name = f"pi_natives.{triple}.node"
    assert (native_dir2 / node_name).read_bytes() == b"ELFx"
    cached_node = cache.entry_dir("octo/widget", key) / node_name
    ws2_node = native_dir2 / node_name
    ws2_node.write_bytes(b"workspace rewrite")
    assert cached_node.read_bytes() == b"ELFx"


def test_ensure_workspace_cache_miss_is_silent_noop(tmp_path: Path, upstream_repo: Path) -> None:
    from carter_omp.natives_cache import NativesCache

    cache = NativesCache(tmp_path / "empty-cache")
    mgr = SandboxManager(tmp_path / "workspaces", natives_cache=cache)
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=13,
        title="miss",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    # Cache is empty so the workspace ends up identical to the no-cache case.
    assert ws.repo_dir.is_dir()
    assert not (ws.repo_dir / "packages" / "natives" / "native").exists()


def test_repo_lock_is_per_repo_identity(tmp_path: Path) -> None:
    mgr = SandboxManager(tmp_path)
    assert mgr._repo_lock("o/r") is mgr._repo_lock("o/r")
    assert mgr._repo_lock("o/r") is not mgr._repo_lock("o/r2")


def test_repo_lock_serializes_same_repo(tmp_path: Path) -> None:
    # Deterministic: while one thread holds the repo lock, a probe from a
    # DIFFERENT thread must fail to acquire the SAME repo's lock non-blockingly.
    mgr = SandboxManager(tmp_path)
    held = threading.Event()
    release = threading.Event()
    probe_result: dict[str, bool] = {}

    def holder() -> None:
        with mgr._repo_lock("o/r"):
            held.set()
            assert release.wait(2.0), "probe never completed"

    def probe() -> None:
        assert held.wait(2.0), "holder never acquired the lock"
        lock = mgr._repo_lock("o/r")
        got = lock.acquire(blocking=False)
        probe_result["acquired"] = got
        if got:
            lock.release()
        release.set()

    th = threading.Thread(target=holder)
    tp = threading.Thread(target=probe)
    th.start()
    tp.start()
    th.join(3.0)
    tp.join(3.0)
    # Same repo, held cross-thread -> non-blocking acquire MUST fail.
    assert probe_result.get("acquired") is False, (
        "same-repo lock was acquirable from another thread while held (did not serialize)"
    )


def test_repo_lock_allows_distinct_repos_to_overlap(tmp_path: Path) -> None:
    # Deterministic: holding one repo's lock must NOT block acquiring a
    # DIFFERENT repo's lock from another thread.
    mgr = SandboxManager(tmp_path)
    held = threading.Event()
    release = threading.Event()
    probe_result: dict[str, bool] = {}

    def holder() -> None:
        with mgr._repo_lock("o/a"):
            held.set()
            assert release.wait(2.0), "probe never completed"

    def probe() -> None:
        assert held.wait(2.0), "holder never acquired the lock"
        lock = mgr._repo_lock("o/b")
        got = lock.acquire(blocking=False)
        probe_result["acquired"] = got
        if got:
            lock.release()
        release.set()

    th = threading.Thread(target=holder)
    tp = threading.Thread(target=probe)
    th.start()
    tp.start()
    th.join(3.0)
    tp.join(3.0)
    # Distinct repos -> the other lock is free -> non-blocking acquire succeeds.
    assert probe_result.get("acquired") is True, (
        "distinct-repo lock was NOT acquirable while an unrelated repo's lock was held"
    )


def test_ensure_workspace_acquires_repo_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = SandboxManager(tmp_path)
    mgr.natives_cache = None
    real = threading.RLock()
    events: list[str | tuple[str, str]] = []

    class Rec:
        def __enter__(self) -> Rec:
            events.append("acquire")
            real.acquire()
            return self

        def __exit__(self, *a: object) -> bool:
            real.release()
            events.append("release")
            return False

    def fake_lock(repo: str) -> Rec:
        events.append(("lock", repo))
        return Rec()

    monkeypatch.setattr(mgr, "_repo_lock", fake_lock)
    mgr.transport = _RecordingTransport()
    ok = subprocess.CompletedProcess(["x"], 0, "", "")
    monkeypatch.setattr("carter_omp.sandbox._run", lambda *a, **k: ok)
    monkeypatch.setattr("carter_omp.sandbox._safe_run", lambda *a, **k: ok)
    monkeypatch.setattr("carter_omp.sandbox._chown_workspace", lambda *a, **k: None)
    monkeypatch.setattr("carter_omp.sandbox._share_git_metadata_with_slots", lambda *a, **k: None)
    monkeypatch.setattr("carter_omp.sandbox._provision_runtime_dirs", lambda *a, **k: None)

    ws = mgr.ensure_workspace(
        repo="o/r",
        number=1,
        title="t",
        clone_url="https://x/o/r.git",
        default_branch="main",
        author_name="n",
        author_email="e@e",
        slot_uid=None,
    )
    assert ("lock", "o/r") in events
    assert events.count("acquire") == 1
    assert events.count("release") == 1
    assert ws.repo_full_name == "o/r"


def test_remove_workspace_acquires_repo_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = SandboxManager(tmp_path)
    events: list[str | tuple[str, str]] = []
    real = threading.RLock()

    class Rec:
        def __enter__(self) -> Rec:
            events.append("acquire")
            real.acquire()
            return self

        def __exit__(self, *a: object) -> bool:
            real.release()
            events.append("release")
            return False

    monkeypatch.setattr(mgr, "_repo_lock", lambda repo: (events.append(("lock", repo)), Rec())[1])
    # ws_root does not exist -> remove_workspace just no-ops inside the lock
    mgr.remove_workspace(repo="o/r", number=99)
    assert ("lock", "o/r") in events
    assert events.count("acquire") == 1 and events.count("release") == 1


def test_safe_run_timeout_returns_124(monkeypatch: pytest.MonkeyPatch) -> None:
    import carter_omp.sandbox as s

    seen: dict[str, object] = {}

    def boom(*a: object, **k: object) -> subprocess.CompletedProcess:
        seen["timeout"] = k.get("timeout")
        cmd = a[0] if a else k.get("args", ["git"])
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=1)  # type: ignore

    monkeypatch.setattr("carter_omp.sandbox.subprocess.run", boom)
    r = s._safe_run(["git", "status"])
    assert r.returncode == 124
    assert seen["timeout"] == s._DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT


def test_run_timeout_raises_git_command_error_124(monkeypatch: pytest.MonkeyPatch) -> None:
    import carter_omp.sandbox as s

    seen: dict[str, object] = {}

    def boom(*a: object, **k: object) -> subprocess.CompletedProcess:
        seen["timeout"] = k.get("timeout")
        cmd = a[0] if a else k.get("args", ["git"])
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=1)  # type: ignore

    monkeypatch.setattr("carter_omp.sandbox.subprocess.run", boom)
    with pytest.raises(s.GitCommandError) as exc:
        s._run(["git", "status"])
    assert exc.value.returncode == 124
    assert seen["timeout"] == s._DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT


def test_ensure_workspace_raises_when_local_branch_probe_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = SandboxManager(tmp_path)
    mgr.natives_cache = None
    mgr.transport = _RecordingTransport()

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in cmd and cmd[-1].startswith("refs/heads/"):
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)
    monkeypatch.setattr("carter_omp.sandbox._run", lambda *a, **k: subprocess.CompletedProcess(["x"], 0, "", ""))
    monkeypatch.setattr("carter_omp.sandbox._chown_workspace", lambda *a, **k: None)
    monkeypatch.setattr("carter_omp.sandbox._share_git_metadata_with_slots", lambda *a, **k: None)
    monkeypatch.setattr("carter_omp.sandbox._provision_runtime_dirs", lambda *a, **k: None)

    with pytest.raises(GitCommandError):
        mgr.ensure_workspace(
            repo="o/r",
            number=1,
            title="t",
            clone_url="https://x/o/r.git",
            default_branch="main",
            author_name="n",
            author_email="e@e",
            existing_branch="feature/x",
            slot_uid=None,
        )


def test_ensure_workspace_raises_when_remote_branch_probe_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = SandboxManager(tmp_path)
    mgr.natives_cache = None
    mgr.transport = _RecordingTransport()

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in cmd and cmd[-1].startswith("refs/heads/"):
            return subprocess.CompletedProcess(cmd, 128, "", "")
        if "rev-parse" in cmd and cmd[-1].startswith("refs/remotes/origin/"):
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)
    monkeypatch.setattr("carter_omp.sandbox._run", lambda *a, **k: subprocess.CompletedProcess(["x"], 0, "", ""))
    monkeypatch.setattr("carter_omp.sandbox._chown_workspace", lambda *a, **k: None)
    monkeypatch.setattr("carter_omp.sandbox._share_git_metadata_with_slots", lambda *a, **k: None)
    monkeypatch.setattr("carter_omp.sandbox._provision_runtime_dirs", lambda *a, **k: None)

    with pytest.raises(GitCommandError):
        mgr.ensure_workspace(
            repo="o/r",
            number=1,
            title="t",
            clone_url="https://x/o/r.git",
            default_branch="main",
            author_name="n",
            author_email="e@e",
            existing_branch="feature/x",
            slot_uid=None,
        )


def test_ensure_workspace_raises_when_symbolic_ref_probe_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = SandboxManager(tmp_path)
    mgr.natives_cache = None
    mgr.transport = _RecordingTransport()

    # Force the repo_exists=True branch: the worktree already has a .git.
    repo_dir = mgr.workspace_root("o/r", 1) / "repo"
    (repo_dir / ".git").mkdir(parents=True)

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)
    monkeypatch.setattr("carter_omp.sandbox._run", lambda *a, **k: subprocess.CompletedProcess(["x"], 0, "", ""))
    monkeypatch.setattr("carter_omp.sandbox._chown_workspace", lambda *a, **k: None)
    monkeypatch.setattr("carter_omp.sandbox._share_git_metadata_with_slots", lambda *a, **k: None)
    monkeypatch.setattr("carter_omp.sandbox._provision_runtime_dirs", lambda *a, **k: None)
    monkeypatch.setattr("carter_omp.sandbox._git_env_for_repo", lambda *a, **k: {})

    with pytest.raises(GitCommandError):
        mgr.ensure_workspace(
            repo="o/r",
            number=1,
            title="t",
            clone_url="https://x/o/r.git",
            default_branch="main",
            author_name="n",
            author_email="e@e",
            existing_branch="feature/x",
            slot_uid=None,
        )


def test_remove_workspace_real_prune_clears_dangling_registration(
    tmp_path: Path, upstream_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Integration guard: the other prune tests fully mock `_safe_run`, so the
    # REAL `git worktree prune` never runs and the stale-metadata risk this
    # patch targets is not actually exercised. Here we build a real workspace
    # (real pool clone + real worktree registration), fake ONLY the
    # `git worktree remove` to "time out" (124), and let the real rmtree+prune
    # run. The dangling registration must actually be gone afterward, and a
    # fresh add at the same path must succeed — the real integration risk.
    import carter_omp.sandbox as s

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=21,
        title="t",
        clone_url=str(upstream_repo),
        default_branch="main",
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    pool = mgr.pool_path("octo/widget")
    repo_dir = ws.repo_dir
    assert repo_dir.exists()
    listed = subprocess.run(
        ["git", "-C", str(pool), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert str(repo_dir) in listed  # sanity: registration exists

    real_safe_run = s._safe_run

    def fake_safe_run(cmd: list[str], **k: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "worktree", "remove"]:
            # A remove that "times out" without unregistering — the source must
            # then rmtree the checkout and run the REAL prune to clear metadata.
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return real_safe_run(cmd, **k)

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)

    mgr.remove_workspace(repo="octo/widget", number=21)

    listed_after = subprocess.run(
        ["git", "-C", str(pool), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert str(repo_dir) not in listed_after, listed_after
    # The path is genuinely reusable again — the actual failure the fix prevents.
    subprocess.run(
        ["git", "-C", str(pool), "worktree", "add", "--detach", str(repo_dir), "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert repo_dir.exists()


def test_worktree_add_cleans_partial_state_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A `git worktree add` killed mid-op (124) or otherwise failing must leave no
    # partial checkout and no dangling registration, or the event retry poisons
    # itself on the same path.
    import carter_omp.sandbox as s

    pool = tmp_path / "pool"
    pool.mkdir()
    repo_dir = tmp_path / "ws" / "repo"
    repo_dir.mkdir(parents=True)
    (repo_dir / "leftover").write_text("partial", encoding="utf-8")

    def boom_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        raise s.GitCommandError(cmd, 124, "", "timed out")

    pruned: list[list[str]] = []

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        pruned.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox._run", boom_run)
    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)

    with pytest.raises(GitCommandError) as exc:
        s._worktree_add(["git", "worktree", "add", str(repo_dir), "main"], pool=pool, repo_dir=repo_dir)

    assert exc.value.returncode == 124  # the original add failure is surfaced
    assert not repo_dir.exists()  # partial checkout removed
    assert ["git", "worktree", "prune"] in pruned  # pool pruned


def test_worktree_add_raises_prune_failure_chained_from_add_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # If the cleanup prune ALSO fails, that failure must be raised (a dangling
    # registration left behind is what poisons the retry) — chained from the
    # original add error so the root cause is not lost.
    import carter_omp.sandbox as s

    pool = tmp_path / "pool"
    pool.mkdir()
    repo_dir = tmp_path / "ws" / "repo"
    repo_dir.mkdir(parents=True)

    add_err = s.GitCommandError(["git", "worktree", "add"], 1, "", "add failed")

    def boom_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        raise add_err

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 124, "", "prune timed out")

    monkeypatch.setattr("carter_omp.sandbox._run", boom_run)
    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)

    with pytest.raises(GitCommandError) as exc:
        s._worktree_add(["git", "worktree", "add", str(repo_dir), "main"], pool=pool, repo_dir=repo_dir)

    assert exc.value.returncode == 124  # the PRUNE failure (124), not the add (1)
    assert exc.value.__cause__ is add_err  # chained from the add error


def test_ensure_clone_fails_before_fetch_when_origin_probe_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An older deploy may have baked `https://user:pass@…` into origin;
    # `_reset_origin_url` rewrites it before fetch so the PAT never persists. A
    # timed-out `git remote get-url origin` (124) is indeterminate — ensure_clone
    # must fail closed BEFORE fetch_pool rather than fetch against a possibly-
    # credentialed origin.
    mgr = SandboxManager(tmp_path / "workspaces")
    pool = mgr.pool_path("octo/widget")
    (pool / ".git").mkdir(parents=True)  # take the idempotent-refresh path

    transport = _RecordingTransport()
    mgr.transport = transport

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        if cmd[:4] == ["git", "remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)

    with pytest.raises(GitCommandError):
        mgr.ensure_clone(repo="octo/widget", clone_url="https://github.com/octo/widget.git", default_branch="main")
    assert not any(name == "fetch_pool" for name, _ in transport.calls), (
        "fetch_pool ran despite an indeterminate origin probe — a legacy credential could persist and be reused"
    )


def test_remove_workspace_raises_when_prune_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # After a failed `git worktree remove`, `git worktree prune` is the step that
    # clears the dangling registration. If prune ITSELF fails (incl. a 124
    # timeout), remove_workspace must raise so the cleanup event retries — not
    # record success while stale metadata still blocks the next add.
    mgr = SandboxManager(tmp_path)
    ws_root = mgr.workspace_root("o/r", 31)
    repo_dir = ws_root / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    pool = mgr.pool_path("o/r")
    pool.mkdir(parents=True, exist_ok=True)
    (pool / ".git").mkdir(exist_ok=True)  # mark as a real git pool for the cleanup gate

    calls: list[list[str]] = []

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[:3] == ["git", "worktree", "remove"]:
            # Distinct code (1, NOT 124) so the assertion below proves the raised
            # error came from PRUNE, not from the remove failure.
            return subprocess.CompletedProcess(cmd, 1, "", "remove failed")
        if cmd[:3] == ["git", "worktree", "prune"]:
            return subprocess.CompletedProcess(cmd, 124, "", "prune timed out")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)

    with pytest.raises(GitCommandError) as exc:
        mgr.remove_workspace(repo="o/r", number=31)
    # Prune actually ran, and the surfaced error is prune's (124) — not remove's (1).
    assert ["git", "worktree", "prune"] in calls, "prune did not run after a failed remove"
    assert exc.value.returncode == 124


def test_remove_workspace_prunes_when_checkout_already_gone_on_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A prior remove/worktree-add killed mid-flight can leave the checkout gone
    # but the pool's worktree registration dangling. On the NEXT remove_workspace
    # the checkout is already missing on entry, yet the stale registration must
    # still be pruned — the old `if repo_dir.exists()` guard skipped it entirely.
    mgr = SandboxManager(tmp_path)
    ws_root = mgr.workspace_root("o/r", 33)
    repo_dir = ws_root / "repo"
    ws_root.mkdir(parents=True, exist_ok=True)  # ws_root present, but NO repo_dir
    pool = mgr.pool_path("o/r")
    pool.mkdir(parents=True, exist_ok=True)
    (pool / ".git").mkdir(exist_ok=True)  # mark as a real git pool for the cleanup gate
    assert not repo_dir.exists()  # precondition: checkout already gone

    calls: list[list[str]] = []

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)

    mgr.remove_workspace(repo="o/r", number=33)

    # No `git worktree remove` (nothing to remove), but prune MUST run to clear
    # any dangling registration for the missing path.
    assert ["git", "worktree", "prune"] in calls, (
        "prune was skipped for a checkout already gone on entry — dangling registration would persist"
    )
    assert not any(c[:3] == ["git", "worktree", "remove"] for c in calls)
    assert not ws_root.exists()  # ws_root still cleaned up


def test_remove_workspace_no_git_ops_when_pool_is_not_a_real_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `ensure_clone` mkdir's the pool dir BEFORE cloning, so a failed first clone
    # can leave a non-git dir at pool_path. A later remove_workspace (e.g. on
    # reopen) must NOT run `git worktree prune` there — it would error on a
    # non-git dir and raise. It must be a clean no-op that still clears ws_root.
    mgr = SandboxManager(tmp_path)
    ws_root = mgr.workspace_root("o/r", 41)
    ws_root.mkdir(parents=True, exist_ok=True)
    pool = mgr.pool_path("o/r")
    pool.mkdir(parents=True, exist_ok=True)  # exists but is NOT a git repo (no .git/HEAD)

    calls: list[list[str]] = []

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 128, "", "not a git repository")

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)

    # Must NOT raise despite the pool dir existing.
    mgr.remove_workspace(repo="o/r", number=41)

    assert calls == [], "ran git in a non-git pool dir — would error and raise on cleanup"
    assert not ws_root.exists()  # ws_root still cleaned up


def test_remove_workspace_skips_prune_on_repeat_close_after_full_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A fully-cleaned workspace has no ws_root. A duplicate/repeat close (GitHub
    # can redeliver a close webhook) must NOT run a speculative `git worktree
    # prune` on the shared pool every time — there is no dangling registration
    # once the first cleanup succeeded. Guarded by `ws_root.exists()`.
    mgr = SandboxManager(tmp_path)
    ws_root = mgr.workspace_root("o/r", 43)
    repo_dir = ws_root / "repo"
    pool = mgr.pool_path("o/r")
    pool.mkdir(parents=True, exist_ok=True)
    (pool / ".git").mkdir(exist_ok=True)  # a REAL git pool (persists across closes)
    assert not ws_root.exists() and not repo_dir.exists()  # already fully cleaned

    calls: list[list[str]] = []

    def fake_safe_run(cmd: list[str], **k: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("carter_omp.sandbox._safe_run", fake_safe_run)

    mgr.remove_workspace(repo="o/r", number=43)

    assert calls == [], "repeat close ran a spurious git worktree prune on an already-clean workspace"


def _seed_reclaimable_workspace(mgr: SandboxManager, repo: str, number: int) -> Path:
    """Lay out a workspace with dep caches, session state, and source files."""
    ws_root = mgr.workspace_root(repo, number)
    for rel in (
        "repo/node_modules/left-pad",
        "repo/packages/tui/node_modules/dep",
        "repo/src",
        ".omp-session",
        ".omp-xdg/cache/bun-install",
        ".omp-xdg/state/omp",
        ".omp-tmp",
        "artifacts",
        "cargo-target/debug",
    ):
        (ws_root / rel).mkdir(parents=True)
    (ws_root / "repo/node_modules/left-pad/index.js").write_text("x", encoding="utf-8")
    (ws_root / "repo/packages/tui/node_modules/dep/index.js").write_text("x", encoding="utf-8")
    (ws_root / "repo/src/keep.ts").write_text("keep", encoding="utf-8")
    (ws_root / ".omp-session/session.jsonl").write_text("{}", encoding="utf-8")
    (ws_root / ".omp-xdg/cache/bun-install/pkg.tgz").write_text("x", encoding="utf-8")
    (ws_root / ".omp-xdg/state/omp/state.json").write_text("{}", encoding="utf-8")
    (ws_root / ".omp-tmp/scratch").write_text("x", encoding="utf-8")
    (ws_root / "artifacts/run.log").write_text("x", encoding="utf-8")
    return ws_root


def test_reclaim_workspace_caches_strips_dep_caches_and_preserves_state(tmp_path: Path) -> None:
    # Contract: node_modules (root + nested) and the XDG cache/tmp go away;
    # everything a `--continue` resume needs (session, source, artifacts,
    # non-cache XDG state) survives; no `.trash-*` staging dirs are left.
    mgr = SandboxManager(tmp_path / "workspaces")
    ws_root = _seed_reclaimable_workspace(mgr, "octo/widget", 7)

    assert mgr.reclaim_workspace_caches(repo="octo/widget", number=7) is True

    assert not (ws_root / "repo/node_modules").exists()
    assert not (ws_root / "repo/packages/tui/node_modules").exists()
    assert not (ws_root / ".omp-xdg/cache").exists()
    assert not (ws_root / ".omp-tmp").exists()
    # Per-workspace cargo target survives so retries/resumes reuse build output.
    assert (ws_root / "cargo-target/debug").is_dir()
    assert (ws_root / "repo/src/keep.ts").read_text(encoding="utf-8") == "keep"
    assert (ws_root / ".omp-session/session.jsonl").exists()
    assert (ws_root / ".omp-xdg/state/omp/state.json").exists()
    assert (ws_root / "artifacts/run.log").exists()
    assert not list(ws_root.glob(".trash-*"))

    # Second pass: nothing left to reclaim.
    assert mgr.reclaim_workspace_caches(repo="octo/widget", number=7) is False


def test_reclaim_workspace_caches_missing_workspace_is_noop(tmp_path: Path) -> None:
    mgr = SandboxManager(tmp_path / "workspaces")
    assert mgr.reclaim_workspace_caches(repo="octo/widget", number=404) is False


def test_reclaim_all_caches_sweeps_workspaces_not_pool(tmp_path: Path) -> None:
    # Startup sweep: every workspace dir is stripped (including `.trash-*`
    # leftovers from a reclaim that died mid-delete); the shared clone pool
    # is never touched.
    mgr = SandboxManager(tmp_path / "workspaces")
    ws_a = _seed_reclaimable_workspace(mgr, "octo/widget", 1)
    ws_b = _seed_reclaimable_workspace(mgr, "octo/gadget", 2)
    (ws_b / ".trash-dead").mkdir()
    (ws_b / ".trash-dead/junk").write_text("x", encoding="utf-8")
    pool_marker = mgr.pool / "octo__widget" / "node_modules"
    pool_marker.mkdir(parents=True)

    assert mgr.reclaim_all_caches() == 2

    for ws_root in (ws_a, ws_b):
        assert not (ws_root / "repo/node_modules").exists()
        assert (ws_root / ".omp-session/session.jsonl").exists()
        assert not list(ws_root.glob(".trash-*"))
    assert pool_marker.exists(), "sweep must never touch the shared clone pool"
    assert mgr.reclaim_all_caches() == 0


def test_reclaim_workspace_caches_preserves_tracked_node_modules(tmp_path: Path) -> None:
    # Regression: a checkout that tracks files under a `node_modules`-named
    # tooling dir (e.g. `.codeops/plugin/node_modules`) must survive reclaim —
    # deleting it reads as worktree damage to integrity guards. Untracked
    # installs still go.
    mgr = SandboxManager(tmp_path / "workspaces")
    ws_root = _seed_reclaimable_workspace(mgr, "octo/widget", 9)
    tracked = ws_root / "repo/.codeops/plugin/node_modules/pkg.js"
    tracked.parent.mkdir(parents=True)
    tracked.write_text("x", encoding="utf-8")
    _git(["init", "-q", "."], cwd=ws_root / "repo")
    _git(
        ["-c", "user.email=t@t", "-c", "user.name=t", "add", ".codeops/plugin/node_modules/pkg.js"],
        cwd=ws_root / "repo",
    )
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], cwd=ws_root / "repo")

    assert mgr.reclaim_workspace_caches(repo="octo/widget", number=9) is True

    assert tracked.exists()
    deleted = subprocess.run(
        ["git", "ls-files", "--deleted"],
        cwd=str(ws_root / "repo"),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert deleted == ""
    assert not (ws_root / "repo/node_modules").exists()
    assert not (ws_root / "repo/packages/tui/node_modules").exists()


def test_reclaim_tracked_node_modules_probe_whitelists_safe_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Root orchestrator over a slot-owned worktree: git refuses to inspect the
    # repo unless safe.directory names it. The tracked-files guard must pass
    # that overlay instead of failing open and deleting tracked files.
    from carter_omp import sandbox as sandbox_mod

    mgr = SandboxManager(tmp_path / "workspaces")
    ws_root = _seed_reclaimable_workspace(mgr, "octo/widget", 10)
    repo_dir = ws_root / "repo"
    tracked = repo_dir / ".codeops/plugin/node_modules/pkg.js"
    tracked.parent.mkdir(parents=True)
    tracked.write_text("x", encoding="utf-8")
    _git(["init", "-q", "."], cwd=repo_dir)
    _git(
        ["-c", "user.email=t@t", "-c", "user.name=t", "add", ".codeops/plugin/node_modules/pkg.js"],
        cwd=repo_dir,
    )
    _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], cwd=repo_dir)

    real_safe_run = sandbox_mod._safe_run

    def fake_safe_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "ls-files"]:
            env = kwargs.get("env")
            safe_dirs: set[str] = set()
            if isinstance(env, dict):
                for index in range(int(env.get("GIT_CONFIG_COUNT", 0))):
                    if env.get(f"GIT_CONFIG_KEY_{index}") == "safe.directory":
                        safe_dirs.add(str(env.get(f"GIT_CONFIG_VALUE_{index}")))
            if str(repo_dir) not in safe_dirs:
                return subprocess.CompletedProcess(
                    cmd, 128, "", f"fatal: detected dubious ownership in repository at '{repo_dir}'"
                )
        return real_safe_run(cmd, **kwargs)

    monkeypatch.setattr(sandbox_mod, "_safe_run", fake_safe_run)

    assert mgr.reclaim_workspace_caches(repo="octo/widget", number=10) is True

    assert tracked.exists()
    assert not (repo_dir / "node_modules").exists()
    assert not (repo_dir / "packages/tui/node_modules").exists()


def test_ensure_workspace_refreshes_review_worktree_to_the_new_pr_head(tmp_path: Path, upstream_repo: Path) -> None:
    """A re-review must inspect the PR's *current* head, not the original one.

    The worktree is created once at the head that existed then; without a
    refresh a follow-up review answers against stale code and says so
    ("checked out behind the PR head", personal_website#64).
    """
    contributor = tmp_path / "contributor"
    _git(["clone", str(upstream_repo), str(contributor)], cwd=tmp_path)
    identity = os.environ | {
        "GIT_AUTHOR_NAME": "c",
        "GIT_AUTHOR_EMAIL": "c@t",
        "GIT_COMMITTER_NAME": "c",
        "GIT_COMMITTER_EMAIL": "c@t",
    }

    def commit_and_push_pr_head(message: str, body: str) -> str:
        (contributor / "README.md").write_text(body, encoding="utf-8")
        _git(["-C", str(contributor), "add", "README.md"], cwd=tmp_path)
        subprocess.run(
            ["git", "commit", "-m", message],
            cwd=str(contributor),
            check=True,
            capture_output=True,
            text=True,
            env=identity,
        )
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(contributor), check=True, capture_output=True, text=True
        ).stdout.strip()
        _git(["-C", str(contributor), "push", "origin", "HEAD:refs/pull/9/head"], cwd=tmp_path)
        return sha

    first_head = commit_and_push_pr_head("pr change", "hello from pr\n")

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=9,
        title="incoming PR",
        clone_url=str(upstream_repo),
        default_branch="main",
        pr_head=9,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    assert _head(ws.repo_dir) == first_head

    second_head = commit_and_push_pr_head("pr change 2", "hello again\n")
    assert second_head != first_head
    # A leftover modification to a *tracked* file would make a plain checkout
    # refuse, so this also covers the reset fallback (reviews are read-only;
    # stale code is the failure being fixed).
    (ws.repo_dir / "README.md").write_text("local edit that conflicts\n", encoding="utf-8")

    again = mgr.ensure_workspace(
        repo="octo/widget",
        number=9,
        title="incoming PR",
        clone_url=str(upstream_repo),
        default_branch="main",
        pr_head=9,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )

    assert _head(again.repo_dir) == second_head
    assert again.branch == "review/pr-9"
    assert (again.repo_dir / "README.md").read_text(encoding="utf-8") == "hello again\n"


def _head(repo_dir: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_message(repo: Path) -> str:
    return subprocess.run(
        ["git", "log", "-1", "--pretty=%B"], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout


def test_coauthor_hook_credits_every_commit_once(tmp_path: Path) -> None:
    """Commits made in the clone's worktrees carry the co-author trailer.

    The agent composes its own messages, so this is enforced by a `commit-msg`
    hook rather than asked for. The trailer must appear exactly once: the hook
    runs again on amend and on every later commit.
    """
    repo = tmp_path / "pool"
    repo.mkdir()
    _git(["init", "-q", "."], repo)
    identity = ["-c", "user.email=b@example.com", "-c", "user.name=Bot"]

    assert install_coauthor_hook(repo, "Carter Lasalle <carterlasalle@gmail.com>") is True
    assert install_coauthor_hook(repo, "Carter Lasalle <carterlasalle@gmail.com>") is False  # idempotent

    (repo / "a.txt").write_text("a")
    _git(["add", "-A"], repo)
    _git([*identity, "commit", "-q", "-m", "fix: first"], repo)
    first = _commit_message(repo)
    assert first.rstrip().endswith("Co-authored-by: Carter Lasalle <carterlasalle@gmail.com>")

    (repo / "b.txt").write_text("b")
    _git(["add", "-A"], repo)
    _git([*identity, "commit", "-q", "-m", "fix: second"], repo)
    assert _commit_message(repo).count("Co-authored-by:") == 1


def test_coauthor_hook_is_a_noop_when_disabled(tmp_path: Path) -> None:
    """An empty co-author disables the hook instead of writing a broken one."""
    repo = tmp_path / "pool"
    repo.mkdir()
    _git(["init", "-q", "."], repo)

    assert install_coauthor_hook(repo, "") is False
    assert not (repo / ".git" / "hooks" / "commit-msg").exists()


def test_with_coauthor_trailer_is_idempotent_and_optional() -> None:
    """History rewrites that bypass hooks still credit the co-author once."""
    who = "Carter Lasalle <carterlasalle@gmail.com>"

    once = with_coauthor_trailer("fix: thing\n\nFixes #1\n", who)
    assert once.rstrip().endswith(f"Co-authored-by: {who}")
    assert "\n\nCo-authored-by:" in once

    # A message that already carries it is returned unchanged, so repeated
    # repairs (or a hook that already ran) never stack trailers.
    assert with_coauthor_trailer(once, who) == once

    # No co-author configured: the message passes through untouched.
    assert with_coauthor_trailer("fix: thing\n", "") == "fix: thing\n"


def test_adopt_review_workspace_records_the_inherited_base(tmp_path: Path, upstream_repo: Path) -> None:
    """Adoption marks the inherited head for the push gates.

    A review checkout sits detached at the PR head; adopting it onto an
    owned branch must record that head in `refs/carter-omp/base/<branch>`
    so the push gates exclude the human-authored base even when no
    `origin/*` ref reaches it (fork head, deleted head branch). The marker
    is local-only and moves with re-adoption.
    """
    from carter_omp.sandbox import _adopted_base_ref

    contributor = tmp_path / "contributor"
    _git(["clone", str(upstream_repo), str(contributor)], cwd=tmp_path)
    (contributor / "README.md").write_text("hello from pr\n", encoding="utf-8")
    _git(["-C", str(contributor), "add", "README.md"], cwd=tmp_path)
    subprocess.run(
        ["git", "commit", "-m", "pr change"],
        cwd=str(contributor),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ
        | {
            "GIT_AUTHOR_NAME": "c",
            "GIT_AUTHOR_EMAIL": "c@t",
            "GIT_COMMITTER_NAME": "c",
            "GIT_COMMITTER_EMAIL": "c@t",
        },
    )
    _git(["-C", str(contributor), "push", "origin", "HEAD:refs/pull/9/head"], cwd=tmp_path)

    mgr = SandboxManager(tmp_path / "workspaces")
    ws = mgr.ensure_workspace(
        repo="octo/widget",
        number=9,
        title="incoming PR",
        clone_url=str(upstream_repo),
        default_branch="main",
        pr_head=9,
        author_name="carter_omp-bot",
        author_email="carter_omp-bot@example.invalid",
    )
    base_sha = _head(ws.repo_dir)

    owned = mgr.adopt_review_workspace(workspace=ws, title="apply review findings")

    assert owned.branch.startswith("carter-omp/")
    marker = _adopted_base_ref(owned.branch)
    recorded = subprocess.run(
        ["git", "rev-parse", "--verify", marker],
        cwd=str(owned.repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert recorded == base_sha
    # Still the same checkout: adoption renames, never re-clones.
    assert _head(owned.repo_dir) == base_sha

    # Re-adoption after new work moves the marker to the new base.
    (owned.repo_dir / "fix.txt").write_text("fix\n", encoding="utf-8")
    _git(["-C", str(owned.repo_dir), "add", "fix.txt"], cwd=tmp_path)
    subprocess.run(
        ["git", "commit", "-m", "fix: review finding"],
        cwd=str(owned.repo_dir),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ
        | {
            "GIT_AUTHOR_NAME": "b",
            "GIT_AUTHOR_EMAIL": "b@t",
            "GIT_COMMITTER_NAME": "b@t",
            "GIT_COMMITTER_EMAIL": "b@t",
        },
    )
    new_base = _head(owned.repo_dir)
    assert new_base != base_sha
    mgr.adopt_review_workspace(workspace=owned, title="apply review findings")
    moved = subprocess.run(
        ["git", "rev-parse", "--verify", marker],
        cwd=str(owned.repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert moved == new_base
