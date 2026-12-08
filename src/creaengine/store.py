"""SQLite store: schema, transactions, hash-chained audit log."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shlex
import sqlite3
import sys
from pathlib import Path

GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces(
  path TEXT PRIMARY KEY, output_roots TEXT NOT NULL, brief_dirs TEXT NOT NULL,
  max_artifact_bytes INTEGER NOT NULL, settle_s REAL NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, schema TEXT NOT NULL, idempotency_key TEXT NOT NULL,
  workspace TEXT NOT NULL, type TEXT NOT NULL, capability TEXT NOT NULL, adapter TEXT NOT NULL,
  cost TEXT NOT NULL, source_json TEXT, spec_json TEXT NOT NULL, outputs_json TEXT NOT NULL,
  inputs_json TEXT NOT NULL, policy_json TEXT NOT NULL, job_hash TEXT NOT NULL,
  state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL,
  cancel_requested INTEGER NOT NULL DEFAULT 0, error_json TEXT, review_json TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_idem_live ON jobs(idempotency_key)
  WHERE state NOT IN ('failed','cancelled','denied');
CREATE INDEX IF NOT EXISTS ix_jobs_state ON jobs(state, created_at);
CREATE TABLE IF NOT EXISTS attempts(
  id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), n INTEGER NOT NULL,
  state TEXT NOT NULL, worker_id TEXT, lease_expires REAL, heartbeat REAL, spend_key TEXT,
  approval_id TEXT UNIQUE, thread_ref TEXT, staging_dir TEXT, started_at REAL, ended_at REAL,
  result_json TEXT, UNIQUE(job_id, n));
CREATE INDEX IF NOT EXISTS ix_attempts_spend ON attempts(spend_key, state);
CREATE TABLE IF NOT EXISTS approvals(
  id TEXT PRIMARY KEY, job_id TEXT NOT NULL, job_hash TEXT NOT NULL, capability TEXT,
  adapter TEXT, expires_at REAL NOT NULL, created_at REAL NOT NULL, approved_by TEXT NOT NULL,
  used_attempt_id TEXT);
CREATE TABLE IF NOT EXISTS artifacts(
  id TEXT PRIMARY KEY, job_id TEXT NOT NULL, attempt_id TEXT, output_rel TEXT NOT NULL,
  staged_path TEXT, final_path TEXT, sha256 TEXT, bytes INTEGER, mime TEXT, width INTEGER,
  height INTEGER, has_alpha INTEGER, validation_json TEXT, state TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_artifacts_job ON artifacts(job_id);
CREATE TABLE IF NOT EXISTS job_events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, ts REAL NOT NULL, kind TEXT NOT NULL,
  data_json TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS job_events_no_update BEFORE UPDATE ON job_events
  BEGIN SELECT RAISE(ABORT, 'job_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS job_events_no_delete BEFORE DELETE ON job_events
  BEGIN SELECT RAISE(ABORT, 'job_events is append-only'); END;
"""


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def default_state_dir() -> Path:
    env = os.environ.get("AB_STATE_DIR")
    if env:
        return Path(env)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "AgentBridge"
    return Path.home() / ".local" / "share" / "agentbridge"


def connect(db_path: str | Path) -> sqlite3.Connection:
    p = Path(db_path)
    if not p.parent.exists():
        p.parent.mkdir(parents=True, mode=0o700)
    conn = sqlite3.connect(str(p), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    with contextlib.suppress(OSError):
        os.chmod(p, 0o600)
    return conn


def migrate(conn: sqlite3.Connection, component: str, versions: list[list[str]]) -> None:
    """Apply a component's additive schema versions once. Runtime tables are never rewritten."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_versions(component TEXT PRIMARY KEY, version INTEGER NOT NULL)")
    with tx(conn):
        row = conn.execute("SELECT version FROM schema_versions WHERE component=?", (component,)).fetchone()
        have = row[0] if row else 0
        if have > len(versions):
            raise RuntimeError(f"{component} schema v{have} is newer than this build (v{len(versions)})")
        for statements in versions[have:]:
            for statement in statements:
                conn.execute(statement)
        conn.execute("INSERT OR REPLACE INTO schema_versions VALUES(?,?)", (component, len(versions)))


def crea_command(conn: sqlite3.Connection, *args: str) -> str:
    """A command to show the owner, pinned to the state directory this connection is using."""
    state = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent
    return shlex.join(["crea", "--state-dir", str(state), *args])


@contextlib.contextmanager
def tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def append_event(conn: sqlite3.Connection, job_id: str | None, kind: str, data: dict, ts: float) -> None:
    """Must be called inside tx(): the hash chain needs serialised writers."""
    row = conn.execute("SELECT hash FROM job_events ORDER BY seq DESC LIMIT 1").fetchone()
    prev = row[0] if row else GENESIS
    payload = canonical({"job_id": job_id, "ts": ts, "kind": kind, "data": data})
    digest = sha256_text(prev + payload)
    conn.execute(
        "INSERT INTO job_events(job_id,ts,kind,data_json,prev_hash,hash) VALUES(?,?,?,?,?,?)",
        (job_id, ts, kind, canonical(data), prev, digest))


def verify_chain(conn: sqlite3.Connection) -> tuple[bool, int | None]:
    prev = GENESIS
    for r in conn.execute("SELECT * FROM job_events ORDER BY seq"):
        payload = canonical({"job_id": r["job_id"], "ts": r["ts"], "kind": r["kind"],
                             "data": json.loads(r["data_json"])})
        if r["prev_hash"] != prev or r["hash"] != sha256_text(prev + payload):
            return False, r["seq"]
        prev = r["hash"]
    return True, None
