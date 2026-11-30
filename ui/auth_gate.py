"""One sign-in check, used everywhere a Cognito session is required.

There is a single session (`~/.mihira/auth.json`) behind every AWS-backed
feature — browsing the asset DB and publishing to the Asset Library — so signing
in once covers both. What differs is *when* you can ask: a dialog is fine while
the user is clicking a button, and impossible once a batch of fifty items is
running. Hence one helper, called from the GUI thread at the moment a session
becomes necessary:

    ui/aws_picker_dialog.py          before listing assets
    ui/nodes/asset_library_push_node before a manual push
    ui/batch_queue.py                once, before the batch starts

Everything below that line — the stage functions, the workers — only ever calls
auth.get_access_token() and reports failure. Nothing prompts mid-run.
"""
from __future__ import annotations

from typing import Optional

import api.auth as auth


def have_session() -> bool:
    """True if a token can be minted right now, without prompting.

    Not auth.is_logged_in(): that only reports a refresh token on disk, and
    Cognito expires those server-side. Asking for an ID token is the only real
    test — and it refreshes silently when the stored one is merely stale.
    """
    try:
        auth.get_access_token()
        return True
    except auth.AuthError:
        return False


def ensure_session(parent=None) -> tuple[bool, str]:
    """Ensure a usable session, offering the login dialog once if needed.

    Returns (ok, message). The message is empty on success and otherwise says
    what happened, for the caller to show in its own status line.
    Must be called from the GUI thread — it can open a modal dialog.
    """
    if have_session():
        return True, ""

    from PySide6.QtWidgets import QApplication
    from ui.login_dialog import LoginDialog

    if not LoginDialog(parent or QApplication.activeWindow()).exec():
        return False, "Sign-in cancelled — this needs a Mihira session."
    if have_session():
        return True, ""
    # Signed in and still refused: report Cognito's own reason rather than
    # looping on a dialog that will not help.
    try:
        auth.get_access_token()
        return True, ""
    except auth.AuthError as e:
        return False, str(e)


def describe(prefix: str = "") -> str:
    """A short who-is-signed-in line for status bars."""
    email = auth.current_email()
    if not email:
        return f"{prefix}not signed in".strip()
    return f"{prefix}{email}".strip()


__all__ = ["have_session", "ensure_session", "describe"]
