"""SQLite-backed durable event queue + bot state."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from carter_omp.github_client import IssueIndexEntry

# Solution-memory retrieval: bm25 alone lets one common word win. A hit must
# share at least this many distinctive terms with the incoming request,
# otherwise no memory is injected at all (audit finding D).
_SOLUTION_MIN_SHARED_TERMS = 2
_SOLUTION_MIN_TERM_LENGTH = 4
_SOLUTION_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "when",
        "then",
        "than",
        "does",
        "doesn",
        "cannot",
        "not",
        "but",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "its",
        "you",
        "your",
        "our",
        "all",
        "any",
        "may",
        "can",
        "will",
        "would",
        "should",
        "could",
        "one",
        "same",
        "after",
        "before",
        "over",
        "under",
        "again",
        "still",
        "only",
        "also",
        "more",
        "most",
        "some",
        "such",
        "very",
        "just",
        "like",
        "make",
        "made",
        "gets",
        "got",
        "without",
        "because",
        "which",
        "where",
        "what",
        "issue",
        "error",
        "fails",
    }
)


def _retrieval_terms(text: str) -> set[str]:
    """Distinctive lowercase words used to judge retrieval relevance."""
    return {
        token
        for token in re.findall(r"[a-z0-9_]+", text.lower())
        if len(token) >= _SOLUTION_MIN_TERM_LENGTH and token not in _SOLUTION_STOPWORDS
    }


# Tool-call audit: arguments and results are stored for replay, but a model can
# accidentally pass a credential (or a tool can echo one). Redact by field name
# and prune old rows so the audit trail is useful without becoming a secret
# store (audit 9).
_SECRET_FIELD_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|private[_-]?key|credential|authorization|dsn)",
    re.IGNORECASE,
)


def _redact_audit_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: "[redacted]" if _SECRET_FIELD_RE.search(str(key)) else _redact_audit_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_audit_value(item) for item in value]
    return value


EventState = Literal["queued", "running", "done", "failed", "skipped"]
INACTIVE_EVENT_STATES: tuple[EventState, ...] = ("done", "failed", "skipped")

IssueState = Literal[
    "new",
    "reproducing",
    "fixing",
    "reviewing",
    "opened",
    "merged",
    "closed",
    "needs_info",
    "abandoned",
]

ReleaseState = Literal["awaiting_ci", "fixing", "green", "failed", "superseded"]

# Issue states that mean a run is (or should be) in flight. Anything outside
# this set — `opened`, `merged`, `closed`, `needs_info`, `abandoned` — is a
# settled outcome a redispatch must not touch.
STRANDED_ISSUE_STATES: tuple[IssueState, ...] = ("new", "reproducing", "fixing", "reviewing")

# Delivery-id prefix that marks a sweeper-issued re-queue, so the cap counts
# redispatches (not the original delivery's own retries).
REDISPATCH_PREFIX = "redispatch-"

# Recorded when an operator stops a run (`@bot stop`, the dashboard's cancel).
# The cancelled row stays `failed` while the issue keeps its in-flight state, so
# the redispatch sweeper must treat this reason as "settled by a human" and never
# re-queue it. Matched as a substring: the worker can record it wrapped in its
# own exception text.
CANCEL_REASON = "cancelled by operator"

# Failures worth one more attempt when a trigger died before the issue was
# registered. Everything else is deterministic — a bad payload, a validation
# error, a rejected credential — where another run only burns tokens to fail
# the same way. Matched case-insensitively against `last_error`.
TRANSIENT_FAILURE_MARKERS: tuple[str, ...] = (
    "name resolution",
    "temporary failure",
    "connecterror",
    "connecttimeout",
    "readtimeout",
    "writetimeout",
    "remoteprotocolerror",
    "connection reset",
    "connection refused",
    "timed out",
    "timeout",
    "rate limit",
    " 429",
    " 502",
    " 503",
    " 504",
    "database is locked",
    "rpc process exited",
)


# trace:v1 id=impl.db-is-transient-failure work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
def is_transient_failure(text: str | None) -> bool:
    """Whether a terminal event failure is worth another run."""
    if not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in TRANSIENT_FAILURE_MARKERS)


SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS events (
  delivery_id   TEXT PRIMARY KEY,
  event_type    TEXT NOT NULL,
  repo          TEXT,
  issue_key     TEXT,
  payload_json  TEXT NOT NULL,
  received_at   TEXT NOT NULL,
  state         TEXT NOT NULL
    CHECK (state IN ('queued','running','done','failed','skipped')),
  attempts      INTEGER NOT NULL DEFAULT 0,
  last_error    TEXT,
  started_at    TEXT,
  finished_at   TEXT,
  model         TEXT,
  crash_count   INTEGER NOT NULL DEFAULT 0,
  resume_on_start INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS events_state_received
  ON events(state, received_at);

CREATE INDEX IF NOT EXISTS events_issue_state
  ON events(issue_key, state);

-- The dashboard's `recent_events` panel asks for the newest 25 rows with
-- `ORDER BY received_at DESC LIMIT 25`. Without this index SQLite sorts every
-- event row — payload_json included, ~25 KB each — under the global DB lock on
-- every 3 s poll. At 32k events that is ~2 s per request; concurrent polls then
-- queue behind the lock and the whole console stops rendering.
CREATE INDEX IF NOT EXISTS events_received
  ON events(received_at DESC);

CREATE TABLE IF NOT EXISTS issues (
  key            TEXT PRIMARY KEY,
  repo           TEXT NOT NULL,
  number         INTEGER NOT NULL,
  branch         TEXT,
  session_dir    TEXT,
  pr_number      INTEGER,
  state          TEXT NOT NULL,
  classification TEXT,         -- bug|enhancement|question|proposal|documentation|wontfix|invalid|duplicate
  updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS releases (
  key             TEXT PRIMARY KEY,
  repo            TEXT NOT NULL,
  tag             TEXT NOT NULL,
  version         TEXT NOT NULL,
  state           TEXT NOT NULL
    CHECK (state IN ('awaiting_ci','fixing','green','failed','superseded')),
  current_sha     TEXT NOT NULL,
  last_failed_sha TEXT,
  rounds          INTEGER NOT NULL DEFAULT 0,
  last_error      TEXT,
  session_dir     TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS releases_repo ON releases(repo, updated_at);

CREATE TABLE IF NOT EXISTS tool_calls (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_key     TEXT NOT NULL,
  tool          TEXT NOT NULL,
  args_json     TEXT NOT NULL,
  result_json   TEXT,
  error         TEXT,
  ts            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_calls_issue ON tool_calls(issue_key, ts);

CREATE TABLE IF NOT EXISTS runs (
  id                TEXT PRIMARY KEY,
  delivery_id       TEXT NOT NULL,
  repo_id           INTEGER NOT NULL,
  repo              TEXT NOT NULL,
  issue_number      INTEGER,
  pr_number         INTEGER,
  actor_id          INTEGER NOT NULL,
  actor_login       TEXT NOT NULL,
  trigger_kind      TEXT NOT NULL,
  trigger_object_id INTEGER,
  trigger_value     TEXT NOT NULL DEFAULT '',
  policy_version    TEXT NOT NULL,
  capabilities_json TEXT NOT NULL DEFAULT '[]',
  authorized_at     TEXT NOT NULL,
  state             TEXT NOT NULL DEFAULT 'queued'
);
CREATE INDEX IF NOT EXISTS runs_delivery ON runs(delivery_id);

CREATE TABLE IF NOT EXISTS authorization_decisions (
  delivery_id   TEXT PRIMARY KEY,
  repo_id       INTEGER,
  actor_id      INTEGER,
  actor_login   TEXT,
  event_type    TEXT NOT NULL,
  action        TEXT NOT NULL DEFAULT '',
  trigger_kind  TEXT,
  authorized    INTEGER NOT NULL,
  reason        TEXT NOT NULL,
  policy_version TEXT NOT NULL,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pr_review_comments (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_key   TEXT NOT NULL,
  path        TEXT NOT NULL,
  line        INTEGER NOT NULL,
  side        TEXT NOT NULL DEFAULT 'RIGHT',
  start_line  INTEGER,
  start_side  TEXT,
  body        TEXT NOT NULL,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pr_review_comments_key
  ON pr_review_comments(issue_key);

CREATE TABLE IF NOT EXISTS submissions (
  delivery_id   TEXT PRIMARY KEY,
  login         TEXT NOT NULL,
  repo          TEXT,
  ts            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS submissions_login_ts ON submissions(login, ts);

CREATE TABLE IF NOT EXISTS pending_closures (
  issue_key     TEXT PRIMARY KEY,
  repo          TEXT NOT NULL,
  number        INTEGER NOT NULL,
  comment_id    INTEGER NOT NULL,
  issue_author  TEXT NOT NULL,
  close_at      TEXT NOT NULL,
  state         TEXT NOT NULL CHECK (state IN ('pending','claimed','closed','cancelled')),
  cancel_reason TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pending_closures_state_close_at
  ON pending_closures(state, close_at);

-- Local mirror of every issue/PR in allowlisted repos, kept fresh by webhook
-- upserts plus the periodic `IssueIndexSync` reconciler. `gh_search_issues`
-- serves from here so triage lookups cost no GitHub API calls.
CREATE TABLE IF NOT EXISTS issue_index (
  repo         TEXT NOT NULL,
  number       INTEGER NOT NULL,
  is_pr        INTEGER NOT NULL DEFAULT 0,
  title        TEXT NOT NULL DEFAULT '',
  body         TEXT NOT NULL DEFAULT '',
  state        TEXT NOT NULL DEFAULT 'open',
  state_reason TEXT NOT NULL DEFAULT '',
  merged_at    TEXT NOT NULL DEFAULT '',
  author       TEXT NOT NULL DEFAULT '',
  labels_json  TEXT NOT NULL DEFAULT '[]',
  comments     INTEGER NOT NULL DEFAULT 0,
  created_at   TEXT NOT NULL DEFAULT '',
  updated_at   TEXT NOT NULL DEFAULT '',
  html_url     TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (repo, number)
);
CREATE INDEX IF NOT EXISTS issue_index_repo_updated
  ON issue_index(repo, updated_at);

CREATE VIRTUAL TABLE IF NOT EXISTS issue_index_fts USING fts5(
  title, body, content='issue_index', content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS issue_index_ai AFTER INSERT ON issue_index BEGIN
  INSERT INTO issue_index_fts(rowid, title, body) VALUES (new.rowid, new.title, new.body);
END;
CREATE TRIGGER IF NOT EXISTS issue_index_ad AFTER DELETE ON issue_index BEGIN
  INSERT INTO issue_index_fts(issue_index_fts, rowid, title, body)
    VALUES ('delete', old.rowid, old.title, old.body);
END;
CREATE TRIGGER IF NOT EXISTS issue_index_au AFTER UPDATE ON issue_index BEGIN
  INSERT INTO issue_index_fts(issue_index_fts, rowid, title, body)
    VALUES ('delete', old.rowid, old.title, old.body);
  INSERT INTO issue_index_fts(rowid, title, body) VALUES (new.rowid, new.title, new.body);
END;

-- Friction reports the bot filed about the harness itself, keyed by a
-- fingerprint of the report title. GitHub's issue *list* needs several seconds
-- to show a just-created issue (measured: invisible at +0/+1/+3s, visible at
-- +6s), so a lookup against GitHub alone files a duplicate for every
-- back-to-back run that hits the same wall. The orchestrator's DB is
-- consistent immediately and shared by every run.
CREATE TABLE IF NOT EXISTS self_reports (
  fingerprint  TEXT PRIMARY KEY,
  issue_number INTEGER NOT NULL,
  url          TEXT NOT NULL DEFAULT '',
  title        TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);

-- Solution entries: what a run learned the hard way, written so the *next*
-- run facing the same wall gets the answer at kickoff instead of
-- re-deriving it. `trigger_desc` decides retrieval (FTS-matched against the
-- incoming directive); `body` is injected verbatim. `hits`/`last_hit_at`
-- record reuse; `stale` marks entries a human pruned (kept for audit, never
-- retrieved).
-- Terminal outcome per delivery. "done" is a queue state; this is the
-- quality view: resolved means a terminal action landed, incomplete means the
-- agent stopped without one (audit 4).
CREATE TABLE IF NOT EXISTS outcomes (
  delivery_id TEXT PRIMARY KEY,
  issue_key   TEXT NOT NULL,
  outcome     TEXT NOT NULL
    CHECK (outcome IN ('resolved','needs_input','incomplete','cancelled','infra_failed')),
  verified_by TEXT NOT NULL DEFAULT '',
  rework_of   TEXT,
  recorded_at TEXT NOT NULL
);

-- Phase timeline per delivery: investigation, reproduction, implementation,
-- verification, publication. Powers the run replay (audit 4).
CREATE TABLE IF NOT EXISTS run_phases (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  delivery_id TEXT NOT NULL,
  issue_key   TEXT NOT NULL,
  phase       TEXT NOT NULL,
  detail      TEXT NOT NULL DEFAULT '',
  ts          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS run_phases_delivery ON run_phases(delivery_id, id);

-- Host-built verification receipts: what actually ran for a head SHA. The
-- model may describe the evidence; it never supplies these rows (audit 3).
CREATE TABLE IF NOT EXISTS verification_receipts (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_key   TEXT NOT NULL,
  head_sha    TEXT NOT NULL,
  base_sha    TEXT NOT NULL,
  source      TEXT NOT NULL,
  phases_json TEXT NOT NULL,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS verification_receipts_head
  ON verification_receipts(issue_key, head_sha);

-- Exactly-once ledger for GitHub side effects. A row is written before the
-- API call and resolved after it, so a retry can reconcile against GitHub's
-- actual state instead of repeating a partial batch (audit 1).
CREATE TABLE IF NOT EXISTS side_effects (
  scope      TEXT NOT NULL,   -- issue key the action belongs to
  logical_id TEXT NOT NULL,   -- stable id derived from the action's content
  kind       TEXT NOT NULL,   -- comment | review | pr | labels | push
  identity   TEXT NOT NULL,   -- reconciliation key (target, head, etc.)
  state      TEXT NOT NULL CHECK (state IN ('pending','done','failed')),
  remote_id  TEXT NOT NULL DEFAULT '',
  error      TEXT,
  attempts   INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (scope, logical_id)
);

-- The PR head a review was based on. Submitting a review against a head that
-- has since moved would anchor findings to code nobody reviewed (audit 8).
CREATE TABLE IF NOT EXISTS review_heads (
  issue_key  TEXT PRIMARY KEY,
  head_sha   TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Classification corrections: the label an issue carried, the label it now
-- carries, and the evidence that forced the change. Append-only so a
-- corrected verdict never erases the original one.
CREATE TABLE IF NOT EXISTS assessment_revisions (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_key   TEXT NOT NULL,
  old_primary TEXT NOT NULL,
  new_primary TEXT NOT NULL,
  evidence    TEXT NOT NULL,
  ts          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS assessment_revisions_issue ON assessment_revisions(issue_key, ts);

-- Items already addressed on the bot's own PRs (review comments, reviews,
-- issue comments, failing workflow runs, merge conflicts). The own-PR watcher
-- and webhook router collect only unhandled items, so the same comment or
-- failed run cannot trigger a fresh model run on every sweep.
CREATE TABLE IF NOT EXISTS pr_followup_items (
  issue_key   TEXT NOT NULL,
  kind        TEXT NOT NULL,
  item_key    TEXT NOT NULL,
  handled_at  TEXT NOT NULL,
  PRIMARY KEY (issue_key, kind, item_key)
);

-- Small durable state for the own-PR tracker: CI debounce timestamps,
-- human-feedback batch deadlines, missing-check first-seen marks, queue
-- transitions and open-thread reminder backoff.
CREATE TABLE IF NOT EXISTS pr_followup_observations (
  issue_key   TEXT NOT NULL,
  obs_key     TEXT NOT NULL,
  value       TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (issue_key, obs_key)
);

-- Per-item dispatch claims written just before a follow-up turn runs and
-- released if it fails, so a crash/retry neither drops nor re-dispatches work.
CREATE TABLE IF NOT EXISTS pr_followup_dispatches (
  issue_key   TEXT NOT NULL,
  kind        TEXT NOT NULL,
  item_key    TEXT NOT NULL,
  delivery_id TEXT NOT NULL,
  claimed_at  TEXT NOT NULL,
  PRIMARY KEY (issue_key, kind, item_key)
);
CREATE INDEX IF NOT EXISTS pr_followup_dispatches_delivery
  ON pr_followup_dispatches(delivery_id);

CREATE TABLE IF NOT EXISTS solution_entries (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  trigger_desc TEXT NOT NULL,
  body         TEXT NOT NULL,
  source_key   TEXT NOT NULL DEFAULT '',
  hits         INTEGER NOT NULL DEFAULT 0,
  created_at   TEXT NOT NULL,
  last_hit_at  TEXT NOT NULL DEFAULT '',
  stale        INTEGER NOT NULL DEFAULT 0
);

CREATE VIRTUAL TABLE IF NOT EXISTS solution_entries_fts USING fts5(
  trigger_desc, body, content='solution_entries', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS solution_entries_ai AFTER INSERT ON solution_entries BEGIN
  INSERT INTO solution_entries_fts(rowid, trigger_desc, body) VALUES (new.rowid, new.trigger_desc, new.body);
END;
CREATE TRIGGER IF NOT EXISTS solution_entries_ad AFTER DELETE ON solution_entries BEGIN
  INSERT INTO solution_entries_fts(solution_entries_fts, rowid, trigger_desc, body)
    VALUES ('delete', old.rowid, old.trigger_desc, old.body);
END;
CREATE TRIGGER IF NOT EXISTS solution_entries_au AFTER UPDATE ON solution_entries BEGIN
  INSERT INTO solution_entries_fts(solution_entries_fts, rowid, trigger_desc, body)
    VALUES ('delete', old.rowid, old.trigger_desc, old.body);
  INSERT INTO solution_entries_fts(rowid, trigger_desc, body) VALUES (new.rowid, new.trigger_desc, new.body);
END;

-- Per-repo reconcile watermark: the max `updated_at` the sync has fully
-- ingested. Absent row = repo never backfilled.
CREATE TABLE IF NOT EXISTS issue_index_sync (
  repo        TEXT PRIMARY KEY,
  last_synced TEXT NOT NULL
);

-- Per-repo deletion-sweep timestamp. Incremental syncs cannot see deletions,
-- so a full enumeration runs on this cadence and drops vanished rows.
CREATE TABLE IF NOT EXISTS issue_index_prune (
  repo        TEXT PRIMARY KEY,
  last_pruned TEXT NOT NULL
);
"""


def _utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _utc_after(seconds: float) -> str:
    """UTC timestamp `seconds` in the future, same sortable format as `_utcnow`."""
    return (datetime.now(UTC) + timedelta(seconds=max(seconds, 0.0))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def iso_seconds_ago(seconds: float) -> str:
    """ISO-UTC timestamp for `seconds` ago, matching the format `_utcnow` writes."""
    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(slots=True, frozen=True)
class EventRow:
    delivery_id: str
    event_type: str
    repo: str | None
    issue_key: str | None
    payload: dict[str, Any]
    received_at: str
    state: EventState
    attempts: int
    last_error: str | None


@dataclass(slots=True, frozen=True)
class IssueRow:
    key: str
    repo: str
    number: int
    branch: str | None
    session_dir: str | None
    pr_number: int | None
    state: IssueState
    updated_at: str
    classification: str | None = None


@dataclass(slots=True, frozen=True)
class ReleaseRow:
    """Durable state for one release tag's CI repair loop."""

    key: str
    repo: str
    tag: str
    version: str
    state: ReleaseState
    current_sha: str
    last_failed_sha: str | None
    rounds: int
    last_error: str | None
    session_dir: str | None
    created_at: str
    updated_at: str


@dataclass(slots=True, frozen=True)
class StagedReviewComment:
    id: int
    issue_key: str
    path: str
    line: int
    side: str
    body: str
    created_at: str
    start_line: int | None = None
    start_side: str | None = None


def _event_row_from_db_row(row: sqlite3.Row) -> EventRow:
    return EventRow(
        delivery_id=row["delivery_id"],
        event_type=row["event_type"],
        repo=row["repo"],
        issue_key=row["issue_key"],
        payload=json.loads(row["payload_json"]),
        received_at=row["received_at"],
        state=row["state"],
        attempts=int(row["attempts"]),
        last_error=row["last_error"],
    )


def _release_row_from_db_row(row: sqlite3.Row) -> ReleaseRow:
    return ReleaseRow(
        key=row["key"],
        repo=row["repo"],
        tag=row["tag"],
        version=row["version"],
        state=row["state"],
        current_sha=row["current_sha"],
        last_failed_sha=row["last_failed_sha"],
        rounds=int(row["rounds"]),
        last_error=row["last_error"],
        session_dir=row["session_dir"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


@dataclass(slots=True, frozen=True)
class SubmissionAdmission:
    accepted: bool
    duplicate: bool
    used: int


PendingClosureState = Literal["pending", "claimed", "closed", "cancelled"]


@dataclass(slots=True, frozen=True)
class PendingClosureRow:
    issue_key: str
    repo: str
    number: int
    comment_id: int
    issue_author: str
    close_at: str
    state: PendingClosureState
    cancel_reason: str | None
    created_at: str
    updated_at: str


def _pending_closure_from_row(row: sqlite3.Row) -> PendingClosureRow:
    return PendingClosureRow(
        issue_key=row["issue_key"],
        repo=row["repo"],
        number=int(row["number"]),
        comment_id=int(row["comment_id"]),
        issue_author=row["issue_author"],
        close_at=row["close_at"],
        state=row["state"],
        cancel_reason=row["cancel_reason"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def issue_key(repo: str, number: int) -> str:
    return f"{repo}#{number}"


# trace:v1 id=impl.db-database work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
class Database:
    """Thread-safe sqlite wrapper. One connection per thread via locks."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
        with self._txn():
            self._migrate()

    # trace:v1 id=impl.db-migrate work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def _migrate(self) -> None:
        # SQLite-friendly forward migrations. Each is idempotent.
        issue_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(issues)").fetchall()}
        if "classification" not in issue_cols:
            self._conn.execute("ALTER TABLE issues ADD COLUMN classification TEXT")
        event_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(events)").fetchall()}
        if "model" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN model TEXT")
        if "available_at" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN available_at TEXT")
        if "crash_count" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN crash_count INTEGER NOT NULL DEFAULT 0")
        if "resume_on_start" not in event_cols:
            self._conn.execute("ALTER TABLE events ADD COLUMN resume_on_start INTEGER NOT NULL DEFAULT 0")
            # Older versions could leave either kind of interruption running.
            # Give those deliveries one immediate resume to preserve upgrades.
            self._conn.execute("UPDATE events SET resume_on_start=1 WHERE state='running'")
        # Run telemetry, written once per run by the worker from `RunStats`.
        # Kept on `events` (not a side table): one row per run already exists
        # here, the dashboard reads these rows anyway, and the columns stay
        # sum-able for spend aggregates.
        for column, kind in (
            ("fallback_model", "TEXT"),
            ("duration_ms", "INTEGER"),
            ("cost_usd", "REAL"),
            ("cache_cost_usd", "REAL"),
            ("tokens_miss", "INTEGER"),
            ("tokens_out", "INTEGER"),
            ("tokens_cache_read", "INTEGER"),
            ("tokens_cache_write", "INTEGER"),
        ):
            if column not in event_cols:
                self._conn.execute(f"ALTER TABLE events ADD COLUMN {column} {kind}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # trace:v1 id=impl.db-txn work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    @contextmanager
    def _txn(self) -> Generator[sqlite3.Connection, None, None]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    # ---- events ----
    def record_event(
        self,
        *,
        delivery_id: str,
        event_type: str,
        repo: str | None,
        issue_key: str | None,
        payload: Mapping[str, Any],
        state: EventState = "queued",
        last_error: str | None = None,
    ) -> bool:
        """Insert a webhook event. Returns False if duplicate (by delivery id).

        `last_error` is the reason text surfaced on the dashboard for non-queued
        states (skipped, failed). Ignored when state == 'queued'.
        """
        now = _utcnow()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO events
                  (delivery_id, event_type, repo, issue_key, payload_json, received_at, state, last_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    event_type,
                    repo,
                    issue_key,
                    json.dumps(payload, separators=(",", ":")),
                    now,
                    state,
                    last_error,
                ),
            )
            return cur.rowcount > 0

    def claim_next_event(self) -> EventRow | None:
        """Atomically dequeue one unblocked queued event into running state."""
        with self._txn() as conn:
            now = _utcnow()
            row = conn.execute(
                """
                SELECT queued.delivery_id, queued.event_type, queued.repo, queued.issue_key,
                       queued.payload_json, queued.received_at, queued.state, queued.attempts,
                       queued.last_error
                FROM events AS queued
                WHERE queued.state = 'queued'
                  AND (queued.available_at IS NULL OR queued.available_at <= ?)
                  AND (
                    queued.issue_key IS NULL
                    OR NOT EXISTS (
                      SELECT 1
                      FROM events AS running
                      WHERE running.state = 'running'
                        AND running.issue_key = queued.issue_key
                    )
                  )
                ORDER BY queued.received_at
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE events SET state='running', attempts=attempts+1, resume_on_start=0, started_at=? "
                "WHERE delivery_id=?",
                (now, row["delivery_id"]),
            )
            return EventRow(
                delivery_id=row["delivery_id"],
                event_type=row["event_type"],
                repo=row["repo"],
                issue_key=row["issue_key"],
                payload=json.loads(row["payload_json"]),
                received_at=row["received_at"],
                state="running",
                attempts=int(row["attempts"]) + 1,
                last_error=row["last_error"],
            )

    def mark_event(self, delivery_id: str, state: EventState, *, error: str | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE events SET state=?, last_error=?, finished_at=? WHERE delivery_id=?",
                (state, error, _utcnow(), delivery_id),
            )

    def set_event_model(self, delivery_id: str, model: str) -> None:
        """Persist the model the worker actually picked for this event.

        Called once per run, right after `pick_model()`, so the dashboard and
        post-mortems can attribute behavior to the exact model used.
        """
        with self._lock:
            self._conn.execute(
                "UPDATE events SET model=? WHERE delivery_id=?",
                (model, delivery_id),
            )

    # trace:v1 id=impl.db-event-telemetry work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def set_event_telemetry(
        self,
        delivery_id: str,
        *,
        fallback_model: str | None,
        duration_ms: int,
        cost_usd: float,
        cache_cost_usd: float,
        miss_tokens: int,
        output_tokens: int,
        cache_read_tokens: int,
        cache_write_tokens: int,
    ) -> None:
        """Persist one run's telemetry (model spend + fallback) on its event.

        Written once when the run ends, success or not, so the console can
        report duration, spend, cache buckets and whether the configured model
        actually answered. Best-effort by the caller: telemetry is
        observability, never a reason to fail a run.
        """
        with self._lock:
            self._conn.execute(
                """
                UPDATE events SET fallback_model=?, duration_ms=?, cost_usd=?, cache_cost_usd=?,
                       tokens_miss=?, tokens_out=?, tokens_cache_read=?, tokens_cache_write=?
                WHERE delivery_id=?
                """,
                (
                    fallback_model,
                    int(duration_ms),
                    float(cost_usd),
                    float(cache_cost_usd),
                    int(miss_tokens),
                    int(output_tokens),
                    int(cache_read_tokens),
                    int(cache_write_tokens),
                    delivery_id,
                ),
            )

    # trace:v1 id=impl.db-pending-events work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def pending_events(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Queued events with their retry backoff, soonest first."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT delivery_id, event_type, repo, issue_key, attempts, received_at, available_at
                FROM events WHERE state = 'queued'
                ORDER BY COALESCE(available_at, received_at) ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    # trace:v1 id=impl.db-dead-letter-events work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def dead_letter_events(self, *, max_attempts: int, limit: int = 20) -> list[dict[str, Any]]:
        """Events that burned their retry budget: terminal failures worth eyes."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT delivery_id, event_type, repo, issue_key, attempts, received_at, finished_at,
                       last_error, model, fallback_model
                FROM events WHERE state = 'failed' AND attempts >= ?
                ORDER BY COALESCE(finished_at, received_at) DESC
                LIMIT ?
                """,
                (max_attempts, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    # trace:v1 id=impl.db-stranded-issues work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def stranded_issues(self, *, max_attempts: int, since: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Issues whose run died terminally with nothing left to dispatch.

        A failed event is terminal, so an issue caught mid-flight — no queued or
        running event to carry it — never gets another attempt and just sits in
        its state. These are the rows a redispatch sweeper can safely re-queue;
        `redispatches` counts the re-queues already spent so the caller can cap
        them.

        Also covers failures on issues that never got an `issues` row: a first
        trigger that dies before the issue is registered (the github-proxy was
        down, so the run failed on `name resolution`) has no row for the
        in-flight sweep to find, and the trigger was silently lost.

        `since` bounds the orphan branch to recent failures. Without it an
        outage sweep resurrects week-old work: a failed `issue_comment` on
        autolight#8 (2026-10-12) was re-run six days later, long after the PR it
        belonged to had merged. An outage worth recovering from is measured in
        hours, not days.
        """
        states = ",".join("?" * len(STRANDED_ISSUE_STATES))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT i.key, i.repo, i.number, i.state,
                       (SELECT COUNT(*) FROM events e
                         WHERE e.issue_key = i.key
                           AND e.delivery_id LIKE '{REDISPATCH_PREFIX}%') AS redispatches
                FROM issues i
                WHERE i.state IN ({states})
                  AND NOT EXISTS (SELECT 1 FROM events e
                                   WHERE e.issue_key = i.key
                                     AND e.state IN ('queued', 'running'))
                  AND EXISTS (SELECT 1 FROM events e
                               WHERE e.issue_key = i.key
                                 AND e.state = 'failed'
                                 AND e.attempts >= ?
                                 AND COALESCE(e.last_error, '') NOT LIKE '%' || ? || '%'
                                 AND e.rowid = (SELECT MAX(e2.rowid) FROM events e2
                                                 WHERE e2.issue_key = i.key
                                                   AND e2.state <> 'skipped'))
                ORDER BY i.updated_at ASC
                LIMIT ?
                """,
                (*STRANDED_ISSUE_STATES, max_attempts, CANCEL_REASON, limit),
            ).fetchall()
            orphans = self._conn.execute(
                f"""
                SELECT e.issue_key AS key, e.last_error AS last_error,
                       (SELECT COUNT(*) FROM events r
                         WHERE r.issue_key = e.issue_key
                           AND r.delivery_id LIKE '{REDISPATCH_PREFIX}%') AS redispatches
                FROM events e
                WHERE e.state = 'failed'
                  AND e.issue_key IS NOT NULL
                  AND e.attempts >= ?
                  AND COALESCE(e.last_error, '') NOT LIKE '%' || ? || '%'
                  AND NOT EXISTS (SELECT 1 FROM issues i WHERE i.key = e.issue_key)
                  AND NOT EXISTS (SELECT 1 FROM events q
                                   WHERE q.issue_key = e.issue_key
                                     AND q.state IN ('queued', 'running'))
                  AND (? IS NULL OR e.received_at >= ?)
                  AND e.rowid = (SELECT MAX(e2.rowid) FROM events e2
                                  WHERE e2.issue_key = e.issue_key
                                    AND e2.state <> 'skipped')
                ORDER BY e.received_at ASC
                LIMIT ?
                """,
                (max_attempts, CANCEL_REASON, since, since, limit),
            ).fetchall()

        out = [dict(row) for row in rows]
        seen = {str(row["key"]) for row in out}
        for row in orphans:
            # A deterministic failure (bad payload, validation, rejected
            # credential) is not worth another run: retrying only burns tokens
            # to fail identically. Only transient errors get the extra attempt.
            if not is_transient_failure(row["last_error"]):
                continue
            key = str(row["key"])
            if key in seen:
                continue
            seen.add(key)
            repo, _, number = key.rpartition("#")
            out.append(
                {
                    "key": key,
                    "repo": repo,
                    "number": int(number) if number.isdigit() else 0,
                    "state": None,
                    "redispatches": int(row["redispatches"]),
                }
            )
        return out[:limit]

    # trace:v1 id=impl.db-telemetry-summary work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def telemetry_summary(self, *, since: str | None = None) -> dict[str, Any]:
        """Spend + token totals over runs that carry telemetry.

        `fallback_runs` counts runs whose answering model differed from the
        configured one — the number that says whether the primary provider is
        actually serving traffic.
        """
        where = "WHERE cost_usd IS NOT NULL"
        params: list[Any] = []
        if since is not None:
            where += " AND COALESCE(finished_at, received_at) >= ?"
            params.append(since)
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT COUNT(*) AS runs,
                       COALESCE(SUM(cost_usd), 0) AS cost_usd,
                       COALESCE(SUM(cache_cost_usd), 0) AS cache_cost_usd,
                       COALESCE(SUM(tokens_miss), 0) AS miss_tokens,
                       COALESCE(SUM(tokens_out), 0) AS output_tokens,
                       COALESCE(SUM(tokens_cache_read), 0) AS cache_read_tokens,
                       COALESCE(SUM(tokens_cache_write), 0) AS cache_write_tokens,
                       COALESCE(SUM(CASE WHEN fallback_model IS NOT NULL THEN 1 ELSE 0 END), 0) AS fallback_runs
                FROM events {where}
                """,
                params,
            ).fetchone()
        return dict(row) if row is not None else {}

    # trace:v1 id=impl.db-recent-run-telemetry work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def recent_run_telemetry(self, *, limit: int = 12) -> list[dict[str, Any]]:
        """Newest runs that recorded telemetry, with the model that answered."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT delivery_id, event_type, repo, issue_key, state, attempts,
                       COALESCE(finished_at, received_at) AS ended_at,
                       model, fallback_model, duration_ms, cost_usd, cache_cost_usd,
                       tokens_miss, tokens_out, tokens_cache_read, tokens_cache_write, last_error
                FROM events WHERE cost_usd IS NOT NULL OR duration_ms IS NOT NULL
                ORDER BY COALESCE(finished_at, received_at) DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_event_for_resume(self, delivery_id: str) -> None:
        """Allow a deliberately interrupted running delivery to resume without backoff."""
        with self._lock:
            self._conn.execute(
                "UPDATE events SET resume_on_start=1 WHERE delivery_id=? AND state='running'",
                (delivery_id,),
            )

    # trace:v1 id=impl.db-reset-stuck-running work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def reset_stuck_running(self, *, max_retries: int, retry_delay_seconds: Callable[[int], float]) -> int:
        """Resolve running deliveries at boot, budgeting only abrupt orchestrator exits."""
        with self._txn() as conn:
            resumed = conn.execute(
                "UPDATE events SET state='queued', available_at=NULL, resume_on_start=0 "
                "WHERE state='running' AND resume_on_start=1"
            ).rowcount
            crashed = conn.execute("SELECT delivery_id, crash_count FROM events WHERE state='running'").fetchall()
            for row in crashed:
                crash_count = row["crash_count"] + 1
                error = f"Orchestrator exited while the event was running (crash {crash_count})"
                if crash_count <= max_retries:
                    state, available_at, finished_at = "queued", _utc_after(retry_delay_seconds(crash_count)), None
                    error += "; retry scheduled"
                else:
                    state, available_at, finished_at = "failed", None, _utcnow()
                    error += "; crash retry budget exhausted"
                conn.execute(
                    "UPDATE events SET state=?, crash_count=?, last_error=?, available_at=?, finished_at=? "
                    "WHERE delivery_id=?",
                    (state, crash_count, error, available_at, finished_at, row["delivery_id"]),
                )
                if state == "failed":
                    conn.execute(
                        "DELETE FROM pr_followup_dispatches WHERE delivery_id=?",
                        (row["delivery_id"],),
                    )
            return resumed + len(crashed)

    def list_events(self, *, limit: int = 50) -> list[EventRow]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT delivery_id, event_type, repo, issue_key, payload_json, received_at,
                       state, attempts, last_error
                FROM events
                ORDER BY received_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            EventRow(
                delivery_id=row["delivery_id"],
                event_type=row["event_type"],
                repo=row["repo"],
                issue_key=row["issue_key"],
                payload=json.loads(row["payload_json"]),
                received_at=row["received_at"],
                state=row["state"],
                attempts=int(row["attempts"]),
                last_error=row["last_error"],
            )
            for row in rows
        ]

    def remove_event(self, delivery_id: str) -> None:
        """Hard-delete an event row. Used to clear stale state before a manual re-trigger."""
        with self._lock:
            self._conn.execute("DELETE FROM events WHERE delivery_id=?", (delivery_id,))

    def replace_event_if_state_in(
        self,
        *,
        delivery_id: str,
        event_type: str,
        repo: str | None,
        issue_key: str | None,
        payload: Mapping[str, Any],
        state: EventState = "queued",
        allowed_existing_states: tuple[EventState, ...],
    ) -> bool:
        """Replace an existing event only when its current state is permitted."""
        now = _utcnow()
        with self._txn() as conn:
            row = conn.execute(
                "SELECT state FROM events WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if row is not None:
                if row["state"] not in allowed_existing_states:
                    return False
                conn.execute("DELETE FROM events WHERE delivery_id = ?", (delivery_id,))
            conn.execute(
                """
                INSERT INTO events
                  (delivery_id, event_type, repo, issue_key, payload_json, received_at, state)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    event_type,
                    repo,
                    issue_key,
                    json.dumps(payload, separators=(",", ":")),
                    now,
                    state,
                ),
            )
            return True

    def latest_event_for_issue(
        self, key: str, *, include_skipped: bool = False, exclude_delivery: str | None = None
    ) -> EventRow | None:
        """Return the newest event for an issue.

        By default this ignores `skipped` rows. Those are usually webhook noise
        (`issues.labeled ignored`, bot/self comments) and must not hide the last
        real processing run when the dashboard retries a failed issue.
        `exclude_delivery` drops one row (the caller's own in-flight event), so a
        `status` answer reports the run before it rather than itself.
        """
        state_filter = "" if include_skipped else "AND state <> 'skipped'"
        delivery_filter = ""
        params: list[Any] = [key]
        if exclude_delivery is not None:
            delivery_filter = "AND delivery_id <> ?"
            params.append(exclude_delivery)
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT delivery_id, event_type, repo, issue_key, payload_json, received_at,
                       state, attempts, last_error
                FROM events
                WHERE issue_key = ?
                  {state_filter}
                  {delivery_filter}
                ORDER BY received_at DESC, rowid DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
        if row is None:
            return None
        return _event_row_from_db_row(row)

    def latest_events_for_issues(
        self,
        keys: Iterable[str],
        *,
        include_skipped: bool = False,
    ) -> dict[str, EventRow]:
        """Return newest event rows keyed by issue key for a bounded issue set."""
        unique = tuple({k for k in keys if k})
        if not unique:
            return {}
        state_filter = "" if include_skipped else "AND state <> 'skipped'"
        out: dict[str, EventRow] = {}
        with self._lock:
            for start in range(0, len(unique), 500):
                batch = unique[start : start + 500]
                placeholders = ",".join("?" * len(batch))
                rows = self._conn.execute(
                    f"""
                    SELECT delivery_id, event_type, repo, issue_key, payload_json, received_at,
                           state, attempts, last_error
                    FROM events
                    WHERE issue_key IN ({placeholders})
                      {state_filter}
                    ORDER BY issue_key ASC, received_at DESC, rowid DESC
                    """,
                    batch,
                ).fetchall()
                for row in rows:
                    issue = row["issue_key"]
                    if issue not in out:
                        out[issue] = _event_row_from_db_row(row)
        return out

    def event_state_counts(self) -> dict[str, int]:
        """Return current row counts per event state, including states with zero rows."""
        with self._lock:
            rows = self._conn.execute("SELECT state, COUNT(*) AS n FROM events GROUP BY state").fetchall()
        counts: dict[str, int] = dict.fromkeys(("queued", "running", "done", "failed", "skipped"), 0)
        for row in rows:
            counts[row["state"]] = int(row["n"])
        return counts

    def latest_issue_event_state_counts(self) -> dict[str, int]:
        """Count each issue by its newest non-skipped event state.

        This is the dashboard's "current issue event" view: a later successful
        run clears an older failure for that issue, and ignored webhook noise
        does not make a failed issue look skipped.
        """
        counts: dict[str, int] = dict.fromkeys(("queued", "running", "done", "failed", "skipped"), 0)
        seen: set[str] = set()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT issue_key, state
                FROM events
                WHERE issue_key IS NOT NULL
                  AND state <> 'skipped'
                ORDER BY issue_key ASC, received_at DESC, rowid DESC
                """
            ).fetchall()
        for row in rows:
            key = row["issue_key"]
            if key in seen:
                continue
            seen.add(key)
            counts[row["state"]] += 1
        return counts

    def list_running_events(self) -> list[dict[str, Any]]:
        """Snapshot of currently-running events.

        Returns elapsed-time inputs (`started_at`) plus per-run telemetry:
        - `model`: the omp model the worker picked for this run, set after
          `pick_model()` so it reflects the actual pool selection.
        - `last_tool` / `last_tool_ts`: the most recent host-tool call audited
          on the same `issue_key` since `started_at`. Scoping by start time
          prevents stale entries from a prior run on the same issue leaking
          into the dashboard before this run has emitted any tool calls.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT e.delivery_id, e.event_type, e.repo, e.issue_key, e.received_at,
                       e.started_at, e.attempts, e.model,
                       (SELECT tool FROM tool_calls
                          WHERE issue_key = e.issue_key AND ts >= e.started_at
                          ORDER BY ts DESC LIMIT 1) AS last_tool,
                       (SELECT ts FROM tool_calls
                          WHERE issue_key = e.issue_key AND ts >= e.started_at
                          ORDER BY ts DESC LIMIT 1) AS last_tool_ts
                FROM events e
                WHERE e.state = 'running'
                ORDER BY COALESCE(e.started_at, e.received_at)
                """
            ).fetchall()
        return [
            {
                "delivery_id": r["delivery_id"],
                "event_type": r["event_type"],
                "repo": r["repo"],
                "issue_key": r["issue_key"],
                "received_at": r["received_at"],
                "started_at": r["started_at"],
                "attempts": int(r["attempts"]),
                "model": r["model"],
                "last_tool": r["last_tool"],
                "last_tool_ts": r["last_tool_ts"],
            }
            for r in rows
        ]

    # trace:v1 id=impl.db-event-finished-at work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def event_finished_at(self, delivery_id: str) -> str | None:
        """Return when an event settled, for watcher retry cooldowns."""
        with self._lock:
            row = self._conn.execute(
                "SELECT finished_at FROM events WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
        return str(row["finished_at"]) if row is not None and row["finished_at"] else None

    # trace:v1 id=impl.db-event-started-at work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def event_started_at(self, delivery_id: str) -> str | None:
        """Return when an event was claimed, used to detect completed side effects on recovery."""
        with self._lock:
            row = self._conn.execute(
                "SELECT started_at FROM events WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
        return str(row["started_at"]) if row is not None and row["started_at"] else None

    # trace:v1 id=impl.db-tool-call-since work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def successful_tool_call_since(self, issue_key: str, tools: Iterable[str], since: str) -> bool:
        """Whether one of `tools` succeeded on this issue at/after `since`."""
        names = [str(tool) for tool in tools if tool]
        if not names:
            return False
        placeholders = ",".join("?" * len(names))
        with self._lock:
            row = self._conn.execute(
                f"SELECT 1 FROM tool_calls WHERE issue_key=? AND error IS NULL AND ts >= ? "
                f"AND tool IN ({placeholders}) LIMIT 1",
                (issue_key, since, *names),
            ).fetchone()
        return row is not None

    def get_event(self, delivery_id: str) -> EventRow | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT delivery_id, event_type, repo, issue_key, payload_json, received_at,
                       state, attempts, last_error
                FROM events WHERE delivery_id = ?
                """,
                (delivery_id,),
            ).fetchone()
        if row is None:
            return None
        return EventRow(
            delivery_id=row["delivery_id"],
            event_type=row["event_type"],
            repo=row["repo"],
            issue_key=row["issue_key"],
            payload=json.loads(row["payload_json"]),
            received_at=row["received_at"],
            state=row["state"],
            attempts=int(row["attempts"]),
            last_error=row["last_error"],
        )

    def has_authorized_impl_event(self, issue_key: str) -> bool:
        """Return whether a non-skipped event on this issue carried implementation authorization."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT payload_json
                FROM events
                WHERE issue_key = ?
                  AND state <> 'skipped'
                ORDER BY received_at DESC
                """,
                (issue_key,),
            ).fetchall()
        for row in rows:
            payload = json.loads(row["payload_json"])
            directive = payload.get("_carter_omp_directive")
            if isinstance(directive, dict) and directive.get("authorizes_impl") is True:
                return True
        return False

    def requeue_event(
        self,
        delivery_id: str,
        *,
        from_states: tuple[EventState, ...] | None = None,
    ) -> bool:
        """Move an event back to queued without clobbering last_error.

        Returns True only when a row was actually transitioned. `from_states`
        restricts which current states may be requeued; callers use this to
        keep public retries from mutating queued/running rows while preserving
        internal recovery of a just-claimed running event.
        """
        with self._lock:
            if from_states is None:
                cur = self._conn.execute(
                    "UPDATE events SET state='queued', available_at=NULL WHERE delivery_id=?",
                    (delivery_id,),
                )
            elif not from_states:
                return False
            else:
                placeholders = ",".join("?" for _ in from_states)
                cur = self._conn.execute(
                    f"UPDATE events SET state='queued', available_at=NULL WHERE delivery_id=? AND state IN ({placeholders})",
                    (delivery_id, *from_states),
                )
            return cur.rowcount > 0

    def schedule_retry(self, delivery_id: str, *, delay_seconds: float, error: str | None = None) -> bool:
        """Re-queue a delivery for a future retry with backoff.

        Flips state back to 'queued' but stamps `available_at` so
        `claim_next_event` skips the row until the backoff elapses. `attempts`
        is left untouched (it was already incremented at claim) so the retry
        budget keeps counting down; `last_error` retains the failure reason for
        the dashboard. Only transitions a 'running'/'failed' row; returns
        whether a row changed.
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE events SET state='queued', last_error=?, available_at=?, finished_at=NULL "
                "WHERE delivery_id=? AND state IN ('running','failed')",
                (error, _utc_after(delay_seconds), delivery_id),
            )
            return cur.rowcount > 0

    # ---- releases ----
    def upsert_release(
        self,
        *,
        repo: str,
        tag: str,
        version: str,
        current_sha: str,
        session_dir: str | None,
    ) -> ReleaseRow:
        """Create release state once and preserve later lifecycle transitions."""
        key = f"{repo}#{tag}"
        now = _utcnow()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO releases
                  (key, repo, tag, version, state, current_sha, session_dir, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'awaiting_ci', ?, ?, ?, ?)
                """,
                (key, repo, tag, version, current_sha, session_dir, now, now),
            )
        row = self.get_release(key)
        assert row is not None
        return row

    def get_release(self, key: str) -> ReleaseRow | None:
        """Return state for one repository tag."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT key, repo, tag, version, state, current_sha, last_failed_sha,
                       rounds, last_error, session_dir, created_at, updated_at
                FROM releases
                WHERE key=?
                """,
                (key,),
            ).fetchone()
        return _release_row_from_db_row(row) if row is not None else None

    def get_active_release(self, repo: str) -> ReleaseRow | None:
        """Return the newest release still awaiting or repairing CI."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT key, repo, tag, version, state, current_sha, last_failed_sha,
                       rounds, last_error, session_dir, created_at, updated_at
                FROM releases
                WHERE repo=? AND state IN ('awaiting_ci','fixing')
                ORDER BY updated_at DESC, rowid DESC
                LIMIT 1
                """,
                (repo,),
            ).fetchone()
        return _release_row_from_db_row(row) if row is not None else None

    def set_release_state(self, key: str, state: ReleaseState, *, error: str | None = None) -> None:
        """Transition a release and replace its surfaced error."""
        with self._lock:
            self._conn.execute(
                "UPDATE releases SET state=?, last_error=?, updated_at=? WHERE key=?",
                (state, error, _utcnow(), key),
            )

    def set_release_sha(self, key: str, sha: str) -> None:
        """Record the tag's current authoritative commit."""
        with self._lock:
            self._conn.execute(
                "UPDATE releases SET current_sha=?, updated_at=? WHERE key=?",
                (sha, _utcnow(), key),
            )

    def bump_release_round(self, key: str, *, failed_sha: str) -> ReleaseRow:
        """Start another fix round for a failing release commit."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE releases
                SET rounds=rounds+1, last_failed_sha=?, state='fixing', last_error=NULL, updated_at=?
                WHERE key=?
                """,
                (failed_sha, _utcnow(), key),
            )
        row = self.get_release(key)
        assert row is not None
        return row

    def list_releases(self, limit: int = 50) -> list[ReleaseRow]:
        """List recently updated releases."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT key, repo, tag, version, state, current_sha, last_failed_sha,
                       rounds, last_error, session_dir, created_at, updated_at
                FROM releases
                ORDER BY updated_at DESC, rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [_release_row_from_db_row(row) for row in rows]

    # ---- issues ----
    def upsert_issue(
        self,
        *,
        key: str,
        repo: str,
        number: int,
        state: IssueState,
        branch: str | None = None,
        session_dir: str | None = None,
        pr_number: int | None = None,
    ) -> IssueRow:
        now = _utcnow()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO issues (key, repo, number, branch, session_dir, pr_number, state, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                  branch = COALESCE(excluded.branch, issues.branch),
                  session_dir = COALESCE(excluded.session_dir, issues.session_dir),
                  pr_number = COALESCE(excluded.pr_number, issues.pr_number),
                  state = excluded.state,
                  updated_at = excluded.updated_at
                """,
                (key, repo, number, branch, session_dir, pr_number, state, now),
            )
        got = self.get_issue(key)
        assert got is not None
        return got

    def set_issue_state(self, key: str, state: IssueState) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE issues SET state=?, updated_at=? WHERE key=?",
                (state, _utcnow(), key),
            )

    def set_issue_pr(self, key: str, pr_number: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE issues SET pr_number=?, updated_at=? WHERE key=?",
                (pr_number, _utcnow(), key),
            )

    def set_issue_classification(self, key: str, classification: str | None) -> None:
        """Record the triage primary type; `None` clears it so the next triage starts fresh."""
        with self._lock:
            self._conn.execute(
                "UPDATE issues SET classification=?, updated_at=? WHERE key=?",
                (classification, _utcnow(), key),
            )

    def set_issue_branch(self, key: str, branch: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE issues SET branch=?, updated_at=? WHERE key=?",
                (branch, _utcnow(), key),
            )

    def get_issue(self, key: str) -> IssueRow | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at FROM issues WHERE key=?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return IssueRow(
            key=row["key"],
            repo=row["repo"],
            number=int(row["number"]),
            branch=row["branch"],
            session_dir=row["session_dir"],
            pr_number=int(row["pr_number"]) if row["pr_number"] is not None else None,
            state=row["state"],
            updated_at=row["updated_at"],
            classification=row["classification"],
        )

    def find_issue_by_pr(self, repo: str, pr_number: int) -> IssueRow | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at FROM issues WHERE repo=? AND pr_number=?",
                (repo, pr_number),
            ).fetchone()
        if row is None:
            return None
        return IssueRow(
            key=row["key"],
            repo=row["repo"],
            number=int(row["number"]),
            branch=row["branch"],
            session_dir=row["session_dir"],
            pr_number=int(row["pr_number"]),
            state=row["state"],
            updated_at=row["updated_at"],
            classification=row["classification"],
        )

    def find_issue_by_branch(self, repo: str, branch: str) -> IssueRow | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at
                FROM issues
                WHERE repo=? AND branch=?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (repo, branch),
            ).fetchone()
        if row is None:
            return None
        return IssueRow(
            key=row["key"],
            repo=row["repo"],
            number=int(row["number"]),
            branch=row["branch"],
            session_dir=row["session_dir"],
            pr_number=int(row["pr_number"]) if row["pr_number"] is not None else None,
            state=row["state"],
            updated_at=row["updated_at"],
            classification=row["classification"],
        )

    def abandoned_issues(self, *, limit: int = 500) -> list[IssueRow]:
        """Issues in terminal `abandoned` state, oldest first.

        `abandoned` has no resume path (abort_task, the redispatch cap,
        deleted/transferred webhooks, the index pruner), so a settled row's
        worktree is pure disk pressure — the workspace reaper consumes this.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at FROM issues WHERE state='abandoned' ORDER BY updated_at ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            IssueRow(
                key=r["key"],
                repo=r["repo"],
                number=int(r["number"]),
                branch=r["branch"],
                session_dir=r["session_dir"],
                pr_number=int(r["pr_number"]) if r["pr_number"] is not None else None,
                state=r["state"],
                updated_at=r["updated_at"],
                classification=r["classification"],
            )
            for r in rows
        ]

    def active_issue_keys(self) -> set[str]:
        """Keys with a queued or running event — a reaper must not touch them."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT issue_key FROM events WHERE state IN ('queued','running')"
            ).fetchall()
        return {str(r["issue_key"]) for r in rows if r["issue_key"]}

    def list_issues(self, limit: int = 100) -> list[IssueRow]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at FROM issues ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            IssueRow(
                key=r["key"],
                repo=r["repo"],
                number=int(r["number"]),
                branch=r["branch"],
                session_dir=r["session_dir"],
                pr_number=int(r["pr_number"]) if r["pr_number"] is not None else None,
                state=r["state"],
                updated_at=r["updated_at"],
                classification=r["classification"],
            )
            for r in rows
        ]

    # trace:v1 id=impl.db-list-active-pr-issues work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def list_active_pr_issues(self, *, limit: int = 200) -> list[IssueRow]:
        """Open bot-authored PRs mapped from live issue rows (own-PR watcher)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT key, repo, number, branch, session_dir, pr_number, state, classification, updated_at
                FROM issues
                WHERE pr_number IS NOT NULL
                  AND state NOT IN ('merged', 'closed', 'abandoned')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            IssueRow(
                key=r["key"],
                repo=r["repo"],
                number=int(r["number"]),
                branch=r["branch"],
                session_dir=r["session_dir"],
                pr_number=int(r["pr_number"]) if r["pr_number"] is not None else None,
                state=r["state"],
                updated_at=r["updated_at"],
                classification=r["classification"],
            )
            for r in rows
        ]

    # trace:v1 id=impl.db-pr-followup-handled-keys work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def pr_followup_handled_keys(self, issue_key: str) -> set[tuple[str, str]]:
        """Return `(kind, item_key)` pairs already addressed for this PR."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, item_key FROM pr_followup_items WHERE issue_key=?",
                (issue_key,),
            ).fetchall()
        return {(str(r["kind"]), str(r["item_key"])) for r in rows}

    # trace:v1 id=impl.db-mark-pr-followup-items-handled work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def mark_pr_followup_items_handled(self, issue_key: str, items: Iterable[tuple[str, str]]) -> None:
        """Record PR follow-up items as addressed (idempotent)."""
        now = _utcnow()
        rows = [(issue_key, kind, key, now) for kind, key in items]
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO pr_followup_items (issue_key, kind, item_key, handled_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(issue_key, kind, item_key) DO NOTHING
                """,
                rows,
            )

    # trace:v1 id=impl.db-pr-followup-observations work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def pr_followup_observations(self, issue_key: str) -> dict[str, str]:
        """Return the tracker's durable observation map for one PR."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT obs_key, value FROM pr_followup_observations WHERE issue_key=?",
                (issue_key,),
            ).fetchall()
        return {str(r["obs_key"]): str(r["value"]) for r in rows}

    # trace:exempt reason=internal-detail
    def pr_followup_observation(self, issue_key: str, obs_key: str) -> str | None:
        """Read one tracker observation value."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM pr_followup_observations WHERE issue_key=? AND obs_key=?",
                (issue_key, obs_key),
            ).fetchone()
        return str(row["value"]) if row is not None else None

    # trace:v1 id=impl.db-set-pr-followup-observation work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def set_pr_followup_observation(self, issue_key: str, obs_key: str, value: str) -> None:
        """Set one tracker observation value."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pr_followup_observations (issue_key, obs_key, value, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(issue_key, obs_key) DO UPDATE SET
                  value=excluded.value, updated_at=excluded.updated_at
                """,
                (issue_key, obs_key, value, _utcnow()),
            )

    # trace:exempt reason=internal-detail
    def clear_pr_followup_observation(self, issue_key: str, obs_key: str) -> None:
        """Remove one tracker observation."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM pr_followup_observations WHERE issue_key=? AND obs_key=?",
                (issue_key, obs_key),
            )

    # trace:v1 id=impl.db-claim-pr-followup-items work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def claim_pr_followup_items(self, issue_key: str, items: Iterable[tuple[str, str]], delivery_id: str) -> None:
        """Record the per-item dispatch ledger entry as a turn starts."""
        now = _utcnow()
        rows = [(issue_key, kind, key, delivery_id, now) for kind, key in items]
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO pr_followup_dispatches (issue_key, kind, item_key, delivery_id, claimed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(issue_key, kind, item_key) DO UPDATE SET
                  delivery_id=excluded.delivery_id, claimed_at=excluded.claimed_at
                """,
                rows,
            )

    # trace:v1 id=impl.db-release-pr-followup-items work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def release_pr_followup_items(self, issue_key: str, delivery_id: str) -> None:
        """Drop dispatch claims for a turn that did not complete."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM pr_followup_dispatches WHERE issue_key=? AND delivery_id=?",
                (issue_key, delivery_id),
            )

    # trace:exempt reason=internal-detail
    def claimed_pr_followup_items(self, issue_key: str) -> dict[tuple[str, str], str]:
        """Return `(kind, item_key) -> delivery_id` for current claims."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, item_key, delivery_id FROM pr_followup_dispatches WHERE issue_key=?",
                (issue_key,),
            ).fetchall()
        return {(str(r["kind"]), str(r["item_key"])): str(r["delivery_id"]) for r in rows}

    # trace:v1 id=impl.db-active-event-for-issue work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-BKNZHMZ0
    def has_active_event_for_issue(self, issue_key: str, *, event_type: str | None = None) -> bool:
        """Whether the issue has any queued/running event (optionally one event type)."""
        sql = "SELECT 1 FROM events WHERE issue_key=? AND state IN ('queued','running')"
        params: list[Any] = [issue_key]
        if event_type is not None:
            sql += " AND event_type=?"
            params.append(event_type)
        sql += " LIMIT 1"
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return row is not None

    def processed_issue_keys(self, keys: Iterable[str]) -> set[str]:
        """Return the subset of `keys` that have a row in the `issues` table.

        Membership in `issues` means carter_omp has at minimum upserted state for the
        issue — i.e. it has been picked up by the dispatcher at least once. Used
        by the browse panel to hide issues we've already started on.
        """
        unique = tuple({k for k in keys if k})
        if not unique:
            return set()
        # SQLite parameter limit is 999 by default; chunk to stay well under it.
        out: set[str] = set()
        with self._lock:
            for start in range(0, len(unique), 500):
                batch = unique[start : start + 500]
                placeholders = ",".join("?" * len(batch))
                rows = self._conn.execute(
                    f"SELECT key FROM issues WHERE key IN ({placeholders})",
                    batch,
                ).fetchall()
                out.update(r["key"] for r in rows)
        return out

    # ---- tool_calls ----
    def log_tool_call(
        self,
        *,
        issue_key: str,
        tool: str,
        args: Mapping[str, Any],
        result: Mapping[str, Any] | None = None,
        error: str | None = None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO tool_calls (issue_key, tool, args_json, result_json, error, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    issue_key,
                    tool,
                    json.dumps(_redact_audit_value(args), separators=(",", ":"), default=str),
                    json.dumps(_redact_audit_value(result), separators=(",", ":"), default=str)
                    if result is not None
                    else None,
                    error,
                    _utcnow(),
                ),
            )
            return int(cur.lastrowid or 0)

    # ---- runs / authorization_decisions ----
    def record_run(
        self,
        *,
        run_id: str,
        delivery_id: str,
        repo_id: int,
        repo: str,
        issue_number: int | None,
        pr_number: int | None,
        actor_id: int,
        actor_login: str,
        trigger_kind: str,
        trigger_object_id: int | None,
        trigger_value: str,
        policy_version: str,
        capabilities_json: str,
        authorized_at: str,
        state: str = "queued",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO runs
                  (id, delivery_id, repo_id, repo, issue_number, pr_number,
                   actor_id, actor_login, trigger_kind, trigger_object_id,
                   trigger_value, policy_version, capabilities_json,
                   authorized_at, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    delivery_id,
                    repo_id,
                    repo,
                    issue_number,
                    pr_number,
                    actor_id,
                    actor_login,
                    trigger_kind,
                    trigger_object_id,
                    trigger_value,
                    policy_version,
                    capabilities_json,
                    authorized_at,
                    state,
                ),
            )

    def record_authorization_decision(
        self,
        *,
        delivery_id: str,
        repo_id: int | None,
        actor_id: int | None,
        actor_login: str | None,
        event_type: str,
        action: str,
        trigger_kind: str | None,
        authorized: bool,
        reason: str,
        policy_version: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO authorization_decisions
                  (delivery_id, repo_id, actor_id, actor_login, event_type,
                   action, trigger_kind, authorized, reason, policy_version,
                   created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    repo_id,
                    actor_id,
                    actor_login,
                    event_type,
                    action,
                    trigger_kind,
                    1 if authorized else 0,
                    reason,
                    policy_version,
                    _utcnow(),
                ),
            )

    def get_authorization_decision(self, delivery_id: str) -> dict[str, object] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM authorization_decisions WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_run_by_delivery(self, delivery_id: str) -> dict[str, object] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    # trace:v1 id=impl.db-recent-tool-errors work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def recent_tool_errors(self, issue_key: str, *, limit: int = 5) -> list[tuple[str, str]]:
        """Most recent failed tool calls for this issue, newest first.

        Feeds the vent body: the run that hit the wall has the exact error
        text, and the fix run that triages the report otherwise has to
        rediscover it.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT tool, error FROM tool_calls "
                "WHERE issue_key = ? AND error IS NOT NULL AND error != '' "
                "ORDER BY ts DESC, id DESC LIMIT ?",
                (issue_key, max(1, min(int(limit), 20))),
            ).fetchall()
        return [(str(row["tool"]), str(row["error"])) for row in rows]

    def has_successful_tool_call(self, issue_key: str, tool: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1
                FROM tool_calls
                WHERE issue_key=? AND tool=? AND error IS NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                (issue_key, tool),
            ).fetchone()
        return row is not None

    # trace:v1 id=impl.db-count-successful-tool-calls work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def count_successful_tool_calls(self, issue_key: str, tool: str) -> int:
        """Successful calls of `tool` on this issue (anti-flood accounting)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM tool_calls WHERE issue_key=? AND tool=? AND error IS NULL",
                (issue_key, tool),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    # trace:v1 id=impl.db-solution-entries work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def record_solution_entry(self, *, trigger_desc: str, body: str, source_key: str = "") -> int:
        """Store a solution entry; returns its id. Dedupe is by exact trigger text."""
        from datetime import UTC, datetime

        now = datetime.now(UTC).isoformat()
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM solution_entries WHERE trigger_desc=? AND stale=0",
                (trigger_desc,),
            ).fetchone()
            if row is not None:
                return int(row[0])
            cur = self._conn.execute(
                "INSERT INTO solution_entries (trigger_desc, body, source_key, created_at) VALUES (?, ?, ?, ?)",
                (trigger_desc, body, source_key, now),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    # trace:v1 id=impl.db-match-solution-entry work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def match_solution_entry(self, query: str) -> dict[str, object] | None:
        """Best non-stale solution entry for `query` (FTS5, bm25), or None.

        Terms are quoted so reporter/directive text can never inject FTS5
        syntax (same quoting as the issue-index search).
        """
        from datetime import UTC, datetime

        terms = [t for t in query.split() if t.strip()]
        query_terms = _retrieval_terms(query)
        if not terms or len(query_terms) < _SOLUTION_MIN_SHARED_TERMS:
            return None
        quoted = " OR ".join(f'"{t.strip().replace(chr(34), "")}"' for t in terms[:12])
        with self._lock:
            row = self._conn.execute(
                "SELECT s.id, s.trigger_desc, s.body FROM solution_entries_fts f "
                "JOIN solution_entries s ON s.rowid = f.rowid "
                "WHERE solution_entries_fts MATCH ? AND s.stale=0 "
                "ORDER BY bm25(solution_entries_fts) LIMIT 1",
                (quoted,),
            ).fetchone()
            if row is None:
                return None
            entry_terms = _retrieval_terms(f"{row[1]} {row[2]}")
            if len(query_terms & entry_terms) < _SOLUTION_MIN_SHARED_TERMS:
                # A single common word (or an FTS OR match on one) is not
                # evidence that this note applies. Inject nothing.
                return None
            self._conn.execute(
                "UPDATE solution_entries SET hits=hits+1, last_hit_at=? WHERE id=?",
                (datetime.now(UTC).isoformat(), int(row[0])),
            )
            self._conn.commit()
            return {"id": int(row[0]), "trigger_desc": str(row[1]), "body": str(row[2])}

    # trace:v1 id=impl.db-record-outcome work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def record_outcome(
        self, *, delivery_id: str, issue_key: str, outcome: str, verified_by: str = "", rework_of: str | None = None
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO outcomes (delivery_id, issue_key, outcome, verified_by, rework_of, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(delivery_id) DO UPDATE SET outcome=excluded.outcome, "
                "verified_by=excluded.verified_by, rework_of=excluded.rework_of",
                (delivery_id, issue_key, outcome, verified_by, rework_of, _utcnow()),
            )

    # trace:v1 id=impl.db-record-run-phase work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def record_run_phase(self, *, delivery_id: str, issue_key: str, phase: str, detail: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO run_phases (delivery_id, issue_key, phase, detail, ts) VALUES (?, ?, ?, ?, ?)",
                (delivery_id, issue_key, phase, detail[:500], _utcnow()),
            )

    # trace:v1 id=impl.db-run-phases work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def run_phases(self, delivery_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT phase, detail, ts FROM run_phases WHERE delivery_id = ? ORDER BY id",
                (delivery_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # trace:v1 id=impl.db-quality-summary work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def quality_summary(self) -> dict[str, Any]:
        """Outcome-backed metrics: resolutions, cost per fix, rework, accuracy."""
        with self._lock:
            totals = {
                row["outcome"]: int(row["n"])
                for row in self._conn.execute("SELECT outcome, COUNT(*) AS n FROM outcomes GROUP BY outcome").fetchall()
            }
            spend = float((self._conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM events").fetchone() or [0])[0])
            rework = int(
                (
                    self._conn.execute(
                        "SELECT COUNT(*) FROM outcomes WHERE rework_of IS NOT NULL AND rework_of != ''"
                    ).fetchone()
                    or [0]
                )[0]
            )
            revisions = int((self._conn.execute("SELECT COUNT(*) FROM assessment_revisions").fetchone() or [0])[0])
        resolved = totals.get("resolved", 0)
        decided = sum(totals.values())
        return {
            "outcomes": totals,
            "resolved": resolved,
            "decided": decided,
            "cost_usd": round(spend, 4),
            "cost_per_resolution_usd": round(spend / resolved, 4) if resolved else None,
            "rework_rate": round(rework / resolved, 4) if resolved else None,
            "classification_revisions": revisions,
        }

    # trace:v1 id=impl.db-record-verification-receipt work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def record_verification_receipt(
        self, *, issue_key: str, head_sha: str, base_sha: str, source: str, phases: list[dict[str, Any]]
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO verification_receipts (issue_key, head_sha, base_sha, source, phases_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    issue_key,
                    head_sha,
                    base_sha,
                    source,
                    json.dumps(phases, separators=(",", ":"), default=str),
                    _utcnow(),
                ),
            )
            return int(cur.lastrowid or 0)

    # trace:v1 id=impl.db-latest-verification-receipt work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def latest_verification_receipt(self, issue_key: str, head_sha: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT head_sha, base_sha, source, phases_json, created_at FROM verification_receipts "
                "WHERE issue_key = ? AND head_sha = ? ORDER BY id DESC LIMIT 1",
                (issue_key, head_sha),
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["phases"] = json.loads(data.pop("phases_json"))
        return data

    # trace:v1 id=impl.db-side-effect work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def side_effect(self, scope: str, logical_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT state, remote_id, attempts FROM side_effects WHERE scope = ? AND logical_id = ?",
                (scope, logical_id),
            ).fetchone()
        return dict(row) if row is not None else None

    # trace:v1 id=impl.db-begin-side-effect work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def begin_side_effect(self, scope: str, logical_id: str, kind: str, identity: str) -> None:
        """Record intent before the API call; increments the attempt counter."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO side_effects (scope, logical_id, kind, identity, state, attempts, updated_at) "
                "VALUES (?, ?, ?, ?, 'pending', 1, ?) "
                "ON CONFLICT(scope, logical_id) DO UPDATE SET "
                "state='pending', attempts=side_effects.attempts+1, updated_at=excluded.updated_at",
                (scope, logical_id, kind, identity, _utcnow()),
            )

    # trace:v1 id=impl.db-finish-side-effect work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def finish_side_effect(self, scope: str, logical_id: str, remote_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE side_effects SET state='done', remote_id=?, error=NULL, updated_at=? "
                "WHERE scope = ? AND logical_id = ?",
                (remote_id, _utcnow(), scope, logical_id),
            )

    # trace:v1 id=impl.db-fail-side-effect work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def fail_side_effect(self, scope: str, logical_id: str, error: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE side_effects SET state='failed', error=?, updated_at=? WHERE scope = ? AND logical_id = ?",
                (error[:500], _utcnow(), scope, logical_id),
            )

    # trace:v1 id=impl.db-set-review-head work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def set_review_head(self, issue_key: str, head_sha: str) -> None:
        """Record the PR head the review's evidence was gathered against."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO review_heads (issue_key, head_sha, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(issue_key) DO UPDATE SET head_sha=excluded.head_sha, updated_at=excluded.updated_at",
                (issue_key, head_sha, _utcnow()),
            )

    # trace:v1 id=impl.db-review-head work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def review_head(self, issue_key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT head_sha FROM review_heads WHERE issue_key = ?", (issue_key,)).fetchone()
        return str(row["head_sha"]) if row is not None else None

    # trace:v1 id=impl.db-prune-tool-calls work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def prune_tool_calls(self, *, older_than_days: int = 30) -> int:
        """Delete audit rows older than the retention window."""
        cutoff = iso_seconds_ago(max(0, older_than_days) * 86400)
        with self._lock:
            cur = self._conn.execute("DELETE FROM tool_calls WHERE ts < ?", (cutoff,))
            return int(cur.rowcount)

    # trace:v1 id=impl.db-prune-skipped-events work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def prune_skipped_events(self, *, older_than_days: int = 5) -> int:
        """Delete webhooks that never triggered anything, once they age out.

        Every delivery is stored with its full payload — including the ones the
        trigger policy drops (label noise, workflow_run storms). That was 32k
        rows and ~800 MB on the VPS, and nothing ever removed them. `skipped`
        rows are kept for the retention window so the console can still explain
        recent skips; events that actually ran (queued/running/done/failed) are
        never touched.
        """
        cutoff = iso_seconds_ago(max(0, older_than_days) * 86400)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM events WHERE state = 'skipped' AND received_at < ?",
                (cutoff,),
            )
            removed = int(cur.rowcount)
            # Authorization decisions only exist to explain an event row; drop
            # the orphans so that table doesn't grow without bound either.
            self._conn.execute(
                "DELETE FROM authorization_decisions WHERE created_at < ? "
                "AND delivery_id NOT IN (SELECT delivery_id FROM events)",
                (cutoff,),
            )
            return removed

    # trace:v1 id=impl.db-latest-event-model work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def latest_event_model(self, issue_key: str) -> str | None:
        """The model the most recent event for this issue ran with, if recorded.

        Resumed sessions reuse it so a `--continue` never switches models by
        random pool selection (audit finding 3).
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT model FROM events WHERE issue_key = ? AND model IS NOT NULL AND model != '' "
                "ORDER BY received_at DESC LIMIT 1",
                (issue_key,),
            ).fetchone()
        return str(row["model"]) if row is not None else None

    # trace:v1 id=impl.db-record-assessment-revision work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def record_assessment_revision(self, issue_key: str, *, old_primary: str, new_primary: str, evidence: str) -> int:
        """Append a classification correction with the evidence behind it."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO assessment_revisions (issue_key, old_primary, new_primary, evidence, ts) "
                "VALUES (?, ?, ?, ?, ?)",
                (issue_key, old_primary, new_primary, evidence, _utcnow()),
            )
            return int(cur.lastrowid or 0)

    # trace:v1 id=impl.db-assessment-revisions work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def assessment_revisions(self, issue_key: str) -> list[dict[str, Any]]:
        """Every recorded correction for this issue, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT old_primary, new_primary, evidence, ts FROM assessment_revisions "
                "WHERE issue_key = ? ORDER BY id",
                (issue_key,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ---- PR review comment staging ----
    def stage_review_comment(
        self,
        *,
        issue_key: str,
        path: str,
        line: int,
        body: str,
        side: str = "RIGHT",
        start_line: int | None = None,
        start_side: str | None = None,
    ) -> StagedReviewComment:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO pr_review_comments
                  (issue_key, path, line, side, start_line, start_side, body, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (issue_key, path, line, side, start_line, start_side, body, _utcnow()),
            )
            row = self._conn.execute(
                """
                SELECT id, issue_key, path, line, side, start_line, start_side, body, created_at
                FROM pr_review_comments
                WHERE id=?
                """,
                (int(cur.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return StagedReviewComment(
            id=int(row["id"]),
            issue_key=row["issue_key"],
            path=row["path"],
            line=int(row["line"]),
            side=row["side"],
            body=row["body"],
            created_at=row["created_at"],
            start_line=int(row["start_line"]) if row["start_line"] is not None else None,
            start_side=row["start_side"],
        )

    def list_staged_review_comments(self, issue_key: str) -> list[StagedReviewComment]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, issue_key, path, line, side, start_line, start_side, body, created_at
                FROM pr_review_comments
                WHERE issue_key=?
                ORDER BY id
                """,
                (issue_key,),
            ).fetchall()
        return [
            StagedReviewComment(
                id=int(row["id"]),
                issue_key=row["issue_key"],
                path=row["path"],
                line=int(row["line"]),
                side=row["side"],
                body=row["body"],
                created_at=row["created_at"],
                start_line=int(row["start_line"]) if row["start_line"] is not None else None,
                start_side=row["start_side"],
            )
            for row in rows
        ]

    def get_staged_review_comment(self, issue_key: str, id: int) -> StagedReviewComment | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, issue_key, path, line, side, start_line, start_side, body, created_at
                FROM pr_review_comments
                WHERE id=? AND issue_key=?
                """,
                (id, issue_key),
            ).fetchone()
            if row is None:
                return None
        return StagedReviewComment(
            id=int(row["id"]),
            issue_key=row["issue_key"],
            path=row["path"],
            line=int(row["line"]),
            side=row["side"],
            body=row["body"],
            created_at=row["created_at"],
            start_line=int(row["start_line"]) if row["start_line"] is not None else None,
            start_side=row["start_side"],
        )

    def update_staged_review_comment(
        self,
        issue_key: str,
        id: int,
        *,
        path: str,
        line: int,
        side: str,
        start_line: int | None,
        start_side: str | None,
        body: str,
    ) -> StagedReviewComment | None:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE pr_review_comments
                SET path=?, line=?, side=?, start_line=?, start_side=?, body=?
                WHERE id=? AND issue_key=?
                """,
                (path, line, side, start_line, start_side, body, id, issue_key),
            )
            if (cur.rowcount or 0) == 0:
                return None
            row = self._conn.execute(
                """
                SELECT id, issue_key, path, line, side, start_line, start_side, body, created_at
                FROM pr_review_comments
                WHERE id=? AND issue_key=?
                """,
                (id, issue_key),
            ).fetchone()
        assert row is not None
        return StagedReviewComment(
            id=int(row["id"]),
            issue_key=row["issue_key"],
            path=row["path"],
            line=int(row["line"]),
            side=row["side"],
            body=row["body"],
            created_at=row["created_at"],
            start_line=int(row["start_line"]) if row["start_line"] is not None else None,
            start_side=row["start_side"],
        )

    def delete_staged_review_comment(self, issue_key: str, id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM pr_review_comments WHERE id=? AND issue_key=?", (id, issue_key))
            return (cur.rowcount or 0) > 0

    def clear_staged_review_comments(self, issue_key: str) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM pr_review_comments WHERE issue_key=?", (issue_key,))
            return int(cur.rowcount or 0)

    # ---- submissions (per-user rate limiting) ----
    def admit_submission(
        self,
        *,
        delivery_id: str,
        login: str,
        repo: str | None,
        since: str,
        cap: int | None,
    ) -> SubmissionAdmission:
        """Atomically check a submitter's rolling cap and record this delivery.

        Duplicate delivery ids are accepted without inserting a second row, so a
        webhook retry remains idempotent even after the submitter reaches the cap.
        `used` is the matching submission count after acceptance, or the count
        that caused rejection when `accepted` is False.
        """
        normalized_login = login.lower()
        with self._txn() as conn:
            existing = conn.execute(
                "SELECT 1 FROM submissions WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            if existing is not None:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM submissions WHERE login=? AND ts>=?",
                    (normalized_login, since),
                ).fetchone()
                return SubmissionAdmission(
                    accepted=True,
                    duplicate=True,
                    used=int(row["n"]) if row is not None else 0,
                )

            row = conn.execute(
                "SELECT COUNT(*) AS n FROM submissions WHERE login=? AND ts>=?",
                (normalized_login, since),
            ).fetchone()
            used = int(row["n"]) if row is not None else 0
            if cap is not None and used >= cap:
                return SubmissionAdmission(accepted=False, duplicate=False, used=used)

            conn.execute(
                "INSERT INTO submissions (delivery_id, login, repo, ts) VALUES (?, ?, ?, ?)",
                (delivery_id, normalized_login, repo, _utcnow()),
            )
            return SubmissionAdmission(accepted=True, duplicate=False, used=used + 1)

    def record_submission(
        self,
        *,
        delivery_id: str,
        login: str,
        repo: str | None,
    ) -> bool:
        """Idempotently log a queue-worthy submission by `login`.

        Returns False if the delivery_id was already recorded (webhook retry).
        """
        now = _utcnow()
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO submissions (delivery_id, login, repo, ts) VALUES (?, ?, ?, ?)",
                (delivery_id, login.lower(), repo, now),
            )
            return cur.rowcount > 0

    def count_submissions_since(self, login: str, since: str) -> int:
        """Count submissions by `login` (case-insensitive) with ts >= `since`."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM submissions WHERE login=? AND ts>=?",
                (login.lower(), since),
            ).fetchone()
        return int(row["n"]) if row is not None else 0

    # ---- pending_closures ----
    def upsert_pending_closure(
        self,
        *,
        issue_key: str,
        repo: str,
        number: int,
        comment_id: int,
        issue_author: str,
        close_at: str,
    ) -> None:
        """Schedule (or reschedule) a question issue to auto-close.

        A follow-up bot answer on the same issue overwrites the prior schedule:
        we always watch the latest comment and can roll the close_at forward.
        Resets state to `pending` and clears any prior cancel_reason so a row
        previously closed/cancelled becomes a live schedule again.
        """
        now = _utcnow()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pending_closures
                  (issue_key, repo, number, comment_id, issue_author, close_at,
                   state, cancel_reason, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL, ?, ?)
                ON CONFLICT(issue_key) DO UPDATE SET
                  repo = excluded.repo,
                  number = excluded.number,
                  comment_id = excluded.comment_id,
                  issue_author = excluded.issue_author,
                  close_at = excluded.close_at,
                  state = 'pending',
                  cancel_reason = NULL,
                  updated_at = excluded.updated_at
                """,
                (issue_key, repo, number, comment_id, issue_author.lower(), close_at, now, now),
            )

    def claim_due_closures(self, *, now: str, limit: int = 50) -> list[PendingClosureRow]:
        """Atomically flip due `pending` rows to `claimed` and return them.

        Atomic claim prevents two scheduler ticks (or a tick racing a
        cancellation) from acting on the same row twice. Caller is responsible
        for finalizing each claimed row via `finalize_closure` or returning
        it to `pending` via `requeue_claimed_closure` after a transient error.
        """
        with self._txn() as conn:
            rows = conn.execute(
                """
                UPDATE pending_closures
                SET state = 'claimed', updated_at = ?
                WHERE issue_key IN (
                  SELECT issue_key FROM pending_closures
                  WHERE state = 'pending' AND close_at <= ?
                  ORDER BY close_at
                  LIMIT ?
                )
                RETURNING issue_key, repo, number, comment_id, issue_author,
                          close_at, state, cancel_reason, created_at, updated_at
                """,
                (now, now, int(limit)),
            ).fetchall()
        return [_pending_closure_from_row(row) for row in rows]

    def finalize_closure(
        self,
        issue_key: str,
        *,
        state: PendingClosureState,
        reason: str | None,
    ) -> None:
        """Mark a claimed row terminal (`closed` / `cancelled`)."""
        if state not in ("closed", "cancelled"):
            raise ValueError(f"finalize_closure: invalid terminal state {state!r}")
        with self._lock:
            self._conn.execute(
                """
                UPDATE pending_closures
                SET state = ?, cancel_reason = ?, updated_at = ?
                WHERE issue_key = ?
                """,
                (state, reason, _utcnow(), issue_key),
            )

    def requeue_claimed_closure(self, issue_key: str) -> bool:
        """Return a `claimed` row to `pending` so the next tick retries it.

        Used by the scheduler when a transient GitHub error prevents the
        close from completing. Only flips `claimed -> pending`; rows in any
        other state are left untouched.
        """
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE pending_closures
                SET state = 'pending', updated_at = ?
                WHERE issue_key = ? AND state = 'claimed'
                """,
                (_utcnow(), issue_key),
            )
            return cur.rowcount > 0

    def cancel_pending_closure(self, issue_key: str, *, reason: str) -> bool:
        """Cancel a scheduled close. No-op when state is not `pending`.

        A row already `claimed` is left for the scheduler tick that owns it
        to finalize — racing a cancel against a claim must not double-write
        the row's terminal state.
        """
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE pending_closures
                SET state = 'cancelled', cancel_reason = ?, updated_at = ?
                WHERE issue_key = ? AND state = 'pending'
                """,
                (reason, _utcnow(), issue_key),
            )
            return cur.rowcount > 0

    def get_pending_closure(self, issue_key: str) -> PendingClosureRow | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT issue_key, repo, number, comment_id, issue_author,
                       close_at, state, cancel_reason, created_at, updated_at
                FROM pending_closures WHERE issue_key = ?
                """,
                (issue_key,),
            ).fetchone()
        return _pending_closure_from_row(row) if row is not None else None

    # ---- issue search index ----
    def upsert_issue_index(self, entry: IssueIndexEntry) -> None:
        """Insert or refresh one issue/PR in the local search index.

        The conflict update ignores snapshots whose `updated_at` is strictly
        older than the stored row: `_ingest()` now runs in a worker thread and
        can race a webhook ingest, so a stale page snapshot must never clobber
        a newer webhook update.
        """
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO issue_index
                  (repo, number, is_pr, title, body, state, state_reason, merged_at,
                   author, labels_json, comments, created_at, updated_at, html_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, number) DO UPDATE SET
                  is_pr = excluded.is_pr,
                  title = excluded.title,
                  body = excluded.body,
                  state = excluded.state,
                  state_reason = excluded.state_reason,
                  merged_at = excluded.merged_at,
                  author = excluded.author,
                  labels_json = excluded.labels_json,
                  comments = excluded.comments,
                  created_at = excluded.created_at,
                  updated_at = excluded.updated_at,
                  html_url = excluded.html_url
                WHERE excluded.updated_at >= issue_index.updated_at
                """,
                (
                    entry.repo,
                    entry.number,
                    1 if entry.is_pull_request else 0,
                    entry.title,
                    entry.body,
                    entry.state,
                    entry.state_reason,
                    entry.merged_at,
                    entry.author,
                    json.dumps(list(entry.labels), separators=(",", ":")),
                    entry.comments,
                    entry.created_at,
                    entry.updated_at,
                    entry.html_url,
                ),
            )

    def search_issue_index(
        self,
        repo: str,
        *,
        keywords: Iterable[str] = (),
        is_pr: bool | None = None,
        state: str | None = None,
        merged: bool | None = None,
        label: str | None = None,
        author: str | None = None,
        numbers: Iterable[int] = (),
        limit: int = 10,
    ) -> list[IssueIndexEntry]:
        """Query the local index. Keywords go through FTS5 with OR semantics,
        bm25-ranked with title hits weighted 3x, so rows matching more and
        rarer terms come first and one absent synonym never empties the
        result; the remaining filters are exact. With no keywords, results
        order by `updated_at` descending. Bare numeric tokens (`494`) bypass
        FTS — the FTS index only covers title/body — and match `number`
        exactly, OR-ed with any text match so `is:pr 494` still finds PR #494
        even when its title/body never mentions 494.
        """
        conds = ["i.repo = ?"]
        params: list[Any] = [repo]
        if is_pr is not None:
            conds.append("i.is_pr = ?")
            params.append(1 if is_pr else 0)
        if state is not None:
            conds.append("i.state = ?")
            params.append(state)
        if merged is not None:
            conds.append("i.merged_at != ''" if merged else "i.merged_at = ''")
        if label is not None:
            conds.append("EXISTS (SELECT 1 FROM json_each(i.labels_json) WHERE json_each.value = ?)")
            params.append(label)
        if author is not None:
            conds.append("i.author = ?")
            params.append(author)
        wanted = [int(n) for n in numbers]
        terms = [t for t in keywords if t.strip()]
        limit = max(1, min(int(limit), 50))
        base_conds = " AND ".join(conds)
        with self._lock:
            if terms and wanted:
                # Exact number hits come first (most relevant), then FTS text
                # hits not already included. Two simple queries beat one clever
                # JOIN: the FTS `MATCH` clause cannot OR against `i.number`.
                match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
                placeholders = ", ".join("?" for _ in wanted)
                by_number = self._conn.execute(
                    f"SELECT i.* FROM issue_index i WHERE {base_conds} AND i.number IN ({placeholders}) "
                    "ORDER BY i.updated_at DESC LIMIT ?",
                    (*params, *wanted, limit),
                ).fetchall()
                seen = {row["number"] for row in by_number}
                by_text = self._conn.execute(
                    "SELECT i.* FROM issue_index_fts f JOIN issue_index i ON i.rowid = f.rowid "
                    f"WHERE issue_index_fts MATCH ? AND {base_conds} "
                    "ORDER BY bm25(issue_index_fts, 3.0, 1.0) LIMIT ?",
                    (match, *params, limit),
                ).fetchall()
                rows = list(by_number) + [r for r in by_text if r["number"] not in seen]
                return [_index_entry_from_row(row) for row in rows[:limit]]
            if terms:
                # Quote every term so reporter text can never inject FTS5 syntax.
                match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
                sql = (
                    "SELECT i.* FROM issue_index_fts f JOIN issue_index i ON i.rowid = f.rowid "
                    f"WHERE issue_index_fts MATCH ? AND {base_conds} "
                    "ORDER BY bm25(issue_index_fts, 3.0, 1.0) LIMIT ?"
                )
                rows = self._conn.execute(sql, (match, *params, limit)).fetchall()
            elif wanted:
                placeholders = ", ".join("?" for _ in wanted)
                sql = (
                    "SELECT i.* FROM issue_index i "
                    f"WHERE {base_conds} AND i.number IN ({placeholders}) "
                    "ORDER BY i.updated_at DESC LIMIT ?"
                )
                rows = self._conn.execute(sql, (*params, *wanted, limit)).fetchall()
            else:
                sql = f"SELECT i.* FROM issue_index i WHERE {base_conds} ORDER BY i.updated_at DESC LIMIT ?"
                rows = self._conn.execute(sql, (*params, limit)).fetchall()
        return [_index_entry_from_row(row) for row in rows]

    def issue_index_watermark(self, repo: str) -> str | None:
        """Max `updated_at` fully ingested for `repo`; None = never backfilled."""
        with self._lock:
            row = self._conn.execute("SELECT last_synced FROM issue_index_sync WHERE repo = ?", (repo,)).fetchone()
        return str(row["last_synced"]) if row is not None else None

    # trace:v1 id=impl.db-self-report-fingerprint work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def self_report_fingerprint(self, fingerprint: str) -> int | None:
        """Issue number already filed for this report fingerprint, if any."""
        with self._lock:
            row = self._conn.execute(
                "SELECT issue_number FROM self_reports WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        if row is None:
            return None
        return int(row["issue_number"])

    # trace:v1 id=impl.db-record-self-report work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-9N23MPRP
    def record_self_report(
        self,
        fingerprint: str,
        *,
        issue_number: int,
        url: str = "",
        title: str = "",
    ) -> None:
        """Remember where a fingerprint was filed so the next run appends."""
        now = _utcnow()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO self_reports (fingerprint, issue_number, url, title, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    issue_number = excluded.issue_number,
                    url = excluded.url,
                    title = excluded.title,
                    updated_at = excluded.updated_at
                """,
                (fingerprint, issue_number, url, title, now, now),
            )

    def set_issue_index_watermark(self, repo: str, last_synced: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO issue_index_sync (repo, last_synced) VALUES (?, ?)
                ON CONFLICT(repo) DO UPDATE SET last_synced = excluded.last_synced
                """,
                (repo, last_synced),
            )

    # trace:v1 id=impl.db-remove-issue-index work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    def remove_issue_index(self, repo: str, number: int) -> bool:
        """Drop one indexed issue/PR row. Returns whether a row existed."""
        with self._lock:
            cur = self._conn.execute("DELETE FROM issue_index WHERE repo = ? AND number = ?", (repo, number))
            return cur.rowcount > 0

    # trace:v1 id=impl.db-issue-index-last-pruned work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    def issue_index_last_pruned(self, repo: str) -> str | None:
        """When `repo` last got a full-enumeration deletion sweep; None = never."""
        with self._lock:
            row = self._conn.execute("SELECT last_pruned FROM issue_index_prune WHERE repo = ?", (repo,)).fetchone()
        return str(row["last_pruned"]) if row is not None else None

    # trace:v1 id=impl.db-set-issue-index-last-pruned work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    def set_issue_index_last_pruned(self, repo: str, last_pruned: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO issue_index_prune (repo, last_pruned) VALUES (?, ?)
                ON CONFLICT(repo) DO UPDATE SET last_pruned = excluded.last_pruned
                """,
                (repo, last_pruned),
            )

    # trace:v1 id=impl.db-prune-issue-index work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    def prune_issue_index(self, repo: str, keep: set[int]) -> int:
        """Drop indexed rows for `repo` whose number is absent from `keep`.

        `keep` must be the repo's complete live issue/PR number set from a full
        enumeration; an incomplete view would delete live rows.
        """
        with self._lock:
            self._conn.execute("CREATE TEMP TABLE IF NOT EXISTS _issue_index_keep (number INTEGER PRIMARY KEY)")
            self._conn.execute("DELETE FROM _issue_index_keep")
            self._conn.executemany("INSERT INTO _issue_index_keep (number) VALUES (?)", [(n,) for n in keep])
            cur = self._conn.execute(
                "DELETE FROM issue_index WHERE repo = ? AND number NOT IN (SELECT number FROM _issue_index_keep)",
                (repo,),
            )
            self._conn.execute("DELETE FROM _issue_index_keep")
            return int(cur.rowcount)

    # trace:v1 id=impl.db-issue-run-count work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    def issue_run_count(self, issue_key: str, *, exclude_delivery: str | None = None) -> int:
        """Completed runs recorded for this issue, optionally excluding one delivery."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM events WHERE issue_key = ? AND state = 'done' AND delivery_id != ?",
                (issue_key, exclude_delivery or ""),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    # trace:v1 id=impl.db-abandon-missing-issues work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    def abandon_missing_issues(self, repo: str, keep: set[int]) -> list[str]:
        """Settle tracked work items whose issue no longer exists upstream.

        `keep` must come from a complete enumeration (`state=all`). A deleted or
        transferred issue keeps its ledger row — the console renders that row as
        active work — so it has to be settled instead of sitting in `reproducing`
        forever.
        """
        with self._lock:
            rows = self._conn.execute("SELECT key, state FROM issues WHERE key LIKE ?", (f"{repo}#%",)).fetchall()
            missing = [
                str(row["key"])
                for row in rows
                if (number := str(row["key"]).rpartition("#")[2]).isdigit()
                and int(number) not in keep
                and row["state"] != "abandoned"
            ]
            for key in missing:
                self._conn.execute(
                    "UPDATE issues SET state='abandoned', updated_at=? WHERE key=?",
                    (_utcnow(), key),
                )
        return missing

    # trace:v1 id=impl.db-issue-index-status work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    def issue_index_status(self) -> list[dict[str, Any]]:
        """Per-repo index health: rows held, PRs, last write, sync watermark."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT i.repo AS repo,
                       COUNT(*) AS rows,
                       COALESCE(SUM(CASE WHEN i.is_pr THEN 1 ELSE 0 END), 0) AS pull_requests,
                       COALESCE(MAX(i.updated_at), '') AS newest_issue_at,
                       COALESCE(s.last_synced, '') AS last_synced
                FROM issue_index i
                LEFT JOIN issue_index_sync s ON s.repo = i.repo
                GROUP BY i.repo
                ORDER BY i.repo
                """
            ).fetchall()
        return [dict(row) for row in rows]

    # trace:v1 id=impl.db-issue-index-repos work=WORK-CO-Q8Z1HJJJ satisfies=REQ-CO-T692W95P
    def issue_index_repos(self) -> tuple[str, ...]:
        """Every repo the local index knows about, sorted.

        Owner scope authorizes repos that were never listed in
        `CARTER_OMP_REPO_ALLOWLIST`, so the set of repos to reconcile (and to
        browse) cannot come from config alone. A repo enters this set the first
        time one of its webhooks is ingested, which is also when it becomes
        worth syncing.
        """
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT repo FROM issue_index ORDER BY repo").fetchall()
        return tuple(str(row["repo"]) for row in rows)


def _index_entry_from_row(row: sqlite3.Row) -> IssueIndexEntry:
    try:
        labels = tuple(str(x) for x in json.loads(row["labels_json"]))
    except (ValueError, TypeError):
        labels = ()
    return IssueIndexEntry(
        repo=str(row["repo"]),
        number=int(row["number"]),
        is_pull_request=bool(row["is_pr"]),
        title=str(row["title"]),
        body=str(row["body"]),
        state=str(row["state"]),
        state_reason=str(row["state_reason"]),
        merged_at=str(row["merged_at"]),
        author=str(row["author"]),
        labels=labels,
        comments=int(row["comments"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        html_url=str(row["html_url"]),
    )


_DB_SINGLETON: Database | None = None
_DB_LOCK = threading.Lock()


def get_database(path: Path) -> Database:
    global _DB_SINGLETON
    with _DB_LOCK:
        if _DB_SINGLETON is None or _DB_SINGLETON.path != path:
            if _DB_SINGLETON is not None:
                _DB_SINGLETON.close()
            _DB_SINGLETON = Database(path)
        return _DB_SINGLETON


def close_database() -> None:
    global _DB_SINGLETON
    with _DB_LOCK:
        if _DB_SINGLETON is not None:
            _DB_SINGLETON.close()
            _DB_SINGLETON = None
