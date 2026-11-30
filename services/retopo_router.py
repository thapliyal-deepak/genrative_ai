"""Pick a retopo algorithm from the mesh, and say why.

The Retopo node offers six algorithms behind a dropdown, which is six ways to be
wrong for anyone who has not read each remesher's failure modes. The failure
modes are known and written down in this codebase already:

  * AutoRemesher and the geogram-based paths abort outright on non-manifold input
    (see retopo_node._to_obj, which welds or does not weld for exactly this
    reason).
  * A field-guided remesher — QuadriFlow, AutoRemesher — needs a closed surface
    to build a field on. Hand it an open shell and it carves holes or fails.
  * QuadriFlow smooths creases unless told to keep them, so a mechanical part
    comes back with rounded edges.
  * pymeshlab is not bundled in the frozen build and importing it relaunches the
    app, so those two entries must never be recommended there.
  * Field remeshing a million faces takes minutes; decimating first does not.

So the rules are a transcription of what the pipeline already knows, not an
attempt at judgement. Each returns a reason, and the alternatives it passed over
with the reason for passing — a router that cannot be argued with is one nobody
will trust with a 50-item batch.

Deliberately not machine learning. The commercial tool this imitates routes with
a KNN over 18 features, half of which (n-gon density, quad ratio) are constant
zero on our inputs: glTF is triangles-only by spec, so everything arriving from
Trellis or fal is fully triangulated. There is nothing for a classifier to learn
that these thresholds do not already say.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from services.mesh_features import Features

# Names exactly as ui/nodes/retopo_node.ALGOS has them, so a Choice can drive the
# node's combo by index without a translation table in between.
PYMESHLAB_ISO = "PyMeshLab — Isotropic"
PYMESHLAB_DEC = "PyMeshLab — Quadric Decimation"
QUADRIFLOW = "QuadriFlow"
INSTANT_MESHES = "Instant Meshes"
AUTOREMESHER = "AutoRemesher"
HOUDINI = "Houdini (hython)"
# Not in the node's list yet — see services/stages/blender_remesh.py. Kept here
# because the router's job is to name the best tool, and this one is the only
# backend that is present on every machine that can already export FBX.
BLENDER_QUADRIFLOW = "Blender — QuadriFlow"
BLENDER_VOXEL = "Blender — Voxel remesh"

ALL = (PYMESHLAB_ISO, PYMESHLAB_DEC, QUADRIFLOW, INSTANT_MESHES, AUTOREMESHER,
       HOUDINI, BLENDER_QUADRIFLOW, BLENDER_VOXEL)

# Above this, remesh time is the problem to solve first.
HEAVY_FACES = 1_500_000
# Target quad budget, as a fraction of the input's triangles, clamped.
_TARGET_FRACTION = 10
_TARGET_MIN, _TARGET_MAX = 4_000, 60_000


@dataclass(frozen=True)
class Choice:
    """One recommendation, with its argument and its runners-up."""
    algo: str = ""
    target_faces: int = 0
    params: dict = field(default_factory=dict)
    reason: str = ""
    passed_over: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.algo)

    def lines(self) -> list[str]:
        """The recommendation and its reasoning, for a log or a tooltip."""
        if not self.ok:
            return [f"No usable remesher — {self.reason}"]
        out = [f"{self.algo} · target {self.target_faces:,} faces — {self.reason}"]
        out += [f"not {name}: {why}" for name, why in self.passed_over]
        return out


def available(*, blender: str = "", autoremesher: str = "", quadriflow: str = "",
              instant_meshes: str = "", hython: str = "",
              frozen: bool | None = None) -> dict[str, str]:
    """Which algorithms this machine can actually run, and with what.

    Absence is not an error — most of these are optional binaries the user points
    at once. What matters is that the router never recommends something that
    cannot start, since the whole point is to stop a batch failing identically on
    every item.
    """
    if frozen is None:
        frozen = bool(getattr(sys, "frozen", False))
    out: dict[str, str] = {}
    if blender:
        out[BLENDER_QUADRIFLOW] = blender
        out[BLENDER_VOXEL] = blender
    if autoremesher:
        out[AUTOREMESHER] = autoremesher
    if quadriflow:
        out[QUADRIFLOW] = quadriflow
    if instant_meshes:
        out[INSTANT_MESHES] = instant_meshes
    if hython:
        out[HOUDINI] = hython
    # pymeshlab is an import, not a binary — and it must be probed *without*
    # importing it. It links its own Qt, so `import pymeshlab` inside the running
    # PySide6 process aborts that process outright: two Qt libraries, one address
    # space, no traceback. find_spec answers the same question and executes
    # nothing. (In a frozen build it is not bundled at all and importing it
    # relaunches the app — so it is never offered there at any price.)
    if not frozen:
        try:
            from importlib.util import find_spec
            if find_spec("pymeshlab") is not None:
                out[PYMESHLAB_ISO] = "pymeshlab"
                out[PYMESHLAB_DEC] = "pymeshlab"
        except Exception:
            pass
    return out


def suggest_target(f: Features) -> int:
    """A quad budget for this mesh: a tenth of its triangles, clamped.

    Trellis already simplifies to ~200k before export, so a tenth lands at 20k —
    a game-ready prop. Hard-surface meshes keep more, because the creases have to
    survive and the budget is what pays for them.
    """
    base = max(1, f.faces) // _TARGET_FRACTION
    if f.hard_surface:
        base = max(1, f.faces) // 6
    return int(min(_TARGET_MAX, max(_TARGET_MIN, base)))


def _first(avail: dict[str, str], *names: str) -> str:
    for n in names:
        if n in avail:
            return n
    return ""


def choose(f: Features, avail: dict[str, str], *,
           target: int = 0) -> Choice:
    """Route one mesh. Rules are ordered: the first that applies wins.

    Order is by severity of the problem, not by quality of the result. A
    non-manifold mesh has to be rebuilt before anyone can talk about quad flow.
    """
    target = target or suggest_target(f)
    passed: list[tuple[str, str]] = []

    if not avail:
        return Choice(reason="no remesher is installed or configured — pick a "
                             "binary in the node, or install Blender",
                      target_faces=target)

    # 1. Broken topology: rebuild from a volume, which does not care.
    if f.nonmanifold or f.degenerate_faces > f.faces * 0.01:
        why = ("non-manifold edges" if f.nonmanifold
               else f"{f.degenerate_faces:,} degenerate faces")
        pick = _first(avail, BLENDER_VOXEL, HOUDINI, PYMESHLAB_DEC)
        if pick:
            passed.append((AUTOREMESHER, "aborts on non-manifold input"))
            passed.append((QUADRIFLOW, "needs clean topology to build a field"))
            return Choice(pick, target, _params(pick, f, target),
                          f"{why} — rebuilding the surface is the only thing "
                          f"that survives that", passed)

    # 2. Open surface: a field remesher has no closed field to solve.
    if f.open:
        pct = f.open_edge_ratio * 100
        pick = _first(avail, BLENDER_VOXEL, PYMESHLAB_DEC, HOUDINI)
        if pick:
            passed.append((QUADRIFLOW, "carves holes on an open shell"))
            passed.append((AUTOREMESHER, "expects a closed surface"))
            return Choice(pick, target, _params(pick, f, target),
                          f"{pct:.0f}% of edges are boundary — an open shell, "
                          f"so the surface is rebuilt rather than fielded",
                          passed)

    # 3. Too heavy to field-remesh in a sane time: reduce first.
    if f.faces > HEAVY_FACES:
        pick = _first(avail, PYMESHLAB_DEC, BLENDER_VOXEL, HOUDINI)
        if pick:
            passed.append((QUADRIFLOW,
                           f"minutes per mesh at {f.faces:,} faces"))
            return Choice(pick, target, _params(pick, f, target),
                          f"{f.faces:,} faces — decimate first; field remeshing "
                          f"this is measured in minutes", passed)

    # 4. Mechanical: the creases are the asset.
    if f.hard_surface:
        pick = _first(avail, BLENDER_QUADRIFLOW, INSTANT_MESHES, HOUDINI,
                      QUADRIFLOW, AUTOREMESHER)
        if pick:
            if pick != BLENDER_QUADRIFLOW and BLENDER_QUADRIFLOW not in avail:
                passed.append((BLENDER_QUADRIFLOW,
                               "not installed — it is the one with a "
                               "preserve-sharp flag"))
            passed.append((PYMESHLAB_ISO, "isotropic remesh rounds creases off"))
            return Choice(pick, target, _params(pick, f, target),
                          f"{f.sharp_edge_ratio * 100:.0f}% of edges are sharp — "
                          f"mechanical, so creases are preserved rather than "
                          f"smoothed", passed)

    # 5. The good case: closed, organic, reasonable size.
    pick = _first(avail, HOUDINI, AUTOREMESHER, BLENDER_QUADRIFLOW, QUADRIFLOW,
                  INSTANT_MESHES, PYMESHLAB_ISO)
    if pick:
        passed.append((BLENDER_VOXEL,
                       "rebuilds from a volume and loses surface detail"))
        return Choice(pick, target, _params(pick, f, target),
                      "closed, organic and a workable size — the quality path",
                      passed)

    return Choice(reason="nothing installed can handle this mesh",
                  target_faces=target)


def _params(algo: str, f: Features, target: int) -> dict:
    """Per-algorithm settings the choice implies, not just the target count."""
    if algo == BLENDER_QUADRIFLOW:
        return {"target_faces": target,
                # The flags that make this the hard-surface pick at all.
                "preserve_sharp": f.hard_surface,
                "preserve_boundary": f.open,
                "smooth_normals": not f.hard_surface}
    if algo == BLENDER_VOXEL:
        # Voxel size from the mesh's own scale: a fixed value is meaningless
        # across a 4 cm bolt and a 4 m wall. The divisor targets roughly the same
        # detail level the quad budget implies.
        longest = max(f.extents) if any(f.extents) else 1.0
        return {"voxel_size": max(longest / 256.0, 1e-4),
                "adaptivity": 0.0}
    if algo in (PYMESHLAB_DEC, PYMESHLAB_ISO):
        return {"target_faces": target, "iterations": 3}
    return {"target_faces": target}


def resolve_from_env(*, blender: str = "", autoremesher: str = "",
                     quadriflow: str = "", instant_meshes: str = "",
                     hython: str = "") -> dict[str, str]:
    """available() with the app's own detection filled in for what it can find.

    Blender comes from the same resolver the FBX stage uses, so pointing the
    GLB → FBX node at a build makes it a retopo backend too.
    """
    if not blender:
        try:
            from services.stages.glb_to_fbx import resolve_blender
            blender = resolve_blender()
        except Exception:
            blender = ""
    if not autoremesher:
        autoremesher = os.environ.get("AUTOREMESHER_EXE", "")
        if autoremesher and not Path(autoremesher).exists():
            autoremesher = ""
    return available(blender=blender, autoremesher=autoremesher,
                     quadriflow=quadriflow, instant_meshes=instant_meshes,
                     hython=hython)
