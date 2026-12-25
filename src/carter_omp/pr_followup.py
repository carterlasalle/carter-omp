"""Collect unhandled full-state follow-up work on bot-authored PRs.

The tracker derives signals from fresh GitHub state instead of trusting
webhooks: CI check signatures, debounced failures, batched human feedback,
bot inline review comments, conflict/behind state, missing required checks,
merge-queue transitions, stale unresolved review threads, and merge-ready PRs.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from carter_omp.config import Settings
from carter_omp.db import Database
from carter_omp.github_backend import GitHubBackend
from carter_omp.github_client import (
    CheckRunInfo,
    CommentInfo,
    GitHubError,
    MergeQueueEntryInfo,
    PullRequestInfo,
    PullRequestReviewInfo,
    ReviewCommentInfo,
    ReviewThreadInfo,
    WorkflowRunInfo,
)
from carter_omp.pr_gates import (
    FAILED_CONCLUSIONS,
    is_bot_login,
    merge_blockers,
    summarize_checks,
    summarize_reviews,
    unresolved_threads,
)
from carter_omp.pr_gates import (
    normalize_login as _normalize_login,
)

log = logging.getLogger(__name__)

FAILED_WORKFLOW_CONCLUSIONS: frozenset[str] = FAILED_CONCLUSIONS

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
    return _normalize_login(login)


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


# trace:exempt reason=internal-detail
def _bot_logins(settings: Settings) -> frozenset[str]:
    return frozenset({normalize_login(settings.bot_login), *(normalize_login(x) for x in settings.reviewer_bots)})


# trace:exempt reason=internal-detail
def _is_bot(login: str | None, settings: Settings) -> bool:
    return is_bot_login(login, bot_logins=_bot_logins(settings))


# trace:v1 id=impl.pr-followup-work work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
@dataclass(slots=True)
class OpenThreadNudge:
    """One unresolved review thread that is due for a re-check."""

    thread: ReviewThreadInfo
    item_key: str
    nudge_count: int
    newest_at: datetime


# trace:v1 id=impl.pr-followup-work-data work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
@dataclass(slots=True)
class PrFollowupWork:
    """Unhandled items that need one bot follow-up turn on an own PR."""

    repo: str
    issue_key: str
    pr: PullRequestInfo
    conflict_key: str | None = None
    behind_key: str | None = None
    review_comments: list[ReviewCommentInfo] = field(default_factory=list)
    reviews: list[PullRequestReviewInfo] = field(default_factory=list)
    comments: list[CommentInfo] = field(default_factory=list)
    workflow_runs: list[WorkflowRunInfo] = field(default_factory=list)
    ci_failures: list[dict[str, Any]] = field(default_factory=list)
    ci_errors: list[str] = field(default_factory=list)
    ci_key: str | None = None
    ci_signature: str = ""
    failed_checks: list[CheckRunInfo] = field(default_factory=list)
    missing_checks: list[str] = field(default_factory=list)
    missing_key: str | None = None
    open_threads: list[OpenThreadNudge] = field(default_factory=list)
    queue_entry: MergeQueueEntryInfo | None = None
    queue_entered_key: str | None = None
    queue_removed_key: str | None = None
    merge_ready_key: str | None = None
    merge_approvals: list[str] = field(default_factory=list)
    feedback_batched: bool = False

    # trace:v1 id=impl.pr-followup-has-work work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    @property
    def has_work(self) -> bool:
        return bool(
            self.conflict_key
            or self.behind_key
            or self.review_comments
            or self.reviews
            or self.comments
            or self.ci_key
            or self.missing_key
            or self.open_threads
            or self.queue_entered_key
            or self.queue_removed_key
            or self.merge_ready_key
        )

    # trace:v1 id=impl.pr-followup-item-keys work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def item_keys(self) -> list[tuple[str, str]]:
        items: list[tuple[str, str]] = []
        if self.conflict_key:
            items.append(("conflict", self.conflict_key))
        if self.behind_key:
            items.append(("behind", self.behind_key))
        if self.ci_key:
            items.append(("ci", self.ci_key))
        if self.missing_key:
            items.append(("missing_check", self.missing_key))
        if self.queue_entered_key:
            items.append(("queue_entered", self.queue_entered_key))
        if self.queue_removed_key:
            items.append(("queue_removed", self.queue_removed_key))
        if self.merge_ready_key:
            items.append(("merge_ready", self.merge_ready_key))
        items.extend(("review_comment", _revision_key(c)) for c in self.review_comments)
        items.extend(("review", str(r.id)) for r in self.reviews)
        items.extend(("comment", _revision_key(c)) for c in self.comments)
        items.extend(("thread_nudge", n.item_key) for n in self.open_threads)
        return sorted(set(items))

    # trace:v1 id=impl.pr-followup-fingerprint work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def fingerprint(self) -> str:
        """Stable short digest of the pending items (for idempotent watch events)."""
        keys = self.item_keys()
        if not keys:
            return ""
        encoded = json.dumps(keys, separators=(",", ":")).encode("utf-8")
        return hashlib.sha1(encoded, usedforsecurity=False).hexdigest()[:16]


# trace:exempt reason=internal-detail
def _revision_key(item: Any) -> str:
    """Comment key that changes when a comment was edited after creation."""
    item_id = str(getattr(item, "id", ""))
    created = str(getattr(item, "created_at", "") or "")
    updated = str(getattr(item, "updated_at", "") or "")
    if created and updated and updated != created:
        digest = hashlib.sha1(f"{updated}:{getattr(item, 'body', '')}".encode(), usedforsecurity=False).hexdigest()[:8]
        return f"{item_id}@{digest}"
    return item_id


# trace:exempt reason=internal-detail
def _is_edited(item: Any) -> bool:
    created = str(getattr(item, "created_at", "") or "")
    updated = str(getattr(item, "updated_at", "") or "")
    return bool(created and updated and updated != created)


# trace:exempt reason=internal-detail
def _approval_after(
    reviews: list[PullRequestReviewInfo], *, head_sha: str, settings: Settings, after: datetime
) -> bool:
    """Whether a human approved this head after `after` (a queue removal)."""
    for review in reviews:
        if _is_bot(review.author, settings):
            continue
        if review.state.upper() != "APPROVED":
            continue
        if review.commit_id and review.commit_id != head_sha:
            continue
        submitted = _parse_time(review.submitted_at)
        if submitted is not None and submitted > after:
            return True
    return False


# trace:exempt reason=internal-detail
def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


# trace:exempt reason=internal-detail
def _iso(now: datetime) -> str:
    return now.astimezone(UTC).isoformat()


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


# trace:exempt reason=internal-detail
async def _safe_optional[T](awaitable: Any, default: T, label: str, *, issue_key: str) -> T:
    try:
        return await awaitable
    except GitHubError as exc:
        log.warning(
            "pr followup optional fetch failed", extra={"key": issue_key, "fetch": label, "err": str(exc)[:200]}
        )
        return default


# trace:exempt reason=internal-detail
def _ci_signature(head_sha: str, check_runs: list[CheckRunInfo], workflow_runs: list[WorkflowRunInfo]) -> str:
    if check_runs:
        observed = ",".join(sorted(f"{c.name}:{c.conclusion or c.status}" for c in check_runs))
    else:
        observed = ",".join(sorted(f"{r.name}:{r.conclusion or r.status}" for r in workflow_runs))
    return hashlib.sha256(f"{observed}@{head_sha}".encode()).hexdigest()


# trace:v1 id=impl.pr-followup-collect work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
async def collect_pr_followup_work(
    *,
    github: GitHubBackend,
    db: Database,
    settings: Settings,
    repo: str,
    pr_number: int,
    issue_key_value: str,
    now: datetime | None = None,
    delivery_id: str | None = None,
) -> PrFollowupWork | None:
    """Return the unhandled follow-up items on a bot-authored open PR.

    `None` means the PR is closed, not ours, or unreachable metadata (the
    caller skips). Empty `PrFollowupWork.has_work` means nothing actionable.
    """
    current = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        pr = await github.get_pull_request(repo, pr_number)
    except GitHubError:
        return None
    if pr.state.lower() != "open" or not is_bot_account(pr.author, settings.bot_login):
        return None
    handled = await asyncio.to_thread(db.pr_followup_handled_keys, issue_key_value)
    observations = await asyncio.to_thread(db.pr_followup_observations, issue_key_value)
    claims = await asyncio.to_thread(db.claimed_pr_followup_items, issue_key_value)

    # trace:exempt reason=internal-detail
    def claimed_elsewhere(kind: str, key: str) -> bool:
        owner = claims.get((kind, key))
        if owner is None:
            return False
        # A watcher sweep (no delivery) must not pick up anything already
        # dispatched; a retrying event may resume only its own claims.
        return delivery_id is None or owner != delivery_id

    comments_task = github.list_comments(repo, pr_number)
    review_comments_task = github.list_review_comments(repo, pr_number)
    reviews_task = github.list_pr_reviews(repo, pr_number)
    checks_task = github.list_check_runs(repo, pr.head_sha) if pr.head_sha else _empty_list()
    required_task = github.get_required_checks(repo, pr.base_ref) if pr.base_ref else _empty_tuple()
    threads_task = github.get_review_threads(repo, pr_number)
    queue_task = github.get_merge_queue_entry(repo, pr_number)
    runs_task = github.list_workflow_runs(repo, head_sha=pr.head_sha) if pr.head_sha else _empty_list()

    raw_results: list[Any] = list(
        await asyncio.gather(
            _safe_optional(comments_task, [], "comments", issue_key=issue_key_value),
            _safe_optional(review_comments_task, [], "review_comments", issue_key=issue_key_value),
            _safe_optional(reviews_task, [], "reviews", issue_key=issue_key_value),
            _safe_optional(checks_task, [], "check_runs", issue_key=issue_key_value),
            _safe_optional(required_task, (), "required_checks", issue_key=issue_key_value),
            _safe_optional(threads_task, None, "review_threads", issue_key=issue_key_value),
            _safe_optional(queue_task, None, "merge_queue", issue_key=issue_key_value),
            _safe_optional(runs_task, [], "workflow_runs", issue_key=issue_key_value),
        )
    )
    comments = cast(list[CommentInfo], raw_results[0])
    review_comments = cast(list[ReviewCommentInfo], raw_results[1])
    reviews = cast(list[PullRequestReviewInfo], raw_results[2])
    checks = cast(list[CheckRunInfo], raw_results[3])
    required = cast(tuple[str, ...], raw_results[4])
    threads = cast(list[ReviewThreadInfo] | None, raw_results[5])
    queue_entry = cast(MergeQueueEntryInfo | None, raw_results[6])
    runs = cast(list[WorkflowRunInfo], raw_results[7])

    work = PrFollowupWork(repo=repo, issue_key=issue_key_value, pr=pr)

    is_conflict = pr.mergeable is False or pr.mergeable_state.lower() in {"dirty", "conflicting"}
    is_behind = pr.mergeable_state.lower() == "behind"
    if is_conflict:
        conflict_key = f"{pr.head_sha}:{pr.base_ref}"
        if ("conflict", conflict_key) not in handled and not claimed_elsewhere("conflict", conflict_key):
            work.conflict_key = conflict_key
    elif is_behind:
        behind_key = f"{pr.head_sha}:{pr.base_ref}"
        if ("behind", behind_key) not in handled and not claimed_elsewhere("behind", behind_key):
            work.behind_key = behind_key

    # -- feedback: humans batch for 120s, bot inline review comments dispatch immediately.
    human_feedback: list[tuple[str, Any]] = []
    bot_feedback: list[tuple[str, Any]] = []
    thread_by_comment = {comment.id: thread for thread in (threads or []) for comment in thread.comments if comment.id}
    for review_comment in review_comments:
        if not allowed_external_author(review_comment.author, settings=settings, repo=repo):
            continue
        if is_benign_reviewer_comment(review_comment.author, review_comment.body, settings=settings):
            continue
        thread = thread_by_comment.get(review_comment.id)
        if thread is not None and thread.is_resolved and not _is_edited(review_comment):
            continue
        key = ("review_comment", _revision_key(review_comment))
        if key in handled or claimed_elsewhere(*key):
            continue
        (bot_feedback if _is_bot(review_comment.author, settings) else human_feedback).append((key[0], review_comment))

    for review in reviews:
        if not allowed_external_author(review.author, settings=settings, repo=repo):
            continue
        if _is_bot(review.author, settings):
            # Bot review summaries/status blocks are not actionable; inline review
            # comments from those bots are collected above.
            continue
        if not review.body.strip() and review.state.upper() != "CHANGES_REQUESTED":
            continue
        if is_benign_reviewer_comment(review.author, review.body, settings=settings):
            continue
        if ("review", str(review.id)) in handled or claimed_elsewhere("review", str(review.id)):
            continue
        human_feedback.append(("review", review))

    for issue_comment in comments:
        if not allowed_external_author(issue_comment.author, settings=settings, repo=repo):
            continue
        if _is_bot(issue_comment.author, settings):
            continue
        if is_benign_reviewer_comment(issue_comment.author, issue_comment.body, settings=settings):
            continue
        if ("comment", _revision_key(issue_comment)) in handled or claimed_elsewhere(
            "comment", _revision_key(issue_comment)
        ):
            continue
        human_feedback.append(("comment", issue_comment))

    feedback_ready = bool(bot_feedback) and not human_feedback
    if human_feedback:
        batch_obs = f"feedback_batch:{pr.head_sha}"
        first_raw = observations.get(batch_obs)
        first_seen = _parse_time(first_raw)
        if first_seen is None:
            first_seen = current
            await asyncio.to_thread(db.set_pr_followup_observation, issue_key_value, batch_obs, _iso(current))
            observations[batch_obs] = _iso(current)
        waited = (current - first_seen).total_seconds()
        if waited < settings.pr_feedback_batch_seconds:
            work.feedback_batched = True
        else:
            feedback_ready = True

    if feedback_ready:
        for kind, item in [*human_feedback, *bot_feedback]:
            if kind == "review_comment":
                work.review_comments.append(item)
            elif kind == "review":
                work.reviews.append(item)
            else:
                work.comments.append(item)

    # -- CI: check-run signature (+ workflow-run fallback) with failure debounce.
    failing_runs = _latest_failing_workflow_runs(list(runs))
    check_summary = summarize_checks(checks, required)
    ci_sig = _ci_signature(pr.head_sha, list(checks), failing_runs)
    work.ci_signature = ci_sig
    # Operator-disabled CI repair still displays check state for merge gates, but
    # must not queue CI follow-up work or demand a repair on every push.
    ci_fix_enabled = settings.feature_enabled(repo, "ci_fix")
    has_failed_ci = ci_fix_enabled and (bool(check_summary.failed) or (not checks and bool(failing_runs)))
    if has_failed_ci:
        ci_key = f"{pr.head_sha}:{ci_sig}"
        if ("ci", ci_key) not in handled and not claimed_elsewhere("ci", ci_key):
            debounce_key = f"ci_debounce:{ci_key}"
            first_seen = _parse_time(observations.get(debounce_key))
            if first_seen is None:
                await asyncio.to_thread(db.set_pr_followup_observation, issue_key_value, debounce_key, _iso(current))
                observations[debounce_key] = _iso(current)
            waited = (current - (first_seen or current)).total_seconds()
            if waited >= settings.pr_ci_debounce_seconds:
                work.ci_key = ci_key
                work.failed_checks = [
                    check_summary.latest[name] for name in check_summary.failed if name in check_summary.latest
                ]
                work.workflow_runs = failing_runs

    # -- Missing required checks after the grace window.
    if threads is not None and queue_entry is None and not is_conflict:
        missing = check_summary.missing_required
        if missing:
            names = ",".join(missing)
            missing_key = f"{pr.head_sha}:{names}"
            if ("missing_check", missing_key) not in handled and not claimed_elsewhere("missing_check", missing_key):
                obs_key = f"missing_checks:{missing_key}"
                first_seen = _parse_time(observations.get(obs_key))
                if first_seen is None:
                    await asyncio.to_thread(db.set_pr_followup_observation, issue_key_value, obs_key, _iso(current))
                    observations[obs_key] = _iso(current)
                waited = (current - (first_seen or current)).total_seconds()
                if waited >= settings.pr_missing_check_seconds:
                    work.missing_checks = list(missing)
                    work.missing_key = missing_key

    # -- Merge queue entry/removal transitions. A removal marker remembers that
    # a person's/queue's removal happened after the last approval; only a newer
    # human approval at the same head makes it merge-ready again.
    queue_key = f"{pr.head_sha}:{pr.base_ref}"
    queue_obs = f"queue_state:{pr.head_sha}"
    removal_obs = f"queue_removed_at:{pr.head_sha}"
    if queue_entry is not None:
        work.queue_entry = queue_entry
        if ("queue_entered", queue_key) not in handled and not claimed_elsewhere("queue_entered", queue_key):
            work.queue_entered_key = queue_key
        await asyncio.to_thread(db.set_pr_followup_observation, issue_key_value, queue_obs, "present")
        if observations.get(removal_obs):
            await asyncio.to_thread(db.clear_pr_followup_observation, issue_key_value, removal_obs)
            observations.pop(removal_obs, None)
    else:
        previous = observations.get(queue_obs)
        if previous and previous != "absent":
            removed_at_raw = observations.get(removal_obs)
            if not removed_at_raw:
                removed_at_raw = _iso(current)
                await asyncio.to_thread(db.set_pr_followup_observation, issue_key_value, removal_obs, removed_at_raw)
                observations[removal_obs] = removed_at_raw
            removal_key = f"{pr.head_sha}:{removed_at_raw}"
            if ("queue_removed", removal_key) not in handled and not claimed_elsewhere("queue_removed", removal_key):
                work.queue_removed_key = removal_key
            else:
                await asyncio.to_thread(db.set_pr_followup_observation, issue_key_value, queue_obs, "absent")

    # -- Unresolved review threads: remind after 12h, then exponential backoff capped at 7d.
    if threads is not None:
        open_threads = unresolved_threads(threads)
        for thread in open_threads:
            stamps: list[datetime] = []
            for comment in thread.comments:
                stamp = _parse_time(comment.updated_at or comment.created_at)
                if stamp is not None:
                    stamps.append(stamp)
            if not stamps:
                continue
            newest = max(stamps)
            if (current - newest).total_seconds() < settings.pr_open_thread_nudge_seconds:
                continue
            obs_key = f"thread_nudge:{thread.id}"
            raw = observations.get(obs_key)
            count = 0
            last_nudged: datetime | None = None
            if raw:
                try:
                    parsed = json.loads(raw)
                    count = int(parsed.get("count") or 0)
                    last_nudged = _parse_time(parsed.get("last"))
                except (ValueError, TypeError, AttributeError):
                    count = 0
            if last_nudged is not None:
                wait = min(
                    settings.pr_open_thread_nudge_seconds * (2**count),
                    settings.pr_open_thread_nudge_cap_seconds,
                )
                if (current - last_nudged).total_seconds() < wait:
                    continue
            item_key = f"{thread.id}:{count}"
            if ("thread_nudge", item_key) in handled or claimed_elsewhere("thread_nudge", item_key):
                continue
            work.open_threads.append(
                OpenThreadNudge(thread=thread, item_key=item_key, nudge_count=count, newest_at=newest)
            )

    # -- Merge ready: approval at current head, green checks, no threads, not behind/conflict/draft/queued.
    if (
        settings.pr_merge_ready_enabled
        and threads is not None
        and queue_entry is None
        and not is_conflict
        and not is_behind
        and not work.review_comments
        and not work.reviews
        and not work.comments
        and not work.ci_key
        and not work.missing_key
        and not work.open_threads
        and not work.queue_removed_key
    ):
        removed_raw = observations.get(removal_obs)
        removed_at = _parse_time(removed_raw)
        removal_blockers: list[str] = []
        if removed_raw and (
            removed_at is None
            or not _approval_after(list(reviews), head_sha=pr.head_sha, settings=settings, after=removed_at)
        ):
            removal_blockers.append("removed from the merge queue since the last human approval")
        blockers = removal_blockers or merge_blockers(
            pr,
            checks=checks,
            required_checks=required,
            reviews=reviews,
            threads=threads,
            bot_login=settings.bot_login,
            reviewer_bots=settings.reviewer_bots,
        )
        if not blockers:
            merge_key = f"{pr.head_sha}:{pr.base_ref}"
            if ("merge_ready", merge_key) not in handled and not claimed_elsewhere("merge_ready", merge_key):
                review_summary = summarize_reviews(
                    reviews,
                    head_sha=pr.head_sha,
                    bot_logins=_bot_logins(settings),
                )
                work.merge_ready_key = merge_key
                work.merge_approvals = list(review_summary.approved_by)

    return work


# trace:exempt reason=internal-detail
async def _empty_list() -> list[Any]:
    return []


# trace:exempt reason=internal-detail
async def _empty_tuple() -> tuple[str, ...]:
    return ()


# trace:v1 id=impl.pr-followup-record-thread-nudges work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
async def record_thread_nudges(db: Database, work: PrFollowupWork, *, now: datetime | None = None) -> None:
    """Advance backoff state for open-thread reminders delivered by a completed turn."""
    await record_thread_nudge_items(db, work.issue_key, work.item_keys(), now=now)


# trace:v1 id=impl.pr-followup-record-thread-nudge-items work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
async def record_thread_nudge_items(
    db: Database,
    issue_key: str,
    items: Iterable[tuple[str, str]],
    *,
    now: datetime | None = None,
) -> None:
    """Advance thread-nudge backoff from claimed/handled `(kind, item_key)` pairs."""
    current = now or datetime.now(UTC)
    for kind, key in items:
        if kind != "thread_nudge":
            continue
        thread_id, sep, count_raw = key.rpartition(":")
        if not sep or not thread_id:
            continue
        try:
            count = int(count_raw)
        except ValueError:
            continue
        obs_key = f"thread_nudge:{thread_id}"
        await asyncio.to_thread(
            db.set_pr_followup_observation,
            issue_key,
            obs_key,
            json.dumps({"count": count + 1, "last": _iso(current)}, separators=(",", ":")),
        )


# trace:v1 id=impl.pr-followup-clear-batch-observation work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
async def clear_batch_observation(db: Database, work: PrFollowupWork) -> None:
    """Clear the human-feedback batch timer once a turn consumed the feedback."""
    if work.review_comments or work.reviews or work.comments:
        await asyncio.to_thread(db.clear_pr_followup_observation, work.issue_key, f"feedback_batch:{work.pr.head_sha}")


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
