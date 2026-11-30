"""Retopologise a mesh headlessly: route the algorithm, then run it.

The GUI's Retopo node offers six algorithms and a router that picks one; this is
the same router driving the backends that need no GUI. Two of the six are
deliberately unreachable from here:

  * The PyMeshLab entries. pymeshlab is not bundled in the frozen build and
    importing it relaunches the app, and a Blender addon's Python has no
    pymeshlab either. services/retopo_router already refuses to recommend them
    when frozen; here they are refused outright, with the reason.
  * Instant Meshes / AutoRemesher / Houdini need per-machine binaries, which
    resolve_from_env picks up when they are configured and otherwise leaves the
    router to route around.

Blender is the usual answer because it is the one backend already required for
GLB → FBX, so a machine that can convert can also retopologise — and when the
caller *is* Blender, it is installed by definition.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from services import mesh_features, retopo_router
from services.stages import blender_remesh, fetch
from services.stages.base import LogFn, StageError, logger


@dataclass
class Retopo:
    """What was run, on what evidence."""
    path: str = ""
    algo: str = ""
    target_faces: int = 0
    reason: str = ""
    passed_over: list = field(default_factory=list)     # [(algo, why)]

    def summary(self) -> str:
        bits = [self.algo]
        if self.target_faces:
            bits.append(f"target {self.target_faces:,} faces")
        if self.reason:
            bits.append(self.reason)
        return " · ".join(b for b in bits if b)


def plan(mesh: str, *, blender: str = "", target_faces: int = 0,
         log: Optional[LogFn] = None):
    """(features, choice) for one mesh, without running anything.

    Separate from run() so a caller can show the reasoning before committing to a
    remesh that takes minutes — which is the point of a router that explains
    itself rather than one that just acts.
    """
    say = logger(log)
    local, is_temp = fetch.ensure_local(mesh, ext="glb", log=say)
    try:
        try:
            feats = mesh_features.read(local)
        except mesh_features.FeatureError as e:
            raise StageError(f"Could not measure the mesh: {e}")
        avail = retopo_router.resolve_from_env(blender=blender)
        return feats, retopo_router.choose(feats, avail, target=target_faces)
    finally:
        if is_temp:
            Path(local).unlink(missing_ok=True)


def run(mesh: str, *, algo: str = "", target_faces: int = 0,
        blender: str = "", out: str = "",
        log: Optional[LogFn] = None) -> Retopo:
    """Retopologise `mesh`, routing when no algorithm is named.

    algo "" or "auto" routes; anything else is taken as an instruction and run
    even where the router would have chosen differently — a caller who names an
    algorithm has a reason, and overriding it would be surprising.
    """
    say = logger(log)
    local, is_temp = fetch.ensure_local(mesh, ext="glb", log=say)
    try:
        avail = retopo_router.resolve_from_env(blender=blender)
        blender = (blender
                   or avail.get(retopo_router.BLENDER_QUADRIFLOW, "")
                   or avail.get(retopo_router.BLENDER_VOXEL, ""))

        picked, reason, passed = algo, "named by the caller", []
        if not algo or algo.lower() == "auto":
            try:
                feats = mesh_features.read(local)
            except mesh_features.FeatureError as e:
                raise StageError(f"Could not measure the mesh: {e}")
            choice = retopo_router.choose(feats, avail, target=target_faces)
            if not choice.ok:
                raise StageError(f"No usable remesher — {choice.reason}")
            picked, reason = choice.algo, choice.reason
            passed = list(choice.passed_over)
            target_faces = target_faces or choice.target_faces
            for line in choice.lines():
                say(f"  {line}")

        mode = _blender_mode(picked)
        if mode is None:
            raise StageError(
                f"'{picked}' cannot run headlessly. Available here: "
                f"'{retopo_router.BLENDER_QUADRIFLOW}', "
                f"'{retopo_router.BLENDER_VOXEL}', or auto.\n"
                "The PyMeshLab modes need pymeshlab, which is not bundled; the "
                "others need a binary this runner will not guess at.")
        if not blender:
            raise StageError(
                "Blender was not found. Install it, or pass --blender with the "
                "path to blender.exe.")

        say(f"Retopo: {picked}"
            + (f" → {target_faces:,} faces" if target_faces else ""))
        kwargs = {"mode": mode, "blender": blender, "log": say}
        if target_faces:
            kwargs["target_faces"] = target_faces
        if out:
            kwargs["out"] = out
        written = blender_remesh.run(local, **kwargs)
        return Retopo(path=written, algo=picked, target_faces=target_faces,
                      reason=reason, passed_over=passed)
    finally:
        # The remesher has read the file by now, and a fetched copy is ours to
        # remove — the same contract retopo_node follows.
        if is_temp:
            Path(local).unlink(missing_ok=True)


def _blender_mode(algo: str) -> str | None:
    """The blender_remesh mode for a router algorithm name, or None."""
    a = (algo or "").lower()
    if "voxel" in a:
        return "voxel"
    if "quadriflow" in a:
        # "Blender — QuadriFlow" and a bare "quadriflow" both land here. The
        # standalone binary is a different backend in the GUI, but a headless
        # caller asking for quadriflow with only Blender present means this one.
        return "quadriflow"
    return None
