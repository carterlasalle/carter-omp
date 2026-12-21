"""Coverage for the directive prompt assembly."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from carter_omp import persona
from carter_omp.github_client import CommentInfo, IssueIndexEntry, IssueInfo, PullRequestInfo, RepoInfo
from carter_omp.sandbox import Workspace
from carter_omp.worker import DirectiveInfo, ReleaseTaskContext, ThreadMessage

_REPO = RepoInfo(full_name="octo/widget", default_branch="main", clone_url="", private=False)
_ISSUE = IssueInfo(
    repo="octo/widget",
    number=1080,
    title="broken thing",
    body="the body text",
    state="open",
    author="alice",
    labels=(),
    is_pull_request=False,
)
_WORKSPACE = Workspace(
    root=Path("/tmp/ws"),
    repo_dir=Path("/tmp/repo"),
    session_dir=Path("/tmp/session"),
    context_dir=Path("/tmp/ctx"),
    artifacts_dir=Path("/tmp/artifacts"),
    branch="carter-omp/abc/test",
    repo_full_name="octo/widget",
    issue_number=1080,
)
_PR = PullRequestInfo(
    repo="octo/widget",
    number=99,
    html_url="https://github.com/octo/widget/pull/99",
    head_ref="fix-crash",
    base_ref="main",
    state="open",
    author="alice",
    head_repo="alice/widget",
)
_COMMENT = CommentInfo(id=1, author="can1357", body="@carter-omp please fix", created_at="2026-05-14T20:00:00Z")


def _Repo(**kw: Any) -> RepoInfo:
    """A real `RepoInfo` with fixture defaults, overridable per test."""
    return replace(_REPO, **kw)


def _Issue(**kw: Any) -> IssueInfo:
    return replace(_ISSUE, **kw)


def _Workspace(**kw: Any) -> Workspace:
    return replace(_WORKSPACE, **kw)


def _Pr(**kw: Any) -> PullRequestInfo:
    return replace(_PR, **kw)


def _Comment(**kw: Any) -> CommentInfo:
    return replace(_COMMENT, **kw)


def test_render_thread_empty_yields_placeholder() -> None:
    assert persona._render_thread(()).startswith("(no prior")


def test_render_thread_orders_kinds_with_appropriate_headers() -> None:
    thread = (
        ThreadMessage(kind="issue_body", author="alice", body="orig report", created_at=""),
        ThreadMessage(kind="comment", author="bob", body="me too", created_at="2026-05-01T10:00:00Z"),
        ThreadMessage(
            kind="review_comment",
            author="codex",
            body="leak here",
            created_at="2026-05-02T10:00:00Z",
            path="src/foo.py",
            line=42,
        ),
        ThreadMessage(
            kind="review",
            author="codex",
            body="two issues",
            created_at="2026-05-02T10:01:00Z",
            state="CHANGES_REQUESTED",
        ),
    )
    out = persona._render_thread(thread)
    # Issue body header (no timestamp).
    assert "### @alice — issue body" in out
    assert "orig report" in out
    # Comment header with timestamp.
    assert "### @bob — comment *(2026-05-01T10:00:00Z)*" in out
    assert "me too" in out
    # Review comment with file:line anchor.
    assert "### @codex — review comment on `src/foo.py`:L42" in out
    assert "leak here" in out
    # Review with state badge.
    assert "### @codex — review (CHANGES_REQUESTED)" in out
    assert "two issues" in out


def test_directive_prompt_embeds_thread_and_directive_body() -> None:
    thread = (
        ThreadMessage(kind="comment", author="alice", body="follow up please", created_at="2026-05-01T10:00:00Z"),
    )
    out = persona.directive(
        repo=_Repo(),
        issue=_Issue(),
        comment=_Comment(),
        workspace=_Workspace(),
        directive=DirectiveInfo(body="apply fix Y", author="can1357", thread=thread),
        pr_status="PR #1080 is open",
    )
    assert "octo/widget#1080" in out
    assert "@can1357" in out
    assert "apply fix Y" in out
    assert "follow up please" in out
    assert "PR #1080 is open" in out


def test_followup_comment_prompt_embeds_thread_context() -> None:
    thread = (
        ThreadMessage(kind="pr_body", author="carter-omp", body="PR body", created_at=""),
        ThreadMessage(kind="comment", author="can1357", body="prior request", created_at="2026-05-01T10:00:00Z"),
    )
    out = persona.followup_comment(
        repo=_Repo(),
        issue=_Issue(),
        comment=_Comment(body="current request"),
        workspace=_Workspace(),
        pr_status="PR #1080 is open",
        pr_number=1080,
        thread=thread,
    )

    assert "Prior conversation" in out
    assert "PR body" in out
    assert "prior request" in out
    assert "current request" in out


def test_kickoff_directive_prompt_embeds_thread_and_classify_instruction() -> None:
    thread = (ThreadMessage(kind="issue_body", author="alice", body="failing on macos", created_at=""),)
    out = persona.kickoff_directive(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        directive=DirectiveInfo(body="reproduce + fix", author="can1357", thread=thread),
    )
    assert "octo/widget#1080" in out
    assert "failing on macos" in out
    assert "reproduce + fix" in out
    # The kickoff variant must still tell the agent to classify first.
    assert "Classify first" in out


def test_resume_triage_renders_branch_and_issue() -> None:
    out = persona.resume_triage(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
    )
    # Working branch surfaces literally so the agent sees what it's on.
    assert "carter-omp/abc/test" in out
    # Issue identity surfaces with the title.
    assert "octo/widget#1080" in out
    assert "broken thing" in out
    # The prompt instructs the agent to reconcile drift via fetch_issue_thread.
    assert "fetch_issue_thread" in out


def test_kickoff_pr_review_formats_head_repo_and_origin_base() -> None:
    out = persona.kickoff_pr_review(
        repo=_Repo(),
        pr=_Pr(),
        workspace=_Workspace(),
    )
    assert "`fix-crash` from `alice/widget`" in out
    assert "git diff origin/main...HEAD" in out


def test_review_completion_reminder_mentions_submit_only() -> None:
    out = persona.review_completion_reminder(
        repo=_Repo(),
        issue=_Issue(number=99, title="Fix parser"),
        workspace=_Workspace(branch="review/pr-99"),
    )
    assert "submit_pr_review" in out
    assert "gh_open_pr" not in out


def test_completion_reminder_limits_mark_unable_to_reporter_details() -> None:
    out = persona.completion_reminder(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
    )
    assert "reporter-provided reproduction details" in out
    assert "maintainer input" not in out


def test_system_append_renders_configured_bot_login() -> None:
    out = persona.system_append(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        bot_login="Svitter",
    )
    # The hardcoded persona name MUST be replaced by the configured login so
    # the agent self-mentions the account that actually receives webhooks.
    assert "You are **@Svitter**" in out
    assert "**carter_omp**" not in out


def test_system_append_routes_push_refusal_to_maintainer_comment_only() -> None:
    out = persona.system_append(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        bot_login="Svitter",
    )
    assert "Unresolvable push refusal" in out
    assert "`gh_post_comment` maintainer" in out
    assert "or use `mark_unable_to_reproduce`" not in out


def test_system_append_pr_review_renders_configured_bot_login() -> None:
    out = persona.system_append_pr_review(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        bot_login="Svitter",
    )
    assert "@Svitter" in out
    assert "**carter_omp**" not in out


def _release_context() -> ReleaseTaskContext:
    return ReleaseTaskContext(
        tag="v17.2.8",
        version="17.2.8",
        round=2,
        max_rounds=5,
        head_sha="a" * 40,
        default_branch="main",
        failures_text="## CI / check (failure)\n`bun check` failed",
        run_urls=("https://example.invalid/runs/10",),
    )


def test_release_prompts_preserve_retag_contract() -> None:
    release = _release_context()
    system = persona.system_append_release(
        repo=_Repo(),
        release=release,
        workspace=_Workspace(branch="main"),
        release_commit_prefix="chore: bump version to ",
    )
    kickoff = persona.kickoff_release(
        repo=_Repo(),
        release=release,
        workspace=_Workspace(branch="main"),
    )
    followup = persona.followup_release(
        repo=_Repo(),
        release=release,
        workspace=_Workspace(branch="main"),
    )

    assert "`chore: bump version to 17.2.8`" in system
    assert "NEVER bump versions or changelogs" in system
    assert "After `release_retag` succeeds, END YOUR TURN" in system
    assert "`bun check` failed" in kickoff
    assert "2/5" in kickoff
    assert "still failing" in followup
    assert "crash-resumed round" in followup


def test_release_todo_phases_end_in_retag() -> None:
    phases = persona.seed_phases("handle_release_ci")
    assert [phase["name"] for phase in phases] == ["Diagnose", "Fix", "Retag"]
    assert phases[-1]["tasks"][-1] == "Call release_retag and end the turn"


def test_kickoff_renders_every_comment_inline() -> None:
    """Label-triggered triage must see the whole thread without a tool call."""
    thread = (
        ThreadMessage(kind="comment", author="alice", body="fails on macOS 15", created_at="2026-10-01T00:00:00Z"),
        ThreadMessage(kind="comment", author="bob", body="also fails on Linux", created_at="2026-10-02T00:00:00Z"),
    )

    out = persona.kickoff(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), thread=thread)

    assert "fails on macOS 15" in out
    assert "also fails on Linux" in out
    assert "@alice" in out and "@bob" in out
    assert "## Comments on this issue" in out


def test_system_prompts_prune_tracelayer() -> None:
    """The sandbox has no `trace` binary by design; a repo's TraceLayer hooks
    must not become a gate the agent burns time trying to satisfy (its
    `uv run trace` fallback hangs ~180s per call and aborts runs)."""
    for out in (
        persona.system_append(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), bot_login="carter-omp"),
        persona.system_append_pr_review(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), bot_login="carter-omp"),
    ):
        assert "TraceLayer (`trace`) is absent by design" in out
        assert "NEVER install, run, or wait on it" in out


def test_system_append_renders_configured_coauthor_and_not_a_hardcoded_one() -> None:
    """The trailer instruction comes from the deployment's config.

    It used to be a literal address in the template, so an operator who changed
    `CARTER_OMP_GIT_COAUTHOR` (or swapped author/co-author) got a prompt naming
    an address the commit hook would not use — and a repo whose own
    `core.hooksPath` replaces the hook had no other enforcement.
    """
    configured = persona.system_append(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        bot_login="carter-omp",
        coauthor="Someone Else <someone@example.com>",
    )
    assert "Co-authored-by: Someone Else <someone@example.com>" in configured
    assert "carterlasalle@gmail.com" not in configured

    disabled = persona.system_append(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        bot_login="carter-omp",
        coauthor="",
    )
    assert "do not add a `Co-authored-by:` trailer" in disabled
    assert "carterlasalle@gmail.com" not in disabled


def test_system_append_renders_the_repo_policy_section() -> None:
    """Operator feature switches reach the prompt as an explicit policy block."""
    out = persona.system_append(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        bot_login="carter-omp",
        repo_policy_section="<repo-policy>\nCI disabled here.\n</repo-policy>",
    )

    assert "<repo-policy>" in out
    assert "CI disabled here." in out


def test_root_cause_section_demands_a_trace_and_names_reopens() -> None:
    """The block is the difference between 'fix the root cause' as a slogan and
    as a deliverable: file:line, mechanism, and why it is not a band-aid."""
    from carter_omp.persona import root_cause_section

    plain = root_cause_section(reopened=False, prior_runs=0)
    assert "`## Cause`" in plain
    assert "expected, intended, or by design" in plain
    assert "REOPENED" not in plain
    assert "completed run" not in plain

    reopened = root_cause_section(reopened=True, prior_runs=3)
    assert "REOPENED" in reopened
    assert "3 completed run(s)" in reopened


def test_authority_section_only_for_maintainer_triggers() -> None:
    """'Deferring to maintainers' is wrong when the maintainer asked for it."""
    from carter_omp.persona import authority_section

    assert authority_section(actor="someone", trigger_kind="mention", is_maintainer=False) == ""
    assert authority_section(actor="", trigger_kind="label", is_maintainer=True) == ""

    block = authority_section(actor="carterlasalle", trigger_kind="label", is_maintainer=True)
    assert "`carterlasalle`" in block
    assert "`label`" in block
    assert "do not defer" in block
    assert "maintainer judgment" in block
    assert "Make the call, do the work" not in block
    assert "does not itself authorize implementation" in block

    authorized = authority_section(
        actor="carterlasalle", trigger_kind="mention", is_maintainer=True, implementation_authorized=True
    )
    assert "Make the call, do the work" in authorized
    assert "does not itself authorize implementation" not in authorized


def test_kickoff_lists_duplicate_candidates_with_state() -> None:
    original = IssueIndexEntry(
        repo="octo/widget",
        number=10,
        is_pull_request=False,
        title="Ctrl+C kills subagents",
        body="",
        state="closed",
        state_reason="not_planned",
        merged_at="",
        author="bob",
        labels=(),
        comments=0,
        created_at="",
        updated_at="",
        html_url="",
    )
    out = persona.kickoff(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), candidates=[original])
    assert "- #10 (issue, closed (not_planned)) Ctrl+C kills subagents" in out
    # Unknown (index not built) must not read as "no duplicates exist".
    unknown = persona.kickoff(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), candidates=None)
    assert "gh_search_issues" in unknown.split("Closest matches", 1)[1].split("---", 1)[0]


def test_system_prompt_has_github_voice_and_comment_discipline() -> None:
    out = persona.system_append(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), bot_login="carter-omp")
    assert "# Voice and comments on GitHub" in out
    assert "Lead with the point" in out
    assert "do not comment at all" in out
    assert "Bot review summaries/status blocks" in out
    assert "do not push or merge" in out


def test_followup_pr_prompt_carries_conversation_and_all_event_actions() -> None:
    thread = (
        ThreadMessage(
            kind="comment",
            author="alice",
            body="I am handling this PR, wait please",
            created_at="2026-05-01T10:00:00Z",
            updated_at="2026-05-01T10:05:00Z",
        ),
    )
    check = type("Check", (), {"name": "test", "conclusion": "failure", "html_url": "u"})()
    thread_obj = type(
        "Thread",
        (),
        {
            "id": "T1",
            "path": "a.py",
            "line": 3,
            "is_resolved": False,
            "is_outdated": False,
            "comments": (type("C", (), {"author": "rev", "body": "please fix"})(),),
        },
    )()
    nudge = type("Nudge", (), {"thread": thread_obj})()
    out = persona.followup_pr(
        repo=_Repo(),
        pr=_Pr(number=9, head_sha="abc123"),
        workspace=_Workspace(),
        conflict=False,
        behind=True,
        review_comments=[],
        reviews=[],
        comments=[],
        ci_failures=[],
        ci_errors=[],
        failed_checks=[check],
        missing_checks=["lint"],
        open_threads=[nudge],
        queue_removed=True,
        merge_ready=True,
        merge_approvals=["alice"],
        thread=thread,
    )
    assert "I am handling this PR" in out
    assert "(edited 2026-05-01T10:05:00Z)" in out
    assert "What a person asked or promised there still stands" in out
    assert "Leave it to them" in out or "left to them" in out
    assert "merge `origin/main`" in out
    assert "test" in out and "lint" in out
    assert "T1" in out and "please fix" in out
    assert "removed from the merge queue" in out
    assert "gh_merge_pr" in out
    assert "make no code change" in out or "No actionable" in out
    assert "gh_open_pr" in out


def test_review_prompts_include_recent_conversation_and_decision_criteria() -> None:
    thread = (ThreadMessage(kind="comment", author="alice", body="please check the null path", created_at="t"),)
    kickoff = persona.kickoff_pr_review(repo=_Repo(), pr=_Pr(number=9), workspace=_Workspace(), thread=thread)
    assert "Recent PR conversation" in kickoff
    assert "please check the null path" in kickoff
    followup = persona.followup_review(
        repo=_Repo(),
        workspace=_Workspace(),
        pr_number=9,
        comment_author="rev",
        comment_body="fix this",
        comment_path="a.py",
        comment_line_range=":L3",
        comment_id=77,
        thread=thread,
    )
    assert "Recent PR conversation" in followup
    assert "please check the null path" in followup
    assert "Decide whether this comment is for you" in followup
    assert "If nothing is asked" in followup
    assert "gh_reply_review_comment(comment_id=77" in followup
    assert "comment id 77" in followup


def test_render_thread_marks_edits() -> None:
    out = persona._render_thread(
        (
            ThreadMessage(
                kind="comment",
                author="alice",
                body="new text",
                created_at="t1",
                updated_at="t2",
            ),
        )
    )
    assert "*(edited t2)*" in out


def test_rules_render_static_contract() -> None:
    out = persona.rules(repo=_Repo(), bot_login="carter-omp")
    assert "You have no credentials" in out
    assert "repository data for repository work only" in out
    assert "Never silence a failure" in out
    assert "gh_merge_pr" not in out  # static rules, not tool-specific


def test_comment_and_directive_prompts_carry_handling_guard() -> None:
    follow = persona.followup_comment(
        repo=_Repo(),
        issue=_Issue(),
        comment=_Comment(body="please change this"),
        workspace=_Workspace(),
        pr_status="PR #1080 is open",
        pr_number=1080,
        thread=(ThreadMessage(kind="comment", author="alice", body="I am handling this", created_at="t"),),
    )
    assert "handling this thread" in follow
    assert "do not push" in follow
    directive = persona.kickoff_directive(
        repo=_Repo(),
        issue=_Issue(),
        workspace=_Workspace(),
        directive=DirectiveInfo(body="apply fix Y", author="can1357", thread=()),
    )
    assert "respect that unless this directive explicitly overrides it" in directive
    kickoff = persona.kickoff(repo=_Repo(), issue=_Issue(), workspace=_Workspace(), thread=(), candidates=[])
    assert "do not comment, push, or open a PR" in kickoff
