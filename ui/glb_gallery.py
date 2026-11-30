"""Results viewer: every GLB a batch produced, in one window.

The preview used to be a node on the canvas, borrowed into the queue's side
panel while a batch ran. That tied looking at your results to having wired a 3D
Viewer into the graph, and it only ever showed one mesh — whichever you last
clicked. A batch of fifty produces fifty meshes, and the question after it
finishes is "how did they all come out", not "how did item 34 come out".

So the meshes are gathered from the destination folder rather than pushed here
by the runner: whatever is on disk under it is what you see, including results
from an earlier batch that wrote to the same place.

It is a mesh browser as much as a results view: Browse folder… points it at any
folder, and Send to File node hands the selected mesh to the graph as an input.
That closes the loop — browse what came out, feed one back in — which otherwise
meant remembering a filename and hunting it down again in a file dialog.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton, QSplitter, QLineEdit, QFileDialog, QComboBox,
)
from PySide6.QtCore import Qt, QUrl, QSize, Signal
from PySide6.QtGui import QDesktopServices

from ui import theme
from ui.nodes.viewer_node import ViewerWidget, VIEWABLE_EXTS


def gather(root: str) -> list[Path]:
    """Every previewable mesh under root, newest first.

    Recursive because the runner gives each item its own folder, and the FBX and
    USD steps add subfolders of their own below that.
    """
    if not root:
        return []
    base = Path(root)
    if not base.is_dir():
        return []
    found: list[Path] = []
    for ext in sorted(VIEWABLE_EXTS):
        found.extend(base.rglob(f"*{ext}"))
    # Newest first: after a batch, the thing you want is what just landed.
    return sorted({p.resolve() for p in found},
                  key=lambda p: p.stat().st_mtime if p.exists() else 0,
                  reverse=True)


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def group_by_asset(paths: list[Path], root: str) -> list[tuple[str, list[Path]]]:
    """Meshes grouped by the folder they were produced in, newest asset first.

    One run of one asset writes several meshes — the Trellis workflow alone
    exports WhiteMesh, Refined and Textured, and retopo/FBX stages add more — and
    listing each as its own row buried the answer to "how did this asset come
    out" under four rows that differ only by a file name. The folder is the asset;
    the files in it are variants of it.

    Variants are newest-first within a group too, which is pipeline order in
    practice: the most processed mesh is the last one written.
    """
    groups: dict[str, list[Path]] = {}
    base = Path(root) if root else None
    for p in paths:
        key = str(p.parent)
        if base is not None:
            try:
                rel = p.parent.relative_to(base)
                key = str(rel) if str(rel) != "." else str(base.name)
            except ValueError:
                key = p.parent.name
        groups.setdefault(key, []).append(p)
    for files in groups.values():
        files.sort(key=_mtime, reverse=True)
    return sorted(groups.items(),
                  key=lambda kv: _mtime(kv[1][0]) if kv[1] else 0.0,
                  reverse=True)


class GlbGallery(QWidget):
    """A window: assets on the left, the 3D view and a variant picker right.

    One row per asset rather than per file, because a run writes several meshes
    for the same thing and the row you want is "hero", not "hero's fourth
    export". Which of its meshes you are looking at is the combo above the view.
    """

    # The picked mesh, on its way to the graph. A Signal rather than a direct
    # call because this window knows nothing about the scene — the same reason
    # BatchQueuePanel takes its canvas lookups as callables.
    send_to_graph = Signal(str)
    # Emitted when this window is closed, so whoever wants the 3D view back can
    # ask for it — a Write node's properties card, in practice.
    closed = Signal()

    def __init__(self, parent=None, dock=None):
        # Top-level (no parent in the layout sense) so it can be moved to a
        # second screen and sized past the main window.
        super().__init__(None, Qt.WindowType.Window)
        # The one 3D view is borrowed from the dock rather than built here, so it
        # can also sit in a node's properties card. Without a dock (a bare window
        # in a test) it builds its own.
        if dock is None:
            from ui.viewer_dock import ViewerDock
            dock = ViewerDock(self)
        self._dock = dock
        self.setWindowTitle("Results — 3D Viewer")
        # Opens large: the point of this window is looking at a mesh, and the
        # list is a means to that. At 1100 a fixed 300px list is a quarter of the
        # window; on a smaller one it was half, which is what "squeezed" means.
        self.resize(1400, 900)
        self.setStyleSheet(f"background:{theme.PANEL};")

        self._root = ""
        self._paths: list[Path] = []
        # [(asset label, [variant paths newest-first]), …] — see group_by_asset.
        self._assets: list[tuple[str, list[Path]]] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ── head: where these came from ──────────────────────────────────────
        head = QWidget()
        head.setStyleSheet(f"border-bottom:1px solid {theme.DIVIDER};")
        hh = QHBoxLayout(head)
        hh.setContentsMargins(12, 8, 12, 8)
        hh.setSpacing(8)
        self._where = QLabel("No folder yet")
        self._where.setStyleSheet(
            f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;border:none;")
        hh.addWidget(self._where, 1)
        # "Open folder" used to be both names at once — it revealed the selection
        # in Explorer, and there was no way to choose what to gather. Two verbs,
        # two buttons.
        for label, tip, slot in (
            ("Browse folder…", "Gather meshes from another folder",
             self._browse_root),
            ("Refresh", "Re-read the current folder", self.refresh),
            ("Reveal in Explorer", "Open the selected mesh's folder",
             self._open_folder),
        ):
            b = self._flat_button(label)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            hh.addWidget(b)
        outer.addWidget(head)

        # ── body: list | viewer ──────────────────────────────────────────────
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(8, 8, 8, 8)
        lv.setSpacing(6)

        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter by name…")
        self._filter.setStyleSheet(
            f"QLineEdit{{background:{theme.CTRL};color:{theme.INK};"
            f"border:1px solid {theme.OUTLINE};border-radius:{theme.R_XS}px;"
            f"padding:4px 8px;font-size:{theme.FS_SMALL}px;}}")
        self._filter.textChanged.connect(self._repopulate)
        lv.addWidget(self._filter)

        self._list = QListWidget()
        self._list.setStyleSheet(
            f"QListWidget{{background:{theme.VOID};color:{theme.INK};"
            f"border:1px solid {theme.OUTLINE};border-radius:{theme.R_XS}px;}}"
            f"QListWidget::item{{padding:5px 8px;}}"
            f"QListWidget::item:selected{{background:{theme.PRIMARY};"
            f"color:{theme.ON_PRIMARY};}}")
        lv.addWidget(self._list, 1)

        self._count = QLabel("")
        self._count.setStyleSheet(
            f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;border:none;")
        lv.addWidget(self._count)

        # The selected mesh's full path, spelled out and selectable. The list
        # shows a folder and a file name, which is not a path you can paste into
        # Houdini or a ticket — and once this window closed there was nothing
        # anywhere naming the file you had just been looking at.
        self._path = QLabel("")
        self._path.setWordWrap(True)
        self._path.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self._path.setStyleSheet(
            f"color:{theme.INK_DIM};font-family:{theme.FONT_MONO};"
            f"font-size:{theme.FS_LABEL}px;border:none;")
        lv.addWidget(self._path)

        self._copy = self._flat_button("Copy path")
        self._copy.setToolTip("Copy the selected mesh's full path")
        self._copy.setEnabled(False)
        self._copy.clicked.connect(self._copy_path)
        lv.addWidget(self._copy)

        # The way back to the graph: this mesh becomes the File node's path, so a
        # result can be re-run through a stage without going via a file dialog.
        self._send = self._flat_button("Send to File node")
        self._send.setToolTip(
            "Use the selected mesh as the File node's input on the graph")
        self._send.setEnabled(False)
        self._send.clicked.connect(self._emit_send)
        lv.addWidget(self._send)

        # Connected after _send exists — _on_pick touches it.
        self._list.currentItemChanged.connect(self._on_pick)

        # Where the borrowed view lands. A host rather than the view itself: the
        # dock may currently be lending it to a Write node's properties card, and
        # this window takes it back when it is shown.
        self._viewer_host = QWidget()
        vhl = QVBoxLayout(self._viewer_host)
        vhl.setContentsMargins(0, 0, 0, 0)

        # The list is chrome, so it gets a ceiling and never grows with the
        # window; every pixel a resize adds goes to the mesh. Collapsible too —
        # drag the handle to the edge and the viewer takes the whole window.
        left.setMinimumWidth(180)
        left.setMaximumWidth(300)
        self._viewer_host.setMinimumWidth(420)

        # ── right: the variant picker over the view ──────────────────────────
        # One asset produces several meshes — WhiteMesh, Refined, Textured from
        # the Trellis exports alone, plus whatever the retopo and FBX stages add.
        # They were separate rows in the list, so comparing the textured mesh
        # against the white one meant hunting two rows apart that differ only by
        # file name. The list is one row per asset now, and this switches between
        # that asset's variants in place.
        stage = QWidget()
        sv = QVBoxLayout(stage)
        sv.setContentsMargins(0, 0, 0, 0)
        sv.setSpacing(0)

        vbar = QWidget()
        vbar.setStyleSheet(f"border-bottom:1px solid {theme.DIVIDER};")
        vh = QHBoxLayout(vbar)
        vh.setContentsMargins(10, 6, 10, 6)
        vh.setSpacing(8)
        vlbl = QLabel("Variant")
        vlbl.setStyleSheet(
            f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;border:none;")
        vh.addWidget(vlbl)
        self._variants = QComboBox()
        self._variants.setMinimumWidth(240)
        self._variants.setStyleSheet(
            f"QComboBox{{background:{theme.CTRL};color:{theme.INK};"
            f"border:1px solid {theme.OUTLINE};border-radius:{theme.R_XS}px;"
            f"padding:2px 8px;font-size:{theme.FS_SMALL}px;}}"
            f"QComboBox::drop-down{{border:none;}}"
            f"QComboBox QAbstractItemView{{background:{theme.CTRL};"
            f"color:{theme.INK};border:1px solid {theme.OUTLINE};"
            f"selection-background-color:{theme.PRIMARY};}}")
        self._variants.currentIndexChanged.connect(self._on_variant)
        vh.addWidget(self._variants)
        self._variant_note = QLabel("")
        self._variant_note.setStyleSheet(
            f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;border:none;")
        vh.addWidget(self._variant_note, 1)
        sv.addWidget(vbar)
        sv.addWidget(self._viewer_host, 1)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(left)
        split.addWidget(stage)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([240, 1160])
        split.setCollapsible(0, True)
        split.setCollapsible(1, False)
        self._stage = stage
        split.setHandleWidth(4)
        outer.addWidget(split, 1)

    @property
    def viewer(self):
        """The one 3D view. A property so callers need not know who holds it.

        Loading a mesh works wherever the view currently sits; only its location
        changes. show_gathered() pulls it back into this window.
        """
        return self._dock.viewer()

    # ── chrome ───────────────────────────────────────────────────────────────

    def _flat_button(self, label: str) -> QPushButton:
        b = QPushButton(label)
        b.setStyleSheet(
            f"QPushButton{{background:{theme.CTRL};color:{theme.INK};"
            f"border:1px solid {theme.OUTLINE};border-radius:{theme.R_XS}px;"
            f"padding:3px 10px;font-size:{theme.FS_SMALL}px;}}"
            f"QPushButton:hover{{background:{theme.CTRL_HOVER};}}"
            f"QPushButton:disabled{{color:{theme.INK_MUTED};"
            f"border-color:{theme.DIVIDER};}}")
        return b

    def _browse_root(self):
        """Point the window at any folder of meshes.

        The root used to arrive only from the batch destination, which made this
        a results view you could not use before your first batch.
        """
        chosen = QFileDialog.getExistingDirectory(
            self, "Gather meshes from folder", self._root or "")
        if chosen:
            self.set_root(chosen)

    # ── contents ─────────────────────────────────────────────────────────────

    def set_root(self, root: str):
        # Resolved, because gather() resolves what it finds and the two have to
        # be comparable: on Windows the destination often arrives as an 8.3 short
        # path (…\DEEPAK~2.MVL\…) while the files resolve to the long form, and
        # relative_to() then matches nothing — every mesh falls back to a bare
        # folder name and the filter over parent paths stops working.
        try:
            self._root = str(Path(root).resolve()) if root else ""
        except OSError:
            self._root = root or ""
        # "No folder yet", not "no destination set": the window is a browser as
        # much as a results view, and a destination is not a thing it requires.
        self._where.setText(self._root or "No folder yet")
        self.refresh()

    def refresh(self):
        self._paths = gather(self._root)
        self._assets = group_by_asset(self._paths, self._root)
        self._repopulate()

    def _repopulate(self, *_):
        needle = self._filter.text().strip().lower()
        current = self._current_path()
        self._list.clear()
        shown = 0
        for label, files in self._assets:
            # Matching any variant's name keeps "textured" as a useful filter even
            # though the row is named after the asset.
            if needle and needle not in label.lower() and not any(
                    needle in f.name.lower() for f in files):
                continue
            n = len(files)
            li = QListWidgetItem(
                f"{label}\n{n} variant(s)" if n > 1 else f"{label}\n{files[0].name}")
            li.setData(Qt.ItemDataRole.UserRole, [str(f) for f in files])
            li.setSizeHint(QSize(0, 40))
            self._list.addItem(li)
            shown += 1
            if current and current in {str(f) for f in files}:
                self._list.setCurrentItem(li)
        total = len(self._paths)
        assets = len(self._assets)
        self._count.setText(
            f"{shown} of {assets} asset(s)" if needle
            else f"{assets} asset(s) · {total} mesh(es)")
        if shown and self._list.currentItem() is None:
            self._list.setCurrentRow(0)
        if not total:
            self._send.setEnabled(False)
            self._copy.setEnabled(False)
            self._path.setText("")
            self._set_variants([])
            self.viewer.set_placeholder(
                f"No .glb or .gltf under {self._root} — use Browse folder…"
                if self._root else
                "No folder yet — use Browse folder… to pick one, or run a batch "
                "and its results land here.")

    def select_path(self, path: str) -> bool:
        """Show a specific mesh: its asset in the list, itself in the combo."""
        want = str(Path(path).resolve())
        for i in range(self._list.count()):
            li = self._list.item(i)
            files = li.data(Qt.ItemDataRole.UserRole) or []
            if want in files:
                self._list.setCurrentItem(li)
                self._list.scrollToItem(li)
                # After the row's own handler has filled the combo, pick the
                # variant that was actually asked for rather than the default.
                idx = self._variants.findData(want)
                if idx >= 0:
                    self._variants.setCurrentIndex(idx)
                return True
        return False

    def _current_path(self) -> str:
        """The mesh on screen: the selected variant of the selected asset."""
        data = self._variants.currentData()
        return data or ""

    def _variant_label(self, path: Path, newest: bool) -> str:
        """Name a variant by its file stem, which is what the exports differ by.

        The Trellis workflow writes WhiteMesh / Refined_1024 / Textured, retopo
        writes its own name — the stem is the only thing that distinguishes them
        and it is already descriptive. Size comes along because "why is the
        textured one 40 MB" is the next question.
        """
        try:
            mb = path.stat().st_size / 1_048_576
            size = f"  ·  {mb:.1f} MB"
        except OSError:
            size = ""
        return f"{path.stem}{size}" + ("  ·  newest" if newest else "")

    def _set_variants(self, files: list[Path]):
        """Fill the combo without loading anything — the caller decides that."""
        self._variants.blockSignals(True)
        self._variants.clear()
        for n, f in enumerate(files):
            self._variants.addItem(self._variant_label(f, n == 0), str(f))
        self._variants.setEnabled(len(files) > 1)
        self._variants.blockSignals(False)
        self._variant_note.setText(
            "" if len(files) > 1 else "only one export for this asset"
            if files else "")

    def _on_pick(self, item, _prev=None):
        """A row is an asset: list its variants and show the newest of them."""
        if item is None:
            self._send.setEnabled(False)
            self._copy.setEnabled(False)
            self._path.setText("")
            self._set_variants([])
            return
        files = [Path(p) for p in (item.data(Qt.ItemDataRole.UserRole) or [])]
        self._set_variants(files)
        # Newest = last written = the most processed mesh, which is what the
        # question "how did this come out" is usually about. It is a default, not
        # a restriction — that is what the combo is for.
        if files:
            self._variants.setCurrentIndex(0)
            self._load_current()

    def _on_variant(self, _index: int):
        self._load_current()

    def _load_current(self):
        path = self._current_path()
        exists = bool(path) and Path(path).exists()
        self._send.setEnabled(exists)
        self._copy.setEnabled(exists)
        self._path.setText(path or "")
        self._path.setToolTip(path or "")
        if exists:
            self.viewer.load_model(QUrl.fromLocalFile(path).toString())

    def _copy_path(self):
        path = self._current_path()
        if not path:
            return
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(path)
        self._count.setText(f"copied — {Path(path).name}")

    def _emit_send(self):
        path = self._current_path()
        if path:
            self.send_to_graph.emit(path)

    def _open_folder(self):
        target = self._current_path() or self._root
        if not target:
            return
        p = Path(target)
        QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(p.parent if p.is_file() else p)))

    # ── window ───────────────────────────────────────────────────────────────

    def closeEvent(self, event):
        """Hand the view on rather than sitting on it while hidden."""
        self.closed.emit()
        super().closeEvent(event)

    def show_gathered(self, root: str = ""):
        """Bring the window up, re-gathering first.

        Claims the 3D view: it may be docked in a properties card, and a window
        opened to look at a mesh has to be the thing showing it.
        """
        if root:
            self.set_root(root)
        else:
            self.refresh()
        self._dock.lend_to(self._viewer_host, minimum_height=320)
        self.show()
        self.raise_()
        self.activateWindow()
