"""
ViewerNode — embeds Google <model-viewer> inside QWebEngineView.

The URL arrives via two independent paths so either alone is enough:
  1. GenerateWidget.model_ready Signal → main_window wires directly to load_model()
     (QObject-to-QObject, guaranteed main-thread, most reliable)
  2. Port value propagation → also calls load_model()
     (may sometimes be on worker thread, kept as backup)

The widget is the 3D view, a row of mesh stats and a status line. The URL field
and the Fullscreen/Save/Copy buttons were node-era chrome: it lives in the results
window now (ui/glb_gallery.py), which gathers meshes off disk — so there is no URL
to paste, the file is already saved, and the window itself is the fullscreen.

Stats come from services/mesh_info, which reads the glTF header rather than the
geometry, and are shown twice: as selectable rows under the view, and burned into
the page as an overlay so they survive a screenshot or a saved copy of the HTML.
"""
from __future__ import annotations
import hashlib
import http.server
import socket
import sys
import tempfile
import threading
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QPushButton, QLabel, QSizePolicy, QFrame,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebEngineCore import QWebEngineSettings, QWebEnginePage
from PySide6.QtCore import Qt, QTimer, QThread, Signal, QUrl, QMetaObject, Q_ARG, Slot
from PySide6.QtGui import QDesktopServices

from services import mesh_info
from ui import theme
from ui.node import Node, keep_until_finished

# What <model-viewer> can render. Everything else in the pipeline (FBX, USD) is a
# delivery format, not a preview format.
VIEWABLE_EXTS = {".glb", ".gltf"}


# ── local file HTTP server (avoids file:// cross-origin block in Chromium) ────

class _LocalFileServer:
    """Serves local files over http://127.0.0.1 on a random port."""

    def __init__(self):
        self._port: int = 0
        self._files: dict[str, str] = {}   # url_path → local_path
        self._lock = threading.Lock()
        self._started = False

    def _start(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self._port = s.getsockname()[1]
        files = self._files

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                local = files.get(self.path)
                if not local:
                    self.send_response(404)
                    self.end_headers()
                    return
                p = Path(local)
                if not p.exists():
                    self.send_response(404)
                    self.end_headers()
                    return
                try:
                    data = p.read_bytes()
                except Exception as exc:
                    print(f"[Viewer server] ERROR reading {p}: {exc!r}", flush=True)
                    self.send_response(500)
                    self.end_headers()
                    return
                ext = p.suffix.lower()
                ct = {
                    "html": "text/html; charset=utf-8",
                    "js":   "application/javascript",
                    "glb":  "model/gltf-binary",
                    "gltf": "model/gltf+json",
                    "obj":  "text/plain",
                    "usdz": "model/vnd.usdz+zip",
                }.get(ext.lstrip("."), "application/octet-stream")
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except Exception as exc:
                    print(f"[Viewer server] ERROR sending {p.name}: {exc!r}", flush=True)
            def log_message(self, *a): pass

        srv = http.server.HTTPServer(("127.0.0.1", self._port), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self._started = True

    def to_url(self, local_path: str) -> str:
        with self._lock:
            if not self._started:
                self._start()
        token    = hashlib.md5(local_path.encode()).hexdigest()[:12]
        ext      = Path(local_path).suffix
        url_path = f"/{token}{ext}"
        self._files[url_path] = local_path
        return f"http://127.0.0.1:{self._port}{url_path}"


_file_server = _LocalFileServer()


# ── temp file pool ────────────────────────────────────────────────────────────

_pool: list[Path] = []

def _temp_file_url(url: str = "", name: str = "",
                   rows: list[tuple[str, str]] | None = None,
                   notes: list[str] | None = None) -> str:
    html = _make_html(url, name, rows, notes)
    tmp = tempfile.NamedTemporaryFile(
        suffix=".html", delete=False, mode="w",
        encoding="utf-8", prefix="mvl3d_"
    )
    tmp.write(html)
    tmp.close()
    p = Path(tmp.name)
    _pool.append(p)
    while len(_pool) > 10:
        try:
            _pool.pop(0).unlink(missing_ok=True)
        except Exception:
            pass
    return _file_server.to_url(str(p))


# ── model-viewer JS (bundled locally, CDN fallback) ───────────────────────────

def _model_viewer_js_url() -> str:
    """Return an http://127.0.0.1 URL for the bundled model-viewer.min.js.
    Falls back to Google CDN only if the local file is missing."""
    if getattr(sys, "frozen", False):
        p = Path(sys._MEIPASS) / "styles" / "model-viewer.min.js"
    else:
        p = Path(__file__).parent.parent.parent / "styles" / "model-viewer.min.js"
    if p.exists():
        return _file_server.to_url(str(p))
    return "https://ajax.googleapis.com/ajax/libs/model-viewer/3.5.0/model-viewer.min.js"


# ── HTML ──────────────────────────────────────────────────────────────────────

_HTML = """\
<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0">
<style>
  *{{margin:0;padding:0;box-sizing:border-box}}
  html,body{{width:100%;height:100%;background:#0d1017;overflow:hidden}}
  model-viewer{{
    width:100%;height:100%;
    --poster-color:#0d1017;
    background-color:#0d1017;
  }}
  #ph{{width:100vw;height:100vh;display:flex;flex-direction:column;
       align-items:center;justify-content:center;
       color:#1e293b;font-family:monospace;font-size:13px;gap:8px}}
  /* Stats over the model. Pointer-events off so it never eats a drag meant
     for the camera — the panel sits in the corner you orbit through. */
  #info{{position:fixed;top:10px;left:10px;pointer-events:none;
         background:rgba(13,16,23,.72);border:1px solid #2a2f3a;border-radius:4px;
         padding:6px 9px;font-family:Consolas,monospace;font-size:11px;
         color:#c8ccd4;line-height:1.55;backdrop-filter:blur(2px)}}
  #info b{{color:#e6e7ea;font-weight:600}}
  #info .k{{color:#7d818b;display:inline-block;min-width:66px}}
  #info .w{{color:#d9a54c;margin-top:4px;max-width:34ch;white-space:normal}}
</style>
<script type="module" src="{mv_js_url}"></script>
</head>
<body>{body}{info}</body>
</html>"""

_PH   = '<div id="ph"><span style="font-size:36px">⬡</span><span>waiting for model…</span></div>'
_MV   = ('<model-viewer src="{url}" auto-rotate camera-controls autoplay '
         'tone-mapping="commerce" '
         'shadow-intensity="1" shadow-softness="1" '
         'exposure="1.0" '
         'loading="eager">'
         '</model-viewer>')


def _info_html(name: str, rows: list[tuple[str, str]],
               notes: list[str] | None = None) -> str:
    """The stats panel, burned into the page rather than drawn over it in Qt.

    In the page as well as in the panel because the two are read in different
    situations: the Qt rows are what you check while working, and the overlay is
    what is there when the view is fullscreened, screenshotted for a review, or
    the HTML is saved and sent to someone — which is exactly when an advisory
    note about the up axis needs to travel with the picture.
    """
    if not rows:
        return ""
    esc = _escape
    body = "".join(
        f'<div><span class="k">{esc(k)}</span><b>{esc(v)}</b></div>'
        for k, v in rows)
    head = f'<div style="margin-bottom:3px"><b>{esc(name)}</b></div>' if name else ""
    warn = "".join(f'<div class="w">⚠ {esc(n)}</div>' for n in (notes or []))
    return f'<div id="info">{head}{body}{warn}</div>'


def _escape(text: str) -> str:
    """Minimal HTML escaping — a filename can contain & or <."""
    return (str(text).replace("&", "&amp;")
                     .replace("<", "&lt;")
                     .replace(">", "&gt;"))


def _make_html(url: str = "", name: str = "",
               rows: list[tuple[str, str]] | None = None,
               notes: list[str] | None = None) -> str:
    return _HTML.format(
        mv_js_url=_model_viewer_js_url(),
        body=_MV.format(url=url) if url else _PH,
        info=_info_html(name, rows or [], notes) if url else "",
    )


# ── Web view ──────────────────────────────────────────────────────────────────

class _Page(QWebEnginePage):
    """Custom page that forwards JS console errors to stdout for diagnostics."""

    def javaScriptConsoleMessage(self, level, message, line, source):
        # level arrives as JavaScriptConsoleMessageLevel, not an int: int(level)
        # raises TypeError, and this is an override called from Qt's event loop —
        # so every console line the page emitted (model-viewer emits WebGL
        # warnings routinely) raised out of processEvents instead of logging.
        try:
            code = int(getattr(level, "value", level))
        except (TypeError, ValueError):
            code = -1
        tag = {0: "INFO", 1: "WARN", 2: "ERR "}.get(code, "?   ")
        src = (source or "").split("/")[-1][:40]
        print(f"[Viewer JS {tag}] {src}:{line}  {message}", flush=True)


class _WebView(QWebEngineView):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setPage(_Page(self))
        s = self.settings()
        s.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled,              True)
        s.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        s.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls,   True)
        s.setAttribute(QWebEngineSettings.WebAttribute.WebGLEnabled,                   True)
        s.setAttribute(QWebEngineSettings.WebAttribute.Accelerated2dCanvasEnabled,     True)
        self.loadFinished.connect(self._on_load_finished)
        self.load(QUrl(_temp_file_url("")))

    def _on_load_finished(self, ok: bool):
        if not ok:
            print(f"[Viewer] page load FAILED: {self.url().toString()[:80]}", flush=True)

    def show_model(self, url: str, name: str = "",
                   rows: list[tuple[str, str]] | None = None,
                   notes: list[str] | None = None):
        """Must be called on the main thread."""
        self.load(QUrl(_temp_file_url(url, name, rows, notes)))


# ── Fullscreen dialog ─────────────────────────────────────────────────────────

class _Downloader(QThread):
    done  = Signal(str)
    error = Signal(str)

    def __init__(self, url: str, dest: str):
        super().__init__()
        self.url  = url
        self.dest = dest

    def run(self):
        try:
            from services.stages import fetch
            self.done.emit(fetch.run(self.url, dest=self.dest))
        except Exception as e:
            self.error.emit(str(e))


# ── Viewer widget ─────────────────────────────────────────────────────────────

class ViewerWidget(QWidget):
    def __init__(self):
        super().__init__()
        self._current_url = ""
        self._orig_url    = ""
        self._fetch_dl: _Downloader | None = None
        self._in_flight: set[str] = set()

        vl = QVBoxLayout(self)
        vl.setContentsMargins(4, 4, 4, 6)
        vl.setSpacing(4)

        # embedded view — takes all the height there is. The fixed 300px it used
        # to carry was sized for a node on the canvas; in a window that left the
        # mesh occupying a third of the panel with empty space under it.
        self._web = _WebView()
        self._web.setMinimumHeight(220)
        self._web.setSizePolicy(QSizePolicy.Policy.Expanding,
                                QSizePolicy.Policy.Expanding)
        vl.addWidget(self._web, 1)

        # ── mesh stats ───────────────────────────────────────────────────────
        # Selectable, unlike the overlay in the page: a triangle count usually
        # ends up pasted into a ticket or a chat.
        self._stats = QFrame()
        self._stats.setStyleSheet(
            f"QFrame{{background:{theme.CTRL};border:1px solid {theme.OUTLINE};"
            f"border-radius:{theme.R_XS}px;}}")
        stats_box = QVBoxLayout(self._stats)
        stats_box.setContentsMargins(8, 5, 8, 5)
        stats_box.setSpacing(4)
        grid_host = QWidget()
        grid_host.setStyleSheet("background:transparent;border:none;")
        self._stats_grid = QGridLayout(grid_host)
        self._stats_grid.setContentsMargins(0, 0, 0, 0)
        self._stats_grid.setHorizontalSpacing(14)
        self._stats_grid.setVerticalSpacing(2)
        stats_box.addWidget(grid_host)
        # Advisory lines under the counts — see MeshInfo.notes(). Amber, because
        # it is something to look at, not something that has gone wrong.
        self._stats_note = QLabel("")
        self._stats_note.setWordWrap(True)
        self._stats_note.setVisible(False)
        self._stats_note.setStyleSheet(
            f"color:{theme.WARN};font-size:{theme.FS_SMALL}px;"
            f"border:none;background:transparent;")
        stats_box.addWidget(self._stats_note)
        self._stats.setVisible(False)
        vl.addWidget(self._stats)

        # status
        self._status = QLabel("Waiting for model…")
        self._status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status.setStyleSheet("color:#6b6d75;font-size:10px;")
        vl.addWidget(self._status)

    # ── stats panel ───────────────────────────────────────────────────────────

    def _show_stats(self, rows: list[tuple[str, str]],
                    notes: list[str] | None = None):
        """Lay the (label, value) pairs out in two columns, or hide the panel.

        Two columns because the panel sits under a 3D view whose height is the
        point: eight rows stacked would take a fifth of it.
        """
        notes = notes or []
        self._stats_note.setText("⚠  " + "  ·  ".join(notes) if notes else "")
        self._stats_note.setVisible(bool(notes))
        while self._stats_grid.count():
            item = self._stats_grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        if not rows:
            self._stats.setVisible(False)
            return
        per_col = (len(rows) + 1) // 2
        for i, (key, value) in enumerate(rows):
            row, col = i % per_col, (i // per_col) * 2
            k = QLabel(key)
            k.setStyleSheet(
                f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;"
                f"border:none;background:transparent;")
            v = QLabel(value)
            v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            v.setStyleSheet(
                f"color:{theme.INK};font-family:{theme.FONT_MONO};"
                f"font-size:{theme.FS_SMALL}px;border:none;background:transparent;")
            self._stats_grid.addWidget(k, row, col)
            self._stats_grid.addWidget(v, row, col + 1)
        self._stats_grid.setColumnStretch(1, 1)
        self._stats_grid.setColumnStretch(3, 1)
        self._stats.setVisible(True)

    def set_placeholder(self, msg: str):
        """Say why the view is empty, without pretending something loaded."""
        self._status.setText(msg)
        self._status.setStyleSheet("color:#6b6d75;font-size:10px;")
        self._show_stats([])

    # ── public slot (QWidget = QObject → safe to call cross-thread via Signal) ──

    @Slot(str)
    def load_model(self, url: str):
        if not url:
            return
        # model-viewer is a glTF renderer. Handing it an FBX or a USD layer —
        # which is what happens when the USD Packager's output is wired straight
        # in — produced a blank view and no explanation, so say so instead.
        ext = Path(url.split("?")[0]).suffix.lower()
        if ext and ext not in VIEWABLE_EXTS:
            self._status.setText(
                f"{ext} cannot be previewed — this viewer renders glTF/GLB. "
                "Wire the mesh output (before FBX/USD conversion) instead.")
            self._status.setStyleSheet("color:#d9a54c;font-size:10px;")
            return
        self._orig_url = url
        from PySide6.QtCore import QUrl as _QUrl
        qurl = _QUrl(url)
        if qurl.isLocalFile():
            self._display(qurl.toLocalFile(), url)
        elif Path(url).exists():
            self._display(url, url)
        else:
            # Remote URL — download to a temp file and serve via local HTTP server.
            # Serving from http://127.0.0.1 gives model-viewer a real origin so
            # fal.ai's CDN doesn't reject the fetch as a null-origin CORS request.
            # A generate node announces its result twice — model_ready and the
            # model_url port — so a viewer wired to both is asked to load the
            # same URL twice. Downloading it twice is merely wasteful; the crash
            # was that the second _Downloader overwrote the first while it was
            # still running. Both are fixed here: in-flight URLs are not
            # re-fetched, and every thread is held until finished().
            if url in self._in_flight:
                return
            self._status.setText("Downloading model…")
            self._status.setStyleSheet("color:#d9a54c;font-size:10px;")
            fname_part = url.split("?")[0].rsplit("/", 1)[-1]
            suffix = ("." + fname_part.rsplit(".", 1)[-1]) if "." in fname_part else ".glb"
            tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False, prefix="mvl3d_dl_")
            tmp.close()
            self._in_flight.add(url)
            dl = _Downloader(url, tmp.name)
            _Q = Qt.ConnectionType.QueuedConnection
            dl.done.connect(lambda p, u=url: self._on_fetched(p, u), _Q)
            dl.error.connect(lambda e, u=url: self._fetch_err(e, u), _Q)
            keep_until_finished(self, dl)
            self._fetch_dl = dl
            dl.start()

    def _on_fetched(self, local_path: str, url: str):
        self._in_flight.discard(url)
        self._display(local_path, url)

    def _display(self, local_path: str, orig_url: str):
        serve_url = _file_server.to_url(local_path)
        fname = orig_url.split("/")[-1].split("?")[0] or "model.glb"
        print(f"[Viewer] show: {serve_url[:80]}")
        self._current_url = serve_url
        # Read off the local copy, before the page is built: both the panel and
        # the overlay in the page show the same numbers, from one parse. Failure
        # is not worth reporting — the mesh still renders, and read_or_none
        # covers a file model-viewer can draw but glTF-JSON parsing cannot
        # (a .gltf whose buffers are elsewhere, a truncated download).
        info = mesh_info.read_or_none(local_path)
        rows = info.rows() if info is not None else []
        notes = info.notes() if info is not None else []
        self._show_stats(rows, notes)
        self._status.setText(
            f"✓  {fname}" + (f"   {info.one_line()}" if info else ""))
        self._status.setStyleSheet("color:#6fbf73;font-size:10px;")
        self._web.show_model(serve_url, fname, rows, notes)

    def _fetch_err(self, err: str, url: str = ""):
        self._in_flight.discard(url)
        self._status.setText(f"Download failed: {err[:80]}")
        self._status.setStyleSheet("color:#e0675f;font-size:10px;")

    # ── actions ───────────────────────────────────────────────────────────────


class ViewerNode(Node):
    W = 380   # wider viewport for clearer 3D preview

    def __init__(self):
        super().__init__("3D Viewer", "#7c2d12")
        self._widget = ViewerWidget()
        self.set_content(self._widget)
        self.port_model_url = self.add_input("model_url")
        # Port chain — marshal to main thread via QueuedConnection so
        # QWebEngineView.load() is never called from a worker thread.
        _w = self._widget
        def _load_on_main(url: str):
            QMetaObject.invokeMethod(
                _w, "load_model",
                Qt.ConnectionType.QueuedConnection,
                Q_ARG(str, url),
            )
        self.port_model_url.on_value_changed = _load_on_main
