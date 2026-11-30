"""File node — browse for any file and emit its path on the output port.

Preview asks the window to show the mesh in the results window (ui/glb_gallery.py)
rather than rendering it here: that window owns the app's only QWebEngineView, and
a second one is a second Chromium render process. It is offered only for what
<model-viewer> can actually draw — the node also feeds FBX and OBJ into a retopo
chain, and a button that produced a blank view for those is worse than none.
"""
from __future__ import annotations
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QFileDialog,
)
from PySide6.QtCore import Signal

from ui.node import Node
from ui.nodes.viewer_node import VIEWABLE_EXTS


class FileWidget(QWidget):
    path_changed  = Signal(str)
    preview_asked = Signal(str)   # path — main_window opens the results window

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        self._path = ""

        row = QHBoxLayout()
        self._label = QLabel("No file selected")
        self._label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self._label.setWordWrap(True)
        row.addWidget(self._label, 1)

        self._preview = QPushButton("Preview")
        self._preview.setEnabled(False)
        self._preview.setToolTip("Pick a .glb or .gltf to preview it")
        self._preview.clicked.connect(
            lambda: self.preview_asked.emit(self._path) if self._path else None)
        row.addWidget(self._preview)

        btn = QPushButton("Browse…")
        btn.clicked.connect(self._pick)
        row.addWidget(btn)
        layout.addLayout(row)

    def _pick(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select file", self._path or "",
            "3D / Mesh files (*.glb *.gltf *.obj *.fbx *.usdz *.ply *.stl);;"
            "All files (*)",
        )
        if path:
            self.set_path(path)

    def set_path(self, path: str):
        """Take a path from anywhere — the dialog, or the results window.

        Public because the gallery hands meshes back this way (see
        MainWindow._use_mesh_as_input): it emits path_changed exactly as a manual
        Browse… does, so whatever the port feeds is fed the same either way.
        """
        if not path:
            return
        self._path = path
        p = Path(path)
        self._label.setText(p.name)
        self._label.setToolTip(path)
        self._label.setStyleSheet("color:#e6e7ea;font-size:10px;")
        viewable = p.suffix.lower() in VIEWABLE_EXTS
        self._preview.setEnabled(viewable)
        self._preview.setToolTip(
            "Show this mesh in the results window" if viewable else
            f"{p.suffix or 'This format'} cannot be previewed — "
            "the viewer renders glTF/GLB only")
        self.path_changed.emit(path)


class FileNode(Node):
    W = 300

    def __init__(self):
        super().__init__("File", "#2d2d1a")
        self._widget = FileWidget()
        self.set_content(self._widget)
        self.port_path = self.add_output("path")
        self._widget.path_changed.connect(self.port_path.set_value)
