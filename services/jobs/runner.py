"""Runs one job by calling the stage function directly.

In-process, not by shelling out to aigenesis-cli. The stages are plain
functions that already take a `log` callback (services/stages/base.py), so
calling them here means progress arrives as it happens instead of being parsed
back out of a subprocess's stdout — and a cancelled job needs no process tree
to hunt down.

One worker at a time by default. The GPU is the constraint: two Trellis runs
side by side finish later than the same two in sequence, and the queue is what
makes that visible rather than mysterious.
"""
from __future__ import annotations

import json
import queue
import shutil
import threading
import time
import traceback
from pathlib import Path
from typing import Callable, Optional

from services.stages import StageError
from .store import CANCELLED, DONE, FAILED, RUNNING, JobStore, job_out_dir


class Cancelled(Exception):
    """Raised inside a stage's log callback to unwind a cancelled job.

    The stages have no cancel argument and should not grow one — every one of
    them calls log() regularly, so raising from there stops the work at the
    next line it prints without any stage knowing this exists.
    """


# ── the kinds a job may be ────────────────────────────────────────────────────
# Each handler takes (params, ctx) and returns the list of files it produced.
#
# Generation only. glb-to-fbx and usd-package are pipeline steps, not things a
# person submits and waits on — nobody opens a tray to convert a file. They come
# back when Keep needs them, as the internal steps of packaging a generation for
# Atlas, rather than as buttons of their own.

def _fetch(params: dict, ctx: "Ctx") -> list[str]:
    from services.stages import fetch
    out = fetch.run(params["url"], dest_dir=str(ctx.out_dir), log=ctx.log)
    return [out]


def _fal_generate(params: dict, ctx: "Ctx") -> list[str]:
    from services.stages import fal_generate, fetch
    gen = fal_generate.run(params["image"], model_id=params["model_id"],
                           extra_args=params.get("extra") or None, log=ctx.log)
    # The stage returns a hosted URL; a job's outputs must be files on disk or
    # the tray has nothing to show and Keep has nothing to package.
    local = fetch.run(gen.model_url, dest_dir=str(ctx.out_dir),
                      ext=gen.fmt or "glb", log=ctx.log)
    return [local]


def _ensure_trellis_mac(ctx: "Ctx", wait_s: float = 60) -> None:
    """The Mac graph's one node posts to the trellis-mac sidecar. If ComfyUI was
    started without it (by hand, or by an older job service), start it now
    rather than fail at TrellisMacImageTo3D with a connection error."""
    from services import comfy_server, trellis_mac
    if trellis_mac.running():
        return
    try:
        install = comfy_server.find_install()
    except Exception:
        install = None
    folder = trellis_mac.find_dir(install.root if install else None)
    if folder is None:
        raise StageError("The Mac Trellis graph needs the trellis-mac server (port 8791), and no "
                         "trellis-mac install was found next to ComfyUI. Set TRELLIS_MAC_DIR.")
    trellis_mac.start_detached(folder, say=ctx.log)
    deadline = time.monotonic() + wait_s
    while not trellis_mac.running():
        if time.monotonic() > deadline:
            raise StageError(f"trellis-mac did not start within {wait_s:.0f}s: see {folder / 'trellis_server.log'}")
        time.sleep(1)
    ctx.log("trellis-mac is up")


# What TrellisMacImageTo3D runs at. 1024_cascade is about twice as slow as 512
# and is what it takes to get eyes on a full-body figure.
_MAC_QUALITY = {"standard": ("512", 1024), "high": ("1024_cascade", 2048)}


def mac_graph(graph: dict, framing: str = "", quality: str = "") -> dict:
    """The Mac graph with the tray's two choices applied, as a new dict.

    framing  "head" keeps HeadScaleNormalize, which zooms until the head is a
             third of the frame: right for a MetaHuman head, and it crops a
             standing figure at the waist. "body" wires straight past it.
    quality  "standard" or "high", see _MAC_QUALITY.

    Either left blank means the graph as shipped, so callers that predate these
    (world-studio, a retried run) get exactly what they always got.
    """
    import copy

    if framing not in ("", "head", "body"):
        raise StageError(f"Unknown framing '{framing}': use head or body.")
    if quality and quality not in _MAC_QUALITY:
        raise StageError(f"Unknown quality '{quality}': use "
                         f"{' or '.join(_MAC_QUALITY)}.")
    graph = copy.deepcopy(graph)

    if framing == "body":
        for node in [n for n in graph["nodes"] if n["type"] == "HeadScaleNormalize"]:
            into = next(i["link"] for i in node["inputs"] if i["name"] == "image")
            source = next(l for l in graph["links"] if l[0] == into)
            passed = [l for l in graph["links"] if l[1] == node["id"]]
            for link in passed:                     # same wire, earlier source
                link[1:3] = source[1:3]
            graph["links"].remove(source)
            graph["nodes"].remove(node)
            feeder = next(n for n in graph["nodes"] if n["id"] == source[1])
            out = feeder["outputs"][source[2]]
            out["links"] = [l for l in out["links"] if l != into] + [l[0] for l in passed]

    if quality:
        for node in graph["nodes"]:
            if node["type"] == "TrellisMacImageTo3D":
                # seed, control_after_generate, pipeline_type, texture_size, url
                node["widgets_values"][2:4] = _MAC_QUALITY[quality]
    return graph


def _comfyui(params: dict, ctx: "Ctx") -> list[str]:
    """Local generation through the bundled ComfyUI (Trellis2).

    The workflow is named, not uploaded: the graphs that ship with the app are
    the ones its nodes are wired for, and letting the tray post arbitrary JSON
    to a local GPU is a bigger surface than this needs.
    """
    import sys

    from config import WORKFLOWS_DIR
    from services.stages import comfyui_run

    # image23d_fixed.json's Trellis2LoadModel/.../Trellis2ExportMesh chain is
    # CUDA-only (flash_attn, nvdiffrast) — setup.py's Darwin branch never
    # installs those nodes, so submitting that graph fails ComfyUI's own
    # prompt validation (its node types aren't registered on this server).
    # image23d_mac.json's single TrellisMacImageTo3D bridge node is what a
    # Mac install actually has.
    default_workflow = "image23d_mac" if sys.platform == "darwin" else "image23d_fixed"
    name = params.get("workflow") or default_workflow
    graph = WORKFLOWS_DIR / f"{Path(name).stem}.json"
    if not graph.is_file():
        raise StageError(f"No bundled workflow called '{name}'.")

    workflow: "str | dict" = str(graph)
    if Path(name).stem.startswith("image23d_mac"):
        workflow = mac_graph(json.loads(graph.read_text(encoding="utf-8")),
                             params.get("framing", ""), params.get("quality", ""))

    ctx.stage("ComfyUI")
    if name == "image23d_mac" or Path(name).stem.startswith("image23d_mac"):
        _ensure_trellis_mac(ctx)

    def remember(prompt_id: str) -> None:
        # Stored the moment ComfyUI accepts it, not when the run finishes: the
        # whole point is to have it if this process does not survive the run.
        job = ctx.store.get(ctx.job_id)
        ctx.store.update(ctx.job_id,
                         provenance={**(job.provenance or {}), "prompt_id": prompt_id})

    res = comfyui_run.run(
        workflow, image=params.get("image", ""),
        views=tuple(params.get("views") or ()),
        url=params.get("url", "") or comfy_url(),
        out_dir=str(ctx.out_dir), name=params.get("name", ""),
        timeout=float(params.get("timeout", 3600)), log=ctx.log,
        attach=params.get("attach", ""), on_prompt=remember)
    # meshes is {kind: path} — iterating it yields the *kinds*, which is how
    # the string "textured" once ended up in a job's outputs as if it were a
    # file. Values, and best first: best is what the canvas hands downstream
    # and what the tray shows as the result.
    ctx.store.update(ctx.job_id, provenance={
        **(ctx.store.get(ctx.job_id).provenance or {}),
        "meshes": {kind: Path(path).name for kind, path in res.meshes.items()},
        "prompt_id": res.prompt_id,
    })
    ordered = [res.best] + [p for p in res.meshes.values() if p != res.best]
    return [p for p in ordered if p]


def _keep(params: dict, ctx: "Ctx") -> list[str]:
    """Package a generation and put it on the share — as far as W2 goes today.

    This is where glb-to-fbx and usd-package come back. They were never things
    a person should submit and wait on; they are the steps between "I like this
    one" and an asset the library will accept, and they belong inside that.

    It stops at the share on purpose. Registering the asset is an API call that
    does not exist yet, so the bytes go where that API will expect to find them
    and nothing pretends a record was created. The layout is asset_library's
    own — `assets/<uuid>/package.zip` under the storage root, the same key its
    local backend writes and its database stores as storage_pointer — so when
    the API arrives the ingest is a row, not a re-upload of several GB.
    """
    import uuid as _uuid
    import zipfile

    from services.stages import glb_to_fbx, usd_packager

    src = ctx.store.get(params.get("source_job", ""))
    if src is None:
        raise StageError("The run this was going to publish is gone.")
    mesh = next((o for o in src.outputs
                 if o.lower().endswith((".glb", ".gltf"))), "")
    if not mesh or not Path(mesh).is_file():
        raise StageError("That run has no mesh on disk to publish.")

    # Checked before any work: packaging is minutes, and finding out at the end
    # that the library was never reachable wastes all of them.
    _preflight()

    name = (params.get("name") or src.params.get("name")
            or Path(mesh).stem.split("_")[0] or "asset")

    ctx.stage("GLB → FBX")
    fbx = glb_to_fbx.run(mesh, out_dir=str(ctx.out_dir), log=ctx.log)

    ctx.stage("Packaging USD")
    pkg = usd_packager.run(fbx, output_dir=str(ctx.out_dir), name=name,
                           log=ctx.log)

    ctx.stage("Archiving")
    package_dir = Path(pkg.master).parent
    archive = ctx.out_dir / f"{name}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(package_dir.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(package_dir))
    ctx.log(f"Packaged {archive.name} "
            f"({archive.stat().st_size / 1048576:.1f} MB)")

    ctx.stage("Copying to the share")
    # The id is minted here, not by the library, precisely so the key is known
    # before anything is written — the same reason assets.py mints it before
    # its INSERT. A uuid cannot collide with an existing asset's folder.
    asset_id = str(_uuid.uuid4())
    key = f"assets/{asset_id}/package.zip"
    target = Path(nas_root()) / key
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(archive, target)

    ctx.store.update(src.id, provenance={
        **(src.provenance or {}), "nas_key": key, "nas_path": str(target)})
    ctx.store.update(ctx.job_id, provenance={
        **(ctx.store.get(ctx.job_id).provenance or {}),
        "nas_key": key, "nas_path": str(target), "source_job": src.id,
    })
    ctx.log(f"Copied to {target}")

    # ── register it, so Atlas can find it ────────────────────────────────────
    # The copy is already done and recorded above before this runs. That order
    # matters: if the row fails to write, the bytes are still on the share under
    # a key both jobs carry, so the work is not lost and the failure names what
    # is missing rather than what was destroyed.
    project = params.get("project_id", "")
    product_type = params.get("product_type_id", "")
    asset = params.get("asset_id", "")
    if not (project and product_type and asset):
        ctx.log("No Atlas destination given — the package is on the share and "
                "nothing was registered.")
        return [str(target), pkg.master, fbx]

    ctx.stage("Registering in Atlas")
    import api.auth as _auth
    import api.aws_api as _aws
    try:
        row = _aws.create_record(project_id=project, product_type_id=product_type,
                                 asset_id=asset, nas_key=key)
    except _auth.AuthError as exc:
        raise StageError(
            f"Atlas rejected the sign-in ({exc}). The package is on the share "
            f"at {key} — sign in from the node editor and upload again.")
    except _aws.ApiError as exc:
        raise StageError(
            f"{exc}. The package is on the share at {key}, so nothing was lost "
            f"— it just has no row pointing at it yet.")

    ctx.store.update(src.id, provenance={
        **(ctx.store.get(src.id).provenance or {}),
        "atlas_asset_id": asset, "atlas_project_id": project})
    ctx.store.update(ctx.job_id, provenance={
        **(ctx.store.get(ctx.job_id).provenance or {}),
        "atlas_asset_id": asset, "atlas_project_id": project,
        "atlas_product_type_id": product_type,
        "atlas_record": row if isinstance(row, dict) else {},
    })
    ctx.log(f"Registered against asset {asset} in project {project}.")
    return [str(target), pkg.master, fbx]


def nas_root() -> str:
    """Where packages are written. $ASSET_NAS_ROOT, or the library's own root.

    Named to match asset_library's storage_dir rather than inventing a second
    idea of where the share is: both write the same keys under the same root,
    and one of them mounting it through Docker does not change the path.
    """
    import os

    import config  # noqa: F401 — importing it is what loads .env into os.environ

    return (os.environ.get("ASSET_NAS_ROOT", "").strip()
            or os.environ.get("STORAGE_DIR", "").strip())


def _preflight() -> None:
    """Fail early, naming the thing that is missing rather than 'publish failed'."""
    from services.stages.glb_to_fbx import resolve_blender
    from services.stages.usd_packager import resolve_tool

    # The stages' own resolvers, not a second guess at where these live: a
    # preflight that disagrees with the step it is checking is worse than none.
    missing = []
    if not resolve_blender(""):
        missing.append("Blender (needed for GLB → FBX)")
    if not resolve_tool(""):
        missing.append("usd-packager (needed to build the USD package)")
    if missing:
        raise StageError("Cannot publish: " + "; ".join(missing) + ".")

    root = nas_root()
    if not root:
        raise StageError(
            "No share configured. Set ASSET_NAS_ROOT in .env to the folder "
            "packages should be written to — the same root the Asset Library "
            "reads, so it can pick them up when its API is ready.")
    target = Path(root)
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / ".aigenesis-write-probe"
        probe.touch()
        probe.unlink()
    except OSError as exc:
        raise StageError(
            f"Cannot write to the share at {root} ({exc}). Check it is mounted "
            f"and writable — nothing was packaged.")


def comfy_url() -> str:
    import os
    return os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188")


HANDLERS: dict[str, Callable[[dict, "Ctx"], list]] = {
    "fal-generate": _fal_generate,
    "comfyui": _comfyui,
    "fetch": _fetch,
    "keep": _keep,
}

# What each kind cannot run without. Reported by /v1/capabilities so a form can
# grey itself out, rather than accepting the job and failing at the first stage.
REQUIRES: dict[str, str] = {
    "fal-generate": "fal-key",
    "comfyui": "comfyui",
    "fetch": "",
    # Not gated in the form: keep is reached from a finished run, and its
    # preflight says which of Blender, usd-packager or the library is missing —
    # which is more use than a greyed-out button that says none of them.
    "keep": "",
}


class Ctx:
    """What a handler is given: somewhere to write, and a way to report."""

    def __init__(self, store: JobStore, job_id: str, out_dir: Path,
                 cancelled: threading.Event) -> None:
        self.store = store
        self.job_id = job_id
        self.out_dir = out_dir
        self._cancelled = cancelled

    def log(self, line: str) -> None:
        if self._cancelled.is_set():
            raise Cancelled()
        text = str(line).rstrip()
        if text:
            self.store.append_log(self.job_id, text)

    def stage(self, label: str) -> None:
        self.store.update(self.job_id, stage=label)


class JobRunner:
    """A queue and a worker thread. Start it once, hand it job ids."""

    def __init__(self, store: JobStore, workers: int = 1) -> None:
        self.store = store
        self._queue: queue.Queue = queue.Queue()
        self._cancels: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._started = False
        self._threads = [
            threading.Thread(target=self._loop, daemon=True,
                             name=f"job-worker-{i}")
            for i in range(max(1, workers))
        ]

    def start(self) -> None:
        """Idempotent: a second call is a no-op, not a RuntimeError.

        Threads can only be started once, and whether a runner is already
        running is exactly the kind of thing a caller handed one cannot know.
        """
        with self._lock:
            if self._started:
                return
            self._started = True
            for t in self._threads:
                t.start()

    def submit(self, job_id: str) -> None:
        with self._lock:
            self._cancels[job_id] = threading.Event()
        self._queue.put(job_id)

    def cancel(self, job_id: str) -> bool:
        """Ask a job to stop. True if it was ours to stop.

        Cooperative: a queued job is failed immediately, a running one unwinds
        at its next log line. Nothing is killed, so no stage is interrupted
        between writing a file and recording it.
        """
        with self._lock:
            event = self._cancels.get(job_id)
        if event is None:
            return False
        event.set()
        job = self.store.get(job_id)
        if job and job.state == "queued":
            self.store.update(job_id, state=CANCELLED, finished_at=time.time(),
                              message="Cancelled before it started.")
        return True

    # ── worker ───────────────────────────────────────────────────────────────

    def _loop(self) -> None:
        while True:
            job_id = self._queue.get()
            try:
                self._run_one(job_id)
            except Exception:                      # a worker must not die
                traceback.print_exc()
            finally:
                with self._lock:
                    self._cancels.pop(job_id, None)
                self._queue.task_done()

    def _run_one(self, job_id: str) -> None:
        job = self.store.get(job_id)
        if job is None or job.state in ("cancelled", "failed"):
            return                                  # cancelled while queued

        with self._lock:
            cancelled = self._cancels.get(job_id) or threading.Event()

        handler = HANDLERS.get(job.kind)
        if handler is None:
            self.store.update(job_id, state=FAILED, reason_code="unknown_kind",
                              message=f"No handler for '{job.kind}'.",
                              finished_at=time.time())
            return

        out_dir = job_out_dir(job_id)
        out_dir.mkdir(parents=True, exist_ok=True)
        started = time.time()
        self.store.update(job_id, state=RUNNING, started_at=started,
                          stage=job.kind)
        ctx = Ctx(self.store, job_id, out_dir, cancelled)

        try:
            outputs = handler(job.params, ctx)
        except Cancelled:
            self.store.update(job_id, state=CANCELLED, finished_at=time.time(),
                              message="Cancelled.")
            return
        except StageError as exc:
            # The failures a stage raises deliberately — a missing input, a
            # tool that is not installed. The message is written to be read.
            self.store.update(job_id, state=FAILED, reason_code="stage_error",
                              message=str(exc), finished_at=time.time())
            return
        except Exception as exc:
            ctx.store.append_log(job_id, traceback.format_exc())
            self.store.update(job_id, state=FAILED, reason_code="unhandled",
                              message=f"{type(exc).__name__}: {exc}",
                              finished_at=time.time())
            return

        finished = time.time()
        outputs = [str(p) for p in outputs if p]
        self.store.update(
            job_id, state=DONE, outputs=outputs, stage="",
            thumbnail=_thumbnail_for(outputs), finished_at=finished,
            timings={job.kind: round(finished - started, 2)})


_PREVIEWABLE = {".png", ".jpg", ".jpeg", ".webp"}


def _thumbnail_for(outputs: list) -> str:
    """The first output a browser can show without a 3D viewer."""
    for path in outputs:
        if Path(path).suffix.lower() in _PREVIEWABLE:
            return path
    return ""
