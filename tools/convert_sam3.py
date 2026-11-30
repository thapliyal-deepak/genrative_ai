"""Fetch Meta's SAM 3 checkpoint and convert it for ComfyUI-SAM3.

Run with the ComfyUI venv's Python (it has torch, safetensors, huggingface_hub):

    <comfyui>/venv/bin/python tools/convert_sam3.py <comfyui>/ComfyUI/models/sam3

ComfyUI-SAM3 loads models/sam3/sam3.safetensors and, if it is missing, downloads
it from apozz/sam3-safetensors, a third-party re-upload. This produces that file
from the official, gated facebook/sam3 repo instead (accept the licence on
huggingface.co/facebook/sam3 and `hf auth login` first). The node's own loader
documents the format: "use the native sam3.pt checkpoint and convert it to
safetensors". Keys are kept as they are; only a top-level {"model": {...}}
wrapper is unwrapped, which the loader would have unwrapped itself.
"""
from __future__ import annotations

import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    out_dir = Path(sys.argv[1])
    out = out_dir / "sam3.safetensors"
    if out.exists():
        print(f"already there: {out}")
        return 0

    import torch
    from huggingface_hub import hf_hub_download
    from safetensors.torch import save_file

    src = hf_hub_download(repo_id="facebook/sam3", filename="sam3.pt")
    print(f"loading {src}")
    # weights_only: a checkpoint is data, and must not get to run code.
    ckpt = torch.load(src, map_location="cpu", weights_only=True)
    if isinstance(ckpt.get("model"), dict):
        ckpt = ckpt["model"]

    tensors, seen = {}, {}
    for k, v in ckpt.items():
        if not isinstance(v, torch.Tensor):
            continue
        # safetensors refuses tensors that share storage; give each its own.
        key = (v.untyped_storage().data_ptr(), v.storage_offset(), tuple(v.shape))
        tensors[k] = v.contiguous().clone() if key in seen else v.contiguous()
        seen[key] = k
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".safetensors.part")
    save_file(tensors, str(tmp))
    tmp.rename(out)
    print(f"wrote {out} ({len(tensors)} tensors, {out.stat().st_size / 1e9:.2f} GB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
