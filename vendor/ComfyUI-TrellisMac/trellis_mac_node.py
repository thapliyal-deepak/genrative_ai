"""Bridge node to trellis-mac's sidecar server (../../trellis_server.py).

Not a port of the CUDA-only ComfyUI-Trellis2 node pack — trellis-mac
(https://github.com/shivampkumar/trellis-mac) is a standalone script with no
warm-process mode, so wrapping it in-process here would reload its ~15GB
pipeline inside ComfyUI's own event loop on every run. A separate long-lived
process, talked to over HTTP the same way this project already talks to
UniRig, keeps that cost isolated and lets ComfyUI's own venv stay CUDA/MPS-op
free.

Exposes a `glb_path` output under the same name Trellis2ExportMesh uses
(services/comfy_graph.py::mesh_outputs reads it by that name) so a Mac job's
result resolves through the same code path as a Windows/Trellis2 job's.
"""
from __future__ import annotations

import io
import os
import uuid
from pathlib import Path

import aiohttp
import folder_paths
import numpy as np
from PIL import Image

DEFAULT_SERVER_URL = os.environ.get("TRELLIS_MAC_URL", "http://127.0.0.1:8791")


async def _post_generate(url: str, png_bytes: bytes, seed: int,
                          pipeline_type: str, texture_size: int) -> bytes:
    # seed/pipeline_type/texture_size are bare scalar FastAPI params on the
    # server (trellis_server.py), same as unirig_server.py's seed/faces —
    # FastAPI reads those from the query string, not the multipart body, so
    # only `file` goes in the form (matches ui/nodes/unirig_node.py's
    # `{api_url}/rig?{params}` convention exactly).
    form = aiohttp.FormData()
    form.add_field("file", png_bytes, filename="input.png", content_type="image/png")

    params = {"seed": str(seed), "pipeline_type": pipeline_type,
              "texture_size": str(texture_size)}

    # Cold pipeline load (~103s per trellis-mac's own README) plus generation
    # is a ~5 minute round trip on reference hardware — but the same README
    # documents thermal throttling on Apple Silicon stretching a run to
    # ~36 minutes. 45 minutes leaves margin above that worst case rather than
    # timing out a run that is still genuinely working.
    timeout = aiohttp.ClientTimeout(total=2700)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(f"{url}/generate", params=params, data=form) as resp:
            body = await resp.read()
            if resp.status != 200:
                raise RuntimeError(
                    f"trellis-mac server error ({resp.status}): "
                    f"{body[:2000].decode('utf-8', 'replace')}")
            return body


class TrellisMacImageTo3D:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "seed": ("INT", {"default": 42, "min": 0, "max": 2 ** 31 - 1}),
                "pipeline_type": (["512", "1024", "1024_cascade"], {"default": "512"}),
                "texture_size": ([512, 1024, 2048], {"default": 1024}),
            },
            "optional": {
                "server_url": ("STRING", {"default": DEFAULT_SERVER_URL}),
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("glb_path",)
    FUNCTION = "generate"
    CATEGORY = "3D/TrellisMac"
    OUTPUT_NODE = True

    async def generate(self, image, seed, pipeline_type, texture_size, server_url=""):
        url = (server_url or DEFAULT_SERVER_URL).rstrip("/")

        # ComfyUI IMAGE tensors are [B, H, W, C] float32 in [0, 1]; trellis-mac
        # takes a single still image, so only the first of the batch is used.
        arr = (image[0].cpu().numpy() * 255.0).clip(0, 255).astype(np.uint8)
        buf = io.BytesIO()
        Image.fromarray(arr).save(buf, format="PNG")
        png_bytes = buf.getvalue()

        # `generate` runs inside execution.py's own event loop (that's why
        # ComfyUI can call an async FUNCTION at all) — asyncio.run() here
        # would raise "cannot be called from a running event loop"; await
        # directly instead.
        glb_bytes = await _post_generate(url, png_bytes, seed, pipeline_type, texture_size)

        out_dir = Path(folder_paths.get_output_directory()) / "trellis_mac"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{uuid.uuid4().hex[:12]}.glb"
        out_path.write_bytes(glb_bytes)

        glb_path = str(out_path)
        return {"ui": {"glb_path": [glb_path]}, "result": (glb_path,)}


NODE_CLASS_MAPPINGS = {"TrellisMacImageTo3D": TrellisMacImageTo3D}
NODE_DISPLAY_NAME_MAPPINGS = {"TrellisMacImageTo3D": "Trellis (Mac) Image to 3D"}
