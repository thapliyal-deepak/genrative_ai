"""Reading a ComfyUI workflow: what it is, and what it needs installed.

Two jobs, one parser, deliberately in the same module.

The first is the conversion the submitter already did — a workflow saved from the
ComfyUI editor stores widget values *positionally*, in `widgets_values`, with no
input names anywhere in the file, so turning it into an API prompt means walking
the node's declared inputs from /object_info in order. That code lives here now
rather than inside ComfyUIWorker, because of the second job.

The second is the preflight: which models does this graph require, and does the
server have them. Answering it means resolving the same positional widget values
to the same named inputs. Two implementations of that mapping would drift, and a
preflight that disagrees with the submitter is worse than none — it would clear a
graph that then fails, or block one that would have run.

Availability is asked of the server, not of the disk. /object_info returns each
combo input's choices, and for a model input those choices *are* the files that
server can see. That answers correctly for a remote ComfyUI, for a custom
install pointed at by COMFYUI_CUSTOM_PATH, for extra_model_paths.yaml, and for
any custom node — none of which a local directory scan gets right. The scan is
the fallback for when the server is down and for free-text model inputs, which
have no choices to check against.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

# Extensions that mean "this string names a model file".
MODEL_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf",
              ".onnx", ".sft", ".gguf")
# …and ones that mean it does not, however model-shaped the rest looks.
_NOT_MODEL_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif",
                   ".tiff", ".glb", ".gltf", ".obj", ".fbx", ".usdz", ".ply",
                   ".stl", ".mp4", ".mov", ".json", ".txt", ".csv", ".hip")

# A HuggingFace-style reference: one slash, no spaces, no extension.
_REPO_RE = re.compile(r"^[A-Za-z0-9][\w.\-]*/[A-Za-z0-9][\w.\-]*$")

# Node types that live only in the editor. They are absent from /object_info by
# design, so they must not be reported as missing custom nodes.
FRONTEND_ONLY = {
    "Note", "MarkdownNote", "Reroute", "PrimitiveNode", "Group",
}


# ── UI (editor) format → API prompt ───────────────────────────────────────────

# What Trellis2ExportMesh's file_format dropdown can produce, as asked of a
# running server (/object_info/Trellis2ExportMesh). endswith() takes a tuple.
MESH_EXTS = (".glb", ".gltf", ".obj", ".ply", ".stl", ".3mf", ".dae")


def is_visual(graph: dict) -> bool:
    """True for a graph saved from the editor, False for an API prompt."""
    return isinstance(graph.get("nodes"), list)


def mesh_outputs(entry: dict, visual: dict | None = None) -> dict[str, str]:
    """{"textured": path, "refined": path, "white": path} from a history entry.

    Here rather than in the node for the reason visual_to_api is: the headless
    runner has to read a finished job exactly as the GUI does, and two copies of
    "which output is the mesh" would drift the moment the export node changes.

    With the visual workflow supplied, only the `glb_path` output of
    `Trellis2ExportMesh` nodes is read, by node id. That avoids the collision
    where the sibling `relative_path` output — same stem, different directory —
    overwrites the absolute path we want. Without it, every output value is
    scanned for mesh-looking strings and SaveFile dicts, which is what a plain
    SaveFile workflow needs.

    Any format the export node offers is collected, not only .glb: file_format is
    a dropdown and the output is called glb_path whichever is chosen, so a
    workflow set to obj used to run to completion and then fail with "no GLB
    found in outputs".

    `TrellisMacImageTo3D` (the Mac sidecar bridge node — image23d_mac.json)
    is read the same way: it exposes the same `glb_path` output name so a
    Mac-run job resolves its mesh the same way a Windows/Trellis2 job does.
    """
    MESH_EXPORT_TYPES = ("Trellis2ExportMesh", "TrellisMacImageTo3D")
    outputs = entry.get("outputs", {})
    raw: list[str] = []

    if visual:
        export_ids = [
            str(n["id"]) for n in visual.get("nodes", [])
            if n.get("type") in MESH_EXPORT_TYPES
            and n.get("mode", 0) != 4          # skip muted nodes
        ]
        for nid in export_ids:
            for p in outputs.get(nid, {}).get("glb_path", []):
                if isinstance(p, str) and p.lower().endswith(MESH_EXTS):
                    raw.append(p)

    if not raw:
        for node_out in outputs.values():
            if not isinstance(node_out, dict):
                continue
            for items in node_out.values():
                if not isinstance(items, list):
                    continue
                for item in items:
                    if isinstance(item, str) and item.lower().endswith(MESH_EXTS):
                        raw.append(item)
                    elif isinstance(item, dict):
                        fname = item.get("filename", "")
                        if fname.lower().endswith(MESH_EXTS):
                            sf = item.get("subfolder", "")
                            raw.append(f"{sf}/{fname}".lstrip("/"))

    result: dict[str, str] = {}
    for path in raw:
        stem = Path(path).stem.lower()
        if "textured" in stem:
            result["textured"] = path
        elif "refined" in stem or "1024" in stem:
            result["refined"] = path
        elif "white" in stem:
            result["white"] = path
        else:
            result.setdefault("textured", path)
    return result


def image_input_nodes(visual: dict, obj_info: dict) -> list[int]:
    """Ids of the nodes that load an image, in graph order.

    The GUI has four configured node ids for front/back/left/right; a headless
    caller has only the file. Rather than invent a convention, the nodes are
    found the way the preflight finds model inputs — by asking /object_info which
    class types take an `image` input — so a workflow using something other than
    LoadImage still works.
    """
    out: list[int] = []
    for node in visual.get("nodes", []):
        if node.get("mode", 0) == 4:
            continue
        info = obj_info.get(node.get("type", ""), {}) if obj_info else {}
        defs = {**info.get("input", {}).get("required", {}),
                **info.get("input", {}).get("optional", {})}
        if "image" in defs:
            is_combo, _ = _choices_of(defs["image"])
            # A combo named image is a file chooser (LoadImage); an IMAGE socket
            # is a wire from another node and must not be overridden.
            if is_combo:
                out.append(int(node["id"]))
    return sorted(out)


def filename_sources(visual: dict, obj_info: dict) -> list[tuple]:
    """(node id, input name) for the strings the output filenames come from.

    Traced *backwards* from every input called filename_prefix, through whatever
    string nodes sit between, to a node with no wired inputs — the one holding
    the literal. In the shipped Trellis2 graph that is a single PrimitiveString
    feeding three StringConcatenate nodes feeding three Trellis2ExportMesh nodes,
    so a caller's asset name has exactly one place to land.

    Backwards from the consumer rather than "find the PrimitiveString", because a
    graph may hold string nodes that have nothing to do with filenames, and
    because it keeps working if someone wires the prefix up differently.
    """
    links = {l[0]: l for l in visual.get("links", [])}
    nodes = {n["id"]: n for n in visual.get("nodes", []) if n.get("mode", 0) != 4}

    def widget_string_inputs(ctype: str) -> list[str]:
        info = obj_info.get(ctype, {}).get("input", {})
        defs = {**info.get("required", {}), **info.get("optional", {})}
        return [name for name, idef in defs.items()
                if isinstance(idef, (list, tuple)) and idef and idef[0] == "STRING"]

    def wired(node: dict, name: str):
        for inp in (node.get("inputs") or []):
            if inp.get("name") == name and inp.get("link") is not None:
                return links.get(inp["link"])
        return None

    def leaves_for(start: int) -> set[tuple]:
        out: set[tuple] = set()
        stack = [(start, "filename_prefix")]
        seen_edges: set[tuple] = set()
        while stack:
            nid, input_name = stack.pop()
            if (nid, input_name) in seen_edges:
                continue
            seen_edges.add((nid, input_name))
            node = nodes.get(nid)
            if node is None:
                continue
            link = wired(node, input_name)
            if link is None:
                out.add((nid, input_name))     # nothing upstream: a literal
                continue
            upstream = nodes.get(link[1])
            if upstream is None:
                continue
            for name in widget_string_inputs(upstream["type"]):
                stack.append((upstream["id"], name))
        return out

    per_consumer = [leaves_for(n["id"]) for n in nodes.values()
                    if any(i.get("name") == "filename_prefix"
                           for i in (n.get("inputs") or []))]
    if not per_consumer:
        return []

    # Only what *every* filename is built from. The rest are per-branch literals:
    # the shipped graph gives each export its own StringConcatenate holding the
    # kind ("WhiteMesh", "Textured", "Refined") in string_b, and writing the asset
    # name over those would collapse three outputs onto one name.
    shared = set.intersection(*per_consumer) if len(per_consumer) > 1 else per_consumer[0]

    # With a single export there is nothing to intersect, so prefer a node whose
    # only job is to hold a string — PrimitiveString takes one, StringConcatenate
    # takes three.
    if len(per_consumer) == 1 and len(shared) > 1:
        pure = {(nid, name) for nid, name in shared
                if len(widget_string_inputs(nodes[nid]["type"])) == 1}
        if pure:
            shared = pure
    return sorted(shared)


def _optional_inputs(obj_info: dict, ctype: str) -> set[str]:
    return set(obj_info.get(ctype, {}).get("input", {}).get("optional", {}))


def _forward_reach(visual: dict, obj_info: dict, start: int) -> set[int] | None:
    """Nodes that exist only to feed `start`'s branch, up to the first optional input.

    Walks the links forward from an image loader. A consumer whose input is
    *optional* is where the branch ends: dropping the link leaves that consumer
    valid with one fewer view. A consumer whose input is required cannot survive
    the loss, so it belongs to the branch and the walk continues through it.

    None means "do not touch this": the walk ran into a node it cannot reason
    about, and a graph half-pruned is worse than one with a duplicated view.
    """
    links = visual.get("links", [])
    types = {n["id"]: n["type"] for n in visual.get("nodes", [])}
    branch, todo = {start}, [start]
    while todo:
        nid = todo.pop()
        consumers = [(l[3], l[4]) for l in links if l[1] == nid]
        if not consumers:
            continue                    # a dead end is already harmless
        for target, slot_index in consumers:
            ctype = types.get(target)
            if ctype is None or ctype not in obj_info:
                return None             # unknown node — do not guess
            name = _input_name_at(visual, target, slot_index)
            if name is None:
                return None
            if name in _optional_inputs(obj_info, ctype):
                continue                # the branch ends cleanly here
            if target in branch:
                continue
            branch.add(target)
            todo.append(target)
    return branch


def _input_name_at(visual: dict, node_id: int, slot: int) -> str | None:
    for node in visual.get("nodes", []):
        if node["id"] != node_id:
            continue
        inputs = node.get("inputs") or []
        if 0 <= slot < len(inputs):
            return inputs[slot].get("name")
        return None
    return None


def drop_surplus_views(visual: dict, obj_info: dict, surplus: list[int],
                       keep: list[int]) -> list[int]:
    """Mute the branches of image loaders that have no image of their own.

    Returns the node ids muted. The alternative — which this replaces — was to
    reuse the first image for every image input the graph had, and that is not a
    harmless default when the inputs are *named views*. The shipped Trellis2
    workflow wires two loaders to `front_image` and `back_image`, so one image
    became the assertion "this object looks identical from the front and from
    behind". For anything not front-to-back symmetric that is not merely
    approximate, it is geometrically impossible — a sword at a diagonal is
    mirrored when seen from behind — and the reconstruction that best satisfies
    two contradictory silhouettes is a rotationally symmetric blob per lump of
    mass. A sword came back as two round balls.

    back/left/right are declared optional by the generator, which is the whole
    licence for this: an absent view is a thing it handles, a wrong one is not.
    """
    if not surplus:
        return []
    keep_reach: set[int] = set()
    for nid in keep:
        got = _forward_reach(visual, obj_info, nid)
        if got:
            keep_reach |= got

    muted: list[int] = []
    by_id = {n["id"]: n for n in visual.get("nodes", [])}
    for nid in surplus:
        branch = _forward_reach(visual, obj_info, nid)
        if branch is None:
            continue
        # Never mute something a kept view also needs — a shared preprocessor
        # would take the real view down with the duplicate.
        shared = (branch - {nid}) & keep_reach
        if shared or nid in keep_reach:
            continue
        for member in branch:
            node = by_id.get(member)
            if node is not None and node.get("mode", 0) != 4:
                node["mode"] = 4
                muted.append(member)
    return muted


def visual_to_api(visual: dict, obj_info: dict, overrides: dict | None = None) -> dict:
    overrides = overrides or {}
    links = {l[0]: l for l in visual.get("links", [])}

    # Nodes that will be in the prompt (non-muted AND known to ComfyUI).
    active_ids: set[int] = {
        n["id"] for n in visual.get("nodes", [])
        if n.get("mode", 0) != 4 and n["type"] in obj_info
    }

    prompt = {}

    for node in visual.get("nodes", []):
        nid  = str(node["id"])
        ctype = node["type"]
        if node.get("mode", 0) == 4:
            continue
        if ctype not in obj_info:
            continue  # UI-only node (Note, Markdown, Reroute display, etc.)

        info      = obj_info.get(ctype, {})
        req_in    = info.get("input", {}).get("required", {})
        opt_in    = info.get("input", {}).get("optional", {})
        all_inputs = {**req_in, **opt_in}

        connected = {}
        for inp in (node.get("inputs") or []):
            if inp.get("link") is not None:
                lnk = links.get(inp["link"])
                if lnk and lnk[1] in active_ids:
                    connected[inp["name"]] = [str(lnk[1]), lnk[2]]

        widget_vals = list(node.get("widgets_values") or [])
        wi = 0
        inputs = {}

        for name, idef in all_inputs.items():
            is_widget = _is_widget(idef)
            if name in connected:
                inputs[name] = connected[name]
                # Connected widget-type inputs still occupy a slot in
                # widgets_values (ComfyUI stores the last-used value even
                # when the socket is wired).  Advance the counter so
                # subsequent widget values don't shift.
                if is_widget:
                    wi += 1
                    if _has_ctrl_after_generate(idef):
                        wi += 1  # skip control_after_generate slot
            elif is_widget:
                if wi < len(widget_vals):
                    inputs[name] = widget_vals[wi]
                wi += 1
                if _has_ctrl_after_generate(idef):
                    wi += 1  # skip control_after_generate slot

        if node["id"] in overrides:
            inputs.update(overrides[node["id"]])

        prompt[nid] = {"class_type": ctype, "inputs": inputs}

    return prompt


def _is_widget(idef) -> bool:
    if not idef:
        return False
    t = idef[0] if isinstance(idef, (list, tuple)) and idef else idef
    # "COMBO" is how V3-schema nodes (and core nodes ported to it, such as
    # BasicScheduler and KSamplerSelect) declare a dropdown: the options move
    # into idef[1]["options"]. Not counting it shifted every later widget value
    # one slot left, so a scheduler name landed in `steps`.
    return isinstance(t, list) or t in ("INT", "FLOAT", "STRING", "BOOLEAN", "COMBO")


def _has_ctrl_after_generate(idef) -> bool:
    """True for seed-like INT widgets — ComfyUI appends a hidden
    control_after_generate slot after them in widgets_values."""
    if not isinstance(idef, (list, tuple)) or not idef:
        return False
    t = idef[0]
    if t != "INT":
        return False
    extra = idef[1] if len(idef) > 1 else {}
    return isinstance(extra, dict) and extra.get("max", 0) >= 0x7fffffff


def to_prompt(graph: dict, obj_info: dict,
              overrides: dict | None = None) -> dict:
    """An API prompt from either format, so callers need not care which."""
    if is_visual(graph):
        return visual_to_api(graph, obj_info, overrides)
    # Already an API prompt: {"3": {"class_type": …, "inputs": {…}}, …}
    return {k: v for k, v in graph.items() if isinstance(v, dict) and "inputs" in v}


# ── what a value looks like ───────────────────────────────────────────────────

def looks_like_model(value) -> str:
    """"file", "repo", or "" — judged from the string alone.

    Needed because a free-text model input has no choices to compare against,
    and because a combo can be *empty* on a fresh install, which is exactly when
    the preflight matters most.
    """
    if not isinstance(value, str) or not value.strip():
        return ""
    v = value.strip()
    low = v.lower()
    if low.endswith(_NOT_MODEL_EXTS):
        return ""
    if low.endswith(MODEL_EXTS):
        return "file"
    if " " in v or "\\" in v or ":" in v:
        return ""            # a sentence, or a Windows path — not a model name
    if _REPO_RE.match(v):
        return "repo"
    return ""


# ── model references in a graph ───────────────────────────────────────────────

@dataclass(frozen=True)
class Ref:
    """One model a graph asks for, and how sure we are about it."""
    node_id: str
    class_type: str
    input_name: str
    value: str
    kind: str = "file"                      # "file" | "repo"
    choices: tuple[str, ...] = ()           # the server's enum, when it has one
    from_choices: bool = False              # was this a combo input at all

    @property
    def label(self) -> str:
        return f"{self.class_type}.{self.input_name}"

    def satisfied(self) -> bool | None:
        """True / False from the server's own list, None when it cannot say."""
        if not self.from_choices or not self.choices:
            return None
        return self.value in self.choices


def _choices_of(idef) -> tuple[bool, tuple[str, ...]]:
    """(is a combo, its string choices)."""
    if isinstance(idef, (list, tuple)) and idef and isinstance(idef[0], list):
        return True, tuple(c for c in idef[0] if isinstance(c, str))
    if (isinstance(idef, (list, tuple)) and len(idef) > 1 and idef[0] == "COMBO"
            and isinstance(idef[1], dict)):
        return True, tuple(c for c in idef[1].get("options") or ()
                           if isinstance(c, str))
    return False, ()


def _is_model_input(choices: tuple[str, ...], value) -> bool:
    """A combo is a model chooser if its options look like models.

    Judged on the options rather than the name, so a custom node calling it
    `model`, `repo_id` or `pipeline_path` is treated the same — and so `sdpa` /
    `cuda` attention combos are not mistaken for one.
    """
    if any(looks_like_model(c) for c in choices):
        return True
    return bool(looks_like_model(value))


def model_refs(prompt: dict, obj_info: dict) -> list[Ref]:
    """Every model this prompt names, in node order."""
    out: list[Ref] = []
    for nid, node in prompt.items():
        ctype = node.get("class_type", "")
        info = obj_info.get(ctype, {}) if obj_info else {}
        defs = {**info.get("input", {}).get("required", {}),
                **info.get("input", {}).get("optional", {})}
        for name, value in (node.get("inputs") or {}).items():
            if isinstance(value, list):
                continue                    # a wire, not a value
            is_combo, choices = _choices_of(defs.get(name))
            if not _is_model_input(choices, value):
                continue
            kind = looks_like_model(value) or "file"
            out.append(Ref(node_id=str(nid), class_type=ctype, input_name=name,
                           value=str(value), kind=kind, choices=choices,
                           from_choices=is_combo))
    return out


def unknown_classes(graph: dict, obj_info: dict) -> list[str]:
    """Node types the server does not have, ignoring editor-only ones.

    Worth reporting with the models: visual_to_api drops an unknown node and
    every wire through it, so a missing custom node silently shortens the graph
    instead of failing it.
    """
    if not is_visual(graph) or not obj_info:
        return []
    seen: list[str] = []
    for node in graph.get("nodes", []):
        ctype = node.get("type", "")
        if (node.get("mode", 0) != 4 and ctype and ctype not in obj_info
                and ctype not in FRONTEND_ONLY and ctype not in seen):
            seen.append(ctype)
    return seen


# ── is it on disk (fallback tier) ─────────────────────────────────────────────

def installed_names(comfy_root: str | Path) -> set[str]:
    """Every file name under <root>/models, lowercased. Names only, not bytes."""
    root = Path(comfy_root) / "models"
    if not root.is_dir():
        return set()
    return {p.name.lower() for p in root.rglob("*") if p.is_file()}


def on_disk(ref: Ref, comfy_root: str | Path,
            names: set[str] | None = None) -> bool:
    """Best-effort presence check against a local ComfyUI tree."""
    root = Path(comfy_root)
    if ref.kind == "repo":
        p = root / "models" / ref.value
        return p.is_dir() and any(p.iterdir())
    base = Path(ref.value).name.lower()
    if names is None:
        names = installed_names(root)
    return base in names


# ── manifest lookup ───────────────────────────────────────────────────────────

def manifest_entry(ref: Ref, manifest: dict | None) -> dict | None:
    """The models_manifest.json entry that would install this ref, if any."""
    if not manifest:
        return None
    want_base = Path(ref.value).name.lower()
    for m in manifest.get("models", []):
        path = str(m.get("path", ""))
        if not path:
            continue
        if ref.kind == "repo":
            if (path.lower().endswith(ref.value.lower())
                    or str(m.get("hf_snapshot", "")).lower() == ref.value.lower()):
                return m
        elif Path(path).name.lower() == want_base:
            return m
    return None


def load_manifest(path: str | Path | None = None) -> dict | None:
    """models_manifest.json, or None when it is not there."""
    if path is None:
        try:
            import config
            path = Path(config.__file__).parent / "models_manifest.json"
        except Exception:
            return None
    p = Path(path)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return None


# ── the report ────────────────────────────────────────────────────────────────

@dataclass
class Report:
    """What a graph needs that the server does not have.

    missing is authoritative — the server listed its options and the value was
    not among them. unverified is everything we could only guess at: a free-text
    model input, or a check made against a local directory because the server
    was unreachable. The two are kept apart because only the first is safe to
    refuse a batch over.
    """
    missing: list[Ref] = field(default_factory=list)
    unverified: list[Ref] = field(default_factory=list)
    unknown_nodes: list[str] = field(default_factory=list)
    checked: int = 0
    source: str = "server"                  # "server" | "disk" | "none"

    @property
    def ok(self) -> bool:
        return not self.missing and not self.unverified and not self.unknown_nodes

    def _why(self, ref: Ref, manifest: dict | None) -> str:
        entry = manifest_entry(ref, manifest)
        if entry is None:
            return "no source in models_manifest.json"
        size = entry.get("size_mb") or 0
        got = f"setup can fetch it ({size / 1024:.1f} GB)" if size >= 1024 else \
              f"setup can fetch it ({size} MB)" if size else "setup can fetch it"
        return got + (" · optional" if entry.get("optional") else "")

    def lines(self, manifest: dict | None = None) -> list[str]:
        """One line per problem, for the log and the node's status area."""
        out: list[str] = []
        for ref in self.missing:
            have = f"{len(ref.choices)} installed" if ref.choices else "none installed"
            out.append(f"missing model — {ref.label} = {ref.value}  "
                       f"({have}; {self._why(ref, manifest)})")
        for ref in self.unverified:
            out.append(f"unverified model — {ref.label} = {ref.value}  "
                       f"(not found under models/; {self._why(ref, manifest)})")
        for ctype in self.unknown_nodes:
            out.append(f"missing node — {ctype} is not installed on this server "
                       f"(the graph would run without it)")
        return out

    def summary(self) -> str:
        """One line for a status label."""
        if self.source == "none":
            return "Models not checked — ComfyUI is not reachable"
        if self.ok:
            return f"✓  {self.checked} model reference(s) present"
        bits = []
        if self.missing:
            bits.append(f"{len(self.missing)} model(s) missing")
        if self.unverified:
            bits.append(f"{len(self.unverified)} unverified")
        if self.unknown_nodes:
            bits.append(f"{len(self.unknown_nodes)} node type(s) missing")
        return "⚠  " + ", ".join(bits)


def check(graph: dict, obj_info: dict, *, comfy_root: str | Path = "") -> Report:
    """Preflight one graph against one server's /object_info.

    obj_info empty means the server could not be reached: nothing is claimed as
    missing in that case, and what can be found on disk is used instead so the
    answer is "unverified" rather than a false alarm.
    """
    if not obj_info:
        rep = Report(source="none")
        if not comfy_root:
            return rep
        prompt = to_prompt(graph, {}) if not is_visual(graph) else {}
        refs = model_refs(prompt, {}) if prompt else _visual_refs_without_info(graph)
        names = installed_names(comfy_root)
        rep.source = "disk"
        rep.checked = len(refs)
        rep.unverified = [r for r in refs if not on_disk(r, comfy_root, names)]
        return rep

    prompt = to_prompt(graph, obj_info)
    refs = model_refs(prompt, obj_info)
    rep = Report(checked=len(refs), source="server")
    names = installed_names(comfy_root) if comfy_root else None
    for ref in refs:
        state = ref.satisfied()
        if state is True:
            continue
        if state is False:
            rep.missing.append(ref)
            continue
        # The server has no opinion — a free-text input, or an empty combo.
        if names is not None and on_disk(ref, comfy_root, names):
            continue
        rep.unverified.append(ref)
    rep.unknown_nodes = unknown_classes(graph, obj_info)
    return rep


def _visual_refs_without_info(graph: dict) -> list[Ref]:
    """Model-looking widget values, read positionally with no /object_info.

    Names are unavailable in this tier — an editor-format file has none, and the
    server that would supply them is down — so the widget index stands in. It is
    enough to name the file that is missing, which is the point.
    """
    out: list[Ref] = []
    for node in graph.get("nodes", []):
        if node.get("mode", 0) == 4:
            continue
        ctype = node.get("type", "")
        for i, value in enumerate(node.get("widgets_values") or []):
            kind = looks_like_model(value)
            if kind:
                out.append(Ref(node_id=str(node.get("id", "")), class_type=ctype,
                               input_name=f"widget[{i}]", value=str(value),
                               kind=kind))
    return out
