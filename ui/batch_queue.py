"""Batch Queue — work items live here, not on the canvas.

The canvas stays an editor for one workflow; the nodes on it are the *template*,
supplying each stage's settings. This panel holds the work: one lightweight card
per asset, reorderable, retryable, and savable as a preset.

Execution goes through ui.pipeline, which snapshots the graph into plain data and
runs every stage for one item on its own thread — no node or widget involved.
That is what makes a queue item cost a card instead of a QGraphicsItem with a
proxy widget, the reason the earlier node-per-asset approach bogged the UI down.

Ordering is authoritative in the list widget, and the runner always picks the
first *pending* row rather than tracking an index, so dragging a row up moves it
sooner even while the batch is running.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import urllib.request
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QListWidget, QListWidgetItem, QAbstractItemView, QFileDialog, QMessageBox,
    QMenu, QProgressBar, QListView, QSplitter, QFrame,
)
from PySide6.QtCore import Qt, QObject, QSize, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import (QColor, QDesktopServices, QImage, QImageReader,
                           QPixmap)

from services.stages import fetch
from ui import auth_gate
from ui import theme
from ui import pipeline
from ui.batch_card import CardDelegate, CARD_W, CARD_H, GAP, KEY_ROLE
from ui.batch_inspector import BatchInspector
from ui.log_panel import log as _log
# The order the splitter itself assumes, so a fresh split arrives mapped rather
# than as four empty dropdowns. Shared with the inspector's slots so the two
# cannot disagree about what "unchanged" means.
from ui.view_slots import DEFAULT_ORDER
# VIEWABLE_EXTS comes from the viewer so the two cannot disagree about what
# can be previewed: a batch shows the mesh an item passed through, not the
# artefact it finished on (a USD package renders in nothing here).
from ui.nodes.viewer_node import VIEWABLE_EXTS


def _thumb(path: str) -> QPixmap | None:
    """Decode a card-sized thumbnail without reading the image at full size.

    QPixmap(path).scaled() decodes every pixel first. Letting QImageReader
    downscale during decode instead is about twice as fast on a real turnaround
    (measured cold, 1536x1024 JPEG: 35ms vs 68ms), which matters when a folder of
    them is queued at once. Decoded to the card's width rather than the old
    44x28 row thumb: the grid is the verification surface now, so the image has
    to be legible.
    """
    reader = QImageReader(path)
    reader.setAutoTransform(True)          # honour EXIF orientation
    size = reader.size()
    if size.isValid() and not size.isEmpty():
        reader.setScaledSize(
            size.scaled(CARD_W * 2, CARD_H * 2, Qt.AspectRatioMode.KeepAspectRatio))
    img = reader.read()
    if img.isNull():
        return None                        # unreadable/corrupt — card still works
    return QPixmap.fromImage(img)


class _ProbeThread(QThread):
    """Polls /system_stats off the GUI thread until it answers.

    An unreachable endpoint costs the full socket timeout — measured ~2s on
    Windows loopback, because a closed port there does not refuse fast. Polling
    from the GUI thread (as the ComfyUI node's own startup probe does) therefore
    freezes the UI for the whole cold-start window. Keeping the wait here means
    the queue stays interactive while a server loads its ~7.8GB of weights.
    """

    ready = Signal()
    tick = Signal(int)        # failed-attempt index, for the status line
    gave_up = Signal()

    def __init__(self, url: str, interval_ms: int, max_attempts: int, parent=None):
        super().__init__(parent)
        self._url = url.rstrip("/")
        self._interval = interval_ms
        self._max = max_attempts

    def run(self):
        for attempt in range(self._max):
            if self.isInterruptionRequested():
                return
            try:
                urllib.request.urlopen(f"{self._url}/system_stats", timeout=2)
                self.ready.emit()
                return
            except OSError:
                self.tick.emit(attempt)
            self.msleep(self._interval)
        self.gave_up.emit()

class _ThumbFetcher(QThread):
    """Downloads one card thumbnail. Used for AWS items, whose input is a URL.

    Card-sized and decoded off the GUI thread, like the local _thumb() path —
    a queue full of AWS assets would otherwise stall the panel on N HTTP round
    trips before showing anything.
    """

    # A QImage, not a QPixmap: QPixmap is a paint device and is not safe to
    # build off the GUI thread. One of these runs per queued item, so a batch of
    # fifty AWS assets built fifty pixmaps on fifty threads.
    ready = Signal(str, QImage)       # (item key, thumbnail)

    def __init__(self, key: str, url: str, parent=None):
        super().__init__(parent)
        self._key = key
        self._url = url

    def run(self):
        try:
            req = urllib.request.Request(self._url,
                                         headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = r.read()
        except Exception:
            return                    # no thumbnail is a cosmetic loss only
        img = QImage()
        if not img.loadFromData(data):
            return
        self.ready.emit(self._key, img.scaled(
            CARD_W * 2, CARD_H * 2, Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation))


class _InterruptThread(QThread):
    """POST /interrupt to ComfyUI, off the GUI thread.

    Cancelling has to reach the server: stopping the queue only stops us
    submitting more, while the prompt already accepted keeps running on the GPU
    for minutes. ComfyUI's own /interrupt is the only thing that ends it.

    Off-thread for the reason every other request here is — a server mid-load
    accepts the connection and answers nothing, and this runs from a button
    click, where a frozen window is exactly what the user is trying to escape.
    """

    def __init__(self, url: str, parent=None):
        super().__init__(parent)
        self._url = url

    def run(self):
        import urllib.request
        try:
            req = urllib.request.Request(f"{self._url}/interrupt", data=b"",
                                         method="POST")
            urllib.request.urlopen(req, timeout=5).read()
        except OSError:
            pass          # already gone, or never up — nothing to interrupt


class _SplitThread(QThread):
    """Splits one item's turnaround into panels off the GUI thread.

    The projection scans every column of a multi-megapixel sheet in Python, which
    is far too slow to do inline — it would freeze the panel for a second per
    sheet.
    """

    # detected travels with the result because an automatic split has to know how
    # much to trust it: gaps found is evidence of a sheet, the even-quarters
    # fallback is evidence of nothing. Reading it back out of the note string
    # would make the message wording load-bearing.
    ready = Signal(str, list, str, bool)  # (key, panel paths, how it was read, detected)
    failed = Signal(str, str, str)        # (item key, error, traceback)

    def __init__(self, key: str, image: str, out_dir: str, parent=None):
        super().__init__(parent)
        self._key, self._image, self._out = key, image, out_dir

    def run(self):
        import traceback as _tb
        from services.stages import turnaround

        # Retried once, because the failure this guards against is transient: the
        # same sheet that failed split cleanly on the next attempt every time it
        # was seen in the field, with errors that cannot come from this code's
        # logic ("'cell' object is not subscriptable" — a closure cell where a
        # list of cut positions should be). Retrying turns a lost item into a
        # logged warning; it does not explain the first failure, so the traceback
        # is kept and reported either way.
        found = None
        first_error = ""
        for attempt in (1, 2):
            try:
                found = turnaround.analyse(self._image, out_dir=self._out)
                break
            except Exception as e:
                detail = _tb.format_exc()
                if attempt == 1:
                    first_error = f"{type(e).__name__}: {e}"
                    # Into the activity log rather than the queue's notes: this
                    # is diagnostic detail for whoever reads the log afterwards,
                    # not something to put in front of an operator mid-drop.
                    _log("split", f"attempt 1 failed for {self._image}\n{detail}")
                    continue
                # Both attempts failed — report with the traceback, since the
                # message alone ("not subscriptable") names neither the line nor
                # the object and cost a day of guessing once already.
                self.failed.emit(self._key, f"{type(e).__name__}: {e}", detail)
                return

        # Inside the guard on purpose: summary() and widths index into the cut
        # list, so a bad result raised here rather than in analyse() used to be
        # an unhandled exception in a QThread — no failed signal, no log line,
        # the item just never reported.
        try:
            note = found.summary()
            if found.widths:
                note += (f" · {', '.join(str(x) for x in found.widths)} px "
                         f"of {found.width}")
        except Exception as e:
            self.failed.emit(self._key, f"{type(e).__name__}: {e}",
                             _tb.format_exc())
            return

        if first_error:
            note += f"  (first attempt failed: {first_error})"
        self.ready.emit(self._key, found.paths, note, found.detected)


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif"}

# A row of four square panels is 4:1; a portrait character sheet about 2.7:1. A
# single product photo is rarely past 1.5:1, so the shape of the file separates
# the two before anything looks at its content.
_STRIP_MIN_ASPECT = 2.0


def _missing_models(url: str, workflow: str) -> list[str]:
    """Models this workflow needs that the server says it does not have.

    Only the answers the server gave itself — a model it listed as unavailable.
    Guesses are left out on purpose: a batch is refused over this, and refusing a
    runnable queue is worse than letting it run and fail. Anything softer than
    certain has already been logged by the node's own preflight, which runs on
    every workflow selection.

    A server that cannot be reached returns nothing here. It is normal for it to
    be down at this point — the runner starts it — and the check runs again from
    the node once it is up.
    """
    if not url or not workflow:
        return []
    try:
        import json as _json
        import urllib.request as _req
        from services import comfy_graph
        graph = _json.loads(Path(workflow).read_text(encoding="utf-8"))
        with _req.urlopen(f"{url.rstrip('/')}/object_info", timeout=5) as r:
            obj_info = _json.loads(r.read().decode("utf-8", "replace"))
        rep = comfy_graph.check(graph, obj_info)
        return [f"{r.label} = {r.value}" for r in rep.missing]
    except Exception:
        return []


def _looks_like_a_strip(path: str) -> bool | None:
    """Is this image wide enough to be a row of turnaround panels?

    None means unknown rather than no — a remote URL cannot be measured without
    downloading it, and an unreadable file is not evidence either way. Local
    files cost nothing to check: QImageReader.size() reads the header, not the
    pixels.
    """
    if not path or path.startswith("http"):
        return None
    size = QImageReader(path).size()
    if not size.isValid() or size.isEmpty() or size.height() <= 0:
        return None
    return size.width() / size.height() >= _STRIP_MIN_ASPECT

# Filename suffixes that mark a file as one pose of a multi-view asset, so four
# separate images can describe one item. "hero_front.png" + "hero_back.png" +
# "hero_left.png" + "hero_right.png" become a single queue item named "hero".
# The alternative — one image per item — cannot express four views at all, since
# the ComfyUI node would have to guess which pose it was handed.
VIEW_SUFFIXES = {
    "front": "front", "f": "front",
    "back":  "back",  "rear": "back", "b": "back",
    "left":  "left",  "l": "left",
    "right": "right", "r": "right",
}


def _views_from_turnarounds(turns: list[dict]) -> dict[str, str]:
    """Map turnaround entries to {view: url} when their names identify views.

    Some assets store one turnaround *sheet*; others store the four views as
    separate files (…_front.png, …_back.png). Only the second case can be mapped,
    and only when at least two distinct views are named — a single file called
    "hero_front.png" is far more likely to be a whole sheet whose name happens to
    say front than a one-view asset.
    """
    found: dict[str, str] = {}
    for t in turns:
        _stem, view = _view_of(Path(t.get("name") or t.get("url", "")))
        if view and view not in found:
            found[view] = t["url"]
    return found if len(found) >= 2 else {}


def _view_of(path: Path) -> tuple[str, str]:
    """Split a filename into (asset stem, view) — ("hero_front" → "hero","front").

    Returns ("", "") when the name carries no view suffix, which keeps ordinary
    single-image items working unchanged.
    """
    stem = path.stem
    for sep in ("_", "-", " ", "."):
        if sep in stem:
            head, _, tail = stem.rpartition(sep)
            view = VIEW_SUFFIXES.get(tail.strip().lower())
            if head and view:
                return head, view
    return "", ""

PENDING, RUNNING, DONE, FAILED = "pending", "running", "done", "failed"


# Execution strategies: label → how many jobs may be in flight at once.
STRATEGIES = [
    ("One at a time (gentlest)", 1),
    ("Two in flight (balanced)", 2),
    ("Queue everything (fastest)", 10 ** 6),
]


class BatchItem:
    __slots__ = ("key", "image", "name", "status", "error", "result",
                 "attempts", "done_v", "done_max", "thumb", "extras",
                 "t_start", "t_end", "stage", "views", "original_image",
                 "panels", "panel_note")

    def __init__(self, key: str, image: str, name: str = ""):
        self.key = key
        self.image = image
        self.name = name or Path(image).stem
        self.status = PENDING
        self.error = ""
        self.result = ""
        self.attempts = 0
        self.done_v = 0
        self.done_max = 0
        self.stage = ""            # label of the pipeline step in flight
        self.views: dict[str, str] = {}   # {"front": path, …} for multi-pose items
        # What it was queued with. Assigning views repoints image at the front
        # view, so the card shows what will be generated from; this restores it.
        self.original_image = image
        # Turnaround panels, left to right, once split. The mapping to views is
        # the operator's; this is just what there is to choose from.
        self.panels: list[str] = []
        # How the sheet was read — panel count, detected or fallen back, widths.
        # Shown in the inspector, because a sheet that fell back to even quarters
        # produces panels no reassignment can fix.
        self.panel_note = ""
        self.thumb = None          # QPixmap at card size, decoded once
        self.extras: list[str] = []   # white / refined / PBR maps, as they land
        self.t_start = 0.0
        self.t_end = 0.0

    def all_outputs(self) -> list[str]:
        """Primary result first, then the secondary meshes and maps."""
        out = [self.result] if self.result else []
        return out + [p for p in self.extras if p and p != self.result]

    def preview_path(self) -> str:
        """The newest artefact the 3D Viewer can actually display, or "".

        The headline result is whatever the pipeline ended on — a USD package
        when the graph runs that far — and <model-viewer> renders glTF/GLB only.
        The mesh the package was built from is still in the item's outputs, so
        preview that instead of handing the viewer a file it will silently fail
        to load. Extras are in pipeline order, so the *last* mesh is the most
        processed one (retopo output rather than the raw generated mesh).
        """
        meshes = [p for p in ([*self.extras, self.result] if self.result
                              else list(self.extras))
                  if p and Path(p).suffix.lower() in VIEWABLE_EXTS]
        if not meshes:
            return ""
        # Prefer the textured mesh over the most *processed* one. "Most
        # processed" picks the retopo output, which carries geometry only — so
        # a chain ending in Houdini previewed a white mesh while the textured
        # result sat one entry earlier, looking like generation had lost the
        # textures. The workflow's Trellis2ExportMesh nodes name their outputs
        # (Textured / WhiteMesh / Refined_…), so the name is what distinguishes
        # them; nothing else in the path does.
        textured = [p for p in meshes if "texture" in Path(p).stem.lower()]
        if textured:
            return textured[-1]
        plain = [p for p in meshes
                 if not any(t in Path(p).stem.lower() for t in ("white", "whitemesh"))]
        return (plain or meshes)[-1]

    def elapsed(self) -> str:
        if not self.t_start:
            return ""
        end = self.t_end or time.time()
        secs = int(end - self.t_start)
        return f"{secs // 60}:{secs % 60:02d}"

    def sub_label(self) -> str:
        """The card's one line of secondary text — meaning follows status."""
        if self.status == RUNNING:
            # Step counts only exist while a generator reports them; the rest of
            # the pipeline reports which stage it is in instead.
            if self.done_max:
                return f"{self.stage or 'step'} {self.done_v}/{self.done_max}"
            return f"{self.stage}…" if self.stage else "submitting…"
        if self.status == FAILED:
            return self.error[:48] or "failed"
        if self.status == DONE:
            return self.elapsed() or (Path(self.result).name if self.result else "done")
        return f"queued{f' · retry {self.attempts}' if self.attempts else ''}"

    def pct(self) -> int:
        if self.status in (DONE, FAILED):
            return 100
        if self.status == RUNNING and self.done_max:
            return int(self.done_v / self.done_max * 100)
        return 0


# ── per-item pipeline thread ──────────────────────────────────────────────────

class _ItemThread(QThread):
    """Runs one item through every step of the canvas pipeline.

    One thread per item, not per stage: the stages are sequential for a given
    item anyway, and keeping them in a single thread means the item's whole
    journey has one owner, one failure path and one log stream. Signals carry the
    item key so the panel can route them without tracking threads.
    """

    stage    = Signal(str, str)        # (key, stage label)
    progress = Signal(str, int, int)   # (key, value, maximum)
    extra    = Signal(str, str)        # (key, secondary output path/url)
    line     = Signal(str, str)        # (key, log line)
    done     = Signal(str, str)        # (key, final output)
    failed   = Signal(str, str)        # (key, error)

    def __init__(self, steps, item: BatchItem, out_dir: str, parent=None):
        super().__init__(parent)
        self._steps = steps
        self._key = item.key
        self._name = item.name
        self._image = item.image
        self._views = dict(item.views)
        self._out_dir = out_dir

    def run(self):
        k = self._key
        try:
            result = pipeline.run_item(
                self._steps, self._image, name=self._name, out_dir=self._out_dir,
                log=lambda ln: self.line.emit(k, ln),
                on_stage=lambda label: self.stage.emit(k, label),
                on_progress=lambda v, m: self.progress.emit(k, v, m),
                on_extra=lambda p: self.extra.emit(k, p),
                views=self._views,
            )
        except Exception as e:
            self.failed.emit(k, str(e))
            return
        # Every intermediate artefact is worth keeping — the mesh and the FBX are
        # useful even when the package is the headline result.
        for path in result.outputs[:-1]:
            self.extra.emit(k, path)
        self.done.emit(k, result.final)


# ── runner ────────────────────────────────────────────────────────────────────

class BatchRunner(QObject):
    """Paces submissions and owns the worker threads.

    Not a QThread itself: the per-item threads are, and the pacing decisions are
    cheap. Threads are held in a dict until they finish, because a QThread that
    gets garbage collected mid-run takes the process down with it.
    """

    changed = Signal(str)        # item key whose row needs repainting
    state = Signal()             # aggregate counts / buttons need refreshing
    message = Signal(str)        # one-line status for the panel header

    PROBE_MS = 2000
    PROBE_MAX = 180              # 180 × 2s = 6 minutes waiting for a cold server
    STAGGER_MS = 3000            # spacing between submissions

    def __init__(self, panel: "BatchQueuePanel"):
        super().__init__(panel)
        self._panel = panel
        self._workers: dict[str, _ItemThread] = {}
        self._steps: list = []            # the plan, snapshotted at start()
        self._out_dir = ""                # where this batch's artefacts land
        self._running = 0
        self._started = False
        self._paused = False
        self._probe: _ProbeThread | None = None
        # Owned, parented timer — never QTimer.singleShot with a bare lambda,
        # which can be collected before firing and silently stall the chain.
        self._pump_timer = QTimer(self)
        self._pump_timer.setInterval(self.STAGGER_MS)
        self._pump_timer.timeout.connect(self.pump)

    # ── state ────────────────────────────────────────────────────────────────

    @property
    def running(self) -> int:
        return self._running

    @property
    def started(self) -> bool:
        return self._started

    @property
    def paused(self) -> bool:
        return self._paused

    def limit(self) -> int:
        return self._panel.limit()

    # ── control ──────────────────────────────────────────────────────────────

    def start(self):
        if self._started:
            return

        # Read here to validate before anything starts and to name the pipeline
        # in the strip. pump() re-reads it per item, so editing the graph
        # mid-queue takes effect from the next item — an item already running
        # keeps the plan it began with.
        self._steps = self._panel.plan()
        if not self._steps:
            self.message.emit(
                "Nothing to run — the selected workflow has no generator node "
                "(ComfyUI or fal Generate) on the canvas.")
            return
        problem = self._validate(self._steps)
        if problem:
            self.message.emit(problem)
            return

        # Sign in here or not at all: a stage that needs a session gets it from
        # what is already stored, and a running batch has nobody to ask. One
        # session covers every AWS-backed stage, so this is asked once.
        if pipeline.needs_session(self._steps):
            ok, why = auth_gate.ensure_session(self._panel)
            if not ok:
                self.message.emit(why or "Sign-in required to publish.")
                return

        self._out_dir = self._pick_out_dir(self._steps)
        self._started = True
        self._paused = False
        self.state.emit()
        # Who we publish as lives in the strip, not here: the next pump() emits
        # "Submitting …" straight away and would wipe it from the status line.
        self.message.emit(f"Pipeline: {pipeline.describe(self._steps)}")

        if self._steps[0].kind != pipeline.COMFYUI:
            # Nothing to wait for — a hosted generator is ready when we are.
            self._pump_timer.start()
            self.pump()
            return

        # Silence the node's own probe for the cold-start window: it blocks the
        # GUI thread for the full timeout each time, and our off-thread probe
        # below covers readiness anyway.
        tpl = self._panel.template()
        if tpl is not None and hasattr(tpl, "pause_probe"):
            tpl.pause_probe()
        self.message.emit("Waiting for ComfyUI…")
        self._probe = _ProbeThread(self._steps[0].params["url"], self.PROBE_MS,
                                   self.PROBE_MAX, self)
        self._probe.ready.connect(self._on_ready)
        self._probe.tick.connect(self._on_probe_tick)
        self._probe.gave_up.connect(self._on_probe_gave_up)
        self._probe.start()

    def _pick_out_dir(self, steps) -> str:
        """The one destination every item writes under.

        An explicit destination wins over anything a node names. Results used to
        land wherever the first node that mentioned a folder pointed — the
        ComfyUI output dir for one workflow, a temp folder for a fal one, the
        packager's own folder for the USD step — so "where did the batch go" had
        as many answers as the chain had stages. One root, one answer, and the
        gallery has somewhere to gather from.
        """
        chosen = self._panel.destination()
        if chosen:
            Path(chosen).mkdir(parents=True, exist_ok=True)
            return self._remember(chosen)
        for step in steps:
            out = (step.params.get("out") or "").strip()
            if out:
                return self._remember(out)
        # Not a temp folder. This branch is what the fal and File chains take —
        # none of them names an output dir — and mkdtemp(prefix="batch_") put a
        # finished batch in %TEMP% under a random name held only in memory: the
        # window closes, the path is gone, and Windows may delete the folder
        # anyway. A named folder under Documents is findable a week later.
        from config import default_output_dir
        root = default_output_dir()
        root.mkdir(parents=True, exist_ok=True)
        self._panel.note(f"No destination set — results go to {root}")
        return self._remember(str(root))

    def _remember(self, root: str) -> str:
        """Write the run's root to .env so the path outlives the window.

        out_root() is read by every "where did it go" affordance — the results
        window, Reveal in Explorer, the queue's destination label. It used to be
        an attribute on this object, so quitting the app was enough to lose it
        even when the files were fine.
        """
        try:
            from config import save_env_key
            save_env_key("LAST_OUT_DIR", root)
        except Exception:
            pass            # a read-only .env must not stop a batch
        return root

    @staticmethod
    def _validate(steps) -> str:
        """Catch the misconfigurations that would fail identically on every item.

        A freshly added ComfyUI node has no workflow selected, and a fal node
        with no Model Selector wired has no model id — without this the whole
        queue would run and fail one item at a time for the same reason.
        """
        first = steps[0]
        if first.kind == pipeline.COMFYUI:
            wf = first.params.get("workflow") or ""
            if not wf or not Path(wf).exists():
                return "Select a workflow JSON in the ComfyUI node first."
            gone = _missing_models(first.params.get("url") or "", wf)
            if gone:
                return ("ComfyUI does not have: " + ", ".join(gone)
                        + ". Run setup to fetch them, or pick a workflow that "
                          "uses what is installed.")
        elif first.kind == pipeline.FAL:
            if not first.params.get("model_id"):
                return ("The fal Generate node has no model — connect a Model "
                        "Selector node to it.")
        for step in steps:
            if step.kind == pipeline.GLB_TO_FBX and not step.params.get("blender"):
                return "Select blender.exe in the GLB → FBX node first."
            if step.kind == pipeline.USD_PACKAGE and not step.params.get("tool"):
                return "Select the usd-packager tool in the USD Packager node first."
            if step.kind == pipeline.HOUDINI_RETOPO and not step.params.get("hython"):
                return "Select hython in the Houdini Retopo node first."
        return ""

    def toggle_pause(self):
        self._paused = not self._paused
        if not self._paused:
            self.pump()
        self.state.emit()

    def cancel(self):
        """Stop the queue *and* the job already running.

        stop() alone only stops us submitting more work; the prompt ComfyUI has
        already accepted keeps running on the GPU, which is not what anyone
        means by cancel. This also interrupts the server and marks whatever was
        in flight as cancelled, so the cards do not sit on "running" forever.
        """
        was_running = self._running
        self.stop()

        url = ""
        for step in self._steps:
            if step.kind == pipeline.COMFYUI:
                url = (step.params.get("url") or "").rstrip("/")
                break
        if url:
            th = _InterruptThread(url, self)
            th.finished.connect(lambda t=th: self._interrupts.remove(t)
                                if t in self._interrupts else None)
            self._interrupts.append(th)      # hold the ref — see _release
            th.start()

        for it in self._panel.ordered_items():
            if it.status == RUNNING:
                it.status = FAILED
                it.error = "Cancelled"
                it.stage = ""
                it.t_end = time.time()
                self.changed.emit(it.key)
        self._running = 0
        self._tpl_settle("Batch cancelled", theme.WARN)
        self.message.emit(
            f"Cancelled — {was_running} job(s) interrupted."
            if was_running else "Cancelled.")
        self.state.emit()

    def stop(self):
        """Stop queuing. Jobs already submitted keep running — ComfyUI owns them."""
        self._started = False
        self._paused = False
        self._pump_timer.stop()
        if self._probe is not None:
            self._probe.requestInterruption()
            self._probe = None
        tpl = self._panel.template()
        if tpl is not None and hasattr(tpl, "resume_probe"):
            tpl.resume_probe()
        self.state.emit()

    # ── readiness gate ───────────────────────────────────────────────────────

    def _on_probe_tick(self, attempt: int):
        tpl = self._panel.template()
        if tpl is None or not hasattr(tpl, "can_spawn"):
            return
        if attempt == 0:
            # Bring the server up exactly once, from the template node.
            if tpl.can_spawn() and not (tpl._comfy_proc and tpl._comfy_proc.poll() is None):
                tpl._start_comfyui()
                # _start_comfyui re-arms the node probe; keep it quiet until ready.
                tpl.pause_probe()
        elif attempt % 5 == 0:
            self.message.emit(
                f"ComfyUI starting… ({attempt * self.PROBE_MS // 1000}s)")

    def _on_ready(self):
        self._probe = None
        tpl = self._panel.template()
        if tpl is not None and hasattr(tpl, "resume_probe"):
            tpl.resume_probe()      # cheap now that the server answers
        if not self._started:
            return
        self._pump_timer.start()
        self.message.emit("ComfyUI ready")
        self.pump()

    def _on_probe_gave_up(self):
        self._probe = None
        self._started = False
        tpl = self._panel.template()
        if tpl is not None and hasattr(tpl, "resume_probe"):
            tpl.resume_probe()
        self.message.emit("ComfyUI never became reachable — nothing queued.")
        self.state.emit()

    # ── dispatch ─────────────────────────────────────────────────────────────

    def pump(self, *_):
        """Submit at most one item per call, honouring the in-flight limit.

        Driven by the stagger timer and by each job finishing. One per call so a
        raised limit does not fire a burst of uploads and /object_info fetches.
        """
        if not self._started or self._paused:
            return
        if self._running >= self.limit():
            return

        item = self._panel.next_pending()
        if item is None:
            if self._running == 0:
                self._pump_timer.stop()
                self._started = False
                d, f = self._panel.counts()[DONE], self._panel.counts()[FAILED]
                tail = f", {f} failed" if f else ""
                self.message.emit(f"Finished — {d} ok{tail}")
                self.state.emit()
                # The batch is over and everything it made is under one root:
                # gather it and show the lot, which is the question you have at
                # this moment. Only when something actually succeeded — opening
                # an empty window on a batch that failed outright is noise.
                if d:
                    self._panel.on_batch_finished(self._out_dir)
            return

        # Re-read the graph for each item. The canvas is a live editor, and
        # "run what is wired up" is what an operator means by it: deleting a
        # stage and watching the queue keep running it is the surprise, not the
        # safety. Read here, not mid-item — an item that has started keeps the
        # plan it started with, which is what the once-at-Start snapshot was
        # protecting.
        steps = self._panel.plan()
        if not steps:
            self.message.emit(
                f"{item.name}: no generator node on the canvas — stopping.")
            self.stop()
            return
        problem = self._validate(steps)
        if problem:
            item.status = FAILED
            item.error = problem
            item.t_end = time.time()
            self.message.emit(f"{item.name}: {problem}")
            self.changed.emit(item.key)
            self.state.emit()
            self.pump()          # move on to the next item rather than stalling
            return
        if pipeline.describe(steps) != pipeline.describe(self._steps):
            self.message.emit(f"Pipeline changed — now: {pipeline.describe(steps)}")
        self._steps = steps

        item.status = RUNNING
        item.attempts += 1
        item.done_v = item.done_max = 0
        item.error = ""
        item.stage = ""
        item.extras.clear()
        item.t_start, item.t_end = time.time(), 0.0
        self._running += 1
        self.changed.emit(item.key)
        self.message.emit(f"Submitting {item.name}  ({Path(item.image).name})")
        self.state.emit()

        worker = _ItemThread(steps, item, self._out_dir, self)
        _Q = Qt.ConnectionType.QueuedConnection
        worker.stage.connect(self._on_stage, _Q)
        worker.progress.connect(self._on_progress, _Q)
        worker.extra.connect(self._on_extra, _Q)
        worker.done.connect(self._on_done, _Q)
        worker.failed.connect(self._on_failed, _Q)
        # Mirror the job log into the generator node's log box — and from there
        # into the activity panel under the canvas, via the node's append_log.
        worker.line.connect(self._tpl_log, _Q)
        # The reference is released here, not in _on_done — see _release.
        worker.finished.connect(lambda k=item.key: self._release(k), _Q)

        # Make the node on the canvas show what it is working on. The queue drives
        # the stages directly rather than the nodes' own run buttons, so none of
        # their status wiring fires unless we do it here.
        tpl = self._panel.template()
        if tpl is not None and hasattr(tpl, "set_running"):
            tpl.set_running(True)
            tpl.set_status(f"Batch: {item.name} — submitting…", theme.INFO)
        self._workers[item.key] = worker  # hold the ref — a collected QThread crashes
        worker.start()

    # ── worker callbacks ─────────────────────────────────────────────────────

    def _tpl_log(self, key: str, line: str):
        tpl = self._panel.template()
        item = self._panel.item(key)
        if tpl is not None and hasattr(tpl, "append_log"):
            tpl.append_log(f"[{item.name if item else key}] {line}")

    def _on_stage(self, key: str, label: str):
        item = self._panel.item(key)
        if item is None or item.status != RUNNING:
            return
        # Each stage reports its own progress, so the counts from the last one
        # must not linger over the next.
        item.stage = label
        item.done_v = item.done_max = 0
        self.changed.emit(key)
        self.message.emit(f"{item.name} — {label}")
        tpl = self._panel.template()
        if tpl is not None and hasattr(tpl, "set_status"):
            tpl.set_status(f"Batch: {item.name} — {label}", theme.INFO)

    def _on_progress(self, key: str, value: int, maximum: int):
        item = self._panel.item(key)
        if item is None or item.status != RUNNING:
            return
        item.done_v, item.done_max = value, maximum
        self.changed.emit(key)

        # Drive the node's own bar/status too, so the canvas reflects the batch.
        tpl = self._panel.template()
        if tpl is None or maximum <= 0 or not hasattr(tpl, "bar"):
            return
        if tpl.bar.maximum() != maximum:
            tpl.bar.setRange(0, maximum)      # busy bar → real one
        tpl.bar.setValue(value)
        pct = int(value / maximum * 100)
        tpl.set_status(
            f"Batch: {item.name} — {item.stage} {value}/{maximum} ({pct}%)",
            theme.INFO)

    def _release(self, key: str):
        """Drop the worker reference — only once run() has actually returned.

        Not done in _finish: done/failed are emitted from *inside* run(), which
        then carries on downloading the white mesh, refined mesh and PBR maps
        (comfyui_node.py:649 onward). Releasing there drops the last reference
        to a still-running QThread — the dict is the only owner, since the
        worker has no QObject parent — and Qt answers that with
        qFatal("QThread: Destroyed while thread is still running"), i.e. an
        abort() that Windows reports as 0xc0000409 in Qt6Core.dll with nothing
        in crash.log. QThread::finished only fires after run() returns; wait()
        then guarantees isRunning() is false before the destructor sees it.
        """
        worker = self._workers.pop(key, None)
        if worker is not None:
            worker.wait()

    def _finish(self, key: str):
        self._running = max(0, self._running - 1)
        self.changed.emit(key)
        self.state.emit()
        self.pump()

    def _tpl_settle(self, text: str, color: str):
        """Take the node out of its running state and leave a result on it."""
        tpl = self._panel.template()
        if tpl is None or not hasattr(tpl, "set_running"):
            return
        tpl.set_running(False)
        tpl.set_status(text, color)

    def _on_extra(self, key: str, path: str):
        item = self._panel.item(key)
        if item is not None and path and path not in item.extras:
            item.extras.append(path)
            self.changed.emit(key)

    def _on_done(self, key: str, path: str):
        item = self._panel.item(key)
        if item is not None:
            item.status = DONE
            item.result = path
            item.stage = ""
            item.t_end = time.time()
            self._tpl_settle(f"Batch: {item.name} done ✓", theme.OK)
        self._finish(key)

    def _on_failed(self, key: str, err: str):
        item = self._panel.item(key)
        if item is not None:
            item.status = FAILED
            item.error = err
            item.stage = ""
            item.t_end = time.time()
            self._tpl_settle(f"Batch: {item.name} failed — {err[:70]}", theme.ERR)
        self._finish(key)


# ── panel ─────────────────────────────────────────────────────────────────────

class BatchQueuePanel(QWidget):
    """The queue UI. Owns the item model; the canvas owns only the template."""

    def __init__(self, find_template, find_viewer=None, find_plan=None,
                 find_orphans=None, use_as_input=None, find_write_dir=None,
                 viewer_dock=None):
        super().__init__()
        # Callables returning the canvas's generator widget / ViewerWidget (or
        # None) and the pipeline for whatever is currently wired up, so the panel
        # never has to know about the scene.
        self._find_template = find_template
        self._find_viewer = find_viewer or (lambda: None)
        self._find_plan = find_plan or (lambda: [])
        # Stage nodes the plan will not reach — named in the strip so a chain
        # broken by a deleted node reads as deliberate or not, before Start.
        self._find_orphans = find_orphans or (lambda: [])
        # Where a mesh picked in the results window goes: the graph's File node.
        # Also a callable, for the same reason as the lookups above.
        self._use_as_input = use_as_input
        # The output folder the graph's Write node declares. A callable too, so
        # repointing that node takes effect on the next read rather than needing a
        # signal — it is the same live-lookup rule as the plan and the template.
        self._find_write_dir = find_write_dir or (lambda: "")
        # The app's one 3D view, handed to the results window when it opens.
        self._viewer_dock = viewer_dock
        self._items: dict[str, BatchItem] = {}
        self._next_uid = 0
        self._previewing: str | None = None      # key of the card shown in the viewer
        self._thumb_loaders: list[_ThumbFetcher] = []   # held: see _load_remote_thumb
        self._splitters: list[_SplitThread] = []        # held for the same reason
        # Items waiting to be split on arrival, and the keys of the splits nobody
        # asked for — see _queue_autosplit.
        self._split_queue: list[str] = []
        self._auto_split: set[str] = set()
        self._split_pump_armed = False
        self._interrupts: list[_InterruptThread] = []   # ditto — see _release
        # One destination for the whole batch, remembered between runs. Empty
        # means "fall back to whatever a node names", which is what shipped
        # before this was configurable.
        self._destination = (os.environ.get("BATCH_OUT_DIR") or "").strip()
        self._gallery = None                     # built on first use

        self.setMinimumWidth(520)
        self.setStyleSheet("background:#191a1d;")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ── template strip: what this batch will run against ──
        # The stages live on nodes that are no longer on screen in batch mode.
        # Showing the whole chain read-only here is the difference between
        # "Start" being a considered click and a hopeful one.
        strip = QWidget()
        strip.setStyleSheet(
            f"background:{theme.CHROME};border-bottom:1px solid {theme.DIVIDER};")
        sh = QHBoxLayout(strip)
        sh.setContentsMargins(10, 5, 10, 5)
        sh.setSpacing(14)
        self._tpl_pipeline = self._strip_label(sh, "pipeline")
        self._tpl_source = self._strip_label(sh, "source")
        self._tpl_out = self._strip_label(sh, "output")
        sh.addStretch()
        outer.addWidget(strip)

        # ── one toolbar. Four stacked rows was fine in a 360px dock; across the
        # full window the buttons stretched to 300px each. ──
        bar = QHBoxLayout()
        bar.setContentsMargins(10, 7, 10, 7)
        bar.setSpacing(6)
        # No Destination… button: the graph's Write node owns the output folder,
        # so there is one place to set it rather than a global setting above the
        # queue that no node knew about. The footer still names where results go.
        for label, slot in (("+ Folder", self._add_folder),
                            ("+ Files", self._add_files),
                            ("+ AWS assets", self._add_aws),
                            ("View results", self._open_gallery),
                            ("Save preset", self._save_preset),
                            ("Load preset", self._load_preset)):
            b = QPushButton(label)
            b.clicked.connect(slot)
            bar.addWidget(b)

        lbl = QLabel("Run:")
        lbl.setStyleSheet(f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;")
        bar.addSpacing(8)
        bar.addWidget(lbl)
        self._strategy = QComboBox()
        self._strategy.addItems([s[0] for s in STRATEGIES])
        self._strategy.setFixedWidth(190)
        bar.addWidget(self._strategy)

        bar.addStretch()

        self._clear_btn = QPushButton("Clear")
        self._clear_btn.clicked.connect(self._clear)
        bar.addWidget(self._clear_btn)
        self._retry_btn = QPushButton("↻  Retry failed")
        self._retry_btn.clicked.connect(self._retry_failed)
        bar.addWidget(self._retry_btn)
        self._pause_btn = QPushButton("⏸  Pause")
        bar.addWidget(self._pause_btn)
        self._cancel_btn = QPushButton("✕  Cancel")
        self._cancel_btn.setToolTip(
            "Stop the queue and interrupt the job running on ComfyUI.\n"
            "Pause only stops the next item from starting.")
        bar.addWidget(self._cancel_btn)
        self._start_btn = QPushButton("▶  Start")
        self._start_btn.setProperty("variant", "primary")
        self._start_btn.setMinimumWidth(110)
        bar.addWidget(self._start_btn)

        outer.addLayout(bar)

        # ── the grid, beside the inspector ──
        # IconMode with a delegate rather than rows: verifying a batch means
        # looking at results, and one 44x28 thumb per row made that a sequence
        # of double-clicks. Selection stays single — the inspector describes one
        # item, and multi-select would leave it guessing which.
        self._list = QListWidget()
        self._list.setViewMode(QListView.ViewMode.IconMode)
        self._list.setResizeMode(QListView.ResizeMode.Adjust)
        self._list.setMovement(QListView.Movement.Static)
        self._list.setUniformItemSizes(True)
        self._list.setSpacing(0)          # the gap is inside the cell, see batch_card
        self._list.setGridSize(QSize(CARD_W + GAP, CARD_H + GAP))
        self._list.setItemDelegate(CardDelegate(
            self._list, self._items.get, lambda k: k == self._previewing))
        self._list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self._list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._list.customContextMenuRequested.connect(self._context_menu)
        self._list.itemDoubleClicked.connect(self._on_double_click)
        self._list.itemSelectionChanged.connect(self._on_selection)
        self._list.setStyleSheet(
            f"QListWidget{{background:{theme.VOID};border:none;padding:{theme.SP_4}px;}}")

        self.inspector = BatchInspector()
        self.inspector.requeue.connect(
            lambda k: (self._requeue([self._items[k]]), self.runner.pump()))
        self.inspector.remove.connect(self._remove_key)
        self.inspector.move_top.connect(self._move_key_to_top)
        self.inspector.open_folder.connect(
            lambda k: self._open_folder(self._items[k]))
        self.inspector.copy_path.connect(
            lambda k: self._copy_path(self._items[k]))
        self.inspector.preview.connect(
            lambda k: self._show_in_viewer(self._items[k]))
        self.inspector.views_set.connect(self._set_views)
        self.inspector.split_asked.connect(self._split_item)
        self.inspector.order_all.connect(self._apply_order_to_pending)

        # The inspector is built and wired here but *hosted* by the main window's
        # right panel, so one properties column serves the whole app instead of
        # one per mode. Everything above still owns it — only its placement moved
        # — which is why the signal wiring above needs no changes.
        outer.addWidget(self._list, 1)

        # ── status foot: progress, counts, and the runner's one-line message ──
        foot = QWidget()
        foot.setStyleSheet(
            f"background:{theme.PANEL};border-top:1px solid {theme.DIVIDER};")
        fv = QVBoxLayout(foot)
        fv.setContentsMargins(10, 6, 10, 7)
        fv.setSpacing(5)

        self._bar = QProgressBar()
        self._bar.setFixedHeight(6)
        self._bar.setTextVisible(False)
        self._bar.setStyleSheet(
            f"QProgressBar{{background:{theme.CTRL};border:none;"
            f"border-radius:{theme.R_XS}px;}}"
            f"QProgressBar::chunk{{background:{theme.OK};"
            f"border-radius:{theme.R_XS}px;}}")
        fv.addWidget(self._bar)

        line = QHBoxLayout()
        line.setSpacing(12)
        self._counts = QLabel("empty")
        self._counts.setStyleSheet(
            f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;border:none;")
        line.addWidget(self._counts)
        self._message = QLabel("")
        self._message.setStyleSheet(
            f"color:{theme.INFO};font-size:{theme.FS_SMALL}px;border:none;")
        line.addWidget(self._message, 1)

        # Where the results are, on screen at all times. It used to be visible
        # only inside the results window and in a message that the next message
        # overwrote, so closing the window left nothing naming the folder. Click
        # to open it; the text is selectable so the path can be copied.
        self._where = QLabel("")
        self._where.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self._where.setCursor(Qt.CursorShape.PointingHandCursor)
        self._where.setStyleSheet(
            f"color:{theme.INK_DIM};font-family:{theme.FONT_MONO};"
            f"font-size:{theme.FS_SMALL}px;border:none;")
        line.addWidget(self._where)
        self._where_btn = QPushButton("Open")
        self._where_btn.setToolTip("Open the results folder")
        self._where_btn.setStyleSheet(
            f"QPushButton{{background:{theme.CTRL};color:{theme.INK};"
            f"border:1px solid {theme.OUTLINE};border-radius:{theme.R_XS}px;"
            f"padding:1px 8px;font-size:{theme.FS_SMALL}px;}}")
        self._where_btn.clicked.connect(self._open_out_root)
        line.addWidget(self._where_btn)
        fv.addLayout(line)
        outer.addWidget(foot)
        # Filled by the _refresh_state() at the end of __init__ — not here, where
        # self.runner does not exist yet and out_root() would raise.

        self.runner = BatchRunner(self)
        self.runner.changed.connect(self._refresh_row)
        self.runner.state.connect(self._refresh_state)
        self.runner.message.connect(self.note)
        self._start_btn.clicked.connect(self.runner.start)
        self._pause_btn.clicked.connect(self.runner.toggle_pause)
        self._cancel_btn.clicked.connect(self.runner.cancel)
        # Raising the limit mid-run should take effect at once.
        self._strategy.currentIndexChanged.connect(self.runner.pump)

        self._refresh_state()

    # ── destination + results gallery ────────────────────────────────────────

    def destination(self) -> str:
        """Where results go: the graph's Write node, else the remembered setting.

        The Write node wins because it is the visible, per-graph answer;
        BATCH_OUT_DIR remains as what an older session (or the node's own folder
        picker) persisted, so nothing is lost when no Write node is wired.
        """
        return (self._find_write_dir() or "").strip() or self._destination

    def _refresh_where(self):
        """Keep the footer's path label matching where results actually are.

        Shows the tail of the path — a full one is 60+ characters and would push
        the message line off the panel — with the whole thing in the tooltip and
        selectable for copying.
        """
        root = self.out_root()
        p = Path(root)
        tail = "…\\" + "\\".join(p.parts[-2:]) if len(p.parts) > 2 else str(p)
        chosen = self._root_is_chosen()
        self._where.setText(tail if chosen else f"{tail}  (default)")
        self._where.setToolTip(
            root if chosen else
            f"{root}\nDefault location — add a Write node to the graph to "
            f"choose another")
        self._where_btn.setEnabled(True)

    def _open_out_root(self):
        """Open the results folder, creating it if the run has not yet.

        The default location is a real answer before anything has been written
        there, so the button has to work then too rather than failing on a folder
        that does not exist.
        """
        root = self.out_root()
        if not root:
            return
        try:
            Path(root).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(root))

    def on_write_dir_changed(self, chosen: str):
        """The graph's Write node was pointed somewhere: follow it.

        Replaces _pick_destination and its toolbar button. The dialog lives on the
        node now; this is only the panel keeping up — the strip, the footer path
        and an open results window all name the destination.
        """
        if not chosen:
            return
        self._refresh_template_strip()
        self._refresh_where()
        self.note(f"Results will go to {chosen}")
        if self._gallery is not None:
            self._gallery.set_root(chosen)

    def on_batch_finished(self, out_dir: str):
        """Batch over: gather everything it produced and show it."""
        root = out_dir or self.destination()
        self._refresh_where()
        if not root:
            return
        found = self.gallery()
        found.show_gathered(root)
        # Logged as well as shown: the label is the current answer, the log is the
        # record. Closing the window, or the app, must not lose the path.
        self.note(f"Results gathered from {root}")
        _log("Batch", f"results in {root}")

    def out_root(self) -> str:
        """Where results are, for gathering: this run's folder, else the setting.

        The runner owns _out_dir — it is resolved at Start and can differ from
        the configured destination when nothing is configured. Reading it off the
        panel was an AttributeError on every path that wanted to look at results.

        LAST_OUT_DIR is the third fallback and the one that survives a restart:
        the runner's attribute dies with the process, and a user who closes the
        app after a batch would otherwise have nothing left pointing at it.

        Never empty. The default output folder is the last resort, because "where
        are the results" has an answer before the first batch as well as after
        one: the folder a run *would* write to. Returning "" instead made the
        results window open on "No destination set" on a fresh install, which
        reads as a misconfiguration when nothing is wrong — the folder just has
        nothing in it yet.
        """
        from config import default_output_dir
        return (getattr(getattr(self, "runner", None), "_out_dir", "")
                or self.destination()        # the Write node, else the setting
                or (os.environ.get("LAST_OUT_DIR") or "").strip()
                or str(default_output_dir()))

    def _root_is_chosen(self) -> bool:
        """True when out_root() is a real decision rather than the default."""
        return bool(getattr(getattr(self, "runner", None), "_out_dir", "")
                    or self.destination()
                    or (os.environ.get("LAST_OUT_DIR") or "").strip())

    def gallery(self):
        """The results window, built on first use.

        Lazily, because it owns a QWebEngineView: building one at startup costs a
        Chromium render process for a window that may never be opened.
        """
        if self._gallery is None:
            from ui.glb_gallery import GlbGallery
            self._gallery = GlbGallery(self, dock=self._viewer_dock)
            self._gallery.send_to_graph.connect(self._send_to_graph)
            self._gallery.closed.connect(self.gallery_closed)
        return self._gallery

    def _open_gallery(self):
        """Open the results window, destination or not.

        It used to refuse without one, which made the app's only 3D view
        unreachable until you had run a batch — and it is a mesh browser too:
        Browse folder… in the window points it anywhere.
        """
        root = self.out_root()
        self.gallery().show_gathered(root)
        if not self._root_is_chosen():
            # Say which folder it opened on, since nobody picked it. The window
            # itself reports whether anything is in there.
            self.note(f"Showing the default results folder — {root}  "
                      f"(a Write node on the graph sets its own)")

    # Set by the window so a closed results window can hand the 3D view back to
    # whatever properties card wants it. A plain attribute rather than a
    # constructor argument: the gallery is built lazily, long after __init__.
    on_gallery_closed = None

    def gallery_closed(self):
        if callable(self.on_gallery_closed):
            self.on_gallery_closed()

    def _send_to_graph(self, path: str):
        """A mesh picked in the results window becomes a graph input."""
        if self._use_as_input is None:
            self.note("No graph to send it to.")
            return
        self._use_as_input(path)

    def note(self, msg: str):
        """The panel's single message channel: shows the line and logs it.

        Everything user-facing goes through here so the activity panel under the
        canvas is a complete record of queue events, not a partial one.
        """
        self._message.setText(msg)
        _log("Batch", msg)

    @staticmethod
    def _strip_label(layout: QHBoxLayout, caption: str) -> QLabel:
        cap = QLabel(caption)
        cap.setStyleSheet(
            f"color:{theme.INK_MUTED};font-size:{theme.FS_LABEL}px;"
            f"font-weight:bold;letter-spacing:1px;border:none;")
        val = QLabel("—")
        val.setStyleSheet(
            f"color:{theme.INK};font-family:{theme.FONT_MONO};"
            f"font-size:{theme.FS_SMALL}px;border:none;")
        layout.addWidget(cap)
        layout.addWidget(val)
        return val

    def _refresh_template_strip(self):
        """Show the pipeline the canvas currently describes, not just one node.

        Read live, so wiring a stage in or switching the workflow is reflected
        before Start is pressed rather than discovered afterwards.
        """
        steps = self._find_plan()
        if not steps:
            self._tpl_pipeline.setText("no generator node on the canvas")
            self._tpl_source.setText("—")
            self._tpl_out.setText("—")
            return

        skipped = self._find_orphans()
        # Session state is shown here rather than announced at Start, so an
        # unsigned publish stage is visible while there is still time to fix it.
        session = (f"   (publishing as {auth_gate.describe()})"
                   if pipeline.needs_session(steps) else "")
        self._tpl_pipeline.setText(
            pipeline.describe(steps)
            + (f"   (skipping {', '.join(skipped)})" if skipped else "")
            + session)
        first = steps[0]
        if first.kind == pipeline.COMFYUI:
            wf = first.params.get("workflow") or ""
            server = (first.params.get("url") or "").replace("http://", "")
            self._tpl_source.setText(
                f"{server} · {Path(wf).name if wf else 'no workflow selected'}")
        else:
            self._tpl_source.setText(
                first.params.get("model_id") or "no model selected")
        # The destination wins over anything a node names, so show what will
        # actually be used rather than the first folder mentioned in the chain.
        if self._destination:
            self._tpl_out.setText(self._destination)
        else:
            out = next((s.params.get("out") for s in steps if s.params.get("out")), "")
            self._tpl_out.setText(
                f"…{os.sep}{Path(out).name}" if out else "temp folder (set one →)")

    # ── template ─────────────────────────────────────────────────────────────

    def template(self):
        return self._find_template()

    def plan(self):
        """The steps for the graph on the canvas right now."""
        return self._find_plan()

    def limit(self) -> int:
        return STRATEGIES[self._strategy.currentIndex()][1]

    # ── model access ─────────────────────────────────────────────────────────

    def item(self, key: str) -> BatchItem | None:
        return self._items.get(key)

    def ordered_items(self) -> list[BatchItem]:
        """Items in display order — the list widget is the source of truth, so a
        dragged row genuinely changes what runs next."""
        out = []
        for row in range(self._list.count()):
            key = self._list.item(row).data(Qt.ItemDataRole.UserRole)
            it = self._items.get(key)
            if it is not None:
                out.append(it)
        return out

    def next_pending(self) -> BatchItem | None:
        for it in self.ordered_items():
            if it.status == PENDING:
                return it
        return None

    def counts(self) -> dict:
        c = {PENDING: 0, RUNNING: 0, DONE: 0, FAILED: 0}
        for it in self._items.values():
            c[it.status] = c.get(it.status, 0) + 1
        return c

    # ── adding ───────────────────────────────────────────────────────────────

    def _add_item(self, image: str, name: str = "", views: dict | None = None) -> BatchItem:
        """Create one queue row. Single place both adding and preset-loading use."""
        key = f"i{self._next_uid}"
        self._next_uid += 1
        it = BatchItem(key, image, name)
        it.views = dict(views or {})
        self._items[key] = it
        it.thumb = _thumb(image)
        # Only a plain string goes in the item data: a Python object would not
        # survive the serialise/deserialise round trip InternalMove performs.
        # Everything the card draws is read back off the BatchItem by key.
        li = QListWidgetItem()
        li.setData(KEY_ROLE, key)
        li.setToolTip(image)
        self._list.addItem(li)
        self._queue_autosplit(it)
        return it

    def _add_paths(self, paths):
        """Add images, folding pose files of the same asset into one item.

        Files whose names end in a view suffix (hero_front / hero-left / …) are
        grouped by their shared stem; everything else is one item per file.
        """
        images = [Path(p) for p in paths
                  if Path(p).is_file() and Path(p).suffix.lower() in IMAGE_EXTS]

        grouped: dict[str, dict[str, str]] = {}
        singles: list[Path] = []
        for p in images:
            stem, view = _view_of(p)
            if view:
                grouped.setdefault(stem, {})[view] = str(p)
            else:
                singles.append(p)

        added = 0
        for p in singles:
            self._add_item(str(p))
            added += 1
        for stem, views in grouped.items():
            # front is the item's representative image: it is what the card
            # thumbnails and what the worker falls back to for absent views.
            primary = views.get("front") or next(iter(views.values()))
            self._add_item(primary, name=stem, views=views)
            added += 1
            missing = [v for v in ("front", "back", "left", "right")
                       if v not in views]
            if missing:
                self.note(f"{stem}: no {', '.join(missing)} image — "
                          "those views will reuse the front image")
        self._refresh_state()
        return added

    def _add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Add folder of images")
        if not folder:
            return
        n = self._add_paths(sorted(Path(folder).iterdir()))
        if n == 0:
            QMessageBox.warning(self, "Batch Queue",
                                f"No images found in:\n{folder}")
        else:
            self.note(f"Added {n} from {Path(folder).name}")

    def _add_aws(self):
        """Queue AWS assets, using each asset's turnaround(s) as the input.

        Turnaround URLs go in as-is: both generator stages accept a URL (ComfyUI
        downloads it, fal uploads or forwards it), so nothing is downloaded here
        except the small thumbnail each card shows.

        An asset can carry several turnarounds, handled three ways:
          * filenames that name views (front/back/left/right) → one item whose
            four poses are those files, the same shape a folder of pose files
            produces;
          * "queue every turnaround separately" ticked → one item per turnaround;
          * otherwise the locked turnaround (or the first) — one item.
        """
        from ui.aws_picker_dialog import AwsPickerDialog, turnarounds_of

        dlg = AwsPickerDialog(self)
        if not dlg.exec():
            return

        each = dlg.each_turnaround()
        added = 0
        # Counted for the summary line: per-asset notes go to the activity log,
        # but the status label only ever shows the last message emitted.
        grouped = picked_locked = 0
        for asset in dlg.selected():
            turns = turnarounds_of(asset)
            if not turns:
                continue
            name = (asset.get("name") or asset.get("code")
                    or str(asset.get("id", "asset")))
            thumb = (asset.get("thumbnail_path") or "").strip()

            views = _views_from_turnarounds(turns)
            if views:
                primary = views.get("front") or next(iter(views.values()))
                it = self._add_item(primary, name=name, views=views)
                self._after_aws_item(it, thumb)
                self.note(f"{name}: {len(views)} named views "
                          f"({', '.join(sorted(views))})")
                grouped += 1
                added += 1
            elif each and len(turns) > 1:
                for i, t in enumerate(turns, start=1):
                    it = self._add_item(t["url"],
                                        name=name if i == 1 else f"{name}_{i}")
                    self._after_aws_item(it, thumb)
                    added += 1
            else:
                it = self._add_item(turns[0]["url"], name=name)
                self._after_aws_item(it, thumb)
                if len(turns) > 1:
                    self.note(f"{name}: using the locked turnaround "
                              f"({turns[0]['name']}) of {len(turns)}")
                    picked_locked += 1
                added += 1

        if added:
            extra = []
            if grouped:
                extra.append(f"{grouped} grouped from named views")
            if picked_locked:
                extra.append(f"{picked_locked} used the locked turnaround of several")
            self.note(f"Added {added} item(s) from AWS"
                      + (f" · {' · '.join(extra)}" if extra else "")
                      + " — inputs stay as URLs; the generator fetches each one")
        self._refresh_state()

    def _after_aws_item(self, item: BatchItem, thumb_url: str):
        if thumb_url:
            self._load_remote_thumb(item.key, thumb_url)

    # ── splitting on arrival ─────────────────────────────────────────────────

    _MAX_SPLIT_THREADS = 2

    def _queue_autosplit(self, it: BatchItem):
        """Split a newly added image without being asked.

        What gets queued is very often already a turnaround, and every one of them
        needed the same two steps — press Split, then read the four dropdowns —
        before a multi-view generate could use it. The split writes to a temp
        folder and changes nothing else, so running it by default costs a
        background read and saves the clicks.

        Trusting the result is the part that stays conditional: see _on_panels.
        """
        if it.views:
            return              # arrived mapped already — pose files, or a preset
        if _looks_like_a_strip(it.image) is False:
            return              # measurably not a strip; unknown still gets a try
        self._auto_split.add(it.key)
        self._split_queue.append(it.key)
        if not self._split_pump_armed:
            self._split_pump_armed = True
            # Deferred for the reason the thumbnail fetches are: this is called
            # from inside the loop that adds a folder, and starting worker
            # threads there competes with building the cards.
            QTimer.singleShot(400, self._pump_splits)

    def _pump_splits(self):
        """Keep at most _MAX_SPLIT_THREADS splits in flight.

        A folder of fifty sheets would otherwise start fifty threads, each one
        scanning every column of a multi-megapixel image.
        """
        self._split_pump_armed = False
        while (self._split_queue
               and len(self._splitters) < self._MAX_SPLIT_THREADS):
            key = self._split_queue.pop(0)
            if key in self._items:
                self._split_item(key, auto=True)

    def _split_finished(self, th: _SplitThread):
        """Release the finished thread and start the next queued split.

        wait() first: at finished() run() has returned, so this returns at once —
        but dropping the last reference to a QThread that has not fully exited is
        a qFatal, not an exception.
        """
        th.wait()
        if th in self._splitters:
            self._splitters.remove(th)
        if self._split_queue:
            self._pump_splits()

    def _split_item(self, key: str, auto: bool = False):
        """Split one item's turnaround so its panels can be assigned to views."""
        it = self._items.get(key)
        if it is None:
            return
        source = it.original_image or it.image
        out = str(Path(self._panel_dir()) / f"{key}_panels")
        # Silent when nobody asked: a folder of fifty images would otherwise put
        # fifty "splitting…" lines in front of whatever the operator was reading.
        if not auto:
            self.note(f"{it.name}: splitting {Path(source).name or source}…")
        th = _SplitThread(key, source, out, self)
        th.ready.connect(self._on_panels, Qt.ConnectionType.QueuedConnection)
        th.failed.connect(
            lambda k, e, tb: self._split_failed(k, e, tb),
            Qt.ConnectionType.QueuedConnection)
        th.finished.connect(lambda t=th: self._split_finished(t),
                            Qt.ConnectionType.QueuedConnection)
        self._splitters.append(th)
        th.start()

    def _split_failed(self, key: str, err: str, detail: str = ""):
        """A split that was asked for reports; one that was not stays quiet.

        An automatic split failing means the image was not a sheet, or was not
        readable as one. Neither is news when nobody requested the split, and the
        item is untouched either way.

        The traceback goes to the activity log in both cases. Quiet in the queue
        is not the same as unrecorded: the one time this failed in the field the
        message alone ("'cell' object is not subscriptable") named neither the
        line nor the object, and there was nothing else to go on.
        """
        auto = key in self._auto_split
        self._auto_split.discard(key)
        if detail:
            _log("split", f"{self._name_of(key)}: split failed after a retry\n{detail}")
        if not auto:
            self.note(f"{self._name_of(key)}: split failed — {err}")

    def _panel_dir(self) -> str:
        """Where split panels live: one folder per queue, reused across items."""
        if not getattr(self, "_panels_root", ""):
            self._panels_root = tempfile.mkdtemp(prefix="batch_panels_")
        return self._panels_root

    def _name_of(self, key: str) -> str:
        it = self._items.get(key)
        return it.name if it is not None else key

    def _on_panels(self, key: str, panels: list, note: str = "",
                   detected: bool = False):
        it = self._items.get(key)
        if it is None:
            return
        auto = key in self._auto_split
        self._auto_split.discard(key)
        if auto:
            if it.views or it.panels:
                return          # a manual split got here first — leave it alone
            if not detected or len(panels) != 4:
                # Weak evidence, and nobody asked: drop the result rather than
                # assign it. A single photo splits into four equal strips just as
                # willingly as a sheet does, and four wrong panels wired to
                # front/back/left/right would be generated from without anyone
                # having chosen them. Pressing Split still produces these panels
                # and the ⚠ note explaining how they were cut.
                return
        it.panels = list(panels)
        it.panel_note = note
        # A saved order means this split was requested by "apply to all": map the
        # panels straight away instead of waiting for another round of clicks.
        saved = getattr(self, "_pending_order", None)
        if saved and it.status == PENDING and not it.views:
            self._assign_by_order(it, saved)
            self.note(f"{it.name}: {note or f'{len(panels)} panel(s)'} → "
                      f"{', '.join(sorted(it.views))}")
        elif not it.views:
            # Otherwise seed the splitter's own assumption — panels are front,
            # back, left, right in order. Filled slots are the point of this
            # step: an operator corrects a guess far faster than they build a
            # mapping from four empty dropdowns, and leaving them empty also
            # left "Apply this order to all pending" disabled, since it has
            # nothing to copy until at least one view is assigned.
            self._assign_by_order(it, list(DEFAULT_ORDER))
            self.note(f"{it.name}: {note or f'{len(panels)} panel(s)'} → "
                      f"{', '.join(DEFAULT_ORDER[:len(panels)])} — change any that are wrong")
        else:
            self.note(f"{it.name}: {note or f'{len(panels)} panel(s)'} — assign them below")
        # Re-selecting refreshes the inspector, which reads panels off the item.
        if self._selected_key() == key:
            self.inspector.set_item(it)
        self._refresh_row(key)

    def _apply_order_to_pending(self, key: str, order: list):
        """Copy one item's panel→view mapping to every other pending item.

        The *order* travels, not the files: each item is split in its own right
        and its panels are assigned by position, which is what makes a batch of
        identically-laid-out sheets a single decision.
        """
        order = [v for v in order]
        if not any(order):
            self.note("Assign at least one view before applying to all.")
            return
        self._pending_order = order
        targets = [i for i in self.ordered_items()
                   if i.status == PENDING and i.key != key]
        if not targets:
            self.note(f"Order saved: {', '.join(v or '—' for v in order)}")
            return
        self.note(f"Applying {', '.join(v or '—' for v in order)} to "
                  f"{len(targets)} pending item(s)…")
        for it in targets:
            if it.panels:
                self._assign_by_order(it, order)
            else:
                self._split_item(it.key)      # _on_panels applies it when ready

    def _assign_by_order(self, it: BatchItem, order: list):
        views = {v: it.panels[i] for i, v in enumerate(order)
                 if v and i < len(it.panels)}
        if views:
            self._set_views(it.key, views, quiet=True)

    def _set_views(self, key: str, views: dict, quiet: bool = False):
        """Apply a view assignment made in the inspector.

        The front view doubles as the item's input image so the card thumbnails
        what will actually be generated from; clearing every slot puts the
        original input back.
        """
        it = self._items.get(key)
        if it is None or it.status == RUNNING:
            return
        it.views = dict(views)
        if views:
            front = views.get("front") or next(iter(views.values()))
            if front != it.image:
                it.image = front
                it.thumb = _thumb(front)
        elif it.original_image and it.image != it.original_image:
            it.image = it.original_image
            it.thumb = _thumb(it.original_image)
        self._refresh_row(key)
        if not quiet:
            self.note(f"{it.name}: "
                      + (f"views set — {', '.join(sorted(views))}" if views
                         else "views cleared, using the single input"))

    def _load_remote_thumb(self, key: str, url: str):
        """Fill a card's thumbnail from a URL without blocking the GUI."""
        loader = _ThumbFetcher(key, url, self)
        loader.ready.connect(self._on_remote_thumb, Qt.ConnectionType.QueuedConnection)
        loader.finished.connect(
            lambda l=loader: self._thumb_loaders.remove(l)
            if l in self._thumb_loaders else None)
        self._thumb_loaders.append(loader)   # a collected QThread aborts the process
        loader.start()

    def _on_remote_thumb(self, key: str, img: QImage):
        """GUI thread: the only place this thumbnail may become a pixmap."""
        it = self._items.get(key)
        if it is None or img.isNull():
            return
        it.thumb = QPixmap.fromImage(img)
        self._refresh_row(key)

    def _add_files(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "Add images", "",
            "Images (*.jpg *.jpeg *.png *.webp *.bmp *.tif *.tiff);;All files (*)")
        if files:
            self.note(f"Added {self._add_paths(files)} file(s)")

    # ── rows ─────────────────────────────────────────────────────────────────

    def _row_of(self, key: str) -> QListWidgetItem | None:
        for row in range(self._list.count()):
            li = self._list.item(row)
            if li.data(KEY_ROLE) == key:
                return li
        return None

    def _refresh_row(self, key: str):
        """Repaint one card. The delegate reads the BatchItem itself, so there
        is nothing to copy across — only the dirty region to invalidate."""
        li = self._row_of(key)
        if li is not None:
            self._list.update(self._list.indexFromItem(li))
        if key == self._selected_key():
            self.inspector.set_item(self._items.get(key))

    def _refresh_state(self):
        c = self.counts()
        total = sum(c.values())
        self._counts.setText(
            f"{total} items · {c[DONE]} done · {c[RUNNING]} running · "
            f"{c[FAILED]} failed · {c[PENDING]} pending" if total else "empty")
        self._bar.setMaximum(max(1, total))
        self._bar.setValue(c[DONE] + c[FAILED])

        busy = self.runner.started
        self._start_btn.setEnabled(total > 0 and not busy)
        self._pause_btn.setEnabled(busy)
        self._cancel_btn.setEnabled(busy)
        # Start resolves the run's root; the label has to follow it, not the
        # setting it may have fallen back from.
        self._refresh_where()
        self._pause_btn.setText("▶  Resume" if self.runner.paused else "⏸  Pause")
        self._retry_btn.setEnabled(c[FAILED] > 0)
        # Reordering while jobs are in flight is fine; editing the set is not.
        self._list.setDragDropMode(
            QAbstractItemView.DragDropMode.InternalMove if total else
            QAbstractItemView.DragDropMode.NoDragDrop)

    # ── selection & the inspector ────────────────────────────────────────────

    def _selected_key(self) -> str:
        sel = self._list.selectedItems()
        return sel[0].data(KEY_ROLE) if sel else ""

    def _on_selection(self):
        self.inspector.set_item(self._items.get(self._selected_key()))

    def _remove_key(self, key: str):
        li = self._row_of(key)
        if li is not None:
            self._list.takeItem(self._list.row(li))
        self._items.pop(key, None)
        if self._previewing == key:
            self._previewing = None
        self._refresh_state()
        self._on_selection()

    def _move_key_to_top(self, key: str):
        li = self._row_of(key)
        if li is None:
            return
        self._list.insertItem(0, self._list.takeItem(self._list.row(li)))
        self._list.setCurrentRow(0)

    def set_active(self, on: bool):
        """The queue became the live view (startup) or is standing down.

        This used to borrow the canvas ViewerNode's web view into the inspector
        and hand it back on the way out. There is no viewer node any more: the
        results window owns the only QWebEngineView and is built on first use,
        so nothing needs lending and there is still only one render process.
        """
        if on:
            self._refresh_template_strip()
            self._on_selection()

    def _selected_items(self) -> list[BatchItem]:
        out = []
        for li in self._list.selectedItems():
            it = self._items.get(li.data(Qt.ItemDataRole.UserRole))
            if it is not None:
                out.append(it)
        return out

    def _requeue(self, items):
        n = 0
        for it in items:
            if it.status in (FAILED, DONE):
                it.status = PENDING
                it.error = ""
                it.result = ""
                self._refresh_row(it.key)
                n += 1
        if n:
            self._refresh_state()
            self.runner.pump()
        return n

    def _retry_failed(self):
        items = [it for it in self._items.values() if it.status == FAILED]
        n = self._requeue(items)
        self.note(f"Requeued {n} failed item(s)")
        # Retrying after a finished run needs the runner going again.
        if n and not self.runner.started:
            self.runner.start()

    def _remove_selected(self):
        for li in self._list.selectedItems():
            key = li.data(Qt.ItemDataRole.UserRole)
            it = self._items.get(key)
            if it is not None and it.status == RUNNING:
                continue          # let it finish; removing mid-flight orphans it
            self._items.pop(key, None)
            self._list.takeItem(self._list.row(li))
        self._refresh_state()

    def _clear(self):
        if self.runner.running:
            QMessageBox.information(
                self, "Batch Queue",
                "Jobs are still running. Pause and let them finish first.")
            return
        self.runner.stop()
        self._items.clear()
        self._list.clear()
        self._message.setText("")
        self._refresh_state()

    def _on_double_click(self, li: QListWidgetItem):
        it = self._items.get(li.data(Qt.ItemDataRole.UserRole))
        if it is None:
            return
        if it.status == FAILED:
            self._requeue([it])
            if not self.runner.started:
                self.runner.start()
        elif it.status == DONE and it.result:
            self._show_in_viewer(it)

    # ── looking at results ───────────────────────────────────────────────────

    def _show_in_viewer(self, it: BatchItem):
        """Open this item's mesh in the results window.

        Per click rather than automatic: pushing every result through QtWebEngine
        as it lands would thrash the view and only the last would be visible.
        """
        if not it.result:
            self.note(f"{it.name}: no output recorded")
            return
        path = it.preview_path()
        if not path:
            self.note(f"{it.name}: {Path(it.result).suffix or 'this output'} is not "
                      "previewable — the viewer renders glTF/GLB only.")
            return
        if not Path(path).exists():
            self.note(f"{it.name}: output missing on disk — {path}")
            return
        from PySide6.QtCore import QUrl
        gal = self.gallery()
        # Gather first so the list around it is this batch's other results, then
        # select the one that was clicked rather than the newest.
        gal.show_gathered(self.out_root())
        gal.select_path(path)
        gal.viewer.load_model(QUrl.fromLocalFile(path).toString())
        # Move the marker, repainting both the old row and the new one.
        previous, self._previewing = self._previewing, it.key
        if previous and previous != it.key:
            self._refresh_row(previous)
        self._refresh_row(it.key)
        suffix = ("" if path == it.result
                  else f"  (mesh — {Path(it.result).name} is the final output)")
        self.note(f"Previewing {Path(path).name}{suffix}")

    def _open_folder(self, it: BatchItem):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        # An AWS item's input is a URL, which has no folder to open — fall back to
        # the result, and say so when there is nothing local either way.
        source = it.result or it.image
        if not it.result and not fetch.local_path(it.image):
            self.note(f"{it.name}: input is a URL — nothing local to open yet")
            return
        target = Path(source)
        folder = target.parent if target.parent.exists() else None
        if folder is None:
            self.note(f"{it.name}: nothing to open")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        self.note(f"Opened {folder}")

    def _copy_path(self, it: BatchItem):
        from PySide6.QtGui import QGuiApplication
        path = it.result or it.image
        QGuiApplication.clipboard().setText(path)
        self.note(f"Copied: {path}")

    def _context_menu(self, pos):
        if not self._list.selectedItems():
            return
        sel = self._selected_items()
        menu = QMenu(self)
        first = sel[0] if sel else None
        if first is not None and first.status == DONE and first.result:
            menu.addAction("Show in 3D Viewer", lambda i=first: self._show_in_viewer(i))
        if first is not None:
            menu.addAction("Open containing folder", lambda i=first: self._open_folder(i))
            menu.addAction("Copy path", lambda i=first: self._copy_path(i))
            menu.addSeparator()
        menu.addAction("Requeue", lambda: self._requeue(sel))
        menu.addAction("Remove", self._remove_selected)
        menu.addSeparator()
        menu.addAction("Move to top", self._move_to_top)
        menu.exec(self._list.mapToGlobal(pos))

    def _move_to_top(self):
        for li in reversed(self._list.selectedItems()):
            row = self._list.row(li)
            self._list.insertItem(0, self._list.takeItem(row))
        # takeItem/insertItem drops selection; harmless, order is what matters.

    # ── presets ──────────────────────────────────────────────────────────────

    def _save_preset(self):
        if not self._items:
            QMessageBox.information(self, "Batch Queue", "Queue is empty.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save batch preset", "batch.json", "JSON (*.json)")
        if not path:
            return
        data = {
            "strategy": self._strategy.currentIndex(),
            "items": [{"image": it.image, "name": it.name}
                      for it in self.ordered_items()],
        }
        try:
            Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")
            self.note(f"Saved {len(data['items'])} items to {Path(path).name}")
        except OSError as e:
            QMessageBox.warning(self, "Batch Queue", f"Could not save:\n{e}")

    def _load_preset(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Load batch preset", "", "JSON (*.json)")
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, "Batch Queue", f"Could not read:\n{e}")
            return
        self._items.clear()
        self._list.clear()
        idx = data.get("strategy")
        if isinstance(idx, int) and 0 <= idx < len(STRATEGIES):
            self._strategy.setCurrentIndex(idx)
        missing = 0
        for entry in data.get("items", []):
            img = entry.get("image", "")
            if not img or not Path(img).is_file():
                missing += 1
                continue
            self._add_item(img, entry.get("name", ""))
        self._refresh_state()
        # Say what was dropped rather than silently loading a short queue.
        tail = f" ({missing} missing on disk, skipped)" if missing else ""
        self.note(f"Loaded {len(self._items)} items{tail}")
