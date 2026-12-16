# PR review: {{repo.full_name}}#{{pr.number}}

Review comment on PR you opened.

## Recent PR conversation

{{thread}}

What a person asked or promised there still stands. If a person said they are handling this PR or asked you to wait, do not push — post one concise comment saying what remains and leave it to them.

## New comment: @{{comment.author}} — `{{comment.path}}`{{comment.line_range}}{{comment.id_suffix}}

{{comment.body}}

---

## Decide whether this comment is for you

A comment is for you when it asks for a change, asks a question, points at a fault in your work, or requests changes. It is not for you when it is a command to another bot, speaks to another person, thanks you, approves without a request, or is a bot summary/status block. If nothing is asked, make no code change and post nothing.

- A request for a change: read the diff context around the cited line range, make the smallest root-cause fix, run the relevant checks, commit, and push a follow-up commit on `{{workspace.branch}}`.
- A question or clarification: answer in this inline thread with one concise `gh_reply_review_comment(comment_id={{comment.id}}, body=...)`; it resolves the thread; never touch code.
- If a human review comment states a rule that applies beyond this change, call `record_solution` once with `trigger` (the situation in the next run's words) and `body` (the rule and where it applies), then reply and resolve.
- Address every concrete point you fix in one scan-friendly reply with verification. Do not thank, restate, or apologize; no filler or emoji. Never answer this inline comment only with a top-level `gh_post_comment`.
