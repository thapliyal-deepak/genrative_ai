"""The result card painted in the batch grid.

A delegate, not a widget per result. The queue exists in the first place because
a QGraphicsItem-plus-proxy-widget per asset bogged the UI down (see the module
docstring in batch_queue); giving every result a card widget would walk straight
back into that. Painting keeps a 200-item grid at the cost of 200 model items.

The delegate reads the BatchItem through a lookup rather than from item roles.
That is not indirection for its own sake: InternalMove serialises whatever sits
in a QListWidgetItem's data, so a QPixmap in a role would not survive a drag to
reorder. Only the key string stays in the item, exactly as before.

Card anatomy, top to bottom: the input turnaround as a wide thumbnail with a
progress ring overlaid, the asset name, and one line of secondary text whose
meaning follows the status — step count while running, elapsed when done, the
error when failed.
"""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QStyle, QStyledItemDelegate

from ui import theme

# The item key, unchanged: ordered_items(), the context menu and the
# double-click handler all read UserRole already, so it must not move.
KEY_ROLE = Qt.ItemDataRole.UserRole

CARD_W, CARD_H = 164, 150
THUMB_H = 92
PAD = 7
# The gap lives inside the cell. QListView spacing applies on all four sides and
# doubles between neighbours, which reads as a hole rather than a gutter.
GAP = 8

STATUS_COLOR = {
    "pending": theme.INK_MUTED,
    "running": theme.INFO,
    "done":    theme.OK,
    "failed":  theme.ERR,
}
GLYPH = {"pending": "○", "running": "●", "done": "✓", "failed": "✕"}


class CardDelegate(QStyledItemDelegate):
    """Paints one batch result, read live from the BatchItem behind the key."""

    def __init__(self, parent, lookup: Callable, is_marked: Callable):
        super().__init__(parent)
        self._lookup = lookup            # key -> BatchItem | None
        self._is_marked = is_marked      # key -> bool (loaded in the 3D viewer)

    def sizeHint(self, option, index) -> QSize:
        return QSize(CARD_W + GAP, CARD_H + GAP)

    def paint(self, painter: QPainter, option, index):
        it = self._lookup(index.data(KEY_ROLE))
        if it is None:
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        colour = QColor(STATUS_COLOR.get(it.status, theme.INK_MUTED))
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        card = QRect(option.rect.left(), option.rect.top(), CARD_W, CARD_H)

        # ── body ────────────────────────────────────────────────────────────
        painter.setPen(QPen(QColor(theme.PRIMARY if selected else theme.OUTLINE), 1))
        painter.setBrush(QColor(theme.CTRL_HOVER if (selected or hovered) else theme.CTRL))
        painter.drawRoundedRect(
            QRectF(card).adjusted(0.5, 0.5, -0.5, -0.5), theme.R_SM, theme.R_SM)

        # ── thumbnail ───────────────────────────────────────────────────────
        thumb = QRect(card.left() + 1, card.top() + 1, card.width() - 2, THUMB_H)
        painter.save()
        painter.setClipRect(thumb)
        pm = it.thumb
        if isinstance(pm, QPixmap) and not pm.isNull():
            scaled = pm.scaled(thumb.size(),
                               Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                               Qt.TransformationMode.SmoothTransformation)
            # Queued work is dimmed: at a glance the grid should read as "what
            # has happened" before "what is scheduled".
            painter.setOpacity(0.42 if it.status == "pending" else 1.0)
            painter.drawPixmap(
                thumb.left() + (thumb.width() - scaled.width()) // 2,
                thumb.top() + (thumb.height() - scaled.height()) // 2, scaled)
            painter.setOpacity(1.0)
        else:
            painter.fillRect(thumb, QColor(theme.NODE_SOCKETS))
        painter.restore()

        painter.setPen(QPen(QColor(theme.OUTLINE), 1))
        painter.drawLine(thumb.bottomLeft(), thumb.bottomRight())

        self._draw_ring(painter, thumb, it.status, colour, it.pct())
        if getattr(it, "views", None):
            self._draw_views(painter, thumb, it.views)
        if self._is_marked(it.key):
            self._draw_marker(painter, thumb)

        # ── labels ──────────────────────────────────────────────────────────
        tx, tw = card.left() + PAD, card.width() - 2 * PAD

        f = QFont(theme.FAMILY_UI)
        f.setPixelSize(theme.FS_BODY)
        painter.setFont(f)
        painter.setPen(QColor(theme.INK))
        name_rect = QRect(tx, thumb.bottom() + 6, tw, 16)
        painter.drawText(
            name_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            painter.fontMetrics().elidedText(
                it.name, Qt.TextElideMode.ElideMiddle, tw))

        fm = QFont(theme.FAMILY_MONO)
        fm.setPixelSize(theme.FS_SMALL)
        painter.setFont(fm)
        painter.setPen(QColor(theme.ERR if it.status == "failed" else theme.INK_DIM))
        sub_rect = QRect(tx, name_rect.bottom() + 1, tw, 14)
        painter.drawText(
            sub_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            painter.fontMetrics().elidedText(
                it.sub_label(), Qt.TextElideMode.ElideRight, tw))

        painter.restore()

    # ── pieces ──────────────────────────────────────────────────────────────

    @staticmethod
    def _draw_ring(painter: QPainter, thumb: QRect, status: str,
                   colour: QColor, pct: int):
        """Status as a ring: a track, an arc for progress, a glyph inside.

        drawArc takes sixteenths of a degree measured counter-clockwise from
        three o'clock, so a clockwise sweep starting at twelve is 90*16 with a
        negative span.
        """
        d = 22
        ring = QRectF(thumb.right() - d - 6, thumb.top() + 6, d, d)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(20, 21, 23, 232))
        painter.drawEllipse(ring)

        track = ring.adjusted(2, 2, -2, -2)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 30), 2.4))
        painter.drawArc(track, 0, 360 * 16)

        if pct > 0:
            pen = QPen(colour, 2.4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawArc(track, 90 * 16, -int(360 * 16 * min(pct, 100) / 100))

        f = QFont(theme.FAMILY_UI)
        f.setPixelSize(10)
        painter.setFont(f)
        painter.setPen(colour)
        painter.drawText(ring, int(Qt.AlignmentFlag.AlignCenter),
                         GLYPH.get(status, "○"))

    @staticmethod
    def _draw_views(painter: QPainter, thumb: QRect, views: dict):
        """F R B L badges — filled for an assigned view, hollow for a missing one.

        Drawn only for items that have any, so an ordinary single-image card stays
        clean. Which views are set decides what the generator receives, and that is
        worth seeing across a grid of fifty rather than one inspector at a time.
        """
        order = ("front", "right", "back", "left")
        w, h, gap = 13, 13, 2
        total = len(order) * w + (len(order) - 1) * gap
        x = thumb.left() + 6
        y = thumb.bottom() - h - 5
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(20, 21, 23, 210))
        painter.drawRoundedRect(QRectF(x - 3, y - 2, total + 6, h + 4), 3, 3)

        f = QFont(theme.FAMILY_UI)
        f.setPixelSize(9)
        f.setBold(True)
        painter.setFont(f)
        for key in order:
            box = QRect(x, y, w, h)
            on = bool(views.get(key))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(theme.OK if on else theme.CTRL))
            painter.drawRoundedRect(QRectF(box), 2, 2)
            painter.setPen(QColor(theme.VOID if on else theme.INK_MUTED))
            painter.drawText(box, int(Qt.AlignmentFlag.AlignCenter), key[0].upper())
            x += w + gap

    @staticmethod
    def _draw_marker(painter: QPainter, thumb: QRect):
        """A flag for the result currently loaded in the 3D viewer.

        The panel's message line is shared with the runner, so a "previewing X"
        note there is overwritten within seconds by the next "Submitting Y" —
        the card has to carry it instead.
        """
        bar = QRect(thumb.left() + 6, thumb.bottom() - 20, 36, 14)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.PRIMARY))
        painter.drawRoundedRect(QRectF(bar), 2, 2)
        f = QFont(theme.FAMILY_UI)
        f.setPixelSize(9)
        f.setBold(True)
        painter.setFont(f)
        painter.setPen(QColor(theme.ON_PRIMARY))
        painter.drawText(bar, int(Qt.AlignmentFlag.AlignCenter), "VIEW")
