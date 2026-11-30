"""Tab-to-add: a search popup over the canvas that adds a node.

Replaces the fixed sidebar palette. The palette cost 180px of window for a list
that is read once and then ignored — and with the graph demoted to a bottom tab
there is no room to spare for it. Typing is also faster than hunting: "usd" or
"fbx" reaches the node in two keystrokes, where the sidebar needed a scroll.

The catalogue is passed in rather than imported so this stays a widget with no
opinion about what a node is; main_window owns NODE_CATALOGUE.
"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QLabel,
)
from PySide6.QtCore import Qt, Signal, QSize
from ui import theme


class NodeSearchPopup(QWidget):
    """Frameless search list. chosen(factory) fires on Enter or a click."""

    chosen = Signal(object)          # the selected item's factory callable

    def __init__(self, catalogue: list, parent=None):
        # Qt.Popup closes itself on any click outside and grabs the keyboard,
        # which is the whole interaction: type, Enter, gone.
        super().__init__(parent, Qt.WindowType.Popup)
        self._rows: list[dict] = []
        for section in catalogue:
            for item in section["items"]:
                entry = dict(item)
                entry["section"] = section["section"]
                self._rows.append(entry)

        self.setFixedWidth(340)
        self.setStyleSheet(
            f"background:{theme.PANEL};border:1px solid {theme.OUTLINE};"
            f"border-radius:{theme.R_SM}px;")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)

        self._edit = QLineEdit()
        self._edit.setPlaceholderText("Search nodes…")
        self._edit.setStyleSheet(
            f"QLineEdit{{background:{theme.CTRL};color:{theme.INK};"
            f"border:1px solid {theme.OUTLINE};border-radius:{theme.R_XS}px;"
            f"padding:5px 8px;font-size:{theme.FS_BODY}px;}}")
        outer.addWidget(self._edit)

        self._list = QListWidget()
        self._list.setFixedHeight(260)
        self._list.setStyleSheet(
            f"QListWidget{{background:{theme.VOID};color:{theme.INK};"
            f"border:1px solid {theme.OUTLINE};border-radius:{theme.R_XS}px;}}"
            f"QListWidget::item{{padding:5px 8px;}}"
            f"QListWidget::item:selected{{background:{theme.PRIMARY};"
            f"color:{theme.ON_PRIMARY};}}")
        outer.addWidget(self._list)

        self._empty = QLabel("")
        self._empty.setStyleSheet(
            f"color:{theme.INK_MUTED};font-size:{theme.FS_SMALL}px;border:none;")
        outer.addWidget(self._empty)

        self._edit.textChanged.connect(self._filter)
        self._list.itemActivated.connect(self._accept_item)
        self._list.itemClicked.connect(self._accept_item)
        self._filter("")

    # ── behaviour ────────────────────────────────────────────────────────────

    def _filter(self, text: str):
        needle = text.strip().lower()
        self._list.clear()
        for row in self._rows:
            # Match the description and section too: someone after the USD step
            # may type "package" or "publish" rather than the node's name.
            hay = " ".join((row["label"], row["desc"], row["type"],
                            row["section"])).lower()
            if all(part in hay for part in needle.split()):
                li = QListWidgetItem(f'{row["label"]}   —   {row["desc"]}')
                li.setData(Qt.ItemDataRole.UserRole, row["factory"])
                li.setSizeHint(QSize(0, 28))
                self._list.addItem(li)
        if self._list.count():
            self._list.setCurrentRow(0)
            self._empty.setText("↑↓ to move · Enter to add · Esc to close")
        else:
            self._empty.setText(f"No node matches “{text.strip()}”")

    def _accept_item(self, item: QListWidgetItem):
        factory = item.data(Qt.ItemDataRole.UserRole)
        self.close()
        if factory is not None:
            self.chosen.emit(factory)

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            item = self._list.currentItem()
            if item is not None:
                self._accept_item(item)
            return
        if key == Qt.Key.Key_Escape:
            self.close()
            return
        # Arrows drive the list while the caret stays in the search box, so you
        # never have to tab between the two.
        if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            row = self._list.currentRow() + (1 if key == Qt.Key.Key_Down else -1)
            if 0 <= row < self._list.count():
                self._list.setCurrentRow(row)
            return
        super().keyPressEvent(event)

    def popup_at(self, global_pos):
        """Show centred on global_pos and take the keyboard."""
        self._edit.clear()
        self._filter("")
        self.move(global_pos.x() - self.width() // 2, global_pos.y() - 40)
        self.show()
        self._edit.setFocus(Qt.FocusReason.PopupFocusReason)
