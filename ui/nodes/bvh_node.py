"""BVH Apply node — apply a .bvh motion file to a UniRig-rigged GLB.

Supports both name-matched skeletons (mixamorig:* bones) and generic
bone_i skeletons (UniRig articulationxl output) via position-based matching.

Built-in procedural presets (no download required):
  walk, run, idle, wave — generated purely with sine waves.
"""
from __future__ import annotations
import math
import tempfile
from pathlib import Path
from typing import Optional


import numpy as np
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QTextEdit, QFileDialog, QDoubleSpinBox,
    QProgressBar, QComboBox,
)

from ui.node import Node
from services import metrics


# ── BVH parser ─────────────────────────────────────────────────────────────────

class _BvhJoint:
    def __init__(self, name: str):
        self.name = name
        self.offset: np.ndarray = np.zeros(3)
        self.channels: list[str] = []
        self.channel_offset: int = 0
        self.children: list["_BvhJoint"] = []
        self.world_pos: np.ndarray = np.zeros(3)


class _BvhFile:
    joints: list[_BvhJoint]
    root: _BvhJoint
    frames: int
    frame_time: float
    data: np.ndarray  # (frames, total_channels), float32

    @staticmethod
    def parse(text: str) -> "_BvhFile":
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        bvh: _BvhFile = _BvhFile.__new__(_BvhFile)
        bvh.joints = []
        bvh.frames = 0
        bvh.frame_time = 1 / 30
        bvh.data = np.array([], dtype=np.float32)

        channel_count = 0
        stack: list[_BvhJoint] = []
        end_site_depth = 0
        i = 0

        while i < len(lines):
            tok = lines[i].split()
            kw = tok[0].upper()

            if kw in ("ROOT", "JOINT") and not end_site_depth:
                j = _BvhJoint(tok[1])
                j.channel_offset = channel_count
                if stack:
                    stack[-1].children.append(j)
                stack.append(j)
                bvh.joints.append(j)

            elif kw == "END" and len(tok) > 1 and tok[1].upper() == "SITE":
                end_site_depth = 1

            elif kw == "{":
                if end_site_depth:
                    end_site_depth += 1

            elif kw == "}":
                if end_site_depth:
                    end_site_depth -= 1
                elif stack:
                    stack.pop()

            elif kw == "OFFSET" and stack and not end_site_depth:
                stack[-1].offset = np.array([float(tok[1]), float(tok[2]), float(tok[3])])

            elif kw == "CHANNELS" and stack and not end_site_depth:
                n = int(tok[1])
                stack[-1].channels = tok[2: 2 + n]
                stack[-1].channel_offset = channel_count
                channel_count += n

            elif kw == "MOTION":
                i += 1
                bvh.frames = int(lines[i].split()[-1])
                i += 1
                bvh.frame_time = float(lines[i].split(":")[-1].strip())
                i += 1
                rows = []
                while i < len(lines):
                    row = list(map(float, lines[i].split()))
                    if row:
                        rows.append(row)
                    i += 1
                bvh.data = np.array(rows, dtype=np.float32)
                break

            i += 1

        if bvh.joints:
            bvh.root = bvh.joints[0]
            # Accumulate world rest-pose positions from OFFSET values
            def _accum(j: _BvhJoint, parent: np.ndarray) -> None:
                j.world_pos = parent + j.offset
                for c in j.children:
                    _accum(c, j.world_pos)
            _accum(bvh.root, np.zeros(3))

        return bvh


# ── Quaternion helpers ─────────────────────────────────────────────────────────

def _qmul(a: list, b: list) -> list:
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return [
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    ]


def _axis_quat(axis: str, deg: float) -> list:
    rad = math.radians(deg)
    s = math.sin(rad / 2)
    c = math.cos(rad / 2)
    if axis == "X":
        return [s, 0.0, 0.0, c]
    if axis == "Y":
        return [0.0, s, 0.0, c]
    return [0.0, 0.0, s, c]


def _qconj(q: list) -> list:
    """Unit quaternion conjugate (== inverse for unit quats)."""
    return [-q[0], -q[1], -q[2], q[3]]


def _bvh_rot_to_quat(channels: list[str], local_row: np.ndarray) -> list:
    """Convert BVH rotation channels (local joint data slice) to quaternion [x,y,z,w]."""
    q = [0.0, 0.0, 0.0, 1.0]
    for idx, ch in enumerate(channels):
        if "rotation" not in ch.lower():
            continue
        q = _qmul(q, _axis_quat(ch[0].upper(), float(local_row[idx])))
    return q


# ── GLB skeleton reader ────────────────────────────────────────────────────────

def _glb_bone_world_positions(gltf) -> dict[int, np.ndarray]:
    """Return {node_index: world_pos} for every node that is a skin joint."""
    bone_nodes: set[int] = set()
    for skin in (gltf.skins or []):
        for ji in (skin.joints or []):
            bone_nodes.add(ji)

    # Parent map
    parent_of: dict[int, int] = {}
    for ni, node in enumerate(gltf.nodes):
        for ci in (node.children or []):
            parent_of[ci] = ni

    def _local_mat(node) -> np.ndarray:
        if node.matrix is not None:
            return np.array(node.matrix, dtype=np.float64).reshape(4, 4).T
        m = np.eye(4, dtype=np.float64)
        if node.translation:
            m[:3, 3] = node.translation
        if node.rotation:
            x, y, z, w = node.rotation
            m[:3, :3] = np.array([
                [1 - 2*(y*y + z*z),  2*(x*y - z*w),    2*(x*z + y*w)  ],
                [2*(x*y + z*w),      1 - 2*(x*x + z*z), 2*(y*z - x*w)  ],
                [2*(x*z - y*w),      2*(y*z + x*w),     1 - 2*(x*x + y*y)],
            ])
        if node.scale:
            m[:3, :3] *= np.array(node.scale)
        return m

    cache: dict[int, np.ndarray] = {}

    def _world(ni: int) -> np.ndarray:
        if ni in cache:
            return cache[ni]
        lm = _local_mat(gltf.nodes[ni])
        wm = (_world(parent_of[ni]) @ lm) if ni in parent_of else lm
        cache[ni] = wm
        return wm

    return {ni: _world(ni)[:3, 3] for ni in bone_nodes}


# ── Hierarchy-walk matcher ────────────────────────────────────────────────────

def _match_bvh_to_glb_by_hierarchy(bvh: "_BvhFile", gltf) -> dict[str, int]:
    """Match BVH joints to GLB skin nodes by walking both skeleton trees in
    parallel using the natural child-definition order (no position sorting).

    Works for any UniRig output regardless of bone count or naming scheme —
    as long as the GLB skeleton has the same tree shape as the BVH.

    The SOMA BVH has a single-child 'Root' wrapper around 'Hips'; that wrapper
    is skipped so 'Hips' aligns with the GLB skin root (e.g. bone_0).
    """
    skin_set: set[int] = {
        ni for skin in (gltf.skins or []) for ni in (skin.joints or [])
    }

    # Build parent map and skin-only children map
    glb_parent: dict[int, int] = {}
    for ni, node in enumerate(gltf.nodes):
        for ci in (node.children or []):
            glb_parent[ci] = ni

    glb_skin_ch: dict[int, list[int]] = {ni: [] for ni in skin_set}
    for ni in skin_set:
        for ci in (gltf.nodes[ni].children or []):
            if ci in skin_set:
                glb_skin_ch[ni].append(ci)

    # Skin roots = joints whose parent is not itself a skin joint
    glb_roots = [ni for ni in skin_set if glb_parent.get(ni) not in skin_set]
    if not glb_roots:
        return {}

    mapping: dict[str, int] = {}

    def _walk(bj: _BvhJoint, gni: int) -> None:
        mapping[bj.name] = gni
        for b_ch, g_ch in zip(bj.children, glb_skin_ch.get(gni, [])):
            _walk(b_ch, g_ch)

    # Skip a single-child BVH root (SOMA's translation-only 'Root' → 'Hips')
    bvh_start = bvh.root
    if len(bvh_start.children) == 1:
        bvh_start = bvh_start.children[0]

    _walk(bvh_start, glb_roots[0])
    return mapping


# ── BVH joint-name remapping (text-level, names only) ────────────────────────

def remap_bvh_joint_names(bvh_text: str, name_map: dict) -> str:
    """Return bvh_text with SOMA joint names replaced by Mixamo names."""
    import re

    def _sub(m: re.Match) -> str:
        keyword, orig = m.group(1), m.group(2)
        mapped = name_map.get(orig)
        return f"{keyword} {mapped if mapped is not None else orig}"

    return re.sub(r'\b(ROOT|JOINT)\s+(\S+)', _sub, bvh_text)


# ── GLB skeleton → single-frame BVH (bind pose) ──────────────────────────────

def export_glb_skeleton_to_bvh(glb_path: str, bvh_path: str) -> None:
    """
    Write a 1-frame BVH representing the UniRig skeleton bind pose.

    HIERARCHY: joint names (mixamorig: prefix stripped) with local offsets
    taken from the GLB node translations (metres → centimetres).
    MOTION: single frame, each joint at its bind-pose rotation (ZXY Euler).
    Root position is 0 0 0.

    This gives retargeting tools the exact joint layout UniRig produced for
    this character, with no animation applied.
    """
    import struct

    try:
        import pygltflib
    except ImportError:
        raise ImportError("pygltflib is required: pip install pygltflib")

    gltf = pygltflib.GLTF2().load(glb_path)
    if not gltf.skins:
        raise ValueError("GLB has no skin — run UniRig first")

    skin      = gltf.skins[0]
    joint_set = set(skin.joints or [])

    parent_of: dict[int, int] = {}
    for ni, node in enumerate(gltf.nodes):
        for ci in (node.children or []):
            parent_of[ci] = ni

    root_joints = [ni for ni in skin.joints if parent_of.get(ni) not in joint_set]

    def _offset_cm(ni: int) -> tuple:
        node = gltf.nodes[ni]
        if node.matrix is not None:
            m = np.array(node.matrix, dtype=np.float64).reshape(4, 4).T
            t = m[:3, 3] * 100.0
        else:
            t = np.array(node.translation or [0.0, 0.0, 0.0], dtype=np.float64) * 100.0
        return float(t[0]), float(t[1]), float(t[2])

    def _jname(ni: int) -> str:
        name = gltf.nodes[ni].name or f"Joint_{ni}"
        return name.removeprefix("mixamorig:").removeprefix("mixamorig")

    def _bind_euler_zxy(ni: int) -> tuple:
        r = gltf.nodes[ni].rotation
        if r is None:
            return 0.0, 0.0, 0.0
        x, y, z, w = float(r[0]), float(r[1]), float(r[2]), float(r[3])
        r20 = 2*(x*z - y*w)
        r21 = 2*(y*z + x*w)
        r22 = 1 - 2*(x*x + y*y)
        r01 = 2*(x*y - z*w)
        r11 = 1 - 2*(x*x + z*z)
        sx = max(-1.0, min(1.0, r21))
        ex = math.asin(sx)
        if abs(sx) < 0.9999:
            ey = math.atan2(-r20, r22)
            ez = math.atan2(-r01, r11)
        else:
            ey = 0.0
            ez = math.atan2(2*(x*y + z*w), 1 - 2*(y*y + z*z))
        return math.degrees(ez), math.degrees(ex), math.degrees(ey)

    lines: list[str] = ["HIERARCHY"]
    joint_order: list[int] = []

    def _write(ni: int, depth: int, is_root: bool) -> None:
        joint_order.append(ni)
        pad = "\t" * depth
        ox, oy, oz = _offset_cm(ni)
        kw = "ROOT" if is_root else "JOINT"
        lines.extend([
            f"{pad}{kw} {_jname(ni)}",
            f"{pad}{{",
            f"{pad}\tOFFSET {ox:.4f} {oy:.4f} {oz:.4f}",
        ])
        if is_root:
            lines.append(f"{pad}\tCHANNELS 6 Xposition Yposition Zposition Zrotation Xrotation Yrotation")
        else:
            lines.append(f"{pad}\tCHANNELS 3 Zrotation Xrotation Yrotation")
        ch_joints = [ci for ci in (gltf.nodes[ni].children or []) if ci in joint_set]
        if ch_joints:
            for ci in ch_joints:
                _write(ci, depth + 1, False)
        else:
            lines.extend([f"{pad}\tEnd Site", f"{pad}\t{{",
                          f"{pad}\t\tOFFSET 0.0000 0.0000 0.0000", f"{pad}\t}}"])
        lines.append(f"{pad}}}")

    for ri in root_joints:
        _write(ri, 0, True)

    lines.extend(["MOTION", "Frames: 1", "Frame Time: 0.033333"])

    vals: list[float] = []
    for i, ni in enumerate(joint_order):
        ez, ex, ey = _bind_euler_zxy(ni)
        if i == 0:
            vals += [0.0, 0.0, 0.0]
        vals += [ez, ex, ey]
    lines.append(" ".join(f"{v:.4f}" for v in vals))

    Path(bvh_path).write_text("\n".join(lines), encoding="utf-8")


# ── GLB animation → BVH export ────────────────────────────────────────────────

def export_glb_anim_to_bvh(glb_path: str, bvh_path: str) -> None:
    """
    Export the last animation from a skinned GLB as a BVH file.

    HIERARCHY: bone names (mixamorig: prefix stripped) and local offsets from
    the GLB bind pose, converted from metres to centimetres.
    MOTION: per-frame rotation data from the animation converted to ZXY Euler
    degrees.  Root position is zero for all frames (in-place animation).

    Joints with no animation channel use their bind-pose rotation for every
    frame so the skeleton stays in the correct rest orientation.
    """
    import struct

    try:
        import pygltflib
    except ImportError:
        raise ImportError("pygltflib is required: pip install pygltflib")

    gltf = pygltflib.GLTF2().load(glb_path)
    if not gltf.skins:
        raise ValueError("GLB has no skin")
    if not gltf.animations:
        raise ValueError("GLB has no animation — apply motion first")

    skin      = gltf.skins[0]
    anim      = gltf.animations[-1]
    joint_set = set(skin.joints or [])

    # Build parent map
    parent_of: dict[int, int] = {}
    for ni, node in enumerate(gltf.nodes):
        for ci in (node.children or []):
            parent_of[ci] = ni

    root_joints = [ni for ni in skin.joints if parent_of.get(ni) not in joint_set]

    def _offset_cm(ni: int) -> tuple:
        node = gltf.nodes[ni]
        if node.matrix is not None:
            m = np.array(node.matrix, dtype=np.float64).reshape(4, 4).T
            t = m[:3, 3] * 100.0
        else:
            t = np.array(node.translation or [0.0, 0.0, 0.0], dtype=np.float64) * 100.0
        return float(t[0]), float(t[1]), float(t[2])

    def _jname(ni: int) -> str:
        name = gltf.nodes[ni].name or f"Joint_{ni}"
        return name.removeprefix("mixamorig:").removeprefix("mixamorig")

    blob = gltf.binary_blob() or b""

    def _read_acc(idx: int) -> np.ndarray:
        acc = gltf.accessors[idx]
        bv  = gltf.bufferViews[acc.bufferView]
        off = (bv.byteOffset or 0) + (acc.byteOffset or 0)
        sizes = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}
        n = acc.count * sizes[acc.type]
        vals = struct.unpack_from(f"{n}f", blob, off)
        return np.array(vals, dtype=np.float32).reshape(acc.count, -1)

    # Map each animated node → quaternion array (T, 4)
    node_rot: dict[int, np.ndarray] = {}
    time_data: np.ndarray | None = None
    for ch in anim.channels:
        if ch.target.path == "rotation":
            s = anim.samplers[ch.sampler]
            node_rot[ch.target.node] = _read_acc(s.output)
            if time_data is None:
                time_data = _read_acc(s.input).flatten()

    if time_data is None or len(time_data) == 0:
        raise ValueError("Animation has no rotation channels")

    num_frames = int(len(time_data))
    frame_time = float(time_data[1] - time_data[0]) if num_frames > 1 else 1.0 / 30.0

    def _bind_q(ni: int) -> np.ndarray:
        r = gltf.nodes[ni].rotation
        return np.array(r if r is not None else [0.0, 0.0, 0.0, 1.0], dtype=np.float32)

    def _get_quats(ni: int) -> np.ndarray:
        if ni in node_rot:
            return node_rot[ni]
        return np.tile(_bind_q(ni), (num_frames, 1))

    def _quat_to_zxy(q: np.ndarray) -> tuple:
        x, y, z, w = float(q[0]), float(q[1]), float(q[2]), float(q[3])
        r20 = 2*(x*z - y*w)
        r21 = 2*(y*z + x*w)
        r22 = 1 - 2*(x*x + y*y)
        r01 = 2*(x*y - z*w)
        r11 = 1 - 2*(x*x + z*z)
        sx = max(-1.0, min(1.0, r21))
        ex = math.asin(sx)
        if abs(sx) < 0.9999:
            ey = math.atan2(-r20, r22)
            ez = math.atan2(-r01, r11)
        else:
            ey = 0.0
            ez = math.atan2(2*(x*y + z*w), 1 - 2*(y*y + z*z))
        return math.degrees(ez), math.degrees(ex), math.degrees(ey)

    # ── HIERARCHY ─────────────────────────────────────────────────────────────
    lines: list[str] = ["HIERARCHY"]
    joint_order: list[int] = []

    def _write(ni: int, depth: int, is_root: bool) -> None:
        joint_order.append(ni)
        pad  = "\t" * depth
        ox, oy, oz = _offset_cm(ni)
        kw   = "ROOT" if is_root else "JOINT"
        lines.extend([
            f"{pad}{kw} {_jname(ni)}",
            f"{pad}{{",
            f"{pad}\tOFFSET {ox:.4f} {oy:.4f} {oz:.4f}",
        ])
        if is_root:
            lines.append(f"{pad}\tCHANNELS 6 Xposition Yposition Zposition Zrotation Xrotation Yrotation")
        else:
            lines.append(f"{pad}\tCHANNELS 3 Zrotation Xrotation Yrotation")
        ch_joints = [ci for ci in (gltf.nodes[ni].children or []) if ci in joint_set]
        if ch_joints:
            for ci in ch_joints:
                _write(ci, depth + 1, False)
        else:
            lines.extend([f"{pad}\tEnd Site", f"{pad}\t{{",
                          f"{pad}\t\tOFFSET 0.0000 0.0000 0.0000", f"{pad}\t}}"])
        lines.append(f"{pad}}}")

    for ri in root_joints:
        _write(ri, 0, True)

    # ── MOTION ────────────────────────────────────────────────────────────────
    lines.extend(["MOTION", f"Frames: {num_frames}", f"Frame Time: {frame_time:.6f}"])

    quats_by_joint = {ni: _get_quats(ni) for ni in joint_order}

    for f in range(num_frames):
        vals: list[float] = []
        for i, ni in enumerate(joint_order):
            ez, ex, ey = _quat_to_zxy(quats_by_joint[ni][f])
            if i == 0:
                vals += [0.0, 0.0, 0.0]   # root Xposition Yposition Zposition (in-place)
            vals += [ez, ex, ey]
        lines.append(" ".join(f"{v:.4f}" for v in vals))

    Path(bvh_path).write_text("\n".join(lines), encoding="utf-8")


# ── Core apply logic ───────────────────────────────────────────────────────────

_MIXAMO_PREFIX = "mixamorig:"
_BVH_SCALE = 0.01            # BVH is typically in centimetres; GLB in metres
_ELEM_SIZES = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}


def apply_bvh_to_glb(
    glb_path: str,
    bvh_path: str,
    output_path: str,
    speed: float = 1.0,
    bone_name_map: dict | None = None,
) -> dict:
    """
    Bake a BVH animation onto a GLB armature and save to output_path.

    bone_name_map: optional dict translating BVH joint names to GLB bone names
      before the standard matching steps (e.g. SOMA → Mixamo).  Values of None
      mean the joint has no counterpart and is skipped.

    Bone matching strategy (in order):
      1. bone_name_map translation, then exact or 'mixamorig:' prefix lookup.
      2. Raw BVH name with exact or 'mixamorig:' prefix lookup.
      3. Positional fallback: normalise rest-pose positions of both
         skeletons and assign each BVH joint to the nearest GLB bone.

    Returns a dict with stats: frames, duration, bones_matched, bones_total.
    """
    try:
        import pygltflib
    except ImportError:
        raise ImportError(
            "pygltflib is required.  Install with: pip install pygltflib"
        )

    bvh = _BvhFile.parse(
        Path(bvh_path).read_text(encoding="utf-8", errors="replace")
    )
    if not bvh.joints or bvh.frames == 0:
        raise ValueError("BVH file is empty or has no motion data")

    gltf = pygltflib.GLTF2().load(glb_path)
    if not gltf.skins:
        raise ValueError("GLB has no skinned armature — run UniRig first")

    # name → index, restricted to skin joint nodes only.
    # Using all nodes risks matching mesh/armature nodes by name, which would
    # create animation channels on those nodes and make the whole mesh transform
    # as a rigid body instead of deforming through skinning.
    _joint_node_set: set[int] = {ni for skin in gltf.skins for ni in (skin.joints or [])}
    name_to_ni: dict[str, int] = {
        gltf.nodes[ni].name: ni
        for ni in _joint_node_set
        if gltf.nodes[ni].name
    }

    node_world_pos = _glb_bone_world_positions(gltf)

    # ── match BVH joints → GLB node indices ──────────────────────────────────
    joint_to_node: dict[str, int] = {}
    _name_excluded: set[str] = set()  # explicitly mapped to None → skip positional fallback

    # Detect whether GLB uses generic bone_i names (UniRig articulationxl).
    # For those, use the hierarchy walk — it's robust to any bone count and
    # doesn't rely on hardcoded name mappings.
    import re as _re
    _uses_bonei = any(_re.fullmatch(r"bone_\d+", n) for n in name_to_ni)

    if _uses_bonei:
        # Dynamic tree walk: match by parallel traversal order (no name lookup).
        joint_to_node = _match_bvh_to_glb_by_hierarchy(bvh, gltf)
        # Still honour explicit None exclusions from bone_name_map (e.g. Root,
        # Jaw, extra finger joints) so they don't get position-matched later.
        if bone_name_map:
            for j in bvh.joints:
                if j.name in bone_name_map and bone_name_map[j.name] is None:
                    _name_excluded.add(j.name)
                    joint_to_node.pop(j.name, None)
        print(f"[bvh] hierarchy walk matched {len(joint_to_node)} joints")
    else:
        # Name-based matching for Mixamo-style rigs.
        for j in bvh.joints:
            mapped: str | None = bone_name_map.get(j.name) if bone_name_map else None
            if bone_name_map and j.name in bone_name_map and mapped is None:
                _name_excluded.add(j.name)
                continue  # explicitly unmapped
            for candidate in ([mapped, j.name] if mapped else [j.name]):
                if candidate in name_to_ni:
                    joint_to_node[j.name] = name_to_ni[candidate]
                    break
                if (_MIXAMO_PREFIX + candidate) in name_to_ni:
                    joint_to_node[j.name] = name_to_ni[_MIXAMO_PREFIX + candidate]
                    break

    # Positional fallback for any still-unmatched joints.
    # Exclude joints that were explicitly mapped to None — they have no GLB
    # equivalent and would be position-matched to wrong bones, causing distortion.
    unmatched_bvh   = [j for j in bvh.joints
                       if j.name not in joint_to_node and j.name not in _name_excluded]
    used_nodes      = set(joint_to_node.values())
    unmatched_nodes = [(ni, pos) for ni, pos in node_world_pos.items()
                       if ni not in used_nodes]

    if unmatched_bvh and unmatched_nodes:
        bvh_pts  = np.array([j.world_pos for j in unmatched_bvh], dtype=np.float64)
        node_pts = np.array([pos for _, pos in unmatched_nodes],   dtype=np.float64)

        def _norm(pts: np.ndarray) -> np.ndarray:
            c = pts.mean(axis=0)
            s = np.linalg.norm(pts - c, axis=1).max() or 1.0
            return (pts - c) / s

        bn     = _norm(bvh_pts)
        nn_arr = _norm(node_pts)

        # Greedy bijective nearest-neighbour: each GLB bone assigned at most once.
        # Without this, multiple BVH joints map to the same bone → conflicting
        # GLTF channels (undefined behaviour — usually the root bone "wins" and
        # the whole mesh moves as a rigid block).
        bvh_used  = [False] * len(unmatched_bvh)
        node_used = [False] * len(unmatched_nodes)
        for _ in range(min(len(unmatched_bvh), len(unmatched_nodes))):
            best_bi, best_ni, best_d = -1, -1, float("inf")
            for bi in range(len(unmatched_bvh)):
                if bvh_used[bi]:
                    continue
                for ni in range(len(unmatched_nodes)):
                    if node_used[ni]:
                        continue
                    d = float(np.linalg.norm(nn_arr[ni] - bn[bi]))
                    if d < best_d:
                        best_d, best_bi, best_ni = d, bi, ni
            if best_bi < 0:
                break
            joint_to_node[unmatched_bvh[best_bi].name] = unmatched_nodes[best_ni][0]
            bvh_used[best_bi]  = True
            node_used[best_ni] = True

    matched = len(joint_to_node)
    if matched == 0:
        raise ValueError("No BVH joints could be matched to GLB bones")

    # Log full match table so mismatches are visible in the console.
    _glb_name = {ni: (gltf.nodes[ni].name or f"node_{ni}") for ni in range(len(gltf.nodes))}
    for _jname, _ni in sorted(joint_to_node.items()):
        print(f"  [BVH match] {_jname!r:30s} → {_glb_name[_ni]!r}")
    _unmatched_names = [j.name for j in bvh.joints
                        if j.name not in joint_to_node and j.name not in _name_excluded]
    if _unmatched_names:
        print(f"  [BVH no-match] {_unmatched_names}")

    # ── build animation binary data ───────────────────────────────────────────
    num_frames  = bvh.frames
    frame_time  = bvh.frame_time / max(speed, 0.01)
    times       = np.arange(num_frames, dtype=np.float32) * frame_time

    blob    = bytearray(gltf.binary_blob() or b"")
    buf_idx = 0
    if not gltf.buffers:
        gltf.buffers.append(pygltflib.Buffer(byteLength=0))

    def _add(data: np.ndarray, acc_type: str, extra: dict | None = None) -> int:
        while len(blob) % 4:
            blob.append(0)
        bv_off = len(blob)
        raw = data.tobytes()
        blob.extend(raw)
        bv_i = len(gltf.bufferViews)
        gltf.bufferViews.append(pygltflib.BufferView(
            buffer=buf_idx, byteOffset=bv_off, byteLength=len(raw)))
        count = data.size // _ELEM_SIZES.get(acc_type, 1)
        kw = dict(bufferView=bv_i, byteOffset=0,
                  componentType=pygltflib.FLOAT,
                  count=count, type=acc_type)
        if extra:
            kw.update(extra)
        acc_i = len(gltf.accessors)
        gltf.accessors.append(pygltflib.Accessor(**kw))
        return acc_i

    time_acc = _add(
        times, pygltflib.SCALAR,
        {"max": [float(times[-1])], "min": [0.0]},
    )

    anim_channels: list = []
    anim_samplers: list = []
    _trans_nodes: set[int] = set()  # GLB nodes that already have a translation channel

    for j in bvh.joints:
        ni = joint_to_node.get(j.name)
        if ni is None:
            continue

        local_len = len(j.channels)
        off       = j.channel_offset

        # Rotation — apply BVH frames as deltas from the BVH T-pose (frame 0),
        # composed on top of the GLB bind-pose rotation.
        #
        # Bones like the legs have large bind-pose rotations in the GLB
        # (~172° for LeftLeg).  Writing raw BVH rotations would replace that
        # with near-identity, flipping the limb.  The correct formula is:
        #   final_q = rest_q_gltf * quat_conj(tpose_q_bvh) * frame_q_bvh
        # At T-pose (frame 0) delta = identity → final_q = rest_q_gltf ✓
        has_rot = any("rotation" in c.lower() for c in j.channels)
        if has_rot:
            raw_rq = gltf.nodes[ni].rotation
            rest_q  = list(raw_rq) if raw_rq is not None else [0., 0., 0., 1.]
            tpose_q = _bvh_rot_to_quat(j.channels, bvh.data[0, off: off + local_len])
            tpose_q_inv = _qconj(tpose_q)

            quats = np.zeros((num_frames, 4), dtype=np.float32)
            for f in range(num_frames):
                row = bvh.data[f, off: off + local_len]
                q = _bvh_rot_to_quat(j.channels, row)
                quats[f] = _qmul(rest_q, _qmul(tpose_q_inv, q))

            # Ensure quaternion sign continuity so LINEAR interpolation always
            # takes the short arc (q and -q are the same rotation but opposite
            # hemispheres — without this, the sampler flips/jerks at crossings).
            for f in range(1, num_frames):
                if float(np.dot(quats[f], quats[f - 1])) < 0.0:
                    quats[f] = -quats[f]

            rot_acc = _add(quats, pygltflib.VEC4)
            si = len(anim_samplers)
            anim_samplers.append(pygltflib.AnimationSampler(
                input=time_acc, output=rot_acc, interpolation="LINEAR"))
            anim_channels.append(pygltflib.AnimationChannel(
                sampler=si,
                target=pygltflib.AnimationChannelTarget(node=ni, path="rotation")))

        # Hip vertical bob (Y only) — keeps the character in-place while
        # preserving the natural pelvis rise/fall that makes walks smooth.
        # X/Z locomotion is still dropped so the character stays at the origin.
        # Guard against duplicate translation channels (e.g. G1 BVH where Hips
        # carries its own Yposition in addition to Root).
        has_ypos = any(c.lower() == "yposition" for c in j.channels)
        if has_ypos and ni not in _trans_nodes:
            y_idx = next(i for i, c in enumerate(j.channels) if c.lower() == "yposition")
            y_vals = bvh.data[:, off + y_idx].astype(np.float32)
            y_delta = (y_vals - float(y_vals[0])) * _BVH_SCALE  # relative, cm→m

            rest_t  = gltf.nodes[ni].translation or [0.0, 0.0, 0.0]
            translations = np.zeros((num_frames, 3), dtype=np.float32)
            translations[:, 0] = float(rest_t[0])
            translations[:, 1] = float(rest_t[1]) + y_delta
            translations[:, 2] = float(rest_t[2])

            trans_acc = _add(translations, pygltflib.VEC3)
            si = len(anim_samplers)
            anim_samplers.append(pygltflib.AnimationSampler(
                input=time_acc, output=trans_acc, interpolation="LINEAR"))
            anim_channels.append(pygltflib.AnimationChannel(
                sampler=si,
                target=pygltflib.AnimationChannelTarget(node=ni, path="translation")))
            _trans_nodes.add(ni)

    # SOMA BVH: Root is a single-child wrapper (skipped by hierarchy walk) but
    # carries the Yposition data.  Hips (Root's only child) is matched but has no
    # position channels of its own → apply Root's Yposition to the Hips GLB node.
    _bvh_root = bvh.root
    _root_skipped = (
        len(_bvh_root.children) == 1
        and _bvh_root.name not in joint_to_node
        and any(c.lower() == "yposition" for c in _bvh_root.channels)
    )
    if _root_skipped:
        _hip_name = _bvh_root.children[0].name
        _hip_ni   = joint_to_node.get(_hip_name)
        if _hip_ni is not None and _hip_ni not in _trans_nodes:
            _r_off   = _bvh_root.channel_offset
            _y_idx   = next(i for i, c in enumerate(_bvh_root.channels)
                            if c.lower() == "yposition")
            _y_vals  = bvh.data[:, _r_off + _y_idx].astype(np.float32)
            _y_delta = (_y_vals - float(_y_vals[0])) * _BVH_SCALE
            _rest_t  = gltf.nodes[_hip_ni].translation or [0.0, 0.0, 0.0]
            _trans   = np.zeros((num_frames, 3), dtype=np.float32)
            _trans[:, 0] = float(_rest_t[0])
            _trans[:, 1] = float(_rest_t[1]) + _y_delta
            _trans[:, 2] = float(_rest_t[2])
            _ta = _add(_trans, pygltflib.VEC3)
            _si = len(anim_samplers)
            anim_samplers.append(pygltflib.AnimationSampler(
                input=time_acc, output=_ta, interpolation="LINEAR"))
            anim_channels.append(pygltflib.AnimationChannel(
                sampler=_si,
                target=pygltflib.AnimationChannelTarget(node=_hip_ni, path="translation")))
            _trans_nodes.add(_hip_ni)
            print(f"[bvh] applied Root Yposition → {gltf.nodes[_hip_ni].name!r} (SOMA path)")

    if not anim_channels:
        raise ValueError("No animation channels created — check BVH joint names or GLB skeleton")

    gltf.animations.append(pygltflib.Animation(
        name="bvh_motion",
        channels=anim_channels,
        samplers=anim_samplers,
    ))

    gltf.buffers[0].byteLength = len(blob)
    gltf.set_binary_blob(bytes(blob))
    gltf.save(output_path)

    return {
        "frames":        num_frames,
        "duration":      round(num_frames * frame_time, 2),
        "bones_matched": matched,
        "bones_total":   len(bvh.joints),
    }


# ── Procedural BVH presets (no download, no login) ────────────────────────────

def _deg(r: float) -> float:
    return math.degrees(r)


def generate_preset_bvh(preset: str, fps: int = 30, cycles: int = 2) -> str:
    """
    Generate a Mixamo-compatible BVH string for common motions.
    Returns the BVH text ready to be written to a file or parsed directly.

    Presets: 'walk', 'run', 'idle', 'wave'
    """
    # Full Mixamo body skeleton (22 joints)
    # offsets are approximate scaled values (Y-up, cm)
    SKEL = [
        # (name, parent_idx, offset_xyz)
        ("Hips",            -1, ( 0.00, 94.00,  0.00)),
        ("Spine",            0, ( 0.00, 10.40,  0.00)),
        ("Spine1",           1, ( 0.00,  9.80,  0.00)),
        ("Spine2",           2, ( 0.00,  9.40,  0.00)),
        ("Neck",             3, ( 0.00, 14.50,  0.00)),
        ("Head",             4, ( 0.00,  7.00,  0.00)),
        ("LeftShoulder",     3, ( 4.30, 10.00,  0.00)),
        ("LeftArm",          6, ( 9.50,  0.00,  0.00)),
        ("LeftForeArm",      7, (24.00,  0.00,  0.00)),
        ("LeftHand",         8, (24.00,  0.00,  0.00)),
        ("RightShoulder",    3, (-4.30, 10.00,  0.00)),
        ("RightArm",        10, (-9.50,  0.00,  0.00)),
        ("RightForeArm",    11, (-24.00, 0.00,  0.00)),
        ("RightHand",       12, (-24.00, 0.00,  0.00)),
        ("LeftUpLeg",        0, ( 8.00, -3.00,  0.00)),
        ("LeftLeg",         14, ( 0.00,-43.00,  0.00)),
        ("LeftFoot",        15, ( 0.00,-40.00,  0.00)),
        ("LeftToeBase",     16, ( 0.00, -8.00, 14.00)),
        ("RightUpLeg",       0, (-8.00, -3.00,  0.00)),
        ("RightLeg",        18, ( 0.00,-43.00,  0.00)),
        ("RightFoot",       19, ( 0.00,-40.00,  0.00)),
        ("RightToeBase",    20, ( 0.00, -8.00, 14.00)),
    ]

    n_joints = len(SKEL)
    n_frames = int(fps * cycles * {
        "walk": 1.0, "run": 0.6, "idle": 2.0, "wave": 1.5,
    }.get(preset, 1.0))
    n_frames = max(n_frames, fps)
    frame_time = 1.0 / fps

    # ── per-joint, per-frame Euler angles (Z, X, Y) in degrees ──────────────
    #    indexed as [joint_idx, frame, axis]  axis: 0=Z  1=X  2=Y
    angles = np.zeros((n_joints, n_frames, 3), dtype=np.float64)
    t = np.linspace(0, 2 * math.pi * cycles, n_frames, endpoint=False)

    if preset == "walk":
        freq = 2.0  # two steps per cycle
        amp_leg, amp_arm = 35.0, 22.0
        # Hip bob
        angles[0, :, 1] = _deg(0.015) * np.sin(freq * t)        # slight roll
        # Spine forward lean
        angles[1, :, 1] = 5.0
        # Left leg swing (X = forward/back)
        angles[14, :, 1] = amp_leg * np.sin(freq * t)
        angles[15, :, 1] = -amp_leg * 0.6 * (np.sin(freq * t) - 1) * 0.5  # knee bend
        angles[16, :, 1] = amp_leg * 0.25 * np.sin(freq * t + 0.4)         # ankle
        # Right leg (opposite phase)
        angles[18, :, 1] = amp_leg * np.sin(freq * t + math.pi)
        angles[19, :, 1] = -amp_leg * 0.6 * (np.sin(freq * t + math.pi) - 1) * 0.5
        angles[20, :, 1] = amp_leg * 0.25 * np.sin(freq * t + math.pi + 0.4)
        # Arm swing (opposite to legs)
        angles[7,  :, 1] = amp_arm * np.sin(freq * t + math.pi)   # left arm
        angles[11, :, 1] = amp_arm * np.sin(freq * t)              # right arm

    elif preset == "run":
        freq = 2.5
        amp_leg, amp_arm = 55.0, 40.0
        angles[0, :, 1] = _deg(0.025) * np.sin(freq * t)
        angles[1, :, 1] = 12.0
        angles[14, :, 1] = amp_leg * np.sin(freq * t)
        angles[15, :, 1] = -amp_leg * 0.7 * (np.sin(freq * t) - 1) * 0.5
        angles[16, :, 1] = amp_leg * 0.3 * np.sin(freq * t + 0.5)
        angles[18, :, 1] = amp_leg * np.sin(freq * t + math.pi)
        angles[19, :, 1] = -amp_leg * 0.7 * (np.sin(freq * t + math.pi) - 1) * 0.5
        angles[20, :, 1] = amp_leg * 0.3 * np.sin(freq * t + math.pi + 0.5)
        angles[7,  :, 1] = amp_arm * np.sin(freq * t + math.pi)
        angles[11, :, 1] = amp_arm * np.sin(freq * t)
        # elbow bend during run
        angles[8,  :, 1] = -30 + 20 * np.sin(freq * t + math.pi)
        angles[12, :, 1] = -30 + 20 * np.sin(freq * t)

    elif preset == "idle":
        # gentle breathing + slight sway
        angles[1, :, 1] =  1.5 * np.sin(t * 0.5)
        angles[2, :, 1] =  1.0 * np.sin(t * 0.5)
        angles[3, :, 1] = -0.8 * np.sin(t * 0.5)
        angles[0, :, 0] =  0.8 * np.sin(t * 0.7)   # hip sway Z

    elif preset == "wave":
        # Right arm raises and waves; rest idle
        raise_phase = np.clip(t / (2 * math.pi), 0, 1)
        wave = np.sin(t * 3) * 20 * raise_phase
        angles[10, :, 2] = -60 * raise_phase          # right shoulder Z (raise)
        angles[10, :, 1] =  20 * raise_phase           # shoulder Y (forward)
        angles[11, :, 1] = -40 * raise_phase           # right arm
        angles[12, :, 2] = wave                         # forearm wave
        # mild idle sway for non-waving side
        angles[1, :, 1] = 1.0 * np.sin(t * 0.5)

    # ── build BVH text ──────────────────────────────────────────────────────
    lines: list[str] = ["HIERARCHY"]
    depths = [0] * n_joints

    # Compute depths
    for i, (name, parent, _) in enumerate(SKEL):
        depths[i] = 0 if parent < 0 else depths[parent] + 1

    def _ind(i: int) -> str:
        return "  " * depths[i]

    # Build hierarchy
    written = [False] * n_joints

    def _write_joint(idx: int) -> None:
        name, parent, (ox, oy, oz) = SKEL[idx]
        ind = _ind(idx)
        keyword = "ROOT" if parent < 0 else "JOINT"
        lines.append(f"{ind}{keyword} {name}")
        lines.append(f"{ind}{{")
        lines.append(f"{ind}  OFFSET {ox:.4f} {oy:.4f} {oz:.4f}")
        if parent < 0:
            lines.append(f"{ind}  CHANNELS 6 Xposition Yposition Zposition Zrotation Xrotation Yrotation")
        else:
            lines.append(f"{ind}  CHANNELS 3 Zrotation Xrotation Yrotation")
        written[idx] = True
        children = [c for c, (_, p, _) in enumerate(SKEL) if p == idx]
        for c in children:
            _write_joint(c)
        lines.append(f"{ind}  End Site")
        lines.append(f"{ind}  {{")
        lines.append(f"{ind}    OFFSET 0 0 0")
        lines.append(f"{ind}  }}")
        lines.append(f"{ind}}}")

    _write_joint(0)  # root

    # Motion section
    # Total channels: root=6, others=3
    lines.append("MOTION")
    lines.append(f"Frames: {n_frames}")
    lines.append(f"Frame Time: {frame_time:.6f}")

    for f in range(n_frames):
        row: list[float] = []
        for idx, (name, parent, _) in enumerate(SKEL):
            if parent < 0:
                row += [0.0, 94.0, 0.0]   # Xpos Ypos Zpos (static root position)
            row += [
                float(angles[idx, f, 0]),  # Zrotation
                float(angles[idx, f, 1]),  # Xrotation
                float(angles[idx, f, 2]),  # Yrotation
            ]
        lines.append("  ".join(f"{v:.4f}" for v in row))

    return "\n".join(lines)


def save_preset_bvh(preset: str, fps: int = 30, cycles: int = 2) -> str:
    """Generate preset BVH and save to a temp file. Returns the file path."""
    text = generate_preset_bvh(preset, fps=fps, cycles=cycles)
    tmp = tempfile.NamedTemporaryFile(
        suffix=".bvh", delete=False, prefix=f"preset_{preset}_",
        mode="w", encoding="utf-8")
    tmp.write(text)
    tmp.close()
    return tmp.name


# ── Worker thread ──────────────────────────────────────────────────────────────

class _BvhWorker(QThread):
    log  = Signal(str)
    done = Signal(str)
    fail = Signal(str)

    def __init__(self, glb: str, bvh: str, speed: float):
        super().__init__()
        self._glb   = glb
        self._bvh   = bvh
        self._speed = speed

    @metrics.timed("bvh.retarget", attrs=("_speed",))
    def run(self):
        try:
            out = tempfile.NamedTemporaryFile(
                suffix=".glb", delete=False, prefix="bvh_anim_")
            out.close()

            self.log.emit(f"Parsing {Path(self._bvh).name} …")
            stats = apply_bvh_to_glb(
                self._glb, self._bvh, out.name, speed=self._speed)

            self.log.emit(
                f"Done — {stats['frames']} frames  "
                f"{stats['duration']:.1f}s  "
                f"({stats['bones_matched']}/{stats['bones_total']} bones matched)"
            )
            self.done.emit(out.name)
        except Exception as exc:
            self.fail.emit(str(exc))


# ── Widget ─────────────────────────────────────────────────────────────────────

class BvhWidget(QWidget):
    anim_done  = Signal(str)
    model_ready = Signal(str)

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # ── Preset row ────────────────────────────────────────────────────────
        preset_lbl = QLabel("Built-in preset (no account needed):")
        preset_lbl.setStyleSheet("color:#8090b0;font-size:10px;")
        layout.addWidget(preset_lbl)

        preset_row = QHBoxLayout()
        self._preset = QComboBox()
        self._preset.addItems(["walk", "run", "idle", "wave"])
        preset_row.addWidget(self._preset, 1)
        self._preset_btn = QPushButton("▶ Use Preset")
        self._preset_btn.setFixedHeight(26)
        preset_row.addWidget(self._preset_btn)
        layout.addLayout(preset_row)

        # divider label
        or_lbl = QLabel("── or load your own BVH file ──")
        or_lbl.setStyleSheet("color:#3a3c42;font-size:9px;")
        or_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(or_lbl)

        # ── BVH file picker ───────────────────────────────────────────────────
        bvh_row = QHBoxLayout()
        self._bvh_label = QLabel("not selected")
        self._bvh_label.setStyleSheet("color:#6b6d75;font-size:10px;")
        self._bvh_label.setWordWrap(True)
        bvh_row.addWidget(self._bvh_label, 1)
        self._bvh_btn = QPushButton("📂")
        self._bvh_btn.setFixedWidth(36)
        bvh_row.addWidget(self._bvh_btn)
        layout.addLayout(bvh_row)

        # ── Speed ─────────────────────────────────────────────────────────────
        sp_row = QHBoxLayout()
        sp_row.addWidget(QLabel("Speed:"))
        self._speed = QDoubleSpinBox()
        self._speed.setRange(0.1, 10.0)
        self._speed.setSingleStep(0.25)
        self._speed.setValue(1.0)
        self._speed.setSuffix("×")
        sp_row.addWidget(self._speed, 1)
        layout.addLayout(sp_row)

        # ── Apply button (manual BVH file) ────────────────────────────────────
        self._btn = QPushButton("▶ Apply BVH File")
        self._btn.setObjectName("generateBtn")
        self._btn.setMinimumHeight(32)
        layout.addWidget(self._btn)

        self._bar = QProgressBar()
        self._bar.setRange(0, 0)
        self._bar.setVisible(False)
        layout.addWidget(self._bar)

        self._status = QLabel("")
        self._status.setStyleSheet("color:#6b6d75;font-size:10px;")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setFixedHeight(60)
        self._log.setVisible(False)
        self._log.setStyleSheet(
            "background:#191a1d80;color:#6b6d75;font-size:9px;border:none;")
        layout.addWidget(self._log)

        # No Save button here: writing is the Write node's job now, so a
        # mesh leaves by its output port. See ui/nodes/write_node.py.

        self._glb_in   = ""
        self._bvh_path = ""
        self._workers: list[QThread] = []

        self._preset_btn.clicked.connect(self._run_preset)
        self._bvh_btn.clicked.connect(self._pick_bvh)
        self._btn.clicked.connect(self._run)

    # ── helpers ───────────────────────────────────────────────────────────────

    def set_glb_in(self, path: str):
        if not path:
            return
        from PySide6.QtCore import QUrl
        u = QUrl(path)
        self._glb_in = u.toLocalFile() if u.isLocalFile() else path

    def _run_preset(self):
        if not self._glb_in:
            self._status.setText("No rigged GLB connected — wire a UniRig output first.")
            return
        preset = self._preset.currentText()
        self._status.setText(f"Generating {preset} cycle…")
        bvh_path = save_preset_bvh(preset)
        self._bvh_path = bvh_path
        self._bvh_label.setText(f"[preset: {preset}]")
        self._bvh_label.setStyleSheet("color:#6fbf73;font-size:10px;")
        self._run()

    def _pick_bvh(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select BVH file", "",
            "BVH files (*.bvh);;All files (*)")
        if path:
            self._bvh_path = path
            self._bvh_label.setText(Path(path).name)
            self._bvh_label.setStyleSheet("color:#e6e7ea;font-size:10px;")

    def _append_log(self, msg: str):
        self._log.append(msg)

    # ── run ───────────────────────────────────────────────────────────────────

    def _run(self):
        if not self._glb_in:
            self._status.setText("No rigged GLB connected — wire a UniRig output first.")
            return
        if not self._bvh_path:
            self._status.setText("Select a BVH file first.")
            return
        if not Path(self._glb_in).exists():
            self._status.setText(f"GLB not found: {self._glb_in}")
            return

        worker = _BvhWorker(
            glb=self._glb_in,
            bvh=self._bvh_path,
            speed=self._speed.value(),
        )
        self._workers.append(worker)
        _Q = Qt.ConnectionType.QueuedConnection
        worker.log.connect(self._append_log, _Q)
        worker.done.connect(self._on_done, _Q)
        worker.fail.connect(self._on_fail, _Q)
        worker.finished.connect(
            lambda w=worker: self._workers.remove(w) if w in self._workers else None,
            _Q)

        self._btn.setEnabled(False)
        self._bar.setVisible(True)
        self._log.setVisible(True)
        self._log.clear()
        self._status.setText("Applying motion…")
        worker.start()

    def _on_done(self, path: str):
        self._btn.setEnabled(True)
        self._bar.setVisible(False)
        self._status.setText(f"Done: {Path(path).name}")
        self.anim_done.emit(path)
        from PySide6.QtCore import QUrl
        url = QUrl.fromLocalFile(path).toString() if Path(path).exists() else path
        self.model_ready.emit(url)

    def _on_fail(self, err: str):
        self._btn.setEnabled(True)
        self._bar.setVisible(False)
        self._status.setText(f"Error: {err[:120]}")


# ── Node ───────────────────────────────────────────────────────────────────────

class BvhNode(Node):
    W = 300

    def __init__(self):
        super().__init__("Apply BVH", "#2a1a4a")

        self._widget = BvhWidget()
        self.set_content(self._widget)

        self.port_glb_in   = self.add_input("rigged_glb")
        self.port_anim_out = self.add_output("animated_glb")

        self.port_glb_in.on_value_changed = self._widget.set_glb_in
        self._widget.anim_done.connect(self.port_anim_out.set_value)
        # model_ready is the window's to connect — MainWindow._wire_to_window
        # sends it to the results window. It used to scan the scene for a
        # ViewerNode, which no longer exists, so the animated mesh went nowhere.
