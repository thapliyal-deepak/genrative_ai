"""fal.ai Generate node — image → 3D model via a hosted fal model.

The call itself lives in services/stages/fal_generate.py (plain function, no Qt),
so a batch runner or a farm task can generate without a canvas. What is left here
is the node: the API-key field, the result/download widgets, and the QThread
below that keeps the call off the GUI thread.
"""
from __future__ import annotations
import json
import shutil
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton,
    QLabel, QLineEdit, QTextEdit, QProgressBar,
    QFileDialog,
)
from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QApplication
from ui.node import Node
from ui.log_panel import mirror as _mirror
from services.stages import fal_generate as stage
from services.stages import fetch


# ── worker ────────────────────────────────────────────────────────────────────

class FalWorker(QThread):
    """Runs the fal stage on a thread and re-emits its output as signals.

    Deliberately thin — see services.stages.fal_generate for the actual call and
    for the response-shape handling.
    """

    log    = Signal(str)            # progress log line
    done   = Signal(str, str, str)  # (model_url, format, JSON dict of alt URLs)
    maps   = Signal(str)            # JSON dict of PBR map URLs (may be "{}")
    failed = Signal(str)            # error message

    def __init__(self, image_url: str, model_id: str, api_key: str = "",
                 extra_args: dict | None = None):
        super().__init__()
        self.image_url  = image_url
        self.model_id   = model_id
        self.extra_args = extra_args or {}
        self.api_key    = api_key

    def run(self):
        try:
            gen = stage.run(self.image_url, model_id=self.model_id,
                            api_key=self.api_key, extra_args=self.extra_args,
                            log=self.log.emit)
        except Exception as e:
            self.failed.emit(str(e))
            return
        # done before maps: the node wires model_url downstream first, so a
        # viewer starts loading the mesh while the map ports fill in.
        self.done.emit(gen.model_url, gen.fmt, json.dumps(gen.alt_urls))
        self.maps.emit(json.dumps(gen.maps))


def _split_attrs(raw: str) -> tuple[dict, dict]:
    """Split the Model Selector's JSON into (fal arguments, app settings).

    The panel nests its own settings under "_client" precisely so they can be
    lifted back out here — left in place they would be submitted as part of the
    request body, and fal answers an argument the model does not declare with a
    422. Both the interactive path and pipeline._snap_fal go through this.
    """
    try:
        attrs = json.loads(raw or "{}") or {}
    except (json.JSONDecodeError, TypeError):
        return {}, {}
    if not isinstance(attrs, dict):
        return {}, {}
    client = attrs.pop("_client", None)
    return attrs, client if isinstance(client, dict) else {}


def _save_mesh(src: str, src_fmt: str, dest: str, dest_fmt: str,
               alt_urls: dict[str, str] | None = None) -> bool:
    """Write the mesh to dest in dest_fmt. True if it came straight from fal.

    A model that exported dest_fmt itself wins over any conversion: Meshy runs
    one job and returns the mesh in six formats, so its OBJ is a download rather
    than a trimesh round-trip that flattens the scene and drops the materials.
    """
    native = (alt_urls or {}).get(dest_fmt)
    if native:
        fetch.run(native, dest=dest)
        return True

    # local_path() answers "is this already on disk" for a plain path or a
    # file:// URL; anything else is fetched to a temp file we own and delete.
    local_src = fetch.local_path(src)
    tmp_to_delete = None
    if not local_src:
        local_src = fetch.run(src, ext=src_fmt)
        tmp_to_delete = local_src

    try:
        if src_fmt == dest_fmt:
            shutil.copy2(local_src, dest)
        else:
            import trimesh
            trimesh.load(local_src, force="mesh").export(dest)
    finally:
        if tmp_to_delete:
            try:
                Path(tmp_to_delete).unlink()
            except OSError:
                pass
    return False


class GenerateWidget(QWidget):
    model_ready = Signal(str)    # model_url — main-thread safe delivery to viewer
    maps_ready  = Signal(str)    # JSON dict of PBR map URLs

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        layout.addWidget(QLabel("fal.ai API key:"))
        self.key_input = QLineEdit()
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_input.setPlaceholderText("id:secret (or set FAL_KEY in .env)")
        # Pre-fill from the environment so the batch runner, which snapshots this
        # field, sees the same key a manual run would use.
        self.key_input.setText(stage.resolve_key())
        layout.addWidget(self.key_input)

        # Generate + Log toggle on the same row
        btn_row = QHBoxLayout()
        btn_row.setSpacing(4)
        self.btn = QPushButton("⚡  Generate 3D")
        self.btn.setObjectName("generateBtn")
        self.btn.setMinimumHeight(32)
        btn_row.addWidget(self.btn, 1)
        layout.addLayout(btn_row)

        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setVisible(False)
        layout.addWidget(self.bar)

        self.status = QLabel("")
        self.status.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)


        # Download row. The format is chosen on the Model Selector rather than
        # here: which formats are even on offer depends on the model, and this
        # node does not know which one is wired to it until a result arrives.
        dl_row = QHBoxLayout()
        self.dl_btn = QPushButton("⬇ Download")
        self.dl_btn.setEnabled(False)
        dl_row.addWidget(self.dl_btn, 1)
        layout.addLayout(dl_row)

        self._result_url = ""
        self._result_fmt = ""
        self._alt_urls: dict[str, str] = {}
        self._save_fmt  = "glb"
        self.dl_btn.clicked.connect(self._on_download)

    def set_result(self, url: str, fmt: str, alt_urls: dict[str, str]):
        self._result_url = url
        self._result_fmt = fmt.lower()
        self._alt_urls   = {k.lower(): v for k, v in (alt_urls or {}).items()}
        self.dl_btn.setEnabled(True)
        self._sync_button()

    def set_save_format(self, fmt: str):
        """Follow the Save Format setting on the connected Model Selector."""
        self._save_fmt = (fmt or "glb").lower()
        self._sync_button()

    def _sync_button(self):
        """Name the format on the button, and say when it is fal's own export."""
        fmt = self._save_fmt
        native = fmt in self._alt_urls and fmt != self._result_fmt
        self.dl_btn.setText(
            f"⬇ Download {fmt.upper()}" + ("  (native)" if native else ""))

    def _on_download(self):
        fmt = self._save_fmt
        dest, _ = QFileDialog.getSaveFileName(
            self, "Save mesh", f"model.{fmt}",
            f"{fmt.upper()} files (*.{fmt});;All files (*)")
        if not dest:
            return
        QApplication.setOverrideCursor(QCursor(Qt.CursorShape.WaitCursor))
        try:
            native = _save_mesh(self._result_url, self._result_fmt, dest, fmt,
                                self._alt_urls)
            note = ""
            if native and fmt not in ("glb", "gltf", "usdz"):
                # OBJ and FBX come off the CDN as geometry alone — the maps are
                # separate files under texture_urls, already on the map ports.
                note = " (textures are on the map ports)"
            self.set_status(f"Saved: {Path(dest).name}{note}", "#6fbf73")
        except Exception as e:
            self.set_status(f"Save error: {str(e)[:60]}", "#e0675f")
        finally:
            QApplication.restoreOverrideCursor()

    def set_running(self, running: bool):
        self.btn.setEnabled(not running)
        self.bar.setVisible(running)

    def append_log(self, msg: str):
        # Mirror into the shared activity log under the canvas so progress is
        # visible without hunting for this node on the graph.
        _mirror(self, msg)

    def set_status(self, msg: str, color: str = "#6b6d75"):
        self.status.setText(msg)
        self.status.setStyleSheet(f"color:{color};font-size:10px;")

    @Slot(str)
    def _on_log_status(self, msg: str):
        self.set_status(msg[:70], "#6aa9e8")


class GenerateNode(Node):
    def __init__(self):
        super().__init__("3D Generator", "#064e3b")

        self._widget = GenerateWidget()
        self.set_content(self._widget)

        # ── inputs ────────────────────────────────────────────────────────────
        self.port_asset_id = self.add_input("asset_id")
        self.port_thumb    = self.add_input("thumb_url")
        self.port_model_id = self.add_input("model_id")
        self.port_attrs    = self.add_input("attrs")
        # The Save Format setting rides in on the same wire as the fal arguments,
        # so the Download button follows the Model Selector without a second port.
        self.port_attrs.on_value_changed = self._on_attrs

        # ── outputs ───────────────────────────────────────────────────────────
        self.port_model_url  = self.add_output("model_url")
        self.port_format     = self.add_output("format")
        # PBR map ports — populated when the model returns separate texture files
        # (Meshy with enable_pbr=true, Rodin with material=PBR/All).
        # For models that bake PBR into the GLB these ports stay empty.
        self.port_base_color = self.add_output("base_color")
        self.port_normal     = self.add_output("normal_map")
        self.port_roughness  = self.add_output("roughness")
        self.port_metallic   = self.add_output("metallic")

        self._worker: FalWorker | None = None
        # Every worker started by this node, held until it finishes. A
        # QThread collected while still running takes the process down.
        self._workers: list[FalWorker] = []
        self._widget.btn.clicked.connect(self._generate)

    def _generate(self):
        thumb_url = self.port_thumb.value or ""
        model_id  = self.port_model_id.value or ""

        if not thumb_url:
            self._widget.set_status("Connect an Asset Picker and select an asset.", "#e0675f")
            return
        if not model_id:
            self._widget.set_status("Connect a Model Selector node.", "#e0675f")
            return

        api_key = self._widget.key_input.text().strip()
        if api_key:
            # Persist the key to .env immediately so it survives restarts and is
            # available to all code paths without threading it through arguments.
            from config import save_env_key
            save_env_key("FAL_KEY", api_key)

        extra_args, _ = _split_attrs(self.port_attrs.value)

        self._widget.set_running(True)
        self._widget.set_status("Queued…", "#d9a54c")

        if self._worker is not None and self._worker.isRunning():
            self._widget.set_status(
                "A generation is already running on this node.", "#d9a54c")
            self._widget.set_running(True)
            return

        worker = FalWorker(thumb_url, model_id, api_key, extra_args=extra_args)
        _Q = Qt.ConnectionType.QueuedConnection
        worker.log.connect(self._widget.append_log, _Q)
        worker.log.connect(self._widget._on_log_status, _Q)
        worker.done.connect(self._on_done, _Q)
        worker.maps.connect(self._on_maps, _Q)
        worker.failed.connect(self._on_fail, _Q)
        # Held until finished(), then wait()ed before the reference goes. done
        # and failed are emitted from *inside* run(), so releasing the worker
        # there drops the last reference to a QThread that has not returned yet
        # — Qt answers that with qFatal("QThread: Destroyed while thread is
        # still running"), which Windows reports as 0xc0000409 with no Python
        # traceback. Observed after a Meshy generation completed successfully.
        worker.finished.connect(lambda w=worker: self._release(w), _Q)
        self._workers.append(worker)
        self._worker = worker
        worker.start()

    def _release(self, worker: "FalWorker"):
        """Drop a finished worker, only once run() has actually returned."""
        worker.wait()
        if worker in self._workers:
            self._workers.remove(worker)
        if self._worker is worker:
            self._worker = None

    def _on_attrs(self, raw: str):
        _, client = _split_attrs(raw)
        self._widget.set_save_format(client.get("save_format", "glb"))

    def _on_done(self, url: str, fmt: str, alt_json: str):
        print(f"[Generate] done: {url[:80]}")
        try:
            alt_urls = json.loads(alt_json or "{}") or {}
        except (json.JSONDecodeError, TypeError):
            alt_urls = {}
        self._widget.set_running(False)
        self._widget.set_status(f"Done ✓  ({fmt.upper()})", "#6fbf73")
        self._widget.set_result(url, fmt, alt_urls)
        self._widget.model_ready.emit(url)
        self.port_model_url.set_value(url)
        self.port_format.set_value(fmt)

    def _on_maps(self, maps_json: str):
        try:
            maps = json.loads(maps_json)
        except Exception:
            return
        if not maps:
            return

        port_map = {
            "base_color": self.port_base_color,
            "normal":     self.port_normal,
            "roughness":  self.port_roughness,
            "metallic":   self.port_metallic,
        }
        for key, port in port_map.items():
            url = maps.get(key, "")
            if url:
                port.set_value(url)

        # Update status to reflect PBR availability
        found = [k for k in port_map if maps.get(k)]
        if found:
            self._widget.set_status(
                f"Done ✓  + PBR: {', '.join(found)}", "#6fbf73"
            )

    def _on_fail(self, err: str):
        self._widget.set_running(False)
        self._widget.set_status(err, "#e0675f")
