"""The app's one 3D view, and whoever is currently holding it.

There is exactly one QWebEngineView in this app because each one is a Chromium
render process. It used to live inside the results window, which meant the only
way to look at a mesh was to open a second window — and looking at the mesh you
are about to write is properly part of the properties panel, not a separate
place.

So the view is owned here and lent out: to a node's properties card, or to the
results window, whichever asked last. A mesh loaded while the view is docked in
the panel appears in the panel; open the results window and the same view moves
there, still showing it. One view, two homes.

Reparenting is always deferred by a timer tick. A QWebEngineView takes its
geometry from its parent at reparent time, and doing it inside the same event
that built the container gives Chromium a parent that has not been laid out yet —
it sizes itself to the whole client area and paints over the splitters. That bug
is why BatchQueuePanel.set_active defers, and the deferral belongs here rather
than in every caller.
"""
from __future__ import annotations

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QVBoxLayout, QWidget


class ViewerDock(QObject):
    """Holds the one ViewerWidget and moves it between hosts on request."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._viewer = None
        self._host: QWidget | None = None
        self._pending: QWidget | None = None

    # ── the view itself ───────────────────────────────────────────────────────

    def viewer(self):
        """The ViewerWidget, built on first use.

        Lazily, because building it costs a Chromium render process: an app that
        never previews a mesh should never pay for one.
        """
        if self._viewer is None:
            from ui.nodes.viewer_node import ViewerWidget
            self._viewer = ViewerWidget()
        return self._viewer

    def built(self) -> bool:
        return self._viewer is not None

    def host(self) -> QWidget | None:
        """Where the view currently sits, or None if nowhere."""
        return self._host

    # ── lending ───────────────────────────────────────────────────────────────

    def lend_to(self, host: QWidget, minimum_height: int = 240):
        """Move the view into host (a widget whose layout can take it).

        Idempotent: asking for the view you already hold does nothing, so a
        properties card that re-syncs does not restart the page load.
        """
        if host is None:
            return
        if self._host is host and self._viewer is not None:
            return
        self._pending = host
        viewer = self.viewer()
        viewer.setMinimumHeight(minimum_height)
        QTimer.singleShot(0, lambda h=host: self._attach(h))

    def _attach(self, host: QWidget):
        # Another lend_to may have landed while this one waited for the tick;
        # the last request is the one that means anything.
        if self._pending is not host:
            return
        import shiboken6
        if not shiboken6.isValid(host):
            return
        layout = host.layout()
        if layout is None:
            layout = QVBoxLayout(host)
            layout.setContentsMargins(0, 0, 0, 0)
        viewer = self.viewer()
        layout.addWidget(viewer)
        viewer.show()
        self._host = host
        self._pending = None

    def take_back(self, host: QWidget | None = None):
        """Remove the view from its host, or from `host` only if it holds it.

        The view is not destroyed — it is the app's only one, and the next host
        will want it with whatever it was showing still loaded.
        """
        if self._viewer is None:
            return
        if host is not None and self._host is not host:
            return
        import shiboken6
        if self._host is not None and shiboken6.isValid(self._host):
            layout = self._host.layout()
            if layout is not None:
                layout.removeWidget(self._viewer)
        self._viewer.setParent(None)
        self._viewer.hide()          # unparented, it would become a window
        self._host = None
        if self._pending is host:
            self._pending = None
