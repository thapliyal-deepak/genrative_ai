"""Assign a turnaround's panels to the four views for one batch item.

The panels come from the split (services/stages/turnaround.py), the same
detection the Turnaround Split node uses — so this is not a file browser, it is
the *rearranging* step: the splitter finds four panels left to right and assumes
front, back, left, right, which is right for some sheets and wrong for others.
Here each view names the panel it should take, so a sheet ordered
front · left · back · right is one dropdown away from correct.

Empty slots are not a failure: an item with none uses its single input image and
the ComfyUI node's Input selector decides how to read it. Filling any slot sends
explicit views, and the generator falls back to the front image for the rest.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QImageReader, QPixmap
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QFrame, QGridLayout, QLabel, QVBoxLayout, QWidget,
)

from ui import theme

# Display order, and the keys the pipeline uses. Front leads because it is the
# fallback for every other view.
VIEWS: tuple[tuple[str, str], ...] = (
    ("front", "Front"), ("right", "Right"), ("back", "Back"), ("left", "Left"),
)

# What the splitter assumes when it cuts a sheet, in panel order. Applied as the
# starting point so a correctly-ordered sheet needs no clicks at all.
DEFAULT_ORDER: tuple[str, ...] = ("front", "back", "left", "right")

_IMAGE_FILTER = ("Images (*.jpg *.jpeg *.png *.webp *.bmp *.tif *.tiff);;"
                 "All files (*)")
_SLOT_W, _THUMB_H = 108, 62
_NONE, _BROWSE = "— none —", "Browse…"


def _thumb(path: str, w: int, h: int) -> QPixmap | None:
    """Decode a slot-sized thumbnail, or None for a URL / unreadable file."""
    if not path or "://" in path:
        return None
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and not size.isEmpty():
        reader.setScaledSize(size.scaled(w * 2, h * 2,
                                         Qt.AspectRatioMode.KeepAspectRatio))
    img = reader.read()
    return None if img.isNull() else QPixmap.fromImage(img)


class _Slot(QFrame):
    """One view: a preview of the chosen panel and a dropdown to change it."""

    picked = Signal(str, str)      # (view key, path) — "" means cleared

    def __init__(self, key: str, label: str, parent=None):
        super().__init__(parent)
        self._key = key
        self._path = ""
        self.setFixedWidth(_SLOT_W)
        self.setStyleSheet(
            f"QFrame{{background:{theme.CTRL};border:1px solid {theme.OUTLINE};"
            f"border-radius:{theme.R_SM}px;}}")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(5, 4, 5, 5)
        lay.setSpacing(3)

        cap = QLabel(label)
        cap.setStyleSheet(
            f"color:{theme.INK_DIM};font-size:{theme.FS_LABEL}px;"
            f"font-weight:600;border:none;")
        lay.addWidget(cap)

        self._preview = QLabel()
        self._preview.setFixedHeight(_THUMB_H)
        self._preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview.setStyleSheet(
            f"background:{theme.VOID};border:1px solid {theme.OUTLINE};"
            f"border-radius:{theme.R_XS}px;color:{theme.INK_MUTED};"
            f"font-size:{theme.FS_LABEL}px;")
        lay.addWidget(self._preview)

        self._combo = QComboBox()
        self._combo.setStyleSheet(f"font-size:{theme.FS_LABEL}px;")
        self._combo.activated.connect(self._on_activated)
        lay.addWidget(self._combo)

        self._panels: list[str] = []
        self.set_panels([])

    # ── state ───────────────────────────────────────────────────────────────

    def path(self) -> str:
        return self._path

    def set_panels(self, panels: list[str]):
        """Repopulate the dropdown, keeping the current choice if still valid."""
        self._panels = list(panels)
        self._combo.blockSignals(True)
        self._combo.clear()
        self._combo.addItem(_NONE, "")
        for i, p in enumerate(self._panels, start=1):
            self._combo.addItem(f"Panel {i}", p)
        self._combo.addItem(_BROWSE, _BROWSE)
        self._select(self._path)
        self._combo.blockSignals(False)
        self._render()

    def set_path(self, path: str):
        self._path = (path or "").strip()
        self._combo.blockSignals(True)
        self._select(self._path)
        self._combo.blockSignals(False)
        self._render()

    def _select(self, path: str):
        """Point the combo at path, adding an entry when it is not a panel."""
        if not path:
            self._combo.setCurrentIndex(0)
            return
        idx = self._combo.findData(path)
        if idx < 0:
            # A hand-picked file, or a URL from an AWS asset's named views.
            name = path.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
            self._combo.insertItem(self._combo.count() - 1, name, path)
            idx = self._combo.findData(path)
        self._combo.setCurrentIndex(idx)

    def _on_activated(self, _index: int):
        data = self._combo.currentData()
        if data == _BROWSE:
            start = str(Path(self._path).parent) if self._path and "://" not in self._path else ""
            path, _ = QFileDialog.getOpenFileName(
                self, f"Select the {self._key} view", start, _IMAGE_FILTER)
            self.set_path(path or self._path)
            if not path:
                return
        else:
            self.set_path(data or "")
        self.picked.emit(self._key, self._path)

    # ── paint ───────────────────────────────────────────────────────────────

    def _render(self):
        if not self._path:
            self._preview.setPixmap(QPixmap())
            self._preview.setText("unset")
            self._preview.setToolTip("")
            return
        pm = _thumb(self._path, _SLOT_W - 14, _THUMB_H - 4)
        if pm is not None:
            self._preview.setPixmap(pm.scaled(
                _SLOT_W - 14, _THUMB_H - 4, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation))
            self._preview.setText("")
        else:
            self._preview.setPixmap(QPixmap())
            self._preview.setText("🔗 linked" if "://" in self._path else "no preview")
        self._preview.setToolTip(self._path)


class ViewSlots(QWidget):
    """The 2×2 grid. changed carries the full {view: path} map on every edit."""

    changed = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(6)

        self._slots: dict[str, _Slot] = {}
        for i, (key, label) in enumerate(VIEWS):
            slot = _Slot(key, label, self)
            slot.picked.connect(self._on_picked)
            self._slots[key] = slot
            grid.addWidget(slot, i // 2, i % 2)

    def set_panels(self, panels: list[str], assign_default: bool = False):
        """Offer these panels in every slot.

        assign_default applies the splitter's own order (front, back, left,
        right) so a freshly split sheet arrives already mapped and the operator
        only fixes what is wrong.
        """
        for slot in self._slots.values():
            slot.set_panels(panels)
        if assign_default and panels:
            for view, panel in zip(DEFAULT_ORDER, panels):
                if view in self._slots:
                    self._slots[view].set_path(panel)
            self.changed.emit(self.views())

    def set_views(self, views: dict | None):
        for key, slot in self._slots.items():
            slot.set_path((views or {}).get(key, ""))

    def views(self) -> dict:
        """Only the filled slots — an empty map means "use the single input"."""
        return {k: s.path() for k, s in self._slots.items() if s.path()}

    def order(self) -> list[str]:
        """Which view took each panel, by panel index — the reusable part.

        Two items from the same sheet layout need the same *order*, not the same
        files, so this is what "apply to all" copies.
        """
        panels = next(iter(self._slots.values()))._panels
        out: list[str] = []
        for panel in panels:
            out.append(next((v for v, s in self._slots.items()
                             if s.path() == panel), ""))
        return out

    def _on_picked(self, _key: str, _path: str):
        self.changed.emit(self.views())
