"""Generate workflows/image23d_mac_photoreal.json from a running ComfyUI.

    python tools/build_photoreal_workflow.py [--url http://127.0.0.1:8188]

The graph is written in editor format because that is what the job runner
binds images into (comfy_graph.image_input_nodes only reads editor graphs).
Editor format stores widget values positionally, in /object_info order, with a
hidden control_after_generate slot after every seed-like INT. Numbering those
by hand is how a value lands in the wrong field without any error, so this asks
the server for each node's inputs and lays the values out from that.

Pipeline (Mac, before the Trellis sidecar):

    LoadImage ─ scale to ~1 MP ─┬─ Lotus depth ── ControlNet Union (depth) ─┐
                                └─ VAE encode (img2img latent) ─────────────┤
                    Z-Image-Turbo, "photoreal" prompt, partial denoise ◄────┘
                              │
        SAM 3 grounding ("person") ── composite onto white
                              │
            HeadScaleNormalize ── TrellisMacImageTo3D

Depth rather than the raw image drives the ControlNet: the point is to hold
the silhouette and pose Trellis reconstructs from while the materials change.
The img2img latent (denoise < 1) keeps colours and costume from the original;
from an empty latent Z-Image invents its own.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "workflows" / "image23d_mac_photoreal.json"

PROMPT = (
    "photorealistic full-body photograph of the same character, identical pose, "
    "outfit, colours and proportions, real skin, real fabric and materials, "
    "soft even studio lighting, plain white background, sharp focus, "
    "highly detailed, 85mm lens"
)

# (id, class_type, {input: (src_id, src_slot)}, {widget: value})
# Widgets not named here take the server's default.
NODES = [
    (1, "LoadImage", {}, {"image": "input.png", "upload": "image"}),
    (10, "ImageScaleToTotalPixels", {"image": (1, 0)},
     {"upscale_method": "lanczos", "megapixels": 1.0, "resolution_steps": 16}),

    # Lotus depth: a single-step x0 prediction, as ComfyUI's own blueprint does it.
    (11, "UNETLoader", {}, {"unet_name": "lotus-depth-d-v1-1.safetensors",
                            "weight_dtype": "default"}),
    (12, "VAELoader", {}, {"vae_name": "vae-ft-mse-840000-ema-pruned.safetensors"}),
    (13, "VAEEncode", {"pixels": (10, 0), "vae": (12, 0)}, {}),
    (14, "LotusConditioning", {}, {}),
    (15, "BasicGuider", {"model": (11, 0), "conditioning": (14, 0)}, {}),
    (16, "BasicScheduler", {"model": (11, 0)},
     {"scheduler": "normal", "steps": 1, "denoise": 1.0}),
    (17, "SetFirstSigma", {"sigmas": (16, 0)}, {"sigma": 999.0000000000002}),
    (18, "KSamplerSelect", {}, {"sampler_name": "euler"}),
    (19, "DisableNoise", {}, {}),
    (20, "SamplerCustomAdvanced", {"noise": (19, 0), "guider": (15, 0),
                                   "sampler": (18, 0), "sigmas": (17, 0),
                                   "latent_image": (13, 0)}, {}),
    (21, "VAEDecode", {"samples": (20, 0), "vae": (12, 0)}, {}),
    (22, "ImageInvert", {"image": (21, 0)}, {}),

    # Z-Image-Turbo restyle, depth-locked.
    (30, "UNETLoader", {}, {"unet_name": "z_image_turbo_bf16.safetensors",
                            "weight_dtype": "default"}),
    (31, "CLIPLoader", {}, {"clip_name": "qwen_3_4b.safetensors",
                            "type": "lumina2", "device": "default"}),
    (32, "VAELoader", {}, {"vae_name": "ae.safetensors"}),
    (33, "ModelPatchLoader", {},
     {"name": "Z-Image-Turbo-Fun-Controlnet-Union.safetensors"}),
    (34, "QwenImageDiffsynthControlnet", {"model": (30, 0), "model_patch": (33, 0),
                                          "vae": (32, 0), "image": (22, 0)},
     {"strength": 0.8}),
    (35, "ModelSamplingAuraFlow", {"model": (34, 0)}, {"shift": 3.0}),
    (36, "CLIPTextEncode", {"clip": (31, 0)}, {"text": PROMPT}),
    (37, "ConditioningZeroOut", {"conditioning": (36, 0)}, {}),
    (38, "VAEEncode", {"pixels": (10, 0), "vae": (32, 0)}, {}),
    (39, "KSampler", {"model": (35, 0), "positive": (36, 0), "negative": (37, 0),
                      "latent_image": (38, 0)},
     {"seed": 42, "control_after_generate": "fixed", "steps": 9, "cfg": 1.0,
      "sampler_name": "res_multistep", "scheduler": "simple", "denoise": 0.7}),
    (40, "VAEDecode", {"samples": (39, 0), "vae": (32, 0)}, {}),

    # SAM 3 cutout via ComfyUI-SAM3, which reads models/sam3/sam3.safetensors:
    # Meta's facebook/sam3 sam3.pt converted locally (tools/convert_sam3.py),
    # not the third-party re-upload it would otherwise fetch. comfyui-easy-sam3
    # is not used: it imports triton at load time, which has no macOS build.
    (50, "LoadSAM3Model", {},
     {"precision": "auto", "attention": "sdpa", "compile": False}),
    (51, "SAM3Grounding", {"sam3_model": (50, 0), "image": (40, 0)},
     {"confidence_threshold": 0.3, "text_prompt": "person",
      "max_detections": 1}),
    (52, "GetImageSize", {"image": (40, 0)}, {}),
    (53, "EmptyImage", {"width": (52, 0), "height": (52, 1)},
     {"width": 1024, "height": 1024, "batch_size": 1, "color": 0xFFFFFF}),
    (54, "ImageCompositeMasked", {"destination": (53, 0), "source": (40, 0),
                                  "mask": (51, 0)},
     {"x": 0, "y": 0, "resize_source": False}),

    # Unchanged tail of image23d_mac.json.
    (3, "HeadScaleNormalize", {"image": (54, 0)},
     {"canvas_width": 1024, "canvas_height": 1024, "target_head_fraction": 0.33,
      "target_center_x": 0.5, "target_center_y": 0.30,
      "top_pad_factor": 0.65, "bottom_pad_factor": 0.15, "background": "white"}),
    (2, "TrellisMacImageTo3D", {"image": (3, 0)},
     {"seed": 42, "control_after_generate": "fixed", "pipeline_type": "512",
      "texture_size": 1024, "server_url": ""}),
]


def _widget(idef) -> bool:
    t = idef[0] if isinstance(idef, (list, tuple)) and idef else idef
    return isinstance(t, list) or t in ("INT", "FLOAT", "STRING", "BOOLEAN", "COMBO")


def _ctrl(idef) -> bool:
    if not isinstance(idef, (list, tuple)) or not idef or idef[0] != "INT":
        return False
    extra = idef[1] if len(idef) > 1 and isinstance(idef[1], dict) else {}
    return extra.get("max", 0) >= 0x7fffffff or extra.get("control_after_generate")


def _default(idef):
    extra = idef[1] if len(idef) > 1 and isinstance(idef[1], dict) else {}
    if "default" in extra:
        return extra["default"]
    if isinstance(idef[0], list) and idef[0]:
        return idef[0][0]
    return extra.get("options", [None])[0] if extra.get("options") else None


def build(info: dict) -> dict:
    missing = sorted({t for _, t, _, _ in NODES} - set(info))
    if missing:
        sys.exit(f"ComfyUI does not have: {', '.join(missing)}")

    links, nodes = [], []
    incoming: dict[tuple, int] = {}
    for nid, ctype, wires, _ in NODES:
        for name, (src, slot) in wires.items():
            lid = len(links) + 1
            links.append([lid, src, slot, nid, None, None])  # slot/type filled below
            incoming[(nid, name)] = lid

    by_id = {nid: ctype for nid, ctype, _, _ in NODES}
    out_links: dict[tuple, list] = {}
    for l in links:
        out_links.setdefault((l[1], l[2]), []).append(l[0])
        l[5] = info[by_id[l[1]]]["output"][l[2]]

    for order, (nid, ctype, wires, values) in enumerate(NODES):
        n = info[ctype]
        defs = {**n["input"].get("required", {}), **n["input"].get("optional", {})}
        unknown = set(values) - set(defs) - {"control_after_generate", "upload"}
        if unknown:
            sys.exit(f"{ctype}: no input(s) {sorted(unknown)}")
        inputs, widgets = [], []
        for name, idef in defs.items():
            if name in wires:
                lid = incoming[(nid, name)]
                for l in links:
                    if l[0] == lid:
                        l[4] = len(inputs)
                t = idef[0] if not isinstance(idef[0], list) else "COMBO"
                inputs.append({"name": name, "type": t, "link": lid})
            if _widget(idef):
                widgets.append(values.get(name, _default(idef)))
                if _ctrl(idef):
                    widgets.append(values.get("control_after_generate", "fixed"))
        if ctype == "LoadImage":
            widgets.append(values.get("upload", "image"))
        outputs = [{"name": nm, "type": t, "links": out_links.get((nid, i)) or None}
                   for i, (t, nm) in enumerate(zip(n["output"], n.get("output_name") or n["output"]))]
        nodes.append({"id": nid, "type": ctype, "pos": [order * 60, 0],
                      "size": [315, 200], "flags": {}, "order": order, "mode": 0,
                      "inputs": inputs, "outputs": outputs,
                      "properties": {"Node name for S&R": ctype},
                      "widgets_values": widgets})

    return {"last_node_id": max(by_id), "last_link_id": len(links),
            "nodes": nodes, "links": links, "groups": [], "config": {},
            "extra": {}, "version": 0.4}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://127.0.0.1:8188")
    a = p.parse_args()
    with urllib.request.urlopen(a.url.rstrip("/") + "/object_info", timeout=60) as r:
        info = json.load(r)
    OUT.write_text(json.dumps(build(info), indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
