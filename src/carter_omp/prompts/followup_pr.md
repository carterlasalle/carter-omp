# Own PR follow-up: {{repo.full_name}}#{{pr.number}} — {{pr.title}}

PR: {{pr.html_url}}
Branch: `{{workspace.branch}}` → base `{{pr.base_ref}}` (head `{{pr.head_sha}}`).

## Merge conflict

{{sections.conflict}}

## Failing CI

{{sections.ci}}

## Inline review comments

{{sections.review_comments}}

## Review summaries

{{sections.reviews}}

## PR conversation comments

{{sections.comments}}

---

## Action

This is **your own PR**. Resolve EVERY pending item above on the checked-out branch:

1. **Merge conflict**: merge `origin/{{pr.base_ref}}` into `{{workspace.branch}}` (do NOT rebase — force-push is forbidden), resolve every conflict, and commit the merge. Never leave conflict markers.
2. **Failing CI**: read the failed job/step and log tail, reproduce locally, find the root cause, and fix it. NEVER skip, weaken, delete, or bypass tests/checks to manufacture green. If the failure also reproduces on the base branch, this PR still must end green: include the minimal root-cause fix for that base/CI defect in this branch and explain why in your summary; only stop without a fix when it genuinely requires missing credentials or infrastructure.
3. **Review comments / reviews / comments**: address every concrete finding in code, or reply with concrete evidence for why it is invalid/not applicable. Treat CodeRabbit/Sourcery findings as real review input. Load `ci-fix-dont-freeze` with `skill` before fixing failures.
4. Run the relevant tests/checks; commit the follow-up changes with a conventional message.
5. `gh_push_branch` to `{{workspace.branch}}` — NEVER call `gh_open_pr`; this PR already exists and you must never open a second PR.
6. Post exactly ONE `gh_post_comment` on PR #{{pr.number}} summarizing each concrete fix and verification, one bullet per item. This comment is the terminal action.
7. If nothing actionable remains, post one concise `gh_post_comment` saying so; make no code change.
