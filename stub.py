"""Minimal launch stub — packaged by PyInstaller into AIGenesis.exe.

Locates the bundled Python venv next to the exe and runs launcher.py.
Keeps the exe tiny; all real packages live in python/Scripts/.
"""
import os
import subprocess
import sys
from pathlib import Path


def _fatal(msg: str) -> None:
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("AIGenesis", msg)
    except Exception:
        pass
    sys.exit(1)


bundle_root = Path(sys.executable).parent
os.environ["BUNDLE_ROOT"] = str(bundle_root)

python  = bundle_root / "python" / "Scripts" / "python.exe"
launcher = bundle_root / "app" / "launcher.py"

if not python.exists():
    _fatal(
        f"Bundled Python not found:\n{python}\n\n"
        "Please re-run the installer to restore it."
    )

if not launcher.exists():
    _fatal(
        f"App files not found:\n{launcher}\n\n"
        "Please re-run the installer to restore them."
    )

subprocess.Popen(
    [str(python), str(launcher)],
    env={**os.environ, "BUNDLE_ROOT": str(bundle_root)},
)
