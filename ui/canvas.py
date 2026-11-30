"""Node-graph canvas: QGraphicsView with pan/zoom, connection drawing, dot grid."""
from __future__ import annotations
from PySide6.QtWidgets import QGraphicsView, QGraphicsScene
from PySide6.QtCore import Qt, QPointF, QEvent, Signal
from PySide6.QtGui import (
    QPainter, QColor, QPen, QWheelEvent, QPolygonF, QCursor,
)
from .node import Port, Connection, Node


class NodeCanvas(QGraphicsView):

    # Tab pressed — carries the scene position under the cursor, so the node
    # lands where you asked for it rather than in the middle of the view.
    add_requested = Signal(QPointF)

    def __init__(self):
        super().__init__()
        # Without this the view never gets keyboard focus by clicking, so Tab
        # would only reach it after the user had tabbed into it — which is the
        # very key we are taking over.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._scene = QGraphicsScene(self)
        self._scene.setSceneRect(-4000, -4000, 8000, 8000)
        self.setScene(self._scene)

        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        # SmartViewportUpdate (not BoundingRect): repaint only the regions that
        # actually changed. BoundingRect unions every pending update — e.g. an
        # animating busy-bar in one node with the node being dragged — into one
        # giant rectangle, forcing a near-full-viewport repaint (and a full
        # dot-grid redraw) on every frame while a job is running.
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.SmartViewportUpdate)
        # Cache the dot-grid background to a pixmap so drawBackground() isn't
        # re-rasterised on every repaint (only on zoom/scene-rect change).
        self.setCacheMode(QGraphicsView.CacheModeFlag.CacheBackground)
        self.setOptimizationFlag(
            QGraphicsView.OptimizationFlag.DontAdjustForAntialiasing, True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setBackgroundBrush(QColor("#141517"))
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)

        self._panning = False
        self._pan_last = QPointF()
        self._connecting = False
        self._conn_src: Port | None = None
        self._temp_conn: Connection | None = None

    # ── background grid ───────────────────────────────────────────────────────

    def drawBackground(self, painter: QPainter, rect):
        super().drawBackground(painter, rect)
        painter.setPen(QPen(QColor("#3a3c4255"), 1))
        step = 24
        l = int(rect.left()); l -= l % step
        t = int(rect.top());  t -= t % step
        pts = QPolygonF()
        x = l
        while x < rect.right():
            y = t
            while y < rect.bottom():
                pts.append(QPointF(x, y))
                y += step
            x += step
        if not pts.isEmpty():
            painter.drawPoints(pts)

    # ── zoom ──────────────────────────────────────────────────────────────────

    def wheelEvent(self, event: QWheelEvent):
        f = 1.12 if event.angleDelta().y() > 0 else 1 / 1.12
        self.scale(f, f)

    # ── mouse: pan + connection ───────────────────────────────────────────────

    def _port_at(self, view_pos) -> "Port | None":
        """Return the Port closest to view_pos within a generous hit radius."""
        scene_pos = self.mapToScene(view_pos)
        # Check all items in a small rect — catches ports even when hidden behind widgets
        for item in self._scene.items(scene_pos):
            if isinstance(item, Port):
                return item
        return None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            self._panning = True
            self._pan_last = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return

        if event.button() == Qt.MouseButton.LeftButton:
            port = self._port_at(event.pos())
            if port is not None:
                self._conn_src = port
                self._connecting = True
                self._temp_conn = Connection(port)
                self._scene.addItem(self._temp_conn)
                return
            # Empty canvas (no node / widget / port under cursor) → pan
            if self.itemAt(event.pos()) is None:
                self._panning = True
                self._pan_last = event.position()
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._panning:
            delta = event.position() - self._pan_last
            self._pan_last = event.position()
            self.horizontalScrollBar().setValue(
                int(self.horizontalScrollBar().value() - delta.x())
            )
            self.verticalScrollBar().setValue(
                int(self.verticalScrollBar().value() - delta.y())
            )
            return
        if self._connecting and self._temp_conn:
            self._temp_conn.set_temp(self.mapToScene(event.pos()))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._panning and event.button() in (
                Qt.MouseButton.MiddleButton, Qt.MouseButton.LeftButton):
            self._panning = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            return

        if self._connecting and event.button() == Qt.MouseButton.LeftButton:
            port = self._port_at(event.pos())
            if port is not None and port is not self._conn_src:
                self._finish_connection(port)
            else:
                self._abort_connection()
            return

        super().mouseReleaseEvent(event)

    # ── connection helpers ────────────────────────────────────────────────────

    def _finish_connection(self, dst: Port):
        src = self._conn_src
        # normalise so src is output, dst is input
        if src.is_input and not dst.is_input:
            src, dst = dst, src
        elif src.is_input or not dst.is_input:
            self._abort_connection()
            return

        # remove existing connections to the input port (one input ← one output)
        for old in list(dst.connections):
            self._scene.removeItem(old)
            if old.src:
                try:
                    old.src.connections.remove(old)
                except ValueError:
                    pass
        dst.connections.clear()

        # create permanent connection
        conn = Connection(src, dst)
        self._scene.addItem(conn)
        src.connections.append(conn)
        dst.connections.append(conn)
        if src.value is not None:
            dst.set_value(src.value)

        self._abort_connection()

    def _abort_connection(self):
        if self._temp_conn:
            self._scene.removeItem(self._temp_conn)
        self._temp_conn = None
        self._conn_src = None
        self._connecting = False

    # ── public ────────────────────────────────────────────────────────────────

    def add_node(self, node: Node, x: float = 0, y: float = 0) -> Node:
        self._scene.addItem(node)
        node.setPos(x, y)
        return node

    def event(self, ev):
        """Claim Tab before Qt spends it on focus navigation.

        Tab never reaches keyPressEvent: QWidget consumes it in event() to move
        focus to the next widget, so the interception has to happen here.
        """
        if (ev.type() == QEvent.Type.KeyPress
                and ev.key() == Qt.Key.Key_Tab
                and not ev.modifiers()):
            self.add_requested.emit(self.cursor_scene_pos())
            return True
        return super().event(ev)

    def cursor_scene_pos(self) -> QPointF:
        """Scene position under the pointer, or the view centre if it is away."""
        view_pos = self.mapFromGlobal(QCursor.pos())
        if not self.viewport().rect().contains(view_pos):
            view_pos = self.viewport().rect().center()
        return self.mapToScene(view_pos)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Delete:
            for item in list(self._scene.selectedItems()):
                if isinstance(item, Node):
                    item.remove_from_scene()
            return
        super().keyPressEvent(event)

    def wire(self, src_port: Port, dst_port: Port):
        """Pre-wire two ports (used when building default graph)."""
        conn = Connection(src_port, dst_port)
        self._scene.addItem(conn)
        src_port.connections.append(conn)
        dst_port.connections.append(conn)

    def link(self, src_port: Port, dst_port: Port):
        """Wire two ports as a drag would: one source per input, value carried.

        wire() is the graph-builder's version and appends blindly, which is safe
        only because it runs against a freshly built scene. Anything wiring a
        live graph — the Tab search's auto-connect — has to drop whatever was
        driving that input first, or the input ends up with two sources and the
        last value to arrive wins at random.
        """
        for old in list(dst_port.connections):
            self._scene.removeItem(old)
            if old.src:
                try:
                    old.src.connections.remove(old)
                except ValueError:
                    pass
        dst_port.connections.clear()
        self.wire(src_port, dst_port)
        if src_port.value is not None:
            dst_port.set_value(src_port.value)
