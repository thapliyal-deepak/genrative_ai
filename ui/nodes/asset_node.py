from __future__ import annotations
from pathlib import Path
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QListWidget,
    QListWidgetItem, QPushButton, QLabel, QSizePolicy,
    QComboBox, QButtonGroup, QRadioButton, QFrame, QScrollArea, QStyle,
    QFileDialog,
)
from PySide6.QtCore import Qt, QThread, Signal, QSize
from PySide6.QtGui import QPixmap, QImage, QIcon
from ui.node import Node
import api.aws_api as aws_api
import api.auth as auth
import urllib.request

SOURCE_AWS_API = "aws_api"
SOURCE_LOCAL   = "local"

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif"}


class _LocalThumbLoader(QThread):
    """Reads one local thumbnail. Emits a QImage — see the note in _ThumbLoader."""

    done = Signal(str, QImage)    # path, image

    def __init__(self, path: str):
        super().__init__()
        self._path = path

    def run(self):
        try:
            img = QImage(self._path)
            if img.isNull():
                return
            self.done.emit(self._path, img.scaled(
                56, 56,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))
        except Exception:
            pass


# ── background worker ─────────────────────────────────────────────────────────

class _Worker(QThread):
    done  = Signal(list)
    error = Signal(str)

    def __init__(self, fn, *args):
        super().__init__()
        self._fn   = fn
        self._args = args

    def run(self):
        try:
            self.done.emit(self._fn(*self._args))
        except Exception as e:
            self.error.emit(str(e))


class _ThumbLoader(QThread):
    """Fetches one asset thumbnail off the GUI thread.

    Emits a QImage, never a QPixmap: a pixmap is a paint device tied to the
    platform's graphics system and building one on a worker thread faults the
    process — intermittently, and with no Python traceback to show for it. The
    conversion belongs in the slot, which runs on the GUI side.
    """

    done = Signal(str, QImage)

    def __init__(self, asset_id: str, url: str, base_url: str = ""):
        super().__init__()
        self.asset_id = asset_id
        self.url      = url
        self.base_url = base_url

    def run(self):
        try:
            if not self.url:
                return
            full = self.url if self.url.startswith("http") else self.base_url + self.url
            with urllib.request.urlopen(full, timeout=8) as r:
                data = r.read()
            img = QImage()
            if not img.loadFromData(data):
                return
            self.done.emit(self.asset_id, img.scaled(
                56, 56,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))
        except Exception:
            pass


# ── concept art gallery ───────────────────────────────────────────────────────

class _ConceptArtGallery(QWidget):
    """Horizontal strip of clickable thumbnails from an asset's conceptArts list."""
    selected = Signal(str)   # URL of the chosen concept art

    _BTN  = 48   # button size px
    _GAP  = 3    # spacing px

    def __init__(self):
        super().__init__()
        vl = QVBoxLayout(self)
        vl.setContentsMargins(0, 2, 0, 0)
        vl.setSpacing(2)

        hdr = QLabel("Concept Arts")
        hdr.setStyleSheet("color:#6b6d75;font-size:10px;")
        vl.addWidget(hdr)

        self._scroll = QScrollArea()
        self._scroll.setFixedHeight(self._BTN + 16)   # +16 for horizontal scrollbar
        self._scroll.setWidgetResizable(False)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setStyleSheet("QScrollArea{background:transparent;border:none;}")
        vl.addWidget(self._scroll)

        self._row = QWidget()
        self._row.setStyleSheet("background:transparent;")
        self._rl = QHBoxLayout(self._row)
        self._rl.setContentsMargins(0, 0, 0, 0)
        self._rl.setSpacing(self._GAP)
        self._scroll.setWidget(self._row)

        self._btns:    list[QPushButton] = []
        self._locked:  list[bool]        = []
        self._loaders: list[_ThumbLoader] = []
        self._load_gen: int = 0
        self._current  = -1

    def load(self, concept_arts: list[dict]):
        # Bump generation so callbacks from previous loaders become no-ops.
        self._load_gen += 1
        gen = self._load_gen

        for b in self._btns:
            b.deleteLater()
        self._btns  = []
        self._locked = []
        self._current = -1
        # _loaders is intentionally NOT cleared here — keeping Python references
        # to old QThread objects prevents "QThread: Destroyed while running".
        # Old loaders will auto-remove themselves via finished signal below.

        arts = [a for a in concept_arts if a.get("url")]
        if not arts:
            self.hide()
            return

        auto_idx = 0
        for i, art in enumerate(arts):
            locked = bool(art.get("locked"))
            if locked:
                auto_idx = i

            btn = QPushButton()
            btn.setFixedSize(self._BTN, self._BTN)
            btn.setIconSize(QSize(self._BTN - 4, self._BTN - 4))
            btn.setFlat(True)
            btn.setToolTip("Locked concept" if locked else f"Concept {i + 1}")
            btn.clicked.connect(lambda _, u=art["url"], j=i: self._select(j, u))
            self._rl.addWidget(btn)
            self._btns.append(btn)
            self._locked.append(locked)
            self._update_btn_style(i, False)

            loader = _ThumbLoader(str(i), art["url"])
            # Guard: only set the icon if this loader belongs to the current
            # load() call — prevents touching buttons already deleteLater'd.
            loader.done.connect(
                lambda fid, im, b=btn, g=gen:
                    b.setIcon(QIcon(QPixmap.fromImage(im)))
                    if g == self._load_gen else None
            )
            # Auto-remove from list once finished so the list doesn't grow
            # forever and old QThread objects are released cleanly.
            loader.finished.connect(
                lambda l=loader: self._loaders.remove(l) if l in self._loaders else None
            )
            loader.start()
            self._loaders.append(loader)

        self._row.setFixedWidth(len(arts) * (self._BTN + self._GAP))
        self._select(auto_idx, arts[auto_idx]["url"])
        self.show()

    def _select(self, idx: int, url: str):
        if 0 <= self._current < len(self._btns):
            self._update_btn_style(self._current, False)
        self._current = idx
        if 0 <= idx < len(self._btns):
            self._update_btn_style(idx, True)
        if url:
            self.selected.emit(url)

    def _update_btn_style(self, idx: int, active: bool):
        if idx >= len(self._btns):
            return
        locked = self._locked[idx] if idx < len(self._locked) else False
        if active:
            color = "#6fbf73" if locked else "#4a7fd0"
            self._btns[idx].setStyleSheet(
                f"QPushButton{{border:2px solid {color};background:#1a2840;border-radius:3px;}}"
            )
        else:
            color = "#6fbf7366" if locked else "#3a3c42"
            self._btns[idx].setStyleSheet(
                f"QPushButton{{border:1px solid {color};background:#232428;border-radius:3px;}}"
            )


# ── widget ────────────────────────────────────────────────────────────────────

class AssetWidget(QWidget):
    asset_selected = Signal(str, str, str, str)  # id, name, thumb_url, turnaround_url
    thumb_changed  = Signal(str)            # concept art selection

    def __init__(self):
        super().__init__()
        self._source        = SOURCE_AWS_API
        self._all_assets:     list[dict] = []
        self._all_types:      list[dict] = []
        self._all_categories: list[dict] = []
        self._thumb_loaders:  list[_ThumbLoader] = []
        self._local_loaders:  list[_LocalThumbLoader] = []
        self._workers:        list[_Worker]      = []
        self._load_seq:       int = 0
        self._local_folder:   str = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)

        # ── source toggle ─────────────────────────────────────────────────────
        src_frame = QFrame()
        src_frame.setStyleSheet(
            "QFrame{background:#191a1d80;border:1px solid #3a3c42;border-radius:4px;}"
        )
        src_layout = QHBoxLayout(src_frame)
        src_layout.setContentsMargins(6, 3, 6, 3)
        src_layout.setSpacing(8)
        src_layout.addWidget(QLabel("Source:"))
        self._radio_aws_api = QRadioButton("AWS")
        self._radio_local   = QRadioButton("Local")
        self._radio_aws_api.setChecked(True)
        for r in (self._radio_aws_api, self._radio_local):
            r.setStyleSheet("color:#e6e7ea;font-size:11px;")
        grp = QButtonGroup(self)
        grp.addButton(self._radio_aws_api)
        grp.addButton(self._radio_local)
        self._radio_aws_api.toggled.connect(self._on_source_toggle)
        self._radio_local.toggled.connect(self._on_source_toggle)
        src_layout.addWidget(self._radio_aws_api)
        src_layout.addWidget(self._radio_local)
        src_layout.addStretch()
        layout.addWidget(src_frame)

        # ── AWS API auth bar (hidden until AWS API selected) ──────────────────
        self._auth_frame = QFrame()
        self._auth_frame.setStyleSheet(
            "QFrame{background:#0f1e2f;border:1px solid #4a7fd0;border-radius:4px;}"
        )
        auth_layout = QHBoxLayout(self._auth_frame)
        auth_layout.setContentsMargins(8, 4, 8, 4)
        auth_layout.setSpacing(8)
        self._auth_lbl = QLabel("Not signed in")
        self._auth_lbl.setStyleSheet("color:#6b6d75;font-size:10px;")
        auth_layout.addWidget(self._auth_lbl)
        auth_layout.addStretch()
        self._connect_btn = QPushButton("Connect")
        self._connect_btn.setFixedHeight(22)
        self._connect_btn.setStyleSheet(
            "background:#4a7fd0;color:white;padding:0 10px;"
            "border-radius:3px;font-size:10px;font-weight:bold;"
        )
        self._connect_btn.clicked.connect(self._on_connect_btn)
        auth_layout.addWidget(self._connect_btn)
        self._auth_frame.hide()
        layout.addWidget(self._auth_frame)

        # ── Local folder browser (hidden until Local selected) ─────────────────
        self._local_frame = QFrame()
        self._local_frame.setStyleSheet(
            "QFrame{background:#191a1d80;border:1px solid #3a3c42;border-radius:4px;}"
        )
        local_layout = QHBoxLayout(self._local_frame)
        local_layout.setContentsMargins(6, 4, 6, 4)
        local_layout.setSpacing(6)
        self._local_lbl = QLabel("No folder selected")
        self._local_lbl.setStyleSheet("color:#6b6d75;font-size:10px;")
        self._local_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        local_layout.addWidget(self._local_lbl, 1)
        browse_btn = QPushButton("Browse…")
        browse_btn.setFixedHeight(22)
        browse_btn.setStyleSheet(
            "background:#1a2a4a;color:#e6e7ea;padding:0 8px;"
            "border-radius:3px;font-size:10px;"
        )
        browse_btn.clicked.connect(self._on_browse_local)
        local_layout.addWidget(browse_btn)
        self._local_frame.hide()
        layout.addWidget(self._local_frame)

        # ── API controls (project / type / category — hidden in Local mode) ────
        self._api_controls = QWidget()
        api_vl = QVBoxLayout(self._api_controls)
        api_vl.setContentsMargins(0, 0, 0, 0)
        api_vl.setSpacing(4)

        self._proj_combo = self._make_combo("Project:")
        proj_row = self._labeled_row("Project:", self._proj_combo)
        btn_rp = self._small_btn("↻", "Reload projects", self._load_projects)
        proj_row.addWidget(btn_rp)
        api_vl.addLayout(proj_row)
        self._proj_combo.currentIndexChanged.connect(self._on_project_changed)

        self._type_combo = self._make_combo("Type:")
        type_row = self._labeled_row("Type:", self._type_combo)
        api_vl.addLayout(type_row)
        self._type_combo.currentIndexChanged.connect(self._on_type_changed)

        self._cat_widget = QWidget()
        self._cat_combo = self._make_combo("Category:")
        cat_row = self._labeled_row("Category:", self._cat_combo)
        cat_inner = QVBoxLayout(self._cat_widget)
        cat_inner.setContentsMargins(0, 0, 0, 0)
        cat_inner.addLayout(cat_row)
        api_vl.addWidget(self._cat_widget)
        self._cat_combo.currentIndexChanged.connect(self._apply_filters)

        layout.addWidget(self._api_controls)

        # ── status + refresh ──────────────────────────────────────────────────
        status_row = QHBoxLayout()
        self._status = QLabel("Select a project")
        self._status.setStyleSheet("color:#6b6d75;font-size:10px;")
        status_row.addWidget(self._status)
        status_row.addStretch()
        status_row.addWidget(self._small_btn("↻", "Reload assets", self._load_assets))
        layout.addLayout(status_row)

        # ── asset list ────────────────────────────────────────────────────────
        self._list = QListWidget()
        self._list.setMinimumHeight(180)
        self._list.setIconSize(QSize(56, 56))
        self._list.setSpacing(2)
        self._list.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._list.itemClicked.connect(self._on_select)
        layout.addWidget(self._list)

        # ── concept art gallery (hidden until asset selected) ─────────────────
        self._gallery = _ConceptArtGallery()
        self._gallery.selected.connect(self.thumb_changed)
        self._gallery.hide()
        layout.addWidget(self._gallery)

        # ── selected asset preview ────────────────────────────────────────────
        self._preview = QLabel("no asset selected")
        self._preview.setFixedHeight(24)
        self._preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview.setStyleSheet(
            "background:#191a1d80;border-radius:4px;color:#6b6d75;font-size:10px;"
        )
        layout.addWidget(self._preview)

        self._load_projects()

    # ── helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _make_combo(placeholder: str) -> QComboBox:
        c = QComboBox()
        c.addItem(f"All {placeholder.rstrip(':').lower()}s", None)
        c.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        return c

    @staticmethod
    def _labeled_row(label: str, widget: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        lbl = QLabel(label)
        lbl.setFixedWidth(58)
        row.addWidget(lbl)
        row.addWidget(widget)
        return row

    @staticmethod
    def _small_btn(text: str, tip: str, slot) -> QPushButton:
        b = QPushButton()
        b.setFixedSize(24, 24)
        b.setToolTip(tip)
        icon = b.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload)
        if not icon.isNull():
            b.setIcon(icon)
            b.setIconSize(QSize(14, 14))
        else:
            b.setText(text)
        b.clicked.connect(slot)
        return b

    def _client_fn(self, name: str):
        return getattr(aws_api, name)

    def _spawn(self, fn, *args, on_done, on_err=None):
        def _default_err(e: str):
            self._set_status(f"⚠ {e}", "#e0675f")
        w = _Worker(fn, *args)
        w.done.connect(on_done)
        w.error.connect(on_err or _default_err)
        w.start()
        self._workers.append(w)

    def _set_status(self, msg: str, color: str = "#6b6d75"):
        self._status.setText(msg)
        self._status.setStyleSheet(f"color:{color};font-size:10px;")

    # ── source toggle ─────────────────────────────────────────────────────────

    def _on_source_toggle(self, checked: bool):
        if not checked:
            return
        if self._radio_local.isChecked():
            self._source = SOURCE_LOCAL
            self._auth_frame.hide()
            self._local_frame.show()
            self._api_controls.hide()
            self._reset_filters()
            self._set_status("Select a folder to browse images")
            if self._local_folder:
                self._load_local_images(self._local_folder)
            return
        self._local_frame.hide()
        self._api_controls.show()
        self._source = SOURCE_AWS_API
        self._auth_frame.show()
        self._cat_widget.hide()
        self._update_auth_bar()
        self._reset_filters()
        self._load_projects()

    def _on_browse_local(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Select image folder", self._local_folder or ""
        )
        if not folder:
            return
        self._local_folder = folder
        self._local_lbl.setText(Path(folder).name)
        self._local_lbl.setToolTip(folder)
        self._load_local_images(folder)

    def _load_local_images(self, folder: str):
        self._list.clear()
        self._all_assets = []
        exts = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif"}
        images = sorted(
            p for p in Path(folder).iterdir()
            if p.is_file() and p.suffix.lower() in exts
        )
        if not images:
            self._set_status("No images found in folder")
            return
        for p in images:
            asset = {"id": str(p), "name": p.stem, "thumbnail_path": str(p),
                     "turnaround_path": str(p)}
            self._all_assets.append(asset)
            item = QListWidgetItem(p.name)
            item.setData(Qt.ItemDataRole.UserRole, asset)
            self._list.addItem(item)
            px = QPixmap(str(p)).scaled(
                56, 56,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            if not px.isNull():
                item.setIcon(px)
        self._set_status(f"{len(images)} images")

    def _update_auth_bar(self):
        if auth.is_logged_in():
            email = auth.current_email()
            self._auth_lbl.setText(f"Signed in as  {email}")
            self._auth_lbl.setStyleSheet("color:#6fbf73;font-size:10px;")
            self._connect_btn.setText("Sign Out")
            self._connect_btn.setStyleSheet(
                "background:#232428;color:#e6e7ea;padding:0 10px;"
                "border-radius:3px;font-size:10px;"
            )
        else:
            self._auth_lbl.setText("Not signed in")
            self._auth_lbl.setStyleSheet("color:#e0675f;font-size:10px;")
            self._connect_btn.setText("Connect")
            self._connect_btn.setStyleSheet(
                "background:#4a7fd0;color:white;padding:0 10px;"
                "border-radius:3px;font-size:10px;font-weight:bold;"
            )

    def _on_connect_btn(self):
        if auth.is_logged_in():
            auth.logout()
            self._update_auth_bar()
            self._reset_filters()
            self._load_projects()
        else:
            from ui.login_dialog import LoginDialog
            from PySide6.QtWidgets import QApplication
            parent = QApplication.activeWindow()
            dlg = LoginDialog(parent)
            if dlg.exec():
                self._update_auth_bar()
                self._reset_filters()
                self._load_projects()

    # ── project ───────────────────────────────────────────────────────────────

    def _load_projects(self):
        self._proj_combo.blockSignals(True)
        self._proj_combo.clear()
        self._proj_combo.addItem("Loading…", None)
        self._proj_combo.blockSignals(False)
        self._proj_combo.setEnabled(False)
        self._spawn(
            self._client_fn("list_projects"),
            on_done=self._on_projects_loaded,
        )

    def _on_projects_loaded(self, projects: list):
        self._proj_combo.blockSignals(True)
        self._proj_combo.clear()
        self._proj_combo.addItem("All projects", None)
        for p in projects:
            label = p.get("name") or p.get("code") or str(p.get("id", ""))
            self._proj_combo.addItem(label, p.get("id"))
        self._proj_combo.blockSignals(False)
        self._proj_combo.setEnabled(True)
        self._on_project_changed()

    def _on_project_changed(self, *_):
        pid = self._proj_combo.currentData()
        self._reset_filters()
        self._load_types_and_categories(pid)
        self._load_assets(pid)

    # ── types & categories ────────────────────────────────────────────────────

    def _load_types_and_categories(self, project_id: str | None):
        self._spawn(
            self._client_fn("list_asset_types"), project_id,
            on_done=self._on_types_loaded,
        )
        self._spawn(
            self._client_fn("list_asset_categories"), project_id,
            on_done=self._on_categories_loaded,
        )

    def _on_types_loaded(self, types: list):
        self._all_types = types
        self._type_combo.blockSignals(True)
        self._type_combo.clear()
        self._type_combo.addItem("All types", None)
        for t in sorted(types, key=lambda x: x.get("name", "")):
            self._type_combo.addItem(t.get("name", ""), t.get("id"))
        self._type_combo.blockSignals(False)

    def _on_categories_loaded(self, cats: list):
        self._all_categories = cats
        self._refresh_category_combo(selected_type_id=self._type_combo.currentData())

    def _on_type_changed(self, *_):
        if self._source == SOURCE_AWS_API:
            # Each type is a separate API route — re-fetch from server
            self._load_assets()
            return
        self._cat_combo.blockSignals(True)
        self._refresh_category_combo(self._type_combo.currentData())
        self._cat_combo.blockSignals(False)
        self._apply_filters()

    def _refresh_category_combo(self, selected_type_id: str | None):
        self._cat_combo.blockSignals(True)
        self._cat_combo.clear()
        self._cat_combo.addItem("All categories", None)
        cats = (
            self._all_categories if not selected_type_id
            else [c for c in self._all_categories
                  if c.get("asset_type_id") == selected_type_id]
        )
        for c in sorted(cats, key=lambda x: x.get("name", "")):
            self._cat_combo.addItem(c.get("name", ""), c.get("id"))
        self._cat_combo.blockSignals(False)

    # ── assets ────────────────────────────────────────────────────────────────

    def _load_assets(self, project_id: str | None = None):
        if project_id is None:
            project_id = self._proj_combo.currentData()
        self._load_seq += 1
        seq = self._load_seq
        self._set_status("Loading…")
        self._list.clear()
        self._all_assets = []

        def _guarded(assets: list):
            if self._load_seq == seq:
                self._on_assets_loaded(assets)

        if self._source == SOURCE_AWS_API:
            type_id = self._type_combo.currentData()
            self._spawn(aws_api.list_assets, project_id, type_id, on_done=_guarded)
        else:
            self._spawn(self._client_fn("list_assets"), project_id, on_done=_guarded)

    def _on_assets_loaded(self, assets: list):
        self._all_assets = assets
        self._apply_filters()

    # ── filtering (client-side) ───────────────────────────────────────────────

    def _apply_filters(self, *_):
        type_id = self._type_combo.currentData()
        cat_id  = self._cat_combo.currentData()

        filtered = self._all_assets
        if type_id:
            filtered = [a for a in filtered if a.get("asset_type_id") == type_id]
        if cat_id:
            filtered = [a for a in filtered if a.get("asset_category_id") == cat_id]

        self._set_status(
            f"{len(filtered)} / {len(self._all_assets)} assets"
            + (" (filtered)" if (type_id or cat_id) else "")
        )
        self._populate_list(filtered)

    def _populate_list(self, assets: list):
        self._list.clear()
        base = ""
        for a in assets:
            name  = a.get("name") or ""
            code  = a.get("code") or ""
            item  = QListWidgetItem(f"{name}  {code}".strip())
            item.setData(Qt.ItemDataRole.UserRole, a)
            self._list.addItem(item)
            thumb = a.get("thumbnail_path") or ""
            if thumb:
                loader = _ThumbLoader(a["id"], thumb, base)
                loader.done.connect(self._on_thumb)
                loader.finished.connect(
                    lambda lo=loader: self._thumb_loaders.remove(lo)
                    if lo in self._thumb_loaders else None
                )
                loader.start()
                self._thumb_loaders.append(loader)

    def _on_thumb(self, asset_id: str, img: QImage):
        """GUI thread: the only place these images may become pixmaps."""
        if img.isNull():
            return
        px = QPixmap.fromImage(img)
        for i in range(self._list.count()):
            item = self._list.item(i)
            data = item.data(Qt.ItemDataRole.UserRole)
            if data and data.get("id") == asset_id:
                item.setIcon(px)
                break

    # ── selection ─────────────────────────────────────────────────────────────

    def _on_select(self, item: QListWidgetItem):
        asset = item.data(Qt.ItemDataRole.UserRole)
        if not asset:
            return
        aid        = str(asset.get("id", ""))
        name       = asset.get("name", "")
        thumb      = asset.get("thumbnail_path") or ""
        turnaround = asset.get("turnaround_path") or ""
        self._preview.setText(f"✓  {name}")
        self._preview.setStyleSheet(
            "background:#191a1d80;border-radius:4px;color:#6fbf73;font-size:10px;"
        )
        self.asset_selected.emit(aid, name, thumb, turnaround)

        # Load concept arts gallery (AWS props/environments have these).
        # Gallery auto-selects the locked concept and emits thumb_changed.
        concepts = asset.get("conceptArts") or asset.get("turnarounds") or []
        self._gallery.load(concepts)

    # ── reset helpers ─────────────────────────────────────────────────────────

    def _reset_filters(self):
        for combo in (self._type_combo, self._cat_combo):
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(combo.itemText(0) if combo.count() else "All", None)
            combo.blockSignals(False)
        self._all_types      = []
        self._all_categories = []
        self._all_assets     = []
        self._list.clear()


# ── node ──────────────────────────────────────────────────────────────────────

class AssetNode(Node):
    W = 320   # wider than default 260 to fit radio buttons without truncation

    def __init__(self):
        super().__init__("Asset Picker", "#1d2f4a")
        self._widget = AssetWidget()
        self.set_content(self._widget)
        self.port_asset_id   = self.add_output("Asset ID")
        self.port_thumb      = self.add_output("Image URL")
        self.port_turnaround = self.add_output("Turnaround URL")
        self.port_name       = self.add_output("Asset Name")
        self._widget.asset_selected.connect(self._on_asset)
        self._widget.thumb_changed.connect(self.port_thumb.set_value)

    def _on_asset(self, aid: str, name: str, thumb: str, turnaround: str):
        self.port_asset_id.set_value(aid)
        self.port_thumb.set_value(thumb)
        self.port_turnaround.set_value(turnaround)
        self.port_name.set_value(name)
