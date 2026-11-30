"""FastAPI wrapper for shivampkumar/trellis-mac — drop into trellis-mac repo root.

Start with:
    pip install fastapi "uvicorn[standard]" python-multipart
    uvicorn trellis_server:app --host 0.0.0.0 --port 8791

Every /generate call reloads trellis-mac's full pipeline from scratch — there
is no warm-process mode in generate.py, and the README's own measurement is
~103s just to load weights before generation even starts, ~5 minutes total.
That is not a bug in this wrapper; it is the cost of the upstream CLI it
shells out to.
"""
import asyncio
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

app = FastAPI(title="Trellis-Mac Server")
BASE = Path(__file__).parent
PYTHON = BASE / ".venv" / "bin" / "python"


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/generate")
async def generate(
    file: UploadFile = File(...),
    seed: int = 42,
    pipeline_type: str = "512",
    texture_size: int = 1024,
    no_texture: bool = False,
):
    uid  = uuid.uuid4().hex[:8]
    work = Path(tempfile.gettempdir()) / f"trellis_mac_{uid}"
    work.mkdir()

    src = work / (file.filename or "input.png")
    src.write_bytes(await file.read())

    out_prefix = work / "mesh"
    py = str(PYTHON) if PYTHON.exists() else sys.executable

    args = [
        py, "generate.py", str(src),
        "--seed", str(seed),
        "--output", str(out_prefix),
        "--pipeline-type", pipeline_type,
        "--texture-size", str(texture_size),
    ]
    if no_texture:
        args.append("--no-texture")

    # subprocess.run() here would block this coroutine's own thread for the
    # whole run (3-30+ min — trellis-mac's README documents ~36 min under
    # thermal throttling on Apple Silicon). uvicorn runs one event loop on
    # one thread by default, so a blocking call doesn't just make *this*
    # request wait — it freezes the entire process, including /health and
    # any other request, for as long as generate.py takes. A client-side
    # TimeoutError on a *later* request, with nothing ever logged for it, is
    # what that looks like from the outside: the server was alive but never
    # got to accept-and-log the new connection until the earlier call
    # returned. create_subprocess_exec keeps the loop free the whole time.
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=BASE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    stdout, _ = await proc.communicate()
    output = stdout.decode("utf-8", "replace")

    glb = out_prefix.with_suffix(".glb")

    # Exit code alone isn't the whole story: trellis-mac's own
    # empty-mesh watchdog (exit 2) and any uncaught exception (exit 1)
    # both mean failure, but so would a 0 exit with no file to show for
    # it — treat either as failure and surface the captured log either way.
    if proc.returncode != 0 or not glb.exists():
        shutil.rmtree(work, ignore_errors=True)
        raise HTTPException(status_code=500, detail=output[-3000:])

    # FileResponse streams the file lazily, *after* this handler returns —
    # cleanup has to wait for that via `background`, not run inline here.
    # A `finally: shutil.rmtree(work)` around the return (the shape
    # unirig_server.py's /rig uses) deletes the file before Starlette gets to
    # open it, turning every successful generation into a 500.
    return FileResponse(
        str(glb),
        media_type="model/gltf-binary",
        filename="mesh.glb",
        background=BackgroundTask(shutil.rmtree, work, ignore_errors=True),
    )
