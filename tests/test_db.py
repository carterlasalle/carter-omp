from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

import pytest

from carter_omp.config import Settings
from carter_omp.db import Database, EventRow, IssueRow, iso_seconds_ago, issue_key


def _event(db: Database, delivery_id: str) -> EventRow:
    """The stored event, asserting it exists — every caller reads fields."""
    row = db.get_event(delivery_id)
    assert row is not None, f"no event {delivery_id}"
    return row


def _issue(database: Database, key: str) -> IssueRow:
    """The stored issue, asserting it exists."""
    row = database.get_issue(key)
    assert row is not None, f"no issue {key}"
    return row


def test_record_event_dedupes_by_delivery(db: Database) -> None:
    payload = {"action": "opened", "issue": {"number": 1}}
    assert db.record_event(
        delivery_id="abc",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 1),
        payload=payload,
    )
    assert not db.record_event(
        delivery_id="abc",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 1),
        payload=payload,
    )


def test_claim_next_event_singleton_under_contention(db: Database) -> None:
    for i in range(5):
        db.record_event(
            delivery_id=f"d-{i}",
            event_type="issues",
            repo="octo/widget",
            issue_key=issue_key("octo/widget", i),
            payload={"i": i},
        )

    winners: list[str] = []
    lock = threading.Lock()

    def claim() -> None:
        row = db.claim_next_event()
        if row is not None:
            with lock:
                winners.append(row.delivery_id)

    with ThreadPoolExecutor(max_workers=8) as pool:
        for _ in range(5):
            futures = [pool.submit(claim) for _ in range(8)]
            for f in futures:
                f.result()

    # Each delivery id should appear exactly once.
    assert sorted(winners) == [f"d-{i}" for i in range(5)]
    assert all(_event(db, f"d-{i}").state == "running" for i in range(5))


def test_claim_next_event_leaves_same_issue_queued_while_running(db: Database) -> None:
    key = issue_key("octo/widget", 4)
    db.record_event(
        delivery_id="running",
        event_type="issue_comment",
        repo="octo/widget",
        issue_key=key,
        payload={"action": "created"},
        state="running",
    )
    db.record_event(
        delivery_id="queued",
        event_type="issue_comment",
        repo="octo/widget",
        issue_key=key,
        payload={"action": "created"},
    )

    assert db.claim_next_event() is None
    assert _event(db, "queued").state == "queued"

    db.mark_event("running", "done")
    claimed = db.claim_next_event()
    assert claimed is not None
    assert claimed.delivery_id == "queued"
    assert _event(db, "queued").state == "running"


def test_claim_next_event_skips_blocked_issue_without_stalling_others(db: Database) -> None:
    blocked = issue_key("octo/widget", 4)
    ready = issue_key("octo/widget", 5)
    db.record_event(
        delivery_id="running",
        event_type="issue_comment",
        repo="octo/widget",
        issue_key=blocked,
        payload={"action": "created"},
        state="running",
    )
    db.record_event(
        delivery_id="blocked",
        event_type="issue_comment",
        repo="octo/widget",
        issue_key=blocked,
        payload={"action": "created"},
    )
    db.record_event(
        delivery_id="ready",
        event_type="issues",
        repo="octo/widget",
        issue_key=ready,
        payload={"action": "opened"},
    )

    claimed = db.claim_next_event()
    assert claimed is not None
    assert claimed.delivery_id == "ready"
    assert _event(db, "blocked").state == "queued"


def test_requeue_event_can_be_restricted_by_source_state(db: Database) -> None:
    db.record_event(
        delivery_id="done-event",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 1),
        payload={},
        state="done",
    )
    db.record_event(
        delivery_id="running-event",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 2),
        payload={},
        state="running",
    )

    assert db.requeue_event("done-event", from_states=("done", "failed", "skipped"))
    assert _event(db, "done-event").state == "queued"

    assert not db.requeue_event("running-event", from_states=("done", "failed", "skipped"))
    assert _event(db, "running-event").state == "running"


def test_latest_issue_events_ignore_skipped_noise(db: Database) -> None:
    fixed = issue_key("octo/widget", 1)
    still_failed = issue_key("octo/widget", 2)
    db.record_event(
        delivery_id="fixed-failed",
        event_type="issues",
        repo="octo/widget",
        issue_key=fixed,
        payload={"action": "opened"},
        state="failed",
    )
    db.record_event(
        delivery_id="fixed-done",
        event_type="issues",
        repo="octo/widget",
        issue_key=fixed,
        payload={"action": "opened"},
        state="done",
    )
    db.record_event(
        delivery_id="failed-run",
        event_type="issues",
        repo="octo/widget",
        issue_key=still_failed,
        payload={"action": "opened"},
        state="failed",
    )
    db.record_event(
        delivery_id="label-noise",
        event_type="issues",
        repo="octo/widget",
        issue_key=still_failed,
        payload={"action": "labeled"},
        state="skipped",
        last_error="issues.labeled ignored",
    )

    latest_failed = db.latest_event_for_issue(still_failed)
    latest_raw = db.latest_event_for_issue(still_failed, include_skipped=True)
    assert latest_failed is not None
    assert latest_raw is not None
    assert latest_failed.delivery_id == "failed-run"
    assert latest_raw.delivery_id == "label-noise"

    latest = db.latest_events_for_issues((fixed, still_failed))
    assert latest[fixed].delivery_id == "fixed-done"
    assert latest[still_failed].delivery_id == "failed-run"

    counts = db.latest_issue_event_state_counts()
    assert counts["done"] == 1
    assert counts["failed"] == 1
    assert counts["skipped"] == 0


def test_abrupt_recovery_backs_off_and_exhausts_only_the_crash_budget(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now.astimezone(tz)

    monkeypatch.setattr("carter_omp.db.datetime", Clock)
    monkeypatch.setattr("carter_omp.config.random.random", lambda: 0.5)
    settings.event_max_retries = 2
    settings.event_retry_delays_raw = "30,60"

    def recover() -> int:
        with closing(Database(db.path)) as restarted:
            return restarted.reset_stuck_running(
                max_retries=settings.event_max_retries, retry_delay_seconds=settings.retry_delay_seconds
            )

    db.record_event(
        delivery_id="d1",
        event_type="issues",
        repo="octo/widget",
        issue_key="octo/widget#1",
        payload={},
    )
    # Collision claims also increment attempts without running a handler.
    for _ in range(3):
        assert db.claim_next_event() is not None
        assert db.requeue_event("d1", from_states=("running",))
    row = db.claim_next_event()
    assert row is not None and row.attempts == 4
    # Capture `started_at` set by the claim so we can prove the recovery flip preserves it.
    with db._lock:  # noqa: SLF001
        before = db._conn.execute(  # noqa: SLF001
            "SELECT started_at FROM events WHERE delivery_id=?", ("d1",)
        ).fetchone()
    assert before is not None
    assert before["started_at"] is not None
    # Simulate crash: row still running.
    assert recover() == 1
    stored = db.get_event("d1")
    assert stored is not None and stored.state == "queued"
    assert "Orchestrator exited" in (stored.last_error or "")
    assert "crash 1" in (stored.last_error or "")
    with db._lock:  # noqa: SLF001
        after = db._conn.execute(  # noqa: SLF001
            "SELECT started_at FROM events WHERE delivery_id=?", ("d1",)
        ).fetchone()
    assert after is not None
    assert after["started_at"] == before["started_at"]

    # Restarting while the delivery is queued neither clears nor extends its backoff.
    for delay in (30, 60):
        assert recover() == 0
        now += timedelta(seconds=delay - 1)
        assert db.claim_next_event() is None
        now += timedelta(seconds=1)
        assert db.claim_next_event() is not None
        assert recover() == 1

    stored = db.get_event("d1")
    assert stored is not None and stored.state == "failed"
    assert "crash 3" in (stored.last_error or "")
    assert "budget exhausted" in (stored.last_error or "")
    assert db.claim_next_event() is None


def test_migration_resumes_legacy_running_delivery_once_and_preserves_other_rows(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as old:
        old.executescript(
            """
            CREATE TABLE events (
              delivery_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, repo TEXT, issue_key TEXT,
              payload_json TEXT NOT NULL, received_at TEXT NOT NULL, state TEXT NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, started_at TEXT,
              finished_at TEXT, model TEXT, available_at TEXT
            );
            INSERT INTO events (delivery_id, event_type, payload_json, received_at, state, attempts, last_error)
            VALUES ('queued', 'issues', '{}', '2026-01-01', 'queued', 4, 'earlier failure'),
                   ('done', 'issues', '{}', '2026-01-02', 'done', 2, NULL),
                   ('interrupted', 'issues', '{}', '2026-01-03', 'running', 7, NULL);
            """
        )

    with closing(Database(path)) as migrated:
        assert migrated.reset_stuck_running(max_retries=0, retry_delay_seconds=lambda _: 30) == 1
        queued = migrated.claim_next_event()
        assert queued is not None and queued.delivery_id == "queued" and queued.attempts == 5
        assert queued.last_error == "earlier failure"
        migrated.mark_event(queued.delivery_id, "done")
        done = migrated.get_event("done")
        assert done is not None and done.state == "done" and done.attempts == 2
        resumed = migrated.claim_next_event()
        assert resumed is not None and resumed.delivery_id == "interrupted" and resumed.attempts == 8
        assert resumed.last_error is None

    # After the resumed claim, another abrupt exit is subject to the new budget.
    with closing(Database(path)) as restarted:
        assert restarted.reset_stuck_running(max_retries=0, retry_delay_seconds=lambda _: 30) == 1
        interrupted = restarted.get_event("interrupted")
        assert interrupted is not None and interrupted.state == "failed" and interrupted.attempts == 8
        assert "crash 1" in (interrupted.last_error or "")
        assert "budget exhausted" in (interrupted.last_error or "")


def test_upsert_issue_round_trip(db: Database) -> None:
    key = issue_key("octo/widget", 7)
    row = db.upsert_issue(
        key=key,
        repo="octo/widget",
        number=7,
        state="new",
    )
    assert row.state == "new"
    row = db.upsert_issue(
        key=key,
        repo="octo/widget",
        number=7,
        state="opened",
        branch="carter-omp/abcd1234/some-issue",
        session_dir="/tmp/s",
        pr_number=42,
    )
    assert row.state == "opened"
    assert row.branch == "carter-omp/abcd1234/some-issue"
    assert row.pr_number == 42
    fetched = db.get_issue(key)
    assert fetched and fetched.pr_number == 42

    found = db.find_issue_by_pr("octo/widget", 42)
    assert found and found.key == key
    by_branch = db.find_issue_by_branch("octo/widget", "carter-omp/abcd1234/some-issue")
    assert by_branch and by_branch.key == key


def test_log_tool_call(db: Database) -> None:
    db.upsert_issue(key="octo/widget#1", repo="octo/widget", number=1, state="new")
    row_id = db.log_tool_call(
        issue_key="octo/widget#1",
        tool="gh_post_comment",
        args={"body": "hi"},
        result={"comment_id": 9},
    )
    assert row_id > 0


def test_pr_review_comment_staging_round_trip(db: Database) -> None:
    first = db.stage_review_comment(
        issue_key="octo/widget#9",
        path="src/app.py",
        line=12,
        side="RIGHT",
        start_line=10,
        start_side="RIGHT",
        body="blocking finding",
    )
    db.stage_review_comment(
        issue_key="octo/widget#9",
        path="src/other.py",
        line=3,
        body="nit",
    )
    db.stage_review_comment(issue_key="octo/widget#10", path="x.py", line=1, body="other")

    rows = db.list_staged_review_comments("octo/widget#9")
    assert [row.id for row in rows] == [first.id, first.id + 1]
    assert rows[0].path == "src/app.py"
    assert rows[0].start_line == 10
    assert rows[0].start_side == "RIGHT"
    assert rows[1].side == "RIGHT"

    assert db.clear_staged_review_comments("octo/widget#9") == 2
    assert db.list_staged_review_comments("octo/widget#9") == []
    assert len(db.list_staged_review_comments("octo/widget#10")) == 1


def test_processed_issue_keys_returns_only_known(db: Database) -> None:
    db.upsert_issue(key=issue_key("octo/widget", 1), repo="octo/widget", number=1, state="new")
    db.upsert_issue(key=issue_key("octo/widget", 2), repo="octo/widget", number=2, state="reproducing")
    queried = [
        issue_key("octo/widget", 1),
        issue_key("octo/widget", 2),
        issue_key("octo/widget", 3),  # never upserted
        issue_key("octo/other", 7),  # different repo, never upserted
    ]
    result = db.processed_issue_keys(queried)
    assert result == {issue_key("octo/widget", 1), issue_key("octo/widget", 2)}


def test_processed_issue_keys_empty_input(db: Database) -> None:
    assert db.processed_issue_keys([]) == set()
    # Empty strings are filtered out, not sent as a parameter.
    assert db.processed_issue_keys(["", ""]) == set()


def test_processed_issue_keys_handles_large_batch(db: Database) -> None:
    # Confirms the 500-batch chunking path (>500 parameters would otherwise hit
    # SQLite's SQLITE_MAX_VARIABLE_NUMBER default of 999 on older builds).
    keys = [issue_key("octo/widget", n) for n in range(1, 750)]
    # Persist only every 3rd one.
    for k, n in zip(keys, range(1, 750), strict=True):
        if n % 3 == 0:
            db.upsert_issue(key=k, repo="octo/widget", number=n, state="new")
    result = db.processed_issue_keys(keys + ["bogus#1"])
    expected = {issue_key("octo/widget", n) for n in range(1, 750) if n % 3 == 0}
    assert result == expected


def test_classification_roundtrip(db: Database) -> None:
    key = issue_key("octo/widget", 7)
    db.upsert_issue(key=key, repo="octo/widget", number=7, state="new")
    row = db.get_issue(key)
    assert row is not None and row.classification is None
    db.set_issue_classification(key, "question")
    row = db.get_issue(key)
    assert row is not None and row.classification == "question"
    # Round-trip via list_issues too.
    items = db.list_issues()
    assert any(r.key == key and r.classification == "question" for r in items)


def test_migration_adds_classification_to_existing_db(tmp_path: Path) -> None:
    """Open a DB without the classification column and verify the migration."""
    import sqlite3

    path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE events (delivery_id TEXT PRIMARY KEY, event_type TEXT, payload_json TEXT,
          received_at TEXT, state TEXT CHECK(state IN ('queued','running','done','failed','skipped')),
          attempts INTEGER DEFAULT 0, last_error TEXT, repo TEXT, issue_key TEXT,
          started_at TEXT, finished_at TEXT);
        CREATE TABLE issues (key TEXT PRIMARY KEY, repo TEXT, number INTEGER, branch TEXT,
          session_dir TEXT, pr_number INTEGER, state TEXT, updated_at TEXT);
        CREATE TABLE tool_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, issue_key TEXT,
          tool TEXT, args_json TEXT, result_json TEXT, error TEXT, ts TEXT);
        INSERT INTO issues VALUES ('octo/widget#1', 'octo/widget', 1, 'carter-omp/x', '/tmp/s', NULL,
          'reproducing', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()
    # Opening through our Database class should auto-migrate.
    database = Database(path)
    row = database.get_issue("octo/widget#1")
    assert row is not None
    assert row.classification is None  # column exists, default NULL
    database.set_issue_classification("octo/widget#1", "bug")
    assert _issue(database, "octo/widget#1").classification == "bug"
    database.close()


def test_set_event_model_persists_on_running_event(db: Database) -> None:
    """`set_event_model` writes the picked model so the dashboard can attribute behavior."""
    db.record_event(
        delivery_id="d-model",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 42),
        payload={"action": "opened"},
    )
    row = db.claim_next_event()
    assert row is not None and row.delivery_id == "d-model"
    db.set_event_model("d-model", "claude-sonnet-4-5")
    running = db.list_running_events()
    assert len(running) == 1
    assert running[0]["model"] == "claude-sonnet-4-5"
    # Setting a different model later (e.g. retry) overwrites in place.
    db.set_event_model("d-model", "claude-opus-4-5")
    running = db.list_running_events()
    assert running[0]["model"] == "claude-opus-4-5"


def test_list_running_events_surfaces_last_tool_since_start(db: Database) -> None:
    """`list_running_events` joins the most recent tool_call newer than `started_at`.

    Tool calls logged before the current run (e.g. an earlier triage on the same
    issue) MUST NOT be reported as the current activity.
    """
    key = issue_key("octo/widget", 7)
    db.upsert_issue(key=key, repo="octo/widget", number=7, state="reproducing")
    # Stale tool call from a previous run (no started_at yet).
    db.log_tool_call(issue_key=key, tool="stale_tool", args={})
    db.record_event(
        delivery_id="d-7",
        event_type="issues",
        repo="octo/widget",
        issue_key=key,
        payload={"action": "opened"},
    )
    db.claim_next_event()  # sets started_at
    # Before any current-run tool call: last_tool must be NULL, not "stale_tool".
    running = db.list_running_events()
    assert len(running) == 1
    assert running[0]["last_tool"] is None
    assert running[0]["last_tool_ts"] is None
    # New tool call after start → surfaces in the snapshot.
    db.log_tool_call(issue_key=key, tool="gh_post_comment", args={"body": "hi"})
    db.log_tool_call(issue_key=key, tool="set_issue_labels", args={"labels": ["bug"]})
    running = db.list_running_events()
    assert running[0]["last_tool"] == "set_issue_labels"  # latest by ts
    assert running[0]["last_tool_ts"] is not None


def test_record_submission_dedupes_by_delivery(db: Database) -> None:
    assert db.record_submission(delivery_id="d-1", login="Alice", repo="octo/widget")
    # Retry of the same delivery id is a no-op (idempotent webhook delivery).
    assert not db.record_submission(delivery_id="d-1", login="alice", repo="octo/widget")


def test_admit_submission_dedupes_by_delivery_before_rate_limit(db: Database) -> None:
    since = iso_seconds_ago(60)
    first = db.admit_submission(
        delivery_id="d-1",
        login="Alice",
        repo="octo/widget",
        since=since,
        cap=1,
    )
    assert first.accepted
    assert not first.duplicate
    assert first.used == 1

    duplicate = db.admit_submission(
        delivery_id="d-1",
        login="alice",
        repo="octo/widget",
        since=since,
        cap=1,
    )
    assert duplicate.accepted
    assert duplicate.duplicate
    assert duplicate.used == 1

    rejected = db.admit_submission(
        delivery_id="d-2",
        login="ALICE",
        repo="octo/widget",
        since=since,
        cap=1,
    )
    assert not rejected.accepted
    assert not rejected.duplicate
    assert rejected.used == 1
    assert db.count_submissions_since("alice", since) == 1


def test_admit_submission_enforces_cap_atomically_across_connections(tmp_path: Path) -> None:
    path = tmp_path / "admission.sqlite"
    # Pre-warm: open + migrate the schema once so the two racing threads below
    # collide only on `admit_submission` (which is what the test is exercising),
    # not on `Database.__init__`. `executescript(SCHEMA)` flips journal_mode to
    # WAL, which needs a brief exclusive lock — without pre-warming, one
    # thread can lose that race and never reach `barrier.wait()`, deadlocking
    # its peer at the barrier (no timeout) and hanging `future.result()`.
    Database(path).close()
    barrier = threading.Barrier(2, timeout=10)

    def admit(delivery_id: str) -> bool:
        database = Database(path)
        try:
            barrier.wait()
            return database.admit_submission(
                delivery_id=delivery_id,
                login="alice",
                repo="octo/widget",
                since=iso_seconds_ago(60),
                cap=1,
            ).accepted
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(admit, f"d-{i}") for i in range(2)]
        accepted = [future.result(timeout=15) for future in futures]

    verifier = Database(path)
    try:
        assert sorted(accepted) == [False, True]
        assert verifier.count_submissions_since("alice", iso_seconds_ago(60)) == 1
    finally:
        verifier.close()


def test_count_submissions_since_is_case_insensitive(db: Database) -> None:
    db.record_submission(delivery_id="d-1", login="Alice", repo="octo/widget")
    db.record_submission(delivery_id="d-2", login="ALICE", repo="octo/widget")
    db.record_submission(delivery_id="d-3", login="bob", repo="octo/widget")
    # Window covering the whole test run.
    since = iso_seconds_ago(60)
    assert db.count_submissions_since("alice", since) == 2
    assert db.count_submissions_since("ALICE", since) == 2
    assert db.count_submissions_since("bob", since) == 1
    assert db.count_submissions_since("nobody", since) == 0


def test_count_submissions_since_respects_window(db: Database) -> None:
    db.record_submission(delivery_id="d-1", login="alice", repo="octo/widget")
    # Future cutoff means the just-inserted row is *before* the window.
    future = iso_seconds_ago(-60)
    assert db.count_submissions_since("alice", future) == 0


# -------- pending_closures ---------------------------------------------


_KEY = issue_key("octo/widget", 42)


def _seed_pending(db: Database, *, close_at: str = "2026-05-15T00:00:00.000000Z") -> None:
    db.upsert_pending_closure(
        issue_key=_KEY,
        repo="octo/widget",
        number=42,
        comment_id=999,
        issue_author="Alice",
        close_at=close_at,
    )


def test_upsert_pending_closure_lowercases_author_and_starts_pending(db: Database) -> None:
    _seed_pending(db)
    row = db.get_pending_closure(_KEY)
    assert row is not None
    assert row.state == "pending"
    assert row.cancel_reason is None
    assert row.issue_author == "alice"  # author stored lower-cased for cheap eq
    assert row.comment_id == 999


def test_upsert_pending_closure_overwrites_prior_schedule(db: Database) -> None:
    _seed_pending(db)
    db.finalize_closure(_KEY, state="cancelled", reason="user_replied")
    # A follow-up bot answer should reset the row to pending and update fields.
    db.upsert_pending_closure(
        issue_key=_KEY,
        repo="octo/widget",
        number=42,
        comment_id=1234,
        issue_author="alice",
        close_at="2030-01-01T00:00:00.000000Z",
    )
    row = db.get_pending_closure(_KEY)
    assert row is not None
    assert row.state == "pending"
    assert row.cancel_reason is None
    assert row.comment_id == 1234
    assert row.close_at == "2030-01-01T00:00:00.000000Z"


def test_claim_due_closures_only_returns_due_pending(db: Database) -> None:
    _seed_pending(db, close_at="2000-01-01T00:00:00.000000Z")  # past
    db.upsert_pending_closure(
        issue_key=issue_key("octo/widget", 7),
        repo="octo/widget",
        number=7,
        comment_id=10,
        issue_author="bob",
        close_at="2999-01-01T00:00:00.000000Z",  # future
    )
    claimed = db.claim_due_closures(now="2026-05-15T00:00:00.000000Z")
    assert [r.issue_key for r in claimed] == [_KEY]
    assert all(r.state == "claimed" for r in claimed)
    # And re-claiming returns nothing because the first one is no longer pending.
    again = db.claim_due_closures(now="2026-05-15T00:00:00.000000Z")
    assert again == []


def test_claim_due_closures_atomic_under_contention(db: Database) -> None:
    """Two concurrent claims see disjoint rows."""
    for n in range(5):
        db.upsert_pending_closure(
            issue_key=issue_key("octo/widget", n),
            repo="octo/widget",
            number=n,
            comment_id=100 + n,
            issue_author="alice",
            close_at="2000-01-01T00:00:00.000000Z",
        )
    seen: list[str] = []
    lock = threading.Lock()

    def claim_some() -> None:
        rows = db.claim_due_closures(now="2026-05-15T00:00:00.000000Z", limit=2)
        with lock:
            seen.extend(r.issue_key for r in rows)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for _ in range(4):
            list(pool.map(lambda _: claim_some(), range(4)))
    # Each row must appear at most once across all claims.
    assert sorted(seen) == sorted({issue_key("octo/widget", n) for n in range(5)})


def test_cancel_pending_closure_only_fires_when_pending(db: Database) -> None:
    _seed_pending(db)
    assert db.cancel_pending_closure(_KEY, reason="user_replied")
    row = db.get_pending_closure(_KEY)
    assert row is not None
    assert row.state == "cancelled"
    assert row.cancel_reason == "user_replied"
    # A second cancel against an already-cancelled row is a no-op.
    assert not db.cancel_pending_closure(_KEY, reason="user_replied")


def test_cancel_pending_closure_skips_claimed_rows(db: Database) -> None:
    """A `claimed` row must be left for the scheduler tick that owns it."""
    _seed_pending(db, close_at="2000-01-01T00:00:00.000000Z")
    claimed = db.claim_due_closures(now="2026-05-15T00:00:00.000000Z")
    assert claimed and claimed[0].state == "claimed"
    assert not db.cancel_pending_closure(_KEY, reason="user_replied")
    row = db.get_pending_closure(_KEY)
    assert row is not None and row.state == "claimed"


def test_finalize_closure_rejects_non_terminal_state(db: Database) -> None:
    _seed_pending(db)
    import pytest

    with pytest.raises(ValueError):
        db.finalize_closure(_KEY, state="pending", reason=None)  # type: ignore[arg-type]


def test_requeue_claimed_closure_only_flips_claimed(db: Database) -> None:
    _seed_pending(db, close_at="2000-01-01T00:00:00.000000Z")
    db.claim_due_closures(now="2026-05-15T00:00:00.000000Z")
    assert db.requeue_claimed_closure(_KEY)
    row = db.get_pending_closure(_KEY)
    assert row is not None and row.state == "pending"
    # Now in pending state, requeue is a no-op.
    assert not db.requeue_claimed_closure(_KEY)


def test_release_lifecycle_and_active_selection(db: Database) -> None:
    first = db.upsert_release(
        repo="octo/widget",
        tag="v1.2.3",
        version="1.2.3",
        current_sha="sha-1",
        session_dir="/sessions/v1.2.3",
    )
    assert first.state == "awaiting_ci"
    assert db.get_active_release("octo/widget") == first

    fixing = db.bump_release_round(first.key, failed_sha="sha-1")
    assert fixing.rounds == 1
    assert fixing.state == "fixing"
    assert fixing.last_failed_sha == "sha-1"

    db.set_release_sha(first.key, "sha-2")
    db.set_release_state(first.key, "awaiting_ci")
    updated = db.get_release(first.key)
    assert updated is not None
    assert updated.current_sha == "sha-2"
    assert updated.last_error is None

    second = db.upsert_release(
        repo="octo/widget",
        tag="v1.2.4",
        version="1.2.4",
        current_sha="sha-3",
        session_dir="/sessions/v1.2.4",
    )
    assert db.get_active_release("octo/widget") == second
    db.set_release_state(second.key, "superseded")
    active = db.get_active_release("octo/widget")
    assert active is not None and active.key == first.key
    db.set_release_state(first.key, "green")
    assert db.get_active_release("octo/widget") is None
    assert {row.state for row in db.list_releases()} == {"green", "superseded"}


def test_record_run_and_authorization_decision(tmp_path) -> None:
    from carter_omp.db import Database

    db = Database(tmp_path / "audit.sqlite")
    try:
        db.record_authorization_decision(
            delivery_id="d1",
            repo_id=1,
            actor_id=2,
            actor_login="carterlasalle",
            event_type="issues",
            action="labeled",
            trigger_kind="label",
            authorized=True,
            reason="authorized_label_trigger",
            policy_version="carter-omp/v1",
        )
        db.record_run(
            run_id="r1",
            delivery_id="d1",
            repo_id=1,
            repo="octo/widget",
            issue_number=4,
            pr_number=None,
            actor_id=2,
            actor_login="carterlasalle",
            trigger_kind="label",
            trigger_object_id=None,
            trigger_value="carter-omp",
            policy_version="carter-omp/v1",
            capabilities_json='["comment"]',
            authorized_at="2026-01-01T00:00:00+00:00",
        )
        row = db._conn.execute("SELECT * FROM runs WHERE id='r1'").fetchone()
        assert row["actor_login"] == "carterlasalle"
        dec = db._conn.execute("SELECT * FROM authorization_decisions WHERE delivery_id='d1'").fetchone()
        assert dec["authorized"] == 1
    finally:
        db.close()


def test_event_telemetry_round_trips_and_aggregates(db: Database) -> None:
    """The console's spend surface: per-run rows in, sums and fallback share out."""

    db.record_event(
        delivery_id="run-a",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 1),
        payload={"i": 1},
    )
    db.record_event(
        delivery_id="run-b",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 2),
        payload={"i": 2},
    )
    db.set_event_telemetry(
        "run-a",
        fallback_model=None,
        duration_ms=1000,
        cost_usd=0.25,
        cache_cost_usd=0.05,
        miss_tokens=100,
        output_tokens=10,
        cache_read_tokens=900,
        cache_write_tokens=50,
    )
    db.set_event_telemetry(
        "run-b",
        fallback_model="openrouter/other",
        duration_ms=2000,
        cost_usd=0.75,
        cache_cost_usd=0.15,
        miss_tokens=200,
        output_tokens=20,
        cache_read_tokens=1800,
        cache_write_tokens=100,
    )
    # A run that recorded nothing must not be averaged in as a zero-cost run.
    db.record_event(
        delivery_id="run-c",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 3),
        payload={"i": 3},
    )

    summary = db.telemetry_summary()
    assert summary["runs"] == 2
    assert summary["cost_usd"] == 1.0
    assert summary["cache_cost_usd"] == 0.2
    assert summary["miss_tokens"] == 300
    assert summary["output_tokens"] == 30
    assert summary["cache_read_tokens"] == 2700
    assert summary["cache_write_tokens"] == 150
    assert summary["fallback_runs"] == 1

    runs = db.recent_run_telemetry(limit=10)
    assert [r["delivery_id"] for r in runs] == ["run-b", "run-a"]
    assert runs[0]["fallback_model"] == "openrouter/other"
    assert runs[0]["cost_usd"] == 0.75

    # Window arithmetic: the runs were written with finished_at set by
    # `set_event_telemetry` (now), so a window ending in the past excludes them.
    assert db.telemetry_summary(since=iso_seconds_ago(-60))["runs"] == 0


def test_worker_records_run_telemetry_on_the_event_row(db: Database) -> None:
    """`_record_run_telemetry` is what the spend aggregates and footer read."""
    from dataclasses import dataclass

    from carter_omp import worker
    from carter_omp.host_tools import RunStats

    @dataclass(slots=True)
    class Inputs:
        db: Database
        delivery_id: str

    @dataclass(slots=True)
    class Bindings:
        stats: RunStats | None

    db.record_event(
        delivery_id="run-w",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 4),
        payload={"i": 4},
    )
    stats = RunStats(model="opencode-go/muse-spark-1.3-contributor", started_monotonic=time.monotonic())
    stats.note_answered_model("openrouter", "fallback-model")
    stats.add_usage(
        {
            "input": 10,
            "output": 5,
            "cacheRead": 100,
            "cacheWrite": 7,
            "cost": {"total": 0.4, "cacheRead": 0.1},
        }
    )
    inputs = Inputs(db=db, delivery_id="run-w")
    bindings = Bindings(stats=stats)

    worker._record_run_telemetry(inputs, bindings)

    row = db.recent_run_telemetry(limit=1)[0]
    assert row["delivery_id"] == "run-w"
    assert row["fallback_model"] == "openrouter/fallback-model"
    assert row["cost_usd"] == 0.4
    assert row["cache_cost_usd"] == 0.1
    assert row["tokens_miss"] == 10
    assert row["tokens_out"] == 5
    assert row["tokens_cache_read"] == 100
    assert row["tokens_cache_write"] == 7
    assert row["duration_ms"] is not None and row["duration_ms"] >= 0

    # Best-effort: no stats at all must never raise into a run.
    worker._record_run_telemetry(inputs, Bindings(stats=None))


def test_pending_events_orders_by_backoff_and_only_queues(db: Database) -> None:
    for delivery in ("later", "now", "done"):
        db.record_event(
            delivery_id=delivery,
            event_type="issues",
            repo="octo/widget",
            issue_key=issue_key("octo/widget", 1),
            payload={"i": 1},
        )
    assert db.claim_next_event() is not None  # "later" is oldest by received_at
    assert db.schedule_retry("later", delay_seconds=600, error="boom")
    claimed = db.claim_next_event()
    assert claimed is not None and claimed.delivery_id == "now"
    db.mark_event("now", "done")
    db.mark_event("done", "done")

    # Only the backoff row is still queued; it sorts last against a fresh
    # delivery because its `available_at` is 10 minutes out.
    db.record_event(
        delivery_id="fresh",
        event_type="issues",
        repo="octo/widget",
        issue_key=issue_key("octo/widget", 2),
        payload={"i": 2},
    )
    pending = db.pending_events(limit=10)
    assert [row["delivery_id"] for row in pending] == ["fresh", "later"]
    assert pending[1]["available_at"] is not None


def test_dead_letter_events_respects_the_retry_budget(db: Database) -> None:
    for delivery, attempts in (("burned", 3), ("one-left", 2)):
        db.record_event(
            delivery_id=delivery,
            event_type="issues",
            repo="octo/widget",
            issue_key=issue_key("octo/widget", 1),
            payload={"i": 1},
        )
        for attempt in range(attempts):
            claimed = db.claim_next_event()
            assert claimed is not None and claimed.delivery_id == delivery
            assert claimed.attempts == attempt + 1
            if attempt + 1 < attempts:
                # A failed row is terminal; retrying goes through the backoff path.
                assert db.schedule_retry(delivery, delay_seconds=0, error=f"{delivery} died")
        db.mark_event(delivery, "failed", error=f"{delivery} died")

    dead = db.dead_letter_events(max_attempts=3, limit=10)
    assert [row["delivery_id"] for row in dead] == ["burned"]
    assert dead[0]["attempts"] == 3
    assert dead[0]["last_error"] == "burned died"


def test_issue_index_status_reports_rows_prs_and_watermark(db: Database) -> None:
    from carter_omp.github_client import IssueIndexEntry

    for number, is_pr in ((1, False), (2, False), (3, True)):
        db.upsert_issue_index(
            IssueIndexEntry(
                repo="octo/widget",
                number=number,
                is_pull_request=is_pr,
                title=f"t{number}",
                body="",
                state="open",
                state_reason="",
                merged_at="",
                author="alice",
                labels=(),
                comments=0,
                created_at="2026-01-01T00:00:00Z",
                updated_at=f"2026-01-0{number}T00:00:00Z",
                html_url=f"https://github.com/octo/widget/{number}",
            )
        )
    db.set_issue_index_watermark("octo/widget", "2026-02-01T00:00:00Z")

    rows = db.issue_index_status()
    assert len(rows) == 1
    row = rows[0]
    assert (row["repo"], row["rows"], row["pull_requests"]) == ("octo/widget", 3, 1)
    assert row["newest_issue_at"] == "2026-01-03T00:00:00Z"
    assert row["last_synced"] == "2026-02-01T00:00:00Z"


def test_recent_tool_errors_returns_failures_newest_first(db: Database) -> None:
    """A vent carries the run's real errors, not its successes."""
    db.log_tool_call(issue_key="octo/widget#4", tool="gh_push_branch", args={}, error="403 workflow files")
    db.log_tool_call(issue_key="octo/widget#4", tool="gh_search_issues", args={}, result={"value": "ok"})
    db.log_tool_call(issue_key="octo/widget#4", tool="gh_open_pr", args={}, error="422 no commits")
    db.log_tool_call(issue_key="octo/widget#9", tool="gh_push_branch", args={}, error="other issue")

    assert db.recent_tool_errors("octo/widget#4", limit=5) == [
        ("gh_open_pr", "422 no commits"),
        ("gh_push_branch", "403 workflow files"),
    ]
    assert db.recent_tool_errors("octo/widget#4", limit=1) == [("gh_open_pr", "422 no commits")]


def test_self_report_fingerprint_round_trip(db: Database) -> None:
    """A filed report is remembered immediately, so the next run appends.

    GitHub's issue list needs seconds to show a just-created issue; the DB is
    what makes back-to-back reports converge on one issue.
    """
    assert db.self_report_fingerprint("abc") is None
    db.record_self_report("abc", issue_number=41, url="https://x/41", title="t")
    assert db.self_report_fingerprint("abc") == 41
    # Recording again updates in place (same fingerprint → same issue).
    db.record_self_report("abc", issue_number=41, url="https://x/41", title="t2")
    assert db.self_report_fingerprint("abc") == 41
    assert db.self_report_fingerprint("other") is None


def test_solution_retrieval_requires_shared_distinctive_terms(db: Database) -> None:
    """One common word must not pull an unrelated note into the prompt."""
    db.record_solution_entry(
        trigger_desc="gate: gh_push_branch rejects workflow files",
        body="Grant the App Workflows: Read and write and approve the installation.",
    )

    hit = db.match_solution_entry("workflow files rejected by the push gate")
    assert hit is not None and "Workflows" in str(hit["body"])

    assert db.match_solution_entry("workflow timeout in the dashboard") is None
    assert db.match_solution_entry("something else entirely") is None


def test_unknown_dirty_state_is_never_treated_as_clean() -> None:
    from carter_omp.git_ops import DirtyState

    assert DirtyState(uncommitted=0, unpushed=0, summary="", unknown=True).is_dirty
    assert not DirtyState(uncommitted=0, unpushed=0, summary="").is_dirty


def test_latest_event_model_returns_the_newest_recorded_model(db: Database) -> None:
    db.record_event(delivery_id="a", event_type="issues", repo="octo/widget", issue_key="octo/widget#1", payload={})
    db.set_event_model("a", "model/one")
    db.record_event(delivery_id="b", event_type="issues", repo="octo/widget", issue_key="octo/widget#1", payload={})
    db.set_event_model("b", "model/two")

    assert db.latest_event_model("octo/widget#1") == "model/two"
    assert db.latest_event_model("octo/widget#9") is None


def test_tool_call_audit_redacts_secret_fields_and_prunes(db: Database) -> None:
    """The audit trail keeps arguments but never credentials, and ages out."""
    db.log_tool_call(
        issue_key="octo/widget#1",
        tool="gh_post_comment",
        args={"api_key": "sk-live-secret", "body": "keep me"},
        result={"token": "ghp_secret", "value": "ok"},
    )
    with db._lock:  # noqa: SLF001
        row = db._conn.execute("SELECT args_json, result_json FROM tool_calls").fetchone()  # noqa: SLF001
    assert "sk-live-secret" not in row["args_json"]
    assert "ghp_secret" not in row["result_json"]
    assert "keep me" in row["args_json"]

    assert db.prune_tool_calls(older_than_days=0) == 1
    assert db.recent_tool_errors("octo/widget#1") == []


def test_quality_summary_counts_resolutions_cost_and_rework(db: Database) -> None:
    db.record_event(delivery_id="d1", event_type="issues", repo="o/w", issue_key="o/w#1", payload={})
    db.set_event_telemetry(
        "d1",
        fallback_model="",
        duration_ms=1000,
        cost_usd=2.0,
        cache_cost_usd=0.0,
        miss_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_tokens=0,
    )
    db.record_outcome(delivery_id="d1", issue_key="o/w#1", outcome="resolved")
    db.record_outcome(delivery_id="d2", issue_key="o/w#2", outcome="incomplete")
    db.record_outcome(delivery_id="d3", issue_key="o/w#1", outcome="resolved", rework_of="d1")

    summary = db.quality_summary()

    assert summary["resolved"] == 2
    assert summary["decided"] == 3
    assert summary["cost_usd"] == 2.0
    assert summary["cost_per_resolution_usd"] == 1.0
    assert summary["rework_rate"] == 0.5


def test_run_phases_and_receipt_round_trip(db: Database) -> None:
    db.record_run_phase(delivery_id="d1", issue_key="o/w#1", phase="classification", detail="bug")
    db.record_run_phase(delivery_id="d1", issue_key="o/w#1", phase="reproduction", detail="exit=1")
    assert [p["phase"] for p in db.run_phases("d1")] == ["classification", "reproduction"]

    db.record_verification_receipt(
        issue_key="o/w#1",
        head_sha="a" * 40,
        base_sha="b" * 40,
        source="policy",
        phases=[{"phase": "fast", "command": "ruff", "exit_code": 0}],
    )
    receipt = db.latest_verification_receipt("o/w#1", "a" * 40)
    assert receipt is not None
    assert receipt["phases"][0]["exit_code"] == 0
    assert db.latest_verification_receipt("o/w#1", "c" * 40) is None


def test_list_events_newest_first_uses_received_index(db: Database) -> None:
    """`ORDER BY received_at DESC` must be index-backed.

    Without `events_received`, SQLite sorts every event row — payload_json
    included — under the global DB lock. At 32k events that is ~2 s per call;
    the dashboard polls /api/status every 3 s, so requests queue behind the
    lock and the console stops rendering.
    """
    for n in range(3):
        db.record_event(
            delivery_id=f"d{n}",
            event_type="issues",
            repo="octo/widget",
            issue_key=issue_key("octo/widget", n),
            payload={"n": n},
        )

    assert [row.delivery_id for row in db.list_events(limit=2)] == ["d2", "d1"]

    with db._lock:  # noqa: SLF001
        plan = " ".join(
            str(row["detail"])
            for row in db._conn.execute(  # noqa: SLF001
                "EXPLAIN QUERY PLAN SELECT delivery_id FROM events ORDER BY received_at DESC LIMIT 25"
            )
        )
    assert "events_received" in plan


def test_prune_skipped_events_drops_only_old_non_triggers(db: Database) -> None:
    """Retention must never delete an event that actually ran."""
    for delivery_id, state in (
        ("old-skip", "skipped"),
        ("new-skip", "skipped"),
        ("old-done", "done"),
    ):
        db.record_event(
            delivery_id=delivery_id,
            event_type="issues",
            repo="octo/widget",
            issue_key=issue_key("octo/widget", 1),
            payload={"action": "labeled"},
            state=state,
            last_error="label noise" if state == "skipped" else None,
        )

    six_days_ago = iso_seconds_ago(6 * 86400)
    with db._lock:  # noqa: SLF001
        db._conn.execute(  # noqa: SLF001
            "UPDATE events SET received_at = ? WHERE delivery_id IN ('old-skip','old-done')",
            (six_days_ago,),
        )

    assert db.prune_skipped_events(older_than_days=5) == 1
    assert db.get_event("old-skip") is None
    assert db.get_event("new-skip") is not None
    assert db.get_event("old-done") is not None


def test_stranded_issues_covers_failures_without_an_issue_row(db: Database) -> None:
    """A first trigger that fails before the issue is registered is still swept.

    The github-proxy outage failed runs on `name resolution` before any `issues`
    row existed, so the in-flight sweep never saw them and the trigger was lost.
    """
    key = issue_key("octo/widget", 7)
    db.record_event(
        delivery_id="first-try",
        event_type="issues",
        repo="octo/widget",
        issue_key=key,
        payload={"action": "opened"},
    )
    with db._lock:  # noqa: SLF001
        db._conn.execute(  # noqa: SLF001
            "UPDATE events SET state='failed', attempts=3, "
            "last_error='Temporary failure in name resolution' WHERE delivery_id='first-try'"
        )

    candidates = db.stranded_issues(max_attempts=3)

    assert [candidate["key"] for candidate in candidates] == [key]
    assert candidates[0]["repo"] == "octo/widget"
    assert candidates[0]["number"] == 7
    assert candidates[0]["redispatches"] == 0


def test_stranded_issues_skips_deterministic_orphan_failures(db: Database) -> None:
    """A bad payload that died before registration is not retried.

    The orphan sweep exists for transient outages (the github-proxy was down).
    A deterministic failure would burn another run to fail identically.
    """
    key = issue_key("octo/widget", 9)
    db.record_event(
        delivery_id="bad-payload",
        event_type="issues",
        repo="octo/widget",
        issue_key=key,
        payload={"action": "opened"},
    )
    with db._lock:  # noqa: SLF001
        db._conn.execute(  # noqa: SLF001
            "UPDATE events SET state='failed', attempts=3, "
            "last_error='422 validation failed: missing field action' WHERE delivery_id='bad-payload'"
        )

    assert db.stranded_issues(max_attempts=3) == []


def test_stranded_issues_ignores_orphans_older_than_the_window(db: Database) -> None:
    """An outage sweep must not resurrect week-old work.

    autolight#8's failed comment was re-run six days later, long after its PR
    merged. The window keeps the sweep to failures an outage could have caused.
    """
    key = issue_key("octo/widget", 11)
    db.record_event(
        delivery_id="stale",
        event_type="issue_comment",
        repo="octo/widget",
        issue_key=key,
        payload={"action": "created"},
    )
    with db._lock:  # noqa: SLF001
        db._conn.execute(  # noqa: SLF001
            "UPDATE events SET state='failed', attempts=3, "
            "last_error='Temporary failure in name resolution', received_at=? "
            "WHERE delivery_id='stale'",
            (iso_seconds_ago(6 * 86400),),
        )

    assert db.stranded_issues(max_attempts=3, since=iso_seconds_ago(24 * 3600)) == []
    assert [candidate["key"] for candidate in db.stranded_issues(max_attempts=3)] == [key]


def test_abandon_missing_issues_settles_rows_gone_upstream(db: Database) -> None:
    """A deleted issue must leave the work ledger, not sit in an active state."""
    for number in (1, 2):
        db.upsert_issue(
            key=issue_key("octo/widget", number),
            repo="octo/widget",
            number=number,
            state="reproducing",
        )

    assert db.abandon_missing_issues("octo/widget", {1}) == ["octo/widget#2"]
    assert _issue(db, "octo/widget#1").state == "reproducing"
    assert _issue(db, "octo/widget#2").state == "abandoned"
    assert db.abandon_missing_issues("octo/widget", {1}) == []


def test_issue_run_count_ignores_the_current_delivery(db: Database) -> None:
    key = issue_key("octo/widget", 1)
    for delivery_id, state in (("run-1", "done"), ("run-2", "done"), ("run-3", "failed")):
        db.record_event(
            delivery_id=delivery_id,
            event_type="issues",
            repo="octo/widget",
            issue_key=key,
            payload={},
            state=state,
        )

    assert db.issue_run_count(key) == 2
    assert db.issue_run_count(key, exclude_delivery="run-2") == 1
