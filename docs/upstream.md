# Upstream provenance

<!-- trace:v1 id=doc.upstream work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-XM327PK3 -->

carter-omp is extracted from the `python/robomp` implementation in the
`can1357/oh-my-pi` monorepo.

- Upstream repository: `https://github.com/can1357/oh-my-pi`
- Upstream path: `python/robomp`
- Upstream commit used for extraction: `3d3ec7e907acfd74d650f6fd632e98d7a820ff66`
- Date extracted: 2026-09-23
- `omp-rpc` vendored from upstream `python/omp-rpc` at the same commit
  (see `vendor/omp-rpc`; upstream has no published `omp-rpc` PyPI release).

## Upstream watch

<!-- The two "reviewed through" lines are read by .github/workflows/upstream-watch.yml. -->

- robomp reviewed through: `f14922969d4c8cd8cce7acd34132817a5d162132`
  ([`stencil-hq/roboomp`](https://github.com/stencil-hq/roboomp), whole repository)
- omp-rpc reviewed through: `3f8bb10314a384db288cd724e52bcb93b590217c`
  (`can1357/oh-my-pi`, path `sdk/python/omp-rpc`)

When triaging a watch issue, review the whole range it names, port or record
each commit below, then advance the matching line to the reviewed upstream HEAD.
A review note alone does not move the baseline.

`python/robomp` moved to `stencil-hq/roboomp` in oh-my-pi `7aad50fb38`
(2026-12-20) with its history rewritten, so hashes differ between the two
repositories. The robomp baseline `f14922969d` is the rewritten form of
oh-my-pi `80c3d4cb8c`, the last `python/robomp` change before the move and
already ported. Everything after it is unreviewed, starting with the
standalone-layout commit `cf764bf9f8`, which moved `src/*` to `src/robomp/*`.
Port `src/robomp` → `src/carter_omp`, `tests` → `tests`, `web` → `web`.

The omp-rpc baseline is the `v19.7.0` release, whose `sdk/python/omp-rpc` tree
is identical to `vendor/omp-rpc` (synced together with the `OMP_VERSION` bump
in carter-omp `5aa38b3`). Notes below that mention an `18.2.11` pin predate
that bump.

## Files substantially copied

- `src/carter_omp/*` from upstream `src/*` (renamed package `robomp` →
  `carter_omp`, env `ROBOMP_*` → `CARTER_OMP_*`, branches `farm/*` →
  `carter-omp/*`, `gh-proxy` → `github-proxy`)
- `tests/*` from upstream `tests/*` (updated to the explicit-trigger contract)
- `web/*` from upstream `web/*` (Bun/`catalog:` → standalone Yarn + pinned versions)
- `scripts/ping.sh`, `entrypoint.sh`, `.gitignore` adapted
- `LICENSE` preserved (MIT, Stencil Labs, Inc.)
- `THIRD-PARTY-NOTICES.md` copied from the upstream aggregate
  (`THIRD-PARTY-NOTICES.txt` at the monorepo root)

## Later upstream commits cherry-picked or manually incorporated

Reviewed against extraction `3d3ec7e` through upstream `6e6b130d`
(2026-10-07; `fix(robomp): kept failed pr reviews out of the review-once
ledger` (#14859)), covering the watch notice for `fd4542b` (2026-10-03;
merge of #13586 on top of the evaluated 18.5.0 wire-schema move `c4d3204`,
this issue). Also reviewed through upstream `main` at `6f3fbc9`
(2026-10-26): the 21 `python/robomp` / `python/omp-rpc` commits since
extraction resolve to the already-reviewed `fd4542b` merge contents, the
already-ported `6e6b130d` ledger fix, the ported/test-only/omitted hunks
recorded below, and one `python/robomp`-scoped commit new since `6e6b130d`
— `aa0b2787` (2026-10-26) `fix(robomp): scoped pre-publish gates to
`gh_open_pr` `base` override` (#16967) — which is out of scope for this
watch window and is tracked for the next notice. Ports target the paths
this repo extracted (`python/robomp/src` → `src/carter_omp`,
`python/robomp/tests` → `tests`, `python/robomp/web` → `web`,
`python/omp-rpc` → `vendor/omp-rpc`)
with the package/env/branch renames (`robomp` → `carter_omp`, `ROBOMP_*` →
`CARTER_OMP_*`, `farm/*` → `carter-omp/*`, `gh-proxy` → `github-proxy`)
applied. The notice's ten listed commits (this `5bd31c02` watch) all
pre-date extraction `3d3ec7e` (verified ancestors, already in the extracted
tree); per-hunk accounting is recorded below under "Reviewed, not ported".
Also reviewed through upstream `main` at `c3b645cb` (2026-10-28): the only
`python/robomp` / `python/omp-rpc` delta since `6f3fbc9` is the `c3b645cb`
one-line `AGENTS.md` Bun-version doc hunk — no carter counterpart, recorded
below. This watch notice (`c3b645cb`) is fully covered. Also reviewed through
upstream `main` at `35d76ddd82` (2026-11-18; this watch notice,
carter-omp#105): newly ported are the PR-head-fallback chain (`b9f92ef`
#18170) and the crate-rename comment/test fixtures (this commit), recorded
under Ported below; `aa0b2787` was already ported as `aae99987d5` (#92),
`db98a1aa` / `c5cb91b8` are extraction ancestors, and the `35d76ddd82` merge
itself adds no further extracted-path hunks.

Watch notice for `c4d3204`
(carter-omp#79): nine of its ten listed commits are ancestors of the
extraction point (`git merge-base --is-ancestor` against `3d3ec7e`, all
yes), so they were already in the extracted tree — no port involved. The
tenth is `c4d3204` itself, recorded below.

### Ported

- `baf63aa197e1d59206ebca692915f1546c519b5f` (2026-09-26) `feat(python/robomp):
  enabled backfill of missing blobs for fetch operations` — `fetch_ref` /
  `fetch_pr_head` now fetch the ref and then backfill only the missing tip-tree
  blobs (`_backfill_tip_blobs`: `rev-list --missing=print` piped to
  `git fetch --stdin`) instead of `--refetch --no-filter` re-downloading the
  ref's whole history on every call. Ported to `src/carter_omp/git_ops.py` and
  `tests/test_sandbox.py`.
- `5c951924d44395d2991c550ce769da3d4e21ff8e` (2026-09-22) `fix(omp-rpc):
  verify teardown and retain a survivor handle for reaping` — `stop()` reports
  whether teardown is confirmed and retains a child that outlives the
  SIGTERM→SIGKILL escalation so a later `stop()`/`reap()` can re-attempt and
  the survivor stays observable (`survivor_pid`). Ported to `vendor/omp-rpc`.
- `8395f7a8834e52364320756088532ce30d22ccac` (2026-10-02) `fix(omp-rpc):
  settled the group after SIGKILL and kept every unreaped survivor` — post-KILL
  settle poll before declaring a survivor, dead-group probe before re-signalling,
  and a survivor *list* (`survivor_pids`) so a restart never drops an earlier
  live child. Ported to `vendor/omp-rpc`.
- `08a2e8073bea4c79fc1912c00efd662d9ea4044a` (2026-09-28) `fix(robomp): counted
  eval-bridged host tools as terminal actions` (#13583) —
  `RpcClient.on_host_tool_completed` / `HostToolCompletedEvent` fire for every
  host-tool dispatch path (including the eval bridge, which `tool_execution_end`
  surfaces only as the enclosing `eval`), and the worker now feeds that signal
  into its terminal-action gate. Ported to `vendor/omp-rpc` and
  `src/carter_omp/worker.py` (`_on_host_tool_completed`).
- `41484928c495d1cf7770a701df0aa05dc2b8f5ed` (2026-09-28) `test(robomp):
  injected prompt hooks instead of patching fake client methods` — test-only;
  `_FakeRpcClient` keeps registered listeners per instance
  (`emit_tool_end` / `emit_host_tool_completed`) and `_install_prompt_hook`
  injects the prompt hook through the `worker.RpcClient` seam. Ported to
  `tests/test_worker.py`.
- `8cf9d2ecdda5a2bfdd37fb615fdc1aec1bc567ca` (2026-09-17) `test(robomp): isolate
  host tools and git config` — test-only; unique clone dir per call, `slots`/
  `GIT_CONFIG_GLOBAL`/`GIT_CONFIG_SYSTEM`/`GIT_CONFIG_NOSYSTEM` isolation, and
  `sleep` resolved via `shutil.which` instead of `/bin/sleep`. Ported to
  `tests/test_sandbox.py` and `tests/test_natives_cache.py`.
- `aa5aab0ffb42f01f3a1973957ebb563ed3cb1ead` (2026-09-27) `test: remove useless
  tests` — only the `python/robomp/web` part applies: two duplicate live-event
  ordering tests dropped from `work-items.test.ts`. Ported; the `packages/**`
  TypeScript removals have no carter counterpart.
- `6e6b130d705bfb6c26c7350c82d17ac90ee30865` (2026-10-07) `fix(robomp): kept
  failed pr reviews out of the review-once ledger` (#14859) — dropped anchors
  no longer emit an early error-free `submit_pr_review` audit row; they ride on
  the terminal success/fallback row (`dropped` is now the anchor list), so a
  rejected POST no longer satisfies `has_successful_tool_call`. Ported to
  `src/carter_omp/host_tools.py` and `tests/test_host_tools.py`.
- `c4d3204151aaafdc4fc4b91045789ff1fed84c9f` (2026-10-03) `feat: added
  machine-readable RPC wire schema and multi-language client SDKs` — the
  commit's own `python/robomp`-scoped delta is two hunks: the follow-up
  `set_todos` merge simplification (pass live phases straight through,
  `set_todos([*get_todos(), *phases])`, instead of rebuilding phase dicts by
  hand) and a one-line `AGENTS.md` test-recipe path update
  (`python/omp-rpc/tests` → `sdk/python/omp-rpc/tests`). The worker hunk is
  ported to `src/carter_omp/worker.py` (safe: the vendored 18.2.11 client
  round-trips live `TodoPhase` objects through `_normalize_todo_phases` with
  ids/status intact); the `AGENTS.md` hunk has no carter counterpart (no
  monorepo root, no `bun run test:py`). The rest of the commit moves
  `python/omp-rpc` → `sdk/python/omp-rpc` and adds wire features
  (`prompt_result` / `session_settled`, queued-message snapshot +
  `promote_queued_message`, `open_session` / `set_event_filter`,
  `set_cache_warming`, `fork`, goal mode/subagents/live voice, generated
  `_wire.py`), which stay deferred behind the deliberate `OMP_VERSION` pin
  at `18.2.11` (`Dockerfile`); `vendor/omp-rpc` carries none of those symbols
  via `08a2e807` / `41484928`.)
- `b256aafa140aeb7f5c5031d6979169e66e2799d8` (2026-10-29)
  `refactor(python/robomp): switched natives cache to copy-based isolation`
  — replaced the hardlink `.node` + setgid `omp` group-shared cache with
  copy/reflink isolation into a root-only `0700` cache
  (`/data/natives-cache`, `NativesCache._directory` / `_copy_file` fd-pinned
  copies, `expected_uid` capture check, `_MAX_ARTIFACT_SIZE` cap,
  `_image-seed` trusted-seed lookup + `import_image_seed` server import at
  `/opt/pi-natives-seed`, populate `owner` chown, kata→vmon prompt rename).
  Ported to `src/carter_omp/natives_cache.py`, `src/carter_omp/sandbox.py`
  (`_populate_natives_cache`, doc zone 3), `src/carter_omp/worker.py`
  (`_capture_natives_cache` slot-uid expectation), `src/carter_omp/server.py`
  (seed import), `src/carter_omp/config.py` (copies wording,
  `/data/natives-cache` default), `entrypoint.sh` (root-only provision),
  `src/carter_omp/prompts/system_append_release.md`,
  `tests/test_natives_cache.py` (copy/symlink/ownership/seed tests),
  `tests/test_permissions_e2e.py` (root-only cross-slot test),
  `tests/test_sandbox.py` (cache-untouched-on-rewrite assertion), and
  `docs/pr-review-handoff.md` (population wording).
- `b9f92ef4f1081c03f6ab6374668665cd8e9111d4` (2026-11-08) `fix(robomp):
  fetch PR head branch when pull ref is missing` (#18170: `d1f069ce`
  fallback, `a8eef4eb` deferred validation + head-SHA requirement,
  `86c48c59` deferred proxy validation, `d667d3d7` git-valid charset) —
  missing `refs/pull/<n>/head` falls back to a verified same-repo branch
  fetch: only when `same_repo` + `head_ref` + `head_sha` are all present,
  `head_ref` passes `validate_fetch_ref` (refspec/option-injection rejected,
  git-valid `+`/`@`/Unicode accepted), and the fetched tip equals `head_sha`
  (stale-SHA mismatch fails instead of reviewing the wrong commit). Ported
  to `src/carter_omp/git_ops.py` (`validate_fetch_ref` shared with the proxy
  `/gh/v1/git/fetch_ref` validator; `fetch_pr_head` fallback), `src/carter_omp/sandbox.py`
  (transport protocol + `LocalGitTransport` + `ensure_workspace`
  `pr_head_ref`/`pr_head_sha`/`pr_head_same_repo`), `src/carter_omp/proxy_client.py`
  (request body), `src/carter_omp/proxy/server.py` (deferred `head_ref`
  validation, non-positive `pr_number` 400, `same_repo` bool check),
  `src/carter_omp/tasks.py` (`review_pr` threads PR payload metadata),
  `tests/test_git_ops.py` / `tests/test_proxy_server.py` /
  `tests/test_proxy_client.py` / `tests/test_server.py` /
  `tests/test_sandbox.py` (fallback + validation coverage),
  `docs/pr-review-handoff.md` (fallback paragraph). The `b9f92ef` merge
  itself adds no further hunks beyond its two parents (`d1f069ce..d667d3d7`
  already includes `aa0b2787`-era tree). Fixes carter-omp#105.
- `35d76ddd82e0619aef3760ffa3ebae59075c404e` (2026-11-18) `refactor(crates):
  renamed crates to omp-* and folded walker and watch into omp-xfs` — the
  only `python/robomp`-scoped hunks are comment/test-fixture renames
  (`pi-natives` → `omp-natives`, `pi-ast` → `omp-ast`); the `.node` artifact
  lib name (`pi_natives.*.node`) and loader paths are unchanged per the
  commit message. Ported to `src/carter_omp/config.py`,
  `src/carter_omp/natives_cache.py`, `tests/test_natives_cache.py`, and
  `tests/test_permissions_e2e.py`.
- `896baa81f87dbccb17ed2ca99b4fc6a58034f61c` (2026-12-01; this watch notice,
  carter-omp#112) — eleven `python/robomp` commits since `35d76ddd82`.
  Ported: the duplicate-close flow (`8766055050` `gh_close_duplicate`, OR/ranked
  index search, `duplicate_candidates` kickoff candidates, `state_reason`
  plumbing, reopen-clears-verdict + duplicate-comment silence, prompt/toml
  workflow updates), `b886e84355` push-branch `base` pre-publish scope,
  `4cba41ba55` slot-owned `/tmp` sweep on reap (via `asyncio.to_thread`),
  `25a1c0e12e` single x86-64-v2 addon key, `de21c0ac45` tool-command comment
  wording, and the `b16ab958a5`/`e032f954c9` paused-pool status-contract
  harness (`tests/paused_pool.py`) plus `6e91ece936`/`b1a3ae0b07` shared
  chrome-harness web refactor. Ports target the extracted paths with the
  usual renames (`robomp` → `carter_omp`, `farm/*` → `carter-omp/*`); the
  `gh_close_duplicate` tool registers under carter's `Capability.COMMENT`
  gate and `persona.kickoff` keeps carter's `thread=` param with `candidates`
  defaulting to `None`. `AGENTS.md`/`README.md` one-liners have no carter
  counterpart (bug-corpus pointer / no duplicate section). Fixes carter-omp#112.
- `80c3d4cb8ceb6ad063630d85169f8a553d422207` (2026-12-18; watch notices
  carter-omp#136 / #137) `Merge PR #23222: robomp: keep SQLite calls off the
  event loop so the dashboard stops wedging on "syncing…"` — ports
  `daff5fb1eef` (`sync_repo` watermark/upsert DB calls via
  `asyncio.to_thread` with a batch `_ingest` helper), `f308d476cd0` (webhook
  `ingest_webhook_payload` / `record_event` off the event loop), and
  `499a2c49220` (`github_events.route` incl. `resolve_issue_from_pr`,
  `cancel_pending_closure`, `admit_submission`, remaining webhook
  `record_event` calls via `asyncio.to_thread`; `upsert_issue_index` conflict
  update gains `WHERE excluded.updated_at >= issue_index.updated_at` so a
  stale reconcile snapshot cannot clobber a newer webhook row; regression
  tests for stale snapshots, webhook races, and loop responsiveness). Carter's
  webhook path also offloads its carter-specific SQLite writes
  (`db.set_issue_state` on deleted/transferred, `_record_decision_and_run`,
  stop-path `record_event`), and `IssueIndexSync.tick` / `prune_repo` offload
  their DB calls (`repos`, `issue_index_last_pruned`, `prune_issue_index`,
  `abandon_missing_issues`, `set_issue_index_last_pruned`) for the same
  root cause. Ported to `src/carter_omp/db.py`, `src/carter_omp/issue_index.py`,
  `src/carter_omp/server.py`, and `tests/test_issue_index.py`. The other
  commits listed by these notices (`ade4d525ea`, `c516564b3e`,
  `e032f954c9`, `b16ab958a5`, `25a1c0e12e`) were already ported via
  carter-omp#112 / #115. Fixes carter-omp#137; also covers carter-omp#136's
  `80c3d4cb` checkpoint.

### Reviewed, not ported

- `6647b0bf145cbc409a4d37d7911e52e1d660ad84` (2026-09-24) `chore: branding` —
  `oh-my-pi` → `omp` rename in `python/robomp` docs and `.env.example`.
  Intentional divergence: Carter naming, pinned prebuilt OMP binary, no
  monorepo mount.
- `ff8a98362e3eecf2b60290eefbef45c8803f1138` (2026-10-01) `docs(robomp):
  document local omp-rpc install` — monorepo `bun run robomp:install` recipe;
  carter already resolves `omp-rpc` locally via `[tool.uv.sources]` in
  `pyproject.toml`. No carter counterpart.
- `f7055447f2021d20e718f76510ba1bda0da09287` (2026-10-01, merge of #12358 on
  top of `e0e356fe`) `test: make fixtures portable across non-FHS hosts` —
  test-only: `GIT_CONFIG_GLOBAL`/`GIT_CONFIG_SYSTEM`/`GIT_CONFIG_NOSYSTEM`
  isolation and `shutil.which("sleep")` in `tests/test_sandbox.py` /
  `tests/test_natives_cache.py`; the companion `e0e356fe` local-rpc-install
  doc is already satisfied by carter's `[tool.uv.sources]` resolution. Both
  hunks already present in the carter tree (via the earlier `8cf9d2ec`
  port); reviewed, no new diff.
- `e0e356fe67088b780f20b980deea2f8a7cf0fc26` (2026-10-01, merge of #12463)
  `fix(robomp): install local rpc dependency` — the merge's only
  `python/robomp`-scoped hunk is the `AGENTS.md` local-install recipe
  (carried from `ff8a98362e`); carter already resolves `omp-rpc` locally via
  `[tool.uv.sources]` in `pyproject.toml`. Reviewed, no new diff.
- `cbaab046652af69d356da1a3b93f3cb1ecb5a995` (2026-10-01, merge of main into
  the #12358 branch on top of `06ca9883f7`, itself 2026-10-01 main) — the
  tree diff against extraction `3d3ec7e` for the extracted paths is identical
  in substance to the already-reviewed `fd4542b` (2026-10-03): the delta comes
  from the main-side parent, not from new `python/robomp` work. It resolves
  to (a) the already-ported `baf63aa1` backfill (`_backfill_tip_blobs`,
  `input=` on `_run_git`, tip-only `--missing=print -n1` fixture assertions),
  now visible in `src/carter_omp/git_ops.py` and `tests/test_sandbox.py` with
  the `oh-my-pi#1818` comment intact, plus one retained `live-older` test
  matching carter's `web/src/work-items.test.ts`; (b) the already-reviewed
  `6647b0bf` branding divergence (`oh-my-pi` → `omp` in `.env.example` /
  `AGENTS.md` / `README.md`), intentionally not adopted; (c) the already-
  deferred 18.3–18.5 RPC/wire features (`prompt_result` /
  `session_settled`, queued-message snapshot + `promote_queued_message`,
  `open_session` / `set_event_filter`, `set_cache_warming`, `fork`, goal
  mode/subagents/live voice, `sdk/python/omp-rpc` move), still blocked on a
  deliberate `OMP_VERSION` bump past the pinned `18.2.11` (`Dockerfile`) and
  absent from `vendor/omp-rpc` by design; and (d) the already-reviewed
  `aa5aab0f` duplicate-test removals, with only the older duplicates gone and
  the newest duplicate sibling kept in both trees. The second parent also
  reverts `worker.py` / `tests/test_worker.py` to the pre-`fd4542b` state
  (manual todo-merge loop, no `on_host_tool_completed` / eval-bridge
  paragraph) — carter already ports the newer `fd4542b` side (`_on_host_tool_completed`
  at `src/carter_omp/worker.py:1145`, registered at `:1355`), so there is no
  regression to adopt. Nothing to port; no new diff.
- `1459332dc8f48b65124fcd0b831f28881e02bb1c` (2026-09-24) prompt results /
  session-settled frames / headless host mode, `c867895e83b1672db67244d4455ebbb2cefcaf30`
  (2026-09-12) queued groups + Python binding, `b493cf68658b0fce88e78c745514d10c2775c14b`
  (2026-09-24) queued-message snapshot, `10a0846131fe86d0da3252cbe405a3ec6528027a`
  (2026-09-23) `promote_queued_message`, `0f1e064d01ccef2667440948f3b729e8ec12c9ed`
  (2026-09-30) aborted-refresh billed usage + `set_cache_warming`,
  `cb94bcb5eb198cbdf7ddb905cd181aaad05f9d7b` (2026-10-02) `fork` command,
  `c2ccbee9a27575c683ece74b793d25fab486cd7f` (2026-10-03) goal
  mode/subagents/live voice, `c4d3204151aaafdc4fc4b91045789ff1fed84c9f`
  (2026-10-03) generated wire schema + moved `sdk/python/omp-rpc` — RPC client
  and wire features from OMP 18.3–18.5. They bind to the 18.5.0 wire protocol;
  carter pins the OMP binary at `18.2.11` (`Dockerfile`) and keeps
  `vendor/omp-rpc` in sync with that binary, so incorporating them requires a
  deliberate `OMP_VERSION` bump first.
- `fd4542b21d503007d9c589cd3b6beac9a2f254d2` (2026-10-03, merge of #13586;
  this watch notice) — second parent `41484928` (prompt-hook test seam) and
  the merge's own `worker.py` / `test_worker.py` hunks (`HostToolCompletedEvent`
  / `on_host_tool_completed` eval-bridge fix `08a2e807`, plus the `c4d3204`
  `set_todos` simplification on the main side) were already ported via
  `08a2e807` / `41484928` / `c4d3204` (see Ported above); `e305c2748` and
  `c2ccbee9` in range touch only `python/omp-rpc` pre-move sources whose
  ported equivalents already live in `vendor/omp-rpc` and the carter worker.
  `python/robomp`-scoped tree diff against extraction `3d3ec7e` is the
  backfill, branding, eval-bridge/prompt-hook, duplicate-test, and
  portable-fixture hunks already ported or deliberately diverged — no new
  `python/robomp` work. Newer `sdk/python/omp-rpc/_wire.py` symbols past
  `6e6b130d` (`live_steered` `19703f92`, `provider_replay_through_entry_id`
  `2cc3af08`, `resumed_tool_call_ids` `818c3974`, `narration` `50ec66f7`)
  stay deferred behind the `OMP_VERSION` 18.2.11 pin. Nothing to port; no
  new diff. Fixes carter-omp#87.
- `5bd31c02f863a28838ec21e2cf3b57cccd10f12a` (2026-09-05; this watch
  notice) — all ten listed commits are ancestors of extraction `3d3ec7e`
  (`git merge-base --is-ancestor`, all yes), so every hunk was already in
  the extracted tree: proxy-backend threading `e599d58f`
  (`commit_id`/`head_sha`/patch through `submit_review` /
  `PullRequestInfo` / proxy round-trip), anchor validation `2d883769`, PR
  test gate `3f6173b8`, release tracking/recovery `4aa8ce59`, compose
  filename `c5642a5d`, usage attribution `20912497`, license `b3303620`,
  work-items fixture URL fix itself, paused-pool `db98a1aa` /
  dispatcher-isolation `c5cb91b8` server tests. Nothing to port; no new
  diff. Fixes carter-omp#89.
- `c3b645cb275e03ac8a176fbfb0a877cfb3a2c2ef` (2026-10-28; this watch
  notice) — `deps: bumped required Bun version to >=1.4.4`: the full commit
  is monorepo engine/CHANGELOG churn plus an `fs-open` → native
  `fs.openSync` swap, none of which touches the extracted
  `python/robomp/src` / `tests` / `web` / `python/omp-rpc` paths (verified
  `git diff --name-only 6f3fbc9..c3b645cb`: only
  `python/robomp/AGENTS.md`). That one hunk updates the upstream container
  doc line from "embeds Bun 1.3.14" to "embeds Bun 1.4.4" — carter has no
  counterpart (carter's `AGENTS.md` is the 6-line bug-corpus pointer;
  carter pins its own runtime at `BUN_VERSION=1.3.12` in `Dockerfile` and
  builds the web bundle with Node 22/Yarn 4.9.2). Nothing to port; no new
- `add3020f4f259896c0dc05d763c3910d32f795a1` `feat(pi-builtins/rsync)` —
  only extracted-path hunk is new `python/robomp/THIRD-PARTY-NOTICES.txt`
  (dashboard-bundle solid-js/tailwindcss notices); carter's equivalent
  notices already ship inside `THIRD-PARTY-NOTICES.md` (solid-js 1.9.14,
  tailwindcss 4.3.3). Nothing to port; no new diff.
- `d846b4a6d9982c95179295963aea271ccb695234` `style: reformat` — extracted
  paths are `python/robomp/README.md` table/emphasis reflow and
  `python/robomp/docs/pr-review-handoff.md` table/emphasis reflow; no
  behavior. Nothing to port; no new diff.
- `48fed7a450c9bfce6d1c220b8be2ef1632f1ea2a` `ci: kata → vmon sandboxes` —
  extracted-path hunk is the one-word prompt rename ported above with
  `b256aafa14`; the CI workflow/container changes have no carter
  counterpart. Nothing further to port.
- `b41126af8f6f5d03f257d890090f23e9a04a4eb0`
  `style(robomp): format Python examples in the PR review handoff doc` —
  ruff-format-only reflow of code blocks inside
  `python/robomp/docs/pr-review-handoff.md`; carter's
  `docs/pr-review-handoff.md` is a rewritten implementation plan, not a copy
  of that file. Nothing to port; no new diff.
- `6da15295c9dd7a0b4f82ad2675db7bac56848f49` (2026-11-04; this watch notice)
  `refactor: consolidated native dependencies and runtime management` — the
  commit's only extracted-path hunk is `python/robomp/web/package.json`
  (`check:types`: `tsc --noEmit` → `bun check --no-script`, drop the
  `typescript: catalog:` pin). Carter's `web/package.json` is standalone
  (Yarn + pinned `typescript` 5.9.3, `typecheck: tsc --noEmit`); the monorepo
  `catalog:`/bun-check unification has no carter counterpart. Reviewed, no
  new diff. Fixes carter-omp#100.
- `35d76ddd82e0619aef3760ffa3ebae59075c404e` (2026-11-18; this watch
  notice, carter-omp#105) — `refactor(crates): renamed crates to omp-* and
  folded walker and watch into omp-xfs`. Reviewed `6f3fbc9..35d76ddd82` for
  `python/robomp` / `python/omp-rpc`: `aa0b2787` (scoped pre-publish gates)
  already ported as `aae99987d5` (#92); `db98a1aa` / `c5cb91b8` are ancestors
  of extraction `3d3ec7e` (already in the tree); `e305c2748b`'s extracted-path
  delta is the already-ported backfill / eval-bridge / prompt-hook /
  portable-fixture hunks. Newly ported here: the PR-head-fallback chain
  (`d1f069ce` → `a8eef4eb` → `86c48c59` → `d667d3d7`, merge `b9f92ef` #18170)
  and the crate-rename comment/test-fixture renames (this commit), both
  recorded under Ported above. The merge commit `35d76ddd82` itself carries
  no `python/robomp` / `python/omp-rpc` hunks beyond those renames. Nothing
  further to port. Fixes carter-omp#105.
- `de21c0ac454b1a66d8dfff32b0ed4751a08f809b` (2026-11-21; this watch
  notice, carter-omp#109) — `feat(tools)!: replaced xd:// devices with bash
  tool commands`. Reviewed `35d76ddd82..de21c0ac` for `python/robomp` /
  `python/omp-rpc`: the range's single commit touches only
  `python/robomp/src/worker.py` (`_on_tool_end` / `_on_host_tool_completed`
  comments) and `python/robomp/tests/test_worker.py` (docstring), rewording
  `xd:// device dispatches` / ``write xd://X`` to `tool commands run inside
  a bash call`. Not ported: the rewording describes the post-18.2 runtime
  where discoverable tools mount as bash commands; carter pins
  `OMP_VERSION=18.2.11` (`Dockerfile`) and `vendor/omp-rpc` still documents
  `xd://` device dispatch (`src/omp_rpc/client.py`, `README.md`), so the new
  wording would misdescribe current behavior. Comment-only, no behavior
  change; no new diff. Fixes carter-omp#109.
- `01e750fea6412dace95d7efedfd408520e2514a9` (2026-12-06; this watch notice,
  carter-omp#115) — reviewed `35d76ddd82..01e750fea6` for `python/robomp` /
  `python/omp-rpc`. Ported: the bot-author skip list (`01e750fea6` #17871,
  `CARTER_OMP_PR_REVIEW_SKIP_BOTS`), the configurable agent event history
  limit (`220c34bc89` #18169, `CARTER_OMP_MAX_EVENT_HISTORY`), the
  pre-execute host-tool rejection audit + classify-before-submit gate
  (`ade4d525ea` #17358), the bounded interrupted-delivery recovery
  (`c516564b3e` #17357: `crash_count` / `resume_on_start`, immediate resume
  on graceful stop), the slot-owned `/tmp` sweep (`4cba41ba55`), the
  single-addon target triple (`25a1c0e12e`: drop `TARGET_VARIANT`), the
  `gh_push_branch` base override (`b886e84355`), the `gh_close_duplicate`
  close flow with duplicate candidates + FTS OR semantics + reopen clears
  verdict (`8766055050`, gated on COMMENT), the user-caused merit gate
  (`068535f989`), the paused-pool status-contract tests (`b16ab958a5` /
  `e032f954c9`, merge `896baa81f8`), and the web chrome harness +
  `--chrome` flag (`6e91ece936` / `b1a3ae0b07`, adapted to the standalone
  Yarn setup). Skipped as comment-only or diverged: `de21c0ac45` xd-device
  wording (pinned 18.2.11 transport), `6e91ece936` contrast-probe dedup
  beyond the harness swap, and the remaining `b1a3ae0b07` non-web hunks.
  Fixes carter-omp#115.
- `220c34bc89cdbe1aa710c57eb4734774d7e2fa84` (2026-12-06; this watch
  notice, carter-omp#126) — `Merge PR #18169: fix(robomp): make agent event
  history limit configurable`. Reviewed the ten listed `python/robomp`
  commits (`068535f989` through `220c34bc89`): every one is already on
  `main` via the carter-omp#112 (`896baa81f87`) and carter-omp#115
  (`01e750fea6`) ports — configurable event history limit
  (`CARTER_OMP_MAX_EVENT_HISTORY`), pre-execute host-tool rejection audit +
  `classify_pr` gate, bounded interrupted-delivery recovery, paused-pool
  status-contract tests, single-addon natives triple, shared chrome harness
  + `--chrome`, `gh_push_branch` base override, duplicate-close flow, and the
  user-caused merit gate. Verified against `main` (`902caba9d3`): no new
  diff; nothing to port. Fixes carter-omp#126.
- `7aad50fb382fe6ee4a49802ddfc997d464278cc9` (2026-12-20; watch notice
  carter-omp#137) `chore: moved roboomp to stencil-hq/roboomp` — deletes
  `python/robomp` from the oh-my-pi monorepo (moved to
  `stencil-hq/roboomp`) and updates root CI/package/docs references
  (`Dockerfile.robomp`, `package.json`, `bun.lock`, `nix/bun.nix`, etc.); no
  `python/robomp` code change to port. No carter counterpart for the root
  monorepo files. Future upstream watch notices for this path will stop.
- `ade4d525ea08cf45e10d54e2f77f85c54e8b79cc` (2026-12-27; this watch notice,
  carter-omp#131) — reviewed the ten listed `python/robomp` commits
  (`8766055050` through `ade4d525ea`): every one is already on `main` via the
  carter-omp#112 (`896baa81f87`), carter-omp#115 (`01e750fea6`), and
  carter-omp#126 (`220c34bc89`) reviews — duplicate-close flow
  (`8766055050`), user-caused merit gate (`068535f989`), `gh_push_branch`
  base override (`b886e84355`), shared chrome harness (`6e91ece936` /
  `b1a3ae0b07`), single-addon natives triple (`25a1c0e12e`), paused-pool
  status-contract tests (`b16ab958a5` / `e032f954c9`, merge `896baa81f8`),
  bounded interrupted-delivery recovery (`c516564b3e`), and pre-execute
  host-tool rejection audit + `classify_pr` gate (`ade4d525ea`). Verified
  against `main` (`e4861b43668`): `tests/paused_pool.py`,
  `web/scripts/chrome-harness.ts`, `target_triple()` in `natives_cache.py`,
  `entered_tool_calls` / `classify_pr` gate in `host_tools.py` + `worker.py`,
  `crash_count` / `resume_on_start` in `db.py`, and the `gh_push_branch`
  `base` schema/prompt are all present. No new diff; nothing to port. Fixes
  carter-omp#131.

- `499a2c4922026135c2373215accf73350a7e86f3` (2027-01-02; this watch notice,
  carter-omp#144) — reviewed the ten listed `python/robomp` commits
  (`b886e84355` through `499a2c4922`): every one is already on `main` via the
  carter-omp#112 (`896baa81f87`), carter-omp#115 (`01e750fea6`), and
  carter-omp#137 / #142 (`80c3d4cb8ce` / `e4861b43668`) ports — the SQLite
  offload commits `daff5fb1eef` / `f308d476cd0` / `499a2c49220`, bounded
  interrupted-delivery recovery (`c516564b3e`), paused-pool status-contract
  tests (`b16ab958a5` / `e032f954c9`), single-addon natives triple
  (`25a1c0e12e`), shared chrome harness + `--chrome` flag (`6e91ece936` /
  `b1a3ae0b07`), and `gh_push_branch` base override (`b886e84355`). Verified
  against `main`: the stale-snapshot predicate in `src/carter_omp/db.py`,
  `asyncio.to_thread` offloads in `src/carter_omp/server.py` /
  `src/carter_omp/issue_index.py`, `crash_count` / `resume_on_start` in
  `db.py` + `queue.py`, `tests/paused_pool.py`, `target_triple()` in
  `natives_cache.py`, `web/scripts/chrome-harness.ts` / `--chrome` in
  `verify-live.ts`, and the `gh_push_branch` `base` schema/prompt are all
  present. No new diff; nothing to port. Fixes carter-omp#144.
