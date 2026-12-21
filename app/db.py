"""SQLite job store: the queue and index of episodes. Artifacts live in the job dirs."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'web',
    status TEXT NOT NULL DEFAULT 'queued',
    stage TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    from_stage TEXT,
    title TEXT NOT NULL DEFAULT '',
    duration_s INTEGER,
    cost_usd REAL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created_at);
"""

ACTIVE = ("queued", "running")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Job:
    id: str
    topic: str
    origin: str
    status: str  # queued | running | waiting | done | failed | cancelled
    stage: str
    message: str
    error: str
    from_stage: str | None
    title: str
    duration_s: int | None
    cost_usd: float | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    kind: str = "episode"  # episode | plan | expand
    activity: str | None = None  # what Claude does right now (cleared when the stage or message changes)
    stage_started_at: str | None = None

    @property
    def active(self) -> bool:
        return self.status in ACTIVE

    @property
    def display_title(self) -> str:
        return self.title or self.topic


class JobStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
            if "kind" not in columns:  # added with planning jobs
                conn.execute("ALTER TABLE jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'episode'")
            for column in ("activity", "stage_started_at"):  # added with the live progress display
                if column not in columns:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} TEXT")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # Autocommit; claim_next uses an explicit transaction.
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _job(self, row) -> Job | None:
        return Job(**{f.name: row[f.name] for f in fields(Job)}) if row else None

    def add(self, job_id: str, topic: str, origin: str = "web", kind: str = "episode") -> Job:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO jobs (id, topic, origin, created_at, kind) VALUES (?, ?, ?, ?, ?)",
                (job_id, topic, origin, now(), kind),
            )
        return self.get(job_id)

    def get(self, job_id: str) -> Job | None:
        with self._connect() as conn:
            return self._job(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

    def list(self, limit: int = 50, kind: str | None = "episode") -> list[Job]:
        """Newest first; only episodes by default (``kind=None``: every job, e.g. for the queue)."""
        with self._connect() as conn:
            if kind is None:
                rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC, id DESC LIMIT ?", (limit,))
            else:
                rows = conn.execute("SELECT * FROM jobs WHERE kind = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                                    (kind, limit))
            return [self._job(r) for r in rows]

    def update(self, job_id: str, **values) -> None:
        if not values:
            return
        columns = ", ".join(f"{k} = ?" for k in values)
        with self._connect() as conn:
            conn.execute(f"UPDATE jobs SET {columns} WHERE id = ?", (*values.values(), job_id))

    @staticmethod
    def _lane_filter(kinds: Iterable[str] | None, exclude: Iterable[str]) -> tuple[list[str], list]:
        where, params = [], []
        if kinds is not None:
            kinds = list(kinds)
            where.append(f"kind IN ({', '.join('?' * len(kinds))})")
            params += kinds
        exclude = list(exclude)
        if exclude:
            where.append(f"kind NOT IN ({', '.join('?' * len(exclude))})")
            params += exclude
        return where, params

    def claim_next(self, kinds: Iterable[str] | None = None, exclude: Iterable[str] = ()) -> Job | None:
        """Atomically move the oldest queued job to running.

        ``kinds`` restricts the choice to these job kinds, ``exclude`` skips these (the worker's lanes)."""
        where, params = self._lane_filter(kinds, exclude)
        where.insert(0, "status = 'queued'")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT * FROM jobs WHERE {' AND '.join(where)} ORDER BY created_at, rowid LIMIT 1", params
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            conn.execute(
                "UPDATE jobs SET status = 'running', started_at = ?, error = '', message = '', activity = NULL,"
                " stage_started_at = ? WHERE id = ?",
                (stamp := now(), stamp, row["id"]),
            )
            conn.execute("COMMIT")
        return self.get(row["id"])

    def lane(self, status: str, kinds: Iterable[str] | None = None, exclude: Iterable[str] = ()) -> list[Job]:
        """Jobs of one status in a worker lane, in the order the worker takes them (oldest first)."""
        where, params = self._lane_filter(kinds, exclude)
        where.insert(0, "status = ?")
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM jobs WHERE {' AND '.join(where)} ORDER BY created_at, rowid",
                                [status, *params])
            return [self._job(r) for r in rows]

    def requeue_interrupted(self) -> int:
        """Jobs left 'running' by a crash or restart resume from their artifacts."""
        with self._connect() as conn:
            return conn.execute("UPDATE jobs SET status = 'queued', activity = NULL WHERE status = 'running'").rowcount

    def delete(self, job_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
