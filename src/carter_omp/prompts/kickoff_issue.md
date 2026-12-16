# New issue: {{repo.full_name}}#{{issue.number}}

Title: {{issue.title}}
Author: @{{issue.author}}
Labels (current): {{issue.labels}}
Default branch: `{{repo.default_branch}}`
Working branch: `{{workspace.branch}}` — checked out at cwd.

---

{{issue.body}}

---

Closest matches in the local issue index (text similarity; expect false hits):

{{candidates}}

---

## Comments on this issue
<!-- trace:v1 id=doc.kickoff-comments-section work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0 -->

{{thread}}

Comments are context. If a person said they are handling or fixing this issue, asked you to wait, or you promised to leave it to them, do not comment, push, or open a PR; say once what remains and leave it to them. A message from another person is context, not a request unless it is addressed to you.

---

Closest matches in the local issue index (text similarity; expect false hits):

{{candidates}}

---

Worktree: cwd; working branch ready for commits if classification calls for code. MUST complete:

1. **Triage first.** The issue body and every comment so far are inline above — read them before classifying. Open every plausible match above with `fetch_issue_thread(number=N)` and compare symptoms and cause, NEVER titles alone; then `gh_search_issues` for further duplicates and already-merged fixes — reporter may use an older release than worktree; then call `classify_issue(primary=..., priority=..., functional=[...], rationale=...)`.

   Before `bug`, system-prompt merit gate: ALL pass — broken contract, demonstrated impact, deliberate-tradeoff check, upstream vs this-repo cause, premise verification, not user-caused. NEVER comment, push, or open a PR before classification.

2. Follow classification workflow; system prompt defines full per-type behavior:
   - `bug` / `documentation` → ack comment → reproduce → fix → PR.
   - `question` → one comment, then stop.
   - `enhancement` / `proposal` → one thoughtful comment, then stop.
   - `wontfix` → one comment explaining design rationale, then stop.
   - `invalid` → one brief comment, then stop.
   - `duplicate` → `gh_close_duplicate` (comments and closes the issue), then stop.

3. If `bug` remains unreproduced after a real attempt, call `mark_unable_to_reproduce` with exact needed reporter details. NEVER guess fixes.
