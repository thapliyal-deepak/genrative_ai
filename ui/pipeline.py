"""Read the canvas as a pipeline, then run it once per batch item.

Batch mode used to run exactly one node — the ComfyUI node — and stop, so a
graph that continued into Retopo → GLB→FBX → USD Packager produced a mesh and
nothing else. This module closes that gap in two halves:

  plan(scene)      on the GUI thread: find the generator, walk downstream along
                   the wires, and snapshot each node's settings into a Step.
  run_item(steps)  on a worker thread: run those steps in order for one item.

Snapshot-then-run is what makes the graph safe to batch. Nodes hold a single
value each (Port.value is one string), so N items driving the same widgets would
overwrite each other; a Step holds plain data copied out of the node, and
execution touches no widget at all. It also means the canvas can keep being an
editor — whatever the user wires up is what a batch runs, including a workflow
they have modified.

Every stage is driven the same way: either an extracted function from
services.stages, or a node-free QThread worker called synchronously with .run()
(they all take plain constructor arguments — see HythonWorker, which has always
done exactly this).
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from services.stages import asset_library, fetch, glb_to_fbx, usd_packager
from services.stages.base import StageError

from ui.node import Node
from ui.nodes.asset_library_push_node import AssetLibraryPushNode
from ui.nodes.comfyui_node import ComfyUINode, ComfyUIWorker
from ui.nodes.generate_node import GenerateNode, _split_attrs
from ui.nodes.glb_to_fbx_node import Glb2FbxNode
from ui.nodes.houdini_retopo_node import HoudiniRetopNode, HoudiniRetopWorker
from ui.nodes.retopo_node import (RetopoNode, AutoRemesherWorker,
                                  BlenderRemeshWorker, HythonWorker,
                                  InstantMeshesWorker, PyMeshLabWorker,
                                  QuadriFlowWorker)
from ui.nodes.usd_packager_node import UsdPackagerNode

# Kinds a batch can execute. A node type absent from here is walked *through*
# (its wires still lead somewhere) but contributes no work — the Viewer is the
# obvious case: it previews, it does not produce.
COMFYUI, FAL = "comfyui", "fal"
HOUDINI_RETOPO, RETOPO = "houdini_retopo", "retopo"
GLB_TO_FBX, USD_PACKAGE = "glb_to_fbx", "usd_package"
LIBRARY_PUSH = "library_push"

GENERATORS = (COMFYUI, FAL)

# Stages needing a Mihira (Cognito) session. The runner resolves it once before
# the job starts, because nothing below the GUI thread can show a login dialog.
NEEDS_SESSION = (LIBRARY_PUSH,)

# Node types a batch understands but cannot run yet, with the reason. Empty now
# that Asset Library Push is wired; kept because a node sitting in a chain and
# quietly doing nothing is indistinguishable from a broken one, and this is where
# that gets reported.
UNSUPPORTED: dict = {}


@dataclass
class Step:
    kind: str
    label: str                      # shown on the item card while running
    params: dict = field(default_factory=dict)


@dataclass
class Result:
    """What one item produced. outputs keeps every artefact, in order."""
    final: str = ""
    outputs: list[str] = field(default_factory=list)


class Ctx:
    """Per-item execution context handed to each stage runner."""

    def __init__(self, name: str, out_dir: str, log, on_progress, on_extra,
                 views: Optional[dict] = None):
        self.name = name
        # The same name with spaces and punctuation removed, for anything that
        # becomes an identifier or a folder: an asset called "Maya Arora" made
        # USD reject </Maya Arora> and fail the item. Used for the per-item
        # directories so they agree with the packaged asset's spelling; the
        # display name is still what logs and library titles show.
        self.safe_name = usd_packager.usd_safe_name(name)
        # One folder per item, and every stage's output ends up inside it.
        # Stages otherwise scatter: ComfyUI writes to its own configured output
        # dir, retopo workers to a temp dir of their own, the packager to a
        # subfolder — leaving an operator to hunt for the pieces of one asset
        # across three places. The stages are not changed; whatever they return
        # is collected in (see _collect).
        self.out_dir = str(Path(out_dir) / self.safe_name)
        Path(self.out_dir).mkdir(parents=True, exist_ok=True)
        self.log = log
        self.on_progress = on_progress
        self.on_extra = lambda p: on_extra(_collect(p, self))
        # {"front": path, "back": path, …} when the item carries separate pose
        # files instead of one image. Empty for a single-image item.
        self.views = views or {}


# ── planning: canvas → steps ──────────────────────────────────────────────────

def _kind_of(node: Node) -> str:
    if isinstance(node, ComfyUINode):
        return COMFYUI
    if isinstance(node, GenerateNode):
        return FAL
    if isinstance(node, HoudiniRetopNode):
        return HOUDINI_RETOPO
    if isinstance(node, RetopoNode):
        return RETOPO
    if isinstance(node, Glb2FbxNode):
        return GLB_TO_FBX
    if isinstance(node, UsdPackagerNode):
        return USD_PACKAGE
    if isinstance(node, AssetLibraryPushNode):
        return LIBRARY_PUSH
    return ""


def _downstream(node: Node) -> list[Node]:
    """Nodes wired to this node's outputs, in port order."""
    out: list[Node] = []
    for port in node.output_ports:
        for conn in port.connections:
            if conn.src is port and conn.dst is not None:
                nxt = conn.dst.node
                if nxt not in out:
                    out.append(nxt)
    return out


def _snap_comfy(w) -> dict:
    return {
        "url": w.comfy_url(), "workflow": w.workflow_path(),
        "front": w.front_node_id(), "back": w.back_node_id(),
        "left": w.left_node_id(), "right": w.right_node_id(),
        "name_node": w.name_node_id(), "out": w.output_dir(),
        "split_views": w.split_views(),
    }


def _snap_fal(node: GenerateNode) -> dict:
    # model id and params arrive over wires from the Model Selector, so they are
    # read off the ports rather than the widget. _split_attrs lifts the app-only
    # settings back out; everything left is submitted as the fal request body.
    attrs, client = _split_attrs(node.port_attrs.value)
    return {
        "model_id": node.port_model_id.value or "",
        "api_key": node._widget.key_input.text().strip(),
        "extra_args": attrs,
        "save_format": str(client.get("save_format", "glb")).lower(),
    }


def _snap_houdini(w) -> dict:
    return {
        "hython": w._hython_path,
        "target": w.poly_spin.value(),
        "mode": "quadremesh" if w.mode_combo.currentIndex() == 0 else "remesh",
        "hip": w._hip_workflow,
        "sop": w.sop_edit.text().strip(),
    }


def _snap_retopo(w) -> dict:
    """Mirror RetopoWidget._run's branch on the algorithm combo."""
    idx = w.algo_combo.currentIndex()
    if idx in (0, 1):
        p = w._pymesh_panel
        return {"backend": "pymeshlab",
                "mode": "isotropic" if p.mode.currentIndex() == 0 else "quadric",
                "target": p.target.value(), "iters": p.iters.value()}
    if idx == 2:
        return {"backend": "quadriflow", "binary": w._qf_panel.binary(),
                "target": w._qf_panel.target.value()}
    if idx == 3:
        return {"backend": "instantmeshes", "binary": w._im_panel.binary(),
                "target": w._im_panel.target.value()}
    if idx == 4:
        return {"backend": "autoremesher", "binary": w._ar_panel.binary(),
                "target": w._ar_panel.target.value()}
    if idx in (6, 7):
        p = w._blender_panel
        return {"backend": "blender", "binary": p.blender(),
                "mode": "quadriflow" if idx == 6 else "voxel",
                "target": p.target.value(),
                "sharp": p.preserve_sharp.currentIndex() == 1,
                "voxel": p.voxel.value()}
    p = w._hython_panel
    return {"backend": "hython", "binary": p.hython(), "target": p.target.value(),
            "mode": "quadremesh" if p.sop.currentIndex() == 0 else "remesh"}


def _snap_fbx(w) -> dict:
    return {"blender": w._blender_path}


def _snap_usd(w) -> dict:
    return {"tool": w._tool_path, "variant": w.variant_edit.text().strip() or "base",
            "version": w.version_edit.text().strip() or "v001",
            "flat": w.flat_check.isChecked(), "out": w._out_dir}


def _snap_library(w) -> dict:
    # title stays whatever the node says; the stage defaults an empty one to the
    # package name — i.e. the item name — so a batch does not publish fifty
    # assets under a single title.
    return {"title": w.title_input.text().strip(),
            "description": w.desc_input.text().strip(),
            "tags": w.tags_input.text().strip(),
            "visibility": w.vis_combo.currentData(),
            "product_type": w.type_combo.currentData(),
            "base_url": w.url_input.text().strip()}


_SNAP = {
    COMFYUI: _snap_comfy, HOUDINI_RETOPO: _snap_houdini, RETOPO: _snap_retopo,
    GLB_TO_FBX: _snap_fbx, USD_PACKAGE: _snap_usd, LIBRARY_PUSH: _snap_library,
}

_LABELS = {
    COMFYUI: "ComfyUI", FAL: "fal.ai", HOUDINI_RETOPO: "Houdini retopo",
    RETOPO: "Retopo", GLB_TO_FBX: "GLB→FBX", USD_PACKAGE: "USD package",
    LIBRARY_PUSH: "Asset Library push",
}


def generator(scene) -> Optional[Node]:
    """The node a batch feeds its images to, or None.

    Whichever generator the selected workflow put on the canvas — the workflows
    never place both. Sorted by position so the choice is stable if one ever does.
    """
    found = [it for it in scene.items()
             if isinstance(it, Node) and _kind_of(it) in GENERATORS]
    found.sort(key=lambda n: (n.pos().y(), n.pos().x()))
    return found[0] if found else None


def plan(scene) -> list[Step]:
    """Steps for the graph currently on the canvas, generator first."""
    start = generator(scene)
    if start is None:
        return []

    steps: list[Step] = []
    seen: set[int] = set()
    queue = [start]
    while queue:
        node = queue.pop(0)
        if id(node) in seen:
            continue
        seen.add(id(node))
        kind = _kind_of(node)
        if kind:
            snap = _SNAP.get(kind)
            params = snap(node._widget) if snap else _snap_fal(node)
            steps.append(Step(kind=kind, label=_LABELS[kind], params=params))
        # Walk on regardless: an unrecognised node in the middle should not
        # sever the chain behind it.
        queue.extend(_downstream(node))
    return steps


def describe(steps: list[Step]) -> str:
    return "  →  ".join(s.label for s in steps) if steps else "no pipeline"


def needs_session(steps: list[Step]) -> bool:
    """True if any planned stage requires a signed-in Mihira session."""
    return any(s.kind in NEEDS_SESSION for s in steps)


def unsupported(scene) -> list[tuple[str, str]]:
    """(label, reason) for nodes on the canvas that a batch cannot run yet."""
    out: list[tuple[str, str]] = []
    for item in scene.items():
        for cls, info in UNSUPPORTED.items():
            if isinstance(item, cls) and info not in out:
                out.append(info)
    return out


def orphans(scene) -> list[str]:
    """Labels of stage nodes on the canvas that the pipeline will not reach.

    Deleting a node in the middle of a chain leaves everything behind the gap
    wired to each other but disconnected from the generator, so it never runs.
    That is the right behaviour — those stages would never receive input — but it
    is invisible, and "my USD Packager did not run" is the result. Naming the
    skipped stages up front is the difference between a shortened pipeline and a
    silently broken one.

    Reachability is recomputed here rather than read off the plan's labels: two
    nodes of the same kind (a wired Retopo and a spare one) share a label, and
    only identity can tell them apart.
    """
    start = generator(scene)
    reached: set[int] = set()
    if start is not None:
        queue = [start]
        while queue:
            node = queue.pop(0)
            if id(node) in reached:
                continue
            reached.add(id(node))
            queue.extend(_downstream(node))

    # Sorted by position, not by scene order: scene.items() is stacking order,
    # which would make the message reshuffle for no visible reason.
    nodes = sorted((it for it in scene.items() if isinstance(it, Node)),
                   key=lambda n: (n.pos().y(), n.pos().x()))
    out = []
    for node in nodes:
        if id(node) in reached:
            continue
        kind = _kind_of(node)
        if not kind or kind in GENERATORS:
            continue
        label = _LABELS[kind]
        if label not in out:
            out.append(label)
    return out


# ── execution: one item through the steps ─────────────────────────────────────

def _drive(worker, ctx: Ctx, want_progress: bool = False) -> str:
    """Run a node-free QThread worker synchronously and return its result.

    The worker's signals are connected to plain callables, so with .run() called
    directly they fire in this thread — no event loop involved. Every worker in
    this app reports through log/done/fail, which is what makes one helper enough.
    """
    box: dict[str, str] = {}
    worker.log.connect(ctx.log)
    if want_progress:
        worker.progress.connect(ctx.on_progress)
    worker.done.connect(lambda p, *_: box.setdefault("out", p))
    fail = getattr(worker, "fail", None) or getattr(worker, "failed")
    fail.connect(lambda e: box.setdefault("err", e))
    for extra in ("done_white", "done_refined", "done_basecolor", "done_mr"):
        sig = getattr(worker, extra, None)
        if sig is not None:
            sig.connect(ctx.on_extra)
    worker.run()
    if "err" in box:
        raise StageError(box["err"])
    if not box.get("out"):
        raise StageError("stage produced no output")
    return box["out"]


def _collect(path: str, ctx: Ctx) -> str:
    """Move a stage's output into the item's folder, and return the new path.

    Copy, not move: a stage may still hold the file open, and ComfyUI's own
    output directory is somewhere a user may reasonably go looking. Anything
    that is not a local file — a URL from a hosted generator, a PBR map link —
    passes through untouched.
    """
    if not path or "://" in path:
        return path
    src = Path(path)
    if not src.is_file():
        return path
    dest_dir = Path(ctx.out_dir)
    try:
        if src.parent.resolve() == dest_dir.resolve():
            return path                      # already where it belongs
    except OSError:
        return path
    dest = dest_dir / src.name
    if dest.exists() and dest.stat().st_size == src.stat().st_size:
        return str(dest)                     # collected by an earlier stage
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        return str(dest)
    except OSError as e:
        ctx.log(f"  (kept at {src.parent}: {e})")
        return path


def _local(path: str, ctx: Ctx, ext: str = "glb") -> str:
    """Stages downstream of a generator read files; fal hands back URLs."""
    if fetch.local_path(path):
        return path
    return fetch.run(path, dest_dir=ctx.out_dir, ext=ext, log=ctx.log)


def _run_comfyui(inp: str, p: dict, ctx: Ctx) -> str:
    """One ComfyUI job for this item.

    Views reach the workflow one of two ways, exactly as in a manual run: as four
    separate pose files (ctx.views, from a batch item that was grouped by
    filename), or as the one input image — split into four strips when the node
    says it is a turnaround sheet, used whole as the front view when it says a
    single pose.
    """
    v = ctx.views
    return _drive(ComfyUIWorker(
        comfy_url=p["url"], workflow_path=p["workflow"], image_url=inp,
        asset_name=ctx.name, front_node=p["front"], back_node=p["back"],
        left_node=p["left"], right_node=p["right"],
        # ctx.out_dir wins over the node's own output folder: a batch
        # collects everything under one destination, and a stage writing
        # somewhere else is exactly what that setting exists to stop.
        name_node_id=p["name_node"], output_dir=ctx.out_dir,
        front_path=v.get("front", ""), back_path=v.get("back", ""),
        left_path=v.get("left", ""), right_path=v.get("right", ""),
        split_views=p.get("split_views", True),
    ), ctx, want_progress=True)


def _run_fal(inp: str, p: dict, ctx: Ctx) -> str:
    from services.stages import fal_generate
    gen = fal_generate.run(inp, model_id=p["model_id"], api_key=p["api_key"],
                           extra_args=p["extra_args"], log=ctx.log)
    # Fetch the maps, don't just link them. They were reported as URLs, which
    # left a fal item's textures on someone else's CDN while its mesh sat in the
    # output folder — and a hosted URL expires, so "the outputs" would quietly
    # become half of them. Named after the map, since the URL's basename is
    # usually a hash.
    for kind, url in gen.maps.items():
        try:
            local = fetch.run(url, dest_dir=ctx.out_dir,
                              ext=Path(url.split("?")[0]).suffix.lstrip(".") or "png",
                              log=ctx.log)
            target = Path(ctx.out_dir) / f"{ctx.safe_name}_{kind}{Path(local).suffix}"
            if Path(local) != target:
                shutil.move(local, target)
                local = str(target)
            ctx.on_extra(local)
        except Exception as e:                       # noqa: BLE001
            # A map that will not download must not lose the mesh: report the
            # link so the operator can still reach it.
            ctx.log(f"  {kind} map not fetched ({e}) — leaving the link")
            ctx.on_extra(url)
    # The chosen save format, when the model exported it itself, alongside the
    # mesh rather than instead of it: the stages downstream of here read glTF,
    # so what this returns has to stay the GLB.
    want = str(p.get("save_format", "glb")).lower()
    alt = gen.alt_urls.get(want)
    if alt and want != (gen.fmt or "glb"):
        try:
            local = fetch.run(alt, dest=str(
                Path(ctx.out_dir) / f"{ctx.safe_name}.{want}"), log=ctx.log)
            ctx.on_extra(local)
        except Exception as e:                       # noqa: BLE001
            ctx.log(f"  {want} export not fetched ({e}) — leaving the link")
            ctx.on_extra(alt)
    return fetch.run(gen.model_url, dest_dir=ctx.out_dir,
                     ext=gen.fmt or "glb", log=ctx.log)


def _run_houdini(inp: str, p: dict, ctx: Ctx) -> str:
    return _drive(HoudiniRetopWorker(
        hython=p["hython"], mesh_in=_local(inp, ctx), target_polys=p["target"],
        mode=p["mode"], hip_workflow=p["hip"], output_sop=p["sop"]), ctx)


def _run_retopo(inp: str, p: dict, ctx: Ctx) -> str:
    mesh = _local(inp, ctx)
    backend = p["backend"]
    if backend == "pymeshlab":
        worker = PyMeshLabWorker(mesh, p["mode"], p["target"], p["iters"])
    elif backend == "quadriflow":
        worker = QuadriFlowWorker(mesh, p["binary"], p["target"])
    elif backend == "instantmeshes":
        worker = InstantMeshesWorker(mesh, p["binary"], p["target"])
    elif backend == "autoremesher":
        worker = AutoRemesherWorker(mesh, p["binary"], p["target"])
    elif backend == "blender":
        # Going through the worker rather than calling the stage keeps one
        # implementation of "fetch, remesh, hand back a GLB" for both paths.
        worker = BlenderRemeshWorker(mesh, p.get("mode", "quadriflow"),
                                     p["binary"], p["target"],
                                     bool(p.get("sharp")),
                                     float(p.get("voxel", 0.02)))
    else:
        worker = HythonWorker(mesh, p["binary"], p["target"], p["mode"])
    return _drive(worker, ctx)


def _run_glb_to_fbx(inp: str, p: dict, ctx: Ctx) -> str:
    return glb_to_fbx.run(_local(inp, ctx), blender=p["blender"],
                          out_dir=str(Path(ctx.out_dir) / f"{ctx.safe_name}_fbx"),
                          log=ctx.log)


def _run_usd_package(inp: str, p: dict, ctx: Ctx) -> str:
    # Same rule as ComfyUI above — the packager's own folder setting is for
    # manual runs on the canvas, not for a batch with a destination. The
    # per-asset level is usd_packager.package_dir's job now: this was the only
    # caller that got it right, and the reason why is worth stating once rather
    # than in a comment here.
    out = usd_packager.package_dir(ctx.out_dir, ctx.safe_name)
    pkg = usd_packager.run(_local(inp, ctx, ext="fbx"), output_dir=out,
                           # The item's name, not the node's Name field: every
                           # item in a batch needs its own asset name or each
                           # package overwrites the last.
                           name=ctx.name, variant=p["variant"],
                           version=p["version"], flat=p["flat"], tool=p["tool"],
                           log=ctx.log)
    return pkg.master


def _run_library_push(inp: str, p: dict, ctx: Ctx) -> str:
    """Publish the package, then pass the master layer on unchanged.

    The new asset id goes to the log; the pipeline's value stays a path so the
    item's result is still something on disk that can be opened and inspected.
    """
    # The library title keeps the human spelling ("Maya Arora"); only the USD
    # identifier and the folders are sanitised. Without this the title would fall
    # back to the package name and read "Maya_Arora" in the library.
    asset_id = asset_library.run(
        inp, title=p["title"] or ctx.name, description=p["description"],
        tags=p["tags"],
        visibility=p["visibility"], product_type=p["product_type"],
        base_url=p["base_url"], log=ctx.log)
    ctx.log(f"asset id: {asset_id}")
    return inp


_RUNNERS: dict[str, Callable[[str, dict, Ctx], str]] = {
    COMFYUI: _run_comfyui, FAL: _run_fal, HOUDINI_RETOPO: _run_houdini,
    RETOPO: _run_retopo, GLB_TO_FBX: _run_glb_to_fbx,
    USD_PACKAGE: _run_usd_package, LIBRARY_PUSH: _run_library_push,
}


def run_item(steps: list[Step], image: str, *, name: str, out_dir: str,
             log, on_stage, on_progress, on_extra,
             views: Optional[dict] = None) -> Result:
    """Run every step for one item, threading each output into the next.

    on_stage(label) is called as each step begins so a card can say where it is.
    Raises StageError with the failing step named; earlier outputs stay in the
    returned Result only on success, since a failure is reported by exception.
    """
    ctx = Ctx(name, out_dir, log, on_progress, on_extra, views)
    result = Result()
    current = image
    for step in steps:
        on_stage(step.label)
        runner = _RUNNERS[step.kind]
        try:
            current = runner(current, step.params, ctx)
        except StageError as e:
            raise StageError(f"{step.label}: {e}")
        current = _collect(current, ctx)
        result.outputs.append(current)
    result.final = current
    return result
