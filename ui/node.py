"""Base classes: Node, Port, Connection for the node-graph canvas."""
from __future__ import annotations
from typing import Callable, Optional

from PySide6.QtWidgets import (
    QGraphicsItem, QGraphicsEllipseItem, QGraphicsPathItem,
    QGraphicsProxyWidget, QWidget,
)
from PySide6.QtCore import Qt, QRectF, QPointF, QObject, Signal
from PySide6.QtGui import QPainter, QColor, QPen, QPainterPath, QFont

from ui import theme


# ── Main-thread bridge ────────────────────────────────────────────────────────

class _MainThreadBridge(QObject):
    _fire = Signal(object, object)

    def __init__(self):
        super().__init__()
        self._fire.connect(self._invoke, Qt.ConnectionType.QueuedConnection)

    def invoke(self, fn: Callable, value):
        self._fire.emit(fn, value)

    def _invoke(self, fn: Callable, value):
        try:
            fn(value)
        except Exception as e:
            print(f"[Bridge] callback error: {e}")

_bridge = _MainThreadBridge()


# ── Port ──────────────────────────────────────────────────────────────────────

_PORT_ROW_H = 24   # height per socket row
_PORT_PAD   = 6    # top/bottom padding inside the socket block
_LABEL_GAP  = 16   # empty space held between the input and output label columns

class Port(QGraphicsEllipseItem):
    R = 6

    def __init__(self, node: "Node", name: str, is_input: bool):
        r = Port.R
        super().__init__(-r, -r, r * 2, r * 2, node)
        self.node = node
        self.name = name
        self.is_input = is_input
        self.value: Optional[str] = None
        self.connections: list["Connection"] = []
        self.on_value_changed: Optional[Callable[[str], None]] = None

        self.setBrush(QColor(theme.PORT_CORE))
        self.setPen(QPen(QColor(theme.PORT_IN if is_input else theme.PORT_OUT), 2))
        self.setZValue(4)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def set_value(self, value: str):
        if not value:
            return
        self.value = value
        print(f"[Port] {self.node.title}.{self.name} = {str(value)[:60]}")
        if self.on_value_changed:
            _bridge.invoke(self.on_value_changed, value)
        for conn in self.connections:
            if conn.src is self and conn.dst:
                conn.dst.set_value(value)


# ── Connection ────────────────────────────────────────────────────────────────

class Connection(QGraphicsPathItem):
    def __init__(self, src: Port, dst: Optional[Port] = None):
        super().__init__()
        self.src = src
        self.dst = dst
        self._temp: Optional[QPointF] = None
        pen = QPen(QColor(theme.PRIMARY), 2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        self.setPen(pen)
        self.setZValue(-1)
        self.update_path()

    def set_temp(self, pos: QPointF):
        self._temp = pos
        self.update_path()

    def update_path(self):
        p0 = self.src.scenePos()
        p1 = (self.dst.scenePos() if self.dst else self._temp)
        if p1 is None:
            return
        offset = max(abs(p1.x() - p0.x()) * 0.5, 60)
        path = QPainterPath(p0)
        path.cubicTo(
            QPointF(p0.x() + offset, p0.y()),
            QPointF(p1.x() - offset, p1.y()),
            p1,
        )
        self.setPath(path)


# ── Node ──────────────────────────────────────────────────────────────────────

class Node(QGraphicsItem):
    W = 300
    TITLE_H = 30
    _CLOSE_W = 18

    def __init__(self, title: str, header_color: str):
        super().__init__()
        self.title = title
        self.header_color = header_color
        self.input_ports:  list[Port] = []
        self.output_ports: list[Port] = []
        self._h = self.TITLE_H + 20
        self._widget_h = 0
        self._proxy: Optional[QGraphicsProxyWidget] = None
        self._close_hover = False

        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setAcceptHoverEvents(True)

    # ── socket block helpers ──────────────────────────────────────────────────
    #
    # Inputs and outputs share rows in one block under the title: input on the
    # left edge, output on the right. Previously outputs sat in their own strip
    # *below* the widget, so their y depended on the live widget height — opening
    # the ComfyUI node's log box slid its outputs down and dragged every
    # downstream wire with it. Anchoring both sides to a fixed offset decouples
    # wire geometry from body height, and puts a node's whole contract on its
    # top edge instead of at both ends of a tall widget.

    def _socket_rows(self) -> int:
        return max(len(self.input_ports), len(self.output_ports))

    def _socket_h(self) -> int:
        rows = self._socket_rows()
        return (rows * _PORT_ROW_H + 2 * _PORT_PAD) if rows else 0

    def _socket_y(self, row: int) -> int:
        return self.TITLE_H + _PORT_PAD + row * _PORT_ROW_H + _PORT_ROW_H // 2

    # ── content / port management ─────────────────────────────────────────────

    def set_content(self, widget: QWidget):
        widget.setFixedWidth(self.W)
        self._widget_h = max(widget.sizeHint().height(), 0)
        self._proxy = QGraphicsProxyWidget(self)
        self._proxy.setWidget(widget)
        self._proxy.geometryChanged.connect(self._on_proxy_resized)
        self._layout_ports()

    def take_widget(self) -> Optional[QWidget]:
        """Detach the content widget so a panel can host it, and shrink to fit.

        The node keeps its title and ports — that is what you drag and wire —
        while the controls move to the properties panel. Nothing is rebuilt:
        it is the same widget, so whatever it was mid-edit stays that way, and
        there is no second copy to drift out of step with this one.
        """
        if self._proxy is None:
            return None
        widget = self._proxy.widget()
        if widget is None:
            return None
        # Remember the height it was actually rendering at. A widget's size hint
        # is not the height it ends up with once laid out — Houdini Retopo came
        # back 28px shorter than it left when the hint was used to restore it.
        self._borrowed_h = int(self._proxy.geometry().height()) or self._widget_h
        self._proxy.setWidget(None)
        # The proxy keeps the geometry of the widget it just gave up, and
        # _cur_h()/_layout_ports() both measure the proxy — so without this the
        # node still reserves the full height of a widget that is no longer
        # there, and it looks like nothing happened.
        self._proxy.resize(0, 0)
        # setFixedWidth in set_content pinned it to the node's width; the panel
        # is a different width and should get a widget that can fill it.
        widget.setMinimumWidth(0)
        widget.setMaximumWidth(16777215)
        self._widget_h = 0
        self.prepareGeometryChange()
        self._layout_ports()
        return widget

    def give_widget(self, widget: QWidget) -> None:
        """Put a borrowed content widget back on the node."""
        if self._proxy is None or widget is None:
            return
        # setWidget() only accepts a widget with no parent — a layout's takeAt()
        # detaches the *item*, not the widget, so without this the widget is
        # still owned by the panel and the embed silently fails ("cannot embed
        # widget which is not a toplevel widget"), leaving the node blank.
        widget.setParent(None)
        widget.setFixedWidth(self.W)
        # Re-lay out at the node's width before measuring. The panel column is
        # narrower, so labels wrapped and the size hint grew there; embedding
        # without recomputing brings the node back taller than it left.
        if widget.layout() is not None:
            widget.layout().activate()
        widget.adjustSize()
        self._proxy.setWidget(widget)
        self._widget_h = (getattr(self, "_borrowed_h", 0)
                          or max(widget.sizeHint().height(), 0))
        self._proxy.resize(self.W, self._widget_h)
        self._borrowed_h = 0
        self.prepareGeometryChange()
        self._layout_ports()

    def has_widget(self) -> bool:
        return self._proxy is not None and self._proxy.widget() is not None

    def add_input(self, name: str) -> Port:
        p = Port(self, name, True)
        self.input_ports.append(p)
        self._layout_ports()
        return p

    def add_output(self, name: str) -> Port:
        p = Port(self, name, False)
        self.output_ports.append(p)
        self._layout_ports()
        return p

    def _layout_ports(self):
        sock_h = self._socket_h()

        # Use live proxy height if rendered, else fall back to sizeHint. An
        # emptied proxy (take_widget) keeps the geometry of the widget it gave
        # up, so the height is only meaningful while it still holds one.
        if self._proxy is not None and self._proxy.widget() is not None:
            ph = int(self._proxy.geometry().height())
            w_h = ph if ph > 0 else self._widget_h
        else:
            w_h = self._widget_h

        # Widget sits below the socket block
        if self._proxy:
            self._proxy.setPos(0, self.TITLE_H + sock_h)

        # Total node height
        self._h = self.TITLE_H + sock_h + w_h + 4

        # Both sides read from the same row index, so socket y never depends on
        # the widget height below them.
        for i, p in enumerate(self.input_ports):
            p.setPos(0, self._socket_y(i))
        for i, p in enumerate(self.output_ports):
            p.setPos(self.W, self._socket_y(i))

    def _on_proxy_resized(self):
        new_h = int(self._proxy.geometry().height()) if self._proxy else 0
        if new_h == self._widget_h or new_h == 0:
            return
        self._widget_h = new_h
        self.prepareGeometryChange()
        self._layout_ports()
        # Deliberately no connection repaint here: sockets are anchored above the
        # widget, so a body resize cannot move them. Only the body grew.
        self.update()

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            for p in self.input_ports + self.output_ports:
                for c in p.connections:
                    c.update_path()
        return super().itemChange(change, value)

    def _close_rect(self) -> QRectF:
        return QRectF(self.W - self._CLOSE_W - 2, 6, self._CLOSE_W, self.TITLE_H - 12)

    def remove_from_scene(self):
        scene = self.scene()
        if scene is None:
            return
        for p in self.input_ports + self.output_ports:
            for c in list(p.connections):
                scene.removeItem(c)
                other = c.dst if c.src is p else c.src
                if other and other is not p:
                    try:
                        other.connections.remove(c)
                    except ValueError:
                        pass
            p.connections.clear()
        scene.removeItem(self)

    def mousePressEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and self._close_rect().contains(event.pos())):
            self.remove_from_scene()
            return
        super().mousePressEvent(event)

    def hoverMoveEvent(self, event):
        hover = self._close_rect().contains(event.pos())
        if hover != self._close_hover:
            self._close_hover = hover
            self.update()
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event):
        if self._close_hover:
            self._close_hover = False
            self.update()
        super().hoverLeaveEvent(event)

    def _cur_h(self) -> int:
        """Live height — accounts for dynamic widget resize (e.g. gallery expand)."""
        if self._proxy is not None and self._proxy.widget() is not None:
            ph = int(self._proxy.geometry().height())
            if ph > 0:
                return self.TITLE_H + self._socket_h() + ph + 4
        return self._h

    def boundingRect(self) -> QRectF:
        # Must fully enclose the drop shadow painted at (4, 4, W, h) — i.e. out
        # to x=W+4, y=h+4 — or region-based viewport updates leave shadow trails
        # when the node is dragged.
        h = self._cur_h()
        return QRectF(-2, -2, self.W + 8, h + 8)

    def shape(self) -> QPainterPath:
        path = QPainterPath()
        path.addRoundedRect(0, 0, self.W, self._cur_h(), 8, 8)
        return path

    def paint(self, painter: QPainter, option, widget=None):
        h      = self._cur_h()
        sock_h = self._socket_h()

        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Drop shadow
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, theme.NODE_SHADOW_A))
        painter.drawRoundedRect(4, 4, self.W, h, 8, 8)

        # Node body
        painter.setBrush(QColor(theme.NODE_BODY))
        painter.drawRoundedRect(0, 0, self.W, h, 8, 8)

        # Title bar: neutral, with the node's own colour as a stripe rather than a
        # full fill. Twelve saturated header blocks made the canvas read as the
        # loudest thing on screen; as a stripe the hue still identifies the node
        # type at a glance but the meshes stay the brightest thing in the frame.
        painter.setBrush(QColor(theme.NODE_HEADER))
        painter.drawRoundedRect(0, 0, self.W, self.TITLE_H, 8, 8)
        painter.drawRect(0, self.TITLE_H - 8, self.W, 8)
        painter.setBrush(QColor(self.header_color))
        painter.drawRect(0, 0, 3, self.TITLE_H)

        # Socket block background + divider — one strip for both sides
        if sock_h > 0:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(theme.NODE_SOCKETS))
            painter.drawRect(0, self.TITLE_H, self.W, sock_h)
            painter.setPen(QPen(QColor(theme.DIVIDER), 1))
            painter.drawLine(0, self.TITLE_H + sock_h, self.W, self.TITLE_H + sock_h)

        # Port labels (drawn directly — more reliable than child QGraphicsTextItems).
        # The two columns split the width with _LABEL_GAP held empty between them,
        # so an input and an output on the same row can never run together. Names
        # too long for their column elide in the middle, keeping both the leading
        # word and the suffix readable ("metallic_roughness" → "metall…hness").
        painter.setFont(QFont(theme.FAMILY_MONO, 8))
        r = Port.R
        inset = r + 8
        col_w = (self.W - 2 * inset - _LABEL_GAP) / 2
        metrics = painter.fontMetrics()

        for i, p in enumerate(self.input_ports):
            cy = self._socket_y(i)
            painter.setPen(QColor(theme.INK_DIM))
            painter.drawText(
                QRectF(inset, cy - _PORT_ROW_H // 2, col_w, _PORT_ROW_H),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                metrics.elidedText(p.name, Qt.TextElideMode.ElideMiddle, int(col_w)),
            )

        for i, p in enumerate(self.output_ports):
            cy = self._socket_y(i)
            painter.setPen(QColor(theme.INK_DIM))
            painter.drawText(
                QRectF(self.W - inset - col_w, cy - _PORT_ROW_H // 2, col_w, _PORT_ROW_H),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                metrics.elidedText(p.name, Qt.TextElideMode.ElideMiddle, int(col_w)),
            )

        # Title text
        painter.setPen(QColor(theme.INK))
        painter.setFont(QFont(theme.FAMILY_UI, 9, QFont.Weight.DemiBold))
        painter.drawText(
            QRectF(12, 0, self.W - self._CLOSE_W - 18, self.TITLE_H),
            Qt.AlignmentFlag.AlignVCenter,
            self.title.upper(),
        )

        # Close button
        cr = self._close_rect()
        if self._close_hover:
            painter.setPen(Qt.PenStyle.NoPen)
            _wash = QColor(theme.ERR)
            _wash.setAlpha(64)
            painter.setBrush(_wash)
            painter.drawRoundedRect(cr, 3, 3)
        painter.setPen(QColor(theme.ERR) if self._close_hover else QColor(theme.INK_MUTED))
        painter.setFont(QFont(theme.FAMILY_UI, 11))
        painter.drawText(cr, Qt.AlignmentFlag.AlignCenter, "×")

        # Node border
        painter.setBrush(Qt.BrushStyle.NoBrush)
        col = theme.NODE_BORDER_SEL if self.isSelected() else theme.NODE_BORDER
        painter.setPen(QPen(QColor(col), 1.5 if self.isSelected() else 1))
        painter.drawRoundedRect(0, 0, self.W, h, 8, 8)


def keep_until_finished(owner, worker) -> None:
    """Hold a QThread until it has actually finished, then let it go.

    A node that does `self._worker = Worker(...)` and starts it drops the last
    reference the moment a second run reassigns the attribute — and Python
    collecting a live QThread is not an exception but a qFatal:

        QThread: Destroyed while thread is still running

    which Windows reports as 0xc0000409 with no Python traceback (crash.log has
    it only because crashlog installs a Qt message handler). done/failed are
    emitted from *inside* run(), so releasing on those signals is too early;
    finished() fires after run() returns, and wait() then guarantees the thread
    is really over before the destructor can see it.

    Observed for real after a fal generation completed successfully.
    """
    held = getattr(owner, "_held_threads", None)
    if held is None:
        held = []
        setattr(owner, "_held_threads", held)
    held.append(worker)

    def _drop():
        worker.wait()
        if worker in held:
            held.remove(worker)

    worker.finished.connect(_drop, Qt.ConnectionType.QueuedConnection)
