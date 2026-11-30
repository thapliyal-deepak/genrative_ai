import sys
import os
import gc
from pathlib import Path

# Install crash logging before anything else so failures during startup —
# including native faults and worker-thread exceptions — are captured.
import crashlog
crashlog.install()

# Disable the cyclic garbage collector. In this frozen (PyInstaller) PySide6
# build, a GC pass that fires on a background QThread — e.g. while ComfyUIWorker
# parses the multi-MB /object_info JSON response, or a split worker decodes an
# image — faults during object traversal and hard-crashes the process ("Windows
# fatal exception: code 0x80000003" with "Garbage-collecting" at the top of the
# faulting thread). Reference counting still reclaims virtually everything; only
# genuine reference cycles are retained, which is acceptable for a session-scoped
# desktop app and eliminates this entire crash class.
gc.disable()

# Never route requests to the local ComfyUI through a system HTTP proxy. On
# locked-down / remote Windows machines a global proxy can intercept even
# loopback traffic, making the node's readiness probe and API calls fail while
# ComfyUI is actually up on 127.0.0.1. NO_PROXY tells urllib to bypass it.
for _k in ("NO_PROXY", "no_proxy"):
    _cur = os.environ.get(_k, "")
    os.environ[_k] = f"{_cur},127.0.0.1,localhost" if _cur else "127.0.0.1,localhost"

# MUST be set before QtWebEngine is imported/initialized (below) — Chromium reads
# these flags at engine init, so setting them afterward is a no-op. Disables the
# GPU sandbox that blocks the WebGL render process in the frozen build (a blank
# 3D Viewer that works in dev but not the .exe) and ignores the GPU blocklist so
# model-viewer renders on machines with no / blocklisted GPUs.
os.environ.setdefault(
    "QTWEBENGINE_CHROMIUM_FLAGS",
    "--disable-gpu-sandbox --no-sandbox --ignore-gpu-blocklist",
)


def _comfyui_present() -> bool:
    """Fast, import-light check — no PySide6/Qt cost if we're about to bail out."""
    from config import COMFYUI_APP_DIR
    return (COMFYUI_APP_DIR / "main.py").exists()


def _launch_installer_and_exit() -> None:
    """Hand off to the setup/installer app (built from launcher.py) and quit.

    Frozen: comfyui-installer.exe is a sibling of this exe (same _internal/, built
    from the same aigenesis.spec via PyInstaller's MERGE()).
    Dev: run launcher.py with the current interpreter.
    """
    import subprocess
    if getattr(sys, "frozen", False):
        installer = Path(sys.executable).parent / "comfyui-installer.exe"
        args = [str(installer)]
    else:
        installer = Path(__file__).parent / "launcher.py"
        args = [sys.executable, str(installer)]

    if not installer.exists():
        # Can't hand off — fall through to normal startup so the user gets a
        # real error (e.g. "ComfyUI not found") instead of the app silently
        # doing nothing.
        return
    subprocess.Popen(args)
    sys.exit(0)


if not _comfyui_present():
    _launch_installer_and_exit()

# Force UTF-8 for stdout/stderr before any third-party library (fal_client, httpx,
# etc.) runs.  On Windows the console code-page is often cp1252 or ASCII, which
# causes UnicodeEncodeError when those libraries print progress strings that
# contain non-ASCII arrows (→, …) internally.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Must run before QApplication regardless of how this module is loaded.
from PySide6.QtWebEngineQuick import QtWebEngineQuick
QtWebEngineQuick.initialize()

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from ui.main_window import MainWindow

if __name__ == "__main__":
    # Must precede QApplication: a qFatal during startup aborts the process
    # without faulthandler seeing it. See install_qt_handler's docstring.
    crashlog.install_qt_handler()

    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    # Qt reads these for the taskbar/alt-tab name, native About boxes and the
    # per-app paths QtWebEngine derives from applicationName.
    from app_version import APP_NAME, VERSION
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(VERSION)
    app.setOrganizationName("Mihira Studios")

    # Styling comes from ui/theme.py, not a .qss file on disk: the same tokens are
    # needed by Python that sets colours dynamically (status text, the canvas
    # painter), and one source beats a stylesheet plus a parallel set of literals.
    from ui import theme
    app.setStyleSheet(theme.stylesheet())

    from services.service_manager import start_services, stop_services
    start_services()
    app.aboutToQuit.connect(stop_services)

    window = MainWindow()
    window.show()
    rc = app.exec()

    # Leave without running interpreter finalization. CPython performs a final
    # garbage collection on the way out that gc.disable() (top of this file)
    # does not suppress, and it faults in this PySide6 build every time: an
    # access violation inside "Garbage-collecting" with no Python frame,
    # landing *after* all work is complete. It cost nothing but the exit
    # status — which is enough to break any wrapper that checks it.
    #
    # Safe here because the teardown that matters has already happened:
    # stop_services() runs on aboutToQuit, i.e. inside app.exec() above, and
    # the project registers no atexit handlers. os._exit does not flush
    # buffers, so that is done by hand first.
    crashlog.flush()
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.flush()
        except Exception:
            pass
    os._exit(rc)
