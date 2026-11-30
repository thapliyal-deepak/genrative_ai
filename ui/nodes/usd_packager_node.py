"""USD Packager node — FBX → structured USD asset package.

The packaging itself lives in services/stages/usd_packager.py — a plain function
that shells out to the standalone `usd-packager` tool — so a batch runner or a
farm task can publish without a canvas. What is left here is the node: the tool
picker, the name/variant/version fields, and a QThread that keeps the function
off the GUI thread.
"""
from __future__ import annotations
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QLineEdit, QCheckBox, QProgressBar, QFileDialog,
)
from PySide6.QtCore import Qt, QThread, Signal

from ui.node import Node
from ui.log_panel import mirror as _mirror
from services.stages import usd_packager as stage


# ── worker ───────────────────────────────────────────────────────────────────

class UsdPackagerWorker(QThread):
    """Runs the stage function on a thread and re-emits its output as signals.

    Deliberately thin — see services.stages.usd_packager for the actual work.
    """

    log  = Signal(str)
    done = Signal(str, str)   # (master .usda path, output dir)
    fail = Signal(str)

    def __init__(self, tool: str, fbx_in: str, output_dir: str,
                 name: str, variant: str, version: str, flat: bool):
        super().__init__()
        self._tool    = tool
        self._fbx_in  = fbx_in
        self._out_dir = output_dir
        self._name    = name
        self._variant = variant
        self._version = version
        self._flat    = flat

    def run(self):
        try:
            pkg = stage.run(
                self._fbx_in, output_dir=self._out_dir, name=self._name,
                variant=self._variant, version=self._version, flat=self._flat,
                tool=self._tool, log=self.log.emit)
        except Exception as e:
            self.fail.emit(str(e))
            return
        self.done.emit(pkg.master, pkg.output_dir)


# ── widget ───────────────────────────────────────────────────────────────────

class UsdPackagerWidget(QWidget):
    packaged = Signal(str)   # master .usda path

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # ── usd-packager tool path ────────────────────────────────────────────
        tool_row = QHBoxLayout()
        self.tool_label = QLabel("usd-packager not set")
        self.tool_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.tool_label.setWordWrap(True)
        tool_row.addWidget(self.tool_label, 1)
        self.tool_btn = QPushButton("📦 tool")
        self.tool_btn.setFixedWidth(72)
        self.tool_btn.setToolTip("Select usd-packager.exe (or run.bat / cli.py)")
        tool_row.addWidget(self.tool_btn)
        layout.addLayout(tool_row)

        # ── asset name / variant / version ────────────────────────────────────
        nv_row = QHBoxLayout()
        nv_row.addWidget(QLabel("Name:"))
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("(defaults to FBX stem)")
        self.name_edit.setStyleSheet("font-size:10px;")
        nv_row.addWidget(self.name_edit, 1)
        layout.addLayout(nv_row)

        vv_row = QHBoxLayout()
        vv_row.addWidget(QLabel("Variant:"))
        self.variant_edit = QLineEdit("base")
        self.variant_edit.setFixedWidth(70)
        self.variant_edit.setStyleSheet("font-size:10px;")
        vv_row.addWidget(self.variant_edit)
        vv_row.addWidget(QLabel("Version:"))
        self.version_edit = QLineEdit("v001")
        self.version_edit.setFixedWidth(70)
        self.version_edit.setStyleSheet("font-size:10px;")
        vv_row.addWidget(self.version_edit)
        vv_row.addStretch(1)
        layout.addLayout(vv_row)

        self.flat_check = QCheckBox("Also write flattened USD (Unreal)")
        self.flat_check.setStyleSheet("font-size:10px;")
        layout.addWidget(self.flat_check)

        # ── output dir ────────────────────────────────────────────────────────
        out_row = QHBoxLayout()
        self.out_label = QLabel("(temp folder)")
        self.out_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.out_label.setWordWrap(True)
        out_row.addWidget(self.out_label, 1)
        self.out_btn = QPushButton("📂 out")
        self.out_btn.setFixedWidth(64)
        out_row.addWidget(self.out_btn)
        layout.addLayout(out_row)

        # ── package button ────────────────────────────────────────────────────
        self.btn = QPushButton("📦 Package USD")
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


        self.open_btn = QPushButton("📂 Open output folder")
        self.open_btn.setEnabled(False)
        layout.addWidget(self.open_btn)

        # ── state ─────────────────────────────────────────────────────────────
        self._tool_path = stage.resolve_tool()
        self._fbx_in    = ""
        self._out_dir   = ""
        self._result_dir = ""
        self._workers: list[UsdPackagerWorker] = []

        if self._tool_path:
            self.tool_label.setText(Path(self._tool_path).name)
            self.tool_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

        # ── connections ───────────────────────────────────────────────────────
        self.tool_btn.clicked.connect(self._pick_tool)
        self.out_btn.clicked.connect(self._pick_output_dir)
        self.btn.clicked.connect(self._run)
        self.open_btn.clicked.connect(self._open_output)

    # ── helpers ────────────────────────────────────────────────────────────────

    def _pick_tool(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select usd-packager tool", "",
            "usd-packager (usd-packager.exe run.bat cli.py);;All files (*)")
        if path:
            self._tool_path = path
            self.tool_label.setText(Path(path).name)
            self.tool_label.setStyleSheet("color:#e6e7ea;font-size:10px;")
            from config import save_env_key
            save_env_key("USD_PACKAGER_EXE", path)

    def _pick_output_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Select output folder")
        if d:
            self._out_dir = d
            self.out_label.setText(d)
            self.out_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

    def set_mesh_in(self, path: str):
        if not path:
            return
        from PySide6.QtCore import QUrl
        u = QUrl(path)
        self._fbx_in = u.toLocalFile() if u.isLocalFile() else path

    def append_log(self, msg: str):
        # Mirror into the shared activity log under the canvas so progress is
        # visible without hunting for this node on the graph.
        _mirror(self, msg)

    def _resolved_name(self) -> str:
        name = self.name_edit.text().strip()
        if name:
            return name
        return Path(self._fbx_in).stem if self._fbx_in else "asset"

    def _run(self):
        if not self._tool_path:
            self.status.setText("Select the usd-packager tool first.")
            return
        if not self._fbx_in:
            self.status.setText("No input FBX connected.")
            return

        # An empty output_dir means "temp folder"; the stage makes one named
        # after the asset, and hands the path back via done(master, out_dir).
        #
        # A folder the operator picked gets a per-asset level added, because that
        # folder gets reused: packaging a second asset into it would have put two
        # packages in one directory, and a package is its directory as far as
        # zip_package and the library are concerned — pushing either would have
        # uploaded both. The temp default never had the problem, which is why
        # this only ever bit the pick-a-folder case.
        name = self._resolved_name()
        out_dir = stage.package_dir(self._out_dir, name) if self._out_dir else ""
        worker = UsdPackagerWorker(
            tool=self._tool_path,
            fbx_in=self._fbx_in,
            output_dir=out_dir,
            name=name,
            variant=self.variant_edit.text().strip() or "base",
            version=self.version_edit.text().strip() or "v001",
            flat=self.flat_check.isChecked(),
        )
        self._workers.append(worker)
        _Q = Qt.ConnectionType.QueuedConnection
        worker.log.connect(self.append_log, _Q)
        worker.done.connect(self._on_done, _Q)
        worker.fail.connect(self._on_fail, _Q)
        worker.finished.connect(
            lambda w=worker: self._workers.remove(w) if w in self._workers else None,
            _Q)

        self.btn.setEnabled(False)
        self.open_btn.setEnabled(False)
        self.bar.setVisible(True)
        self.status.setText("Packaging…")
        worker.start()

    def _on_done(self, master: str, out_dir: str):
        self._result_dir = out_dir
        self.btn.setEnabled(True)
        self.open_btn.setEnabled(True)
        self.bar.setVisible(False)
        self.status.setText(f"Done: {Path(master).name}")
        self.packaged.emit(master)

    def _on_fail(self, err: str):
        self.btn.setEnabled(True)
        self.bar.setVisible(False)
        self.status.setText(f"Error: {err[:80]}")

    def _open_output(self):
        if not self._result_dir or not Path(self._result_dir).exists():
            return
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl
        QDesktopServices.openUrl(QUrl.fromLocalFile(self._result_dir))


# ── node ───────────────────────────────────────────────────────────────────────

class UsdPackagerNode(Node):
    W = 300

    def __init__(self):
        super().__init__("USD Packager", "#173a4a")

        self._widget = UsdPackagerWidget()
        self.set_content(self._widget)

        self.port_mesh_in = self.add_input("fbx_in")
        self.port_usd_out = self.add_output("usd_out")

        self.port_mesh_in.on_value_changed = self._widget.set_mesh_in
        self._widget.packaged.connect(self.port_usd_out.set_value)
