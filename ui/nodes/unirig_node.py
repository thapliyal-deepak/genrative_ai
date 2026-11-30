"""UniRig node — auto-rig any 3D mesh via VAST-AI/UniRig (SIGGRAPH 2025).

Backend modes
─────────────
• API  (default) — POST mesh to unirig_server.py running on a remote host
• Local          — run UniRig subprocesses on this machine (requires local install)
"""
from __future__ import annotations
import os
import sys
import glob as _glob
import tempfile
from datetime import datetime
from pathlib import Path


from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QSpinBox, QTextEdit, QProgressBar,
    QFileDialog, QLineEdit,
)
from PySide6.QtCore import Qt, QThread, Signal

from ui.node import Node
from ui.log_panel import mirror as _mirror
from services import metrics


# ── API worker (remote Docker) ─────────────────────────────────────────────────

class UniRigApiWorker(QThread):
    log  = Signal(str)
    done = Signal(str)
    fail = Signal(str)

    def __init__(self, api_url: str, mesh_in: str, seed: int, faces: int):
        super().__init__()
        self._api_url = api_url.rstrip("/")
        self._mesh_in = mesh_in
        self._seed    = seed
        self._faces   = faces

    @metrics.timed("unirig.api", attrs=("_seed", "_faces"))
    def run(self):
        import urllib.request, urllib.parse
        _tmp_download = ""
        try:
            mesh_in = self._mesh_in
            if mesh_in.startswith(("http://", "https://")):
                self.log.emit(f"Downloading mesh from remote URL…")
                ext = mesh_in.split("?")[0].rsplit(".", 1)[-1] if "." in mesh_in else "glb"
                tmp = tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False, prefix="ur_dl_")
                tmp.close(); _tmp_download = tmp.name
                req = urllib.request.Request(mesh_in, headers={"User-Agent": "UniRig-Qt"})
                with urllib.request.urlopen(req, timeout=120) as r:
                    Path(_tmp_download).write_bytes(r.read())
                mesh_in = _tmp_download
                self.log.emit(f"Downloaded → {Path(mesh_in).name}")

            mesh_path = Path(mesh_in)
            if not mesh_path.exists():
                self.fail.emit(f"Input file not found: {mesh_in}")
                return

            self.log.emit(f"Uploading {mesh_path.name} to {self._api_url} …")

            boundary = b"UniRigBoundary42"
            mesh_bytes = mesh_path.read_bytes()
            fname = mesh_path.name.encode()
            body = (
                b"--" + boundary + b"\r\n"
                b'Content-Disposition: form-data; name="file"; filename="' + fname + b'"\r\n'
                b"Content-Type: application/octet-stream\r\n\r\n"
                + mesh_bytes + b"\r\n"
                b"--" + boundary + b"--\r\n"
            )

            params = urllib.parse.urlencode({"seed": self._seed, "faces": self._faces})
            url = f"{self._api_url}/rig?{params}"
            req = urllib.request.Request(
                url, data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"},
            )

            self.log.emit("Waiting for UniRig inference (this takes a few minutes)…")
            with urllib.request.urlopen(req, timeout=600) as r:
                glb_data = r.read()

            out_f = tempfile.NamedTemporaryFile(suffix=".glb", delete=False, prefix="ur_rigged_")
            out_f.write(glb_data)
            out_f.close()
            self.log.emit(f"Done → {out_f.name}")
            self.done.emit(out_f.name)

        except Exception as e:
            self.fail.emit(str(e))
        finally:
            if _tmp_download:
                try:
                    os.unlink(_tmp_download)
                except OSError:
                    pass


# ── Local subprocess worker ────────────────────────────────────────────────────

class UniRigLocalWorker(QThread):
    log  = Signal(str)
    done = Signal(str)
    fail = Signal(str)

    def __init__(self, python: str, repo: str,
                 mesh_in: str, seed: int, faces: int):
        super().__init__()
        self._python  = python
        self._repo    = repo
        self._mesh_in = mesh_in
        self._seed    = seed
        self._faces   = faces

    def _run_cmd(self, args: list[str]) -> bool:
        import subprocess
        proc = subprocess.Popen(
            args, cwd=self._repo,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        for line in proc.stdout:
            self.log.emit(line.rstrip())
        proc.wait()
        return proc.returncode == 0

    @metrics.timed("unirig.local", attrs=("_seed", "_faces"))
    def run(self):
        skel_out = skin_out = _tmp_download = ""
        try:
            import urllib.request as _ur
            py, mesh_in = self._python, self._mesh_in
            if mesh_in.startswith(("http://", "https://")):
                self.log.emit("Downloading mesh from remote URL…")
                ext = mesh_in.split("?")[0].rsplit(".", 1)[-1] if "." in mesh_in else "glb"
                tmp = tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False, prefix="ur_dl_")
                tmp.close(); _tmp_download = tmp.name
                req = _ur.Request(mesh_in, headers={"User-Agent": "UniRig-Qt"})
                with _ur.urlopen(req, timeout=120) as r:
                    Path(_tmp_download).write_bytes(r.read())
                mesh_in = _tmp_download
                self.log.emit(f"Downloaded → {Path(mesh_in).name}")

            ts1 = datetime.now().strftime("%Y%m%dT%H%M%S")

            skel_f = tempfile.NamedTemporaryFile(suffix=".fbx", delete=False, prefix="ur_skel_")
            skel_f.close(); skel_out = skel_f.name
            skin_f = tempfile.NamedTemporaryFile(suffix=".fbx", delete=False, prefix="ur_skin_")
            skin_f.close(); skin_out = skin_f.name
            out_f  = tempfile.NamedTemporaryFile(suffix=".glb", delete=False, prefix="ur_rigged_")
            out_f.close(); rigged_out = out_f.name

            steps = [
                ("Step 1/5 — extracting mesh…", [
                    py, "-m", "src.data.extract",
                    "--config=configs/data/quick_inference.yaml",
                    "--require_suffix=obj,fbx,FBX,dae,glb,gltf,vrm",
                    "--force_override=false",
                    "--num_runs=1", "--id=0", f"--time={ts1}",
                    f"--faces_target_count={self._faces}", f"--input={mesh_in}",
                ]),
                ("Step 2/5 — predicting skeleton…", [
                    py, "run.py",
                    "--task=configs/task/quick_inference_skeleton_articulationxl_ar_256.yaml",
                    f"--seed={self._seed}", f"--input={mesh_in}", f"--output={skel_out}",
                ]),
            ]
            for msg, cmd in steps:
                self.log.emit(msg)
                if not self._run_cmd(cmd):
                    self.fail.emit(f"{msg.split('—')[1].strip()} failed"); return

            ts2 = datetime.now().strftime("%Y%m%dT%H%M%S")
            steps2 = [
                ("Step 3/5 — extracting skeleton…", [
                    py, "-m", "src.data.extract",
                    "--config=configs/data/quick_inference.yaml",
                    "--require_suffix=obj,fbx,FBX,dae,glb,gltf,vrm",
                    "--force_override=false",
                    "--num_runs=1", "--id=0", f"--time={ts2}",
                    f"--faces_target_count={self._faces}", f"--input={skel_out}",
                ]),
                ("Step 4/5 — predicting skinning weights…", [
                    py, "run.py",
                    "--task=configs/task/quick_inference_unirig_skin.yaml",
                    f"--seed={self._seed}", f"--input={mesh_in}", f"--output={skin_out}",
                ]),
            ]
            for msg, cmd in steps2:
                self.log.emit(msg)
                if not self._run_cmd(cmd):
                    self.fail.emit(f"{msg.split('—')[1].strip()} failed"); return

            # Step 5: merge — bpy may exit non-zero due to a missing Draco DLL
            # but the GLB is already written before that error occurs.
            self.log.emit("Step 5/5 — merging…")
            self._run_cmd([
                py, "-m", "src.inference.merge",
                "--require_suffix=obj,fbx,FBX,dae,glb,gltf,vrm",
                "--num_runs=1", "--id=0",
                f"--source={skin_out}", f"--target={mesh_in}", f"--output={rigged_out}",
            ])

            if not Path(rigged_out).exists() or Path(rigged_out).stat().st_size < 100:
                self.fail.emit("Output GLB missing or empty"); return

            self.log.emit(f"Done → {rigged_out}")
            self.done.emit(rigged_out)
        except Exception as e:
            self.fail.emit(str(e))
        finally:
            for f in (skel_out, skin_out, _tmp_download):
                try:
                    if f and Path(f).exists(): os.unlink(f)
                except OSError:
                    pass


# ── BVH skeleton export worker ────────────────────────────────────────────────

class _BvhSkelWorker(QThread):
    done = Signal(str)
    fail = Signal(str)

    def __init__(self, glb_path: str):
        super().__init__()
        self._glb = glb_path

    @metrics.timed("unirig.bvh_skel")
    def run(self):
        try:
            print(f"[BvhSkelWorker] starting, glb={self._glb!r}")
            from .bvh_node import export_glb_skeleton_to_bvh
            out = tempfile.NamedTemporaryFile(
                suffix=".bvh", delete=False, prefix="unirig_skel_")
            out.close()
            export_glb_skeleton_to_bvh(self._glb, out.name)
            print(f"[BvhSkelWorker] done → {out.name!r}")
            self.done.emit(out.name)
        except Exception as _e:
            import traceback; traceback.print_exc()
            self.fail.emit(str(_e))


# ── widget ─────────────────────────────────────────────────────────────────────

class UniRigWidget(QWidget):
    rig_done    = Signal(str)   # local file path → port propagation
    model_ready = Signal(str)   # file:// URL → auto viewer load
    bvh_ready   = Signal(str)   # exported BVH path → bvh_out port

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # API URL (remote Docker)
        layout.addWidget(QLabel("UniRig API URL:"))
        import os as _os
        self.url_input = QLineEdit(
            _os.environ.get("UNIRIG_URL", "http://localhost:8765"))
        layout.addWidget(self.url_input)

        # Local fallback: repo + python (collapsed by default)
        self._local_visible = False
        self.toggle_btn = QPushButton("▶ Local mode (no API)")
        self.toggle_btn.setStyleSheet("text-align:left;color:#6b6d75;font-size:10px;")
        self.toggle_btn.setFlat(True)
        layout.addWidget(self.toggle_btn)

        self.local_box = QWidget()
        local_layout = QVBoxLayout(self.local_box)
        local_layout.setContentsMargins(0, 0, 0, 0)
        local_layout.setSpacing(4)

        repo_row = QHBoxLayout()
        self.repo_label = QLabel("repo not set")
        self.repo_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        repo_row.addWidget(self.repo_label, 1)
        self.repo_btn = QPushButton("📂 repo")
        self.repo_btn.setMinimumWidth(70)
        repo_row.addWidget(self.repo_btn)
        local_layout.addLayout(repo_row)

        py_row = QHBoxLayout()
        self.py_label = QLabel("python not set")
        self.py_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        py_row.addWidget(self.py_label, 1)
        self.py_btn = QPushButton("🐍 python")
        self.py_btn.setMinimumWidth(70)
        py_row.addWidget(self.py_btn)
        local_layout.addLayout(py_row)

        self.local_box.setVisible(False)
        layout.addWidget(self.local_box)

        # Seed / Retries row
        sr_row = QHBoxLayout()
        sr_row.addWidget(QLabel("Seed:"))
        self.seed_spin = QSpinBox()
        self.seed_spin.setRange(0, 999999)
        self.seed_spin.setValue(12345)
        sr_row.addWidget(self.seed_spin, 1)
        sr_row.addWidget(QLabel("Retries:"))
        self.retry_spin = QSpinBox()
        self.retry_spin.setRange(0, 5)
        self.retry_spin.setValue(2)
        self.retry_spin.setToolTip("Auto-retry on failure (0 = no retry)")
        sr_row.addWidget(self.retry_spin)
        layout.addLayout(sr_row)

        # Target face count
        faces_row = QHBoxLayout()
        faces_row.addWidget(QLabel("Faces:"))
        self.faces_spin = QSpinBox()
        self.faces_spin.setRange(1000, 500_000)
        self.faces_spin.setValue(50_000)
        self.faces_spin.setSingleStep(10_000)
        faces_row.addWidget(self.faces_spin, 1)
        layout.addLayout(faces_row)

        # Run button
        self.btn = QPushButton("🦴 Auto-Rig (UniRig)")
        self.btn.setObjectName("generateBtn")
        self.btn.setMinimumHeight(32)
        layout.addWidget(self.btn)

        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setVisible(False)
        layout.addWidget(self.bar)

        self.status = QLabel("")
        self.status.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)


        # No Save buttons. The rigged mesh leaves by rigged_out and the
        # exported BVH by bvh_out; both reach a Write node, which is the one
        # place that decides where files land.

        self._repo_path   = self._detect_unirig()
        self._python_path = self._detect_python()
        self._mesh_in     = ""
        self._workers: list[QThread] = []
        self._attempts_left = 0

        if self._repo_path:
            self.repo_label.setText(str(Path(self._repo_path).name))
            self.repo_label.setStyleSheet("color:#e6e7ea;font-size:10px;")
        if self._python_path:
            self.py_label.setText(str(Path(self._python_path).name))
            self.py_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

        self.toggle_btn.clicked.connect(self._toggle_local)
        self.repo_btn.clicked.connect(self._pick_repo)
        self.py_btn.clicked.connect(self._pick_python)
        self.btn.clicked.connect(self._run)

    def _toggle_local(self):
        self._local_visible = not self._local_visible
        self.local_box.setVisible(self._local_visible)
        arrow = "▼" if self._local_visible else "▶"
        self.toggle_btn.setText(f"{arrow} Local mode (no API)")

    def _detect_unirig(self) -> str:
        from config import UNIRIG_DIR
        # Bundled vendor location takes priority
        if UNIRIG_DIR.is_dir() and (UNIRIG_DIR / "run.py").exists():
            return str(UNIRIG_DIR)
        for pattern in [
            str(Path.home() / "UniRig"),
            str(Path.home() / "workspace" / "UniRig"),
            str(Path.cwd().parent / "UniRig"),
            r"C:\workspace\UniRig",
        ]:
            if Path(pattern).is_dir() and (Path(pattern) / "run.py").exists():
                return pattern
        return ""

    def _detect_python(self) -> str:
        from config import UNIRIG_DIR
        # Check for a venv bundled inside vendor/UniRig
        if UNIRIG_DIR.is_dir():
            for candidate in [
                UNIRIG_DIR / "venv" / "Scripts" / "python.exe",
                UNIRIG_DIR / "venv" / "bin" / "python",
                UNIRIG_DIR / ".venv" / "Scripts" / "python.exe",
                UNIRIG_DIR / ".venv" / "bin" / "python",
            ]:
                if candidate.exists():
                    return str(candidate)
        if sys.platform == "win32":
            for p in [
                str(Path.home() / "miniconda3" / "envs" / "UniRig" / "python.exe"),
                str(Path.home() / "anaconda3"  / "envs" / "UniRig" / "python.exe"),
                r"C:\ProgramData\miniconda3\envs\UniRig\python.exe",
            ]:
                if Path(p).exists():
                    return p
        else:
            hits = _glob.glob(str(Path.home() / "*conda*" / "envs" / "UniRig" / "bin" / "python"))
            if hits:
                return hits[0]
        return ""

    def _pick_repo(self):
        path = QFileDialog.getExistingDirectory(self, "Select UniRig repo directory")
        if path:
            self._repo_path = path
            self.repo_label.setText(Path(path).name)
            self.repo_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

    def _pick_python(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select UniRig Python", "",
            "Executables (*.exe python python3);;All files (*)")
        if path:
            self._python_path = path
            self.py_label.setText(Path(path).name)
            self.py_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

    def set_mesh_in(self, path: str):
        if not path:
            return
        from PySide6.QtCore import QUrl
        u = QUrl(path)
        self._mesh_in = u.toLocalFile() if u.isLocalFile() else path

    def append_log(self, msg: str):
        # Mirror into the shared activity log under the canvas so progress is
        # visible without hunting for this node on the graph.
        _mirror(self, msg)

    def _make_worker(self) -> QThread | None:
        api_url = self.url_input.text().strip()
        use_api = bool(api_url) and not self._local_visible
        if use_api:
            return UniRigApiWorker(
                api_url=api_url,
                mesh_in=self._mesh_in,
                seed=self.seed_spin.value(),
                faces=self.faces_spin.value(),
            )
        if not self._repo_path:
            self.status.setText("Select UniRig repo directory first.")
            return None
        if not self._python_path:
            self.status.setText("Select UniRig Python executable first.")
            return None
        return UniRigLocalWorker(
            python=self._python_path,
            repo=self._repo_path,
            mesh_in=self._mesh_in,
            seed=self.seed_spin.value(),
            faces=self.faces_spin.value(),
        )

    def _start_worker(self, worker: QThread):
        self._workers.append(worker)
        _Q = Qt.ConnectionType.QueuedConnection
        worker.log.connect(self.append_log, _Q)
        worker.done.connect(self._on_done, _Q)
        worker.fail.connect(self._on_fail, _Q)
        worker.finished.connect(
            lambda w=worker: self._workers.remove(w) if w in self._workers else None,
            _Q)
        worker.start()

    def _run(self):
        if not self._mesh_in:
            self.status.setText("No input mesh connected.")
            return
        worker = self._make_worker()
        if worker is None:
            return
        self._attempts_left = self.retry_spin.value()
        self.btn.setEnabled(False)
        self.bar.setVisible(True)
        self.status.setText("Running… (this takes a few minutes)")
        self._start_worker(worker)

    def _on_bvh_exported(self, bvh_path: str):
        self.bvh_ready.emit(bvh_path)

    def _on_bvh_fail(self, err: str):
        self.status.setText(f"BVH export failed: {err[:120]}")
        print(f"[UniRigWidget] BVH export failed: {err}")

    def _on_done(self, path: str):
        self.btn.setEnabled(True)
        self.bar.setVisible(False)
        self.status.setText(f"Done: {Path(path).name}")

        _Q = Qt.ConnectionType.QueuedConnection
        _bvh_w = _BvhSkelWorker(path)
        self._workers.append(_bvh_w)
        _bvh_w.done.connect(self._on_bvh_exported, _Q)
        _bvh_w.fail.connect(self._on_bvh_fail, _Q)
        _bvh_w.finished.connect(
            lambda w=_bvh_w: self._workers.remove(w) if w in self._workers else None, _Q)
        _bvh_w.start()

        self.rig_done.emit(path)
        from PySide6.QtCore import QUrl
        url = QUrl.fromLocalFile(path).toString() if Path(path).exists() else path
        self.model_ready.emit(url)

    def _on_fail(self, err: str):
        if self._attempts_left > 0:
            self._attempts_left -= 1
            self.append_log(f"--- Failed: {err[:120]}")
            self.append_log(f"--- Retrying… ({self._attempts_left} attempt(s) left)")
            self.status.setText(f"Retrying… ({self._attempts_left} left)")
            worker = self._make_worker()
            if worker:
                self._start_worker(worker)
                return
        self.btn.setEnabled(True)
        self.bar.setVisible(False)
        self.status.setText(f"Error: {err[:80]}")


# ── node ───────────────────────────────────────────────────────────────────────

class UniRigNode(Node):
    W = 300

    def __init__(self):
        super().__init__("Auto-Rig (UniRig)", "#1a2a4a")

        self._widget = UniRigWidget()
        self.set_content(self._widget)

        self.port_mesh_in    = self.add_input("mesh_in")
        self.port_rigged_out = self.add_output("rigged_out")
        # The skeleton as motion data, so it can be written like anything else.
        self.port_bvh_out    = self.add_output("bvh_out")

        self.port_mesh_in.on_value_changed = self._widget.set_mesh_in
        self._widget.rig_done.connect(self.port_rigged_out.set_value)
        self._widget.bvh_ready.connect(self.port_bvh_out.set_value)
        # model_ready is left for the window to connect — see
        # MainWindow._wire_to_window. It used to be handled here by scanning the
        # scene for a ViewerNode and loading it in place; that node is gone, so
        # the scan could only ever come up empty and the rigged mesh went
        # nowhere. The results window is the one 3D view now.
