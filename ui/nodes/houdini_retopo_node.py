"""Houdini Retopo node — runs Houdini's Quad Remesh / Remesh SOP via hython,
or executes a user-supplied .hip workflow file."""
from __future__ import annotations
import os
import sys
import tempfile
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QLineEdit, QSpinBox, QComboBox,
    QTextEdit, QProgressBar, QFileDialog, QFrame,
)
from PySide6.QtCore import Qt, QThread, Signal

from ui.node import Node
from ui.log_panel import mirror as _mirror
from services import metrics


# ── hython script templates ────────────────────────────────────────────────────

_SCRIPT_QUADREMESH = """\
import hou, sys

def _set_parm(sop, name, value):
    p = sop.parm(name)
    if p is not None:
        p.set(value)
    else:
        avail = [pt.name() for pt in sop.parmTemplateGroup().entries()]
        print(f'[houdini_retopo] WARNING: parm "{{name}}" not found; available: {{avail}}',
              file=sys.stderr)

try:
    hou.hipFile.clear(suppress_save_prompt=True)
    obj = hou.node('/obj').createNode('geo', 'retopo_geo')
    file_sop = obj.createNode('file')
    _set_parm(file_sop, 'file', r'{obj_in}')
    sop = obj.createNode('quadremesh', 'retopo')
    sop.setInput(0, file_sop)
    _set_parm(sop, 'targetpolygons', {target})
    _set_parm(sop, 'adaptivequadrilaterals', 1)
    sop.cook(force=True)
    geo = sop.geometry()
    geo.saveToFile(r'{obj_out}')
    print('[houdini_retopo] saved:', r'{obj_out}')
    hou.hipFile.save(r'{hip_out}')
    print('[houdini_retopo] hip saved:', r'{hip_out}')
    sys.exit(0)
except Exception as e:
    import traceback
    traceback.print_exc()
    print('[houdini_retopo] ERROR:', e, file=sys.stderr)
    sys.exit(1)
"""

_SCRIPT_REMESH = """\
import hou, sys

def _set_parm(sop, name, value):
    p = sop.parm(name)
    if p is not None:
        p.set(value)
    else:
        avail = [pt.name() for pt in sop.parmTemplateGroup().entries()]
        print(f'[houdini_retopo] WARNING: parm "{{name}}" not found; available: {{avail}}',
              file=sys.stderr)

try:
    hou.hipFile.clear(suppress_save_prompt=True)
    obj = hou.node('/obj').createNode('geo', 'retopo_geo')
    file_sop = obj.createNode('file')
    _set_parm(file_sop, 'file', r'{obj_in}')
    sop = obj.createNode('remesh', 'retopo')
    sop.setInput(0, file_sop)
    _set_parm(sop, 'edgelength', 0.02)
    _set_parm(sop, 'iterations', 5)
    sop.cook(force=True)
    geo = sop.geometry()
    geo.saveToFile(r'{obj_out}')
    print('[houdini_retopo] saved:', r'{obj_out}')
    hou.hipFile.save(r'{hip_out}')
    print('[houdini_retopo] hip saved:', r'{hip_out}')
    sys.exit(0)
except Exception as e:
    import traceback
    traceback.print_exc()
    print('[houdini_retopo] ERROR:', e, file=sys.stderr)
    sys.exit(1)
"""

# User supplies their own .hip workflow.
# Their file SOP should reference the $MESH_IN hscript variable for the input mesh.
# The output SOP path is configurable (default /obj/retopo_geo/retopo).
_SCRIPT_CUSTOM_HIP = """\
import hou, sys

def _dump_errors(root):
    \"\"\"Recursively print errors/warnings on every node under root.\"\"\"
    try:
        nodes = root.allSubChildren()
    except Exception:
        return
    for n in nodes:
        try:
            for msg in (n.errors() or []):
                print(f'  [error] {{n.path()}}: {{msg}}', file=sys.stderr)
            for msg in (n.warnings() or []):
                print(f'  [warn]  {{n.path()}}: {{msg}}', file=sys.stderr)
        except Exception:
            pass

try:
    hou.hipFile.load(r'{hip_workflow}', suppress_save_prompt=True)

    # Set global variable and notify Houdini so dependent expressions re-evaluate.
    hou.hscript('set -g MESH_IN = \\"{obj_in}\\"')
    hou.hscript('varchange MESH_IN')

    # Patch every File SOP whose 'file' parm points at a mesh asset.
    # The .hip may have a hardcoded path from its last save; override it directly.
    _MESH_EXTS = ('.obj', '.glb', '.gltf', '.fbx', '.abc', '.usd',
                  '.usda', '.usdc', '.bgeo', '.bgeo.sc', '.geo')
    try:
        for node in hou.node('/obj').allSubChildren():
            try:
                if node.type().name() != 'file':
                    continue
                parm = node.parm('file')
                if parm is None:
                    continue
                cur = parm.unexpandedString().lower()
                if any(cur.endswith(ext) for ext in _MESH_EXTS):
                    print('[houdini_retopo] patching File SOP:', node.path(),
                          '->', '{obj_in}')
                    parm.set('{obj_in}')
            except Exception:
                pass
    except Exception:
        pass

    sop = hou.node(r'{output_sop}')
    if sop is None:
        print('[houdini_retopo] ERROR: output SOP not found:', r'{output_sop}', file=sys.stderr)
        sys.exit(1)

    print('[houdini_retopo] cooking', sop.path(), '...')
    try:
        sop.cook(force=True)
    except hou.OperationFailed:
        print('[houdini_retopo] Cook failed — node errors:', file=sys.stderr)
        _dump_errors(hou.node('/'))
        sys.exit(1)

    cook_errors = sop.errors()
    if cook_errors:
        for ce in cook_errors:
            print('[houdini_retopo] cook error:', ce, file=sys.stderr)
        sys.exit(1)

    geo = sop.geometry()
    geo.saveToFile(r'{obj_out}')
    print('[houdini_retopo] saved:', r'{obj_out}')
    hou.hipFile.save(r'{hip_out}')
    print('[houdini_retopo] hip saved:', r'{hip_out}')
    sys.exit(0)
except Exception as e:
    import traceback
    traceback.print_exc()
    print('[houdini_retopo] ERROR:', e, file=sys.stderr)
    sys.exit(1)
"""


# ── worker ─────────────────────────────────────────────────────────────────────

class HoudiniRetopWorker(QThread):
    log  = Signal(str)
    done = Signal(str)   # path to output mesh (GLB)
    hip  = Signal(str)   # path to saved .hip file
    fail = Signal(str)

    def __init__(self, hython: str, mesh_in: str,
                 target_polys: int, mode: str,
                 hip_workflow: str = "", output_sop: str = ""):
        super().__init__()
        self._hython       = hython
        self._mesh_in      = mesh_in
        self._target       = target_polys
        self._mode         = mode           # "quadremesh" | "remesh"
        self._hip_workflow = hip_workflow   # path to user's .hip, or ""
        self._output_sop   = output_sop     # houdini node path for geo export

    @staticmethod
    def _to_obj(src: str) -> tuple[str, bool]:
        """Convert any trimesh-supported format to OBJ. Returns (path, is_tmp)."""
        ext = Path(src).suffix.lower()
        # A mesh_in wired from the 3D Generator is a fal CDN URL, not a path —
        # fetch it before anything tries to open it.
        from services.stages import fetch
        local, fetched = fetch.ensure_local(src, ext=ext.lstrip(".") or "glb")
        if ext == ".obj":
            return local, fetched
        try:
            import trimesh
            mesh = trimesh.load(local, force="mesh")
            tmp = tempfile.NamedTemporaryFile(suffix=".obj", delete=False, prefix="hr_in_")
            tmp.close()
            mesh.export(tmp.name)
            return tmp.name, True
        except Exception as e:
            raise RuntimeError(f"Cannot convert {ext or 'mesh'} to OBJ: {e}")
        finally:
            if fetched:
                try:
                    Path(local).unlink()
                except OSError:
                    pass

    @staticmethod
    def _to_glb(src: str) -> str:
        """Convert OBJ → GLB via trimesh, return new path."""
        out = src.replace(".obj", ".glb")
        try:
            import trimesh
            trimesh.load(src, force="mesh").export(out)
            return out
        except Exception as e:
            print(f"[houdini_retopo] GLB conversion failed, returning OBJ: {e}")
            return src

    def _build_script(self, obj_in: str, obj_out: str, hip_out: str) -> str:
        # Forward slashes prevent Python unicode-escape errors when paths are
        # embedded in the generated hython script (e.g. \Users → \U… SyntaxError).
        def _fwd(p: str) -> str:
            return p.replace("\\", "/")

        if self._hip_workflow:
            return _SCRIPT_CUSTOM_HIP.format(
                hip_workflow=_fwd(self._hip_workflow),
                obj_in=_fwd(obj_in),
                obj_out=_fwd(obj_out),
                hip_out=_fwd(hip_out),
                output_sop=self._output_sop,
            )
        tmpl = _SCRIPT_QUADREMESH if self._mode == "quadremesh" else _SCRIPT_REMESH
        return tmpl.format(obj_in=_fwd(obj_in), obj_out=_fwd(obj_out),
                           target=self._target, hip_out=_fwd(hip_out))

    @metrics.timed("houdini_retopo", attrs=("_target", "_mode"))
    def run(self):
        import subprocess

        obj_in, is_tmp_in = "", False
        try:
            self.log.emit("Converting input mesh…")
            obj_in, is_tmp_in = self._to_obj(self._mesh_in)

            obj_out_f = tempfile.NamedTemporaryFile(
                suffix=".obj", delete=False, prefix="hr_out_")
            obj_out_f.close()
            obj_out = obj_out_f.name
            hip_out = obj_out.replace(".obj", ".hip")

            script_f = tempfile.NamedTemporaryFile(
                suffix=".py", delete=False, prefix="hr_script_",
                mode="w", encoding="utf-8")
            script_f.write(self._build_script(obj_in, obj_out, hip_out))
            script_f.close()

            label = (f"custom workflow {Path(self._hip_workflow).name}"
                     if self._hip_workflow else f"{self._mode}, target={self._target}")
            self.log.emit(f"Running hython ({label})…")

            proc = subprocess.Popen(
                [self._hython, script_f.name],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True,
            )
            for line in proc.stdout:
                self.log.emit(line.rstrip())
            proc.wait()

            if proc.returncode != 0:
                self.fail.emit("hython exited with errors — check log")
                return

            if not Path(obj_out).exists() or Path(obj_out).stat().st_size < 100:
                self.fail.emit("Output OBJ missing or empty")
                return

            if Path(hip_out).exists():
                self.hip.emit(hip_out)

            self.log.emit("Converting to GLB…")
            self.done.emit(self._to_glb(obj_out))

        except Exception as e:
            self.fail.emit(str(e))
        finally:
            if is_tmp_in:
                try:
                    os.unlink(obj_in)
                except OSError:
                    pass


# ── widget ─────────────────────────────────────────────────────────────────────

class HoudiniRetopWidget(QWidget):
    retopo_done = Signal(str)

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # ── hython path ───────────────────────────────────────────────────────
        hy_row = QHBoxLayout()
        self.hy_label = QLabel("hython not set")
        self.hy_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.hy_label.setWordWrap(True)
        hy_row.addWidget(self.hy_label, 1)
        self.hy_btn = QPushButton("🐍 hython")
        self.hy_btn.setFixedWidth(80)
        hy_row.addWidget(self.hy_btn)
        layout.addLayout(hy_row)

        # ── custom workflow .hip ──────────────────────────────────────────────
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color:#2a2d40;")
        layout.addWidget(sep)

        wf_row = QHBoxLayout()
        self.wf_label = QLabel("No workflow loaded")
        self.wf_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.wf_label.setWordWrap(True)
        wf_row.addWidget(self.wf_label, 1)
        self.wf_btn = QPushButton("📂 .hip")
        self.wf_btn.setFixedWidth(72)
        wf_row.addWidget(self.wf_btn)
        self.wf_clear_btn = QPushButton("✕")
        self.wf_clear_btn.setFixedWidth(30)
        self.wf_clear_btn.setVisible(False)
        wf_row.addWidget(self.wf_clear_btn)
        layout.addLayout(wf_row)

        # output SOP path — only relevant when a custom workflow is loaded
        sop_row = QHBoxLayout()
        sop_row.addWidget(QLabel("Output SOP:"))
        self.sop_edit = QLineEdit("/obj/retopo_geo/retopo")
        self.sop_edit.setStyleSheet("font-size:10px;")
        sop_row.addWidget(self.sop_edit, 1)
        layout.addLayout(sop_row)
        self._sop_row_widgets = [self.sop_edit,
                                 sop_row.itemAt(0).widget()]  # label + edit

        sep2 = QFrame()
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet("color:#2a2d40;")
        layout.addWidget(sep2)

        # ── built-in SOP controls (hidden when custom workflow active) ────────
        mode_row = QHBoxLayout()
        self._mode_lbl = QLabel("SOP:")
        mode_row.addWidget(self._mode_lbl)
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["Quad Remesh", "Remesh (triangles)"])
        mode_row.addWidget(self.mode_combo, 1)
        layout.addLayout(mode_row)

        poly_row = QHBoxLayout()
        self._poly_lbl = QLabel("Target polys:")
        poly_row.addWidget(self._poly_lbl)
        self.poly_spin = QSpinBox()
        self.poly_spin.setRange(100, 2_000_000)
        self.poly_spin.setValue(5_000)
        self.poly_spin.setSingleStep(1_000)
        poly_row.addWidget(self.poly_spin, 1)
        layout.addLayout(poly_row)

        self._builtin_widgets = [
            self._mode_lbl, self.mode_combo,
            self._poly_lbl, self.poly_spin,
        ]

        # ── run button ────────────────────────────────────────────────────────
        self.btn = QPushButton("🔺 Retopo (Houdini)")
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


        # ── download .hip (disabled until a run completes) ───────────────────
        self.hip_btn = QPushButton("💾 Download .hip")
        self.hip_btn.setEnabled(False)
        self.hip_btn.setToolTip("Run retopo first to generate a .hip file")
        layout.addWidget(self.hip_btn)

        # No Save button here: writing is the Write node's job now, so a
        # mesh leaves by its output port. See ui/nodes/write_node.py.

        # ── state ─────────────────────────────────────────────────────────────
        self._hython_path  = self._detect_hython()
        self._hip_workflow = ""
        self._mesh_in      = ""
        self._hip_path     = ""
        self._worker: HoudiniRetopWorker | None = None
        self._workers: list[HoudiniRetopWorker] = []

        if self._hython_path:
            self.hy_label.setText(Path(self._hython_path).name)
            self.hy_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

        # start with output SOP row hidden (no custom workflow yet)
        self._set_custom_workflow_mode(False)

        # ── connections ───────────────────────────────────────────────────────
        self.hy_btn.clicked.connect(self._pick_hython)
        self.wf_btn.clicked.connect(self._pick_workflow)
        self.wf_clear_btn.clicked.connect(self._clear_workflow)
        self.btn.clicked.connect(self._run)
        self.hip_btn.clicked.connect(self._download_hip)

    # ── helpers ───────────────────────────────────────────────────────────────

    def _detect_hython(self) -> str:
        import glob as _g
        candidates: list[str] = []
        if sys.platform == "win32":
            for pattern in [
                r"C:\Program Files\Side Effects Software\Houdini*\bin\hython.exe",
                r"C:\Program Files\Side Effects Software\Houdini*\bin\hython3.exe",
            ]:
                candidates.extend(_g.glob(pattern))
        else:
            for pattern in [
                "/opt/hfs*/bin/hython",
                "/Applications/Houdini/Houdini*/Frameworks/"
                "Houdini.framework/Versions/Current/Resources/bin/hython",
            ]:
                candidates.extend(_g.glob(pattern))
        return str(sorted(candidates)[-1]) if candidates else ""

    def _set_custom_workflow_mode(self, active: bool):
        """Show/hide the SOP controls vs the output-SOP field."""
        for w in self._builtin_widgets:
            w.setVisible(not active)
        self.sop_edit.setVisible(active)
        # the "Output SOP:" label sits in a layout — show/hide via the edit widget's row
        # We stored the label reference separately; toggle it too.
        self._sop_row_widgets[1].setVisible(active)

    # ── slots ─────────────────────────────────────────────────────────────────

    def _pick_hython(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select hython executable", "",
            "Executables (*.exe hython hython3);;All files (*)")
        if path:
            self._hython_path = path
            self.hy_label.setText(Path(path).name)
            self.hy_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

    def _pick_workflow(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Houdini workflow", "",
            "Houdini scenes (*.hip *.hiplc *.hipnc);;All files (*)")
        if path:
            self._hip_workflow = path
            self.wf_label.setText(Path(path).name)
            self.wf_label.setStyleSheet("color:#e6e7ea;font-size:10px;")
            self.wf_clear_btn.setVisible(True)
            self._set_custom_workflow_mode(True)

    def _clear_workflow(self):
        self._hip_workflow = ""
        self.wf_label.setText("No workflow loaded")
        self.wf_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.wf_clear_btn.setVisible(False)
        self._set_custom_workflow_mode(False)

    def set_mesh_in(self, path: str):
        if not path:
            return
        from PySide6.QtCore import QUrl
        u = QUrl(path)
        self._mesh_in = u.toLocalFile() if u.isLocalFile() else path

    def set_hip_workflow(self, path: str):
        """Pre-load a .hip template programmatically (used by workflow presets)."""
        if not path:
            return
        self._hip_workflow = path
        p = Path(path)
        try:
            found = p.exists()
        except OSError:
            found = False
        if found:
            self.wf_label.setText(p.name)
            self.wf_label.setStyleSheet("color:#6fbf73;font-size:10px;")
        else:
            self.wf_label.setText(f"(not found) {p.name}")
            self.wf_label.setStyleSheet("color:#d9a54c;font-size:10px;")
        self.wf_clear_btn.setVisible(True)
        self._set_custom_workflow_mode(True)

    def append_log(self, msg: str):
        # Mirror into the shared activity log under the canvas so progress is
        # visible without hunting for this node on the graph.
        _mirror(self, msg)

    def _run(self):
        if not self._hython_path:
            self.status.setText("Select hython first.")
            return
        if not self._mesh_in:
            self.status.setText("No input mesh connected.")
            return

        self.hip_btn.setEnabled(False)
        self._hip_path = ""

        mode = "quadremesh" if self.mode_combo.currentIndex() == 0 else "remesh"
        self._worker = HoudiniRetopWorker(
            hython=self._hython_path,
            mesh_in=self._mesh_in,
            target_polys=self.poly_spin.value(),
            mode=mode,
            hip_workflow=self._hip_workflow,
            output_sop=self.sop_edit.text().strip(),
        )
        self._workers.append(self._worker)
        _Q = Qt.ConnectionType.QueuedConnection
        self._worker.log.connect(self.append_log, _Q)
        self._worker.done.connect(self._on_done, _Q)
        self._worker.hip.connect(self._on_hip_ready, _Q)
        self._worker.fail.connect(self._on_fail, _Q)
        self._worker.finished.connect(
            lambda w=self._worker: self._workers.remove(w) if w in self._workers else None,
            _Q)

        self.btn.setEnabled(False)
        self.bar.setVisible(True)
        self.status.setText("Running…")
        self._worker.start()

    def _on_hip_ready(self, path: str):
        self._hip_path = path
        self.hip_btn.setEnabled(True)
        self.hip_btn.setToolTip(f"Download: {Path(path).name}")

    def _download_hip(self):
        if not self._hip_path or not Path(self._hip_path).exists():
            self.status.setText("No .hip file available.")
            return
        dest, _ = QFileDialog.getSaveFileName(
            self, "Save .hip file",
            Path(self._hip_path).name,
            "Houdini scene (*.hip);;All files (*)")
        if dest:
            import shutil
            shutil.copy2(self._hip_path, dest)
            self.status.setText(f"Saved: {Path(dest).name}")

    def _on_done(self, path: str):
        self.btn.setEnabled(True)
        self.bar.setVisible(False)
        self.status.setText(f"Done: {Path(path).name}")
        self.retopo_done.emit(path)

    def _on_fail(self, err: str):
        self.btn.setEnabled(True)
        self.bar.setVisible(False)
        self.status.setText(f"Error: {err[:80]}")


# ── node ───────────────────────────────────────────────────────────────────────

class HoudiniRetopNode(Node):
    W = 300

    def __init__(self):
        super().__init__("Houdini Retopo", "#3b1f5c")

        self._widget = HoudiniRetopWidget()
        self.set_content(self._widget)

        self.port_mesh_in  = self.add_input("mesh_in")
        self.port_mesh_out = self.add_output("mesh_out")

        self.port_mesh_in.on_value_changed = self._widget.set_mesh_in
        self._widget.retopo_done.connect(self.port_mesh_out.set_value)
