"""Submit a ComfyUI workflow and collect its meshes, without Qt.

The GUI already does this inside ComfyUIWorker, which is a QThread wired to
progress signals and node widgets — none of which a Blender addon, a farm task or
a shell can use. This is the same conversation with the same server, expressed as
a function: give it a workflow and an image, get back the meshes it produced.

Deliberately *not* a second implementation of the hard parts. The workflow →
prompt conversion and the "which output is the mesh" reading both live in
services/comfy_graph, and the GUI calls the same two functions, because a
headless run that disagreed with the GUI about either would be worse than no
headless run at all.

What is genuinely different here: errors are raised with the server's traceback
attached rather than reported through a signal, and there is no node to ask which
graph input is the front view — see image_input_nodes.
"""
from __future__ import annotations

import io
import json
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from services import comfy_graph
from services.stages import fetch
from services.stages.base import LogFn, StageError, logger

DEFAULT_URL = "http://127.0.0.1:8188"

# Editor-only node types. Absent from /object_info on every server, and never a
# problem — reporting them as missing custom nodes is noise.
_DISPLAY_ONLY = {"MarkdownNote", "Note", "PrimitiveString", "Reroute"}


@dataclass
class Result:
    """What a finished job produced."""
    meshes: dict[str, str] = field(default_factory=dict)   # kind → local path
    prompt_id: str = ""
    seconds: float = 0.0

    @property
    def best(self) -> str:
        """The most finished mesh: textured, else refined, else white."""
        for kind in ("textured", "refined", "white"):
            if self.meshes.get(kind):
                return self.meshes[kind]
        return next(iter(self.meshes.values()), "")


def _get(url: str, path: str, timeout: float = 30.0):
    req = urllib.request.Request(f"{url}{path}")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _post_json(url: str, path: str, body: dict, timeout: float = 30.0) -> dict:
    data = json.dumps(body).encode()
    req = urllib.request.Request(f"{url}{path}", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise StageError(f"ComfyUI {e.code}: {detail[:400]}")


def normalise_image(path, log: Optional[LogFn] = None) -> tuple:
    """(bytes, filename) in a colour mode the graph can actually read.

    Trellis2's loader passes its `image_with_alpha` output through pil2tensor
    without converting it, so a palette PNG arrives as one channel of palette
    *indices* — (1, 360, 360) — and the preprocessor dies inside
    Image.fromarray with "Cannot handle this data type: (1, 1, 360), |u1".
    Greyscale, CMYK and 16-bit inputs are the same shape of problem. RGB and
    RGBA are the two modes that work, so anything else is converted here rather
    than in a custom node nobody in this repo maintains.

    Palette transparency becomes a real alpha channel on the way, which the graph
    wants regardless: Trellis reads alpha as the subject mask, and a
    'transparency' entry in a P-mode PNG's info is invisible to it — 'A' is not
    in getbands(), so the loader falls back to a 64x64 tensor of zeros.

    Bytes are returned untouched when the mode is already fine, so a JPEG is not
    silently re-encoded.
    """
    say = logger(log)
    path = Path(path)
    raw = path.read_bytes()
    try:
        from PIL import Image
    except ImportError:                      # Pillow is present in the build
        return raw, path.name
    try:
        with Image.open(io.BytesIO(raw)) as im:
            was = im.mode
            if was in ("RGB", "RGBA"):
                return raw, path.name
            # Palette and greyscale-with-alpha carry transparency that only
            # survives conversion as a real channel.
            wants_alpha = was in ("RGBA", "LA", "PA") or "transparency" in im.info
            target = "RGBA" if wants_alpha else "RGB"
            out = io.BytesIO()
            im.convert(target).save(out, format="PNG")
        say(f"  {path.name} is mode {was}, which the graph cannot read — "
            f"uploading it as {target}")
        return out.getvalue(), f"{path.stem}.png"
    except Exception as exc:
        # Never fail a run over this: an unreadable image is the server's error
        # to report, with its own message.
        say(f"  could not normalise {path.name} ({type(exc).__name__}) — "
            f"uploading as is")
        return raw, path.name


def upload_image(url: str, data: bytes, filename: str) -> str:
    """POST one image to /upload/image, returning the name the server gave it.

    Content type is read from the magic bytes rather than the extension, and the
    stem is reduced to ASCII: the server round-trips this name into the prompt,
    and a non-ASCII one comes back mangled.
    """
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        content_type, ext = "image/png", "png"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        content_type, ext = "image/webp", "webp"
    else:
        content_type, ext = "image/jpeg", "jpg"

    stem = "".join(
        c if (c.isascii() and (c.isalnum() or c in "-_")) else "_"
        for c in Path(filename).stem
    ).strip("_") or "image"
    safe = f"{stem}.{ext}".encode("ascii")

    boundary = b"mhboundary12345"
    body = (
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="image"; filename="' + safe + b'"\r\n'
        b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + data + b"\r\n"
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n'
        b"--" + boundary + b"--\r\n"
    )
    req = urllib.request.Request(
        f"{url}/upload/image", data=body,
        headers={"Content-Type":
                 f"multipart/form-data; boundary={boundary.decode()}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())["name"]


def _resolve(url: str, path: str, out_dir: str, stem: str,
             say: LogFn) -> str:
    """A local file for one output path.

    Trellis2 writes absolute paths on the machine it runs on, so the common case
    is that the file is simply there. A relative path means it is under the
    server's output folder, which may be another machine — /view is the only way
    to get it, and it is also what makes this work against a remote ComfyUI.
    """
    p = Path(path)
    if p.is_absolute() and p.exists():
        if not out_dir:
            return str(p)
        dst = Path(out_dir) / p.name
        if dst.resolve() != p.resolve():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(p.read_bytes())
        return str(dst)

    params = urllib.parse.urlencode({
        "filename": p.name,
        "subfolder": (str(p.parent) if str(p.parent) != "." else "").replace("\\", "/"),
        "type": "output",
    })
    say(f"  downloading {p.name} from the server…")
    req = urllib.request.Request(f"{url}/view?{params}")
    with urllib.request.urlopen(req, timeout=300) as r:
        blob = r.read()
    folder = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="comfy_out_"))
    folder.mkdir(parents=True, exist_ok=True)
    dst = folder / f"{stem}_{p.name}" if stem else folder / p.name
    dst.write_bytes(blob)
    return str(dst)


def plan_views(img_nodes: list, views, image: str = "") -> tuple:
    """Decide which graph input gets which file. Returns (assign, unfed, any).

    Its own function because this mapping is the whole subtlety of feeding a
    multi-view graph, and it is worth being able to test without a ComfyUI on
    the other end of a socket.

    Position is meaning: img_nodes are the graph's image inputs in id order,
    which for the bundled graphs is front, back, left, right — so views[i]
    belongs to img_nodes[i] and to nothing else. Blanks are holes, not gaps to
    close: squeezing them out slides every later view one input forward, and a
    caller with a front and a left but no back would feed the left drawing into
    the back input, telling the model the object's back looks like its side.
    """
    paths = list(views or ())
    if not any(paths):
        paths = [image] if image else []
    assign = {nid: paths[i] for i, nid in enumerate(img_nodes)
              if i < len(paths) and paths[i]}
    unfed = [nid for nid in img_nodes if nid not in assign]
    return assign, unfed, any(paths)


def run(workflow: str | dict, *, image: str = "", views: tuple = (),
        url: str = DEFAULT_URL, out_dir: str = "", name: str = "",
        overrides: Optional[dict] = None, timeout: float = 3600.0,
        poll: float = 3.0, log: Optional[LogFn] = None,
        attach: str = "", on_prompt: Optional[Callable[[str], None]] = None) -> Result:
    """Run one workflow to completion and return the meshes it wrote.

    workflow  a path to a .json (editor or API format) or the parsed dict
    image     one image used for every image input the graph has
    views     up to four images assigned to the graph's image inputs in id order,
              which is front/back/left/right for the bundled turnaround graphs
    overrides {node_id: {input_name: value}}, applied last — the escape hatch for
              anything this cannot infer

    Raises StageError with the server's own traceback attached when a node fails.
    """
    say = logger(log)
    url = (url or DEFAULT_URL).rstrip("/")

    graph = (json.loads(Path(workflow).read_text(encoding="utf-8"))
             if isinstance(workflow, str) else workflow)
    visual = graph if comfy_graph.is_visual(graph) else None

    say(f"Connecting to ComfyUI at {url} …")
    try:
        obj_info = _get(url, "/object_info", timeout=60)
    except OSError as e:
        raise StageError(
            f"ComfyUI is not answering at {url} ({e}).\n"
            "Start it first, or pass --url for a server elsewhere.")

    if visual:
        wanted = {n["type"] for n in visual.get("nodes", [])
                  if n.get("mode", 0) != 4}
        missing = sorted(t for t in wanted - set(obj_info) if t not in _DISPLAY_ONLY)
        if missing:
            # A warning, not an error: visual_to_api drops an unknown node and
            # every wire through it, so the graph may still run — and often the
            # missing node was not on the path to the mesh.
            say(f"  WARNING: {len(missing)} node type(s) not registered: "
                f"{', '.join(missing[:5])}{'…' if len(missing) > 5 else ''}")

    # Preflight, reported but not enforced: the same check the GUI shows, and the
    # same decision — a model it cannot find may belong to a branch this run does
    # not reach, so naming it beats refusing to start.
    for line in comfy_graph.check(graph, obj_info).lines(comfy_graph.load_manifest()):
        say(f"  {line}")

    # ── images ───────────────────────────────────────────────────────────────
    uploaded: dict[int, str] = {}
    normalised: dict[str, tuple] = {}
    img_nodes = comfy_graph.image_input_nodes(visual, obj_info) if visual else []
    # Position is meaning: img_nodes are the graph's view inputs in id order,
    # which for the bundled graphs is front, back, left, right — so views[i]
    # belongs to img_nodes[i] and nothing else. Blanks used to be squeezed out
    # of this list before it was indexed, which slid every later view one input
    # forward: a caller who had a front and a left but no back fed the left
    # drawing into the back input, and the model was told the object's back
    # looks like its left side.
    assign, unfed, any_given = plan_views(img_nodes, views, image)
    if any_given and not img_nodes:
        say("  no image input found in the graph — the images were not used")

    # Inputs with nothing to show. These are *named views* — the Trellis2
    # generator takes front/back/left/right — so reusing the first image for
    # the rest asserts the object looks identical from those directions. It does
    # not, and a sword at a diagonal is mirrored when seen from behind: the
    # reconstruction came back as two round balls. The unfed branches are
    # dropped instead, which the generator supports because every view but the
    # front is optional.
    if visual and assign and unfed:
        muted = comfy_graph.drop_surplus_views(visual, obj_info, unfed,
                                               list(assign))
        if muted:
            img_nodes = [n for n in img_nodes if n not in muted]
            say(f"  {len(assign)} image(s) for {len(assign) + len(unfed)} view "
                f"inputs — dropped the unfed view(s) rather than duplicating "
                f"(muted {len(muted)} node(s))")
        else:
            first = next(iter(assign.values()))
            for nid in unfed:
                assign[nid] = first
            say(f"  WARNING: {len(assign) - len(unfed)} image(s) for "
                f"{len(img_nodes)} view inputs, and the unfed views could not "
                f"be dropped — the first image is reused for them, which tells "
                f"the model this object looks the same from those directions")

    for nid in img_nodes:
        src = assign.get(nid, "")
        if not src:
            continue
        local = fetch.run(src, ext="jpg", log=say) if not fetch.local_path(src) else src
        if not Path(local).exists():
            raise StageError(f"Image not found: {src}")
        # Converted once per file, not per view: two inputs fed from one image
        # would otherwise re-encode it twice for the same answer.
        if local not in normalised:
            normalised[local] = normalise_image(local, log=say)
        data, upload_name = normalised[local]
        uploaded[nid] = upload_image(url, data, upload_name)
        say(f"  node {nid} ← {uploaded[nid]}")

    prompt_overrides = {nid: {"image": nm} for nid, nm in uploaded.items()}

    # The asset name, into the string the graph builds its filenames from. Without
    # this `name` only retitled the copies in out_dir, and every mesh ComfyUI
    # wrote was called whatever the workflow was last saved with — "Robot" in the
    # shipped one — so a batch produced Robot_00001_, Robot_00002_ and nothing
    # said which asset was which. The counter kept them from overwriting; nothing
    # kept them identifiable.
    if name and visual:
        targets = comfy_graph.filename_sources(visual, obj_info)
        for nid, field in targets:
            prompt_overrides.setdefault(nid, {})[field] = name
        if targets:
            where = ", ".join(f"node {nid}.{f}" for nid, f in targets)
            say(f"  naming outputs '{name}' via {where}")
        else:
            say(f"  the graph has no filename string to set — its own names stand, "
                f"and '{name}' applies only to the copies in the output folder")

    for nid, fields in (overrides or {}).items():
        prompt_overrides.setdefault(int(nid), {}).update(fields)

    prompt = comfy_graph.to_prompt(graph, obj_info, prompt_overrides)
    if not prompt:
        raise StageError("The workflow converted to an empty prompt — "
                         "every node was muted or unknown to this server.")

    if attach:
        # Already submitted, by a run of this that has since gone away. ComfyUI
        # is a separate process and keeps working whether or not anything is
        # listening, so the mesh is still coming — picking the prompt back up
        # costs a poll, where starting again costs the whole generation.
        prompt_id = attach
        say(f"Attaching to prompt {prompt_id[:8]}… (already submitted)")
    else:
        say(f"Submitting {len(prompt)} node(s)…")
        resp = _post_json(url, "/prompt",
                          {"prompt": prompt, "client_id": str(uuid.uuid4())})
        if "error" in resp:
            err = resp["error"]
            detail = json.dumps(resp.get("node_errors", {}))[:600]
            raise StageError(f"ComfyUI refused the prompt: "
                             f"{err.get('message', err)}\n{detail}")
        prompt_id = resp["prompt_id"]
        say(f"Job queued: {prompt_id[:8]}…")
    # The full id, not the shortened one the log prints: a caller that wants to
    # find this prompt again needs all of it.
    if on_prompt:
        on_prompt(prompt_id)

    # ── wait ─────────────────────────────────────────────────────────────────
    t0 = time.monotonic()
    entry: dict = {}
    while True:
        time.sleep(poll)
        waited = time.monotonic() - t0
        if waited > timeout:
            raise StageError(f"ComfyUI did not finish within {timeout:.0f}s "
                             f"(job {prompt_id[:8]} may still be running).")
        try:
            entry = _get(url, f"/history/{prompt_id}").get(prompt_id, {})
        except OSError as e:
            say(f"  (history unreadable: {e} — still waiting)")
            continue

        status = entry.get("status", {})
        for msg in status.get("messages", []):
            if not (isinstance(msg, (list, tuple)) and len(msg) >= 2):
                continue
            if msg[0] == "execution_error" and isinstance(msg[1], dict):
                d = msg[1]
                tb = "".join(d.get("traceback", []) or [])
                raise StageError(
                    f"Node '{d.get('node_type', '?')}' failed "
                    f"({d.get('exception_type', '')}): "
                    f"{d.get('exception_message', 'unknown error')}"
                    + (f"\n{tb}" if tb else ""))
        if status.get("status_str") == "error":
            raise StageError("ComfyUI reported an error with no detail — "
                             "check the server's own console.")
        if status.get("completed"):
            break
        say(f"  …running ({waited:.0f}s)")

    seconds = time.monotonic() - t0
    found = comfy_graph.mesh_outputs(entry, visual)
    if not found:
        raise StageError("The job finished but wrote no mesh. Check that the "
                         "workflow has an export node and that it is not muted.")

    stem = "".join(c if c.isalnum() or c in "-_" else "_" for c in (name or "")).strip("_")
    meshes = {kind: _resolve(url, p, out_dir, stem, say)
              for kind, p in found.items()}
    for kind, p in meshes.items():
        say(f"  {kind}: {p}")
    return Result(meshes=meshes, prompt_id=prompt_id, seconds=seconds)
