#!/usr/bin/env python3
"""Turn a raw Trellis head-portrait mesh into a clean, watertight head asset
sized for Epic's Mesh to MetaHuman tool (dev.epicgames.com/documentation/
en-us/metahuman/from-mesh): a head-only OBJ, roughly 500K-1M triangles,
watertight, single component.

Why this needs its own script rather than reusing generate.py's own
decimation path: generate.py's texture-bake decimation targets ~200K faces
(tuned for bake performance, not for Mesh-to-MetaHuman's higher target
range), and it keeps whatever the scene reconstructed — including a flat
background/floor plane picked up from the input photo's backdrop, which this
script has to specifically exclude (see _pick_body).

Run on the *raw, undecimated* .obj generate.py writes (the one with no
texture, straight from marching cubes) — not the UV-unwrapped/textured .glb,
which is already decimated well below Mesh-to-MetaHuman's target range.

    python tools/export_metahuman_head.py <input_raw.obj> <output.obj> [--target-faces 800000]

Hard-won ordering, from direct trial and error on a real generation:

1. pymeshfix.MeshFix.repair() — the convenience method bundling hole-filling
   with degeneracy/self-intersection removal — reliably destroys fine organic
   detail at Trellis's native resolution. Confirmed twice: it mangled a
   skull's crown into flat facets even on an already-decimated 750K-face
   mesh, and outright deleted a head (treating the neck as a separable
   "component" and discarding it) on a 1.2M-face raw mesh. Use
   MeshFix.fill_holes() alone — never .repair() — anywhere in this pipeline.
2. fill_holes() and fast_simplification.simplify() each reliably introduce a
   handful to a few hundred new disconnected micro-fragments alongside the
   real body. Picking "largest component by face count" after fill_holes
   correctly identifies the body (fragments are a few dozen faces at most).
3. Decimation re-fragments a mesh that was watertight before it ran. Every
   decimation pass needs its own fill_holes + largest-component pass after
   it, not just one at the end.
4. The raw scene can include a reconstructed background/floor plane with
   *more* triangles than the actual body (confirmed: 2.09M vs 1.20M on one
   generation) — selecting "largest component" before filtering it out picks
   the backdrop, not the subject. A real body has volume in every axis; a
   backdrop plane is a sliver in one. Filter components by minimum
   bounding-box extent before ranking by face count.
"""
from __future__ import annotations

import argparse
import sys

import fast_simplification
import numpy as np
import pymeshfix
import trimesh


def _pick_body(mesh: trimesh.Trimesh, min_extent: float = 0.01) -> trimesh.Trimesh:
    """The actual subject, not a reconstructed backdrop plane.

    A flat background/floor plane picked up from the input photo can have
    *more* faces than the subject (observed: 2.09M vs 1.20M) but is a sliver
    in its thinnest axis — a real organic body is not. min_extent is in the
    mesh's own unit-cube scale (Trellis's output AABB is roughly [-0.5, 0.5]
    per axis), so 0.01 rejects anything under ~1% of the scene's scale thick.
    """
    parts = mesh.split(only_watertight=False)
    candidates = [p for p in parts if (p.bounds[1] - p.bounds[0]).min() > min_extent]
    if not candidates:
        raise RuntimeError(
            "No component passed the flatness filter — every piece of this "
            "mesh is thinner than min_extent. Pass a smaller --min-extent.")
    return max(candidates, key=lambda p: len(p.faces))


def _fill_and_keep_largest(vertices: np.ndarray, faces: np.ndarray) -> trimesh.Trimesh:
    """Close holes, then keep only the largest resulting piece.

    fill_holes() alone — not repair() — per the module docstring. Debris
    removal happens here, via trimesh's own component split, not pymeshfix's
    repair(remove_smallest_components=True): that path runs through the same
    destructive repair() this function exists to avoid.
    """
    mfix = pymeshfix.MeshFix(vertices, faces)
    mfix.fill_holes()
    cleaned = trimesh.Trimesh(vertices=mfix.points, faces=mfix.faces, process=False)
    parts = cleaned.split(only_watertight=False)
    return max(parts, key=lambda p: len(p.faces))


def export_metahuman_head(src_obj: str, dst_obj: str, target_faces: int = 800_000,
                           min_extent: float = 0.01) -> trimesh.Trimesh:
    print(f"Loading {src_obj} …")
    raw = trimesh.load(src_obj, force="mesh", process=False)
    print(f"  {len(raw.vertices):,} vertices, {len(raw.faces):,} faces")

    body = _pick_body(raw, min_extent=min_extent)
    print(f"Selected body: {len(body.vertices):,} vertices, {len(body.faces):,} faces")

    # Decimate first, on the still-high-resolution mesh, before any
    # pymeshfix pass — confirmed safe (fast_simplification alone preserves
    # fine facial detail; pymeshfix at this resolution does not).
    if len(body.faces) > target_faces:
        ratio = 1.0 - (target_faces / len(body.faces))
        v, f = fast_simplification.simplify(
            body.vertices.astype(np.float64), body.faces, target_reduction=ratio)
    else:
        v, f = body.vertices, body.faces
    print(f"After decimation: {len(v):,} vertices, {len(f):,} faces")

    final = _fill_and_keep_largest(v, f)
    print(f"After cleanup: {len(final.vertices):,} vertices, {len(final.faces):,} faces")

    # Decimation re-fragments; one more pass gets back to a single
    # watertight piece at the exact target size.
    if len(final.faces) > target_faces:
        ratio = 1.0 - (target_faces / len(final.faces))
        v, f = fast_simplification.simplify(
            final.vertices.astype(np.float64), final.faces, target_reduction=ratio)
        final = _fill_and_keep_largest(v, f)
        print(f"After final trim + cleanup: {len(final.vertices):,} vertices, "
              f"{len(final.faces):,} faces")

    print(f"Watertight: {final.is_watertight}  "
          f"Components: {len(final.split(only_watertight=False))}")
    if not (500_000 <= len(final.faces) <= 1_000_000):
        print(f"  NOTE: {len(final.faces):,} faces is outside Epic's documented "
              f"500K-1M recommendation for Mesh to MetaHuman — still usable, "
              f"but consider a different --target-faces.")

    final.export(dst_obj)
    print(f"Saved {dst_obj}")
    return final


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("src", help="Raw, undecimated .obj from generate.py (not the textured .glb)")
    p.add_argument("dst", help="Output .obj path")
    p.add_argument("--target-faces", type=int, default=800_000,
                    help="Final triangle count (default 800000 — mid-range of "
                         "Epic's documented 500K-1M for Mesh to MetaHuman)")
    p.add_argument("--min-extent", type=float, default=0.01,
                    help="Components thinner than this (in scene-scale units) "
                         "are treated as backdrop/floor, not the subject")
    args = p.parse_args()
    export_metahuman_head(args.src, args.dst, args.target_faces, args.min_extent)
    return 0


if __name__ == "__main__":
    sys.exit(main())
