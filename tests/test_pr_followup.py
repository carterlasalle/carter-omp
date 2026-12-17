from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from carter_omp import persona, tasks, worker
from carter_omp.config import Settings
from carter_omp.db import Database
from carter_omp.github_client import (
    CheckRunInfo,
    CommentInfo,
    IssueInfo,
    MergeQueueEntryInfo,
    MergeResultInfo,
    PullRequestInfo,
    PullRequestReviewInfo,
    RepoInfo,
    ReviewCommentInfo,
    ReviewThreadCommentInfo,
    ReviewThreadInfo,
    WorkflowJobInfo,
    WorkflowRunInfo,
)
from carter_omp.pr_followup import (
    attach_ci_failure_dossier,
    collect_pr_followup_work,
    is_benign_reviewer_comment,
    record_thread_nudges,
)
from carter_omp.queue import WorkerPool
from carter_omp.sandbox import LocalGitTransport, Workspace
from carter_omp.slot_pool import SlotPool
from tests.fakes import FakeGitHub, FakeSandbox


def _pr(*, number: int = 9, author: str = "carter_omp-bot", **overrides: Any) -> PullRequestInfo:
    data: dict[str, Any] = {
        "repo": "octo/widget",
        "number": number,
        "html_url": f"https://github.com/octo/widget/pull/{number}",
        "head_ref": "carter-omp/abc12345/fix-it",
        "base_ref": "main",
        "state": "open",
        "author": author,
        "head_repo": "octo/widget",
        "title": "Fix it",
        "head_sha": "abc123",
        "base_sha": "base999",
    }
    data.update(overrides)
    return PullRequestInfo(**data)


class _FollowupGitHub(FakeGitHub):
    def __init__(
        self,
        *,
        pr: PullRequestInfo,
        comments: list[CommentInfo] | None = None,
        review_comments: list[ReviewCommentInfo] | None = None,
        reviews: list[PullRequestReviewInfo] | None = None,
        runs: list[WorkflowRunInfo] | None = None,
        jobs: dict[int, list[WorkflowJobInfo]] | None = None,
        logs: dict[int, str] | None = None,
        check_runs: list[CheckRunInfo] | None = None,
        required_checks: tuple[str, ...] = (),
        threads: list[ReviewThreadInfo] | None = None,
        queue_entry: MergeQueueEntryInfo | None = None,
    ) -> None:
        super().__init__()
        self.pr = pr
        self.comments = comments or []
        self.review_comments = review_comments or []
        self.reviews = reviews or []
        self.runs = runs or []
        self.jobs = jobs or {}
        self.logs = logs or {}
        self.check_runs = check_runs or []
        self.required_checks = required_checks
        self.threads = threads or []
        self.queue_entry = queue_entry
        self.merged: list[tuple[str, int, str]] = []
        self.repo = RepoInfo(
            full_name="octo/widget",
            default_branch="main",
            clone_url="https://github.com/octo/widget.git",
            private=False,
        )
        self.issue = IssueInfo(
            repo="octo/widget",
            number=pr.number,
            title=pr.title,
            body="PR body",
            state="open",
            author=pr.author,
            labels=(),
            is_pull_request=True,
        )

    async def get_pull_request(self, repo: str, number: int) -> PullRequestInfo:
        assert (repo, number) == ("octo/widget", self.pr.number)
        return self.pr

    async def get_repo(self, repo: str) -> RepoInfo:
        assert repo == "octo/widget"
        return self.repo

    async def get_issue(self, repo: str, number: int) -> IssueInfo:
        assert repo == "octo/widget"
        return self.issue

    async def list_comments(self, repo: str, number: int) -> list[CommentInfo]:
        del repo, number
        return list(self.comments)

    async def list_review_comments(self, repo: str, pr_number: int) -> list[ReviewCommentInfo]:
        del repo, pr_number
        return list(self.review_comments)

    async def list_pr_reviews(self, repo: str, pr_number: int) -> list[PullRequestReviewInfo]:
        del repo, pr_number
        return list(self.reviews)

    async def list_workflow_runs(self, repo: str, *, head_sha: str) -> list[WorkflowRunInfo]:
        del repo
        assert head_sha == self.pr.head_sha
        return list(self.runs)

    async def list_workflow_jobs(self, repo: str, run_id: int) -> list[WorkflowJobInfo]:
        del repo
        return list(self.jobs.get(run_id, []))

    async def get_job_log_tail(self, repo: str, job_id: int, *, tail_lines: int = 200) -> str:
        del repo, tail_lines
        return self.logs.get(job_id, "")

    async def list_check_runs(self, repo: str, ref: str) -> list[CheckRunInfo]:
        del repo
        assert ref == self.pr.head_sha
        return list(self.check_runs)

    async def get_required_checks(self, repo: str, branch: str) -> tuple[str, ...]:
        del repo
        assert branch == self.pr.base_ref
        return self.required_checks

    async def get_review_threads(self, repo: str, pr_number: int) -> list[ReviewThreadInfo]:
        del repo, pr_number
        return list(self.threads)

    async def get_merge_queue_entry(self, repo: str, pr_number: int) -> MergeQueueEntryInfo | None:
        del repo, pr_number
        return self.queue_entry

    async def merge_pull_request(
        self, repo: str, number: int, *, head_sha: str, merge_method: str | None = None
    ) -> MergeResultInfo:
        del merge_method
        self.merged.append((repo, number, head_sha))
        return MergeResultInfo(merged=True, message="Merged", sha=head_sha)


def _workspace(tmp_path: Path) -> Workspace:
    session = tmp_path / "sess"
    session.mkdir(exist_ok=True)
    return Workspace(
        root=tmp_path,
        repo_dir=tmp_path / "repo",
        session_dir=session,
        context_dir=tmp_path / "ctx",
        artifacts_dir=tmp_path / "artifacts",
        branch="carter-omp/abc12345/fix-it",
        repo_full_name="octo/widget",
        issue_number=9,
    )


@pytest.mark.asyncio
async def test_collect_pr_followup_work_batches_comments_ci_and_conflict(db: Database, settings: Settings) -> None:
    settings.reviewer_bots_raw = "coderabbitai,sourcery-ai"
    gh = _FollowupGitHub(
        pr=_pr(mergeable=False, mergeable_state="dirty"),
        comments=[
            CommentInfo(1, "sourcery-ai[bot]", "<!-- Generated by sourcery-ai[bot]: start review_guide -->", "t"),
            CommentInfo(2, "carterlasalle", "please also fix X", "t"),
            CommentInfo(3, settings.bot_login, "own summary", "t"),
            CommentInfo(4, "stranger", "drive by", "t"),
        ],
        review_comments=[
            ReviewCommentInfo(20, "sourcery-ai[bot]", "**High** fix this", "src/a.py", 10, "t"),
            ReviewCommentInfo(21, settings.bot_login, "own reply", "src/a.py", 10, "t"),
        ],
        reviews=[
            PullRequestReviewInfo(30, "sourcery-ai[bot]", "Hey - I've found 1 issue", "COMMENTED", "t"),
            PullRequestReviewInfo(31, "carterlasalle", "approved", "APPROVED", "t"),
        ],
        runs=[
            WorkflowRunInfo(
                100, "CI", "pull_request", "completed", "failure", "carter-omp/x", "abc123", "u", 1, "2026-01-02"
            ),
            WorkflowRunInfo(
                101, "PR #9", "dynamic", "completed", "success", "refs/pull/9/head", "abc123", "u", 1, "2026-01-02"
            ),
            WorkflowRunInfo(
                90, "Lint", "pull_request", "completed", "failure", "carter-omp/x", "abc123", "u", 1, "2026-01-01"
            ),
            WorkflowRunInfo(
                91, "Lint", "pull_request", "completed", "success", "carter-omp/x", "abc123", "u", 1, "2026-01-03"
            ),
        ],
    )
    settings.pr_feedback_batch_seconds = 0
    work = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
    )
    assert work is not None
    assert work.conflict_key == "abc123:main"
    assert [c.id for c in work.review_comments] == [20]
    # Bot review summaries are ignored; an approved review with text is feedback.
    assert [r.id for r in work.reviews] == [31]
    assert [c.id for c in work.comments] == [2]
    # Failing workflow runs wait out the CI debounce window.
    assert work.ci_key is None
    later = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=datetime.now(UTC) + timedelta(seconds=61),
    )
    assert later is not None
    assert later.ci_key is not None
    assert [r.id for r in later.workflow_runs] == [100]
    assert later.has_work
    assert later.fingerprint()

    db.mark_pr_followup_items_handled(
        "octo/widget#42",
        [("review_comment", "20"), ("ci", later.ci_key or ""), ("comment", "2"), ("review", "31")],
    )
    again = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=datetime.now(UTC) + timedelta(seconds=122),
    )
    assert again is not None
    assert again.review_comments == []
    assert again.workflow_runs == []
    assert again.reviews == []
    assert again.comments == []


def test_benign_reviewer_bot_notices_are_ignored(settings: Settings) -> None:
    settings.reviewer_bots_raw = "coderabbitai,sourcery-ai"
    assert is_benign_reviewer_comment(
        "coderabbitai[bot]",
        "<!-- This is an auto-generated comment: skip review by coderabbit.ai -->\nReview skipped",
        settings=settings,
    )
    assert is_benign_reviewer_comment(
        "sourcery-ai[bot]", "Sourcery didn't review this pull request.", settings=settings
    )
    assert not is_benign_reviewer_comment(
        "sourcery-ai[bot]", "**High** stale symbols remain after re-import", settings=settings
    )
    assert not is_benign_reviewer_comment("carterlasalle", "please fix", settings=settings)


@pytest.mark.asyncio
async def test_attach_ci_failure_dossier_collects_failed_jobs_and_logs(settings: Settings, db: Database) -> None:
    settings.pr_ci_debounce_seconds = 0
    gh = _FollowupGitHub(
        pr=_pr(),
        runs=[WorkflowRunInfo(100, "CI", "pull_request", "completed", "failure", "b", "abc123", "run-url", 1, "t")],
        jobs={
            100: [
                WorkflowJobInfo(7, 100, "test", "completed", "failure", "job-url", ("pytest",)),
                WorkflowJobInfo(8, 100, "lint", "completed", "success", "job2", ()),
            ]
        },
        logs={7: "FAILED test_foo\nassert 1 == 2"},
    )
    work = await collect_pr_followup_work(
        github=gh, db=db, settings=settings, repo="octo/widget", pr_number=9, issue_key_value="octo/widget#9"
    )
    assert work is not None
    await attach_ci_failure_dossier(work, gh)
    assert len(work.ci_failures) == 1
    run = work.ci_failures[0]
    assert run["name"] == "CI"
    assert len(run["jobs"]) == 1
    assert run["jobs"][0]["failed_steps"] == ["pytest"]
    assert "assert 1 == 2" in run["jobs"][0]["log_tail"]


def test_persona_followup_pr_renders_all_sections(settings: Settings, tmp_path: Path) -> None:
    settings.reviewer_bots_raw = "coderabbitai,sourcery-ai"
    work = SimpleNamespace(
        pr=_pr(head_sha="abc123", base_ref="main"),
        conflict_key="abc123:base999",
        review_comments=[ReviewCommentInfo(20, "sourcery-ai[bot]", "Inline finding body", "src/a.py", 10, "t")],
        reviews=[PullRequestReviewInfo(30, "sourcery-ai[bot]", "Review summary body", "COMMENTED", "t")],
        comments=[CommentInfo(2, "carterlasalle", "Normal comment body", "t")],
        ci_failures=[
            {
                "id": 100,
                "name": "CI",
                "conclusion": "failure",
                "html_url": "run-url",
                "jobs": [
                    {
                        "name": "test",
                        "conclusion": "failure",
                        "html_url": "job-url",
                        "failed_steps": ["pytest"],
                        "log_tail": "FAILED test_foo",
                    }
                ],
            }
        ],
        ci_errors=[],
    )
    prompt = persona.followup_pr(
        repo=RepoInfo("octo/widget", "main", "c", False),
        pr=work.pr,
        workspace=_workspace(tmp_path),
        conflict=True,
        review_comments=work.review_comments,
        reviews=work.reviews,
        comments=work.comments,
        ci_failures=work.ci_failures,
        ci_errors=work.ci_errors,
    )
    assert "merge `origin/main`" in prompt
    assert "Inline finding body" in prompt
    assert "Review summary body" in prompt
    assert "Normal comment body" in prompt
    assert "FAILED test_foo" in prompt
    assert "NEVER call `gh_open_pr`" in prompt
    assert "gh_reply_review_comment" in prompt
    assert "gh_resolve_review_thread" in prompt
    assert "id 20" in prompt


def test_persona_followup_pr_keeps_end_of_long_ci_log_tail(settings: Settings, tmp_path: Path) -> None:
    settings.reviewer_bots_raw = ""
    log_tail = (
        '  File "engine.py", line 368, in _process_file\n' * 140
        + "ImportError: cannot import name 'get_parser' from 'tree_sitter_language_pack'\n"
    )
    work = SimpleNamespace(
        pr=_pr(head_sha="abc123", base_ref="main"),
        conflict_key=None,
        review_comments=[],
        reviews=[],
        comments=[],
        ci_failures=[
            {
                "id": 100,
                "name": "CI",
                "conclusion": "failure",
                "html_url": "run-url",
                "jobs": [
                    {
                        "name": "test",
                        "conclusion": "failure",
                        "html_url": "job-url",
                        "failed_steps": ["pytest"],
                        "log_tail": log_tail,
                    }
                ],
            }
        ],
        ci_errors=[],
    )
    prompt = persona.followup_pr(
        repo=RepoInfo("octo/widget", "main", "c", False),
        pr=work.pr,
        workspace=_workspace(tmp_path),
        conflict=False,
        review_comments=work.review_comments,
        reviews=work.reviews,
        comments=work.comments,
        ci_failures=work.ci_failures,
        ci_errors=work.ci_errors,
    )
    assert "ImportError: cannot import name 'get_parser'" in prompt
    assert "earlier characters omitted" in prompt


def test_worker_terminal_action_treats_pr_followup_like_comment() -> None:
    assert worker._terminal_action_reached(task_kind="handle_pr_followup", tools_called={"gh_post_comment"})
    assert worker._terminal_action_reached(task_kind="handle_pr_followup", tools_called={"gh_reply_review_comment"})
    assert worker._terminal_action_reached(task_kind="handle_pr_followup", tools_called={"gh_resolve_review_thread"})
    assert not worker._terminal_action_reached(task_kind="handle_pr_followup", tools_called={"gh_push_branch"})


@pytest.mark.asyncio
async def test_handle_pr_followup_runs_task_and_marks_items_handled(
    db: Database, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.reviewer_bots_raw = "coderabbitai,sourcery-ai"
    settings.pr_ci_debounce_seconds = 0
    gh = _FollowupGitHub(
        pr=_pr(mergeable=False, mergeable_state="dirty"),
        review_comments=[ReviewCommentInfo(20, "sourcery-ai[bot]", "Fix inline", "src/a.py", 10, "t")],
        runs=[WorkflowRunInfo(100, "CI", "pull_request", "completed", "failure", "b", "abc123", "u", 1, "t")],
        jobs={100: [WorkflowJobInfo(7, 100, "test", "completed", "failure", "j", ("pytest",))]},
        logs={7: "FAIL"},
    )
    db.record_event(
        delivery_id="d1",
        event_type="pr_watch",
        repo="octo/widget",
        issue_key="octo/widget#9",
        payload={"action": "followup"},
        state="running",
    )
    captured: list[dict[str, Any]] = []
    claims_seen: list[dict[tuple[str, str], str]] = []

    async def _stub_run_task(**kwargs: Any) -> None:
        captured.append(kwargs)
        claims_seen.append(db.claimed_pr_followup_items("octo/widget#9"))

    monkeypatch.setattr(tasks, "run_task", _stub_run_task)
    sandbox = FakeSandbox(natives_cache=None, ensure_workspace=lambda **kwargs: _workspace(tmp_path))
    await tasks.handle_pr_followup(
        settings=settings,
        db=db,
        github=gh,
        sandbox=sandbox,
        git_transport=LocalGitTransport(token=None),
        payload={"repository": {"full_name": "octo/widget"}, "pull_request": {"number": 9}},
        delivery_id="d2",
    )
    assert len(captured) == 1
    assert claims_seen and ("review_comment", "20") in claims_seen[0]
    call = captured[0]
    assert call["task_kind"] == "handle_pr_followup"
    assert call["pr_number"] == 9
    work = call["pr_followup"]
    assert work.conflict_key == "abc123:main"
    assert [c.id for c in work.review_comments] == [20]
    assert [r.id for r in work.workflow_runs] == [100]
    handled = db.pr_followup_handled_keys("octo/widget#9")
    assert ("conflict", "abc123:main") in handled
    assert ("review_comment", "20") in handled
    assert ("ci", work.ci_key or "") in handled
    assert db.claimed_pr_followup_items("octo/widget#9") == {}

    # A second pass over the same PR has nothing pending and skips without a model turn.
    db.record_event(
        delivery_id="d3",
        event_type="pr_watch",
        repo="octo/widget",
        issue_key="octo/widget#9",
        payload={"action": "followup"},
        state="running",
    )
    await tasks.handle_pr_followup(
        settings=settings,
        db=db,
        github=gh,
        sandbox=sandbox,
        git_transport=LocalGitTransport(token=None),
        payload={"repository": {"full_name": "octo/widget"}, "pull_request": {"number": 9}},
        delivery_id="d3",
    )
    assert len(captured) == 1
    latest = db.get_event("d3")
    assert latest is not None and latest.state == "skipped"


@pytest.mark.asyncio
async def test_handle_pr_followup_does_not_mark_handled_when_run_failed(
    db: Database, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.reviewer_bots_raw = "coderabbitai,sourcery-ai"
    gh = _FollowupGitHub(
        pr=_pr(),
        comments=[CommentInfo(2, "carterlasalle", "please fix", "t")],
    )

    async def _failing_run_task(**_kwargs: Any) -> None:
        db.mark_event("d2", "failed", error="incomplete: no terminal action")

    monkeypatch.setattr(tasks, "run_task", _failing_run_task)
    db.record_event(
        delivery_id="d2",
        event_type="pr_watch",
        repo="octo/widget",
        issue_key="octo/widget#9",
        payload={"action": "followup"},
        state="running",
    )
    sandbox = FakeSandbox(natives_cache=None, ensure_workspace=lambda **kwargs: _workspace(tmp_path))
    await tasks.handle_pr_followup(
        settings=settings,
        db=db,
        github=gh,
        sandbox=sandbox,
        git_transport=LocalGitTransport(token=None),
        payload={"repository": {"full_name": "octo/widget"}, "pull_request": {"number": 9}},
        delivery_id="d2",
    )
    assert db.pr_followup_handled_keys("octo/widget#9") == set()
    assert db.claimed_pr_followup_items("octo/widget#9") == {}


@pytest.mark.asyncio
async def test_pr_watch_once_queues_idempotent_followup_event(db: Database, settings: Settings, tmp_path: Path) -> None:
    settings.reviewer_bots_raw = "coderabbitai,sourcery-ai"
    db.upsert_issue(
        key="octo/widget#42",
        repo="octo/widget",
        number=42,
        state="opened",
        branch="carter-omp/abc12345/fix-it",
        pr_number=9,
    )
    gh = _FollowupGitHub(
        pr=_pr(),
        review_comments=[ReviewCommentInfo(20, "sourcery-ai[bot]", "Fix this", "src/a.py", 10, "t")],
    )
    sandbox = FakeSandbox(
        natives_cache=None,
        reclaim_workspace_caches=lambda **kwargs: False,
        reclaim_all_caches=lambda: 0,
    )
    pool = WorkerPool(
        settings=settings,
        db=db,
        github=gh,
        sandbox=sandbox,
        git_transport=LocalGitTransport(token=None),
        slot_pool=SlotPool(),
    )
    assert await pool._watch_open_prs_once() == 1  # noqa: SLF001
    assert await pool._watch_open_prs_once() == 0  # noqa: SLF001
    events = db.list_events(limit=5)
    assert len(events) == 1
    event = events[0]
    assert event.event_type == "pr_watch"
    assert event.issue_key == "octo/widget#42"
    assert event.payload["_carter_omp_task"] == "handle_pr_followup"
    assert event.payload["pull_request"]["number"] == 9
    assert "_carter_omp_trigger" in event.payload
    assert event.payload["_carter_omp_trigger"]["actor_login"] == settings.bot_login

    # New comment after old one handled produces a fresh event (once the prior
    # queued event is no longer active).
    db.mark_event(event.delivery_id, "done")
    db.mark_pr_followup_items_handled("octo/widget#42", [("review_comment", "20")])
    gh.review_comments.append(ReviewCommentInfo(21, "sourcery-ai[bot]", "Another", "src/b.py", 3, "t"))
    assert await pool._watch_open_prs_once() == 1  # noqa: SLF001
    assert len(db.list_events(limit=5)) == 2


@pytest.mark.asyncio
async def test_feedback_batches_humans_filters_bots_and_tracks_edits(db: Database, settings: Settings) -> None:
    settings.reviewer_bots_raw = "coderabbitai,sourcery-ai"
    settings.pr_feedback_batch_seconds = 120
    now = datetime(2026, 1, 10, tzinfo=UTC)
    gh = _FollowupGitHub(
        pr=_pr(),
        comments=[
            CommentInfo(1, "sourcery-ai[bot]", "bot summary on issue thread", "t0", "t0"),
            CommentInfo(2, "carterlasalle", "human edited", "t0", "t1"),
        ],
        reviews=[
            PullRequestReviewInfo(30, "sourcery-ai[bot]", "summary", "COMMENTED", "t0"),
            PullRequestReviewInfo(31, "carterlasalle", "", "CHANGES_REQUESTED", "t0", "abc123"),
            PullRequestReviewInfo(32, "carterlasalle", "approved with a note", "APPROVED", "t0", "abc123"),
        ],
        review_comments=[
            ReviewCommentInfo(20, "sourcery-ai[bot]", "inline finding", "a.py", 1, "t0", "t0"),
        ],
    )
    work = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=now,
    )
    assert work is not None
    assert work.feedback_batched
    assert work.review_comments == [] and work.reviews == [] and work.comments == []

    later = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=now + timedelta(seconds=121),
    )
    assert later is not None
    # Bot issue comments and bot review summaries are skipped; bot inline
    # review comments are real feedback. The edited human comment gets a
    # revision key while empty CHANGES_REQUESTED still counts.
    assert [c.id for c in later.comments] == [2]
    assert later.comments[0] and later.comments[0].updated_at == "t1"
    assert ("comment", "2") not in later.item_keys()
    assert any(kind == "comment" and value.startswith("2@") for kind, value in later.item_keys())
    assert [r.id for r in later.reviews] == [31, 32]
    assert [c.id for c in later.review_comments] == [20]


@pytest.mark.asyncio
async def test_resolved_review_thread_comments_only_requeue_when_edited(db: Database, settings: Settings) -> None:
    settings.reviewer_bots_raw = "sourcery-ai"
    thread = ReviewThreadInfo(
        "T1",
        True,
        False,
        "a.py",
        5,
        (
            ReviewThreadCommentInfo(20, "sourcery-ai[bot]", "old", "a.py", 5, "t0", "t0"),
            ReviewThreadCommentInfo(21, "sourcery-ai[bot]", "edited", "a.py", 6, "t0", "t1"),
        ),
    )
    gh = _FollowupGitHub(
        pr=_pr(),
        review_comments=[
            ReviewCommentInfo(20, "sourcery-ai[bot]", "old", "a.py", 5, "t0", "t0"),
            ReviewCommentInfo(21, "sourcery-ai[bot]", "edited", "a.py", 6, "t0", "t1"),
        ],
        threads=[thread],
    )
    work = await collect_pr_followup_work(
        github=gh, db=db, settings=settings, repo="octo/widget", pr_number=9, issue_key_value="octo/widget#42"
    )
    assert work is not None
    assert [c.id for c in work.review_comments] == [21]


@pytest.mark.asyncio
async def test_collect_pr_followup_work_skips_failed_ci_when_ci_fix_disabled(db: Database, settings: Settings) -> None:
    settings.pr_ci_debounce_seconds = 0
    settings.disabled_features_raw = "octo/widget:ci_fix"
    gh = _FollowupGitHub(
        pr=_pr(),
        check_runs=[
            CheckRunInfo(1, "Ruff C901 complexity (advisory)", "completed", "failure", "u"),
        ],
    )
    work = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=datetime(2026, 1, 10, tzinfo=UTC),
    )
    assert work is not None
    assert work.ci_key is None
    assert work.failed_checks == []
    assert work.workflow_runs == []
    assert not work.has_work

    # Workflow-run fallback is suppressed by the same switch.
    gh.check_runs = []
    gh.runs = [WorkflowRunInfo(100, "CI", "pull_request", "completed", "failure", "b", "abc123", "u", 1, "t")]
    fallback = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#43",
        now=datetime(2026, 1, 10, tzinfo=UTC),
    )
    assert fallback is not None
    assert fallback.ci_key is None
    assert fallback.failed_checks == []
    assert fallback.workflow_runs == []
    assert not fallback.has_work


@pytest.mark.asyncio
async def test_ci_signature_debounces_and_changes_with_head(db: Database, settings: Settings) -> None:
    settings.pr_ci_debounce_seconds = 60
    t0 = datetime(2026, 1, 10, tzinfo=UTC)
    gh = _FollowupGitHub(
        pr=_pr(),
        check_runs=[CheckRunInfo(1, "test", "completed", "failure", "u")],
    )
    first = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0,
    )
    assert first is not None and first.ci_key is None
    ready = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(seconds=61),
    )
    assert ready is not None and ready.ci_key and ready.ci_signature
    sig1 = ready.ci_signature
    db.mark_pr_followup_items_handled("octo/widget#42", [("ci", ready.ci_key or "")])
    same = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(seconds=122),
    )
    assert same is not None and same.ci_key is None

    gh.pr = _pr(head_sha="def456")
    gh.check_runs = [CheckRunInfo(2, "test", "completed", "failure", "u")]
    new_head = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(seconds=183),
    )
    assert new_head is not None and new_head.ci_key is None  # new debounce timer
    new_ready = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(seconds=244),
    )
    assert new_ready is not None and new_ready.ci_key and new_ready.ci_signature != sig1


@pytest.mark.asyncio
async def test_conflict_and_behind_dispatch_once_per_head(db: Database, settings: Settings) -> None:
    gh = _FollowupGitHub(pr=_pr(mergeable=False, mergeable_state="dirty"))
    work = await collect_pr_followup_work(
        github=gh, db=db, settings=settings, repo="octo/widget", pr_number=9, issue_key_value="octo/widget#42"
    )
    assert work is not None and work.conflict_key and not work.behind_key
    db.mark_pr_followup_items_handled("octo/widget#42", [("conflict", work.conflict_key or "")])
    again = await collect_pr_followup_work(
        github=gh, db=db, settings=settings, repo="octo/widget", pr_number=9, issue_key_value="octo/widget#42"
    )
    assert again is not None and again.conflict_key is None
    gh.pr = _pr(mergeable=True, mergeable_state="behind")
    behind = await collect_pr_followup_work(
        github=gh, db=db, settings=settings, repo="octo/widget", pr_number=9, issue_key_value="octo/widget#42"
    )
    assert behind is not None and behind.behind_key == "abc123:main"
    db.mark_pr_followup_items_handled("octo/widget#42", [("behind", behind.behind_key or "")])
    done = await collect_pr_followup_work(
        github=gh, db=db, settings=settings, repo="octo/widget", pr_number=9, issue_key_value="octo/widget#42"
    )
    assert done is not None and done.behind_key is None


@pytest.mark.asyncio
async def test_missing_required_check_waits_grace_and_dispatches_once(db: Database, settings: Settings) -> None:
    settings.pr_missing_check_seconds = 300
    t0 = datetime(2026, 1, 10, tzinfo=UTC)
    gh = _FollowupGitHub(
        pr=_pr(),
        required_checks=("lint", "test"),
        check_runs=[CheckRunInfo(1, "test", "completed", "success", "u")],
    )
    first = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0,
    )
    assert first is not None and first.missing_key is None
    ready = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(seconds=301),
    )
    assert ready is not None and ready.missing_key == "abc123:lint"
    assert ready.missing_checks == ["lint"]
    db.mark_pr_followup_items_handled("octo/widget#42", [("missing_check", ready.missing_key or "")])
    again = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(seconds=602),
    )
    assert again is not None and again.missing_key is None


@pytest.mark.asyncio
async def test_open_thread_reminder_backoff_doubles_and_caps(db: Database, settings: Settings) -> None:
    settings.pr_open_thread_nudge_seconds = 12 * 3600
    settings.pr_open_thread_nudge_cap_seconds = 7 * 24 * 3600
    t0 = datetime(2026, 1, 10, 12, tzinfo=UTC)
    created = (t0 - timedelta(hours=13)).isoformat()
    thread = ReviewThreadInfo(
        "T1",
        False,
        False,
        "a.py",
        1,
        (ReviewThreadCommentInfo(9, "rev", "please fix", "a.py", 1, created, created),),
    )
    gh = _FollowupGitHub(pr=_pr(), threads=[thread])
    work = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0,
    )
    assert work is not None and len(work.open_threads) == 1
    assert work.open_threads[0].item_key == "T1:0"
    db.mark_pr_followup_items_handled("octo/widget#42", [("thread_nudge", "T1:0")])
    await record_thread_nudges(db, work, now=t0)

    too_soon = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(hours=12),
    )
    assert too_soon is not None and too_soon.open_threads == []
    second = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(hours=25),
    )
    assert second is not None and [n.item_key for n in second.open_threads] == ["T1:1"]


@pytest.mark.asyncio
async def test_merge_ready_requires_approval_at_head_green_checks_and_no_threads(
    db: Database, settings: Settings
) -> None:
    settings.reviewer_bots_raw = "coderabbitai"
    gh = _FollowupGitHub(
        pr=_pr(mergeable=True, mergeable_state="clean"),
        required_checks=("test",),
        check_runs=[CheckRunInfo(1, "test", "completed", "success", "u")],
        reviews=[PullRequestReviewInfo(31, "alice", "approved", "APPROVED", "t", "abc123")],
    )
    work = await collect_pr_followup_work(
        github=gh, db=db, settings=settings, repo="octo/widget", pr_number=9, issue_key_value="octo/widget#42"
    )
    assert work is not None and work.merge_ready_key == "abc123:main"
    assert work.merge_approvals == ["alice"]

    # Approval on an older commit does not count.
    gh.reviews = [PullRequestReviewInfo(31, "alice", "approved", "APPROVED", "t", "oldsha")]
    old = await collect_pr_followup_work(
        github=gh, db=db, settings=settings, repo="octo/widget", pr_number=9, issue_key_value="octo/widget#43"
    )
    assert old is not None and old.merge_ready_key is None

    # An unresolved recent thread blocks merge-ready without being nudged yet.
    gh.reviews = [PullRequestReviewInfo(31, "alice", "approved", "APPROVED", "t", "abc123")]
    now = datetime(2026, 1, 10, tzinfo=UTC)
    recent = (now - timedelta(minutes=30)).isoformat()
    gh.threads = [
        ReviewThreadInfo(
            "T1",
            False,
            False,
            "a.py",
            1,
            (ReviewThreadCommentInfo(9, "rev", "fix", "a.py", 1, recent, recent),),
        )
    ]
    blocked = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#44",
        now=now,
    )
    assert blocked is not None
    assert blocked.open_threads == [] and blocked.merge_ready_key is None


@pytest.mark.asyncio
async def test_merge_queue_enter_remove_and_reapproval_guard(db: Database, settings: Settings) -> None:
    t0 = datetime(2026, 1, 10, 12, tzinfo=UTC)
    gh = _FollowupGitHub(
        pr=_pr(mergeable=True, mergeable_state="clean"),
        check_runs=[CheckRunInfo(1, "test", "completed", "success", "u")],
        reviews=[PullRequestReviewInfo(31, "alice", "ok", "APPROVED", "2026-01-10T11:00:00Z", "abc123")],
        queue_entry=MergeQueueEntryInfo("QUEUED", 2),
    )
    entered = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0,
    )
    assert entered is not None and entered.queue_entered_key == "abc123:main"
    assert entered.merge_ready_key is None
    db.mark_pr_followup_items_handled("octo/widget#42", [("queue_entered", "abc123:main")])

    gh.queue_entry = None
    removed = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(minutes=5),
    )
    assert removed is not None and removed.queue_removed_key
    assert removed.merge_ready_key is None
    db.mark_pr_followup_items_handled("octo/widget#42", [("queue_removed", removed.queue_removed_key or "")])

    still_blocked = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(minutes=10),
    )
    assert still_blocked is not None and still_blocked.merge_ready_key is None

    # A fresh human approval after the removal re-enables merge-ready.
    gh.reviews = [PullRequestReviewInfo(32, "alice", "ok", "APPROVED", "2026-01-10T13:00:00Z", "abc123")]
    reapproved = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        now=t0 + timedelta(hours=2),
    )
    assert reapproved is not None and reapproved.merge_ready_key == "abc123:main"


@pytest.mark.asyncio
async def test_watcher_resnapshots_merge_ready_before_dispatch(
    db: Database, settings: Settings, tmp_path: Path
) -> None:
    db.upsert_issue(
        key="octo/widget#42",
        repo="octo/widget",
        number=42,
        state="opened",
        branch="carter-omp/abc12345/fix-it",
        pr_number=9,
    )

    class _FlipThreads(_FollowupGitHub):
        calls = 0

        async def get_review_threads(self, repo: str, pr_number: int) -> list[ReviewThreadInfo]:
            del repo, pr_number
            self.calls += 1
            if self.calls == 1:
                return []
            now = datetime.now(UTC).isoformat()
            return [
                ReviewThreadInfo(
                    "T1",
                    False,
                    False,
                    "a.py",
                    1,
                    (ReviewThreadCommentInfo(9, "rev", "fix", "a.py", 1, now, now),),
                )
            ]

    gh = _FlipThreads(
        pr=_pr(mergeable=True, mergeable_state="clean"),
        check_runs=[CheckRunInfo(1, "test", "completed", "success", "u")],
        reviews=[PullRequestReviewInfo(31, "alice", "ok", "APPROVED", "t", "abc123")],
    )
    sandbox = FakeSandbox(
        natives_cache=None, reclaim_workspace_caches=lambda **kwargs: False, reclaim_all_caches=lambda: 0
    )
    pool = WorkerPool(
        settings=settings,
        db=db,
        github=gh,
        sandbox=sandbox,
        git_transport=LocalGitTransport(token=None),
        slot_pool=SlotPool(),
    )
    assert await pool._watch_open_prs_once() == 0  # noqa: SLF001
    assert gh.calls == 2


@pytest.mark.asyncio
async def test_collect_honors_dispatch_claims_per_delivery(db: Database, settings: Settings) -> None:
    settings.reviewer_bots_raw = "sourcery-ai"
    gh = _FollowupGitHub(
        pr=_pr(),
        review_comments=[ReviewCommentInfo(20, "sourcery-ai[bot]", "Fix this", "src/a.py", 10, "t")],
    )
    db.claim_pr_followup_items("octo/widget#42", [("review_comment", "20")], "delivery-old")
    watcher = await collect_pr_followup_work(
        github=gh, db=db, settings=settings, repo="octo/widget", pr_number=9, issue_key_value="octo/widget#42"
    )
    assert watcher is not None and watcher.review_comments == []
    owner = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        delivery_id="delivery-old",
    )
    assert owner is not None and [c.id for c in owner.review_comments] == [20]
    other = await collect_pr_followup_work(
        github=gh,
        db=db,
        settings=settings,
        repo="octo/widget",
        pr_number=9,
        issue_key_value="octo/widget#42",
        delivery_id="delivery-new",
    )
    assert other is not None and other.review_comments == []


@pytest.mark.asyncio
async def test_handle_pr_followup_finalizes_completed_crash_recovery_without_rerun(
    db: Database, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.reviewer_bots_raw = "sourcery-ai"
    db.upsert_issue(
        key="octo/widget#9",
        repo="octo/widget",
        number=9,
        state="opened",
        branch="carter-omp/abc12345/fix-it",
        pr_number=9,
    )
    gh = _FollowupGitHub(
        pr=_pr(),
        review_comments=[ReviewCommentInfo(20, "sourcery-ai[bot]", "Fix", "src/a.py", 10, "t")],
    )
    db.record_event(
        delivery_id="d-recover-done",
        event_type="pr_watch",
        repo="octo/widget",
        issue_key="octo/widget#9",
        payload={"action": "followup"},
        state="queued",
    )
    claimed_event = db.claim_next_event()
    assert claimed_event is not None and claimed_event.delivery_id == "d-recover-done"
    db.claim_pr_followup_items("octo/widget#9", [("review_comment", "20")], "d-recover-done")
    db.log_tool_call(issue_key="octo/widget#9", tool="gh_post_comment", args={"body": "done"}, result={"id": 1})

    called: list[Any] = []

    async def _must_not_run(**kwargs: Any) -> None:
        called.append(kwargs)

    monkeypatch.setattr(tasks, "run_task", _must_not_run)
    sandbox = FakeSandbox(natives_cache=None, ensure_workspace=lambda **kwargs: _workspace(tmp_path))
    await tasks.handle_pr_followup(
        settings=settings,
        db=db,
        github=gh,
        sandbox=sandbox,
        git_transport=LocalGitTransport(token=None),
        payload={"repository": {"full_name": "octo/widget"}, "pull_request": {"number": 9}},
        delivery_id="d-recover-done",
    )
    assert called == []
    assert ("review_comment", "20") in db.pr_followup_handled_keys("octo/widget#9")
    assert db.claimed_pr_followup_items("octo/widget#9") == {}
    event_row = db.get_event("d-recover-done")
    assert event_row is not None and event_row.state == "skipped"


@pytest.mark.asyncio
async def test_handle_pr_followup_resumes_claimed_mid_turn_crash(
    db: Database, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.reviewer_bots_raw = "sourcery-ai"
    db.upsert_issue(
        key="octo/widget#9",
        repo="octo/widget",
        number=9,
        state="opened",
        branch="carter-omp/abc12345/fix-it",
        pr_number=9,
    )
    gh = _FollowupGitHub(
        pr=_pr(),
        review_comments=[ReviewCommentInfo(20, "sourcery-ai[bot]", "Fix", "src/a.py", 10, "t")],
    )
    db.record_event(
        delivery_id="d-recover-mid",
        event_type="pr_watch",
        repo="octo/widget",
        issue_key="octo/widget#9",
        payload={"action": "followup"},
        state="queued",
    )
    assert db.claim_next_event() is not None
    db.claim_pr_followup_items("octo/widget#9", [("review_comment", "20")], "d-recover-mid")
    captured: list[dict[str, Any]] = []

    async def _stub_run_task(**kwargs: Any) -> None:
        captured.append(kwargs)

    monkeypatch.setattr(tasks, "run_task", _stub_run_task)
    sandbox = FakeSandbox(natives_cache=None, ensure_workspace=lambda **kwargs: _workspace(tmp_path))
    await tasks.handle_pr_followup(
        settings=settings,
        db=db,
        github=gh,
        sandbox=sandbox,
        git_transport=LocalGitTransport(token=None),
        payload={"repository": {"full_name": "octo/widget"}, "pull_request": {"number": 9}},
        delivery_id="d-recover-mid",
    )
    assert len(captured) == 1
    assert captured[0]["pr_followup_resumed"] is True
    assert [c.id for c in captured[0]["pr_followup"].review_comments] == [20]
    assert db.claimed_pr_followup_items("octo/widget#9") == {}
    assert ("review_comment", "20") in db.pr_followup_handled_keys("octo/widget#9")


def test_redact_secrets_patterns_and_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from carter_omp.redaction import redact_secrets

    monkeypatch.setenv("CARTER_OMP_TEST_SECRET_TOKEN", "super-secret-value-12345")
    text = (
        "token ghp_" + "a" * 30 + " and bearer " + "b" * 24 + " and super-secret-value-12345 "
        "and https://user:pass@example.com/path"
    )
    cleaned = redact_secrets(text)
    assert "ghp_" not in cleaned
    assert "super-secret-value-12345" not in cleaned
    assert "bearer " + "b" * 24 not in cleaned
    assert "user:pass@" not in cleaned
    assert "[REDACTED]" in cleaned
