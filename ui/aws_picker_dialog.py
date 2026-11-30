"""Pick many AWS assets at once and send them to the batch queue.

The Asset Picker node is built for choosing *one* asset to feed a graph. A batch
wants the opposite: a project's worth of assets in one go. Rather than bend the
node into two shapes, this is a modal list with the same data source
(api.aws_api) and multi-selection, opened from the queue's toolbar.

Sign-in is handled here, on the GUI thread, where a LoginDialog can still be
shown — a batch that discovered a dead session mid-run could only fail items.
"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QListWidget, QListWidgetItem, QAbstractItemView, QLineEdit, QCheckBox,
)
from PySide6.QtCore import Qt, QThread, Signal

import api.aws_api as aws_api
from ui import auth_gate


class _Worker(QThread):
    """Runs one aws_api call off the GUI thread."""

    done = Signal(object)
    error = Signal(str)

    def __init__(self, fn, *args):
        super().__init__()
        self._fn, self._args = fn, args

    def run(self):
        try:
            self.done.emit(self._fn(*self._args))
        except Exception as e:                      # noqa: BLE001 — reported in UI
            self.error.emit(str(e))


class AwsPickerDialog(QDialog):
    """Modal multi-select over AWS assets. selected() returns asset dicts."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add AWS assets to the batch")
        self.setModal(True)
        self.resize(560, 520)

        self._assets: list[dict] = []
        self._workers: list[_Worker] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        row = QHBoxLayout()
        row.addWidget(QLabel("Project:"))
        self._proj = QComboBox()
        self._proj.setMinimumWidth(220)
        row.addWidget(self._proj, 1)
        row.addWidget(QLabel("Type:"))
        self._type = QComboBox()
        for t in aws_api.list_asset_types():
            self._type.addItem(t["name"], t["id"])
        row.addWidget(self._type)
        lay.addLayout(row)

        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter by name or code…")
        self._filter.textChanged.connect(self._apply_filter)
        lay.addWidget(self._filter)

        self._list = QListWidget()
        # Extended selection so ctrl/shift-click work the way a file dialog does.
        self._list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._list.itemSelectionChanged.connect(self._refresh_buttons)
        lay.addWidget(self._list, 1)

        self._status = QLabel("")
        self._status.setProperty("role", "caption")
        self._status.setWordWrap(True)
        lay.addWidget(self._status)

        # An asset with several turnarounds is ambiguous: usually you want the
        # approved one, sometimes you want to generate from each take. Asked
        # rather than guessed.
        self._each = QCheckBox("Queue every turnaround separately (not just the "
                               "locked one)")
        self._each.setToolTip(
            "Off: one item per asset, using the locked turnaround (or the first).\n"
            "On: one item per turnaround, named <asset>, <asset>_2, …\n"
            "Turnarounds whose filenames name a view (front/back/left/right) are "
            "always grouped into a single item instead.")
        lay.addWidget(self._each)

        btns = QHBoxLayout()
        self._all_btn = QPushButton("Select all")
        self._all_btn.clicked.connect(self._list.selectAll)
        btns.addWidget(self._all_btn)
        btns.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        btns.addWidget(cancel)
        self._add_btn = QPushButton("Add to queue")
        self._add_btn.setProperty("variant", "primary")
        self._add_btn.setDefault(True)
        self._add_btn.clicked.connect(self.accept)
        btns.addWidget(self._add_btn)
        lay.addLayout(btns)

        self._proj.currentIndexChanged.connect(self._load_assets)
        self._type.currentIndexChanged.connect(self._load_assets)
        self._refresh_buttons()

        if self._ensure_session():
            self._load_projects()

    # ── auth ─────────────────────────────────────────────────────────────────

    def _ensure_session(self) -> bool:
        """One shared sign-in check — see ui/auth_gate.py."""
        ok, why = auth_gate.ensure_session(self)
        if not ok:
            self._status.setText(why)
        return ok

    # ── loading ──────────────────────────────────────────────────────────────

    def _spawn(self, fn, *args, on_done):
        w = _Worker(fn, *args)
        w.done.connect(on_done)
        w.error.connect(lambda e: self._status.setText(f"AWS error: {e}"))
        w.finished.connect(lambda: self._workers.remove(w) if w in self._workers else None)
        self._workers.append(w)          # a collected QThread takes the process down
        w.start()

    def _load_projects(self):
        self._status.setText("Loading projects…")
        self._spawn(aws_api.list_projects, on_done=self._projects_loaded)

    def _projects_loaded(self, projects):
        self._proj.blockSignals(True)
        self._proj.clear()
        for p in projects or []:
            self._proj.addItem(p.get("name") or p.get("id", "?"), p.get("id"))
        self._proj.blockSignals(False)
        if not projects:
            self._status.setText("No projects returned by the AWS API.")
            return
        self._load_assets()

    def _load_assets(self):
        pid = self._proj.currentData()
        if not pid:
            return
        self._list.clear()
        self._status.setText("Loading assets…")
        self._spawn(aws_api.list_assets, pid, self._type.currentData(),
                    on_done=self._assets_loaded)

    def _assets_loaded(self, assets):
        self._assets = list(assets or [])
        self._populate()
        usable = sum(1 for a in self._assets if turnarounds_of(a))
        extra = sum(1 for a in self._assets if len(turnarounds_of(a)) > 1)
        bits = [f"{len(self._assets)} assets", f"{usable} with a turnaround"]
        if usable != len(self._assets):
            bits.append(f"{len(self._assets) - usable} not queueable")
        if extra:
            bits.append(f"{extra} with more than one")
        self._status.setText(" · ".join(bits))

    def _populate(self):
        needle = self._filter.text().strip().lower()
        self._list.clear()
        for a in self._assets:
            name = a.get("name") or a.get("code") or a.get("id", "?")
            code = a.get("code") or ""
            label = f"{name}    {code}".strip()
            if needle and needle not in label.lower():
                continue
            turns = turnarounds_of(a)
            if not turns:
                suffix = "    (no turnaround)"
            elif len(turns) > 1:
                suffix = f"    {len(turns)} turnarounds"
            else:
                suffix = ""
            li = QListWidgetItem(label + suffix)
            li.setData(Qt.ItemDataRole.UserRole, a)
            if not turns:
                # Shown for context but not selectable: an asset with no
                # turnaround has nothing a generator can use.
                li.setFlags(li.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self._list.addItem(li)
        self._refresh_buttons()

    def _apply_filter(self, _text: str):
        self._populate()

    def _refresh_buttons(self):
        n = len(self._list.selectedItems())
        self._add_btn.setEnabled(n > 0)
        self._add_btn.setText(f"Add {n} to queue" if n else "Add to queue")

    # ── result ───────────────────────────────────────────────────────────────

    def selected(self) -> list[dict]:
        return [li.data(Qt.ItemDataRole.UserRole) for li in self._list.selectedItems()]

    def each_turnaround(self) -> bool:
        """True when every turnaround should become its own queue item."""
        return self._each.isChecked()


def turnarounds_of(asset: dict) -> list[dict]:
    """Every turnaround on the asset, as [{"url", "name"}], locked one first.

    An asset can carry several. The locked one is the approved take, so it leads;
    the rest follow in API order. Deduplicated by URL because the locked entry
    normally also appears in the list.
    """
    out: list[dict] = []
    seen: set[str] = set()

    def _add(url: str, name: str = ""):
        url = (url or "").strip()
        if url and url not in seen:
            seen.add(url)
            out.append({"url": url, "name": name or _name_from(url)})

    _add(asset.get("lockedTurnaroundUrl") or asset.get("turnaround_path") or "")
    for t in (asset.get("turnarounds") or []):
        if isinstance(t, dict):
            _add(t.get("url", ""), t.get("file_name") or t.get("name") or "")
        elif isinstance(t, str):
            _add(t)
    return out


def _name_from(url: str) -> str:
    """Filename part of a URL, minus any query string."""
    return url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]


def _image_of(asset: dict) -> str:
    """The image a batch generates from — a turnaround, never the concept art.

    thumbnail_path is deliberately *not* a fallback: api.aws_api fills it from
    conceptArts, and a concept painting is not four views of the asset. Feeding
    one to the generator produces a mesh of the wrong thing, which is worse than
    refusing to queue it.
    """
    turns = turnarounds_of(asset)
    return turns[0]["url"] if turns else ""
