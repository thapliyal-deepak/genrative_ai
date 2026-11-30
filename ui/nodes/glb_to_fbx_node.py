"""GLB → FBX converter node.

ComfyUI / Trellis emits GLB, but the USD Packager reads FBX. This node bridges
them by importing the GLB into Blender (headless) and exporting an FBX.

The conversion itself lives in services/stages/glb_to_fbx.py — a plain function,
so a batch runner or a farm task can do this without a canvas. What is left here
is the node: the blender.exe picker (auto-detected, persisted to .env as
BLENDER_EXE), the progress/status widgets, and a QThread that keeps the function
off the GUI thread.
"""
from __future__ import annotations
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QProgressBar, QFileDialog,
)
from PySide6.QtCore import Qt, QThread, Signal

from ui.node import Node
from ui.log_panel import mirror as _mirror
from services.stages import glb_to_fbx as stage


# ── worker ───────────────────────────────────────────────────────────────────

class Glb2FbxWorker(QThread):
    """Runs the stage function on a thread and re-emits its output as signals.

    Deliberately thin: everything that decides *what* the conversion does lives
    in services.stages.glb_to_fbx, so this class stays a Qt adapter and the
    conversion can be exercised without one.
    """

    log  = Signal(str)
    done = Signal(str)   # path to output FBX
    fail = Signal(str)

    def __init__(self, blender: str, glb_in: str):
        super().__init__()
        self._blender = blender
        self._glb_in  = glb_in

    def run(self):
        try:
            fbx = stage.run(self._glb_in, blender=self._blender,
                            log=self.log.emit)
        except Exception as e:
            self.fail.emit(str(e))
            return
        self.done.emit(fbx)


# ── widget ───────────────────────────────────────────────────────────────────

class Glb2FbxWidget(QWidget):
    converted = Signal(str)

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # ── blender path ──────────────────────────────────────────────────────
        bl_row = QHBoxLayout()
        self.bl_label = QLabel("blender not set")
        self.bl_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.bl_label.setWordWrap(True)
        bl_row.addWidget(self.bl_label, 1)
        self.bl_btn = QPushButton("🟠 blender")
        self.bl_btn.setFixedWidth(84)
        bl_row.addWidget(self.bl_btn)
        layout.addLayout(bl_row)

        # ── convert button ────────────────────────────────────────────────────
        self.btn = QPushButton("🔄 Convert GLB → FBX")
        self.btn.setObjectName("generateBtn")
        self.btn.setMinimumHeight(32)
        layout.addWidget(self.btn)

        # ── progress / status / log ───────────────────────────────────────────
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setVisible(False)
        layout.addWidget(self.bar)

        self.status = QLabel("")
        self.status.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)


        # No Save FBX button: wire fbx_out to a Write node, which copies it
        # (trimesh cannot write FBX, so a copy is the only honest option).

        # ── state ─────────────────────────────────────────────────────────────
        self._blender_path = stage.resolve_blender()
        self._glb_in       = ""
        self._fbx_out      = ""
        self._workers: list[Glb2FbxWorker] = []

        if self._blender_path:
            self.bl_label.setText(Path(self._blender_path).name)
            self.bl_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

        # ── connections ───────────────────────────────────────────────────────
        self.bl_btn.clicked.connect(self._pick_blender)
        self.btn.clicked.connect(self._run)

    # ── helpers ────────────────────────────────────────────────────────────────

    def _pick_blender(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Blender executable", "",
            "Executables (*.exe blender Blender);;All files (*)")
        if path:
            self._blender_path = path
            self.bl_label.setText(Path(path).name)
            self.bl_label.setStyleSheet("color:#e6e7ea;font-size:10px;")
            from config import save_env_key
            save_env_key("BLENDER_EXE", path)

    def set_mesh_in(self, path: str):
        if not path:
            return
        from PySide6.QtCore import QUrl
        u = QUrl(path)
        self._glb_in = u.toLocalFile() if u.isLocalFile() else path

    def append_log(self, msg: str):
        # Mirror into the shared activity log under the canvas so progress is
        # visible without hunting for this node on the graph.
        _mirror(self, msg)

    def _run(self):
        if not self._blender_path:
            self.status.setText("Select blender.exe first.")
            return
        if not self._glb_in:
            self.status.setText("No input mesh connected.")
            return

        worker = Glb2FbxWorker(blender=self._blender_path, glb_in=self._glb_in)
        self._workers.append(worker)
        _Q = Qt.ConnectionType.QueuedConnection
        worker.log.connect(self.append_log, _Q)
        worker.done.connect(self._on_done, _Q)
        worker.fail.connect(self._on_fail, _Q)
        worker.finished.connect(
            lambda w=worker: self._workers.remove(w) if w in self._workers else None,
            _Q)

        self.btn.setEnabled(False)
        self.bar.setVisible(True)
        self.status.setText("Converting…")
        worker.start()

    def _on_done(self, path: str):
        self._fbx_out = path
        self.btn.setEnabled(True)
        self.bar.setVisible(False)
        self.status.setText(f"Done: {Path(path).name}")
        self.converted.emit(path)

    def _on_fail(self, err: str):
        self.btn.setEnabled(True)
        self.bar.setVisible(False)
        self.status.setText(f"Error: {err[:80]}")


# ── node ───────────────────────────────────────────────────────────────────────

class Glb2FbxNode(Node):
    W = 300

    def __init__(self):
        super().__init__("GLB → FBX", "#4a2f1a")

        self._widget = Glb2FbxWidget()
        self.set_content(self._widget)

        self.port_mesh_in  = self.add_input("glb_in")
        self.port_mesh_out = self.add_output("fbx_out")

        self.port_mesh_in.on_value_changed = self._widget.set_mesh_in
        self._widget.converted.connect(self.port_mesh_out.set_value)
