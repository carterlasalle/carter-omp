# Triggers

<!-- trace:v1 id=doc.trigger-contract work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0 -->

Default production configuration: unsolicited GitHub content cannot start a run.

```dotenv
CARTER_OMP_TRIGGER_MODE=strict
CARTER_OMP_TRIGGER_LABEL=carter-omp
CARTER_OMP_MENTION_TRIGGERS=true
CARTER_OMP_LABEL_TRIGGERS=true
CARTER_OMP_ASSIGN_TRIGGERS=true
CARTER_OMP_AUTO_ISSUE_TRIAGE=false
CARTER_OMP_AUTO_PR_REVIEW=false
CARTER_OMP_AUTO_COMMENT_FOLLOWUPS=false
CARTER_OMP_REVIEWER_BOTS=
CARTER_OMP_RELEASE_SENTINEL_ENABLED=false
CARTER_OMP_QUESTION_AUTOCLOSE_ENABLED=false
```

## What each variable does
<!-- trace:v1 id=doc.triggers-env-vars work=WORK-CO-Q8Z1HJJJ -->

| Variable | Default | Meaning |
|---|---|---|
| `CARTER_OMP_TRIGGER_MODE` | `strict` | `strict`: only an exact authorized trigger queues work. `legacy` preserves the old ambient routing — tests only, never production. |
| `CARTER_OMP_TRIGGER_LABEL` | `carter-omp` | The label name that acts as the one-shot button. Only the signed `labeled` event from an authorized sender counts — the label merely existing on an issue means nothing. Other values (`carter-omp:running`, `:done`, …) are state indicators and never trigger. |
| `CARTER_OMP_MENTION_TRIGGERS` | `true` | Master switch for `@carter-omp <directive>` comments. `false` disables mention triggers even from Carter. Requires authorized `sender.id` AND an exact bot mention. |
| `CARTER_OMP_LABEL_TRIGGERS` | `true` | Master switch for label triggers. `false` disables label triggers even from Carter. |
| `CARTER_OMP_ASSIGN_TRIGGERS` | `true` | Master switch for assignment triggers: an authorized sender assigning **the bot itself** queues the same work a label would. Assigning a human never triggers. |
| `CARTER_OMP_AUTO_ISSUE_TRIAGE` | `false` | When `true`, every opened/reopened issue auto-queues triage with no explicit trigger. Ambient behavior — keep `false` in production. Startup refuses `strict` + `true`. |
| `CARTER_OMP_AUTO_PR_REVIEW` | `false` | When `true`, every opened/reopened/ready PR auto-queues a review. Ambient behavior — keep `false` in production. Startup refuses `strict` + `true`. |
| `CARTER_OMP_AUTO_COMMENT_FOLLOWUPS` | `false` | When `true`, ordinary follow-up comments resume the session without a mention. Ambient behavior — keep `false` in production. Startup refuses `strict` + `true`. |
| `CARTER_OMP_REVIEWER_BOTS` | `coderabbitai,sourcery-ai` | Comma-separated bot logins whose comments/reviews on the bot's own PRs trigger a follow-up without a mention. Foreign PRs still treat reviewer-bot text as untrusted context. Clear the value to disable reviewer-bot automation. |
| `CARTER_OMP_PR_WATCH_INTERVAL_SECONDS` | `120` | Periodic own-PR sweep (seconds) that catches merge conflicts with the base branch, failing workflow runs, and unhandled review/conversation comments even when no webhook arrives. `0` disables the sweep. |
| `CARTER_OMP_RELEASE_SENTINEL_ENABLED` | `false` | When `true`, `workflow_run.completed` events can start release-diagnosis runs on their own. Clearly dangerous opt-in — default `false`; release repair goes through explicit `@carter-omp release-fix` instead. |
| `CARTER_OMP_QUESTION_AUTOCLOSE_ENABLED` | `false` | Keeps the question-autoclose machinery available. When enabled, starting the question workflow delegates permission for the later close action. Default `false`; never starts another model run. |

## Label trigger

Carter adds the `carter-omp` label. The router checks the signed `labeled`
webhook's `sender.id` — not the current label set. Unauthorized label adds
skip with `actor_not_authorized`; the stale label is never reusable because
the bot consumes it (remove → `carter-omp:running` → terminal state label).

Only `carter-omp` triggers. `carter-omp:running`, `carter-omp:done`,
`carter-omp:needs-input`, `carter-omp:failed` are state indicators.

## Upstream watch trigger
<!-- trace:v1 id=doc.triggers-upstream-watch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0 -->

The one exception to "bot senders are ignored". Off unless
`CARTER_OMP_UPSTREAM_WATCH_REPO=owner/name` is set. A `labeled` event queues a
port run only if all of these hold:

- the repository is that one (and passes the usual repo and installation checks);
- the sender is `github-actions[bot]` (id `41898282`) and the label is the trigger label;
- the issue is open, was opened by `github-actions[bot]`, is labeled
  `upstream-watch`, and has the title the workflow generates.

Do not add the Actions bot to `CARTER_OMP_AUTHORIZED_USER_IDS`: that would let any
workflow trigger runs. Any workflow in that repository with `issues: write` shares
this identity, so review new workflows with that in mind and keep the default
workflow token read-only.

The issue quotes upstream commit text, so the run's prompt includes neither its
body nor its comments, and the run gets no org tools or their secrets and cannot
file issues. It still reads upstream code and runs tests on what it ports: the
PR review before merge is the real gate.

## Assign trigger
<!-- trace:v1 id=doc.triggers-assign work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0 -->

Assigning the bot (`carter-omp[bot]`) to an issue or PR queues the same work
the label would: issue assignment → `triage_issue`, PR assignment → review or
resume. It needs an authorized `sender.id` too, and the check is on the
`assigned` event's assignee — assigning a human is never a trigger, and
`unassigned` never is. Disable with `CARTER_OMP_ASSIGN_TRIGGERS=false`.

## Thread context
<!-- trace:v1 id=doc.triggers-thread-context work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0 -->

Label, assign, and mention runs carry the issue's **whole comment thread
inline** in the prompt (issue body + every comment, chronological). The
mention run excludes the comment that triggered it — that one is quoted
separately — and re-fetches nothing, so a run sees the reporter's follow-ups
where the real repro steps usually live. PR runs inline the thread the same
way, including review comments and reviews. New comments posted *after* the
run started are fetched with the `fetch_issue_thread` host tool.

## Mention trigger

`@carter-omp <directive>` in a comment, requiring BOTH authorized `sender.id`
AND an exact bot mention (token-boundary, case-insensitive;
`@carter-omp-evil` does not match). The remaining text becomes the trusted
operator directive. Control commands answered without a model turn: `status`
(answers from the DB) and `stop` (cancels the running run(s) for that same
issue). Every other directive — including `review`, `resume`, and
`release-fix` — starts a normal model run.

## Own-PR maintenance
<!-- trace:v1 id=doc.trigger-own-pr-maintenance work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0 -->

The bot's **own** open PRs are maintained automatically without a human
mention, scoped to the bot-authored PR and configured reviewers:

- Reviewer bots (`CARTER_OMP_REVIEWER_BOTS`, default `coderabbitai,sourcery-ai`)
  and authorized maintainers commenting on or reviewing the bot's PR queue
  `handle_pr_followup`.
- Failing `workflow_run.completed` events on a bot PR queue `handle_pr_followup`
  with the failed job logs; PR `synchronize`/`opened` events do the same.
- A periodic sweep checks every open bot-authored PR for merge conflicts,
  failing workflow runs, and unhandled review comments, reviews, and normal
  comments. This catches base-branch drift (GitHub sends no webhook for a
  merge conflict caused by `main` moving) and any dropped webhook.
- `handle_pr_followup` batches every pending item into one run: resolve
  conflicts against `origin/<base>`, fix failing CI at the root, address
  review/issue comments, push the PR branch, and post one summary comment.
  Inline review comments get an inline thread reply via
  `gh_reply_review_comment`, which also resolves that thread; already-addressed
  open threads can be resolved with `gh_resolve_review_thread`. Addressed items
  are ledgered so the same comment/run cannot re-trigger.

## What does NOT trigger

Issue opened/reopened, foreign PR opened/reopened/ready_for_review/synchronized,
assigning a *human*, `unassigned`, unlabeled comments, foreign-PR comments
without mention, unconfigured reviewer bots, unrelated workflow runs — all
`state=skipped` (`explicit_trigger_required`, `mention_required`,
`assignee_not_bot`, etc.) with no model invocation.

## Routing table

| Event | Strict behavior |
|---|---|
| `issues.opened/reopened` | index only, skip |
| `issues.labeled` (trigger, authorized) | queue `triage_issue`/resume |
| `issues.assigned` (bot assignee, authorized) | queue `triage_issue`/resume |
| `issue_comment.created` (mention, authorized) | queue `handle_comment`/bootstrap |
| `pull_request.opened/reopened/ready_for_review` | index only, skip |
| `pull_request.labeled` (trigger, authorized) | queue `review_pr` (or resume bot PR) |
| `pull_request.assigned` (bot assignee, authorized) | queue `review_pr` (or resume bot PR) |
| `pull_request_review_comment.created` (mention, authorized) | queue `handle_review`/review-only |
| `pull_request.closed` / `issues.closed` | deterministic cleanup, no model |
| `workflow_run.completed` | skip unless it is a failing run on the bot's own PR → `handle_pr_followup` (release repair still via explicit `@carter-omp release-fix` only) |
| `issue_comment.created` / `pull_request_review_comment.created` on bot PR by reviewer bot or authorized maintainer | queue `handle_pr_followup` (mentions keep directive handling) |
| `pull_request_review.submitted` on bot PR by reviewer bot or authorized maintainer | queue `handle_pr_followup` |
| `pull_request.opened/reopened/synchronize/ready_for_review/edited` on bot PR | queue `handle_pr_followup` (no-op if nothing pending) |
| own-PR periodic sweep | queue `handle_pr_followup` for conflicts, failing CI, and unhandled review/conversation items |
