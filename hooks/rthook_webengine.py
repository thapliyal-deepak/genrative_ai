"""Runtime hook: point QtWebEngine at its resources inside the frozen bundle.

Runs at process start (before launcher.py is imported), so the env vars are
set before QApplication / QtWebEngineQuick.initialize() is called.
"""
import os
import sys

if getattr(sys, "frozen", False):
    # _MEIPASS is the _internal/ directory where PyInstaller extracts files.
    _meipass = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))

    os.environ.setdefault(
        "QTWEBENGINEPROCESS_PATH",
        os.path.join(_meipass, "PySide6", "QtWebEngineProcess.exe"),
    )
    os.environ.setdefault(
        "QTWEBENGINE_RESOURCES_PATH",
        os.path.join(_meipass, "resources"),
    )
    os.environ.setdefault(
        "QTWEBENGINE_LOCALES_PATH",
        os.path.join(_meipass, "qtwebengine_locales"),
    )

    # Disable the GPU sandbox before QtWebEngine initializes. Chromium reads
    # these flags at engine init; in the frozen build the sandbox blocks the
    # WebGL render process, leaving the 3D Viewer blank (works in dev, not in
    # the .exe). Set here in the runtime hook so it applies to every entry
    # point (AIGenesis + comfyui-installer) before any QtWebEngine import.
    os.environ.setdefault(
        "QTWEBENGINE_CHROMIUM_FLAGS",
        "--disable-gpu-sandbox --no-sandbox --ignore-gpu-blocklist",
    )
