"""Async worker pool draining the durable sqlite event queue."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import traceback
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from carter_omp import tasks
from carter_omp.cancellation import clear_current_event, set_current_event
from carter_omp.capabilities import POLICY_VERSION, capabilities_for
from carter_omp.config import Settings
from carter_omp.db import (
    CANCEL_REASON,
    INACTIVE_EVENT_STATES,
    REDISPATCH_PREFIX,
    Database,
    EventRow,
    IssueRow,
    IssueState,
    iso_seconds_ago,
    issue_key,
)
from carter_omp.github_backend import GitHubBackend
from carter_omp.github_client import GitHubError
from carter_omp.github_events import TriggerContext
from carter_omp.pr_followup import collect_pr_followup_work
from carter_omp.sandbox import GitTransport, SandboxManager, _reap_slot
from carter_omp.slot_pool import SlotPool

log = logging.getLogger(__name__)
_DISPATCH_TASK_NAME = "carter_omp-dispatch"


# trace:exempt reason=internal-detail
@dataclass(frozen=True, slots=True)
class _SlotLease:
    """A concurrency slot held across one event's dispatch and cleanup."""

    slot_uid: int | None = None
    semaphore: asyncio.Semaphore | None = None


# Deterministic control commands: handled without running another model turn.
# `stop` cancels via the cancellation channel; `status` answers from the DB.
# Only commands with a real deterministic handler belong here — `review`,
# `resume`, and `release-fix` are ordinary directives (model runs), so listing
# them as control commands would promise a no-model answer the queue cannot give.
_CONTROL_COMMANDS = ("status", "stop")


# trace:v1 id=impl.queue-control-command work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
def _control_command(body: str | None) -> str | None:
    """Return the control command in an authorized directive body, if any."""
    if not isinstance(body, str):
        return None
    first = body.strip().split("\n", 1)[0].strip().lower().rstrip("?!.,:;")
    return first if first in _CONTROL_COMMANDS else None


# trace:v1 id=impl.queue-control-command-dispatch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
async def _handle_control_command(pool: WorkerPool, row: EventRow) -> bool:
    """Execute deterministic control commands. Returns True if handled."""
    raw = row.payload.get("_carter_omp_directive")
    if not isinstance(raw, dict):
        return False
    body = raw.get("body")
    command = _control_command(body if isinstance(body, str) else None)
    if command is None:
        return False
    if command == "status":
        await _post_status(pool, row)
        return True
    if command == "stop":
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        target = row.issue_key or row.delivery_id
        loop.create_task(cancel_running_for_issue(pool.db, pool, target, except_delivery=row.delivery_id))
        return True
    return False


class _CancelEventPool(Protocol):
    async def cancel_event(self, delivery_id: str) -> bool: ...


# trace:v1 id=impl.queue-cancel-running-for-issue work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
async def cancel_running_for_issue(
    db: Database,
    pool: _CancelEventPool,
    issue_key: str | None,
    *,
    except_delivery: str | None = None,
) -> list[str]:
    """Cancel every running event on `issue_key`, returning the delivery ids hit.

    Scoping to a single issue is what keeps `@bot stop` from killing unrelated
    runs. Running rows are discovered through the DB rather than `_cancel_hooks`:
    a run that has not armed its hook yet is still cancellable, because
    `cancel_event` records the request and `_arm_cancel` fires it late.
    """
    if not issue_key:
        return []
    running = await asyncio.to_thread(db.list_running_events)
    cancelled: list[str] = []
    for entry in running:
        delivery_id = str(entry.get("delivery_id") or "")
        if not delivery_id or delivery_id == except_delivery:
            continue
        if entry.get("issue_key") != issue_key:
            continue
        await pool.cancel_event(delivery_id)
        cancelled.append(delivery_id)
    return cancelled


# trace:v1 id=impl.queue-status-answer work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
async def _post_status(pool: WorkerPool, row: EventRow) -> None:
    """Answer `@bot status` from the database — no model turn."""
    issue = row.payload.get("issue")
    number = issue.get("number") if isinstance(issue, Mapping) else None
    repo = row.repo
    if not repo or not isinstance(number, int):
        log.info("status: missing repo/number", extra={"delivery": row.delivery_id})
        return
    key = row.issue_key or issue_key(repo, number)
    body = _status_comment(
        key=key,
        issue_row=pool.db.get_issue(key),
        latest=pool.db.latest_event_for_issue(key, exclude_delivery=row.delivery_id),
    )
    try:
        await pool.github.post_comment(repo, number, body)
    except GitHubError as exc:
        log.warning("status comment failed", extra={"key": key, "err": str(exc)})


def _status_comment(*, key: str, issue_row: IssueRow | None, latest: EventRow | None) -> str:
    """Render the deterministic `status` answer from persisted rows."""
    lines = [f"**carter-omp status** — `{key}`", ""]
    if issue_row is None:
        lines.append("No run recorded for this issue yet.")
    else:
        lines.append(f"- Issue state: `{issue_row.state}`")
        if issue_row.branch:
            lines.append(f"- Branch: `{issue_row.branch}`")
        if issue_row.pr_number is not None:
            lines.append(f"- Pull request: #{issue_row.pr_number}")
        if issue_row.classification:
            lines.append(f"- Classification: `{issue_row.classification}`")
        lines.append(f"- Updated: {issue_row.updated_at}")
    if latest is not None:
        detail = f"- Last event: `{latest.event_type}` — `{latest.state}`"
        if latest.last_error:
            detail += f" ({latest.last_error})"
        lines.append(detail)
    return "\n".join(lines)


#: Task coroutines that share the dispatcher's call signature.
_SHARED_SIGNATURE_TASKS = frozenset(
    {
        "triage_issue",
        "handle_release_ci",
        "handle_pr_conversation",
        "handle_pr_followup",
        "handle_comment",
        "review_pr",
        "handle_review",
    }
)


# trace:v1 id=impl.queue-legacy-task work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def _legacy_task_for(event: str, action: str, payload: Mapping[str, Any]) -> str | None:
    """Fallback task mapping for rows queued before the routed task was stored.

    Every queued webhook event carries `_carter_omp_task` (the task `route`
    assigned it). This covers manual triage and rows already queued across an
    upgrade, and keeps the pre-task-routing action mapping for them.
    """
    if event == "issues" and action in ("opened", "reopened", "labeled"):
        return "triage_issue"
    if event == "workflow_run" and action == "completed":
        return "handle_release_ci"
    if event == "pr_watch":
        return "handle_pr_followup"
    if event == "issue_comment" and action == "created":
        issue = payload.get("issue") or {}
        return "handle_pr_conversation" if "pull_request" in issue else "handle_comment"
    if event == "pull_request" and action in ("opened", "reopened", "ready_for_review", "labeled"):
        return "review_pr"
    if event == "pull_request_review_comment" and action == "created":
        return "handle_review"
    if event == "issues" and action == "closed":
        return "cleanup_workspace"
    if event == "pull_request" and action == "closed":
        return "cleanup_workspace"
    return None


# trace:v1 id=impl.queue-pool work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
class WorkerPool:
    """Long-lived dispatcher: drains queued events into per-task coroutines."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        github: GitHubBackend,
        sandbox: SandboxManager,
        git_transport: GitTransport,
        slot_pool: SlotPool | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.github = github
        self.sandbox = sandbox
        self.git_transport = git_transport
        self._workers: list[asyncio.Task[None]] = []
        self._wakeup = asyncio.Event()
        self._stop = asyncio.Event()
        self._slot_pool: SlotPool | None
        self._semaphore: asyncio.Semaphore | None
        if slot_pool is not None:
            self._slot_pool = slot_pool
            self._semaphore = None
        elif os.geteuid() == 0:
            self._slot_pool = SlotPool(range(2001, 2001 + settings.max_concurrency))
            self._semaphore = None
        else:
            self._slot_pool = None
            self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        self._inflight: set[str] = set()
        self._inflight_lock = asyncio.Lock()
        # Cancellation: workers register a stop hook via the contextvar helpers
        # in this module; the API surface fires them on demand. Plain dict/set
        # are GIL-safe for single-key ops, which is all we do.
        self._cancel_hooks: dict[str, Callable[[], None]] = {}
        self._cancelled: set[str] = set()
        # Track live tasks so stop() can drain them before interrupting any.
        self._inflight_tasks: dict[asyncio.Task[None], str] = {}
        self._shutting_down: bool = False
        # Deliveries whose `_run_event` we deliberately interrupted via
        # `stop()` (either by firing the registered cancel hook or by
        # cancelling the asyncio task itself). The exception path uses
        # this — NOT `_shutting_down` — to decide whether to suppress
        # `mark_event(..., 'failed')`. Without this distinction, an
        # unrelated dispatch failure during the drain window would be
        # silently masked and requeued as if nothing went wrong.
        self._shutdown_cancelled: set[str] = set()

    def wake(self) -> None:
        """Signal that new work is available."""
        self._wakeup.set()

    async def inflight_snapshot(self) -> list[str]:
        """Return a stable, sorted snapshot of currently in-flight issue keys."""
        async with self._inflight_lock:
            return sorted(self._inflight)

    async def _reap_all_slots(self) -> None:
        if self._slot_pool is None:
            return
        await asyncio.gather(*(asyncio.to_thread(_reap_slot, uid) for uid in self._slot_pool.slot_uids))

    # trace:exempt reason=internal-detail
    async def _acquire_slot(self) -> _SlotLease:
        if self._slot_pool is not None:
            return _SlotLease(slot_uid=await self._slot_pool.acquire())
        if self._semaphore is not None:
            await self._semaphore.acquire()
            return _SlotLease(semaphore=self._semaphore)
        return _SlotLease()

    # trace:v1 id=impl.queue-slot-wait work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    async def _acquire_slot_for_dispatch(self) -> _SlotLease | None:
        """Wait for a slot, giving up promptly when the pool is stopping."""
        if self._slot_pool is None and self._semaphore is None:
            return _SlotLease()
        if self._stop.is_set():
            return None
        acquire_task = asyncio.create_task(self._acquire_slot())
        stop_task = asyncio.create_task(self._stop.wait())
        try:
            done, _ = await asyncio.wait(
                {acquire_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if acquire_task in done:
                lease = acquire_task.result()
                if self._stop.is_set():
                    await self._release_slot(lease)
                    return None
                return lease
            return None
        finally:
            if not acquire_task.done():
                acquire_task.cancel()
                with suppress(asyncio.CancelledError):
                    await acquire_task
            if not stop_task.done():
                stop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await stop_task

    # trace:exempt reason=internal-detail
    async def _release_slot(self, lease: _SlotLease, *, reap: bool = False) -> None:
        if self._slot_pool is not None and lease.slot_uid is not None:
            try:
                if reap:
                    await asyncio.to_thread(_reap_slot, lease.slot_uid)
            finally:
                self._slot_pool.release(lease.slot_uid)
            return
        if lease.semaphore is not None:
            lease.semaphore.release()

    # trace:v1 id=impl.queue-pool-start work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    async def start(self) -> None:
        await self._reap_all_slots()
        if self.settings.reclaim_workspace_caches:
            # Crash leftovers: strip dependency caches from every workspace
            # before the dispatcher can touch any of them again.
            swept = await asyncio.to_thread(self.sandbox.reclaim_all_caches)
            if swept:
                log.info("workspace cache sweep", extra={"workspaces": swept})
        recovered = self.db.reset_stuck_running(
            max_retries=self.settings.event_max_retries,
            retry_delay_seconds=self.settings.retry_delay_seconds,
        )
        if recovered:
            log.info("resolved interrupted events on startup", extra={"count": recovered})
        pruned = await asyncio.to_thread(self.db.prune_tool_calls)
        if pruned:
            log.info("tool-call audit pruned", extra={"removed": pruned})
        if self.settings.events_retention_days > 0:
            dropped = await asyncio.to_thread(
                self.db.prune_skipped_events,
                older_than_days=self.settings.events_retention_days,
            )
            if dropped:
                log.info("skipped events pruned", extra={"removed": dropped})
        # Single dispatcher loop is simpler than N workers; concurrency is gated by the slot pool.
        self._workers.append(asyncio.create_task(self._dispatch_loop(), name=_DISPATCH_TASK_NAME))
        # Periodic natives-cache GC, if enabled. Sleep-first so a freshly
        # restarted orchestrator doesn't burn CPU on a cold cache.
        if self.sandbox.natives_cache is not None and self.settings.natives_cache_gc_interval_seconds > 0:
            self._workers.append(asyncio.create_task(self._natives_cache_gc_loop(), name="carter_omp-natives-gc"))
        # Periodic redispatch of stranded work, if enabled. Sleep-first.
        if self.settings.redispatch_interval_seconds > 0:
            self._workers.append(asyncio.create_task(self._redispatch_loop(), name="carter_omp-redispatch"))
        # Periodic reaper for settled-issue worktrees, if enabled. Sleep-first
        # so a fresh start doesn't race the boot-time reclaim sweep above.
        if self.settings.workspace_reaper_interval_seconds > 0:
            self._workers.append(asyncio.create_task(self._workspace_reaper_loop(), name="carter_omp-reaper"))
        # Retention for webhooks that never triggered anything. Sleep-first, so
        # a fresh start doesn't repeat the prune it just did inline above.
        if self.settings.events_retention_days > 0:
            self._workers.append(asyncio.create_task(self._retention_loop(), name="carter_omp-retention"))
        # Own-PR maintenance sweep: catches conflicts (no webhook on base
        # moves), failing workflow runs, and unhandled review/conversation
        # comments. First pass runs shortly after startup.
        if self.settings.pr_watch_interval_seconds > 0:
            self._workers.append(asyncio.create_task(self._pr_watch_loop(), name="carter_omp-pr-watch"))

    async def stop(self, *, drain_timeout: float = 25.0, kill_timeout: float = 5.0) -> None:
        """Halt the dispatcher, then drain (or kill) in-flight `_run_event` tasks.

        Deliberately interrupted deliveries are marked for immediate requeue
        on the next start. Their persisted omp sessions resume via `--continue`.
        """
        self._shutting_down = True
        self._stop.set()
        self._wakeup.set()
        # 1. Let the dispatcher finish any in-progress claim. Cancelling it
        #    here could orphan a running row while the SQLite thread commits.
        for worker in self._workers:
            if worker.get_name() != _DISPATCH_TASK_NAME:
                worker.cancel()
        for worker in self._workers:
            with suppress(asyncio.CancelledError):
                await worker
        self._workers.clear()
        # 2. Give in-flight tasks a chance to drain.
        pending = list(self._inflight_tasks)
        if not pending:
            return
        log.info("draining in-flight tasks", extra={"count": len(pending), "timeout": drain_timeout})
        _, still_running = await asyncio.wait(pending, timeout=drain_timeout)
        if not still_running:
            return
        # 3. Time's up — for every still-running task: fire its cancel hook
        #    if one was registered (kills the omp subprocess); otherwise
        #    cancel the asyncio task itself so a worker stuck pre-hook
        #    (e.g. waiting on the slot pool or inside RpcClient.__enter__)
        #    cannot proceed to spawn a fresh subprocess after stop()
        #    returns. Record the interruption before firing either kind of
        #    cancellation so it survives even if shutdown does not finish.
        log.warning("shutdown timeout; interrupting in-flight tasks", extra={"count": len(still_running)})
        for task in still_running:
            if task.done():
                continue
            delivery_id = self._inflight_tasks.get(task)
            if delivery_id is None:
                # Task was already finalizing; nothing left to interrupt.
                task.cancel()
                continue
            self.db.mark_event_for_resume(delivery_id)
            self._shutdown_cancelled.add(delivery_id)
            hook = self._cancel_hooks.pop(delivery_id, None)
            if hook is not None:
                try:
                    await asyncio.to_thread(hook)
                except Exception:
                    log.exception("shutdown hook raised", extra={"delivery": delivery_id})
                continue
            # No hook armed yet — the worker hasn't reached the omp spawn
            # point. Cancel the asyncio task directly so its body cannot
            # run past stop().
            task.cancel()
        # 4. Brief wait for the exception path / cancellation to settle.
        with suppress(TimeoutError):
            await asyncio.wait(still_running, timeout=kill_timeout)

    async def _natives_cache_gc_loop(self) -> None:
        """Periodic sweep over every per-repo cache directory.

        Each iteration sleeps the configured interval first, then runs the
        synchronous GC on a worker thread. Cancellation is the only exit;
        any per-sweep failure is logged and the loop continues.
        """
        cache = self.sandbox.natives_cache
        if cache is None:  # pragma: no cover — checked by caller
            return
        interval = self.settings.natives_cache_gc_interval_seconds
        log.info("natives_cache gc loop online", extra={"interval": interval})
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=interval)
                    return  # stop was set during the wait
                except TimeoutError:
                    pass
                try:
                    evicted = await asyncio.to_thread(cache.gc)
                    if evicted:
                        log.info("natives_cache gc swept", extra={"evicted": evicted})
                except Exception:
                    log.exception("natives_cache gc raised")
        except asyncio.CancelledError:
            raise

    # trace:v1 id=impl.queue-retention-loop work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    async def _retention_loop(self) -> None:
        """Hourly: drop webhooks that never triggered anything past the window.

        Sleep-first; cancellation is the only exit. A prune failure is logged
        and the loop continues — retention must never take the orchestrator down.
        """
        interval = 3600.0
        log.info("event retention loop online", extra={"days": self.settings.events_retention_days})
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=interval)
                    return  # stop was set during the wait
                except TimeoutError:
                    pass
                try:
                    removed = await asyncio.to_thread(
                        self.db.prune_skipped_events,
                        older_than_days=self.settings.events_retention_days,
                    )
                    if removed:
                        log.info("skipped events pruned", extra={"removed": removed})
                except Exception:
                    log.exception("event retention prune raised")
        except asyncio.CancelledError:
            raise

    # trace:v1 id=impl.queue-pr-watch-loop work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    async def _pr_watch_loop(self) -> None:
        """Periodically queue follow-up work for open bot-authored PRs.

        The first pass runs soon after startup (5s, capped by the configured
        interval) so existing PRs do not wait a full interval after a deploy or
        restart. Sleep-first afterwards; cancellation is the only exit.
        """
        interval = self.settings.pr_watch_interval_seconds
        log.info("pr watch loop online", extra={"interval": interval})
        delay = min(interval, 5.0)
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                    return
                except TimeoutError:
                    pass
                try:
                    await self._watch_open_prs_once()
                except Exception:
                    log.exception("pr watch sweep raised")
                delay = interval
        except asyncio.CancelledError:
            raise

    # trace:v1 id=impl.queue-pr-watch-once work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    async def _watch_open_prs_once(self) -> int:
        """Queue one idempotent follow-up event per open PR with pending work."""
        rows = await asyncio.to_thread(self.db.list_active_pr_issues)
        queued = 0
        for row in rows:
            if row.pr_number is None:
                continue
            # One in-flight event per PR: the event queue serializes per issue,
            # and a second watcher fingerprint while a turn runs would just
            # duplicate the same feedback after it finishes.
            if await asyncio.to_thread(self.db.has_active_event_for_issue, row.key):
                continue
            try:
                work = await collect_pr_followup_work(
                    github=self.github,
                    db=self.db,
                    settings=self.settings,
                    repo=row.repo,
                    pr_number=row.pr_number,
                    issue_key_value=row.key,
                )
            except Exception as exc:
                log.warning(
                    "pr watch collect failed",
                    extra={"key": row.key, "pr": row.pr_number, "err": str(exc)[:200]},
                )
                continue
            if work is None or not work.has_work:
                continue
            if work.merge_ready_key:
                # Re-fetch before dispatching a merge turn: a comment, head
                # push, base advance, or queue change may have landed while the
                # sweep was running.
                try:
                    fresh = await collect_pr_followup_work(
                        github=self.github,
                        db=self.db,
                        settings=self.settings,
                        repo=row.repo,
                        pr_number=row.pr_number,
                        issue_key_value=row.key,
                    )
                except Exception as exc:
                    log.warning(
                        "pr watch merge re-snapshot failed",
                        extra={"key": row.key, "pr": row.pr_number, "err": str(exc)[:200]},
                    )
                    continue
                if fresh is None or fresh.fingerprint() != work.fingerprint() or not fresh.merge_ready_key:
                    continue
                work = fresh
            fingerprint = work.fingerprint()
            digest = hashlib.sha1(f"{row.key}:{fingerprint}".encode(), usedforsecurity=False).hexdigest()[:24]
            delivery_id = f"prwatch-{digest}"
            existing = await asyncio.to_thread(self.db.get_event, delivery_id)
            replacing_failed = False
            if existing is not None:
                if existing.state != "failed":
                    continue
                finished_at = await asyncio.to_thread(self.db.event_finished_at, delivery_id)
                # Retry a failed watcher run only after a cooldown; otherwise a
                # persistent agent failure would re-wake every sweep.
                if finished_at is not None and finished_at > iso_seconds_ago(1800):
                    continue
                replacing_failed = True
            items = work.item_keys()
            reason = "pending " + ", ".join(f"{kind}:{key}" for kind, key in items[:4])
            trigger = TriggerContext(
                run_id=uuid.uuid4().hex,
                delivery_id=delivery_id,
                repository_id=0,
                repository_full_name=row.repo,
                installation_id=0,
                actor_id=0,
                actor_login=self.settings.bot_login,
                actor_type="Bot",
                event_type="pr_watch",
                action="followup",
                trigger_kind="pr_event",
                trigger_object_id=None,
                trigger_value=reason,
                issue_number=None,
                pull_request_number=row.pr_number,
                capabilities=capabilities_for("handle_pr_followup"),
                policy_version=POLICY_VERSION,
                authorized_at=datetime.now(UTC),
            )
            payload = {
                "action": "followup",
                "repository": {"full_name": row.repo},
                "pull_request": {
                    "number": row.pr_number,
                    "state": "open",
                    "user": {"login": self.settings.bot_login},
                },
                "_carter_omp_task": "handle_pr_followup",
                "_carter_omp_trigger": trigger.to_record(),
            }
            if replacing_failed:
                inserted = await asyncio.to_thread(
                    self.db.replace_event_if_state_in,
                    delivery_id=delivery_id,
                    event_type="pr_watch",
                    repo=row.repo,
                    issue_key=row.key,
                    payload=payload,
                    state="queued",
                    allowed_existing_states=("failed",),
                )
            else:
                inserted = await asyncio.to_thread(
                    self.db.record_event,
                    delivery_id=delivery_id,
                    event_type="pr_watch",
                    repo=row.repo,
                    issue_key=row.key,
                    payload=payload,
                    state="queued",
                )
            if not inserted:
                continue
            await asyncio.to_thread(
                self.db.record_run,
                run_id=trigger.run_id,
                delivery_id=delivery_id,
                repo_id=0,
                repo=row.repo,
                issue_number=None,
                pr_number=row.pr_number,
                actor_id=0,
                actor_login=self.settings.bot_login,
                trigger_kind="pr_event",
                trigger_object_id=None,
                trigger_value=reason,
                policy_version=POLICY_VERSION,
                capabilities_json=json.dumps(sorted(c.value for c in trigger.capabilities)),
                authorized_at=trigger.authorized_at.isoformat(),
            )
            queued += 1
            log.info(
                "pr watch queued",
                extra={
                    "key": row.key,
                    "pr": row.pr_number,
                    "items": len(items),
                    "delivery": delivery_id,
                },
            )
            self.wake()
        return queued

    # trace:v1 id=impl.queue-redispatch-loop work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    async def _redispatch_loop(self) -> None:
        """Periodically re-queue work whose run died with a terminal failure.

        Retries inside one delivery are bounded by `event_max_retries`; once that
        budget is spent the event is terminal and nothing else would ever dispatch
        the issue again, so it sat in an in-flight state indefinitely. A 402
        credit exhaustion left carterlasalle/autolight#4 stuck in `reproducing`
        with no queued event and no signal at all, which is exactly what this
        sweeper exists to prevent. Sleep-first; cancellation is the only exit.
        """
        interval = self.settings.redispatch_interval_seconds
        log.info("redispatch loop online", extra={"interval": interval})
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=interval)
                    return  # stop was set during the wait
                except TimeoutError:
                    pass
                try:
                    await self._redispatch_stranded()
                except Exception:
                    log.exception("redispatch sweep raised")
        except asyncio.CancelledError:
            raise

    # trace:v1 id=impl.queue-workspace-reaper-loop work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    async def _workspace_reaper_loop(self) -> None:
        """Periodically remove worktrees of settled issues.

        Sleep-first; cancellation is the only exit. Any per-sweep failure is
        logged and the loop continues — reaping must never take the
        orchestrator down.
        """
        interval = self.settings.workspace_reaper_interval_seconds
        log.info("workspace reaper loop online", extra={"interval": interval})
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=interval)
                    return  # stop was set during the wait
                except TimeoutError:
                    pass
                try:
                    await self._reap_settled_workspaces()
                except Exception:
                    log.exception("workspace reaper sweep raised")
        except asyncio.CancelledError:
            raise

    async def _reap_settled_workspaces(self) -> int:
        """One sweep: remove worktrees for `abandoned` issues with no live event.

        Collects candidates and the active-key guard in threads (both block on
        sqlite), then removes the survivors' worktrees off-thread one by one.
        The active-event check races dispatch by design — worst case a freshly
        queued run recreates its worktree via ``ensure_workspace`` — so a
        removal failure is logged and skipped, never raised: the next sweep
        retries it.
        """
        candidates = await asyncio.to_thread(self.db.abandoned_issues)
        if not candidates:
            return 0
        active = await asyncio.to_thread(self.db.active_issue_keys)
        idle = [(row.repo, row.number) for row in candidates if row.key not in active]
        reaped = 0
        for repo, number in idle:
            try:
                await asyncio.to_thread(self.sandbox.reap_settled_workspaces, [(repo, number)])
            except Exception:
                log.warning("workspace reaper remove failed", extra={"repo": repo, "number": number})
                continue
            reaped += 1
        if reaped:
            log.info("workspace reaper swept", extra={"workspaces": reaped})
        return reaped

    # trace:v1 id=impl.queue-redispatch-stranded work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    async def _redispatch_stranded(self) -> int:
        """One sweep: re-queue stranded issues, abandon the ones past the cap.

        The re-queue reuses the failed delivery's payload, so it carries the same
        routed task and resumes the same workspace; its delivery id is derived
        from the issue and the count already spent, which makes a double sweep
        idempotent (`record_event` ignores duplicates).
        """
        cap = self.settings.redispatch_max_per_issue
        candidates = await asyncio.to_thread(
            self.db.stranded_issues,
            max_attempts=self.settings.event_max_retries,
            since=iso_seconds_ago(self.settings.redispatch_window_hours * 3600),
        )
        redispatched = 0
        for candidate in candidates:
            key = str(candidate["key"])
            spent = int(candidate["redispatches"])
            if spent >= cap:
                await asyncio.to_thread(self.db.set_issue_state, key, "abandoned")
                log.warning(
                    "issue abandoned after redispatch cap",
                    extra={"key": key, "redispatches": spent, "cap": cap},
                )
                continue
            latest = await asyncio.to_thread(self.db.latest_event_for_issue, key)
            if latest is None or latest.state != "failed":
                continue  # something moved it between the query and here
            delivery_id = f"{REDISPATCH_PREFIX}{candidate['repo']}__{candidate['number']}-{spent + 1}"
            queued = await asyncio.to_thread(
                self.db.record_event,
                delivery_id=delivery_id,
                event_type=latest.event_type,
                repo=str(candidate["repo"]),
                issue_key=key,
                payload=latest.payload,
            )
            if not queued:
                continue  # already re-queued under that delivery id
            redispatched += 1
            log.warning(
                "stranded issue re-queued",
                extra={
                    "key": key,
                    "delivery": delivery_id,
                    "attempts": latest.attempts,
                    "err": (latest.last_error or "")[:160],
                },
            )
            self.wake()
        return redispatched

    # trace:v1 id=impl.queue-dispatch-loop work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    async def _dispatch_loop(self) -> None:
        log.info("dispatch loop online")
        try:
            while not self._stop.is_set():
                lease = await self._acquire_slot_for_dispatch()
                if lease is None:
                    break
                if self._stop.is_set():
                    await self._release_slot(lease)
                    break
                row = await self._claim_next_unique()
                if self._stop.is_set():
                    if row is not None:
                        self.db.mark_event_for_resume(row.delivery_id)
                        await self._release(row)
                    await self._release_slot(lease)
                    break
                if row is None:
                    await self._release_slot(lease)
                    self._wakeup.clear()
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=10.0)
                    except TimeoutError:
                        pass
                    continue
                # A slot is held before the claim, so events waiting for
                # capacity stay queued without a started_at timestamp.
                task = asyncio.create_task(
                    self._run_event(row, lease=lease),
                    name=f"carter_omp-event-{row.delivery_id[:8]}",
                )
                self._inflight_tasks[task] = row.delivery_id
                task.add_done_callback(lambda t: self._inflight_tasks.pop(t, None))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("dispatch loop crashed")

    async def _claim_next_unique(self) -> EventRow | None:
        """Claim the next event whose issue isn't already inflight."""
        # The DB layer doesn't filter by issue_key; we peek then guard with a set.
        async with self._inflight_lock:
            # Naive but fine for v1 (small queue).
            row = await asyncio.to_thread(self.db.claim_next_event)
            if row is None:
                return None
            key = row.issue_key or row.delivery_id
            if key in self._inflight:
                # Put it back; another in-flight task is touching the same issue.
                await asyncio.to_thread(self.db.requeue_event, row.delivery_id, from_states=("running",))
                # Sleep briefly so we don't spin.
                await asyncio.sleep(0.5)
                return None
            self._inflight.add(key)
        return row

    async def _release(self, row: EventRow) -> None:
        key = row.issue_key or row.delivery_id
        async with self._inflight_lock:
            self._inflight.discard(key)

    def _arm_cancel(self, delivery_id: str, hook: Callable[[], None]) -> None:
        """Worker-side: install the cancel hook.

        If cancellation was already requested before the worker reached this
        point, fire the hook immediately so we don't lose the signal.
        """
        if delivery_id in self._cancelled:
            try:
                hook()
            except Exception:
                log.exception("late cancel fire failed", extra={"delivery": delivery_id})
            return
        self._cancel_hooks[delivery_id] = hook

    def _disarm_cancel(self, delivery_id: str) -> None:
        """Worker-side: clear the cancel hook (the resource is gone)."""
        self._cancel_hooks.pop(delivery_id, None)

    async def cancel_event(self, delivery_id: str) -> bool:
        """Request cancellation of a running event. Returns whether a hook fired.

        Marks the delivery as cancelled regardless of whether a worker is
        currently armed, so a late-armed hook still observes the request. The
        worker thread's exception path is what eventually transitions the row
        to `failed` with a cancellation marker.
        """
        self._cancelled.add(delivery_id)
        hook = self._cancel_hooks.pop(delivery_id, None)
        if hook is None:
            return False
        # `hook` typically kills a subprocess; run it off the loop so its wait()
        # doesn't stall the event loop for up to the omp shutdown grace period.
        try:
            await asyncio.to_thread(hook)
        except Exception:
            log.exception("cancel hook raised", extra={"delivery": delivery_id})
        return True

    # trace:v1 id=impl.queue-run-event work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    async def _run_event(self, row: EventRow, *, lease: _SlotLease | None = None) -> None:
        token = set_current_event(self, row.delivery_id)
        held_lease = lease
        try:
            if held_lease is None:
                held_lease = await self._acquire_slot()
            await self._dispatch_and_mark(row, slot_uid=held_lease.slot_uid)
        except Exception as exc:
            if row.delivery_id in self._shutdown_cancelled:
                # stop() already marked this row for immediate resume. An
                # unrelated failure during the drain still takes the retry path.
                log.info(
                    "event interrupted by shutdown",
                    extra={"delivery": row.delivery_id, "key": row.issue_key},
                )
            elif row.delivery_id in self._cancelled:
                log.info("event cancelled", extra={"delivery": row.delivery_id})
                self.db.mark_event(row.delivery_id, "failed", error=CANCEL_REASON)
            else:
                tb = traceback.format_exc(limit=20)
                err = f"{exc}\n{tb}"
                max_retries = self.settings.event_max_retries
                delay = self.settings.retry_delay_seconds(row.attempts)
                if 0 < row.attempts <= max_retries and self.db.schedule_retry(
                    row.delivery_id, delay_seconds=delay, error=err
                ):
                    log.warning(
                        "event retry scheduled",
                        extra={
                            "delivery": row.delivery_id,
                            "key": row.issue_key,
                            "attempt": row.attempts,
                            "max_retries": max_retries,
                            "retry_in_seconds": round(delay, 1),
                        },
                    )
                else:
                    log.exception("event handler failed", extra={"delivery": row.delivery_id})
                    self.db.mark_event(row.delivery_id, "failed", error=err)
        finally:
            self._cancelled.discard(row.delivery_id)
            self._shutdown_cancelled.discard(row.delivery_id)
            self._cancel_hooks.pop(row.delivery_id, None)
            if held_lease is not None:
                await self._release_slot(held_lease, reap=True)
            await self._reclaim_event_caches(row)
            await self._release(row)
            clear_current_event(token)

    async def _reclaim_event_caches(self, row: EventRow) -> None:
        """Drop the workspace's dependency caches now that its event is over.

        Runs before `_release` so the issue key is still in `_inflight`:
        nothing can re-enter `ensure_workspace` for this issue mid-reclaim.
        Skipped during shutdown (the row resumes right after restart and the
        startup sweep covers it). Best-effort: a reclaim failure never fails
        the event.
        """
        if not self.settings.reclaim_workspace_caches or self._shutting_down:
            return
        repo, sep, number = (row.issue_key or "").rpartition("#")
        if not sep or not repo or not number.isdigit():
            return
        try:
            reclaimed = await asyncio.to_thread(self.sandbox.reclaim_workspace_caches, repo=repo, number=int(number))
        except OSError as exc:
            log.warning("workspace cache reclaim failed", extra={"key": row.issue_key, "err": str(exc)})
            return
        if reclaimed:
            log.info("workspace caches reclaimed", extra={"key": row.issue_key})

    # trace:v1 id=impl.queue-record-outcome work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def _record_outcome(self, row: EventRow, outcome: str) -> None:
        """Persist the quality outcome for this delivery (audit 4)."""
        if row.issue_key:
            self.db.record_outcome(
                delivery_id=row.delivery_id, issue_key=row.issue_key, outcome=outcome, verified_by="host"
            )

    # trace:v1 id=impl.queue-dispatch-and-mark work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    async def _dispatch_and_mark(self, row: EventRow, *, slot_uid: int | None = None) -> None:
        if await _handle_control_command(self, row):
            self.db.mark_event(row.delivery_id, "done")
            return
        await self._dispatch(row, slot_uid=slot_uid)
        if row.delivery_id in self._cancelled:
            self.db.mark_event(row.delivery_id, "failed", error=CANCEL_REASON)
            self._record_outcome(row, "cancelled")
            return
        latest = self.db.get_event(row.delivery_id)
        if latest is not None and latest.state in INACTIVE_EVENT_STATES:
            # The worker already recorded a terminal outcome (the agent aborted
            # mid-run with a reason). Do not overwrite diagnosis with success.
            error = latest.last_error or ""
            if error == CANCEL_REASON:
                outcome = "cancelled"
            elif error.startswith("incomplete:"):
                outcome = "incomplete"
            else:
                outcome = "infra_failed"
            self._record_outcome(row, outcome)
            return
        self.db.mark_event(row.delivery_id, "done")
        self._record_outcome(row, "resolved")

    # trace:v1 id=impl.queue-dispatch work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    async def _dispatch(self, row: EventRow, *, slot_uid: int | None = None) -> None:
        event = row.event_type
        action = str(row.payload.get("action") or "")
        # Dispatch on the task `route` assigned and the webhook stored with the
        # event, not on a re-derived `(event, action)` mapping — the two drifted
        # apart and an authorized `assigned` trigger silently no-op'd.
        task = row.payload.get("_carter_omp_task")
        if not isinstance(task, str) or not task:
            task = _legacy_task_for(event, action, row.payload)
        log.info(
            "dispatch",
            extra={
                "event": event,
                "action": action,
                "task": task,
                "delivery": row.delivery_id,
                "key": row.issue_key,
                "attempts": row.attempts,
                "recovered": row.attempts >= 2,
            },
        )
        if task in _SHARED_SIGNATURE_TASKS:
            # Resolve through the module at call time so tests can monkeypatch
            # `carter_omp.tasks` entry points.
            await getattr(tasks, task)(
                settings=self.settings,
                db=self.db,
                github=self.github,
                sandbox=self.sandbox,
                git_transport=self.git_transport,
                payload=row.payload,
                delivery_id=row.delivery_id,
                attempts=row.attempts,
                slot_uid=slot_uid,
            )
            return
        if task == "cleanup_workspace":
            target_state: IssueState = "closed"
            if event == "pull_request":
                pr = row.payload.get("pull_request") or {}
                target_state = "merged" if bool(pr.get("merged")) else "closed"
            await tasks.cleanup_workspace(
                db=self.db,
                sandbox=self.sandbox,
                payload=row.payload,
                target_state=target_state,
            )
            return
        log.info("no-op dispatch", extra={"event": event, "action": action, "task": task})


__all__ = ["WorkerPool"]
