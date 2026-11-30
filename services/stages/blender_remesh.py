"""Retopo through headless Blender: QuadriFlow, or voxel rebuild.

The only remesher that needs no per-machine binary hunt. Blender is already a
dependency of the GLB → FBX stage, and resolve_blender() finds it the same way
here, so pointing that node at a build makes retopo work too. Both operators have
shipped since 2.8x, so a 4.5 install and a 5.x build behave alike.

Two modes, for the two cases services/retopo_router splits on:

  quadriflow — field-guided quads, the quality path. use_preserve_sharp keeps
               mechanical creases that isotropic remeshing would round off.
  voxel      — rebuild the surface from a signed-distance volume. Loses fine
               detail, and does not care whether the input is open, non-manifold
               or self-intersecting, which is exactly why it is the fallback for
               meshes the field-guided remeshers refuse.

Run in a subprocess, not through bpy-as-a-module: the same reason as glb_to_fbx —
a crash in a remesher takes the process with it, and that process must not be the
one holding the user's queue.
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from services.stages.base import LogFn, StageError, logger
from services.stages.glb_to_fbx import resolve_blender

# Written to a temp file rather than passed with --python-expr: it is too long for
# a command line to hold comfortably, and a file gives real tracebacks.
_SCRIPT = r'''
import sys, bpy

argv = sys.argv[sys.argv.index("--") + 1:]
src, dst, mode = argv[0], argv[1], argv[2]
target_faces = int(argv[3])
preserve_sharp = argv[4] == "1"
preserve_boundary = argv[5] == "1"
smooth_normals = argv[6] == "1"
voxel_size = float(argv[7])
adaptivity = float(argv[8])

bpy.ops.wm.read_factory_settings(use_empty=True)
ext = src.lower().rsplit(".", 1)[-1]
if ext in ("glb", "gltf"):
    bpy.ops.import_scene.gltf(filepath=src)
elif ext == "obj":
    bpy.ops.wm.obj_import(filepath=src)
elif ext == "fbx":
    bpy.ops.import_scene.fbx(filepath=src)
else:
    raise SystemExit("[remesh] unsupported input: %s" % ext)

meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
if not meshes:
    raise SystemExit("[remesh] no mesh in %s" % src)

# One object to remesh: both operators work on the active object only, and a
# generated asset that arrives as several parts would otherwise come back with
# only one of them retopologised.
for o in bpy.context.scene.objects:
    o.select_set(o.type == "MESH")
bpy.context.view_layer.objects.active = meshes[0]
if len(meshes) > 1:
    bpy.ops.object.join()
    print("[remesh] joined %d parts" % len(meshes))
obj = bpy.context.view_layer.objects.active

before = len(obj.data.polygons)
print("[remesh] in: %d faces" % before)

if mode == "voxel":
    obj.data.remesh_voxel_size = voxel_size
    obj.data.remesh_voxel_adaptivity = adaptivity
    # Volume preservation matters for thin walls, which are what a voxel pass
    # eats first.
    obj.data.use_remesh_preserve_volume = True
    bpy.ops.object.voxel_remesh()
else:
    bpy.ops.object.quadriflow_remesh(
        mode="FACES",
        target_faces=target_faces,
        use_preserve_sharp=preserve_sharp,
        use_preserve_boundary=preserve_boundary,
        smooth_normals=smooth_normals,
        # Symmetry is on by default and mirrors topology across X, which is wrong
        # for a scanned or generated asset that is not actually symmetric.
        use_mesh_symmetry=False,
        preserve_attributes=False,
    )

after = len(obj.data.polygons)
print("[remesh] out: %d faces" % after)

if dst.lower().endswith((".glb", ".gltf")):
    bpy.ops.export_scene.gltf(filepath=dst, export_format="GLB",
                              use_selection=False)
else:
    bpy.ops.wm.obj_export(filepath=dst, export_selected_objects=False)
print("[remesh] wrote", dst)
'''


def run(mesh: str, *, mode: str = "quadriflow", target_faces: int = 20_000,
        preserve_sharp: bool = False, preserve_boundary: bool = False,
        smooth_normals: bool = True, voxel_size: float = 0.01,
        adaptivity: float = 0.0, out: str = "", blender: str = "",
        timeout: int = 1800, log: LogFn | None = None) -> str:
    """Remesh one file and return the path written. Raises StageError."""
    say = logger(log)
    if mode not in ("quadriflow", "voxel"):
        raise StageError(f"unknown remesh mode: {mode}")
    src = Path(mesh)
    if not src.is_file():
        raise StageError(f"no such mesh: {mesh}")
    exe = resolve_blender(blender)
    if not exe:
        raise StageError("Blender not found — set BLENDER_EXE or pick it in the "
                         "GLB → FBX node")
    dst = out or str(src.with_name(f"{src.stem}_{mode}.glb"))
    Path(dst).parent.mkdir(parents=True, exist_ok=True)

    script = tempfile.NamedTemporaryFile(suffix=".py", delete=False,
                                         mode="w", encoding="utf-8",
                                         prefix="remesh_")
    script.write(_SCRIPT)
    script.close()
    cmd = [exe, "-b", "--factory-startup", "--python-exit-code", "1",
           "--python", script.name, "--",
           str(src), dst, mode, str(int(target_faces)),
           "1" if preserve_sharp else "0",
           "1" if preserve_boundary else "0",
           "1" if smooth_normals else "0",
           repr(float(voxel_size)), repr(float(adaptivity))]
    # ASCII arrow on purpose: this stage is reachable from the CLI runner, whose
    # stdout may be cp1252, and a status line must not be able to raise.
    say(f"  blender {mode} remesh -> {Path(dst).name}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise StageError(f"Blender remesh timed out after {timeout}s")
    finally:
        try:
            Path(script.name).unlink(missing_ok=True)
        except OSError:
            pass

    for line in (proc.stdout or "").splitlines():
        if line.startswith("[remesh]"):
            say("  " + line)
    if proc.returncode != 0 or not Path(dst).is_file():
        tail = "\n".join((proc.stdout or "").splitlines()[-15:])
        err = (proc.stderr or "").strip().splitlines()
        raise StageError(
            f"Blender remesh failed (exit {proc.returncode})\n"
            + "\n".join(err[-5:] or [tail]))
    return dst
