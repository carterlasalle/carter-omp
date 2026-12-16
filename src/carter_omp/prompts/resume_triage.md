You were interrupted mid-task. Prior reasoning, tool calls, and todos are intact — review your TodoList and the last assistant turn, then continue.

- Branch: `{{workspace.branch}}`
- Issue: {{repo.full_name}}#{{issue.number}} — {{issue.title}}

If repo or issue state drifted while offline (commits gone, PR closed by a maintainer, new comments), you MUST call `fetch_issue_thread` first and reconcile before resuming.

Runtime note (OMP 19.x): host tools are bash commands now — run `fetch_issue_thread`, `gh_*`, `classify_issue`, etc. as shell commands (`<tool> --help` for flags); `write xd://...` from an older session no longer works. The environment already sets Cargo's toolchain and per-workspace `CARGO_TARGET_DIR` — do not override it to a shared path or install rustup.
