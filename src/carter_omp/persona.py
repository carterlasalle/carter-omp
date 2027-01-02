"""Prompt template loader + renderer.

Templates use a tiny mustache-style `{{path.to.value}}` placeholder. We do not
import a real template engine: the substitution rules are deliberately
restrictive so a malformed prompt is impossible to render with surprising
side-effects.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any

from carter_omp.git_ops import DirtyState
from carter_omp.github_client import CommentInfo, IssueIndexEntry, IssueInfo, PullRequestInfo, RepoInfo
from carter_omp.issue_index import entry_state
from carter_omp.sandbox import Workspace

if TYPE_CHECKING:
    from carter_omp.worker import ReleaseTaskContext

_PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}")


def _lookup(path: str, scope: Mapping[str, Any]) -> str:
    parts = path.split(".")
    value: Any = scope
    for part in parts:
        if isinstance(value, Mapping):
            value = value.get(part)
        else:
            value = getattr(value, part, None)
        if value is None:
            return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return str(value)


def render(template: str, scope: Mapping[str, Any]) -> str:
    return _PLACEHOLDER.sub(lambda m: _lookup(m.group(1), scope), template)


@cache
def _load(name: str) -> str:
    return resources.files("carter_omp.prompts").joinpath(name).read_text(encoding="utf-8")


# trace:v1 id=impl.persona-load-toml work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
@cache
def _load_toml(name: str) -> Mapping[str, Any]:
    # `tomllib.loads` always returns a dict or raises, so there is no
    # non-table case to guard — the real failure mode is a malformed file,
    # whose bare `TOMLDecodeError` names no file. Wrap it with the name.
    try:
        return tomllib.loads(_load(name))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"prompt data file {name!r} is not valid TOML: {exc}") from exc


def _require_mapping(value: Any, context: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{context} must be a table")
    return value


def _require_nonempty_str(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{context} must be a non-empty string")
    return value


def seed_phases(task_kind: str) -> list[dict[str, Any]]:
    raw_phases = _load_toml("todo_phases.toml").get(task_kind, [])
    if not isinstance(raw_phases, list):
        raise ValueError(f"todo_phases.toml[{task_kind!r}] must be a list of phases")

    phases: list[dict[str, Any]] = []
    for phase_index, raw_phase in enumerate(raw_phases):
        phase = _require_mapping(raw_phase, f"todo_phases.toml[{task_kind!r}][{phase_index}]")
        name = _require_nonempty_str(
            phase.get("name"),
            f"todo_phases.toml[{task_kind!r}][{phase_index}].name",
        )
        raw_tasks = phase.get("tasks")
        if not isinstance(raw_tasks, list) or not raw_tasks:
            raise ValueError(f"todo_phases.toml[{task_kind!r}][{phase_index}].tasks must be a non-empty list")
        tasks = [
            _require_nonempty_str(
                task,
                f"todo_phases.toml[{task_kind!r}][{phase_index}].tasks[{task_index}]",
            )
            for task_index, task in enumerate(raw_tasks)
        ]
        phases.append({"name": name, "tasks": tasks})
    return phases


def _host_tool_entry(tool_name: str) -> Mapping[str, Any]:
    return _require_mapping(
        _load_toml("host_tools.toml").get(tool_name),
        f"host_tools.toml[{tool_name!r}]",
    )


def host_tool_description(tool_name: str) -> str:
    return _require_nonempty_str(
        _host_tool_entry(tool_name).get("description"),
        f"host_tools.toml[{tool_name!r}].description",
    )


def host_tool_parameter_description(tool_name: str, parameter_name: str) -> str:
    parameters = _require_mapping(
        _host_tool_entry(tool_name).get("parameters"),
        f"host_tools.toml[{tool_name!r}].parameters",
    )
    return _require_nonempty_str(
        parameters.get(parameter_name),
        f"host_tools.toml[{tool_name!r}].parameters[{parameter_name!r}]",
    )


def classify_next_step(primary: str) -> str:
    steps = _require_mapping(
        _host_tool_entry("classify_issue").get("next_steps"),
        "host_tools.toml['classify_issue'].next_steps",
    )
    return _require_nonempty_str(
        steps.get(primary),
        f"host_tools.toml['classify_issue'].next_steps[{primary!r}]",
    )


# trace:v1 id=impl.persona-rules work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def rules(*, repo: RepoInfo | None = None, bot_login: str = "") -> str:
    """Render the static per-run operating rules injected on every start/resume."""
    return render(
        _load("rules.md"),
        {"repo": repo or {}, "bot_login": bot_login},
    ).strip()


# trace:v1 id=impl.persona-coauthor-rule work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def coauthor_rule(coauthor: str) -> str:
    """Instruction for the commit co-author trailer, from the configured value.

    `CARTER_OMP_GIT_COAUTHOR` is the single source of truth: the same value is
    installed as the clone's `commit-msg` hook (a repo whose own
    `core.hooksPath` replaces that hook has no other enforcement) and rendered
    into this prompt. Hardcoding the address here made the two disagree as soon
    as an operator changed the setting.
    """
    who: str = coauthor.strip()
    if not who:
        return "This deployment configures no co-author: do not add a `Co-authored-by:` trailer."
    return (
        f"Every commit also carries a `Co-authored-by: {who}` trailer; the sandbox's "
        "`commit-msg` hook appends it, so never strip it — and write it yourself when a "
        "repo's own `core.hooksPath` replaces that hook."
    )


# trace:v1 id=impl.persona-system-append work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def system_append(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    bot_login: str,
    coauthor: str = "",
    org_tools_section: str = "",
    repo_policy_section: str = "",
) -> str:
    return render(
        _load("system_append.md"),
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "bot_login": bot_login,
            "coauthor_rule": coauthor_rule(coauthor),
            "org_tools_section": org_tools_section,
            "repo_policy_section": repo_policy_section,
        },
    )


# trace:v1 id=impl.persona-authority work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def authority_section(
    *,
    actor: str,
    trigger_kind: str,
    is_maintainer: bool,
    implementation_authorized: bool | None = None,
) -> str:
    """Tell the run who authorized it, when that person is a maintainer.

    The model's default caution is to hand decisions back ("deferring to
    maintainers"), which is right for a drive-by commenter and absurd when the
    maintainer is the one who labeled the issue. The request IS the decision,
    but only a trigger that authorizes implementation may promise PR work.
    """
    if not actor or not is_maintainer:
        return ""
    if implementation_authorized is None:
        implementation_authorized = trigger_kind == "mention"
    base = (
        "<authority>\n"
        f"This run was requested by `{actor}` via a `{trigger_kind}` trigger, and they are a "
        "maintainer of this deployment. That request is the maintainer decision: do not defer "
        "the call back to maintainers, do not ask whether they want it fixed, and never describe "
        "the outcome as left to maintainer judgment."
    )
    if implementation_authorized:
        tail = " Make the call, do the work, and justify it in the PR body."
    else:
        tail = (
            " This trigger starts the run but does not itself authorize implementation: follow "
            "the classification workflow, and do not implement or open a PR for an `enhancement` "
            "or `proposal` without an explicit go-ahead."
        )
    return f"{base}{tail}\n</authority>"


# trace:v1 id=impl.persona-root-cause work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def root_cause_section(*, reopened: bool, prior_runs: int) -> str:
    """The discipline block every issue run gets.

    "Fix the root cause" was already one line in the system prompt, and a run
    still shipped a lock-striping patch only after a human said "trace it to
    the source". Making the trace a stated deliverable — file:line, mechanism,
    and why it is not a band-aid — is what turns the instruction into work.
    """
    lines = [
        "<root-cause>",
        "Trace before you edit. Find the line that produces the reported symptom, name it "
        "(file:line) and the mechanism, then fix that line — not the caller that noticed it. "
        "A retry, timeout bump, catch, or input special-case that hides the symptom is not a fix.",
        "Never close a report as expected, intended, or by design. The signal may be intentional "
        "(telemetry, a guard, a Sentry event) — the condition that fires it is still the defect. "
        "Find what triggers it and fix that. If the cause belongs to another repo, file it with "
        "gh_create_issue and say where.",
        "When the report is CI/telemetry carrying only an error code, start at the code that emits "
        "that code and walk outward to its trigger.",
        "`## Cause` in the PR body must name the mechanism with file:line; 'expected behavior' is not a cause.",
        "</root-cause>",
    ]
    if reopened:
        lines.insert(
            1,
            "This issue was closed and has been REOPENED: the previous fix did not hold. Read the "
            "prior PR and reproduce the failure again before changing anything — find why the "
            "earlier change missed.",
        )
    if prior_runs:
        lines.insert(
            1,
            f"This issue already has {prior_runs} completed run(s). Treat their patches as evidence "
            "to check, not as a foundation: if the same symptom is back, the previous diagnosis was "
            "incomplete.",
        )
    return "\n".join(lines)


# trace:v1 id=impl.persona-system-append-pr-review work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def system_append_pr_review(
    *, repo: RepoInfo, issue: IssueInfo, workspace: Workspace, bot_login: str, org_tools_section: str = ""
) -> str:
    return render(
        _load("system_append_pr_review.md"),
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "bot_login": bot_login,
            "org_tools_section": org_tools_section,
        },
    )


# trace:v1 id=impl.persona-system-append-release work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def system_append_release(
    *,
    repo: RepoInfo,
    release: ReleaseTaskContext,
    workspace: Workspace,
    release_commit_prefix: str,
    org_tools_section: str = "",
) -> str:
    """Render the invariant release-repair instructions for every round."""
    return render(
        _load("system_append_release.md"),
        {
            "repo": repo,
            "release": release,
            "workspace": workspace,
            "release_commit_prefix": release_commit_prefix,
            "org_tools_section": org_tools_section,
        },
    )


def kickoff_release(*, repo: RepoInfo, release: ReleaseTaskContext, workspace: Workspace) -> str:
    """Render the first failed-CI round for a release."""
    return render(
        _load("kickoff_release.md"),
        {"repo": repo, "release": release, "workspace": workspace},
    )


def followup_release(*, repo: RepoInfo, release: ReleaseTaskContext, workspace: Workspace) -> str:
    """Render a later or crash-resumed failed-CI release round."""
    return render(
        _load("followup_release.md"),
        {"repo": repo, "release": release, "workspace": workspace},
    )


# trace:v1 id=impl.persona-render-candidates work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def _render_candidates(candidates: list[IssueIndexEntry] | None) -> str:
    """Render `issue_index.duplicate_candidates` output as a markdown list for the kickoff."""
    if candidates is None:
        return "(local issue index not built yet; rely on `gh_search_issues`)"
    if not candidates:
        return "(no similar issues or PRs in the local index)"
    return "\n".join(
        f"- #{c.number} ({'PR' if c.is_pull_request else 'issue'}, {entry_state(c)}) {c.title}" for c in candidates
    )


# trace:v1 id=impl.persona-kickoff work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def kickoff(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    thread: tuple = (),
    candidates: list[IssueIndexEntry] | None = None,
) -> str:
    """Kickoff for a fresh (label-triggered) triage.

    Carries every existing comment inline: the reporter's follow-ups are
    usually where the real repro steps live. `candidates` are the local
    index's closest text matches to `issue`.
    """
    return render(
        _load("kickoff_issue.md"),
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "thread": _render_thread(thread),
            "candidates": _render_candidates(candidates),
        },
    )


# trace:v1 id=impl.persona-upstream-port work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def kickoff_upstream_port(*, repo: RepoInfo, issue: IssueInfo, workspace: Workspace, source: str, head: str) -> str:
    """Kickoff for an upstream-watch port; deliberately takes no issue text."""
    scope = {"repo": repo, "issue": issue, "workspace": workspace, "source": source, "head": head}
    return render(_load("kickoff_upstream_port.md"), scope)


# trace:v1 id=impl.persona-kickoff-pr-review work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def kickoff_pr_review(*, repo: RepoInfo, pr: PullRequestInfo, workspace: Workspace, thread: tuple = ()) -> str:
    return render(
        _load("kickoff_pr_review.md"),
        {"repo": repo, "pr": pr, "workspace": workspace, "thread": _render_recent_thread(thread)},
    )


def resume_triage(*, repo: RepoInfo, issue: IssueInfo, workspace: Workspace) -> str:
    """Resume prompt for a `triage_issue` task whose omp session already exists."""
    return render(_load("resume_triage.md"), {"repo": repo, "issue": issue, "workspace": workspace})


# trace:v1 id=impl.persona-comment-completion-reminder work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def comment_completion_reminder(*, repo: RepoInfo, issue: IssueInfo, workspace: Workspace) -> str:
    """Reminder for a mention turn that ended without replying."""
    return render(_load("comment_completion_reminder.md"), {"repo": repo, "issue": issue, "workspace": workspace})


def completion_reminder(*, repo: RepoInfo, issue: IssueInfo, workspace: Workspace) -> str:
    """Reminder injected when a triage turn ends before a terminal tool fired."""
    return render(_load("completion_reminder.md"), {"repo": repo, "issue": issue, "workspace": workspace})


def review_completion_reminder(*, repo: RepoInfo, issue: IssueInfo, workspace: Workspace) -> str:
    """Reminder injected when a PR review turn ends before submission."""
    return render(_load("review_completion_reminder.md"), {"repo": repo, "issue": issue, "workspace": workspace})


def dirty_state_reminder(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    dirty: DirtyState,
) -> str:
    """Reminder injected when the worktree has uncommitted or unpushed work.

    Fired by `worker._drive_turn` after the model emits a terminal turn but
    leaves changes behind that carter-omp would otherwise discard. The summary
    embedded in the template comes from `git_ops.inspect_dirty_state` so the
    agent sees the exact paths / commits it forgot about.
    """
    return render(
        _load("dirty_state_reminder.md"),
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "dirty": {
                "uncommitted": dirty.uncommitted,
                "unpushed": dirty.unpushed,
                "summary": dirty.summary,
            },
        },
    )


# trace:exempt reason=internal-detail
def _thread_entry(m: Any, *, body_limit: int = 1500) -> str:
    kind = getattr(m, "kind", "comment")
    author = getattr(m, "author", "") or "unknown"
    body = _clip_text(str(getattr(m, "body", "") or ""), body_limit)
    ts = getattr(m, "created_at", "") or ""
    updated = getattr(m, "updated_at", "") or ""
    if kind in ("issue_body", "pr_body"):
        header = f"### @{author} — {'PR body' if kind == 'pr_body' else 'issue body'}"
    elif kind == "review_comment":
        path = getattr(m, "path", None)
        line = getattr(m, "line", None)
        anchor = f"`{path}`" + (f":L{line}" if isinstance(line, int) else "")
        header = f"### @{author} — review comment on {anchor}"
    elif kind == "review":
        state = getattr(m, "state", None) or "COMMENTED"
        header = f"### @{author} — review ({state})"
    else:
        header = f"### @{author} — comment"
    if ts:
        header += f" *({ts})*"
    if updated and updated != ts:
        header += f" *(edited {updated})*"
    return "\n".join([header, "", body.rstrip()])


# trace:exempt reason=internal-detail
def _render_thread(messages: tuple) -> str:
    """Render a `tuple[ThreadMessage, ...]` as a markdown block for prompt embed."""
    if not messages:
        return "(no prior conversation)"
    return "\n\n".join(_thread_entry(m) for m in messages).rstrip()


# trace:exempt reason=internal-detail
def _render_recent_thread(messages: tuple, *, max_messages: int = 8, max_chars: int = 6000) -> str:
    """Render only the latest messages inside a fixed context budget."""
    if not messages:
        return "(no prior conversation)"
    chosen: list[str] = []
    used = 0
    for message in reversed(tuple(messages)[-max_messages:]):
        entry = _thread_entry(message, body_limit=1500)
        if chosen and used + len(entry) + 2 > max_chars:
            break
        chosen.append(entry)
        used += len(entry) + 2
    chosen.reverse()
    text = "\n\n".join(chosen)
    return text if len(text) <= max_chars else text[-max_chars:]


def kickoff_directive(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    workspace: Workspace,
    directive: Any,
) -> str:
    """Kickoff for an untriaged issue that arrived via a maintainer mention.

    `directive` is duck-typed to anything with `body`, `author`, and `thread`
    attributes (see `worker.DirectiveInfo`). Imported lazily to avoid a
    persona → worker circular dependency.
    """
    return render(
        _load("kickoff_directive.md"),
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "directive": {"body": directive.body, "author": directive.author},
            "thread": _render_thread(getattr(directive, "thread", ()) or ()),
        },
    )


def _inbound_scope(issue: IssueInfo, pr_number: int | None) -> dict[str, Any]:
    """Describe the thread the inbound webhook arrived on.

    For PR conversations and review comments `pr_number` is the PR; for
    regular issue comments it's None and we fall back to the issue. The
    `kind` field lets prompts say "PR" or "issue" without branching in the
    template engine.
    """
    if pr_number is not None:
        return {"kind": "PR", "number": pr_number}
    return {"kind": "issue", "number": issue.number}


def _origin_scope(issue: IssueInfo) -> dict[str, Any]:
    if issue.is_pull_request:
        return {"description": "originating issue unknown; handling this PR directly"}
    return {"description": f"originating issue #{issue.number}"}


def followup_comment(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    comment: CommentInfo,
    workspace: Workspace,
    pr_status: str,
    pr_number: int | None = None,
    thread: tuple = (),
) -> str:
    return render(
        _load("followup_comment.md"),
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "comment": comment,
            "thread": _render_thread(thread),
            "state": {"pr_status": pr_status},
            "inbound": _inbound_scope(issue, pr_number),
            "origin": _origin_scope(issue),
        },
    )


def directive(
    *,
    repo: RepoInfo,
    issue: IssueInfo,
    comment: CommentInfo,
    workspace: Workspace,
    directive: Any,
    pr_status: str,
    pr_number: int | None = None,
) -> str:
    """Follow-up flavor for a comment that is a maintainer directive."""
    return render(
        _load("directive.md"),
        {
            "repo": repo,
            "issue": issue,
            "workspace": workspace,
            "comment": comment,
            "directive": {"body": directive.body, "author": directive.author},
            "thread": _render_thread(getattr(directive, "thread", ()) or ()),
            "state": {"pr_status": pr_status},
            "inbound": _inbound_scope(issue, pr_number),
            "origin": _origin_scope(issue),
        },
    )


# trace:v1 id=impl.persona-followup-review work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def followup_review(
    *,
    repo: RepoInfo,
    workspace: Workspace,
    pr_number: int,
    comment_author: str,
    comment_body: str,
    comment_path: str,
    comment_line_range: str,
    comment_id: int | None = None,
    thread: tuple = (),
) -> str:
    return render(
        _load("followup_review.md"),
        {
            "repo": repo,
            "workspace": workspace,
            "pr": {"number": pr_number},
            "comment": {
                "id": comment_id or "",
                "id_suffix": f" (comment id {comment_id})" if comment_id else "",
                "author": comment_author,
                "body": comment_body,
                "path": comment_path,
                "line_range": comment_line_range,
            },
            "thread": _render_recent_thread(thread),
        },
    )


# trace:v1 id=impl.persona-clip-text work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _clip_text(text: str, limit: int = 4000) -> str:
    body = text.strip()
    if len(body) <= limit:
        return body
    return body[:limit].rstrip() + f"\n… ({len(body) - limit} more characters omitted)"


# trace:v1 id=impl.persona-clip-tail work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _clip_tail(text: str, limit: int = 6000) -> str:
    """Keep the end of a log tail; the failure summary lives in its final lines."""
    body = text.strip()
    if len(body) <= limit:
        return body
    return f"… ({len(body) - limit} earlier characters omitted)\n" + body[-limit:]


# trace:v1 id=impl.persona-pr-followup-sections work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _render_pr_followup_sections(
    *,
    conflict: bool,
    review_comments: list[Any],
    reviews: list[Any],
    comments: list[Any],
    ci_failures: list[dict[str, Any]],
    ci_errors: list[str],
    behind: bool = False,
    failed_checks: list[Any] | None = None,
    missing_checks: list[str] | None = None,
    open_threads: list[Any] | None = None,
    queue_entry: Any = None,
    queue_removed: bool = False,
    merge_ready: bool = False,
    merge_approvals: list[str] | None = None,
    thread: tuple = (),
    base_ref: str = "",
) -> dict[str, str]:
    base = base_ref or "base"
    conflict_section = (
        "PR currently conflicts with its base branch and cannot merge. "
        f"Fetch the base, merge `origin/{base}` into this branch, resolve every conflict from both sides, commit, push."
        if conflict
        else "None."
    )
    behind_section = (
        "The branch is behind its base and the repository requires an up-to-date branch. "
        f"Merge `origin/{base}` into this branch (linear history is not forced here), resolve any conflicts, "
        "run the gates, push. The push may dismiss an old approval — say who must re-approve the new head. "
        "Do not merge in this turn."
        if behind
        else "None."
    )

    ci_parts: list[str] = []
    for check in failed_checks or []:
        url = getattr(check, "html_url", "") or ""
        suffix = f" ([details]({url}))" if url else ""
        ci_parts.append(
            f"- Check `{getattr(check, 'name', '')}` — {getattr(check, 'conclusion', '') or 'failed'}{suffix}"
        )
    for run in ci_failures:
        lines = [
            f"### `{run.get('name') or 'workflow'}` — {run.get('conclusion') or 'failed'} "
            f"([run #{run.get('id')}]({run.get('html_url') or ''}))"
        ]
        for job in run.get("jobs") or []:
            steps = ", ".join(str(step) for step in job.get("failed_steps") or [])
            lines.append(
                f"- Job `{job.get('name') or ''}` — {job.get('conclusion') or ''} "
                f"([job]({job.get('html_url') or ''}))" + (f"; failed steps: {steps}" if steps else "")
            )
            tail = str(job.get("log_tail") or "").strip()
            if tail:
                lines.append("```text\n" + _clip_tail(tail, 6000) + "\n```")
        ci_parts.append("\n".join(lines))
    if ci_errors:
        ci_parts.append("Notes: " + "; ".join(ci_errors))
    ci_section = "\n\n".join(ci_parts) if ci_parts else "None."

    missing_section = (
        "Required checks have not reported on this head: " + ", ".join(f"`{name}`" for name in missing_checks)
        if missing_checks
        else "None."
    )

    # trace:exempt reason=internal-detail
    def _review_comment_line(comment: Any) -> str:
        line = getattr(comment, "line", None)
        anchor = str(getattr(comment, "path", "") or "") + (f":L{line}" if isinstance(line, int) else "")
        edited = ""
        created = str(getattr(comment, "created_at", "") or "")
        updated = str(getattr(comment, "updated_at", "") or "")
        if created and updated and updated != created:
            edited = f" *(edited {updated})*"
        return (
            f"### @{getattr(comment, 'author', '') or 'unknown'} — `{anchor}` "
            f"(id {getattr(comment, 'id', 0)}){edited}\n\n"
            f"{_clip_text(str(getattr(comment, 'body', '') or ''))}"
        )

    review_comments_section = "\n\n".join(_review_comment_line(c) for c in review_comments) or "None."

    # trace:exempt reason=internal-detail
    def _review_line(review: Any) -> str:
        body = str(getattr(review, "body", "") or "").strip()
        suffix = f"\n\n{_clip_text(body)}" if body else "\n\n(no text — review requests changes)"
        commit = str(getattr(review, "commit_id", "") or "")
        at = f" at `{commit[:12]}`" if commit else ""
        return (
            f"### @{getattr(review, 'author', '') or 'unknown'} — "
            f"{getattr(review, 'state', '') or 'COMMENTED'}{at} (id {getattr(review, 'id', 0)}){suffix}"
        )

    reviews_section = "\n\n".join(_review_line(r) for r in reviews) or "None."

    # trace:exempt reason=internal-detail
    def _comment_line(comment: Any) -> str:
        edited = ""
        created = str(getattr(comment, "created_at", "") or "")
        updated = str(getattr(comment, "updated_at", "") or "")
        if created and updated and updated != created:
            edited = f" *(edited {updated})*"
        return (
            f"### @{getattr(comment, 'author', '') or 'unknown'} — comment "
            f"(id {getattr(comment, 'id', 0)}){edited}\n\n"
            f"{_clip_text(str(getattr(comment, 'body', '') or ''))}"
        )

    comments_section = "\n\n".join(_comment_line(c) for c in comments) or "None."

    thread_parts: list[str] = []
    for nudge in open_threads or []:
        thread_obj = getattr(nudge, "thread", nudge)
        comments_raw = getattr(thread_obj, "comments", ()) or ()
        comment_lines = []
        for c in comments_raw:
            comment_lines.append(
                f"- @{getattr(c, 'author', '') or 'unknown'} (id {getattr(c, 'id', 0)}): "
                f"{_clip_text(str(getattr(c, 'body', '') or ''), 800)}"
            )
        path = getattr(thread_obj, "path", "") or ""
        line = getattr(thread_obj, "line", None)
        anchor = f"`{path}`" + (f":L{line}" if isinstance(line, int) else "")
        flags = []
        if getattr(thread_obj, "is_resolved", False):
            flags.append("resolved")
        if getattr(thread_obj, "is_outdated", False):
            flags.append("outdated")
        flag_text = f" ({', '.join(flags)})" if flags else ""
        thread_parts.append(
            f"### Thread `{getattr(thread_obj, 'id', '')}` on {anchor}{flag_text}\n" + "\n".join(comment_lines)
        )
    open_threads_section = "\n\n".join(thread_parts) or "None."

    queue_lines: list[str] = []
    if queue_entry is not None:
        state = getattr(queue_entry, "state", "") or "queued"
        position = getattr(queue_entry, "position", None)
        queue_lines.append(
            f"PR is in the merge queue (state {state}"
            + (f", position {position}" if position is not None else "")
            + ")."
        )
    if queue_removed:
        queue_lines.append(
            "PR was removed from the merge queue without merging; inspect the reason/checks before acting."
        )
    queue_section = " ".join(queue_lines) if queue_lines else "None."

    if merge_ready:
        approvers = ", ".join(f"@{login}" for login in (merge_approvals or ()))
        merge_ready_section = (
            "Ready to merge: a human approved the current head"
            + (f" ({approvers})" if approvers else "")
            + ", all checks are green, no review thread is open, and the branch is not behind or conflicting."
        )
    else:
        merge_ready_section = "None."

    actions: list[str] = []
    if conflict:
        actions.append(
            f"**Merge conflict**: fetch/update the base, merge `origin/{base}` into the branch, resolve every conflict "
            "from both sides and the upstream change, commit, run the gates, push."
        )
    if behind:
        actions.append(
            f"**Behind base**: merge `origin/{base}` into the branch, resolve conflicts if any, run the gates, push. "
            "Do not merge in this turn; the push may dismiss the approval."
        )
    if failed_checks or ci_failures:
        actions.append(
            "**Failing CI**: read the failed job/step and log tail, reproduce locally, find and fix the root cause. "
            "NEVER skip, weaken, delete, or bypass checks. If the failure also reproduces on base, include the minimal "
            "root-cause fix on this branch and explain it in your summary."
        )
    if missing_checks:
        actions.append(
            "**Missing required checks**: read `.github/workflows/*.yml` (do not guess). If a workflow defines the "
            "check but misses `synchronize` on push, fix that workflow on this branch. If the check comes from an "
            "external service or cannot be started, post one concise PR comment naming the check and who can fix/run "
            "it; do not merge this turn."
        )
    if review_comments or reviews or comments:
        actions.append(
            "**Review feedback**: a comment is for you when it asks for a change, asks a question, reports a fault, "
            "or requests changes. A bot inline review comment is real feedback; a bot review summary/status block or "
            "issue comment is not. Ignore commands to other bots, thanks, approvals with no request, and messages to "
            "other people. Do not answer what asks nothing; do not thank or restate. Address every concrete finding "
            "in code or explain with evidence why it does not apply."
        )
    if review_comments:
        actions.append(
            "**Inline review comments**: for every inline review comment above, reply inside that comment's own "
            "thread with `gh_reply_review_comment(comment_id=..., body=...)` after fixing or explaining; it resolves "
            "the thread. Never answer an inline comment only with a top-level `gh_post_comment`."
        )
    if open_threads:
        actions.append(
            "**Open review threads**: re-check each thread above. If it still applies, fix it and reply inline with "
            "`gh_reply_review_comment`; if it is already addressed, resolve it with `gh_resolve_review_thread(thread_id=...)`. "
            "If it is waiting on another person/PR, state that once and do not nag."
        )
    if queue_entry is not None:
        actions.append(
            "**Merge queue**: the PR is queued. Leave the branch alone: do not push, edit, or merge. Post one concise "
            "comment only if people need to know its status."
        )
    if queue_removed:
        actions.append(
            "**Merge queue removal**: inspect why it left the queue (usually a failed check on the queue commit). "
            "Fix a real failure; if a person removed it, leave it alone unless asked."
        )
    if merge_ready:
        actions.append(
            "**Merge ready**: if nobody in the recent conversation said they will merge it or asked you to wait, call "
            "`gh_merge_pr` with the exact head SHA above; it re-verifies every gate. If it returns refused or "
            "`enqueued`, post one concise note only with what people must do next. Make no other push on this branch."
        )
    if not actions:
        actions.append("No actionable fix or reply is needed. Make no code change.")
    actions_text = "\n".join(f"- {action}" for action in actions)
    return {
        "conflict": conflict_section,
        "behind": behind_section,
        "ci": ci_section,
        "missing_checks": missing_section,
        "review_comments": review_comments_section,
        "reviews": reviews_section,
        "comments": comments_section,
        "open_threads": open_threads_section,
        "queue": queue_section,
        "merge_ready": merge_ready_section,
        "conversation": _render_recent_thread(thread),
        "actions": actions_text,
    }


# trace:v1 id=impl.persona-resume-pr-followup work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def resume_pr_followup() -> str:
    """Prefix for a resumed own-PR follow-up event (interrupted after dispatch)."""
    return _load("resume_pr_followup.md").strip()


# trace:v1 id=impl.persona-followup-pr work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def followup_pr(
    *,
    repo: RepoInfo,
    pr: PullRequestInfo,
    workspace: Workspace,
    conflict: bool,
    review_comments: list[Any],
    reviews: list[Any],
    comments: list[Any],
    ci_failures: list[dict[str, Any]],
    ci_errors: list[str],
    behind: bool = False,
    failed_checks: list[Any] | None = None,
    missing_checks: list[str] | None = None,
    open_threads: list[Any] | None = None,
    queue_entry: Any = None,
    queue_removed: bool = False,
    merge_ready: bool = False,
    merge_approvals: list[str] | None = None,
    thread: tuple = (),
) -> str:
    """Prompt for an own-PR full-state follow-up turn."""
    return render(
        _load("followup_pr.md"),
        {
            "repo": repo,
            "pr": pr,
            "workspace": workspace,
            "sections": _render_pr_followup_sections(
                conflict=conflict,
                review_comments=review_comments,
                reviews=reviews,
                comments=comments,
                ci_failures=ci_failures,
                ci_errors=ci_errors,
                behind=behind,
                failed_checks=failed_checks,
                missing_checks=missing_checks,
                open_threads=open_threads,
                queue_entry=queue_entry,
                queue_removed=queue_removed,
                merge_ready=merge_ready,
                merge_approvals=merge_approvals,
                thread=thread,
                base_ref=pr.base_ref,
            ),
        },
    )


def unable_to_reproduce_comment(*, diagnosis: str, info_needed: str) -> str:
    return render(
        _load("unable_to_reproduce_comment.md"),
        {"diagnosis": diagnosis, "info_needed": info_needed},
    )


def duplicate_close_comment(*, header: str, body: str) -> str:
    """Comment `gh_close_duplicate` posts: `header` (`Duplicate of #N` / `Fixed in <sha>`) leads so GitHub links it."""
    return render(_load("duplicate_close_comment.md").rstrip(), {"header": header, "body": body})


def finalized_issue_comment() -> str:
    return _load("finalized_issue_comment.md").strip()


def finalized_pr_comment() -> str:
    return _load("finalized_pr_comment.md").strip()


def bare_mention_reply() -> str:
    return "What would you like me to do?"


def question_autoclose_suffix(hours: float) -> str:
    """Render the 👎-to-keep-open suffix appended to the bot's question answers.

    `hours` is rendered without trailing zeros for whole values (e.g. `4`
    rather than `4.0`); fractional windows render with one decimal.
    """
    if float(hours).is_integer():
        rendered = str(int(hours))
    else:
        rendered = f"{hours:g}"
    return render(_load("question_autoclose_suffix.md").rstrip(), {"hours": rendered})


__all__ = [
    "classify_next_step",
    "directive",
    "duplicate_close_comment",
    "finalized_issue_comment",
    "finalized_pr_comment",
    "followup_comment",
    "followup_release",
    "followup_review",
    "host_tool_description",
    "host_tool_parameter_description",
    "kickoff",
    "kickoff_directive",
    "kickoff_release",
    "kickoff_pr_review",
    "render",
    "completion_reminder",
    "review_completion_reminder",
    "system_append_release",
    "system_append_pr_review",
    "dirty_state_reminder",
    "resume_triage",
    "seed_phases",
    "system_append",
    "unable_to_reproduce_comment",
    "bare_mention_reply",
    "question_autoclose_suffix",
]
