"""Per-task RpcClient driver.

The orchestrator calls `run_task(...)` from within an asyncio loop. The
function spins up `RpcClient` on a worker thread, drives the kickoff/follow-up
prompt, and returns when the agent emits `agent_end`.

Host tools call back into the orchestrator's GitHub client and DB. Because the
RpcClient runs in its own subprocess and the host-tool callbacks are dispatched
on the RpcClient's stdout-reader thread, the callbacks block until coroutines
scheduled onto the parent loop complete (`asyncio.run_coroutine_threadsafe`).
"""

from __future__ import annotations

import asyncio
import grp
import hashlib
import json
import logging
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from omp_rpc import (
    HostToolCompletedEvent,
    MessageUpdateEvent,
    RpcClient,
    RpcError,
    RpcProcessExitError,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
)

from carter_omp import host_tools, org_tools, persona, pragmas, upstream_watch
from carter_omp.cancellation import register_cancel_hook, unregister_cancel_hook
from carter_omp.capabilities import OMP_BUILTIN_TOOLS, capabilities_for
from carter_omp.config import Settings
from carter_omp.db import Database, issue_key
from carter_omp.git_ops import DirtyState, inspect_dirty_state
from carter_omp.github_backend import GitHubBackend
from carter_omp.github_client import CommentInfo, IssueInfo, PullRequestInfo, RepoInfo
from carter_omp.host_tools import AbortController, ReleaseToolContext, ToolBindings, _git_identity_env
from carter_omp.issue_index import duplicate_candidates
from carter_omp.natives_cache import NativesCache
from carter_omp.natives_cache import compute_key as natives_compute_key
from carter_omp.pr_followup import PrFollowupWork
from carter_omp.sandbox import GitTransport, Workspace, _prepare_slot_runtime_env, _safe_directory_env

log = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class ReleaseTaskContext:
    """Release verdict and failure context supplied to an agent round."""

    tag: str
    version: str
    round: int
    max_rounds: int
    head_sha: str
    default_branch: str
    failures_text: str
    run_urls: tuple[str, ...]


@dataclass(slots=True)
class TaskInputs:
    """Common context shared by every task type."""

    settings: Settings
    db: Database
    github: GitHubBackend
    git_transport: GitTransport
    repo: RepoInfo
    workspace: Workspace
    delivery_id: str
    attempts: int = 0
    slot_uid: int | None = None
    natives_cache: NativesCache | None = None
    issue: IssueInfo | None = None
    release: ReleaseTaskContext | None = None
    trigger: object | None = None


# trace:v1 id=impl.worker-thread-message work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
@dataclass(slots=True, frozen=True)
class ThreadMessage:
    """One entry in the conversation a directive carries to the agent."""

    kind: str  # issue_body | pr_body | comment | review_comment | review
    author: str
    body: str
    created_at: str
    path: str | None = None  # review_comment only
    line: int | None = None  # review_comment only
    state: str | None = None  # review only (APPROVED / CHANGES_REQUESTED / COMMENTED)
    updated_at: str = ""


@dataclass(slots=True, frozen=True)
class DirectiveInfo:
    """A maintainer's `@bot` mention captured as an authoritative instruction.

    `thread` is the full conversation context (issue/PR body + every prior
    comment + every review) up to the moment the directive fired.
    """

    body: str
    author: str
    thread: tuple[ThreadMessage, ...] = ()
    pragmas: tuple[tuple[str, str], ...] = ()
    authorizes_impl: bool = False


def _resolve_pragma_overrides(
    directive: DirectiveInfo | None,
    settings: Settings,
) -> tuple[str | None, pragmas.ThinkingLevel | None]:
    """Return `(model_override, thinking_override)` for the current directive.

    `None` for either means "no override, use the settings default". Aliases
    that don't match anything in the pool / level set are dropped (caller logs
    the discard at the callsite that has access to issue_key).
    """
    if directive is None or not directive.pragmas:
        return None, None
    model_value = pragmas.pragma_value(directive.pragmas, "model")
    thinking_value = pragmas.pragma_value(directive.pragmas, "thinking")
    model_override = pragmas.resolve_model_alias(model_value, settings.model_pool) if model_value else None
    thinking_override = pragmas.resolve_thinking_level(thinking_value) if thinking_value else None
    return model_override, thinking_override


_SCRUBBED_ENV_KEYS: tuple[str, ...] = (
    # Secrets that MUST NOT reach the agent subprocess; an agent with the
    # `bash` tool could otherwise `printenv` them out of carter-omp's env.
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITHUB_APP_PRIVATE_KEY",
    "GITHUB_APP_CLIENT_SECRET",
    "GITHUB_WEBHOOK_SECRET",
    "CARTER_OMP_REPLAY_TOKEN",
    "CARTER_OMP_GH_PROXY_HMAC_KEY",
    "CARTER_OMP_GITHUB_APP_PRIVATE_KEY",
    "SSH_AUTH_SOCK",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "AZURE_CLIENT_SECRET",
    # NOTE: OPENCODE_API_KEY is intentionally NOT scrubbed: with no host-side
    # auth gateway, it is the agent OMP's provider credential (see compose).
    # OPENROUTER_API_KEY is the same for the cross-provider fallback chain.
)

# Prefixes scrubbed dynamically (cloud credential families).
_SCRUBBED_ENV_PREFIXES: tuple[str, ...] = ("AWS_", "GCP_", "AZURE_", "GOOGLE_")

_AGENT_HOME = Path("/srv/agent-home")
# Generated OMP overlay (`--config`), deliberately OUTSIDE the staged agent home.
# `_stage_agent_home` wipes `<home>/.omp/agent` and re-copies the (often empty)
# stage directory on every run start, so an overlay written there was deleted
# mid-flight by a *concurrent* run's staging and the child died with
# "Config overlay not found" (a wasted attempt on carter-omp#17, 2026-10-07).
# The content is deployment-wide (`settings.fallback_models`), so one stable,
# world-readable file is both race-free and correct.
_FALLBACK_OVERLAY_PATH = Path("/srv/carter-omp-fallback.yml")
_AGENT_HOME_STAGE = Path("/srv/agent-home-stage")
# Shims the image installs for the agent only (see `_build_extra_env`); it is
# deliberately not writable by a run, so a run cannot replace the shim itself.
_AGENT_BIN_DIR = "/opt/agent-bin"


# trace:exempt reason=internal-detail
def _stage_agent_home() -> None:
    """Copy late-appearing staged agent config into the runtime HOME."""
    if not _AGENT_HOME_STAGE.exists():
        return

    for rel in (Path(".agent"), Path(".omp/agent")):
        src = _AGENT_HOME_STAGE / rel
        if not src.exists():
            continue

        dst = _AGENT_HOME / rel
        try:
            if os.path.lexists(dst):
                if dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst, dirs_exist_ok=True)
        except OSError as exc:
            log.warning("Failed to stage agent home path %s: %s", rel, exc)

    if not _AGENT_HOME.exists():
        return

    chown_to_root = os.geteuid() == 0
    for root, dirs, files in os.walk(_AGENT_HOME):
        root_path = Path(root)
        if root_path == _AGENT_HOME / ".omp":
            # ~/.omp/run is slot-writable daemon presence state, not template
            # config; keep it out of the read-only normalization below.
            # ~/.omp/profiles is the same class: omp creates per-profile
            # state dirs (sessions, MCP sockets) as the slot user at startup,
            # and root-owning them here EACCES-crashes the child (#391-393).
            dirs[:] = [d for d in dirs if d not in ("run", "profiles")]
        try:
            root_path.chmod(0o755)
            if chown_to_root:
                os.chown(root_path, 0, 0)
        except OSError as exc:
            log.warning("Failed to normalize agent home directory %s: %s", root_path, exc)

        for name in dirs:
            path = root_path / name
            try:
                path.chmod(0o755)
                if chown_to_root:
                    os.chown(path, 0, 0)
            except OSError as exc:
                log.warning("Failed to normalize agent home directory %s: %s", path, exc)

        for name in files:
            path = root_path / name
            try:
                path.chmod(0o644)
                if chown_to_root:
                    os.chown(path, 0, 0)
            except OSError as exc:
                log.warning("Failed to normalize agent home file %s: %s", path, exc)


# trace:v1 id=impl.worker-slot-writable work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _slot_writable_tree(path: Path) -> None:
    """Chown a tree to group `omp`, dirs setgid+group-writable, files group-writable.

    Shared by the run-dir/profiles-dir ensures and the per-run mcp.json
    write: the orchestrator runs as root and creates these paths, but the
    omp child runs as the slot user. Without group ownership the slot user
    gets EACCES on first write (profiles: all of #391/#392/#393, RPC exit 1).
    No-op when not root or when the `omp` group is absent (local dev).
    """
    if os.geteuid() != 0:
        return
    try:
        gid = grp.getgrnam("omp").gr_gid
    except KeyError:
        return
    try:
        start = path if path.is_dir() else path.parent
        start.mkdir(parents=True, exist_ok=True)
        for root, dirs, files in os.walk(start):
            root_path = Path(root)
            os.chown(root_path, -1, gid)
            root_path.chmod(0o2770)
            for name in dirs + files:
                child = root_path / name
                if child.is_dir() and not child.is_symlink():
                    os.chown(child, -1, gid)
                    child.chmod(0o2770)
                elif child.is_file():
                    os.chown(child, -1, gid)
                    child.chmod(0o660)
    except OSError as exc:
        log.warning("Failed to prepare slot-writable tree %s: %s", path, exc)


# trace:v1 id=impl.worker-run-dir work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _ensure_agent_run_dir() -> None:
    """Keep ``~/.omp/run`` writable by every sandbox slot.

    omp registers daemon project presence under ``~/.omp/run`` at startup,
    nesting per-project dirs (``daemons/<hash>/clients``) that any slot user
    must be able to create or enter regardless of which slot made them first.
    The tree stays group ``omp``, setgid, group-writable; slot subprocesses
    spawn with umask 0002 so their entries inherit group write.
    """
    _slot_writable_tree(_AGENT_HOME / ".omp" / "run")


# trace:v1 id=impl.worker-profiles-dir work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _ensure_agent_profiles_dir() -> None:
    """Keep ``~/.omp/profiles`` writable by every sandbox slot.

    `--profile <name>` makes omp create its state tree
    (``profiles/<name>/agent/{sessions,mcp sockets,...}``) as the slot user
    at startup. The agent home is otherwise root-owned read-only, so without
    this the child dies with EACCES `mkdir profiles` before the first tool
    call (all of #391/#392/#393, attempts=3, RPC exit 1). Same group/setgid
    shape as `_ensure_agent_run_dir`; the staging normalization above
    explicitly skips `profiles` so the two never fight.
    """
    _slot_writable_tree(_AGENT_HOME / ".omp" / "profiles")


_ORG_MCP_PROFILE_PREFIX = "carter-omp-org-"
# Per-run generated `mcp.json` lives beside the fallback overlay: outside the
# staged agent home (wiped per run) and outside the repo worktree (the push
# gates would see it as dirt). Profiles keep concurrent orgs isolated.
_ORG_MCP_DIR = Path("/srv/carter-omp-org-mcp")


# trace:v1 id=impl.worker-org-tools-launch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def _org_tool_launch(settings: Settings, repo_full_name: str) -> tuple[dict[str, str], tuple[str, ...], str]:
    """Resolve org-scoped tools for this run: env overlay, omp args, prompt.

    Returns `(env_overlay, extra_argv, prompt_section)`. All empty when the
    feature is off or no tool serves this repo's owner. Secrets flow as env
    vars only — the generated `mcp.json` carries server commands, never
    credentials (the MCP stdio child inherits the omp subprocess env).
    """
    empty: tuple[dict[str, str], tuple[str, ...], str] = ({}, (), "")
    owner = repo_full_name.split("/", 1)[0] if "/" in repo_full_name else ""
    if not owner:
        return empty
    try:
        catalog = org_tools.load_catalog(settings.org_tools_file)
    except ValueError as exc:
        log.warning("org tools misconfigured, running without them", extra={"err": str(exc)[:200]})
        return empty
    matched = catalog.for_owner(owner)
    profile = _ORG_MCP_PROFILE_PREFIX + "".join(c if c.isalnum() or c == "-" else "-" for c in owner.lower())
    profile_mcp = _AGENT_HOME / ".omp" / "profiles" / profile / "agent" / "mcp.json"
    if not matched:
        # No tools for this owner: remove a stale mcp.json from a previous
        # config so the profile stops serving removed servers, then run bare.
        if profile_mcp.is_file():
            try:
                profile_mcp.unlink()
            except OSError:
                pass
        return empty
    env_overlay = catalog.forwarded_env(owner)
    argv: list[str] = []
    # One omp profile per owner: `~/.omp/profiles/<name>/agent/mcp.json` is
    # the MCP discovery point omp actually reads (verified against the
    # binary), so concurrent runs for different orgs never share servers.
    # `_ensure_agent_profiles_dir` (via `_build_extra_env`) guarantees the
    # tree is slot-writable before the child starts; without it omp dies
    # with EACCES `mkdir profiles` (all of #391/#392/#393, RPC exit 1).
    mcp_path = org_tools.write_run_mcp_json(catalog, owner, profile_mcp)
    if mcp_path is not None:
        _slot_writable_tree(profile_mcp)
        argv += ["--profile", profile]
    elif profile_mcp.is_file():
        try:
            profile_mcp.unlink()
        except OSError:
            pass
    skill_dirs = sorted({s for tool in matched for s in tool.skills})
    overlay_path = _write_org_tools_overlay(skill_dirs)
    if overlay_path is not None:
        argv += ["--config", str(overlay_path)]
    names = ",".join(t.name for t in matched)
    log.info("org tools active", extra={"owner": owner, "tools": names, "profile": profile})
    return env_overlay, tuple(argv), catalog.prompt_section(owner)


# trace:v1 id=impl.worker-blank-org-tool-env work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def _blank_org_tool_env(settings: Settings) -> dict[str, str]:
    """Mask every org tool's secret; the child otherwise inherits them from us.

    A broken catalog raises: a port run must not start with the secrets exposed.
    """
    catalog = org_tools.load_catalog(settings.org_tools_file)
    return {key: "" for tool in catalog.tools for key in tool.env}


# trace:v1 id=impl.worker-org-tools-overlay work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def _write_org_tools_overlay(skill_dirs: list[str]) -> Path | None:
    """Materialize the per-run omp `--config` overlay for org skills.

    `skills.customDirectories` points omp at the vendored skill dirs; the
    file lives next to the fallback overlay (stable, world-readable, outside
    the wiped agent home). None when there is nothing to stage.
    """
    from importlib import resources

    resolved: list[str] = []
    for name in skill_dirs:
        if "/" in name or name.startswith("."):
            continue
        try:
            path = resources.files("carter_omp") / "skills" / name
            if path.is_dir() and (path / "SKILL.md").is_file():
                resolved.append(str(path))
        except (OSError, TypeError):
            continue
    if not resolved:
        return None
    quoted = ", ".join(f'"{p}"' for p in resolved)
    body = (
        "# Generated by carter-omp from org_tools.toml (per-run org skills).\n"
        "skills:\n"
        f"  customDirectories: [{quoted}]\n"
        # Cold `npx` MCP servers need longer than the 250ms default to start;
        # without this the first run after a deploy drops every org server.
        "mcp:\n"
        "  startupTimeoutMs: 30000\n"
    )
    # Content-addressed: two concurrent runs with different org skills must
    # never share one mutable file (the old fixed name let run B overwrite the
    # overlay run A had already passed to omp).
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
    path = _ORG_MCP_DIR / f"org-skills-{digest}.yml"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.is_file() or path.read_text(encoding="utf-8") != body:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(body, encoding="utf-8")
            tmp.chmod(0o644)
            tmp.replace(path)
    except OSError as exc:
        log.warning("org skills overlay unwritable", extra={"path": str(path), "err": str(exc)[:160]})
        return None
    return path


# trace:v1 id=impl.worker-omp-overlay work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _write_omp_overlay(settings: Settings) -> Path | None:
    """Materialize the operator-level OMP `--config` overlay.

    Covers the knobs that must reach every run:

    - `retry.fallbackChains.default` when `CARTER_OMP_FALLBACK_MODEL` is set;
      OMP walks it when a turn's model fails with a retryable provider error
      (dead provider, quota exhaustion), and `default` catches every active
      model whatever the pool or a pragma picked.
    - `web_search.enabled` when search is turned off.
    - `modelRoles.web` when `CARTER_OMP_WEB_SEARCH_MODEL` pins a provider
      (`web/brave`, `web/exa`, …).

    Returns the overlay path, or None when nothing is configured/unwritable.

    Written to `_FALLBACK_OVERLAY_PATH` (see the constant): the staged agent
    home is wiped per run, so the overlay must live outside it.
    """
    sections: list[str] = []
    if settings.fallback_models:
        rendered = ", ".join(json.dumps(selector) for selector in settings.fallback_models)
        sections.append(f"retry:\n  fallbackChains:\n    default: [{rendered}]\n")
    if not settings.web_search_enabled:
        sections.append("web_search:\n  enabled: false\n")
    web_model = settings.web_search_model.strip()
    if web_model:
        sections.append("modelRoles:\n  web: " + json.dumps(web_model) + "\n")
    if not sections:
        return None
    body = "# Generated by carter-omp from CARTER_OMP_* settings.\n# OMP overlay (`--config`).\n" + "\n".join(sections)
    path = _FALLBACK_OVERLAY_PATH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_text(encoding="utf-8") != body:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(body, encoding="utf-8")
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
    except OSError as exc:
        log.warning("omp overlay unwritable", extra={"path": str(path), "err": str(exc)[:160]})
        return None
    return path


# trace:v1 id=impl.worker-write-rules-file work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def _write_rules_file(workspace: Workspace, rules_text: str) -> Path | None:
    """Write the fresh RULES.md copy into the workspace's context workdir.

    OMP runs with cwd inside the repository worktree, so writing `.omp/RULES.md`
    there would dirty the tree; the same text is also appended to the system
    prompt on every launch/resume. This copy preserves the per-run rule artifact
    in the context workdir without polluting the repository.
    """
    path = workspace.context_dir / "RULES.md"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(rules_text.rstrip() + "\n", encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("rules context file unwritable", extra={"path": str(path), "err": str(exc)[:160]})
        return None
    return path


# trace:v1 id=impl.worker-agent-env work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_extra_env(settings: Settings) -> dict[str, str]:
    """Build the env overlay passed to the omp subprocess.

    `omp_rpc` merges this dict on top of `os.environ`, so overlaying empty
    strings for the sensitive keys is what actually masks them in the
    child — `del` on the parent's env would not help us here.
    """
    _stage_agent_home()
    _ensure_agent_run_dir()
    _ensure_agent_profiles_dir()
    env = dict.fromkeys(_SCRUBBED_ENV_KEYS, "")
    for key in os.environ:
        if key.startswith(_SCRUBBED_ENV_PREFIXES):
            env[key] = ""
    # Usage attribution: the pi-native gateway transport forwards this label
    # (x-omp-app) so broker-side per-client burn tracking shows `carter_omp`
    # instead of an anonymous gateway client.
    env["OMP_APP_NAME"] = "carter_omp"
    # Keyed web search: forward only the configured provider variables that
    # are actually set. OMP reads them from the process env; an unset key
    # simply leaves that provider unavailable.
    for key in settings.web_search_env:
        value = os.environ.get(key, "")
        if value:
            env[key] = value
    # Repo lifecycle scripts must not touch SHARED git metadata: husky's
    # `prepare` runs `git config core.hooksPath`, which rewrites the pool's
    # `.git/config` as the invoking slot's uid:gid and locks every other slot
    # out of that repo mid-run (`fatal: unable to access '.git/config'`).
    # Git hooks are useless in a sandboxed worktree anyway.
    env["HUSKY"] = "0"
    env["HUSKY_SKIP_INSTALL"] = "1"
    # omp's bash tool allocates a PTY by default. In this harness the child
    # occasionally dies mid-turn with `EPIPE: broken pipe, write` from Bun's
    # stream teardown (observed right after bash/edit tool calls, exit 1, no
    # cancel or timeout involved), which fails the event and re-runs the whole
    # task. Nothing here is interactive, so run bash without a PTY — omp's own
    # escape hatch for non-interactive/daemon contexts.
    env["PI_NO_PTY"] = "1"
    # Package managers are installed by the image (corepack enabled at build
    # time). A repo script that calls `corepack enable` would otherwise fail on
    # the root-owned Node bin dir with EACCES and detour the whole run
    # (autolight#7 lost minutes to it), so a shim on the agent's PATH turns that
    # subcommand into a no-op; everything else reaches the real binary.
    env["PATH"] = f"{_AGENT_BIN_DIR}:{os.environ.get('PATH', '')}"
    if _AGENT_HOME.is_dir():
        env["HOME"] = str(_AGENT_HOME)
    return env


_TERMINAL_TRIAGE_TOOLS: frozenset[str] = frozenset({"gh_open_pr", "mark_unable_to_reproduce", "abort_task"})
_TERMINAL_REVIEW_TOOLS: frozenset[str] = frozenset({"submit_pr_review", "abort_task"})
_TERMINAL_RELEASE_TOOLS: frozenset[str] = frozenset({"release_retag", "abort_task"})
# A mention's deliverable *is* the reply: without it the human is left with a
# run that consumed tokens and said nothing (see the 2026-10-07 run on
# personal_website#64, which ended after todo/bash calls with no comment).
_TERMINAL_COMMENT_TOOLS: frozenset[str] = frozenset(
    {"gh_post_comment", "gh_reply_review_comment", "gh_resolve_review_thread", "abort_task"}
)
_PR_REQUIRING_CLASSIFICATIONS: frozenset[str] = frozenset({"bug", "documentation"})


def _task_timeout(settings: Settings, task_kind: str) -> float:
    """Return the turn timeout for a task kind."""
    return settings.release_task_timeout_seconds if task_kind == "handle_release_ci" else settings.task_timeout_seconds


# trace:v1 id=impl.worker-terminal-action-reached work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _terminal_action_reached(*, task_kind: str, tools_called: set[str]) -> bool:
    """True iff the task's terminal host tool completed during this run."""
    if task_kind == "review_pr":
        return bool(tools_called & _TERMINAL_REVIEW_TOOLS)
    if task_kind == "handle_release_ci":
        return bool(tools_called & _TERMINAL_RELEASE_TOOLS)
    if task_kind == "handle_comment":
        return bool(tools_called & _TERMINAL_COMMENT_TOOLS)
    if task_kind == "handle_pr_followup":
        return bool(tools_called & (_TERMINAL_COMMENT_TOOLS | {"gh_merge_pr"}))
    if task_kind == "triage_issue":
        return bool(tools_called & _TERMINAL_TRIAGE_TOOLS)
    return False


# trace:v1 id=impl.worker-needs-completion-reminder work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _needs_completion_reminder(
    *,
    task_kind: str,
    inputs: TaskInputs,
    bindings: ToolBindings,
    tools_called: set[str],
) -> bool:
    """True iff a task turn ended before reaching its terminal tool."""
    if bindings.abort is not None and bindings.abort.triggered:
        return False
    if task_kind == "review_pr":
        return not (tools_called & _TERMINAL_REVIEW_TOOLS)
    if task_kind == "handle_release_ci":
        return not (tools_called & _TERMINAL_RELEASE_TOOLS)
    if task_kind == "handle_comment":
        return not (tools_called & _TERMINAL_COMMENT_TOOLS)
    if task_kind == "handle_pr_followup":
        return not (tools_called & (_TERMINAL_COMMENT_TOOLS | {"gh_merge_pr"}))
    if task_kind != "triage_issue":
        return False
    row = inputs.db.get_issue(bindings.issue_key)
    if row is None or row.classification not in _PR_REQUIRING_CLASSIFICATIONS:
        return False
    return not (tools_called & _TERMINAL_TRIAGE_TOOLS)


def _probe_workspace_dirty(workspace: Workspace, slot_uid: int | None) -> DirtyState:
    """Return the workspace's dirty state, swallowing inspection errors.

    `inspect_dirty_state` already swallows individual git failures, but the
    function itself can still raise if e.g. the workspace was wiped between
    `_drive_turn` and the post-turn check. The reminder loop treats any
    exception as "clean enough" so a corrupted workspace doesn't pin the
    agent in a reminder loop.
    """
    try:
        return inspect_dirty_state(
            workspace.repo_dir,
            slot_uid=slot_uid,
            safe_directory=workspace.repo_dir,
        )
    except Exception as exc:  # noqa: BLE001 — the probe must not raise into the turn
        log.warning("workspace dirty probe failed; treating state as unknown", extra={"error": str(exc)})
        return DirtyState(
            uncommitted=0,
            unpushed=0,
            summary="workspace state unknown: git inspection failed; keep the workspace and report the failure",
            unknown=True,
        )


# trace:v1 id=impl.worker-drive-turn work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _drive_turn(
    client: RpcClient,
    initial_prompt: str,
    *,
    task_kind: str,
    inputs: TaskInputs,
    bindings: ToolBindings,
    tools_called: set[str],
) -> Any:
    """Run the initial prompt and, if the agent stopped early, send reminders.

    Returns the final `Turn` (last `prompt_and_wait` result), or `None` when
    the agent intentionally pulled the plug via `abort_task`.
    """
    settings = inputs.settings
    max_reminders = settings.task_completion_max_reminders

    def _run(prompt: str) -> Any:
        try:
            turn = client.prompt_and_wait(prompt, timeout=_task_timeout(settings, task_kind))
            result = getattr(turn, "result", None)
            if result is not None and not result.session_settled:
                # OMP 19.x yields while background work is pending (e.g. an
                # auto-backgrounded cargo build) and resumes the session when
                # the job result arrives. Wait for that follow-up run to drain
                # before judging completion or sending a reminder.
                client.wait_for_settled(timeout=_task_timeout(settings, task_kind))
            return turn
        except (RpcError, RpcProcessExitError):
            # Did the agent intentionally pull the plug via `abort_task`?
            # If so, swallow — the abort path is a clean exit, not a
            # failure that should surface in the dashboard or trigger
            # a comment to the reporter. Anything else propagates.
            if bindings.abort is not None and bindings.abort.triggered:
                log.info(
                    "rpc_aborted_by_tool",
                    extra={"issue": bindings.issue_key, "task": task_kind, "reason": bindings.abort.reason},
                )
                return None
            raise

    turn = _run(initial_prompt)
    if turn is None:
        return None

    reminders_used = 0
    while reminders_used < max_reminders:
        needs_completion = _needs_completion_reminder(
            task_kind=task_kind, inputs=inputs, bindings=bindings, tools_called=tools_called
        )
        if not needs_completion:
            if task_kind == "review_pr":
                break
            if getattr(bindings, "review_mode", False):
                # Review worktrees are read-only: push/PR tools refuse by
                # design and the next refresh discards leftover state, so a
                # push-demanding reminder is an unachievable gate (#44).
                break
            dirty = _probe_workspace_dirty(inputs.workspace, inputs.slot_uid)
            if not dirty.is_dirty:
                break
        reminders_used += 1
        if needs_completion:
            log.warning(
                "rpc_completion_reminder",
                extra={
                    "issue": bindings.issue_key,
                    "task": task_kind,
                    "attempt": reminders_used,
                    "max": max_reminders,
                },
            )
            if task_kind == "handle_release_ci":
                assert inputs.release is not None
                reminder = persona.followup_release(
                    repo=inputs.repo,
                    release=inputs.release,
                    workspace=inputs.workspace,
                )
            elif task_kind == "review_pr":
                assert inputs.issue is not None
                reminder = persona.review_completion_reminder(
                    repo=inputs.repo,
                    issue=inputs.issue,
                    workspace=inputs.workspace,
                )
            elif task_kind in ("handle_comment", "handle_pr_followup"):
                assert inputs.issue is not None
                reminder = persona.comment_completion_reminder(
                    repo=inputs.repo,
                    issue=inputs.issue,
                    workspace=inputs.workspace,
                )
            else:
                assert inputs.issue is not None
                reminder = persona.completion_reminder(
                    repo=inputs.repo,
                    issue=inputs.issue,
                    workspace=inputs.workspace,
                )
        else:
            assert dirty is not None
            log.warning(
                "rpc_dirty_state_reminder",
                extra={
                    "issue": bindings.issue_key,
                    "task": task_kind,
                    "attempt": reminders_used,
                    "max": max_reminders,
                    "uncommitted": dirty.uncommitted,
                    "unpushed": dirty.unpushed,
                },
            )
            if task_kind == "handle_release_ci":
                assert inputs.release is not None
                reminder = persona.followup_release(
                    repo=inputs.repo,
                    release=inputs.release,
                    workspace=inputs.workspace,
                )
            else:
                assert inputs.issue is not None
                reminder = persona.dirty_state_reminder(
                    repo=inputs.repo,
                    issue=inputs.issue,
                    workspace=inputs.workspace,
                    dirty=dirty,
                )
        next_turn = _run(reminder)
        if next_turn is None:
            return None
        turn = next_turn

    if reminders_used and _needs_completion_reminder(
        task_kind=task_kind, inputs=inputs, bindings=bindings, tools_called=tools_called
    ):
        log.warning(
            "rpc_completion_unfinished",
            extra={
                "issue": bindings.issue_key,
                "task": task_kind,
                "reminders": reminders_used,
                "tools_called": sorted(tools_called),
            },
        )
        # The model stopping is not the task being done. Preserve an actionable
        # incomplete state instead of letting the queue mark this `done`
        # (audit 2): the next human/dashboard view must show it unfinished.
        inputs.db.mark_event(
            inputs.delivery_id,
            "failed",
            error=(
                f"incomplete: {task_kind} ended without a terminal action after "
                f"{reminders_used} reminder(s); tools_called={sorted(tools_called)}"
            ),
        )
    if reminders_used and task_kind != "review_pr":
        final_dirty = _probe_workspace_dirty(inputs.workspace, inputs.slot_uid)
        if final_dirty.is_dirty:
            log.warning(
                "rpc_dirty_state_unfinished",
                extra={
                    "issue": bindings.issue_key,
                    "task": task_kind,
                    "reminders": reminders_used,
                    "uncommitted": final_dirty.uncommitted,
                    "unpushed": final_dirty.unpushed,
                    "unknown": final_dirty.unknown,
                },
            )
            inputs.db.mark_event(
                inputs.delivery_id,
                "failed",
                error=f"incomplete: workspace still dirty after reminders ({final_dirty.summary or 'uncommitted or unpushed work'})",
            )
    return turn


def _has_prior_session(session_dir: Path) -> bool:
    """Return True iff `session_dir` already contains an omp JSONL transcript.

    pi's `coding-agent` writes one `*.jsonl` per session into `--session-dir`.
    The presence of any such file is the signal that `--continue` will pick
    up the most recent transcript (`SessionManager.continueRecent`) rather
    than starting fresh.
    """
    try:
        return any(session_dir.glob("*.jsonl"))
    except OSError:
        return False


# trace:v1 id=impl.worker-run-token-ttl work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _run_token_ttl(settings: Settings) -> int:
    """Seconds a per-run proxy token must stay valid.

    The token is minted once per run and used by every mutation in it, so it
    has to outlive the whole task budget — not one round-trip. An expired
    token 401s every push/comment/PR for the rest of the run, which is how a
    run can end with the work committed and nothing published.
    """
    return int(
        max(settings.task_timeout_seconds, settings.release_task_timeout_seconds)
        + settings.task_timeout_hard_grace_seconds
        + 300.0
    )


# trace:v1 id=impl.worker-attach-token work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
class _TokenBindings(Protocol):
    """What the run-token mint reads; it re-scopes clients via `object.__setattr__`."""

    @property
    def github(self) -> object: ...

    @property
    def git_transport(self) -> object: ...


# trace:v1 id=impl.worker-attach-run-token work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _attach_run_token(inputs: TaskInputs, bindings: _TokenBindings) -> None:
    """Mint a per-run proxy token and scope the GitHub client to it.

    ToolBindings is frozen, so the scoped clients are attached via
    object.__setattr__. Without a TriggerContext (legacy/manual paths) the
    shared HMAC-only clients are left untouched.

    The mint happens *before* the agent runs, but the run's identity does not
    exist yet: `classify_issue(branch_slug=…)` renames the workspace branch and
    the run opens its own PR later. The proxy pins both, so a token minted once
    would 403 the run's own push/PR/review-request (issue #14). `bindings
    .refresh_run_token` re-mints from the live branch/PR and re-scopes both
    clients; the tools that change either call it.
    """
    from carter_omp.github_events import TriggerContext
    from carter_omp.proxy_client import GitHubProxyClient, ProxyGitTransport
    from carter_omp.run_token import mint_run_token

    trigger = inputs.trigger
    if not isinstance(trigger, TriggerContext):
        return
    key = inputs.settings.github_proxy_hmac_key
    if key is None:
        return
    # A PR-triggered run works the originating issue's workspace (the proxy
    # pins `gh_push_branch` to the workspace thread), but the trigger above
    # only carries the PR number — a token minted from the trigger alone
    # 403s the run's own push/comment with `run token thread mismatch`
    # (carter-omp#70). Bind both threads when the run resolved back to an
    # originating issue; the proxy already accepts either bound thread.
    issue_thread = inputs.issue.number if inputs.issue is not None else None
    pr_thread = trigger.pull_request_number
    secret = key.get_secret_value().encode("utf-8")
    capabilities = frozenset(c.value for c in trigger.capabilities)
    ttl_seconds = _run_token_ttl(inputs.settings)
    # Live claims, not a snapshot: `refresh` mutates these and re-mints.
    claims: dict[str, str | int | None] = {
        "branch": inputs.workspace.branch,
        "pull_request": pr_thread,
        "issue": issue_thread,
    }

    # trace:v1 id=impl.worker-run-token-apply work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def _apply(token: str) -> None:
        if isinstance(inputs.github, GitHubProxyClient):
            object.__setattr__(bindings, "github", inputs.github.with_run_token(token))
        if isinstance(inputs.git_transport, ProxyGitTransport):
            object.__setattr__(bindings, "git_transport", inputs.git_transport.with_run_token(token))

    # trace:v1 id=impl.worker-run-token-mint work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def mint() -> str:
        return mint_run_token(
            key=secret,
            run_id=trigger.run_id,
            repo_id=trigger.repository_id,
            repo=trigger.repository_full_name,
            issue=claims["issue"] if isinstance(claims["issue"], int) else None,
            pull_request=claims["pull_request"] if isinstance(claims["pull_request"], int) else None,
            workspace=None,
            branch=claims["branch"] if isinstance(claims["branch"], str) else None,
            capabilities=capabilities,
            linked_repos=inputs.settings.links_for(trigger.repository_full_name),
            ttl_seconds=ttl_seconds,
        )

    # trace:v1 id=impl.worker-run-token-refresh work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def refresh_run_token(branch: str | None, pull_request: int | None) -> None:
        """Re-mint with the run's current branch/PR and re-scope both clients."""
        if branch is not None:
            claims["branch"] = branch
        if pull_request is not None:
            claims["pull_request"] = pull_request
        _apply(mint())

    _apply(mint())
    object.__setattr__(bindings, "refresh_run_token", refresh_run_token)


# trace:v1 id=impl.worker-pickup-ack work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
async def _ack_pickup_reaction(inputs: TaskInputs, bindings: ToolBindings) -> None:
    """Eyes-react to the trigger through the run-token channel.

    Runs after `_attach_run_token`, so `bindings.github` already carries the
    per-run token the proxy's reaction endpoints require. Mention triggers
    react to the comment; label triggers react to the issue itself.
    Best-effort UX: failures are swallowed — admission already happened.
    """
    from carter_omp.github_events import TriggerContext

    trigger = inputs.trigger
    if not isinstance(trigger, TriggerContext):
        return
    try:
        if trigger.trigger_kind == "mention" and trigger.trigger_object_id is not None:
            await bindings.github.add_comment_reaction(trigger.repository_full_name, trigger.trigger_object_id, "eyes")
        elif trigger.trigger_kind in ("label", "assign"):
            number = trigger.issue_number or trigger.pull_request_number
            if number is None:
                return
            await bindings.github.add_issue_reaction(trigger.repository_full_name, number, "eyes")
    except Exception as exc:
        log.debug("pickup ack failed", extra={"delivery": inputs.delivery_id, "err": str(exc)[:120]})


# trace:v1 id=impl.worker-solution-inject work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _solution_injection(db: Database, issue: IssueInfo | None, directive: DirectiveInfo | None) -> str:
    """A past run's hard-won answer matching this task, or "".

    Matches the incoming text (directive body for mentions, issue title+body
    otherwise) against stored solution entries. One hit max, injected verbatim
    above the kickoff — the retrieval half of the vent loop. Resumed runs
    skip it: they already have the context.
    """
    if issue is None:
        return ""
    query = directive.body if directive is not None and directive.body.strip() else (f"{issue.title} {issue.body}")
    try:
        hit = db.match_solution_entry(query)
    except Exception as exc:
        log.warning("solution match failed", extra={"err": str(exc)[:160]})
        return ""
    if hit is None:
        return ""
    log.info("solution injected", extra={"id": hit["id"], "issue": issue.number})
    return f"<past-solution>\nA previous run facing this wall left this note:\n\n{hit['body']}\n</past-solution>\n\n"


# trace:v1 id=impl.worker-upstream-watch-match work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def _upstream_watch_match(inputs: TaskInputs) -> tuple[str, str] | None:
    issue = inputs.issue
    if issue is None:
        return None
    return upstream_watch.match_issue(
        inputs.repo.full_name, issue.title, issue.author, inputs.settings.upstream_watch_repo.strip()
    )


# trace:v1 id=impl.worker-build-prompt work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def _build_prompt(
    task_kind: str,
    inputs: TaskInputs,
    *,
    comment: CommentInfo | None,
    pr_number: int | None,
    review_payload: dict[str, Any] | None,
    pr: PullRequestInfo | None = None,
    directive: DirectiveInfo | None = None,
    thread: tuple[ThreadMessage, ...] = (),
    pr_followup: PrFollowupWork | None = None,
    resuming: bool = False,
    pr_followup_resumed: bool = False,
) -> str:
    if task_kind == "handle_release_ci":
        assert inputs.release is not None
        renderer = persona.followup_release if resuming else persona.kickoff_release
        return renderer(repo=inputs.repo, release=inputs.release, workspace=inputs.workspace)
    if task_kind == "triage_issue":
        assert inputs.issue is not None
        watch = _upstream_watch_match(inputs)
        if watch is not None:
            return persona.kickoff_upstream_port(
                repo=inputs.repo, issue=inputs.issue, workspace=inputs.workspace, source=watch[0], head=watch[1]
            )
        if resuming:
            return persona.resume_triage(repo=inputs.repo, issue=inputs.issue, workspace=inputs.workspace)
        if directive is not None:
            return persona.kickoff_directive(
                repo=inputs.repo,
                issue=inputs.issue,
                workspace=inputs.workspace,
                directive=directive,
            )
        return persona.kickoff(
            repo=inputs.repo,
            issue=inputs.issue,
            workspace=inputs.workspace,
            thread=thread,
            candidates=duplicate_candidates(inputs.db, inputs.issue),
        )
    if task_kind == "review_pr":
        assert inputs.issue is not None
        assert pr is not None
        return persona.kickoff_pr_review(repo=inputs.repo, pr=pr, workspace=inputs.workspace, thread=thread)
    if task_kind == "handle_comment":
        assert inputs.issue is not None
        assert comment is not None
        issue_row = inputs.db.get_issue(issue_key(inputs.repo.full_name, inputs.issue.number))
        if issue_row is None:
            pr_status = "no PR opened yet"
        elif issue_row.pr_number is None:
            pr_status = "no PR opened yet"
        elif issue_row.state == "merged":
            pr_status = f"PR #{issue_row.pr_number} was merged"
        elif issue_row.state in ("closed", "abandoned"):
            pr_status = f"PR #{issue_row.pr_number} was closed without merge"
        else:
            pr_status = f"PR #{issue_row.pr_number} is open"
        if directive is not None:
            return persona.directive(
                repo=inputs.repo,
                issue=inputs.issue,
                workspace=inputs.workspace,
                comment=comment,
                directive=directive,
                pr_status=pr_status,
                pr_number=pr_number,
            )
        return persona.followup_comment(
            repo=inputs.repo,
            issue=inputs.issue,
            workspace=inputs.workspace,
            comment=comment,
            pr_status=pr_status,
            pr_number=pr_number,
            thread=thread,
        )
    if task_kind == "handle_pr_followup":
        assert pr_followup is not None
        prompt = persona.followup_pr(
            repo=inputs.repo,
            pr=pr_followup.pr,
            workspace=inputs.workspace,
            conflict=bool(pr_followup.conflict_key),
            review_comments=list(pr_followup.review_comments),
            reviews=list(pr_followup.reviews),
            comments=list(pr_followup.comments),
            ci_failures=list(pr_followup.ci_failures),
            ci_errors=list(pr_followup.ci_errors),
            behind=bool(pr_followup.behind_key),
            failed_checks=list(pr_followup.failed_checks),
            missing_checks=list(pr_followup.missing_checks),
            open_threads=list(pr_followup.open_threads),
            queue_entry=pr_followup.queue_entry,
            queue_removed=bool(pr_followup.queue_removed_key),
            merge_ready=bool(pr_followup.merge_ready_key),
            merge_approvals=list(pr_followup.merge_approvals),
            thread=thread,
        )
        if pr_followup_resumed:
            prompt = f"{persona.resume_pr_followup()}\n\n{prompt}"
        return prompt
    if task_kind == "handle_review":
        assert review_payload is not None
        path = str(review_payload.get("path") or "")
        start = review_payload.get("start_line") or review_payload.get("line")
        end = review_payload.get("line") or review_payload.get("original_line")
        if isinstance(start, int) and isinstance(end, int) and start != end:
            line_range = f":L{start}-L{end}"
        elif isinstance(end, int):
            line_range = f":L{end}"
        else:
            line_range = ""
        body = str(review_payload.get("body") or "")
        author = str(review_payload.get("author") or "")
        comment_id_raw = review_payload.get("id")
        comment_id = comment_id_raw if isinstance(comment_id_raw, int) and comment_id_raw > 0 else None
        return persona.followup_review(
            repo=inputs.repo,
            workspace=inputs.workspace,
            pr_number=int(pr_number or 0),
            comment_author=author,
            comment_body=body,
            comment_path=path,
            comment_line_range=line_range,
            comment_id=comment_id,
            thread=thread,
        )
    raise ValueError(f"unknown task kind: {task_kind!r}")


# trace:v1 id=impl.worker-agent-stalled work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
class AgentStalledError(TimeoutError):
    """The agent stopped emitting events for longer than the silence budget.

    A `TimeoutError` subclass so callers that already treat a timed-out turn as
    transient keep working — but the message names the silence, because a bare
    "timed out waiting for agent_end" reads as "still working" when in fact
    nothing had happened for half an hour.
    """


# trace:v1 id=impl.worker-agent-activity-watch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
class _AgentActivityWatch:
    """Restartable deadline on agent *silence*.

    `prompt_and_wait` bounds the whole turn; nothing bounded silence, so a hung
    provider stream (no message deltas, no tool events) burned the full task
    budget and each retry repeated it — 2026-10-07, an issue comment on
    `carterlasalle/scc#21` spent four 40-minute attempts, ~32 of those minutes
    silent, and the traceback only ever said `Timed out waiting for
    agent_end`. Every agent event re-arms the watch; on expiry the turn is
    stopped and the failure names how long the silence lasted and what the
    last event was.

    `clock` and `interval` are injectable and `check()` is the whole loop body,
    so the behaviour is testable without sleeping; `seconds <= 0` disables it.
    """

    # trace:v1 id=impl.worker-activity-watch-init work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def __init__(
        self,
        *,
        seconds: float,
        on_stall: Callable[[], None],
        clock: Callable[[], float] = time.monotonic,
        interval: float | None = None,
    ) -> None:
        self._seconds = seconds
        self._on_stall = on_stall
        self._clock = clock
        # Poll often enough that a short budget still fires promptly, but never
        # busier than 5s in production (the budget is minutes there).
        self._interval = interval if interval is not None else min(5.0, max(seconds / 3.0, 0.01))
        self._lock = threading.Lock()
        self._last_at = clock()
        self._last_kind = "turn start"
        self._fired = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # trace:v1 id=impl.worker-activity-watch-enabled work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @property
    def enabled(self) -> bool:
        return self._seconds > 0

    # trace:v1 id=impl.worker-activity-watch-fired work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @property
    def fired(self) -> bool:
        return self._fired.is_set()

    # trace:v1 id=impl.worker-activity-watch-touch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def touch(self, kind: str) -> None:
        with self._lock:
            self._last_at = self._clock()
            self._last_kind = kind

    # trace:v1 id=impl.worker-activity-watch-reason work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def reason(self) -> str:
        with self._lock:
            silent = self._clock() - self._last_at
            kind = self._last_kind
        return f"no agent activity for {int(silent)}s (last event: {kind})"

    # trace:v1 id=impl.worker-agent-activity-check work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def check(self) -> bool:
        """Fire once the silence exceeds the budget. Also the watcher's loop body."""
        if self.fired or not self.enabled:
            return self.fired
        with self._lock:
            silent = self._clock() - self._last_at
        if silent < self._seconds:
            return False
        self._fired.set()
        try:
            self._on_stall()
        except Exception:  # noqa: BLE001 — the caller still reports the stall
            log.exception("stall stop failed")
        return True

    # trace:v1 id=impl.worker-activity-watch-start work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def start(self) -> None:
        if not self.enabled:
            return
        self._thread = threading.Thread(target=self._watch, name="agent-activity-watch", daemon=True)
        self._thread.start()

    # trace:v1 id=impl.worker-activity-watch-stop work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def stop(self) -> None:
        self._stop.set()

    # trace:v1 id=impl.worker-activity-watch-watch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def _watch(self) -> None:
        while not self._stop.wait(self._interval):
            if self.check():
                return


_AUDIT_ARGS_MAX_CHARS = 4000


def _audit_args(args: Any) -> dict[str, Any]:
    """Shape captured tool-start arguments for a `tool_calls` row, truncating large payloads."""
    if args is None:
        return {}
    encoded = json.dumps(args, separators=(",", ":"), default=str)
    if len(encoded) > _AUDIT_ARGS_MAX_CHARS:
        return {"truncated": encoded[:_AUDIT_ARGS_MAX_CHARS]}
    return args if isinstance(args, dict) else {"value": args}


def _tool_result_text(result: Any) -> str:
    """Join the text blocks of a tool result; empty when it carries none."""
    content = result.get("content") if isinstance(result, dict) else None
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(block["text"])
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
    )


# trace:v1 id=impl.worker-managed-rpc-client work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
@contextmanager
def _managed_rpc_client(client: RpcClient) -> Generator[RpcClient, None, None]:
    """Run `client` and reap any child `stop()` could not confirm dead.

    `RpcClient.stop()` sends SIGTERM, waits only 1s for omp to exit, then
    SIGKILLs and waits 1s. omp's graceful dispose can take several seconds
    (e.g. flushing the session transcript), so `stop()` can return False and
    retain the Popen in `_survivors`. Dropping the client then leaves the
    exited child as `<defunct>` under the server because nobody waits on it.
    Retry `reap()` (bounded) until it is gone and surface anything still left.
    """
    reap_timeout_seconds = 15.0
    try:
        with client:
            yield client
    finally:
        deadline = time.monotonic() + reap_timeout_seconds
        while not client.reap():
            if time.monotonic() >= deadline:
                pids = client.survivor_pids
                if pids:
                    log.warning("rpc child survived teardown", extra={"pids": list(pids)})
                break
            time.sleep(0.05)


# trace:v1 id=impl.worker-rpc-blocking work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _run_rpc_blocking(
    inputs: TaskInputs,
    *,
    task_kind: str,
    prompt: str,
    bindings: ToolBindings,
    directive: DirectiveInfo | None = None,
) -> str | None:
    """Run a full RPC turn synchronously. Returns final assistant text (or None)."""
    settings = inputs.settings

    tools_called: set[str] = set()
    custom_tools = host_tools.build(bindings)
    host_tool_names = frozenset(tool.name for tool in custom_tools)
    # Arguments of in-flight calls, keyed by tool call id; each entry is dropped
    # on the call's end event.
    pending_tool_args: dict[str, Any] = {}

    def _on_tool_start(event: ToolExecutionStartEvent) -> None:
        pending_tool_args[event.tool_call_id] = event.args

    def _on_tool_end(event: ToolExecutionEndEvent) -> None:
        tool_name = event.tool_name
        args = pending_tool_args.pop(event.tool_call_id, None)
        entered = event.tool_call_id in bindings.entered_tool_calls
        bindings.entered_tool_calls.discard(event.tool_call_id)
        if event.is_error and not entered and tool_name in host_tool_names:
            # Rejected before `execute()` (schema validation, argument
            # decoding): the tool never audited itself, so record the
            # rejection here. Failures inside `execute()` audit themselves.
            bindings.db.log_tool_call(
                issue_key=bindings.issue_key,
                tool=tool_name,
                args=_audit_args(args),
                error=_tool_result_text(event.result) or "rejected before execute",
            )
        # `tool_name` is transport-normalized by omp_rpc for top-level calls and
        # tool commands run inside a `bash` call, but an eval-bridged host tool
        # only surfaces as the enclosing `eval`; terminal-action detection
        # therefore relies on `_on_host_tool_completed`. A failed execution
        # (`is_error`) does not count — a rejected submit must still trigger
        # the reminder.
        ok = event.result is not None and not event.is_error
        if ok:
            tools_called.add(tool_name)
        log.info(
            "tool_end",
            extra={
                "issue": bindings.issue_key,
                "tool": tool_name,
                "ok": ok,
            },
        )

    # trace:v1 id=impl.worker-host-tool-completed work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def _on_host_tool_completed(event: HostToolCompletedEvent) -> None:
        # Fires for every dispatch path (top-level, a tool command run inside a
        # `bash` call, eval bridge) once the host tool's `execute()` returned,
        # so a terminal action reached from inside `eval` still ends the task
        # (#13583).
        tools_called.add(event.tool_name)
        log.info(
            "host_tool_completed",
            extra={"issue": bindings.issue_key, "tool": event.tool_name},
        )

    def _on_msg(event: MessageUpdateEvent) -> None:
        ev = event.assistant_message_event
        if isinstance(ev, dict) and ev.get("type") == "text_delta":
            log.debug("delta", extra={"issue": bindings.issue_key, "delta": str(ev.get("delta", ""))[:200]})

    rpc_env = _build_extra_env(settings)
    rpc_env.update(_prepare_slot_runtime_env(inputs.workspace, inputs.slot_uid))
    rpc_env.update(_safe_directory_env(bindings.workspace.repo_dir))
    rpc_env.update(_git_identity_env(inputs.settings.resolved_author_name, inputs.settings.git_author_email))
    # Bare worktrees have no node_modules; install (idempotently) so the agent
    # can resolve workspace packages (@oh-my-pi/pi-*) and actually run tests.
    host_tools.ensure_workspace_dependencies(bindings)
    resuming = _has_prior_session(bindings.workspace.session_dir)
    extra_args: tuple[str, ...] = ("--continue",) if resuming else ()
    # Repo-provided extension/hook code (`<repo>/.omp/hooks/pre|post/*.ts`) is
    # discovered from the workspace and executed in-process by omp. Our runs
    # need none of it — every GitHub side effect goes through host tools — and
    # a PR could otherwise run arbitrary code inside the agent, so keep ambient
    # discovery off.
    extra_args += ("--no-extensions",)
    overlay = _write_omp_overlay(settings)
    if overlay is not None:
        extra_args += ("--config", str(overlay))
    # Org-scoped third-party tools (MCP servers, skills) for this repo's
    # owner: forwarded secrets land in the omp child env (the MCP stdio
    # server inherits them), the profile isolates the generated mcp.json,
    # and the prompt section advertises the tools. Empty when unconfigured.
    # A port run reads untrusted upstream code: no third-party tools or secrets.
    org_env, org_argv, org_prompt_section = (
        ({}, (), "") if _upstream_watch_match(inputs) is not None else _org_tool_launch(settings, inputs.repo.full_name)
    )
    rpc_env.update(org_env)
    if _upstream_watch_match(inputs) is not None:
        rpc_env.update(_blank_org_tool_env(settings))
    extra_args += org_argv
    log.info(
        "rpc_resume",
        extra={
            "issue": bindings.issue_key,
            "task": task_kind,
            "resuming": resuming,
            "session_dir": str(bindings.workspace.session_dir),
            "attempts": inputs.attempts,
        },
    )
    model_override, thinking_override = _resolve_pragma_overrides(directive, settings)
    # A resumed session keeps the model it started under: `--continue` replays
    # context that model produced, and a random pool pick would switch
    # interpreters mid-conversation without anyone deciding to (audit 3).
    pinned_model = bindings.db.latest_event_model(bindings.issue_key) if resuming else None
    chosen_model = (
        model_override
        or pinned_model
        or (settings.pick_release_model() if task_kind == "handle_release_ci" else settings.pick_model())
    )
    chosen_thinking = thinking_override or settings.thinking_level
    log.info(
        "rpc_model_pick",
        extra={
            "issue": bindings.issue_key,
            "model": chosen_model,
            "pool": list(settings.release_model_pool if task_kind == "handle_release_ci" else settings.model_pool),
            "thinking": chosen_thinking,
            "pragma_model": model_override,
            "pragma_thinking": thinking_override,
        },
    )
    inputs.db.set_event_model(inputs.delivery_id, chosen_model)
    policy_blocks: list[str] = []
    if not settings.feature_enabled(inputs.repo.full_name, "ci_fix"):
        policy_blocks.append(
            "<repo-policy>\n"
            "CI/CD fix work is DISABLED for this repository by operator config. Do not attempt "
            "to fix failing CI/CD checks or workflows. Report the failing check, whether it also "
            "fails on the base branch, and stop.\n"
            "</repo-policy>"
        )
    links = settings.links_for(inputs.repo.full_name)
    if links:
        policy_blocks.append(
            "<linked-repos>\n"
            "This repository depends on: " + ", ".join(f"`{repo}`" for repo in links) + ". "
            "You may read them through the GitHub tools, and when the defect lives there rather "
            "than here you may file the issue against them.\n"
            "</linked-repos>"
        )
    issue_number = inputs.issue.number if inputs.issue is not None else None
    prior_runs = (
        inputs.db.issue_run_count(inputs.repo.full_name + "#" + str(issue_number), exclude_delivery=inputs.delivery_id)
        if issue_number is not None
        else 0
    )
    authority = persona.authority_section(
        actor=str(getattr(inputs.trigger, "actor_login", "") or ""),
        trigger_kind=str(getattr(inputs.trigger, "trigger_kind", "") or ""),
        is_maintainer=str(getattr(inputs.trigger, "actor_login", "") or "").lower()
        in inputs.settings.maintainer_logins,
        implementation_authorized=bool(directive is not None and directive.authorizes_impl),
    )
    if authority:
        policy_blocks.append(authority)
    policy_blocks.append(
        persona.root_cause_section(
            reopened=str(getattr(inputs.trigger, "action", "") or "") == "reopened",
            prior_runs=prior_runs,
        )
    )
    policy_blocks.append(
        "<out-of-scope>\n"
        "When you find a real defect that does not belong in this task, file it with "
        "gh_create_issue (this repo, or a declared dependency) before you finish. Do not just "
        "call it out of scope: the PR merges in minutes and the finding is lost.\n"
        "</out-of-scope>"
    )
    repo_policy_section = "\n".join(policy_blocks)
    if task_kind == "handle_release_ci":
        assert inputs.release is not None
        append_system_prompt = persona.system_append_release(
            repo=inputs.repo,
            release=inputs.release,
            workspace=inputs.workspace,
            release_commit_prefix=inputs.settings.release_commit_prefix,
            org_tools_section=org_prompt_section,
        )
    elif task_kind == "review_pr":
        assert inputs.issue is not None
        append_system_prompt = persona.system_append_pr_review(
            repo=inputs.repo,
            issue=inputs.issue,
            workspace=inputs.workspace,
            bot_login=inputs.settings.bot_login,
            org_tools_section=org_prompt_section,
        )
    else:
        assert inputs.issue is not None
        append_system_prompt = persona.system_append(
            repo=inputs.repo,
            issue=inputs.issue,
            workspace=inputs.workspace,
            bot_login=inputs.settings.bot_login,
            coauthor=inputs.settings.git_coauthor,
            org_tools_section=org_prompt_section,
            repo_policy_section=repo_policy_section,
        )
    rules_text = persona.rules(repo=inputs.repo, bot_login=inputs.settings.bot_login)
    _write_rules_file(inputs.workspace, rules_text)
    append_system_prompt = f"{append_system_prompt.rstrip()}\n\n{rules_text}\n"

    # Telemetry for the GitHub message footer: which model ran, how long it has
    # been going, and what it has cost so far (accumulated from the
    # `message_end` usage events below), so any comment or PR body can report
    # all three. The run id rides along so a reader can match the message to
    # the exact run; TriggerContext import stays function-local like the other
    # per-call imports in this module.
    from carter_omp.github_events import TriggerContext

    run_id = inputs.trigger.run_id if isinstance(inputs.trigger, TriggerContext) else None
    stats = host_tools.RunStats(model=chosen_model, started_monotonic=time.monotonic(), run_id=run_id)
    object.__setattr__(bindings, "stats", stats)

    with _managed_rpc_client(
        RpcClient(
            executable=settings.omp_command,
            cwd=bindings.workspace.repo_dir,
            session_dir=bindings.workspace.session_dir,
            env=rpc_env,
            no_session=False,
            no_title=True,
            model=chosen_model,
            provider=settings.provider,
            thinking=chosen_thinking if chosen_thinking != "off" else None,
            append_system_prompt=append_system_prompt,
            tools=list(OMP_BUILTIN_TOOLS),
            custom_tools=custom_tools,
            request_timeout=settings.request_timeout_seconds,
            startup_timeout=60.0,
            max_event_history=settings.max_event_history,
            extra_args=extra_args,
            user=inputs.slot_uid,
            group=inputs.slot_uid if inputs.slot_uid is not None else None,
            extra_groups=["omp"] if inputs.slot_uid is not None else None,
        )
    ) as client:
        # Arm cancellation: from this point the API can kill the omp subprocess
        # out from under us, which makes `prompt_and_wait` raise an `RpcError`
        # we'll let propagate. The `with` exit calls `client.stop()` again, but
        # it's idempotent.
        #
        # NOTE: omp_rpc.RpcClient.stop() has a bug where it sets `_stopping=True`
        # before the stdout reader loop notices the closed pipe, so the reader's
        # `if not self._stopping` guard skips `_mark_closed()` entirely.
        # `_wait_for_agent_end` then blocks on `_event_condition` until the hard
        # timeout because `_closed_error` is never set. We work around it here
        # by calling `_mark_closed()` ourselves after stop returns — this is
        # idempotent (it no-ops when `_closed_error` is already set).
        def _cancel_hook() -> None:
            try:
                client.stop()
            finally:
                # Private API, but the only way to unblock `_wait_for_agent_end`
                # without waiting for the request timeout. Idempotent.
                client._mark_closed(  # noqa: SLF001
                    RpcProcessExitError("cancelled by operator")
                )

        if bindings.abort is not None:
            bindings.abort.stop = _cancel_hook
        register_cancel_hook(_cancel_hook)
        try:
            client.install_headless_ui()
            client.on_tool_execution_start(_on_tool_start)
            client.on_tool_execution_end(_on_tool_end)
            client.on_host_tool_completed(_on_host_tool_completed)
            client.on_message_update(_on_msg)

            # trace:v1 id=impl.worker-on-message-end work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
            def _on_message_end(event: Any) -> None:
                message = getattr(event, "message", None)
                if not isinstance(message, Mapping) or message.get("role") != "assistant":
                    return
                stats.add_usage(message.get("usage"))
                # Ground truth for the footer: omp silently switches providers
                # when the configured one fails, so the answering model comes
                # from the message, not from our own pick.
                stats.note_answered_model(message.get("provider"), message.get("model"))

            def _on_fallback_applied(event: Any) -> None:
                from_model = getattr(event, "from_model", None)
                to_model = getattr(event, "to_model", None)
                log.warning(
                    "model fallback applied",
                    extra={"issue": bindings.issue_key, "task": task_kind, "from": from_model, "to": to_model},
                )
                if isinstance(to_model, str) and to_model:
                    stats.fallback_model = to_model

            def _on_fallback_succeeded(event: Any) -> None:
                log.info(
                    "model fallback succeeded",
                    extra={"issue": bindings.issue_key, "task": task_kind, "model": getattr(event, "model", None)},
                )

            client.on_message_end(_on_message_end)
            client.on_retry_fallback_applied(_on_fallback_applied)
            client.on_retry_fallback_succeeded(_on_fallback_succeeded)

            phases = persona.seed_phases(task_kind)
            if phases:
                try:
                    if task_kind in ("triage_issue", "review_pr") and not resuming:
                        # Fresh kickoff tasks seed the full plan.
                        client.set_todos(phases)
                    elif task_kind in ("triage_issue", "review_pr"):
                        # Resumed kickoff tasks keep prior todo state from the
                        # JSONL transcript; re-seeding would clobber progress.
                        log.info(
                            "set_todos skipped (resume)",
                            extra={"issue": bindings.issue_key, "task": task_kind},
                        )
                    else:
                        # Follow-up: keep prior phases (e.g. Reproduce / Fix / PR)
                        # so the agent still sees the context, but append the
                        # follow-up phase at the end. Live phases round-trip
                        # through `_normalize_todo_phases` with ids/status
                        # intact, so no manual dict rebuild is needed (c4d3204).
                        client.set_todos([*client.get_todos(), *phases])
                except RpcError as exc:
                    log.warning("set_todos failed", extra={"err": str(exc)})

            log.info(
                "rpc_start",
                extra={"issue": bindings.issue_key, "task": task_kind, "branch": bindings.workspace.branch},
            )

            # Silence detection. `hard_timeout` below bounds the whole turn;
            # this bounds *silence*, because a hung provider stream otherwise
            # looks like work until the budget runs out and every retry repeats
            # it (see `_AgentActivityWatch`). Any agent event re-arms it.
            # trace:v1 id=impl.worker-activity-watch-on-stall work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
            def _on_stall() -> None:
                log.warning(
                    "rpc_stalled",
                    extra={"issue": bindings.issue_key, "task": task_kind, "reason": watch.reason()},
                )
                try:
                    # Same kill path as the hard timeout / operator cancel: stops
                    # the child and unblocks `_wait_for_agent_end`.
                    _cancel_hook()
                except Exception:
                    log.exception("stall stop failed", extra={"issue": bindings.issue_key, "task": task_kind})

            watch = _AgentActivityWatch(seconds=settings.task_stall_seconds, on_stall=_on_stall)
            client.on_event(lambda event: watch.touch(event.type))
            watch.start()

            hard_timeout_seconds = _task_timeout(settings, task_kind) + settings.task_timeout_hard_grace_seconds
            hard_timeout_fired = threading.Event()

            def _hard_stop() -> None:
                hard_timeout_fired.set()
                log.warning(
                    "rpc_hard_timeout",
                    extra={"issue": bindings.issue_key, "task": task_kind, "timeout": hard_timeout_seconds},
                )
                try:
                    _cancel_hook()
                except Exception:
                    log.exception(
                        "rpc hard timeout stop failed", extra={"issue": bindings.issue_key, "task": task_kind}
                    )

            hard_timer = threading.Timer(hard_timeout_seconds, _hard_stop)
            hard_timer.daemon = True
            hard_timer.start()
            try:
                turn = _drive_turn(
                    client,
                    prompt,
                    task_kind=task_kind,
                    inputs=inputs,
                    bindings=bindings,
                    tools_called=tools_called,
                )
                if turn is None:
                    return None
            except BaseException as exc:
                # A timeout/stall/cancel that lands after the deliverable host
                # tool completed must not turn a finished run into a failed
                # event: e.g. `gh_open_pr` completed 3s before the hard timeout
                # on scc#63, and marking the event failed skipped final label
                # consumption even though the PR was already open.
                if isinstance(exc, (RpcError, RpcProcessExitError, TimeoutError)) and _terminal_action_reached(
                    task_kind=task_kind, tools_called=tools_called
                ):
                    log.warning(
                        "rpc_terminal_action_before_interrupt",
                        extra={
                            "issue": bindings.issue_key,
                            "task": task_kind,
                            "error": type(exc).__name__,
                            "stalled": watch.fired,
                        },
                    )
                    return None
                # The stall kill surfaces as an RPC error; report the silence
                # instead, which is the actionable fact.
                if watch.fired:
                    raise AgentStalledError(watch.reason()) from exc
                raise
            finally:
                hard_timer.cancel()
                watch.stop()
            assert turn is not None  # returned above when None; narrows for LSP
            if watch.fired or hard_timeout_fired.is_set():
                if _terminal_action_reached(task_kind=task_kind, tools_called=tools_called):
                    log.warning(
                        "rpc_terminal_action_before_interrupt",
                        extra={
                            "issue": bindings.issue_key,
                            "task": task_kind,
                            "error": "hard_timeout" if hard_timeout_fired.is_set() else "stalled",
                            "stalled": watch.fired,
                        },
                    )
                    return None
                if watch.fired:
                    raise AgentStalledError(watch.reason())
                raise TimeoutError("omp task exceeded hard timeout")
            if turn.assistant_message is not None:
                stop_reason = turn.assistant_message.get("stopReason")
                if stop_reason == "error":
                    error_msg = turn.assistant_message.get("errorMessage") or "model returned error"
                    raise RuntimeError(f"omp agent error (stopReason=error): {error_msg}")
            log.info(
                "rpc_done",
                extra={
                    "issue": bindings.issue_key,
                    "task": task_kind,
                    "messages": len(turn.messages),
                    "events": len(turn.events),
                },
            )
            return turn.assistant_text
        finally:
            unregister_cancel_hook()


# trace:v1 id=impl.worker-run-task work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
async def run_task(
    *,
    task_kind: str,
    inputs: TaskInputs,
    comment: CommentInfo | None = None,
    pr_number: int | None = None,
    review_payload: dict[str, Any] | None = None,
    pr: PullRequestInfo | None = None,
    directive: DirectiveInfo | None = None,
    thread: tuple[ThreadMessage, ...] = (),
    pr_followup: PrFollowupWork | None = None,
    pr_followup_resumed: bool = False,
) -> str | None:
    """Async wrapper that runs the synchronous RPC driver on a worker thread."""
    review_mode = task_kind == "review_pr" or inputs.workspace.branch.startswith("review/pr-")
    loop = asyncio.get_running_loop()
    release_binding: ReleaseToolContext | None = None
    if inputs.release is not None:
        release_key = f"{inputs.repo.full_name}#{inputs.release.tag}"
        release_row = inputs.db.get_release(release_key)
        if release_row is None:
            raise RuntimeError(f"release state missing for {release_key}")
        release_binding = ReleaseToolContext(
            repo=inputs.repo.full_name,
            tag=inputs.release.tag,
            version=inputs.release.version,
            key=release_key,
            expected_sha=release_row.current_sha,
            default_branch=inputs.release.default_branch,
        )
    # The trigger is the authoritative capability record minted by trusted
    # routing code, and it is already the source for the run token's scopes.
    # Bindings must mirror that exact set: operator-granted extras (notably
    # SKIP_CHECKS from `/allow-skip-checks`) live only on the trigger, so
    # building from `capabilities_for(task_kind)` would silently drop them and
    # leave the pre-publish gates unreachable. Legacy/manual paths without a
    # trigger keep the task-kind profile.
    from carter_omp.github_events import TriggerContext

    capabilities = (
        inputs.trigger.capabilities if isinstance(inputs.trigger, TriggerContext) else capabilities_for(task_kind)
    )
    bindings = ToolBindings(
        delivery_id=inputs.delivery_id,
        db=inputs.db,
        github=inputs.github,
        git_transport=inputs.git_transport,
        repo=inputs.repo,
        issue=inputs.issue,
        workspace=inputs.workspace,
        loop=loop,
        settings=inputs.settings,
        author_name=inputs.settings.resolved_author_name,
        author_email=inputs.settings.git_author_email,
        inbound_thread_number=pr_number,
        inbound_is_pr=pr_number is not None,
        review_mode=review_mode,
        capabilities=capabilities,
        trigger=inputs.trigger,
        impl_authorized=bool(directive is not None and directive.authorizes_impl)
        or (task_kind == "triage_issue" and _upstream_watch_match(inputs) is not None),
        slot_uid=inputs.slot_uid,
        abort=AbortController(),
        release=release_binding,
    )
    _attach_run_token(inputs, bindings)
    await _ack_pickup_reaction(inputs, bindings)
    resuming = _has_prior_session(inputs.workspace.session_dir)
    prompt = _build_prompt(
        task_kind,
        inputs,
        comment=comment,
        pr_number=pr_number,
        review_payload=review_payload,
        pr=pr,
        directive=directive,
        thread=thread,
        pr_followup=pr_followup,
        resuming=resuming,
        pr_followup_resumed=pr_followup_resumed,
    )
    if not resuming:
        prompt = _solution_injection(inputs.db, inputs.issue, directive) + prompt
    try:
        result = await asyncio.to_thread(
            _run_rpc_blocking,
            inputs,
            task_kind=task_kind,
            prompt=prompt,
            bindings=bindings,
            directive=directive,
        )
    except BaseException:
        # Failed/aborted task: NEVER capture, the artifacts may be inconsistent
        # with the source state and would poison the cache. Telemetry is still
        # recorded: a failed run spent real money, and that spend is exactly
        # what the console needs to show.
        _record_run_telemetry(inputs, bindings)
        raise
    else:
        await asyncio.to_thread(_capture_natives_cache, inputs)
        await _consume_trigger_label(inputs, bindings)
        _record_run_telemetry(inputs, bindings)
        _record_agent_abort(inputs, bindings)
        return result


# trace:v1 id=impl.worker-record-run-telemetry work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
class _RunInputs(Protocol):
    """What bookkeeping helpers need from a run: where to write, and which row."""

    @property
    def db(self) -> Database: ...

    @property
    def delivery_id(self) -> str: ...


class _TelemetryBindings(Protocol):
    """What telemetry needs from the tool bindings."""

    @property
    def stats(self) -> host_tools.RunStats | None: ...


def _record_run_telemetry(inputs: _RunInputs, bindings: _TelemetryBindings) -> None:
    """Persist the run's telemetry (spend, tokens, fallback) on its event row.

    Best-effort observability: a missing or failing write must never change the
    run's outcome, and it never raises.
    """
    stats = bindings.stats
    if stats is None:
        return
    try:
        inputs.db.set_event_telemetry(
            inputs.delivery_id,
            fallback_model=stats.fallback_model,
            duration_ms=int(stats.elapsed_seconds() * 1000),
            cost_usd=stats.cost_usd,
            cache_cost_usd=stats.cost_cache_usd,
            miss_tokens=stats.miss_tokens,
            output_tokens=stats.output_tokens,
            cache_read_tokens=stats.cache_read_tokens,
            cache_write_tokens=stats.cache_write_tokens,
        )
    except Exception as exc:  # noqa: BLE001 — observability must never fail a run
        log.debug(
            "run telemetry write failed",
            extra={"delivery": inputs.delivery_id, "err": str(exc)[:120]},
        )


# trace:v1 id=impl.worker-record-agent-abort work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
class _AbortBindings(Protocol):
    """What the abort recorder reads: the controller and the run's key."""

    @property
    def abort(self) -> host_tools.AbortController | None: ...

    @property
    def issue_key(self) -> str: ...


def _record_agent_abort(inputs: _RunInputs, bindings: _AbortBindings) -> None:
    """Mark the delivery failed when the agent pulled its own plug.

    `abort_task` is a legitimate stop ("needs info", "harness fault"), but it
    used to leave the delivery marked `done`, so a run that published nothing
    still looked green in `status`/dashboards and nobody went looking. Record
    the agent's own reason instead. Terminal — nothing auto-retries, because a
    30-minute task is not worth blind-retrying; the operator re-triggers.
    """
    abort = bindings.abort
    if abort is None or not abort.triggered:
        return
    reason = (abort.reason or "no reason given").strip()[:500]
    inputs.db.mark_event(inputs.delivery_id, "failed", error=f"agent aborted: {reason}")
    log.warning(
        "event marked failed",
        extra={"delivery": inputs.delivery_id, "issue": bindings.issue_key, "reason": reason[:200]},
    )


# trace:v1 id=impl.worker-consume-trigger-label work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
async def _consume_trigger_label(inputs: TaskInputs, bindings: ToolBindings) -> None:
    """Consume the one-shot trigger label after an authorized label run.

    Remove `trigger_label`, add `<label>:running` at start is handled by
    queue state; here we mark terminal state via labels best-effort.
    Must use `bindings.github`: the proxy's label endpoints require the
    per-run token, so the unscoped `inputs.github` client 401s.
    Failures are swallowed: labels are UX, never the security boundary
    (replay uses the stored TriggerContext, never current labels).
    """
    from carter_omp.github_events import TriggerContext

    trigger = inputs.trigger
    if not isinstance(trigger, TriggerContext) or trigger.trigger_kind != "label":
        return
    if inputs.issue is None:
        return
    label = inputs.settings.trigger_label
    number = trigger.pull_request_number if trigger.pull_request_number is not None else trigger.issue_number
    if number is None:
        return
    try:
        await bindings.github.remove_issue_label(trigger.repository_full_name, number, label)
        await bindings.github.add_issue_labels(trigger.repository_full_name, number, [f"{label}:running"])
    except Exception as exc:
        log.warning("trigger label consume failed", extra={"delivery": inputs.delivery_id, "err": str(exc)[:120]})


def _capture_natives_cache(inputs: TaskInputs) -> None:
    """Best-effort: store the workspace's fresh natives under its current key.
    Runs after a successful task on a worker thread. ANY failure is logged
    and swallowed — cache errors NEVER fail a task.
    """
    cache = inputs.natives_cache
    if cache is None:
        return
    workspace = inputs.workspace
    native_dir = workspace.repo_dir / "packages" / "natives" / "native"
    if not native_dir.exists():
        return
    try:
        key = natives_compute_key(workspace.repo_dir)
    except Exception as exc:
        log.debug(
            "natives_cache capture key compute failed",
            extra={"workspace": workspace.workspace_key, "err": str(exc)},
        )
        return
    try:
        stored = cache.capture(
            workspace.repo_full_name,
            key,
            native_dir,
            source_workspace=workspace.workspace_key,
            expected_uid=inputs.slot_uid
            if inputs.slot_uid is not None and os.geteuid() == 0 and sys.platform == "linux"
            else os.geteuid(),
        )
    except Exception as exc:
        log.warning(
            "natives_cache capture failed",
            extra={"workspace": workspace.workspace_key, "key": key, "err": str(exc)},
        )
        return
    log.info(
        "natives_cache",
        extra={
            "action": "stored" if stored is not None else "skip",
            "workspace": workspace.workspace_key,
            "repo": workspace.repo_full_name,
            "key": key,
            "cache_dir": str(stored) if stored else None,
        },
    )


__all__ = ["DirectiveInfo", "ReleaseTaskContext", "TaskInputs", "ThreadMessage", "run_task"]
