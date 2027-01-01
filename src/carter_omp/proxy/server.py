"""github-proxy FastAPI app: HMAC-gated GitHub REST + git proxy.

CarterOmp calls every endpoint with HMAC headers (see `carter_omp.proxy_hmac`).
Authenticated requests dispatch to a single `GitHubClient` instance holding
the PAT, or to `carter_omp.git_ops` for git transport. The PAT never leaves
this process.

Endpoint payloads are deliberately typed (no generic GitHub passthrough):
each one names exactly one operation carter_omp performs.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

from carter_omp.config import Settings
from carter_omp.git_ops import (
    WORKFLOW_PERMISSION_HINT,
    GitCommandError,
    HeadDriftError,
    is_workflow_permission_error,
    validate_commit_oid,
    validate_fetch_ref,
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
from carter_omp.github_client import GitHubClient, GitHubError, file_self_report
from carter_omp.proxy_hmac import HEADER_RUN_TOKEN, HEADER_SIGNATURE, HEADER_TIMESTAMP, verify
from carter_omp.run_token import RunToken, verify_run_token
from carter_omp.sandbox import _safe_directory_env, _slot_subprocess_kwargs
from carter_omp.sandbox import workspace_key as compute_workspace_key

log = logging.getLogger(__name__)


def _serialize(obj: Any) -> Any:
    """Best-effort serializer for dataclasses + tuples → JSON-safe payload."""
    if hasattr(obj, "__dataclass_fields__"):
        data = asdict(obj)
        return {k: _serialize(v) for k, v in data.items()}
    if isinstance(obj, tuple):
        return [_serialize(v) for v in obj]
    if isinstance(obj, list):
        return [_serialize(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    return obj


def _gh_error_response(exc: GitHubError) -> JSONResponse:
    return JSONResponse(
        {
            "error": {
                "kind": "github",
                "status": exc.status,
                "message": exc.message,
                "retry_after": exc.retry_after,
            }
        },
        status_code=exc.status,
    )


def _git_error_response(
    exc: GitCommandError,
    *,
    head_drift: bool = False,
    client_error: bool = False,
) -> JSONResponse:
    payload: dict[str, Any] = {
        "error": {
            "kind": "head_drift" if head_drift else "git",
            "returncode": exc.returncode,
            "cmd": exc.cmd,
            "stdout": exc.stdout,
            "stderr": exc.stderr,
        }
    }
    status_code = 409 if head_drift else 400 if client_error else 502
    return JSONResponse(payload, status_code=status_code)


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise HTTPException(400, f"missing/invalid '{field}'")
    return value


def _require_int(value: Any, field: str) -> int:
    if not isinstance(value, int):
        raise HTTPException(400, f"missing/invalid '{field}'")
    return value


def _require_fetch_ref(value: Any) -> str:
    """Validate the base-branch ref for `/gh/v1/git/fetch_ref`.

    The orchestrator only ever fetches a branch — a bare name (`main`,
    `carter-omp/x/y`, `alice/fix-parser`) or `refs/heads/<name>`. Shared with
    `git_ops.validate_fetch_ref`: rejects refspec injection (`:`), option
    injection (leading `-`), `@{` (reflog), lone `@`, leading/trailing-dot or
    `.lock` components, and `~` `^` `:` `?` `*` `[` `\\`, whitespace, and
    control bytes; plus the git-invalid `..` / `//` / leading-or-trailing `/`
    / trailing `.`|`.lock` forms. Normal slashy branch names still pass.
    """
    ref = _require_str(value, "ref")
    try:
        return validate_fetch_ref(ref)
    except ValueError as exc:
        raise HTTPException(400, "invalid ref") from exc


def _require_commit_oid(value: Any) -> str:
    """Validate a full hex commit id for `/gh/v1/git/backfill_commit`."""
    commit = _require_str(value, "commit")
    try:
        return validate_commit_oid(commit)
    except ValueError as exc:
        raise HTTPException(400, "invalid commit") from exc


def _require_branch(value: Any) -> str:
    branch = _require_fetch_ref(value)
    return branch.removeprefix("refs/heads/")


_RELEASE_TAG_RE = re.compile(r"v[0-9][A-Za-z0-9._-]*")


def _require_release_tag(value: Any) -> str:
    tag = _require_str(value, "tag")
    if not _RELEASE_TAG_RE.fullmatch(tag):
        raise HTTPException(400, "invalid tag")
    return tag


def _optional_slot_uid(value: Any) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not (0 < value < 65536):
        raise HTTPException(400, "missing/invalid 'slot_uid'")
    return value


def _optional_str_list(value: Any, field: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise HTTPException(400, f"invalid '{field}': must be array of strings")
    return list(value)


# trace:v1 id=impl.proxy-review-comments work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _require_review_comments(value: Any) -> list[Mapping[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise HTTPException(400, "missing/invalid 'comments'")
    comments: list[Mapping[str, Any]] = []
    for idx, item in enumerate(value):
        if not isinstance(item, dict):
            raise HTTPException(400, f"comments[{idx}] must be an object")
        path = _require_str(item.get("path"), f"comments[{idx}].path")
        line = _require_int(item.get("line"), f"comments[{idx}].line")
        body = _require_str(item.get("body"), f"comments[{idx}].body")
        side = str(item.get("side") or "RIGHT")
        if side not in ("RIGHT", "LEFT"):
            raise HTTPException(400, f"comments[{idx}].side must be RIGHT or LEFT")
        comment: dict[str, Any] = {"path": path, "line": line, "side": side, "body": body}
        start_line = item.get("start_line")
        if start_line is not None:
            comment["start_line"] = _require_int(start_line, f"comments[{idx}].start_line")
        start_side = item.get("start_side")
        if start_side is not None:
            start_side_str = _require_str(start_side, f"comments[{idx}].start_side")
            if start_side_str not in ("RIGHT", "LEFT"):
                raise HTTPException(400, f"comments[{idx}].start_side must be RIGHT or LEFT")
            comment["start_side"] = start_side_str
        comments.append(comment)
    return comments


def _pool_dir(cfg: Settings, repo: str) -> Path:
    _validate_repo_name(repo)
    return Path(cfg.workspace_root) / "_pool" / repo.replace("/", "__")


# trace:v1 id=impl.proxy-workspace-key-shape work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _workspace_repo_dir(cfg: Settings, workspace_key: str) -> Path:
    # Gate on the canonical shape `sandbox.workspace_key` produces — anything
    # else 400s before the filesystem is touched. Both push endpoints share
    # this helper.
    if not _WORKSPACE_KEY_RE.fullmatch(workspace_key):
        raise HTTPException(400, f"invalid workspace_key {workspace_key!r}")
    root = Path(cfg.workspace_root)
    # Resolve the directory through the listing rather than joining the request
    # value: the path expression only ever sees a real child entry, which is
    # what makes this safe against path injection instead of merely validating
    # the string (py/path-injection). The containment check still rejects a
    # symlinked entry that resolves outside the root.
    for entry in root.iterdir() if root.is_dir() else ():
        if entry.name != workspace_key:
            continue
        repo_dir = entry / "repo"
        if repo_dir.resolve().is_relative_to(root.resolve()):
            return repo_dir
        break
    raise HTTPException(404, f"workspace not found: {workspace_key}")


def _resolve_token(cfg: Settings) -> str:
    # PAT fallback. In App mode the per-request scoped client carries the
    # installation token; these call sites only run when no App provider
    # is configured (or for the startup identity probe).
    if cfg.github_token is None:
        # Will already have been caught at startup, but stay defensive.
        raise HTTPException(500, "github-proxy: GITHUB_TOKEN not configured")
    return cfg.github_token.get_secret_value()


# trace:v1 id=impl.proxy-installation-for work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def _installation_for(provider: Any, cfg: Settings, repo: str) -> int:
    """Installation id serving `repo`, resolved from the repo itself.

    A deployment can serve several orgs, each with its own App installation;
    the configured id(s) are only a fallback for when the lookup fails.
    """
    try:
        return int(provider.installation_for_repo(repo))
    except Exception as exc:
        fallback = cfg.github_installation_id
        if fallback is None:
            raise
        log.warning(
            "installation lookup failed; using the configured id",
            extra={"repo": repo, "err": str(exc)[:160]},
        )
        return fallback


# trace:v1 id=impl.proxy-resolve-git-token work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def _resolve_git_token(cfg: Settings, repo: str) -> str:
    """Token for authenticated git operations, preferring the App provider."""
    provider = getattr(cfg, "_app_token_provider", None)
    if provider is not None:
        try:
            return provider.token_for_repo(installation_id=_installation_for(provider, cfg, repo), repo=repo)
        except Exception as exc:
            log.warning("app token for git failed, PAT fallback", extra={"repo": repo, "err": str(exc)[:200]})
    return _resolve_token(cfg)


# trace:v1 id=impl.proxy-app-scoped work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _scoped_client(request: Request, repo: str) -> GitHubClient:
    """Return a GitHub client scoped to `repo` for this request.

    GitHub App mode: mints a short-lived installation token for the repo
    (cached until before expiry). PAT mode: the shared client. Either way
    the caller also needs a valid run token (checked by the endpoint).
    """
    from carter_omp.app_auth import AppTokenProvider

    cfg: Settings = request.app.state.settings
    provider: AppTokenProvider | None = getattr(request.app.state, "app_token_provider", None)
    if provider is None:
        return request.app.state.github
    token = provider.token_for_repo(installation_id=_installation_for(provider, cfg, repo), repo=repo)
    transport = getattr(request.app.state.github, "_transport", None)
    return GitHubClient(token, transport=transport)


# trace:v1 id=impl.proxy-shared-token work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def _shared_token(settings: Settings, provider: Any) -> str:
    """Token for the proxy's shared (unscoped) client.

    App mode: the configured installation id when set, else the installation
    serving the first allowlisted repo (a deployment may configure no id at
    all). PAT mode: the static token.
    """
    if provider is not None:
        installation = settings.github_installation_id
        if installation is None:
            for repo in sorted(settings.repo_allowlist):
                try:
                    installation = int(provider.installation_for_repo(repo))
                    break
                except Exception as exc:
                    log.warning(
                        "installation lookup for the shared client failed",
                        extra={"repo": repo, "err": str(exc)[:160]},
                    )
        if installation is not None:
            return provider.token_unscoped(installation_id=installation)
    return _resolve_token(settings)


def _resolve_hmac_key(cfg: Settings) -> bytes:
    if cfg.github_proxy_hmac_key is None:
        raise HTTPException(500, "github-proxy: CARTER_OMP_GH_PROXY_HMAC_KEY not configured")
    return cfg.github_proxy_hmac_key.get_secret_value().encode("utf-8")


_ORIGIN_READ_TIMEOUT_SECONDS = 5.0


_REMOTE_HELPER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*::")
_FORBIDDEN_URL_BYTES_RE = re.compile(r"[\x00-\x1f\x7f]|%(?:00|0a|0d)", re.IGNORECASE)
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]+$")
_WORKSPACE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*__(?:[0-9]{1,10}|release)$")
_WORKSPACE_SUFFIX_RE = re.compile(r"(?:[0-9]{1,10}|release)")
_GIT_PROBE_SCRUBBED_ENV_KEYS = (
    "CARTER_OMP_GIT_HTTP_AUTH",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITHUB_WEBHOOK_SECRET",
    "CARTER_OMP_REPLAY_TOKEN",
    "CARTER_OMP_GH_PROXY_HMAC_KEY",
)


# trace:v1 id=impl.proxy-workflow-push-guard work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _pushed_workflow_paths(repo_dir: Path) -> list[str]:
    """Workflow files this push introduces (present in local commits, not on any remote).

    `--not --remotes` is exactly "what this push adds", so no base-branch guess
    is needed. Returns `[]` on any git failure: an unreadable ref must not block
    a push, the remote's own rejection still applies.
    """
    proc = subprocess.run(
        # `HEAD` must be named explicitly: with only `--not --remotes` git selects
        # no positive ref and prints nothing (measured), which would silently
        # disable the guard.
        ["git", "-C", str(repo_dir), "log", "--name-only", "--pretty=format:", "HEAD", "--not", "--remotes"],
        capture_output=True,
        text=True,
        check=False,
        timeout=_ORIGIN_READ_TIMEOUT_SECONDS,
        env=_git_probe_env(repo_dir),
    )
    if proc.returncode != 0:
        return []
    return sorted(
        {line.strip() for line in (proc.stdout or "").splitlines() if line.strip().startswith(".github/workflows/")}
    )


# trace:v1 id=impl.proxy-evict-cached-token work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _evict_cached_token(request: Request, repo: str) -> bool:
    """Drop the provider's cached installation token for `repo` (App mode only)."""
    provider = getattr(request.app.state, "app_token_provider", None)
    evict = getattr(provider, "invalidate", None)
    if not callable(evict):
        return False
    return bool(evict(repo))


# trace:v1 id=impl.proxy-workflows-writable work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _workflows_writable(request: Request, repo: str) -> bool:
    """Whether this deployment's credentials may write `.github/workflows/` in `repo`."""
    provider = getattr(request.app.state, "app_token_provider", None)
    if provider is None:
        # PAT mode: workflow writes depend on the operator's token scopes, and
        # asking GitHub would cost a round trip on every push.
        return True
    checker = getattr(provider, "can_write_workflows", None)
    return bool(checker(repo)) if callable(checker) else True


# trace:v1 id=impl.proxy-workflow-push-detail work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _workflow_push_detail(paths: list[str]) -> str:
    listed = ", ".join(paths[:3]) + ("…" if len(paths) > 3 else "")
    return (
        f"refusing to push {listed}: this GitHub App installation cannot create or update workflow "
        f"files. {WORKFLOW_PERMISSION_HINT}"
    )


@dataclass(slots=True, frozen=True)
class _RemoteAuth:
    url: str
    token: str | None
    auth_url: str | None


def _validate_repo_name(repo: str) -> None:
    if not _GITHUB_REPO_RE.fullmatch(repo) or "/.." in repo or "../" in repo:
        raise HTTPException(400, f"invalid repo {repo!r}")


# trace:v1 id=impl.proxy-enforce-scope work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _enforce_repo_scope(cfg: Settings, repo: str) -> None:
    """Reject repos outside the proxy's own scope (never trust the caller)."""
    _validate_repo_name(repo)
    if not cfg.allows(repo):
        raise HTTPException(403, "repo not in proxy allowlist")


def _require_run_token(request: Request, cfg: Settings) -> RunToken:
    """Verify BOTH the orchestrator HMAC (already checked) and the run token."""
    token = verify_run_token(
        key=_resolve_hmac_key(cfg),
        token=request.headers.get(HEADER_RUN_TOKEN),
    )
    if token is None:
        raise HTTPException(401, "missing or invalid run token")
    return token


def _require_run_cap(token: RunToken, capability: str) -> None:
    if capability not in token.capabilities:
        raise HTTPException(403, f"run lacks capability {capability}")


def _require_run_repo(token: RunToken, repo: str) -> None:
    if token.repo.lower() != repo.lower():
        raise HTTPException(403, "run token repo mismatch")


# trace:v1 id=impl.proxy-run-branch-namespace work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _run_branch_namespace(branch: str) -> str | None:
    """`carter-omp/<hex>/…` → `carter-omp/<hex>`, else None.

    `<hex>` identifies one workspace/run. A sanctioned rename
    (`classify_issue(branch_slug=…)` → `rename_workspace_branch`) keeps that
    segment and only swaps the slug, so namespace identity survives a rename
    while still separating one run's branches from another's.
    """
    parts = branch.split("/")
    if len(parts) >= 3 and parts[0] == "carter-omp" and parts[1]:
        return f"{parts[0]}/{parts[1]}"
    return None


# trace:v1 id=impl.proxy-require-run-thread work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _require_run_thread(token: RunToken, number: int) -> None:
    """Accept the originating issue OR the PR this run opened.

    Both threads belong to the same authorized run; a token pinned to the
    issue alone rejects every follow-up (review request, reply, label edit) on
    the PR the run just created.
    """
    allowed = {n for n in (token.issue, token.pull_request) if n is not None}
    if allowed and number not in allowed:
        raise HTTPException(403, "run token thread mismatch")


# trace:v1 id=impl.proxy-require-run-branch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _require_run_branch(token: RunToken, branch: str) -> None:
    """Accept the token's branch or another branch in the same run namespace.

    The exact branch is pinned at mint time, but a run may legitimately rename
    its own workspace branch (classify_issue branch_slug) — the rename keeps
    `carter-omp/<hex>/`, so the namespace is the real boundary. Failures name
    both accepted scopes so a caller can see what was expected instead of
    guessing.
    """
    if token.branch is None or branch == token.branch:
        return
    token_namespace = _run_branch_namespace(token.branch)
    if token_namespace is not None and _run_branch_namespace(branch) == token_namespace:
        return
    raise HTTPException(
        403,
        f"run token branch mismatch: {branch!r} is outside {token_namespace or token.branch!r}",
    )


# trace:v1 id=impl.proxy-push-namespace work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _require_push_namespace(branch: str, token: RunToken | None = None) -> None:
    """Normal pushes land on `carter-omp/*` — or on the PR head branch pinned on
    this run's verified token (a maintainer-directed run on a foreign PR works
    there; `_require_run_branch` already exact-matched it, and the token is
    HMAC-signed by the orchestrator, so this admits no third party). Releases
    use the elevated endpoint. Callers without a token keep today's behavior.
    """
    if branch.startswith("carter-omp/"):
        return
    if token is not None and token.branch is not None and token.pull_request is not None and branch == token.branch:
        return
    raise HTTPException(403, "branch outside carter-omp/* namespace")


def _github_url_for_repo(repo: str) -> str:
    _validate_repo_name(repo)
    return f"https://github.com/{repo}.git"


def _git_probe_env(repo_dir: Path) -> dict[str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": ""}
    for key in _GIT_PROBE_SCRUBBED_ENV_KEYS:
        env.pop(key, None)
    env.update(_safe_directory_env(repo_dir))
    return env


def _read_remote_urls(repo_dir: Path, slot_uid: int | None = None, *, push: bool = False) -> list[str]:
    """Read every configured fetch URL or push URL for `origin` without contacting it."""
    env = _git_probe_env(repo_dir)
    slot_kwargs = _slot_subprocess_kwargs(slot_uid)
    selector = ["--push", "--all"] if push else ["--all"]
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", *selector, "origin"],
            capture_output=True,
            text=True,
            check=False,
            timeout=_ORIGIN_READ_TIMEOUT_SECONDS,
            env=env,
            **slot_kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(504, "timeout reading origin url") from exc
    if proc.returncode != 0:
        # `git remote get-url` writes nothing useful to stdout on failure; do
        # NOT echo stderr to the client (may leak local paths). The proxy log
        # already captured the failure.
        log.warning("github-proxy: failed to read origin url", extra={"repo_dir": str(repo_dir)})
        raise HTTPException(400, "could not read origin url for worktree")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _read_single_remote_url(repo_dir: Path, expected_repo: str, *, push: bool, slot_uid: int | None = None) -> str:
    urls = list(dict.fromkeys(_read_remote_urls(repo_dir, slot_uid=slot_uid, push=push)))
    if len(urls) != 1:
        kind = "push" if push else "fetch"
        log.warning(
            "github-proxy: refusing git op — origin has ambiguous remote urls",
            extra={"expected_repo": expected_repo, "kind": kind, "count": len(urls)},
        )
        raise HTTPException(400, f"origin must have exactly one {kind} url")
    return urls[0]


def _normalized_github_https_url(url: str, expected_repo: str) -> str:
    _validate_repo_name(expected_repo)
    parsed = urlparse(url)
    if (parsed.scheme or "").lower() != "https":
        raise HTTPException(400, f"remote url must be https://github.com/{expected_repo}[.git]")
    if parsed.username or parsed.password:
        raise HTTPException(400, "remote url must not contain embedded credentials")
    try:
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(400, "remote url has invalid port") from exc
    if port is not None:
        raise HTTPException(400, "remote url must not specify a port")
    if (parsed.hostname or "").lower() != "github.com":
        raise HTTPException(400, f"remote url host must be github.com for repo {expected_repo!r}")
    if parsed.params or parsed.query or parsed.fragment:
        raise HTTPException(400, "remote url must not contain params, query, or fragment")
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if path.lower() != expected_repo.lower():
        raise HTTPException(400, f"remote url does not match repo {expected_repo!r}")
    return _github_url_for_repo(expected_repo)


def _remote_auth_for_url(url: str, expected_repo: str, token: str) -> _RemoteAuth:
    raw = url.strip()
    if not raw or raw != url:
        raise HTTPException(400, "remote url must not be empty or padded")
    if _FORBIDDEN_URL_BYTES_RE.search(raw):
        raise HTTPException(400, "remote url contains forbidden control bytes")
    if raw.startswith("-"):
        raise HTTPException(400, "remote url must not start with '-'")
    if _REMOTE_HELPER_RE.match(raw):
        raise HTTPException(400, "git remote helper transports are disabled")
    scheme = (urlparse(raw).scheme or "").lower()
    if scheme in ("http", "https"):
        normalized = _normalized_github_https_url(raw, expected_repo)
        return _RemoteAuth(url=normalized, token=token, auth_url=normalized)
    return _RemoteAuth(url=raw, token=None, auth_url=None)


def _clone_remote_auth(clone_url: str, expected_repo: str, token: str) -> _RemoteAuth:
    try:
        return _remote_auth_for_url(clone_url, expected_repo, token)
    except HTTPException:
        log.warning(
            "github-proxy: refusing clone — clone_url is not permitted",
            extra={"expected_repo": expected_repo},
        )
        raise


def _origin_remote_auth(
    repo_dir: Path,
    expected_repo: str,
    token: str,
    *,
    push: bool = False,
    slot_uid: int | None = None,
) -> _RemoteAuth:
    url = _read_single_remote_url(repo_dir, expected_repo, push=push, slot_uid=slot_uid)
    try:
        return _remote_auth_for_url(url, expected_repo, token)
    except HTTPException:
        log.warning(
            "github-proxy: refusing git op — origin url is not permitted",
            extra={"expected_repo": expected_repo, "push": push},
        )
        raise


# trace:v1 id=impl.proxy-app work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def create_proxy_app(settings: Settings) -> FastAPI:
    """Build the github-proxy FastAPI app bound to `settings`."""

    # trace:v1 id=impl.proxy-lifespan work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        from carter_omp.app_auth import AppTokenProvider

        key_file = settings.github_app_private_key_file
        if settings.github_app_id is not None and key_file is not None:
            try:
                pem = Path(key_file).read_text(encoding="utf-8")
                if not pem.strip():
                    raise ValueError("empty private key file")
                provider = AppTokenProvider(app_id=settings.github_app_id, private_key_pem=pem)
                app.state.app_token_provider = provider
                object.__setattr__(settings, "_app_token_provider", provider)
                installation = settings.github_installation_id
                if installation is not None:
                    token = provider.token_unscoped(installation_id=installation)
                    probe = GitHubClient(token)
                    # Installation tokens cannot call GET /user (user-only
                    # endpoint → 403). Probe an installation-token endpoint.
                    repos = await probe.request("GET", "/installation/repositories")
                    log.info(
                        "github-proxy app auth ready",
                        extra={
                            "app_id": settings.github_app_id,
                            "installation_id": installation,
                            "repository_count": repos.get("total_count", 0),
                        },
                    )
            except Exception as exc:
                log.error("github-proxy app auth unavailable", extra={"err": str(exc)[:200]})
                raise RuntimeError(f"github-proxy: GitHub App auth failed: {exc}") from exc
        # Shared client: App mode mints an installation token up front (the
        # per-request scoped client refreshes it later); PAT mode uses the
        # static token. No GITHUB_TOKEN is required in App mode.
        shared_provider = getattr(settings, "_app_token_provider", None)
        app.state.github = GitHubClient(_shared_token(settings, shared_provider))
        app.state.settings = settings
        yield

    app = FastAPI(title="carter-omp-github-proxy", version="0.1.0", lifespan=lifespan)

    def _request_target(request: Request) -> str:
        """Canonical signing target: `path` plus raw query string if any.

        Binding the query into the HMAC stops an attacker from replaying a
        signed `/gh/v1/issue?repo=octo/widget&number=1` against
        `?repo=octo/widget&number=2`.
        """
        query = request.url.query
        return f"{request.url.path}?{query}" if query else request.url.path

    async def _read_body_capped(request: Request) -> bytes:
        """Read the request body with a hard byte cap.

        Checks `Content-Length` first (cheap reject before any read), then
        streams chunks via `request.stream()` with a running counter so a
        client that lies about (or omits) the header still can't get more
        than `max_bytes` into memory. We deliberately do NOT call
        `request.body()` first — that would buffer the full payload before
        auth checks ever run.
        """
        max_bytes = settings.github_proxy_max_body_bytes
        cl = request.headers.get("content-length")
        if cl is not None:
            try:
                declared = int(cl)
            except ValueError as exc:
                raise HTTPException(400, "invalid content-length") from exc
            if declared > max_bytes:
                raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "request body too large")
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "request body too large")
            chunks.append(chunk)
        body = b"".join(chunks)
        # Starlette's `request.body()` / `request.json()` re-read from
        # `request._body`. We consumed the stream above, so seed the cache
        # to keep downstream JSON parsing working without a second read.
        request._body = body  # type: ignore[attr-defined]
        return body

    async def _authenticate(request: Request) -> bytes:
        body = await _read_body_capped(request)
        ts = request.headers.get(HEADER_TIMESTAMP)
        sig = request.headers.get(HEADER_SIGNATURE)
        target = _request_target(request)
        result = verify(
            method=request.method,
            path=target,
            body=body,
            timestamp=ts,
            signature=sig,
            key=_resolve_hmac_key(settings),
        )
        if not result.ok:
            log.warning(
                "github-proxy auth rejected",
                extra={"reason": result.reason, "path": request.url.path},
            )
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unauthenticated")
        return body

    # ---- meta ----
    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # ---- reads ----
    # trace:v1 id=impl.proxy-auth-login work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.get("/gh/v1/authenticated_login")
    async def authenticated_login(request: Request) -> dict[str, str]:
        await _authenticate(request)
        cfg: Settings = request.app.state.settings
        github: GitHubClient = request.app.state.github
        # App installation tokens cannot call GET /user; fall back to the
        # configured bot login instead of 403ing.
        if cfg.github_app_id is not None:
            return {"login": cfg.bot_login}
        try:
            login = await github.get_authenticated_login()
        except GitHubError as exc:
            raise HTTPException(exc.status, exc.message) from exc
        return {"login": login}

    @app.get("/gh/v1/repo")
    async def get_repo(request: Request, repo: str) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            info = await github.get_repo(repo)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(info))

    @app.get("/gh/v1/workflow_runs")
    async def list_workflow_runs(request: Request, repo: str, head_sha: str) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        _validate_repo_name(repo)
        github = _scoped_client(request, repo)
        try:
            items = await github.list_workflow_runs(repo, head_sha=head_sha)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(item) for item in items]})

    @app.get("/gh/v1/workflow_jobs")
    async def list_workflow_jobs(request: Request, repo: str, run_id: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        _validate_repo_name(repo)
        github = _scoped_client(request, repo)
        try:
            items = await github.list_workflow_jobs(repo, run_id)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(item) for item in items]})

    @app.get("/gh/v1/job_log_tail")
    async def get_job_log_tail(request: Request, repo: str, job_id: int, tail: int = 200) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        _validate_repo_name(repo)
        github = _scoped_client(request, repo)
        try:
            text = await github.get_job_log_tail(repo, job_id, tail_lines=max(1, min(tail, 1000)))
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"text": text})

    @app.get("/gh/v1/tag_ref")
    async def get_tag_ref(request: Request, repo: str, tag: str) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        _validate_repo_name(repo)
        github = _scoped_client(request, repo)
        try:
            sha = await github.get_tag_sha(repo, tag)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"sha": sha})

    @app.get("/gh/v1/release_by_tag")
    async def get_release_by_tag(request: Request, repo: str, tag: str) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        _validate_repo_name(repo)
        github = _scoped_client(request, repo)
        try:
            release = await github.get_release_by_tag(repo, tag)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(release))

    @app.get("/gh/v1/issue")
    async def get_issue(request: Request, repo: str, number: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            info = await github.get_issue(repo, number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(info))

    @app.get("/gh/v1/closing_prs")
    async def list_closing_prs(request: Request, repo: str, number: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            prs = await github.list_closing_pull_requests(repo, number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"pr_numbers": list(prs)})

    @app.get("/gh/v1/pull_request")
    async def get_pull_request(request: Request, repo: str, number: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            info = await github.get_pull_request(repo, number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(info))

    @app.get("/gh/v1/pr_files")
    async def list_pr_files(request: Request, repo: str, pr_number: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            items = await github.list_pr_files(repo, pr_number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(item) for item in items]})

    @app.get("/gh/v1/issues")
    async def list_issues(request: Request, repo: str, state: str = "open", limit: int = 30) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            items = await github.list_issues(repo, state=state, limit=limit)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(s) for s in items]})

    @app.get("/gh/v1/search_issues")
    async def search_issues(request: Request, repo: str, q: str, limit: int = 10) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            items = await github.search_issues(repo, q, limit=limit)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(s) for s in items]})

    @app.get("/gh/v1/issue_index_entries")
    async def list_issue_index_entries(
        request: Request,
        repo: str,
        since: str | None = None,
        page: int = 1,
        per_page: int = 100,
    ) -> JSONResponse:
        await _authenticate(request)
        github = _scoped_client(request, repo)
        try:
            items = await github.list_issue_index_entries(repo, since=since, page=page, per_page=per_page)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(s) for s in items]})

    @app.get("/gh/v1/comments")
    async def list_comments(request: Request, repo: str, number: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            items = await github.list_comments(repo, number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(c) for c in items]})

    @app.get("/gh/v1/review_comments")
    async def list_review_comments(request: Request, repo: str, pr_number: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            items = await github.list_review_comments(repo, pr_number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(c) for c in items]})

    @app.get("/gh/v1/pr_reviews")
    async def list_pr_reviews(request: Request, repo: str, pr_number: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            items = await github.list_pr_reviews(repo, pr_number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(r) for r in items]})

    # trace:v1 id=impl.proxy-check-runs work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.get("/gh/v1/check_runs")
    async def list_check_runs(request: Request, repo: str, ref: str) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            items = await github.list_check_runs(repo, ref)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(c) for c in items]})

    # trace:v1 id=impl.proxy-required-checks work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.get("/gh/v1/required_checks")
    async def get_required_checks(request: Request, repo: str, branch: str) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            names = await github.get_required_checks(repo, branch)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": list(names)})

    # trace:v1 id=impl.proxy-review-threads work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.get("/gh/v1/review_threads")
    async def get_review_threads(request: Request, repo: str, pr_number: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            items = await github.get_review_threads(repo, pr_number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(t) for t in items]})

    # trace:v1 id=impl.proxy-merge-queue work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.get("/gh/v1/merge_queue")
    async def get_merge_queue(request: Request, repo: str, pr_number: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            entry = await github.get_merge_queue_entry(repo, pr_number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"entry": _serialize(entry) if entry is not None else None})

    # trace:v1 id=impl.proxy-merge-queue-enabled work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.get("/gh/v1/merge_queue_enabled")
    async def get_merge_queue_enabled(request: Request, repo: str, pr_number: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            enabled = await github.is_merge_queue_enabled(repo, pr_number)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"enabled": bool(enabled)})

    # ---- writes ----
    async def _json_body(request: Request) -> dict[str, Any]:
        await _authenticate(request)
        try:
            data = await request.json()
        except Exception as exc:
            raise HTTPException(400, f"invalid json: {exc}") from exc
        if not isinstance(data, dict):
            raise HTTPException(400, "json body must be an object")
        return data

    @app.post("/gh/v1/post_comment")
    async def post_comment(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        body = _require_str(data.get("body"), "body")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "comment")
        _require_run_repo(token, repo)
        _require_run_thread(token, number)
        github = _scoped_client(request, repo)
        try:
            info = await github.post_comment(repo, number, body)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(info))

    # trace:v1 id=impl.proxy-reply-review-comment work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.post("/gh/v1/reply_review_comment")
    async def reply_review_comment(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        pr_number = _require_int(data.get("pr_number"), "pr_number")
        comment_id = _require_int(data.get("comment_id"), "comment_id")
        body = _require_str(data.get("body"), "body")
        if pr_number <= 0 or comment_id <= 0:
            raise HTTPException(400, "pr_number and comment_id must be positive")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "comment")
        _require_run_repo(token, repo)
        _require_run_thread(token, pr_number)
        github = _scoped_client(request, repo)
        try:
            threads = await github.get_review_threads(repo, pr_number)
            if not any(comment.id == comment_id for thread in threads for comment in thread.comments):
                raise HTTPException(404, "review comment not found on this pull request")
            reply = await github.reply_review_comment(repo, pr_number, comment_id, body)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(reply))

    # trace:v1 id=impl.proxy-resolve-review-thread work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.post("/gh/v1/resolve_review_thread")
    async def resolve_review_thread(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        pr_number = _require_int(data.get("pr_number"), "pr_number")
        thread_id = _require_str(data.get("thread_id"), "thread_id")
        if pr_number <= 0:
            raise HTTPException(400, "pr_number must be positive")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "comment")
        _require_run_repo(token, repo)
        _require_run_thread(token, pr_number)
        github = _scoped_client(request, repo)
        try:
            threads = await github.get_review_threads(repo, pr_number)
            if not any(thread.id == thread_id for thread in threads):
                raise HTTPException(404, "review thread not found on this pull request")
            resolved = await github.resolve_review_thread(repo, pr_number, thread_id)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"thread_id": thread_id, "resolved": bool(resolved)})

    @app.post("/gh/v1/open_pull_request")
    async def open_pull_request(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        head = _require_str(data.get("head"), "head")
        base = _require_str(data.get("base"), "base")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "open_pr")
        _require_run_repo(token, repo)
        _require_run_branch(token, head)
        title = _require_str(data.get("title"), "title")
        body = _require_str(data.get("body"), "body")
        draft = bool(data.get("draft", False))
        mcm = bool(data.get("maintainer_can_modify", True))
        github = _scoped_client(request, repo)
        try:
            pr = await github.open_pull_request(
                repo=repo,
                head=head,
                base=base,
                title=title,
                body=body,
                draft=draft,
                maintainer_can_modify=mcm,
            )
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(pr))

    # trace:v1 id=impl.proxy-merge-pull-request work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    @app.post("/gh/v1/merge_pull_request")
    async def merge_pull_request(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        head_sha = _require_str(data.get("head_sha"), "head_sha")
        merge_method = data.get("merge_method")
        if merge_method is not None:
            merge_method = _require_str(merge_method, "merge_method")
            if merge_method not in ("merge", "squash", "rebase"):
                raise HTTPException(400, "invalid 'merge_method'")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "merge_pr")
        _require_run_repo(token, repo)
        _require_run_thread(token, number)
        github = _scoped_client(request, repo)
        try:
            result = await github.merge_pull_request(repo, number, head_sha=head_sha, merge_method=merge_method)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(result))

    # trace:v1 id=impl.src-carter-omp-proxy-server.create-proxy-app work=WORK-CO-Q8Z1HJJJ implements=PLAN-CO-YFKQADAY satisfies=REQ-CO-9N23MPRP
    @app.post("/gh/v1/self-report")
    async def self_report_endpoint(request: Request) -> JSONResponse:
        """File a friction report against the harness repo.

        The run token proves *which* run is reporting and carries the
        capability; the destination comes from the proxy's own config and the
        origin from the token, so neither is model-controlled. The deployment's
        trigger label is attached so reports land in the operator's normal
        queue (the repo's own `carter-omp` label).
        """
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        _require_run_cap(token, "report_upstream")
        target = cfg.self_report_repo.strip()
        if not target:
            raise HTTPException(404, "self-reporting is not configured")
        _enforce_repo_scope(cfg, target)
        title = _require_str(data.get("title"), "title")
        body = _require_str(data.get("body"), "body")
        severity = str(data.get("severity") or "medium").lower()
        if severity not in ("low", "medium", "high"):
            raise HTTPException(400, "severity must be low, medium or high")
        raw_issue = data.get("issue_number")
        issue_number = _require_int(raw_issue, "issue_number") if raw_issue is not None else None
        origin = f"`{token.repo}#{token.issue}` · run `{token.run_id}`"
        github = _scoped_client(request, target)
        try:
            result = await file_self_report(
                github,
                repo=target,
                title=title,
                body=body,
                severity=severity,
                provenance=origin,
                issue_number=issue_number,
                extra_labels=[cfg.trigger_label] if cfg.trigger_label else [],
            )
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(result)

    # trace:v1 id=impl.proxy-create-issue work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.post("/gh/v1/issues")
    async def create_issue_endpoint(request: Request) -> JSONResponse:
        """File an issue in the run's repo or a repo the deployment linked to it.

        The destination is authorized from the run token — the run's own repo or
        one listed in its `linked_repos` — never from the model. Exact open-title
        dedupe means ten runs hitting one bug file one issue, not ten.
        """
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        _require_run_cap(token, "create_issue")
        repo = _require_str(data.get("repo") or token.repo, "repo").strip().lower()
        if repo != token.repo.lower() and repo not in token.linked_repos:
            raise HTTPException(403, "repo is neither the run's repo nor a declared dependency")
        _enforce_repo_scope(cfg, repo)
        title = _require_str(data.get("title"), "title").strip()
        body = _require_str(data.get("body"), "body").strip()
        if not title or not body:
            raise HTTPException(400, "title and body must be non-empty")
        labels = [str(name)[:50] for name in (data.get("labels") or [])][:5]
        github = _scoped_client(request, repo)
        try:
            matches = await github.search_issues(repo, f'in:title "{title}"', limit=10)
            for match in matches:
                if (
                    not match.is_pull_request
                    and match.state == "open"
                    and match.title.strip().casefold() == title.casefold()
                ):
                    return JSONResponse(
                        {
                            "created": False,
                            "number": match.number,
                            "url": f"https://github.com/{repo}/issues/{match.number}",
                        }
                    )
            issue = await github.create_issue(repo=repo, title=title, body=body, labels=labels)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(
            {
                "created": True,
                "number": issue.number,
                "url": f"https://github.com/{repo}/issues/{issue.number}",
            }
        )

    @app.post("/gh/v1/request_reviewers")
    async def request_reviewers(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        pr_number = _require_int(data.get("pr_number"), "pr_number")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "request_review")
        _require_run_repo(token, repo)
        _require_run_thread(token, pr_number)
        reviewers = _optional_str_list(data.get("reviewers"), "reviewers")
        team_reviewers = _optional_str_list(data.get("team_reviewers"), "team_reviewers")
        github = _scoped_client(request, repo)
        try:
            await github.request_reviewers(
                repo=repo,
                pr_number=pr_number,
                reviewers=reviewers,
                team_reviewers=team_reviewers,
            )
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    @app.post("/gh/v1/add_issue_labels")
    async def add_issue_labels(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "label")
        _require_run_repo(token, repo)
        _require_run_thread(token, number)
        labels = _optional_str_list(data.get("labels"), "labels") or []
        github = _scoped_client(request, repo)
        try:
            applied = await github.add_issue_labels(repo, number, labels)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"labels": list(applied)})

    @app.post("/gh/v1/remove_issue_label")
    async def remove_issue_label(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "label")
        _require_run_repo(token, repo)
        _require_run_thread(token, number)
        label = _require_str(data.get("label"), "label")
        github = _scoped_client(request, repo)
        try:
            await github.remove_issue_label(repo, number, label)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    @app.post("/gh/v1/submit_pr_review")
    async def submit_pr_review(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        pr_number = _require_int(data.get("pr_number"), "pr_number")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "review_pr")
        _require_run_repo(token, repo)
        _require_run_thread(token, pr_number)
        body = _require_str(data.get("body"), "body")
        event = str(data.get("event") or "COMMENT")
        comments = _require_review_comments(data.get("comments"))
        commit_id_raw = data.get("commit_id")
        commit_id = commit_id_raw if isinstance(commit_id_raw, str) and commit_id_raw else None
        github = _scoped_client(request, repo)
        try:
            review = await github.submit_pr_review(
                repo=repo,
                pr_number=pr_number,
                body=body,
                event=event,
                comments=comments,
                commit_id=commit_id,
            )
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse(_serialize(review))

    @app.post("/gh/v1/add_assignees")
    async def add_assignees(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "request_review")
        _require_run_repo(token, repo)
        _require_run_thread(token, number)
        assignees = _optional_str_list(data.get("assignees"), "assignees") or []
        github = _scoped_client(request, repo)
        try:
            await github.add_assignees(repo, number, assignees)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    @app.get("/gh/v1/comment_reactions")
    async def list_comment_reactions(request: Request, repo: str, comment_id: int) -> JSONResponse:
        await _authenticate(request)
        _enforce_repo_scope(request.app.state.settings, repo)
        github = _scoped_client(request, repo)
        try:
            reactions = await github.list_comment_reactions(repo, comment_id)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"items": [_serialize(r) for r in reactions]})

    # trace:v1 id=impl.proxy-add-reaction work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.post("/gh/v1/add_comment_reaction")
    async def add_comment_reaction(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        comment_id = _require_int(data.get("comment_id"), "comment_id")
        content = _require_str(data.get("content"), "content")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "comment")
        _require_run_repo(token, repo)
        github = _scoped_client(request, repo)
        try:
            await github.add_comment_reaction(repo, comment_id, content)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    # trace:v1 id=impl.proxy-add-issue-reaction work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.post("/gh/v1/add_issue_reaction")
    async def add_issue_reaction(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        content = _require_str(data.get("content"), "content")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "comment")
        _require_run_repo(token, repo)
        _require_run_thread(token, number)
        github = _scoped_client(request, repo)
        try:
            await github.add_issue_reaction(repo, number, content)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    @app.post("/gh/v1/close_issue")
    async def close_issue(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        number = _require_int(data.get("number"), "number")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "comment")
        _require_run_repo(token, repo)
        _require_run_thread(token, number)
        reason_raw = data.get("reason")
        reason = reason_raw if isinstance(reason_raw, str) and reason_raw else "completed"
        github = _scoped_client(request, repo)
        try:
            await github.close_issue(repo, number, reason=reason)
        except GitHubError as exc:
            return _gh_error_response(exc)
        return JSONResponse({"ok": True})

    # ---- git transport ----
    #
    # The underlying `carter_omp.git_ops` primitives are blocking `subprocess.run`
    # calls. Running them directly from an `async def` handler pins the
    # event loop until the subprocess returns; a hung git would freeze the
    # whole proxy. We bridge with `asyncio.to_thread` (work on a threadpool
    # worker) wrapped in `asyncio.wait_for` (hard wall-clock cap, returns
    # 504 on timeout). The subprocess itself can outlive the timeout — a
    # proper subprocess.kill plumbing would have to live inside
    # `git_ops._run_git`; flagged for follow-up.

    async def _run_git_op(fn, *args, timeout: float | None = None, **kwargs):  # type: ignore[no-untyped-def]
        budget = settings.github_proxy_git_timeout_seconds if timeout is None else timeout
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(fn, *args, **kwargs),
                timeout=budget,
            )
        except TimeoutError as exc:
            log.warning(
                "github-proxy: git op exceeded timeout",
                extra={"op": fn.__name__, "timeout": budget},
            )
            raise HTTPException(504, f"git {fn.__name__} timed out") from exc

    @app.post("/gh/v1/git/clone")
    async def git_clone_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        _enforce_repo_scope(request.app.state.settings, _require_str(data.get("repo"), "repo"))
        repo = _require_str(data.get("repo"), "repo")
        clone_url = _require_str(data.get("clone_url"), "clone_url")
        default_branch = _require_str(data.get("default_branch"), "default_branch")
        remote = _clone_remote_auth(clone_url, repo, _resolve_git_token(settings, repo))
        target = _pool_dir(settings, repo)
        try:
            await _run_git_op(
                git_clone,
                target,
                clone_url=remote.url,
                default_branch=default_branch,
                token=remote.token,
                auth_url=remote.auth_url,
            )
        except GitCommandError as exc:
            return _git_error_response(exc)
        return JSONResponse({"pool_dir": str(target)})

    @app.post("/gh/v1/git/fetch")
    async def git_fetch_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        _enforce_repo_scope(request.app.state.settings, _require_str(data.get("repo"), "repo"))
        repo = _require_str(data.get("repo"), "repo")
        target = _pool_dir(settings, repo)
        remote = await asyncio.to_thread(_origin_remote_auth, target, repo, _resolve_git_token(settings, repo))
        try:
            await _run_git_op(
                git_fetch_prune,
                target,
                token=remote.token,
                remote_url=remote.url,
                auth_url=remote.auth_url,
            )
        except GitCommandError as exc:
            return _git_error_response(exc)
        return JSONResponse({"pool_dir": str(target)})

    @app.post("/gh/v1/git/fetch_ref")
    async def git_fetch_ref_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        _enforce_repo_scope(request.app.state.settings, _require_str(data.get("repo"), "repo"))
        repo = _require_str(data.get("repo"), "repo")
        ref = _require_fetch_ref(data.get("ref"))
        target = _pool_dir(settings, repo)
        remote = await asyncio.to_thread(_origin_remote_auth, target, repo, _resolve_git_token(settings, repo))
        # fetch_ref is intentionally best-effort; never surfaces a 5xx.
        await _run_git_op(
            git_fetch_ref,
            target,
            ref,
            token=remote.token,
            remote_url=remote.url,
            auth_url=remote.auth_url,
        )
        return JSONResponse({"pool_dir": str(target)})

    @app.post("/gh/v1/git/backfill_commit")
    async def git_backfill_commit_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        _enforce_repo_scope(request.app.state.settings, _require_str(data.get("repo"), "repo"))
        repo = _require_str(data.get("repo"), "repo")
        commit = _require_commit_oid(data.get("commit"))
        target = _pool_dir(settings, repo)
        remote = await asyncio.to_thread(_origin_remote_auth, target, repo, _resolve_git_token(settings, repo))
        try:
            await _run_git_op(
                git_backfill_commit,
                target,
                commit,
                token=remote.token,
                remote_url=remote.url,
                auth_url=remote.auth_url,
                timeout=settings.github_proxy_git_backfill_timeout_seconds,
            )
        except GitCommandError as exc:
            return _git_error_response(exc)
        return JSONResponse({"pool_dir": str(target)})

    @app.post("/gh/v1/git/fetch_pr_head")
    async def git_fetch_pr_head_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        _enforce_repo_scope(request.app.state.settings, _require_str(data.get("repo"), "repo"))
        repo = _require_str(data.get("repo"), "repo")
        pr_number = _require_int(data.get("pr_number"), "pr_number")
        if pr_number <= 0:
            raise HTTPException(400, "invalid 'pr_number'")
        # head_ref is only validated by the same-repo branch fallback:
        # the primary refs/pull/<n>/head fetch does not consume it.
        head_ref = _require_str(data["head_ref"], "head_ref") if data.get("head_ref") is not None else None
        head_sha = _require_str(data["head_sha"], "head_sha") if data.get("head_sha") is not None else None
        same_repo = data.get("same_repo", False)
        if not isinstance(same_repo, bool):
            raise HTTPException(400, "invalid 'same_repo'")
        target = _pool_dir(settings, repo)
        remote = await asyncio.to_thread(_origin_remote_auth, target, repo, _resolve_git_token(settings, repo))
        try:
            await _run_git_op(
                git_fetch_pr_head,
                target,
                pr_number,
                head_ref=head_ref,
                head_sha=head_sha,
                same_repo=same_repo,
                token=remote.token,
                remote_url=remote.url,
                auth_url=remote.auth_url,
            )
        except GitCommandError as exc:
            return _git_error_response(exc)
        except ValueError as exc:
            # Deferred ref validation in the fallback path.
            raise HTTPException(400, "invalid ref") from exc
        return JSONResponse({"pool_dir": str(target)})

    # trace:v1 id=impl.proxy-git-push-endpoint work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.post("/gh/v1/git/push")
    async def git_push_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        workspace_key = _require_str(data.get("workspace_key"), "workspace_key")
        branch = _require_branch(data.get("branch"))
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "push_branch")
        _require_run_repo(token, repo)
        _require_run_branch(token, branch)
        _require_push_namespace(branch, token)
        expected_head = _require_str(data.get("expected_head"), "expected_head")
        slot_uid = _optional_slot_uid(data.get("slot_uid"))
        # Pin the workspace to the run token's bound thread: split the key on
        # the repo prefix, then normalize the caller-supplied suffix (`<number>`
        # or the literal `release`) against the token before rebuilding the
        # canonical key server-side — the raw request value never reaches the
        # path join (py/path-injection).
        expected_prefix = repo.replace("/", "__") + "__"
        suffix = workspace_key.removeprefix(expected_prefix)
        if suffix == workspace_key or not _WORKSPACE_SUFFIX_RE.fullmatch(suffix):
            raise HTTPException(400, f"invalid workspace_key {workspace_key!r}")
        if suffix == "release":
            number: int | str = "release"
        else:
            try:
                number = _require_int(int(suffix), "workspace_key")
            except ValueError:
                raise HTTPException(400, f"invalid workspace_key {workspace_key!r}") from None
            # PR follow-ups reuse the originating issue's workspace while the
            # run token is bound to the PR thread; `_require_run_thread`
            # accepts either bound thread, like every other threaded endpoint.
            _require_run_thread(token, number)
        repo_dir = _workspace_repo_dir(settings, compute_workspace_key(repo, number))
        if not repo_dir.is_dir():
            raise HTTPException(404, f"workspace not found: {workspace_key}")
        # Workflow files are the one path an App token cannot touch without the
        # explicit permission; refusing here names the fix instead of letting the
        # remote reject a completed commit (carter-omp#30).
        workflow_paths = _pushed_workflow_paths(repo_dir)
        if workflow_paths and not _workflows_writable(request, repo):
            raise HTTPException(403, _workflow_push_detail(workflow_paths))
        remote = await asyncio.to_thread(
            _origin_remote_auth,
            repo_dir,
            repo,
            _resolve_git_token(settings, repo),
            push=True,
            slot_uid=slot_uid,
        )

        # trace:v1 id=impl.proxy-push-once work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
        async def _push_once(auth: _RemoteAuth) -> Any:
            return await _run_git_op(
                git_push,
                repo_dir,
                branch=branch,
                expected_head=expected_head,
                token=auth.token,
                remote_url=auth.url,
                auth_url=auth.auth_url,
                slot_uid=slot_uid,
            )

        try:
            result = await _push_once(remote)
        except HeadDriftError as exc:
            return _git_error_response(exc, head_drift=True)
        except GitCommandError as exc:
            refusal = f"{exc.stderr or ''}{exc.stdout or ''}"
            if not is_workflow_permission_error(refusal) or not _evict_cached_token(request, repo):
                return _git_error_response(exc)
            # The permission is granted but the token we hold was minted before
            # it: installation tokens keep their mint-time permissions, so the
            # push stays refused until a fresh token exists (2026-10-07 — it
            # took a container restart to notice). Mint one and retry once.
            log.warning(
                "workflow permission refusal; retrying with a fresh installation token",
                extra={"repo": repo, "branch": branch},
            )
            remote = await asyncio.to_thread(
                _origin_remote_auth,
                repo_dir,
                repo,
                _resolve_git_token(settings, repo),
                push=True,
                slot_uid=slot_uid,
            )
            try:
                result = await _push_once(remote)
            except HeadDriftError as retry_exc:
                return _git_error_response(retry_exc, head_drift=True)
            except GitCommandError as retry_exc:
                return _git_error_response(retry_exc)
        return JSONResponse({"head": result.head, "branch": result.branch})

    # trace:v1 id=impl.proxy-git-push-release-endpoint work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.post("/gh/v1/git/push_release")
    async def git_push_release_endpoint(request: Request) -> JSONResponse:
        data = await _json_body(request)
        cfg: Settings = request.app.state.settings
        token = _require_run_token(request, cfg)
        repo = _require_str(data.get("repo"), "repo")
        _enforce_repo_scope(cfg, repo)
        _require_run_cap(token, "update_default_branch")
        _require_run_cap(token, "move_release_tag")
        _require_run_repo(token, repo)
        workspace_key = _require_str(data.get("workspace_key"), "workspace_key")
        branch = _require_branch(data.get("branch"))
        tag = _require_release_tag(data.get("tag"))
        expected_head = _require_str(data.get("expected_head"), "expected_head")
        slot_uid = _optional_slot_uid(data.get("slot_uid"))
        # Same token-bound rebuild as the normal push endpoint: the raw key
        # never reaches the path join (py/path-injection).
        expected_prefix = repo.replace("/", "__") + "__"
        suffix = workspace_key.removeprefix(expected_prefix)
        if suffix == workspace_key or not _WORKSPACE_SUFFIX_RE.fullmatch(suffix):
            raise HTTPException(400, f"invalid workspace_key {workspace_key!r}")
        if suffix == "release":
            release_number: int | str = "release"
        else:
            try:
                release_number = _require_int(int(suffix), "workspace_key")
            except ValueError:
                raise HTTPException(400, f"invalid workspace_key {workspace_key!r}") from None
            _require_run_thread(token, release_number)
        repo_dir = _workspace_repo_dir(settings, compute_workspace_key(repo, release_number))
        if not repo_dir.is_dir():
            raise HTTPException(404, f"workspace not found: {workspace_key}")
        # Workflow files are the one path an App token cannot touch without the
        # explicit permission; refusing here names the fix instead of letting the
        # remote reject a completed commit (carter-omp#30).
        workflow_paths = _pushed_workflow_paths(repo_dir)
        if workflow_paths and not _workflows_writable(request, repo):
            raise HTTPException(403, _workflow_push_detail(workflow_paths))
        remote = await asyncio.to_thread(
            _origin_remote_auth,
            repo_dir,
            repo,
            _resolve_git_token(settings, repo),
            push=True,
            slot_uid=slot_uid,
        )
        try:
            result = await _run_git_op(
                git_push_release,
                repo_dir,
                branch=branch,
                tag=tag,
                expected_head=expected_head,
                token=remote.token,
                remote_url=remote.url,
                auth_url=remote.auth_url,
                slot_uid=slot_uid,
            )
        except HeadDriftError as exc:
            return _git_error_response(exc, head_drift=True)
        except GitCommandError as exc:
            return _git_error_response(exc, client_error=True)
        return JSONResponse({"head": result.head, "branch": result.branch, "tag": tag})

    # Expose for tests
    app.state.workspace_key_fn = compute_workspace_key  # type: ignore[attr-defined]
    return app


__all__ = ["create_proxy_app"]
