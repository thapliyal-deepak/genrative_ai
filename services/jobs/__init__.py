"""Durable job records and the worker that fills them in.

store  — the SQLite record, the vocabulary, the housekeeping
runner — one worker thread calling the stage functions in process

Nothing here imports Qt or FastAPI: the canvas, the CLI and the web service are
all callers, and none of them is the one this layer is written for.
"""
from .store import (CANCELLED, DONE, FAILED, QUEUED, RUNNING, TERMINAL,
                    Job, JobStore, default_db_path)
from .recover import resume_orphans
from .runner import HANDLERS, REQUIRES, Cancelled, JobRunner

__all__ = ["Job", "JobStore", "JobRunner", "Cancelled", "HANDLERS", "REQUIRES",
           "QUEUED", "RUNNING", "DONE", "FAILED", "CANCELLED", "TERMINAL",
           "default_db_path", "resume_orphans"]
