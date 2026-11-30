"""Asset Library Push node — publish a USD package to the Mihira Asset Library.

Takes the master .usda emitted by the USD Packager node, zips the package around
it and posts it to POST /assets/ingest in one request. Simpler than the older
push next door, which needs a presigned-URL round trip.

All the actual work lives in api/asset_library.py, deliberately: keeping the
client UI-free means the USD Packager node could grow a "publish when done"
checkbox later without any of this logic being duplicated.

Kept as its own node rather than folded into the packager so a failed upload —
an expired session, a backend that's down, a 400 naming a missing dependency —
can be retried without re-running the FBX→USD conversion, and so an existing
package on disk can be published by wiring a File node straight in.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QThread, Signal, Slot
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QLineEdit, QComboBox, QTextEdit, QProgressBar,
)

import api.auth as auth
from api import asset_library
from ui.node import Node, keep_until_finished
from ui.log_panel import mirror as _mirror
from services import metrics
import config as _cfg


# ── worker ───────────────────────────────────────────────────────────────────

class AssetLibraryPushWorker(QThread):
    log = Signal(str)
    progress = Signal(int, int)   # (bytes_sent, bytes_total)
    done = Signal(str, str)       # (asset_id, title)
    failed = Signal(str)

    def __init__(self, master_usda: str, title: str, description: str, tags: str,
                 visibility: str, product_type: str, base_url: str):
        super().__init__()
        self._master = master_usda.strip()
        self._title = title.strip()
        self._description = description.strip()
        self._tags = tags.strip()
        self._visibility = visibility
        self._product_type = product_type
        self._base_url = base_url.strip()

    @metrics.timed("push.asset_library")
    def run(self):
        try:
            asset = asset_library.publish(
                self._master,
                title=self._title,
                description=self._description,
                tags=self._tags,
                visibility=self._visibility,
                product_type=self._product_type,
                base_url=self._base_url or None,
                progress=lambda sent, total: self.progress.emit(sent, total),
                log=lambda msg: self.log.emit(msg),
            )
        except auth.AuthError as exc:
            # _ensure_session() already offered a login before this started, so
            # reaching here means the session died mid-upload. Don't send the
            # operator hunting through other nodes — the button above signs in.
            self.failed.emit(f"{exc} Use Sign in above.")
        except asset_library.AssetLibraryError as exc:
            # Already a message meant for a human: the library's 400s name the
            # exact files that failed validation, so don't flatten them.
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001 — never strand the button disabled
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.done.emit(str(asset.get("id", "")), str(asset.get("title", "")))


# ── widget ───────────────────────────────────────────────────────────────────

class AssetLibraryPushWidget(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # Sign-in state, first thing in the node. Publishing needs a Cognito
        # session, and without this the only clue was a failure after the fact —
        # or knowing to go and press Connect on the Asset node.
        auth_row = QHBoxLayout()
        auth_row.setSpacing(4)
        self.auth_label = QLabel("")
        self.auth_label.setStyleSheet("font-size:10px;")
        self.auth_label.setWordWrap(True)
        auth_row.addWidget(self.auth_label, 1)
        self.auth_btn = QPushButton("Sign in")
        self.auth_btn.setFixedWidth(66)
        self.auth_btn.setStyleSheet(
            "QPushButton{background:#232428;color:#6aa9e8;border:1px solid #3a3c42;"
            "border-radius:4px;font-size:10px;padding:3px;}"
            "QPushButton:hover{color:#e6e7ea;}"
        )
        auth_row.addWidget(self.auth_btn)
        layout.addLayout(auth_row)

        layout.addWidget(QLabel("Library URL:"))
        self.url_input = QLineEdit(_cfg.ASSET_LIBRARY_URL)
        self.url_input.setPlaceholderText("http://localhost:8080/api")
        layout.addWidget(self.url_input)

        layout.addWidget(QLabel("Title:"))
        self.title_input = QLineEdit()
        self.title_input.setPlaceholderText("defaults to the package folder name")
        layout.addWidget(self.title_input)

        layout.addWidget(QLabel("Description:"))
        self.desc_input = QLineEdit()
        layout.addWidget(self.desc_input)

        layout.addWidget(QLabel("Tags (comma-separated):"))
        self.tags_input = QLineEdit()
        self.tags_input.setPlaceholderText("hero, stylised, rock")
        layout.addWidget(self.tags_input)

        row = QHBoxLayout()
        row.setSpacing(4)
        col_type = QVBoxLayout()
        col_type.addWidget(QLabel("Product type:"))
        self.type_combo = QComboBox()
        # Blank first: the library treats "" as unclassified rather than a
        # validation error, so publishing without a guess is a valid choice.
        self.type_combo.addItem("(unclassified)", "")
        for value in asset_library.PRODUCT_TYPES:
            self.type_combo.addItem(value, value)
        col_type.addWidget(self.type_combo)
        row.addLayout(col_type, 1)

        col_vis = QVBoxLayout()
        col_vis.addWidget(QLabel("Visibility:"))
        self.vis_combo = QComboBox()
        for value in asset_library.VISIBILITIES:
            self.vis_combo.addItem(value, value)
        col_vis.addWidget(self.vis_combo)
        row.addLayout(col_vis, 1)
        layout.addLayout(row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(4)
        self.btn = QPushButton("📚  Publish to Library")
        self.btn.setMinimumHeight(32)
        btn_row.addWidget(self.btn, 1)
        layout.addLayout(btn_row)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setVisible(False)
        layout.addWidget(self.bar)

        self.status = QLabel("")
        self.status.setStyleSheet("color:#6b6d75;font-size:10px;")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)


    def refresh_auth(self):
        """Show who's signed in. Reflects the stored session only — Cognito can
        have expired it server-side, which is discovered when publishing."""
        if auth.is_logged_in():
            who = auth.current_email() or "signed in"
            self.auth_label.setText(f"✓ {who}")
            self.auth_label.setStyleSheet("color:#6fbf73;font-size:10px;")
            self.auth_btn.setText("Sign out")
        else:
            self.auth_label.setText("Not signed in — required to publish")
            self.auth_label.setStyleSheet("color:#d9a54c;font-size:10px;")
            self.auth_btn.setText("Sign in")

    def set_usd_in(self, path):
        """Input port changed — show what will be published, and prefill a title."""
        path = (path or "").strip() if isinstance(path, str) else ""
        if not path:
            self.set_status("")
            return
        # Name from the layer, not its directory — the packager stages into a
        # generated temp folder, so the directory name is noise.
        name = asset_library.package_name(path)
        self.set_status(f"Ready: {name}/{Path(path).name}")
        if not self.title_input.text().strip():
            self.title_input.setText(name)

    def set_running(self, running: bool):
        self.btn.setEnabled(not running)
        self.bar.setVisible(running)
        if running:
            self.bar.setValue(0)

    def set_progress(self, done: int, total: int):
        if total > 0:
            self.bar.setValue(int(done * 100 / total))

    def append_log(self, msg: str):
        # Mirror into the shared activity log under the canvas so progress is
        # visible without hunting for this node on the graph.
        _mirror(self, msg)

    def set_status(self, msg: str, color: str = "#6b6d75"):
        self.status.setText(msg)
        self.status.setStyleSheet(f"color:{color};font-size:10px;")

    @Slot(str)
    def _on_log_status(self, msg: str):
        self.set_status(msg[:80], "#6aa9e8")


# ── node ─────────────────────────────────────────────────────────────────────

class AssetLibraryPushNode(Node):
    W = 320

    def __init__(self):
        super().__init__("Asset Library Push", "#1b3a2a")

        self._widget = AssetLibraryPushWidget()
        self.set_content(self._widget)

        # input: the master .usda from UsdPackagerNode's usd_out — or a FileNode
        # pointing at a package already on disk.
        self.port_usd_in = self.add_input("usd_in")
        # output: the created asset's UUID, for anything downstream that wants it
        self.port_asset_id = self.add_output("asset_id")

        self.port_usd_in.on_value_changed = self._widget.set_usd_in

        self._worker: AssetLibraryPushWorker | None = None
        self._widget.btn.clicked.connect(self._push)
        self._widget.auth_btn.clicked.connect(self._toggle_auth)
        self._widget.refresh_auth()

    def _toggle_auth(self):
        from PySide6.QtWidgets import QApplication

        from ui.login_dialog import LoginDialog
        if auth.is_logged_in():
            auth.logout()
        else:
            LoginDialog(QApplication.activeWindow()).exec()
        self._widget.refresh_auth()

    def _ensure_session(self) -> bool:
        """Get a usable token, prompting for sign-in if the session is dead.

        Shares ui/auth_gate with the AWS asset picker and the batch runner, so one
        sign-in serves all three. Done here on the GUI thread where a dialog can
        still be shown; a worker discovering a dead session can only report it.
        """
        from ui import auth_gate

        ok, why = auth_gate.ensure_session(self._widget)
        self._widget.refresh_auth()
        if not ok:
            self._widget.set_status(why, "#e0675f")
        return ok

    def _push(self):
        master = (self.port_usd_in.value or "").strip()
        if not master:
            self._widget.set_status(
                "Connect usd_in (USD Packager, or a File node)", "#e0675f")
            return
        if not Path(master).is_file():
            self._widget.set_status(f"Not found: {master}", "#e0675f")
            return

        if not self._ensure_session():
            return

        title = (self._widget.title_input.text().strip()
                 or asset_library.package_name(master))

        self._widget.set_running(True)
        self._widget.set_status("Zipping package…", "#d9a54c")

        self._worker = AssetLibraryPushWorker(
            master,
            title,
            self._widget.desc_input.text(),
            self._widget.tags_input.text(),
            self._widget.vis_combo.currentData(),
            self._widget.type_combo.currentData(),
            self._widget.url_input.text(),
        )
        self._worker.log.connect(self._widget.append_log)
        self._worker.log.connect(self._widget._on_log_status)
        self._worker.progress.connect(self._widget.set_progress)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        keep_until_finished(self, self._worker)
        self._worker.start()

    def _on_done(self, asset_id: str, title: str):
        self._widget.set_running(False)
        self._widget.set_status(f"Published “{title}”", "#6fbf73")
        self._widget.append_log(f"asset id: {asset_id}")
        self.port_asset_id.set_value(asset_id)

    def _on_failed(self, err: str):
        self._widget.set_running(False)
        self._widget.set_status(err, "#e0675f")
        self._widget.append_log(f"FAILED: {err}")
