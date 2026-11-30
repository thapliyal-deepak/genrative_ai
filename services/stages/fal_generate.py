"""fal.ai image → 3D model, headless.

The hosted counterpart to the ComfyUI stage: submit an image to a fal.ai model,
wait for the job, and pull the mesh URL (plus any separate PBR maps) out of the
response. Every fal model answers in its own shape, so most of this file is the
accumulated knowledge of those shapes — extract_url() and extract_pbr_maps() are
pure functions over the parsed JSON and are the part worth testing.

Progress goes through the log callback; nothing here imports Qt.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from services import metrics
from services.stages.base import LogFn, StageError, logger

# Hosts to keep out of a corporate HTTPS proxy. httpx auto-reads HTTPS_PROXY from
# the environment, and machines behind a proxy get 403 because it blocks the
# fal.ai API and CDN hosts.
_FAL_HOSTS = "fal.ai,rest.fal.ai,v3.fal.media,fal.media"


@dataclass(frozen=True)
class Generation:
    """One finished generation. maps is empty when PBR is baked into the mesh.

    model_url/fmt are the mesh the graph runs on — a GLB wherever the model
    offers one, because every downstream node assumes glTF. alt_urls holds the
    same mesh in whatever other formats the response already carried.
    """
    model_url: str
    fmt: str
    maps: dict[str, str] = field(default_factory=dict)
    alt_urls: dict[str, str] = field(default_factory=dict)


def _debug_log(msg: str) -> None:
    """Append msg to fal_debug.log next to the exe (or project root in dev).

    Kept as a file of its own because the failures it exists for — a local image
    that will not upload from a frozen build — are reported by users after the
    fact, with no console to read.
    """
    try:
        if getattr(sys, "frozen", False):
            # Not beside the exe. This log exists for failures "reported by
            # users after the fact, with no console to read" — which is exactly
            # the frozen build whose Program Files directory it could not write
            # to, so it recorded nothing in the one case it was written for.
            from ..user_paths import local_root
            root = local_root()
            root.mkdir(parents=True, exist_ok=True)
            log_path = root / "fal_debug.log"
        else:
            # <root>/services/stages/this_file.py -> <root>
            log_path = Path(__file__).resolve().parents[2] / "fal_debug.log"
        with log_path.open("a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except Exception:
        pass


def _missing_image_field(exc: Exception) -> str:
    """The image field a 422 says is required, e.g. "input_image_url".

    fal validates the body and reports every missing field as
    {'type': 'missing', 'loc': ['body', '<name>'], …}. Only a name that looks
    like the image input is returned — a model missing some *other* required
    argument is a real error the caller must see, not something to paper over
    by resending the image under a new name.
    """
    text = f"{exc}"
    fields = re.findall(r"'loc':\s*\[[^\]]*?'body',\s*'([^']+)'", text)
    if not fields:                       # some versions render loc with "
        fields = re.findall(r'"loc":\s*\[[^\]]*?"body",\s*"([^"]+)"', text)
    if "missing" not in text.lower():
        return ""
    for name in fields:
        low = name.lower()
        if "image" in low and ("url" in low or low.endswith("image")):
            return name
    return ""


def _http_detail(e: Exception) -> str:
    """Extract HTTP status + response body from httpx errors."""
    resp = getattr(e, "response", None)
    if resp is None:
        return str(e)
    try:
        body = resp.text[:300]
    except Exception:
        body = "<unreadable>"
    return f"HTTP {resp.status_code}: {body}"


# ── URL extraction ────────────────────────────────────────────────────────────

def _url_from(obj) -> str:
    """Return URL string from a plain string or a {url:...} dict."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return obj.get("url", "")
    return ""


def extract_url(result) -> tuple[str, str]:
    """Primary 3D model URL + format. Handles all known fal.ai response shapes."""
    if not result:
        raise StageError("fal.ai returned an empty result")

    # Tripo, Hunyuan, SAM: {model_mesh: {url, file_name}}
    # Meshy v7: {model_glb: {url, file_name}} — its documented primary output.
    # The model_urls branch below would have found the GLB anyway, but only
    # after four other misses, and a rename there would drop this to the deep
    # scan without anyone noticing.
    for key in ("model_mesh", "mesh", "model_glb"):
        obj = result.get(key)
        if isinstance(obj, dict) and obj.get("url"):
            fn  = obj.get("file_name", "")
            ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else "glb"
            return obj["url"], ext

    # Trellis: {model: {url, file_name}}
    model = result.get("model")
    if isinstance(model, dict) and model.get("url"):
        return model["url"], "glb"

    # Flat URL keys
    if result.get("model_url"):
        return result["model_url"], "glb"
    for key in ("glb_url", "output_url", "object_url", "url"):
        if result.get(key):
            return result[key], "glb"

    # Meshy v6: {model_urls: {glb: {url,…} or "https://…", fbx:…, obj:…}}
    urls = result.get("model_urls") or {}
    if isinstance(urls, dict):
        for fmt in ("glb", "gltf", "fbx", "obj", "usdz", "ply"):
            val = urls.get(fmt)
            u = _url_from(val)
            if u:
                return u, fmt

    # Deep scan — find first string that ends with a 3D extension
    def _scan(obj, depth=0):
        if depth > 5:
            return None
        if isinstance(obj, str) and obj.startswith("http"):
            low = obj.lower().split("?")[0]
            for ext in ("glb", "gltf", "fbx", "obj", "usdz", "ply"):
                if low.endswith(f".{ext}"):
                    return obj, ext
        elif isinstance(obj, dict):
            for v in obj.values():
                r = _scan(v, depth + 1)
                if r:
                    return r
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                r = _scan(v, depth + 1)
                if r:
                    return r
        return None

    found = _scan(result)
    if found:
        return found

    raise StageError(
        f"No 3D model URL in fal.ai response. Keys: {list(result.keys())}")


# Extensions treated as "a mesh we could hand someone". Kept wider than the set
# extract_url() prefers: this one only decides what survives into alt_urls for
# the save menu, so a format the graph cannot run on is still worth keeping.
MESH_FORMATS = ("glb", "gltf", "fbx", "obj", "usdz", "usd", "stl", "ply", "blend")


def extract_alt_urls(result) -> dict[str, str]:
    """Every mesh format the response already carries, keyed by extension.

    Meshy runs one job and answers with model_urls holding the mesh in six
    formats at once; extract_url() takes the GLB for the graph and the rest used
    to be dropped on the floor. They cost nothing extra and are the model's own
    exports — better than anything a converter can derive from the GLB, which is
    why the save path prefers them over trimesh or Blender.

    Models that return a single mesh (Hunyuan, Tripo, Trellis, SAM) have no
    model_urls and get an empty dict; their saves stay conversions.
    """
    if not result:
        return {}
    out: dict[str, str] = {}
    urls = result.get("model_urls")
    if isinstance(urls, dict):
        for fmt, val in urls.items():
            key = str(fmt).lower()
            u = _url_from(val)
            if u and key in MESH_FORMATS:
                out[key] = u
    return out


def extract_pbr_maps(result) -> dict[str, str]:
    """
    Return a dict of available PBR texture map URLs keyed by map type.

    Keys we emit: base_color, normal, roughness, metallic, ao, emissive

    Meshy-6  → texture_urls.{base_color, metallic, normal, roughness}
               each value is {url, file_name} or a plain URL string
    Rodin    → textures list of {url, file_name, content_type}
               we categorise by file_name keywords
    Others   → PBR baked into GLB, nothing to extract
    """
    maps: dict[str, str] = {}

    # ── Meshy: texture_urls dict ──────────────────────────────────────────────
    tex_urls = result.get("texture_urls") or {}
    if isinstance(tex_urls, dict):
        for target, keys in (
            ("base_color", ("base_color", "albedo", "diffuse")),
            ("normal",     ("normal", "normal_map")),
            ("roughness",  ("roughness", "roughness_map")),
            ("metallic",   ("metallic", "metallic_map", "metalness")),
        ):
            for key in keys:
                u = _url_from(tex_urls.get(key))
                if u:
                    maps[target] = u
                    break

    # ── Rodin: textures list ──────────────────────────────────────────────────
    textures = result.get("textures") or []
    if isinstance(textures, list):
        for t in textures:
            if not isinstance(t, dict):
                continue
            u  = t.get("url", "")
            fn = (t.get("file_name") or "").lower()
            if not u:
                continue
            if "normal" in fn:
                maps.setdefault("normal", u)
            elif "roughness" in fn:
                maps.setdefault("roughness", u)
            elif "metallic" in fn or "metalness" in fn:
                maps.setdefault("metallic", u)
            elif "base" in fn or "albedo" in fn or "diffuse" in fn or "color" in fn:
                maps.setdefault("base_color", u)
            elif "ao" in fn or "occlusion" in fn:
                maps.setdefault("ao", u)
            elif "emissive" in fn:
                maps.setdefault("emissive", u)

    # ── flat keys (some models) ───────────────────────────────────────────────
    flat_map = {
        "base_color": ("base_color_url", "albedo_url", "diffuse_url"),
        "normal":     ("normal_url", "normal_map_url"),
        "roughness":  ("roughness_url", "roughness_map_url"),
        "metallic":   ("metallic_url", "metalness_url"),
        "ao":         ("ao_url", "ambient_occlusion_url"),
    }
    for map_type, keys in flat_map.items():
        if map_type not in maps:
            for k in keys:
                u = _url_from(result.get(k))
                if u:
                    maps[map_type] = u
                    break

    return maps


# ── the stage ─────────────────────────────────────────────────────────────────

def _is_placeholder(key: str) -> bool:
    """True for an unedited .env stub like <fal.ai key> or "your-key-here"."""
    return (key.startswith("<") or key.endswith(">")
            or " " in key or "your" in key.lower())


def resolve_key(api_key: str = "") -> str:
    """Explicit key wins, then FAL_KEY from the environment (config loads .env).

    Placeholder values are treated as missing. Left alone they sail past the
    empty check and surface as a 401 from fal, which reads like a dead account
    rather than an unset key.
    """
    for candidate in (api_key, os.environ.get("FAL_KEY", "")):
        key = candidate.strip().strip("\"'")
        if key and not _is_placeholder(key):
            return key
    return ""


def _bypass_proxy() -> None:
    existing = os.environ.get("NO_PROXY", "")
    if "fal.ai" not in existing:
        os.environ["NO_PROXY"] = f"{existing},{_FAL_HOSTS}" if existing else _FAL_HOSTS


def _upload_if_local(client, image: str, say: LogFn) -> str:
    """Upload a local file and return its URL; pass a URL through untouched."""
    if not image or not os.path.isfile(image):
        if image:
            say("[image] not a local file — treating as URL")
        return image

    say(f"Uploading local image: {os.path.basename(image)}...")
    with open(image, "rb") as f:
        raw = f.read()
    _debug_log(f"[image] read {len(raw)} bytes, magic={raw[:4].hex()}")
    say(f"[image] read {len(raw)} bytes, magic={raw[:4].hex()}")
    # Detect the actual format from magic bytes — the extension lies often enough
    # that fal rejects the upload for a mismatched content type.
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        mime = "image/jpeg"
    say(f"[image] uploading as {mime}...")
    url = _upload_with_retry(client, raw, mime, say)
    say(f"Uploaded: {url[:60]}...")
    return url


# A refused upload is final; a timed-out one usually is not. Observed:
# "ConnectTimeout: _ssl.c:989: The handshake operation timed out" against hosts
# that answered in ~300ms either side of it — one flaky moment cost the whole
# batch item, and the next 50 items each paid their own upload again.
_UPLOAD_ATTEMPTS = 3
_UPLOAD_BACKOFF = (2, 5)          # seconds before attempts 2 and 3


def _is_transient(exc: Exception) -> bool:
    """True for network faults worth retrying, false for anything fal decided.

    A 401/403/422 means the request was understood and rejected — retrying
    sends the same thing again. Timeouts, resets and handshake failures are the
    path misbehaving, and the same bytes may well go through a second later.
    """
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        return status in (408, 425, 429, 500, 502, 503, 504)
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return ("timeout" in name or "timeout" in text
            or "connect" in name and "error" in name
            or "handshake" in text or "reset" in text
            or "temporarily unavailable" in text)


def _upload_with_retry(client, raw: bytes, mime: str, say: LogFn) -> str:
    last: Exception | None = None
    for attempt in range(1, _UPLOAD_ATTEMPTS + 1):
        try:
            return client.upload(raw, mime)
        except Exception as e:                       # noqa: BLE001
            last = e
            if attempt == _UPLOAD_ATTEMPTS or not _is_transient(e):
                break
            wait = _UPLOAD_BACKOFF[attempt - 1]
            say(f"[image] upload attempt {attempt} failed "
                f"({type(e).__name__}) — retrying in {wait}s")
            _debug_log(f"[image] attempt {attempt} failed: {e}")
            time.sleep(wait)
    raise last if last else RuntimeError("upload failed")


def run(image: str, *, model_id: str, api_key: str = "",
        extra_args: Optional[dict] = None,
        log: Optional[LogFn] = None) -> Generation:
    """Submit image to a fal.ai model and return the mesh URL, format and maps.

    image may be a local path (uploaded first) or an already-hosted URL.
    """
    say = logger(log)
    key = resolve_key(api_key)
    if not key:
        raise StageError(
            "No FAL_KEY set. Add it to .env or paste it in the Generate node.")
    if not model_id:
        raise StageError("No fal.ai model id — connect a Model Selector node.")

    try:
        from fal_client import SyncClient
    except ImportError:
        raise StageError(
            "fal-client not installed. Run: python -m pip install fal-client")

    _bypass_proxy()
    # A per-request client with the key passed directly avoids every
    # os.environ timing / caching issue: SyncClient stores it as a dataclass
    # field and never reads the environment.
    client = SyncClient(key=key)

    def _on_update(update):
        for entry in getattr(update, "logs", []) or []:
            msg = entry.get("message", "")
            if msg:
                say(msg)

    _debug_log(f"[image] path={image!r}")
    _debug_log(f"[image] isfile={os.path.isfile(image) if image else False}")
    say(f"[image] path={image!r}")

    with metrics.stage("fal.generate", model=model_id):
        try:
            image_url = _upload_if_local(client, image, say)
        except Exception as e:
            _debug_log(f"[image] UPLOAD FAILED\n{traceback.format_exc()}")
            say(f"[image] exception: {type(e).__name__}: {e}")
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status == 401:
                detail = ("fal.ai rejected the API key (401). Check FAL_KEY in "
                          ".env or paste a current key in the Generate node.")
            else:
                detail = _http_detail(e) or type(e).__name__
            raise StageError(f"Failed to upload local image: {detail}")

        say(f"Submitting to {model_id}...")
        args = dict(extra_args or {})
        if args:
            say(f"Params: {args}")

        def _submit(field: str):
            return client.subscribe(
                model_id,
                arguments={field: image_url, **args},
                with_logs=True,
                on_queue_update=_on_update,
            )

        try:
            result = _submit("image_url")
        except Exception as e:
            # Models disagree on what the input image field is called —
            # fal-ai/hunyuan3d-v3 wants input_image_url and answers 422 with
            # {'loc': ['body', 'input_image_url'], 'msg': 'Field required'}.
            # The rejection names the field, so use it rather than keeping a
            # table of model quirks that goes stale. The image is already
            # uploaded and a 422 costs no compute, so one retry is cheap.
            alt = _missing_image_field(e)
            if not alt:
                _debug_log(f"[subscribe] FAILED\n{traceback.format_exc()}")
                say(f"[subscribe] exception: {type(e).__name__}: {e}")
                raise StageError(_http_detail(e) or f"{type(e).__name__}: {e}")
            say(f"[subscribe] {model_id} wants '{alt}', not 'image_url' — retrying")
            try:
                result = _submit(alt)
            except Exception as e2:
                _debug_log(f"[subscribe] FAILED after retry\n{traceback.format_exc()}")
                say(f"[subscribe] exception: {type(e2).__name__}: {e2}")
                raise StageError(_http_detail(e2) or f"{type(e2).__name__}: {e2}")

        try:
            say(f"[result] {json.dumps(result, default=str)[:1500]}")
        except Exception:
            say(f"[result] {str(result)[:500]}")

        url, fmt = extract_url(result)
        maps = extract_pbr_maps(result)
        alts = extract_alt_urls(result)
        say(f"[result] model URL: {str(url)[:80]}  ({fmt})")
        say(f"[result] PBR maps: {list(maps) or 'none (likely embedded in mesh)'}")
        say(f"[result] also available: "
            f"{sorted(k for k in alts if k != fmt) or 'nothing (single-format model)'}")

    return Generation(model_url=url, fmt=fmt, maps=maps, alt_urls=alts)
