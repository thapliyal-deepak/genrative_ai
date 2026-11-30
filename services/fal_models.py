"""The fal.ai models the app offers, readable without importing Qt.

The canonical list lives *here*, and ui/nodes/model_node.py imports it.

It used to live there, and everything else parsed it out of that file with ast
so that services/ would not depend on ui/. That worked everywhere except the
one place it mattered most: a frozen build has no ui/nodes/model_node.py on
disk — PyInstaller compiles modules into an archive — so the read failed, the
one-entry fallback took over, and the shipped web tray offered a single cloud
model out of fifteen. Silently, because a fallback is not an error.

Defining it in a module that services/ can simply import removes the file read,
the ast parse and the fallback in one go, and the frozen build carries the real
list because it is code rather than data. build.py still parses this file for
the Blender addon's stamped copy, which is a build-time read of a file that is
always on disk.
"""
from __future__ import annotations


FAL_MODELS = [
    ("Hunyuan3D v3 — Best Quality",  "fal-ai/hunyuan3d-v3/image-to-3d"),
    ("Tripo H3.1 — Fast, High-Res",  "fal-ai/tripo3d/h3.1/image-to-3d"),
    # No "fal-ai/" prefix on v7, unlike every other entry here — that is
    # fal's own id for it, not a typo. Getting it wrong is a 404 at
    # submit time, long after the user has picked the model.
    ("Meshy-7 — Smart Topology",     "meshy/v7/image-to-3d"),
    ("Meshy-6 — Production Ready",   "fal-ai/meshy/v6/image-to-3d"),
    ("Trellis 2 — Versatile",        "fal-ai/trellis-2"),
    ("Rodin v2.5 — Realistic",       "fal-ai/hyper3d/rodin/v2.5"),
    ("SAM 3D — Objects",             "fal-ai/sam-3/3d-objects"),
    ("Tripo v2.5",                   "fal-ai/tripo3d/tripo/v2.5/image-to-3d"),
    ("Rodin v2",                     "fal-ai/hyper3d/rodin/v2"),
    ("Pixal3D",                      "fal-ai/pixal3d"),
    ("Hunyuan 3D Pro",               "fal-ai/hunyuan-3d/v3.1/pro/image-to-3d"),
    ("Hunyuan3D v2",                 "fal-ai/hunyuan3d/v2"),
    ("Meshy-6 Preview",              "fal-ai/meshy/v6-preview/image-to-3d"),
    ("SAM 3D — Body",                "fal-ai/sam-3/3d-body"),
    ("Trellis Multi-view",           "fal-ai/trellis/multi"),
    ("Hunyuan3D v2 Multi-view",      "fal-ai/hunyuan3d/v2/multi-view"),
    ("Meshy-7 Multi-view",           "meshy/v7/multi-image-to-3d"),
]


def fal_models() -> list[tuple[str, str]]:
    """[(label, model_id)] in the order the app lists them."""
    return list(FAL_MODELS)
