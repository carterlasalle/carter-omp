"""Shared PR state helpers: checks, human approvals, and merge-gate blockers."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from carter_omp.github_client import (
    CheckRunInfo,
    PullRequestInfo,
    PullRequestReviewInfo,
    ReviewThreadInfo,
)

FAILED_CONCLUSIONS: frozenset[str] = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
GREEN_CONCLUSIONS: frozenset[str] = frozenset({"success", "neutral", "skipped"})
BLOCKING_MERGE_STATES: frozenset[str] = frozenset({"dirty", "conflicting", "behind"})


# trace:exempt reason=internal-detail
def normalize_login(login: str | None) -> str:
    """Normalize a GitHub login for comparisons (`@`, case, `[bot]`)."""
    if not isinstance(login, str):
        return ""
    cleaned = login.strip().removeprefix("@").lower()
    if cleaned.endswith("[bot]"):
        cleaned = cleaned[:-5]
    return cleaned


# trace:exempt reason=internal-detail
def is_bot_login(login: str | None, *, bot_logins: Iterable[str] = ()) -> bool:
    """Whether a login is the configured bot or any configured reviewer bot."""
    raw = str(login or "").strip()
    if not raw:
        return False
    if raw.endswith("[bot]"):
        return True
    norm = normalize_login(raw)
    return any(norm == normalize_login(item) for item in bot_logins if normalize_login(item))


# trace:exempt reason=internal-detail
@dataclass(slots=True, frozen=True)
class CheckSummary:
    """Latest check run per name plus failures, pending checks and missing required names."""

    latest: dict[str, CheckRunInfo]
    failed: tuple[str, ...]
    pending: tuple[str, ...]
    missing_required: tuple[str, ...]

    # trace:exempt reason=internal-detail
    @property
    def green(self) -> bool:
        if self.failed or self.pending or self.missing_required:
            return False
        return all((check.conclusion or "") in GREEN_CONCLUSIONS for check in self.latest.values())


# trace:exempt reason=internal-detail
@dataclass(slots=True, frozen=True)
class ReviewSummary:
    """Review state at one PR head."""

    approved_by: tuple[str, ...]
    changes_requested_by: tuple[str, ...]


# trace:v1 id=impl.pr-gates-summarize-checks work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def summarize_checks(checks: Sequence[CheckRunInfo], required: Sequence[str] = ()) -> CheckSummary:
    """Collapse check runs to the newest run per name and evaluate green state."""
    latest: dict[str, CheckRunInfo] = {}
    for check in checks:
        name = check.name.strip()
        if not name:
            continue
        previous = latest.get(name)
        if previous is None or check.id >= previous.id:
            latest[name] = check
    failed = tuple(
        sorted(
            name
            for name, check in latest.items()
            if check.status == "completed" and (check.conclusion or "") in FAILED_CONCLUSIONS
        )
    )
    pending = tuple(
        sorted(name for name, check in latest.items() if check.status != "completed" or not check.conclusion)
    )
    missing_required = tuple(sorted(name for name in required if name not in latest))
    return CheckSummary(
        latest=latest,
        failed=failed,
        pending=pending,
        missing_required=missing_required,
    )


# trace:v1 id=impl.pr-gates-summarize-reviews work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def summarize_reviews(
    reviews: Sequence[PullRequestReviewInfo],
    *,
    head_sha: str,
    bot_logins: Iterable[str] = (),
) -> ReviewSummary:
    """Latest non-dismissed review per human reviewer, scoped to the head commit.

    Empty APPROVED reviews matter for merge readiness; empty COMMENTED reviews
    are handled by the feedback collector instead. Bot reviews never count as
    human approval or a human block.
    """
    latest: dict[str, PullRequestReviewInfo] = {}
    for review in reviews:
        login = normalize_login(review.author)
        if not login or is_bot_login(review.author, bot_logins=bot_logins):
            continue
        state = review.state.upper()
        if state not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            # A COMMENTED review after an approval does not revoke GitHub's
            # approval; only a decisive review (or dismissal) changes it.
            continue
        previous = latest.get(login)
        if previous is None or (review.submitted_at, review.id) >= (previous.submitted_at, previous.id):
            latest[login] = review
    approved: list[str] = []
    changes: list[str] = []
    for login, review in latest.items():
        state = review.state.upper()
        if state == "CHANGES_REQUESTED":
            changes.append(login)
        elif state == "APPROVED":
            if not review.commit_id or review.commit_id == head_sha:
                approved.append(login)
    return ReviewSummary(approved_by=tuple(sorted(approved)), changes_requested_by=tuple(sorted(changes)))


# trace:exempt reason=internal-detail
def unresolved_threads(threads: Sequence[ReviewThreadInfo]) -> list[ReviewThreadInfo]:
    return [thread for thread in threads if not thread.is_resolved]


# trace:v1 id=impl.pr-gates-merge-blockers work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def merge_blockers(
    pr: PullRequestInfo,
    *,
    checks: Sequence[CheckRunInfo],
    required_checks: Sequence[str],
    reviews: Sequence[PullRequestReviewInfo],
    threads: Sequence[ReviewThreadInfo],
    bot_login: str = "",
    reviewer_bots: Iterable[str] = (),
    skip_optional_checks: Sequence[str] = (),
) -> list[str]:
    """Reasons a PR cannot be merged safely; empty means all gates pass."""
    blockers: list[str] = []
    if pr.state.lower() != "open":
        blockers.append(f"PR is {pr.state or 'not open'}, not open")
    if pr.draft:
        blockers.append("PR is a draft")
    state = pr.mergeable_state.lower()
    if pr.mergeable is False or state in {"dirty", "conflicting"}:
        blockers.append("PR has merge conflicts")
    elif state in BLOCKING_MERGE_STATES:
        blockers.append("PR is behind its base branch")
    bot_logins = {bot_login, *reviewer_bots}
    review_summary = summarize_reviews(reviews, head_sha=pr.head_sha, bot_logins=bot_logins)
    if review_summary.changes_requested_by:
        blockers.append("changes requested by " + ", ".join(review_summary.changes_requested_by))
    if not review_summary.approved_by:
        blockers.append(f"no human approval at head {pr.head_sha[:12] or '(unknown)'}")
    required_set = set(required_checks)
    skipped = {name for name in skip_optional_checks if name not in required_set}
    effective_checks = [check for check in checks if check.name not in skipped]
    check_summary = summarize_checks(effective_checks, required_checks)
    if check_summary.failed:
        blockers.append("failing checks: " + ", ".join(check_summary.failed))
    if check_summary.pending:
        blockers.append("checks still running: " + ", ".join(check_summary.pending))
    if check_summary.missing_required:
        blockers.append("missing required checks: " + ", ".join(check_summary.missing_required))
    open_threads = unresolved_threads(threads)
    if open_threads:
        blockers.append(f"{len(open_threads)} unresolved review thread(s)")
    return blockers
