"""Per-issue workspace lifecycle: clone pool + git worktrees.

The remote-facing git operations (clone, fetch, push) go through a pluggable
`GitTransport` so a deploy can keep the PAT entirely in a separate `github-proxy`
container. The default `LocalGitTransport` runs git in-process with ephemeral
PAT injection via `--config-env` (see `carter_omp.git_ops`); the `ProxyGitTransport`
in `carter_omp.proxy_client` forwards the same set of operations over HMAC RPC.

Per-issue worktree add/remove stays local — those operations only touch the
shared on-disk pool clone, no remote authentication required.

Permission model
----------------
There are four ownership zones on disk; do not let them blur:

1. **Workspace tree** (`/data/workspaces/<key>/`, including `repo/`,
   `.omp-session/`, `context/`, `artifacts/`, `.omp-tmp/`, `.omp-xdg`):
   single-owner. Owned by the active slot UID/GID (`omp-N`) when slot
   isolation is enabled, otherwise by the orchestrator's own UID/GID. Modes
   stay `u=rwX,g=rwX,o=` (effectively `0770` dirs / `0660` files). The
   orchestrator (root) reads/writes via uid-0 bypass when it must, and drops
   to the slot for any subprocess that touches paths the agent will revisit.
   `ensure_workspace` + `_chown_workspace` are the single point of truth for
   this zone — no other helper sets ownership inside `ws_root`.
2. **Clone pool** (`/data/workspaces/_pool/<owner>__<repo>/`): genuinely
   multi-slot. Owned by `root:omp` (gid 2000) with setgid `02770`; cross-slot
   writes are bridged by `_share_git_metadata_with_slots`.
3. **Language tool caches** (`/data/cache/{cargo,cargo-target,rustup,bun-cache}`):
   multi-slot. Owned by `root:omp` with setgid `02770`; provisioned by
   `entrypoint.sh`. The natives cache (`/data/natives-cache`) is the
   exception: `root:root` `0700`, inaccessible to slots — populated copies
   are chowned to the slot at populate time.
4. **Agent HOME template** (`/srv/agent-home`): read-only, `root:root`
   `0755/0644`.

Bun's install cache stays workspace-private (zone 1) on purpose — bun
chmod/utimes its own cache root, which breaks any shared-cache scheme.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import platform
import re
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

from carter_omp.git_ops import (
    GitCommandError,
    PushResult,
    redact_credentials,
)
from carter_omp.git_ops import (
    backfill_commit as git_backfill_commit,
)
from carter_omp.git_ops import (
    clone as git_clone,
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
from carter_omp.git_ops import (
    push as git_push,
)
from carter_omp.git_ops import (
    push_release as git_push_release,
)
from carter_omp.github_client import GitHubError
from carter_omp.natives_cache import NativesCache
from carter_omp.natives_cache import compute_key as natives_compute_key

log = logging.getLogger(__name__)


# trace:v1 id=impl.sandbox-Workspace work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
@dataclass(slots=True)
class Workspace:
    """Resolved per-issue scratch space."""

    root: Path
    repo_dir: Path
    session_dir: Path
    context_dir: Path
    artifacts_dir: Path
    branch: str
    repo_full_name: str
    issue_number: int | str

    # trace:exempt reason=internal-detail
    @property
    def repro_dir(self) -> Path:
        return self.context_dir / "repro"

    # trace:exempt reason=internal-detail
    @property
    def workspace_key(self) -> str:
        return workspace_key(self.repo_full_name, self.issue_number)


# trace:v1 id=impl.sandbox--slug work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _slug(text: str, *, length: int = 40) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not cleaned:
        cleaned = "issue"
    return cleaned[:length]


# trace:v1 id=impl.sandbox-short-hex work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _short_hex(seed: str | None = None) -> str:
    if seed:
        # Non-security branch-slug hash (deterministic, not a credential).
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
    return secrets.token_hex(4)


# trace:v1 id=impl.sandbox-workspace-key work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def workspace_key(repo: str, number: int | str) -> str:
    return f"{repo.replace('/', '__')}__{number}"


# trace:v1 id=impl.sandbox--safe-directory-env work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _safe_directory_env(*paths: Path) -> dict[str, str]:
    """Return a Git config env overlay whitelisting each path as safe.

    Git refuses a repository whose owner is not the calling uid (the shared pool
    is owned by root while slots run as `omp-N`), so every directory a command
    resolves has to be named — for a linked worktree that is both the worktree
    and the pool that holds its git dir.
    """
    env = {"GIT_CONFIG_COUNT": str(len(paths))}
    for index, path in enumerate(paths):
        env[f"GIT_CONFIG_KEY_{index}"] = "safe.directory"
        env[f"GIT_CONFIG_VALUE_{index}"] = str(path)
    return env


# trace:v1 id=impl.sandbox--git-env-for-repo work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _git_env_for_repo(repo_dir: Path, *extra_safe: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(_safe_directory_env(repo_dir, *extra_safe))
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


# trace:v1 id=impl.sandbox-with-coauthor-trailer work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def with_coauthor_trailer(message: str, coauthor: str) -> str:
    """Append the ``Co-authored-by:`` trailer unless the message already has it.

    The `commit-msg` hook covers ordinary commits, but Git paths that rewrite
    history without running hooks (`git commit-tree`, used when repairing
    literal ``\\n`` escapes before a push) build the message themselves, so they
    call this to keep the same invariant. Returns the message unchanged when the
    deployment configures no co-author.
    """
    trailer = coauthor_trailer_line(coauthor)
    if not trailer or trailer in message:
        return message
    return f"{message.rstrip()}\n\n{trailer}"


# trace:v1 id=impl.sandbox-coauthor-trailer-line work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def coauthor_trailer_line(coauthor: str) -> str:
    """The trailer line for ``coauthor``, or ``""`` when none is configured."""
    who = coauthor.strip()
    return f"Co-authored-by: {who}" if who else ""


# trace:v1 id=impl.sandbox-install-coauthor-hook work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def install_coauthor_hook(pool: Path, coauthor: str) -> bool:
    """Credit ``coauthor`` on every commit made in this clone's worktrees.

    The agent composes its own commit messages, so the trailer is enforced rather
    than requested: a `commit-msg` hook in the shared clone's git dir runs for
    every linked worktree, which is why it lands next to the pool. The hook is
    idempotent (it appends only when the trailer is absent) and never fails a
    commit. A repo that sets its own `core.hooksPath` (husky, lefthook) keeps its
    own hooks — those runs rely on the system prompt's trailer instruction — so
    this never replaces a hook a repo depends on. Returns whether it wrote.
    """
    coauthor = coauthor.strip()
    if not coauthor:
        return False
    hooks = pool / ".git" / "hooks"
    if not hooks.is_dir():
        return False
    script = (
        "#!/bin/sh\n"
        "# Installed by carter-omp: keep the co-author trailer on every commit.\n"
        'msg="$1"\n'
        f'trailer="Co-authored-by: {coauthor}"\n'
        'grep -qF "$trailer" "$msg" && exit 0\n'
        'printf "\\n%s\\n" "$trailer" >> "$msg"\n'
        "exit 0\n"
    )
    path = hooks / "commit-msg"
    if path.is_file() and path.read_text() == script:
        return False
    path.write_text(script)
    path.chmod(0o755)
    return True


# trace:v1 id=impl.sandbox-make-branch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def make_branch(*, issue_number: int | str, title: str, seed: str | None = None) -> str:
    return f"carter-omp/{_short_hex(seed or f'{issue_number}-{title}')}/{_slug(title or f'issue-{issue_number}')}"


# trace:v1 id=impl.sandbox-adopted-base-ref work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _adopted_base_ref(branch: str) -> str:
    """Local-only marker for the adopted base of an owned branch.

    `adopt_review_workspace` records the inherited PR head here so the push
    gates can exclude it even when no `origin/*` ref reaches it (fork head,
    deleted head branch). Kept outside `refs/heads/` and `refs/remotes/` on
    purpose: the push refspec ships just the branch, so the marker never
    leaves, and `--not --remotes=...` exclusions never see it.
    """
    return f"refs/carter-omp/base/{branch}"


_BRANCH_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


# trace:v1 id=impl.sandbox-validate-branch-slug work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def validate_branch_slug(slug: object) -> str:
    """Return ``slug`` if it is a valid kebab-case branch slug, else raise.

    Rules: 1-50 chars, only ``[a-z0-9-]``, no leading/trailing hyphen, no
    double hyphen. Raises ``ValueError`` otherwise.
    """
    if not isinstance(slug, str) or not _BRANCH_SLUG_RE.fullmatch(slug) or len(slug) > 50:
        raise ValueError(
            f"invalid branch slug {slug!r}: expected kebab-case [a-z0-9-], 1-50 chars, no leading/trailing/double hyphen"
        )
    return slug


# trace:v1 id=impl.sandbox-rename-workspace-branch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def rename_workspace_branch(
    workspace: Workspace,
    new_slug: str,
    *,
    pr_number: int | None = None,
    slot_uid: int | None = None,
) -> str:
    """Rename the workspace's local branch to ``carter-omp/<hex>/<new_slug>``.

    The 8-hex disambiguator stays untouched; only the trailing slug after
    the second `/` changes. Runs ``git branch -m`` inside the worktree
    (which updates the shared refs in the pool) and mutates
    ``workspace.branch`` in place.

    Idempotent when the computed branch already matches ``workspace.branch``.
    Raises ``ValueError`` for syntactically invalid slugs or for a
    workspace whose branch isn't on the ``carter-omp/<hex>/<slug>`` shape.
    Raises ``GitCommandError`` if the underlying ``git`` invocation fails
    (e.g. the target branch name is already taken).

    When ``pr_number`` is provided (non-None), the rename is a no-op: an
    open PR on origin still tracks ``workspace.branch``, and renaming it
    locally would orphan the PR by leaving its head on a branch that no
    longer receives pushes. The slug is still validated so callers see
    the same input errors as the rename path.
    """
    validate_branch_slug(new_slug)
    parts = workspace.branch.split("/", 2)
    if len(parts) != 3 or parts[0] != "carter-omp" or not parts[1]:
        raise ValueError(f"refusing to rename non-carter-omp branch {workspace.branch!r}")
    new_branch = f"carter-omp/{parts[1]}/{new_slug}"
    if new_branch == workspace.branch:
        return new_branch
    if pr_number is not None:
        log.warning(
            "rename_workspace_branch skipped: PR #%d already tracks %r; refusing to rename to %r",
            pr_number,
            workspace.branch,
            new_branch,
        )
        return workspace.branch
    proc = _safe_run(
        ["git", "branch", "-m", workspace.branch, new_branch],
        cwd=workspace.repo_dir,
        env=_git_env_for_repo(workspace.repo_dir),
        **_slot_subprocess_kwargs(slot_uid),
    )
    if proc.returncode != 0:
        raise GitCommandError(
            ["git", "branch", "-m", workspace.branch, new_branch],
            proc.returncode,
            proc.stdout,
            proc.stderr,
        )
    _share_git_metadata_with_slots(workspace.repo_dir, slot_uid)
    workspace.branch = new_branch
    return new_branch


# ---------- GitTransport (transport abstraction over clone/fetch/push) ----------


# trace:v1 id=impl.sandbox-GitTransport work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
class GitTransport(Protocol):
    """Pluggable remote-facing git operations.

    Two implementations ship in-tree:
    - `LocalGitTransport`: in-process git with PAT injected per invocation.
    - `carter_omp.proxy_client.ProxyGitTransport`: forwards over HMAC RPC.
    """

    # trace:exempt reason=internal-detail
    def clone_pool(self, *, repo: str, clone_url: str, default_branch: str, target: Path) -> None:
        """Fresh clone into `target`. `target` must not exist (or be empty)."""
        ...

    # trace:exempt reason=internal-detail
    def fetch_pool(self, *, repo: str, pool_dir: Path) -> None:
        """`git fetch --prune origin` against the shared pool clone."""
        ...

    # trace:exempt reason=internal-detail
    def fetch_base_ref(self, *, repo: str, pool_dir: Path, ref: str) -> None:
        """Best-effort `git fetch origin <ref>` to ensure the base branch is local."""
        ...

    # trace:exempt reason=internal-detail
    def backfill_commit(self, *, repo: str, pool_dir: Path, commit: str) -> None:
        """Materialize every tree/blob object reachable from ``commit`` locally."""
        ...

    # trace:exempt reason=internal-detail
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
        """Fetch `refs/pull/<n>/head` into FETCH_HEAD for detached PR review checkouts."""
        ...

    # trace:exempt reason=internal-detail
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
        """Push `branch` to origin. MUST refuse if HEAD has drifted from `expected_head`."""
        ...

    # trace:exempt reason=internal-detail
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
        """Atomically push a release branch and move its tag."""
        ...


# trace:v1 id=impl.sandbox-LocalGitTransport work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
class LocalGitTransport:
    """Default GitTransport: run git in-process with ephemeral PAT injection.

    `token` MAY be `None` for tests against a local bare repo (no auth) or in
    deploys where the orchestrator does not hold a PAT (but then the proxy
    transport should be used instead).
    """

    __slots__ = ("_token",)

    # trace:exempt reason=internal-detail
    def __init__(self, token: str | None) -> None:
        self._token = token

    # trace:exempt reason=internal-detail
    def clone_pool(self, *, repo: str, clone_url: str, default_branch: str, target: Path) -> None:
        del repo  # unused; URL identifies the remote
        git_clone(target, clone_url=clone_url, default_branch=default_branch, token=self._token)

    # trace:exempt reason=internal-detail
    def fetch_pool(self, *, repo: str, pool_dir: Path) -> None:
        del repo
        git_fetch_prune(pool_dir, token=self._token)

    # trace:exempt reason=internal-detail
    def fetch_base_ref(self, *, repo: str, pool_dir: Path, ref: str) -> None:
        del repo
        git_fetch_ref(pool_dir, ref, token=self._token)

    # trace:exempt reason=internal-detail
    def backfill_commit(self, *, repo: str, pool_dir: Path, commit: str) -> None:
        del repo
        git_backfill_commit(pool_dir, commit, token=self._token)

    # trace:exempt reason=internal-detail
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
        del repo
        git_fetch_pr_head(
            pool_dir, pr_number, token=self._token, head_ref=head_ref, head_sha=head_sha, same_repo=same_repo
        )

    # trace:exempt reason=internal-detail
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
        del repo, workspace_key
        return git_push(repo_dir, branch=branch, expected_head=expected_head, token=self._token, slot_uid=slot_uid)

    # trace:exempt reason=internal-detail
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
        del repo, workspace_key
        return git_push_release(
            repo_dir,
            branch=branch,
            tag=tag,
            expected_head=expected_head,
            token=self._token,
            slot_uid=slot_uid,
        )


# ---------- low-level helpers retained for callers expecting old shape ----------


_DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT = 120.0


# trace:v1 id=impl.sandbox--safe-run work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _safe_run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: float | None = _DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Run without raising; caller decides on returncode. Credentials are redacted from any captured output."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            **kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        out = redact_credentials(exc.stdout or "") if isinstance(exc.stdout, str) else ""
        err = redact_credentials(exc.stderr or "") if isinstance(exc.stderr, str) else ""
        return subprocess.CompletedProcess(cmd, 124, out, f"{err}\ntimed out after {timeout:.0f}s")
    if proc.stdout:
        proc.stdout = redact_credentials(proc.stdout)
    if proc.stderr:
        proc.stderr = redact_credentials(proc.stderr)
    return proc


# trace:v1 id=impl.sandbox--run work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: float | None = _DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    """Legacy raising helper (still used by a sandbox test). Forwards to subprocess.run."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitCommandError(cmd, 124, "", f"git timed out after {timeout:.0f}s") from exc
    if proc.returncode != 0:
        raise GitCommandError(cmd, proc.returncode, proc.stdout, proc.stderr)
    return proc


# trace:v1 id=impl.sandbox--worktree-add work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _worktree_add(add_cmd: list[str], *, pool: Path, repo_dir: Path) -> None:
    """Run `git worktree add`, cleaning partial state on failure.

    A worktree-add killed mid-operation (the 120s `_run` timeout surfaces as
    GitCommandError 124, or any nonzero git failure) can leave a partial
    checkout at `repo_dir` and/or a dangling pool worktree registration. Left
    behind, the event retry hits stale metadata and fails again on the same
    path. Best-effort remove the checkout and prune the pool, then re-raise so the
    retry starts from a clean path. If the prune itself fails (incl. a 124
    timeout), raise that instead — chained from the add error — since a
    dangling registration left behind is exactly what poisons the retry.
    """
    try:
        _run(add_cmd, cwd=pool)
    except GitCommandError as add_err:
        shutil.rmtree(repo_dir, ignore_errors=True)
        pruned = _safe_run(["git", "worktree", "prune"], cwd=pool)
        if pruned.returncode != 0:
            raise GitCommandError(
                ["git", "worktree", "prune"], pruned.returncode, pruned.stdout, pruned.stderr
            ) from add_err
        raise


_SHARED_OMP_GID = 2000


# trace:v1 id=impl.sandbox--slot-permissions-active work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _slot_permissions_active(slot_uid: int | None) -> bool:
    return slot_uid is not None and platform.system() == "Linux" and os.geteuid() == 0


# trace:v1 id=impl.sandbox--slot-pids work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _slot_pids(slot_uid: int, proc_root: Path = Path("/proc")) -> tuple[int, ...]:
    """Return non-zombie process ids owned by the slot UID.

    Debian's slim image does not include procps/pkill. Reading `/proc` keeps
    slot cleanup self-contained and avoids adding a runtime package only for
    this one operation.
    """
    try:
        entries = tuple(proc_root.iterdir())
    except OSError as exc:
        log.warning("failed to scan %s for slot user %s: %s", proc_root, slot_uid, exc)
        return ()

    pids: list[int] = []
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        try:
            status = (entry / "status").read_text(encoding="utf-8")
        except OSError:
            # The process may have exited between `iterdir` and `read_text`.
            continue

        state = ""
        uids: tuple[int, ...] = ()
        for line in status.splitlines():
            if line.startswith("State:"):
                parts = line.split(maxsplit=1)
                state = parts[1] if len(parts) == 2 else ""
            elif line.startswith("Uid:"):
                try:
                    uids = tuple(int(part) for part in line.split()[1:5])
                except ValueError:
                    uids = ()

        if state.startswith("Z"):
            continue
        if slot_uid in uids:
            pids.append(int(entry.name))
    return tuple(pids)


# trace:v1 id=impl.sandbox--reap-slot work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _reap_slot(slot_uid: int | None) -> None:
    """Kill a slot UID's leftover processes, then delete its files in `/tmp`.

    Slot UIDs are reused. A previous task's straggler process must not survive
    long enough to observe or interfere with the next task assigned to that UID,
    and its `/tmp` files must not outlive the task (see `_sweep_slot_tmp`).
    Processes die first so none can recreate files behind the sweep.
    """
    if not _slot_permissions_active(slot_uid):
        return
    assert slot_uid is not None
    for pid in _slot_pids(slot_uid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue
        except OSError as exc:
            log.warning("failed to kill slot user %s process %s: %s", slot_uid, pid, exc)
    _sweep_slot_tmp(slot_uid)


# trace:v1 id=impl.sandbox-sweep-slot-tmp work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _sweep_slot_tmp(slot_uid: int, tmp_root: Path | None = None) -> None:
    """Delete every entry `slot_uid` owns under the container-wide `/tmp`.

    Defaults to the orchestrator's temp dir, which is `/tmp` in the image:
    only slot child processes get their own `TMPDIR`, never this process.

    `TMPDIR` points slots at their workspace's `.omp-tmp`, but agents still
    write literal `/tmp/<name>` paths. Left behind, such a file is readable by
    every slot (umask 002) yet not overwritable (sticky `/tmp`), so a later
    slot reusing the name silently reads the old content: a stale comment
    draft was posted to the wrong issue exactly that way.

    Walks with directory fds and never follows symlinks, so a running slot
    cannot redirect this root-run sweep. Slot-owned directories are removed
    only once empty, leaving other slots' files inside them untouched.
    """
    root = Path(tempfile.gettempdir()) if tmp_root is None else tmp_root
    for _, dirnames, filenames, dirfd in os.fwalk(root, topdown=False, follow_symlinks=False):
        for name in (*filenames, *dirnames):
            try:
                st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                if st.st_uid != slot_uid:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    os.rmdir(name, dir_fd=dirfd)
                else:
                    os.unlink(name, dir_fd=dirfd)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY:
                    log.warning("failed to sweep slot user %s tmp entry %s: %s", slot_uid, name, exc)


# trace:v1 id=impl.sandbox--prepare-slot-tmpdir work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _prepare_slot_tmpdir(workspace: Workspace, slot_uid: int | None) -> Path:
    """Return the per-workspace tmpdir path, idempotently provisioning it.

    Ownership/mode is set by ``_chown_workspace`` as part of the workspace's
    single-ownership invariant; this helper only:

    - replaces any non-directory at ``.omp-tmp`` (symlink-protection: a user
      who plants a symlink there could redirect later writes outside the
      workspace regardless of who owns the destination), and
    - ``mkdir(mode=0o700, exist_ok=True)`` as a safety net for callers that
      run before ``ensure_workspace`` (e.g. unit tests with ``slot_uid=None``).
    """
    del slot_uid  # ownership is _chown_workspace's job; kept for call-site parity
    tmpdir = workspace.root / ".omp-tmp"
    try:
        st = tmpdir.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISDIR(st.st_mode):
            tmpdir.unlink()
    tmpdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return tmpdir


# trace:v1 id=impl.sandbox--slot-subprocess-kwargs work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _slot_subprocess_kwargs(slot_uid: int | None) -> dict[str, Any]:
    """Return subprocess identity kwargs for commands that should run as a slot.

    `preexec_fn` is intentionally avoided: the worker runs tasks in threads,
    and `subprocess` warns that `preexec_fn` is unsafe in multithreaded
    parents. Python's native `user` / `group` / `extra_groups` parameters do
    the setuid/setgid work in the child safely.
    """
    if not _slot_permissions_active(slot_uid):
        return {}
    assert slot_uid is not None
    return {"user": slot_uid, "group": slot_uid, "extra_groups": [_SHARED_OMP_GID], "umask": 0o002}


# trace:v1 id=impl.sandbox--prepare-slot-runtime-env work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _prepare_slot_runtime_env(workspace: Workspace, slot_uid: int | None) -> dict[str, str]:
    """Compute the env overlay (TMPDIR + XDG_*) for slot-side subprocesses.

    Pure env helper: ownership of the workspace tree (including these XDG
    paths and the bun install cache) is the single responsibility of
    ``ensure_workspace``/``_chown_workspace``. The mkdir calls here exist
    only as a safety net for callers that bypass ``ensure_workspace`` (unit
    tests) or for the case where a runtime dir was deleted mid-process.

    Cargo/rustup homes live under the container ENV (``/data/cache/cargo`` and
    ``/usr/local/rustup``) and are group-shared via ``omp``; the cargo build
    target is workspace-private because cargo locks a target directory for the
    whole build. Bun's install cache is explicitly workspace-private because
    bun chmod/chowns its cache root, which makes a cross-slot shared cache a
    permanent source of permission failures.
    """
    tmpdir = _prepare_slot_tmpdir(workspace, slot_uid)
    xdg_root = workspace.root / ".omp-xdg"
    xdg_data = xdg_root / "data"
    xdg_state = xdg_root / "state"
    xdg_cache = xdg_root / "cache"
    xdg_config = xdg_root / "config"
    bun_cache = xdg_cache / "bun-install"
    corepack_cache = xdg_cache / "corepack"
    npm_cache = xdg_cache / "npm"

    for base in (xdg_data, xdg_state, xdg_cache, xdg_config):
        base.mkdir(parents=True, exist_ok=True)
        (base / "omp").mkdir(parents=True, exist_ok=True)
    bun_cache.mkdir(parents=True, exist_ok=True)
    corepack_cache.mkdir(parents=True, exist_ok=True)
    npm_cache.mkdir(parents=True, exist_ok=True)

    return {
        "TMPDIR": str(tmpdir),
        "TMP": str(tmpdir),
        "TEMP": str(tmpdir),
        "XDG_DATA_HOME": str(xdg_data),
        "XDG_STATE_HOME": str(xdg_state),
        "XDG_CACHE_HOME": str(xdg_cache),
        # XDG-aware children (Chromium via the OMP browser daemon, fontconfig,
        # `git config --global`) otherwise fall back to `$HOME/.config`. HOME is
        # the read-only `root:root` template, so that write fails and Chromium
        # dies at startup with SIGTRAP before it writes any profile — the
        # `Shared browser daemon unavailable` failure (carter-omp#41).
        "XDG_CONFIG_HOME": str(xdg_config),
        "BUN_INSTALL_CACHE_DIR": str(bun_cache),
        # Tools that ignore XDG and hard-code `$HOME`: the read-only template
        # made their first cache write fail with EACCES —
        # `corepack enable`/version fetch died on
        # `/srv/agent-home/.cache/node/corepack` (autolight#7's session), and
        # `npm` writes `~/.npm` the same way. Point both at the workspace-private
        # cache, like everything else here.
        "COREPACK_HOME": str(corepack_cache),
        "NPM_CONFIG_CACHE": str(npm_cache),
        # Cargo locks a target directory for the duration of a build, so a
        # shared /data/cache/cargo-target serializes every concurrent slot (and
        # a waiting cargo emits no agent events). Keep one target per workspace
        # outside repo/ (clean-diff check) and outside .omp-tmp/ (reclaimed
        # after each event), so retries and --continue resumes reuse compiled
        # artifacts. Registry/toolchain stay shared via image env CARGO_HOME/
        # RUSTUP_HOME.
        "CARGO_TARGET_DIR": str(workspace.root / "cargo-target"),
    }


# trace:v1 id=impl.sandbox--ensure-runtime-dir work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _ensure_runtime_dir(path: Path, *, mode: int | None = None) -> None:
    """Create a runtime dir, replacing any symlink or non-directory at ``path``.

    ``mkdir(exist_ok=True)`` accepts an existing symlink to a directory, which
    would let a planted link redirect writes outside the workspace and escape
    ``_chown_workspace`` (recursive chown does not follow symlinks): the target
    stays root-owned and slot-side writes hit EACCES. Unlink anything that is
    not a real directory before creating the path.
    """
    try:
        st = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISDIR(st.st_mode):
            path.unlink()
    if mode is None:
        path.mkdir(parents=True, exist_ok=True)
    else:
        path.mkdir(mode=mode, parents=True, exist_ok=True)


# trace:v1 id=impl.sandbox--provision-runtime-dirs work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _provision_runtime_dirs(ws_root: Path) -> None:
    """Create the runtime dirs that ``_chown_workspace`` will hand to the slot.

    Runs immediately before ``_chown_workspace`` so the recursive chown sweep
    picks up ``.omp-tmp`` and the per-workspace XDG tree. Without this,
    ``_prepare_slot_runtime_env`` would create them later from the orchestrator
    process — leaving root-owned cache roots that bun/biome/cargo cannot
    chmod/utime, the original source of the recurring permission failures.
    That includes the HOME-hardcoding ``corepack`` and ``npm`` caches: when
    omitted here they were created as root after the chown, so slot-side npx
    hit EACCES creating ``.omp-xdg/cache/npm/_cacache`` and MCP servers died
    at startup (carter-omp#147).

    Symlink-safe on every runtime path: a planted non-directory is replaced
    before creation so writes cannot escape the workspace or the chown sweep.
    """
    _ensure_runtime_dir(ws_root / ".omp-tmp", mode=0o700)

    xdg_root = ws_root / ".omp-xdg"
    _ensure_runtime_dir(xdg_root)
    for sub in ("data", "state", "cache", "config"):
        base = xdg_root / sub
        _ensure_runtime_dir(base)
        _ensure_runtime_dir(base / "omp")
    for runtime_cache in ("bun-install", "corepack", "npm"):
        _ensure_runtime_dir(xdg_root / "cache" / runtime_cache)


# trace:v1 id=impl.sandbox--grant-group-bits work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _grant_group_bits(path: Path, *, gid: int, bits: int) -> None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        return
    os.chown(path, -1, gid)
    path.chmod(stat.S_IMODE(st.st_mode) | bits)


# trace:v1 id=impl.sandbox--grant-tree work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _grant_tree(path: Path, *, gid: int, files_group_writable: bool) -> None:
    if not path.exists():
        return
    if path.is_file():
        bits = stat.S_IRGRP | (stat.S_IWGRP if files_group_writable else 0)
        _grant_group_bits(path, gid=gid, bits=bits)
        return
    for root, dirs, files in os.walk(path, followlinks=False):
        root_path = Path(root)
        _grant_group_bits(root_path, gid=gid, bits=stat.S_IRWXG | stat.S_ISGID)
        for dirname in dirs:
            _grant_group_bits(root_path / dirname, gid=gid, bits=stat.S_IRWXG | stat.S_ISGID)
        file_bits = stat.S_IRGRP | (stat.S_IWGRP if files_group_writable else 0)
        for filename in files:
            _grant_group_bits(root_path / filename, gid=gid, bits=file_bits)


# trace:v1 id=impl.sandbox--resolve-worktree-git-dirs work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _resolve_worktree_git_dirs(repo_dir: Path) -> tuple[Path, Path] | None:
    marker = repo_dir / ".git"
    if marker.is_dir():
        return marker, marker
    try:
        text = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    prefix = "gitdir:"
    if not text.startswith(prefix):
        return None
    raw_git_dir = text[len(prefix) :].strip()
    git_dir = Path(raw_git_dir)
    if not git_dir.is_absolute():
        git_dir = (repo_dir / git_dir).resolve()
    try:
        raw_common_dir = (git_dir / "commondir").read_text(encoding="utf-8").strip()
    except OSError:
        return git_dir, git_dir
    common_dir = Path(raw_common_dir)
    if not common_dir.is_absolute():
        common_dir = (git_dir / common_dir).resolve()
    return git_dir, common_dir


# trace:v1 id=impl.sandbox--share-git-metadata-with-slots work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _share_git_metadata_with_slots(repo_dir: Path, slot_uid: int | None) -> None:
    """Keep shared Git metadata writable by whichever slot gets the retry.

    The worktree checkout itself is slot-private, but `.git` in a Git worktree
    points back into the shared clone pool. A retry may run as a different
    `omp-N` user, so the pool-side worktree gitdir, refs, reflogs, and object
    directories must stay writable through the shared `omp` group.
    """
    if not _slot_permissions_active(slot_uid):
        return
    dirs = _resolve_worktree_git_dirs(repo_dir)
    if dirs is None:
        return
    git_dir, common_dir = dirs
    gid = _SHARED_OMP_GID
    _grant_tree(git_dir, gid=gid, files_group_writable=True)
    _grant_group_bits(common_dir, gid=gid, bits=stat.S_IRWXG | stat.S_ISGID)
    for rel, files_group_writable in (
        ("objects", False),
        ("refs", True),
        ("logs", True),
        ("worktrees", True),
    ):
        _grant_tree(common_dir / rel, gid=gid, files_group_writable=files_group_writable)
    for rel in ("config", "packed-refs", "HEAD", "FETCH_HEAD", "ORIG_HEAD"):
        _grant_tree(common_dir / rel, gid=gid, files_group_writable=True)


# trace:v1 id=impl.sandbox--chown-workspace work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _chown_workspace(ws_root: Path, slot_uid: int | None) -> None:
    """Hand the workspace tree to the identity that will run repo-local git.

    With slot isolation enabled, that identity is ``slot_uid:slot_uid``.
    Without slots, the agent and host-side repo commands run as the
    orchestrator user itself. Existing workspaces may still be owned by an
    old slot UID from a prior deploy; normalizing them back to the current
    euid/egid keeps Git's ownership check satisfied without persistent
    ``safe.directory`` config.

    Single-ownership invariant: every file under ``ws_root`` ends up owned by
    the active runner with mode ``u=rwX,g=rwX,o=`` (``0770`` dirs / ``0660``
    files).

    The orchestrator (root) keeps read/write access via uid-0 bypass; any
    subprocess that touches paths the agent will revisit MUST either run as
    the same owner or call this helper before invoking Git/tools that enforce
    owner-sensitive state.
    """
    if platform.system() != "Linux":
        return
    if os.geteuid() != 0:
        return
    uid = slot_uid if slot_uid is not None else os.geteuid()
    gid = slot_uid if slot_uid is not None else os.getegid()
    subprocess.run(
        ["chown", "-R", f"{uid}:{gid}", str(ws_root)],
        check=True,
        timeout=_DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT,
    )
    subprocess.run(
        ["chmod", "-R", "u=rwX,g=rwX,o=", str(ws_root)],
        check=True,
        timeout=_DEFAULT_SANDBOX_SUBPROCESS_TIMEOUT,
    )


# ---------- workspace cache reclamation ----------


_TRASH_PREFIX = ".trash-"
# ws/repo/node_modules is depth 2 from ws_root's repo dir; nested workspace
# installs (packages/x/node_modules, python/x/web/node_modules) sit at 3-4.
_NODE_MODULES_SCAN_DEPTH = 4


# trace:v1 id=impl.sandbox--find-node-modules work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _find_node_modules(repo_dir: Path, *, max_depth: int = _NODE_MODULES_SCAN_DEPTH) -> list[Path]:
    """Locate `node_modules` dirs in a checkout without descending into them.

    Depth-limited (bun's hoisted linker keeps everything at the root; nested
    workspace installs sit a couple of levels down) and prunes `.git` plus the
    matches themselves, so the walk stays cheap on a large tree.
    """
    found: list[Path] = []
    if not repo_dir.is_dir():
        return found
    base_depth = len(repo_dir.parts)
    for current, dirnames, _files in os.walk(repo_dir):
        current_path = Path(current)
        if "node_modules" in dirnames:
            found.append(current_path / "node_modules")
        if len(current_path.parts) - base_depth + 1 >= max_depth:
            dirnames[:] = []
        else:
            dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules")]
    return found


# trace:v1 id=impl.sandbox--node-modules-tracked-guard work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _node_modules_is_reclaimable(repo_dir: Path, candidate: Path) -> bool:
    """True when no git-tracked file lives under ``candidate``.

    Dependency installs are untracked by convention, but some checkouts track
    tooling trees that happen to be named ``node_modules`` (e.g.
    ``.codeops/plugin/node_modules``). Reclaiming one of those deletes tracked
    files out from under the worktree and trips integrity guards. The probe
    must whitelist the worktree as a safe directory: the orchestrator runs as
    root over slot-owned checkouts, and git refuses to inspect a foreign-owned
    repo with "detected dubious ownership". A checkout that is not a git repo
    stays reclaimable; a git checkout whose probe fails is skipped rather than
    failing open and deleting tracked files.
    """
    try:
        rel = candidate.relative_to(repo_dir).as_posix()
    except ValueError:
        return True
    probe = _safe_run(
        ["git", "ls-files", "--", rel],
        cwd=repo_dir,
        env=_git_env_for_repo(repo_dir),
    )
    if probe.returncode != 0:
        if (repo_dir / ".git").exists():
            log.warning(
                "skipping reclaim: git ls-files probe failed",
                extra={"path": str(candidate), "rc": probe.returncode, "err": (probe.stderr or "")[:200]},
            )
            return False
        return True
    if probe.stdout.strip():
        log.info("skipping reclaim of tracked node_modules", extra={"path": str(candidate)})
        return False
    return True


# trace:v1 id=impl.sandbox--stage-workspace-trash work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _stage_workspace_trash(ws_root: Path) -> tuple[Path, ...]:
    """Rename reclaimable cache dirs into `.trash-*` staging dirs.

    Rename is atomic and near-free on the same filesystem, so a caller can
    hold a lock across this and defer the slow ``rmtree`` to after the lock
    is dropped. Targets: every ``node_modules`` in the checkout that holds no
    git-tracked files, the workspace-private XDG cache (bun install cache
    lives there) and the tmpdir — all re-created by ``ensure_workspace`` +
    ``ensure_workspace_dependencies`` on the next run. Session transcripts,
    context, artifacts and the git worktree are never touched.

    Returns every staged trash dir, including leftovers from a previous
    interrupted reclaim.
    """
    if not ws_root.is_dir():
        return ()
    staged = [p for p in ws_root.iterdir() if p.name.startswith(_TRASH_PREFIX)]
    repo_dir = ws_root / "repo"
    candidates = [
        ws_root / ".omp-xdg" / "cache",
        ws_root / ".omp-tmp",
        *(c for c in _find_node_modules(repo_dir) if _node_modules_is_reclaimable(repo_dir, c)),
    ]
    trash_root: Path | None = None
    for index, victim in enumerate(candidates):
        try:
            st = victim.lstat()
        except FileNotFoundError:
            continue
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            continue
        if trash_root is None:
            trash_root = ws_root / f"{_TRASH_PREFIX}{secrets.token_hex(4)}"
            trash_root.mkdir(mode=0o700)
            staged.append(trash_root)
        try:
            victim.rename(trash_root / f"{index}-{victim.name}")
        except OSError as exc:
            log.warning("cache reclaim rename failed", extra={"path": str(victim), "err": str(exc)})
    return tuple(staged)


# trace:v1 id=impl.sandbox--purge-trash work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _purge_trash(staged: Iterable[Path]) -> None:
    for path in staged:
        shutil.rmtree(path, ignore_errors=True)


# ---------- SandboxManager ----------


# trace:v1 id=impl.sandbox-SandboxManager work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
class SandboxManager:
    """Manages a shared clone pool and per-issue worktrees.

    Remote-facing git operations are delegated to a `GitTransport`; the rest
    (worktree add/remove, identity config, directory layout) is purely local.
    """

    # trace:exempt reason=internal-detail
    def __init__(
        self,
        root: Path,
        *,
        transport: GitTransport | None = None,
        natives_cache: NativesCache | None = None,
        coauthor: str = "",
    ) -> None:
        self.root = root
        self.pool = root / "_pool"
        self.transport: GitTransport = transport or LocalGitTransport(token=None)
        self.natives_cache = natives_cache
        self.coauthor = coauthor
        root.mkdir(parents=True, exist_ok=True)
        self.pool.mkdir(parents=True, exist_ok=True)
        self._repo_locks: dict[str, threading.RLock] = {}
        self._repo_locks_guard = threading.Lock()

    # trace:exempt reason=internal-detail
    def _repo_lock(self, repo: str) -> threading.RLock:
        with self._repo_locks_guard:
            lock = self._repo_locks.get(repo)
            if lock is None:
                lock = threading.RLock()
                self._repo_locks[repo] = lock
            return lock

    # ---- pool ----
    # trace:exempt reason=internal-detail
    def pool_path(self, repo: str) -> Path:
        return self.pool / repo.replace("/", "__")

    # trace:exempt reason=internal-detail
    def ensure_clone(
        self,
        *,
        repo: str,
        clone_url: str,
        default_branch: str,
        refresh: bool = True,
    ) -> Path:
        """Create or refresh the shared clone for `repo`.

        `clone_url` MUST be a plain `https://github.com/<owner>/<repo>.git`
        (no embedded credentials). Auth is supplied per-call by the transport.
        """
        target = self.pool_path(repo)
        if (target / ".git").exists() or (target / "HEAD").exists():
            self._reset_origin_url(target, clone_url)
            if refresh:
                self.transport.fetch_pool(repo=repo, pool_dir=target)
            # Refresh the hook here too: an existing pool predates it.
            install_coauthor_hook(target, self.coauthor)
            return target
        target.mkdir(parents=True, exist_ok=True)
        self.transport.clone_pool(
            repo=repo,
            clone_url=clone_url,
            default_branch=default_branch,
            target=target,
        )
        install_coauthor_hook(target, self.coauthor)
        return target

    # trace:exempt reason=internal-detail
    @staticmethod
    def _reset_origin_url(repo_dir: Path, clone_url: str) -> None:
        """`git remote set-url origin <clone_url>` if origin exists and differs.

        Best-effort: silent no-op on a "no origin" failure (probe `get-url`
        first so we don't spam logs on first-time clones). A timed-out probe
        (124) is indeterminate and raises instead — see below.
        """
        probe = _safe_run(["git", "remote", "get-url", "origin"], cwd=repo_dir)
        if probe.returncode == 124:
            # A timed-out probe is indeterminate: we cannot tell whether origin
            # embeds a legacy credential that must be rewritten before fetch.
            # Fail closed so the event retries rather than fetching against a
            # possibly-credentialed origin.
            raise GitCommandError(["git", "remote", "get-url", "origin"], probe.returncode, probe.stdout, probe.stderr)
        if probe.returncode != 0:
            return
        if probe.stdout.strip() == clone_url:
            return
        _safe_run(["git", "remote", "set-url", "origin", clone_url], cwd=repo_dir)

    # trace:exempt reason=internal-detail
    def _backfill_commit(self, *, repo: str, pool: Path, commit: str, context: str) -> None:
        """Materialize a pool commit's tree so an agent worktree never lazy-fetches.

        The sandbox has no GitHub credentials; a blob:none pool missing a HEAD
        tree object breaks `git diff --cached`/`git commit` (carter-omp#151).
        Best-effort: a failure is logged and the caller's own git operation
        surfaces the real error. Legacy transports without ``backfill_commit``
        are skipped so workspace setup stays compatible with them.
        """
        backfill = getattr(self.transport, "backfill_commit", None)
        if not callable(backfill):
            log.debug(
                "git transport does not support partial-clone backfill; skipping",
                extra={"repo": repo, "commit": commit[:12], "context": context},
            )
            return
        try:
            backfill(repo=repo, pool_dir=pool, commit=commit)
        except (GitCommandError, ValueError, GitHubError, httpx.HTTPError) as exc:
            log.warning(
                "partial-clone object backfill failed",
                extra={"repo": repo, "commit": commit[:12], "context": context, "err": str(exc)[:200]},
            )

    # trace:exempt reason=internal-detail
    def _backfill_pool_rev(self, *, repo: str, pool: Path, rev: str, context: str) -> str | None:
        """Backfill ``rev`` and return the commit OID that was materialized.

        Callers must reuse the returned OID for the following worktree add or
        checkout/reset so a concurrent fetch advancing ``rev`` cannot slip an
        unbackfilled tip past the repair.
        """
        probe = ["git", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"]
        resolved = _safe_run(probe, cwd=pool)
        if resolved.returncode != 0 or not resolved.stdout.strip():
            return None
        commit = resolved.stdout.strip()
        self._backfill_commit(repo=repo, pool=pool, commit=commit, context=context)
        return commit

    # ---- per-issue workspace ----
    # trace:exempt reason=internal-detail
    def workspace_root(self, repo: str, number: int | str) -> Path:
        return self.root / workspace_key(repo, number)

    # trace:v1 id=impl.sandbox-refresh-review-worktree work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def _refresh_review_worktree(
        self,
        *,
        repo: str,
        pool: Path,
        repo_dir: Path,
        pr_head: int,
        slot_uid: int | None,
    ) -> None:
        """Re-point an existing review worktree at the PR's *current* head.

        Review worktrees are detached and read-only (`review_mode` blocks push
        and PR tools), so moving one to a newer head is safe. A leftover local
        modification from an earlier run is discarded with a warning rather than
        blocking the refresh — reviewing old code is the failure being fixed.
        """
        self.transport.fetch_pr_head(repo=repo, pool_dir=pool, pr_number=pr_head)
        # The probe below runs in the *pool*, which is owned by root while this
        # runs as the slot uid, so both directories have to be whitelisted —
        # naming only the worktree makes git refuse the probe outright with
        # "detected dubious ownership in repository at .../_pool/<repo>".
        env = _git_env_for_repo(repo_dir, pool)
        kwargs = _slot_subprocess_kwargs(slot_uid)
        # `fetch_pr_head` writes FETCH_HEAD into the *pool's* git dir; a linked
        # worktree has its own (empty) FETCH_HEAD, so resolve the fetched SHA
        # where the fetch wrote it and check that out in the worktree.
        probe = ["git", "rev-parse", "FETCH_HEAD"]
        resolved = _safe_run(probe, cwd=pool, env=env, **kwargs)
        if resolved.returncode != 0:
            raise GitCommandError(probe, resolved.returncode, resolved.stdout, resolved.stderr)
        head_sha = resolved.stdout.strip()
        checkout_cmd = ["git", "checkout", "--detach", head_sha]
        checkout = _safe_run(checkout_cmd, cwd=repo_dir, env=env, **kwargs)
        if checkout.returncode == 0:
            return
        if checkout.returncode == 124:
            # Indeterminate (timed out): do not fall through to a forced reset.
            raise GitCommandError(checkout_cmd, checkout.returncode, checkout.stdout, checkout.stderr)
        log.warning(
            "review worktree is not clean; resetting it to the PR head",
            extra={"repo": repo, "pr": pr_head, "head": head_sha[:12], "err": (checkout.stderr or "").strip()[:200]},
        )
        reset_cmd = ["git", "reset", "--hard", head_sha]
        reset = _safe_run(reset_cmd, cwd=repo_dir, env=env, **kwargs)
        if reset.returncode != 0:
            raise GitCommandError(reset_cmd, reset.returncode, reset.stdout, reset.stderr)

    # trace:v1 id=impl.sandbox-ensure-workspace work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def ensure_workspace(
        self,
        *,
        repo: str,
        number: int,
        title: str,
        clone_url: str,
        default_branch: str,
        existing_branch: str | None = None,
        pr_head: int | None = None,
        pr_head_ref: str | None = None,
        pr_head_sha: str | None = None,
        pr_head_same_repo: bool = False,
        author_name: str,
        author_email: str,
        slot_uid: int | None = None,
    ) -> Workspace:
        """Create or resume a per-issue worktree."""
        with self._repo_lock(repo):
            if pr_head is not None and existing_branch is not None:
                raise ValueError("ensure_workspace accepts either pr_head or existing_branch, not both")
            pool = self.ensure_clone(repo=repo, clone_url=clone_url, default_branch=default_branch)
            ws_root = self.workspace_root(repo, number)
            repo_dir = ws_root / "repo"
            session_dir = ws_root / ".omp-session"
            context_dir = ws_root / "context"
            artifacts_dir = ws_root / "artifacts"
            for path in (ws_root, session_dir, context_dir, context_dir / "repro", artifacts_dir):
                path.mkdir(parents=True, exist_ok=True)

            branch = (
                f"review/pr-{pr_head}"
                if pr_head is not None
                else existing_branch
                or make_branch(
                    issue_number=number,
                    title=title,
                    seed=f"{repo}#{number}",
                )
            )

            repo_exists = (repo_dir / ".git").exists()
            workspace_prepared = False
            slot_git_kwargs = _slot_subprocess_kwargs(slot_uid)
            slot_git_env: dict[str, str] | None = None
            if repo_exists:
                # Existing workspaces are already slot-owned from the previous run.
                # Refresh pool-side group bits, then hand the tree to the current
                # slot before running any git command inside the worktree; root's
                # uid-0 bypass does not bypass git's safe.directory ownership check.
                _share_git_metadata_with_slots(repo_dir, slot_uid)
                _provision_runtime_dirs(ws_root)
                _chown_workspace(ws_root, slot_uid)
                workspace_prepared = True
                if pr_head is not None:
                    # A review must see the PR as it is *now*. The worktree is
                    # created once at the original head, so a re-review (or a
                    # follow-up mention on a reviewed PR) otherwise inspects a
                    # stale tree — the run says so and answers against old code
                    # (personal_website#64: "checked out behind the PR head").
                    self._refresh_review_worktree(
                        repo=repo,
                        pool=pool,
                        repo_dir=repo_dir,
                        pr_head=pr_head,
                        slot_uid=slot_uid,
                    )
            if not repo_exists:
                if pr_head is not None:
                    self.transport.fetch_pr_head(
                        repo=repo,
                        pool_dir=pool,
                        pr_number=pr_head,
                        head_ref=pr_head_ref,
                        head_sha=pr_head_sha,
                        same_repo=pr_head_same_repo,
                    )
                    _worktree_add(
                        ["git", "worktree", "add", "--detach", str(repo_dir), "FETCH_HEAD"],
                        pool=pool,
                        repo_dir=repo_dir,
                    )
                else:
                    # Make sure the requested start point exists locally (best-effort).
                    # For follow-ups on an existing PR, `existing_branch` is the remote
                    # head branch we need to amend; starting from default would silently
                    # lose the PR's current commits if the local pool branch is absent.
                    self.transport.fetch_base_ref(repo=repo, pool_dir=pool, ref=existing_branch or default_branch)
                    probe = ["git", "rev-parse", "--verify", f"refs/heads/{branch}"]
                    check = _safe_run(probe, cwd=pool)
                    if check.returncode == 124:
                        # A timed-out probe is indeterminate, not "branch absent".
                        # Falling through would create the worktree from the wrong
                        # start point; fail instead so the event retries.
                        raise GitCommandError(probe, check.returncode, check.stdout, check.stderr)
                    if check.returncode == 0:
                        self._backfill_pool_rev(
                            repo=repo, pool=pool, rev=f"refs/heads/{branch}", context="worktree-start"
                        )
                        _worktree_add(
                            ["git", "worktree", "add", str(repo_dir), branch],
                            pool=pool,
                            repo_dir=repo_dir,
                        )
                    else:
                        start_point = f"origin/{default_branch}"
                        if existing_branch:
                            remote_probe = ["git", "rev-parse", "--verify", f"refs/remotes/origin/{existing_branch}"]
                            remote = _safe_run(remote_probe, cwd=pool)
                            if remote.returncode == 124:
                                # Same: an indeterminate probe must not silently fall
                                # back to origin/default and lose the PR's commits.
                                raise GitCommandError(remote_probe, remote.returncode, remote.stdout, remote.stderr)
                            if remote.returncode == 0:
                                start_point = f"origin/{existing_branch}"
                        start_commit = self._backfill_pool_rev(
                            repo=repo, pool=pool, rev=start_point, context="worktree-start"
                        )
                        _worktree_add(
                            ["git", "worktree", "add", "-b", branch, str(repo_dir), start_commit or start_point],
                            pool=pool,
                            repo_dir=repo_dir,
                        )
            else:
                slot_git_env = _git_env_for_repo(repo_dir)
                symref = ["git", "symbolic-ref", "--quiet", "--short", "HEAD"]
                current = _safe_run(
                    symref,
                    cwd=repo_dir,
                    env=slot_git_env,
                    **slot_git_kwargs,
                )
                if current.returncode == 124:
                    # A timed-out probe is indeterminate, not "detached HEAD".
                    # Silently keeping the caller-supplied branch could mismatch
                    # the real checkout; fail so the event retries.
                    raise GitCommandError(symref, current.returncode, current.stdout, current.stderr)
                if current.returncode == 0 and current.stdout.strip():
                    branch = current.stdout.strip()
                    if existing_branch is not None and existing_branch != branch:
                        log.warning(
                            "workspace branch mapping %r differs from checked-out branch %r; using checkout",
                            existing_branch,
                            branch,
                        )
            if not workspace_prepared:
                _share_git_metadata_with_slots(repo_dir, slot_uid)
                _provision_runtime_dirs(ws_root)
                _chown_workspace(ws_root, slot_uid)
            if slot_git_env is None:
                slot_git_env = _git_env_for_repo(repo_dir)
            # Identity is set on the worktree's shared config; idempotent. Run as
            # the slot after the chown so git never trips over safe.directory.
            for command in (["git", "config", "user.email", author_email], ["git", "config", "user.name", author_name]):
                proc = _safe_run(command, cwd=repo_dir, env=slot_git_env, **slot_git_kwargs)
                if proc.returncode != 0:
                    raise GitCommandError(command, proc.returncode, proc.stdout, proc.stderr)
            if repo_exists:
                head_probe = ["git", "rev-parse", "--verify", "--quiet", "HEAD^{commit}"]
                head = _safe_run(head_probe, cwd=repo_dir, env=slot_git_env, **slot_git_kwargs)
                if head.returncode == 0 and head.stdout.strip():
                    self._backfill_commit(
                        repo=repo,
                        pool=pool,
                        commit=head.stdout.strip(),
                        context="worktree-head",
                    )
            _share_git_metadata_with_slots(repo_dir, slot_uid)
            workspace = Workspace(
                root=ws_root,
                repo_dir=repo_dir,
                session_dir=session_dir,
                context_dir=context_dir,
                artifacts_dir=artifacts_dir,
                branch=branch,
                repo_full_name=repo,
                issue_number=number,
            )
            # Populate independent native artifact copies after workspace ownership is set.
            self._populate_natives_cache(workspace, slot_uid=slot_uid)
            return workspace

    # trace:v1 id=impl.sandbox-adopt-review-workspace work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def adopt_review_workspace(
        self,
        *,
        workspace: Workspace,
        title: str,
        slot_uid: int | None = None,
    ) -> Workspace:
        """Give a read-only review worktree an owned, pushable branch at its HEAD.

        A review worktree is detached at the PR head so a review can never write
        to the PR. An implementation-authorized follow-up directive still has to
        deliver, and the checkout it needs is exactly this one — the reviewed
        code — so nothing is re-cloned: only the detached HEAD becomes a branch
        the run owns. `-B` (create-or-reset) keeps a second adoption idempotent;
        the name is derived from repo+issue, so it can only ever point here.

        Records the adopted HEAD in `refs/carter-omp/base/<branch>` so the
        push gates can tell the commits this run publishes (after the base)
        from the inherited PR history (at or before the base). A PR head from
        a fork — or a same-repo head whose branch was since deleted — is
        reachable from no `origin/*` ref, so `origin/<base>..HEAD
        --not --remotes=origin` would otherwise sweep those human-authored
        commits into the identity scan and demand `amend --reset-author` on
        work the bot must not rewrite. Re-adoption moves the marker with the
        new base; the marker is local-only (the push refspec ships just the
        branch) and doubles as the merge-base fallback when the base branch
        itself is missing.
        """
        repo_dir = workspace.repo_dir
        branch = make_branch(
            issue_number=workspace.issue_number,
            title=title,
            seed=f"{workspace.repo_full_name}#{workspace.issue_number}",
        )
        env = _git_env_for_repo(repo_dir)
        kwargs = _slot_subprocess_kwargs(slot_uid)
        base_proc = _safe_run(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=env, **kwargs)
        if base_proc.returncode != 0:
            raise GitCommandError(
                ["git", "rev-parse", "HEAD"], base_proc.returncode, base_proc.stdout, base_proc.stderr
            )
        base_sha = base_proc.stdout.strip()
        # `git checkout -B`, not `git switch -B`: the switch subcommand
        # predates `-B` on some container git builds (busybox-style usage
        # output, `unknown switch 'B'`), while checkout has accepted `-B`
        # since 1.7. Semantics are identical: create-or-reset then switch.
        command = ["git", "checkout", "-B", branch]
        proc = _safe_run(
            command,
            cwd=repo_dir,
            env=_git_env_for_repo(repo_dir),
            **_slot_subprocess_kwargs(slot_uid),
        )
        if proc.returncode != 0:
            raise GitCommandError(command, proc.returncode, proc.stdout, proc.stderr)
        marker = _adopted_base_ref(branch)
        update = _safe_run(["git", "update-ref", marker, base_sha], cwd=repo_dir, env=env, **kwargs)
        if update.returncode != 0:
            raise GitCommandError(
                ["git", "update-ref", marker, base_sha], update.returncode, update.stdout, update.stderr
            )
        log.info(
            "adopted review worktree as an owned branch",
            extra={"key": workspace.workspace_key, "branch": branch},
        )
        return Workspace(
            root=workspace.root,
            repo_dir=repo_dir,
            session_dir=workspace.session_dir,
            context_dir=workspace.context_dir,
            artifacts_dir=workspace.artifacts_dir,
            branch=branch,
            repo_full_name=workspace.repo_full_name,
            issue_number=workspace.issue_number,
        )

    # trace:exempt reason=internal-detail
    def ensure_release_workspace(
        self,
        *,
        repo: str,
        clone_url: str,
        default_branch: str,
        tag: str,
        author_name: str,
        author_email: str,
        slot_uid: int | None = None,
    ) -> Workspace:
        """Create or reset the repository's reusable main-branch release worktree."""
        with self._repo_lock(repo):
            pool = self.ensure_clone(
                repo=repo,
                clone_url=clone_url,
                default_branch=default_branch,
                refresh=False,
            )
            self.transport.fetch_pool(repo=repo, pool_dir=pool)
            release_commit = (
                self._backfill_pool_rev(
                    repo=repo,
                    pool=pool,
                    rev=f"origin/{default_branch}",
                    context="release-worktree",
                )
                or f"origin/{default_branch}"
            )
            ws_root = self.workspace_root(repo, "release")
            repo_dir = ws_root / "repo"
            session_dir = ws_root / f".omp-session-{tag}"
            context_dir = ws_root / "context"
            artifacts_dir = ws_root / "artifacts"
            for path in (ws_root, session_dir, context_dir, context_dir / "repro", artifacts_dir):
                path.mkdir(parents=True, exist_ok=True)

            detach = ["git", "checkout", "--detach"]
            detached = _safe_run(detach, cwd=pool)
            if detached.returncode != 0:
                raise GitCommandError(detach, detached.returncode, detached.stdout, detached.stderr)

            if not (repo_dir / ".git").exists():
                _worktree_add(
                    [
                        "git",
                        "worktree",
                        "add",
                        "-B",
                        default_branch,
                        str(repo_dir),
                        release_commit,
                    ],
                    pool=pool,
                    repo_dir=repo_dir,
                )

            _share_git_metadata_with_slots(repo_dir, slot_uid)
            _provision_runtime_dirs(ws_root)
            _chown_workspace(ws_root, slot_uid)
            slot_git_kwargs = _slot_subprocess_kwargs(slot_uid)
            slot_git_env = _git_env_for_repo(repo_dir)
            commands = (
                ["git", "checkout", "-B", default_branch, release_commit],
                ["git", "reset", "--hard", release_commit],
                ["git", "clean", "-fd"],
                ["git", "config", "user.email", author_email],
                ["git", "config", "user.name", author_name],
            )
            for command in commands:
                proc = _safe_run(command, cwd=repo_dir, env=slot_git_env, **slot_git_kwargs)
                if proc.returncode != 0:
                    raise GitCommandError(command, proc.returncode, proc.stdout, proc.stderr)
            _share_git_metadata_with_slots(repo_dir, slot_uid)
            workspace = Workspace(
                root=ws_root,
                repo_dir=repo_dir,
                session_dir=session_dir,
                context_dir=context_dir,
                artifacts_dir=artifacts_dir,
                branch=default_branch,
                repo_full_name=repo,
                issue_number="release",
            )
            self._populate_natives_cache(workspace, slot_uid=slot_uid)
            return workspace

    # trace:exempt reason=internal-detail
    def _populate_natives_cache(self, workspace: Workspace, *, slot_uid: int | None = None) -> None:
        """Copy cached native artifacts into the worktree on a cache hit."""
        cache = self.natives_cache
        if cache is None:
            return
        native_dir = workspace.repo_dir / "packages" / "natives" / "native"
        # NOTE: we deliberately do NOT require `native_dir.exists()` here. On
        # a cache miss `populate_workspace` returns None without creating any
        # directory; on a hit it mkdirs and copies in. That's the right
        # behavior — a hit by definition implies this repo's source state
        # produces natives, so creating the dir is correct.
        try:
            key = natives_compute_key(workspace.repo_dir)
        except (subprocess.SubprocessError, RuntimeError, OSError) as exc:
            log.debug(
                "natives_cache key compute failed",
                extra={"workspace": workspace.workspace_key, "err": redact_credentials(str(exc))},
            )
            return
        try:
            owner = (slot_uid, slot_uid) if _slot_permissions_active(slot_uid) and slot_uid is not None else None
            hit = cache.populate_workspace(workspace.repo_full_name, key, native_dir, owner=owner)
        except OSError as exc:
            log.warning(
                "natives_cache populate failed",
                extra={"workspace": workspace.workspace_key, "key": key, "err": str(exc)},
            )
            return
        log.info(
            "natives_cache",
            extra={
                "action": "hit" if hit is not None else "miss",
                "workspace": workspace.workspace_key,
                "repo": workspace.repo_full_name,
                "key": key,
                "files": [str(p.name) for p in hit.files] if hit is not None else [],
            },
        )

    # trace:exempt reason=internal-detail
    def remove_workspace(self, *, repo: str, number: int | str) -> None:
        with self._repo_lock(repo):
            ws_root = self.workspace_root(repo, number)
            repo_dir = ws_root / "repo"
            pool = self.pool_path(repo)
            # `repo_dir.exists()` is not a reliable proxy for "nothing to clean
            # up in the pool": a worktree-add or a prior remove killed mid-flight
            # can leave the checkout gone but the pool's worktree registration
            # dangling, which fails the next `git worktree add` for this path.
            # Only run git in a REAL pool clone: `ensure_clone` mkdir's the pool
            # dir BEFORE cloning, so a failed first clone can leave a non-git dir
            # here, and `git worktree prune` in it would error. Mirror
            # `ensure_clone`'s own `.git`/`HEAD` validity check.
            if (pool / ".git").exists() or (pool / "HEAD").exists():
                needs_prune = False
                if repo_dir.exists():
                    removed = _safe_run(["git", "worktree", "remove", "--force", str(repo_dir)], cwd=pool)
                    if removed.returncode != 0:
                        shutil.rmtree(repo_dir, ignore_errors=True)
                        needs_prune = True
                elif ws_root.exists():
                    # Checkout gone but the workspace root remains -> a prior op
                    # was killed mid-flight and may have left a dangling
                    # registration. A fully-cleaned workspace has no ws_root, so
                    # a plain repeat close prunes nothing.
                    needs_prune = True
                if needs_prune:
                    pruned = _safe_run(["git", "worktree", "prune"], cwd=pool)
                    if pruned.returncode != 0:
                        # Prune is the step that clears the dangling registration.
                        # If it fails (incl. a 124 timeout), report it so the
                        # cleanup event retries instead of recording success with
                        # stale metadata still blocking the next add.
                        raise GitCommandError(
                            ["git", "worktree", "prune"], pruned.returncode, pruned.stdout, pruned.stderr
                        )
            if ws_root.exists():
                shutil.rmtree(ws_root, ignore_errors=True)

    # trace:exempt reason=internal-detail
    def reclaim_workspace_caches(self, *, repo: str, number: int | str) -> bool:
        """Strip re-creatable dependency caches from an idle workspace.

        Every task run reinstalls ``node_modules`` (see
        ``host_tools.ensure_workspace_dependencies``), so between runs the
        checkout's ``node_modules`` and the workspace-private bun install
        cache are dead weight — multiple GB per issue that would otherwise
        persist until the issue closes, which is exactly how the host runs
        out of disk. ``--continue`` resumes are unaffected: session
        transcripts, context, artifacts and the worktree survive.

        The rename pass runs under the per-repo lock (serialized against
        ``ensure_workspace``); the slow deletes happen after the lock is
        dropped. Returns True when anything was reclaimed.
        """
        with self._repo_lock(repo):
            staged = _stage_workspace_trash(self.workspace_root(repo, number))
        _purge_trash(staged)
        return bool(staged)

    # trace:exempt reason=internal-detail
    def reclaim_all_caches(self) -> int:
        """Sweep dependency caches from every workspace under ``root``.

        Crash-leftover recovery: called from ``WorkerPool.start()`` before
        the dispatch loop comes online, so no task can be touching a
        workspace and the per-repo locks are deliberately skipped. Returns
        the number of workspaces that had something to reclaim.
        """
        if not self.root.is_dir():
            return 0
        count = 0
        for entry in sorted(self.root.iterdir()):
            if entry.name == "_pool" or entry.name.startswith(".") or not entry.is_dir():
                continue
            staged = _stage_workspace_trash(entry)
            if staged:
                _purge_trash(staged)
                count += 1
        return count

    # trace:exempt reason=internal-detail
    def reap_settled_workspaces(self, keys: Iterable[tuple[str, int | str]]) -> int:
        """Remove worktrees for issues that settled without a cleanup event.

        Settle paths that mark `abandoned` without removing the checkout —
        ``abort_task`` (``host_tools``), the redispatch cap (``queue``), the
        deleted/transferred webhook (``server``), and the index pruner
        (``issue_index``) — accumulate full worktrees (source + node_modules +
        session) until the disk fills. The queue's reaper loop feeds this
        only keys with no queued/running event, so an active run is never
        touched. Delegates to ``remove_workspace`` (same pool-prune behavior,
        error propagation) and returns the count removed.
        """
        count = 0
        for repo, number in keys:
            self.remove_workspace(repo=repo, number=number)
            count += 1
        return count


__all__ = [
    "GitCommandError",
    "GitTransport",
    "LocalGitTransport",
    "SandboxManager",
    "Workspace",
    "make_branch",
    "rename_workspace_branch",
    "validate_branch_slug",
    "redact_credentials",
    "workspace_key",
]
