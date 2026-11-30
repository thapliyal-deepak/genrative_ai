"""
TestAssetNode — provides pre-wired test images so the pipeline can be
validated without a real database connection or fal.ai key.

All URLs are stable public images that work well for image-to-3D models
(clean backgrounds, single objects, good lighting).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QListWidget, QListWidgetItem, QLineEdit,
    QPushButton, QSizePolicy, QFrame, QFileDialog,
)
from PySide6.QtCore import Qt, Signal, QThread, QSize, QTimer
from PySide6.QtGui import QPixmap, QImage
from ui.node import Node, keep_until_finished
import urllib.request

if getattr(sys, "frozen", False):
    _LOCAL_IMAGES_DIR = Path(sys._MEIPASS) / "test_images"
else:
    _LOCAL_IMAGES_DIR = Path(__file__).resolve().parents[2] / "test_images"
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}


# ── Test image catalogue ──────────────────────────────────────────────────────

TEST_IMAGES: list[dict] = [
    # ── Humanoid character tests (primary use case: rig + animate pipeline) ────
    {
        "name":  "T-pose Character",
        "tag":   "humanoid · T-pose · rig & skin test  ↓ paste URL",
        "url":   "",
        "hint":  "T-pose URL — e.g. from hub.vroid.com, readyplayer.me, or any front-facing humanoid (arms horizontal)",
    },
    {
        "name":  "A-pose Character",
        "tag":   "humanoid · A-pose · animation test  ↓ paste URL",
        "url":   "",
        "hint":  "A-pose URL — e.g. from hub.vroid.com, readyplayer.me, or any front-facing humanoid (arms ~45° down)",
    },
    # ── Objects ────────────────────────────────────────────────────────────────
    {
        "name":  "Sneaker (Nike Air Force)",
        "tag":   "footwear · clean bg",
        "url":   "https://images.unsplash.com/photo-1542291026-7eec264c27ff?w=800&q=80",
    },
    {
        "name":  "Wooden Chair",
        "tag":   "furniture · product shot",
        "url":   "https://images.unsplash.com/photo-1555041469-a586c61ea9bc?w=800&q=80",
    },
    {
        "name":  "Red Apple",
        "tag":   "organic · simple shape",
        "url":   "https://images.unsplash.com/photo-1568702846914-96b305d2aaeb?w=800&q=80",
    },
    {
        "name":  "Backpack",
        "tag":   "wearable · props",
        "url":   "https://images.unsplash.com/photo-1553062407-98eeb64c6a62?w=800&q=80",
    },
    {
        "name":  "Vintage Camera",
        "tag":   "prop · mechanical detail",
        "url":   "https://images.unsplash.com/photo-1526170375885-4d8ecf77b99f?w=800&q=80",
    },
    {
        "name":  "Motorcycle Helmet",
        "tag":   "hard surface · smooth",
        "url":   "https://images.unsplash.com/photo-1558618666-fcd25c85cd64?w=800&q=80",
    },
    {
        "name":  "Coffee Mug",
        "tag":   "simple object · cylinder",
        "url":   "https://images.unsplash.com/photo-1514228742587-6b1558fcca3d?w=800&q=80",
    },
    {
        "name":  "Potted Cactus",
        "tag":   "organic · foliage",
        "url":   "https://images.unsplash.com/photo-1459411552884-841db9b3cc2a?w=800&q=80",
    },
    {
        "name":  "Basketball",
        "tag":   "sphere · sports",
        "url":   "https://images.unsplash.com/photo-1546519638-68e109498ffc?w=800&q=80",
    },
    # ── fal.ai example characters ──────────────────────────────────────────────
    {
        "name":  "Astronaut Figure (fal.ai)",
        "tag":   "humanoid · suited · full body",
        "url":   "https://storage.googleapis.com/falserverless/model_tests/hunyuan3d/astronaut.webp",
    },
    {
        "name":  "Toy Robot (fal.ai)",
        "tag":   "character · hard surface · bipedal",
        "url":   "https://storage.googleapis.com/falserverless/model_tests/tripo/toy_robot.webp",
    },
    {
        "name":  "Corgi Dog (fal.ai)",
        "tag":   "character · animal · quadruped",
        "url":   "https://storage.googleapis.com/falserverless/model_tests/tripo/corgi.webp",
    },
    # ── Custom ─────────────────────────────────────────────────────────────────
    {
        "name":  "Custom URL…",
        "tag":   "paste your own image URL",
        "url":   "",
    },
]


# ── Thumbnail loader ──────────────────────────────────────────────────────────

class _ThumbLoader(QThread):
    """Fetches one thumbnail. Emits a QImage — never a QPixmap.

    QPixmap is a paint device tied to the platform's graphics system and is not
    safe to touch outside the GUI thread. Building one here, with a dozen of
    these running at once during startup, faulted the process: crash.log showed
    "Windows fatal exception: access violation" with every thread stack inside
    this run(), and no Python error to go with it. QImage is a plain raster
    buffer and is safe off-thread, so the decode and the scale happen here and
    the conversion happens in the slot on the GUI side.
    """

    done = Signal(int, QImage)    # row_index, image

    def __init__(self, idx: int, url: str):
        super().__init__()
        self.idx = idx
        self.url = url

    def run(self):
        try:
            req = urllib.request.Request(
                self.url,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read()
            img = QImage()
            if not img.loadFromData(data):
                return
            img = img.scaled(
                48, 48,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.done.emit(self.idx, img)
        except Exception:
            pass


def _load_local_images() -> list[dict]:
    """Return TEST_IMAGES-format entries for images in the test_images/ folder."""
    if not _LOCAL_IMAGES_DIR.is_dir():
        return []
    entries = []
    for p in sorted(_LOCAL_IMAGES_DIR.iterdir()):
        if p.suffix.lower() in _IMAGE_EXTS:
            entries.append({
                "name":       p.stem,
                "tag":        f"local file · {p.suffix.lstrip('.')}",
                "url":        str(p),      # absolute path; FalWorker will upload it
                "local_path": str(p),
            })
    return entries


# ── Widget ────────────────────────────────────────────────────────────────────

class TestAssetWidget(QWidget):
    asset_selected = Signal(str, str)   # asset_id (name), image_url

    def __init__(self):
        super().__init__()
        self._loaders: list[_ThumbLoader] = []
        self._thumb_queue: list[tuple[int, str]] = []
        self._local_folder: str = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)

        # ── Section 1: Collapsible pre-built test images ───────────────────────
        self._test_toggle = QPushButton("▾  Test images")
        self._test_toggle.setCheckable(True)
        self._test_toggle.setChecked(True)
        self._test_toggle.setStyleSheet(
            "QPushButton{text-align:left;color:#d9a54c;font-size:10px;font-weight:bold;"
            "background:none;border:none;padding:2px 0;}"
            "QPushButton:hover{color:#fde68a;}"
        )
        self._test_toggle.toggled.connect(self._on_test_toggle)
        layout.addWidget(self._test_toggle)

        self._test_frame = QWidget()
        test_vl = QVBoxLayout(self._test_frame)
        test_vl.setContentsMargins(0, 0, 0, 0)
        test_vl.setSpacing(4)

        self._test_list = QListWidget()
        self._test_list.setMinimumHeight(160)
        self._test_list.setIconSize(QSize(48, 48))
        self._test_list.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._test_list.itemClicked.connect(self._on_test_select)

        local_bundled = _load_local_images()
        all_images = TEST_IMAGES[:]
        if local_bundled:
            all_images = TEST_IMAGES[:-1] + local_bundled + [TEST_IMAGES[-1]]

        for i, img in enumerate(all_images):
            item = QListWidgetItem(f"{img['name']}\n{img['tag']}")
            item.setData(Qt.ItemDataRole.UserRole, img)
            self._test_list.addItem(item)
            if img.get("local_path"):
                px = QPixmap(img["local_path"]).scaled(
                    48, 48,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                if not px.isNull():
                    item.setIcon(px)
            elif img.get("url"):
                self._thumb_queue.append((i, img["url"]))

        # Fetched a few at a time, starting after the window is up rather than
        # from the constructor. Twelve simultaneous HTTPS handshakes for 48px
        # icons was both wasteful and dangerous: crashlog runs faulthandler with
        # all_threads=True, so any unhandled SEH code — including the benign
        # RPC_E_SERVERCALL_RETRYLATER that Windows COM raises during startup —
        # walks every live thread, and walking a dozen mid-handshake SSL threads
        # faulted the process before the window ever appeared.
        QTimer.singleShot(600, self._pump_thumbs)

        test_vl.addWidget(self._test_list)

        # Bundled test_images info
        if getattr(sys, "frozen", False):
            bl = QLabel("📁 Bundled test_images/")
        elif _LOCAL_IMAGES_DIR.exists():
            bl = QLabel(f"📁 {_LOCAL_IMAGES_DIR.name}/  ({sum(1 for p in _LOCAL_IMAGES_DIR.iterdir() if p.is_file())} files)")
        else:
            bl = None
        if bl:
            bl.setStyleSheet("color:#3d5570;font-size:9px;")
            test_vl.addWidget(bl)

        # Custom URL row
        url_row = QHBoxLayout()
        self._custom = QLineEdit()
        self._custom.setPlaceholderText("Or paste any image URL here…")
        url_row.addWidget(self._custom)
        self._use_btn = QPushButton("Use →")
        self._use_btn.clicked.connect(self._use_custom)
        url_row.addWidget(self._use_btn)
        test_vl.addLayout(url_row)

        layout.addWidget(self._test_frame)

        # ── Divider ────────────────────────────────────────────────────────────
        div = QFrame()
        div.setFrameShape(QFrame.Shape.HLine)
        div.setStyleSheet("background:#1e3050;max-height:1px;")
        layout.addWidget(div)

        # ── Section 2: Local folder browser ───────────────────────────────────
        local_hdr = QHBoxLayout()
        lbl = QLabel("📁  Local folder")
        lbl.setStyleSheet("color:#8daabe;font-size:10px;font-weight:bold;")
        local_hdr.addWidget(lbl)
        self._local_path_lbl = QLabel("none selected")
        self._local_path_lbl.setStyleSheet("color:#3d5570;font-size:9px;")
        self._local_path_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        local_hdr.addWidget(self._local_path_lbl, 1)
        browse_btn = QPushButton("Browse…")
        browse_btn.setFixedWidth(62)
        browse_btn.setStyleSheet(
            "QPushButton{background:#1a2840;color:#8daabe;border:1px solid #1e3050;"
            "border-radius:3px;font-size:10px;padding:2px 4px;}"
            "QPushButton:hover{background:#243050;color:#d0e4f4;}"
        )
        browse_btn.clicked.connect(self._on_browse_local)
        local_hdr.addWidget(browse_btn)
        layout.addLayout(local_hdr)

        self._local_list = QListWidget()
        self._local_list.setMinimumHeight(60)
        self._local_list.setMaximumHeight(180)
        self._local_list.setIconSize(QSize(48, 48))
        self._local_list.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._local_list.itemClicked.connect(self._on_local_select)
        self._local_list.hide()
        layout.addWidget(self._local_list)

        # ── Status strip ───────────────────────────────────────────────────────
        self._preview = QLabel("no image selected")
        self._preview.setFixedHeight(24)
        self._preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview.setStyleSheet(
            "background:#191a1d80;border-radius:4px;color:#6b6d75;font-size:10px;"
        )
        layout.addWidget(self._preview)

    # ── test images toggle ─────────────────────────────────────────────────────

    def _on_test_toggle(self, checked: bool):
        self._test_frame.setVisible(checked)
        self._test_toggle.setText("▾  Test images" if checked else "▸  Test images")

    # ── test list ──────────────────────────────────────────────────────────────

    _MAX_THUMB_THREADS = 3

    def _pump_thumbs(self):
        """Keep at most _MAX_THUMB_THREADS thumbnail fetches in flight."""
        while self._thumb_queue and len(self._loaders) < self._MAX_THUMB_THREADS:
            idx, url = self._thumb_queue.pop(0)
            loader = _ThumbLoader(idx, url)
            # Queued explicitly: the default for a cross-thread connection is
            # already queued, but saying so keeps the slot's GUI-thread
            # guarantee — the whole point of emitting a QImage — from resting
            # on a default someone could change.
            loader.done.connect(self._on_test_thumb,
                                Qt.ConnectionType.QueuedConnection)
            loader.finished.connect(lambda l=loader: self._thumb_finished(l),
                                    Qt.ConnectionType.QueuedConnection)
            keep_until_finished(self, loader)
            self._loaders.append(loader)
            loader.start()

    def _thumb_finished(self, loader):
        """One slot freed — release it and start the next queued fetch."""
        loader.wait()
        if loader in self._loaders:
            self._loaders.remove(loader)
        self._pump_thumbs()

    def _on_test_thumb(self, idx: int, img: QImage):
        """GUI thread: this is the only place the pixmap may be built."""
        item = self._test_list.item(idx)
        if item and not img.isNull():
            item.setIcon(QPixmap.fromImage(img))

    def _on_test_select(self, item: QListWidgetItem):
        img = item.data(Qt.ItemDataRole.UserRole)
        if not img:
            return
        if not img.get("url"):
            hint = img.get("hint", "Or paste any image URL here…")
            self._custom.setPlaceholderText(hint)
            self._custom.clear()
            self._custom.setFocus()
            self._preview.setText("⬆  Paste a URL above → Use →")
            self._preview.setStyleSheet(
                "background:#1d2f4a;border-radius:4px;color:#6aa9e8;"
                "font-size:10px;font-weight:bold;"
            )
            self._use_btn.setStyleSheet(
                "QPushButton{background:#4a7fd0;color:white;border-radius:4px;padding:3px 8px;}"
                "QPushButton:hover{background:#2563eb;}"
            )
            return
        self._use_btn.setStyleSheet("")
        self._emit(img["name"], img["url"])

    def _use_custom(self):
        url = self._custom.text().strip()
        if not url:
            return
        self._use_btn.setStyleSheet("")
        selected = self._test_list.currentItem()
        if selected:
            img = selected.data(Qt.ItemDataRole.UserRole)
            if img and img.get("name") and not img.get("url"):
                self._emit(img["name"], url)
                return
        self._emit("Custom Image", url)

    # ── local folder browse ────────────────────────────────────────────────────

    def _on_browse_local(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Select image folder", self._local_folder or ""
        )
        if not folder:
            return
        self._local_folder = folder
        self._local_path_lbl.setText(Path(folder).name)
        self._local_path_lbl.setToolTip(folder)
        self._load_local_folder(folder)

    def _load_local_folder(self, folder: str):
        self._local_list.clear()
        exts = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif", ".gif"}
        images = sorted(p for p in Path(folder).iterdir()
                        if p.is_file() and p.suffix.lower() in exts)
        if not images:
            self._local_list.hide()
            self._preview.setText("No images found in folder")
            return
        for p in images:
            item = QListWidgetItem(f"{p.stem}\n{p.suffix.lstrip('.')} · local")
            item.setData(Qt.ItemDataRole.UserRole, {"name": p.stem, "url": str(p)})
            self._local_list.addItem(item)
            px = QPixmap(str(p)).scaled(
                48, 48,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            if not px.isNull():
                item.setIcon(px)
        self._local_list.show()

    def _on_local_select(self, item: QListWidgetItem):
        data = item.data(Qt.ItemDataRole.UserRole)
        if data:
            self._emit(data["name"], data["url"])

    # ── shared emit ────────────────────────────────────────────────────────────

    def _emit(self, name: str, url: str):
        self._preview.setText(f"✓  {name}")
        self._preview.setStyleSheet(
            "background:#191a1d80;border-radius:4px;color:#d9a54c;font-size:10px;"
        )
        self.asset_selected.emit(name, url)


# ── Node ──────────────────────────────────────────────────────────────────────

class TestAssetNode(Node):
    def __init__(self):
        super().__init__("Test Asset", "#78350f")   # amber header

        self._widget = TestAssetWidget()
        self.set_content(self._widget)

        self.port_asset_id = self.add_output("asset_id")
        self.port_thumb    = self.add_output("thumb_url")

        self._widget.asset_selected.connect(self._on_select)

    def _on_select(self, name: str, url: str):
        self.port_asset_id.set_value(name)
        self.port_thumb.set_value(url)
