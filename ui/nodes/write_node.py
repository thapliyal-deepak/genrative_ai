"""Write node — where output goes, and what it looks like before it gets there.

Writing was spread across the graph: every mesh-producing node carried its own
⬇ Save bar, so "where do my files go" had as many answers as the chain had
stages, and a batch had a *separate* global destination button above the queue
that none of those bars knew about. One node owns the answer now, the way a Write
node does in a compositor: point it at a folder, pick a format, and that is the
destination — for the button here and for a batch run.

Its properties card is also where the 3D view is docked (see ui/viewer_dock),
which is the other half of the idea: the node that decides what gets written is
the node that should show you what is about to be written. There is still only one
view in the app; this borrows it.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QLineEdit, QFileDialog,
)
from PySide6.QtCore import Qt, Signal

from ui.node import Node

# Conversions trimesh can actually perform on a mesh. Anything else is offered
# only as a copy of a file that already is that format — advertising USDZ as a
# conversion is how you get "usdz exporter not available!" at the end of a batch.
FORMATS = ["GLB", "OBJ", "PLY", "STL"]

# Mesh containers trimesh can *read*, so a conversion is meaningful. A .bvh or a
# .fbx arriving here gets one option: itself, copied.
MESH_INPUTS = {".glb", ".gltf", ".obj", ".ply", ".stl", ".off", ".dae"}

_FIELD = ("background:#232428;color:#e6e7ea;font-size:10px;"
          "border:1px solid #3a3c42;border-radius:3px;padding:2px 6px;")


def _row(label: str, w: QWidget) -> QHBoxLayout:
    h = QHBoxLayout()
    h.setSpacing(4)
    lbl = QLabel(label)
    lbl.setStyleSheet("color:#6b6d75;font-size:10px;")
    lbl.setFixedWidth(74)
    h.addWidget(lbl)
    h.addWidget(w, 1)
    return h


class WriteWidget(QWidget):
    written = Signal(str)          # the file that was written
    dir_changed = Signal(str)      # the destination, when it changes

    def __init__(self):
        super().__init__()
        self._source = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # ── the preview host ─────────────────────────────────────────────────
        # Empty until the properties panel docks the view into it. On the canvas
        # the node stays small — a 3D view inside a graph node is unreadable at
        # any zoom, and there is only one view to give.
        self.preview_host = QWidget()
        self.preview_host.setMinimumHeight(0)
        ph = QVBoxLayout(self.preview_host)
        ph.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.preview_host)

        # ── destination ──────────────────────────────────────────────────────
        dir_row = QHBoxLayout()
        dir_row.setSpacing(4)
        self.dir_label = QLabel("No output folder")
        self.dir_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.dir_label.setWordWrap(True)
        dir_row.addWidget(self.dir_label, 1)
        self.dir_btn = QPushButton("📂 Folder")
        self.dir_btn.setFixedWidth(80)
        self.dir_btn.clicked.connect(self._pick_dir)
        dir_row.addWidget(self.dir_btn)
        layout.addLayout(dir_row)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("(source file name)")
        self.name_edit.setStyleSheet(f"QLineEdit{{{_FIELD}}}")
        layout.addLayout(_row("Name:", self.name_edit))

        self.fmt_combo = QComboBox()
        self.fmt_combo.addItems(FORMATS)
        self.fmt_combo.setStyleSheet(
            f"QComboBox{{{_FIELD}}}QComboBox::drop-down{{border:none;}}"
            "QComboBox QAbstractItemView{background:#232428;color:#e6e7ea;"
            "border:1px solid #3a3c42;selection-background-color:#3a3c42;}")
        layout.addLayout(_row("Format:", self.fmt_combo))

        self.btn = QPushButton("💾 Write")
        self.btn.setMinimumHeight(28)
        self.btn.setEnabled(False)
        self.btn.clicked.connect(self.write_now)
        layout.addWidget(self.btn)

        self.status = QLabel("Connect a mesh to write it.")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color:#6b6d75;font-size:10px;")
        layout.addWidget(self.status)

        # Seeded from the destination the app already remembers, so a graph built
        # after a batch is already pointed at the same place.
        self._dir = ""
        import os
        self.set_dir((os.environ.get("BATCH_OUT_DIR") or "").strip()
                     or (os.environ.get("LAST_OUT_DIR") or "").strip())

    # ── destination ───────────────────────────────────────────────────────────

    def _pick_dir(self):
        chosen = QFileDialog.getExistingDirectory(
            self, "Where should output go?", self._dir or str(Path.home()))
        if not chosen:
            return
        self.set_dir(chosen)
        # Persisted under the key the batch queue already reads, because this node
        # *is* the destination now — the button above the queue is gone.
        from config import save_env_key
        save_env_key("BATCH_OUT_DIR", chosen)

    def set_dir(self, path: str):
        if not path:
            return
        self._dir = path
        self.dir_label.setText(path)
        self.dir_label.setToolTip(path)
        self.dir_label.setStyleSheet("color:#e6e7ea;font-size:10px;")
        self.dir_changed.emit(path)

    def out_dir(self) -> str:
        return self._dir

    # ── input ─────────────────────────────────────────────────────────────────

    def set_mesh_in(self, path: str):
        """Something arrived: offer the formats that make sense for it.

        Anything is writable, not only meshes: an FBX from the converter and a BVH
        from the rig/motion nodes reach this node too, and for those the only
        honest option is a copy. Their nodes used to carry their own Save button —
        this is what replaced it, so refusing them here would lose the file.
        """
        if not path:
            return
        self._source = path
        clean = path.split("?")[0]
        name = clean.replace("\\", "/").rsplit("/", 1)[-1]
        ext = Path(clean).suffix.lower()

        self.fmt_combo.blockSignals(True)
        self.fmt_combo.clear()
        if ext and ext not in MESH_INPUTS:
            # Not something trimesh can load as geometry: copy, or nothing.
            self.fmt_combo.addItem(ext.lstrip(".").upper())
            self.fmt_combo.setEnabled(False)
        else:
            self.fmt_combo.addItems(FORMATS)
            self.fmt_combo.setEnabled(True)
            if ext:
                own = ext.lstrip(".").upper()
                if own not in FORMATS:
                    self.fmt_combo.insertItem(0, own)
                self.fmt_combo.setCurrentText(own)
        self.fmt_combo.blockSignals(False)

        self.status.setText(f"Ready: {name}")
        self.status.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.btn.setEnabled(True)
        self._preview(path)

    def _preview(self, path: str):
        """Load it into whichever view this node currently holds.

        Silent when the view is elsewhere — the properties card lends it on open,
        and until then there is nothing here to draw on.
        """
        from ui.nodes.viewer_node import VIEWABLE_EXTS
        ext = Path(path.split("?")[0]).suffix.lower()
        if ext and ext not in VIEWABLE_EXTS:
            return
        dock = getattr(self, "_dock", None)
        if dock is None or dock.host() is not self.preview_host:
            return
        from PySide6.QtCore import QUrl
        url = path if path.startswith("http") else QUrl.fromLocalFile(path).toString()
        dock.viewer().load_model(url)

    def attach_dock(self, dock):
        """Called by the properties panel when it lends the view to this node."""
        self._dock = dock
        if self._source:
            self._preview(self._source)

    # ── writing ───────────────────────────────────────────────────────────────

    def write_now(self):
        if not self._source:
            self.status.setText("Nothing connected to write.")
            return
        if not self._dir:
            self.status.setText("Pick an output folder first.")
            return
        fmt = self.fmt_combo.currentText().lower()
        stem = self.name_edit.text().strip() or Path(
            self._source.split("?")[0]).stem
        dest = Path(self._dir) / f"{stem}.{fmt}"
        try:
            from services.stages import fetch
            local, fetched = fetch.ensure_local(
                self._source,
                ext=Path(self._source.split("?")[0]).suffix.lstrip(".") or "glb")
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if Path(local).suffix.lstrip(".").lower() == fmt:
                    shutil.copy2(local, dest)
                else:
                    import trimesh
                    trimesh.load(local, force="mesh").export(str(dest))
            finally:
                if fetched:
                    try:
                        Path(local).unlink(missing_ok=True)
                    except OSError:
                        pass
        except Exception as exc:
            self.status.setText(f"Write failed: {exc}")
            self.status.setStyleSheet("color:#e0675f;font-size:10px;")
            return
        self.status.setText(f"✓ {dest}")
        self.status.setStyleSheet("color:#6fbf73;font-size:10px;")
        self.written.emit(str(dest))


class WriteNode(Node):
    W = 300

    def __init__(self):
        super().__init__("Write", "#2a3a1a")
        self._widget = WriteWidget()
        self.set_content(self._widget)

        self.port_mesh_in = self.add_input("mesh_in")
        # A second input that takes anything — FBX, USD, BVH — because this node
        # is where files get written and those have no other way out now. Kept
        # separate from mesh_in so auto-wiring still prefers the mesh.
        self.port_file_in = self.add_input("file_in")
        # The written file, so a publish stage can follow it.
        self.port_written = self.add_output("path")

        self.port_mesh_in.on_value_changed = self._widget.set_mesh_in
        self.port_file_in.on_value_changed = self._widget.set_mesh_in
        self._widget.written.connect(self.port_written.set_value)
