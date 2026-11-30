"""Per-stage wall-clock timing and peak-VRAM sampling.

Written to answer one question: which pipeline stage actually dominates
per-asset wall time, and how much VRAM does the generate stage really peak at?
The timeout constants scattered through ui/nodes/ are worst-case ceilings the
authors picked, not measurements — this module produces the measurements.

Records land in metrics.jsonl (one JSON object per stage, appended) next to the
executable when frozen, else the project root — same convention as crash.log.
Read them back with:

    python -m services.metrics            # summary table
    python -m services.metrics --raw      # every record

Deliberately free of any Qt or app imports: the same module has to work inside
a headless per-stage CLI runner later, where there is no QApplication.

Instrumentation API — two forms, both nestable and both safe to call from any
thread:

    with metrics.stage("retopo.quadriflow", faces=20000):
        ...

    @metrics.timed("comfyui.job")
    def run(self): ...

For code where wrapping a block would mean reindenting a large body, use the
explicit handle form:

    h = metrics.begin("comfyui.generate", vram=True, asset=name)
    ...
    h.end()

end() is idempotent. Any handle left open when a stage raises is closed by
metrics.close_open(error=...) — call that from the enclosing except block so a
failed stage still records its duration instead of vanishing.

VRAM comes from ComfyUI's /system_stats (server.py:647), which reports
device-wide vram_total/vram_free plus torch's own reserved figures. Sampling is
periodic, so a spike shorter than the interval can be missed — treat peaks as a
floor, not a hard maximum. Set ASSET3D_METRICS_VRAM_INTERVAL to tighten it.

Off switch: ASSET3D_METRICS=0.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

# ── configuration ─────────────────────────────────────────────────────────────

def _enabled() -> bool:
    return os.environ.get("ASSET3D_METRICS", "1").strip().lower() not in (
        "0", "false", "no", "off"
    )


def _log_path() -> Path:
    """Where the metrics log goes.

    Beside the exe was wrong for every installed build: the app runs unelevated
    against Program Files, the append raises OSError, and _write swallows it
    exactly as designed — so instrumentation has been silently recording nothing
    in the field while working perfectly in a checkout. Per user now, next to
    the rest of the machine state.
    """
    override = os.environ.get("ASSET3D_METRICS_PATH", "").strip()
    if override:
        return Path(override)
    if getattr(sys, "frozen", False):
        from .user_paths import local_root
        root = local_root()
        root.mkdir(parents=True, exist_ok=True)
        return root / "metrics.jsonl"
    return Path(__file__).resolve().parent.parent / "metrics.jsonl"


def _comfy_url() -> str:
    return os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")


def _vram_interval() -> float:
    try:
        return max(0.1, float(os.environ.get("ASSET3D_METRICS_VRAM_INTERVAL", "1.0")))
    except ValueError:
        return 1.0


_LOG_PATH = _log_path()
_write_lock = threading.Lock()

# Open handles, per thread — a worker QThread runs one stage stack, and stages
# nest (comfyui.job wraps comfyui.generate).
_open = threading.local()


def _stack() -> list["Stage"]:
    s = getattr(_open, "stack", None)
    if s is None:
        s = []
        _open.stack = s
    return s


# ── record writing ────────────────────────────────────────────────────────────

def _write(record: dict) -> None:
    line = json.dumps(record, default=str)
    try:
        with _write_lock:
            with _LOG_PATH.open("a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
    except OSError:
        pass  # never let instrumentation break the pipeline

    # Mirror a one-liner to stderr so it also lands in the app's captured log.
    # stderr, not stdout: headless callers (python -m services.stages) print the
    # result path on stdout for `$(...)` capture, and a stray metrics line there
    # would be read as part of the path.
    bits = [f"{record['stage']}", f"{record['seconds']:.1f}s"]
    if not record.get("ok", True):
        bits.append("FAILED")
    peak = record.get("vram_peak_used_mb")
    if peak is not None:
        bits.append(f"peak {peak:.0f}MB")
        headroom = record.get("vram_min_free_mb")
        if headroom is not None:
            bits.append(f"free {headroom:.0f}MB")
    try:
        print(f"[metrics] {'  '.join(bits)}", file=sys.stderr, flush=True)
    except Exception:
        pass


# ── VRAM sampling ─────────────────────────────────────────────────────────────

_MB = 1024.0 * 1024.0


class _VramSampler:
    """Polls ComfyUI /system_stats, tracking peak used / minimum free VRAM.

    Holds no reference to the thread that drives it, and the thread's target is
    a module-level function — so sampler and thread never form a reference
    cycle. That matters here because main.py disables the cyclic collector
    (main.py:19), so anything cyclic would leak for the process lifetime.
    """

    __slots__ = ("url", "interval", "stop", "peak_used", "peak_torch",
                 "min_free", "total", "device", "samples", "errors",
                 "consec_errors")

    # An unreachable endpoint costs a full HTTP timeout per attempt (measured:
    # ~2s on Windows loopback with nothing listening — connect does not fail
    # fast). Retrying that for the length of a 10-minute stage is pure waste, so
    # give up after a few consecutive misses and record zero samples instead.
    MAX_CONSEC_ERRORS = 3
    REQUEST_TIMEOUT = 1.5

    def __init__(self, url: str, interval: float):
        self.url = url
        self.interval = interval
        self.stop = threading.Event()
        self.peak_used: float | None = None
        self.peak_torch: float | None = None
        self.min_free: float | None = None
        self.total: float | None = None
        self.device: str | None = None
        self.samples = 0
        self.errors = 0
        self.consec_errors = 0

    def _miss(self) -> None:
        self.errors += 1
        self.consec_errors += 1
        if self.consec_errors >= self.MAX_CONSEC_ERRORS:
            self.stop.set()

    def poll_once(self) -> None:
        try:
            req = urllib.request.Request(f"{self.url}/system_stats")
            with urllib.request.urlopen(req, timeout=self.REQUEST_TIMEOUT) as r:
                stats = json.loads(r.read().decode("utf-8", errors="replace"))
        except Exception:
            self._miss()
            return

        devices = stats.get("devices") or []
        if not devices:
            self._miss()
            return
        d = devices[0]
        total = d.get("vram_total")
        free = d.get("vram_free")
        t_total = d.get("torch_vram_total")
        t_free = d.get("torch_vram_free")
        if total is None or free is None:
            self._miss()
            return

        used = total - free
        self.samples += 1
        self.consec_errors = 0
        if self.device is None:
            self.device = d.get("name")
            self.total = total
        if self.peak_used is None or used > self.peak_used:
            self.peak_used = used
        if self.min_free is None or free < self.min_free:
            self.min_free = free
        if t_total is not None and t_free is not None:
            t_used = t_total - t_free
            if self.peak_torch is None or t_used > self.peak_torch:
                self.peak_torch = t_used

    def fields(self, pending: bool = False) -> dict:
        if not self.samples:
            # Never silently emit a bare zero here — "0 samples, 0 errors" would
            # read identically to "VRAM was never sampled". Say which it is:
            # pending  = stage ended before the first poll returned (short stage)
            # unreachable = polls ran and ComfyUI did not answer
            return {
                "vram_samples": 0,
                "vram_errors": self.errors,
                "vram": "pending" if pending else "unreachable",
            }
        out = {
            "vram_samples": self.samples,
            "vram_errors": self.errors,
            "vram_peak_used_mb": round(self.peak_used / _MB, 1),
            "vram_min_free_mb": round(self.min_free / _MB, 1),
        }
        if self.peak_torch is not None:
            out["vram_peak_torch_mb"] = round(self.peak_torch / _MB, 1)
        if self.total is not None:
            out["vram_total_mb"] = round(self.total / _MB, 1)
        if self.device:
            out["gpu"] = self.device
        return out


def _sample_loop(sampler: _VramSampler) -> None:
    sampler.poll_once()          # a baseline sample before the work starts
    while not sampler.stop.wait(sampler.interval):
        sampler.poll_once()
    # A closing sample catches a peak that landed between the last poll and the
    # stage ending — but only when the endpoint has actually been answering.
    # Against a dead endpoint this would just burn another full timeout.
    if sampler.samples:
        sampler.poll_once()


# ── the stage handle ──────────────────────────────────────────────────────────

class Stage:
    """One timed span. Use via stage()/timed()/begin(); end() is idempotent."""

    __slots__ = ("name", "meta", "_t0", "_sampler", "_thread", "_ended")

    def __init__(self, name: str, vram: bool = False, **meta):
        self.name = name
        self.meta = meta
        self._t0 = time.perf_counter()
        self._ended = False
        self._sampler: _VramSampler | None = None
        self._thread: threading.Thread | None = None

        if vram and _enabled():
            self._sampler = _VramSampler(_comfy_url(), _vram_interval())
            self._thread = threading.Thread(
                target=_sample_loop, args=(self._sampler,),
                name=f"vram:{name}", daemon=True,
            )
            self._thread.start()

        _stack().append(self)

    def note(self, **fields) -> None:
        """Attach extra fields discovered mid-stage (output size, face count…)."""
        self.meta.update(fields)

    def end(self, ok: bool = True, error: str | None = None) -> float:
        if self._ended:
            return 0.0
        self._ended = True
        seconds = time.perf_counter() - self._t0

        if self._sampler is not None:
            self._sampler.stop.set()
            if self._thread is not None:
                # Short join only. The sampler may be parked in an HTTP timeout,
                # and a stage must never stall its worker thread waiting for
                # instrumentation — it's a daemon thread, so letting it outlive
                # this call is harmless. Whatever peaks it recorded by now are
                # read below; a straggling write can only affect a record we've
                # already emitted, which we don't care about.
                self._thread.join(timeout=0.25)

        try:
            _stack().remove(self)
        except ValueError:
            pass

        if not _enabled():
            return seconds

        record = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "stage": self.name,
            "seconds": round(seconds, 2),
            "ok": ok,
            "pid": os.getpid(),
        }
        if error:
            record["error"] = error[:500]
        record.update(self.meta)
        if self._sampler is not None:
            still_running = self._thread is not None and self._thread.is_alive()
            record.update(self._sampler.fields(pending=still_running))
        _write(record)
        return seconds

    # context-manager form
    def __enter__(self) -> "Stage":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.end(ok=exc_type is None,
                 error=None if exc is None else f"{exc_type.__name__}: {exc}")
        return False


# ── public API ────────────────────────────────────────────────────────────────

def begin(name: str, vram: bool = False, **meta) -> Stage:
    """Start a stage and return its handle. Caller must call .end()."""
    return Stage(name, vram=vram, **meta)


def stage(name: str, vram: bool = False, **meta) -> Stage:
    """Context-manager form: `with metrics.stage("name"): ...`"""
    return Stage(name, vram=vram, **meta)


def close_open(error: str | None = None) -> None:
    """Close every stage still open on this thread, marking it failed.

    Call from an except block that wraps begin()/end() pairs, so a stage that
    raised partway still records its duration.
    """
    for s in list(reversed(_stack())):
        s.end(ok=False, error=error)


def timed(name: str, vram: bool = False, attrs: tuple[str, ...] = (), **meta):
    """Decorator form — wraps a whole function (typically a QThread.run body).

    attrs names instance attributes read off self at call time and recorded
    alongside the duration (a leading underscore is stripped from the key), so
    a stage's timing can be read against the parameters that produced it —
    e.g. attrs=("_target",) on a retopo worker logs the target face count.
    Missing attributes are skipped rather than raising.

    Note: workers that catch their own exceptions and report via an error
    signal will still record ok=True, since nothing propagates out of run().
    The duration is correct either way; for accurate ok/error on those, use
    begin()/end() around the block that actually raises.
    """
    def deco(fn):
        def wrapper(*args, **kwargs):
            fields = dict(meta)
            if attrs and args:
                for a in attrs:
                    try:
                        fields[a.lstrip("_")] = getattr(args[0], a)
                    except AttributeError:
                        pass
            with Stage(name, vram=vram, **fields):
                return fn(*args, **kwargs)
        wrapper.__name__ = getattr(fn, "__name__", "wrapper")
        wrapper.__doc__ = fn.__doc__
        wrapper.__wrapped__ = fn
        return wrapper
    return deco


# ── reporting ─────────────────────────────────────────────────────────────────

def load(path: Path | None = None) -> list[dict]:
    p = path or _LOG_PATH
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _pct(values: list[float], q: float) -> float:
    """Nearest-rank percentile — no numpy dependency."""
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return s[idx]


def report(path: Path | None = None) -> str:
    records = load(path)
    if not records:
        return f"No metrics recorded yet ({path or _LOG_PATH})"

    by_stage: dict[str, list[dict]] = {}
    for r in records:
        by_stage.setdefault(r.get("stage", "?"), []).append(r)

    lines = [
        f"{len(records)} records from {path or _LOG_PATH}",
        "",
        f"{'stage':<28}{'n':>4}{'fail':>5}{'med':>9}{'p90':>9}{'max':>9}"
        f"{'peakVRAM':>10}{'minfree':>9}",
        "-" * 92,
    ]
    # Slowest median first — that ordering is the whole point of the exercise.
    for name in sorted(by_stage, key=lambda n: -_pct(
            [r.get("seconds", 0.0) for r in by_stage[n]], 0.5)):
        rs = by_stage[name]
        secs = [r.get("seconds", 0.0) for r in rs]
        fails = sum(1 for r in rs if not r.get("ok", True))
        peaks = [r["vram_peak_used_mb"] for r in rs if "vram_peak_used_mb" in r]
        frees = [r["vram_min_free_mb"] for r in rs if "vram_min_free_mb" in r]
        lines.append(
            f"{name[:28]:<28}{len(rs):>4}{fails:>5}"
            f"{_pct(secs, 0.5):>8.1f}s{_pct(secs, 0.9):>8.1f}s{max(secs):>8.1f}s"
            f"{(f'{max(peaks):.0f}MB' if peaks else '-'):>10}"
            f"{(f'{min(frees):.0f}MB' if frees else '-'):>9}"
        )

    gpus = {r["gpu"] for r in records if r.get("gpu")}
    totals = {r["vram_total_mb"] for r in records if r.get("vram_total_mb")}
    if gpus:
        lines += ["", f"GPU: {', '.join(sorted(gpus))}"
                      + (f"  ({max(totals):.0f}MB total)" if totals else "")]
    lines += [
        "",
        "med/p90/max are wall-clock per stage invocation. peakVRAM is device-wide",
        "used VRAM sampled every "
        f"{_vram_interval():g}s during the stage — a floor, not a hard maximum.",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    if "--raw" in sys.argv:
        for r in load():
            print(json.dumps(r))
    else:
        print(report())
