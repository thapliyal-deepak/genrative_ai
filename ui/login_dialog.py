from __future__ import annotations
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton,
)
from PySide6.QtCore import QThread, Signal
import api.auth as auth


class _Worker(QThread):
    success = Signal()
    failure = Signal(str)

    def __init__(self, email: str, password: str):
        super().__init__()
        self._email    = email
        self._password = password

    def run(self):
        try:
            auth.login(self._email, self._password)
            self.success.emit()
        except auth.AuthError as e:
            self.failure.emit(str(e))
        except Exception as e:
            self.failure.emit(f"Unexpected error: {e}")


class LoginDialog(QDialog):
    """Email + password Cognito login. Tokens saved to ~/.mihira/auth.json."""

    def __init__(self, parent=None, message: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Mihira — Sign In")
        self.setFixedWidth(400)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 28, 28, 28)
        layout.setSpacing(14)

        title = QLabel("Sign in to Mihira")
        title.setStyleSheet("color:#e6e7ea;font-size:15px;font-weight:bold;")
        layout.addWidget(title)

        if message:
            banner = QLabel(message)
            banner.setStyleSheet(
                "color:#fca5a5;font-size:10px;background:#450a0a;"
                "border:1px solid #7f1d1d;border-radius:4px;padding:6px;"
            )
            banner.setWordWrap(True)
            layout.addWidget(banner)

        self._email = QLineEdit()
        self._email.setPlaceholderText("Email")
        self._email.setText(auth.current_email())
        self._email.setStyleSheet(self._field_style())
        layout.addWidget(self._email)

        self._password = QLineEdit()
        self._password.setPlaceholderText("Password")
        self._password.setEchoMode(QLineEdit.EchoMode.Password)
        self._password.setStyleSheet(self._field_style())
        self._password.returnPressed.connect(self._on_login)
        layout.addWidget(self._password)

        self._error = QLabel("")
        self._error.setStyleSheet("color:#e0675f;font-size:10px;")
        self._error.setWordWrap(True)
        self._error.hide()
        layout.addWidget(self._error)

        btn_row = QHBoxLayout()
        btn_row.addStretch()

        self._btn = QPushButton("Sign In")
        self._btn.setDefault(True)
        self._btn.setStyleSheet(
            "background:#4a7fd0;color:white;padding:7px 24px;"
            "border-radius:4px;font-weight:bold;"
        )
        self._btn.clicked.connect(self._on_login)
        btn_row.addWidget(self._btn)
        layout.addLayout(btn_row)

        self._worker: _Worker | None = None

    @staticmethod
    def _field_style() -> str:
        return (
            "padding:8px;border:1px solid #3a3c42;border-radius:4px;"
            "background:#0d1117;color:#e6e7ea;font-size:12px;"
        )

    def _on_login(self):
        email    = self._email.text().strip()
        password = self._password.text()
        if not email or not password:
            self._show_error("Email and password are required.")
            return
        self._btn.setEnabled(False)
        self._btn.setText("Signing in…")
        self._error.hide()
        self._worker = _Worker(email, password)
        self._worker.success.connect(self.accept)
        self._worker.failure.connect(self._on_failure)
        self._worker.start()

    def _on_failure(self, msg: str):
        self._btn.setEnabled(True)
        self._btn.setText("Sign In")
        self._show_error(msg)

    def _show_error(self, msg: str):
        self._error.setText(msg)
        self._error.show()
