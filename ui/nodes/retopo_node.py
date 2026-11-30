"""Retopo node — choose algorithm: PyMeshLab, QuadriFlow, Instant Meshes, or Houdini."""
from __future__ import annotations
import os
import sys
import subprocess
import tempfile
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QLineEdit, QSpinBox, QDoubleSpinBox,
    QComboBox, QTextEdit, QProgressBar, QFileDialog,
    QStackedWidget,
)
from PySide6.QtCore import Qt, QThread, Signal

from ui.node import Node
from ui.log_panel import mirror as _mirror
from services import metrics

# Appended, never reordered: the batch snapshot and _run both branch on this
# index, and _snap_retopo is stored in presets.
ALGOS = ["PyMeshLab — Isotropic", "PyMeshLab — Quadric Decimation",
         "QuadriFlow", "Instant Meshes", "AutoRemesher", "Houdini (hython)",
         "Blender — QuadriFlow", "Blender — Voxel remesh"]

# Index in ALGOS for each name the router can return, so a recommendation can
# drive the combo without a second copy of the list.
ROUTER_TO_INDEX = {
    "PyMeshLab — Isotropic": 0,
    "PyMeshLab — Quadric Decimation": 1,
    "QuadriFlow": 2,
    "Instant Meshes": 3,
    "AutoRemesher": 4,
    "Houdini (hython)": 5,
    "Blender — QuadriFlow": 6,
    "Blender — Voxel remesh": 7,
}


def _detect_autoremesher() -> str:
    """Locate a bundled/vendored AutoRemesher exe. Empty string if not found.

    Frozen: _internal/autoremesher/ (bundled by aigenesis.spec) or next to the exe.
    Dev:    vendor/autoremesher/ in the project tree.
    Override via the AUTOREMESHER_EXE env var.
    """
    import glob as _g
    env = os.environ.get("AUTOREMESHER_EXE", "")
    if env and Path(env).exists():
        return env
    exe = "autoremesher.exe" if sys.platform == "win32" else "autoremesher"
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            roots.append(Path(meipass))
        roots.append(Path(sys.executable).parent)
    # dev: this file is ui/nodes/retopo_node.py → parents[2] is the project root
    roots.append(Path(__file__).resolve().parents[2] / "vendor")
    roots += [Path.cwd(), Path.cwd().parent]
    for root in roots:
        for pat in (f"autoremesher/{exe}", f"vendor/autoremesher/{exe}", exe):
            hits = _g.glob(str(root / pat))
            if hits:
                return hits[0]
    return ""


# ── mesh I/O helpers ───────────────────────────────────────────────────────────

def _weld(mesh) -> None:
    """Collapse position-duplicate vertices in place.

    A textured GLB stores a distinct vertex for every UV-seam and every
    normal-discontinuity crossing, so the raw mesh looks riddled with open
    boundary edges (each seam reads as a hole). Remeshers then carve holes
    around those seams. Welding by position (ignoring UV/normal splits)
    restores the true, near-watertight topology the remeshers expect —
    UVs/normals are discarded anyway since retopo rebuilds them downstream.
    """
    try:
        mesh.merge_vertices(merge_tex=True, merge_norm=True)
    except TypeError:
        mesh.merge_vertices()   # older trimesh without the kwargs


def _to_obj(src: str, weld: bool = True) -> tuple[str, bool]:
    """Convert src to a temp .obj. Returns (path, is_temp).

    weld=True  : merge position-duplicate vertices — needed for *textured* GLBs
                 whose UV/normal seams explode into fake boundary edges.
    weld=False : load faithfully (process=False) so trimesh does NOT auto-merge
                 vertices. Position-welding a generated *geometry* mesh fuses
                 genuinely-distinct vertices into non-manifold edges, which makes
                 native remeshers (geogram/AutoRemesher) abort — so the
                 AutoRemesher path passes the mesh through untouched.
    """
    ext = Path(src).suffix.lower()
    # mesh_in from the 3D Generator is a fal CDN URL; trimesh cannot open one
    # ("unable to load URL with `allow_remote=False`"), so download it first.
    from services.stages import fetch
    local, fetched = fetch.ensure_local(src, ext=ext.lstrip(".") or "glb")
    if ext == ".obj":
        return local, fetched
    try:
        import trimesh
        mesh = trimesh.load(local, force="mesh", process=weld)
        if weld:
            _weld(mesh)
        tmp = tempfile.NamedTemporaryFile(suffix=".obj", delete=False, prefix="rt_in_")
        tmp.close()
        mesh.export(tmp.name)
        return tmp.name, True
    except Exception as e:
        raise RuntimeError(f"Cannot convert {ext or 'mesh'} to OBJ: {e}")
    finally:
        if fetched:
            try:
                os.unlink(local)
            except OSError:
                pass


def _to_glb(obj_path: str) -> str:
    glb = obj_path.replace(".obj", ".glb")
    try:
        import trimesh
        mesh = trimesh.load(obj_path, force="mesh")
        # Remesher OBJs carry per-face vertex normals; trimesh re-splits on them,
        # re-exploding the clean mesh into ~3× the vertices with fake boundary
        # edges. Weld by position so the exported GLB matches the remesher output.
        _weld(mesh)
        mesh.export(glb)
        return glb
    except Exception as e:
        print(f"[retopo] GLB conversion failed, returning OBJ: {e}")
        return obj_path


# ── workers ────────────────────────────────────────────────────────────────────

class _BaseWorker(QThread):
    log  = Signal(str)
    done = Signal(str)
    fail = Signal(str)

    # Native remeshers (geogram/OpenNL) print these by the *tens of thousands*
    # on non-manifold meshes. Forwarding each as a queued cross-thread signal
    # buries the GUI thread and freezes the canvas, so we collapse them to a
    # single summary line instead of emitting them.
    _NOISE_PREFIXES = ("Found repeated halfedge", "Assertion failed",
                       "File:", "Line:")

    def _wrap(self, src: str, process_fn, weld: bool = True) -> str:
        """Convert src → OBJ → process → GLB, return GLB path.

        weld is forwarded to _to_obj: pass weld=False for native remeshers that
        must receive the mesh's true (un-fused) topology.
        """
        obj_in, is_tmp = _to_obj(src, weld=weld)
        out_f = tempfile.NamedTemporaryFile(suffix=".obj", delete=False, prefix="rt_out_")
        out_f.close()
        obj_out = out_f.name
        try:
            process_fn(obj_in, obj_out)
            glb = _to_glb(obj_out)
            return glb
        finally:
            if is_tmp:
                try: os.unlink(obj_in)
                except OSError: pass

    def _run_proc(self, cmd: list[str], tool: str) -> None:
        """Run cmd, stream stdout to the log (filtered + throttled), raise on failure.

        Filtering the geogram non-manifold spam and rate-limiting emissions keeps
        a chatty/crashing subprocess from flooding — and freezing — the GUI.
        """
        import time as _time
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace")
        noise = 0
        last_emit = 0.0
        for line in proc.stdout:
            line = line.rstrip()
            if line.startswith(self._NOISE_PREFIXES):
                noise += 1
                continue
            now = _time.monotonic()
            if now - last_emit < 0.05:   # cap GUI updates at ~20 lines/sec
                continue
            last_emit = now
            self.log.emit(line)
        proc.wait()
        if noise:
            self.log.emit(
                f"({noise:,} non-manifold / assertion warnings hidden — "
                "input mesh has bad topology)")
        rc = proc.returncode
        if rc != 0:
            # ANY non-zero exit means the remesher couldn't produce a valid
            # result — whether it abort()ed on non-manifold input (SIGABRT /
            # exit 3 / negative / 0xC0000409) or exited cleanly with 1 after
            # failing to remesh. In every case the actionable advice is the
            # same: fall back to a tool that tolerates messy topology.
            aborted = rc in (3, -6) or rc < 0 or rc == 0xC0000409
            crash = " (crashed on non-manifold input)" if aborted else ""
            hint = ("\nThis mesh's topology is too messy for this tool. Try "
                    "'PyMeshLab — Quadric Decimation' or QuadriFlow, which "
                    "tolerate non-manifold / degenerate input.")
            raise RuntimeError(f"{tool} exited with code {rc}{crash}.{hint}")

    @staticmethod
    def _repair_obj(path: str) -> None:
        """In-place *non-destructive* topology cleanup for native remeshers.

        Loaded with process=False so trimesh does NOT auto-merge vertices by
        position (that fusion is what creates the non-manifold edges geogram
        aborts on). We only:
          • drop degenerate & duplicate faces, prune unreferenced vertices,
          • fill_holes — AutoRemesher's own hole-filler crashes (0xC0000409) on
            open boundaries at high target-quad counts, so we close them first,
          • make winding consistent.
        Verified: welded/auto-merged input → geogram abort; this gentle repair
        lets AutoRemesher succeed even at 300k quads.
        """
        try:
            import trimesh
            m = trimesh.load(path, force="mesh", process=False)
            m.update_faces(m.nondegenerate_faces())
            m.update_faces(m.unique_faces())
            m.remove_unreferenced_vertices()
            try:
                trimesh.repair.fill_holes(m)
            except Exception:
                pass
            try:
                trimesh.repair.fix_winding(m)
            except Exception:
                pass
            m.export(path)
        except Exception as e:
            print(f"[retopo] mesh repair skipped: {e}")


_PYMESHLAB_SCRIPT = """\
import sys, pymeshlab
obj_in, obj_out, mode, target, iters = (
    sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]))
ms = pymeshlab.MeshSet()
ms.load_new_mesh(obj_in)
if mode == "isotropic":
    ms.apply_filter("meshing_isotropic_explicit_remeshing",
                    iterations=iters, adaptive=True)
else:
    ms.apply_filter("meshing_decimation_quadric_edge_collapse",
                    targetfacenum=target, preservetopology=True)
ms.save_current_mesh(obj_out)
"""


class PyMeshLabWorker(_BaseWorker):
    def __init__(self, mesh: str, mode: str, target: int, iterations: int):
        super().__init__()
        self._mesh = mesh
        self._mode = mode        # "isotropic" | "quadric"
        self._target = target
        self._iters = iterations

    @metrics.timed("retopo.pymeshlab", attrs=("_target", "_mode", "_iters"))
    def run(self):
        import sys as _sys
        try:
            def process(obj_in, obj_out):
                # Run pymeshlab in a child process so a C++ crash cannot kill us.
                sf = tempfile.NamedTemporaryFile(
                    suffix=".py", delete=False, mode="w", prefix="pml_script_")
                sf.write(_PYMESHLAB_SCRIPT)
                sf.close()
                try:
                    self.log.emit(f"PyMeshLab ({self._mode}) …")
                    proc = subprocess.Popen(
                        [_sys.executable, sf.name,
                         obj_in, obj_out, self._mode,
                         str(self._target), str(self._iters)],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True,
                    )
                    for line in proc.stdout:
                        self.log.emit(line.rstrip())
                    proc.wait()
                    if proc.returncode != 0:
                        raise RuntimeError(
                            f"PyMeshLab subprocess exited {proc.returncode} — "
                            "check log (pymeshlab may not be installed)")
                finally:
                    try:
                        os.unlink(sf.name)
                    except OSError:
                        pass

            path = self._wrap(self._mesh, process)
            self.done.emit(path)
        except Exception as e:
            self.fail.emit(str(e))


class QuadriFlowWorker(_BaseWorker):
    def __init__(self, mesh: str, binary: str, target: int):
        super().__init__()
        self._mesh   = mesh
        self._binary = binary
        self._target = target

    @metrics.timed("retopo.quadriflow", attrs=("_target",))
    def run(self):
        try:
            def process(obj_in, obj_out):
                self.log.emit(f"QuadriFlow → {self._target} faces…")
                cmd = [self._binary, "-i", obj_in, "-o", obj_out, "-f", str(self._target)]
                self._run_proc(cmd, "QuadriFlow")

            path = self._wrap(self._mesh, process)
            self.done.emit(path)
        except Exception as e:
            self.fail.emit(str(e))


class InstantMeshesWorker(_BaseWorker):
    def __init__(self, mesh: str, binary: str, target: int):
        super().__init__()
        self._mesh   = mesh
        self._binary = binary
        self._target = target

    @metrics.timed("retopo.instantmeshes", attrs=("_target",))
    def run(self):
        try:
            def process(obj_in, obj_out):
                self.log.emit(f"Instant Meshes → {self._target} faces…")
                cmd = [self._binary, obj_in,
                       "--output", obj_out,
                       "--faces", str(self._target)]
                self._run_proc(cmd, "Instant Meshes")

            path = self._wrap(self._mesh, process)
            self.done.emit(path)
        except Exception as e:
            self.fail.emit(str(e))


class AutoRemesherWorker(_BaseWorker):
    """huxingyi/autoremesher — automatic quad-dominant remeshing via CLI.

    Note: --target-quads counts quads (not triangular faces), so the
    "Target faces" spinbox value is treated as a target quad count here.
    """
    def __init__(self, mesh: str, binary: str, target: int):
        super().__init__()
        self._mesh   = mesh
        self._binary = binary
        self._target = target

    @metrics.timed("retopo.autoremesher", attrs=("_target",))
    def run(self):
        try:
            def process(obj_in, obj_out):
                self.log.emit(f"AutoRemesher → {self._target} quads…")
                # R&D: pure passthrough — no weld, no repair. The mesh reaches
                # AutoRemesher exactly as Trellis produced it (only the
                # unavoidable GLB→OBJ format conversion sits in between). This
                # tests AutoRemesher directly against the raw generated mesh.
                cmd = [self._binary,
                       "--input", obj_in,
                       "--output", obj_out,
                       "--target-quads", str(self._target)]
                self._run_proc(cmd, "AutoRemesher")

            # weld=False: faithful (process=False) GLB→OBJ, no vertex fusion.
            path = self._wrap(self._mesh, process, weld=False)
            self.done.emit(path)
        except Exception as e:
            self.fail.emit(str(e))


class HythonWorker(_BaseWorker):
    """Thin delegation to HoudiniRetopNode's worker logic."""
    def __init__(self, mesh: str, hython: str, target: int, mode: str):
        super().__init__()
        self._mesh   = mesh
        self._hython = hython
        self._target = target
        self._mode   = mode

    def run(self):
        from ui.nodes.houdini_retopo_node import HoudiniRetopWorker
        w = HoudiniRetopWorker(self._hython, self._mesh, self._target, self._mode)
        w.log.connect(self.log)
        w.done.connect(self.done)
        w.fail.connect(self.fail)
        w.run()   # blocking — we're already in a thread


class _AvailabilityCombo(QComboBox):
    """A combo that re-checks what it offers each time it is opened.

    Availability is not fixed at construction: the user points a panel at
    quadriflow.exe and that algorithm becomes runnable a second later. Doing it
    on showPopup means the list is correct at the one moment a human reads it,
    without wiring a signal out of every panel's file picker.
    """

    def __init__(self, refresh):
        super().__init__()
        self._refresh = refresh

    def showPopup(self):
        try:
            self._refresh()
        except Exception:
            # A combo that will not open is worse than one that is out of date.
            pass
        super().showPopup()


# ── param panels (one per algo) ────────────────────────────────────────────────

def _row(label: str, widget) -> QHBoxLayout:
    row = QHBoxLayout()
    row.addWidget(QLabel(label))
    row.addWidget(widget, 1)
    return row


class _PyMeshLabPanel(QWidget):
    def __init__(self):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        self.mode = QComboBox()
        self.mode.addItems(["Isotropic remesh", "Quadric decimation"])
        lay.addLayout(_row("Mode:", self.mode))

        self.target = QSpinBox()
        self.target.setRange(100, 2_000_000)
        self.target.setValue(5_000)
        self.target.setSingleStep(1_000)
        lay.addLayout(_row("Target faces:", self.target))

        self.iters = QSpinBox()
        self.iters.setRange(1, 20)
        self.iters.setValue(3)
        lay.addLayout(_row("Iterations:", self.iters))


class _BinaryPanel(QWidget):
    def __init__(self, label: str):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        bin_row = QHBoxLayout()
        self.bin_label = QLabel("No binary selected")
        self.bin_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        bin_row.addWidget(self.bin_label, 1)
        self.bin_btn = QPushButton(label)
        self.bin_btn.setFixedWidth(100)
        bin_row.addWidget(self.bin_btn)
        lay.addLayout(bin_row)

        self.target = QSpinBox()
        self.target.setRange(100, 2_000_000)
        self.target.setValue(5_000)
        self.target.setSingleStep(1_000)
        lay.addLayout(_row("Target faces:", self.target))

        self._binary = ""
        self.bin_btn.clicked.connect(self._pick)

    def _pick(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select binary", "", "Executables (*.exe *);;All files (*)")
        if path:
            self.set_binary(path)

    def set_binary(self, path: str):
        """Pre-fill the binary path (used for auto-detected bundled tools)."""
        self._binary = path
        self.bin_label.setText(Path(path).name)
        self.bin_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

    def binary(self) -> str:
        return self._binary


class _HythonPanel(QWidget):
    def __init__(self):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        hy_row = QHBoxLayout()
        self.hy_label = QLabel("hython not set")
        self.hy_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        hy_row.addWidget(self.hy_label, 1)
        self.hy_btn = QPushButton("🐍 hython")
        self.hy_btn.setFixedWidth(80)
        hy_row.addWidget(self.hy_btn)
        lay.addLayout(hy_row)

        self.sop = QComboBox()
        self.sop.addItems(["Quad Remesh", "Remesh (triangles)"])
        lay.addLayout(_row("SOP:", self.sop))

        self.target = QSpinBox()
        self.target.setRange(100, 2_000_000)
        self.target.setValue(5_000)
        self.target.setSingleStep(1_000)
        lay.addLayout(_row("Target polys:", self.target))

        self._hython = ""
        self.hy_btn.clicked.connect(self._pick)

    def _pick(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select hython", "",
            "Executables (*.exe hython hython3);;All files (*)")
        if path:
            self._hython = path
            self.hy_label.setText(Path(path).name)
            self.hy_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

    def hython(self) -> str:
        return self._hython


class _BlenderPanel(QWidget):
    """Blender's own remeshers. No binary to hunt for — it is already resolved.

    Serves both modes: target faces is what QuadriFlow works in (and it works in
    *quads*, so a 2,000 target lands as ~4,000 triangles once glTF triangulates
    on export), voxel size is what the voxel rebuild works in.
    """

    def __init__(self):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        row = QHBoxLayout()
        self.bl_label = QLabel("Blender not found")
        self.bl_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        row.addWidget(self.bl_label, 1)
        self.bl_btn = QPushButton("📂 blender")
        self.bl_btn.setFixedWidth(90)
        row.addWidget(self.bl_btn)
        lay.addLayout(row)

        self.target = QSpinBox()
        self.target.setRange(100, 2_000_000)
        self.target.setValue(20_000)
        self.target.setSingleStep(1_000)
        lay.addLayout(_row("Target quads:", self.target))

        self.preserve_sharp = QComboBox()
        self.preserve_sharp.addItems(["Smooth (organic)", "Preserve sharp edges"])
        lay.addLayout(_row("Creases:", self.preserve_sharp))

        self.voxel = QDoubleSpinBox()
        self.voxel.setDecimals(4)
        self.voxel.setRange(0.0001, 10.0)
        self.voxel.setSingleStep(0.005)
        self.voxel.setValue(0.02)
        lay.addLayout(_row("Voxel size:", self.voxel))

        # Found the same way the FBX stage finds it, so pointing that node at a
        # build makes this work too — and a git build via BLENDER_EXE is enough.
        self._blender = ""
        try:
            from services.stages.glb_to_fbx import resolve_blender
            self.set_blender(resolve_blender())
        except Exception:
            pass
        self.bl_btn.clicked.connect(self._pick)

    def _pick(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select blender", "", "Executables (*.exe blender);;All files (*)")
        if path:
            self.set_blender(path)
            from config import save_env_key
            save_env_key("BLENDER_EXE", path)

    def set_blender(self, path: str):
        if not path:
            return
        self._blender = path
        self.bl_label.setText(Path(path).name)
        self.bl_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

    def blender(self) -> str:
        return self._blender


class BlenderRemeshWorker(_BaseWorker):
    """Blender remesh in a subprocess — it reads and writes GLB itself.

    Not routed through _wrap/_to_obj like the binary remeshers: Blender imports
    GLB natively, so the OBJ round trip would only cost precision and the weld
    that _to_obj does is Blender's job anyway.
    """

    def __init__(self, mesh: str, mode: str, blender: str, target: int,
                 preserve_sharp: bool, voxel_size: float):
        super().__init__()
        self._mesh, self._mode, self._blender = mesh, mode, blender
        self._target, self._sharp, self._voxel = target, preserve_sharp, voxel_size

    def run(self):
        try:
            from services.stages import blender_remesh, fetch
            local, fetched = fetch.ensure_local(
                self._mesh, ext=Path(self._mesh).suffix.lstrip(".") or "glb")
            try:
                out = blender_remesh.run(
                    local, mode=self._mode, blender=self._blender,
                    target_faces=self._target, preserve_sharp=self._sharp,
                    smooth_normals=not self._sharp,
                    voxel_size=self._voxel, log=self.log.emit)
            finally:
                if fetched:
                    try:
                        os.unlink(local)
                    except OSError:
                        pass
            self.done.emit(out)
        except Exception as exc:
            self.fail.emit(str(exc))


class _RouterThread(QThread):
    """Measure the mesh and pick an algorithm, off the GUI thread.

    Off-thread because measuring loads the geometry: a second on a 500k-face GLB,
    which is a second of frozen window if done inline.
    """

    ready = Signal(object, object)     # (Features | None, Choice | None)
    fail = Signal(str)

    def __init__(self, mesh: str, avail: dict, parent=None):
        super().__init__(parent)
        self._mesh, self._avail = mesh, avail

    def run(self):
        try:
            from services import mesh_features, retopo_router
            from services.stages import fetch
            local, fetched = fetch.ensure_local(
                self._mesh, ext=Path(self._mesh).suffix.lstrip(".") or "glb")
            try:
                feats = mesh_features.read(local)
            finally:
                if fetched:
                    try:
                        os.unlink(local)
                    except OSError:
                        pass
            self.ready.emit(feats, retopo_router.choose(feats, self._avail))
        except Exception as exc:
            self.fail.emit(str(exc))


# ── main widget ────────────────────────────────────────────────────────────────

class RetopoWidget(QWidget):
    retopo_done = Signal(str)

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # algorithm selector, with the router beside it
        layout.addWidget(QLabel("Algorithm:"))
        algo_row = QHBoxLayout()
        algo_row.setSpacing(4)
        self.algo_combo = _AvailabilityCombo(
            lambda: self._refresh_algo_availability())
        self.algo_combo.addItems(ALGOS)
        algo_row.addWidget(self.algo_combo, 1)
        # Six algorithms is six ways to be wrong for anyone who has not read each
        # remesher's failure modes. This measures the mesh and picks, and says why
        # — advisory, so the combo stays yours to override.
        self.suggest_btn = QPushButton("Suggest")
        self.suggest_btn.setFixedWidth(70)
        self.suggest_btn.setToolTip(
            "Measure the input mesh and choose an algorithm for it")
        self.suggest_btn.clicked.connect(self.suggest)
        algo_row.addWidget(self.suggest_btn)
        layout.addLayout(algo_row)

        self.route_label = QLabel("")
        self.route_label.setWordWrap(True)
        self.route_label.setVisible(False)
        layout.addWidget(self.route_label)

        # stacked param panels — one per algo
        self.stack = QStackedWidget()
        self._pymesh_panel  = _PyMeshLabPanel()
        self._qf_panel      = _BinaryPanel("📂 quadriflow")
        self._im_panel      = _BinaryPanel("📂 inst.meshes")
        self._ar_panel      = _BinaryPanel("📂 autoremesher")
        self._hython_panel  = _HythonPanel()
        self._blender_panel = _BlenderPanel()

        for panel in (self._pymesh_panel, self._qf_panel,
                      self._im_panel, self._ar_panel, self._hython_panel,
                      self._blender_panel):
            self.stack.addWidget(panel)
        layout.addWidget(self.stack)

        # AutoRemesher ships bundled (frozen) or vendored (dev) — pre-fill it so
        # the user doesn't have to browse for the exe like QuadriFlow/Inst.Meshes.
        _ar_exe = _detect_autoremesher()
        if _ar_exe:
            self._ar_panel.set_binary(_ar_exe)

        # run button
        self.btn = QPushButton("🔺 Retopo")
        self.btn.setObjectName("generateBtn")
        self.btn.setMinimumHeight(32)
        layout.addWidget(self.btn)

        # progress + status + log
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setVisible(False)
        layout.addWidget(self.bar)

        self.status = QLabel("")
        self.status.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        # Bound the document — a crashing remesher can spew tens of thousands of
        # lines; an unbounded doc makes every append (and its in-scene repaint)
        # progressively slower and freezes the canvas.

        # No Save button here: writing is the Write node's job now, so a
        # mesh leaves by its output port. See ui/nodes/write_node.py.

        self._mesh_in = ""
        self._worker: QThread | None = None
        self._workers: list[QThread] = []   # keep refs; prevents GC while running

        # algo 0 = PyMeshLab (page 0)
        # algo 1 = PyMeshLab Quadric (also page 0, mode driven by combo inside panel)
        # algo 2 = QuadriFlow (page 1)
        # algo 3 = Instant Meshes (page 2)
        # algo 4 = AutoRemesher (page 3)
        # algo 5 = Houdini (page 4)
        # Both Blender modes share one panel, so they share its page.
        self._page_map = [0, 0, 1, 2, 3, 4, 5, 5]
        self.algo_combo.currentIndexChanged.connect(
            lambda i: self.stack.setCurrentIndex(self._page_map[i]))

        self.btn.clicked.connect(self._run)

        # Now that the panels exist, say which algorithms this machine can run —
        # and move off the default if it is not one of them. See
        # _refresh_algo_availability for why that matters on a packaged build.
        self._refresh_algo_availability(pick_available=True)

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

    # ── router ────────────────────────────────────────────────────────────────

    def _refresh_algo_availability(self, pick_available: bool = False) -> None:
        """Grey out the algorithms this machine cannot run.

        The list is fixed and ordered — ROUTER_TO_INDEX, self._page_map, every
        saved graph and ui/pipeline.py all refer to positions — so entries are
        disabled and annotated in place, never removed or reordered.

        Not cosmetic. The router already refuses to *recommend* something that
        cannot start, but the combo offered all eight regardless, and two of them
        bite hard when picked blind: retopo_router.available() does not offer
        PyMeshLab in a frozen build at all, because pymeshlab is not bundled and
        the worker imports it in a child process spawned from sys.executable —
        which for a frozen build is the app, so choosing it relaunches AIGenesis
        instead of remeshing. PyMeshLab is also ALGOS[0], the default nobody
        chose, and the batch runner reads this same combo's index, so on a
        packaged build a batch inherited it too. Hence pick_available at
        construction: a default that cannot run is not a choice, it is a trap.

        A user's explicit selection is never overridden — see the "the combo
        stays yours to override" note beside Suggest. Only the untouched default
        moves.
        """
        avail = self._router_available()
        runnable = {ROUTER_TO_INDEX[name] for name in avail
                    if name in ROUTER_TO_INDEX}
        model = self.algo_combo.model()
        for i, label in enumerate(ALGOS):
            ok = i in runnable
            item = model.item(i) if hasattr(model, "item") else None
            if item is not None:
                item.setEnabled(ok)
                item.setToolTip("" if ok else
                                "Not available here — point the panel below at "
                                "the binary, or install it")
            self.algo_combo.setItemText(i, label if ok else f"{label}  ·  unavailable")
        if pick_available and runnable and self.algo_combo.currentIndex() not in runnable:
            self.algo_combo.setCurrentIndex(min(runnable))

    def _router_available(self) -> dict:
        """What this node could actually run right now.

        Read off the panels rather than the environment: a binary the user has
        pointed at is available even if nothing would have detected it, and one
        they have not is not available however installed it might be.
        """
        from services import retopo_router as rr
        return rr.available(
            blender=self._blender_panel.blender(),
            autoremesher=self._ar_panel.binary(),
            quadriflow=self._qf_panel.binary(),
            instant_meshes=self._im_panel.binary(),
            hython=self._hython_panel.hython(),
        )

    def suggest(self):
        """Measure the input mesh, pick an algorithm, and apply it."""
        if not self._mesh_in:
            self._say_route("Connect a mesh first — there is nothing to measure.",
                            warn=True)
            return
        if getattr(self, "_router_thread", None) is not None:
            return
        avail = self._router_available()
        if not avail:
            self._say_route("Nothing to route to — no remesher is configured.",
                            warn=True)
            return
        self.suggest_btn.setEnabled(False)
        self._say_route("Measuring the mesh…")
        th = _RouterThread(self._mesh_in, avail, self)
        th.ready.connect(self._on_route, Qt.ConnectionType.QueuedConnection)
        th.fail.connect(
            lambda err: self._say_route(f"Could not measure it — {err}", warn=True),
            Qt.ConnectionType.QueuedConnection)
        th.finished.connect(self._release_router, Qt.ConnectionType.QueuedConnection)
        self._router_thread = th
        th.start()

    def _release_router(self):
        th, self._router_thread = getattr(self, "_router_thread", None), None
        self.suggest_btn.setEnabled(True)
        if th is not None:
            th.wait()

    def _on_route(self, feats, choice):
        """Apply the recommendation, and log the argument for it."""
        if feats is None or choice is None or not choice.ok:
            self._say_route(choice.reason if choice is not None else "no result",
                            warn=True)
            return
        idx = ROUTER_TO_INDEX.get(choice.algo, -1)
        if idx < 0:
            self._say_route(f"Router picked {choice.algo}, which this node "
                            f"cannot run.", warn=True)
            return
        self.algo_combo.setCurrentIndex(idx)
        for panel in (self._pymesh_panel, self._qf_panel, self._im_panel,
                      self._ar_panel, self._hython_panel, self._blender_panel):
            if hasattr(panel, "target"):
                panel.target.setValue(choice.target_faces)
        if idx == 6:
            self._blender_panel.preserve_sharp.setCurrentIndex(
                1 if choice.params.get("preserve_sharp") else 0)
        if idx == 7 and "voxel_size" in choice.params:
            self._blender_panel.voxel.setValue(float(choice.params["voxel_size"]))
        self._say_route(f"{choice.algo} — {choice.reason}")
        self.append_log(f"Router: {feats.summary()}")
        for line in choice.lines():
            self.append_log(f"  {line}")

    def _say_route(self, msg: str, warn: bool = False):
        self.route_label.setText(msg)
        self.route_label.setStyleSheet(
            f"color:{'#d9a54c' if warn else '#6fbf73'};font-size:10px;")
        self.route_label.setVisible(True)

    def _run(self):
        if not self._mesh_in:
            self.status.setText("No input mesh connected.")
            return

        idx = self.algo_combo.currentIndex()
        worker: QThread

        if idx in (0, 1):
            p = self._pymesh_panel
            mode = "isotropic" if p.mode.currentIndex() == 0 else "quadric"
            worker = PyMeshLabWorker(self._mesh_in, mode,
                                     p.target.value(), p.iters.value())
        elif idx == 2:
            p = self._qf_panel
            if not p.binary():
                self.status.setText("Select QuadriFlow binary first.")
                return
            worker = QuadriFlowWorker(self._mesh_in, p.binary(), p.target.value())
        elif idx == 3:
            p = self._im_panel
            if not p.binary():
                self.status.setText("Select Instant Meshes binary first.")
                return
            worker = InstantMeshesWorker(self._mesh_in, p.binary(), p.target.value())
        elif idx == 4:
            p = self._ar_panel
            if not p.binary():
                self.status.setText("Select AutoRemesher binary first.")
                return
            worker = AutoRemesherWorker(self._mesh_in, p.binary(), p.target.value())
        elif idx == 5:
            p = self._hython_panel
            if not p.hython():
                self.status.setText("Select hython first.")
                return
            mode = "quadremesh" if p.sop.currentIndex() == 0 else "remesh"
            worker = HythonWorker(self._mesh_in, p.hython(),
                                  p.target.value(), mode)
        else:
            p = self._blender_panel
            if not p.blender():
                self.status.setText("Blender not found — pick blender.exe.")
                return
            worker = BlenderRemeshWorker(
                self._mesh_in,
                "quadriflow" if idx == 6 else "voxel",
                p.blender(), p.target.value(),
                p.preserve_sharp.currentIndex() == 1, p.voxel.value())

        self._worker = worker
        self._workers.append(worker)
        _Q = Qt.ConnectionType.QueuedConnection
        worker.log.connect(self.append_log, _Q)
        worker.done.connect(self._on_done, _Q)
        worker.fail.connect(self._on_fail, _Q)
        worker.finished.connect(lambda w=worker: self._workers.remove(w) if w in self._workers else None, _Q)

        self.btn.setEnabled(False)
        self.bar.setVisible(True)
        self.status.setText("Running…")
        worker.start()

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

class RetopoNode(Node):
    W = 300

    def __init__(self):
        super().__init__("Retopo", "#1a3a2a")

        self._widget = RetopoWidget()
        self.set_content(self._widget)

        self.port_glb_in   = self.add_input("glb_in")
        self.port_mesh_in  = self.add_input("mesh_in")
        self.port_mesh_out = self.add_output("mesh_out")

        self.port_glb_in.on_value_changed  = self._widget.set_mesh_in
        self.port_mesh_in.on_value_changed = self._widget.set_mesh_in
        self._widget.retopo_done.connect(self.port_mesh_out.set_value)
