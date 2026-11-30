"""Durable records for everything a generation run produces.

The canvas has never had one. A run's state lives in BatchItem objects inside
the Qt process (ui/batch_queue.py), so closing the window loses a running batch
along with any record of what was attempted, what it cost, and what it made.
Every consumer that is not the canvas — the Blender addon, a browser, a farm
dispatcher — needs that record to outlive the app.

SQLite, beside the rest of the per-user state, because jobs are local to one
artist's GPU and churn fast. Deliberately not the shared AWS database Atlas
indexes: a job is not library truth, and most jobs never become an asset. What
is worth keeping crosses into Atlas through W2 ingest, and `asset_id` is the
only link back.

Field names follow Atlas's IngestJob (atlas/service/app/schemas.py) wherever
they mean the same thing — state, reason_code, message, asset_id, created_at,
finished_at — so a refusal reads the same on both sides of that seam rather
than making a reader translate between two vocabularies.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Optional

from services.user_paths import local_root, results_dir

# The four the batch runner already uses (ui/batch_queue.py:332), plus the one
# it has no way to express: a job the user stopped is not a job that failed,
# and reporting it as a failure trains people to ignore failures.
QUEUED, RUNNING, DONE, FAILED, CANCELLED = (
    "queued", "running", "done", "failed", "cancelled")
TERMINAL = frozenset({DONE, FAILED, CANCELLED})

_JSON_COLUMNS = ("params", "provenance", "outputs", "timings")


@dataclass
class Job:
    id: str
    kind: str
    state: str = QUEUED
    stage: str = ""                       # the label the running step reports
    progress: Optional[float] = None      # 0..1, or None where a stage cannot say
    params: dict = field(default_factory=dict)
    # Model, prompt, seed, source images. Separate from params because ingest
    # has to put exactly this in the manifest — mihira-user-stories.md asks for
    # AI output ingested "with its provenance (model, prompt)", and ingest can
    # only record what the job carried. Free now, unbackfillable later.
    provenance: dict = field(default_factory=dict)
    outputs: list = field(default_factory=list)
    thumbnail: str = ""
    reason_code: str = ""
    message: str = ""
    timings: dict = field(default_factory=dict)
    asset_id: str = ""                    # set by Keep; empty until then
    # Who submitted it. Built server-side from whatever identity the request
    # carried, never from anything the client can name itself — see
    # services/web/identity.py. Empty means "before this existed, or made by
    # the CLI on this machine", and those stay visible to everyone: hiding a
    # single-user machine's whole history the day it gained owners would be a
    # worse surprise than showing it.
    owner: str = ""
    created_at: float = 0.0
    started_at: Optional[float] = None
    finished_at: Optional[float] = None

    def as_dict(self) -> dict:
        return asdict(self)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    state       TEXT NOT NULL,
    stage       TEXT NOT NULL DEFAULT '',
    progress    REAL,
    params      TEXT NOT NULL DEFAULT '{}',
    provenance  TEXT NOT NULL DEFAULT '{}',
    outputs     TEXT NOT NULL DEFAULT '[]',
    thumbnail   TEXT NOT NULL DEFAULT '',
    reason_code TEXT NOT NULL DEFAULT '',
    message     TEXT NOT NULL DEFAULT '',
    timings     TEXT NOT NULL DEFAULT '{}',
    asset_id    TEXT NOT NULL DEFAULT '',
    owner       TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    started_at  REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs (created_at DESC);
CREATE INDEX IF NOT EXISTS jobs_state   ON jobs (state);

-- Their own table rather than a growing blob on the row: the tray streams
-- these while a job runs, and a reader that reconnects asks for everything
-- after the last sequence it saw.
CREATE TABLE IF NOT EXISTS job_logs (
    job_id TEXT NOT NULL,
    seq    INTEGER NOT NULL,
    line   TEXT NOT NULL,
    PRIMARY KEY (job_id, seq)
);
"""


def _owner_clause(owner: str) -> tuple[str, list]:
    """What one owner may see: their own rows, plus the unowned legacy ones.

    One function so the rule cannot drift between the list, the counts and the
    single-job fetch — a filter that is right in two of those and missing in
    the third still leaks, and the one that leaks is whichever was added last.
    """
    return "(owner = ? OR owner = '')", [owner]


def default_db_path() -> Path:
    return local_root() / "jobs.db"


def job_out_dir(job_id: str) -> Path:
    """The folder a job writes into — one per run, named by its id.

    Defined here rather than in the runner because discarding a job has to
    delete exactly what running it created, and two places deciding that
    independently is how a delete either misses files or reaches past them.
    """
    return results_dir() / job_id[:8]


class JobStore:
    """Every read and write goes through one connection behind one lock.

    A job store is written by the worker thread and read by every request
    handler at once. SQLite permits that with check_same_thread=False, but only
    one statement at a time — so the lock is the price of not opening a
    connection per request for a database that lives on the same machine and
    holds at most a few thousand rows.
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        # WAL so a long-running write does not block the tray polling for it.
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        # The schema above only builds a *missing* table, so a database made
        # before owners existed keeps its old shape and every query naming the
        # column fails. Adding it here is the whole migration: the default is
        # the legacy owner, which is exactly what those rows are.
        have = {r["name"] for r in self._db.execute("PRAGMA table_info(jobs)")}
        if "owner" not in have:
            self._db.execute("ALTER TABLE jobs ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
        # After the column is certain to exist, and not in _SCHEMA above: an
        # index in there is built against whatever the old table looked like,
        # and on a database made before owners that is a table with no owner
        # column — which fails, and takes the whole store down with it.
        self._db.execute("CREATE INDEX IF NOT EXISTS jobs_owner"
                         " ON jobs (owner, created_at DESC)")
        self._db.commit()

    # ── writing ──────────────────────────────────────────────────────────────

    def create(self, kind: str, params: Optional[dict] = None,
               provenance: Optional[dict] = None, owner: str = "") -> Job:
        job = Job(id=uuid.uuid4().hex, kind=kind, state=QUEUED,
                  params=params or {}, provenance=provenance or {},
                  owner=owner, created_at=time.time())
        with self._lock:
            self._db.execute(
                "INSERT INTO jobs (id, kind, state, params, provenance, owner,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (job.id, job.kind, job.state, json.dumps(job.params),
                 json.dumps(job.provenance), job.owner, job.created_at))
            self._db.commit()
        return job

    def update(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols, values = [], []
        for key, value in fields.items():
            cols.append(f"{key} = ?")
            values.append(json.dumps(value) if key in _JSON_COLUMNS else value)
        values.append(job_id)
        with self._lock:
            self._db.execute(f"UPDATE jobs SET {', '.join(cols)} WHERE id = ?", values)
            self._db.commit()

    def append_log(self, job_id: str, line: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM job_logs WHERE job_id = ?",
                (job_id,)).fetchone()
            seq = int(row["n"])
            self._db.execute(
                "INSERT INTO job_logs (job_id, seq, line) VALUES (?, ?, ?)",
                (job_id, seq, line))
            self._db.commit()
        return seq

    # ── reading ──────────────────────────────────────────────────────────────

    def get(self, job_id: str, owner: Optional[str] = None) -> Optional[Job]:
        """The job, or None — including when it exists but is someone else's.

        Same answer for "no such job" and "not yours" on purpose: a different
        error would confirm the id is real, which is the one thing a stranger
        holding a guessed id should not learn.
        """
        sql, args = "SELECT * FROM jobs WHERE id = ?", [job_id]
        if owner is not None:
            clause, extra = _owner_clause(owner)
            sql += " AND " + clause
            args += extra
        with self._lock:
            row = self._db.execute(sql, args).fetchone()
        return _to_job(row) if row else None

    def list(self, *, state: str = "", kind: str = "", q: str = "",
             owner: Optional[str] = None,
             limit: int = 60, offset: int = 0) -> list[Job]:
        where, args = [], []
        if owner is not None:
            clause, extra = _owner_clause(owner)
            where.append(clause); args += extra
        if state:
            where.append("state = ?"); args.append(state)
        if kind:
            where.append("kind = ?"); args.append(kind)
        if q:
            # The tray's search box. params holds the prompt and the input path,
            # which is what someone actually remembers a job by.
            where.append("(params LIKE ? OR provenance LIKE ? OR kind LIKE ?)")
            args += [f"%{q}%"] * 3
        sql = "SELECT * FROM jobs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        args += [limit, offset]
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [_to_job(r) for r in rows]

    def logs(self, job_id: str, after: int = 0) -> list[tuple[int, str]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT seq, line FROM job_logs WHERE job_id = ? AND seq > ?"
                " ORDER BY seq", (job_id, after)).fetchall()
        return [(int(r["seq"]), r["line"]) for r in rows]

    def counts(self, owner: Optional[str] = None) -> dict:
        sql, args = "SELECT state, COUNT(*) AS n FROM jobs", []
        if owner is not None:
            clause, extra = _owner_clause(owner)
            sql += " WHERE " + clause
            args += extra
        sql += " GROUP BY state"
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return {r["state"]: int(r["n"]) for r in rows}

    # ── housekeeping ─────────────────────────────────────────────────────────

    def reap_running(self) -> int:
        """Fail whatever was running when the service last stopped.

        Resuming is not on offer: a stage killed mid-write may have left a
        partial FBX or a half-written USD layer, and silently carrying on from
        there produces a corrupt asset nobody knows to distrust. Saying the
        service restarted is honest and the retry is one click.
        """
        with self._lock:
            cur = self._db.execute(
                "UPDATE jobs SET state = ?, reason_code = ?, message = ?,"
                " finished_at = ? WHERE state IN (?, ?)",
                (FAILED, "service_restarted",
                 "The job service stopped while this was running. Nothing was "
                 "resumed — run it again.", time.time(), RUNNING, QUEUED))
            self._db.commit()
            return cur.rowcount

    def prune(self, days: int = 30) -> int:
        """Drop finished jobs older than `days`, and their logs.

        The tray is not a second library — anything worth keeping went to Atlas
        through Keep, and a job that was kept still leaves the asset behind.
        Without this the tray silently becomes an archive nobody curates.
        """
        cutoff = time.time() - days * 86400
        _prune_uploads(cutoff)
        with self._lock:
            ids = [r["id"] for r in self._db.execute(
                "SELECT id FROM jobs WHERE finished_at IS NOT NULL AND finished_at < ?",
                (cutoff,)).fetchall()]
            for job_id in ids:
                self._db.execute("DELETE FROM job_logs WHERE job_id = ?", (job_id,))
                self._db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            self._db.commit()
        return len(ids)

    def discard(self, job_id: str) -> dict:
        """Delete a job, its logs, and the folder it wrote into.

        The folder is the job's own — created for it, named after it, written
        to by nothing else — so removing it takes the outputs and no more. A
        file the run merely *read*, an uploaded source image among them, is not
        touched: it belongs to whoever put it there.
        """
        removed = {"files": 0, "folder": ""}
        folder = job_out_dir(job_id)
        try:
            if folder.is_dir():
                for f in sorted(folder.rglob("*"), reverse=True):
                    if f.is_file():
                        f.unlink(missing_ok=True)
                        removed["files"] += 1
                    elif f.is_dir():
                        f.rmdir()
                folder.rmdir()
                removed["folder"] = str(folder)
        except OSError as exc:
            # A file held open by a viewer is not a reason to keep the record.
            removed["error"] = str(exc)
        with self._lock:
            self._db.execute("DELETE FROM job_logs WHERE job_id = ?", (job_id,))
            self._db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            self._db.commit()
        return removed

    def close(self) -> None:
        with self._lock:
            self._db.close()


def _prune_uploads(cutoff: float) -> None:
    """Drop staged input images older than the jobs that referenced them.

    They are copies of files the user still has; keeping them forever turns a
    staging folder into a second, unlabelled asset library.
    """
    root = local_root() / "uploads"
    if not root.is_dir():
        return
    for day in root.iterdir():
        try:
            if day.is_dir() and day.stat().st_mtime < cutoff:
                for f in day.iterdir():
                    f.unlink(missing_ok=True)
                day.rmdir()
        except OSError:
            pass                      # a file in use is not worth failing over


def _to_job(row: sqlite3.Row) -> Job:
    data = dict(row)
    for key in _JSON_COLUMNS:
        try:
            data[key] = json.loads(data[key])
        except (TypeError, ValueError):
            data[key] = [] if key == "outputs" else {}
    return Job(**data)
