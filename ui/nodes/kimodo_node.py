"""KIMODO motion node — generate motion from text prompts via NVIDIA KIMODO API."""
from __future__ import annotations
import os
import tempfile
from pathlib import Path


from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QTextEdit, QDoubleSpinBox, QSpinBox,
    QProgressBar, QPlainTextEdit, QCheckBox,
    QLineEdit, QComboBox,
)
from PySide6.QtCore import Qt, QThread, Signal

from ui.node import Node
from services import metrics


# ── SOMA 77-joint → Mixamo name map ───────────────────────────────────────────
# Joint names in index order, sourced directly from
# kimodo.skeleton.definitions.SOMASkeleton77.bone_order_names_with_parents.

_SOMA_JOINT_NAMES: list[str] = [
    # 0-10  body core + head
    "Hips", "Spine1", "Spine2", "Chest", "Neck1", "Neck2", "Head", "HeadEnd",
    "Jaw", "LeftEye", "RightEye",
    # 11-38  left arm + full hand
    "LeftShoulder", "LeftArm", "LeftForeArm", "LeftHand",
    "LeftHandThumb1",  "LeftHandThumb2",  "LeftHandThumb3",  "LeftHandThumbEnd",
    "LeftHandIndex1",  "LeftHandIndex2",  "LeftHandIndex3",  "LeftHandIndex4",  "LeftHandIndexEnd",
    "LeftHandMiddle1", "LeftHandMiddle2", "LeftHandMiddle3", "LeftHandMiddle4", "LeftHandMiddleEnd",
    "LeftHandRing1",   "LeftHandRing2",   "LeftHandRing3",   "LeftHandRing4",   "LeftHandRingEnd",
    "LeftHandPinky1",  "LeftHandPinky2",  "LeftHandPinky3",  "LeftHandPinky4",  "LeftHandPinkyEnd",
    # 39-66  right arm + full hand
    "RightShoulder", "RightArm", "RightForeArm", "RightHand",
    "RightHandThumb1",  "RightHandThumb2",  "RightHandThumb3",  "RightHandThumbEnd",
    "RightHandIndex1",  "RightHandIndex2",  "RightHandIndex3",  "RightHandIndex4",  "RightHandIndexEnd",
    "RightHandMiddle1", "RightHandMiddle2", "RightHandMiddle3", "RightHandMiddle4", "RightHandMiddleEnd",
    "RightHandRing1",   "RightHandRing2",   "RightHandRing3",   "RightHandRing4",   "RightHandRingEnd",
    "RightHandPinky1",  "RightHandPinky2",  "RightHandPinky3",  "RightHandPinky4",  "RightHandPinkyEnd",
    # 67-76  legs
    "LeftLeg", "LeftShin", "LeftFoot", "LeftToeBase", "LeftToeEnd",
    "RightLeg", "RightShin", "RightFoot", "RightToeBase", "RightToeEnd",
]
assert len(_SOMA_JOINT_NAMES) == 77, "SOMA joint list must have exactly 77 entries"

# Maps SOMA joint name → Mixamo bone name (None = no Mixamo equivalent).
# Key naming notes:
#   SOMA "LeftLeg"  = upper thigh  → Mixamo "LeftUpLeg"
#   SOMA "LeftShin" = lower leg    → Mixamo "LeftLeg"
#   SOMA has 4 finger joints + End; Mixamo has 3 — joints 4 / End are dropped.
#   SOMA Spine1/Spine2/Chest      → Mixamo Spine/Spine1/Spine2
#   SOMA Neck1+Neck2              → Mixamo Neck (only Neck1 mapped; Neck2 dropped)
_SOMA_TO_MIXAMO: dict[str, str | None] = {
    "Root":              None,  # translation-only root — no Mixamo equivalent
    "Hips":              "Hips",
    "Spine1":            "Spine",
    "Spine2":            "Spine1",
    "Chest":             "Spine2",
    "Neck1":             "Neck",
    "Neck2":             None,
    "Head":              "Head",
    "HeadEnd":           None,
    "Jaw":               None,
    "LeftEye":           None,
    "RightEye":          None,
    # left arm
    "LeftShoulder":      "LeftShoulder",
    "LeftArm":           "LeftArm",
    "LeftForeArm":       "LeftForeArm",
    "LeftHand":          "LeftHand",
    # left thumb (3 joints)
    "LeftHandThumb1":    "LeftHandThumb1",
    "LeftHandThumb2":    "LeftHandThumb2",
    "LeftHandThumb3":    "LeftHandThumb3",
    "LeftHandThumbEnd":  None,
    # left index
    "LeftHandIndex1":    "LeftHandIndex1",
    "LeftHandIndex2":    "LeftHandIndex2",
    "LeftHandIndex3":    "LeftHandIndex3",
    "LeftHandIndex4":    None,
    "LeftHandIndexEnd":  None,
    # left middle
    "LeftHandMiddle1":   "LeftHandMiddle1",
    "LeftHandMiddle2":   "LeftHandMiddle2",
    "LeftHandMiddle3":   "LeftHandMiddle3",
    "LeftHandMiddle4":   None,
    "LeftHandMiddleEnd": None,
    # left ring
    "LeftHandRing1":     "LeftHandRing1",
    "LeftHandRing2":     "LeftHandRing2",
    "LeftHandRing3":     "LeftHandRing3",
    "LeftHandRing4":     None,
    "LeftHandRingEnd":   None,
    # left pinky
    "LeftHandPinky1":    "LeftHandPinky1",
    "LeftHandPinky2":    "LeftHandPinky2",
    "LeftHandPinky3":    "LeftHandPinky3",
    "LeftHandPinky4":    None,
    "LeftHandPinkyEnd":  None,
    # right arm
    "RightShoulder":     "RightShoulder",
    "RightArm":          "RightArm",
    "RightForeArm":      "RightForeArm",
    "RightHand":         "RightHand",
    # right thumb
    "RightHandThumb1":   "RightHandThumb1",
    "RightHandThumb2":   "RightHandThumb2",
    "RightHandThumb3":   "RightHandThumb3",
    "RightHandThumbEnd": None,
    # right index
    "RightHandIndex1":   "RightHandIndex1",
    "RightHandIndex2":   "RightHandIndex2",
    "RightHandIndex3":   "RightHandIndex3",
    "RightHandIndex4":   None,
    "RightHandIndexEnd": None,
    # right middle
    "RightHandMiddle1":  "RightHandMiddle1",
    "RightHandMiddle2":  "RightHandMiddle2",
    "RightHandMiddle3":  "RightHandMiddle3",
    "RightHandMiddle4":  None,
    "RightHandMiddleEnd": None,
    # right ring
    "RightHandRing1":    "RightHandRing1",
    "RightHandRing2":    "RightHandRing2",
    "RightHandRing3":    "RightHandRing3",
    "RightHandRing4":    None,
    "RightHandRingEnd":  None,
    # right pinky
    "RightHandPinky1":   "RightHandPinky1",
    "RightHandPinky2":   "RightHandPinky2",
    "RightHandPinky3":   "RightHandPinky3",
    "RightHandPinky4":   None,
    "RightHandPinkyEnd": None,
    # legs — SOMA "LeftLeg" = thigh, "LeftShin" = lower leg
    "LeftLeg":           "LeftUpLeg",
    "LeftShin":          "LeftLeg",
    "LeftFoot":          "LeftFoot",
    "LeftToeBase":       "LeftToeBase",
    "LeftToeEnd":        None,
    "RightLeg":          "RightUpLeg",
    "RightShin":         "RightLeg",
    "RightFoot":         "RightFoot",
    "RightToeBase":      "RightToeBase",
    "RightToeEnd":       None,
}


# Maps SOMA joint name → UniRig articulationxl bone_i name (None = no equivalent).
# Derived from rig_mapping_check.blend: Hips→bone_0, hierarchy-walk X-sorted.
# Left hand: Thumb→bone_10 chain, Pinky→bone_13 chain (only 2 of 5 fingers).
# Right hand: Index→bone_23 chain, Middle→bone_20 chain (only 2 of 5 fingers).
_SOMA_TO_BONEI: dict[str, str | None] = {
    "Root":               None,
    "Hips":               "bone_0",
    "Spine1":             "bone_1",
    "Spine2":             "bone_2",
    "Chest":              "bone_3",
    "Neck1":              "bone_4",
    "Neck2":              None,
    "Head":               "bone_5",
    "HeadEnd":            None,
    "Jaw":                None,
    "LeftEye":            None,
    "RightEye":           None,
    # left arm
    "LeftShoulder":       "bone_6",
    "LeftArm":            "bone_7",
    "LeftForeArm":        "bone_8",
    "LeftHand":           "bone_9",
    # left thumb (bone_10 chain)
    "LeftHandThumb1":     "bone_10",
    "LeftHandThumb2":     "bone_11",
    "LeftHandThumb3":     "bone_12",
    "LeftHandThumbEnd":   None,
    # left index — no bone_i equivalent
    "LeftHandIndex1":     None,
    "LeftHandIndex2":     None,
    "LeftHandIndex3":     None,
    "LeftHandIndex4":     None,
    "LeftHandIndexEnd":   None,
    # left middle — no bone_i equivalent
    "LeftHandMiddle1":    None,
    "LeftHandMiddle2":    None,
    "LeftHandMiddle3":    None,
    "LeftHandMiddle4":    None,
    "LeftHandMiddleEnd":  None,
    # left ring — no bone_i equivalent
    "LeftHandRing1":      None,
    "LeftHandRing2":      None,
    "LeftHandRing3":      None,
    "LeftHandRing4":      None,
    "LeftHandRingEnd":    None,
    # left pinky (bone_13 chain)
    "LeftHandPinky1":     "bone_13",
    "LeftHandPinky2":     "bone_14",
    "LeftHandPinky3":     "bone_15",
    "LeftHandPinky4":     None,
    "LeftHandPinkyEnd":   None,
    # right arm
    "RightShoulder":      "bone_16",
    "RightArm":           "bone_17",
    "RightForeArm":       "bone_18",
    "RightHand":          "bone_19",
    # right thumb — no bone_i equivalent
    "RightHandThumb1":    None,
    "RightHandThumb2":    None,
    "RightHandThumb3":    None,
    "RightHandThumbEnd":  None,
    # right index (bone_23 chain)
    "RightHandIndex1":    "bone_23",
    "RightHandIndex2":    "bone_24",
    "RightHandIndex3":    "bone_25",
    "RightHandIndex4":    None,
    "RightHandIndexEnd":  None,
    # right middle (bone_20 chain)
    "RightHandMiddle1":   "bone_20",
    "RightHandMiddle2":   "bone_21",
    "RightHandMiddle3":   "bone_22",
    "RightHandMiddle4":   None,
    "RightHandMiddleEnd": None,
    # right ring — no bone_i equivalent
    "RightHandRing1":     None,
    "RightHandRing2":     None,
    "RightHandRing3":     None,
    "RightHandRing4":     None,
    "RightHandRingEnd":   None,
    # right pinky — no bone_i equivalent
    "RightHandPinky1":    None,
    "RightHandPinky2":    None,
    "RightHandPinky3":    None,
    "RightHandPinky4":    None,
    "RightHandPinkyEnd":  None,
    # legs — SOMA "LeftLeg" = thigh, "LeftShin" = lower leg
    "LeftLeg":            "bone_26",
    "LeftShin":           "bone_27",
    "LeftFoot":           "bone_28",
    "LeftToeBase":        "bone_29",
    "LeftToeEnd":         None,
    "RightLeg":           "bone_30",
    "RightShin":          "bone_31",
    "RightFoot":          "bone_32",
    "RightToeBase":       "bone_33",
    "RightToeEnd":        None,
}


# Maps SOMA joint name → UniRig vroid bone name (None = no VRoid equivalent).
# VRoid spine: C_Spine/C_Chest/C_UpperChest  ←→  SOMA Spine1/Spine2/Chest
# VRoid legs:  L_UpperLeg / L_LowerLeg       ←→  SOMA LeftLeg / LeftShin
# VRoid pinky: L_Little                       ←→  SOMA LeftHandPinky
_SOMA_TO_VROID: dict[str, str | None] = {
    "Root":               None,
    "Hips":               "J_Bip_C_Hips",
    "Spine1":             "J_Bip_C_Spine",
    "Spine2":             "J_Bip_C_Chest",
    "Chest":              "J_Bip_C_UpperChest",
    "Neck1":              "J_Bip_C_Neck",
    "Neck2":              None,
    "Head":               "J_Bip_C_Head",
    "HeadEnd":            None,
    "Jaw":                None,
    "LeftEye":            None,
    "RightEye":           None,
    # left arm
    "LeftShoulder":       "J_Bip_L_Shoulder",
    "LeftArm":            "J_Bip_L_UpperArm",
    "LeftForeArm":        "J_Bip_L_LowerArm",
    "LeftHand":           "J_Bip_L_Hand",
    # left thumb
    "LeftHandThumb1":     "J_Bip_L_Thumb1",
    "LeftHandThumb2":     "J_Bip_L_Thumb2",
    "LeftHandThumb3":     "J_Bip_L_Thumb3",
    "LeftHandThumbEnd":   None,
    # left index
    "LeftHandIndex1":     "J_Bip_L_Index1",
    "LeftHandIndex2":     "J_Bip_L_Index2",
    "LeftHandIndex3":     "J_Bip_L_Index3",
    "LeftHandIndex4":     None,
    "LeftHandIndexEnd":   None,
    # left middle
    "LeftHandMiddle1":    "J_Bip_L_Middle1",
    "LeftHandMiddle2":    "J_Bip_L_Middle2",
    "LeftHandMiddle3":    "J_Bip_L_Middle3",
    "LeftHandMiddle4":    None,
    "LeftHandMiddleEnd":  None,
    # left ring
    "LeftHandRing1":      "J_Bip_L_Ring1",
    "LeftHandRing2":      "J_Bip_L_Ring2",
    "LeftHandRing3":      "J_Bip_L_Ring3",
    "LeftHandRing4":      None,
    "LeftHandRingEnd":    None,
    # left pinky → VRoid "Little"
    "LeftHandPinky1":     "J_Bip_L_Little1",
    "LeftHandPinky2":     "J_Bip_L_Little2",
    "LeftHandPinky3":     "J_Bip_L_Little3",
    "LeftHandPinky4":     None,
    "LeftHandPinkyEnd":   None,
    # right arm
    "RightShoulder":      "J_Bip_R_Shoulder",
    "RightArm":           "J_Bip_R_UpperArm",
    "RightForeArm":       "J_Bip_R_LowerArm",
    "RightHand":          "J_Bip_R_Hand",
    # right thumb
    "RightHandThumb1":    "J_Bip_R_Thumb1",
    "RightHandThumb2":    "J_Bip_R_Thumb2",
    "RightHandThumb3":    "J_Bip_R_Thumb3",
    "RightHandThumbEnd":  None,
    # right index
    "RightHandIndex1":    "J_Bip_R_Index1",
    "RightHandIndex2":    "J_Bip_R_Index2",
    "RightHandIndex3":    "J_Bip_R_Index3",
    "RightHandIndex4":    None,
    "RightHandIndexEnd":  None,
    # right middle
    "RightHandMiddle1":   "J_Bip_R_Middle1",
    "RightHandMiddle2":   "J_Bip_R_Middle2",
    "RightHandMiddle3":   "J_Bip_R_Middle3",
    "RightHandMiddle4":   None,
    "RightHandMiddleEnd": None,
    # right ring
    "RightHandRing1":     "J_Bip_R_Ring1",
    "RightHandRing2":     "J_Bip_R_Ring2",
    "RightHandRing3":     "J_Bip_R_Ring3",
    "RightHandRing4":     None,
    "RightHandRingEnd":   None,
    # right pinky → VRoid "Little"
    "RightHandPinky1":    "J_Bip_R_Little1",
    "RightHandPinky2":    "J_Bip_R_Little2",
    "RightHandPinky3":    "J_Bip_R_Little3",
    "RightHandPinky4":    None,
    "RightHandPinkyEnd":  None,
    # legs — SOMA "LeftLeg" = thigh, "LeftShin" = lower leg
    "LeftLeg":            "J_Bip_L_UpperLeg",
    "LeftShin":           "J_Bip_L_LowerLeg",
    "LeftFoot":           "J_Bip_L_Foot",
    "LeftToeBase":        "J_Bip_L_ToeBase",
    "LeftToeEnd":         None,
    "RightLeg":           "J_Bip_R_UpperLeg",
    "RightShin":          "J_Bip_R_LowerLeg",
    "RightFoot":          "J_Bip_R_Foot",
    "RightToeBase":       "J_Bip_R_ToeBase",
    "RightToeEnd":        None,
}


# ── API worker (remote KIMODO server) ─────────────────────────────────────────

class _KimodoApiWorker(QThread):
    log      = Signal(str)
    done     = Signal(str)
    fail     = Signal(str)
    bvh_raw  = Signal(str)   # path to the raw BVH from the API

    def __init__(self, api_url: str, api_key: str, glb: str,
                 prompt: str, skeleton: str, duration_sec: float,
                 diffusion_steps: int, seed: int, standard_tpose: bool,
                 speed: float):
        super().__init__()
        self._api_url         = api_url.rstrip("/")
        self._api_key         = api_key
        self._glb             = glb
        self._prompt          = prompt
        self._skeleton        = skeleton
        self._duration_sec    = duration_sec
        self._diffusion_steps = diffusion_steps
        self._seed            = seed
        self._standard_tpose  = standard_tpose
        self._speed           = speed

    @metrics.timed("kimodo.api", attrs=("_seed", "_speed"))
    def run(self):
        bvh_path = ""
        try:
            import requests
            from .bvh_node import apply_bvh_to_glb

            url = f"{self._api_url}/kimodo/generate_bvh"
            payload = {
                "prompt":          self._prompt,
                "skeleton":        self._skeleton,
                "duration_sec":    self._duration_sec,
                "diffusion_steps": self._diffusion_steps,
                "seed":            self._seed,
                "standard_tpose":  self._standard_tpose,
            }
            headers = {
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type":  "application/json",
            }
            self.log.emit(f"POST {url}")
            self.log.emit(f"  prompt='{self._prompt[:80]}'")
            resp = requests.post(url, json=payload, headers=headers, timeout=600)
            resp.raise_for_status()

            bvh_f = tempfile.NamedTemporaryFile(
                suffix=".bvh", delete=False, prefix="kimodo_api_")
            bvh_f.write(resp.content)
            bvh_f.close()
            bvh_path = bvh_f.name
            self.bvh_raw.emit(bvh_path)
            self.log.emit(
                f"BVH received ({len(resp.content):,} bytes) — applying to GLB…")

            # Log first few joint names so mismatches are visible in the UI.
            try:
                from .bvh_node import _BvhFile as _B
                raw_text = Path(bvh_path).read_text(encoding="utf-8", errors="replace")
                _names = [j.name for j in _B.parse(raw_text).joints[:6]]
                self.log.emit(f"BVH joints (first 6): {_names}")
            except Exception:
                pass

            out_f = tempfile.NamedTemporaryFile(
                suffix=".glb", delete=False, prefix="kimodo_api_anim_")
            out_f.close()

            # Auto-detect bone naming from the GLB so the right SOMA map is used.
            try:
                import pygltflib as _pg
                _gltf = _pg.GLTF2().load(self._glb)
                _name_to_ni: dict[str, int] = {}
                for _skin in (_gltf.skins or []):
                    for _ni in (_skin.joints or []):
                        _raw = _gltf.nodes[_ni].name or ""
                        _name_to_ni[_raw] = _ni
                _soma_map = _pick_soma_map(_name_to_ni)
            except Exception:
                _soma_map = _SOMA_TO_MIXAMO

            stats = apply_bvh_to_glb(
                self._glb, bvh_path, out_f.name, speed=self._speed,
                bone_name_map=_soma_map)
            self.log.emit(
                f"Done — {stats['frames']} frames  "
                f"{stats['duration']:.1f}s  "
                f"({stats['bones_matched']}/{stats['bones_total']} bones matched)"
            )
            self.done.emit(out_f.name)

        except Exception as exc:
            self.fail.emit(str(exc))


# ── BVH export worker (keeps main thread unblocked) ──────────────────────────

class _BvhExportWorker(QThread):
    done = Signal(str)   # path to the written BVH
    fail = Signal(str)

    def __init__(self, glb_path: str):
        super().__init__()
        self._glb = glb_path

    @metrics.timed("kimodo.bvh_export")
    def run(self):
        try:
            from .bvh_node import export_glb_anim_to_bvh
            out = tempfile.NamedTemporaryFile(
                suffix=".bvh", delete=False, prefix="kimodo_unirig_")
            out.close()
            export_glb_anim_to_bvh(self._glb, out.name)
            self.done.emit(out.name)
        except Exception as _e:
            import traceback; traceback.print_exc()
            self.fail.emit(str(_e))


# ── Widget ─────────────────────────────────────────────────────────────────────

class KimodoWidget(QWidget):
    anim_done   = Signal(str)
    model_ready = Signal(str)
    bvh_ready     = Signal(str)   # Mixamo-named BVH → bvh_out
    bvh_raw_ready = Signal(str)   # the API's own BVH → bvh_raw_out

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.setSpacing(5)

        # ── API section ───────────────────────────────────────────────────────
        api_layout = layout

        url_row = QHBoxLayout()
        url_row.addWidget(QLabel("Server:"))
        self._api_url = QLineEdit("http://64.71.158.170:4000")
        self._api_url.setPlaceholderText("http://host:port")
        self._api_url.setStyleSheet(
            "background:#232428;color:#e6e7ea;font-size:10px;"
            "border:1px solid #3a3c42;border-radius:3px;padding:1px 4px;")
        url_row.addWidget(self._api_url, 1)
        api_layout.addLayout(url_row)

        key_row = QHBoxLayout()
        key_row.addWidget(QLabel("API key:"))
        self._api_key = QLineEdit()
        self._api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key.setPlaceholderText("sk-…")
        self._api_key.setStyleSheet(
            "background:#232428;color:#e6e7ea;font-size:10px;"
            "border:1px solid #3a3c42;border-radius:3px;padding:1px 4px;")
        key_row.addWidget(self._api_key, 1)
        api_layout.addLayout(key_row)

        skel_row = QHBoxLayout()
        skel_row.addWidget(QLabel("Skeleton:"))
        self._skeleton_combo = QComboBox()
        self._skeleton_combo.addItems(["soma", "soma30", "g1"])
        self._skeleton_combo.setStyleSheet(
            "QComboBox{background:#232428;color:#e6e7ea;font-size:10px;"
            "border:1px solid #3a3c42;border-radius:3px;padding:1px 4px;}"
            "QComboBox::drop-down{border:none;}"
            "QComboBox QAbstractItemView{background:#232428;color:#e6e7ea;"
            "border:1px solid #3a3c42;selection-background-color:#3a3c42;}")
        skel_row.addWidget(self._skeleton_combo, 1)
        self._tpose_cb = QCheckBox("Standard T-pose")
        self._tpose_cb.setChecked(True)
        self._tpose_cb.setStyleSheet("color:#6b6d75;font-size:9px;")
        skel_row.addWidget(self._tpose_cb)
        api_layout.addLayout(skel_row)

        # ── Prompt ────────────────────────────────────────────────────────────
        layout.addWidget(QLabel("Motion prompt:"))
        self._prompt = QPlainTextEdit()
        self._prompt.setPlaceholderText("person walks forward…")
        self._prompt.setFixedHeight(52)
        self._prompt.setStyleSheet(
            "background:#232428;color:#e6e7ea;font-size:10px;"
            "border:1px solid #3a3c42;border-radius:3px;")
        layout.addWidget(self._prompt)

        # ── Duration + steps + seed ───────────────────────────────────────────
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("Dur:"))
        self._duration = QDoubleSpinBox()
        self._duration.setRange(1.0, 30.0)
        self._duration.setSingleStep(0.5)
        self._duration.setValue(8.0)
        self._duration.setSuffix(" s")
        row1.addWidget(self._duration, 1)
        row1.addWidget(QLabel("Steps:"))
        self._steps = QSpinBox()
        self._steps.setRange(10, 200)
        self._steps.setSingleStep(10)
        self._steps.setValue(80)
        row1.addWidget(self._steps, 1)
        row1.addWidget(QLabel("Seed:"))
        self._seed = QSpinBox()
        self._seed.setRange(0, 99999)
        self._seed.setValue(101)
        row1.addWidget(self._seed, 1)
        layout.addLayout(row1)

        # ── Speed ─────────────────────────────────────────────────────────────
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Speed:"))
        self._speed = QDoubleSpinBox()
        self._speed.setRange(0.1, 10.0)
        self._speed.setSingleStep(0.25)
        self._speed.setValue(1.0)
        self._speed.setSuffix("×")
        row2.addWidget(self._speed, 1)
        layout.addLayout(row2)

        # ── Generate button ───────────────────────────────────────────────────
        self._btn = QPushButton("▶ Generate Motion")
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
        self._log.setFixedHeight(70)
        self._log.setVisible(False)
        self._log.setStyleSheet(
            "background:#191a1d80;color:#6b6d75;font-size:9px;border:none;")
        layout.addWidget(self._log)

        # No Save buttons. Three artefacts leave by three ports instead — the
        # animated GLB, the Mixamo-named BVH and the raw one the API returned —
        # and a Write node decides where each lands.

        # ── State ─────────────────────────────────────────────────────────────
        self._glb_in   = ""
        self._workers: list[QThread] = []

        self._btn.clicked.connect(self._run)

    # ── helpers ───────────────────────────────────────────────────────────────

    def set_glb_in(self, path: str):
        if not path:
            return
        from PySide6.QtCore import QUrl
        u = QUrl(path)
        self._glb_in = u.toLocalFile() if u.isLocalFile() else path

    def _append_log(self, msg: str):
        self._log.append(msg)

    # ── run ───────────────────────────────────────────────────────────────────

    def _run(self):
        try:
            self._run_impl()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            self._btn.setEnabled(True)
            self._bar.setVisible(False)
            self._status.setText(f"Error: {exc}")

    def _run_impl(self):
        if not self._glb_in:
            self._status.setText(
                "No rigged GLB connected — wire a UniRig output first.")
            return
        if not Path(self._glb_in).exists():
            self._status.setText(f"GLB not found: {self._glb_in}")
            return
        prompt = self._prompt.toPlainText().strip()
        if not prompt:
            self._status.setText("Enter a motion prompt first.")
            return

        api_url = self._api_url.text().strip()
        if not api_url:
            self._status.setText("Enter the server URL.")
            return
        api_key = self._api_key.text().strip()
        worker = _KimodoApiWorker(
            api_url=api_url,
            api_key=api_key,
            glb=self._glb_in,
            prompt=prompt,
            skeleton=self._skeleton_combo.currentText(),
            duration_sec=self._duration.value(),
            diffusion_steps=self._steps.value(),
            seed=self._seed.value(),
            standard_tpose=self._tpose_cb.isChecked(),
            speed=self._speed.value(),
        )

        self._workers.append(worker)
        _Q = Qt.ConnectionType.QueuedConnection
        worker.log.connect(self._append_log, _Q)
        worker.done.connect(self._on_done, _Q)
        worker.fail.connect(self._on_fail, _Q)
        if hasattr(worker, "bvh_raw"):
            worker.bvh_raw.connect(self.bvh_raw_ready.emit, _Q)
        # QueuedConnection is critical: without it `finished` fires from the
        # worker thread, the lambda removes the last Python reference, and
        # Python's GC destroys the QThread C++ object while Qt's own thread
        # teardown is still running → use-after-free / crash.
        worker.finished.connect(
            lambda w=worker: self._workers.remove(w) if w in self._workers else None,
            _Q)

        self._btn.setEnabled(False)
        self._bar.setVisible(True)
        self._log.setVisible(True)
        self._log.clear()
        self._status.setText("Generating...")
        worker.start()

    def _on_done(self, path: str):
        self._btn.setEnabled(True)
        self._bar.setVisible(False)
        self._status.setText(f"Done: {Path(path).name}")

        # Export BVH in a background thread — pygltflib's struct.unpack_from
        # runs in C and can segfault on malformed GLB data if called on the
        # main thread (the exception never reaches Python's handler).
        _Q = Qt.ConnectionType.QueuedConnection
        _bvh_w = _BvhExportWorker(path)
        self._workers.append(_bvh_w)
        _bvh_w.done.connect(self._on_bvh_exported, _Q)
        _bvh_w.fail.connect(
            lambda err: self._status.setText(f"BVH export failed: {err[:80]}"), _Q)
        _bvh_w.finished.connect(
            lambda w=_bvh_w: self._workers.remove(w) if w in self._workers else None,
            _Q)
        _bvh_w.start()

        self.anim_done.emit(path)
        from PySide6.QtCore import QUrl
        url = QUrl.fromLocalFile(path).toString() if Path(path).exists() else path
        self.model_ready.emit(url)

    def _on_bvh_exported(self, bvh_path: str):
        self.bvh_ready.emit(bvh_path)

    def _on_fail(self, err: str):
        self._btn.setEnabled(True)
        self._bar.setVisible(False)
        self._status.setText(f"Error: {err[:160]}")


# ── Node ───────────────────────────────────────────────────────────────────────

class KimodoNode(Node):
    W = 300

    def __init__(self):
        super().__init__("KIMODO Motion", "#1a2a4a")

        self._widget = KimodoWidget()
        self.set_content(self._widget)

        self.port_glb_in   = self.add_input("rigged_glb")
        self.port_anim_out = self.add_output("animated_glb")
        self.port_bvh_out     = self.add_output("bvh_out")
        self.port_bvh_raw_out = self.add_output("bvh_raw_out")

        self.port_glb_in.on_value_changed = self._widget.set_glb_in
        self._widget.anim_done.connect(self.port_anim_out.set_value)
        self._widget.bvh_ready.connect(self.port_bvh_out.set_value)
        self._widget.bvh_raw_ready.connect(self.port_bvh_raw_out.set_value)
        # model_ready is the window's to connect — MainWindow._wire_to_window
        # sends it to the results window. It used to scan the scene for a
        # ViewerNode, which no longer exists, so the animated mesh went nowhere.
