"""Shared activity log shown under the canvas.

Every node keeps its own log box, but those are only readable when you are looking
at that node — useless when the graph is zoomed out or a batch is running through
one node repeatedly. This is one place that answers "what is happening right now,
and in which node".

Nodes publish by calling mirror(self, text) from their append_log(); the source
tag is derived from the widget class, so the call is identical everywhere and no
node needs to know the panel exists.
"""
from __future__ import annotations

from collections import deque
from pathlib import Path

from app_version import APP_NAME, VERSION_LABEL

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QPlainTextEdit, QFileDialog,
)
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFont

# Keep the document bounded: a chatty run can emit thousands of lines and an
# unbounded QPlainTextEdit would grow until it hurts repaint time.
MAX_LINES = 4000

# Painting cadence for incoming lines, and the ceiling on one batch.
FLUSH_MS = 120
MAX_PER_FLUSH = 400

ALL = "All nodes"


class _LogBus(QObject):
    line = Signal(str, str)          # source, text


_bus: _LogBus | None = None


def bus() -> _LogBus:
    """The process-wide bus, created lazily so importing this module is free and
    safe before a QApplication exists (tests import node modules directly)."""
    global _bus
    if _bus is None:
        _bus = _LogBus()
    return _bus


def log(source: str, text: str) -> None:
    try:
        bus().line.emit(source, text)
    except Exception:
        pass                          # logging must never break the pipeline


def mirror(widget, text: str) -> None:
    """Publish a node's log line, tagged with the node type it came from."""
    name = type(widget).__name__
    for suffix in ("Widget", "Panel"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    log(name or "node", text)


class LogPanel(QWidget):
    """Bottom strip under the canvas: filterable, bounded, auto-scrolling."""

    def __init__(self):
        super().__init__()
        self._lines: deque[tuple[str, str]] = deque(maxlen=MAX_LINES)
        self._pending: list[tuple[str, str]] = []
        self._sources: list[str] = []
        self.setStyleSheet("background:#0e111b;border-top:1px solid #3a3c42;")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 4, 8, 6)
        outer.setSpacing(4)

        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel("ACTIVITY")
        title.setStyleSheet(
            "color:#6b6d75;font-size:9px;font-weight:bold;letter-spacing:2px;")
        head.addWidget(title)

        self._filter = QComboBox()
        self._filter.addItem(ALL)
        self._filter.setFixedWidth(150)
        self._filter.setStyleSheet(
            "QComboBox{background:#232428;color:#e6e7ea;font-size:10px;"
            "border:1px solid #3a3c42;border-radius:3px;padding:1px 6px;}"
            "QComboBox::drop-down{border:none;}"
            "QComboBox QAbstractItemView{background:#232428;color:#e6e7ea;"
            "border:1px solid #3a3c42;selection-background-color:#3a3c42;}")
        self._filter.currentIndexChanged.connect(self._rerender)
        head.addWidget(self._filter)

        self._count = QLabel("0 lines")
        self._count.setStyleSheet("color:#3a3c42;font-size:9px;")
        head.addWidget(self._count)
        head.addStretch()

        save = QPushButton("Save log")
        save.setStyleSheet(
            "background:#232428;color:#e6e7ea;padding:2px 8px;border-radius:3px;"
            "font-size:10px;")
        save.setToolTip("Write the lines currently shown to a text file")
        save.clicked.connect(self.save)
        head.addWidget(save)

        clear = QPushButton("Clear")
        clear.setStyleSheet(
            "background:#232428;color:#e6e7ea;padding:2px 8px;border-radius:3px;"
            "font-size:10px;")
        clear.clicked.connect(self.clear)
        head.addWidget(clear)
        outer.addLayout(head)

        self._view = QPlainTextEdit()
        self._view.setReadOnly(True)
        self._view.setMaximumBlockCount(MAX_LINES)
        self._view.setFont(QFont("Consolas", 8))
        self._view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._view.setStyleSheet(
            "QPlainTextEdit{background:#0b0e17;color:#9aa4c0;"
            "border:1px solid #3a3c42;border-radius:3px;}")
        outer.addWidget(self._view, 1)

        # Owned by the panel and single-shot: armed when lines arrive, silent when
        # nothing is happening.
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(FLUSH_MS)
        self._flush_timer.timeout.connect(self._flush)

        bus().line.connect(self._on_line)

    # ── intake ───────────────────────────────────────────────────────────────

    def _on_line(self, source: str, text: str):
        """Record immediately, paint on a timer.

        A subprocess can emit hundreds of lines a second — a ComfyUI started
        without TQDM_DISABLE sends ~1000 progress lines for one asset. Painting
        each one separately means a widget append and two scrollbar queries per
        line on the GUI thread, which is how a chatty job turns into an
        unresponsive window. Intake stays O(1); the view catches up in batches.
        """
        for raw in str(text).splitlines() or [""]:
            raw = raw.rstrip()
            if not raw:
                continue
            self._lines.append((source, raw))
            if source not in self._sources:
                self._sources.append(source)
                self._filter.addItem(source)
            self._pending.append((source, raw))
        if self._pending and not self._flush_timer.isActive():
            self._flush_timer.start()

    def _passes(self, source: str) -> bool:
        chosen = self._filter.currentText()
        return chosen == ALL or chosen == source

    def _flush(self):
        rows = [r for r in self._pending if self._passes(r[0])]
        self._pending.clear()
        if rows:
            # A burst larger than this can't be read anyway; keep the newest and
            # say how many were skipped rather than pretending it was quiet.
            dropped = 0
            if len(rows) > MAX_PER_FLUSH:
                dropped = len(rows) - MAX_PER_FLUSH
                rows = rows[-MAX_PER_FLUSH:]
            sb = self._view.verticalScrollBar()
            # Checked once per batch, not once per line. Only follow the tail if
            # the user had not scrolled up to read something.
            at_bottom = sb.value() >= sb.maximum() - 4
            if dropped:
                self._view.appendPlainText(f"… {dropped} lines coalesced (burst)")
            self._view.appendPlainText(
                "\n".join(f"[{s}] {t}" for s, t in rows))
            if at_bottom:
                sb.setValue(sb.maximum())
        self._count.setText(f"{len(self._lines)} lines")

    # ── controls ─────────────────────────────────────────────────────────────

    def _rerender(self):
        self._view.clear()
        for source, raw in self._lines:
            if self._passes(source):
                self._view.appendPlainText(f"[{source}] {raw}")
        sb = self._view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def save(self):
        """Write the currently shown lines to a file.

        Saves the filtered view rather than everything, so what lands in the file
        is what was on screen — picking a node and saving is how you hand someone
        just that node's output. The header records which filter was applied so a
        short file is never mistaken for a short run.
        """
        chosen = self._filter.currentText()
        rows = [(s, t) for s, t in self._lines if self._passes(s)]
        if not rows:
            self.note("Nothing to save — the log is empty.")
            return

        default = "activity.txt" if chosen == ALL else f"activity-{chosen}.txt"
        path, _ = QFileDialog.getSaveFileName(
            self, "Save activity log", default, "Text files (*.txt);;All files (*)")
        if not path:
            return

        scope = "all nodes" if chosen == ALL else f"filtered to {chosen}"
        header = (f"# {APP_NAME} {VERSION_LABEL} — activity log ({scope})\n"
                  f"# {len(rows)} of {len(self._lines)} lines held in the panel\n\n")
        try:
            Path(path).write_text(
                header + "".join(f"[{s}] {t}\n" for s, t in rows),
                encoding="utf-8", errors="replace")
        except OSError as e:
            self.note(f"Could not save: {e}")
            return
        self.note(f"Saved {len(rows)} lines to {Path(path).name}")

    def note(self, msg: str):
        """Transient feedback in the header, next to the line count."""
        self._count.setText(msg)
        # Restore the count shortly so the header does not keep a stale message.
        QTimer.singleShot(4000, self._restore_count)

    def _restore_count(self):
        self._count.setText(f"{len(self._lines)} lines")

    def clear(self):
        self._lines.clear()
        self._view.clear()
        self._count.setText("0 lines")
