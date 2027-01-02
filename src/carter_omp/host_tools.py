"""Host tools exposed to the agent through `omp_rpc.host_tool`.

The agent uses these for any side effect that touches GitHub, the
reproduction transcript store, or the orchestrator's bookkeeping.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, Protocol

from omp_rpc import HostTool, HostToolContext, RpcCommandError, host_tool

from carter_omp import persona, upstream_watch, verification
from carter_omp.capabilities import Capability
from carter_omp.config import Settings
from carter_omp.db import Database, IssueState, issue_key
from carter_omp.git_ops import (
    WORKFLOW_PERMISSION_HINT,
    GitCommandError,
    HeadDriftError,
    is_workflow_permission_error,
)
from carter_omp.github_backend import GitHubBackend
from carter_omp.github_client import GitHubError, IssueInfo, PullRequestFileInfo, RepoInfo
from carter_omp.issue_index import entry_state, parse_search_query
from carter_omp.manual_triage import ManualTriageConflict, enqueue_manual_triage
from carter_omp.pr_followup import is_bot_account
from carter_omp.pr_gates import merge_blockers
from carter_omp.redaction import redact_secrets
from carter_omp.sandbox import (
    GitTransport,
    Workspace,
    _adopted_base_ref,
    _prepare_slot_runtime_env,
    _safe_directory_env,
    _share_git_metadata_with_slots,
    _slot_permissions_active,
    _slot_subprocess_kwargs,
    rename_workspace_branch,
    validate_branch_slug,
    with_coauthor_trailer,
    workspace_key,
)

log = logging.getLogger(__name__)
_PRE_PR_FIX_COMMAND = ("bun", "run", "fix")
_PRE_PR_CHECK_COMMAND = ("bun", "check")
_PRE_PR_TEST_COMMAND = ("bun", "run", "test")
_BUN_INSTALL_COMMAND = ("bun", "install", "--frozen-lockfile", "--ignore-scripts")
# `--frozen-lockfile` is bun-lockfile-only. bun can import an npm/yarn/pnpm
# lockfile, but that path has to write its own `bun.lock`, and the migrated
# lock is removed afterwards so the pre-publish dirty check still passes.
_BUN_INSTALL_IMPORTED_LOCK_COMMAND = ("bun", "install", "--ignore-scripts")
_BUN_LOCKFILES = ("bun.lock", "bun.lockb")
_IMPORTABLE_LOCKFILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml")
_BUN_INSTALL_TIMEOUT_SECONDS = 300.0
# Repo-owned commands (bun, formatter, local git) execute code from the
# checkout, so they get a minimal environment built from an allowlist — never
# a copy of the orchestrator's. Model-provider, org-MCP, and GitHub credentials
# stay in os.environ for OMP itself; a repository script must not be able to
# `printenv` them (audit finding A, P0).
_REPO_COMMAND_ENV_ALLOWED: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TMP",
        "TEMP",
        "TERM",
        "TZ",
        "CI",
        "VIRTUAL_ENV",
        "GOPATH",
        "GOCACHE",
        "GOMODCACHE",
        "GOFLAGS",
        "JAVA_HOME",
        "BUN_INSTALL_CACHE_DIR",
        "NODE_OPTIONS",
        "COREPACK_HOME",
    }
)
_REPO_COMMAND_ENV_ALLOWED_PREFIXES: tuple[str, ...] = (
    "LC_",
    "XDG_",
    "NPM_CONFIG_",
    "YARN_",
    "PNPM_",
    "COREPACK_",
    "BUN_",
    "NODE_",
    "CARGO_",
    "RUSTUP_",
    "GRADLE_",
    "MAVEN_",
)
# Deny wins over any allow rule: a build never needs these, and a repository
# script is exactly what must not read them.
_REPO_COMMAND_ENV_DENIED_PREFIXES: tuple[str, ...] = (
    "CARTER_OMP_",
    "GITHUB_",
    "GH_",
    "SENTRY_",
    "OPENROUTER_",
    "ANTHROPIC_",
    "OPENAI_",
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_",
    "EXA_",
    "BRAVE_",
    "TAVILY_",
    "JINA_",
    "TINYFISH_",
    "SEARXNG_",
    "DATABASE_URL",
    "REDIS_",
)
_REPO_COMMAND_ENV_DENIED_SUFFIXES: tuple[str, ...] = (
    "_KEY",
    "_TOKEN",
    "_SECRET",
    "_PASSWORD",
    "_PASSWD",
    "_DSN",
    "_CREDENTIAL",
    "_CREDENTIALS",
)


def _repo_command_env_allowed(key: str) -> bool:
    upper = key.upper()
    if upper.startswith(_REPO_COMMAND_ENV_DENIED_PREFIXES) or upper.endswith(_REPO_COMMAND_ENV_DENIED_SUFFIXES):
        return False
    return key in _REPO_COMMAND_ENV_ALLOWED or upper.startswith(_REPO_COMMAND_ENV_ALLOWED_PREFIXES)


_NEEDS_INFO_LABEL = "needs-info"
_AGENT_HOME = Path("/srv/agent-home")
_PRE_PR_FIX_TIMEOUT_SECONDS = 600.0
_PRE_PR_CHECK_TIMEOUT_SECONDS = 600.0
_PRE_PR_CHECK_MAX_OUTPUT = 12_000
# The suite is the slowest gate by an order of magnitude — CI splits this repo's
# run across five 20-25 minute jobs — so it gets its own budget rather than
# sharing the formatter/typecheck one.
_PRE_PR_TEST_TIMEOUT_SECONDS = 3600.0
_DIFF_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


# trace:v1 id=impl.host-tools-format-duration work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _format_duration(seconds: float) -> str:
    total = int(max(0.0, seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"


# trace:v1 id=impl.host-tools-format-tokens work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _format_tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


# trace:v1 id=impl.host-tools-run-stats work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
@dataclass(slots=True)
class RunStats:
    """Per-run telemetry appended to the bot's GitHub messages.

    The worker fills this in (model + monotonic start at launch, spend
    accumulated from `message_end` usage events); `gh_post_comment` and
    `gh_open_pr` render it as a footer so a reader can see which model wrote
    the message, how long the run had been going, and what it had cost.
    """

    model: str
    started_monotonic: float
    # Stable run identifier for the footer (worker threads it from the trigger;
    # None in unit tests that build RunStats directly). Lets a reader match a
    # bot message to the exact run that wrote it.
    run_id: str | None = None
    # Set when omp switched providers mid-run (or when a message names a model
    # other than the configured one): the footer then names both, so a reader
    # never mistakes the configured model for the one that answered.
    fallback_model: str | None = None
    cost_usd: float = 0.0
    cost_cache_usd: float = 0.0
    # `input` is the uncached bucket (a cache miss); `cacheRead`/`cacheWrite`
    # are the cached buckets — omp reports them separately per message.
    miss_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    # trace:v1 id=impl.run-stats-elapsed work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_monotonic)

    @staticmethod
    def _number(value: Any) -> float | None:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        return None

    # trace:v1 id=impl.run-stats-answered work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def note_answered_model(self, provider: str | None, model: str | None) -> None:
        """Record which model actually answered a message.

        Ground truth beats configuration: omp switches providers when the
        configured one fails, and a footer naming only the configured model
        would then be wrong about who wrote the message.
        """
        if not model:
            return
        selector = f"{provider}/{model}" if provider else model
        if selector != self.model and self.fallback_model is None:
            self.fallback_model = selector

    # trace:v1 id=impl.run-stats-add-usage work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def add_usage(self, usage: Mapping[str, Any] | None) -> None:
        """Accumulate one assistant message's tokens + spend (USD)."""
        if not isinstance(usage, Mapping):
            return
        for key, attr in (
            ("input", "miss_tokens"),
            ("output", "output_tokens"),
            ("cacheRead", "cache_read_tokens"),
            ("cacheWrite", "cache_write_tokens"),
        ):
            amount = self._number(usage.get(key))
            if amount:
                setattr(self, attr, getattr(self, attr) + int(amount))
        cost = usage.get("cost")
        if not isinstance(cost, Mapping):
            return
        total = self._number(cost.get("total"))
        if total:
            self.cost_usd += total
        cached = self._number(cost.get("cacheRead"))
        if cached:
            self.cost_cache_usd += cached

    # trace:v1 id=impl.run-stats-footer work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def footer(self) -> str:
        """Markdown footer: run id, model (with fallback), wall clock, spend, usage."""
        cost = f"${self.cost_usd:.4f}" if self.cost_usd < 1 else f"${self.cost_usd:.2f}"
        model = f"`{self.model}`"
        if self.fallback_model and self.fallback_model != self.model:
            model += f" → `{self.fallback_model}`"
        headline = [model, _format_duration(self.elapsed_seconds()), cost]
        if self.run_id:
            headline.append(f"run `{self.run_id}`")
        usage: list[str] = []
        if self.miss_tokens:
            usage.append(f"miss {_format_tokens(self.miss_tokens)}")
        if self.output_tokens:
            usage.append(f"out {_format_tokens(self.output_tokens)}")
        if self.cache_read_tokens or self.cache_write_tokens:
            usage.append(
                f"cache r {_format_tokens(self.cache_read_tokens)} w {_format_tokens(self.cache_write_tokens)}"
            )
        if self.cost_cache_usd:
            usage.append(f"cache ${self.cost_cache_usd:.4f}")
        lines = ["<sub>" + " · ".join(headline) + "</sub>"]
        if usage:
            lines.append("<sub>" + " · ".join(usage) + "</sub>")
        return "\n\n---\n" + "\n".join(lines)


# trace:v1 id=impl.host-tools-abort-controller work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
@dataclass(slots=True)
class AbortController:
    """Mutable handoff between the `abort_task` host tool and the worker.

    `signal()` is called from the host-tool thread to request an irrecoverable
    teardown of the omp subprocess. The worker pre-populates `stop` with a
    thread-safe terminator (the same one used for queue cancellation and the
    hard-timeout watchdog), and inspects `triggered` after `prompt_and_wait`
    unblocks to decide whether the resulting `RpcError` is an intentional
    abort (swallow the error; the worker records the delivery as failed with
    this `reason`, so an abort is visible) vs an actual failure (propagate).
    """

    triggered: bool = False
    reason: str = ""
    stop: Callable[[], None] | None = None

    def signal(self, reason: str) -> None:
        # Idempotent. Only the first call records its reason; later calls are
        # silent no-ops so a retry inside the tool can't overwrite the
        # original diagnosis with a generic follow-up message.
        if self.triggered:
            return
        self.triggered = True
        self.reason = reason
        if self.stop is not None:
            self.stop()


@dataclass(slots=True, frozen=True)
class ReleaseToolContext:
    """Release identity and remote-drift snapshot for host tools."""

    repo: str
    tag: str
    version: str
    key: str
    expected_sha: str
    default_branch: str


# trace:v1 id=impl.host-tools-bindings work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
@dataclass(slots=True, frozen=True)
class ToolBindings:
    """Per-task closure that the host tools capture."""

    db: Database
    github: GitHubBackend
    git_transport: GitTransport
    repo: RepoInfo
    issue: IssueInfo | None
    workspace: Workspace
    loop: asyncio.AbstractEventLoop
    author_name: str
    author_email: str
    settings: Settings | None = None
    # Delivery this run belongs to; used for the phase timeline/replay.
    delivery_id: str = ""
    # Number of the GitHub thread the inbound webhook arrived on. For an
    # issue comment this is the issue; for a PR conversation or review
    # comment it's the PR. `gh_post_comment` defaults its target here so
    # the agent's reply lands on the thread the human is actually reading.
    # `None` for tasks with no inbound thread (e.g. initial triage), in
    # which case the originating issue is used.
    inbound_thread_number: int | None = None
    # True iff the inbound thread is a pull request. Triage tools
    # (`classify_issue`, `set_issue_labels`) are not exposed on PR threads
    # — the originating issue has already been classified and the PR
    # itself does not carry triage labels.
    inbound_is_pr: bool = False
    # True only for incoming-PR review tasks. Review tools require it; mutating
    # branch/PR publication tools reject when it is set.
    review_mode: bool = False
    # Fixed capabilities derived by trusted routing code from the accepted
    # trigger. The model cannot request more; every side-effect tool calls
    # `require()` first. Empty set = no GitHub/publish side effects allowed.
    capabilities: frozenset[Capability] = frozenset()
    # Immutable trigger record for this run, if any. Kept for audit context;
    # authorization itself lives in `capabilities`, not in this object.
    trigger: object | None = None
    # Current task is driven by an allowlist/OWNER maintainer directive that
    # authorizes implementation. Gates first-PR creation on non-bug/doc issues.
    impl_authorized: bool = False
    slot_uid: int | None = None
    # Set by the worker before launching omp. Carries the abort-task signal
    # back out to the worker; `None` for unit tests that exercise tools
    # without a live RpcClient.
    abort: AbortController | None = None
    release: ReleaseToolContext | None = None
    # Tool call ids whose `execute()` was entered, recorded by the wrapper in
    # `build`. The worker consults it on an errored `tool_execution_end` to
    # tell calls rejected before `execute()` (no audit row yet) from failures
    # `execute()` already audited, then drops the id.
    entered_tool_calls: set[str] = field(default_factory=set)
    # Per-run telemetry for the message footer; None outside a real run.
    stats: RunStats | None = None
    # Re-mint the per-run proxy token from the run's *current* branch/PR.
    # The token is minted before the agent starts, but the run's identity
    # changes mid-flight (classify_issue renames the workspace branch; the
    # run opens its own PR), and the proxy pins what the token covers. Tools
    # that change either call this so the token never lags reality.
    # `None` in tests / legacy paths with no run token.
    refresh_run_token: Callable[[str | None, int | None], None] | None = None

    @property
    def issue_key(self) -> str:
        if self.release is not None:
            return self.release.key
        issue = _require_issue(self)
        return issue_key(issue.repo, issue.number)

    @property
    def default_comment_number(self) -> int:
        issue = _require_issue(self)
        return self.inbound_thread_number if self.inbound_thread_number is not None else issue.number

        # trace:v1 id=impl.capability-require work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP

    def require(self, capability: Capability, tool_name: str, args: Mapping[str, Any]) -> None:
        """Raise unless this run holds `capability`. The ultimate security boundary."""
        if capability not in self.capabilities:
            msg = f"refusing: run lacks capability {capability.value}."
            _audit(self, tool_name, args, error=msg)
            _raise_command(msg)


def _run_coro(loop: asyncio.AbstractEventLoop, coro: Any) -> Any:
    """Block the agent thread until an async call completes on the worker loop."""
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result()


def _issue_needs_info(bindings: ToolBindings) -> bool:
    row = bindings.db.get_issue(bindings.issue_key)
    return row is not None and row.state == "needs_info"


def _optional_label_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def _remove_needs_info_label(bindings: ToolBindings) -> bool:
    try:
        _run_coro(
            bindings.loop,
            bindings.github.remove_issue_label(
                bindings.repo.full_name, _require_issue(bindings).number, _NEEDS_INFO_LABEL
            ),
        )
    except GitHubError as exc:
        if exc.status == 404:
            return True
        log.warning("needs-info label cleanup failed", extra={"issue": bindings.issue_key, "err": str(exc)})
        return False
    except Exception as exc:  # noqa: BLE001 - best-effort optional label cleanup
        log.warning(
            "needs-info label cleanup failed",
            extra={"issue": bindings.issue_key, "err": _optional_label_error(exc)},
        )
        return False
    return True


def _advance_needs_info(bindings: ToolBindings, state: IssueState) -> bool:
    if not _issue_needs_info(bindings):
        return False
    label_cleared = _remove_needs_info_label(bindings)
    bindings.db.set_issue_state(bindings.issue_key, state)
    return label_cleared


def _audit(
    bindings: ToolBindings, name: str, args: Mapping[str, Any], result: Any | None = None, error: str | None = None
) -> None:
    bindings.db.log_tool_call(
        issue_key=bindings.issue_key,
        tool=name,
        args=args,
        result=result if isinstance(result, Mapping) else ({"value": result} if result is not None else None),
        error=error,
    )


# trace:v1 id=impl.host-tools-run-phase work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _phase(bindings: ToolBindings, phase: str, detail: str = "") -> None:
    """Record a replay milestone; no-op outside a delivery-scoped run."""
    if bindings.delivery_id:
        bindings.db.record_run_phase(
            delivery_id=bindings.delivery_id, issue_key=bindings.issue_key, phase=phase, detail=detail
        )


# trace:v1 id=impl.host-tools-raise-command work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _raise_command(message: str) -> NoReturn:
    raise RpcCommandError(message, error=message)


# GitHub's own limits are 65,536 characters for an issue/PR/review body and
# comment, and 256 for a title. Stay at the exact body cap because GitHub
# rejects one character over.
MAX_GITHUB_BODY_CHARS = 65_536
MAX_GITHUB_TITLE_CHARS = 256


# trace:v1 id=impl.host-tools-github-text-guard work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _guard_github_text(
    bindings: ToolBindings,
    tool: str,
    args: Mapping[str, Any],
    field: str,
    text: str,
    *,
    limit: int,
) -> tuple[str, bool]:
    """Scrub secrets and enforce GitHub's field length before an external write."""
    cleaned = redact_secrets(text)
    if len(cleaned) > limit:
        msg = (
            f"{tool} {field} is {len(cleaned)} characters, over GitHub's {limit} character limit; "
            "summarize it and put long logs/details in a file or link."
        )
        _audit(bindings, tool, args, error=msg)
        _raise_command(msg)
    return cleaned, cleaned != text


# trace:v1 id=impl.host-tools-execute-adapter work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _tool_execute(fn: Callable[[dict[str, Any]], str]) -> Callable[[dict[str, Any], HostToolContext[Any]], str]:
    """Adapt a tool body to the two-argument `HostTool.execute` contract.

    The RPC client keeps invoking `execute` after a cancel and discards the
    result, so a tool that ignores the context still mutates state. Checking
    `cancelled` here — once, instead of in 21 signatures — makes cancellation
    stop the work at the tool boundary.
    """

    def execute(args: dict[str, Any], ctx: HostToolContext[Any]) -> str:
        if ctx.cancelled:
            _raise_command("host tool call cancelled")
        return fn(args)

    return execute


def _require_issue(bindings: ToolBindings) -> IssueInfo:
    if bindings.issue is None:
        _raise_command("this tool requires issue context")
    return bindings.issue


def _require_release(bindings: ToolBindings) -> ReleaseToolContext:
    if bindings.release is None:
        _raise_command("this tool requires release context")
    return bindings.release


def _git_identity_env(author_name: str, author_email: str) -> dict[str, str]:
    """Environment forcing agent git commits to use the configured bot identity."""
    return {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
    }


def _repo_command_env(bindings: ToolBindings) -> dict[str, str]:
    """Environment for repo-owned commands (`bun`, formatter, local git).

    These commands execute code from the checked-out repository, so they must
    not inherit GitHub credentials from the orchestrator. They also need the
    exact same HOME/XDG/TMP/Bun cache paths as the agent process; otherwise
    host-side pre-publish gates validate a different machine than the agent saw.
    """
    env = {key: value for key, value in os.environ.items() if _repo_command_env_allowed(key)}
    if _AGENT_HOME.is_dir():
        env["HOME"] = str(_AGENT_HOME)
    env.update(_prepare_slot_runtime_env(bindings.workspace, bindings.slot_uid))
    env.update(_safe_directory_env(bindings.workspace.repo_dir))
    env.update(_git_identity_env(bindings.author_name, bindings.author_email))
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_repo_command(
    bindings: ToolBindings,
    cmd: list[str] | tuple[str, ...],
    *,
    timeout: float | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a repo-local command with agent-equivalent permissions and env."""
    env = _repo_command_env(bindings)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        list(cmd),
        cwd=str(bindings.workspace.repo_dir),
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        **_slot_subprocess_kwargs(bindings.slot_uid),
    )


def _has_bun_script(repo_dir: Path, name: str) -> bool:
    """Return True iff `package.json` defines a `scripts.<name>` entry.

    A malformed or unreadable `package.json` is treated as "present" so the
    repository-native error surfaces from `bun` instead of being silently
    swallowed here.
    """
    package_json = repo_dir / "package.json"
    if not package_json.is_file():
        return False
    try:
        package = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True
    if not isinstance(package, Mapping):
        return True
    scripts = package.get("scripts")
    return isinstance(scripts, Mapping) and isinstance(scripts.get(name), str)


def _format_process_output(stdout: Any, stderr: Any) -> str:
    parts: list[str] = []
    for stream in (stdout, stderr):
        if isinstance(stream, bytes):
            text = stream.decode(errors="replace")
        elif isinstance(stream, str):
            text = stream
        elif stream is None:
            continue
        else:
            text = str(stream)
        text = text.strip()
        if text:
            parts.append(text)
    output = "\n".join(parts)
    if not output:
        return "(no output)"
    if len(output) <= _PRE_PR_CHECK_MAX_OUTPUT:
        return output
    return (
        f"... output truncated to last {_PRE_PR_CHECK_MAX_OUTPUT} characters ...\n{output[-_PRE_PR_CHECK_MAX_OUTPUT:]}"
    )


# trace:v1 id=impl.host-tools-install-command work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _install_command(repo_dir: Path) -> tuple[tuple[str, ...], Path | None] | None:
    """Pick the dependency install for a checkout, plus a lockfile to clean up.

    Bun is the installer rather than `npm`/`yarn`/`pnpm`: bun resolves
    `package-lock.json`/`yarn.lock`/`pnpm-lock.yaml` on import, so one
    cache-aware installer covers every JS repo the sandbox serves (the scripts
    themselves run under the repo's own runtime — Node is on PATH). That import
    writes `bun.lock`, which the pre-publish dirty check would then see as an
    untracked change, so the caller removes it when we created it. Returns None
    when there is no lockfile to install from.
    """
    if not (repo_dir / "package.json").is_file():
        return None
    if any((repo_dir / name).is_file() for name in _BUN_LOCKFILES):
        return _BUN_INSTALL_COMMAND, None
    if any((repo_dir / name).is_file() for name in _IMPORTABLE_LOCKFILES):
        return _BUN_INSTALL_IMPORTED_LOCK_COMMAND, repo_dir / "bun.lock"
    return None


# trace:v1 id=impl.host-tools-workspace-deps work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def ensure_workspace_dependencies(bindings: ToolBindings) -> None:
    """Bootstrap ``node_modules`` so the agent can resolve workspace packages.

    A per-issue worktree is a bare source checkout (``git worktree add`` off
    the shared clone pool): it has the repo's ``package.json``/``bun.lock`` but
    no ``node_modules``. With bun's ``hoisted`` linker the workspace links
    (``@oh-my-pi/pi-*``) only exist after an install, so without one any
    ``bun test``/``bun check`` the agent runs fails instantly with "Cannot find
    package" — the agent then reports it could not verify. We install before
    the agent starts, mirroring how the natives cache pre-populates ``.node``
    artifacts. The links resolve into *this* worktree's ``packages/*`` (not the
    orchestrator's read-only ``/work/pi``), so tests exercise the PR's edited
    source.

    ``--frozen-lockfile`` keeps the lockfile pristine (no spurious diff for the
    agent to commit) and ``--ignore-scripts`` skips lifecycle scripts so an
    untrusted PR's ``postinstall``/``prepare`` cannot execute as the slot and
    the cached native build is not redone. Runs with the same scrubbed,
    slot-owned env as the other repo-owned bun commands (``bun run fix`` /
    ``bun check``).

    Installs for any lockfile bun can read (bun, npm, yarn, pnpm). Runs
    unconditionally on every launch
    (including ``--continue`` resumes): a frozen install verifies an intact
    tree in ~20ms and re-links anything missing, so a previous install that
    timed out or crashed half-way self-heals instead of being skipped forever
    on a mere ``node_modules/`` directory existing. Best-effort: any failure
    (offline, or a PR that bumped deps so the frozen lockfile is stale) is
    logged and swallowed — the agent can still install itself or report the gap.
    """
    repo_dir = bindings.workspace.repo_dir
    install = _install_command(repo_dir)
    if install is None:
        return
    command, migrated_lock = install
    lock_existed = migrated_lock is not None and migrated_lock.exists()
    try:
        proc = _run_repo_command(bindings, command, timeout=_BUN_INSTALL_TIMEOUT_SECONDS)
    except FileNotFoundError:
        log.warning("bun_install bootstrap skipped: bun not on PATH", extra={"issue": bindings.issue_key})
        return
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("bun_install bootstrap failed", extra={"issue": bindings.issue_key, "err": str(exc)})
        return
    if proc.returncode != 0:
        log.warning(
            "bun_install bootstrap nonzero exit",
            extra={
                "issue": bindings.issue_key,
                "code": proc.returncode,
                "output": _format_process_output(proc.stdout, proc.stderr),
            },
        )
        return
    if migrated_lock is not None and not lock_existed:
        # `bun install` imported the repo's npm/yarn/pnpm lockfile and left a
        # bun lockfile behind; drop it so the tree stays clean for the gates.
        with suppress(OSError):
            migrated_lock.unlink()
    log.info(
        "dependency bootstrap ok",
        extra={"issue": bindings.issue_key, "command": " ".join(command)},
    )


_POLICY_PHASE_TIMEOUTS: dict[str, float] = {"fast": 600.0, "targeted": 1800.0, "full": 3600.0}


# trace:v1 id=impl.host-tools-load-verification-policy work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _load_verification_policy(bindings: ToolBindings) -> verification.VerificationPolicy | None:
    """Read `.carter-omp.yml` from the BASE branch, never from the PR head.

    A pull request must not be able to edit the gates that judge it, so the
    policy is read through `git show origin/<base>:...` (audit 2).
    """
    base = bindings.repo.default_branch
    proc = _run_repo_command(bindings, ["git", "show", f"origin/{base}:{verification.POLICY_PATH}"])
    if proc.returncode != 0:
        return None
    try:
        return verification.parse_policy(proc.stdout)
    except verification.PolicyError as exc:
        _raise_command(f"refusing to publish: {verification.POLICY_PATH} on `{base}` is invalid: {exc}")


# trace:v1 id=impl.host-tools-head-base work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _head_and_base(bindings: ToolBindings) -> tuple[str, str]:
    head = _run_repo_command(bindings, ["git", "rev-parse", "HEAD"]).stdout.strip()
    base = _run_repo_command(bindings, ["git", "rev-parse", f"origin/{bindings.repo.default_branch}"]).stdout.strip()
    return head, base


# trace:v1 id=impl.host-tools-policy-phases work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _run_policy_phases(
    bindings: ToolBindings,
    policy: verification.VerificationPolicy,
    *,
    stage: str,
    include_tests: bool,
) -> list[dict[str, Any]]:
    names = ["fast", "targeted", "full"] if include_tests else ["fast"]
    phases: list[dict[str, Any]] = []
    for name in names:
        commands = policy.phase(name)
        if not commands:
            if policy.required(name):
                _raise_command(
                    f"refusing to {stage}: verification phase '{name}' is required by "
                    f"{verification.POLICY_PATH} but defines no commands."
                )
            continue
        if Capability.SKIP_CHECKS in bindings.capabilities:
            phases.append({"phase": name, "skipped": "capability:skip_checks", "commands": list(commands)})
            continue
        for command in commands:
            try:
                proc = _run_repo_command(bindings, ["bash", "-lc", command], timeout=_POLICY_PHASE_TIMEOUTS[name])
            except subprocess.TimeoutExpired as exc:
                output = _format_process_output(exc.stdout, exc.stderr)
                phases.append({"phase": name, "command": command, "timed_out": True})
                _raise_command(
                    f"refusing to {stage}: `{command}` timed out before {stage}.\n{output}\n\n"
                    "Investigate the hang and retry."
                )
            phases.append({"phase": name, "command": command, "exit_code": proc.returncode})
            if proc.returncode != 0:
                output = _format_process_output(proc.stdout, proc.stderr)
                _raise_command(
                    f"refusing to {stage}: `{command}` failed before {stage} (exit {proc.returncode}).\n"
                    f"{output}\n\nFix the failure, re-run the gate, and retry."
                )
    return phases


# trace:v1 id=impl.host-tools-record-receipt work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _record_receipt(bindings: ToolBindings, *, source: str, phases: list[dict[str, Any]]) -> None:
    head, base = _head_and_base(bindings)
    bindings.db.record_verification_receipt(
        issue_key=bindings.issue_key, head_sha=head, base_sha=base, source=source, phases=phases
    )


# trace:v1 id=impl.host-tools-pre-publish-gates work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _run_pre_publish_gates(
    bindings: ToolBindings, args: Mapping[str, Any], *, tool_name: str, stage: str, include_tests: bool
) -> None:
    """Run the repository's own gates, falling back to the bun trio.

    A policy on the base branch replaces the bun-only checks; without one the
    previous behavior is unchanged.
    """
    policy = _load_verification_policy(bindings)
    if policy is None:
        _run_pre_publish_bun_fix(bindings, args, tool_name=tool_name, stage=stage)
        _run_pre_publish_bun_check(bindings, args, tool_name=tool_name, stage=stage)
        if include_tests:
            _run_pre_publish_bun_test(bindings, args, tool_name=tool_name, stage=stage)
        _record_receipt(bindings, source="bun", phases=[{"phase": "bun", "commands": ["bun run fix", "bun check"]}])
        _phase(bindings, "verification", "bun gates")
        return
    phases = _run_policy_phases(bindings, policy, stage=stage, include_tests=include_tests)
    _record_receipt(bindings, source="policy", phases=phases)
    _phase(bindings, "verification", f"policy phases={len(phases)}")


# trace:v1 id=impl.host-tools-require-receipt work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _require_verification_receipt(
    bindings: ToolBindings, policy: verification.VerificationPolicy, *, stage: str
) -> None:
    """Publication gate: the current HEAD must carry the required evidence."""
    head, _ = _head_and_base(bindings)
    receipt = bindings.db.latest_verification_receipt(bindings.issue_key, head)
    if receipt is None:
        _raise_command(f"refusing to {stage}: no verification receipt for HEAD {head[:12]}; run the gates first.")
    phases = receipt.get("phases") or []
    for name in ("fast", "targeted", "full"):
        if not policy.required(name):
            continue
        entries = [p for p in phases if p.get("phase") == name]
        if not entries or any(p.get("skipped") or p.get("timed_out") or p.get("exit_code") != 0 for p in entries):
            _raise_command(
                f"refusing to {stage}: required verification phase '{name}' is missing, skipped, or failed "
                f"for HEAD {head[:12]}."
            )


# trace:v1 id=impl.host-tools-receipt-block work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _receipt_block(bindings: ToolBindings) -> str:
    head, _ = _head_and_base(bindings)
    receipt = bindings.db.latest_verification_receipt(bindings.issue_key, head)
    if receipt is None:
        return ""
    lines = [
        "",
        "## Verification receipt",
        f"- head: `{receipt['head_sha']}`",
        f"- base: `{receipt['base_sha']}`",
        f"- source: {receipt['source']}",
    ]
    for phase in receipt.get("phases") or []:
        if phase.get("skipped"):
            lines.append(f"- {phase['phase']}: skipped ({phase['skipped']})")
        elif "command" in phase:
            lines.append(f"- {phase['phase']}: `{phase['command']}` → {phase.get('exit_code', 'timeout')}")
        else:
            lines.append(f"- {phase['phase']}: {', '.join(phase.get('commands') or [])}")
    return "\n".join(lines)


def _publish_base(bindings: ToolBindings, args: Mapping[str, Any]) -> str:
    """Branch the publish gates diff against: `gh_open_pr`'s `base` override, else the repo default.

    Every pre-publish range (`origin/<base>..HEAD`) — formatter amend, commit
    message repair, identity gate — and the PR itself must agree on this
    branch; otherwise a non-default base drags its whole history into the
    bot-only checks.
    """
    return str(args.get("base") or bindings.repo.default_branch)


def _run_pre_publish_bun_fix(
    bindings: ToolBindings,
    args: Mapping[str, Any],
    *,
    tool_name: str,
    stage: str,
) -> None:
    """Run `bun run fix` then amend any working-tree diff into HEAD.

    Silently no-ops when the repository does not define a `scripts.fix`
    entry. Anything the formatter touches gets amended into the agent's HEAD
    commit so the downstream cleanliness gate sees a pristine worktree
    without littering PR history with standalone `style:` commits. Amending
    an already-pushed HEAD is safe: the push transport uses
    `--force-with-lease`, which exists precisely to recover from local
    history rewrites. When there is no commit that may safely absorb the
    diff — HEAD sits on `origin/<base>` (pre-existing formatter drift) or is
    foreign-authored — the tool refuses with instructions instead of
    guessing.

    `tool_name` is the host tool calling this (audit attribution).
    `stage` is the human-readable verb used in error wording — "open PR"
    when called from `gh_open_pr`, "push" when called from `gh_push_branch`.

    When the run holds the SKIP_CHECKS capability (granted only by an explicit
    operator directive parsed before the model runs), the formatter is NOT invoked and any post-fix commit is skipped, so a
    broken-formatter situation on `main` (unrelated to the agent's diff)
    doesn't strand the push forever. The dirty-tree gate still runs — we
    never let uncommitted changes leak into a remote ref.
    """
    if not _has_bun_script(bindings.workspace.repo_dir, "fix"):
        return
    # Dirty-tree gate BEFORE the formatter so any pre-existing uncommitted
    # edit isn't silently swept into the formatter amend by the
    # `git add -A` below. The agent owns the worktree end-to-end; any diff
    # not already in a commit is a workflow bug it must resolve before we
    # mutate the tree further.
    pre_status = _run_repo_command(bindings, ["git", "status", "--porcelain", "--untracked-files=normal"])
    if pre_status.stdout.strip():
        dirty = "\n  ".join(pre_status.stdout.strip().splitlines())
        msg = (
            f"refusing to {stage}: dirty worktree before `bun run fix`.\n  "
            f"{dirty}\n"
            "Commit (or `git stash`) every change before invoking the formatter — "
            "anything left uncommitted would be amended into your HEAD commit "
            "and silently land in the PR."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    if Capability.SKIP_CHECKS in bindings.capabilities:
        _audit(
            bindings,
            tool_name,
            args,
            result={"skipped": "bun_run_fix", "reason": "capability:skip_checks"},
        )
        return
    try:
        proc = _run_repo_command(bindings, _PRE_PR_FIX_COMMAND, timeout=_PRE_PR_FIX_TIMEOUT_SECONDS)
    except FileNotFoundError:
        msg = f"refusing to {stage}: `bun run fix` is required before {stage}, but `bun` is not on PATH."
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    except subprocess.TimeoutExpired as exc:
        output = _format_process_output(exc.stdout, exc.stderr)
        msg = (
            f"refusing to {stage}: `bun run fix` timed out before {stage}.\n"
            f"{output}\n\n"
            f"Investigate the hang, rerun the formatter, commit any resulting changes, "
            f"and retry."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    if proc.returncode != 0:
        output = _format_process_output(proc.stdout, proc.stderr)
        msg = (
            f"refusing to {stage}: `bun run fix` failed before {stage} (exit {proc.returncode}).\n"
            f"{output}\n\n"
            f"Resolve the formatter failure, rerun `bun run fix` successfully, commit any "
            f"resulting changes, and retry."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)

    status = _run_repo_command(bindings, ["git", "status", "--porcelain", "--untracked-files=normal"])
    if not status.stdout.strip():
        return

    # The formatter produced a diff. Fold it into the agent's HEAD commit —
    # but only when HEAD is a bot-authored commit not already on the base
    # branch. Amending a commit `origin/<base>` contains would rewrite
    # shared history; amending a foreign-authored commit would bury our
    # diff in someone else's work.
    base = _publish_base(bindings, args)
    ahead = _run_repo_command(bindings, ["git", "rev-list", "-n", "1", f"origin/{base}..HEAD"])
    if ahead.returncode != 0 or not ahead.stdout.strip():
        msg = (
            f"refusing to {stage}: `bun run fix` changed files, but there is no commit of "
            f"yours to fold them into — the checkout matches `origin/{base}`, so the "
            f"formatter drift pre-exists on `{base}`. Inspect with `git status` / `git diff`; "
            "either commit the formatter output yourself or discard it "
            "(`git checkout -- . && git clean -fd`) and report the pre-existing breakage."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    head_identity = _run_repo_command(bindings, ["git", "log", "-1", "--format=%an%x1f%ae", "HEAD"])
    if head_identity.returncode != 0 or head_identity.stdout.strip("\n").split("\x1f") != [
        bindings.author_name,
        bindings.author_email,
    ]:
        author = head_identity.stdout.strip("\n").replace("\x1f", " <") + ">"
        msg = (
            f"refusing to {stage}: `bun run fix` changed files, but HEAD is authored by "
            f"{author} — refusing to fold the formatter diff into a foreign commit. "
            "Fix the identity first (`git commit --amend --reset-author --no-edit`) and retry."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)

    add = _run_repo_command(bindings, ["git", "add", "-A"])
    if add.returncode != 0:
        err = (add.stderr or add.stdout).strip()
        msg = f"refusing to {stage}: `git add -A` failed after `bun run fix`: {err}"
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    commit = _run_repo_command(bindings, ["git", "commit", "--amend", "--no-edit"])
    if commit.returncode != 0:
        err = (commit.stderr or commit.stdout).strip()
        msg = f"refusing to {stage}: failed to amend `bun run fix` changes into HEAD: {err}"
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)


def _run_pre_publish_bun_check(
    bindings: ToolBindings,
    args: Mapping[str, Any],
    *,
    tool_name: str,
    stage: str,
) -> None:
    """Run `bun check` before publishing. When the run holds SKIP_CHECKS the check
    is not invoked — used to escape pre-existing breakage on `main` that
    the agent's diff did not cause.
    """
    if Capability.SKIP_CHECKS in bindings.capabilities:
        _audit(
            bindings,
            tool_name,
            args,
            result={"skipped": "bun_check", "reason": "capability:skip_checks"},
        )
        return
    if not _has_bun_script(bindings.workspace.repo_dir, "check"):
        return
    try:
        proc = _run_repo_command(bindings, _PRE_PR_CHECK_COMMAND, timeout=_PRE_PR_CHECK_TIMEOUT_SECONDS)
    except FileNotFoundError:
        msg = f"refusing to {stage}: `bun check` is required before {stage}, but `bun` is not on PATH."
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    except subprocess.TimeoutExpired as exc:
        output = _format_process_output(exc.stdout, exc.stderr)
        msg = (
            f"refusing to {stage}: `bun check` timed out before {stage}.\n"
            f"{output}\n\n"
            f"Fix the check hang/failure, rerun `bun check`, commit any resulting changes, "
            f"and retry."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    if proc.returncode != 0:
        output = _format_process_output(proc.stdout, proc.stderr)
        msg = (
            f"refusing to {stage}: `bun check` failed before {stage} (exit {proc.returncode}).\n"
            f"{output}\n\n"
            f"Fix the reported failures, rerun `bun check` successfully, commit any resulting changes, "
            f"and retry."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)


def _run_pre_publish_bun_test(
    bindings: ToolBindings,
    args: Mapping[str, Any],
    *,
    tool_name: str,
    stage: str,
) -> None:
    """Run `bun run test` before opening a PR.

    Same shape as the `bun check` gate: no-op when the repository defines no
    `scripts.test`, bypassed by the SKIP_CHECKS capability for breakage the agent's
    diff did not cause, and any failure comes back to the agent as a
    `RpcCommandError` instead of becoming a red PR.
    """
    if Capability.SKIP_CHECKS in bindings.capabilities:
        _audit(
            bindings,
            tool_name,
            args,
            result={"skipped": "bun_run_test", "reason": "capability:skip_checks"},
        )
        return
    if not _has_bun_script(bindings.workspace.repo_dir, "test"):
        return
    try:
        proc = _run_repo_command(bindings, _PRE_PR_TEST_COMMAND, timeout=_PRE_PR_TEST_TIMEOUT_SECONDS)
    except FileNotFoundError:
        msg = f"refusing to {stage}: `bun run test` is required before {stage}, but `bun` is not on PATH."
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    except subprocess.TimeoutExpired as exc:
        output = _format_process_output(exc.stdout, exc.stderr)
        msg = (
            f"refusing to {stage}: `bun run test` timed out after "
            f"{_PRE_PR_TEST_TIMEOUT_SECONDS:.0f}s.\n"
            f"{output}\n\n"
            f"Investigate the hang (a test that never exits blocks every future run), "
            f"rerun `bun run test`, and retry."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    if proc.returncode != 0:
        output = _format_process_output(proc.stdout, proc.stderr)
        msg = (
            f"refusing to {stage}: `bun run test` failed before {stage} (exit {proc.returncode}).\n"
            f"{output}\n\n"
            f"Fix the failing tests, commit, and retry — no PR is opened while the suite is red."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)


_AUTOCLOSE_INELIGIBLE_STATES: frozenset[str] = frozenset({"closed", "merged", "needs_info", "abandoned"})


def _should_schedule_autoclose(bindings: ToolBindings, target_number: int) -> float | None:
    """Return the configured close window (hours) when this comment should
    schedule the question auto-close job: feature enabled, same issue,
    classified as `question`, and the issue is not already in a terminal or
    waiting-for-reporter state.
    """
    settings = bindings.settings
    if settings is None or not settings.question_autoclose_enabled:
        return None
    hours = float(settings.question_autoclose_hours)
    if hours <= 0:
        return None
    if target_number != _require_issue(bindings).number:
        return None
    if bindings.inbound_is_pr:
        return None
    row = bindings.db.get_issue(bindings.issue_key)
    if row is None or row.classification != "question":
        return None
    if row.state in _AUTOCLOSE_INELIGIBLE_STATES:
        return None
    return hours


def _schedule_autoclose(bindings: ToolBindings, *, comment_id: int, hours: float) -> str | None:
    """Insert (or refresh) a `pending_closures` row for the bot's answer.

    Failures are logged but never poisoned back to the agent — the human has
    already seen the comment and the orchestrator's bookkeeping shouldn't
    surface as a tool error.
    """
    close_at_dt = datetime.now(UTC) + timedelta(hours=hours)
    close_at = close_at_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    try:
        bindings.db.upsert_pending_closure(
            issue_key=bindings.issue_key,
            repo=_require_issue(bindings).repo,
            number=_require_issue(bindings).number,
            comment_id=comment_id,
            issue_author=_require_issue(bindings).author,
            close_at=close_at,
        )
    except Exception as exc:  # pragma: no cover - defensive
        log.exception(
            "autoclose schedule failed",
            extra={"issue_key": bindings.issue_key, "comment_id": comment_id, "error": str(exc)},
        )
        return None
    return close_at


# ---------- telemetry footer ----------
# trace:exempt reason=internal-detail
class _StatsSource(Protocol):
    """What the footer needs: the run's stats, or none outside a run."""

    # trace:exempt reason=internal-detail
    @property
    def stats(self) -> RunStats | None: ...


# trace:v1 id=impl.host-tools-footer-suffix work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _footer_suffix(bindings: _StatsSource) -> str:
    """Telemetry footer for any bot-authored GitHub text.

    Empty outside a real run (no stats on the bindings). Applied at every
    surface that publishes text on the bot's behalf — comments, PR bodies and
    review bodies — so a reader always sees which model wrote it, how long it
    took, and what it cost.
    """
    stats = bindings.stats
    return "" if stats is None else stats.footer()


# ---------- report_pain_point ----------
_REPORT_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "when",
        "then",
        "than",
        "does",
        "doesn",
        "cannot",
        "not",
        "but",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "its",
        "you",
        "your",
        "our",
        "all",
        "any",
        "may",
        "can",
        "will",
        "would",
        "should",
        "could",
        "one",
        "same",
        "after",
        "before",
        "over",
        "under",
        "again",
        "still",
        "only",
        "also",
        "more",
        "most",
        "some",
        "such",
        "very",
        "just",
        "like",
        "make",
        "made",
        "gets",
        "got",
        "without",
        "because",
        "which",
        "where",
        "what",
    }
)


# trace:v1 id=impl.report-title-tokens work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _report_title_tokens(title: str) -> set[str]:
    """Distinctive words of a report headline, for near-duplicate matching."""
    text = title.removeprefix("[bot-report]")
    return {
        token
        for token in re.findall(r"[a-z0-9_]+", text.casefold())
        if len(token) >= 4 and token not in _REPORT_STOPWORDS
    }


# trace:v1 id=impl.report-similar-open work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _similar_open_report(db: Database, target: str, headline: str) -> int | None:
    """Open bot-report issue describing the same fault under a different title.

    Exact-title dedupe missed the real case: one gate produced #59 and #60
    with different wording, so the same fault got two triage runs. Compare
    token overlap over the local index — the reports are already indexed
    because the self-report repo is in scope.
    """
    wanted = _report_title_tokens(headline)
    if len(wanted) < 3:
        return None
    best: tuple[float, int] | None = None
    for entry in db.search_issue_index(target, state="open", limit=50):
        if not entry.title.startswith("[bot-report]"):
            continue
        have = _report_title_tokens(entry.title)
        shared = wanted & have
        # The real pair (#59/#60) shares 5 of 12 tokens — Jaccard 0.42, under a
        # naive 0.5 cutoff. Overlap against the shorter title catches a
        # rewording; the shared-token floor keeps unrelated reports apart.
        if len(shared) < 4:
            continue
        score = len(shared) / min(len(wanted), len(have))
        if score >= 0.5 and (best is None or score > best[0]):
            best = (score, entry.number)
    return best[1] if best else None


# trace:v1 id=impl.host-tools-report-pain-point work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_report_pain_point(bindings: ToolBindings) -> HostTool[Any, Any]:
    """File a friction report against the harness repo (see the proxy endpoint).

    The model describes what went wrong; the *destination* comes from
    `CARTER_OMP_SELF_REPORT_REPO` and the provenance from the run token, so a
    report can never be redirected at another repo or misattributed. Dedupe
    (exact title, `[bot-report]` marker) happens on the GitHub side, so a
    repeated fault appends evidence instead of filing another issue.
    """

    # trace:v1 id=impl.host-tools-report-pain-point-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.REPORT_UPSTREAM, "report_pain_point", args)
        # Anti-flood: max 3 successful vents per issue. One run spiraling
        # into dozens of meta-vents helps nobody; the dedupe already merges
        # repeats by title, so beyond 3 the marginal report is noise.
        if bindings.db.count_successful_tool_calls(bindings.issue_key, "report_pain_point") >= 3:
            msg = "report_pain_point spent for this issue (3 vents filed); keep working the task."
            _audit(bindings, "report_pain_point", args, error=msg)
            _raise_command(msg)
        settings = bindings.settings
        target = (settings.self_report_repo if settings is not None else "").strip()
        title = args.get("title")
        details = args.get("details")
        area = args.get("area")
        severity = str(args.get("severity") or "medium").lower()
        if not isinstance(title, str) or not title.strip():
            _raise_command("report_pain_point requires a non-empty 'title'.")
        if not isinstance(details, str) or not details.strip():
            _raise_command("report_pain_point requires 'details': what you expected and what happened.")
        if severity not in ("low", "medium", "high"):
            _raise_command("report_pain_point severity must be low, medium or high.")
        if not target:
            msg = "report_pain_point is disabled: CARTER_OMP_SELF_REPORT_REPO is empty."
            _audit(bindings, "report_pain_point", args, error=msg)
            _raise_command(msg)
        headline = title.strip()[:200]
        if isinstance(area, str) and area.strip():
            bucket = area.strip()[:40]
            # Agents often restate the bucket in the title ("infra: …"); doubling
            # it produced two issues for one fault (carter-omp#30 vs #33), so the
            # prefix is only added when it is not already there.
            if not headline.casefold().startswith(f"{bucket.casefold()}:"):
                headline = f"{bucket}: {headline}"[:200]
        where = [
            f"**Task:** `{bindings.repo.full_name}`",
            f"**Workspace branch:** `{bindings.workspace.branch}`",
        ]
        if bindings.issue is not None:
            where.insert(0, f"**Working on:** `{bindings.issue_key}`")
        body = f"{details.strip()}\n\n### Where\n" + "\n".join(f"- {line}" for line in where)
        # The run that hit the wall holds the exact error text; without it the
        # fix run has to rediscover the failure from the code.
        trail = bindings.db.recent_tool_errors(bindings.issue_key, limit=5)
        if trail:
            body += "\n\n### Recent tool errors\n" + "\n".join(
                f"- `{tool}` — {error.strip().splitlines()[0][:200]}" for tool, error in reversed(trail)
            )
        # Fingerprint the headline so the next run that hits the same fault
        # appends to the existing report instead of filing a duplicate: the
        # orchestrator's DB is consistent immediately, while GitHub's issue
        # list needs several seconds to show a just-created issue.
        fingerprint = hashlib.sha256(headline.casefold().encode("utf-8")).hexdigest()[:32]
        known = bindings.db.self_report_fingerprint(fingerprint)
        if known is None:
            known = _similar_open_report(bindings.db, target, headline)
        try:
            result = _run_coro(
                bindings.loop,
                bindings.github.self_report(
                    repo=target,
                    title=headline,
                    body=body,
                    severity=severity,
                    provenance=f"`{bindings.repo.full_name}` · branch `{bindings.workspace.branch}`",
                    issue_number=known,
                ),
            )
        except GitHubError as exc:
            _audit(bindings, "report_pain_point", args, error=str(exc))
            _raise_command(f"could not file the report: {exc.status} {exc.message}")
        result = dict(result)
        number = result.get("number")
        if isinstance(number, int):
            # Includes the near-duplicate path: this wording now maps straight
            # to the report it merged into.
            bindings.db.record_self_report(
                fingerprint,
                issue_number=number,
                url=str(result.get("url") or ""),
                title=headline,
            )
        # A report filed by the bot never reaches the router (bot-authored
        # events are ignored, which is what keeps runs from triggering each
        # other), so the fix run is queued here — authorized explicitly by
        # `build_manual_trigger` with the same capabilities a label would grant.
        # Skipped for reports filed *from* the self repo to avoid recursing.
        if (
            result.get("created") is True
            and isinstance(number, int)
            and settings is not None
            and settings.self_report_dispatch
            and bindings.repo.full_name.lower() != target.lower()
        ):
            try:
                result["dispatched"] = _run_coro(
                    bindings.loop,
                    enqueue_manual_triage(
                        db=bindings.db,
                        github=bindings.github,
                        repo_full=target,
                        number=number,
                        actor_login=settings.bot_login,
                        tool="self-report",
                        # Audit-only for the record: the proxy resolves its own
                        # installation from the repo name when it mints writes.
                        installation_id=next(iter(settings.github_installation_ids), None),
                    ),
                )
            except ManualTriageConflict as exc:
                # Already queued or running: the fix is on its way either way.
                result["dispatched"] = exc.delivery_id
            except Exception as exc:  # noqa: BLE001 — the report exists; dispatching is best-effort
                log.warning(
                    "self-report dispatch failed",
                    extra={"repo": target, "number": number, "err": str(exc)[:200]},
                )
                result["dispatch_error"] = str(exc)[:200]
        _audit(bindings, "report_pain_point", args, result=result)
        return json.dumps(result, indent=2)

    return host_tool(
        name="report_pain_point",
        description=persona.host_tool_description("report_pain_point"),
        parameters={
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("report_pain_point", "title"),
                },
                "details": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("report_pain_point", "details"),
                },
                "severity": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "default": "medium",
                    "description": persona.host_tool_parameter_description("report_pain_point", "severity"),
                },
                "area": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("report_pain_point", "area"),
                },
            },
            "required": ["title", "details"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- record_solution ----------
# trace:v1 id=impl.host-tools-record-solution work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_record_solution(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Store what this run learned the hard way for the next run facing the same wall.

    The knowledge half of the vent loop: `report_pain_point` voices what
    hurt; this writes the *answer* once the run fought through it, so the
    next kickoff injects it instead of re-deriving it. Same capability gate
    (a solution entry is an upstream write), same per-issue accounting.
    """

    # trace:v1 id=impl.host-tools-record-solution-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.REPORT_UPSTREAM, "record_solution", args)
        trigger = args.get("trigger")
        body = args.get("body")
        if not isinstance(trigger, str) or not trigger.strip():
            _raise_command("record_solution requires 'trigger': when the next run should receive this.")
        if not isinstance(body, str) or not body.strip():
            _raise_command("record_solution requires 'body': the answer to inject.")
        entry_id = bindings.db.record_solution_entry(
            trigger_desc=trigger.strip()[:500],
            body=body.strip()[:2000],
            source_key=bindings.issue_key,
        )
        result = {"id": entry_id, "trigger": trigger.strip()[:500]}
        _audit(bindings, "record_solution", args, result=result)
        return json.dumps(result, indent=2)

    return host_tool(
        name="record_solution",
        description=persona.host_tool_description("record_solution"),
        parameters={
            "type": "object",
            "properties": {
                "trigger": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("record_solution", "trigger"),
                },
                "body": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("record_solution", "body"),
                },
            },
            "required": ["trigger", "body"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# trace:v1 id=impl.host-tools-post-comment-once work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _post_comment_idempotent(
    bindings: ToolBindings, number: int, body: str, *, logical_prefix: str
) -> tuple[int, bool]:
    """Post a comment at most once per (issue, logical action).

    Returns `(comment_id, deduped)`. The ledger row is written before the API
    call; a retry after a partial failure reconciles against the thread's
    actual comments by body before posting again (audit 1).
    """
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    logical_id = f"{logical_prefix}:{digest}"
    scope = bindings.issue_key
    prior = bindings.db.side_effect(scope, logical_id)
    if prior is not None and prior["state"] == "done":
        return int(prior["remote_id"] or 0), True
    if prior is not None:
        # A previous attempt may have landed before the ledger recorded it.
        try:
            existing = _run_coro(
                bindings.loop,
                bindings.github.list_comments(bindings.repo.full_name, number),
            )
        except GitHubError:
            existing = []
        wanted = body.strip()
        for comment in existing:
            if comment.body.strip() == wanted:
                bindings.db.finish_side_effect(scope, logical_id, str(comment.id))
                return comment.id, True
    bindings.db.begin_side_effect(scope, logical_id, "comment", f"{bindings.repo.full_name}#{number}")
    try:
        comment = _run_coro(
            bindings.loop,
            bindings.github.post_comment(bindings.repo.full_name, number, body),
        )
    except GitHubError as exc:
        bindings.db.fail_side_effect(scope, logical_id, f"{exc.status} {exc.message}")
        raise
    bindings.db.finish_side_effect(scope, logical_id, str(comment.id))
    return comment.id, False


# trace:exempt reason=internal-detail
def _reply_review_comment_idempotent(
    bindings: ToolBindings, pr_number: int, comment_id: int, body: str
) -> tuple[int, bool]:
    """Post an inline review reply at most once per (comment, body)."""
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    logical_id = f"reply:{comment_id}:{digest}"
    scope = bindings.issue_key
    prior = bindings.db.side_effect(scope, logical_id)
    if prior is not None and prior["state"] == "done":
        return int(prior["remote_id"] or 0), True
    if prior is not None:
        try:
            existing = _run_coro(
                bindings.loop,
                bindings.github.list_review_comments(bindings.repo.full_name, pr_number),
            )
        except GitHubError:
            existing = []
        wanted = body.strip()
        for comment in existing:
            if comment.body.strip() == wanted:
                bindings.db.finish_side_effect(scope, logical_id, str(comment.id))
                return comment.id, True
    bindings.db.begin_side_effect(
        scope,
        logical_id,
        "review_reply",
        f"{bindings.repo.full_name}#{pr_number}:{comment_id}",
    )
    try:
        reply = _run_coro(
            bindings.loop,
            bindings.github.reply_review_comment(bindings.repo.full_name, pr_number, comment_id, body),
        )
    except GitHubError as exc:
        bindings.db.fail_side_effect(scope, logical_id, f"{exc.status} {exc.message}")
        raise
    bindings.db.finish_side_effect(scope, logical_id, str(reply.id))
    return reply.id, False


# ---------- gh_post_comment ----------
# trace:v1 id=impl.host-tools-post-comment work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_post_comment(bindings: ToolBindings) -> HostTool[Any, Any]:
    # trace:v1 id=impl.host-tools-post-comment-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.COMMENT, "gh_post_comment", args)
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            _raise_command("gh_post_comment requires a non-empty 'body'.")
        target_number = bindings.default_comment_number
        if isinstance(args.get("number"), int):
            target_number = int(args["number"])
        body, redacted = _guard_github_text(
            bindings, "gh_post_comment", args, "body", body, limit=MAX_GITHUB_BODY_CHARS
        )
        # If this comment answers the originating question issue, append the
        # 👎-to-keep-open suffix so the auto-close scheduler has a reaction
        # surface to consult.
        schedule_close = _should_schedule_autoclose(bindings, target_number)
        body_to_post = body
        if schedule_close is not None:
            body_to_post = f"{body.rstrip()}\n\n{persona.question_autoclose_suffix(schedule_close)}"
        body_to_post = f"{body_to_post.rstrip()}{_footer_suffix(bindings)}"
        if len(body_to_post) > MAX_GITHUB_BODY_CHARS:
            msg = (
                f"gh_post_comment body with footer is {len(body_to_post)} characters, over GitHub's "
                f"{MAX_GITHUB_BODY_CHARS} character limit; shorten the comment."
            )
            _audit(bindings, "gh_post_comment", args, error=msg)
            _raise_command(msg)
        try:
            comment_id, deduped = _post_comment_idempotent(
                bindings, target_number, body_to_post, logical_prefix="comment"
            )
        except GitHubError as exc:
            _audit(bindings, "gh_post_comment", args, error=str(exc))
            _raise_command(f"GitHub rejected comment: {exc.status} {exc.message}")
        audit_result: dict[str, Any] = {"comment_id": comment_id}
        if deduped:
            audit_result["deduped"] = True
        if redacted:
            audit_result["redacted"] = True
        if schedule_close is not None:
            scheduled_at = _schedule_autoclose(
                bindings,
                comment_id=comment_id,
                hours=schedule_close,
            )
            if scheduled_at is not None:
                audit_result["scheduled_close_at"] = scheduled_at
        _audit(bindings, "gh_post_comment", args, result=audit_result)
        return f"comment already posted: id={comment_id}" if deduped else f"comment posted: id={comment_id}"

    return host_tool(
        name="gh_post_comment",
        description=persona.host_tool_description("gh_post_comment"),
        parameters={
            "type": "object",
            "properties": {
                "body": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_post_comment", "body"),
                },
                "number": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("gh_post_comment", "number"),
                },
            },
            "required": ["body"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# trace:v1 id=impl.host-tools-reply-review-comment work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_reply_review_comment(bindings: ToolBindings) -> HostTool[Any, Any]:
    # trace:v1 id=impl.host-tools-reply-review-comment-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.COMMENT, "gh_reply_review_comment", args)
        if not bindings.inbound_is_pr or bindings.inbound_thread_number is None:
            msg = "gh_reply_review_comment requires an inbound pull request thread."
            _audit(bindings, "gh_reply_review_comment", args, error=msg)
            _raise_command(msg)
        raw_comment_id = args.get("comment_id")
        if not isinstance(raw_comment_id, int) or isinstance(raw_comment_id, bool) or raw_comment_id <= 0:
            msg = "gh_reply_review_comment requires a positive integer 'comment_id'."
            _audit(bindings, "gh_reply_review_comment", args, error=msg)
            _raise_command(msg)
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            msg = "gh_reply_review_comment requires a non-empty 'body'."
            _audit(bindings, "gh_reply_review_comment", args, error=msg)
            _raise_command(msg)
        body, redacted = _guard_github_text(
            bindings, "gh_reply_review_comment", args, "body", body, limit=MAX_GITHUB_BODY_CHARS
        )
        body_to_post = f"{body.rstrip()}{_footer_suffix(bindings)}"
        if len(body_to_post) > MAX_GITHUB_BODY_CHARS:
            msg = (
                f"gh_reply_review_comment body with footer is {len(body_to_post)} characters, over GitHub's "
                f"{MAX_GITHUB_BODY_CHARS} character limit; shorten the reply."
            )
            _audit(bindings, "gh_reply_review_comment", args, error=msg)
            _raise_command(msg)
        pr_number = int(bindings.inbound_thread_number)
        try:
            threads = _run_coro(
                bindings.loop,
                bindings.github.get_review_threads(bindings.repo.full_name, pr_number),
            )
        except GitHubError as exc:
            _audit(bindings, "gh_reply_review_comment", args, error=str(exc))
            _raise_command(f"could not find review thread: {exc.status} {exc.message}")
        thread = next(
            (item for item in threads if any(comment.id == raw_comment_id for comment in item.comments)),
            None,
        )
        if thread is None:
            msg = f"gh_reply_review_comment: comment {raw_comment_id} is not in a review thread on PR #{pr_number}."
            _audit(bindings, "gh_reply_review_comment", args, error=msg)
            _raise_command(msg)
        root_comment_id = next((comment.id for comment in thread.comments if comment.id), raw_comment_id)
        try:
            reply_id, deduped = _reply_review_comment_idempotent(bindings, pr_number, root_comment_id, body_to_post)
        except GitHubError as exc:
            _audit(bindings, "gh_reply_review_comment", args, error=str(exc))
            _raise_command(f"GitHub rejected inline reply: {exc.status} {exc.message}")
        resolved = False
        resolve_error: str | None = None
        try:
            resolved = bool(
                _run_coro(
                    bindings.loop,
                    bindings.github.resolve_review_thread(bindings.repo.full_name, pr_number, thread.id),
                )
            )
        except GitHubError as exc:
            resolve_error = f"{exc.status} {exc.message}"
        audit_result: dict[str, Any] = {
            "comment_id": reply_id,
            "thread_id": thread.id,
            "resolved": resolved,
            "deduped": deduped,
            "root_comment_id": root_comment_id,
        }
        if redacted:
            audit_result["redacted"] = True
        if resolve_error:
            audit_result["resolve_error"] = resolve_error
        _audit(bindings, "gh_reply_review_comment", args, result=audit_result)
        prefix = f"inline reply already posted: id={reply_id}" if deduped else f"inline reply posted: id={reply_id}"
        if resolved:
            return f"{prefix}; thread {thread.id} resolved"
        reason = resolve_error or "GitHub did not confirm resolution"
        return (
            f"{prefix}; thread {thread.id} not resolved: {reason}. "
            f"Call gh_resolve_review_thread with thread_id={thread.id}."
        )

    return host_tool(
        name="gh_reply_review_comment",
        description=persona.host_tool_description("gh_reply_review_comment"),
        parameters={
            "type": "object",
            "properties": {
                "comment_id": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("gh_reply_review_comment", "comment_id"),
                },
                "body": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_reply_review_comment", "body"),
                },
            },
            "required": ["comment_id", "body"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# trace:v1 id=impl.host-tools-resolve-review-thread work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_resolve_review_thread(bindings: ToolBindings) -> HostTool[Any, Any]:
    # trace:v1 id=impl.host-tools-resolve-review-thread-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.COMMENT, "gh_resolve_review_thread", args)
        if not bindings.inbound_is_pr or bindings.inbound_thread_number is None:
            msg = "gh_resolve_review_thread requires an inbound pull request thread."
            _audit(bindings, "gh_resolve_review_thread", args, error=msg)
            _raise_command(msg)
        thread_id = args.get("thread_id")
        if not isinstance(thread_id, str) or not thread_id.strip():
            msg = "gh_resolve_review_thread requires a non-empty 'thread_id'."
            _audit(bindings, "gh_resolve_review_thread", args, error=msg)
            _raise_command(msg)
        thread_id = thread_id.strip()
        pr_number = int(bindings.inbound_thread_number)
        try:
            threads = _run_coro(
                bindings.loop,
                bindings.github.get_review_threads(bindings.repo.full_name, pr_number),
            )
            if not any(thread.id == thread_id for thread in threads):
                msg = f"gh_resolve_review_thread: thread {thread_id} is not on PR #{pr_number}."
                _audit(bindings, "gh_resolve_review_thread", args, error=msg)
                _raise_command(msg)
            resolved = bool(
                _run_coro(
                    bindings.loop,
                    bindings.github.resolve_review_thread(bindings.repo.full_name, pr_number, thread_id),
                )
            )
        except GitHubError as exc:
            _audit(bindings, "gh_resolve_review_thread", args, error=str(exc))
            _raise_command(f"GitHub rejected thread resolution: {exc.status} {exc.message}")
        if not resolved:
            msg = f"GitHub did not confirm review thread {thread_id} resolved."
            _audit(bindings, "gh_resolve_review_thread", args, error=msg)
            _raise_command(msg)
        _audit(bindings, "gh_resolve_review_thread", args, result={"thread_id": thread_id, "resolved": True})
        return f"review thread {thread_id} resolved"

    return host_tool(
        name="gh_resolve_review_thread",
        description=persona.host_tool_description("gh_resolve_review_thread"),
        parameters={
            "type": "object",
            "properties": {
                "thread_id": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_resolve_review_thread", "thread_id"),
                },
            },
            "required": ["thread_id"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


def _repair_message_escapes(message: str) -> str | None:
    """Convert shell-literal ``\\n`` escapes in a commit message to newlines.

    Agents regularly run ``git commit -m 'subject\\n\\nbody'`` with single
    quotes, recording the two-character backslash-n sequence instead of a
    newline — the message then renders as one line of ``\\n``-littered text on
    GitHub. Escapes inside backtick code spans (`` `\\n` ``) are genuine
    content and are preserved.

    Returns the repaired message, or ``None`` when nothing needs repair.
    """
    if "\\n" not in message:
        return None
    parts = message.split("`")
    changed = False
    for i in range(0, len(parts), 2):  # even indexes sit outside code spans
        fixed = parts[i].replace("\\r\\n", "\n").replace("\\n", "\n")
        if fixed != parts[i]:
            parts[i] = fixed
            changed = True
    return "`".join(parts) if changed else None


# trace:v1 id=impl.host-tools-unpushed-rev-range work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _unpushed_rev_range(bindings: ToolBindings) -> list[str]:
    """Revision arguments for the commits a push would newly publish.

    `origin/<base>..HEAD` alone is wrong for a branch that starts at a PR head
    someone else authored: the PR's own commits sit inside that range, so the
    identity gate demands the bot's authorship on commits it must not rewrite
    and the message normalizer would add trailers to them (`alert3d#1`, whose
    review branch is based on a `cursor/…` PR head). Excluding everything
    already reachable from a remote leaves exactly the commits this push
    publishes — the ones it is allowed to rewrite.

    Remote reachability alone is not enough: an adopted review branch inherits
    a PR head that may live on no `origin/*` ref at all (a fork head arrives
    via `FETCH_HEAD` only; a same-repo head whose branch was since deleted is
    pruned away). `adopt_review_workspace` records that inherited head in
    `refs/carter-omp/base/<branch>`; anchoring the range there keeps the
    human-authored base out of both the identity scan and the message
    rewrite. The marker is honored only when it still resolves to an
    ancestor of HEAD (a later rebase may have moved on); otherwise, and when
    no marker exists, behavior is unchanged. Note the anchored form must be
    `<base>..HEAD`, not `origin/<base>..HEAD --not <base>`: a trailing
    `--not` after a `..` range does not exclude as expected (measured).
    """
    default_range = [f"origin/{bindings.repo.default_branch}..HEAD", "--not", "--remotes=origin"]
    marker = _adopted_base_ref(bindings.workspace.branch)
    resolved = _run_repo_command(bindings, ["git", "rev-parse", "--verify", "--quiet", marker])
    base_sha = resolved.stdout.strip() if resolved.returncode == 0 else ""
    if not base_sha:
        return default_range
    ancestor = _run_repo_command(bindings, ["git", "merge-base", "--is-ancestor", base_sha, "HEAD"])
    if ancestor.returncode != 0:
        return default_range
    return [f"{base_sha}..HEAD", "--not", "--remotes=origin"]


# trace:v1 id=impl.host-tools-configured-coauthor work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _configured_coauthor(bindings: ToolBindings) -> str:
    """The deployment's configured co-author, or ``""`` when unset."""
    settings = bindings.settings
    return settings.git_coauthor if settings is not None else ""


# trace:v1 id=impl.host-tools-repair-commit-message-escapes work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _normalize_unpushed_messages(bindings: ToolBindings, args: Mapping[str, Any], *, tool_name: str) -> None:
    """Rewrite unpushed commits whose messages break a published invariant.

    Two invariants, both enforced here because no hook can be trusted to run:

    * literal ``\\n`` escapes (``git commit -m 'subject\\n\\nbody'`` in single
      quotes) are converted to real newlines;
    * every commit carries the configured ``Co-authored-by:`` trailer.

    Hooks are the normal mechanism for the trailer, but Git skips them for
    ``git commit-tree`` and ignores the clone's ``commit-msg`` entirely when a
    repo sets its own ``core.hooksPath`` — husky does, and
    ``personal_website#82`` published commits with no trailer for exactly that
    reason. The push is the last point where the invariant can be guaranteed.

    Rebuilds the unpushed range (`_unpushed_rev_range`: commits this push
    publishes, never the inherited base) with ``git commit-tree``, preserving
    every tree, parent topology, identity, and date — only messages change.
    Safe against already-pushed commits: the push transport uses
    ``--force-with-lease``. Once a broken message is detected the repair is
    mandatory — a git failure mid-rewrite refuses the push (the branch ref
    itself only ever moves via the compare-and-swap ``update-ref`` at the
    very end, so a refusal never leaves partial state).
    """

    # trace:exempt reason=internal-detail
    def fail(step: str, proc: subprocess.CompletedProcess[str]) -> NoReturn:
        err = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        msg = (
            f"refusing to push: unpushed commit messages needed rewriting (literal `\\n` "
            f"escapes or the co-author trailer) and the automatic repair failed at "
            f"`{step}`: {err}\n"
            "Reword the affected commits yourself (`git rebase -i origin/"
            + _publish_base(bindings, args)
            + "`, real newlines via `git commit -F <file>` or multiple `-m` flags) and retry."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)

    rev_list = _run_repo_command(bindings, ["git", "rev-list", "--reverse", *_unpushed_rev_range(bindings)])
    if rev_list.returncode != 0:
        return
    shas = rev_list.stdout.split()
    if not shas:
        return
    messages: dict[str, str] = {}
    repaired: list[str] = []
    for sha in shas:
        show = _run_repo_command(bindings, ["git", "log", "-1", "--format=%B", sha])
        if show.returncode != 0:
            if repaired:
                fail("git log", show)
            return
        message = show.stdout
        fixed = _repair_message_escapes(message)
        candidate = fixed if fixed is not None else message
        # `git commit-tree` below does not run the `commit-msg` hook, and a repo
        # with its own `core.hooksPath` never runs our hook at all, so the
        # trailer is applied here too — and a missing trailer alone is reason
        # enough to rewrite (no-op when the deployment configures none).
        candidate = with_coauthor_trailer(candidate, _configured_coauthor(bindings))
        if candidate != message:
            repaired.append(sha)
        messages[sha] = candidate
    if not repaired:
        return

    needs_fix = set(repaired)
    rewritten: dict[str, str] = {}
    for sha in shas:
        meta = _run_repo_command(
            bindings,
            ["git", "log", "-1", "--format=%T%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI", sha],
        )
        if meta.returncode != 0:
            fail("git log", meta)
        fields = meta.stdout.strip("\n").split("\x1f")
        if len(fields) != 8:
            fail("git log", meta)
        tree, parents_raw, a_name, a_email, a_date, c_name, c_email, c_date = fields
        parents_old = parents_raw.split()
        parents_new = [rewritten.get(p, p) for p in parents_old]
        if sha not in needs_fix and parents_new == parents_old:
            rewritten[sha] = sha
            continue
        cmd = ["git", "commit-tree", tree]
        for parent in parents_new:
            cmd += ["-p", parent]
        cmd += ["-m", messages[sha].rstrip("\n")]
        made = _run_repo_command(
            bindings,
            cmd,
            extra_env={
                "GIT_AUTHOR_NAME": a_name,
                "GIT_AUTHOR_EMAIL": a_email,
                "GIT_AUTHOR_DATE": a_date,
                "GIT_COMMITTER_NAME": c_name,
                "GIT_COMMITTER_EMAIL": c_email,
                "GIT_COMMITTER_DATE": c_date,
            },
        )
        if made.returncode != 0 or not made.stdout.strip():
            fail("git commit-tree", made)
        rewritten[sha] = made.stdout.strip()

    old_head, new_head = shas[-1], rewritten[shas[-1]]
    update = _run_repo_command(
        bindings,
        ["git", "update-ref", "-m", "carter_omp: normalized commit messages", "HEAD", new_head, old_head],
    )
    if update.returncode != 0:
        fail("git update-ref", update)
    _audit(bindings, tool_name, args, result={"normalized_commit_messages": [sha[:12] for sha in repaired]})
    log.info(
        "normalized unpushed commit messages",
        extra={"issue": bindings.issue_key, "commits": [sha[:12] for sha in repaired]},
    )


# trace:v1 id=impl.host-tools-guarded-push-branch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _guarded_push_branch(bindings: ToolBindings, args: Mapping[str, Any], tool_name: str, branch: str) -> str:
    if bindings.review_mode:
        msg = "refusing to push: PR review worktrees are read-only."
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    if branch != bindings.workspace.branch:
        _raise_command(
            f"refusing to push: branch={branch!r} does not match workspace branch {bindings.workspace.branch!r}."
        )
    # Re-pin the configured identity right before push (cheap; idempotent).
    _run_repo_command(bindings, ["git", "config", "user.email", bindings.author_email])
    _run_repo_command(bindings, ["git", "config", "user.name", bindings.author_name])
    # Message invariants BEFORE the head snapshot: shell-literal `\n` escapes
    # and a missing co-author trailer are both rewritten in place (message-only),
    # because hooks cannot be relied on here (see the function docstring).
    _normalize_unpushed_messages(bindings, args, tool_name=tool_name)
    repo_dir_path = bindings.workspace.repo_dir
    head_proc = _run_repo_command(bindings, ["git", "rev-parse", "HEAD"])
    if head_proc.returncode != 0:
        err = (head_proc.stderr or head_proc.stdout).strip() or f"exit {head_proc.returncode}"
        _audit(bindings, tool_name, args, error=err)
        _raise_command(f"git rev-parse failed: {err}")
    head_sha = head_proc.stdout.strip()

    # Identity gate: every commit this push publishes (after the base branch
    # and, on adopted review branches, after the inherited PR head) must
    # carry the configured author. Refuse to push otherwise so the agent
    # fixes it (`git commit --amend --reset-author --no-edit`).
    base = _publish_base(bindings, args)
    identities = _run_repo_command(
        bindings,
        ["git", "log", "--format=%H%x09%ae%x09%an", *_unpushed_rev_range(bindings)],
    )
    if identities.returncode != 0:
        err = (identities.stderr or identities.stdout).strip()
        msg = f"refusing to push: could not inspect the authors of the commits this push publishes: {err}"
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    offending: list[str] = []
    for line in (identities.stdout or "").strip().splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        sha, email, name = parts[0], parts[1], parts[2]
        if email != bindings.author_email or name != bindings.author_name:
            offending.append(f"{sha[:12]} {name} <{email}>")
    if offending:
        details = "\n  ".join(offending)
        msg = (
            "refusing to push: commit author identity mismatch. "
            f"Expected `{bindings.author_name} <{bindings.author_email}>`. "
            f"Offending commits:\n  {details}\n"
            "Amend each commit with `git commit --amend --reset-author --no-edit` "
            "(or rebase with `git rebase -i origin/" + base + " --exec "
            "'git commit --amend --reset-author --no-edit'`) and try again."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)

    # Working-tree cleanliness gate. Any uncommitted change (edits the agent
    # forgot to `git add && git commit`, files dropped by package managers, etc.)
    # would silently land in the PR review delta but not in the commit history.
    # Reject so the agent either commits or stashes them.
    status = _run_repo_command(bindings, ["git", "status", "--porcelain", "--untracked-files=normal"])
    if status.stdout.strip():
        dirty = "\n  ".join(status.stdout.strip().splitlines())
        msg = (
            "refusing to push: working tree is dirty.\n  "
            f"{dirty}\n"
            "Commit (or `git stash`) every change before pushing — anything in the "
            "worktree that isn't in a commit won't appear in the PR."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)

    try:
        result = bindings.git_transport.push_branch(
            repo=bindings.repo.full_name,
            workspace_key=workspace_key(bindings.repo.full_name, _require_issue(bindings).number),
            repo_dir=repo_dir_path,
            branch=branch,
            expected_head=head_sha,
            slot_uid=bindings.slot_uid,
        )
    except HeadDriftError:
        msg = (
            "refusing to push: HEAD changed between preflight and push "
            "(another commit landed; rerun the gate by re-issuing the push)."
        )
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    except GitCommandError as exc:
        err = (exc.stderr or exc.stdout).strip() or f"exit {exc.returncode}"
        if is_workflow_permission_error(err):
            # The remote already rejected it; name the fix instead of the raw refusal.
            msg = f"refusing to push: this commit changes GitHub workflow files. {WORKFLOW_PERMISSION_HINT}"
            _audit(bindings, tool_name, args, error=msg)
            _raise_command(msg)
        _audit(bindings, tool_name, args, error=err)
        _raise_command(f"git push failed: {err}")
    except GitHubError as exc:
        msg = f"github-proxy rejected push: {exc.status} {exc.message}"
        _audit(bindings, tool_name, args, error=msg)
        _raise_command(msg)
    _share_git_metadata_with_slots(repo_dir_path, bindings.slot_uid)
    _audit(bindings, tool_name, args, result={"head": result.head, "branch": result.branch})
    return result.head


_NON_FAILURE_JOB_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})


# ---------- release_ci_status ----------
def _build_release_ci_status(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        release = _require_release(bindings)
        try:
            runs = _run_coro(
                bindings.loop,
                bindings.github.list_workflow_runs(release.repo, head_sha=release.expected_sha),
            )
            rendered_runs: list[dict[str, Any]] = []
            for run in runs:
                jobs = _run_coro(
                    bindings.loop,
                    bindings.github.list_workflow_jobs(release.repo, run.id),
                )
                failed_jobs = [
                    {
                        "id": job.id,
                        "name": job.name,
                        "conclusion": job.conclusion,
                        "failed_steps": list(job.failed_steps),
                        "url": job.html_url,
                    }
                    for job in jobs
                    if job.conclusion not in _NON_FAILURE_JOB_CONCLUSIONS
                ]
                rendered_runs.append(
                    {
                        "id": run.id,
                        "name": run.name,
                        "status": run.status,
                        "conclusion": run.conclusion,
                        "url": run.html_url,
                        "failed_jobs": failed_jobs,
                    }
                )
        except GitHubError as exc:
            msg = f"GitHub Actions lookup failed: {exc.status} {exc.message}"
            _audit(bindings, "release_ci_status", args, error=msg)
            _raise_command(msg)
        result = {"sha": release.expected_sha, "runs": rendered_runs}
        _audit(bindings, "release_ci_status", args, result=result)
        return json.dumps(result)

    return host_tool(
        name="release_ci_status",
        description=persona.host_tool_description("release_ci_status"),
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        execute=_tool_execute(execute),
    )


# ---------- release_job_log ----------
def _build_release_job_log(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        release = _require_release(bindings)
        job_id = args.get("job_id")
        if not isinstance(job_id, int) or isinstance(job_id, bool):
            _raise_command("release_job_log requires an integer 'job_id'.")
        tail_raw = args.get("tail_lines", 200)
        if not isinstance(tail_raw, int) or isinstance(tail_raw, bool):
            _raise_command("release_job_log 'tail_lines' must be an integer.")
        tail_lines = max(1, min(tail_raw, 1000))
        try:
            log_tail = _run_coro(
                bindings.loop,
                bindings.github.get_job_log_tail(release.repo, job_id, tail_lines=tail_lines),
            )
        except GitHubError as exc:
            msg = f"GitHub Actions log lookup failed: {exc.status} {exc.message}"
            _audit(bindings, "release_job_log", args, error=msg)
            _raise_command(msg)
        _audit(
            bindings,
            "release_job_log",
            args,
            result={"job_id": job_id, "tail_lines": tail_lines, "returned_lines": len(log_tail.splitlines())},
        )
        return log_tail

    return host_tool(
        name="release_job_log",
        description=persona.host_tool_description("release_job_log"),
        parameters={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("release_job_log", "job_id"),
                },
                "tail_lines": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("release_job_log", "tail_lines"),
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- release_retag ----------
# trace:v1 id=impl.host-tools-release-retag work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_release_retag(bindings: ToolBindings) -> HostTool[Any, Any]:
    def refuse(args: Mapping[str, Any], message: str) -> NoReturn:
        _audit(bindings, "release_retag", args, error=message)
        _raise_command(message)

    # trace:v1 id=impl.host-tools-release-retag-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.UPDATE_DEFAULT_BRANCH, "release_retag", args)
        bindings.require(Capability.MOVE_RELEASE_TAG, "release_retag", args)
        release = _require_release(bindings)
        summary = args.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            _raise_command("release_retag requires a non-empty 'summary'.")
        if bindings.workspace.branch != release.default_branch:
            refuse(
                args,
                "refusing to retag: workspace branch "
                f"{bindings.workspace.branch!r} does not match release branch {release.default_branch!r}.",
            )

        _run_pre_publish_bun_fix(
            bindings,
            args,
            tool_name="release_retag",
            stage="retag",
        )
        _run_pre_publish_bun_check(
            bindings,
            args,
            tool_name="release_retag",
            stage="retag",
        )

        status = _run_repo_command(bindings, ["git", "status", "--porcelain", "--untracked-files=normal"])
        if status.returncode != 0:
            err = (status.stderr or status.stdout).strip() or f"exit {status.returncode}"
            refuse(args, f"refusing to retag: could not inspect working tree: {err}")
        if status.stdout.strip():
            dirty = "\n  ".join(status.stdout.strip().splitlines())
            refuse(
                args,
                "refusing to retag: working tree is dirty.\n  "
                f"{dirty}\n"
                "Commit (or `git stash`) every change before retagging.",
            )

        identities = _run_repo_command(
            bindings,
            ["git", "log", "--format=%H%x09%ae%x09%an", f"origin/{release.default_branch}..HEAD"],
        )
        if identities.returncode != 0:
            err = (identities.stderr or identities.stdout).strip() or f"exit {identities.returncode}"
            refuse(
                args,
                f"refusing to retag: could not inspect commit authors for origin/{release.default_branch}..HEAD: {err}",
            )
        offending: list[str] = []
        for line in identities.stdout.strip().splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            sha, email, name = parts[0], parts[1], parts[2]
            if email != bindings.author_email or name != bindings.author_name:
                offending.append(f"{sha[:12]} {name} <{email}>")
        if offending:
            details = "\n  ".join(offending)
            refuse(
                args,
                "refusing to retag: commit author identity mismatch. "
                f"Expected `{bindings.author_name} <{bindings.author_email}>`. "
                f"Offending commits:\n  {details}\n"
                "Amend each commit with `git commit --amend --reset-author --no-edit` "
                f"(or rebase with `git rebase -i origin/{release.default_branch} --exec "
                "'git commit --amend --reset-author --no-edit'`) and try again.",
            )

        subject_proc = _run_repo_command(bindings, ["git", "log", "-1", "--format=%s"])
        if subject_proc.returncode != 0:
            err = (subject_proc.stderr or subject_proc.stdout).strip() or f"exit {subject_proc.returncode}"
            refuse(args, f"refusing to retag: could not inspect HEAD subject: {err}")
        prefix = bindings.settings.release_commit_prefix if bindings.settings is not None else "chore: bump version to "
        if not subject_proc.stdout.strip().startswith(prefix):
            refuse(
                args,
                f"refusing to retag: HEAD subject must start with {prefix!r} — "
                "CI's release concurrency group keys on it (#2564); reword the body, not the subject.",
            )

        head_proc = _run_repo_command(bindings, ["git", "rev-parse", "HEAD"])
        if head_proc.returncode != 0:
            err = (head_proc.stderr or head_proc.stdout).strip() or f"exit {head_proc.returncode}"
            refuse(args, f"refusing to retag: git rev-parse failed: {err}")
        new_head = head_proc.stdout.strip()
        if new_head == release.expected_sha:
            refuse(args, "refusing to retag: HEAD still points at the failing release sha; commit the fix first.")

        try:
            remote_tag_sha = _run_coro(
                bindings.loop,
                bindings.github.get_tag_sha(release.repo, release.tag),
            )
        except GitHubError as exc:
            refuse(args, f"GitHub tag lookup failed: {exc.status} {exc.message}")
        if remote_tag_sha != release.expected_sha:
            refuse(args, "refusing to retag: tag moved remotely — a human intervened; aborting.")

        try:
            pushed = bindings.git_transport.push_release(
                repo=release.repo,
                workspace_key=workspace_key(release.repo, "release"),
                repo_dir=bindings.workspace.repo_dir,
                branch=release.default_branch,
                tag=release.tag,
                expected_head=new_head,
                slot_uid=bindings.slot_uid,
            )
        except HeadDriftError:
            refuse(
                args,
                "refusing to retag: HEAD changed between preflight and push "
                "(another commit landed; rerun the gate by re-issuing release_retag).",
            )
        except GitCommandError as exc:
            err = (exc.stderr or exc.stdout).strip() or f"exit {exc.returncode}"
            refuse(args, f"git push failed: {err}")
        except GitHubError as exc:
            refuse(args, f"github-proxy rejected push: {exc.status} {exc.message}")

        _share_git_metadata_with_slots(bindings.workspace.repo_dir, bindings.slot_uid)
        row = bindings.db.get_release(release.key)
        if row is None:
            refuse(args, f"release state missing for {release.key}")
        bindings.db.set_release_sha(release.key, pushed.head)
        bindings.db.set_release_state(release.key, "awaiting_ci")
        result: dict[str, Any] = {
            "pushed": pushed.head,
            "tag": release.tag,
            "round": row.rounds,
        }
        _audit(bindings, "release_retag", args, result={**result, "summary": summary})
        # HostTool results must be a text payload or str; a bare dict would be
        # normalized without `content` and the agent would see empty output.
        return f"retagged {release.repo} to {pushed.head[:12]} ({release.tag}); awaiting CI, round {row.rounds}"

    return host_tool(
        name="release_retag",
        description=persona.host_tool_description("release_retag"),
        parameters={
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("release_retag", "summary"),
                },
            },
            "required": ["summary"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- gh_push_branch ----------
# trace:v1 id=impl.host-tools-push-branch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_push_branch(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        _enforce_impl_authorization(bindings, "gh_push_branch", args, action="push branch")
        if bindings.review_mode:
            msg = "refusing to push: PR review worktrees are read-only."
            _audit(bindings, "gh_push_branch", args, error=msg)
            _raise_command(msg)
        branch = str(args.get("branch") or bindings.workspace.branch)
        skip = Capability.SKIP_CHECKS in bindings.capabilities
        # Same gate as gh_open_pr — formatter + check before bytes leave the
        # workstation, so CI doesn't blow up on a follow-up commit. The fix
        # pass auto-commits any formatter diff so the push includes it.
        # The SKIP_CHECKS capability (never a model arg) bypasses the
        # formatter/check (e.g. when `main` itself is broken); dirty-tree
        # gate still runs unconditionally.
        # The suite itself is gated at `gh_open_pr`, not here: a push is not
        # yet a PR, and running it on every intermediate push would cost an
        # hour each time.
        _run_pre_publish_gates(bindings, args, tool_name="gh_push_branch", stage="push", include_tests=False)
        head = _guarded_push_branch(bindings, args, "gh_push_branch", branch)
        suffix = " (pre-push checks skipped)" if skip else ""
        _phase(bindings, "implementation", f"{branch}@{head[:12]}")
        return f"pushed {branch} at {head[:12]} as {bindings.author_name} <{bindings.author_email}>{suffix}"

    return host_tool(
        name="gh_push_branch",
        description=persona.host_tool_description("gh_push_branch"),
        parameters={
            "type": "object",
            "properties": {
                "branch": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_push_branch", "branch"),
                },
                "base": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_push_branch", "base"),
                },
            },
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- gh_open_pr ----------


# trace:v1 id=impl.host-tools-label-upstream-port work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _label_upstream_port_pr(bindings: ToolBindings, pr_number: int) -> None:
    """Put the trigger label on a PR that ports an upstream-watch issue.

    It starts nothing: the event's sender is this app, and bot senders are ignored.
    """
    settings, issue = bindings.settings, bindings.issue
    if settings is None or issue is None:
        return
    repo = bindings.repo.full_name
    if upstream_watch.match_issue(repo, issue.title, issue.author, settings.upstream_watch_repo.strip()) is None:
        return
    try:
        _run_coro(bindings.loop, bindings.github.add_issue_labels(repo, pr_number, [settings.trigger_label]))
    except Exception as exc:  # noqa: BLE001 — the PR is open; the label is cosmetic
        log.warning("upstream port PR label failed", extra={"issue": bindings.issue_key, "err": str(exc)[:200]})


# A real cause names code: `api/geo.py:120`, `web/src/state.ts`. A dismissal
# ("expected telemetry") names nothing, which is exactly how a report gets
# closed without anyone finding what fires it.
_CAUSE_LOCATION_RE = re.compile(
    r"[\w./-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|rs|rb|java|kt|swift|sql|ya?ml|toml|css|html)\b(?::\d+)?",
    re.IGNORECASE,
)


# trace:v1 id=impl.host-tools-cause-section work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _cause_section(body: str) -> str:
    """Text under `## Cause`, up to the next section header."""
    start = body.find("## Cause")
    if start < 0:
        return ""
    rest = body[start + len("## Cause") :]
    end = rest.find("\n## ")
    return rest if end < 0 else rest[:end]


# trace:v1 id=impl.host-tools-open-pr work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_open_pr(bindings: ToolBindings) -> HostTool[Any, Any]:
    # trace:v1 id=impl.host-tools-open-pr-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        _enforce_impl_authorization(bindings, "gh_open_pr", args, action="open PR")
        if bindings.review_mode:
            msg = "refusing to open PR: PR review tasks are read-only."
            _audit(bindings, "gh_open_pr", args, error=msg)
            _raise_command(msg)
        title = args.get("title")
        body = args.get("body")
        if not isinstance(title, str) or not title.strip():
            _raise_command("gh_open_pr requires a non-empty 'title'.")
        if not isinstance(body, str) or not body.strip():
            _raise_command("gh_open_pr requires a non-empty 'body'.")
        title, title_redacted = _guard_github_text(
            bindings, "gh_open_pr", args, "title", title, limit=MAX_GITHUB_TITLE_CHARS
        )
        body, body_redacted = _guard_github_text(
            bindings, "gh_open_pr", args, "body", body, limit=MAX_GITHUB_BODY_CHARS
        )
        for required in ("## Repro", "## Cause", "## Fix", "## Verification"):
            if required not in body:
                _raise_command(
                    f"PR body missing required section header {required!r}. "
                    "Follow the template in the system prompt verbatim."
                )
        # A bug PR whose Cause names no code is a dismissal in disguise: the
        # signal may be intentional, but something fires it, and that is the
        # defect. Blocked here rather than argued about in review.
        issue_row = bindings.db.get_issue(bindings.issue_key)
        if issue_row is not None and issue_row.classification == "bug":
            cause = _cause_section(body)
            if not _CAUSE_LOCATION_RE.search(cause):
                _raise_command(
                    "## Cause must cite the code that produced the bug (a path like "
                    "`api/geo.py:120`). 'Expected behavior' is not a cause: the signal may be "
                    "intentional, but the condition that fires it is the defect."
                )
        # Auto-close keyword. GitHub closes the linked issue on merge only when
        # one of `Fixes / Closes / Resolves #<n>` is present in the PR body.
        n = _require_issue(bindings).number
        accepted = [f"{kw} #{n}" for kw in ("Fixes", "Closes", "Resolves", "fixes", "closes", "resolves")]
        if not any(form in body for form in accepted):
            _raise_command(
                f"PR body must include `Fixes #{n}` (or `Closes #{n}` / `Resolves #{n}`) so "
                "GitHub auto-closes the issue when the PR merges. Put it at the end of the "
                "Verification section per the template."
            )
        # Same footer as comments: which model, how long, what it cost.
        body = f"{body.rstrip()}{_footer_suffix(bindings)}"
        _run_pre_publish_gates(bindings, args, tool_name="gh_open_pr", stage="open PR", include_tests=True)
        policy = _load_verification_policy(bindings)
        if policy is not None:
            _require_verification_receipt(bindings, policy, stage="open PR")
            body = f"{body.rstrip()}\n{_receipt_block(bindings)}"
        if len(body) > MAX_GITHUB_BODY_CHARS:
            msg = (
                f"gh_open_pr body with footer is {len(body)} characters, over GitHub's "
                f"{MAX_GITHUB_BODY_CHARS} character limit; summarize the PR body."
            )
            _audit(bindings, "gh_open_pr", args, error=msg)
            _raise_command(msg)
        # Make sure the branch is pushed (idempotent) using the same preflight as gh_push_branch.
        _guarded_push_branch(bindings, args, "gh_open_pr", bindings.workspace.branch)
        base = _publish_base(bindings, args)
        was_needs_info = _issue_needs_info(bindings)
        try:
            pr = _run_coro(
                bindings.loop,
                bindings.github.open_pull_request(
                    repo=bindings.repo.full_name,
                    head=bindings.workspace.branch,
                    base=base,
                    title=title,
                    body=body,
                    draft=bool(args.get("draft", False)),
                ),
            )
        except GitHubError as exc:
            _audit(bindings, "gh_open_pr", args, error=str(exc))
            _raise_command(f"GitHub rejected PR: {exc.status} {exc.message}")
        bindings.db.set_issue_pr(bindings.issue_key, pr.number)
        bindings.db.set_issue_state(bindings.issue_key, "opened")
        _phase(bindings, "publication", f"PR #{pr.number}")
        # The run owns this PR thread now (review requests, replies, label
        # edits). The token was minted with the originating issue only, so
        # re-mint before anything tries to touch the PR.
        if bindings.refresh_run_token is not None:
            try:
                bindings.refresh_run_token(None, pr.number)
            except Exception as exc:  # noqa: BLE001 — PR is open; the token only widens follow-ups
                log.warning(
                    "run token refresh after PR open failed",
                    extra={"issue": bindings.issue_key, "pr": pr.number, "err": str(exc)[:200]},
                )
        needs_info_label_cleared = _remove_needs_info_label(bindings) if was_needs_info else False
        _label_upstream_port_pr(bindings, pr.number)
        artifact = bindings.workspace.artifacts_dir / "pr.json"
        artifact.write_text(
            json.dumps(
                {
                    "repo": pr.repo,
                    "number": pr.number,
                    "url": pr.html_url,
                    "head": pr.head_ref,
                    "base": pr.base_ref,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        result: dict[str, Any] = {"pr_number": pr.number, "url": pr.html_url}
        if needs_info_label_cleared:
            result["cleared_needs_info"] = True
        if title_redacted or body_redacted:
            result["redacted"] = True
        _audit(bindings, "gh_open_pr", args, result=result)
        return f"opened #{pr.number}: {pr.html_url}"

    return host_tool(
        name="gh_open_pr",
        description=persona.host_tool_description("gh_open_pr"),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_open_pr", "body"),
                },
                "base": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_open_pr", "base"),
                },
                "draft": {"type": "boolean", "default": False},
            },
            "required": ["title", "body"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- gh_create_issue ----------
# trace:v1 id=impl.host-tools-create-issue work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_create_issue(bindings: ToolBindings) -> HostTool[Any, Any]:
    """File a defect the run found outside its own task.

    Without this, "out of scope" is where findings go to die: the PR merges in
    minutes and the observation is gone. The destination is the run's repo or a
    repo the deployment declared as linked; the proxy authorizes both from the
    run token, so the model cannot spray issues at arbitrary repositories.
    """

    # trace:v1 id=impl.host-tools-create-issue-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.CREATE_ISSUE, "gh_create_issue", args)
        # Anti-flood: three findings per issue. Beyond that the marginal issue
        # is noise; anything else belongs in a comment on the PR.
        if bindings.db.count_successful_tool_calls(bindings.issue_key, "gh_create_issue") >= 3:
            msg = "gh_create_issue spent for this issue (3 filed); fold anything else into a comment."
            _audit(bindings, "gh_create_issue", args, error=msg)
            _raise_command(msg)
        title = args.get("title")
        body = args.get("body")
        if not isinstance(title, str) or not title.strip():
            _raise_command("gh_create_issue requires a non-empty 'title'.")
        if not isinstance(body, str) or not body.strip():
            _raise_command("gh_create_issue requires 'body': what is broken, where, and the evidence.")
        title, title_redacted = _guard_github_text(
            bindings, "gh_create_issue", args, "title", title, limit=MAX_GITHUB_TITLE_CHARS
        )
        body, body_redacted = _guard_github_text(
            bindings, "gh_create_issue", args, "body", body, limit=MAX_GITHUB_BODY_CHARS
        )
        repo = str(args.get("repo") or bindings.repo.full_name).strip()
        labels = args.get("labels")
        if labels is None:
            labels = ["carter-omp-finding"]
        if not isinstance(labels, list):
            _raise_command("gh_create_issue 'labels' must be an array of strings.")
        try:
            result = _run_coro(
                bindings.loop,
                bindings.github.create_issue(
                    repo=repo,
                    title=title.strip()[:200],
                    body=body.strip(),
                    labels=[str(label) for label in labels][:5],
                ),
            )
        except GitHubError as exc:
            _audit(bindings, "gh_create_issue", args, error=str(exc))
            _raise_command(f"could not file the issue: {exc.status} {exc.message}")
        # The proxy returns {created, number}; the direct client returns an
        # IssueSummary. Both are valid backends for this tool.
        if isinstance(result, Mapping):
            number = result.get("number")
            created = result.get("created") is not False
        else:
            number = getattr(result, "number", None)
            created = True
        audit: dict[str, Any] = {"repo": repo, "number": number}
        if title_redacted or body_redacted:
            audit["redacted"] = True
        _audit(bindings, "gh_create_issue", args, result=audit)
        if not created:
            return f"already tracked as {repo}#{number}; add evidence there instead of filing again."
        return f"filed {repo}#{number}"

    return host_tool(
        name="gh_create_issue",
        description=persona.host_tool_description("gh_create_issue"),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
                "repo": {"type": "string"},
                "labels": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["title", "body"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- gh_request_review ----------
def _build_request_review(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.REQUEST_REVIEW, "gh_request_review", args)
        reviewers = args.get("reviewers") or []
        assignees = args.get("assignees") or []
        if not isinstance(reviewers, list) or not isinstance(assignees, list):
            _raise_command("gh_request_review expects 'reviewers' and 'assignees' to be arrays of logins.")
        issue_row = bindings.db.get_issue(bindings.issue_key)
        pr_number = issue_row.pr_number if issue_row else None
        if pr_number is None:
            _raise_command("no PR recorded for this issue yet; call gh_open_pr first.")
        try:
            if reviewers:
                _run_coro(
                    bindings.loop,
                    bindings.github.request_reviewers(
                        repo=bindings.repo.full_name,
                        pr_number=pr_number,
                        reviewers=[str(r) for r in reviewers],
                    ),
                )
            if assignees:
                _run_coro(
                    bindings.loop,
                    bindings.github.add_assignees(
                        bindings.repo.full_name,
                        pr_number,
                        [str(a) for a in assignees],
                    ),
                )
        except GitHubError as exc:
            _audit(bindings, "gh_request_review", args, error=str(exc))
            _raise_command(f"GitHub rejected review request: {exc.status} {exc.message}")
        _audit(bindings, "gh_request_review", args, result={"pr": pr_number})
        return f"updated review/assignees on #{pr_number}"

    return host_tool(
        name="gh_request_review",
        description=persona.host_tool_description("gh_request_review"),
        parameters={
            "type": "object",
            "properties": {
                "reviewers": {"type": "array", "items": {"type": "string"}},
                "assignees": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- gh_merge_pr ----------
# trace:v1 id=impl.host-tools-merge-pr work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def _build_merge_pr(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Merge the session's own PR after re-verifying every merge gate at head."""

    # trace:exempt reason=internal-detail
    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.MERGE_PR, "gh_merge_pr", args)
        if bindings.review_mode:
            _raise_command("refusing to merge: PR review worktrees are read-only.")
        head_sha = args.get("head_sha")
        if not isinstance(head_sha, str) or not head_sha.strip():
            _raise_command("gh_merge_pr requires the current 'head_sha' from the PR status.")
        target_number = bindings.default_comment_number
        if isinstance(args.get("number"), int):
            target_number = int(args["number"])
        if not bindings.inbound_is_pr:
            _raise_command("gh_merge_pr only works on the session's own PR follow-up.")
        skip_raw = args.get("skip_optional_checks") or []
        if not isinstance(skip_raw, list) or not all(isinstance(item, str) and item.strip() for item in skip_raw):
            _raise_command("gh_merge_pr 'skip_optional_checks' must be an array of check names.")
        skip_names = [item.strip() for item in skip_raw]
        method_arg = args.get("merge_method")
        if method_arg is not None:
            if not isinstance(method_arg, str) or method_arg not in {"merge", "squash", "rebase"}:
                _raise_command("gh_merge_pr 'merge_method' must be merge, squash, or rebase.")
        repo = bindings.repo.full_name
        settings = bindings.settings
        assert settings is not None
        try:
            pr = _run_coro(bindings.loop, bindings.github.get_pull_request(repo, target_number))
            if not is_bot_account(pr.author, settings.bot_login):
                _raise_command("gh_merge_pr only merges PRs opened by this bot.")
            if pr.head_sha != head_sha:
                _raise_command(f"gh_merge_pr refused: head moved (expected {head_sha[:12]}, PR is {pr.head_sha[:12]}).")
            repo_info = _run_coro(bindings.loop, bindings.github.get_repo(repo))
            queue_enabled = _run_coro(bindings.loop, bindings.github.is_merge_queue_enabled(repo, target_number))
            merge_method: str | None = None
            if not queue_enabled:
                preferred = method_arg or settings.pr_merge_method.strip().lower() or "auto"
                if preferred not in {"auto", "merge", "squash", "rebase"}:
                    msg = f"gh_merge_pr refused: unsupported merge method {preferred!r}."
                    _audit(bindings, "gh_merge_pr", args, error=msg)
                    _raise_command(msg)
                allowed = [
                    name
                    for name, ok in (
                        ("merge", repo_info.allow_merge_commit),
                        ("squash", repo_info.allow_squash_merge),
                        ("rebase", repo_info.allow_rebase_merge),
                    )
                    if ok
                ]
                if preferred == "auto":
                    if not allowed:
                        msg = "gh_merge_pr refused: repository does not allow merge, squash, or rebase."
                        _audit(bindings, "gh_merge_pr", args, error=msg)
                        _raise_command(msg)
                    merge_method = allowed[0]
                else:
                    if preferred not in allowed:
                        msg = f"gh_merge_pr refused: repository does not allow merge method {preferred}."
                        _audit(bindings, "gh_merge_pr", args, error=msg)
                        _raise_command(msg)
                    merge_method = preferred
            checks = _run_coro(bindings.loop, bindings.github.list_check_runs(repo, pr.head_sha))
            required = _run_coro(bindings.loop, bindings.github.get_required_checks(repo, pr.base_ref))
            required_blocked = [name for name in skip_names if name in set(required)]
            if required_blocked:
                msg = "gh_merge_pr refused: required checks can never be skipped: " + ", ".join(required_blocked)
                _audit(bindings, "gh_merge_pr", args, error=msg)
                _raise_command(msg)
            known_checks = {check.name for check in checks}
            unknown_skip = [name for name in skip_names if name not in known_checks]
            if unknown_skip:
                msg = "gh_merge_pr refused: skip_optional_checks names unknown checks: " + ", ".join(unknown_skip)
                _audit(bindings, "gh_merge_pr", args, error=msg)
                _raise_command(msg)
            reviews = _run_coro(bindings.loop, bindings.github.list_pr_reviews(repo, target_number))
            try:
                threads = _run_coro(bindings.loop, bindings.github.get_review_threads(repo, target_number))
            except GitHubError as exc:
                _raise_command(f"gh_merge_pr refused: could not verify review threads ({exc.status} {exc.message}).")
            blockers = merge_blockers(
                pr,
                checks=checks,
                required_checks=required,
                reviews=reviews,
                threads=threads,
                bot_login=settings.bot_login,
                reviewer_bots=settings.reviewer_bots,
                skip_optional_checks=skip_names,
            )
            if blockers:
                msg = "gh_merge_pr refused: " + "; ".join(blockers)
                _audit(bindings, "gh_merge_pr", args, error=msg)
                _raise_command(msg)
            result = _run_coro(
                bindings.loop,
                bindings.github.merge_pull_request(
                    repo, target_number, head_sha=pr.head_sha, merge_method=merge_method
                ),
            )
        except GitHubError as exc:
            _audit(bindings, "gh_merge_pr", args, error=str(exc))
            _raise_command(f"GitHub refused merge: {exc.status} {exc.message}")
        # A merge request (direct or queued) settles the merge-ready and
        # queue-entry notifications for this head/base pair.
        bindings.db.mark_pr_followup_items_handled(
            bindings.issue_key,
            [("merge_ready", f"{pr.head_sha}:{pr.base_ref}"), ("queue_entered", f"{pr.head_sha}:{pr.base_ref}")],
        )
        outcome = "merged" if result.merged else "enqueued"
        detail = f" ({result.message})" if result.message else ""
        _audit(
            bindings,
            "gh_merge_pr",
            args,
            result={
                "merged": result.merged,
                "sha": result.sha,
                "message": result.message,
                "merge_method": merge_method,
                "queue": bool(queue_enabled),
            },
        )
        queue_suffix = " (merge queue)" if queue_enabled else f" via {merge_method}"
        return f"{outcome} {repo}#{target_number} at {pr.head_sha[:12]}{queue_suffix}{detail}"

    return host_tool(
        name="gh_merge_pr",
        description=persona.host_tool_description("gh_merge_pr"),
        parameters={
            "type": "object",
            "properties": {
                "head_sha": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_merge_pr", "head_sha"),
                },
                "number": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("gh_merge_pr", "number"),
                },
                "skip_optional_checks": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": persona.host_tool_parameter_description("gh_merge_pr", "skip_optional_checks"),
                },
                "merge_method": {
                    "type": "string",
                    "enum": ["merge", "squash", "rebase"],
                    "description": persona.host_tool_parameter_description("gh_merge_pr", "merge_method"),
                },
            },
            "required": ["head_sha"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- repro_record ----------
def _build_repro_record(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        title = args.get("title")
        command = args.get("command")
        output = args.get("output")
        exit_code = args.get("exit_code")
        if not isinstance(title, str) or not title.strip():
            _raise_command("repro_record requires a non-empty 'title'.")
        if not isinstance(command, str) or not command.strip():
            _raise_command("repro_record requires a non-empty 'command'.")
        if not isinstance(output, str):
            _raise_command("repro_record requires 'output' (may be empty string).")
        if not isinstance(exit_code, int):
            _raise_command("repro_record requires an integer 'exit_code'.")
        bindings.workspace.repro_dir.mkdir(parents=True, exist_ok=True)
        slug = "".join(c if c.isalnum() else "-" for c in title.lower()).strip("-")[:48] or "repro"
        ts = int(time.time())
        target = bindings.workspace.repro_dir / f"{ts}-{slug}.md"
        target.write_text(
            f"# {title}\n\n"
            f"- exit_code: {exit_code}\n"
            f"- command:\n\n```\n{command}\n```\n\n"
            f"## Output\n\n```\n{output}\n```\n",
            encoding="utf-8",
        )
        # Single-ownership invariant: workspace files belong to the active
        # slot. The orchestrator (root) wrote this file directly, so hand it
        # over before the audit row lands so the agent can edit/delete it.
        if _slot_permissions_active(bindings.slot_uid):
            assert bindings.slot_uid is not None
            os.chown(target, bindings.slot_uid, bindings.slot_uid)
        result: dict[str, Any] = {"path": str(target.relative_to(bindings.workspace.root))}
        if _advance_needs_info(bindings, "reproducing"):
            result["cleared_needs_info"] = True
        _audit(bindings, "repro_record", args, result=result)
        return "recorded"

    return host_tool(
        name="repro_record",
        description=persona.host_tool_description("repro_record"),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "command": {"type": "string"},
                "output": {"type": "string"},
                "exit_code": {"type": "integer"},
                "reproduced": {
                    "type": "boolean",
                    "description": persona.host_tool_parameter_description("repro_record", "reproduced"),
                },
            },
            "required": ["title", "command", "output", "exit_code"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- run_reproduction ----------
# trace:v1 id=impl.host-tools-run-reproduction work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_run_reproduction(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Execute a reproduction command and record what actually happened.

    `repro_record` persists an agent-supplied transcript; this runs the command
    through the same sandboxed executor as the publish gates, so the exit code
    and output are evidence rather than assertion (audit finding 10).
    """

    # trace:v1 id=impl.host-tools-run-reproduction-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            _raise_command("run_reproduction requires a non-empty 'command'.")
        title = args.get("title")
        title = title.strip() if isinstance(title, str) and title.strip() else "reproduction"
        raw_timeout = args.get("timeout_seconds", 300)
        timeout = max(5, min(int(raw_timeout), 900)) if isinstance(raw_timeout, int | float) else 300
        timed_out = False
        try:
            proc = _run_repo_command(bindings, ["bash", "-lc", command], timeout=float(timeout))
            exit_code: int | None = proc.returncode
            output = f"{proc.stdout or ''}{proc.stderr or ''}"
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = None
            raw = exc.stdout or ""
            output = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        head = _run_repo_command(bindings, ["git", "rev-parse", "HEAD"]).stdout.strip()
        bindings.workspace.repro_dir.mkdir(parents=True, exist_ok=True)
        slug = "".join(c if c.isalnum() else "-" for c in title.lower()).strip("-")[:48] or "reproduction"
        target = bindings.workspace.repro_dir / f"{int(time.time())}-{slug}.md"
        target.write_text(
            f"# {title}\n\n"
            f"- head_sha: {head}\n"
            f"- exit_code: {exit_code if exit_code is not None else 'timeout'}\n"
            f"- timed_out: {timed_out}\n"
            f"- command:\n\n```\n{command}\n```\n\n"
            f"## Output\n\n```\n{output}\n```\n",
            encoding="utf-8",
        )
        if _slot_permissions_active(bindings.slot_uid):
            assert bindings.slot_uid is not None
            os.chown(target, bindings.slot_uid, bindings.slot_uid)
        result: dict[str, Any] = {
            "path": str(target.relative_to(bindings.workspace.root)),
            "exit_code": exit_code,
            "timed_out": timed_out,
            "head_sha": head,
            "output_tail": output[-4000:],
        }
        if _advance_needs_info(bindings, "reproducing"):
            result["cleared_needs_info"] = True
        _phase(bindings, "reproduction", f"exit={exit_code}")
        _audit(bindings, "run_reproduction", args, result=result)
        return json.dumps(result, indent=2)

    return host_tool(
        name="run_reproduction",
        description=persona.host_tool_description("run_reproduction"),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "title": {"type": "string"},
                "timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 900},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- mark_unable_to_reproduce ----------
# trace:v1 id=impl.host-tools-mark-unable work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_mark_unable(bindings: ToolBindings) -> HostTool[Any, Any]:
    # trace:v1 id=impl.host-tools-mark-unable-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        diagnosis = args.get("diagnosis")
        needed = args.get("info_needed")
        if not isinstance(diagnosis, str) or not diagnosis.strip():
            _raise_command("mark_unable_to_reproduce requires a 'diagnosis'.")
        if not isinstance(needed, str) or not needed.strip():
            _raise_command("mark_unable_to_reproduce requires 'info_needed' explaining what to ask for.")
        body = persona.unable_to_reproduce_comment(
            diagnosis=diagnosis,
            info_needed=needed,
        )
        body, redacted = _guard_github_text(
            bindings, "mark_unable_to_reproduce", args, "comment", body, limit=MAX_GITHUB_BODY_CHARS
        )
        body = f"{body.rstrip()}{_footer_suffix(bindings)}"
        if len(body) > MAX_GITHUB_BODY_CHARS:
            msg = f"mark_unable_to_reproduce comment is over GitHub's {MAX_GITHUB_BODY_CHARS} character limit."
            _audit(bindings, "mark_unable_to_reproduce", args, error=msg)
            _raise_command(msg)
        try:
            comment = _run_coro(
                bindings.loop,
                bindings.github.post_comment(bindings.repo.full_name, _require_issue(bindings).number, body),
            )
        except GitHubError as exc:
            _audit(bindings, "mark_unable_to_reproduce", args, error=str(exc))
            _raise_command(f"GitHub rejected comment: {exc.status} {exc.message}")
        result: dict[str, Any] = {"comment_id": comment.id, "state": "needs_info"}
        if redacted:
            result["redacted"] = True
        try:
            labels = _run_coro(
                bindings.loop,
                bindings.github.add_issue_labels(
                    bindings.repo.full_name, _require_issue(bindings).number, [_NEEDS_INFO_LABEL]
                ),
            )
            result["labels"] = list(labels)
        except GitHubError as exc:
            # Some repos have not created the optional status label yet. The
            # durable behavior is the non-terminal sqlite state plus the visible
            # info-request comment, so label setup must not block resumption.
            log.warning("needs-info label failed", extra={"issue": bindings.issue_key, "err": str(exc)})
            result["label_error"] = f"{exc.status} {exc.message}"
        except Exception as exc:  # noqa: BLE001 - best-effort optional label setup
            error = _optional_label_error(exc)
            log.warning("needs-info label failed", extra={"issue": bindings.issue_key, "err": error})
            result["label_error"] = error
        bindings.db.set_issue_state(bindings.issue_key, "needs_info")
        _audit(bindings, "mark_unable_to_reproduce", args, result=result)
        return f"posted needs-info comment id={comment.id}"

    return host_tool(
        name="mark_unable_to_reproduce",
        description=persona.host_tool_description("mark_unable_to_reproduce"),
        parameters={
            "type": "object",
            "properties": {
                "diagnosis": {"type": "string"},
                "info_needed": {"type": "string"},
            },
            "required": ["diagnosis", "info_needed"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- abort_task ----------
def _build_abort_task(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        reason = args.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            _raise_command("abort_task requires a non-empty 'reason' string.")
        reason = reason.strip()
        # Audit FIRST so the diagnosis is durable even if anything below
        # races against the imminent omp teardown.
        _audit(bindings, "abort_task", args, result={"reason": reason})
        log.warning(
            "task_aborted",
            extra={"issue": bindings.issue_key, "reason": reason},
        )
        if bindings.release is not None:
            bindings.db.set_release_state(bindings.release.key, "failed", error=reason)
        else:
            bindings.db.set_issue_state(bindings.issue_key, "abandoned")
        if bindings.abort is not None:
            bindings.abort.signal(reason)
        return "aborted"

    return host_tool(
        name="abort_task",
        description=persona.host_tool_description("abort_task"),
        parameters={
            "type": "object",
            "properties": {
                "reason": {"type": "string"},
            },
            "required": ["reason"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- fetch_issue_thread ----------
def _build_fetch_thread(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Read an issue/PR thread of the current repo: the originating issue, or
    `number` (e.g. a duplicate candidate) so triage compares bodies, not titles."""

    def execute(args: dict[str, Any]) -> str:
        number = args["number"] if isinstance(args.get("number"), int) else _require_issue(bindings).number
        try:
            issue = _run_coro(bindings.loop, bindings.github.get_issue(bindings.repo.full_name, number))
            comments = _run_coro(bindings.loop, bindings.github.list_comments(bindings.repo.full_name, number))
        except GitHubError as exc:
            _audit(bindings, "fetch_issue_thread", args, error=str(exc))
            _raise_command(f"GitHub fetch failed: {exc.status} {exc.message}")
        kind = "PR" if issue.is_pull_request else "issue"
        state = f"{issue.state}, {issue.state_reason}" if issue.state_reason else issue.state
        lines = [
            f"# {issue.repo}#{issue.number} ({kind}, {state})",
            f"title: {issue.title}",
            f"author: @{issue.author}",
            f"labels: {', '.join(issue.labels) if issue.labels else '(none)'}",
            "",
            "## Body",
            issue.body.strip() or "(empty)",
            "",
            f"## Comments ({len(comments)})",
        ]
        for c in comments:
            lines.extend(["", f"### @{c.author} at {c.created_at}", c.body.strip()])
        rendered = "\n".join(lines)
        _audit(bindings, "fetch_issue_thread", args, result={"comments": len(comments)})
        return rendered

    return host_tool(
        name="fetch_issue_thread",
        description=persona.host_tool_description("fetch_issue_thread"),
        parameters={
            "type": "object",
            "properties": {
                "number": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("fetch_issue_thread", "number"),
                },
            },
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- gh_search_issues ----------
_REPO_QUALIFIER_RE = re.compile(r"(?i)\brepo:")


def _render_search_matches(
    query: str, repo: str, rows: list[tuple[bool, int, str, str, str, tuple[str, ...], str]]
) -> str:
    """Render (is_pr, number, state_display, title, author, labels, updated) rows."""
    lines = [f"# {len(rows)} match(es) for {query!r} in {repo}"]
    for is_pr, number, state, title, author, labels, updated in rows:
        kind = "PR" if is_pr else "issue"
        label_sfx = f" [{', '.join(labels)}]" if labels else ""
        lines.append(f"- #{number} ({kind}, {state}) {title} — @{author}, updated {updated[:10]}{label_sfx}")
    return "\n".join(lines)


def _build_search_issues(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Issue/PR search scoped to the current repo, served from the local index.

    Exists so triage can find duplicates and already-merged fixes instead of
    classifying blind. Queries hit the webhook-fed SQLite FTS index (zero API
    cost); the GitHub search API is only used before the repo's first
    reconcile completes. The inbound issue is filtered out of results.
    """

    def execute(args: dict[str, Any]) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            msg = "gh_search_issues requires a non-empty 'query'."
            _audit(bindings, "gh_search_issues", args, error=msg)
            _raise_command(msg)
        query = query.strip()
        if _REPO_QUALIFIER_RE.search(query):
            msg = "gh_search_issues scopes to the current repo automatically; drop the 'repo:' qualifier."
            _audit(bindings, "gh_search_issues", args, error=msg)
            _raise_command(msg)
        limit_raw = args.get("limit")
        limit = max(1, min(int(limit_raw), 20)) if isinstance(limit_raw, int) else 10
        repo = bindings.repo.full_name

        rows: list[tuple[bool, int, str, str, str, tuple[str, ...], str]]
        if bindings.db.issue_index_watermark(repo) is not None:
            parsed = parse_search_query(query)
            entries = bindings.db.search_issue_index(
                repo,
                keywords=parsed.keywords,
                is_pr=parsed.is_pr,
                state=parsed.state,
                merged=parsed.merged,
                label=parsed.label,
                author=parsed.author,
                numbers=parsed.numbers,
                limit=limit + 1,  # headroom for the self-filter below
            )
            entries = [e for e in entries if e.is_pull_request or e.number != _require_issue(bindings).number][:limit]
            rows = [
                (e.is_pull_request, e.number, entry_state(e), e.title, e.author, e.labels, e.updated_at)
                for e in entries
            ]
            source = "local"
        else:
            # Index not backfilled yet — fall through to the GitHub search API.
            try:
                found = _run_coro(
                    bindings.loop,
                    bindings.github.search_issues(repo, query, limit=limit),
                )
            except GitHubError as exc:
                _audit(bindings, "gh_search_issues", args, error=str(exc))
                _raise_command(f"GitHub search failed: {exc.status} {exc.message}")
            found = [s for s in found if s.is_pull_request or s.number != _require_issue(bindings).number]
            rows = [
                (
                    s.is_pull_request,
                    s.number,
                    f"{s.state} ({s.state_reason})" if s.state_reason else s.state,
                    s.title,
                    s.author,
                    s.labels,
                    s.updated_at,
                )
                for s in found
            ]
            source = "remote"
        if not rows:
            _audit(bindings, "gh_search_issues", args, result={"matches": 0, "source": source})
            return f"No issues or PRs in {repo} match {query!r}."
        _audit(bindings, "gh_search_issues", args, result={"matches": len(rows), "source": source})
        return _render_search_matches(query, repo, rows)

    return host_tool(
        name="gh_search_issues",
        description=persona.host_tool_description("gh_search_issues"),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_search_issues", "query"),
                },
                "limit": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("gh_search_issues", "limit"),
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- search_commits ----------
_COMMIT_SEARCH_TIMEOUT_SECONDS = 120.0


def _default_branch_rev(bindings: ToolBindings) -> str:
    """`origin/<default>` when the worktree has it, else `HEAD` (branched from the default)."""
    rev = f"origin/{bindings.repo.default_branch}"
    probe = _run_repo_command(bindings, ["git", "rev-parse", "--verify", "--quiet", rev], timeout=30.0)
    return rev if probe.returncode == 0 else "HEAD"


def _build_search_commits(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Local `git log` search over the default branch's history.

    Two modes: `message` greps commit subjects/bodies (case-insensitive
    regex), `patch` runs the pickaxe (`-S`) to find commits whose diff adds or
    removes the literal string — the sharp tool for "was this already fixed".
    The search interface (query in, ranked commits out) is deliberately opaque
    about its backend so a semantic index can replace git plumbing later.
    """

    def execute(args: dict[str, Any]) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            msg = "search_commits requires a non-empty 'query'."
            _audit(bindings, "search_commits", args, error=msg)
            _raise_command(msg)
        query = query.strip()
        mode = args.get("mode") or "message"
        if mode not in ("message", "patch"):
            msg = "search_commits 'mode' must be 'message' or 'patch'."
            _audit(bindings, "search_commits", args, error=msg)
            _raise_command(msg)
        limit_raw = args.get("limit")
        limit = max(1, min(int(limit_raw), 30)) if isinstance(limit_raw, int) else 10
        paths = [p for p in (args.get("paths") or ()) if isinstance(p, str) and p.strip()]

        rev = _default_branch_rev(bindings)
        cmd = ["git", "log", rev, "-n", str(limit), "--date=short", "--pretty=format:%h %ad %an — %s"]
        if mode == "message":
            cmd += [f"--grep={query}", "--regexp-ignore-case"]
        else:
            cmd += ["-S", query]
        if paths:
            cmd += ["--", *paths]
        try:
            proc = _run_repo_command(bindings, cmd, timeout=_COMMIT_SEARCH_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            msg = f"search_commits timed out after {_COMMIT_SEARCH_TIMEOUT_SECONDS:.0f}s; narrow with 'paths' or a shorter history window."
            _audit(bindings, "search_commits", args, error=msg)
            _raise_command(msg)
        if proc.returncode != 0:
            msg = f"git log failed: {(proc.stderr or proc.stdout).strip()[:500]}"
            _audit(bindings, "search_commits", args, error=msg)
            _raise_command(msg)
        out = proc.stdout.strip()
        if not out:
            _audit(bindings, "search_commits", args, result={"matches": 0})
            return f"No commits on {rev} match {query!r} (mode={mode})."
        matches = out.splitlines()
        _audit(bindings, "search_commits", args, result={"matches": len(matches)})
        header = f"# {len(matches)} commit(s) on {rev} matching {query!r} (mode={mode})"
        return "\n".join([header, *matches])

    return host_tool(
        name="search_commits",
        description=persona.host_tool_description("search_commits"),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("search_commits", "query"),
                },
                "mode": {
                    "type": "string",
                    "enum": ["message", "patch"],
                    "description": persona.host_tool_parameter_description("search_commits", "mode"),
                },
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": persona.host_tool_parameter_description("search_commits", "paths"),
                },
                "limit": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("search_commits", "limit"),
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# ---------- gh_close_duplicate ----------
_COMMIT_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")


def _default_branch_commit(bindings: ToolBindings, ref: str) -> str | None:
    """Full SHA of `ref` when it names a commit on the default branch, else None."""
    if not _COMMIT_SHA_RE.fullmatch(ref):
        return None
    resolved = _run_repo_command(
        bindings, ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], timeout=30.0
    )
    if resolved.returncode != 0:
        return None
    sha = resolved.stdout.strip()
    on_default = _run_repo_command(
        bindings, ["git", "merge-base", "--is-ancestor", sha, _default_branch_rev(bindings)], timeout=30.0
    )
    return sha if on_default.returncode == 0 else None


# trace:v1 id=impl.host-tools-close-duplicate work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_close_duplicate(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Close the originating issue because another issue/PR tracks it or a commit already fixed it.

    Posts one comment headed `Duplicate of #N` (GitHub's duplicate-marking
    syntax, which links both threads) or `Fixed in <sha>`, labels it
    `duplicate`, then closes it with `state_reason` `duplicate` / `completed`.
    Refuses an issue whose live `state_reason` is `reopened`: a human reopen
    overrides a close, so the bot never re-closes what a maintainer reopened.
    """

    def refuse(args: Mapping[str, Any], message: str) -> NoReturn:
        _audit(bindings, "gh_close_duplicate", args, error=message)
        _raise_command(message)

    # trace:exempt reason=internal-detail
    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.COMMENT, "gh_close_duplicate", args)
        if bindings.inbound_is_pr:
            refuse(args, "gh_close_duplicate closes issues only; this thread is a PR.")
        issue = _require_issue(bindings)
        row = bindings.db.get_issue(bindings.issue_key)
        if row is None or not row.classification:
            refuse(args, "Call classify_issue before gh_close_duplicate.")
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            refuse(args, "gh_close_duplicate requires a non-empty 'body'.")
        body, redacted = _guard_github_text(
            bindings, "gh_close_duplicate", args, "body", body, limit=MAX_GITHUB_BODY_CHARS
        )
        duplicate_of = args.get("duplicate_of")
        fixed_in = args.get("fixed_in")
        # Placeholder `0` / "" count as absent: some models fill every property.
        by_number = isinstance(duplicate_of, int) and duplicate_of > 0
        by_commit = isinstance(fixed_in, str) and bool(fixed_in.strip())
        if by_number == by_commit:
            refuse(args, "Pass exactly one of 'duplicate_of' (issue/PR number) or 'fixed_in' (commit SHA).")
        repo = bindings.repo.full_name

        if by_number:
            assert isinstance(duplicate_of, int)
            if duplicate_of == issue.number:
                refuse(args, f"'duplicate_of' must name another issue or PR, not #{duplicate_of} itself.")
            try:
                _run_coro(bindings.loop, bindings.github.get_issue(repo, duplicate_of))
            except GitHubError as exc:
                if exc.status == 404:
                    refuse(args, f"#{duplicate_of} is not an issue or PR in {repo}.")
                refuse(args, f"GitHub lookup of #{duplicate_of} failed: {exc.status} {exc.message}")
            header = f"Duplicate of #{duplicate_of}"
            reason = "duplicate"
        else:
            assert isinstance(fixed_in, str)
            sha = _default_branch_commit(bindings, fixed_in.strip())
            if sha is None:
                refuse(
                    args,
                    f"{fixed_in!r} is not a commit on `{bindings.repo.default_branch}`; pass a SHA from search_commits.",
                )
            header = f"Fixed in {sha[:12]}"
            reason = "completed"

        try:
            live = _run_coro(bindings.loop, bindings.github.get_issue(repo, issue.number))
        except GitHubError as exc:
            refuse(args, f"GitHub fetch of #{issue.number} failed: {exc.status} {exc.message}")
        if live.state != "open":
            refuse(args, f"#{issue.number} is already closed.")
        if live.state_reason == "reopened":
            refuse(
                args,
                f"#{issue.number} was reopened after an earlier close, so it stays open. If it still "
                "duplicates another issue, say so in one gh_post_comment and leave the call to the maintainer.",
            )

        comment_body = persona.duplicate_close_comment(header=header, body=body.strip())
        comment_body, _ = _guard_github_text(
            bindings, "gh_close_duplicate", args, "comment", comment_body, limit=MAX_GITHUB_BODY_CHARS
        )
        try:
            comment = _run_coro(bindings.loop, bindings.github.post_comment(repo, issue.number, comment_body))
        except GitHubError as exc:
            refuse(args, f"GitHub rejected the comment: {exc.status} {exc.message}")
        try:
            if "duplicate" not in live.labels:
                _run_coro(bindings.loop, bindings.github.add_issue_labels(repo, issue.number, ["duplicate"]))
            _run_coro(bindings.loop, bindings.github.close_issue(repo, issue.number, reason=reason))
        except GitHubError as exc:
            refuse(
                args,
                f"Comment {comment.id} posted, but closing failed: {exc.status} {exc.message}. "
                "Do not call gh_close_duplicate again; the maintainer will close it.",
            )
        bindings.db.set_issue_classification(bindings.issue_key, "duplicate")
        audit_result: dict[str, Any] = {"comment_id": comment.id, "reason": reason}
        if redacted:
            audit_result["redacted"] = True
        _audit(bindings, "gh_close_duplicate", args, result=audit_result)
        return f"#{issue.number} closed as {reason} ({header}); comment id={comment.id}. Nothing else to do."

    return host_tool(
        name="gh_close_duplicate",
        description=persona.host_tool_description("gh_close_duplicate"),
        parameters={
            "type": "object",
            "properties": {
                "duplicate_of": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("gh_close_duplicate", "duplicate_of"),
                },
                "fixed_in": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_close_duplicate", "fixed_in"),
                },
                "body": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("gh_close_duplicate", "body"),
                },
            },
            "required": ["body"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


_PRIMARY_TYPES = ("bug", "enhancement", "question", "proposal", "documentation", "wontfix", "invalid", "duplicate")
#: Classifications that may publish without a maintainer go-ahead; every other
#: class needs `impl_authorized`, a durable authorized event, or an existing PR.
_AUTO_PR_CLASSIFICATIONS = frozenset({"bug", "documentation"})
_PRIORITIES = ("prio:p0", "prio:p1", "prio:p2", "prio:p3")
_FUNCTIONAL = ("agent", "tool", "tui", "cli", "prompting", "sdk", "auth", "setup", "ux", "providers")
_PLATFORMS = ("platform:linux", "platform:macos", "platform:windows", "platform:wsl")
_PR_RANKS = ("review:p0", "review:p1", "review:p2", "review:p3")
_PR_TYPES = ("feat", "fix", "docs", "refactor", "perf", "test", "chore", "ci", "build")
_CLOSING_ISSUE_RE = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)", re.IGNORECASE)


# trace:v1 id=impl.host-tools-impl-authorization work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _enforce_impl_authorization(
    bindings: ToolBindings,
    tool_name: str,
    args: Mapping[str, Any],
    *,
    action: str,
) -> None:
    """Refuse first publish on issue classes that require maintainer authorization.

    Classification is an LLM output and never an authority source; the
    capability check below comes first and no workflow signal can grant what
    capabilities deny. `bug`/`documentation` issues publish from the trigger
    that queued the run; every other class also needs `impl_authorized`, a
    durable authorized event, or an existing PR.
    """
    bindings.require(Capability.PUSH_BRANCH if "push" in action else Capability.OPEN_PR, tool_name, args)
    if bindings.impl_authorized:
        return
    if bindings.db.has_authorized_impl_event(bindings.issue_key):
        return
    row = bindings.db.get_issue(bindings.issue_key)
    if row is not None:
        if row.pr_number is not None:
            return
        classification = row.classification
        if classification in _AUTO_PR_CLASSIFICATIONS:
            return
    else:
        classification = None
    classification_phrase = f"classified `{classification}`" if classification else "not classified"
    msg = (
        f"refusing to {action}: issue #{_require_issue(bindings).number} is {classification_phrase}; "
        "an explicit authorized trigger must start this run before any branch/PR. "
        "Post your analysis with `gh_post_comment` and stop."
    )
    _audit(bindings, tool_name, args, error=msg)
    _raise_command(msg)


def _require_review_mode(bindings: ToolBindings, name: str, args: Mapping[str, Any]) -> None:
    bindings.require(Capability.REVIEW_PR, name, args)
    if bindings.review_mode:
        return
    msg = f"{name} is only available during incoming PR review tasks."
    _audit(bindings, name, args, error=msg)
    _raise_command(msg)


def _format_pr_file(file: PullRequestFileInfo) -> str:
    return f"- `{file.path}` ({file.status}, +{file.additions}/-{file.deletions})"


def _build_fetch_pr(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        _require_review_mode(bindings, "fetch_pr", args)
        pr_number = bindings.default_comment_number
        try:
            pr = _run_coro(bindings.loop, bindings.github.get_pull_request(bindings.repo.full_name, pr_number))
            files = _run_coro(bindings.loop, bindings.github.list_pr_files(bindings.repo.full_name, pr_number))
        except GitHubError as exc:
            _audit(bindings, "fetch_pr", args, error=str(exc))
            _raise_command(f"GitHub fetch failed: {exc.status} {exc.message}")
        linked = tuple(sorted({int(match.group(1)) for match in _CLOSING_ISSUE_RE.finditer(pr.body)}))
        lines = [
            f"# {pr.repo}#{pr.number} ({pr.state})",
            f"title: {pr.title or '(untitled)'}",
            f"author: @{pr.author}",
            f"head: {pr.head_repo or pr.repo}:{pr.head_ref}",
            f"base: {pr.base_ref}",
            f"url: {pr.html_url}",
            "",
            "## Body",
            pr.body.strip() or "(empty)",
            "",
            "## Linked issues",
            ", ".join(f"#{n}" for n in linked) if linked else "(none found in PR body)",
            "",
            f"## Changed files ({len(files)})",
        ]
        lines.extend(_format_pr_file(file) for file in files)
        rendered = "\n".join(lines)
        if pr.head_sha:
            bindings.db.set_review_head(bindings.issue_key, pr.head_sha)
        _audit(bindings, "fetch_pr", args, result={"files": len(files), "linked_issues": list(linked)})
        return rendered

    return host_tool(
        name="fetch_pr",
        description=persona.host_tool_description("fetch_pr"),
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        execute=_tool_execute(execute),
    )


def _build_classify_pr(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        _require_review_mode(bindings, "classify_pr", args)
        rank = args.get("rank")
        if rank not in _PR_RANKS:
            msg = f"classify_pr 'rank' must be one of {_PR_RANKS}; got {rank!r}."
            _audit(bindings, "classify_pr", args, error=msg)
            _raise_command(msg)
        pr_type = args.get("type")
        if pr_type not in _PR_TYPES:
            msg = f"classify_pr 'type' must be one of {_PR_TYPES}; got {pr_type!r}."
            _audit(bindings, "classify_pr", args, error=msg)
            _raise_command(msg)
        rationale = args.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            msg = "classify_pr requires a one-sentence 'rationale'."
            _audit(bindings, "classify_pr", args, error=msg)
            _raise_command(msg)

        labels: list[str] = ["triaged", str(rank), str(pr_type)]
        for area in args.get("area") or ():
            if isinstance(area, str) and area in _FUNCTIONAL:
                labels.append(area)
        provider = args.get("provider")
        if isinstance(provider, str) and provider.strip() and provider.startswith("provider:"):
            labels.append("providers")
            labels.append(provider)
        try:
            applied = _run_coro(
                bindings.loop,
                bindings.github.add_issue_labels(bindings.repo.full_name, bindings.default_comment_number, labels),
            )
        except GitHubError as exc:
            _audit(bindings, "classify_pr", args, error=str(exc))
            _raise_command(f"GitHub rejected labels: {exc.status} {exc.message}")
        bindings.db.set_issue_classification(bindings.issue_key, str(rank))
        _audit(
            bindings,
            "classify_pr",
            args,
            result={"rank": rank, "type": pr_type, "labels": list(applied), "rationale": rationale},
        )
        return f"classified PR as {rank}; labels applied: {', '.join(applied)}."

    return host_tool(
        name="classify_pr",
        description=persona.host_tool_description("classify_pr"),
        parameters={
            "type": "object",
            "properties": {
                "rank": {
                    "type": "string",
                    "enum": list(_PR_RANKS),
                    "description": persona.host_tool_parameter_description("classify_pr", "rank"),
                },
                "type": {
                    "type": "string",
                    "enum": list(_PR_TYPES),
                    "description": persona.host_tool_parameter_description("classify_pr", "type"),
                },
                "area": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(_FUNCTIONAL)},
                    "description": persona.host_tool_parameter_description("classify_pr", "area"),
                },
                "provider": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("classify_pr", "provider"),
                },
                "rationale": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("classify_pr", "rationale"),
                },
            },
            "required": ["rank", "type", "rationale"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


def _review_comment_to_payload(comment: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "path": comment.path,
        "line": comment.line,
        "side": comment.side,
        "body": comment.body,
    }
    if comment.start_line is not None:
        payload["start_line"] = comment.start_line
    if comment.start_side is not None:
        payload["start_side"] = comment.start_side
    return payload


# trace:v1 id=impl.host-tools-pr-review-comment work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_pr_review_comment(bindings: ToolBindings) -> HostTool[Any, Any]:
    # trace:exempt reason=internal-detail
    def execute(args: dict[str, Any]) -> str:
        _require_review_mode(bindings, "pr_review_comment", args)
        path = args.get("path")
        line = args.get("line")
        body = args.get("body")
        if not isinstance(path, str) or not path.strip():
            msg = "pr_review_comment requires a non-empty 'path'."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        if not isinstance(line, int) or line <= 0:
            msg = "pr_review_comment requires a positive integer 'line'."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        if not isinstance(body, str) or not body.strip():
            msg = "pr_review_comment requires a non-empty 'body'."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        body, redacted = _guard_github_text(
            bindings, "pr_review_comment", args, "body", body, limit=MAX_GITHUB_BODY_CHARS
        )
        side = str(args.get("side") or "RIGHT")
        if side not in ("RIGHT", "LEFT"):
            msg = "pr_review_comment 'side' must be RIGHT or LEFT."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        start_line = args.get("start_line")
        if start_line is not None and (not isinstance(start_line, int) or start_line <= 0):
            msg = "pr_review_comment 'start_line' must be a positive integer when provided."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        start_side_raw = args.get("start_side")
        start_side = str(start_side_raw) if start_side_raw is not None else None
        if start_side is not None and start_side not in ("RIGHT", "LEFT"):
            msg = "pr_review_comment 'start_side' must be RIGHT or LEFT when provided."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        clean_path = path.strip()
        try:
            pr_files = _run_coro(
                bindings.loop,
                bindings.github.list_pr_files(
                    repo=bindings.repo.full_name,
                    pr_number=bindings.default_comment_number,
                ),
            )
        except GitHubError as exc:
            msg = f"could not validate the comment anchor ({exc.status} {exc.message}); retry pr_review_comment."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        by_path = {pr_file.path: pr_file for pr_file in pr_files}
        rejection = _anchor_rejection(clean_path, line, side, start_line, start_side, by_path, {})
        if rejection is not None:
            msg = f"pr_review_comment not anchorable: {rejection}."
            _audit(bindings, "pr_review_comment", args, error=msg)
            _raise_command(msg)
        entry = by_path[clean_path]
        unverified = not entry.patch
        staged = bindings.db.stage_review_comment(
            issue_key=bindings.issue_key,
            path=clean_path,
            line=line,
            side=side,
            start_line=start_line,
            start_side=start_side,
            body=body.strip(),
        )
        count = len(bindings.db.list_staged_review_comments(bindings.issue_key))
        audit_result: dict[str, Any] = {"id": staged.id, "staged": count}
        if redacted:
            audit_result["redacted"] = True
        _audit(bindings, "pr_review_comment", args, result=audit_result)
        if unverified:
            return f"staged review comment #{staged.id}; staged_count={count} (unverified: no diff patch for '{clean_path}')"
        return f"staged review comment #{staged.id}; staged_count={count}"

    return host_tool(
        name="pr_review_comment",
        description=persona.host_tool_description("pr_review_comment"),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("pr_review_comment", "path"),
                },
                "line": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("pr_review_comment", "line"),
                },
                "body": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("pr_review_comment", "body"),
                },
                "side": {
                    "type": "string",
                    "enum": ["RIGHT", "LEFT"],
                    "default": "RIGHT",
                    "description": persona.host_tool_parameter_description("pr_review_comment", "side"),
                },
                "start_line": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("pr_review_comment", "start_line"),
                },
                "start_side": {
                    "type": "string",
                    "enum": ["RIGHT", "LEFT"],
                    "description": persona.host_tool_parameter_description("pr_review_comment", "start_side"),
                },
            },
            "required": ["path", "line", "body"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# trace:v1 id=impl.host-tools-diff-anchorable-lines work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _diff_anchorable_lines(patch: str) -> tuple[frozenset[int], frozenset[int]]:
    """Map a unified-diff patch to (RIGHT, LEFT) anchorable line sets.

    RIGHT = new-file line numbers of added (+) lines and in-hunk context
    lines; LEFT = old-file line numbers of deleted (-) lines and in-hunk
    context lines. GitHub only anchors review comments on lines inside a
    hunk; a comment elsewhere 422s the whole review.
    """
    right: set[int] = set()
    left: set[int] = set()
    new_line: int | None = None
    old_line: int | None = None
    for raw in patch.splitlines():
        m = _DIFF_HUNK_RE.match(raw)
        if m:
            old_line = int(m.group(1))
            new_line = int(m.group(2))
            continue
        if raw.startswith("\\"):
            continue
        # `+++`/`---` are file headers only before the first hunk. Inside a
        # hunk a diff line's *content* may start with `++` (added) or `--`
        # (removed), and those lines must advance the counters.
        if raw.startswith(("+++", "---")) and (new_line is None or old_line is None):
            continue
        if new_line is None or old_line is None:
            continue
        if raw.startswith("+"):
            right.add(new_line)
            new_line += 1
        elif raw.startswith("-"):
            left.add(old_line)
            old_line += 1
        else:
            right.add(new_line)
            left.add(old_line)
            new_line += 1
            old_line += 1
    return frozenset(right), frozenset(left)


# trace:v1 id=impl.host-tools-anchor-rejection work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _anchor_rejection(
    path: str,
    line: int,
    side: str,
    start_line: int | None,
    start_side: str | None,
    by_path: Mapping[str, PullRequestFileInfo],
    cache: dict[str, tuple[frozenset[int], frozenset[int]]],
) -> str | None:
    """Return why a comment cannot anchor, or None when it can.

    Patchless entries (binary file, empty file, API gap) fail *closed*: with
    no diff there is no line to anchor to, and GitHub rejects the entire
    review for one bad anchor — which degrades every other finding to an
    issue comment. Such a finding belongs in the review body.
    """
    entry = by_path.get(path)
    if entry is None:
        changed = sorted(by_path)
        expected = f"one of [{', '.join(changed)}]" if changed else "a path in the PR diff (changed set is empty)"
        return f"path '{path}' is not in the PR diff; expected {expected}"
    if not entry.patch:
        return (
            f"'{path}' has no diff to anchor to (empty, binary, or patch omitted); put this finding in the review body"
        )
    if entry.path not in cache:
        cache[entry.path] = _diff_anchorable_lines(entry.patch)
    right, left = cache[entry.path]
    norm_side = side.upper()
    lines = right if norm_side == "RIGHT" else left
    if line not in lines:
        return (
            f"line {line} is not anchorable on side {norm_side} for '{path}'; "
            f"anchorable {norm_side} lines: {sorted(lines)}"
        )
    if start_line is not None:
        eff_start_side = (start_side or side).upper()
        if eff_start_side != norm_side:
            return f"start_side {eff_start_side} must match side {norm_side} for '{path}:{line}'"
        if start_line > line:
            return f"start_line {start_line} must be <= line {line} for '{path}'"
        start_lines = right if eff_start_side == "RIGHT" else left
        if start_line not in start_lines:
            return (
                f"start_line {start_line} is not anchorable on side {eff_start_side} for '{path}'; "
                f"anchorable {eff_start_side} lines: {sorted(start_lines)}"
            )
    return None


def _filter_anchorable_comments(staged: list[Any], files: list[PullRequestFileInfo]) -> tuple[list[Any], list[Any]]:
    """Partition staged comments into (anchorable, dropped) by diff hunk membership."""
    by_path = {f.path: f for f in files}
    cache: dict[str, tuple[frozenset[int], frozenset[int]]] = {}
    anchorable: list[Any] = []
    dropped: list[Any] = []
    for c in staged:
        side = str(c.side or "RIGHT").upper()
        if _anchor_rejection(c.path, c.line, side, c.start_line, c.start_side, by_path, cache) is None:
            anchorable.append(c)
        else:
            dropped.append(c)
    return anchorable, dropped


# trace:v1 id=impl.host-tools-submit-pr-review work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_submit_pr_review(bindings: ToolBindings) -> HostTool[Any, Any]:
    # trace:v1 id=impl.host-tools-submit-pr-review-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        _require_review_mode(bindings, "submit_pr_review", args)
        if not bindings.db.has_successful_tool_call(bindings.issue_key, "classify_pr"):
            msg = "submit_pr_review requires a prior successful classify_pr for this PR; call classify_pr first."
            _audit(bindings, "submit_pr_review", args, error=msg)
            _raise_command(msg)
        body = args.get("body")
        if not isinstance(body, str) or not body.strip():
            msg = "submit_pr_review requires a non-empty 'body'."
            _audit(bindings, "submit_pr_review", args, error=msg)
            _raise_command(msg)
        body, body_redacted = _guard_github_text(
            bindings, "submit_pr_review", args, "body", body, limit=MAX_GITHUB_BODY_CHARS
        )
        # The review's evidence belongs to the head `fetch_pr` showed. If the
        # PR moved since, findings would anchor to code nobody reviewed; make
        # the agent re-fetch rather than publish a stale verdict (audit 8).
        reviewed_head = bindings.db.review_head(bindings.issue_key)
        if reviewed_head:
            try:
                current = _run_coro(
                    bindings.loop,
                    bindings.github.get_pull_request(
                        repo=bindings.repo.full_name,
                        number=bindings.default_comment_number,
                    ),
                )
            except GitHubError as exc:
                _audit(bindings, "submit_pr_review", args, error=f"head check failed: {exc.status}")
                _raise_command(
                    f"could not verify the PR head before submitting ({exc.status} {exc.message}); retry submit_pr_review."
                )
            if current.head_sha and current.head_sha != reviewed_head:
                _raise_command(
                    f"PR head moved from {reviewed_head[:12]} to {current.head_sha[:12]} since fetch_pr; "
                    "re-run fetch_pr and review the new head before submitting."
                )
        staged = bindings.db.list_staged_review_comments(bindings.issue_key)
        comments: list[Mapping[str, Any]] = []
        for comment in staged:
            payload = _review_comment_to_payload(comment)
            clean_body, _ = _guard_github_text(
                bindings,
                "submit_pr_review",
                args,
                "inline comment",
                str(payload.get("body") or ""),
                limit=MAX_GITHUB_BODY_CHARS,
            )
            payload["body"] = clean_body
            comments.append(payload)
        # commit_id is only needed by Forgejo to anchor inline review comments.
        # GitHub's reviews endpoint ignores it, so skip the extra API call.
        commit_id: str | None = None
        if getattr(bindings.github, "_platform", "github") == "forgejo":
            try:
                pr = _run_coro(
                    bindings.loop,
                    bindings.github.get_pull_request(
                        repo=bindings.repo.full_name,
                        number=bindings.default_comment_number,
                    ),
                )
                commit_id = pr.head_sha or None
            except GitHubError:
                commit_id = None
        body = f"{body.strip()}{_footer_suffix(bindings)}"
        dropped: list[Any] = []
        filtered: list[Any] = list(staged)
        if staged:
            try:
                pr_files = _run_coro(
                    bindings.loop,
                    bindings.github.list_pr_files(
                        repo=bindings.repo.full_name,
                        pr_number=bindings.default_comment_number,
                    ),
                )
            except GitHubError as exc:
                # Fail open: patch fetch failed, submit unfiltered — the
                # 422/500 fallback below still catches a bad batch.
                _audit(
                    bindings,
                    "submit_pr_review",
                    args,
                    error=f"anchor validation skipped: {exc.status} {exc.message}",
                )
            else:
                # Dropped anchors ride on the terminal audit row: an early
                # error-free row would satisfy `has_successful_tool_call` and
                # mark the PR reviewed even if the POST below fails.
                filtered, dropped = _filter_anchorable_comments(staged, pr_files)
                if dropped:
                    body += "\n\n## Not anchored to diff"
                    for c in dropped:
                        clean_drop, _ = _guard_github_text(
                            bindings,
                            "submit_pr_review",
                            args,
                            "inline comment",
                            str(c.body),
                            limit=MAX_GITHUB_BODY_CHARS,
                        )
                        body += f"\n- **`{c.path}:{c.line}`** — {clean_drop}"
                    comments = []
                    for c in filtered:
                        payload = _review_comment_to_payload(c)
                        clean_body, _ = _guard_github_text(
                            bindings,
                            "submit_pr_review",
                            args,
                            "inline comment",
                            str(payload.get("body") or ""),
                            limit=MAX_GITHUB_BODY_CHARS,
                        )
                        payload["body"] = clean_body
                        comments.append(payload)
        if len(body) > MAX_GITHUB_BODY_CHARS:
            msg = (
                f"submit_pr_review body is {len(body)} characters, over GitHub's "
                f"{MAX_GITHUB_BODY_CHARS} character limit; summarize the review."
            )
            _audit(bindings, "submit_pr_review", args, error=msg)
            _raise_command(msg)
        dropped_anchors = [f"{c.path}:{c.line}" for c in dropped]
        try:
            review = _run_coro(
                bindings.loop,
                bindings.github.submit_pr_review(
                    repo=bindings.repo.full_name,
                    pr_number=bindings.default_comment_number,
                    body=body,
                    event="COMMENT",
                    comments=comments,
                    commit_id=commit_id,
                ),
            )
        except GitHubError as exc:
            _audit(bindings, "submit_pr_review", args, error=str(exc))
            # 422 = validation rejection (e.g. Forgejo can't anchor inline
            # comments). 500 = Forgejo internal error on the reviews endpoint
            # (observed on certain PRs — the server crashes instead of returning
            # a proper 422). Both mean the batched review can't land as-is.
            # Degrade to visible issue comments (mirrors mira) so findings still
            # surface and the model doesn't retry and degrade its own output.
            # Without this fallback, a 500 propagates to the model as a raw
            # error, triggering a retry-and-simplify loop where the model
            # strips newlines from its review body on subsequent attempts.
            if exc.status not in (422, 500):
                _raise_command(f"GitHub rejected PR review: {exc.status} {exc.message}")

            def _note(comment: Any) -> str:
                return f"**`{comment.path}:{comment.line}`**\n\n{comment.body}"

            posted_inline = 0
            try:
                _post_comment_idempotent(
                    bindings,
                    bindings.default_comment_number,
                    body,
                    logical_prefix="review-summary",
                )
                for comment in filtered:
                    _post_comment_idempotent(
                        bindings,
                        bindings.default_comment_number,
                        _note(comment),
                        logical_prefix=f"review-note:{comment.id}",
                    )
                    posted_inline += 1
            except GitHubError as fexc:
                _audit(bindings, "submit_pr_review", args, error=str(fexc))
                _raise_command(
                    f"Review rejected ({exc.status}) and fallback comment posting failed: {fexc.status} {fexc.message}"
                )

            cleared = bindings.db.clear_staged_review_comments(bindings.issue_key)
            _phase(bindings, "review", f"fallback comments={posted_inline}")
            _audit(
                bindings,
                "submit_pr_review",
                args,
                result={
                    "fallback": "issue_comments",
                    "summary": True,
                    "inline": posted_inline,
                    "dropped": dropped_anchors,
                    "cleared": cleared,
                },
            )
            dropped_suffix = f"; dropped {len(dropped)} not anchored to diff" if dropped else ""
            return (
                f"review rejected ({exc.status} {exc.message}); posted the summary and "
                f"{posted_inline} finding(s) as issue comments, not inline"
                f"{dropped_suffix}"
            )
        cleared = bindings.db.clear_staged_review_comments(bindings.issue_key)
        _phase(bindings, "review", f"comments={len(comments)}")
        _audit(
            bindings,
            "submit_pr_review",
            args,
            result={
                "review_id": review.id,
                "comments": len(comments),
                "dropped": dropped_anchors,
                "cleared": cleared,
                "event": "COMMENT",
                **({"redacted": True} if body_redacted else {}),
            },
        )
        if dropped:
            return f"submitted PR review id={review.id}; comments={len(comments)}; dropped={len(dropped)} not anchored to diff"
        return f"submitted PR review id={review.id}; comments={len(comments)}"

    return host_tool(
        name="submit_pr_review",
        description=persona.host_tool_description("submit_pr_review"),
        parameters={
            "type": "object",
            "properties": {
                "body": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("submit_pr_review", "body"),
                },
                "event": {
                    "type": "string",
                    "enum": ["COMMENT"],
                    "default": "COMMENT",
                    "description": persona.host_tool_parameter_description("submit_pr_review", "event"),
                },
            },
            "required": ["body"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


def _staged_comment_id(bindings: ToolBindings, name: str, args: Mapping[str, Any]) -> int:
    raw = args.get("id")
    if not isinstance(raw, int) or raw <= 0:
        msg = f"{name} requires a positive integer 'id'."
        _audit(bindings, name, args, error=msg)
        _raise_command(msg)
    return int(raw)


def _format_staged_comment(comment: Any) -> str:
    start = ""
    if comment.start_line is not None:
        start = f" [{comment.start_side or comment.side}:{comment.start_line}]"
    return f"#{comment.id} `{comment.path}:{comment.line}` ({comment.side}{start})\n  {comment.body}"


def _build_list_staged(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        _require_review_mode(bindings, "list_staged_pr_review_comments", args)
        staged = bindings.db.list_staged_review_comments(bindings.issue_key)
        _audit(
            bindings,
            "list_staged_pr_review_comments",
            args,
            result={"staged": len(staged), "ids": [c.id for c in staged]},
        )
        if not staged:
            return "no staged review comments."
        lines = [f"staged review comments ({len(staged)}):"]
        lines.extend(_format_staged_comment(c) for c in staged)
        return "\n".join(lines)

    return host_tool(
        name="list_staged_pr_review_comments",
        description=persona.host_tool_description("list_staged_pr_review_comments"),
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        execute=_tool_execute(execute),
    )


def _build_get_staged(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        _require_review_mode(bindings, "get_staged_pr_review_comment", args)
        comment_id = _staged_comment_id(bindings, "get_staged_pr_review_comment", args)
        comment = bindings.db.get_staged_review_comment(bindings.issue_key, comment_id)
        if comment is None:
            msg = f"unknown staged review comment #{comment_id}."
            _audit(bindings, "get_staged_pr_review_comment", args, error=msg)
            _raise_command(msg)
        _audit(bindings, "get_staged_pr_review_comment", args, result={"id": comment.id})
        return (
            f"staged comment #{comment.id}\n"
            f"path: {comment.path}\n"
            f"line: {comment.line}\n"
            f"side: {comment.side}\n"
            f"start_line: {comment.start_line}\n"
            f"start_side: {comment.start_side}\n"
            f"body:\n{comment.body}"
        )

    return host_tool(
        name="get_staged_pr_review_comment",
        description=persona.host_tool_description("get_staged_pr_review_comment"),
        parameters={
            "type": "object",
            "properties": {
                "id": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("get_staged_pr_review_comment", "id"),
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


def _build_update_staged(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        name = "update_staged_pr_review_comment"
        _require_review_mode(bindings, name, args)
        comment_id = _staged_comment_id(bindings, name, args)
        existing = bindings.db.get_staged_review_comment(bindings.issue_key, comment_id)
        if existing is None:
            msg = f"unknown staged review comment #{comment_id}."
            _audit(bindings, name, args, error=msg)
            _raise_command(msg)
        path = existing.path
        if "path" in args and args["path"] is not None:
            if not isinstance(args["path"], str) or not args["path"].strip():
                msg = f"{name} requires a non-empty 'path' when provided."
                _audit(bindings, name, args, error=msg)
                _raise_command(msg)
            path = args["path"].strip()
        line = existing.line
        if "line" in args and args["line"] is not None:
            if not isinstance(args["line"], int) or args["line"] <= 0:
                msg = f"{name} requires a positive integer 'line' when provided."
                _audit(bindings, name, args, error=msg)
                _raise_command(msg)
            line = args["line"]
        body = existing.body
        if "body" in args and args["body"] is not None:
            if not isinstance(args["body"], str) or not args["body"].strip():
                msg = f"{name} requires a non-empty 'body' when provided."
                _audit(bindings, name, args, error=msg)
                _raise_command(msg)
            body = args["body"].strip()
        side = existing.side
        if "side" in args and args["side"] is not None:
            if args["side"] not in ("RIGHT", "LEFT"):
                msg = f"{name} 'side' must be RIGHT or LEFT when provided."
                _audit(bindings, name, args, error=msg)
                _raise_command(msg)
            side = args["side"]
        start_line = existing.start_line
        if "start_line" in args:
            if args["start_line"] is None:
                start_line = None
            else:
                if not isinstance(args["start_line"], int) or args["start_line"] <= 0:
                    msg = f"{name} 'start_line' must be a positive integer when provided."
                    _audit(bindings, name, args, error=msg)
                    _raise_command(msg)
                start_line = args["start_line"]
        start_side = existing.start_side
        if "start_side" in args:
            if args["start_side"] is None:
                start_side = None
            else:
                if args["start_side"] not in ("RIGHT", "LEFT"):
                    msg = f"{name} 'start_side' must be RIGHT or LEFT when provided."
                    _audit(bindings, name, args, error=msg)
                    _raise_command(msg)
                start_side = args["start_side"]
        try:
            pr_files = _run_coro(
                bindings.loop,
                bindings.github.list_pr_files(
                    repo=bindings.repo.full_name,
                    pr_number=bindings.default_comment_number,
                ),
            )
        except GitHubError as exc:
            msg = f"could not validate the comment anchor ({exc.status} {exc.message}); retry {name}."
            _audit(bindings, name, args, error=msg)
            _raise_command(msg)
        by_path = {pr_file.path: pr_file for pr_file in pr_files}
        rejection = _anchor_rejection(path, line, side, start_line, start_side, by_path, {})
        if rejection is not None:
            msg = f"{name} not anchorable: {rejection}."
            _audit(bindings, name, args, error=msg)
            _raise_command(msg)
        updated = bindings.db.update_staged_review_comment(
            bindings.issue_key,
            comment_id,
            path=path,
            line=line,
            side=side,
            start_line=start_line,
            start_side=start_side,
            body=body,
        )
        if updated is None:
            msg = f"unknown staged review comment #{comment_id}."
            _audit(bindings, name, args, error=msg)
            _raise_command(msg)
        _audit(bindings, name, args, result={"id": updated.id, "path": updated.path, "line": updated.line})
        return f"updated staged review comment #{updated.id} (`{updated.path}:{updated.line}`)"

    return host_tool(
        name="update_staged_pr_review_comment",
        description=persona.host_tool_description("update_staged_pr_review_comment"),
        parameters={
            "type": "object",
            "properties": {
                "id": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("update_staged_pr_review_comment", "id"),
                },
                "path": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("update_staged_pr_review_comment", "path"),
                },
                "line": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("update_staged_pr_review_comment", "line"),
                },
                "side": {
                    "type": "string",
                    "enum": ["RIGHT", "LEFT"],
                    "description": persona.host_tool_parameter_description("update_staged_pr_review_comment", "side"),
                },
                "body": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("update_staged_pr_review_comment", "body"),
                },
                "start_line": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description(
                        "update_staged_pr_review_comment", "start_line"
                    ),
                },
                "start_side": {
                    "type": "string",
                    "enum": ["RIGHT", "LEFT"],
                    "description": persona.host_tool_parameter_description(
                        "update_staged_pr_review_comment", "start_side"
                    ),
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


def _build_unstage(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        _require_review_mode(bindings, "unstage_pr_review_comment", args)
        comment_id = _staged_comment_id(bindings, "unstage_pr_review_comment", args)
        removed = bindings.db.delete_staged_review_comment(bindings.issue_key, comment_id)
        if not removed:
            msg = f"unknown staged review comment #{comment_id}."
            _audit(bindings, "unstage_pr_review_comment", args, error=msg)
            _raise_command(msg)
        _audit(bindings, "unstage_pr_review_comment", args, result={"id": comment_id, "removed": True})
        return f"unstaged review comment #{comment_id}"

    return host_tool(
        name="unstage_pr_review_comment",
        description=persona.host_tool_description("unstage_pr_review_comment"),
        parameters={
            "type": "object",
            "properties": {
                "id": {
                    "type": "integer",
                    "description": persona.host_tool_parameter_description("unstage_pr_review_comment", "id"),
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


def _build_clear_staged(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        _require_review_mode(bindings, "clear_staged_pr_review_comments", args)
        cleared = bindings.db.clear_staged_review_comments(bindings.issue_key)
        _audit(bindings, "clear_staged_pr_review_comments", args, result={"cleared": cleared})
        return f"cleared {cleared} staged review comment(s)"

    return host_tool(
        name="clear_staged_pr_review_comments",
        description=persona.host_tool_description("clear_staged_pr_review_comments"),
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        execute=_tool_execute(execute),
    )


def _build_preview(bindings: ToolBindings) -> HostTool[Any, Any]:
    def execute(args: dict[str, Any]) -> str:
        _require_review_mode(bindings, "preview_pr_review", args)
        staged = bindings.db.list_staged_review_comments(bindings.issue_key)
        try:
            current = _run_coro(
                bindings.loop,
                bindings.github.get_pull_request(
                    repo=bindings.repo.full_name,
                    number=bindings.default_comment_number,
                ),
            )
        except GitHubError as exc:
            msg = (
                f"could not verify the PR head before previewing ({exc.status} {exc.message}); retry preview_pr_review."
            )
            _audit(bindings, "preview_pr_review", args, error=msg)
            _raise_command(msg)
        reviewed_head = bindings.db.review_head(bindings.issue_key)
        validation: list[str] = []
        if not reviewed_head:
            validation.append(
                "head: no recorded review head (fetch_pr has not stored one); submit will skip the head check"
            )
        elif current.head_sha and current.head_sha != reviewed_head:
            validation.append(
                f"head: MOVED from {reviewed_head[:12]} to {current.head_sha[:12]} since fetch_pr; "
                "re-run fetch_pr and review the new head before submitting"
            )
        elif current.head_sha:
            validation.append(f"head: {current.head_sha[:12]} matches fetch_pr; review evidence is current")
        else:
            validation.append("head: PR head SHA unavailable; submit will skip the head check")
        anchorable: list[Any] = list(staged)
        dropped: list[Any] = []
        reasons: dict[int, str] = {}
        if staged:
            try:
                pr_files = _run_coro(
                    bindings.loop,
                    bindings.github.list_pr_files(
                        repo=bindings.repo.full_name,
                        pr_number=bindings.default_comment_number,
                    ),
                )
            except GitHubError as exc:
                msg = (
                    "could not fetch PR files to preview anchors "
                    f"({exc.status} {exc.message}); retry preview_pr_review."
                )
                _audit(bindings, "preview_pr_review", args, error=msg)
                _raise_command(msg)
            anchorable, dropped = _filter_anchorable_comments(staged, pr_files)
            by_path = {pr_file.path: pr_file for pr_file in pr_files}
            cache: dict[str, tuple[frozenset[int], frozenset[int]]] = {}
            for comment in dropped:
                reasons[comment.id] = (
                    _anchor_rejection(
                        comment.path,
                        comment.line,
                        str(comment.side or "RIGHT"),
                        comment.start_line,
                        comment.start_side,
                        by_path,
                        cache,
                    )
                    or "not anchorable to the PR diff"
                )
            validation.append(f"files: {len(pr_files)} changed file(s) fetched")
            validation.append(f"submit would post {len(anchorable)} inline comment(s); {len(dropped)} excluded")
        else:
            validation.append("files: no staged comments; nothing to anchor")
        lines = [f"preview: {len(staged)} staged comment(s) for {bindings.issue_key}"]
        lines.append(f"## Inline ({len(anchorable)})")
        lines.extend(_format_staged_comment(comment) for comment in anchorable)
        lines.append(f"## Excluded ({len(dropped)})")
        for comment in dropped:
            lines.append(f"{_format_staged_comment(comment)} — {reasons.get(comment.id, 'not anchorable')}")
        lines.append("## Validation")
        lines.extend(f"- {item}" for item in validation)
        _audit(
            bindings,
            "preview_pr_review",
            args,
            result={"staged": len(staged), "anchorable": len(anchorable), "dropped": len(dropped)},
        )
        return "\n".join(lines)

    return host_tool(
        name="preview_pr_review",
        description=persona.host_tool_description("preview_pr_review"),
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        execute=_tool_execute(execute),
    )


def _build_set_issue_labels(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Append labels to the originating issue (or PR)."""

    def execute(args: dict[str, Any]) -> str:
        bindings.require(Capability.LABEL, "set_issue_labels", args)
        if bindings.inbound_is_pr:
            _audit(bindings, "set_issue_labels", args, result={"skipped": "pr_thread"})
            return (
                "no-op: set_issue_labels is not applicable on PR threads — PR labels are "
                "not used for triage. Proceed with the requested change."
            )
        labels = args.get("labels")
        if not isinstance(labels, list) or not labels:
            _raise_command("set_issue_labels requires a non-empty 'labels' array.")
        cleaned = [str(lbl).strip() for lbl in labels if isinstance(lbl, str) and lbl.strip()]
        if not cleaned:
            _raise_command("set_issue_labels requires at least one non-empty label.")
        target_number = _require_issue(bindings).number
        try:
            applied = _run_coro(
                bindings.loop,
                bindings.github.add_issue_labels(bindings.repo.full_name, target_number, cleaned),
            )
        except GitHubError as exc:
            _audit(bindings, "set_issue_labels", args, error=str(exc))
            _raise_command(f"GitHub rejected labels: {exc.status} {exc.message}")
        _audit(bindings, "set_issue_labels", args, result={"labels": list(applied)})
        return f"labels now: {', '.join(applied)}"

    return host_tool(
        name="set_issue_labels",
        description=persona.host_tool_description("set_issue_labels"),
        parameters={
            "type": "object",
            "properties": {
                "labels": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["labels"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# trace:v1 id=impl.host-tools-revise-assessment work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_revise_assessment(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Correct an earlier classification when new evidence contradicts it.

    Triage has to commit to a label before the strongest evidence exists; the
    old no-op on `classify_issue` left no legitimate way to correct it. This
    records the old and new labels plus the evidence, and swaps the mutually
    exclusive primary label on GitHub.
    """

    # trace:v1 id=impl.host-tools-revise-assessment-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        if bindings.inbound_is_pr:
            _audit(bindings, "revise_issue_assessment", args, result={"skipped": "pr_thread"})
            return "no-op: revise_issue_assessment applies to issues, not PR threads."
        existing = bindings.db.get_issue(bindings.issue_key)
        if existing is None or not existing.classification:
            msg = "revise_issue_assessment requires an existing classification; call classify_issue first."
            _audit(bindings, "revise_issue_assessment", args, error=msg)
            _raise_command(msg)
        primary = args.get("primary")
        if primary not in _PRIMARY_TYPES:
            msg = f"revise_issue_assessment 'primary' must be one of {_PRIMARY_TYPES}; got {primary!r}."
            _audit(bindings, "revise_issue_assessment", args, error=msg)
            _raise_command(msg)
        rationale = args.get("rationale")
        evidence = args.get("evidence")
        if not isinstance(rationale, str) or not rationale.strip():
            _raise_command("revise_issue_assessment requires a one-sentence 'rationale'.")
        if not isinstance(evidence, str) or not evidence.strip():
            _raise_command(
                "revise_issue_assessment requires 'evidence': what you observed that contradicts the earlier label."
            )
        old = str(existing.classification)
        if primary == old:
            _audit(bindings, "revise_issue_assessment", args, result={"skipped": "unchanged"})
            return f"no-op: issue #{_require_issue(bindings).number} is already classified as {old!r}."
        number = _require_issue(bindings).number
        try:
            applied = _run_coro(
                bindings.loop,
                bindings.github.add_issue_labels(bindings.repo.full_name, number, [primary, "triaged"]),
            )
        except GitHubError as exc:
            _audit(bindings, "revise_issue_assessment", args, error=str(exc))
            _raise_command(f"GitHub rejected labels: {exc.status} {exc.message}")
        if old in _PRIMARY_TYPES:
            try:
                _run_coro(
                    bindings.loop,
                    bindings.github.remove_issue_label(bindings.repo.full_name, number, old),
                )
            except GitHubError as exc:
                # The correction still stands; a stale label is visible and fixable.
                log.warning(
                    "revise_issue_assessment could not remove the old label",
                    extra={"issue": bindings.issue_key, "label": old, "status": exc.status},
                )
        bindings.db.set_issue_classification(bindings.issue_key, primary)
        _phase(bindings, "classification", f"{old}->{primary}")
        revision_id = bindings.db.record_assessment_revision(
            bindings.issue_key, old_primary=old, new_primary=primary, evidence=evidence
        )
        _audit(
            bindings,
            "revise_issue_assessment",
            args,
            result={"old": old, "new": primary, "revision": revision_id, "labels": list(applied)},
        )
        return (
            f"revised {old} → {primary} (revision {revision_id}); labels applied: {', '.join(applied)}. "
            f"Next: {persona.classify_next_step(primary)}"
        )

    return host_tool(
        name="revise_issue_assessment",
        description=persona.host_tool_description("revise_issue_assessment"),
        parameters={
            "type": "object",
            "properties": {
                "primary": {
                    "type": "string",
                    "enum": list(_PRIMARY_TYPES),
                    "description": persona.host_tool_parameter_description("revise_issue_assessment", "primary"),
                },
                "rationale": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("revise_issue_assessment", "rationale"),
                },
                "evidence": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("revise_issue_assessment", "evidence"),
                },
            },
            "required": ["primary", "rationale", "evidence"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# trace:v1 id=impl.host-tools-classify-issue work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_classify_issue(bindings: ToolBindings) -> HostTool[Any, Any]:
    """Triage step. Pick a primary type, optional priority/functional/provider/platform,
    apply labels on GitHub, persist the primary type in sqlite, and signal which workflow
    branch the agent should follow."""

    # trace:v1 id=impl.host-tools-classify-issue-execute work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def execute(args: dict[str, Any]) -> str:
        existing = bindings.db.get_issue(bindings.issue_key)
        if bindings.inbound_is_pr:
            note = (
                f"no-op: classify_issue is not applicable on PR threads. "
                f"Issue #{_require_issue(bindings).number} is already classified"
            )
            if existing is not None and existing.classification:
                note += f" as {existing.classification!r}"
            note += ". Proceed with the requested change (amend the branch and push, or post a comment)."
            _audit(bindings, "classify_issue", args, result={"skipped": "pr_thread"})
            return note
        if existing is not None and existing.classification:
            _audit(bindings, "classify_issue", args, result={"skipped": "already_classified"})
            return (
                f"no-op: issue #{_require_issue(bindings).number} is already classified as "
                f"{existing.classification!r}. Continue with that workflow; do not re-classify."
            )
        primary = args.get("primary")
        if primary not in _PRIMARY_TYPES:
            msg = f"classify_issue 'primary' must be one of {_PRIMARY_TYPES}; got {primary!r}."
            _audit(bindings, "classify_issue", args, error=msg)
            _raise_command(msg)
        rationale = args.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            msg = "classify_issue requires a one-sentence 'rationale'."
            _audit(bindings, "classify_issue", args, error=msg)
            _raise_command(msg)
        priority = args.get("priority")
        if primary == "bug":
            if priority not in _PRIORITIES:
                msg = f"classify_issue requires 'priority' in {_PRIORITIES} when primary=='bug'."
                _audit(bindings, "classify_issue", args, error=msg)
                _raise_command(msg)
        else:
            # Non-bug primaries: silently drop any priority the model included
            # rather than rejecting the call. Some models (notably gpt-5.5 over
            # OpenAI Completions) treat every property as required and loop
            # forever when a non-empty optional value triggers a hard error.
            priority = None
        branch_slug = args.get("branch_slug")
        if isinstance(branch_slug, str) and branch_slug.strip():
            try:
                branch_slug = validate_branch_slug(branch_slug)
            except ValueError as exc:
                msg = f"classify_issue rejected branch_slug: {exc}"
                _audit(bindings, "classify_issue", args, error=msg)
                _raise_command(msg)
        else:
            branch_slug = None

        labels: list[str] = [primary]
        if primary == "bug" and isinstance(priority, str):
            labels.append(priority)
        for fn in args.get("functional") or ():
            # Unknown functional tags are dropped silently — they aren't worth
            # rejecting the whole classification over.
            if isinstance(fn, str) and fn in _FUNCTIONAL:
                labels.append(fn)
        provider = args.get("provider")
        if isinstance(provider, str) and provider.strip() and provider.startswith("provider:"):
            labels.append("providers")
            labels.append(provider)
        platform = args.get("platform")
        if isinstance(platform, str) and platform in _PLATFORMS:
            labels.append(platform)
        labels.append("triaged")

        renamed_to: str | None = None
        if branch_slug:
            try:
                renamed_to = rename_workspace_branch(
                    bindings.workspace,
                    branch_slug,
                    pr_number=existing.pr_number if existing is not None else None,
                    slot_uid=bindings.slot_uid,
                )
            except ValueError as exc:
                _audit(bindings, "classify_issue", args, error=str(exc))
                _raise_command(f"classify_issue rejected branch_slug: {exc}")
            except GitCommandError as exc:
                _audit(bindings, "classify_issue", args, error=str(exc))
                _raise_command(f"classify_issue could not rename branch: {exc}")
            if renamed_to != bindings.workspace.branch:
                # rename_workspace_branch already mutated workspace.branch on
                # success; this branch is purely defensive — kept so a future
                # refactor of that helper still surfaces the mismatch.
                _raise_command("classify_issue internal: branch rename inconsistent.")
            bindings.db.set_issue_branch(bindings.issue_key, renamed_to)
            # The run token pinned the pre-rename branch at mint time; the
            # proxy re-checks it on every push/PR. Hand it the branch the run
            # is actually on now, or publishing 403s after the work is done.
            if bindings.refresh_run_token is not None:
                try:
                    bindings.refresh_run_token(renamed_to, None)
                except Exception as exc:  # noqa: BLE001 — publishing still works via the run namespace
                    log.warning(
                        "run token refresh after rename failed",
                        extra={"issue": bindings.issue_key, "branch": renamed_to, "err": str(exc)[:200]},
                    )

        try:
            applied = _run_coro(
                bindings.loop,
                bindings.github.add_issue_labels(
                    bindings.repo.full_name,
                    _require_issue(bindings).number,
                    labels,
                ),
            )
        except GitHubError as exc:
            _audit(bindings, "classify_issue", args, error=str(exc))
            _raise_command(f"GitHub rejected labels: {exc.status} {exc.message}")

        bindings.db.set_issue_classification(bindings.issue_key, primary)
        _phase(bindings, "classification", primary)
        _audit(
            bindings,
            "classify_issue",
            args,
            result={
                "primary": primary,
                "labels": list(applied),
                "rationale": rationale,
                "branch": renamed_to,
            },
        )
        # Echo back the workflow the agent should now follow. The persona prompt
        # already describes each branch; the tool result reminds it.
        next_step = persona.classify_next_step(str(primary))
        suffix = f" Branch renamed to `{renamed_to}`." if renamed_to else ""
        return f"classified as {primary}; labels applied: {', '.join(applied)}.{suffix} Next: {next_step}."

    return host_tool(
        name="classify_issue",
        description=persona.host_tool_description("classify_issue"),
        parameters={
            "type": "object",
            "properties": {
                "primary": {
                    "type": "string",
                    "enum": list(_PRIMARY_TYPES),
                    "description": persona.host_tool_parameter_description("classify_issue", "primary"),
                },
                "priority": {
                    "type": "string",
                    "enum": list(_PRIORITIES),
                    "description": persona.host_tool_parameter_description("classify_issue", "priority"),
                },
                "functional": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(_FUNCTIONAL)},
                    "description": persona.host_tool_parameter_description("classify_issue", "functional"),
                },
                "provider": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("classify_issue", "provider"),
                },
                "platform": {
                    "type": "string",
                    "enum": list(_PLATFORMS),
                    "description": persona.host_tool_parameter_description("classify_issue", "platform"),
                },
                "rationale": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("classify_issue", "rationale"),
                },
                "branch_slug": {
                    "type": "string",
                    "description": persona.host_tool_parameter_description("classify_issue", "branch_slug"),
                },
            },
            "required": ["primary", "rationale"],
            "additionalProperties": False,
        },
        execute=_tool_execute(execute),
    )


# trace:v1 id=impl.capability-gated-tools work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def build(bindings: ToolBindings) -> tuple[HostTool[Any, Any], ...]:
    """Return the capability-gated host tools for one task's run.

    Security wins over prompt-cache warmth: a tool the run is not authorized
    for is never exposed, not merely described as off-limits. Every exposed
    side-effect tool still enforces its capability again at execution time.
    """
    caps = bindings.capabilities
    tools: list[HostTool[Any, Any]] = [
        _build_fetch_thread(bindings),
        _build_search_issues(bindings),
        _build_search_commits(bindings),
        _build_abort_task(bindings),
    ]
    if Capability.COMMENT in caps:
        tools.append(_build_post_comment(bindings))
        tools.append(_build_close_duplicate(bindings))
        if bindings.inbound_is_pr:
            tools.append(_build_reply_review_comment(bindings))
            tools.append(_build_resolve_review_thread(bindings))
    if Capability.LABEL in caps:
        tools += [
            _build_classify_issue(bindings),
            _build_revise_assessment(bindings),
            _build_set_issue_labels(bindings),
        ]
    if Capability.REVIEW_PR in caps:
        tools += [
            _build_fetch_pr(bindings),
            _build_classify_pr(bindings),
            _build_pr_review_comment(bindings),
            _build_list_staged(bindings),
            _build_get_staged(bindings),
            _build_update_staged(bindings),
            _build_unstage(bindings),
            _build_clear_staged(bindings),
            _build_preview(bindings),
            _build_submit_pr_review(bindings),
        ]
    if Capability.PUSH_BRANCH in caps:
        tools.append(_build_push_branch(bindings))
    if Capability.OPEN_PR in caps:
        tools.append(_build_open_pr(bindings))
    if Capability.REQUEST_REVIEW in caps:
        tools.append(_build_request_review(bindings))
    if Capability.MERGE_PR in caps:
        tools.append(_build_merge_pr(bindings))
    if Capability.CREATE_ISSUE in caps:
        tools.append(_build_create_issue(bindings))
    if Capability.REPORT_UPSTREAM in caps:
        tools.append(_build_report_pain_point(bindings))
        tools.append(_build_record_solution(bindings))
    if Capability.READ_GITHUB in caps:
        tools += [_build_release_ci_status(bindings), _build_release_job_log(bindings)]
    if Capability.UPDATE_DEFAULT_BRANCH in caps and Capability.MOVE_RELEASE_TAG in caps:
        tools.append(_build_release_retag(bindings))
    if Capability.EDIT_WORKTREE in caps:
        tools += [_build_repro_record(bindings), _build_run_reproduction(bindings), _build_mark_unable(bindings)]
    return tuple(_track_entry(bindings, tool) for tool in tools)


def _track_entry(bindings: ToolBindings, tool: HostTool[Any, Any]) -> HostTool[Any, Any]:
    """Record each call id that reaches `execute()` in `bindings.entered_tool_calls`."""
    inner = tool.execute

    def execute(args: Any, ctx: HostToolContext[Any]) -> Any:
        bindings.entered_tool_calls.add(ctx.tool_call_id)
        return inner(args, ctx)

    return replace(tool, execute=execute)


__all__ = ["AbortController", "ReleaseToolContext", "ToolBindings", "build"]
