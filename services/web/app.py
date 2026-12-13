"""The local job service, and the page that reads it.

One process on the artist's workstation: it owns the job store, runs the
stages, and serves the tray. Started the way ComfyUI is — `serve-web` binds a
port and opens a browser at it — because that is the interaction people already
have with the other half of this pipeline.

Route prefix is /v1/ to match Atlas (atlas/service/app/main.py), so the two
services read as one system to anything that talks to both.

Bound to 127.0.0.1 and unauthenticated on purpose. There is one artist, one
box, and one GPU; Cognito arrives the day this is exposed to anything else and
not a release before. Building the auth first would be building it blind.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import re
import shutil
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import Optional

from fastapi import (FastAPI, File, HTTPException, Query, Request,
                     UploadFile)
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import identity
from pydantic import BaseModel

from app_version import APP_NAME, VERSION
from services.fal_models import fal_models
from services.jobs import HANDLERS, REQUIRES, JobRunner, JobStore, TERMINAL
from services.user_paths import local_root, results_dir

def _static_dir() -> Path:
    """Where the page lives, frozen or not.

    A frozen build has no services/web/static next to app.py — PyInstaller
    compiles the modules and puts declared data files under _MEIPASS instead.
    Getting this wrong does not raise: STATIC.is_dir() is simply False, the /ui
    routes are never registered, and the exe serves a working API with no page
    at all. Same rule config.py uses for workflows/.
    """
    if getattr(sys, "frozen", False):
        root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        return root / "services" / "web" / "static"
    return Path(__file__).parent / "static"


STATIC = _static_dir()

_IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp"}
# Generous for a still: the largest turnaround sheet anyone has fed this is a
# few MB, and the limit exists to stop a mis-drop of a 4 GB cache, not to ration.
_MAX_UPLOAD = 40 * 1 << 20


def _safe_stem(stem: str) -> str:
    """A filename the OS will take, from one a browser handed over.

    Never trusted as a path: only the stem survives, punctuation and separators
    included, so nothing a page sends can escape the staging directory.
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return (cleaned or "image")[:60]


class Submit(BaseModel):
    kind: str
    params: dict = {}
    provenance: dict = {}


# Which panel is which view, for a sheet of n panels, left to right. The
# desktop Turnaround Split node carries the same table; a sheet read one way
# there and another way here would be its own bug report.
_SUGGESTED_VIEWS = {
    1: ["front"],
    2: ["front", "back"],
    3: ["front", "left", "back"],
    4: ["front", "right", "back", "left"],
    5: ["front", "", "right", "", "back"],
}


def _suggest_views(n: int) -> list:
    return _SUGGESTED_VIEWS.get(n, ["front", "right", "back", "left"][:n])


def _owner_slug(owner: str) -> str:
    """A folder name for an owner string.

    Hashed rather than sanitised: an owner is `cognito:<sub>` or `anon:<hex>`,
    and a colon is not a legal path character on Windows. It also keeps a
    directory listing from naming who has been using the machine.
    """
    return hashlib.sha1(owner.encode("utf-8")).hexdigest()[:12] if owner else "shared"


def uploads_root(owner: str) -> Path:
    """Where this caller's staged images live, across every day."""
    return local_root() / "uploads" / _owner_slug(owner)


def _safe_name(text: str) -> str:
    """A filename a browser will accept, from something a person typed."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (text or "").strip()).strip("-.")
    return cleaned[:60] or "run"


class _FreshStatic(StaticFiles):
    """StaticFiles, but the browser always asks whether its copy is current.

    Starlette sends an ETag and Last-Modified and no Cache-Control, which leaves
    the browser free to apply *heuristic* freshness — a fraction of the file's
    age — and serve viewer.js from cache without asking. For a file that had not
    changed in days that is hours of a stale page, which reads as "the fix did
    not work" rather than "you are looking at yesterday's script".

    no-cache is not no-store: the ETag still does its job, so an unchanged file
    costs a 304 and no body. This is a localhost app; the round trip is free.
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(store: Optional[JobStore] = None,
               runner: Optional[JobRunner] = None) -> FastAPI:
    """Build the app around a store and a runner.

    Both are injectable so a test can hand in a temporary database instead of
    the artist's real one — the alternative is a test suite that writes into
    %LOCALAPPDATA% and a developer who cannot tell their jobs from the tests'.

    Whoever creates the runner owns it. Handed one, this does not start it and
    does not reap: a caller with a runner already turning has jobs in flight,
    and startup reaping would fail the very jobs it was handed.
    """
    owns_runner = runner is None
    store = store or JobStore()
    runner = runner or JobRunner(store)

    app = FastAPI(title=f"{APP_NAME} jobs", version=VERSION,
                  docs_url="/v1/docs", openapi_url="/v1/openapi.json")
    app.state.store = store
    app.state.runner = runner
    app.state.comfy_proc = None

    if owns_runner:
        # Anything left running when the service last stopped is not coming back
        # — except the ComfyUI prompts that are, which resume_orphans puts back.
        reaped = store.reap_running()
        if reaped:
            print(f"[jobs] {reaped} job(s) were running at shutdown — marked failed")
        runner.start()
        from services.jobs.recover import resume_orphans
        from services.jobs.runner import comfy_url
        try:
            back = resume_orphans(store, runner, comfy_url())
            if back:
                print(f"[jobs] {len(back)} of those are still in ComfyUI — reattached")
        except Exception as exc:                 # never block startup on this
            print(f"[jobs] could not check ComfyUI for orphaned prompts: {exc}")

    # ── who is asking ────────────────────────────────────────────────────────

    @app.middleware("http")
    async def attach_owner(request: Request, call_next):
        """Resolve the owner once per request, and issue a cookie if needed.

        In the middleware rather than a dependency so that *every* route is
        covered, including ones added later by someone who did not know to ask
        for it. A route that forgets the filter is the whole failure mode here.
        """
        try:
            owner, fresh = identity.resolve(request)
        except identity.BadToken as exc:
            return JSONResponse(
                {"detail": f"That sign-in is not valid here: {exc}"},
                status_code=401)
        request.state.owner = owner
        response = await call_next(request)
        if fresh:
            response.set_cookie(
                identity.COOKIE, fresh, max_age=identity.COOKIE_MAX_AGE,
                httponly=True, samesite="lax", path="/")
        return response

    def owner_of(request: Request) -> str:
        return getattr(request.state, "owner", "")

    # ── jobs ─────────────────────────────────────────────────────────────────

    @app.post("/v1/jobs")
    def submit(body: Submit, request: Request):
        if body.kind not in HANDLERS:
            raise HTTPException(400, f"Unknown kind '{body.kind}'. "
                                     f"Known: {', '.join(sorted(HANDLERS))}")
        job = store.create(body.kind, body.params, body.provenance,
                           owner=owner_of(request))
        runner.submit(job.id)
        return {"job": job.id, "state": job.state}

    @app.get("/v1/jobs")
    def list_jobs(request: Request, state: str = "", kind: str = "", q: str = "",
                  limit: int = Query(60, ge=1, le=500), offset: int = 0):
        mine = owner_of(request)
        jobs = store.list(state=state, kind=kind, q=q, owner=mine,
                          limit=limit, offset=offset)
        return {"jobs": [j.as_dict() for j in jobs], "counts": store.counts(mine)}

    @app.get("/v1/jobs/{job_id}")
    def get_job(job_id: str, request: Request):
        job = store.get(job_id, owner_of(request))
        if job is None:
            raise HTTPException(404, "No such job.")
        data = job.as_dict()
        data["logs"] = [line for _, line in store.logs(job_id)]
        return data

    @app.post("/v1/jobs/{job_id}/cancel")
    def cancel(job_id: str, request: Request):
        job = store.get(job_id, owner_of(request))
        if job is None:
            raise HTTPException(404, "No such job.")
        if job.state in TERMINAL:
            return {"job": job_id, "state": job.state, "cancelled": False}
        runner.cancel(job_id)
        return {"job": job_id, "state": "cancelling", "cancelled": True}

    @app.post("/v1/jobs/{job_id}/retry")
    def retry(job_id: str, request: Request):
        """Run it again with the same settings, as a new job.

        A new record rather than resetting the old one: the failure is worth
        keeping. What went wrong, and the log that says so, is the thing you
        read when the second attempt fails the same way.
        """
        job = store.get(job_id, owner_of(request))
        if job is None:
            raise HTTPException(404, "No such job.")
        if job.state not in TERMINAL:
            raise HTTPException(409, "That run is still going. Stop it first.")
        # attach names a prompt that is over. A retry has to submit a new one,
        # or it would reattach to the very run being retried.
        params = {k: v for k, v in (job.params or {}).items() if k != "attach"}
        prov = {k: v for k, v in (job.provenance or {}).items()
                if k not in ("prompt_id", "meshes")}
        prov["retry_of"] = job.id
        fresh = store.create(job.kind, params, prov, owner=job.owner)
        runner.submit(fresh.id)
        return {"job": fresh.id, "state": fresh.state, "retry_of": job.id}

    @app.post("/v1/jobs/{job_id}/keep")
    def keep(job_id: str, request: Request, body: dict | None = None):
        """Publish this generation to the Asset Library.

        A job of its own, not a synchronous call: packaging runs Blender and
        usd-packager and takes minutes, and a request that blocks that long is
        one the browser abandons. It shows up in the tray like any other run.
        """
        job = store.get(job_id, owner_of(request))
        if job is None:
            raise HTTPException(404, "No such job.")
        if job.state != "done":
            raise HTTPException(409, "Only a finished run can be published.")
        # nas_key, not asset_id: the bytes are on the share but nothing has
        # registered them yet, and claiming a library id we never got would be
        # a lie the moment someone tried to look it up.
        already = (job.provenance or {}).get("nas_key")
        if already:
            return {"job": None, "nas_key": already, "already": True}
        body = body or {}
        fresh = store.create("keep", {
            "source_job": job.id,
            "title": body.get("title") or job.params.get("name", ""),
            "tags": body.get("tags", ""),
            # Where this lands in Atlas. Chosen by the person uploading, from
            # the lists above — the service never guesses a project.
            "project_id": body.get("project_id", ""),
            "product_type_id": body.get("product_type_id", ""),
            "asset_id": body.get("asset_id", ""),
        }, {"source_job": job.id,
            "model": (job.provenance or {}).get("model", "")},
            owner=job.owner)
        runner.submit(fresh.id)
        return {"job": fresh.id, "state": fresh.state, "source": job.id}

    @app.delete("/v1/jobs/{job_id}")
    def discard(job_id: str, request: Request):
        """Forget a run and delete what it produced."""
        job = store.get(job_id, owner_of(request))
        if job is None:
            raise HTTPException(404, "No such job.")
        if job.state not in TERMINAL:
            raise HTTPException(
                409, "That run is still going. Stop it before discarding it.")
        return {"job": job_id, **store.discard(job_id)}

    @app.get("/v1/jobs/{job_id}/events")
    async def events(job_id: str, request: Request, after: int = 0):
        """Server-sent events: state changes and log lines until the job ends.

        SSE rather than a websocket — the traffic is one way, the browser
        reconnects on its own, and the logs are already line-oriented because
        every stage reports by calling log(line).
        """
        mine = owner_of(request)
        if store.get(job_id, mine) is None:
            raise HTTPException(404, "No such job.")

        async def stream():
            seen = after
            last_state = None
            while True:
                # Re-checked inside the loop, not just at the door: this is a
                # long-lived connection, and the ownership that admitted it is
                # the ownership that has to keep it open.
                job = store.get(job_id, mine)
                if job is None:
                    break
                for seq, line in store.logs(job_id, after=seen):
                    seen = seq
                    yield _sse("log", {"seq": seq, "line": line})
                snapshot = (job.state, job.stage, job.progress)
                if snapshot != last_state:
                    last_state = snapshot
                    yield _sse("state", job.as_dict())
                if job.state in TERMINAL:
                    yield _sse("end", {"state": job.state})
                    break
                await asyncio.sleep(0.4)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    @app.get("/v1/jobs/{job_id}/artifacts/{index}")
    def artifact(job_id: str, index: int, request: Request):
        """Serve one of a job's outputs by position.

        By index, not by path: a path parameter that reaches the filesystem is
        a directory traversal waiting to happen, and the job already knows
        exactly which files it produced.
        """
        job = store.get(job_id, owner_of(request))
        if job is None or index < 0 or index >= len(job.outputs):
            raise HTTPException(404, "No such artifact.")
        path = Path(job.outputs[index])
        if not path.is_file():
            raise HTTPException(410, "The file this job produced is no longer there.")
        media, _ = mimetypes.guess_type(path.name)
        return FileResponse(path, media_type=media or "application/octet-stream",
                            filename=path.name)

    @app.get("/v1/jobs/{job_id}/download")
    def download(job_id: str, request: Request):
        """Everything a run produced, as one zip.

        The per-artifact link hands over a single file, which is the right
        thing when you want the GLB. This is the other half: on a shared
        server the results live on the server's disk, so "get me my asset"
        means a download, and a textured mesh is a GLB *and* its textures —
        fetching them one at a time is not a workflow.
        """
        job = store.get(job_id, owner_of(request))
        if job is None:
            raise HTTPException(404, "No such job.")
        files = [Path(o) for o in (job.outputs or [])]
        files = [f for f in files if f.is_file()]
        if not files:
            raise HTTPException(410, "This run has no files left to download.")

        name = _safe_name(job.params.get("name") or job.kind) + "-" + job.id[:8]
        tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tmp.close()
        try:
            with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED) as z:
                seen: set[str] = set()
                for f in files:
                    # A run can produce two files with the same basename in
                    # different folders; without this the second silently
                    # replaces the first inside the archive.
                    entry, n = f.name, 1
                    while entry in seen:
                        entry = f"{f.stem}-{n}{f.suffix}"; n += 1
                    seen.add(entry)
                    z.write(f, entry)
                    # A USD package is a folder of layers and textures, and the
                    # master alone is unopenable. If an output has siblings in
                    # its own folder, they are part of it.
                    if f.suffix.lower() in (".usd", ".usda", ".usdc"):
                        for extra in sorted(f.parent.rglob("*")):
                            if extra.is_file() and extra != f:
                                rel = f"{f.stem}/{extra.relative_to(f.parent).as_posix()}"
                                if rel not in seen:
                                    seen.add(rel); z.write(extra, rel)
        except Exception:
            Path(tmp.name).unlink(missing_ok=True)
            raise

        return FileResponse(
            tmp.name, media_type="application/zip", filename=f"{name}.zip",
            # The response owns the temp file: it is deleted once the body has
            # been sent, not before, and not left behind if the client hangs up.
            background=BackgroundTask(lambda: Path(tmp.name).unlink(missing_ok=True)))

    # ── input images ─────────────────────────────────────────────────────────

    @app.post("/v1/uploads")
    async def upload(request: Request, file: UploadFile = File(...)):
        """Take an image from the browser and return the path it landed on.

        The page cannot tell this service where a picked file lives — browsers
        withhold the path, and rightly. So the bytes come across and are written
        somewhere both sides can name. That is not a workaround: it also means
        the input to a generation is kept beside the run that used it, which is
        what provenance needs and what a re-run needs.
        """
        suffix = Path(file.filename or "image").suffix.lower()
        if suffix not in _IMAGE_TYPES:
            raise HTTPException(
                400, f"{suffix or 'That'} is not an image this can use. "
                     f"Use {', '.join(sorted(_IMAGE_TYPES))}.")

        staging = uploads_root(owner_of(request)) / time.strftime("%Y-%m-%d")
        staging.mkdir(parents=True, exist_ok=True)
        stem = _safe_stem(Path(file.filename or "image").stem)
        target = staging / f"{stem}-{uuid.uuid4().hex[:8]}{suffix}"

        size = 0
        with target.open("wb") as out:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > _MAX_UPLOAD:
                    out.close()
                    target.unlink(missing_ok=True)
                    raise HTTPException(
                        413, f"That image is over {_MAX_UPLOAD // (1 << 20)} MB. "
                             f"Point the path box at it instead — this service "
                             f"reads the same disk.")
                out.write(chunk)

        return {"path": str(target), "name": file.filename, "bytes": size}

    @app.get("/v1/source")
    def source_image(path: str, request: Request):
        """Serve the input image of a job, so the viewer can show it alongside.

        Only a path some job actually ran with. The page hands over a string
        that reaches the filesystem, so the store — not the caller — decides
        what is readable: anything else is a request for an arbitrary file on
        this machine dressed up as a thumbnail.
        """
        wanted = str(Path(path))
        mine = owner_of(request)
        # Two ways an image is the caller's to look at: a run of theirs used it,
        # or they staged it here themselves. The second is what makes a split
        # panel previewable — it belongs to no job until a generation uses it.
        staged = uploads_root(mine).resolve()
        try:
            within = Path(wanted).resolve().is_relative_to(staged)
        except (OSError, ValueError):
            within = False
        known = within or any(
            str(Path(j.params.get("image", ""))) == wanted
            for j in store.list(owner=mine, limit=500) if j.params.get("image"))
        if not known:
            raise HTTPException(404, "Not an image any run here used.")
        target = Path(wanted)
        if target.suffix.lower() not in _IMAGE_TYPES or not target.is_file():
            raise HTTPException(404, "That image is no longer there.")
        media, _ = mimetypes.guess_type(target.name)
        return FileResponse(target, media_type=media or "image/png")

    @app.post("/v1/turnaround/split")
    def split_turnaround(body: dict, request: Request):
        """Cut a turnaround sheet into panels and hand back the pieces.

        Synchronous, unlike a generation: this is a crop, it takes well under a
        second, and making someone watch a job tray for it would be absurd.

        It does not decide which panel is which view — the stage is deliberate
        about that, returning panels left to right and saying nothing about
        their meaning. A suggestion comes back alongside, because the common
        sheet really is front, right, back, left and typing that in every time
        is not a decision either.
        """
        from services.stages import turnaround

        source = (body or {}).get("path", "").strip()
        if not source:
            raise HTTPException(400, "No image to split.")

        out = (uploads_root(owner_of(request)) / "splits"
               / uuid.uuid4().hex[:10])
        out.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        try:
            found = turnaround.analyse(source, out_dir=str(out),
                                       log=lines.append)
        except Exception as exc:
            shutil.rmtree(out, ignore_errors=True)
            raise HTTPException(400, str(exc))

        return {
            "panels": [str(p) for p in found.paths],
            "widths": found.widths,
            "detected": found.detected,
            "summary": found.summary(),
            # Left to right on a four-panel sheet. Same default the desktop
            # node uses, so the two do not disagree about the same sheet.
            "suggested": _suggest_views(len(found.paths)),
            "log": lines,
        }

    # ── Atlas, through the AWS API ───────────────────────────────────────────
    # Proxied rather than called from the page: the token lives on this machine
    # (the desktop app writes it to ~/.mihira/auth.json), and handing a Cognito
    # IdToken to a browser to replay would be a worse arrangement than keeping
    # it here. The page only ever sees ids and names.

    def _atlas(fn, *args, **kwargs):
        """Run an AWS API call, turning its failures into HTTP the page can read."""
        import api.auth as auth
        try:
            return fn(*args, **kwargs)
        except auth.AuthError as exc:
            raise HTTPException(401, str(exc))
        except Exception as exc:
            raise HTTPException(502, f"The Atlas API did not answer: {exc}")

    @app.get("/v1/atlas/status")
    def atlas_status():
        """Whether this machine can talk to Atlas at all, and as whom."""
        import api.auth as auth
        if not auth.is_logged_in():
            return {"signed_in": False, "email": "", "detail":
                    "Sign in from the AIGenesis node editor once — the token is "
                    "shared with this tray."}
        # is_logged_in only says a token file exists. It cannot tell an expired
        # refresh token from a live one, and reporting "signed in" on the
        # strength of a file meant the dialog greeted you by name and then
        # failed every list with a 401. Asking for the token is the only
        # honest check: it refreshes if it can, and raises when it cannot.
        try:
            auth.get_access_token()
        except auth.AuthError as exc:
            return {"signed_in": False, "email": auth.current_email(),
                    "detail": f"{exc} Sign in again from the node editor."}
        except Exception as exc:
            return {"signed_in": False, "email": "", "detail": str(exc)}
        return {"signed_in": True, "email": auth.current_email(), "detail": ""}

    @app.get("/v1/atlas/projects")
    def atlas_projects():
        import api.aws_api as aws
        rows = _atlas(aws.list_projects) or []
        return {"projects": [{"id": r.get("id", ""),
                              "name": r.get("name") or r.get("title") or r.get("id", "")}
                             for r in rows if r.get("id")]}

    @app.get("/v1/atlas/types")
    def atlas_types(project_id: str = ""):
        import api.aws_api as aws
        rows = _atlas(aws.list_asset_types, project_id or None) or []
        return {"types": [{"id": r.get("id", ""), "name": r.get("name", "")}
                          for r in rows if r.get("id")]}

    @app.get("/v1/atlas/assets")
    def atlas_assets(project_id: str, type_id: str):
        import api.aws_api as aws
        if not project_id or not type_id:
            raise HTTPException(400, "Both a project and a type are needed.")
        rows = _atlas(aws.list_assets, project_id, type_id) or []
        return {"assets": [{"id": r.get("id", ""),
                            "name": r.get("name") or r.get("title") or r.get("id", ""),
                            "thumbnail": r.get("thumbnail_path", "")}
                           for r in rows if r.get("id")]}

    @app.get("/v1/whoami")
    def whoami(request: Request):
        """Which gallery the caller is looking at, and how solid that is.

        Shown in the page because "where did my colleague's run go" is the
        first question a shared service produces, and because a cookie
        identity is worth admitting to: it separates people, it does not
        authenticate them.
        """
        owner = owner_of(request)
        kind, _, rest = owner.partition(":")
        if kind == "cognito":
            return {"kind": kind, "label": "Signed in",
                    "detail": "Your runs are tied to your Cognito account."}
        return {"kind": kind, "label": f"This browser · {rest[:6]}",
                "detail": "Your runs are tied to a cookie in this browser. "
                          "Clear it and this gallery starts empty; anyone with "
                          "the cookie sees the same one."}

    # ── the machine ──────────────────────────────────────────────────────────

    @app.get("/v1/capabilities")
    def capabilities():
        """What this workstation can actually run.

        A form that greys out what is missing beats one that accepts the job
        and fails at the first stage — which is how the DINOv3 download failed
        for an hour before anyone saw it.
        """
        from config import FAL_KEY
        have = {
            "": True,
            "fal-key": bool(FAL_KEY),
            "comfyui": _comfy_state(app)["running"],
        }
        return {
            "kinds": [
                {"kind": kind, "requires": REQUIRES.get(kind, ""),
                 "available": have.get(REQUIRES.get(kind, ""), False)}
                for kind in HANDLERS
            ],
            "models": [{"label": label, "id": mid} for label, mid in fal_models()],
            "workflows": _workflows(),
            # Framing and quality belong to the Mac graph's nodes; elsewhere
            # local generation runs a graph that has neither.
            "mac_options": sys.platform == "darwin",
            "results_dir": str(results_dir()),
        }

    # ── ComfyUI, the engine behind local generation ──────────────────────────

    @app.get("/v1/comfyui")
    def comfyui_status():
        """Whether local generation can run at all, and why not.

        Four answers, because they need four different buttons: running,
        starting, installed but stopped, or never downloaded. Collapsing them
        into "unavailable" is what left a machine failing an hour into a
        workflow — and collapsing *starting* into *stopped* is worse, because
        the button comes back and a second engine gets spawned onto a port the
        first one is about to take.
        """
        return _comfy_state(app)

    @app.post("/v1/comfyui/start")
    def comfyui_start():
        """Start the bundled engine. Returns as soon as it is on its way.

        Detached, exactly as `aigenesis-cli comfyui-serve` does — this service
        may be restarted while a generation is mid-flight, and taking ComfyUI
        down with it would lose the work.

        It does not wait for the port. On a machine with a full custom_nodes
        folder, importing them takes minutes, and a request that blocks that
        long is one the browser gives up on — leaving the page believing
        nothing happened while a perfectly good engine finishes loading.
        """
        from services import comfy_server, trellis_mac
        state = _comfy_state(app)
        if state["running"] or state["starting"]:
            return state
        tm = state["trellis_mac"]
        if tm["needed"] and tm["installed"] and not tm["running"] and not tm["starting"]:
            # The sidecar first: it is quick to bind, and a ComfyUI that comes
            # up without it fails every Mac job at TrellisMacImageTo3D.
            app.state.trellis_proc = trellis_mac.start_detached(
                Path(tm["dir"]), say=lambda line: print("[trellis-mac]", line))
        host, port = _comfy_endpoint()
        if comfy_server.port_bound(host, port):
            # ComfyUI was already up (started by hand or by the app): only the
            # sidecar was missing.
            for _ in range(20):
                if trellis_mac.running():
                    break
                time.sleep(0.5)
            return _comfy_state(app)
        if not state["installed"]:
            raise HTTPException(
                409, "ComfyUI is not installed on this machine. Launch "
                     "AIGenesis once to download the engine (~23 GB).")
        host, port = _comfy_endpoint()
        if host not in comfy_server._LOCAL_HOSTS:
            # An engine started here would listen on this machine, not on the
            # host COMFYUI_URL names, and every job would still miss it.
            raise HTTPException(
                409, f"COMFYUI_URL points to {host}; start ComfyUI on that "
                     f"machine.")
        install = comfy_server.find_install()
        app.state.comfy_proc = comfy_server.start_detached(
            install, port=port, say=lambda line: print("[comfyui]", line))
        # Long enough to catch an engine that dies on the way up, short enough
        # that the browser is still listening.
        for _ in range(10):
            if comfy_server.port_bound(host, port):
                break
            time.sleep(0.5)
        return _comfy_state(app)

    @app.get("/v1/health")
    def health():
        return {"status": "ok", "version": VERSION,
                "jobs": store.counts(), "db": str(store.path)}

    # ── the page ─────────────────────────────────────────────────────────────

    if STATIC.is_dir():
        # Registered before the mount so this exact path wins over it. The page
        # is the one file that must never be served from disk verbatim: it names
        # the version of viewer.js it was written against, and only the server
        # knows what that is right now.
        @app.get("/ui/", include_in_schema=False)
        def ui_index():
            page = (STATIC / "index.html").read_text(encoding="utf-8")
            module = STATIC / "viewer.js"
            stamp = "0"
            if module.is_file():
                stamp = hashlib.md5(module.read_bytes()).hexdigest()[:12]
            return HTMLResponse(page.replace("__VIEWER_V__", stamp),
                                headers={"Cache-Control": "no-cache"})

        app.mount("/ui", _FreshStatic(directory=str(STATIC), html=True), name="ui")

    @app.get("/", include_in_schema=False)
    def index():
        return RedirectResponse("/ui/")

    return app


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


def _comfy_endpoint() -> tuple[str, int]:
    """(host, port) of the ComfyUI that jobs will be sent to.

    One source for the address: COMFYUI_URL, via the same comfy_url() the job
    runner submits to. Probing or starting the engine on the default port while
    jobs go to COMFYUI_URL reported "running" for a server nobody could reach,
    and started one where no job would ever look.
    """
    from urllib.parse import urlsplit
    from services import comfy_server
    from services.jobs.runner import comfy_url
    parts = urlsplit(comfy_url())
    return (parts.hostname or "127.0.0.1",
            parts.port or comfy_server.DEFAULT_PORT)


def _comfy_state(app=None) -> dict:
    """running / starting / installed / where — what the tray asks about.

    `starting` is only knowable for an engine this service spawned: we hold its
    Popen and ask whether it is still alive. One somebody started by hand simply
    appears when its port binds, which is the same thing the app has always
    done and is honest — we cannot claim to know about a process we never saw.
    """
    from services import comfy_server
    from services.jobs.runner import comfy_url
    try:
        install = comfy_server.find_install()
    except Exception:
        install = None
    host, port = _comfy_endpoint()
    running = comfy_server.port_bound(host, port)
    proc = getattr(getattr(app, "state", None), "comfy_proc", None)
    starting = bool(proc is not None and proc.poll() is None and not running)
    trellis = _trellis_state(app, install)
    if trellis["needed"] and trellis["installed"]:
        # On a Mac, ComfyUI alone cannot generate: its Trellis node posts to the
        # trellis-mac sidecar. "Running" means the pair is up, so a form never
        # offers a generation that would fail at that node.
        starting = (starting or trellis["starting"]) and not (running and trellis["running"])
        running = running and trellis["running"]
    return {
        "running": running,
        "starting": starting,
        "installed": install is not None,
        "root": str(install.root) if install else "",
        "url": comfy_url(),
        "trellis_mac": trellis,
    }


def _trellis_state(app, install) -> dict:
    """The trellis-mac sidecar the Mac graph needs, beside the ComfyUI install."""
    from services import trellis_mac
    if not trellis_mac.needed():
        return {"needed": False, "installed": False, "running": False, "starting": False, "dir": ""}
    folder = trellis_mac.find_dir(install.root if install else None)
    up = trellis_mac.running()
    proc = getattr(getattr(app, "state", None), "trellis_proc", None)
    return {"needed": True, "installed": folder is not None, "running": up,
            "starting": bool(proc is not None and proc.poll() is None and not up),
            "dir": str(folder) if folder else ""}


def _workflows() -> list:
    """The graphs that ship with the app, by name.

    Named rather than uploaded: these are the ones the stages are wired for,
    and accepting arbitrary JSON that drives a local GPU is a wider door than
    a tray on localhost needs to open.
    """
    from config import WORKFLOWS_DIR
    try:
        return sorted(p.stem for p in Path(WORKFLOWS_DIR).glob("*.json"))
    except OSError:
        return []
