"""GLB → FBX, headless.

Blender is used because trimesh — the app's built-in mesh lib — can read GLB but
cannot *write* FBX. Blender's glTF importer + FBX exporter give the highest
fidelity (materials, normals, UVs) of the freely-available options.

The Blender script below is the payload; everything around it is process
plumbing. Both live here rather than in the node so a batch runner, a CLI or a
farm task can convert without a canvas — the node keeps only its widgets.
"""
from __future__ import annotations

import glob as _glob
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Optional

from services import metrics
from services.stages.base import LogFn, StageError, logger, stream

# Blender script (run with: blender -b --python <this> -- <in.glb> <out.fbx>).
# read_factory_settings(use_empty=True) starts from a clean scene so the default
# cube/camera/light never leak into the exported FBX.
BLENDER_SCRIPT = """\
import bpy, os, sys
argv = sys.argv[sys.argv.index("--") + 1:]
glb_in, fbx_out = argv[0], argv[1]
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=glb_in)

# Textures have to reach disk as loose files with slot-shaped names, or the USD
# packager drops them without a word. Two independent reasons:
#
#   * it discovers textures from the filesystem (FbxFileTexture refs resolved
#     against the FBX's folder, else a scan for a sibling textures/ dir), so
#     anything embedded in the FBX is invisible to it; and
#   * classify_slots() in its texture_scan.py matches on FILENAME KEYWORD
#     ("basecolor", "normal", "roughness"...). Blender names GLB images
#     "Image_0"/"Image_1", which match no slot and are silently discarded.
#
# So write each map out named after the shader socket it drives.
SOCKET_SUFFIX = {
    "Base Color": "BaseColor", "Metallic": "Metallic", "Roughness": "Roughness",
    "Normal": "Normal", "Emission Color": "Emissive",
}

def _image_of(node, depth=0):
    # Walk back through Normal Map / Separate Color / etc. to the image node.
    if depth > 8:
        return None
    if node.type == 'TEX_IMAGE':
        return node.image
    for socket in node.inputs:
        for link in socket.links:
            found = _image_of(link.from_node, depth + 1)
            if found is not None:
                return found
    return None

roles = {}
for mat in bpy.data.materials:
    if not mat.use_nodes:
        continue
    bsdf = next((n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED'), None)
    if bsdf is None:
        continue
    for socket_name, suffix in SOCKET_SUFFIX.items():
        socket = bsdf.inputs.get(socket_name)
        if socket is None:
            continue
        for link in socket.links:
            img = _image_of(link.from_node)
            if img is not None:
                roles.setdefault(img.name, set()).add(suffix)

tex_dir = os.path.join(os.path.dirname(fbx_out), "textures")
os.makedirs(tex_dir, exist_ok=True)
for img in bpy.data.images:
    # GLB images arrive packed; has_data stays False until touched, so test size.
    if not tuple(img.size) or img.size[0] == 0:
        continue
    # glTF packs metallic and roughness into one image, and FBX has no slot for
    # the pair — write a copy per role so each is classifiable on its own.
    for suffix in sorted(roles.get(img.name, {"BaseColor"})):
        path = os.path.join(tex_dir, "mat_%s.png" % suffix)
        try:
            img.filepath_raw = path
            img.file_format = 'PNG'
            img.save()
            print("[glb2fbx] texture ->", os.path.basename(path))
        except Exception as exc:
            print("[glb2fbx] could not write", path, exc)

bpy.ops.export_scene.fbx(
    filepath=fbx_out,
    # RELATIVE (not COPY): the maps are already beside the FBX, and COPY without
    # a saved .blend resolves against the process CWD and dies on PermissionError.
    path_mode='RELATIVE',
    embed_textures=False,
    # Without this the glTF Y-up -> Blender Z-up conversion is left in the object
    # transform instead of the vertices; the packager reads control points, so the
    # rotation is lost and the asset lands on its side under a "upAxis = Y" label.
    bake_space_transform=True,
    apply_scale_options='FBX_SCALE_ALL',
    use_selection=False,
)
print("[glb2fbx] wrote", fbx_out)
"""


def resolve_blender(blender: str = "") -> str:
    """Find blender.exe: explicit path, then BLENDER_EXE, then install dirs.

    Returns "" when nothing is found, so a caller can offer a file picker
    (the node) or fail with its own message (the CLI). Highest version wins,
    since the globs sort by name.
    """
    if blender and Path(blender).exists():
        return blender
    env = os.environ.get("BLENDER_EXE", "")
    if env and Path(env).exists():
        return env
    candidates: list[str] = []
    if sys.platform == "win32":
        candidates.extend(_glob.glob(
            r"C:\Program Files\Blender Foundation\Blender*\blender.exe"))
    elif sys.platform == "darwin":
        candidates.extend(_glob.glob(
            "/Applications/Blender*.app/Contents/MacOS/Blender"))
    else:
        candidates.extend(_glob.glob("/usr/bin/blender"))
        candidates.extend(_glob.glob("/opt/blender*/blender"))
    return str(sorted(candidates)[-1]) if candidates else ""


def run(glb_in: str, *, blender: str = "", out_dir: str = "",
        log: Optional[LogFn] = None) -> str:
    """Convert a GLB to FBX and return the path to the written FBX.

    out_dir defaults to a fresh temp directory — one per run, not a bare temp
    file: the Blender script writes a sibling textures/ folder, and in the
    shared temp root those would collide between conversions, letting the
    packager's folder scan pick up a previous run's maps.

    The FBX is named after the source GLB because the USD Packager defaults its
    asset name to the FBX stem; a NamedTemporaryFile name once put
    "glb2fbx_n21zl6mm" into every layer of the published package.
    """
    say = logger(log)
    src = Path(glb_in)
    if not src.exists():
        raise StageError(f"Input GLB not found: {glb_in}")

    exe = resolve_blender(blender)
    if not exe:
        raise StageError("Blender not found — set BLENDER_EXE or pass --blender")

    work_dir = out_dir or tempfile.mkdtemp(prefix="glb2fbx_")
    os.makedirs(work_dir, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", src.stem) or "mesh"
    fbx_out = str(Path(work_dir) / f"{stem}.fbx")

    script_f = tempfile.NamedTemporaryFile(
        suffix=".py", delete=False, prefix="glb2fbx_script_",
        mode="w", encoding="utf-8")
    script_f.write(BLENDER_SCRIPT)
    script_f.close()
    script_path = script_f.name

    try:
        with metrics.stage("glb_to_fbx"):
            say(f"Converting {src.name} → FBX via Blender…")
            code = stream(
                [exe, "-b", "--python", script_path, "--", str(src), fbx_out],
                say)
            if code != 0:
                raise StageError("Blender exited with errors — check log")
            out = Path(fbx_out)
            if not out.exists() or out.stat().st_size < 100:
                raise StageError("Output FBX missing or empty")
    finally:
        try:
            os.unlink(script_path)
        except OSError:
            pass

    return fbx_out
