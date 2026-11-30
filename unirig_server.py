"""FastAPI wrapper for VAST-AI/UniRig — drop into UniRig repo root.

Start with:
    pip install fastapi "uvicorn[standard]" python-multipart
    uvicorn unirig_server:app --host 0.0.0.0 --port 8765
"""
import os
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

app = FastAPI(title="UniRig Server")
BASE = Path(__file__).parent


def _run(args: list[str]):
    r = subprocess.run(
        args, cwd=BASE,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(r.stdout[-3000:])


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/rig")
async def rig(
    file: UploadFile = File(...),
    seed: int = 12345,
    faces: int = 50000,
):
    uid  = uuid.uuid4().hex[:8]
    work = Path(tempfile.gettempdir()) / f"unirig_{uid}"
    work.mkdir()
    try:
        src  = work / file.filename
        src.write_bytes(await file.read())

        skel = work / "skeleton.fbx"
        skin = work / "skin.fbx"
        out  = work / "rigged.glb"
        py   = "python"

        ts1 = datetime.now().strftime("%Y%m%dT%H%M%S")

        # ── step 1: extract mesh → NPZ ────────────────────────────────────────
        _run([py, "-m", "src.data.extract",
              "--config=configs/data/quick_inference.yaml",
              "--require_suffix=obj,fbx,FBX,dae,glb,gltf,vrm",
              "--force_override=false",
              "--num_runs=1", "--id=0",
              f"--time={ts1}",
              f"--faces_target_count={faces}",
              f"--input={src}"])

        # ── step 2: skeleton inference ────────────────────────────────────────
        _run([py, "run.py",
              "--task=configs/task/quick_inference_skeleton_articulationxl_ar_256.yaml",
              f"--seed={seed}",
              f"--input={src}",
              f"--output={skel}"])

        ts2 = datetime.now().strftime("%Y%m%dT%H%M%S")

        # ── step 3: extract skeleton FBX → NPZ ───────────────────────────────
        _run([py, "-m", "src.data.extract",
              "--config=configs/data/quick_inference.yaml",
              "--require_suffix=obj,fbx,FBX,dae,glb,gltf,vrm",
              "--force_override=false",
              "--num_runs=1", "--id=0",
              f"--time={ts2}",
              f"--faces_target_count={faces}",
              f"--input={skel}"])

        # ── step 4: skin inference ────────────────────────────────────────────
        _run([py, "run.py",
              "--task=configs/task/quick_inference_unirig_skin.yaml",
              f"--seed={seed}",
              f"--input={src}",   # mesh, not skeleton — predict_skeleton.npz lives in mesh dir
              f"--output={skin}"])

        # ── step 5: merge → rigged GLB ────────────────────────────────────────
        _run([py, "-m", "src.inference.merge",
              "--require_suffix=obj,fbx,FBX,dae,glb,gltf,vrm",
              "--num_runs=1", "--id=0",
              f"--source={skin}",
              f"--target={src}",
              f"--output={out}"])

        if not out.exists() or out.stat().st_size < 100:
            raise RuntimeError("Output GLB missing or empty after merge.")

        return FileResponse(
            str(out),
            media_type="model/gltf-binary",
            filename="rigged.glb",
        )

    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        shutil.rmtree(work, ignore_errors=True)
