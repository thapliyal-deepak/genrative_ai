
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QComboBox, QSplitter, QTabWidget, QPushButton,
    QScrollArea, QFrame,
)
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QCursor
from app_version import APP_NAME, VERSION_LABEL
from ui import pipeline, port_kinds, theme
from .canvas import NodeCanvas
from .node import Node
from . import batch_inspector
from .batch_queue import BatchQueuePanel
from .log_panel import LogPanel
from .node_search import NodeSearchPopup
from .nodes import (AssetNode, ModelNode, GenerateNode,
                    TestAssetNode, ComfyUINode, TurnaroundSplitNode,
                    RetopoNode, HoudiniRetopNode, FileNode,
                    Glb2FbxNode, UsdPackagerNode, AssetLibraryPushNode,
                    UniRigNode, KimodoNode, BvhNode, WriteNode)
from .viewer_dock import ViewerDock


# ── Node catalogue, searched by the Tab popup on the graph ───────────────────

NODE_CATALOGUE = [
    {
        "section": "Sources",
        "items": [
            {
                "type":    "file",
                "label":   "📁 File",
                "desc":    "Browse any file, emit path",
                "color":   "#2d2d1a",
                "factory": FileNode,
            },
            {
                "type":    "test",
                "label":   "🧪 Test Asset",
                "desc":    "Pre-built images — no DB needed",
                "color":   "#78350f",
                "factory": TestAssetNode,
            },
            {
                "type":    "asset",
                "label":   "🗃 Asset Picker",
                "desc":    "Browse the AWS asset DB or a local folder",
                "color":   "#1d2f4a",
                "factory": AssetNode,
            },
        ],
    },
    {
        "section": "Model",
        "items": [
            {
                "type":    "model",
                "label":   "🎯 Model Selector",
                "desc":    "Pick fal.ai model + parameters",
                "color":   "#3b1f5f",
                "factory": ModelNode,
            },
        ],
    },
    {
        "section": "Pipeline",
        "items": [
            {
                "type":    "generate",
                "label":   "⚡ 3D Generator",
                "desc":    "Run fal.ai image-to-3D",
                "color":   "#064e3b",
                "factory": GenerateNode,
            },
            {
                "type":    "turnaround_split",
                "label":   "🖼 Turnaround Split",
                "desc":    "Split 4-view strip & tag each slice",
                "color":   "#0f4c5c",
                "factory": TurnaroundSplitNode,
            },
            {
                "type":    "comfyui",
                "label":   "🧊 ComfyUI 3D",
                "desc":    "Run local ComfyUI workflow",
                "color":   "#2d1b69",
                "factory": ComfyUINode,
            },
            {
                "type":    "retopo",
                "label":   "🔺 Retopo",
                "desc":    "PyMeshLab / QuadriFlow / Instant Meshes / Houdini",
                "color":   "#1a3a2a",
                "factory": RetopoNode,
            },
            {
                "type":    "houdini_retopo",
                "label":   "🎩 Houdini Retopo",
                "desc":    "Quad Remesh via hython",
                "color":   "#3b1f5c",
                "factory": HoudiniRetopNode,
            },
            {
                "type":    "glb_to_fbx",
                "label":   "🔄 GLB → FBX",
                "desc":    "Convert GLB to FBX (Blender headless)",
                "color":   "#4a2f1a",
                "factory": Glb2FbxNode,
            },
            {
                "type":    "usd_packager",
                "label":   "📦 USD Packager",
                "desc":    "FBX → structured USD asset package",
                "color":   "#173a4a",
                "factory": UsdPackagerNode,
            },
            {
                "type":    "write",
                "label":   "💾 Write",
                "desc":    "Output folder + format, with the 3D preview",
                "color":   "#2a3a1a",
                "factory": WriteNode,
            },
            {
                "type":    "asset_library_push",
                "label":   "📚 Asset Library Push",
                "desc":    "Publish a USD package to the Mihira Asset Library",
                "color":   "#1b3a2a",
                "factory": AssetLibraryPushNode,
            },
        ],
    },
]


# (node class, the widget signal carrying a finished, previewable mesh). The
# names differ because the nodes were written apart; this table is the mapping.
# Absent on purpose: Glb2Fbx and UsdPackager, whose outputs model-viewer cannot
# draw, and TurnaroundSplit, which produces images.
_PREVIEW_SIGNALS = (
    (GenerateNode,     "model_ready"),   # a fal CDN URL, not a local path
    (ComfyUINode,      "job_done"),      # textured GLB on disk
    (RetopoNode,       "retopo_done"),
    (HoudiniRetopNode, "retopo_done"),
    (UniRigNode,       "model_ready"),
    (KimodoNode,       "model_ready"),
    (BvhNode,          "model_ready"),
)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME}  ·  3D Generator  ·  {VERSION_LABEL}")
        self.resize(1400, 860)

        root = QWidget()
        self.setCentralWidget(root)
        vl = QVBoxLayout(root)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(0)

        # ── header ────────────────────────────────────────────────────────────
        header = QWidget()
        header.setFixedHeight(46)
        header.setStyleSheet("background:#1b1c1f;border-bottom:1px solid #3a3c42;")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(18, 0, 18, 0)

        brand = QLabel(f"<b style='color:#4a7fd0'>{APP_NAME}</b>"
                       "<span style='color:#e6e7ea;margin-left:8px'>3D Generator</span>")
        brand.setTextFormat(Qt.TextFormat.RichText)
        hl.addWidget(brand)

        badge = QLabel(VERSION_LABEL)
        badge.setToolTip("fal.ai  ·  ComfyUI-style  ·  PySide6")
        badge.setStyleSheet(
            "color:#6b6d75;font-size:10px;border:1px solid #3a3c42;"
            "border-radius:4px;padding:2px 8px;"
        )
        hl.addWidget(badge)
        hl.addStretch()

        wf_lbl = QLabel("Workflow:")
        wf_lbl.setStyleSheet("color:#6b6d75;font-size:10px;")
        hl.addWidget(wf_lbl)

        self._wf_combo = QComboBox()
        self._wf_combo.addItems([
            "fal.ai → Retopo",
            "ComfyUI → Retopo",
            "fal.ai → Generate only",
            "File → Retopo",
        ])
        self._wf_combo.setFixedWidth(230)
        self._wf_combo.setStyleSheet(
            "QComboBox{background:#232428;color:#e6e7ea;font-size:10px;"
            "border:1px solid #3a3c42;border-radius:3px;padding:2px 6px;}"
            "QComboBox::drop-down{border:none;}"
            "QComboBox QAbstractItemView{background:#232428;color:#e6e7ea;"
            "border:1px solid #3a3c42;selection-background-color:#3a3c42;}"
        )
        hl.addWidget(self._wf_combo)
        hl.addStretch()

        self._hint = QLabel(
            "Tab=add node  ·  Scroll=zoom  ·  Middle-drag=pan  ·  Click port→drag=connect  ·  Del=remove")
        self._hint.setStyleSheet("color:#6b6d75;font-size:10px;")
        hl.addWidget(self._hint)
        hl.addStretch()

        # The Activity and Batch Mode toggles are gone: the queue is the main view
        # now rather than something you switch into, and the log is a bottom tab.
        vl.addWidget(header)

        # ── body: main queue + bottom tabs + right panel ──────────────────────
        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        self.canvas = NodeCanvas()
        # Nodes are added by pressing Tab on the graph, not from a sidebar — see
        # ui/node_search.py. The popup is built once and reused.
        self._node_search = NodeSearchPopup(NODE_CATALOGUE, self)
        self._node_search.chosen.connect(self._add_node)
        self.canvas.add_requested.connect(self._open_node_search)
        self.log_panel = LogPanel()

        # Work items live in the queue, not on the canvas — the canvas stays an
        # editor for one workflow, and a single ComfyUI node on it is the
        # template the queue reads its server URL, workflow JSON, view node ids
        # and output dir from.
        # The app's one 3D view. Owned here rather than by the results window,
        # because a Write node's properties card is now a place it can sit.
        self.viewer_dock = ViewerDock(self)

        self.batch_queue = BatchQueuePanel(
            self._generator_widget, self._viewer_target, self._pipeline_plan,
            lambda: pipeline.orphans(self.canvas._scene),
            self._use_mesh_as_input, self._write_dir, self.viewer_dock)

        # ── bottom tabs: the log and the graph share the lower band ───────────
        # The graph is no longer the main view. During a batch it is inert — the
        # runner drives the stages directly and touches no wiring — so it earns a
        # tab, not the window. It stays in the scene either way, which is what
        # _generator_widget(), _pipeline_plan() and _viewer_target() read.
        self._bottom = QTabWidget()
        self._bottom.setDocumentMode(True)
        self._bottom.addTab(self.log_panel, "▤  Activity")
        self._bottom.addTab(self.canvas, "⬡  Nodes")
        self._bottom.currentChanged.connect(self._on_bottom_tab)
        # Double-click the tab bar to fold the band away and give the queue the
        # whole height, the way a Blender editor collapses.
        self._bottom.tabBarDoubleClicked.connect(self._toggle_bottom)

        left = QSplitter(Qt.Orientation.Vertical)
        left.addWidget(self.batch_queue)
        left.addWidget(self._bottom)
        left.setStretchFactor(0, 1)
        left.setStretchFactor(1, 0)
        left.setSizes([560, 300])          # ~35% to the tabs
        left.setHandleWidth(4)
        self._left_split = left

        # ── right panel: one properties column ────────────────────────────────
        # Everything that has properties is a card in the same stack — the queue
        # item you clicked and every node you opened. It was a QStackedWidget
        # holding the inspector on one page and the node sections on the other,
        # which made the two mutually exclusive: while any node was open, clicking
        # a card updated a page nobody could see, and its details appeared only
        # after closing every node. One column, one interaction: a click adds a
        # card, the ✕ removes it.
        self._props = self._build_node_props()
        # Selecting a node on the graph adds its controls; clicking a queue card
        # adds the item's. The scene is the source of truth rather than a click
        # handler, so Del, Tab-add and clearSelection() all route through the
        # same place.
        self.canvas._scene.selectionChanged.connect(self._on_node_selection)
        self.batch_queue.inspector.shown.connect(self._on_item_shown)
        self.batch_queue.on_gallery_closed = self._reclaim_viewer
        # Opened from the start, so the column is a panel rather than a blank
        # space before the first click. Empty, it says what to click.
        self._append_section(None, "Item", self.batch_queue.inspector, top=True)
        right = QWidget()
        right.setMinimumWidth(320)
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(0)
        rv.addWidget(self._props, 1)

        outer_split = QSplitter(Qt.Orientation.Horizontal)
        outer_split.addWidget(left)
        outer_split.addWidget(right)
        outer_split.setStretchFactor(0, 1)
        outer_split.setStretchFactor(1, 0)
        outer_split.setSizes([1040, 360])
        outer_split.setChildrenCollapsible(False)
        outer_split.setHandleWidth(4)
        body_layout.addWidget(outer_split, 1)

        vl.addWidget(body, 1)

        self._build_default_graph()
        self._wf_combo.currentIndexChanged.connect(self._switch_workflow)

        self._on_bottom_tab(self._bottom.currentIndex())
        # The queue is always the live view now, so what set_active() used to do
        # on entering batch mode — borrow the 3D view, fill the template strip —
        # happens once, at startup. Deferred rather than called here: it reparents
        # a QWebEngineView, and Chromium's native window takes its geometry from
        # the parent at reparent time. Done before the window has laid out, it
        # sizes itself to the whole client area and paints the splitters black.
        QTimer.singleShot(400, lambda: self.batch_queue.set_active(True))
        QTimer.singleShot(600, self._announce_plan)

    # ── node properties ───────────────────────────────────────────────────────

    def _build_node_props(self) -> QWidget:
        page = QWidget()
        page.setStyleSheet("background:#191a1d;")
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        head = QWidget()
        head.setStyleSheet("border-bottom:1px solid #26282c;")
        hh = QHBoxLayout(head)
        hh.setContentsMargins(12, 8, 12, 8)
        self._props_title = QLabel("Properties")
        self._props_title.setStyleSheet(
            "color:#e6e7ea;font-size:13px;font-weight:600;border:none;")
        hh.addWidget(self._props_title, 1)
        clear = QPushButton("Close all")
        clear.setStyleSheet(
            "QPushButton{background:#232428;color:#e6e7ea;border:1px solid #3a3c42;"
            "border-radius:3px;padding:2px 8px;font-size:10px;}")
        # Wrapped: clicked() emits checked, which would land in nodes_only.
        clear.clicked.connect(lambda: self._release_all_nodes())
        hh.addWidget(clear)
        outer.addWidget(head)

        # Scrolled: several nodes stacked, and a Model Selector with advanced
        # params open is taller than the column on its own.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        holder = QWidget()
        self._props_host = QVBoxLayout(holder)
        self._props_host.setContentsMargins(8, 8, 8, 8)
        self._props_host.setSpacing(8)
        self._props_host.addStretch()
        scroll.setWidget(holder)
        outer.addWidget(scroll, 1)

        # Every widget the column is holding, in the order it was added:
        # [{"node":…|None, "title":…, "section":…, "widget":…}, …]. node is None
        # for the queue item, whose widget belongs to the batch panel and must be
        # handed back rather than destroyed.
        self._hosted: list[dict] = []
        return page

    def _on_node_selection(self):
        """Selecting a node adds it to the panel; it stays until you close it.

        Appending rather than swapping, because the questions that need a
        properties panel are comparisons — this generator against that one, the
        retopo target against what feeds it. A panel that showed only the current
        selection meant clicking between two nodes to read both, and losing the
        first every time. Selection adds; nothing but the ✕ removes.
        """
        for node in self.canvas._scene.selectedItems():
            if isinstance(node, Node):
                self._append_node(node)

    def _append_node(self, node):
        if any(h["node"] is node for h in self._hosted):
            # Already open. For a Write node that still means something: the
            # results window may have taken the 3D view since, and clicking the
            # node is how you ask for it back.
            if isinstance(node, WriteNode):
                self.viewer_dock.lend_to(node._widget.preview_host,
                                         minimum_height=260)
                node._widget.attach_dock(self.viewer_dock)
            return
        if not node.has_widget():
            return
        widget = node.take_widget()
        if widget is None:
            return
        self._append_section(node, node.title, widget)

    def _on_item_shown(self, key: str, name: str = "", status: str = ""):
        """A queue card was selected — put its details in the column.

        The same gesture as selecting a node, so it reads the same way: a card
        appears, stays while you work, and closes on its ✕. Called on every
        set_item, including the "nothing selected" one: that must not open a card
        of its own, but it does clear the bar of an item that is no longer
        selected.

        An open card is retitled rather than rebuilt — its widget is the inspector
        itself, which has just refilled its own body, and a status that changes
        while a batch runs has to reach the bar without the card flickering.
        """
        entry = self._item_entry()
        if not key:
            if entry is not None:
                self._retitle(entry, "Item", "")
            return
        if entry is None:
            self._append_section(None, name or "Item", self.batch_queue.inspector,
                                 top=True, status=status)
        else:
            self._retitle(entry, name or "Item", status)

    def _item_entry(self):
        return next((h for h in self._hosted if h["node"] is None), None)

    def _retitle(self, entry: dict, title: str, status: str):
        """Update a card's bar in place: its name, and its status pill."""
        entry["title"] = title
        entry["name_label"].setText(title)
        self._style_pill(entry["pill_label"], status)
        self._sync_props_page()

    @staticmethod
    def _style_pill(pill, status: str):
        """Paint the bar's status pill, or hide it when there is no status."""
        if not status:
            pill.setVisible(False)
            return
        label, fg, bg = batch_inspector.pill_for(status)
        pill.setText(label)
        pill.setStyleSheet(
            f"color:{fg};background:{bg};border-radius:8px;padding:1px 8px;"
            f"font-size:{theme.FS_SMALL}px;font-weight:600;")
        pill.setVisible(True)

    def _append_section(self, node, title: str, widget, top: bool = False,
                        status: str = ""):
        """Add one card. top puts it above the nodes rather than after them.

        The item goes on top because it is the subject: the nodes below it are the
        settings that will be applied to it.
        """
        section, name_label, pill_label = self._make_section(node, title, widget)
        self._style_pill(pill_label, status)
        if top:
            self._props_host.insertWidget(0, section)
        else:
            # Before the trailing stretch, so sections stack from the top.
            self._props_host.insertWidget(self._props_host.count() - 1, section)
        self._hosted.append(
            {"node": node, "title": title, "section": section, "widget": widget,
             "name_label": name_label, "pill_label": pill_label})
        # A Write node's card is where the 3D view lives while it is open: the node
        # that decides what gets written should show what is about to be written.
        if isinstance(node, WriteNode):
            self.viewer_dock.lend_to(widget.preview_host, minimum_height=260)
            widget.attach_dock(self.viewer_dock)
        self._sync_props_page()

    def _make_section(self, node, title: str, widget) -> tuple:
        """One card: a bordered box, a title bar with a ✕, the widget below.

        Returns (card, name label, status pill) — the two labels because the bar is
        the card's header and has to be updatable: a queue item is renamed by
        selecting another one, and its status changes while a batch runs.

        Carded rather than stacked flush: with several nodes open the panel is a
        column of unrelated controls, and without an edge around each one there
        is nothing to say where one node's settings stop and the next begin.
        """
        box = QFrame()
        box.setObjectName("propSection")
        box.setStyleSheet(
            "#propSection{background:#1e1f23;border:1px solid #3a3c42;"
            "border-radius:6px;}")
        v = QVBoxLayout(box)
        # 1px so the card's own border stays visible around the title bar.
        v.setContentsMargins(1, 1, 1, 1)
        v.setSpacing(0)

        bar = QWidget()
        bar.setFixedHeight(30)
        # One bar colour for every node, not the node's own header tint. The
        # tints are a wayfinding cue on the canvas, where nodes sit among each
        # other; stacked in a narrow column they read as a row of unrelated
        # colours competing with the controls under them. Square bottom corners:
        # the bar meets the widget below it, and rounding both ends leaves a
        # notch where they join.
        bar.setStyleSheet(
            "background:#232428;border-bottom:1px solid #3a3c42;"
            "border-top-left-radius:5px;border-top-right-radius:5px;")
        bh = QHBoxLayout(bar)
        bh.setContentsMargins(10, 0, 4, 0)
        bh.setSpacing(6)
        name = QLabel(title)
        name.setStyleSheet(
            "color:#e6e7ea;font-size:11px;font-weight:600;background:transparent;")
        name.setToolTip(title)          # long asset names elide in a 320px column
        bh.addWidget(name, 1)

        # Only the queue item has a status; a node's pill stays hidden. It lives
        # in the bar because that is the card's header — the panel below has none.
        pill = QLabel("")
        pill.setVisible(False)
        bh.addWidget(pill)

        shut = QPushButton("✕")
        # 24px, the app's icon-button size (theme.ICON_BTN). It was 18px with an
        # 11px glyph, which is smaller than the text beside it and a hard target.
        shut.setFixedSize(24, 24)
        shut.setCursor(Qt.CursorShape.PointingHandCursor)
        shut.setToolTip("Close — hands the controls back to the node"
                        if node is not None else
                        "Close — click a card in the queue to bring it back")
        shut.setStyleSheet(
            "QPushButton{background:transparent;color:#e6e7ea;border:none;"
            "border-radius:3px;font-size:14px;}"
            "QPushButton:hover{background:#e0675f;color:#ffffff;}")
        shut.clicked.connect(lambda _=False, n=node: self._release_node(n))
        bh.addWidget(shut)

        v.addWidget(bar)
        v.addWidget(widget)
        # Explicit: hide() on close is sticky across reparenting, so a widget that
        # has been closed once and re-added would sit in the layout invisible.
        widget.show()
        return box, name, pill

    def _release_node(self, node):
        """Close one section: hand the widget back and drop the block."""
        entry = next((h for h in self._hosted if h["node"] is node), None)
        if entry is None:
            return
        self._hosted.remove(entry)
        self._give_back(entry)
        self._sync_props_page()

    def _release_all_nodes(self, nodes_only: bool = False):
        """Hand borrowed widgets back — Close all, and graph teardown.

        nodes_only for teardown: a workflow switch deletes the nodes, so their
        widgets have to come home, but the queue item is not part of the graph and
        closing its card would be an unrelated surprise.
        """
        for entry in list(self._hosted):
            if nodes_only and entry["node"] is None:
                continue
            self._hosted.remove(entry)
            self._give_back(entry)
        self._sync_props_page()

    def _give_back(self, entry):
        """Return one widget to its owner and destroy its section.

        Three owners, three endings. A live node takes its widget back. A node
        that is already gone — Del, or a workflow switch rebuilding the graph —
        gets nothing, and the widget is dropped: handing a widget to a destroyed
        C++ object is the crash, while dropping it is merely a node that comes
        back empty, and it is about to be discarded anyway. The queue item has no
        node at all; its widget is the batch panel's inspector, which outlives
        every card it appears in, so it is only unparented.
        """
        node, section, widget = entry["node"], entry["section"], entry["widget"]
        # Reclaim the view before the card goes, or it would be destroyed with it.
        if isinstance(node, WriteNode):
            self.viewer_dock.take_back(getattr(widget, "preview_host", None))
        self._props_host.removeWidget(section)
        if node is None:
            widget.setParent(None)
            widget.hide()                     # unparented, it would be a window
        else:
            import shiboken6
            if shiboken6.isValid(node):
                node.give_widget(widget)      # reparents the widget out of section
            else:
                widget.setParent(None)
                widget.deleteLater()
        section.deleteLater()

    def _sync_props_page(self):
        """Retitle the column header for whatever it is holding."""
        count = len(self._hosted)
        if not count:
            self._props_title.setText("Properties")
            return
        names = [h["title"] for h in self._hosted]
        self._props_title.setText(
            f"Properties · {count}" if count > 1 else names[0])

    # ── bottom band ───────────────────────────────────────────────────────────

    def _on_bottom_tab(self, index: int):
        """The graph hints only apply to the Nodes tab."""
        on_nodes = self._bottom.widget(index) is self.canvas
        self._hint.setVisible(on_nodes)
        if on_nodes:
            # So Tab works on the first press after switching, without having to
            # click the graph first.
            self.canvas.setFocus(Qt.FocusReason.OtherFocusReason)

    def _open_node_search(self, scene_pos):
        """Tab on the graph: search for a node to drop where the pointer is.

        Both the drop point and the selection are taken now, not when the choice
        comes back: the popup grabs the keyboard and the pointer moves over it
        while you type, so by then the cursor is over the list, not the canvas.
        """
        self._add_at = scene_pos
        selected = [i for i in self.canvas._scene.selectedItems()
                    if isinstance(i, Node)]
        self._add_near = selected[0] if len(selected) == 1 else None
        self._node_search.popup_at(QCursor.pos())

    def _toggle_bottom(self, *_):
        """Fold the bottom band away, or restore it to its last height."""
        sizes = self._left_split.sizes()
        if sizes[1] > 0:
            self._bottom_height = sizes[1]
            self._left_split.setSizes([sum(sizes), 0])
        else:
            keep = getattr(self, "_bottom_height", 300)
            self._left_split.setSizes([max(sum(sizes) - keep, 100), keep])

    def _add_node(self, factory):
        """Drop a node where Tab was pressed and wire it to the selection."""
        view = self.canvas
        at = getattr(self, "_add_at", None)
        if at is None:
            at = view.mapToScene(view.viewport().rect().center())
        node = factory()
        self._wire_to_window(node)
        # The title bar lands under the pointer rather than the node's corner,
        # which is where you were pointing when you asked for it.
        view.add_node(node, at.x() - node.W / 2, at.y() - node.TITLE_H / 2)

        near = getattr(self, "_add_near", None)
        pairs = port_kinds.auto_connect(near, node) if near is not None else []
        for out_port, in_port in pairs:
            view.link(out_port, in_port)
        if near is not None:
            made = ", ".join(f"{o.name}→{i.name}" for o, i in pairs)
            self.batch_queue.note(
                f"Added {node.title} · wired {made}" if pairs else
                f"Added {node.title} · nothing on {near.title} connects to it")

        # Select the new node so a second Tab chains off it, and only it, so the
        # next auto-connect has one unambiguous source.
        self.canvas._scene.clearSelection()
        node.setSelected(True)
        self._add_at = None
        self._add_near = None

    # ── batch queue ───────────────────────────────────────────────────────────

    def _generator_widget(self):
        """The widget batch progress is mirrored onto, or None.

        Whichever generator the selected workflow put on the canvas — a ComfyUI
        node or a fal Generate node. Looked up live rather than cached: the user
        is free to delete the node, switch workflows, or add one after opening
        the queue.
        """
        node = pipeline.generator(self.canvas._scene)
        return node._widget if node is not None else None

    def _pipeline_plan(self):
        """The stages the batch queue will run, read off the current canvas.

        This is what makes a modified workflow work: whatever is wired up — the
        built-in chains or something the user rewired — is what a batch runs.
        """
        return pipeline.plan(self.canvas._scene)

    def _viewer_target(self):
        """The widget results are previewed in — the results window's viewer.

        It used to be a 3D Viewer node hunted for on the canvas, which meant
        looking at your output depended on having wired one in, and showed one
        mesh at a time. The window owns the only web view now and gathers every
        mesh under the batch destination; see ui/glb_gallery.py.
        """
        return self.batch_queue.gallery().viewer

    # ── results window ↔ graph ────────────────────────────────────────────────

    def _wire_all_nodes(self):
        """Wire every node on the canvas, whoever built it.

        The workflow builders construct nodes directly, so relying on each of them
        to remember this was the bug: a hand-dropped File node previewed while the
        Generate and Retopo nodes the default workflow puts there did not, and a
        manual retopo run showed nothing anywhere.
        """
        for item in self.canvas._scene.items():
            if isinstance(item, Node):
                self._wire_to_window(item)

    def _wire_to_window(self, node):
        """Connections a node needs to the window rather than to another node.

        Idempotent: called per node at Tab-add and again over the whole scene
        after a workflow is built, and connecting the same signal twice would load
        the same mesh twice.
        """
        if getattr(node, "_window_wired", False):
            return
        node._window_wired = True
        if isinstance(node, FileNode):
            node._widget.preview_asked.connect(self._preview_mesh)
        if isinstance(node, WriteNode):
            # Repointing the Write node is what picking a destination used to be,
            # so the queue hears about it the same way.
            node._widget.dir_changed.connect(self.batch_queue.on_write_dir_changed)
        # Every node that finishes a previewable mesh announces it, and the window
        # shows it. Each of these used to be answered by the node scanning the
        # scene for a ViewerNode — or, for most of them, not answered at all: a
        # manual retopo produced a GLB that nothing displayed.
        #
        # Signal names differ because the nodes were written apart, so the table
        # is the mapping rather than a shared base class; adding a node here is
        # one line, and forgetting to is the bug this replaces. FBX and USD nodes
        # are deliberately absent — model-viewer renders glTF only, and offering a
        # preview that cannot draw is worse than none.
        for cls, signal_name in _PREVIEW_SIGNALS:
            if isinstance(node, cls):
                sig = getattr(node._widget, signal_name, None)
                if sig is not None:
                    sig.connect(self._show_result_mesh)
                break

    def _show_result_mesh(self, url: str):
        """A node finished a mesh: show it in the results window.

        A URL rather than a path because that is what the nodes emit — file://
        for something on disk, an http one when the mesh is still on a CDN. The
        local case goes through the gallery so the folder around it is listed
        too; a remote one has no folder to gather, so the viewer takes it
        directly and downloads it itself.
        """
        if not url:
            return
        qurl = QUrl(url)
        local = ""
        if qurl.isLocalFile():
            local = qurl.toLocalFile()
        else:
            try:
                local = url if Path(url).exists() else ""
            except OSError:
                local = ""
        if local:
            self._preview_mesh(local)
            return
        gal = self.batch_queue.gallery()
        gal.show()
        gal.raise_()
        gal.viewer.load_model(url)

    def _preview_mesh(self, path: str):
        """Show one mesh in the results window.

        Rooted at the file's own folder, not the batch destination: a File node
        points anywhere, and gathering the destination would list every mesh
        except the one asked for.
        """
        p = Path(path)
        if not p.exists():
            self.batch_queue.note(f"{p.name}: not on disk any more — {path}")
            return
        gal = self.batch_queue.gallery()
        gal.show_gathered(str(p.parent))
        # Selecting it loads it; load directly only if the gather missed it.
        if not gal.select_path(str(p)):
            gal.viewer.load_model(QUrl.fromLocalFile(str(p)).toString())

    def _use_mesh_as_input(self, path: str):
        """Send to File node: a browsed mesh becomes the graph's input.

        The other half of _preview_mesh. Without it, re-running a result through
        a stage meant reading its name off the results list and then finding it
        again in a file dialog.
        """
        node = next((i for i in self.canvas._scene.items()
                     if isinstance(i, FileNode)), None)
        if node is None:
            # Adding one rather than refusing: the graph the mesh is wanted on is
            # usually a File → Retopo chain that has not been built yet, and a
            # note saying "no File node" leaves the user to add the same node by
            # hand and re-pick the same file.
            view = self.canvas
            at = view.mapToScene(view.viewport().rect().center())
            node = FileNode()
            view.add_node(node, at.x() - node.W / 2, at.y())
            self._wire_to_window(node)
            self.batch_queue.note(
                f"Added a File node for {Path(path).name} — wire its path "
                "output into a stage.")
        else:
            self.batch_queue.note(f"File node input set to {Path(path).name}")
        node._widget.set_path(path)
        self.canvas._scene.clearSelection()
        node.setSelected(True)
        # The node only exists in the graph tab, so show it — being told a node
        # changed while looking at the Activity log is not being shown.
        self._bottom.setCurrentWidget(self.canvas)

    def _reclaim_viewer(self):
        """The results window closed: give the view back to an open Write card.

        Without this the only view would sit unparented until something asked for
        it, so closing the window would blank a preview that was on screen a moment
        earlier.
        """
        entry = next((h for h in self._hosted
                      if isinstance(h["node"], WriteNode)), None)
        if entry is None:
            return
        widget = entry["widget"]
        self.viewer_dock.lend_to(widget.preview_host, minimum_height=260)
        widget.attach_dock(self.viewer_dock)

    def _write_dir(self) -> str:
        """The output folder the graph declares, or "".

        Read live off the canvas like every other node setting, so adding a Write
        node or repointing it takes effect without a restart. The button above the
        queue is gone: one place decides where output goes, and it is on the graph.
        """
        for item in self.canvas._scene.items():
            if isinstance(item, WriteNode):
                d = item._widget.out_dir()
                if d:
                    return d
        return ""

    def _announce_plan(self):
        """Say what a Start would run, in the queue's own message line.

        Called at startup and after a workflow switch. It used to run on entering
        batch mode; there is no such moment now, but the information is the same
        and is still what makes Start a considered click.
        """
        steps = self._pipeline_plan()
        if not steps:
            self.batch_queue.note(
                "No generator node on the canvas — pick a workflow with a "
                "ComfyUI or fal Generate node in it.")
            return
        skipped = pipeline.orphans(self.canvas._scene)
        note = f"Will run: {pipeline.describe(steps)}"
        if skipped:
            note += (f"  ·  skipping {', '.join(skipped)} — "
                     "not wired to the generator")
        self.batch_queue.note(note)
        for label, reason in pipeline.unsupported(self.canvas._scene):
            self.batch_queue.note(f"{label} will not run in batch — {reason}.")

    # ── Workflow constants ─────────────────────────────────────────────────────

    _HIP_TEMPLATE = str(
        __import__("config").WORKFLOWS_DIR / "houdini_retopo_.hip"
    )

    # ── Workflow lifecycle ─────────────────────────────────────────────────────

    def _build_default_graph(self):
        self._build_workflow_full()
        self._wire_all_nodes()

    def _switch_workflow(self, index: int):
        # Stand the queue down first. Nothing is on loan any more — the results
        # window owns the only web view — but set_active is still the pair to the
        # set_active(True) below, and the template strip it fills describes a
        # graph that is about to be replaced. See BatchQueuePanel.set_active.
        self.batch_queue.set_active(False)
        # Deselect before tearing down. Removing a selected node from the scene
        # fires selectionChanged while it is still selected, which sends
        # _on_node_selection to re-open a card for a node that is one line from
        # being deleted — leaving the column holding a dead node's widget.
        self.canvas._scene.clearSelection()
        # Hand back any node widget the properties panel is holding: the node that
        # owns it is about to be deleted. The queue item's card is not part of the
        # graph, so it stays.
        self._release_all_nodes(nodes_only=True)
        self._clear_canvas()
        [
            self._build_workflow_full,
            self._build_workflow_comfyui,
            self._build_workflow_quick,
            self._build_workflow_retopo,
        ][index]()
        # After the builder, not inside it: one place that cannot be forgotten.
        self._wire_all_nodes()
        self.batch_queue.set_active(True)
        QTimer.singleShot(120, self._fit_graph)
        QTimer.singleShot(160, self._announce_plan)

    def _clear_canvas(self):
        from ui.node import Node as _Node
        for item in list(self.canvas._scene.items()):
            if isinstance(item, _Node):
                item.remove_from_scene()

    def _fit_graph(self):
        from PySide6.QtCore import Qt as _Qt
        rect = self.canvas._scene.itemsBoundingRect().adjusted(-50, -50, 50, 50)
        self.canvas.fitInView(rect, _Qt.AspectRatioMode.KeepAspectRatio)

    def _preset_hretopo(self, hretopo):
        """Pre-load the studio .hip template into a HoudiniRetopo node."""
        hretopo._widget.set_hip_workflow(self._HIP_TEMPLATE)

    # ── Workflow 1 — fal.ai → Retopo → Rig → Motion ──────────────────────────

    def _build_workflow_full(self):
        from PySide6.QtCore import QTimer
        c = self.canvas

        test    = TestAssetNode()
        model   = ModelNode()
        gen     = GenerateNode()
        hretopo = HoudiniRetopNode()

        c.add_node(test,     40,  40)
        c.add_node(model,    40, 400)
        c.add_node(gen,     360, 180)
        c.add_node(hretopo, 720, 180)

        c.wire(test.port_asset_id,  gen.port_asset_id)
        c.wire(test.port_thumb,     gen.port_thumb)
        c.wire(model.port_model_id, gen.port_model_id)
        c.wire(model.port_attrs,    gen.port_attrs)
        c.wire(gen.port_model_url,  hretopo.port_mesh_in)

        gen._widget.model_ready.connect(hretopo._widget.set_mesh_in)

        self._preset_hretopo(hretopo)
        model._push()
        QTimer.singleShot(120, self._fit_graph)

    # ── Workflow 2 — ComfyUI → Retopo → FBX → USD package ────────────────────

    def _build_workflow_comfyui(self):
        from PySide6.QtCore import QTimer
        c = self.canvas

        asset   = AssetNode()
        split   = TurnaroundSplitNode()
        comfy   = ComfyUINode()
        hretopo = HoudiniRetopNode()
        fbx     = Glb2FbxNode()
        usd     = UsdPackagerNode()

        c.add_node(asset,    40,  40)
        c.add_node(split,   380,  40)
        c.add_node(comfy,   760,  40)
        c.add_node(hretopo, 1100, 40)
        c.add_node(fbx,     1440, 40)
        c.add_node(usd,     1780, 40)

        c.wire(asset.port_turnaround, split.port_url)
        c.wire(asset.port_turnaround, comfy.port_image_url)
        c.wire(asset.port_name,       comfy.port_asset_name)

        c.wire(split.port_front, comfy.port_front_img)
        c.wire(split.port_back,  comfy.port_back_img)
        c.wire(split.port_left,  comfy.port_left_img)
        c.wire(split.port_right, comfy.port_right_img)

        c.wire(comfy.port_glb_path,  hretopo.port_mesh_in)
        c.wire(hretopo.port_mesh_out, fbx.port_mesh_in)
        c.wire(fbx.port_mesh_out,     usd.port_mesh_in)

        asset._widget.asset_selected.connect(
            lambda _id, _name, _thumb, ta: comfy.port_image_url.set_value(ta) if ta else None
        )
        comfy._widget.job_done.connect(hretopo._widget.set_mesh_in)

        self._preset_hretopo(hretopo)
        QTimer.singleShot(120, self._fit_graph)

    # ── Workflow 3 — fal.ai → Quick View ─────────────────────────────────────

    def _build_workflow_quick(self):
        from PySide6.QtCore import QTimer
        c = self.canvas

        test  = TestAssetNode()
        model = ModelNode()
        gen   = GenerateNode()

        c.add_node(test,   40,  40)
        c.add_node(model,  40, 380)
        c.add_node(gen,   360, 180)

        c.wire(test.port_asset_id,  gen.port_asset_id)
        c.wire(test.port_thumb,     gen.port_thumb)
        c.wire(model.port_model_id, gen.port_model_id)
        c.wire(model.port_attrs,    gen.port_attrs)


        model._push()
        QTimer.singleShot(120, self._fit_graph)

    # ── Workflow 4 — File → Retopo → Rig ─────────────────────────────────────

    def _build_workflow_retopo(self):
        from PySide6.QtCore import QTimer
        c = self.canvas

        file_node = FileNode()
        hretopo   = HoudiniRetopNode()

        c.add_node(file_node,  40, 220)
        c.add_node(hretopo,   360, 220)

        c.wire(file_node.port_path, hretopo.port_mesh_in)

        file_node._widget.path_changed.connect(hretopo._widget.set_mesh_in)

        self._preset_hretopo(hretopo)
        QTimer.singleShot(120, self._fit_graph)
