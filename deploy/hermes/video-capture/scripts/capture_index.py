"""SQLite lookup index over job.json files.

job.json stays the source of truth. The index only answers "which jobs could match this
identity", "which jobs are queued, in order", and "which finished jobs are old enough to
expire" without reading every job file. It is rebuilt from the job files at startup, so a
missing or corrupt index file costs nothing.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, platform TEXT, canonical_id TEXT, status TEXT NOT NULL,
    created_at REAL, finished_at REAL, pinned INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS aliases (
    alias TEXT NOT NULL, job_id TEXT NOT NULL, PRIMARY KEY (alias, job_id));
CREATE INDEX IF NOT EXISTS jobs_identity ON jobs(platform, canonical_id);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created_at);
"""


class JobIndex:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.connection = self._open()

    def _open(self):
        for attempt in range(2):
            try:
                connection = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
                connection.executescript(SCHEMA)
                return connection
            except sqlite3.DatabaseError:
                if attempt:
                    raise
                for suffix in ("", "-journal", "-wal", "-shm"):
                    Path(str(self.path) + suffix).unlink(missing_ok=True)

    def reset(self):
        with self.lock:
            self.connection.executescript("DELETE FROM jobs; DELETE FROM aliases;")

    def upsert(self, job, canonical_id=None):
        canonical = canonical_id if canonical_id is not None else job.get("canonical_id")
        with self.lock:
            self.connection.execute("BEGIN")
            try:
                self.connection.execute(
                    "INSERT OR REPLACE INTO jobs(id, platform, canonical_id, status, created_at, finished_at, pinned)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (job["id"], job.get("platform"), canonical, job.get("status") or "queued",
                     job.get("created_at"), job.get("finished_at"), 1 if job.get("pinned") else 0))
                self.connection.execute("DELETE FROM aliases WHERE job_id=?", (job["id"],))
                self.connection.executemany(
                    "INSERT OR IGNORE INTO aliases(alias, job_id) VALUES (?,?)",
                    [(alias, job["id"]) for alias in job.get("submitted_aliases", []) if isinstance(alias, str)])
                self.connection.execute("COMMIT")
            except BaseException:
                self.connection.execute("ROLLBACK")
                raise

    def candidates(self, platform, canonical_id, alias=None):
        """Job IDs on this platform with this identity or submitted alias, newest first."""
        with self.lock:
            rows = self.connection.execute(
                "SELECT DISTINCT j.id FROM jobs j LEFT JOIN aliases a ON a.job_id = j.id"
                " WHERE j.platform IS ? AND (j.canonical_id = ? OR (? IS NOT NULL AND a.alias = ?))"
                " ORDER BY j.created_at DESC, j.id", (platform, canonical_id, alias, alias)).fetchall()
        return [row[0] for row in rows]

    def queued(self):
        """Queued jobs as (id, platform), oldest first."""
        with self.lock:
            return [(row[0], row[1]) for row in self.connection.execute(
                "SELECT id, platform FROM jobs WHERE status='queued' ORDER BY created_at, id")]

    def expirable(self, cutoff):
        """IDs of finished jobs whose finished_at is at or before cutoff."""
        with self.lock:
            return [row[0] for row in self.connection.execute(
                "SELECT id FROM jobs WHERE status IN ('complete','failed','cancelled')"
                " AND pinned=0 AND finished_at IS NOT NULL AND finished_at <= ?", (cutoff,))]

    def count(self):
        with self.lock:
            return self.connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    def close(self):
        with self.lock:
            self.connection.close()
