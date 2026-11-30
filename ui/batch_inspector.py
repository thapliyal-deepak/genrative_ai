"""The batch sidebar — one panel, four states.

What it shows follows the selected item's status, because the useful question
changes with it: a queued item raises "when does this run", a running one "is it
progressing or stuck", a finished one "is the mesh any good", a failed one "why".
A single panel that always showed a preview and timings would have nothing to say
about three of those four.

It shows no 3D preview. It used to host one borrowed from the canvas ViewerNode;
meshes are looked at in the results window now (ui/glb_gallery.py), which gathers
every mesh a batch produced instead of showing one at a time.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QFrame,
    QScrollArea,
)

from ui import theme
from ui.view_slots import ViewSlots

_PILL = {
    "pending": ("Queued",  theme.INK_MUTED, theme.CTRL),
    "running": ("Running", theme.INFO,      theme.INFO_CONTAINER),
    "done":    ("Done",    theme.OK,        theme.OK_CONTAINER),
    "failed":  ("Failed",  theme.ERR,       theme.ERR_CONTAINER),
}


def pill_for(status: str) -> tuple[str, str, str]:
    """(label, foreground, background) for a status, for whoever draws the pill.

    Public because the pill moved out to the card bar that hosts this panel (see
    MainWindow._make_section): the panel no longer has a header of its own, and
    the colours should not be defined twice.
    """
    return _PILL.get(status, _PILL["pending"])

# Stage keys ComfyUIWorker actually emits, in execution order, with the labels
# to show for them. Invented names here would be worse than none: they would be
# read as a spec for stages that do not exist.
_STAGES = [
    ("comfyui.prepare",  "prepare"),
    ("comfyui.generate", "generate"),
    ("comfyui.outputs",  "outputs"),
]


def _short(path: str) -> str:
    """Tail of a path or URL, for a one-line label."""
    return (path or "").split("?")[0].rstrip("/").replace("\\", "/").rsplit("/", 1)[-1]


def _eyebrow(text: str) -> QLabel:
    lbl = QLabel(text.upper())
    lbl.setStyleSheet(
        f"color:{theme.INK_MUTED};font-size:{theme.FS_LABEL}px;"
        f"font-weight:bold;letter-spacing:2px;")
    return lbl


def _row(key: str, value: str, emphasis: bool = False) -> QWidget:
    w = QWidget()
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(8)
    k = QLabel(key)
    k.setStyleSheet(f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;")
    v = QLabel(value)
    v.setStyleSheet(
        f"color:{theme.INK if emphasis else theme.INK_DIM};"
        f"font-family:{theme.FONT_MONO};font-size:{theme.FS_SMALL}px;")
    v.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    v.setWordWrap(True)
    h.addWidget(k)
    h.addStretch()
    h.addWidget(v)
    return w


def _file_chip(path: str) -> QWidget:
    p = Path(path)
    try:
        size = f"{p.stat().st_size / 1_048_576:.1f} MB"
    except OSError:
        size = "missing"
    w = QFrame()
    w.setStyleSheet(
        f"background:{theme.CTRL};border:1px solid {theme.OUTLINE};"
        f"border-radius:{theme.R_XS}px;")
    h = QHBoxLayout(w)
    h.setContentsMargins(6, 4, 6, 4)
    h.setSpacing(6)
    name = QLabel(p.name)
    name.setStyleSheet(
        f"color:{theme.INK};font-family:{theme.FONT_MONO};"
        f"font-size:{theme.FS_SMALL}px;border:none;")
    name.setToolTip(str(p))
    sz = QLabel(size)
    sz.setStyleSheet(
        f"color:{theme.INK_MUTED};font-family:{theme.FONT_MONO};"
        f"font-size:{theme.FS_SMALL}px;border:none;")
    h.addWidget(name, 1)
    h.addWidget(sz)
    return w


class BatchInspector(QWidget):
    """Properties for the selected queue item. Owns no state beyond the key."""

    requeue     = Signal(str)
    remove      = Signal(str)
    move_top    = Signal(str)
    open_folder = Signal(str)
    copy_path   = Signal(str)
    preview     = Signal(str)
    views_set   = Signal(str, dict)   # (item key, {view: path}) — edited here
    split_asked = Signal(str)         # (item key) — split its turnaround into panels
    order_all   = Signal(str, list)   # (item key, [view per panel]) — apply to all
    # Emitted every time the panel is refilled, with ("", "", "") for the empty
    # state. The window listens so a clicked card gets a properties card of its
    # own, the way a selected node does, and so the card's bar can name the item
    # and show its status — see MainWindow._on_item_shown.
    shown       = Signal(str, str, str)   # (item key, name, status)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._key = ""
        self.setStyleSheet(f"background:{theme.PANEL};")
        self.setMinimumWidth(300)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # No header of its own. The name and the status pill live in the title bar
        # of the properties card this panel sits in, which used to mean two
        # stacked headers saying the same thing. They travel there on shown().

        # ── scrolling detail ────────────────────────────────────────────────
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        self._info = QVBoxLayout(body)
        self._info.setContentsMargins(12, 10, 12, 10)
        self._info.setSpacing(8)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        # ── actions ─────────────────────────────────────────────────────────
        acts = QWidget()
        acts.setStyleSheet(f"border-top:1px solid {theme.DIVIDER};")
        self._acts = QHBoxLayout(acts)
        self._acts.setContentsMargins(12, 8, 12, 8)
        self._acts.setSpacing(6)
        outer.addWidget(acts)

        self.set_item(None)

    # ── content ─────────────────────────────────────────────────────────────

    def set_item(self, it):
        self._key = it.key if it is not None else ""
        self._clear(self._info)
        self._clear(self._acts)

        if it is None:
            hint = QLabel("Select a card to inspect it.")
            hint.setStyleSheet(
                f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;")
            self._info.addWidget(hint)
            self._info.addStretch()
            self.shown.emit("", "", "")
            return

        {"done": self._fill_done, "running": self._fill_running,
         "failed": self._fill_failed}.get(it.status, self._fill_pending)(it)
        self._info.addStretch()
        self.shown.emit(self._key, it.name, it.status)

    # ── per-state bodies ────────────────────────────────────────────────────

    def _fill_pending(self, it):
        self._info.addWidget(_eyebrow("Input"))
        self._info.addWidget(_row("source", _short(it.image)))
        if it.attempts:
            self._info.addWidget(_row("attempts", str(it.attempts)))
        self._add_view_slots(it)
        self._button("Move to top", lambda: self.move_top.emit(it.key))
        self._button("Remove", lambda: self.remove.emit(it.key))

    def _fill_running(self, it):
        self._info.addWidget(_eyebrow("Progress"))
        if it.done_max:
            pct = int(it.done_v / it.done_max * 100)
            self._info.addWidget(_row("step", f"{it.done_v}/{it.done_max}", True))
            self._info.addWidget(_row("complete", f"{pct}%"))
        else:
            self._info.addWidget(_row("stage", "submitting…", True))
        if it.elapsed():
            self._info.addWidget(_row("elapsed", it.elapsed()))
        self._info.addWidget(_row("attempt", str(it.attempts)))

    def _fill_done(self, it):
        self._info.addWidget(_eyebrow("Stages"))
        stages = _stage_times(it.name)
        if stages:
            for key, label in _STAGES:
                if key in stages:
                    self._info.addWidget(
                        _row(label, f"{stages[key]:.1f}s", key == "comfyui.generate"))
            if "peak" in stages:
                self._info.addWidget(_row("peak VRAM", f"{stages['peak']:.0f} MB"))
        elif it.elapsed():
            self._info.addWidget(_row("elapsed", it.elapsed(), True))

        outs = it.all_outputs()
        if outs:
            self._info.addWidget(_eyebrow("Outputs"))
            for p in outs:
                self._info.addWidget(_file_chip(p))

        self._button("Show in viewer", lambda: self.preview.emit(it.key), primary=True)
        self._button("Open folder", lambda: self.open_folder.emit(it.key))
        self._button("Copy path", lambda: self.copy_path.emit(it.key))

    def _fill_failed(self, it):
        self._info.addWidget(_eyebrow("Error"))
        msg = QLabel(it.error or "no detail recorded")
        msg.setWordWrap(True)
        msg.setStyleSheet(
            f"color:{theme.ERR};background:{theme.ERR_CONTAINER};"
            f"border-radius:{theme.R_XS}px;padding:6px 8px;"
            f"font-family:{theme.FONT_MONO};font-size:{theme.FS_SMALL}px;")
        self._info.addWidget(msg)
        self._info.addWidget(_eyebrow("Input"))
        self._info.addWidget(_row("source", _short(it.image)))
        self._info.addWidget(_row("attempts", str(it.attempts)))
        self._add_view_slots(it)
        self._button("Requeue", lambda: self.requeue.emit(it.key), primary=True)
        self._button("Copy path", lambda: self.copy_path.emit(it.key))

    # ── view assignment ─────────────────────────────────────────────────────

    def _add_view_slots(self, it):
        """The four views, fed by the item's own turnaround panels.

        Only offered while an item can still change — a finished item's views are
        history. Edits are emitted upward rather than written here: the inspector
        owns no state beyond the selected key.
        """
        self._info.addWidget(_eyebrow("Views — front · right · back · left"))
        hint = QLabel(
            f"{len(it.views)} of 4 assigned — these override the input image."
            if it.views else
            "Split the turnaround, then say which panel is which. Left empty, the "
            "input image is used as-is and the ComfyUI node's Input setting "
            "decides how to read it.")
        hint.setWordWrap(True)
        hint.setStyleSheet(
            f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;border:none;")
        self._info.addWidget(hint)

        # What the splitter actually saw. The same detection runs inside the
        # ComfyUI node, so this describes the panels that will be generated
        # from — and it is the only place a fallback to even quarters is
        # visible, which is the case no amount of reassigning can fix.
        if it.panel_note:
            fell_back = "even quarters" in it.panel_note
            found = QLabel(("⚠ " if fell_back else "✓ ") + it.panel_note)
            found.setWordWrap(True)
            found.setStyleSheet(
                f"color:{theme.WARN if fell_back else theme.INK_DIM};"
                f"background:{theme.WARN_CONTAINER if fell_back else theme.CTRL};"
                f"border-radius:{theme.R_XS}px;"
                f"padding:4px 7px;font-family:{theme.FONT_MONO};"
                f"font-size:{theme.FS_LABEL}px;")
            found.setToolTip(
                "How the sheet was read. Unequal panels mean detection worked; "
                "'even quarters' means no gaps were found and the sheet was cut "
                "into four equal strips — check the previews below."
                if not fell_back else
                "No column gaps were found, so the sheet was cut into four equal "
                "strips. If its panels are not equal width the panels below are "
                "wrong — reassigning them will not help; use Browse… to point "
                "each view at the right image.")
            self._info.addWidget(found)

        key = it.key
        slots = ViewSlots()
        slots.set_panels(list(it.panels))
        slots.set_views(it.views)
        slots.changed.connect(lambda views, k=key: self.views_set.emit(k, views))
        self._info.addWidget(slots)
        self._slots = slots

        row = QWidget()
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(6)
        split_btn = QPushButton("Split turnaround into panels"
                                if not it.panels else
                                f"Re-split ({len(it.panels)} panels)")
        split_btn.clicked.connect(lambda: self.split_asked.emit(key))
        rl.addWidget(split_btn)
        # One sheet layout is normally the whole batch's layout, so the mapping is
        # worth copying: 50 items should not need 50 rounds of the same clicks.
        apply_btn = QPushButton("Apply this order to all pending")
        apply_btn.setEnabled(bool(it.panels) and bool(it.views))
        apply_btn.clicked.connect(
            lambda: self.order_all.emit(key, slots.order()))
        rl.addWidget(apply_btn)
        self._info.addWidget(row)

    # ── helpers ─────────────────────────────────────────────────────────────

    def _button(self, text: str, slot, primary: bool = False):
        b = QPushButton(text)
        if primary:
            b.setProperty("variant", "primary")
        b.clicked.connect(slot)
        self._acts.addWidget(b)

    @staticmethod
    def _clear(layout):
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()


def _stage_times(asset: str) -> dict:
    """Per-stage seconds for one asset, newest run wins.

    Read from the metrics log rather than tracked in the queue: the worker
    already writes prepare/generate/outputs with the asset name attached, and
    duplicating that bookkeeping in two places is how the two drift apart.
    Best-effort — instrumentation must never break the panel.
    """
    try:
        from services import metrics
        out: dict = {}
        for rec in metrics.load():
            if rec.get("asset") != asset:
                continue
            stage = rec.get("stage")
            if stage in {k for k, _ in _STAGES}:
                out[stage] = float(rec.get("seconds", 0.0))
            peak = rec.get("vram_peak_used_mb")
            if peak:
                out["peak"] = float(peak)
        return out
    except Exception:
        return {}
