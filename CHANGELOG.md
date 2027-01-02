# trace:exempt reason=prose-docs-no-behavior

# Changelog
<!-- trace:v1 id=doc.changelog-2 work=WORK-CO-Q8Z1HJJJ -->

<!-- trace:v1 id=doc.changelog work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-XM327PK3 -->

All notable changes to this project. Format follows Keep a Changelog;
versions are `Unreleased` until the first tagged release.

## [Unreleased]
<!-- trace:v1 id=doc.changelog-unreleased work=WORK-CO-Q8Z1HJJJ -->

### Added

- **Inline review replies and thread resolution.** `gh_reply_review_comment` replies inside an inline PR review comment's thread using comment id and then resolves that thread through GitHub GraphQL; `gh_resolve_review_thread` resolves an open thread by id. Both are available on inbound PR threads with `comment` capability, are enforced through the proxy with PR membership and run-token checks, and are required in PR follow-up and inline-review prompts instead of substituting a top-level PR comment.

- **PR follow-up dispatch recovery, merge-method selection, and GitHub outbound guards.**
  - `pr_followup_dispatches` is now consulted by the collector: a watcher ignores claimed items, a retrying delivery includes only its own claims, and a crash-recovery path detects a terminal action recorded after claim to finalize without rerunning; mid-turn crashes resume with an explicit resume note instead of redelivering the full event. Exhausted crash-retry events release their claims.
  - `gh_merge_pr` now picks the merge method from repo allowed methods (`CARTER_OMP_PR_MERGE_METHOD`, default auto) or an explicit `merge_method`, refuses disallowed methods, and omits the method on merge-queue branches so the queue can choose.
  - Conversation/handling guards added to issue-comment, kickoff, and directive prompts (in addition to PR follow-up/review prompts and the global rules).
  - Outbound GitHub text is scrubbed of token formats and configured secret env values before posting, with GitHub 65,536-char body / 256-char title limits enforced on comments, PRs, issues, reviews, duplicate-close, and needs-info comments.

- **Full-state own-PR follow-up tracker.** The own-PR watcher derives work from fresh GitHub state rather than trusting webhooks alone: check-run signatures include the head SHA and debounce failures; human review/comment feedback batches for 120s while bot inline review comments dispatch immediately; bot issue comments and review summaries are ignored; edited resolved comments still requeue; conflict/behind/missing-required-check states are deduped per head; queue enter/remove transitions and unresolved-thread reminders (12h, exponential backoff to 7d) are tracked; merge-ready requires a human approval at the current head, green checks, no unresolved threads, and a clean base state, with a fresh re-snapshot before dispatch. Durable observations and per-item dispatch claims (`pr_followup_observations`, `pr_followup_dispatches`) are written at turn start and released on failure. Applies `CARTER_OMP_PR_CI_DEBOUNCE_SECONDS`, `CARTER_OMP_PR_FEEDBACK_BATCH_SECONDS`, `CARTER_OMP_PR_MISSING_CHECK_SECONDS`, `CARTER_OMP_PR_OPEN_THREAD_NUDGE_SECONDS`, `CARTER_OMP_PR_OPEN_THREAD_NUDGE_CAP_SECONDS`, and `CARTER_OMP_PR_MERGE_READY_ENABLED`.
- **Gated `gh_merge_pr` host tool + proxy route.** Only own-PR follow-up runs receive the `merge_pr` capability. The host re-verifies the exact head SHA, human approval at head, all non-skipped checks terminal green, required checks present, no unresolved threads, and clean merge state; GitHub's own merge rules run last. Required checks can never be skipped; `skip_optional_checks` is explicit and refuses required or unknown check names. New proxy/client reads cover check runs, required checks, review threads, and merge queue entries.
- **Per-run rules artifact and fresh resume injection.** A dedicated `prompts/rules.md` is rendered on every launch/resume, written atomically to the workspace context directory as `RULES.md`, and appended fresh to the system prompt so new capabilities and rule fixes reach resumed sessions. OMP still runs with cwd inside the repository, so the repo is never polluted with a `.omp/RULES.md`; repository `AGENTS.md`/rules stay repository data only and cannot change permissions or credentials.
- **GitHub-aware prompt and voice contract.** Own-PR follow-up prompts include the recent human conversation (with promise/handling guards), explicit criteria for which review comments are actionable, event-specific procedures, and `record_solution` capture for reusable human review rules. Review prompts include recent conversation and decision criteria. The system prompt now carries a GitHub voice/comment discipline block (point first, no filler/emoji, one comments-per-turn, no replies to bot summaries or unaddressed discussion, no unverified claims). Inbound thread rendering marks edited comments and preserves review/review-thread context.

- **Every commit the bot makes credits the human as a co-author.** A
  `commit-msg` hook in the shared clone appends
  `Co-authored-by: Carter Lasalle <carterlasalle@gmail.com>` to any commit that
  does not already carry it, so GitHub shows them as a co-author on the PR. The
  hook is idempotent and never fails a commit, and covers every worktree of a
  repo (hooks live in the pool's shared git dir). A repo whose own
  `core.hooksPath` (husky, lefthook) replaces our hook is covered by the same
  instruction in the system prompt instead. Configure with
  `CARTER_OMP_GIT_COAUTHOR`; empty disables both.

- `report_pain_point`: any authorized run can now file the friction it hits in
  *the harness itself* — a host tool rejecting a valid call, an error message
  pointing at the wrong cause, a gate blocking work for the wrong reason, a run
  losing an hour to infrastructure. The report becomes a tracked issue on
  `CARTER_OMP_SELF_REPORT_REPO` (default `carterlasalle/carter-omp`), labelled
  `bot-report` plus the deployment's trigger label, over the new
  `POST /gh/v1/self-report` proxy route. Dedupe is two-layered: the
  orchestrator records `(sha256(title) → issue)` in `self_reports` and appends
  straight to that issue, falling back to an exact-title match on the
  `[bot-report]` marker over open issues. GitHub's issue *list* needs ~5s to
  show a just-created issue (measured: invisible at +0/+1/+3s, visible at +6s),
  so a list-only check filed a duplicate for every back-to-back report. The
  destination comes from proxy config and the provenance from the run token, so
  a report can never be redirected or misattributed. New capability
  `report_upstream` (granted to issue, review and release runs), new
  `CARTER_OMP_SELF_REPORT_REPO` knob (empty disables the tool), and prompt
  guidance to report instead of vanishing into a silent `abort_task`.

- A filed report is **worked immediately**: the tool queues the fix run itself
  (`CARTER_OMP_SELF_REPORT_DISPATCH`, default on) because the router ignores
  bot-authored events by design. Enqueuing needed the missing half of host-
  queued work: `enqueue_manual_triage` now synthesizes the `manual_cli`
  TriggerContext that routing would otherwise have produced, so a queued run
  gets a run token and can actually push/open its PR — before this, manual
  triage in orchestrator mode carried no trigger and every proxy write 401'd.
  Disabled or same-repo reports are never auto-dispatched (no recursion).

- Console **System** view (4th rail entry, dead-letter badge): spend for
  today/7 days/all-time (runs, fallback share, cost, cache cost, token
  breakdown), the live queue with each event's next attempt, dead letters with
  their burned retry budget, the last 12 runs with model/duration/cost/tokens,
  and per-repo issue-index freshness. Backed by a `system` block in
  `/api/status`; runtime now also reports owners, installation ids, model pool
  and fallback chain.

- Per-run telemetry: the worker writes model, fallback model, duration, cost,
  cache cost and token counts onto the event row on both success and failure
  (`cost_usd`-carrying rows are what the spend aggregates and the footer read).

- `carter-omp add-org <owner>`: onboards another account/org in one step —
  prints the App's install link, resolves the new installation id (App JWT,
  `/orgs/<org>/installation` then `/users/<login>/installation`), and appends it
  to `CARTER_OMP_GITHUB_INSTALLATION_ID` + `CARTER_OMP_REPO_OWNERS` in `.env`.
  Idempotent, comment-preserving, `--dry-run` supported.

- Multi-organization support: `CARTER_OMP_GITHUB_INSTALLATION_ID` takes a
  comma-separated list of installation ids and `CARTER_OMP_REPO_OWNERS` already
  took a list of owners, so one deployment serves several accounts/orgs. The
  proxy resolves each repo's installation from the repo
  (`AppTokenProvider.installation_for_repo`) instead of assuming a single
  configured one, and the issue index + dashboard picker now follow owner scope
  instead of the exact allowlist.

- Initial extraction of `carter-omp` from `can1357/oh-my-pi` `python/robomp`
  (see `docs/upstream.md`).
- Explicit-trigger authorization model: strict label/mention triggers keyed on
  immutable GitHub user/repo IDs, `TriggerContext`, capability-bound host tools.
- GitHub App authentication with per-run capability tokens at the proxy.
- Standalone Yarn dashboard (no monorepo `catalog:` deps).
- Pinned prebuilt OMP binary in Docker (no monorepo mount, no `curl | sh`).
- CI: Python (ruff + pytest), web (lint/typecheck/test/build), Docker build.
- Docs: `architecture.md`, `security.md`, `setup.md`, `triggers.md`,
  `github-app.md`, `upstream.md`, `upstream-parity.md`, `agent-notes.md`.
- Baseline: `CONTRIBUTING.md`, `SECURITY.md`, Dependabot, CodeQL, secret scan.
- Cross-provider model fallback: `CARTER_OMP_FALLBACK_MODEL` is a
  comma-separated chain rendered into a per-run `omp --config` overlay
  (`retry.fallbackChains.default`), so a dead or quota-exhausted primary
  provider degrades to the chain (e.g. OpenRouter) instead of failing the run.
- Pickup acknowledgement: the bot reacts 👀 to the triggering comment, or to
  the issue itself for label triggers, through the per-run capability token.
- Triggers carry the whole comment thread inline by default: label/assign runs
  (`triage_issue`) and mention runs (`handle_comment`) now embed the issue body
  and every comment chronologically instead of relying on the agent to call
  `fetch_issue_thread`. Mention runs drop the comment that triggered them (it is
  quoted separately); PR runs already inlined their thread.
- Assignment trigger: an authorized sender assigning **the bot itself**
  (`issues.assigned` / `pull_request.assigned`) queues the same work a label
  would. Gated like the label — authorized `sender.id`, installation, repo
  scope — and off-switchable with `CARTER_OMP_ASSIGN_TRIGGERS`. Assigning a
  human never triggers, and neither does `unassigned`.

### Fixed
- **Slot-side npm and corepack caches are provisioned before the workspace chown.**
  `_provision_runtime_dirs` created `.omp-xdg/cache/bun-install` but not
  `corepack` or `npm`, so `_prepare_slot_runtime_env` created those later from
  the root orchestrator process — after `_chown_workspace` — leaving them
  root-owned. A slot-run `npx` (the `sentry` MCP server) then died with
  `EACCES … mkdir .omp-xdg/cache/npm/_cacache` and the server stayed
  disconnected at startup (carter-omp#147). Both cache roots are now created in
  the pre-chown sweep alongside `bun-install`, and runtime provisioning replaces
  planted non-directories (including symlinks) before creating each path so
  writes cannot escape the workspace chown.
- **Queued events waiting for a concurrency slot no longer report as running.** The dispatcher now acquires a slot before claiming the next event, so slot-waiting rows stay `queued` with `started_at` unset and do not appear in `running_events`; `started_at` marks actual execution. Stopping the pool interrupts a slot wait immediately.
- **Adopted review branches no longer trip the push identity gate on the inherited PR history.** The gate (and the co-author-trailer normalizer) excluded only commits reachable from an `origin/*` ref, but an adopted PR head can live on no such ref — a fork head arrives via `FETCH_HEAD` only, a same-repo head whose branch was since deleted is pruned away — so all of the human-authored base landed in the identity scan and the run was told to `amend --reset-author` work it must not rewrite (`mockingbird#413`: four author commits listed, run stalled, maintainer pushed by hand). `adopt_review_workspace` now records the inherited head in local-only `refs/carter-omp/base/<branch>` (moved on re-adoption, never pushed — the push refspec ships just the branch), and the unpushed range anchors there when it still ancestors `HEAD`, falling back to the remote-reachability form otherwise. Fixes #61.

- **Review-workspace adoption no longer depends on `git switch -B`.** The
  container git answers that flag with `unknown switch 'B'`, so every
  `adopt_review_workspace` died before the run could push anything
  (`alert3d#1` sat `queued` on its third attempt with exactly that error).
  Same create-or-reset semantics via `git checkout -B`, which that git has
  accepted since 1.7. Sole `switch` call site in the tree — audited, no
  siblings.
- **A maintainer-directed run on someone else's PR can now push.** The proxy's
  push gate only accepted `carter-omp/*`, while `handle_pr_conversation` puts a
  maintainer-authorized run directly on the PR's own head branch — the gate
  exact-matched the branch on the HMAC-signed run token and then 403'd it as
  outside the namespace, twice in the observed run. The gate now also accepts
  the exact branch pinned on the run's token; unpinned foreign branches
  (including an attacker's `main`) still 403.

- **Bot-message footers now carry the run id.** The model/duration/cost footer
  on comments, PR bodies, and review bodies appends `run \`<id>\`` when the
  worker threads the trigger's id into `RunStats`, so a message maps to exactly
  one run's logs.
- **Slot-side tool caches no longer target the read-only template home.**
  `HOME` for a run is the staged agent home, owned `root:root` — deliberately
  read-only — and tools that ignore `XDG_*` hard-code `$HOME`: `corepack` died
  with `EACCES … mkdir '/srv/agent-home/.cache/node/corepack/v1'` and npm writes
  `~/.npm` the same way. The slot env now sets `COREPACK_HOME` and
  `NPM_CONFIG_CACHE` to workspace-private caches, alongside the existing
  `XDG_*`/`BUN_INSTALL_CACHE_DIR` overlay, so a slot-uid run can resolve the
  package-manager version a repo pins instead of failing on its first write.

- **`corepack enable` can no longer fail a run.** Enabling corepack writes shims
  into `/usr/local/bin`, which is root-owned, so a run executing as its slot uid
  got `EACCES: permission denied, symlink '…/pnpm.js' -> '/usr/local/bin/pnpm'`
  and then spent minutes working around it — `autolight#7` did, right before it
  died on the torn-frame bug. The image enables corepack at build time and now
  ships a shim on the *agent's* PATH (`/opt/agent-bin`, not writable by a run)
  that turns `corepack enable` and `corepack install -g` into a no-op with an
  explanation, while every other subcommand still reaches the real binary. The
  orchestrator and repo tooling never see the shim.

- **A frame torn in transit no longer kills the run (`omp-rpc` client).** The
  child's stdout was parsed one line at a time and a single frame that arrived
  split — a raw control character inside a string, so the line ends mid-value —
  raised `Failed to decode RPC output … Unterminated string starting at: line 1
  column N` and took the whole run down with it. Live runs hit this repeatedly
  (both of `carterlasalle/autolight#7`'s, once while diagnosing an unrelated
  `yarn install` EACCES), and it predates every other fix here. The reader now
  glues a torn frame back together (bounded to 8 lines / 1 MiB, then it raises
  with the frame's head *and* tail) and parses with `strict=False`, so a raw
  control character inside a string is accepted rather than fatal. A frame still
  incomplete when the stream ends is still reported, so a truncated or non-JSON
  child stays loud instead of silently dropping work.

- **The sandbox ships a working tool set, not the bare minimum.** `corepack` was
  present but never enabled, so a yarn- or pnpm-pinned repo's own gate died with
  `yarn: command not found` (exit 127) *before* the pre-publish check could run —
  autolight#7's finished fix sat on a branch with no PR for exactly that reason.
  The runtime stage now enables corepack (so `yarn workspaces foreach` and
  `pnpm -r` work in a repo that pins either, at the version it pins) and adds the
  utilities and build tooling a repo's scripts assume: `jq`, `ripgrep`, `procps`
  and `psmisc` (`ps`/`pgrep` were missing), `tree`, `file`, `make`, `g++`,
  `pkg-config` (native builds and `node-gyp`), `openssl`, `shellcheck`, `xz`,
  `zip`, and `git-lfs`. Anything a repo's *language* tooling needs beyond this,
  it installs itself as the slot user; anything system-level that is still
  missing becomes a `report_pain_point` rather than a silent gate failure.

- **A stranded run is re-dispatched instead of sitting there forever.**
  `CARTER_OMP_EVENT_MAX_RETRIES` retries *inside* one delivery; once that budget
  is spent the event is terminal and nothing re-dispatched the issue, so a 402
  credit exhaustion left `carterlasalle/autolight#4` in `reproducing` with no
  queued event and no signal at all for hours. A sweeper now re-queues such an
  issue (in-flight state, no queued/running event, newest event failed at the
  retry cap) with the failed delivery's own payload, so it dispatches the same
  routed task and resumes the same workspace. Bounded by
  `CARTER_OMP_REDISPATCH_MAX_PER_ISSUE` (default 1); past the cap the issue is
  marked `abandoned`, so a permanently-failing issue settles visibly instead of
  being retried forever. `CARTER_OMP_REDISPATCH_INTERVAL_SECONDS` (default 300)
  tunes the sweep, 0 disables it.
- **A review worktree can be refreshed when the slot uid differs from the pool's
  owner.** The probe that resolves the fetched PR head runs inside the shared
  pool, which is owned by root while the slot runs as `omp-N`, and the
  `safe.directory` overlay named only the worktree — git refused it with
  `detected dubious ownership in repository at .../_pool/<repo>`, so the review
  never started. The overlay now names every directory the command resolves.

- **The agent's browser daemon can start (carter-omp#41).** `browser.open` from
  `eval` failed with `Shared browser daemon unavailable (broker start or
  Chromium launch failed)`: Chromium resolved (the cache download ran), but
  every launch died with `SIGTRAP` before it wrote a profile. The daemon child
  inherits the run env, whose `HOME` is the read-only `root:root` agent-home
  template, and no `XDG_CONFIG_HOME` was set — so Chromium's config write hit a
  root-owned directory it cannot create in. The slot env now points
  `XDG_CONFIG_HOME` at the slot-owned `.omp-xdg/config` (created by
  `_provision_runtime_dirs` and `_prepare_slot_runtime_env` alongside the
  existing data/state/cache XDG dirs), which is what lets Chromium start; the
  same redirect fixes any other XDG-aware child (`fontconfig`, `git config
  --global`). No browser binary is bundled and `OMP_FORBIDDEN_BUILTINS` is
  unchanged: a repo still fetches the browser its suite pins.

- The CI coverage gate can fail the job again. The step that runs
  `--cov-fail-under=70` ended in `|| true`, so a run at 7.04 % coverage printed
  `FAIL Required test coverage of 70% not reached` and the job still exited 0:
  the threshold was decorative, and a regression below 70 % would have shipped
  green. The step now propagates pytest's exit status, and
  `tests/test_deploy_contract.py` fails if any coverage threshold is masked
  again.
- **Pre-publish gates can run a Node-pinned repo's suite (#34).** The runtime
  image shipped Bun but no Node, and `bun run <script>` delegates a
  node-shebang `.bin` entrypoint to the `node` on `PATH` only when there is one
  — without one Bun silently substitutes its own runtime, which aborts
  Node-internals tooling at load. A Jest repo therefore reported
  `Tests: 0 total` with `TypeError: Attempted to assign to readonly property`
  from `jest-runtime/build/index.js`, so `bun check` / `bun run test` could
  never pass for any diff and every push fell back to `skip_checks`. The image
  now installs a checksum-verified Node 24.21.0 (x64/arm64) next to Bun, so the
  repo's scripts run under Node while Bun remains the installer/runner.
- A repo's own browser suite can run: the runtime image now ships the Chromium
  shared libraries (`libglib2.0-0t64`, `libnss3`, `libatk*`, `libcups2t64`,
  `libgbm1`, `libpango`, `libcairo`, `libasound2t64`, …) needed by a Playwright
  browser. Without them `npx playwright install chromium` downloaded a browser
  that died at launch with `libglib-2.0.so.0: cannot open shared object file`,
  and `playwright install-deps` cannot help: the slot uid has no root
  (carter-omp#40). Debian trixie renamed several of these to `*t64` — the
  pre-trixie names do not resolve there. No tool is added and no browser is
  bundled: OMP's own `browser`/`computer` built-ins stay forbidden
  (`OMP_FORBIDDEN_BUILTINS`), and a repo fetches the browser its suite pins.

- Workflow-file pushes fail with a named cause instead of a raw remote refusal.
  GitHub rejects any App-token push touching `.github/workflows/` unless the
  installation carries the `Workflows` permission (carter-omp#30), and the
  rejection arrived after the commit was made, mid-delivery. The proxy now
  detects workflow paths in the outgoing commits and refuses *before* relaying
  (`Repository permissions -> Workflows: Read and write`, then approve on each
  installation); the push tools translate the same words if it slips through,
  and the agent prompt says to land the rest of the change plus
  `report_pain_point` — never to delete CI steps to route around it.

- An authorized `assigned` trigger (`issues.assigned` / `pull_request.assigned`)
  is no longer queued and then dropped: `WorkerPool._dispatch` re-derived the task
  from `(event, action)` and had no `assigned` branch, so the delivery no-op'd
  and was recorded `done`. The webhook now stores the task `route` assigned on
  the queued event and dispatch runs that task; the same change fixes
  `pull_request_review_comment.created` on a non-bot PR (routed to `review_pr`,
  previously run as `handle_review`) (#9).

- **Trigger label is consumed through the run-scoped client (#15).** After a
  successful label-triggered run, `_consume_trigger_label` called
  `inputs.github` — the shared HMAC-only client — instead of the run-token
  client on `bindings.github`. Every proxy label endpoint requires a run token,
  so the `remove_issue_label`/`add_issue_labels` calls answered 401 and the
  failure was swallowed at DEBUG: the one-shot trigger label stayed on the
  issue, and re-applying it (the documented re-trigger) fired no `labeled`
  event. The function now takes `bindings` and uses `bindings.github`, and logs
  failures at WARNING.
- Run-token clients no longer collapse to the 10 s connect timeout (#16).
  `GitHubProxyClient.with_run_token` and `ProxyGitTransport.with_run_token`
  rebuilt their client with `timeout=self._timeout.connect`, so the per-run REST
  client's 30 s and the per-run git transport's 120 s read budgets both became
  10 s. A push the proxy needed 12 s for therefore raised `ReadTimeout` on the
  scoped transport after the proxy had already performed it, and `_post`
  re-sent the push. Both constructors now accept `float | httpx.Timeout` and
  `with_run_token` passes the whole `httpx.Timeout` through, preserving the
  configured read budget.

- **`/allow-skip-checks` now reaches the pre-publish gates.** The directive was
  parsed into the trigger (and the run token) but `worker.run_task` built
  `ToolBindings.capabilities` from the fixed `capabilities_for(task_kind)`
  profile, which never contains `SKIP_CHECKS`. Every gate tests
  `bindings.capabilities`, so on a broken default branch the operator escape
  hatch did nothing: `bun run fix` / `bun check` / `bun run test` still ran and
  refused the push. Bindings now mirror the trigger's capability set — the same
  authoritative record the run token is scoped from — falling back to the
  task-kind profile only for legacy/manual runs with no `TriggerContext`.

- Mention turns must end with a reply. `_needs_completion_reminder` only knew
  the triage, review and release task kinds, so a `handle_comment` turn had no
  terminal action at all: the 2026-10-07 run on `personal_website#64` called
  `todo`/`bash` for 84 seconds, stopped without posting anything, and the
  delivery was recorded `done` — the human saw the bot ignore them. Comment
  turns now require `gh_post_comment` (or `abort_task`), with their own
  `comment_completion_reminder` prompt.
- Restored the implementation-authorization gate on `gh_push_branch` and
  `gh_open_pr`. `_enforce_impl_authorization` was extracted with zero callers
  and without its `bug`/`documentation` exemption, so a run on any other
  classification (e.g. `enhancement`, `proposal`, `question`) could publish
  without a maintainer go-ahead, and wiring the function verbatim would have
  refused the legitimate bug/doc flow. It now guards both tools and lets the
  auto-publish classes through.

- Ported the upstream `python/robomp`/`python/omp-rpc` fixes since extraction
  (see `docs/upstream.md`): `fetch_ref`/`fetch_pr_head` backfill only the
  missing tip-tree blobs instead of re-downloading the ref's history; a
  `submit_pr_review` reached through the `eval` bridge now counts as the
  terminal action (#13583); and `RpcClient.stop()` verifies teardown and
  retains unreaped survivors so a child stuck in uninterruptible sleep stays
  observable and reapable instead of pinning its concurrency slot.
- **Run tokens follow the run (#14).** `_attach_run_token` minted the proxy
  token before the agent started, pinning the pre-classification branch and the
  originating issue number. A triage run that classified with a `branch_slug`
  (renaming `carter-omp/<hex>/issue-N` → `carter-omp/<hex>/fix-…`) could commit
  its work and then never publish it: `gh_push_branch`/`gh_open_pr` failed with
  `403 run token branch mismatch`, and review requests on the PR the run had
  just opened failed with `403 run token thread mismatch`. Three changes:
  the token carries the run's own `pull_request`; the proxy accepts any branch
  in the token's own `carter-omp/<hex>/` namespace plus both threads the run
  owns (originating issue and its PR); and `ToolBindings.refresh_run_token`
  re-mints from the live branch/PR (called by `classify_issue` after a
  sanctioned rename and by `gh_open_pr` once the PR exists). Cross-run pushes
  and other threads are still rejected.

- The dashboard bundle installs into the path the server actually mounts.
  `web/vite.config.ts` fanned the build into `src/static/`, but
  `dashboard.static_dir()` and the Docker `web-builder` stage use
  `src/carter_omp/static/`, so `yarn build` alone never reached the served
  bundle (and a stale copy sat committed under `src/static/`). The plugin now
  writes the package directory, the leftover tracked bundle is gone.

- PR review bodies now carry the same model/duration/cost footer as comments
  and PR bodies (`_footer_suffix` applied at every bot-authored surface:
  `gh_post_comment`, `gh_open_pr`, `submit_pr_review`, the review 422/500
  fallback comment, and `mark_unable_to_reproduce`). Reviews were the one
  surface the footer had missed, so they showed no cost.

- Shared git pool kept its group across slots again: the containers were
  missing `CAP_FSETID`, so `chmod 2770` silently dropped the setgid bit (exit 0,
  no bit) and every slot-created file under `/data/workspaces/_pool` inherited
  that slot's own group. One slot's `npm ci`/`bun install` running husky's
  `prepare` (`git config core.hooksPath`) rewrote the pool's `.git/config` as
  `omp-8:omp-8` and every other slot lost the repo mid-run
  (`fatal: unable to access '.git/config': Permission denied`). Added `FSETID`
  to both services and set `HUSKY=0`/`HUSKY_SKIP_INSTALL=1` for the agent, so
  lifecycle scripts cannot touch shared metadata at all.

- Dependency bootstrap now installs for **any** lockfile bun can read
  (`package-lock.json`/`yarn.lock`/`pnpm-lock.yaml`, not just `bun.lock`), using
  bun as the only installer the image ships. An npm repo used to get no install
  at all, so its own `check` script died at the first binary
  (`prettier: command not found`, exit 127) and every `gh_push_branch` was
  refused with `bun check failed before push` — the run then aborted with the
  commit stranded locally. The `bun.lock` bun writes while importing a foreign
  lockfile is removed again, so the pre-publish dirty check stays clean.
- An agent-side `abort_task` now records the delivery as **failed** with the
  agent's own reason instead of `done` (only the log line showed it). A run that
  published nothing no longer looks green in `status`/dashboards.

- Per-run proxy tokens now live as long as the run's own budget
  (`worker._run_token_ttl`: max task/release timeout + hard-stop grace + 5 min)
  instead of a fixed 600 s. Runs last 10–40 minutes, so the old TTL expired
  mid-run and every later push/comment/PR call 401'd
  (`{"detail":"missing or invalid run token"}`) — the agent's own transcript
  recorded commits finished locally with nothing published.
- `@carter-omp status?` (and `stop!`, …) now reaches the deterministic control
  path: trailing punctuation on a bare command line no longer turns a canned DB
  answer into a full model run.

- The deterministic `status` handler actually exists now — it answers from the
  issue/event rows with no model turn. Previously `_handle_control_command`
  implemented only `stop`, so `@carter-omp status` silently fell through to
  `tasks.handle_comment` and spent a full model run on the bare word. `review`,
  `resume`, and `release-fix` are no longer declared control commands either:
  they need a model run, so they are ordinary directives — the old declaration
  promised a no-model answer the queue never gave.

- `github-proxy` enforced a parallel allowlist that ignored
  `CARTER_OMP_REPO_OWNERS`, so owner-scoped repos (e.g. `mac_messages_mcp`)
  were rejected with `repo not in proxy allowlist`. Both processes now share
  one scope predicate.
- The pickup reaction was dead on arrival: it called the reaction endpoint on
  the unscoped client (HMAC only, no run token) and the resulting 401 was
  swallowed. It now runs after run-token attachment, at the single choke point
  covering issue comments, PR conversations, and label triggers.
- `@carter-omp stop` now cancels only the running run(s) for the issue it was
  posted on, and does so while that run is still in flight. It previously
  cancelled every running run in the deployment (the per-issue scope was
  discarded, `del target`) while never stopping its own issue's run — the
  durable queue refuses to claim an event whose issue already has a `running`
  row, so the stop sat `queued` until that run had finished on its own. `stop`
  is now handled deterministically at webhook ingress.
