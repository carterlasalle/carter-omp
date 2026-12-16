# Own PR follow-up: {{repo.full_name}}#{{pr.number}} — {{pr.title}}

PR: {{pr.html_url}}
Branch: `{{workspace.branch}}` → base `{{pr.base_ref}}` (head `{{pr.head_sha}}`).

## Latest human conversation

{{sections.conversation}}

What a person asked or promised there still stands. If a person said they are handling this PR, asked you to wait, or you promised to leave it to them, do NOT push or merge: post one concise comment saying what remains and that it is left to them, then stop.

## Merge conflict

{{sections.conflict}}

## Branch behind base

{{sections.behind}}

## Failing CI

{{sections.ci}}

## Missing required checks

{{sections.missing_checks}}

## Inline review comments

{{sections.review_comments}}

## Review summaries

{{sections.reviews}}

## PR conversation comments

{{sections.comments}}

## Unresolved review threads

{{sections.open_threads}}

## Merge queue

{{sections.queue}}

## Merge readiness

{{sections.merge_ready}}

---

## Action

This is **your own PR**. Resolve every pending item above on the checked-out branch with a root-cause fix, not a symptom patch. NEVER call `gh_open_pr` (this PR already exists), never create a branch, and never force-push.

{{sections.actions}}

### Finish

- Run the relevant tests/checks; commit follow-up changes with a conventional message; push once with `gh_push_branch` when code changed.
- For every inline review comment above, reply inside that comment's own thread with `gh_reply_review_comment(comment_id=..., body=...)` after fixing or explaining; it resolves the thread. Never answer an inline review comment only with a top-level `gh_post_comment`.
- For an open review thread with no new inline comment, verify or fix it and resolve it with `gh_resolve_review_thread(thread_id=...)`.
- If a human review comment states a reusable repository rule, call `record_solution` once with `trigger` (the next run's situation) and `body` (the rule and where it applies) after resolving it.
- Post at most ONE `gh_post_comment` on PR #{{pr.number}} for PR-level updates not covered by inline replies (overall verification or non-inline items), one bullet per item. If nothing actionable remains, post one concise comment saying so and make no code change. If you merge with `gh_merge_pr`, that is your terminal action — do not also post a "merging" comment.
- Write for the PR's squash-commit audience: point first, concrete, no filler, no thanks, no restating what a reviewer said, no history narration.
