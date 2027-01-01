"""FastAPI receiver for GitHub webhooks."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from fastapi import Body, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from carter_omp import github_events, issue_index
from carter_omp.autoclose import AutocloseScheduler
from carter_omp.config import Settings, get_settings
from carter_omp.dashboard import render_index, static_dir, tail_jsonl
from carter_omp.db import (
    INACTIVE_EVENT_STATES,
    Database,
    ReleaseRow,
    get_database,
    iso_seconds_ago,
)
from carter_omp.db import (
    issue_key as make_issue_key,
)
from carter_omp.github_backend import GitHubBackend
from carter_omp.github_client import GitHubError, IssueSummary
from carter_omp.github_events import RouteDecision
from carter_omp.issue_index import IssueIndexSync
from carter_omp.manual_triage import (
    InvalidIssueRef,
    ManualTriageConflict,
    ManualTriageError,
    enqueue_manual_triage,
    parse_issue_ref,
)
from carter_omp.natives_cache import NativesCache
from carter_omp.proxy_client import GitHubProxyClient, ProxyGitTransport
from carter_omp.queue import WorkerPool, _control_command, cancel_running_for_issue
from carter_omp.sandbox import SandboxManager

log = logging.getLogger(__name__)


class _AppPool(Protocol):
    async def start(self) -> None: ...

    async def stop(self, *, drain_timeout: float = 25.0, kill_timeout: float = 5.0) -> None: ...

    def wake(self) -> None: ...

    async def cancel_event(self, delivery_id: str) -> bool: ...

    async def inflight_snapshot(self) -> list[str]: ...


class _PoolFactory(Protocol):
    def __call__(
        self,
        settings: Settings,
        db: Database,
        github: GitHubBackend,
        sandbox: SandboxManager,
        git_transport: ProxyGitTransport,
    ) -> _AppPool: ...


def _release_payload(row: ReleaseRow) -> dict[str, Any]:
    return {
        "key": row.key,
        "repo": row.repo,
        "tag": row.tag,
        "version": row.version,
        "state": row.state,
        "current_sha": row.current_sha,
        "last_failed_sha": row.last_failed_sha,
        "rounds": row.rounds,
        "last_error": row.last_error,
        "session_dir": row.session_dir,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


@dataclass(slots=True)
class _IssueBrowseCacheEntry:
    repos: tuple[str, ...]
    issues: list[IssueSummary]
    errors: list[dict[str, str]]
    fetched_at: float


# trace:v1 id=impl.issue-browse-cache work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
class _IssueBrowseCache:
    """In-process cache for the dashboard's GitHub issue browser.

    The browse panel is a convenience picker. It should not hit GitHub's
    `/issues` endpoint on every browser reload because that endpoint returns PRs
    mixed into the issue list. Webhooks keep warmed entries fresh; the dashboard
    Refresh button can still force a live pull when an operator wants one.
    """

    def __init__(self) -> None:
        self._entries: dict[tuple[str, int, tuple[str, ...]], _IssueBrowseCacheEntry] = {}
        self._lock = asyncio.Lock()

    async def get_or_fetch(
        self,
        *,
        state: str,
        limit: int,
        repos: tuple[str, ...],
        force: bool,
        fetch: Callable[[], Awaitable[tuple[list[IssueSummary], list[dict[str, str]]]]],
    ) -> tuple[_IssueBrowseCacheEntry, bool]:
        key = (state, limit, repos)
        async with self._lock:
            if not force and (entry := self._entries.get(key)) is not None:
                return entry, True

        issues, errors = await fetch()
        issues.sort(key=lambda s: s.updated_at, reverse=True)
        entry = _IssueBrowseCacheEntry(
            repos=repos,
            issues=issues[:limit],
            errors=errors,
            fetched_at=time.time(),
        )
        async with self._lock:
            if not force and (current := self._entries.get(key)) is not None:
                return current, True
            self._entries[key] = entry
            return entry, False

    # trace:v1 id=impl.issue-browse-cache-apply-webhook work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    async def apply_webhook(
        self,
        *,
        event_type: str,
        payload: Mapping[str, Any],
        in_scope: Callable[[str], bool],
    ) -> None:
        mutation = _issue_cache_mutation(event_type, payload, in_scope)
        if mutation is None:
            return
        repo, number, summary = mutation
        async with self._lock:
            for (state, limit, repos), entry in self._entries.items():
                if repo not in repos:
                    continue
                entry.issues = [item for item in entry.issues if not (item.repo == repo and item.number == number)]
                if summary is not None and _cache_state_includes(state, summary.state):
                    entry.issues.append(summary)
                    entry.issues.sort(key=lambda s: s.updated_at, reverse=True)
                    del entry.issues[limit:]


def _cache_state_includes(cache_state: str, issue_state: str) -> bool:
    return cache_state == "all" or issue_state == cache_state


def _repo_full_name(payload: Mapping[str, Any]) -> str | None:
    repo = payload.get("repository")
    if isinstance(repo, Mapping):
        full_name = repo.get("full_name")
        if isinstance(full_name, str) and full_name:
            return full_name
    return None


def _label_names(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(label.get("name") or "") if isinstance(label, Mapping) else str(label) for label in raw)


def _issue_summary_from_payload(repo: str, issue: Mapping[str, Any]) -> IssueSummary | None:
    number = issue.get("number")
    if not isinstance(number, int):
        return None
    user = issue.get("user")
    state = str(issue.get("state") or "open").lower()
    if state not in {"open", "closed"}:
        state = "open"
    comments = issue.get("comments")
    if not isinstance(comments, int):
        comments = 0
    return IssueSummary(
        repo=repo,
        number=number,
        title=str(issue.get("title") or ""),
        state=state,
        author=str(user.get("login") or "") if isinstance(user, Mapping) else "",
        labels=_label_names(issue.get("labels")),
        comments=comments,
        updated_at=str(issue.get("updated_at") or issue.get("created_at") or ""),
        created_at=str(issue.get("created_at") or ""),
        html_url=str(issue.get("html_url") or f"https://github.com/{repo}/issues/{number}"),
    )


# trace:v1 id=impl.issue-cache-mutation work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def _issue_cache_mutation(
    event_type: str,
    payload: Mapping[str, Any],
    in_scope: Callable[[str], bool],
) -> tuple[str, int, IssueSummary | None] | None:
    if event_type not in {"issues", "issue_comment"}:
        return None
    repo = _repo_full_name(payload)
    if repo is None or not in_scope(repo):
        return None
    issue = payload.get("issue")
    if not isinstance(issue, Mapping):
        return None
    number = issue.get("number")
    if not isinstance(number, int):
        return None
    if "pull_request" in issue:
        return repo, number, None
    if str(payload.get("action") or "") == "deleted":
        return repo, number, None
    summary = _issue_summary_from_payload(repo, issue)
    if summary is None:
        return None
    return repo, number, summary


def _issue_browse_payload(
    *,
    entry: _IssueBrowseCacheEntry,
    cache_hit: bool,
    processed_keys: frozenset[str],
) -> dict[str, Any]:
    return {
        "issues": [
            {
                "repo": s.repo,
                "number": s.number,
                "title": s.title,
                "state": s.state,
                "author": s.author,
                "labels": list(s.labels),
                "comments": s.comments,
                "updated_at": s.updated_at,
                "created_at": s.created_at,
                "html_url": s.html_url,
                "processed": make_issue_key(s.repo, s.number) in processed_keys,
            }
            for s in entry.issues
        ],
        "errors": [dict(error) for error in entry.errors],
        "repos": list(entry.repos),
        "cache": {"hit": cache_hit, "fetched_at": entry.fetched_at},
    }


def _require_proxy_mode(cfg: Settings) -> tuple[str, bytes]:
    if cfg.github_token is not None:
        raise SystemExit(
            "carter_omp orchestrator refuses to start with GITHUB_TOKEN set in env. "
            "The PAT must live only in the github-proxy container."
        )
    if cfg.github_proxy_url is None or cfg.github_proxy_hmac_key is None:
        raise SystemExit(
            "carter_omp orchestrator requires CARTER_OMP_GH_PROXY_URL and "
            "CARTER_OMP_GH_PROXY_HMAC_KEY (run github-proxy in a sibling container)."
        )
    return cfg.github_proxy_url, cfg.github_proxy_hmac_key.get_secret_value().encode("utf-8")


def _record_decision_and_run(
    db: Database,
    event_type: str,
    payload: Mapping[str, Any],
    delivery_id: str,
    decision: RouteDecision,
) -> None:
    """Persist the authorization decision and, when queued, the run record.

    Every event — including rejected ones — is recorded without invoking
    the model. The run row answers who/what/why/capabilities for the audit log.
    """
    from carter_omp.capabilities import POLICY_VERSION

    action = str(payload.get("action") or "")
    authz = decision.authz
    actor = authz.actor if authz is not None else None
    repo = payload.get("repository")
    repo_id = repo.get("id") if isinstance(repo, Mapping) else None
    db.record_authorization_decision(
        delivery_id=delivery_id,
        repo_id=repo_id if isinstance(repo_id, int) and not isinstance(repo_id, bool) else None,
        actor_id=actor.id if actor is not None else None,
        actor_login=actor.login if actor is not None else None,
        event_type=event_type,
        action=action,
        trigger_kind=authz.trigger_kind if authz is not None else None,
        authorized=bool(authz.authorized) if authz is not None else bool(decision.should_queue),
        reason=decision.reason,
        policy_version=POLICY_VERSION,
    )
    trigger = decision.trigger
    if trigger is not None and decision.should_queue:
        db.record_run(
            run_id=trigger.run_id,
            delivery_id=delivery_id,
            repo_id=trigger.repository_id,
            repo=trigger.repository_full_name,
            issue_number=trigger.issue_number,
            pr_number=trigger.pull_request_number,
            actor_id=trigger.actor_id,
            actor_login=trigger.actor_login,
            trigger_kind=trigger.trigger_kind,
            trigger_object_id=trigger.trigger_object_id,
            trigger_value=trigger.trigger_value,
            policy_version=trigger.policy_version,
            capabilities_json=json.dumps(sorted(c.value for c in trigger.capabilities)),
            authorized_at=trigger.authorized_at.isoformat(),
        )


def _build_orchestrator(cfg: Settings) -> tuple[GitHubBackend, ProxyGitTransport]:
    base_url, key = _require_proxy_mode(cfg)
    github = GitHubProxyClient(base_url=base_url, hmac_key=key)
    transport = ProxyGitTransport(
        base_url=base_url,
        hmac_key=key,
        backfill_timeout=cfg.github_proxy_git_backfill_timeout_seconds + 30.0,
    )
    return github, transport


def _build_worker_pool(
    settings: Settings,
    db: Database,
    github: GitHubBackend,
    sandbox: SandboxManager,
    git_transport: ProxyGitTransport,
) -> WorkerPool:
    return WorkerPool(
        settings=settings,
        db=db,
        github=github,
        sandbox=sandbox,
        git_transport=git_transport,
    )


# trace:v1 id=impl.server-build-state work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _build_state(settings: Settings, pool_factory: _PoolFactory) -> dict[str, Any]:
    db = get_database(settings.sqlite_path)
    github, git_transport = _build_orchestrator(settings)
    natives_cache: NativesCache | None = None
    if settings.natives_cache_enabled:
        natives_cache = NativesCache(
            settings.natives_cache_root,
            max_entries_per_repo=settings.natives_cache_max_entries_per_repo,
            max_bytes=settings.natives_cache_max_bytes,
        )
        seed_dir = Path("/opt/pi-natives-seed")
        if seed_dir.is_dir():
            natives_cache.import_image_seed(seed_dir)
    sandbox = SandboxManager(
        settings.workspace_root,
        transport=git_transport,
        natives_cache=natives_cache,
        coauthor=settings.git_coauthor,
    )
    pool = pool_factory(settings, db, github, sandbox, git_transport)
    autoclose = AutocloseScheduler(settings=settings, db=db, github=github)
    index_sync = IssueIndexSync(settings=settings, db=db, github=github)
    return {
        "settings": settings,
        "db": db,
        "github": github,
        "git_transport": git_transport,
        "sandbox": sandbox,
        "natives_cache": natives_cache,
        "pool": pool,
        "issue_browse_cache": _IssueBrowseCache(),
        "autoclose": autoclose,
        "issue_index_sync": index_sync,
    }


# trace:v1 id=impl.server-store-routed-task work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def _store_routed_payload(payload: dict[str, Any], decision: RouteDecision) -> dict[str, Any]:
    """Stamp the routing decision into the payload the durable queue stores.

    Directive + trigger metadata travel with the payload so the queue (and any
    replay) carries the authorization forward — replays reuse the original
    trigger context and never re-authorize against mutable issue state. The
    routed task is stamped for the same reason and because the queue dispatches
    on it instead of re-deriving `(event, action)`: the two mappings had drifted
    and dropped the authorized `assigned` trigger as a no-op.
    """
    stamped = dict(payload)
    if decision.directive:
        stamped["_carter_omp_directive"] = {
            "body": decision.directive_body,
            "author": decision.directive_author,
            "pragmas": [list(item) for item in decision.directive_pragmas],
            "authorizes_impl": decision.directive_authorizes_impl,
        }
    if decision.trigger is not None:
        stamped["_carter_omp_trigger"] = decision.trigger.to_record()
    if decision.should_queue and decision.task is not None:
        stamped["_carter_omp_task"] = decision.task
    return stamped


# trace:v1 id=impl.server-repo-owner-scope work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def create_app(settings: Settings | None = None, *, pool_factory: _PoolFactory = _build_worker_pool) -> FastAPI:
    """Build the FastAPI app, optionally using an injected worker-pool factory."""

    # trace:v1 id=impl.server-lifespan work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        cfg = settings or get_settings()
        cfg.ensure_paths()
        app.state.bag = _build_state(cfg, pool_factory)
        app.state.bag["started_at"] = time.time()
        pool: _AppPool = app.state.bag["pool"]
        await pool.start()
        autoclose: AutocloseScheduler = app.state.bag["autoclose"]
        await autoclose.start()
        index_sync: IssueIndexSync = app.state.bag["issue_index_sync"]
        await index_sync.start()
        try:
            yield
        finally:
            await index_sync.stop()
            await autoclose.stop()
            await pool.stop(
                drain_timeout=cfg.shutdown_drain_timeout_seconds,
                kill_timeout=cfg.shutdown_kill_timeout_seconds,
            )

    app = FastAPI(title="carter_omp", version="0.1.0", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> dict[str, str]:
        pool = request.app.state.bag.get("pool")
        if pool is None:
            raise HTTPException(503, "not initialized")
        return {"status": "ready"}

    # trace:v1 id=impl.server-webhook work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    @app.post("/webhook/github")
    async def webhook(
        request: Request,
        x_github_event: str = Header(..., alias="X-GitHub-Event"),
        x_github_delivery: str = Header(..., alias="X-GitHub-Delivery"),
        x_hub_signature_256: str | None = Header(None, alias="X-Hub-Signature-256"),
    ) -> JSONResponse:
        bag = request.app.state.bag
        cfg: Settings = bag["settings"]
        body = await request.body()
        if not github_events.verify_signature(
            cfg.github_webhook_secret.get_secret_value(),
            body,
            x_hub_signature_256,
        ):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature")
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"invalid json: {exc}") from exc

        db: Database = bag["db"]
        issue_cache: _IssueBrowseCache = bag["issue_browse_cache"]
        await issue_cache.apply_webhook(
            event_type=x_github_event,
            payload=payload,
            in_scope=cfg.allows,
        )
        # Keep the local search index fresh from every delivery that carries an
        # issue/PR object — including ones the router will skip. `cfg.allows`
        # (not the exact allowlist) so owner-scoped repos get indexed too.
        if x_github_event in ("issues", "issue_comment") or x_github_event.startswith("pull_request"):
            repo_full = str((payload.get("repository") or {}).get("full_name") or "")
            if repo_full and cfg.allows(repo_full):
                try:
                    await asyncio.to_thread(issue_index.ingest_webhook_payload, db, repo_full, x_github_event, payload)
                except Exception:
                    log.exception("issue index webhook ingest failed", extra={"repo": repo_full})

        # A deleted/transferred issue is settled work: without this the console
        # keeps listing it as an active work item long after GitHub dropped it.
        if x_github_event == "issues" and str(payload.get("action") or "") in ("deleted", "transferred"):
            issue_obj = payload.get("issue")
            repo_full = str((payload.get("repository") or {}).get("full_name") or "")
            number = issue_obj.get("number") if isinstance(issue_obj, Mapping) else None
            if repo_full and isinstance(number, int):
                await asyncio.to_thread(db.set_issue_state, make_issue_key(repo_full, number), "abandoned")

        def _resolve(repo_full: str, pr_number: int) -> str | None:
            row = db.find_issue_by_pr(repo_full, pr_number)
            return row.key if row else None

        # `route()` may invoke `resolve_issue_from_pr`, which reads the shared
        # SQLite connection (`find_issue_by_pr`) behind the blocking
        # `Database._lock`. Run the whole routing pass in a worker thread so a
        # lock held by a reconcile worker cannot stall the event loop.
        decision = await asyncio.to_thread(
            github_events.route,
            x_github_event,
            payload,
            allowlist=cfg.repo_allowlist,
            bot_login=cfg.bot_login,
            maintainers=cfg.maintainer_logins,
            reviewer_bots=cfg.reviewer_bots,
            pr_review_skip_bots=cfg.pr_review_skip_bots,
            pr_review_enabled=cfg.pr_review_enabled,
            release_sentinel_enabled=cfg.release_sentinel_enabled,
            release_commit_prefix=cfg.release_commit_prefix,
            resolve_issue_from_pr=_resolve,
            policy=cfg.trigger_policy,
            allowed_repo_ids=cfg.allowed_repo_ids or None,
            allowed_repo_owners=cfg.allowed_repo_owners or None,
            installation_ids=cfg.github_installation_ids or None,
            delivery_id=x_github_delivery,
        )

        # Auto-close cancellation hooks. A pending question-issue closure is
        # cancelled synchronously the moment any human signal arrives:
        # follow-up comment in the issue thread, or the issue being closed
        # externally. The DAO is a no-op when no row exists or it's already
        # past `pending`, so this is safe to fire on every routed event.
        if decision.issue_key:
            cancel_reason: str | None = None
            if (
                x_github_event == "issue_comment"
                and str(payload.get("action") or "") == "created"
                and "pull_request" not in (payload.get("issue") or {})
            ):
                cancel_reason = "user_replied"
            elif x_github_event == "issues" and str(payload.get("action") or "") == "closed":
                cancel_reason = "externally_closed"
            if cancel_reason is not None:
                # Same reasoning as above: the DAO takes `Database._lock`, so
                # keep it off the event loop.
                cancelled = await asyncio.to_thread(db.cancel_pending_closure, decision.issue_key, reason=cancel_reason)
                if cancelled:
                    log.info(
                        "autoclose cancelled",
                        extra={
                            "issue_key": decision.issue_key,
                            "reason": cancel_reason,
                            "event": x_github_event,
                        },
                    )

        payload = _store_routed_payload(payload, decision)

        # Authorization/run audit rows also write the shared SQLite connection;
        # keep them off the event loop like the other webhook DB calls.
        await asyncio.to_thread(_record_decision_and_run, db, x_github_event, payload, x_github_delivery, decision)

        if not decision.should_queue:
            log.info("skip", extra={"event": x_github_event, "reason": decision.reason})
            await asyncio.to_thread(
                db.record_event,
                delivery_id=x_github_delivery,
                event_type=x_github_event,
                repo=decision.repo,
                issue_key=decision.issue_key,
                payload=payload,
                state="skipped",
                last_error=decision.reason,
            )
            return JSONResponse({"delivery": x_github_delivery, "state": "skipped"}, status_code=202)

        # Deterministic control commands must not be serialised behind the run
        # they control: `claim_next_event` refuses to claim a queued event whose
        # issue already has a `running` row, so a queued `stop` could never
        # reach its own issue (and would outlive it). Act on it at ingress.
        pool: _AppPool = bag["pool"]
        if _control_command(decision.directive_body) == "stop":
            inserted = await asyncio.to_thread(
                db.record_event,
                delivery_id=x_github_delivery,
                event_type=x_github_event,
                repo=decision.repo,
                issue_key=decision.issue_key,
                payload=payload,
                state="done",
            )
            if not inserted:
                log.info("duplicate", extra={"event": x_github_event, "delivery": x_github_delivery})
                return JSONResponse({"delivery": x_github_delivery, "state": "done"}, status_code=202)
            cancelled_deliveries = await cancel_running_for_issue(
                db, pool, decision.issue_key, except_delivery=x_github_delivery
            )
            log.info(
                "stop",
                extra={
                    "event": x_github_event,
                    "delivery": x_github_delivery,
                    "key": decision.issue_key,
                    "cancelled": cancelled_deliveries,
                },
            )
            return JSONResponse(
                {"delivery": x_github_delivery, "state": "done", "cancelled": cancelled_deliveries},
                status_code=202,
            )

        # Per-user rate limiting. Lifecycle events (cleanup) carry no submitter
        # and are not gated. For everything user-driven, atomically record the
        # accepted delivery while checking the rolling window against the tier cap.
        submitter = decision.submitter
        if submitter:
            cap = github_events.rate_limit_cap(
                submitter,
                decision.association,
                unlimited=cfg.rate_limit_unlimited | cfg.maintainer_logins,
                default=cfg.rate_limit_default,
                contributor=cfg.rate_limit_contributor,
            )
            since = iso_seconds_ago(cfg.rate_limit_window_seconds)
            # `admit_submission` takes `Database._lock`; offload like the other
            # webhook DB calls so a contended lock cannot stall the loop.
            admission = await asyncio.to_thread(
                db.admit_submission,
                delivery_id=x_github_delivery,
                login=submitter,
                repo=decision.repo,
                since=since,
                cap=cap,
            )
            if not admission.accepted:
                window = int(cfg.rate_limit_window_seconds)
                reason = f"rate limit: @{submitter} has used {admission.used}/{cap} submissions in the last {window}s"
                log.info(
                    "rate_limited",
                    extra={
                        "event": x_github_event,
                        "delivery": x_github_delivery,
                        "login": submitter,
                        "association": decision.association,
                        "used": admission.used,
                        "cap": cap,
                    },
                )
                await asyncio.to_thread(
                    db.record_event,
                    delivery_id=x_github_delivery,
                    event_type=x_github_event,
                    repo=decision.repo,
                    issue_key=decision.issue_key,
                    payload=payload,
                    state="skipped",
                    last_error=reason,
                )
                return JSONResponse(
                    {"delivery": x_github_delivery, "state": "skipped", "reason": "rate_limited"},
                    status_code=202,
                )

        inserted = await asyncio.to_thread(
            db.record_event,
            delivery_id=x_github_delivery,
            event_type=x_github_event,
            repo=decision.repo,
            issue_key=decision.issue_key,
            payload=payload,
            state="queued",
        )
        if inserted:
            pool.wake()
            log.info(
                "queued", extra={"event": x_github_event, "delivery": x_github_delivery, "key": decision.issue_key}
            )
        else:
            log.info("duplicate", extra={"event": x_github_event, "delivery": x_github_delivery})
        return JSONResponse({"delivery": x_github_delivery, "state": "queued"}, status_code=202)

    @app.post("/replay")
    async def replay(
        request: Request,
        x_carter_omp_token: str | None = Header(None, alias="X-CarterOmp-Replay-Token"),
        delivery_id: str = "",
    ) -> JSONResponse:
        bag = request.app.state.bag
        cfg: Settings = bag["settings"]
        if cfg.replay_token is None:
            raise HTTPException(404, "replay disabled")
        if x_carter_omp_token != cfg.replay_token.get_secret_value():
            raise HTTPException(401, "invalid replay token")
        db: Database = bag["db"]
        row = db.get_event(delivery_id)
        if row is None:
            raise HTTPException(404, "unknown delivery")
        # Replay reuses the stored trigger context and never re-authorizes.
        # A skipped event (never authorized) stays unauthorized.
        if row.state == "skipped" or "_carter_omp_trigger" not in row.payload:
            raise HTTPException(409, f"delivery {delivery_id} was never authorized; replay refused")
        if not db.requeue_event(delivery_id, from_states=("done", "failed")):
            raise HTTPException(409, f"delivery {delivery_id} is {row.state}; only done/failed events can be replayed")
        log.info("replay", extra={"delivery": delivery_id})
        bag["pool"].wake()
        return JSONResponse({"delivery": delivery_id, "state": "queued"})

    def _require_trigger_token(cfg: Settings, token: str | None) -> None:
        if cfg.replay_token is None:
            raise HTTPException(404, "trigger disabled (set CARTER_OMP_REPLAY_TOKEN to enable)")
        if token != cfg.replay_token.get_secret_value():
            raise HTTPException(401, "invalid replay token")

    # trace:v1 id=impl.server-browse-issues work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-XM327PK3
    @app.get("/api/github/issues")
    async def api_github_issues(
        request: Request,
        state: str = "open",
        limit: int = 30,
        refresh: bool = False,
        x_carter_omp_token: str | None = Header(None, alias="X-CarterOmp-Replay-Token"),
    ) -> dict[str, Any]:
        """Browse issues across `CARTER_OMP_REPO_ALLOWLIST` for the trigger picker.

        Token-gated identically to `/api/trigger`: this can expose titles from
        private repos. Normal dashboard loads use the server cache; only cache
        misses and explicit refreshes hit GitHub.
        """
        bag = request.app.state.bag
        cfg: Settings = bag["settings"]
        _require_trigger_token(cfg, x_carter_omp_token)

        if state not in ("open", "closed", "all"):
            raise HTTPException(400, "state must be open|closed|all")
        capped = max(1, min(int(limit), 100))
        github: GitHubBackend = bag["github"]
        issue_cache: _IssueBrowseCache = bag["issue_browse_cache"]
        db: Database = bag["db"]
        # Owner scope has no enumerable repo list here, so browse the explicit
        # allowlist plus every repo the local index already knows — owner-scoped
        # repos enter it through webhook ingest. A literal `owner/*` pattern is
        # not a valid `/repos/{repo}/issues` path; it only produced a 404 row.
        repos = tuple(sorted(cfg.repo_allowlist | set(db.issue_index_repos())))
        if not repos:
            return {"issues": [], "errors": [], "repos": [], "cache": {"hit": False, "fetched_at": time.time()}}

        async def _fetch() -> tuple[list[IssueSummary], list[dict[str, str]]]:
            # Fan out across allowlisted repos; per-repo failures don't take down the panel.
            async def _one(repo: str) -> tuple[str, list[IssueSummary], str | None]:
                try:
                    items = await github.list_issues(repo, state=state, limit=capped)
                    return repo, items, None
                except Exception as exc:  # GitHubError, network, etc.
                    log.warning("list_issues failed", extra={"repo": repo, "err": str(exc)})
                    return repo, [], str(exc)

            results = await asyncio.gather(*(_one(r) for r in repos))
            merged: list[IssueSummary] = []
            errors: list[dict[str, str]] = []
            for repo, items, err in results:
                if err is not None:
                    errors.append({"repo": repo, "error": err})
                merged.extend(items)
            return merged, errors

        entry, cache_hit = await issue_cache.get_or_fetch(
            state=state,
            limit=capped,
            repos=repos,
            force=refresh,
            fetch=_fetch,
        )
        # `processed` is not cached: a freshly-triaged issue must immediately
        # disappear from the "fresh issues" filter on the next dashboard refresh.
        processed = frozenset(db.processed_issue_keys(make_issue_key(s.repo, s.number) for s in entry.issues))
        return _issue_browse_payload(entry=entry, cache_hit=cache_hit, processed_keys=processed)

    @app.post("/api/trigger")
    async def api_trigger(
        request: Request,
        payload: dict[str, Any] = Body(...),
        x_carter_omp_token: str | None = Header(None, alias="X-CarterOmp-Replay-Token"),
    ) -> JSONResponse:
        """Manually queue an issue. Modes:

        - `triage`: fetch fresh from GitHub and enqueue (or re-enqueue) as if `issues.opened`.
        - `retry`:  requeue an existing stored event. Identify it by `delivery_id` or `issue`.
        """
        bag = request.app.state.bag
        cfg: Settings = bag["settings"]
        _require_trigger_token(cfg, x_carter_omp_token)

        db: Database = bag["db"]
        github: GitHubBackend = bag["github"]
        pool: _AppPool = bag["pool"]

        mode = str(payload.get("mode") or "").strip().lower()
        if mode not in ("triage", "retry"):
            raise HTTPException(400, "mode must be 'triage' or 'retry'")

        issue_ref = payload.get("issue")
        delivery_id = payload.get("delivery_id")

        if mode == "triage":
            if not isinstance(issue_ref, str) or not issue_ref:
                raise HTTPException(400, "triage requires 'issue' = 'owner/repo#NN'")
            try:
                repo_full, number = parse_issue_ref(issue_ref)
            except InvalidIssueRef as exc:
                raise HTTPException(400, str(exc)) from exc
            if not cfg.allows(repo_full):
                raise HTTPException(403, f"{repo_full} not in CARTER_OMP_REPO_ALLOWLIST")
            try:
                delivery = await enqueue_manual_triage(
                    db=db,
                    github=github,
                    repo_full=repo_full,
                    number=number,
                )
            except ManualTriageConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except ManualTriageError as exc:
                raise HTTPException(400, str(exc)) from exc
            except GitHubError as exc:
                raise HTTPException(502, f"github error: {exc.status} {exc.message}") from exc
            pool.wake()
            log.info("manual triage", extra={"delivery": delivery, "issue": f"{repo_full}#{number}"})
            return JSONResponse(
                {"delivery": delivery, "state": "queued", "mode": "triage"},
                status_code=202,
            )

        # mode == "retry"
        if isinstance(delivery_id, str) and delivery_id:
            target = delivery_id
        elif isinstance(issue_ref, str) and issue_ref:
            try:
                repo_full, number = parse_issue_ref(issue_ref)
            except InvalidIssueRef as exc:
                raise HTTPException(400, str(exc)) from exc
            if not cfg.allows(repo_full):
                raise HTTPException(403, f"{repo_full} not in CARTER_OMP_REPO_ALLOWLIST")
            row = db.latest_event_for_issue(make_issue_key(repo_full, number))
            if row is None:
                raise HTTPException(404, f"no retryable stored event for {repo_full}#{number}")
            target = row.delivery_id
        else:
            raise HTTPException(400, "retry requires 'delivery_id' or 'issue'")

        event = db.get_event(target)
        if event is None:
            raise HTTPException(404, f"unknown delivery {target}")
        if not db.requeue_event(target, from_states=INACTIVE_EVENT_STATES):
            raise HTTPException(409, f"delivery {target} is {event.state}; only inactive events can be retried")
        pool.wake()
        log.info("manual retry", extra={"delivery": target})
        return JSONResponse(
            {"delivery": target, "state": "queued", "mode": "retry"},
            status_code=202,
        )

    @app.post("/api/cancel")
    async def api_cancel(
        request: Request,
        payload: dict[str, Any] = Body(...),
        x_carter_omp_token: str | None = Header(None, alias="X-CarterOmp-Replay-Token"),
    ) -> JSONResponse:
        """Stop a running event. The omp subprocess is killed; the row lands in
        `failed` with `cancelled by operator` as the error.
        """
        bag = request.app.state.bag
        cfg: Settings = bag["settings"]
        _require_trigger_token(cfg, x_carter_omp_token)

        delivery_id = payload.get("delivery_id")
        if not isinstance(delivery_id, str) or not delivery_id:
            raise HTTPException(400, "cancel requires 'delivery_id'")

        db: Database = bag["db"]
        event = db.get_event(delivery_id)
        if event is None:
            raise HTTPException(404, f"unknown delivery {delivery_id}")
        if event.state != "running":
            raise HTTPException(
                409, f"delivery {delivery_id} is {event.state}; only running deliveries can be cancelled"
            )

        pool: _AppPool = bag["pool"]
        fired = await pool.cancel_event(delivery_id)
        log.info(
            "manual cancel",
            extra={"delivery": delivery_id, "fired": fired, "state": event.state},
        )
        return JSONResponse(
            {"delivery": delivery_id, "fired": fired, "previous_state": event.state},
            status_code=202,
        )

    @app.get("/events")
    async def events(request: Request, limit: int = 50) -> dict[str, Any]:
        rows = request.app.state.bag["db"].list_events(limit=limit)
        return {
            "events": [
                {
                    "delivery_id": r.delivery_id,
                    "event_type": r.event_type,
                    "repo": r.repo,
                    "issue_key": r.issue_key,
                    "state": r.state,
                    "attempts": r.attempts,
                    "received_at": r.received_at,
                    "last_error": r.last_error,
                }
                for r in rows
            ]
        }

    @app.get("/issues")
    async def issues(request: Request, limit: int = 100) -> dict[str, Any]:
        rows = request.app.state.bag["db"].list_issues(limit=limit)
        return {
            "issues": [
                {
                    "key": r.key,
                    "repo": r.repo,
                    "number": r.number,
                    "branch": r.branch,
                    "pr_number": r.pr_number,
                    "state": r.state,
                    "classification": r.classification,
                    "updated_at": r.updated_at,
                }
                for r in rows
            ]
        }

    @app.get("/releases")
    async def releases(request: Request, limit: int = 50) -> dict[str, Any]:
        capped = max(1, min(int(limit), 500))
        rows = request.app.state.bag["db"].list_releases(limit=capped)
        return {"releases": [_release_payload(row) for row in rows]}

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        cfg: Settings = request.app.state.bag["settings"]
        token = cfg.replay_token.get_secret_value() if cfg.replay_token else None
        return HTMLResponse(render_index(token))

    # trace:v1 id=impl.server-api-status work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @app.get("/api/quality")
    async def api_quality(request: Request) -> dict[str, Any]:
        """Outcome-backed quality metrics (resolutions, cost per fix, rework)."""
        db: Database = request.app.state.bag["db"]
        return await asyncio.to_thread(db.quality_summary)

    @app.get("/api/runs/{delivery_id}/phases")
    async def api_run_phases(delivery_id: str, request: Request) -> dict[str, Any]:
        db: Database = request.app.state.bag["db"]
        phases = await asyncio.to_thread(db.run_phases, delivery_id)
        return {"delivery": delivery_id, "phases": phases}

    @app.get("/api/runs/{delivery_id}/events")
    async def api_run_events(delivery_id: str, request: Request) -> StreamingResponse:
        """Server-sent phase events for a live run replay."""
        db: Database = request.app.state.bag["db"]

        async def stream() -> AsyncIterator[str]:
            seen = 0
            while not await request.is_disconnected():
                phases = await asyncio.to_thread(db.run_phases, delivery_id)
                for phase in phases[seen:]:
                    yield f"data: {json.dumps(phase, separators=(',', ':'))}\n\n"
                seen = len(phases)
                await asyncio.sleep(1.0)

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/api/status")
    async def api_status(request: Request) -> dict[str, Any]:
        bag = request.app.state.bag
        cfg: Settings = bag["settings"]
        db: Database = bag["db"]
        pool: _AppPool = bag["pool"]
        started = float(bag.get("started_at") or time.time())

        # trace:v1 id=impl.server-status-collect work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
        def _collect() -> dict[str, Any]:
            # All SQLite reads run off the event loop. The dashboard polls this
            # every 3s, and the queries (200 issues + per-issue latest events +
            # state counts) can take seconds under load; doing them inline
            # would block the loop and stall every other endpoint — including
            # /healthz — which is how the dashboard ends up "never loading".
            issues_rows = db.list_issues(limit=200)
            release_rows = db.list_releases(limit=50)
            latest_events = db.latest_events_for_issues(r.key for r in issues_rows)
            events_rows = db.list_events(limit=25)

            def _authz_payload(delivery_id: str) -> dict[str, Any]:
                decision = db.get_authorization_decision(delivery_id)
                run = db.get_run_by_delivery(delivery_id)
                out: dict[str, Any] = {}
                if decision is not None:
                    out["actor_login"] = decision.get("actor_login")
                    out["actor_id"] = decision.get("actor_id")
                    out["authorized"] = bool(decision.get("authorized"))
                    out["auth_reason"] = decision.get("reason")
                    out["trigger_kind"] = decision.get("trigger_kind")
                if run is not None:
                    out["run_id"] = run.get("id")
                    out["capabilities"] = json.loads(str(run.get("capabilities_json") or "[]"))
                return out

            def _latest_event_payload(key: str) -> dict[str, Any] | None:
                latest = latest_events.get(key)
                if latest is None:
                    return None
                return {
                    "delivery_id": latest.delivery_id,
                    "event_type": latest.event_type,
                    "state": latest.state,
                    "attempts": latest.attempts,
                    "received_at": latest.received_at,
                    "last_error": latest.last_error,
                    **_authz_payload(latest.delivery_id),
                }

            # Recent events can reference issues outside the capped 200-issue
            # `issues` window above. Surface each event's current DB issue state
            # so the dashboard can suppress failures for issues that have since
            # gone terminal (merged/closed/abandoned) without a row to consult.
            # Reuse the already-loaded issue states; fall back to a per-key
            # lookup (bounded by the 25-event cap) for keys outside the window.
            issue_state_by_key: dict[str, str | None] = {r.key: r.state for r in issues_rows}

            def _recent_issue_state(issue_key: str | None) -> str | None:
                if not issue_key:
                    return None
                if issue_key not in issue_state_by_key:
                    row = db.get_issue(issue_key)
                    issue_state_by_key[issue_key] = row.state if row is not None else None
                return issue_state_by_key[issue_key]

            return {
                "event_counts": db.event_state_counts(),
                "issue_event_counts": db.latest_issue_event_state_counts(),
                "running_events": db.list_running_events(),
                "issues": [
                    {
                        "key": r.key,
                        "repo": r.repo,
                        "number": r.number,
                        "branch": r.branch,
                        "pr_number": r.pr_number,
                        "state": r.state,
                        "classification": r.classification,
                        "updated_at": r.updated_at,
                        "latest_event": _latest_event_payload(r.key),
                    }
                    for r in issues_rows
                ],
                "releases": [_release_payload(row) for row in release_rows],
                "recent_events": [
                    {
                        "delivery_id": r.delivery_id,
                        "event_type": r.event_type,
                        "repo": r.repo,
                        "issue_key": r.issue_key,
                        "state": r.state,
                        "attempts": r.attempts,
                        "received_at": r.received_at,
                        "last_error": r.last_error,
                        "issue_state": _recent_issue_state(r.issue_key),
                        **_authz_payload(r.delivery_id),
                    }
                    for r in events_rows
                ],
                # Everything the console needs beyond work items: what is
                # waiting and when it fires, what died for good, what the runs
                # cost (per model, with the fallback share), and how fresh the
                # search index is.
                "system": {
                    "queue": {
                        "pending": db.pending_events(limit=20),
                        "dead_letters": db.dead_letter_events(max_attempts=cfg.event_max_retries, limit=20),
                        "retry_budget": cfg.event_max_retries,
                    },
                    "index": db.issue_index_status(),
                    "runs": db.recent_run_telemetry(limit=12),
                    "spend": {
                        "today": db.telemetry_summary(since=iso_seconds_ago(86400)),
                        "week": db.telemetry_summary(since=iso_seconds_ago(7 * 86400)),
                        "all_time": db.telemetry_summary(),
                    },
                },
            }

        collected = await asyncio.to_thread(_collect)
        inflight = await pool.inflight_snapshot()
        return {
            "runtime": {
                "bot_login": cfg.bot_login,
                "repo_allowlist": sorted(cfg.repo_allowlist),
                "repo_owners": sorted(cfg.allowed_repo_owners),
                "installation_ids": sorted(cfg.github_installation_ids),
                "max_concurrency": cfg.max_concurrency,
                "model": cfg.model,
                "model_pool": list(cfg.model_pool),
                "fallback_models": list(cfg.fallback_models),
                "thinking_level": cfg.thinking_level,
                "trigger_mode": cfg.trigger_mode,
                "trigger_label": cfg.trigger_label,
                "issue_index_sync_seconds": cfg.issue_index_sync_seconds,
                "uptime_seconds": max(0.0, time.time() - started),
            },
            "inflight": inflight,
            **collected,
        }

    @app.get("/api/logs")
    async def api_logs(request: Request, limit: int = 400) -> dict[str, Any]:
        cfg: Settings = request.app.state.bag["settings"]
        capped = max(1, min(int(limit), 2000))
        entries = tail_jsonl(cfg.log_dir / "carter_omp.log.jsonl", limit=capped)
        return {"entries": entries, "count": len(entries), "limit": capped}

    # Mount the built dashboard bundle. The `index.html` itself is served by
    # the `@app.get("/")` handler above so the per-instance replay-token can
    # be substituted; `/static/*` carries the hashed JS/CSS produced by Vite.
    app.mount("/static", StaticFiles(directory=static_dir()), name="static")

    return app


__all__ = ["create_app"]
