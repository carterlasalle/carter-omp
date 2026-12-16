"""Structural protocol shared by `GitHubClient` and `GitHubProxyClient`.

Callers (worker, host tools, tasks, server, CLI) reference `GitHubBackend`
so they accept either the direct PAT-bearing REST client or the HMAC-RPC
proxy client without changing signatures. Both impls return the same typed
dataclasses (`IssueInfo`, `RepoInfo`, …) defined in `github_client`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from carter_omp.github_client import (
    CheckRunInfo,
    CommentInfo,
    IssueIndexEntry,
    IssueInfo,
    IssueSummary,
    MergeQueueEntryInfo,
    MergeResultInfo,
    PullRequestFileInfo,
    PullRequestInfo,
    PullRequestReviewInfo,
    ReactionInfo,
    ReleaseInfo,
    RepoInfo,
    ReviewCommentInfo,
    ReviewThreadInfo,
    WorkflowJobInfo,
    WorkflowRunInfo,
)


# trace:v1 id=impl.backend-reactions work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
class GitHubBackend(Protocol):
    """Methods every caller in carter-omp uses against GitHub."""

    # ---- reads ----
    async def get_repo(self, repo: str) -> RepoInfo: ...

    async def list_workflow_runs(self, repo: str, *, head_sha: str) -> list[WorkflowRunInfo]: ...
    async def list_workflow_jobs(self, repo: str, run_id: int) -> list[WorkflowJobInfo]: ...
    async def get_job_log_tail(self, repo: str, job_id: int, *, tail_lines: int = 200) -> str: ...
    async def get_tag_sha(self, repo: str, tag: str) -> str | None: ...
    async def get_release_by_tag(self, repo: str, tag: str) -> ReleaseInfo | None: ...

    async def get_issue(self, repo: str, number: int) -> IssueInfo: ...

    async def list_closing_pull_requests(self, repo: str, number: int) -> tuple[int, ...]: ...

    async def get_pull_request(self, repo: str, number: int) -> PullRequestInfo: ...
    # trace:exempt reason=internal-detail
    async def list_check_runs(self, repo: str, ref: str) -> list[CheckRunInfo]: ...
    # trace:exempt reason=internal-detail
    async def get_required_checks(self, repo: str, branch: str) -> tuple[str, ...]: ...
    # trace:exempt reason=internal-detail
    async def get_review_threads(self, repo: str, pr_number: int) -> list[ReviewThreadInfo]: ...
    # trace:exempt reason=internal-detail
    async def get_merge_queue_entry(self, repo: str, pr_number: int) -> MergeQueueEntryInfo | None: ...
    # trace:exempt reason=protocol-shape
    async def is_merge_queue_enabled(self, repo: str, pr_number: int) -> bool: ...

    async def list_pr_files(self, repo: str, pr_number: int) -> list[PullRequestFileInfo]: ...

    async def list_issues(
        self,
        repo: str,
        *,
        state: str = "open",
        limit: int = 30,
    ) -> list[IssueSummary]: ...

    async def search_issues(self, repo: str, query: str, *, limit: int = 10) -> list[IssueSummary]: ...

    # ---- self-report ----
    # trace:v1 id=impl.src-carter-omp-github-backend.git-hub-backend work=WORK-CO-Q8Z1HJJJ implements=PLAN-CO-YFKQADAY satisfies=REQ-CO-9N23MPRP
    async def self_report(
        self,
        *,
        repo: str,
        title: str,
        body: str,
        severity: str,
        provenance: str = "",
        issue_number: int | None = None,
    ) -> Mapping[str, Any]: ...
    # Returns the proxy's {created, number, url} mapping on a run, or an
    # IssueSummary from the direct client — hence `Any`.
    # trace:exempt reason=protocol-shape
    async def create_issue(self, *, repo: str, title: str, body: str, labels: list[str] | None = None) -> Any: ...

    async def list_issue_index_entries(
        self,
        repo: str,
        *,
        since: str | None = None,
        page: int = 1,
        per_page: int = 100,
    ) -> list[IssueIndexEntry]: ...

    async def list_comments(self, repo: str, number: int) -> list[CommentInfo]: ...

    async def list_review_comments(self, repo: str, pr_number: int) -> list[ReviewCommentInfo]: ...

    async def list_pr_reviews(self, repo: str, pr_number: int) -> list[PullRequestReviewInfo]: ...

    async def get_authenticated_login(self) -> str: ...

    # ---- writes ----
    async def post_comment(self, repo: str, number: int, body: str) -> CommentInfo: ...

    # trace:exempt reason=internal-detail
    async def reply_review_comment(
        self, repo: str, pr_number: int, comment_id: int, body: str
    ) -> ReviewCommentInfo: ...

    # trace:exempt reason=internal-detail
    async def resolve_review_thread(self, repo: str, pr_number: int, thread_id: str) -> bool: ...

    async def open_pull_request(
        self,
        *,
        repo: str,
        head: str,
        base: str,
        title: str,
        body: str,
        draft: bool = False,
        maintainer_can_modify: bool = True,
    ) -> PullRequestInfo: ...

    # trace:exempt reason=internal-detail
    async def merge_pull_request(
        self, repo: str, number: int, *, head_sha: str, merge_method: str | None = None
    ) -> MergeResultInfo: ...

    async def request_reviewers(
        self,
        *,
        repo: str,
        pr_number: int,
        reviewers: list[str] | None = None,
        team_reviewers: list[str] | None = None,
    ) -> None: ...

    async def add_issue_labels(self, repo: str, number: int, labels: list[str]) -> tuple[str, ...]: ...
    async def remove_issue_label(self, repo: str, number: int, label: str) -> None: ...

    async def submit_pr_review(
        self,
        *,
        repo: str,
        pr_number: int,
        body: str,
        event: str,
        comments: list[Mapping[str, Any]],
        commit_id: str | None = None,
    ) -> PullRequestReviewInfo: ...

    async def add_assignees(self, repo: str, number: int, assignees: list[str]) -> None: ...

    async def list_comment_reactions(self, repo: str, comment_id: int) -> tuple[ReactionInfo, ...]: ...
    # trace:v1 id=impl.backend-add-reaction work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    async def add_comment_reaction(self, repo: str, comment_id: int, content: str) -> None: ...
    # trace:v1 id=impl.backend-add-issue-reaction work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    async def add_issue_reaction(self, repo: str, number: int, content: str) -> None: ...

    async def close_issue(self, repo: str, number: int, *, reason: str = "completed") -> None: ...


__all__ = ["GitHubBackend"]
