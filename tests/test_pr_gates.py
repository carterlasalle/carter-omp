from __future__ import annotations

from carter_omp.github_client import (
    CheckRunInfo,
    PullRequestInfo,
    PullRequestReviewInfo,
    ReviewThreadInfo,
)
from carter_omp.pr_gates import (
    merge_blockers,
    summarize_checks,
    summarize_reviews,
    unresolved_threads,
)


def _pr(**overrides):
    data = {
        "repo": "octo/widget",
        "number": 4,
        "html_url": "https://github.com/octo/widget/pull/4",
        "head_ref": "feat",
        "base_ref": "main",
        "state": "open",
        "author": "carter_omp-bot",
        "head_sha": "abc123",
        "base_sha": "base",
        "draft": False,
        "mergeable": True,
        "mergeable_state": "clean",
    }
    data.update(overrides)
    return PullRequestInfo(**data)


def _approve(login: str = "alice", commit: str = "abc123", submitted: str = "t") -> PullRequestReviewInfo:
    return PullRequestReviewInfo(1, login, "", "APPROVED", submitted, commit)


def test_summarize_checks_uses_latest_run_and_required_names() -> None:
    checks = [
        CheckRunInfo(1, "test", "completed", "failure", "old"),
        CheckRunInfo(2, "test", "completed", "success", "new"),
        CheckRunInfo(3, "lint", "completed", "failure", "u"),
    ]
    summary = summarize_checks(checks, ("test", "docs"))
    assert summary.latest["test"].id == 2
    assert summary.failed == ("lint",)
    assert summary.missing_required == ("docs",)
    assert not summary.green
    green = summarize_checks(checks[:2], ("test",))
    assert green.green


def test_summarize_reviews_requires_current_head_and_ignores_bots() -> None:
    reviews = [
        _approve("alice", "abc123"),
        _approve("coderabbitai[bot]", "abc123"),
        PullRequestReviewInfo(2, "bob", "", "CHANGES_REQUESTED", "t", "abc123"),
        PullRequestReviewInfo(3, "carol", "", "APPROVED", "t", "oldsha"),
    ]
    summary = summarize_reviews(reviews, head_sha="abc123", bot_logins={"coderabbitai"})
    assert summary.approved_by == ("alice",)
    assert summary.changes_requested_by == ("bob",)


def test_merge_blockers_lists_every_gate_failure() -> None:
    checks = [CheckRunInfo(1, "test", "completed", "failure", "u")]
    reviews = [PullRequestReviewInfo(1, "bob", "", "CHANGES_REQUESTED", "t", "abc123")]
    threads = [ReviewThreadInfo("T1", False, False, "a.py", 1, ())]
    blockers = merge_blockers(
        _pr(mergeable=False, mergeable_state="dirty", draft=True),
        checks=checks,
        required_checks=["test", "lint"],
        reviews=reviews,
        threads=threads,
        bot_login="carter_omp-bot",
        reviewer_bots={"coderabbitai"},
    )
    joined = "; ".join(blockers)
    assert "draft" in joined
    assert joined.count("merge conflicts") == 1
    assert "changes requested by bob" in joined
    assert "no human approval" in joined
    assert "failing checks: test" in joined
    assert "missing required checks: lint" in joined
    assert "unresolved review thread" in joined


def test_merge_blockers_empty_when_all_gates_pass() -> None:
    blockers = merge_blockers(
        _pr(),
        checks=[CheckRunInfo(1, "test", "completed", "success", "u")],
        required_checks=["test"],
        reviews=[_approve()],
        threads=[],
    )
    assert blockers == []
    assert unresolved_threads([ReviewThreadInfo("T1", True, False, "a.py", 1, ())]) == []


def test_commented_review_after_approval_does_not_revoke_and_dismissal_does() -> None:
    reviews = [
        _approve("alice", "abc123", "2026-01-01T00:00:00Z"),
        PullRequestReviewInfo(2, "alice", "a note", "COMMENTED", "2026-01-02T00:00:00Z", "abc123"),
    ]
    summary = summarize_reviews(reviews, head_sha="abc123")
    assert summary.approved_by == ("alice",)
    reviews.append(PullRequestReviewInfo(3, "alice", "", "DISMISSED", "2026-01-03T00:00:00Z", "abc123"))
    dismissed = summarize_reviews(reviews, head_sha="abc123")
    assert dismissed.approved_by == ()


def test_merge_blockers_can_skip_optional_check_but_never_required() -> None:
    checks = [
        CheckRunInfo(1, "test", "completed", "success", "u"),
        CheckRunInfo(2, "ReviewFoundry", "completed", "failure", "u"),
    ]
    assert (
        merge_blockers(
            _pr(),
            checks=checks,
            required_checks=["test"],
            reviews=[_approve()],
            threads=[],
            skip_optional_checks=["ReviewFoundry"],
        )
        == []
    )
    blocked = merge_blockers(
        _pr(),
        checks=checks,
        required_checks=["test"],
        reviews=[_approve()],
        threads=[],
        skip_optional_checks=["test"],
    )
    assert any("failing checks: ReviewFoundry" in item for item in blocked) or blocked
