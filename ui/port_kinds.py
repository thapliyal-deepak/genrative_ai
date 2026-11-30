"""What may be plugged into what.

Ports carry a name and nothing else — no declared type — so compatibility is
inferred from the name. The kinds below are not invented: they are read off the
wiring the built-in workflows already do in main_window (model_id → model_id,
model_url → mesh_in, mesh_out → glb_in, fbx_out → fbx_in, usd_out → usd_in), so
an auto-connection produces the same graph a person would have drawn.

A name that is not listed gets kind "" and connects to nothing. That is the
deliberate direction to fail in: a wrong edge silently feeds a stage the wrong
file and surfaces minutes later as a stage error, while a missing edge is
visible on the canvas straight away.
"""
from __future__ import annotations

# ── port name → kind ─────────────────────────────────────────────────────────
# Names are matched case-insensitively; the Asset Picker labels its ports in
# title case ("Asset ID") while everything else uses snake_case.
_KIND_BY_NAME = {
    # a glTF/GLB mesh moving down the chain
    "model_url":    "mesh",
    "mesh_in":      "mesh",
    "mesh_out":     "mesh",
    "glb_in":       "mesh",
    "glb_path":     "mesh",
    "glb_refined":  "mesh",
    "glb_white":    "mesh",
    "path":         "mesh",      # File node — the only generic source
    "animated_glb": "mesh",

    # a mesh that carries a skeleton: usable anywhere a mesh is, but a plain
    # mesh must not reach an input that needs the rig
    "rigged_out":   "rigged",
    "rigged_glb":   "rigged",

    # A motion file, not geometry. It has a port so it can reach a Write node;
    # before that the only way out of the rig/motion nodes was their own Save
    # button, which is what the Write node replaced.
    "bvh_out":      "motion",
    "bvh_raw_out":  "motion",

    # The Write node's catch-all input: it writes whatever it is handed, and
    # converts only when the thing is a mesh and the format differs.
    "file_in":      "any",

    "fbx_out":      "fbx",
    "fbx_in":       "fbx",
    "usd_out":      "usd",
    "usd_in":       "usd",

    # images: a reference frame or one panel of a turnaround
    "thumb_url":       "image",
    "image url":       "image",
    "turnaround url":  "image",
    "turnaround_url":  "image",
    "front_img":       "image",
    "back_img":        "image",
    "left_img":        "image",
    "right_img":       "image",

    "asset_id":     "asset_id",
    "asset id":     "asset_id",
    "asset name":   "name",
    "model_id":     "model_id",
    "model_name":   "name",
    "attrs":        "attrs",
    "format":       "format",

    "base_color":         "texture",
    "normal_map":         "texture",
    "roughness":          "texture",
    "metallic":           "texture",
    "metallic_roughness": "texture",
}

# What an input of each kind will take. Only "mesh" is loose, and only in the
# one direction that is safe: a rigged mesh is still a mesh, so it may drive a
# viewer or a retopo; a bare mesh may not drive an input that wants the rig.
_ACCEPTS = {
    "mesh":     {"mesh", "rigged"},
    # Everything, by design — see "file_in" above. Listed explicitly rather than
    # computed so a new kind has to be considered here rather than silently
    # inheriting permission.
    "any":      {"mesh", "rigged", "fbx", "usd", "motion", "image", "texture"},
    "rigged":   {"rigged"},
    "fbx":      {"fbx"},
    "usd":      {"usd"},
    "image":    {"image"},
    "asset_id": {"asset_id"},
    "name":     {"name"},
    "model_id": {"model_id"},
    "attrs":    {"attrs"},
    "format":   {"format"},
    "texture":  {"texture"},
}


def kind_of(port) -> str:
    """The kind of a Port, or "" when its name is not one we know."""
    return _KIND_BY_NAME.get((port.name or "").strip().lower(), "")


def can_connect(out_port, in_port) -> bool:
    """True if out_port may drive in_port."""
    if out_port is None or in_port is None:
        return False
    if out_port.is_input or not in_port.is_input:
        return False
    if out_port.node is in_port.node:
        return False
    src, dst = kind_of(out_port), kind_of(in_port)
    if not src or not dst:
        return False
    return src in _ACCEPTS.get(dst, set())


def _free(port) -> bool:
    return not port.connections


def pairs_between(src_node, dst_node) -> list[tuple]:
    """Connections to make from src_node's outputs into dst_node's inputs.

    Same-name matches win and are taken *together*: a Model Selector feeding a
    3D Generator means both model_id and attrs, and wiring one without the other
    leaves a generator that cannot run. That is exactly what the built-in
    workflows do by hand.

    Failing an exact name match, one best kind match is made — the first free
    input in declaration order, which is the order they appear on the node.
    """
    if src_node is None or dst_node is None or src_node is dst_node:
        return []

    exact = [
        (o, i)
        for o in src_node.output_ports
        for i in dst_node.input_ports
        if o.name.strip().lower() == i.name.strip().lower() and can_connect(o, i)
    ]
    if exact:
        return exact

    # Prefer an input nothing is driving yet; fall back to replacing one, since
    # a single-input stage (retopo, packager) is the common case for re-aiming.
    for want_free in (True, False):
        for i in dst_node.input_ports:
            if want_free and not _free(i):
                continue
            for o in src_node.output_ports:
                if can_connect(o, i):
                    return [(o, i)]
    return []


def is_source(node) -> bool:
    """True for a node that only produces: File, Test Asset, Asset Picker, Model."""
    return node is not None and not node.input_ports


def auto_connect(selected_node, new_node) -> list[tuple]:
    """Pick a direction and return the pairs to wire, or [].

    Downstream: adding a node while one is selected means "and then this".

    Backwards is only tried for a node that has no inputs at all — a File, Test
    Asset, Asset Picker or Model Selector — because that is the one case where
    the intent is unambiguous: a node that can only produce, added against a
    chain that needs feeding. Allowing it for anything with inputs guessed
    wrong more than it guessed right: selecting a 3D Generator and adding an
    Asset Library Push wired the Push's asset_id *back into* the generator,
    which is a real same-name match and the opposite of what was meant.
    """
    forward = pairs_between(selected_node, new_node)
    if forward:
        return forward
    if is_source(new_node):
        return pairs_between(new_node, selected_node)
    return []
