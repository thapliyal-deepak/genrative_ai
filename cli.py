"""Console entry point for the frozen build — aigenesis-cli.exe.

    aigenesis-cli.exe retopo mesh.glb --plan
    aigenesis-cli.exe comfyui img.png --workflow w.json --json

The same stages the app and the batch runner use, reachable without a GUI: this
is what the Blender addon drives, and what a farm task would call.

A separate file only because PyInstaller needs a script, not a `-m` target. It
must stay import-light for the same reason app_version does — anything imported
here is imported before argparse has even looked at the command line, and the
stage modules pull in Pillow and trimesh on their own schedule.
"""
from __future__ import annotations

import sys

# Force UTF-8 on both streams before anything can print. The stage help and the
# progress lines are full of → and …, and a console whose code page is cp1252 —
# which is the default a double-clicked exe or a service account gets — raises
# UnicodeEncodeError on the first one. `--help` did exactly that: argparse died
# in charmap_encode on the arrow in "GLB → FBX → USD package", so the exe could
# not even describe itself. build.py opens with the same three lines for the same
# reason.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

if __name__ == "__main__":
    from services.stages.__main__ import main
    sys.exit(main())
