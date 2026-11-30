"""Pipeline stages as importable functions — the work without the GUI.

Each module here exposes `run(...)` taking plain values and returning plain
values (see base.py for the contract), plus a `resolve_*` helper that finds the
external tool the stage drives. The node widgets in ui/nodes/ call these through
a thin QThread; `python -m services.stages` calls them from a shell.

Extracted stages so far: asset_library, fal_generate, fetch, glb_to_fbx,
turnaround, usd_packager.
"""
from __future__ import annotations

from services.stages import (asset_library, fal_generate, fetch, glb_to_fbx,
                             turnaround, usd_packager)
from services.stages.base import LogFn, StageError

__all__ = ["asset_library", "fal_generate", "fetch", "glb_to_fbx",
           "turnaround", "usd_packager", "LogFn", "StageError"]
