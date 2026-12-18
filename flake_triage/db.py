"""SQLite storage for workflow runs and test results."""

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB = "data/flake-triage.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    repo          TEXT    NOT NULL,
    run_id        INTEGER NOT NULL,
    run_attempt   INTEGER NOT NULL,
    head_sha      TEXT    NOT NULL,
    head_branch   TEXT,
    event         TEXT,
    workflow_name TEXT,
    status        TEXT,
    conclusion    TEXT,
    created_at    TEXT,
    html_url      TEXT,
    raw_json      TEXT    NOT NULL,   -- the run object exactly as the API returned it
    fetched_at    TEXT    NOT NULL,
    PRIMARY KEY (repo, run_id, run_attempt)
);

CREATE TABLE IF NOT EXISTS test_results (
    id            INTEGER PRIMARY KEY,
    repo          TEXT    NOT NULL,
    run_id        INTEGER NOT NULL,
    run_attempt   INTEGER NOT NULL,
    head_sha      TEXT    NOT NULL,
    artifact_name TEXT    NOT NULL,
    report_file   TEXT    NOT NULL,
    report_kind   TEXT    NOT NULL,   -- junit | playwright
    test_id       TEXT    NOT NULL,
    suite         TEXT,
    name          TEXT,
    outcome       TEXT    NOT NULL,   -- passed | failed | error | skipped
    retry         INTEGER NOT NULL DEFAULT 0,
    duration_s    REAL,
    message       TEXT,
    FOREIGN KEY (repo, run_id, run_attempt) REFERENCES runs (repo, run_id, run_attempt)
);

CREATE INDEX IF NOT EXISTS ix_results_key ON test_results (repo, test_id, head_sha);

CREATE TABLE IF NOT EXISTS classifications (
    id            INTEGER PRIMARY KEY,
    result_id     INTEGER NOT NULL REFERENCES test_results (id) ON DELETE CASCADE,
    model         TEXT    NOT NULL,
    category      TEXT    NOT NULL,   -- product_bug | environment | locator | data | unclassified
    reason        TEXT,
    reason_verified INTEGER NOT NULL DEFAULT 0,  -- 1 when the reason quotes the failure message
    raw_response  TEXT,
    classified_at TEXT    NOT NULL,
    UNIQUE (result_id, model)
);
"""


def connect(path=None):
    path = path or os.environ.get("FLAKE_TRIAGE_DB") or DEFAULT_DB
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _add_missing_columns(conn)
    return conn


def _add_missing_columns(conn):
    """Bring a database made by an older version up to the current schema."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(classifications)")}
    if "reason_verified" not in columns:
        with conn:
            conn.execute("ALTER TABLE classifications ADD COLUMN reason_verified INTEGER NOT NULL DEFAULT 0")


def save_run(conn, repo, run, results):
    """Store one run and its test results. results is a list of
    (artifact_name, report_file, report_kind, TestResult).

    Saving the same run and attempt again replaces its rows, so fetch can be re-run."""
    key = (repo, run["id"], run.get("run_attempt", 1))
    with conn:
        conn.execute("DELETE FROM test_results WHERE repo = ? AND run_id = ? AND run_attempt = ?", key)
        conn.execute(
            """INSERT OR REPLACE INTO runs
               (repo, run_id, run_attempt, head_sha, head_branch, event, workflow_name,
                status, conclusion, created_at, html_url, raw_json, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                *key,
                run["head_sha"],
                run.get("head_branch"),
                run.get("event"),
                run.get("name"),
                run.get("status"),
                run.get("conclusion"),
                run.get("created_at"),
                run.get("html_url"),
                json.dumps(run, sort_keys=True),
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        conn.executemany(
            """INSERT INTO test_results
               (repo, run_id, run_attempt, head_sha, artifact_name, report_file, report_kind,
                test_id, suite, name, outcome, retry, duration_s, message)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (*key, run["head_sha"], artifact, report_file, kind,
                 r.test_id, r.suite, r.name, r.outcome, r.retry, r.duration_s, r.message)
                for artifact, report_file, kind, r in results
            ],
        )


def has_run(conn, repo, run_id, run_attempt):
    row = conn.execute(
        "SELECT 1 FROM runs WHERE repo = ? AND run_id = ? AND run_attempt = ?",
        (repo, run_id, run_attempt),
    ).fetchone()
    return row is not None


def executions(conn, repo=None):
    """Rows for scoring: one per test execution."""
    sql = """SELECT repo, test_id, head_sha, run_id, run_attempt, retry, outcome
             FROM test_results"""
    params = ()
    if repo:
        sql += " WHERE repo = ?"
        params = (repo,)
    return conn.execute(sql, params).fetchall()
