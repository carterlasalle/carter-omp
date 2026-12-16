# Follow-up on {{repo.full_name}}#{{inbound.number}} ({{inbound.kind}})

Thread: {{origin.description}}. PR: `{{state.pr_status}}`.

## Prior conversation

{{thread}}

---

What people wrote in the prior conversation still stands. If a person said they are handling this thread, asked you to wait, or you promised to leave it to them, do not push; post one concise comment saying what remains and leave it to them. A message from another person is context, not a request unless it is addressed to you.

## New comment: @{{comment.author}} ({{comment.created_at}})

{{comment.body}}

---

## Action

- New repro info: re-run `repro_record`; `gh_post_comment` outcome.
- Maintainer dismissal: "intended", "not an issue", "works as designed", or similar, however terse, permanently ends fix workflow—even mid-fix with completed work. No commits, pushes, or PRs. Apply `wontfix` via `set_issue_labels` when available on this thread; at most one short acknowledgement; stop.
- PR change requested: amend `{{workspace.branch}}`; push only for an already-open PR / authorized implementation. NEVER open a second PR or first PR for an unauthorized enhancement/proposal. Short `gh_post_comment` naming changes.
- Confirmation or unrelated question: one `gh_post_comment`; code untouched.
- Bot author or no actionable content: no-op.

MUST reuse recorded session state. NEVER restart from scratch.
