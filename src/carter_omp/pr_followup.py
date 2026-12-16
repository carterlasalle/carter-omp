"""Collect unhandled review, CI, conflict, and conversation items on bot PRs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from carter_omp.config import Settings
from carter_omp.db import Database
from carter_omp.github_backend import GitHubBackend
from carter_omp.github_client import (
    CommentInfo,
    GitHubError,
    PullRequestInfo,
    PullRequestReviewInfo,
    ReviewCommentInfo,
    WorkflowRunInfo,
)

log = logging.getLogger(__name__)

FAILED_WORKFLOW_CONCLUSIONS: frozenset[str] = frozenset({"failure", "timed_out", "startup_failure", "action_required"})

# Reviewer bots post informational notices alongside (or instead of) findings.
# These carry no fixable request and would otherwise wake a run on every sweep.
_BENIGN_REVIEWER_BOT_MARKERS: tuple[str, ...] = (
    "skip review by coderabbit.ai",
    "review skipped\n\nbot user detected",
    "to trigger a single review, invoke the `@coderabbitai review` command",
    "start review_guide",
    "start linked_issues",
    "sourcery didn't review this pull request",
    "no review was performed",
)


# trace:v1 id=impl.pr-followup-login work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def normalize_login(login: str | None) -> str:
    """Normalize a GitHub login for set membership (`@`, case, `[bot]`)."""
    if not isinstance(login, str):
        return ""
    cleaned = login.strip().removeprefix("@").lower()
    if cleaned.endswith("[bot]"):
        cleaned = cleaned[:-5]
    return cleaned


# trace:v1 id=impl.pr-followup-bot-account work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def is_bot_account(login: str | None, bot_login: str) -> bool:
    return bool(normalize_login(login)) and normalize_login(login) == normalize_login(bot_login)


# trace:v1 id=impl.pr-followup-allowed-author work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def allowed_external_author(author: str | None, *, settings: Settings, repo: str) -> bool:
    """Whether a comment/review on a bot-owned PR is an authorized reviewer.

    Strict mode still keeps drive-by comments from spending model budget.
    Accepted authors: configured reviewer bots, operator/maintainer logins,
    and the repository owner.
    """
    norm = normalize_login(author)
    if not norm or norm == normalize_login(settings.bot_login):
        return False
    if norm in {normalize_login(item) for item in settings.reviewer_bots}:
        return True
    if norm in {normalize_login(item) for item in settings.authorized_logins}:
        return True
    if norm in {normalize_login(item) for item in settings.maintainer_logins}:
        return True
    owner = repo.split("/", 1)[0]
    return norm == normalize_login(owner)


# trace:v1 id=impl.pr-followup-benign-reviewer-comment work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def is_benign_reviewer_comment(author: str | None, body: str, *, settings: Settings) -> bool:
    """True for reviewer-bot boilerplate that contains no actionable finding."""
    norm = normalize_login(author)
    reviewer_bots = {normalize_login(item) for item in settings.reviewer_bots}
    if norm not in reviewer_bots:
        return False
    lowered = body.lower()
    return any(marker in lowered for marker in _BENIGN_REVIEWER_BOT_MARKERS)


# trace:v1 id=impl.pr-followup-work work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
@dataclass(slots=True)
class PrFollowupWork:
    """Unhandled items that need one bot follow-up turn on an own PR."""

    repo: str
    issue_key: str
    pr: PullRequestInfo
    conflict_key: str | None = None
    review_comments: list[ReviewCommentInfo] = field(default_factory=list)
    reviews: list[PullRequestReviewInfo] = field(default_factory=list)
    comments: list[CommentInfo] = field(default_factory=list)
    workflow_runs: list[WorkflowRunInfo] = field(default_factory=list)
    ci_failures: list[dict[str, Any]] = field(default_factory=list)
    ci_errors: list[str] = field(default_factory=list)

    # trace:v1 id=impl.pr-followup-has-work work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    @property
    def has_work(self) -> bool:
        return bool(self.conflict_key or self.review_comments or self.reviews or self.comments or self.workflow_runs)

    # trace:v1 id=impl.pr-followup-item-keys work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def item_keys(self) -> list[tuple[str, str]]:
        items: list[tuple[str, str]] = []
        if self.conflict_key:
            items.append(("conflict", self.conflict_key))
        items.extend(("review_comment", str(c.id)) for c in self.review_comments)
        items.extend(("review", str(r.id)) for r in self.reviews)
        items.extend(("comment", str(c.id)) for c in self.comments)
        items.extend(("workflow_run", str(r.id)) for r in self.workflow_runs)
        return sorted(set(items))

    # trace:v1 id=impl.pr-followup-fingerprint work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def fingerprint(self) -> str:
        """Stable short digest of the pending items (for idempotent watch events)."""
        keys = self.item_keys()
        if not keys:
            return ""
        encoded = json.dumps(keys, separators=(",", ":")).encode("utf-8")
        return hashlib.sha1(encoded).hexdigest()[:16]


# trace:v1 id=impl.pr-followup-latest-failing-runs work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def _latest_failing_workflow_runs(runs: list[WorkflowRunInfo]) -> list[WorkflowRunInfo]:
    """Keep the newest completed run per `(workflow, event)` when it failed.

    A rerun of the same workflow on the same SHA supersedes the old failed
    attempt; without this every successful rerun would still look red because
    the old failure stays in the run list.
    """
    latest: dict[tuple[str, str], WorkflowRunInfo] = {}
    for run in runs:
        key = (run.name, run.event)
        prev = latest.get(key)
        if prev is None or (run.created_at, run.id) > (prev.created_at, prev.id):
            latest[key] = run
    failed = [run for run in latest.values() if (run.conclusion or "") in FAILED_WORKFLOW_CONCLUSIONS]
    return sorted(failed, key=lambda run: run.id)


# trace:v1 id=impl.pr-followup-collect work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
async def collect_pr_followup_work(
    *,
    github: GitHubBackend,
    db: Database,
    settings: Settings,
    repo: str,
    pr_number: int,
    issue_key_value: str,
) -> PrFollowupWork | None:
    """Return the unhandled follow-up items on a bot-authored open PR.

    `None` means the PR is closed, not ours, or unreachable metadata (the
    caller skips). Empty `PrFollowupWork.has_work` means nothing actionable.
    """
    pr = await github.get_pull_request(repo, pr_number)
    if pr.state.lower() != "open" or not is_bot_account(pr.author, settings.bot_login):
        return None
    handled = await asyncio.to_thread(db.pr_followup_handled_keys, issue_key_value)

    comments_task = github.list_comments(repo, pr_number)
    review_comments_task = github.list_review_comments(repo, pr_number)
    reviews_task = github.list_pr_reviews(repo, pr_number)
    comments, review_comments, reviews = await asyncio.gather(comments_task, review_comments_task, reviews_task)

    work = PrFollowupWork(repo=repo, issue_key=issue_key_value, pr=pr)

    if pr.mergeable is False or pr.mergeable_state.lower() in {"dirty", "conflicting"}:
        conflict_key = f"{pr.head_sha}:{pr.base_sha or pr.base_ref}"
        if ("conflict", conflict_key) not in handled:
            work.conflict_key = conflict_key

    for review_comment in review_comments:
        if not allowed_external_author(review_comment.author, settings=settings, repo=repo):
            continue
        if ("review_comment", str(review_comment.id)) in handled:
            continue
        work.review_comments.append(review_comment)

    for review in reviews:
        if not allowed_external_author(review.author, settings=settings, repo=repo):
            continue
        if review.state.upper() == "APPROVED" or not review.body.strip():
            continue
        if is_benign_reviewer_comment(review.author, review.body, settings=settings):
            continue
        if ("review", str(review.id)) in handled:
            continue
        work.reviews.append(review)

    for issue_comment in comments:
        if not allowed_external_author(issue_comment.author, settings=settings, repo=repo):
            continue
        if is_benign_reviewer_comment(issue_comment.author, issue_comment.body, settings=settings):
            continue
        if ("comment", str(issue_comment.id)) in handled:
            continue
        work.comments.append(issue_comment)

    if pr.head_sha:
        runs = await github.list_workflow_runs(repo, head_sha=pr.head_sha)
        for run in _latest_failing_workflow_runs(runs):
            if ("workflow_run", str(run.id)) in handled:
                continue
            work.workflow_runs.append(run)

    return work


# trace:v1 id=impl.pr-followup-ci-dossier work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
async def attach_ci_failure_dossier(
    work: PrFollowupWork,
    github: GitHubBackend,
    *,
    max_runs: int = 3,
    max_jobs: int = 4,
    tail_lines: int = 80,
) -> None:
    """Fetch failed-job names and bounded log tails for the failing runs."""
    for run in work.workflow_runs[:max_runs]:
        entry: dict[str, Any] = {
            "id": run.id,
            "name": run.name,
            "event": run.event,
            "conclusion": run.conclusion or "",
            "html_url": run.html_url,
            "jobs": [],
        }
        try:
            jobs = await github.list_workflow_jobs(work.repo, run.id)
        except GitHubError as exc:
            work.ci_errors.append(f"could not list jobs for workflow run {run.id}: {exc}")
            work.ci_failures.append(entry)
            continue
        failed_jobs = [job for job in jobs if (job.conclusion or "") not in {"success", "skipped", "neutral"}]
        for job in failed_jobs[:max_jobs]:
            try:
                log_tail = await github.get_job_log_tail(work.repo, job.id, tail_lines=tail_lines)
            except GitHubError as exc:
                log_tail = f"(could not fetch log: {exc})"
            entry["jobs"].append(
                {
                    "id": job.id,
                    "name": job.name,
                    "conclusion": job.conclusion or "",
                    "html_url": job.html_url,
                    "failed_steps": list(job.failed_steps),
                    "log_tail": log_tail,
                }
            )
        work.ci_failures.append(entry)
    if len(work.workflow_runs) > max_runs:
        extra = ", ".join(f"#{run.id} {run.name}" for run in work.workflow_runs[max_runs:])
        work.ci_errors.append(f"additional failing runs not expanded: {extra}")
    if work.ci_failures:
        log.info(
            "pr followup ci dossier collected",
            extra={
                "repo": work.repo,
                "pr": work.pr.number,
                "runs": len(work.ci_failures),
                "jobs": sum(len(run.get("jobs") or []) for run in work.ci_failures),
            },
        )
