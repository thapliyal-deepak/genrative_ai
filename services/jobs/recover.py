"""Pick up generations that outlived the service that started them.

ComfyUI is a separate, detached process — deliberately, so that restarting the
app does not take the engine down mid-run. The consequence nobody thought
through is the other direction: when *this* service restarts, the GPU keeps
working and only the record is lost. reap_running() then marks the job failed,
and eight minutes of Trellis is thrown away while ComfyUI is still busy
producing exactly what was asked for.

So after reaping, anything ComfyUI still knows about is put back. The prompt id
is the handle: recorded on the job when the prompt is accepted, and — for jobs
from before that was recorded — recovered from the shortened id in their own
log, matched by prefix against ComfyUI's history and queue.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Optional

from .store import FAILED, QUEUED, JobStore

_QUEUED_LINE = re.compile(r"Job queued:\s*([0-9a-fA-F-]{6,})")


def _get(url: str, path: str, timeout: float = 15.0):
    with urllib.request.urlopen(f"{url.rstrip('/')}{path}", timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def live_prompts(url: str) -> set[str]:
    """Every prompt id ComfyUI can still account for: finished or in the queue.

    Both matter. A finished one means the mesh is sitting in history waiting to
    be collected; a queued one means it is still coming. Only an id in neither
    is genuinely gone.
    """
    known: set[str] = set()
    try:
        known |= set(_get(url, "/history?max_items=100"))
    except (urllib.error.URLError, OSError, ValueError):
        pass
    try:
        q = _get(url, "/queue")
        for bucket in ("queue_running", "queue_pending"):
            for item in q.get(bucket, []):
                # [number, prompt_id, prompt, extra, outputs]
                if len(item) > 1 and isinstance(item[1], str):
                    known.add(item[1])
    except (urllib.error.URLError, OSError, ValueError):
        pass
    return known


def _prompt_for(job, known: set[str]) -> Optional[str]:
    recorded = (job.provenance or {}).get("prompt_id")
    if recorded and recorded in known:
        return recorded
    return None


def _prompt_from_log(store: JobStore, job, known: set[str]) -> Optional[str]:
    """Match the shortened id a job logged against a full one ComfyUI holds.

    For jobs that ran before the prompt id was recorded properly. The log only
    ever printed the first eight characters, so this matches by prefix — over
    the hundred most recent prompts, a collision there is not a real risk.
    """
    seen = None
    for _, line in store.logs(job.id):
        m = _QUEUED_LINE.search(line)
        if m:
            seen = m.group(1)
    if not seen:
        return None
    matches = [p for p in known if p.startswith(seen)]
    return matches[0] if len(matches) == 1 else None


def resume_orphans(store: JobStore, runner, url: str) -> list[str]:
    """Re-queue every comfyui job the last restart failed but ComfyUI still has.

    Called after reap_running, not instead of it: reaping is what makes the
    state honest, and this is what makes it recoverable. A job whose prompt
    ComfyUI has forgotten stays failed — there is nothing to attach to, and
    pretending otherwise would leave it running forever.
    """
    orphans = [j for j in store.list(state=FAILED, kind="comfyui", limit=200)
               if j.reason_code == "service_restarted"]
    if not orphans:
        return []

    known = live_prompts(url)
    if not known:
        return []

    resumed = []
    for job in orphans:
        prompt = _prompt_for(job, known) or _prompt_from_log(store, job, known)
        if not prompt:
            continue
        store.update(
            job.id, state=QUEUED, reason_code="", message="",
            finished_at=None, stage="ComfyUI",
            params={**job.params, "attach": prompt},
            provenance={**(job.provenance or {}), "prompt_id": prompt})
        store.append_log(
            job.id, f"— service restarted; reattaching to prompt {prompt[:8]}…")
        runner.submit(job.id)
        resumed.append(job.id)
    return resumed
