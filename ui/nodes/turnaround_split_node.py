"""Turnaround split node — two split modes:

  Auto   content-density projection (offline, no API key)
  AI     sends the strip to a vision model; backends:
           Ollama  – local server, no API key (default)
           Claude  – Anthropic API key required
"""
from __future__ import annotations
import os
import tempfile
import urllib.request
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox, QScrollArea,
    QLineEdit, QPushButton,
)
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QPixmap

from ui.node import Node
from services import metrics

# Fully initialise PIL and all its format plugins now, on the main thread, at
# import time (this module is imported during app startup). PIL.Image.open()
# otherwise lazily imports its plugin modules (JpegImagePlugin, PngImagePlugin,
# WebPImagePlugin, …) on first use. In a frozen PyInstaller build, doing that
# first-time import from a background QThread (as _SplitWorker/_AISplitWorker
# do) races PyInstaller's archive importer during garbage collection and hard-
# crashes the process (Windows fatal exception 0x80000003). Loading the plugins
# here makes the later worker-thread open() calls pure, import-free operations.
try:
    from PIL import Image as _PILImage
    _PILImage.init()
except Exception:
    pass

_VIEWS   = ["Front", "Back", "Left", "Right", "Skip"]
_THUMB_W = 64
_THUMB_H = 64

_BTN_BASE = (
    "QPushButton{"
    "font-size:9px;padding:2px 8px;"
    "border:1px solid #3a3c42;border-radius:3px;"
    "background:#1a1f36;color:#9b9da5;}"
    "QPushButton:hover{background:#22284a;color:#e6e7ea;}"
)
_BTN_ACTIVE = (
    "QPushButton{"
    "font-size:9px;padding:2px 8px;"
    "border:1px solid #6fbf73;border-radius:3px;"
    "background:#0f2a1a;color:#6fbf73;font-weight:bold;}"
)
_FIELD_SS = (
    "background:#232428;color:#e6e7ea;font-size:9px;"
    "border:1px solid #3a3c42;border-radius:3px;padding:1px 4px;"
)
_LBL_SS = "font-size:9px;color:#707898;"


# ── geometric split (Auto mode) ───────────────────────────────────────────────
# The detection itself lives in services/stages/turnaround.py so a batch can
# split a sheet without this node; imported rather than duplicated.
from services.stages.turnaround import find_column_cuts as _find_column_cuts


# ── Auto worker ───────────────────────────────────────────────────────────────

class _SplitWorker(QThread):
    done   = Signal(list)
    failed = Signal(str)

    def __init__(self, url: str):
        super().__init__()
        self._url = url

    @metrics.timed("turnaround.split")
    def run(self):
        try:
            from PIL import Image
            import io as _io
            if self._url.startswith("http"):
                with urllib.request.urlopen(
                        urllib.request.Request(self._url), timeout=30) as r:
                    data = r.read()
                img = Image.open(_io.BytesIO(data)).convert("RGB")
            else:
                img = Image.open(self._url).convert("RGB")
            w, h  = img.size
            cuts  = _find_column_cuts(img, w, h)
            paths = []
            for i in range(len(cuts) - 1):
                tmp = tempfile.NamedTemporaryFile(
                    suffix=".jpg", delete=False, prefix=f"ta_slice{i}_")
                img.crop((cuts[i], 0, cuts[i + 1], h)).save(
                    tmp.name, format="JPEG", quality=95)
                tmp.close()
                paths.append(tmp.name)
            self.done.emit(paths)
        except ImportError:
            self.failed.emit("Pillow not installed — run: pip install Pillow")
        except Exception as e:
            self.failed.emit(str(e))


# ── AI worker ─────────────────────────────────────────────────────────────────

_AI_PROMPT = (
    "This is a character turnaround sheet: a single horizontal strip of the same "
    "character shown from multiple angles side by side. The image is {w}x{h} pixels.\n\n"
    "Identify every distinct character-view panel. For each panel output:\n"
    "  x_start  left edge in pixels (integer, 0-indexed)\n"
    "  x_end    right edge in pixels (integer)\n"
    '  view     one of "front" "back" "left" "right" "skip"\n'
    '           (use "skip" for diagonal / three-quarter views)\n\n'
    "Constraints:\n"
    "- x_start of first panel = 0, x_end of last panel = {w}\n"
    "- Panels are non-overlapping and cover the full width\n"
    "Return ONLY a JSON object, no markdown, no explanation:\n"
    '{{"panels":[{{"x_start":0,"x_end":320,"view":"front"}},...]}}'
)


class _AISplitWorker(QThread):
    done   = Signal(list, list)   # (paths: list[str], labels: list[str])
    failed = Signal(str)
    status = Signal(str)          # progress messages

    # backend = "ollama" | "claude"
    def __init__(self, url: str, backend: str,
                 ollama_url: str = "http://localhost:11434",
                 model: str      = "llava",
                 api_key: str    = ""):
        super().__init__()
        self._url        = url
        self._backend    = backend
        _u = ollama_url.rstrip("/")
        self._ollama_url = _u if _u.startswith("http") else f"http://{_u}"
        self._model      = model
        self._api_key    = api_key

    # ── image helpers ─────────────────────────────────────────────────────────

    def _load_image(self):
        from PIL import Image
        import io as _io
        if self._url.startswith("http"):
            with urllib.request.urlopen(
                    urllib.request.Request(self._url), timeout=30) as r:
                raw = r.read()
            return Image.open(_io.BytesIO(raw)).convert("RGB")
        return Image.open(self._url).convert("RGB")

    def _encode(self, img, max_dim: int = 1024):
        """Resize to max_dim on the long side and return (b64_str, w, h)."""
        import io as _io, base64
        from PIL import Image
        w, h = img.size
        scale = min(max_dim / w, max_dim / h, 1.0)
        if scale < 1.0:
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        w, h = img.size
        buf = _io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        return base64.b64encode(buf.getvalue()).decode(), w, h

    # ── backend calls ─────────────────────────────────────────────────────────

    def _call_ollama(self, b64: str, w: int, h: int) -> str:
        import json as _json
        prompt = _AI_PROMPT.format(w=w, h=h)
        payload = {
            "model":  self._model,
            "messages": [{
                "role":    "user",
                "content": prompt,
                "images":  [b64],
            }],
            "stream": False,
            "format": "json",   # Ollama structured-output mode
        }
        req = urllib.request.Request(
            f"{self._ollama_url}/api/chat",
            data=_json.dumps(payload).encode(),
            headers={"content-type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            resp = _json.loads(r.read())
        return resp["message"]["content"]

    def _call_claude(self, b64: str, w: int, h: int) -> str:
        import json as _json
        prompt = _AI_PROMPT.format(w=w, h=h)
        payload = {
            "model":      "claude-haiku-4-5-20251001",
            "max_tokens": 512,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image", "source": {
                        "type": "base64", "media_type": "image/jpeg", "data": b64}},
                    {"type": "text", "text": prompt},
                ]
            }]
        }
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=_json.dumps(payload).encode(),
            headers={
                "x-api-key":          self._api_key,
                "anthropic-version":  "2023-06-01",
                "content-type":       "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=45) as r:
            resp = _json.loads(r.read())
        return resp["content"][0]["text"]

    # ── main ──────────────────────────────────────────────────────────────────

    @metrics.timed("turnaround.ai_split")
    def run(self):
        try:
            import json as _json

            self.status.emit(f"Loading image…")
            orig = self._load_image()
            ow, oh = orig.size

            # Use a smaller max_dim for Ollama — local models can be slow with large images
            max_dim = 768 if self._backend == "ollama" else 1024
            self.status.emit(f"Encoding image for {self._backend}…")
            b64, aw, ah = self._encode(orig, max_dim)

            self.status.emit(
                f"Asking {self._model if self._backend == 'ollama' else 'Claude'} "
                f"to identify panels…")

            if self._backend == "ollama":
                text = self._call_ollama(b64, aw, ah)
            else:
                text = self._call_claude(b64, aw, ah)

            # Strip markdown fences that models sometimes add
            text = text.strip()
            if "```" in text:
                inner = text.split("```")[1]
                text  = inner[4:] if inner.startswith("json") else inner

            panels = _json.loads(text.strip())["panels"]

            # Scale coordinates back to original image dimensions
            up = ow / aw if aw != ow else 1.0

            self.status.emit("Cropping panels…")
            paths:  list[str] = []
            labels: list[str] = []
            for idx, p in enumerate(panels):
                x0 = max(0,  int(round(p["x_start"] * up)))
                x1 = min(ow, int(round(p["x_end"]   * up)))
                if x1 <= x0:
                    continue
                tmp = tempfile.NamedTemporaryFile(
                    suffix=".jpg", delete=False, prefix=f"ta_ai{idx}_")
                orig.crop((x0, 0, x1, oh)).save(tmp.name, format="JPEG", quality=95)
                tmp.close()
                paths.append(tmp.name)
                labels.append(str(p.get("view", "skip")).lower())

            self.done.emit(paths, labels)

        except ImportError:
            self.failed.emit("Pillow not installed — run: pip install Pillow")
        except Exception as e:
            self.failed.emit(str(e))


# ── widget ────────────────────────────────────────────────────────────────────

class TurnaroundSplitWidget(QWidget):
    assignment_changed = Signal()

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # ── mode toggle ──────────────────────────────────────────────────────
        mode_row = QHBoxLayout()
        mode_row.setSpacing(4)
        mode_row.addWidget(QLabel("Split:"))
        self._btn_auto = QPushButton("Auto")
        self._btn_auto.setFixedHeight(20)
        self._btn_auto.clicked.connect(lambda: self._set_mode(False))
        self._btn_ai = QPushButton("✦ AI")
        self._btn_ai.setFixedHeight(20)
        self._btn_ai.clicked.connect(lambda: self._set_mode(True))
        mode_row.addWidget(self._btn_auto)
        mode_row.addWidget(self._btn_ai)
        mode_row.addStretch()
        layout.addLayout(mode_row)

        # ── AI config panel (hidden until AI mode) ───────────────────────────
        self._ai_panel = QWidget()
        ai_layout = QVBoxLayout(self._ai_panel)
        ai_layout.setContentsMargins(0, 0, 0, 0)
        ai_layout.setSpacing(3)

        # Backend selector
        be_row = QHBoxLayout()
        be_row.setSpacing(4)
        lbl = QLabel("Backend:")
        lbl.setStyleSheet(_LBL_SS)
        be_row.addWidget(lbl)
        self._backend_combo = QComboBox()
        self._backend_combo.addItems(["Ollama (local)", "Claude (Anthropic)"])
        self._backend_combo.setStyleSheet(
            "QComboBox{" + _FIELD_SS + "}"
            "QComboBox::drop-down{border:none;}"
            "QComboBox QAbstractItemView{"
            "background:#232428;color:#e6e7ea;"
            "selection-background-color:#3a3c42;border:1px solid #3a3c42;}")
        self._backend_combo.currentIndexChanged.connect(self._on_backend_changed)
        be_row.addWidget(self._backend_combo, 1)
        ai_layout.addLayout(be_row)

        # Ollama fields
        self._ollama_fields = QWidget()
        of_layout = QVBoxLayout(self._ollama_fields)
        of_layout.setContentsMargins(0, 0, 0, 0)
        of_layout.setSpacing(3)

        url_row = QHBoxLayout()
        url_row.setSpacing(4)
        ul = QLabel("URL:")
        ul.setStyleSheet(_LBL_SS)
        url_row.addWidget(ul)
        self._ollama_url = QLineEdit("http://localhost:11434")
        self._ollama_url.setStyleSheet(_FIELD_SS)
        self._ollama_url.setPlaceholderText("http://192.168.x.x:11434")
        self._ollama_url.editingFinished.connect(self._fetch_ollama_models)
        url_row.addWidget(self._ollama_url, 1)
        of_layout.addLayout(url_row)

        model_row = QHBoxLayout()
        model_row.setSpacing(4)
        ml = QLabel("Model:")
        ml.setStyleSheet(_LBL_SS)
        model_row.addWidget(ml)
        self._model_combo = QComboBox()
        self._model_combo.addItems([
            "llava", "llava:13b", "llama3.2-vision",
            "minicpm-v", "moondream", "bakllava",
        ])
        self._model_combo.setEditable(True)
        self._model_combo.setStyleSheet(
            "QComboBox{" + _FIELD_SS + "}"
            "QComboBox::drop-down{border:none;}"
            "QComboBox QAbstractItemView{"
            "background:#232428;color:#e6e7ea;"
            "selection-background-color:#3a3c42;border:1px solid #3a3c42;}")
        model_row.addWidget(self._model_combo, 1)
        self._model_refresh_btn = QPushButton("↺")
        self._model_refresh_btn.setFixedWidth(24)
        self._model_refresh_btn.setStyleSheet(
            "QPushButton{background:#232428;color:#e6e7ea;font-size:9px;"
            "border:1px solid #3a3c42;border-radius:3px;padding:1px 4px;}"
            "QPushButton:hover{background:#22284a;}"
        )
        self._model_refresh_btn.setToolTip("Load installed models from Ollama server")
        self._model_refresh_btn.clicked.connect(self._fetch_ollama_models)
        model_row.addWidget(self._model_refresh_btn)
        of_layout.addLayout(model_row)

        ai_layout.addWidget(self._ollama_fields)

        # Claude API key field
        self._claude_fields = QWidget()
        cf_layout = QHBoxLayout(self._claude_fields)
        cf_layout.setContentsMargins(0, 0, 0, 0)
        cf_layout.setSpacing(4)
        kl = QLabel("API key:")
        kl.setStyleSheet(_LBL_SS)
        cf_layout.addWidget(kl)
        self._api_key_input = QLineEdit()
        self._api_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key_input.setPlaceholderText("sk-ant-… or set ANTHROPIC_API_KEY")
        self._api_key_input.setStyleSheet(_FIELD_SS)
        cf_layout.addWidget(self._api_key_input, 1)
        ai_layout.addWidget(self._claude_fields)
        self._claude_fields.setVisible(False)

        layout.addWidget(self._ai_panel)
        self._ai_panel.setVisible(False)

        # ── status label ─────────────────────────────────────────────────────
        self._status = QLabel("Connect turnaround URL to load")
        self._status.setStyleSheet("color:#6b6d75;font-size:10px;")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        # ── thumbnail scroll row ─────────────────────────────────────────────
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFixedHeight(_THUMB_H + 36)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("border:none;background:transparent;")
        self._thumb_container = QWidget()
        self._thumbs_row = QHBoxLayout(self._thumb_container)
        self._thumbs_row.setSpacing(4)
        self._thumbs_row.setContentsMargins(0, 0, 0, 0)
        scroll.setWidget(self._thumb_container)
        layout.addWidget(scroll)

        self._cells:    list[tuple[QLabel, QComboBox]] = []
        self._paths:    list[str] = []
        self._ai_mode:  bool      = False
        self._last_url: str       = ""
        # Keep every in-flight worker referenced until it actually finishes —
        # replacing self._worker on each load_url() call (as before) drops the
        # Python-side reference to a still-running QThread, and PySide6 hard
        # crashes the whole process ("QThread: Destroyed while thread is still
        # running") instead of raising a catchable exception.
        self._workers: list[QThread] = []
        # Bumped on every load_url() call so a worker started by an earlier
        # selection can detect it's been superseded. Without this, selecting
        # image B before image A's split finishes lets A's _on_done still fire
        # later and *append* stale cells on top of B's (build_cells doesn't
        # clear first), then index the wrong-length paths list -> IndexError
        # inside a Qt slot with no surrounding try/except.
        self._load_gen: int = 0

        self._set_mode(False)

    # ── public API ────────────────────────────────────────────────────────────

    def load_url(self, url: str):
        self._load_gen += 1
        gen = self._load_gen
        self._last_url = url
        if not url:
            self._status.setText("Connect turnaround URL to load")
            return
        is_local = not url.startswith("http")
        if is_local and not Path(url).is_file():
            self._status.setText("Waiting for a valid URL or local file path…")
            return

        self._clear_cells()

        if self._ai_mode:
            backend = ("claude"
                       if self._backend_combo.currentIndex() == 1
                       else "ollama")
            if backend == "claude":
                api_key = (self._api_key_input.text().strip()
                           or os.environ.get("ANTHROPIC_API_KEY", ""))
                if not api_key:
                    self._status.setText(
                        "Claude mode: enter an API key or set ANTHROPIC_API_KEY.")
                    return
                worker = _AISplitWorker(url, "claude", api_key=api_key)
            else:
                worker = _AISplitWorker(
                    url, "ollama",
                    ollama_url=self._ollama_url.text().strip() or "http://localhost:11434",
                    model=self._model_combo.currentText().strip() or "llava",
                )
            worker.done.connect(
                lambda paths, labels, g=gen:
                    self._on_ai_done(paths, labels) if g == self._load_gen else None
            )
            worker.status.connect(self._status.setText)
        else:
            worker = _SplitWorker(url)
            worker.done.connect(
                lambda paths, g=gen: self._on_done(paths) if g == self._load_gen else None
            )
            self._status.setText("Splitting…")

        worker.failed.connect(self._on_fail)
        worker.finished.connect(
            lambda w=worker: self._workers.remove(w) if w in self._workers else None
        )
        self._workers.append(worker)
        worker.start()

    def get_assignments(self) -> dict[str, str]:
        result = {}
        for i, (_, combo) in enumerate(self._cells):
            view = combo.currentText()
            if view != "Skip" and i < len(self._paths):
                result[view.lower()] = self._paths[i]
        return result

    # ── private ───────────────────────────────────────────────────────────────

    def _set_mode(self, ai: bool):
        self._ai_mode = ai
        self._btn_auto.setStyleSheet(_BTN_ACTIVE if not ai else _BTN_BASE)
        self._btn_ai  .setStyleSheet(_BTN_ACTIVE if ai     else _BTN_BASE)
        self._ai_panel.setVisible(ai)
        if self._last_url:
            self.load_url(self._last_url)

    def _fetch_ollama_models(self):
        import json as _json
        raw = self._ollama_url.text().strip() or "http://localhost:11434"
        url = raw if raw.startswith("http") else f"http://{raw}"
        self._ollama_url.setText(url)
        try:
            with urllib.request.urlopen(
                    f"{url.rstrip('/')}/api/tags", timeout=5) as r:
                data = _json.loads(r.read())
            names = [m["name"] for m in data.get("models", [])]
            if not names:
                return
            cur = self._model_combo.currentText()
            self._model_combo.clear()
            self._model_combo.addItems(names)
            idx = self._model_combo.findText(cur)
            self._model_combo.setCurrentIndex(idx if idx >= 0 else 0)
        except Exception:
            pass  # keep existing list if server unreachable

    def _on_backend_changed(self, idx: int):
        self._ollama_fields.setVisible(idx == 0)
        self._claude_fields.setVisible(idx == 1)
        if self._last_url and self._ai_mode:
            self.load_url(self._last_url)

    def _clear_cells(self):
        for thumb, combo in self._cells:
            thumb.deleteLater(); combo.deleteLater()
        self._cells.clear()
        while self._thumbs_row.count():
            item = self._thumbs_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    _DEFAULT_VIEWS: dict[int, list[str]] = {
        2: ["Front", "Back"],
        3: ["Front", "Left", "Back"],
        4: ["Front", "Right", "Back", "Left"],
        5: ["Front", "Skip", "Right", "Skip", "Back"],
    }

    def _build_cells(self, n: int, labels: list[str] | None = None):
        cap = {"front": "Front", "back": "Back",
               "left": "Left", "right": "Right", "skip": "Skip"}
        defaults = (
            [cap.get(l, "Skip") for l in labels]
            if labels else
            self._DEFAULT_VIEWS.get(n, ["Front", "Right", "Back", "Left"])
        )
        for i in range(n):
            col = QVBoxLayout(); col.setSpacing(2)

            thumb = QLabel()
            thumb.setFixedSize(_THUMB_W, _THUMB_H)
            thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
            thumb.setStyleSheet("background:#191a1d80;border:1px solid #3a3c42;")
            col.addWidget(thumb)

            combo = QComboBox()
            combo.addItems(_VIEWS)
            combo.setCurrentText(defaults[i] if i < len(defaults) else "Skip")
            combo.setFixedWidth(_THUMB_W)
            combo.setStyleSheet("""
                QComboBox{font-size:9px;background:#1a1f36;color:#e6e7ea;
                          border:1px solid #3a3c42;border-radius:3px;padding:1px 4px;}
                QComboBox::drop-down{border:none;}
                QComboBox QAbstractItemView{background:#1a1f36;color:#e6e7ea;
                    selection-background-color:#3a3c42;border:1px solid #3a3c42;}
            """)
            combo.currentIndexChanged.connect(self.assignment_changed)
            col.addWidget(combo)

            wrapper = QWidget(); wrapper.setLayout(col)
            self._thumbs_row.addWidget(wrapper)
            self._cells.append((thumb, combo))

        self._thumbs_row.addStretch()

    def _apply_thumbs(self, paths: list[str]):
        for i, (thumb, _) in enumerate(self._cells):
            pix = QPixmap(paths[i]).scaled(
                _THUMB_W, _THUMB_H,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            thumb.setPixmap(pix)
            thumb.setStyleSheet("background:#191a1d80;border:1px solid #6fbf73;")

    def _on_done(self, paths: list[str]):
        self._paths = paths
        self._build_cells(len(paths))
        self._apply_thumbs(paths)
        self._status.setText(f"{len(paths)} panels detected — assign each view:")
        self.assignment_changed.emit()

    def _on_ai_done(self, paths: list[str], labels: list[str]):
        self._paths = paths
        self._build_cells(len(paths), labels)
        self._apply_thumbs(paths)
        self._status.setText(f"{len(paths)} panels — AI-assigned views (editable):")
        self.assignment_changed.emit()

    def _on_fail(self, err: str):
        self._status.setText(f"Error: {err[:140]}")


# ── node ──────────────────────────────────────────────────────────────────────

class TurnaroundSplitNode(Node):
    W = 360

    def __init__(self):
        super().__init__("Turnaround Split", "#0f4c5c")

        self._widget = TurnaroundSplitWidget()
        self.set_content(self._widget)

        self.port_url = self.add_input("turnaround_url")

        self.port_front = self.add_output("front_img")
        self.port_back  = self.add_output("back_img")
        self.port_left  = self.add_output("left_img")
        self.port_right = self.add_output("right_img")

        self.port_url.on_value_changed = self._on_url
        self._widget.assignment_changed.connect(self._emit_outputs)

    def _on_url(self, url: str):
        self._widget.load_url(url)

    def _emit_outputs(self):
        a = self._widget.get_assignments()
        self.port_front.set_value(a.get("front", ""))
        self.port_back .set_value(a.get("back",  ""))
        self.port_left .set_value(a.get("left",  ""))
        self.port_right.set_value(a.get("right", ""))
