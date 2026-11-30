from __future__ import annotations
import json, sys, time, tempfile, os, uuid, urllib.request, urllib.parse, urllib.error
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton,
    QLabel, QLineEdit, QTextEdit, QProgressBar, QFileDialog,
    QComboBox, QApplication, QCheckBox,
)
from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtGui import QCursor

from ui.node import Node, keep_until_finished
from ui.log_panel import mirror as _mirror
from services import metrics

# What Trellis2ExportMesh's file_format dropdown can produce, as asked of a
# running server (/object_info/Trellis2ExportMesh). endswith() takes a tuple.
MESH_EXTS = (".glb", ".gltf", ".obj", ".ply", ".stl", ".3mf", ".dae")

# Fully initialise PIL and its format plugins on the main thread at import time.
# ComfyUIWorker._split_turnaround() calls Image.open() from a background QThread;
# in a frozen PyInstaller build a first-time lazy plugin import from a worker
# thread races the archive importer during GC and crashes the process (Windows
# fatal exception 0x80000003). Pre-loading here makes those open() calls safe.
try:
    from PIL import Image as _PILImage
    _PILImage.init()
except Exception:
    pass


# ── Worker ────────────────────────────────────────────────────────────────────

class ComfyUIWorker(QThread):
    log          = Signal(str)
    progress     = Signal(int, int)   # value, max
    done         = Signal(str)        # textured GLB local path
    done_white   = Signal(str)        # white-mesh GLB local path
    done_refined = Signal(str)        # refined GLB local path
    done_basecolor = Signal(str)      # base-color texture local path
    done_mr      = Signal(str)        # metallic-roughness texture local path
    failed       = Signal(str)

    def __init__(self, comfy_url: str, workflow_path: str,
                 image_url: str, asset_name: str,
                 front_node: int, back_node: int,
                 left_node: int, right_node: int,
                 name_node_id: int,
                 front_path: str = "", back_path: str = "",
                 left_path: str  = "", right_path: str = "",
                 output_dir: str = "",
                 split_views: bool = True,
                 startup_wait: bool = False,
                 comfy_proc=None):
        super().__init__()
        self._comfy_url     = comfy_url.rstrip("/")
        self._workflow_path = workflow_path
        self._image_url     = image_url
        self._asset_name    = asset_name
        self._front_node    = front_node
        self._back_node     = back_node
        self._left_node     = left_node
        self._right_node    = right_node
        self._name_node_id  = name_node_id
        self._front_path    = front_path
        self._back_path     = back_path
        self._left_path     = left_path
        self._right_path    = right_path
        self._output_dir    = output_dir
        # False when the input is one pose rather than a 4-strip turnaround sheet:
        # slicing a single pose into quarters sends four slivers of it to the
        # model, which is worse than useless.
        self._split_views   = split_views
        self._startup_wait  = startup_wait
        self._comfy_proc    = comfy_proc   # Popen ref for crash detection

    # ── helpers ───────────────────────────────────────────────────────────────

    def _get(self, path: str) -> dict | list:
        req = urllib.request.Request(f"{self._comfy_url}{path}")
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read().decode())

    def _post_json(self, path: str, body: dict) -> dict:
        data = json.dumps(body).encode()
        req = urllib.request.Request(
            f"{self._comfy_url}{path}", data=data,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            raise RuntimeError(f"ComfyUI {e.code}: {detail[:400]}")

    def _upload_image(self, image_data: bytes, filename: str) -> str:
        # Detect actual format from magic bytes so content-type and extension are correct
        # for PNG/WebP local files (especially when Pillow fallback skips conversion).
        if image_data[:8] == b'\x89PNG\r\n\x1a\n':
            content_type, ext = "image/png", "png"
        elif image_data[:4] == b'RIFF' and image_data[8:12] == b'WEBP':
            content_type, ext = "image/webp", "webp"
        else:
            content_type, ext = "image/jpeg", "jpg"

        ascii_stem = "".join(
            c if (c.isascii() and (c.isalnum() or c in "-_")) else "_"
            for c in Path(filename).stem
        ).strip("_") or "image"
        safe = f"{ascii_stem}.{ext}".encode("ascii")
        boundary = b"mhboundary12345"
        body = (
            b"--" + boundary + b"\r\n"
            b'Content-Disposition: form-data; name="image"; filename="' + safe + b'"\r\n'
            b"Content-Type: " + content_type.encode() + b"\r\n\r\n"
            + image_data + b"\r\n"
            b"--" + boundary + b"\r\n"
            b'Content-Disposition: form-data; name="overwrite"\r\n\r\n'
            # false so ComfyUI's own de-duplication runs (its image_upload
            # handler): an existing file with identical content is reused, while
            # same-name-different-content becomes "name (1).jpg". Overwriting is
            # unsafe as soon as more than one prompt is queued — several ComfyUI
            # nodes on the canvas all upload at submit time but execute later, so
            # a clobbered input would silently make an already-queued prompt
            # render a different asset's image. The response's "name" is read
            # below, so any rename the server applies flows through to the prompt.
            b"false\r\n"
            b"--" + boundary + b"--\r\n"
        )
        req = urllib.request.Request(
            f"{self._comfy_url}/upload/image", data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())["name"]

    # control_after_generate values that ComfyUI stores after seed-type widgets
    _CTRL_VALS = frozenset(["fixed", "randomize", "increment", "decrement"])

    def _visual_to_api(self, visual: dict, obj_info: dict, overrides: dict) -> dict:
        """Editor-format graph → API prompt.

        The mapping lives in services/comfy_graph so the preflight resolves
        widget values to inputs exactly as the submission does; two copies of it
        would drift, and a preflight that disagrees with this is worse than none.
        """
        from services import comfy_graph
        return comfy_graph.visual_to_api(visual, obj_info, overrides)

    def _split_turnaround(self, image_data: bytes) -> list[bytes]:
        """Split a horizontal turnaround into [front, back, left, right].

        Uses the same content-density detection as the Turnaround Split node and
        the batch queue (services/stages/turnaround.column_cuts), so what this
        generates from is what the operator was shown. Cutting equal quarters
        here while the batch queue showed detected panels meant an unequal sheet
        silently generated from different images than the ones on screen.

        Equal quarters remain the fallback — inside column_cuts when no gaps are
        found, and here when Pillow is missing or the image will not decode.
        """
        try:
            from PIL import Image
            import io as _io

            from services.stages.turnaround import column_cuts

            img = Image.open(_io.BytesIO(image_data)).convert("RGB")
            w, h = img.size
            cuts, detected = column_cuts(img, w, h)
            widths = [cuts[i + 1] - cuts[i] for i in range(len(cuts) - 1)]
            self.log.emit(
                f"  {len(widths)} panel(s), "
                + ("content-detected" if detected else
                   "no gaps found — even quarters")
                + f": {', '.join(str(x) for x in widths)} px of {w}")
            parts = []
            for i in range(len(cuts) - 1):
                buf = _io.BytesIO()
                img.crop((cuts[i], 0, cuts[i + 1], h)).save(
                    buf, format="JPEG", quality=95)
                parts.append(buf.getvalue())
            # The caller zips these against four view names, so a sheet that
            # split into three or five panels must not silently shift the views.
            if len(parts) != 4:
                self.log.emit(
                    f"  {len(parts)} panels but 4 views expected — "
                    f"{'ignoring the extras' if len(parts) > 4 else 'the rest fall back to front'}")
                parts = (parts + [None] * 4)[:4]
            return parts
        except ImportError:
            self.log.emit("Pillow not installed — using full image for all views. Run: pip install Pillow")
            return [image_data] * 4
        except Exception as e:
            self.log.emit(f"Image split failed ({e}) — using full image for all views")
            return [image_data] * 4

    def _find_all_glbs(self, history: dict,
                       visual: dict | None = None) -> dict[str, str]:
        """Return {"textured": path, "refined": path, "white": path}.

        When the visual workflow is supplied, reads only the `glb_path` output
        of `Trellis2ExportMesh` nodes by node ID.  This avoids the collision
        where the sibling `relative_path` output (same stem, different directory)
        overwrites the absolute path we want.

        Falls back to scanning all outputs when no Trellis2ExportMesh nodes are
        found (e.g. plain SaveFile workflows).

        Any mesh format the export node offers is collected, not only .glb —
        its file_format is a dropdown (glb, obj, ply, stl, 3mf, dae) and the
        output is called glb_path whatever was chosen, so a workflow set to obj
        used to finish and then fail with "no GLB found in outputs". USDZ is not
        in that list and nothing here can write one; the viewer can display and
        serve usdz, but only the USD Packager produces USD at all.

        Lives in services/comfy_graph for the same reason the workflow conversion
        does: the headless runner reads a finished job through this too, and two
        copies would drift the moment the export node changes.
        """
        from services import comfy_graph
        return comfy_graph.mesh_outputs(history, visual)

    def _resolve_glb(self, path: str, safe_name: str) -> str:
        """Return a local absolute path for a GLB.

        If `path` is already an absolute path that exists on disk (common for
        Trellis2 on the same machine), return it directly.  Otherwise try the
        configured output_dir, then fall back to an HTTP /view download.
        """
        p = Path(path)
        if p.is_absolute() and p.exists():
            return str(p)

        glb_filename = p.name
        subfolder = str(p.parent) if str(p.parent) != "." else ""

        if self._output_dir:
            candidate = Path(self._output_dir)
            if subfolder:
                candidate = candidate / subfolder
            candidate = candidate / glb_filename
            if candidate.exists():
                self.log.emit(f"Found: {candidate}")
                return str(candidate)

        subfolder_url = subfolder.replace("\\", "/")
        params = urllib.parse.urlencode({
            "filename": glb_filename, "subfolder": subfolder_url, "type": "output"
        })
        self.log.emit(f"Downloading {glb_filename}…")
        req = urllib.request.Request(f"{self._comfy_url}/view?{params}")
        with urllib.request.urlopen(req, timeout=60) as r:
            glb_data = r.read()
        tmp = tempfile.NamedTemporaryFile(suffix=".glb", delete=False,
                                          prefix=f"{safe_name}_")
        tmp.write(glb_data)
        tmp.close()
        self.log.emit(f"Saved to {tmp.name}")
        return tmp.name

    def _find_textures(self, history: dict,
                       visual: dict | None = None) -> dict[str, str]:
        """Return {"basecolor": path_or_ref, "mr": path_or_ref}.

        Reads the `images` output of the SaveImage nodes fed by
        Trellis2MeshTexturingMultiView (base_color_texture /
        metallic_roughness_texture). Classifies by filename prefix so it
        survives node-ID changes, mirroring _find_all_glbs.

        Values are ComfyUI output refs ("subfolder/filename") to be passed to
        _resolve_image; empty dict when the workflow saves no textures.
        """
        outputs = history.get("outputs", {})
        result: dict[str, str] = {}

        def _ref(item: dict) -> str:
            sf = item.get("subfolder", "")
            return f"{sf}/{item.get('filename', '')}".lstrip("/")

        # Only look at SaveImage nodes present in the visual graph (skip muted).
        save_ids = None
        if visual:
            save_ids = {
                str(n["id"]) for n in visual.get("nodes", [])
                if n.get("type") == "SaveImage" and n.get("mode", 0) != 4
            }

        for nid, node_out in outputs.items():
            if save_ids is not None and nid not in save_ids:
                continue
            for item in node_out.get("images", []):
                if not isinstance(item, dict):
                    continue
                stem = Path(item.get("filename", "")).stem.lower()
                if "metallic" in stem or "roughness" in stem or "_mr" in stem:
                    result["mr"] = _ref(item)
                elif "basecolor" in stem or "base_color" in stem or "albedo" in stem:
                    result["basecolor"] = _ref(item)
        return result

    def _resolve_image(self, ref: str, safe_name: str) -> str:
        """Locate/download a saved texture PNG; return a local absolute path.

        Same resolution order as _resolve_glb: existing absolute path →
        configured output_dir → HTTP /view download.
        """
        p = Path(ref)
        if p.is_absolute() and p.exists():
            return str(p)

        fname = p.name
        subfolder = str(p.parent) if str(p.parent) != "." else ""

        if self._output_dir:
            candidate = Path(self._output_dir)
            if subfolder:
                candidate = candidate / subfolder
            candidate = candidate / fname
            if candidate.exists():
                self.log.emit(f"Found: {candidate}")
                return str(candidate)

        params = urllib.parse.urlencode({
            "filename": fname, "subfolder": subfolder.replace("\\", "/"),
            "type": "output",
        })
        self.log.emit(f"Downloading {fname}…")
        req = urllib.request.Request(f"{self._comfy_url}/view?{params}")
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
        suffix = p.suffix or ".png"
        tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False,
                                          prefix=f"{safe_name}_tex_")
        tmp.write(data)
        tmp.close()
        self.log.emit(f"Saved to {tmp.name}")
        return tmp.name

    # ── main run ──────────────────────────────────────────────────────────────

    def run(self):
        try:
            # 0. Connectivity pre-check — poll if we just spawned the server
            if self._startup_wait:
                self.log.emit("Waiting for ComfyUI to start (may take 1–5 min for large models)…")
                self.log.emit("  ComfyUI output is streaming to the log below…")

                _start = time.time()
                deadline = _start + 600   # 10 minutes
                _last_log = _start
                while time.time() < deadline:
                    # Fail fast if the process already died
                    if self._comfy_proc and self._comfy_proc.poll() is not None:
                        raise RuntimeError(
                            f"ComfyUI exited (code {self._comfy_proc.returncode}) "
                            f"before becoming ready.\n"
                            f"Check the [ComfyUI] lines in the log — the import error is there.\n"
                            f"Missing packages? Run:\n"
                            f"  vendor\\ComfyUI\\python_embeded\\python.exe -m pip install "
                            f"-r vendor\\ComfyUI\\ComfyUI\\requirements.txt"
                        )

                    try:
                        urllib.request.urlopen(
                            f"{self._comfy_url}/system_stats", timeout=3)
                        self.log.emit("ComfyUI is ready.")
                        break
                    except OSError:
                        now = time.time()
                        if now - _last_log >= 15:
                            elapsed = int(now - _start)
                            self.log.emit(f"  Still starting… ({elapsed}s elapsed)")
                            _last_log = now
                        time.sleep(2)
                else:
                    raise RuntimeError(
                        "ComfyUI did not respond within 10 minutes.\n"
                        "Check the [ComfyUI] lines in the log — it may still be loading a large model."
                    )
            else:
                self.log.emit(f"Connecting to ComfyUI at {self._comfy_url} …")
                try:
                    urllib.request.urlopen(
                        f"{self._comfy_url}/system_stats", timeout=5)
                except OSError as e:
                    raise RuntimeError(
                        f"Cannot reach ComfyUI at {self._comfy_url}.\n"
                        f"Start it manually or place it in vendor/ComfyUI.\n"
                        f"({type(e).__name__}: {e})"
                    )

            # 1. Load workflow
            # Everything up to submit is per-asset overhead a human currently
            # absorbs by hand; timed separately from the GPU work so batching
            # can be judged on the split.
            _prep = metrics.begin("comfyui.prepare")
            self.log.emit("Loading workflow…")
            visual = json.loads(Path(self._workflow_path).read_text(encoding="utf-8"))

            safe_name = (
                "".join(c if (c.isascii() and c.isalnum()) else "_"
                        for c in self._asset_name).strip("_")[:40]
                or "asset"
            )
            view_names    = ["front", "back", "left", "right"]
            node_ids_for_views = [
                self._front_node, self._back_node,
                self._left_node,  self._right_node,
            ]

            # 2. Get per-view image bytes — either from pre-split file paths or URL+split
            pre_paths = [self._front_path, self._back_path,
                         self._left_path,  self._right_path]

            if any(pre_paths):
                # Use file paths provided by the TurnaroundSplitNode
                self.log.emit("Using pre-split view images…")
                views_data: list[bytes | None] = []
                for vpath in pre_paths:
                    if vpath:
                        with open(vpath, "rb") as f:
                            views_data.append(f.read())
                    else:
                        views_data.append(None)
            else:
                # Fall back: download/read the image and split into views
                if not self._image_url:
                    raise RuntimeError(
                        "No turnaround image set.\n"
                        "Connect a Turnaround URL or wire the TurnaroundSplitNode outputs."
                    )
                if self._image_url.startswith("http"):
                    self.log.emit(f"Downloading turnaround: {self._image_url[:80]}…")
                    req = urllib.request.Request(self._image_url)
                    with urllib.request.urlopen(req, timeout=30) as r:
                        image_data = r.read()
                    self.log.emit(f"Downloaded {len(image_data)//1024} KB — splitting into 4 views…")
                else:
                    # Local file path
                    import os as _os
                    if not _os.path.isfile(self._image_url):
                        raise RuntimeError(
                            f"Local file not found: '{self._image_url[:80]}'"
                        )
                    self.log.emit(f"Reading local turnaround: {self._image_url[:80]}…")
                    with open(self._image_url, "rb") as f:
                        image_data = f.read()
                    self.log.emit(f"Read {len(image_data)//1024} KB")
                if self._split_views:
                    self.log.emit("Splitting turnaround into 4 views…")
                    views_data = list(self._split_turnaround(image_data))
                else:
                    # Single pose: it *is* the front view. The upload loop below
                    # fills any other configured view from the front image, and
                    # skips views whose node id is 0.
                    self.log.emit("Single-pose input — using the image as the front view")
                    views_data = [image_data, None, None, None]

            # 3. Upload each view that has a configured node ID and image data.
            # If a view is missing (e.g. no right image) fall back to the front
            # image so workflow nodes never try to load a non-existent default file.
            self.log.emit("Uploading view images to ComfyUI…")
            front_data = views_data[0] if views_data else None
            uploaded: dict[int, str] = {}
            for vdata, vname, nid in zip(views_data, view_names, node_ids_for_views):
                if nid <= 0:
                    continue
                img = vdata or front_data
                if not img:
                    continue
                if not vdata:
                    self.log.emit(f"  {vname} missing — using front image as fallback")
                fname = f"{safe_name}_{vname}.jpg"
                uname = self._upload_image(img, fname)
                uploaded[nid] = uname
                self.log.emit(f"  {vname} → {uname}")

            # 5. Fetch object_info for workflow conversion
            self.log.emit("Fetching ComfyUI node definitions…")
            obj_info = self._get("/object_info")

            # Diagnose missing node types — import failures are visible in the log
            _display_only = {"MarkdownNote", "Note", "PrimitiveString", "Reroute"}
            workflow_types = {n["type"] for n in visual.get("nodes", [])
                              if n.get("mode", 0) != 4}
            missing = sorted(workflow_types - set(obj_info.keys()))
            if missing:
                self.log.emit(
                    f"  WARNING: {len(missing)} node type(s) not registered in ComfyUI:")
                for t in missing:
                    self.log.emit(f"    • {t}")

            # Warn about missing functional nodes but don't abort — ComfyUI will
            # return its own error if the missing node is actually used in the prompt.
            # (Nodes often fail to import on Windows due to triton/spconv being
            # Linux-only; they may not be needed for this particular workflow.)
            broken = [t for t in missing if t not in _display_only]
            if broken:
                self.log.emit(
                    f"  NOTE: {len(broken)} node type(s) not loaded "
                    f"(likely triton/spconv import error on Windows) — "
                    f"proceeding anyway: {', '.join(broken[:3])}"
                    f"{'…' if len(broken) > 3 else ''}"
                )

            # 6. Build overrides: image nodes + name node
            overrides = {nid: {"image": uname} for nid, uname in uploaded.items()}
            overrides[self._name_node_id] = {"value": safe_name}

            self.log.emit("Converting workflow to API format…")
            prompt = self._visual_to_api(visual, obj_info, overrides)

            _prep.end()

            # 7. Submit prompt
            # vram=True samples /system_stats for the whole submit→complete
            # window — this is the only stage that touches the GPU.
            _gen = metrics.begin("comfyui.generate", vram=True, asset=safe_name)
            self.log.emit("Submitting workflow to ComfyUI…")
            client_id = str(uuid.uuid4())
            resp = self._post_json("/prompt", {"prompt": prompt, "client_id": client_id})
            if "error" in resp:
                err = resp["error"]
                raise RuntimeError(f"{err.get('message', str(err))}")
            prompt_id = resp["prompt_id"]
            self.log.emit(f"Job queued: {prompt_id[:8]}…")

            # 7. Poll history until done
            self.log.emit("Waiting for ComfyUI to finish…")
            elapsed = 0
            while True:
                time.sleep(3)
                elapsed += 3
                hist = self._get(f"/history/{prompt_id}")
                entry = hist.get(prompt_id, {})
                status = entry.get("status", {})

                msgs = status.get("messages", [])

                # Scan messages for errors regardless of completed flag
                exec_err = None
                for msg in msgs:
                    if not (isinstance(msg, (list, tuple)) and len(msg) >= 2):
                        continue
                    mtype, mdata = msg[0], msg[1]
                    if mtype == "execution_error" and isinstance(mdata, dict):
                        node_type = mdata.get("node_type", "unknown node")
                        exc_type  = mdata.get("exception_type", "")
                        exc_msg   = mdata.get("exception_message", "unknown error")
                        tb        = mdata.get("traceback", [])
                        # Dump the full traceback to the scrollable log so the
                        # actual failing line is visible, not just the stderr-
                        # wrapper that ComfyUI's prestartup_script adds at the end.
                        if tb:
                            self.log.emit(f"── Traceback ({node_type}) ──")
                            for _ln in tb:
                                self.log.emit(_ln.rstrip("\n"))
                            self.log.emit("─" * 36)
                        type_str = f" ({exc_type})" if exc_type else ""
                        exec_err = f"Node '{node_type}' failed{type_str}:\n{exc_msg}"
                    if mtype == "progress" and isinstance(mdata, dict):
                        v, m = mdata.get("value", 0), mdata.get("max", 1)
                        self.progress.emit(v, m)

                if exec_err:
                    raise RuntimeError(exec_err)

                if status.get("status_str") == "error":
                    raise RuntimeError(
                        "ComfyUI job failed — no error detail returned.\n"
                        "Check the [ComfyUI] lines in the log above."
                    )

                if status.get("completed"):
                    break

                self.log.emit(f"  …still running ({elapsed}s)")

            _gen.end()

            # 8. Find all GLB outputs (Trellis2 returns absolute paths as strings)
            _out = metrics.begin("comfyui.outputs", asset=safe_name)
            self.log.emit("Job finished — looking for GLB outputs…")
            glbs = self._find_all_glbs(entry, visual)
            if not glbs:
                raise RuntimeError("Job completed but no GLB found in outputs.")
            self.log.emit(f"Found outputs: {list(glbs.keys())}")

            # 9. Resolve primary (textured) first; emit done so downstream nodes update
            primary_key = "textured" if "textured" in glbs else next(iter(glbs))
            local_primary = self._resolve_glb(glbs[primary_key], safe_name)
            self.done.emit(local_primary)

            # Resolve secondary outputs — non-fatal if unavailable
            if "white" in glbs:
                try:
                    self.done_white.emit(self._resolve_glb(glbs["white"], safe_name))
                except Exception as e:
                    self.log.emit(f"White mesh unavailable: {e}")
            if "refined" in glbs:
                try:
                    self.done_refined.emit(self._resolve_glb(glbs["refined"], safe_name))
                except Exception as e:
                    self.log.emit(f"Refined mesh unavailable: {e}")

            # PBR texture maps (base color + packed metallic-roughness) — only
            # present when the workflow saves them; non-fatal if missing.
            textures = self._find_textures(entry, visual)
            if textures:
                self.log.emit(f"Found textures: {list(textures.keys())}")
            if "basecolor" in textures:
                try:
                    self.done_basecolor.emit(
                        self._resolve_image(textures["basecolor"], safe_name))
                except Exception as e:
                    self.log.emit(f"Base-color texture unavailable: {e}")
            if "mr" in textures:
                try:
                    self.done_mr.emit(
                        self._resolve_image(textures["mr"], safe_name))
                except Exception as e:
                    self.log.emit(f"Metallic-roughness texture unavailable: {e}")

            _out.note(glbs=len(glbs), textures=len(textures))
            _out.end()

        except Exception as exc:
            # Whichever span was open when this raised still gets recorded, so a
            # failed asset shows up in the data instead of silently vanishing.
            metrics.close_open(error=str(exc))
            self.failed.emit(str(exc))


# ── download helper ───────────────────────────────────────────────────────────

def _save_mesh(src: str, dest: str, dest_fmt: str):
    """Convert a local mesh file to dest_fmt and write to dest."""
    import shutil
    src_fmt = Path(src).suffix.lstrip(".").lower()
    if src_fmt == dest_fmt:
        shutil.copy2(src, dest)
    else:
        import trimesh
        trimesh.load(src, force="mesh").export(dest)


class _ReachThread(QThread):
    """One /system_stats poll. Exists only to keep it off the GUI thread.

    Deliberately a thread per poll rather than a loop: the node's probe interval
    is owned by a QTimer that pause_probe() can stop, and a long-lived thread
    would have to be taught the same lifecycle for no benefit — the poll is
    seconds apart and the thread lives for milliseconds unless the server is
    unreachable, which is exactly the case that must not block the window.
    """

    answered = Signal(bool)

    def __init__(self, url: str, parent=None):
        super().__init__(parent)
        self._url = url

    def run(self):
        try:
            urllib.request.urlopen(f"{self._url}/system_stats", timeout=2)
        except OSError:
            self.answered.emit(False)
            return
        self.answered.emit(True)


class _PreflightThread(QThread):
    """Check one workflow's models against the server, off the GUI thread.

    /object_info is the expensive call in this app — it describes every installed
    node class, which on a Trellis install is megabytes of JSON — so it is not
    something to do on the GUI thread, and not something to repeat per item
    during a batch.
    """

    done = Signal(str, list)      # (summary, lines)

    def __init__(self, url: str, workflow: str, comfy_root: str, parent=None):
        super().__init__(parent)
        self._url, self._workflow, self._root = url, workflow, comfy_root

    def run(self):
        import json as _json
        from services import comfy_graph
        try:
            graph = _json.loads(Path(self._workflow).read_text(encoding="utf-8"))
        except Exception as exc:
            self.done.emit(f"Workflow could not be read — {exc}", [])
            return
        obj_info: dict = {}
        try:
            req = urllib.request.Request(f"{self._url}/object_info")
            with urllib.request.urlopen(req, timeout=20) as r:
                obj_info = _json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            pass          # server down — check() falls back to the disk tier
        rep = comfy_graph.check(graph, obj_info, comfy_root=self._root)
        manifest = comfy_graph.load_manifest()
        self.done.emit(rep.summary(), rep.lines(manifest))


# ── Widget ────────────────────────────────────────────────────────────────────

class ComfyUIWidget(QWidget):
    job_done           = Signal(str)   # textured GLB, main thread
    job_done_white     = Signal(str)   # white-mesh GLB, main thread
    job_done_refined   = Signal(str)   # refined GLB, main thread
    job_done_basecolor = Signal(str)   # base-color texture, main thread
    job_done_mr        = Signal(str)   # metallic-roughness texture, main thread
    _work_done       = Signal(str)   # bridges worker → main thread
    _work_white      = Signal(str)
    _work_refined    = Signal(str)
    _work_basecolor  = Signal(str)
    _work_mr         = Signal(str)
    _work_fail       = Signal(str)

    def __init__(self):
        super().__init__()
        from config import COMFYUI_DIR, COMFYUI_APP_DIR, COMFYUI_PYTHON, COMFYUI_OUTPUT, WORKFLOWS_DIR
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # ── ComfyUI URL + Start button ────────────────────────────────────────
        url_row = QHBoxLayout()
        url_row.addWidget(QLabel("URL:"))
        # Use 127.0.0.1, not "localhost": ComfyUI binds IPv4 127.0.0.1 (no
        # --listen), but "localhost" resolves to IPv6 ::1 first on many Windows
        # machines. If nothing serves ::1:8188 (or a firewall drops IPv6), the
        # connection stalls on that attempt and the probe times out before
        # trying IPv4 — so the node never detects a ComfyUI that is actually up.
        default_url = os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188")
        self.url_input = QLineEdit(default_url)
        url_row.addWidget(self.url_input, 1)
        self.start_btn = QPushButton("Start")
        self.start_btn.setFixedWidth(64)
        self.start_btn.setToolTip("Start or connect to a ComfyUI server at the URL above")
        url_row.addWidget(self.start_btn)
        self.cpu_check = QCheckBox("CPU")
        self.cpu_check.setToolTip("Run ComfyUI on CPU (no GPU required, much slower)")
        url_row.addWidget(self.cpu_check)
        layout.addLayout(url_row)

        # ── ComfyUI install path (override) ───────────────────────────────────
        # Point at any existing portable ComfyUI on disk instead of the bundled
        # one — e.g. an install matching the machine's current GPU drivers (CUDA
        # 12) rather than the bundled CUDA-13 build, so the user need not update
        # drivers. Persisted to .env as COMFYUI_CUSTOM_PATH; the app starts that
        # folder as-is and never downloads to or modifies it.
        path_row = QHBoxLayout()
        path_row.addWidget(QLabel("ComfyUI:"))
        self.comfy_path_input = QLineEdit(str(COMFYUI_DIR))
        self.comfy_path_input.setToolTip(
            "Root folder of a ComfyUI install (must contain ComfyUI/ and "
            "python_embeded/).\nChange this to launch a different ComfyUI from "
            "disk — it is started as-is, never modified.")
        self.comfy_path_input.setPlaceholderText(
            "ComfyUI root (contains ComfyUI/ + python_embeded/)")
        path_row.addWidget(self.comfy_path_input, 1)
        self.comfy_path_btn = QPushButton("📂")
        self.comfy_path_btn.setFixedWidth(36)
        self.comfy_path_btn.setToolTip("Browse for a ComfyUI root folder")
        path_row.addWidget(self.comfy_path_btn)
        layout.addLayout(path_row)

        # ── Workflow selector ─────────────────────────────────────────────────
        wf_row = QHBoxLayout()
        self.wf_combo = QComboBox()
        self.wf_combo.setToolTip("Workflows from app workflows/ folder")
        wf_row.addWidget(self.wf_combo, 1)
        self.wf_refresh_btn = QPushButton("↺")
        self.wf_refresh_btn.setFixedWidth(30)
        self.wf_refresh_btn.setToolTip("Refresh workflow list from workflows/ folder")
        wf_row.addWidget(self.wf_refresh_btn)
        self.wf_btn = QPushButton("📂")
        self.wf_btn.setFixedWidth(36)
        self.wf_btn.setToolTip("Browse for workflow JSON")
        wf_row.addWidget(self.wf_btn)
        layout.addLayout(wf_row)

        self.wf_label = QLabel("No workflow selected")
        self.wf_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.wf_label.setWordWrap(True)
        layout.addWidget(self.wf_label)

        # The workflow's own verdict — whether the models it asks for are here.
        # Its own label rather than the shared status line: the reachability probe
        # writes there every few seconds, so a warning put in `status` was wiped
        # by the next "ComfyUI ready ✓" and the user never saw it. This one
        # changes only when the workflow does.
        self.wf_check = QLabel("")
        self.wf_check.setWordWrap(True)
        self.wf_check.setVisible(False)
        layout.addWidget(self.wf_check)

        # ── Input layout ──────────────────────────────────────────────────────
        # What one input image contains. A 4-strip sheet is split into the four
        # views; a single pose is used as the front view as-is. Batch mode reads
        # this too, which is the only way to tell it what its items are — the
        # queue holds one image per item and cannot guess.
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Input:"))
        self.input_mode_combo = QComboBox()
        self.input_mode_combo.addItems(["Turnaround sheet (4 strips)",
                                        "Single pose (front only)"])
        self.input_mode_combo.setToolTip(
            "Turnaround sheet: one image holding front | back | left | right,\n"
            "left to right, in equal quarters.\n"
            "Single pose: the image is the front view; other configured view\n"
            "nodes reuse it, and view nodes set to 0 are skipped.")
        mode_row.addWidget(self.input_mode_combo, 1)
        layout.addLayout(mode_row)

        # ── View node IDs ─────────────────────────────────────────────────────
        views_row1 = QHBoxLayout()
        views_row1.addWidget(QLabel("Front:"))
        self.front_node_input = QLineEdit("13")
        self.front_node_input.setFixedWidth(36)
        views_row1.addWidget(self.front_node_input)
        views_row1.addWidget(QLabel("Back:"))
        self.back_node_input = QLineEdit("66")
        self.back_node_input.setFixedWidth(36)
        views_row1.addWidget(self.back_node_input)
        views_row1.addWidget(QLabel("Left:"))
        self.left_node_input = QLineEdit("69")
        self.left_node_input.setFixedWidth(36)
        views_row1.addWidget(self.left_node_input)
        views_row1.addWidget(QLabel("Right:"))
        self.right_node_input = QLineEdit("70")
        self.right_node_input.setFixedWidth(36)
        views_row1.addWidget(self.right_node_input)
        views_row1.addStretch()
        layout.addLayout(views_row1)

        # ── Name node ID ──────────────────────────────────────────────────────
        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Name node:"))
        self.name_node_input = QLineEdit("35")
        self.name_node_input.setFixedWidth(36)
        name_row.addWidget(self.name_node_input)
        name_row.addStretch()
        layout.addLayout(name_row)

        # ── Output directory ──────────────────────────────────────────────────
        out_row = QHBoxLayout()
        self.out_label = QLabel("No output folder selected")
        self.out_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.out_label.setWordWrap(True)
        out_row.addWidget(self.out_label, 1)
        self.out_btn = QPushButton("📁")
        self.out_btn.setFixedWidth(28)
        self.out_btn.setToolTip("Browse for ComfyUI output folder")
        out_row.addWidget(self.out_btn)
        layout.addLayout(out_row)

        # ── Generate button ───────────────────────────────────────────────────
        self.btn = QPushButton("🧊  Generate 3D (ComfyUI)")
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

        log_header = QHBoxLayout()
        log_header.addStretch()
        layout.addLayout(log_header)

        # Cap the document to a rolling window — ComfyUI streams thousands of
        # stdout lines during a job; an unbounded doc makes every append (and its
        # in-scene repaint) progressively slower and lags canvas drag/pan.

        # ── Download row ──────────────────────────────────────────────────────
        dl_row = QHBoxLayout()
        self.fmt_combo = QComboBox()
        # Conversions trimesh can actually perform. The result's own format is
        # added by _offer_source_format() when a job finishes. USDZ never
        # appears here because Trellis2ExportMesh cannot emit one either
        # (glb, obj, ply, stl, 3mf, dae) and trimesh has no usdz exporter.
        self.fmt_combo.addItems(["GLB", "OBJ"])
        self.fmt_combo.setFixedWidth(68)
        dl_row.addWidget(self.fmt_combo)
        self.dl_btn = QPushButton("⬇ Download")
        self.dl_btn.setEnabled(False)
        dl_row.addWidget(self.dl_btn, 1)
        layout.addLayout(dl_row)

        # ── State ─────────────────────────────────────────────────────────────
        self._workflow_path  = ""
        self._result_path    = ""
        self._comfy_proc     = None   # subprocess for the bundled server
        self._comfyui_dir    = COMFYUI_DIR       # Easy-Install wrapper
        self._comfyui_app    = COMFYUI_APP_DIR   # vendor/ComfyUI/ComfyUI/
        self._comfyui_python = COMFYUI_PYTHON    # vendor/ComfyUI/python_embeded/python.exe
        self._workflows_dir  = WORKFLOWS_DIR
        self._comfy_log_q    = None   # queue fed by proc stdout reader thread
        self._log_drain_timer = None  # QTimer that drains _comfy_log_q → activity log
        self._startup_probe_timer = None  # QTimer that polls until ComfyUI responds
        self._probe_thread = None     # the poll in flight, if any — see _on_startup_probe
        self._preflight_thread = None  # the model check in flight — see preflight()
        self._server_ready = False    # True once /system_stats responds
        self._probe_paused = False    # see pause_probe()

        # Default output dir = ComfyUI's own output folder (no --output-directory override)
        self._output_dir = str(COMFYUI_OUTPUT)
        self.out_label.setText(str(COMFYUI_OUTPUT))
        self.out_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

        # Populate workflow combo from workflows/ folder
        self._refresh_workflow_combo()

        # Generate is disabled until the server confirms it is ready.
        self.btn.setEnabled(False)
        if os.environ.get("COMFYUI_URL"):
            self.set_status("ComfyUI starting… (auto-managed)", "#d9a54c")
        # Immediate check on the next event-loop tick (localhost responds in <5 ms
        # whether it's up or not), then fall back to the 3-second repeating probe
        # for the auto-launch case where ComfyUI is still loading.
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self._on_startup_probe)
        self._schedule_startup_probe()

        self.start_btn.clicked.connect(self._start_comfyui)
        self.comfy_path_btn.clicked.connect(self._pick_comfyui_path)
        self.comfy_path_input.editingFinished.connect(self._on_comfy_path_edited)
        self.wf_refresh_btn.clicked.connect(self._refresh_workflow_combo)
        self.wf_btn.clicked.connect(self._pick_workflow)
        self.wf_combo.currentIndexChanged.connect(self._on_combo_changed)
        self.out_btn.clicked.connect(self._pick_output_dir)
        self.dl_btn.clicked.connect(self._on_download)

        # Route worker signals to main thread (QueuedConnection is automatic for
        # cross-thread QObject-to-QObject signal connections).
        self._work_done.connect(self._handle_done)
        self._work_white.connect(self._handle_white)
        self._work_refined.connect(self._handle_refined)
        self._work_basecolor.connect(self._handle_basecolor)
        self._work_mr.connect(self._handle_mr)
        self._work_fail.connect(self._handle_fail)

    def _on_progress(self, value: int, max_val: int):
        if max_val > 0:
            # Promote the busy bar to a real one now that ComfyUI reports steps.
            if self.bar.maximum() != max_val:
                self.bar.setRange(0, max_val)
            self.bar.setValue(value)
            pct = int(value / max_val * 100)
            self.set_status(f"Step {value}/{max_val} ({pct}%)", "#6aa9e8")

    def _handle_done(self, glb_path: str):
        """Runs on main thread — safe to touch widgets and emit job_done."""
        from PySide6.QtCore import QUrl
        url = QUrl.fromLocalFile(glb_path).toString() if Path(glb_path).exists() else glb_path
        self.set_running(False)
        self.set_status(f"Done ✓  {Path(glb_path).name}", "#6fbf73")
        if Path(glb_path).exists():
            self._result_path = glb_path
            self._offer_source_format(Path(glb_path).suffix.lstrip(".").lower())
            self.dl_btn.setEnabled(True)
        self.job_done.emit(url)

    def _offer_source_format(self, fmt: str):
        """Make sure the result's own format is downloadable.

        Saving as what you already have is a copy (see _save_mesh), so a
        workflow whose Trellis2ExportMesh is set to ply or stl can save that
        file as-is — trimesh does not need to write the format, only to read it
        for the GLB/OBJ conversions listed alongside.
        """
        if not fmt:
            return
        have = {self.fmt_combo.itemText(i).lower()
                for i in range(self.fmt_combo.count())}
        if fmt not in have:
            self.fmt_combo.insertItem(0, fmt.upper())
            self.fmt_combo.setCurrentIndex(0)

    def _on_download(self):
        fmt = self.fmt_combo.currentText().lower()
        dest, _ = QFileDialog.getSaveFileName(
            self, "Save mesh", f"model.{fmt}",
            f"{fmt.upper()} files (*.{fmt});;All files (*)")
        if not dest:
            return
        QApplication.setOverrideCursor(QCursor(Qt.CursorShape.WaitCursor))
        try:
            _save_mesh(self._result_path, dest, fmt)
            self.set_status(f"Saved: {Path(dest).name}", "#6fbf73")
        except Exception as e:
            self.set_status(f"Save error: {str(e)[:60]}", "#e0675f")
        finally:
            QApplication.restoreOverrideCursor()

    def _handle_white(self, glb_path: str):
        from PySide6.QtCore import QUrl
        url = QUrl.fromLocalFile(glb_path).toString() if Path(glb_path).exists() else glb_path
        self.job_done_white.emit(url)

    def _handle_refined(self, glb_path: str):
        from PySide6.QtCore import QUrl
        url = QUrl.fromLocalFile(glb_path).toString() if Path(glb_path).exists() else glb_path
        self.job_done_refined.emit(url)

    def _handle_basecolor(self, tex_path: str):
        from PySide6.QtCore import QUrl
        url = QUrl.fromLocalFile(tex_path).toString() if Path(tex_path).exists() else tex_path
        self.job_done_basecolor.emit(url)

    def _handle_mr(self, tex_path: str):
        from PySide6.QtCore import QUrl
        url = QUrl.fromLocalFile(tex_path).toString() if Path(tex_path).exists() else tex_path
        self.job_done_mr.emit(url)

    def _handle_fail(self, err: str):
        self.set_running(False)
        self.set_status(err[:120], "#e0675f")
        self.append_log(f"\nFAILED: {err}")

    def _refresh_workflow_combo(self):
        """Populate the combo with JSON files from the app workflows/ folder."""
        self.wf_combo.blockSignals(True)
        self.wf_combo.clear()
        self.wf_combo.addItem("— select workflow —", "")
        if self._workflows_dir.exists():
            for p in sorted(self._workflows_dir.glob("*.json")):
                self.wf_combo.addItem(p.name, str(p))
        self.wf_combo.blockSignals(False)

    def _on_combo_changed(self, index: int):
        path = self.wf_combo.itemData(index) or ""
        if path:
            self._workflow_path = path
            self.wf_label.setText(Path(path).name)
            self.wf_label.setStyleSheet("color:#e6e7ea;font-size:10px;")
            self.preflight()

    def _pick_comfyui_path(self):
        """Browse for a ComfyUI root folder and switch to it."""
        start_dir = self.comfy_path_input.text().strip() or str(self._comfyui_dir)
        chosen = QFileDialog.getExistingDirectory(
            self, "Select ComfyUI root folder", start_dir)
        if not chosen:
            return
        self.comfy_path_input.setText(chosen)
        self._apply_comfyui_root(chosen)

    def _on_comfy_path_edited(self):
        """Apply a path typed/pasted directly into the field (Enter or focus-out)."""
        path = self.comfy_path_input.text().strip()
        if path and Path(path).resolve() != Path(self._comfyui_dir).resolve():
            self._apply_comfyui_root(path)

    def _apply_comfyui_root(self, path_str: str):
        """Validate + switch the ComfyUI install used by Start; persist to .env.

        The chosen folder must contain ComfyUI/main.py and python_embeded/python.exe.
        Takes effect on the next Start; a server already running (e.g. auto-started
        at launch) keeps running until stopped, so a restart guarantees the switch.
        """
        from config import save_env_key
        root = Path(path_str).expanduser()
        app  = root / "ComfyUI"
        py   = root / "python_embeded" / "python.exe"
        if not (app / "main.py").exists() or not py.exists():
            self.set_status(
                "Invalid ComfyUI folder — it must contain ComfyUI/main.py and "
                "python_embeded/python.exe.", "#e0675f")
            return
        self._comfyui_dir    = root
        self._comfyui_app    = app
        self._comfyui_python = py
        # Not app/"output": whichever ComfyUI is used, we launch it with
        # --output-directory pointing at the app's results folder, and this is
        # the shortcut that looks for a finished file on disk before fetching it
        # over HTTP. Aimed at the external tree it would never hit, and the only
        # symptom would be every result quietly taking the slow path.
        from config import default_output_dir
        self._output_dir     = str(default_output_dir())
        self.out_label.setText(self._output_dir)
        save_env_key("COMFYUI_CUSTOM_PATH", str(root))
        note = (" — stop the running server & Start again (or restart the app) to use it"
                if self._comfy_proc and self._comfy_proc.poll() is None else "")
        self.set_status(f"ComfyUI path set → {root}{note}", "#6fbf73")

    def _start_log_stream(self):
        """Attach a daemon thread + QTimer to stream ComfyUI stdout into the log box."""
        import threading, queue as _queue
        from PySide6.QtCore import QTimer

        if self._log_drain_timer:
            self._log_drain_timer.stop()
            self._log_drain_timer = None

        if not self._comfy_proc:
            return

        q = _queue.Queue()
        self._comfy_log_q = q
        proc = self._comfy_proc  # local ref so closure doesn't hold self

        def _reader():
            try:
                for line in proc.stdout:
                    q.put(line.rstrip())
            except Exception:
                pass

        threading.Thread(target=_reader, daemon=True).start()

        timer = QTimer(self)
        timer.setInterval(300)
        timer.timeout.connect(self._drain_comfy_log)
        timer.start()
        self._log_drain_timer = timer

    def _drain_comfy_log(self):
        """Drain pending ComfyUI stdout lines into the log box (runs on main thread)."""
        q = self._comfy_log_q
        if not q:
            return
        lines: list[str] = []
        try:
            while True:
                lines.append(q.get_nowait())
        except Exception:
            pass
        for line in lines:
            self.append_log(f"[ComfyUI] {line}")
        # Stop timer once proc exits (after draining any final lines)
        if self._comfy_proc and self._comfy_proc.poll() is not None:
            if self._log_drain_timer:
                self._log_drain_timer.stop()
                self._log_drain_timer = None

    def pause_probe(self):
        """Silence this node's readiness probe until resume_probe().

        The probe itself no longer blocks anything — it runs in _ReachThread —
        so this is no longer load-bearing for responsiveness. It stays because
        the batch queue runs its own probe over the same server and drives this
        node's status text from the queue: two probes writing the same labels
        would fight over what the node says it is doing.

        Historical note, since it explains the shape of the code: this used to
        be the *only* defence against a frozen window. _on_startup_probe called
        urlopen on the GUI thread, and the assumption under it — that loopback
        answers in a few ms whether or not anything is listening — does not hold
        on Windows. With nothing bound, or with ComfyUI bound but still loading
        weights, the connect cost its full 2s timeout (measured 2031ms) every
        3s. Only the batch queue ever called this, so a manual run froze anyway.
        """
        self._probe_paused = True
        if self._startup_probe_timer is not None:
            self._startup_probe_timer.stop()

    def resume_probe(self):
        self._probe_paused = False
        if self._startup_probe_timer is not None:
            self._startup_probe_timer.start()

    def _schedule_startup_probe(self):
        """Start a repeating 3-second timer that polls /system_stats and stops when ready."""
        from PySide6.QtCore import QTimer
        if self._startup_probe_timer is not None:
            return
        t = QTimer(self)
        t.setInterval(3000)
        t.timeout.connect(self._on_startup_probe)
        t.start()
        self._startup_probe_timer = t

    def _on_startup_probe(self):
        """Ask, off the GUI thread, whether the server answers.

        Keeps polling after the server comes up rather than stopping, because a
        server we did not spawn (service_manager's, or an external one) gives us
        no exit signal — the URL simply stops answering. Skipped while a job is
        running: the button state only matters when the node is idle anyway.

        The request runs in a thread because a blocking one here froze the
        window for the whole of ComfyUI's cold start. A connect to a port
        nothing is listening on does not fail fast on Windows loopback (~2s),
        and once ComfyUI *is* listening it accepts the connection and then
        answers nothing while it loads its weights — so the GUI thread sat in
        urlopen for up to the full timeout every 3 seconds, which is what made
        dragging a node lag while the server started.
        """
        if self._probe_paused or self.bar.isVisible():
            return
        if self._probe_thread is not None:      # one in flight is enough
            return
        th = _ReachThread(self.comfy_url(), self)
        th.answered.connect(self._apply_probe, Qt.ConnectionType.QueuedConnection)
        # Released on finished(), not in _apply_probe: the signal is delivered
        # while run() is still returning, and dropping the last reference to a
        # live QThread is a qFatal, not an exception.
        th.finished.connect(self._release_probe, Qt.ConnectionType.QueuedConnection)
        self._probe_thread = th
        th.start()

    def _release_probe(self):
        th, self._probe_thread = self._probe_thread, None
        if th is not None:
            th.wait()

    def _apply_probe(self, reachable: bool):
        """Fold a probe result into the node's buttons and status."""
        if self._probe_paused or self.bar.isVisible():
            return
        if not reachable:
            if self._server_ready:
                # Was up, now gone — offer Start again.
                self._server_ready = False
                self.btn.setEnabled(False)
                if self._comfy_proc is None or self._comfy_proc.poll() is not None:
                    self._comfy_proc = None
                    self.start_btn.setEnabled(True)
                    self.start_btn.setText("Start")
                    self.start_btn.setToolTip(
                        "Start or connect to a ComfyUI server at the URL above")
                    self.set_status("ComfyUI stopped responding.", "#e0675f")
            return  # still starting — timer fires again shortly
        was_ready = self._server_ready
        self._server_ready = True
        if not self.bar.isVisible():  # don't re-enable if a job is in progress
            self.btn.setEnabled(True)
        if self._comfy_proc is None:
            # Running, but not ours: nothing for this button to start or stop.
            self.start_btn.setEnabled(False)
            self.start_btn.setText("Running")
            self.start_btn.setToolTip(
                "ComfyUI is already running at this URL (started outside this node)")
        if not was_ready:
            # Only on the transition — this runs repeatedly and must not stomp
            # on job status text.
            self.set_status("ComfyUI ready ✓", "#6fbf73")

    def port_in_use(self) -> bool | None:
        """Is anything already bound to this URL's port? None if it is not ours.

        Asked with bind() rather than a request, because both ways of *asking*
        cost real time on Windows and this one cannot: connecting to a closed
        loopback port does not refuse, it burns the whole timeout (405ms at a
        400ms cap), and an HTTP call to a port that is open but still loading
        burns its timeout too (2031ms). A bind answers the only question that
        actually decides anything — is this port taken — in under a
        millisecond, whatever state the thing holding it is in.

        None means the URL is not local: nothing here can start or stop that
        server, so "should I spawn one?" does not arise.
        """
        import socket
        from urllib.parse import urlparse

        parsed = urlparse(self.comfy_url())
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
            return None
        probe = socket.socket()
        try:
            probe.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True
        finally:
            probe.close()

    def _start_comfyui(self):
        """Launch the bundled ComfyUI server; return the Popen object or None.

        Mirrors the command inside Start ComfyUI.bat:
          python_embeded\\python.exe -I -W ignore::FutureWarning
            ComfyUI\\main.py --disable-dynamic-vram --windows-standalone-build
        """
        import subprocess
        if self._comfy_proc and self._comfy_proc.poll() is None:
            self.set_status("ComfyUI running — click Stop to terminate it.", "#d9a54c")
            return self._comfy_proc

        # Connect to an already-running server (external or service_manager)
        # rather than spawning a second instance onto a port that is taken —
        # which is the collision this guards, and "is the port taken" is exactly
        # what port_in_use() answers. Readiness is deliberately NOT claimed here:
        # a bound port may still be loading weights. The probe runs every 3s off
        # the GUI thread and enables Generate once the server actually answers.
        taken = self.port_in_use()
        if taken or taken is None:
            if not self.bar.isVisible():
                # Leave the probe timer running — it is the only thing that will
                # notice this server (which isn't ours) going away.
                self.start_btn.setEnabled(False)
                self.start_btn.setText("Running")
                self.start_btn.setToolTip(
                    "ComfyUI is already running at this URL (started outside this node)")
                self.set_status(
                    "ComfyUI already running at this URL — connecting…", "#6aa9e8")
            return None

        if not self._comfyui_python.exists():
            self.set_status(
                f"python.exe not found at:\n{self._comfyui_python}\n"
                "Run build.py to copy ComfyUI next to the exe, or place ComfyUI "
                "Easy-Install at vendor/ComfyUI/ in dev mode.", "#e0675f")
            return None

        main_py = self._comfyui_app / "main.py"
        if not main_py.exists():
            self.set_status(
                f"ComfyUI main.py not found at:\n{main_py}", "#e0675f")
            return None

        # The command and the environment come from services.comfy_server, which
        # the service manager and the CLI's comfyui-serve also use. This node's
        # own copy had drifted: it was missing --disable-metadata and
        # --preview-method none, and never applied the Manager network mode, so a
        # server started from here was slower to come up than the same server
        # started by the launcher, for no reason anyone had chosen.
        #
        # Paths are passed in rather than resolved there, because _apply_comfyui_root
        # can re-point this node at another install while the app is running.
        from services import comfy_server
        from urllib.parse import urlparse
        install = comfy_server.Install(
            root=self._comfyui_dir, python=self._comfyui_python, main_py=main_py)
        # The port from this node's own URL, which is the port port_in_use() just
        # checked for a collision. It used to start on the default whatever the
        # URL said, so a URL on another port started a server the node then
        # waited for on the port it had not started.
        port = urlparse(self.comfy_url()).port or comfy_server.DEFAULT_PORT
        cmd, cwd, env = comfy_server.launch(
            install, port=port, cpu=self.cpu_check.isChecked())

        self._comfy_proc = subprocess.Popen(
            cmd,
            cwd=cwd,                      # same CWD as the bat file
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        # Reap this server if the app dies without stopping it. Otherwise it is
        # orphaned holding port 8188, and because its stdout is a pipe with no
        # reader left, every print inside a node then raises [Errno 22] — which
        # ComfyUI reports as that node failing.
        from services.service_manager import _kill_with_parent
        _kill_with_parent(self._comfy_proc)
        self._server_ready = False
        self.btn.setEnabled(False)
        self.set_status("ComfyUI starting… (http://127.0.0.1:8188)", "#6aa9e8")
        # Re-arm the probe so it watches this new process
        if self._startup_probe_timer is None:
            self._schedule_startup_probe()
        self.start_btn.setText("Stop")
        self.start_btn.setToolTip("Stop ComfyUI server")
        try:
            self.start_btn.clicked.disconnect()
        except RuntimeError:
            pass
        self.start_btn.clicked.connect(self._stop_comfyui)
        self._start_log_stream()
        return self._comfy_proc

    def _stop_comfyui(self):
        if self._log_drain_timer:
            self._log_drain_timer.stop()
            self._log_drain_timer = None
        if self._startup_probe_timer:
            self._startup_probe_timer.stop()
            self._startup_probe_timer = None
        self._comfy_log_q = None
        if self._comfy_proc and self._comfy_proc.poll() is None:
            self._comfy_proc.terminate()
        self._comfy_proc = None
        self._server_ready = False
        self.btn.setEnabled(False)
        self.set_status("ComfyUI stopped.", "#6b6d75")
        self.start_btn.setEnabled(True)
        self.start_btn.setText("Start")
        self.start_btn.setToolTip("Start or connect to a ComfyUI server at the URL above")
        try:
            self.start_btn.clicked.disconnect()
        except RuntimeError:
            pass
        self.start_btn.clicked.connect(self._start_comfyui)
        # Re-arm the probe so a server started elsewhere later is still picked up.
        self._schedule_startup_probe()

    def set_workflow(self, path: str):
        """Select a workflow JSON programmatically, bypassing the file dialog.

        Batch mode needs this: a newly created node starts with no workflow
        (_workflow_path is "" and the combo's first entry is only a placeholder),
        so without it every node would refuse to generate.
        """
        if not path:
            return
        self._workflow_path = path
        self.wf_label.setText(Path(path).name)
        self.wf_label.setStyleSheet("color:#e6e7ea;font-size:10px;")
        # Add to combo if not already there
        if self.wf_combo.findData(path) == -1:
            self.wf_combo.addItem(Path(path).name, path)
        self.wf_combo.setCurrentIndex(self.wf_combo.findData(path))
        # Also here, not only via the combo: setCurrentIndex on the index that is
        # already current emits nothing. preflight() collapses the duplicate when
        # both paths do fire.
        self.preflight()

    def _pick_workflow(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select ComfyUI Workflow", "", "JSON files (*.json)")
        if path:
            self.set_workflow(path)

    def _pick_output_dir(self):
        from PySide6.QtWidgets import QFileDialog as _QFD
        d = _QFD.getExistingDirectory(self, "Select ComfyUI Output Folder")
        if d:
            self._output_dir = d
            self.out_label.setText(d)
            self.out_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

    def can_spawn(self) -> bool:
        """True if the Easy-Install ComfyUI is present and not already running."""
        already_running = (self._comfy_proc is not None
                           and self._comfy_proc.poll() is None)
        return (self._comfyui_python.exists()
                and (self._comfyui_app / "main.py").exists()
                and not already_running)

    def workflow_path(self) -> str:
        return self._workflow_path

    def output_dir(self) -> str:
        return self._output_dir

    def comfy_url(self) -> str:
        return self.url_input.text().strip() or "http://127.0.0.1:8188"

    def split_views(self) -> bool:
        """True when one input image is a 4-strip turnaround sheet to be split."""
        return self.input_mode_combo.currentIndex() == 0

    def front_node_id(self) -> int:
        try: return int(self.front_node_input.text())
        except ValueError: return 13

    def back_node_id(self) -> int:
        try: return int(self.back_node_input.text())
        except ValueError: return 66

    def left_node_id(self) -> int:
        try: return int(self.left_node_input.text())
        except ValueError: return 0

    def right_node_id(self) -> int:
        try: return int(self.right_node_input.text())
        except ValueError: return 0

    def name_node_id(self) -> int:
        try:
            return int(self.name_node_input.text())
        except ValueError:
            return 35

    def set_running(self, running: bool):
        self.btn.setEnabled(not running and self._server_ready)
        self.bar.setVisible(running)
        if running:
            # Back to indeterminate: a new job must not inherit the previous
            # job's range/value until it reports its own first step.
            self.bar.setRange(0, 0)

    # ── model preflight ───────────────────────────────────────────────────────

    def preflight(self):
        """Ask whether this graph's models are installed, and say what is not.

        Run on every workflow selection, because a workflow is exactly what
        changes the answer: a graph edited to use a new checkpoint used to install
        cleanly and fail deep inside ComfyUI, on item 1 of 50, as a stack trace
        about a file name. One thread at a time — reselecting the same workflow
        while a check is in flight is not worth a second /object_info.
        """
        wf = self._workflow_path
        if not wf or not Path(wf).exists() or self._preflight_thread is not None:
            return
        from config import COMFYUI_APP_DIR
        th = _PreflightThread(self.comfy_url(), wf, str(COMFYUI_APP_DIR), self)
        th.done.connect(self._on_preflight, Qt.ConnectionType.QueuedConnection)
        # Released on finished(), not in the slot: dropping the last reference to
        # a live QThread is a qFatal. Same rule as the reach probe.
        th.finished.connect(self._release_preflight,
                            Qt.ConnectionType.QueuedConnection)
        self._preflight_thread = th
        th.start()

    def _release_preflight(self):
        th, self._preflight_thread = self._preflight_thread, None
        if th is not None:
            th.wait()

    def _on_preflight(self, summary: str, lines: list):
        # The count sits in the workflow's own label, where it survives; the lines
        # go to the activity log, where they can be read in full and scrolled back
        # to. Nothing goes in `status` — see wf_check.
        ok = summary.startswith("✓")
        self.wf_check.setText(summary)
        self.wf_check.setToolTip("\n".join(lines) if lines else summary)
        self.wf_check.setStyleSheet(
            f"color:{'#6fbf73' if ok else '#d9a54c'};font-size:10px;")
        self.wf_check.setVisible(True)
        if lines:
            self.append_log(f"Workflow check — {Path(self._workflow_path).name}")
            for line in lines:
                self.append_log(f"  {line}")

    def append_log(self, msg: str):
        # Mirror into the shared activity log under the canvas so progress is
        # visible without hunting for this node on the graph.
        _mirror(self, msg)

    def set_status(self, msg: str, color: str = "#6b6d75"):
        self.status.setText(msg)
        self.status.setStyleSheet(f"color:{color};font-size:10px;")

    @Slot(str)
    def _on_log_status(self, msg: str):
        self.set_status(msg[:80], "#6aa9e8")


# ── Node ──────────────────────────────────────────────────────────────────────

class ComfyUINode(Node):
    W = 300

    def __init__(self):
        super().__init__("ComfyUI 3D", "#2d1b69")

        self._widget = ComfyUIWidget()
        self.set_content(self._widget)

        self.port_image_url  = self.add_input("Turnaround URL")
        self.port_asset_name = self.add_input("Asset Name")
        self.port_front_img  = self.add_input("front_img")
        self.port_back_img   = self.add_input("back_img")
        self.port_left_img   = self.add_input("left_img")
        self.port_right_img  = self.add_input("right_img")

        self.port_glb_path    = self.add_output("glb_path")      # textured
        self.port_glb_refined = self.add_output("glb_refined")
        self.port_glb_white   = self.add_output("glb_white")
        # PBR maps — populated only when the workflow saves them (base color +
        # glTF-packed metallic-roughness). Empty otherwise (baked into the GLB).
        self.port_base_color  = self.add_output("base_color")
        self.port_mr          = self.add_output("metallic_roughness")

        self._worker: ComfyUIWorker | None = None

        # Connect output signals once here — not inside _generate, which would
        # accumulate duplicate connections on every button click.
        self._widget.job_done.connect(self._on_glb_ready)
        self._widget.job_done_white.connect(self._on_white_ready)
        self._widget.job_done_refined.connect(self._on_refined_ready)
        self._widget.job_done_basecolor.connect(self._on_basecolor_ready)
        self._widget.job_done_mr.connect(self._on_mr_ready)

        self._widget.btn.clicked.connect(self._generate)

    def _generate(self):
        image_url  = self.port_image_url.value or ""
        asset_name = self.port_asset_name.value or "asset"

        front_path = self.port_front_img.value  or ""
        back_path  = self.port_back_img.value   or ""
        left_path  = self.port_left_img.value   or ""
        right_path = self.port_right_img.value  or ""
        has_splits = any([front_path, back_path, left_path, right_path])

        if not image_url and not has_splits:
            self._widget.set_status(
                "Connect a Turnaround URL or TurnaroundSplit outputs.", "#e0675f")
            return

        wf_path = self._widget.workflow_path()
        if not wf_path:
            self._widget.set_status("Select a workflow JSON file first.", "#e0675f")
            return
        if not Path(wf_path).exists():
            self._widget.set_status("Workflow file not found.", "#e0675f")
            return

        # Decide whether a server has to be started. Readiness is NOT checked
        # here: the worker polls for it itself (startup_wait), and that poll
        # costs nothing when the server is already up — it returns on the first
        # try and logs "ComfyUI is ready". The HTTP call this replaces bought a
        # single log line and cost up to 3s of frozen window on every click,
        # because a loopback port that is closed, or open but still loading,
        # takes the full timeout to answer.
        startup_wait = True
        comfy_proc = None
        w = self._widget
        taken = w.port_in_use()
        if w._comfy_proc and w._comfy_proc.poll() is None:
            # User already clicked ▶ — it's starting, just wait for it
            comfy_proc = w._comfy_proc
        elif taken or taken is None or os.environ.get("COMFYUI_URL"):
            # Something is already serving this URL — ours, service_manager's,
            # or an external one. Wait for it rather than spawning a second
            # instance onto the same port.
            pass
        elif w.can_spawn():
            comfy_proc = w._start_comfyui()
        else:
            w.set_status(
                f"ComfyUI not reachable and cannot auto-start.\n"
                f"Expected at: {w._comfyui_python.parent.parent}\n"
                "Run build.py to copy ComfyUI next to the exe, or start ComfyUI manually.",
                "#e0675f")
            return

        self._widget.set_running(True)
        self._widget.set_status(
            "Starting ComfyUI…" if startup_wait else "Starting…", "#d9a54c")

        self._worker = ComfyUIWorker(
            comfy_url=self._widget.comfy_url(),
            workflow_path=wf_path,
            image_url=image_url,
            asset_name=asset_name,
            front_node=self._widget.front_node_id(),
            back_node=self._widget.back_node_id(),
            left_node=self._widget.left_node_id(),
            right_node=self._widget.right_node_id(),
            name_node_id=self._widget.name_node_id(),
            front_path=front_path,
            back_path=back_path,
            left_path=left_path,
            right_path=right_path,
            output_dir=self._widget.output_dir(),
            split_views=self._widget.split_views(),
            startup_wait=startup_wait,
            comfy_proc=comfy_proc,
        )
        _Q = Qt.ConnectionType.QueuedConnection
        self._worker.log.connect(self._widget.append_log, _Q)
        self._worker.log.connect(self._widget._on_log_status, _Q)
        self._worker.progress.connect(self._widget._on_progress, _Q)
        self._worker.done.connect(self._widget._work_done, _Q)
        self._worker.done_white.connect(self._widget._work_white, _Q)
        self._worker.done_refined.connect(self._widget._work_refined, _Q)
        self._worker.done_basecolor.connect(self._widget._work_basecolor, _Q)
        self._worker.done_mr.connect(self._widget._work_mr, _Q)
        self._worker.failed.connect(self._widget._work_fail, _Q)
        keep_until_finished(self, self._worker)
        self._worker.start()

    def _on_glb_ready(self, url: str):
        self.port_glb_path.set_value(url)

    def _on_white_ready(self, url: str):
        self.port_glb_white.set_value(url)

    def _on_refined_ready(self, url: str):
        self.port_glb_refined.set_value(url)

    def _on_basecolor_ready(self, url: str):
        self.port_base_color.set_value(url)

    def _on_mr_ready(self, url: str):
        self.port_mr.set_value(url)
