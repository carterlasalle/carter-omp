"""Local issue/PR search index: webhook ingest, periodic reconcile, query parsing.

The `issue_index` table mirrors every issue and PR of the allowlisted repos so
`gh_search_issues` answers from SQLite FTS5 instead of the GitHub search API.
Freshness comes from two directions:

  - `ingest_webhook_payload` upserts on every `issues` / `issue_comment` /
    `pull_request*` delivery, keeping the hot path current in real time.
  - `IssueIndexSync` reconciles each repo every `issue_index_sync_seconds`
    (and backfills on first run) via `/repos/{repo}/issues?since=…`, catching
    anything webhooks missed while the orchestrator was down.

`parse_search_query` translates the GitHub-search-flavored tool query into the
structured filters `Database.search_issue_index` takes, so the agent keeps one
query language whether the lookup is served locally or remotely.
`duplicate_candidates` runs the same index against a new issue's own text so
the triage kickoff lists likely originals before the agent searches at all.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from carter_omp.db import Database
from carter_omp.github_client import (
    GitHubError,
    IssueIndexEntry,
    IssueInfo,
    index_entry_from_issue_object,
    index_entry_from_pr_object,
)

log = logging.getLogger(__name__)

# Overlap subtracted from the watermark on every reconcile so a sync that
# raced a concurrent update can never permanently skip it.
_SYNC_OVERLAP = timedelta(minutes=2)
_PAGE_SIZE = 100
_MAX_PAGES_PER_TICK = 30
# Deletions are invisible to `?since=` syncs, so a full enumeration sweeps for
# them on this cadence. Hourly is far more often than issues are deleted.
# Duplicate-candidate query: distinct words of the title plus the start of the
# body. On oh-my-pi's backlog, 32 terms put the known original in the top 8 for
# 53 of 60 duplicates; longer queries only added noise.
_CANDIDATE_TERM_RE = re.compile(r"\w{3,}")
_CANDIDATE_BODY_CHARS = 2000
_CANDIDATE_MAX_TERMS = 32


@dataclass(slots=True, frozen=True)
class ParsedSearchQuery:
    """Structured form of a GitHub-issue-search style query string."""

    keywords: tuple[str, ...]
    is_pr: bool | None = None
    state: str | None = None
    merged: bool | None = None
    label: str | None = None
    author: str | None = None
    numbers: tuple[int, ...] = ()


def parse_search_query(query: str) -> ParsedSearchQuery:
    """Split a GitHub-search style string into keywords + structured filters.

    Supported qualifiers: `is:pr` / `is:issue` / `is:open` / `is:closed` /
    `is:merged`, `label:<name>`, `author:<login>`. Unrecognized `key:value`
    qualifiers are dropped rather than fed to FTS5 (a bare `in:title` token
    would otherwise be a syntax error). Bare numeric tokens (`494`, `#494`)
    become exact issue/PR number filters — GitHub resolves those by number,
    and the FTS index only covers title/body text so they would otherwise
    never match. Everything else is a keyword.
    """
    keywords: list[str] = []
    numbers: list[int] = []
    is_pr: bool | None = None
    state: str | None = None
    merged: bool | None = None
    label: str | None = None
    author: str | None = None
    for token in query.split():
        key, sep, value = token.partition(":")
        if not sep or not value or " " in key:
            stripped = token.lstrip("#")
            if stripped.isdigit():
                numbers.append(int(stripped))
            else:
                keywords.append(token)
            continue
        key = key.lower()
        if key == "is":
            v = value.lower()
            if v == "pr":
                is_pr = True
            elif v == "issue":
                is_pr = False
            elif v in ("open", "closed"):
                state = v
            elif v == "merged":
                is_pr = True
                merged = True
        elif key == "label":
            label = value.strip('"')
        elif key == "author":
            author = value.lstrip("@")
        # Any other qualifier (in:, sort:, created:, …) is intentionally dropped.
    return ParsedSearchQuery(
        keywords=tuple(keywords),
        is_pr=is_pr,
        state=state,
        merged=merged,
        label=label,
        author=author,
        numbers=tuple(numbers),
    )


def entry_state(entry: IssueIndexEntry) -> str:
    """Display state of an index row: `merged`, `closed (duplicate)`, `open`, …"""
    if entry.is_pull_request and entry.merged_at:
        return "merged"
    if entry.state_reason:
        return f"{entry.state} ({entry.state_reason})"
    return entry.state


def duplicate_candidates(db: Database, issue: IssueInfo, *, limit: int = 8) -> list[IssueIndexEntry] | None:
    """Indexed issues/PRs whose text best matches `issue`, best first, excluding `issue` itself.

    Returns `None` before the repo's first index backfill, when an empty list
    would falsely claim there are no matches.
    """
    if db.issue_index_watermark(issue.repo) is None:
        return None
    text = f"{issue.title}\n{issue.body[:_CANDIDATE_BODY_CHARS]}".lower()
    terms = tuple(dict.fromkeys(_CANDIDATE_TERM_RE.findall(text)))[:_CANDIDATE_MAX_TERMS]
    if not terms:
        return []
    entries = db.search_issue_index(issue.repo, keywords=terms, limit=limit + 1)
    return [e for e in entries if e.number != issue.number][:limit]


# trace:v1 id=impl.issue-index-webhook-ingest work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
def ingest_webhook_payload(db: Database, repo: str, event_type: str, payload: Mapping[str, object]) -> bool:
    """Upsert the issue/PR carried by a webhook delivery into the index.

    Returns True when the payload contained an indexable object. Runs before
    routing so even deliveries the router skips (bot comments, unhandled
    actions) still refresh the index.
    """
    if event_type in ("issues", "issue_comment"):
        obj = payload.get("issue")
        if not isinstance(obj, Mapping):
            return False
        number = obj.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            return False
        # A deleted (or transferred-away) issue is gone from this repo:
        # upserting it would resurrect the row and only the enumeration sweep
        # could clear it again.
        if event_type == "issues" and str(payload.get("action") or "") in ("deleted", "transferred"):
            db.remove_issue_index(repo, number)
            return True
        db.upsert_issue_index(index_entry_from_issue_object(repo, obj))
        return True
    if event_type.startswith("pull_request"):
        obj = payload.get("pull_request")
        if isinstance(obj, Mapping) and obj.get("number") is not None:
            db.upsert_issue_index(index_entry_from_pr_object(repo, obj))
            return True
        return False
    return False


def _utcnow_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _overlapped(watermark: str) -> str:
    """Rewind an ISO watermark by the sync overlap; fall back to the raw value."""
    try:
        parsed = datetime.strptime(watermark, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return watermark
    return (parsed - _SYNC_OVERLAP).strftime("%Y-%m-%dT%H:%M:%SZ")


# trace:v1 id=impl.issue-index-sync work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
class _SyncSettings(Protocol):
    """The settings slice the reconciler reads."""

    @property
    def issue_index_sync_seconds(self) -> float: ...

    # trace:v1 id=impl.issue-index-prune-setting work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    @property
    def issue_index_prune_seconds(self) -> float: ...

    @property
    def repo_allowlist(self) -> frozenset[str]: ...


class _IndexSource(Protocol):
    """The one GitHub call the reconciler makes."""

    async def list_issue_index_entries(
        self, repo: str, *, since: str | None = None, page: int = 1, per_page: int = 100
    ) -> list[IssueIndexEntry]: ...


# trace:v1 id=impl.issue-index-sync-reconciler work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
class IssueIndexSync:
    """Background reconciler for the local issue index.

    First tick per repo backfills everything (`since=None`); later ticks pull
    only issues updated after the stored watermark (minus a small overlap).
    Pagination is bounded per tick — a huge backlog finishes across ticks
    rather than hogging one.
    """

    def __init__(self, *, settings: _SyncSettings, db: Database, github: _IndexSource) -> None:
        self._settings = settings
        self._db = db
        self._github = github
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

    @property
    def enabled(self) -> bool:
        return self._settings.issue_index_sync_seconds > 0

    async def start(self) -> None:
        """Spawn the background loop. No-op when disabled."""
        if not self.enabled:
            log.info("issue index sync disabled")
            return
        if self._task is not None:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="issue-index-sync")
        log.info(
            "issue index sync started",
            extra={"interval_seconds": self._settings.issue_index_sync_seconds},
        )

    async def stop(self) -> None:
        """Signal the loop to exit and await its termination."""
        if self._task is None:
            return
        assert self._stop_event is not None
        self._stop_event.set()
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        finally:
            self._task = None
            self._stop_event = None

    async def _run(self) -> None:
        assert self._stop_event is not None
        interval = float(self._settings.issue_index_sync_seconds)
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("issue index sync tick failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue

    # trace:v1 id=impl.issue-index-sync-repos work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    def repos(self) -> tuple[str, ...]:
        """Repos to reconcile: the explicit allowlist plus every indexed repo.

        Owner scope (`CARTER_OMP_REPO_OWNERS`) authorizes repos that are not in
        `CARTER_OMP_REPO_ALLOWLIST`, and there is no bounded way to enumerate
        them here — so a repo joins this set the first time a webhook ingests
        it. Reconcile then keeps it fresh, including after downtime.
        """
        known = self._db.issue_index_repos()
        return tuple(sorted(set(self._settings.repo_allowlist) | set(known)))

    # trace:v1 id=impl.issue-index-sync-tick work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    async def tick(self) -> None:
        """Reconcile every repo in scope once."""
        for repo in await asyncio.to_thread(self.repos):
            try:
                await self.sync_repo(repo)
                await self.prune_repo(repo)
            except GitHubError as exc:
                log.warning(
                    "issue index sync failed; will retry next tick",
                    extra={"repo": repo, "status": exc.status, "gh_message": exc.message},
                )

    async def sync_repo(self, repo: str) -> int:
        """Pull updated issues/PRs for one repo into the index. Returns count ingested."""
        started_at = _utcnow_iso()
        watermark = await asyncio.to_thread(self._db.issue_index_watermark, repo)
        since = _overlapped(watermark) if watermark else None
        ingested = 0
        exhausted = False
        last_seen = ""

        def _ingest(batch: list[IssueIndexEntry]) -> str:
            # Runs in a worker thread: Database uses one shared sqlite3
            # connection behind a blocking RLock, so calling it on the event
            # loop can wedge request handling.
            last = ""
            for entry in batch:
                self._db.upsert_issue_index(entry)
                if entry.updated_at > last:
                    last = entry.updated_at
            return last

        for page in range(1, _MAX_PAGES_PER_TICK + 1):
            batch = await self._github.list_issue_index_entries(repo, since=since, page=page, per_page=_PAGE_SIZE)
            last_seen = await asyncio.to_thread(_ingest, batch)
            ingested += len(batch)
            if len(batch) < _PAGE_SIZE:
                exhausted = True
                break
        if exhausted:
            # Everything up to tick start is ingested; later updates are the
            # next tick's problem (or a webhook's).
            await asyncio.to_thread(self._db.set_issue_index_watermark, repo, started_at)
        elif last_seen:
            # Page budget hit mid-backfill: advance the watermark only to the
            # newest updated_at actually ingested, so the next tick resumes there.
            await asyncio.to_thread(self._db.set_issue_index_watermark, repo, last_seen)
        log.info(
            "issue index synced",
            extra={"repo": repo, "ingested": ingested, "backfill": watermark is None, "complete": exhausted},
        )
        return ingested

    # trace:v1 id=impl.issue-index-prune work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    async def prune_repo(self, repo: str) -> int:
        """Drop index rows for issues/PRs deleted on GitHub. Returns rows removed.

        Webhooks drop deleted rows immediately; this is the backstop for missed
        deliveries. Gated to `issue_index_prune_seconds` and only deletes when
        the enumeration completed — a page-budget cut leaves live rows untouched.
        """
        last = await asyncio.to_thread(self._db.issue_index_last_pruned, repo)
        if last is not None:
            try:
                last_at = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            except ValueError:
                last_at = None
            if last_at is not None and datetime.now(UTC) - last_at < timedelta(
                seconds=self._settings.issue_index_prune_seconds
            ):
                return 0
        keep: set[int] = set()
        complete = False
        for page in range(1, _MAX_PAGES_PER_TICK + 1):
            batch = await self._github.list_issue_index_entries(repo, page=page, per_page=_PAGE_SIZE)
            keep.update(entry.number for entry in batch)
            if len(batch) < _PAGE_SIZE:
                complete = True
                break
        if not complete:
            log.warning("issue index prune skipped; enumeration incomplete", extra={"repo": repo})
            return 0
        removed = await asyncio.to_thread(self._db.prune_issue_index, repo, keep)
        settled = await asyncio.to_thread(self._db.abandon_missing_issues, repo, keep)
        await asyncio.to_thread(self._db.set_issue_index_last_pruned, repo, _utcnow_iso())
        if removed:
            log.info("issue index pruned deleted rows", extra={"repo": repo, "removed": removed})
        if settled:
            log.info("work items settled for deleted issues", extra={"repo": repo, "count": len(settled)})
        return removed


__all__ = [
    "IssueIndexSync",
    "ParsedSearchQuery",
    "duplicate_candidates",
    "entry_state",
    "ingest_webhook_payload",
    "parse_search_query",
]
