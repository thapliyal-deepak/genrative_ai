"""Normalizes head size and position in an image before it reaches Trellis.

Trellis turns whatever head size/position the input photo happens to have
into a 3D head of whatever size/position falls out of that — no two input
photos put the head at the same scale, so no two generated heads come out at
a scale a downstream MetaHuman-head mapping step could rely on. This node
removes that variance up front: detect the face, then scale+reposition the
whole image so the head always lands at the same fraction of the frame, at
the same frame position, regardless of the source photo's framing.

Face detection is OpenCV's classic Haar cascade — not mediapipe's Face
Detector task, which was tried first and crashed hard (SIGABRT) initializing
its internal Metal delegate on this machine's Xcode/macOS combination.
Haar cascade is pure CPU, no GPU delegate involved, and opencv-python no
longer bundles its cascade XML files, so the first run downloads one
(~900KB, from OpenCV's own GitHub repo) into this node's own directory and
reuses it after that.

A Haar cascade's box spans roughly eyebrow-to-chin, cheek-to-cheek — not the
full head (forehead/hairline/crown aren't "face"). top_pad_factor and
bottom_pad_factor extend the detected box into a full-head estimate before
the scale/position math runs; both are exposed as widgets rather than
hardcoded because the right numbers here are whatever matches the MetaHuman
head reference this is meant to line up with, which this node has no way to
know on its own.
"""
from __future__ import annotations

import os
import urllib.request

import cv2
import numpy as np
import torch

CASCADE_URL = (
    "https://raw.githubusercontent.com/opencv/opencv/4.x/data/haarcascades/"
    "haarcascade_frontalface_default.xml"
)
CASCADE_PATH = os.path.join(os.path.dirname(__file__), "haarcascade_frontalface_default.xml")

_cascade = None


def _get_cascade() -> cv2.CascadeClassifier:
    global _cascade
    if _cascade is not None:
        return _cascade
    if not os.path.exists(CASCADE_PATH):
        urllib.request.urlretrieve(CASCADE_URL, CASCADE_PATH)
    cascade = cv2.CascadeClassifier(CASCADE_PATH)
    if cascade.empty():
        raise RuntimeError(f"Failed to load face cascade from {CASCADE_PATH}")
    _cascade = cascade
    return cascade


_BORDER_MODES = {
    "white": (cv2.BORDER_CONSTANT, (255, 255, 255)),
    "black": (cv2.BORDER_CONSTANT, (0, 0, 0)),
    "edge": (cv2.BORDER_REPLICATE, None),
}


class HeadScaleNormalize:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "canvas_width": ("INT", {"default": 1024, "min": 64, "max": 8192}),
                "canvas_height": ("INT", {"default": 1024, "min": 64, "max": 8192}),
                "target_head_fraction": ("FLOAT", {
                    "default": 0.33, "min": 0.05, "max": 0.95, "step": 0.01,
                    "tooltip": "Head height as a fraction of canvas_height after scaling.",
                }),
                "target_center_x": ("FLOAT", {
                    "default": 0.5, "min": 0.0, "max": 1.0, "step": 0.01,
                    "tooltip": "Horizontal position of the head's centre in the output frame.",
                }),
                "target_center_y": ("FLOAT", {
                    "default": 0.30, "min": 0.0, "max": 1.0, "step": 0.01,
                    "tooltip": "Vertical position of the head's centre in the output frame.",
                }),
                "top_pad_factor": ("FLOAT", {
                    "default": 0.65, "min": 0.0, "max": 2.0, "step": 0.05,
                    "tooltip": "Extends the detected face box upward (as a fraction of its "
                               "own height) to estimate forehead/hairline/crown, which the "
                               "face detector's box doesn't cover.",
                }),
                "bottom_pad_factor": ("FLOAT", {
                    "default": 0.15, "min": 0.0, "max": 2.0, "step": 0.05,
                    "tooltip": "Extends the detected face box downward to estimate the chin/jaw.",
                }),
                "background": (["white", "black", "edge"], {"default": "white"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "FLOAT", "BOOLEAN")
    RETURN_NAMES = ("image", "coverage_mask", "scale_applied", "face_found")
    FUNCTION = "normalize"
    CATEGORY = "image/head"

    def normalize(self, image, canvas_width, canvas_height, target_head_fraction,
                  target_center_x, target_center_y, top_pad_factor, bottom_pad_factor,
                  background):
        # ComfyUI IMAGE tensors are [B, H, W, C] float32 in [0, 1]; this
        # normalizes one image per call, same convention as TrellisMacImageTo3D.
        arr = (image[0].cpu().numpy() * 255.0).clip(0, 255).astype(np.uint8)
        img_h, img_w = arr.shape[:2]

        gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
        faces = _get_cascade().detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=5,
            minSize=(max(20, img_w // 40), max(20, img_h // 40)),
        )

        face_found = len(faces) > 0
        if face_found:
            # Topmost box, not largest-by-area: Haar's frontal-face cascade
            # reliably false-positives on nude chests/torsos (this project's
            # own turnaround sheets are exactly that), and those boxes are
            # often *larger* than the real face. On any standing figure the
            # real head is always above a chest/torso false positive, so
            # picking the topmost detection is the correct tie-break — area
            # isn't, it's what picked the chest on a real reference sheet and
            # scaled the output to a torso with the actual head cropped off.
            fx, fy, fw, fh = min(faces, key=lambda f: f[1])
            head_top = fy - fh * top_pad_factor
            head_bottom = fy + fh * (1.0 + bottom_pad_factor)
            head_center_x = fx + fw / 2.0
            head_center_y = (head_top + head_bottom) / 2.0
            head_height = head_bottom - head_top

            scale = (target_head_fraction * canvas_height) / max(head_height, 1e-6)
        else:
            # No face to anchor on — fall back to fitting the whole image
            # into the canvas, centred, rather than failing the run. Most
            # likely to happen on a subject with no detectable face (a
            # featureless mannequin/placeholder reference mesh, an extreme
            # angle, or very low resolution).
            print("[HeadScaleNormalize] No face detected — centring the "
                  "whole image in the canvas instead of scaling to a head.")
            head_center_x, head_center_y = img_w / 2.0, img_h / 2.0
            scale = min(canvas_width / img_w, canvas_height / img_h)

        tx = target_center_x * canvas_width - head_center_x * scale
        ty = target_center_y * canvas_height - head_center_y * scale
        M = np.array([[scale, 0, tx], [0, scale, ty]], dtype=np.float32)

        border_mode, border_value = _BORDER_MODES[background]
        warp_kwargs = {"borderMode": border_mode}
        if border_value is not None:
            warp_kwargs["borderValue"] = border_value

        # warpAffine defaults to bilinear, which looks soft once a small
        # detected head gets scaled up several times over (the common case —
        # most source photos don't already have the head filling a third of
        # the frame). Lanczos is the sharper choice for upscaling; area
        # averaging is the right one for downscaling, where Lanczos would
        # ring/alias instead.
        warp_kwargs["flags"] = cv2.INTER_LANCZOS4 if scale >= 1.0 else cv2.INTER_AREA

        out = cv2.warpAffine(arr, M, (canvas_width, canvas_height), **warp_kwargs)

        coverage = cv2.warpAffine(
            np.ones((img_h, img_w), dtype=np.uint8) * 255, M,
            (canvas_width, canvas_height),
            borderMode=cv2.BORDER_CONSTANT, borderValue=0,
        )

        out_tensor = torch.from_numpy(out.astype(np.float32) / 255.0).unsqueeze(0)
        mask_tensor = torch.from_numpy(coverage.astype(np.float32) / 255.0).unsqueeze(0)

        return (out_tensor, mask_tensor, float(scale), face_found)


NODE_CLASS_MAPPINGS = {"HeadScaleNormalize": HeadScaleNormalize}
NODE_DISPLAY_NAME_MAPPINGS = {"HeadScaleNormalize": "Head Scale Normalize"}
