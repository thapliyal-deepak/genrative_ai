from __future__ import annotations
import json
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QFormLayout, QComboBox, QLabel,
    QSpinBox, QDoubleSpinBox, QCheckBox, QLineEdit,
    QScrollArea, QPushButton, QFrame, QSizePolicy,
)
from PySide6.QtCore import Qt, Signal
from ui.node import Node


# ── Parameter definition ──────────────────────────────────────────────────────

@dataclass
class Param:
    key:      str
    label:    str
    type:     str          # int | float | bool | select | text
    default:  Any
    tooltip:  str  = ""
    min:      Any  = None
    max:      Any  = None
    options:  list = field(default_factory=list)   # for "select"
    advanced: bool = False
    # False: a fal input, submitted verbatim in the request body. True: an app
    # setting that fal has never heard of — it travels in the same JSON but under
    # "_client", because anything left at the top level is sent to the model and
    # an unknown argument comes back as a 422.
    client:   bool = False


# ── Per-model schemas ─────────────────────────────────────────────────────────

_HU3 = [
    Param("generate_type",  "Generate Type",  "select", "Normal",
          "Normal=textured, LowPoly=polygon-reduced, Geometry=white mesh",
          options=["Normal", "LowPoly", "Geometry"]),
    Param("face_count",     "Face Count",     "int",    500_000,
          "Target face count", min=40_000, max=1_500_000, advanced=True),
    Param("enable_pbr",     "Enable PBR",     "bool",   False,
          "Generate PBR material maps"),
    Param("polygon_type",   "Polygon Type",   "select", "triangle",
          "Only applies to LowPoly generate_type",
          options=["triangle", "quadrilateral"], advanced=True),
]

_TRIPO = [
    Param("texture",          "Texture",          "bool",   True,  "Generate textures"),
    Param("pbr",              "PBR",               "bool",   True,  "Generate PBR materials"),
    Param("texture_quality",  "Texture Quality",  "select", "standard",
          options=["standard", "detailed"]),
    Param("geometry_quality", "Geometry Quality", "select", "standard",
          options=["standard", "detailed"], advanced=True),
    Param("face_limit",       "Face Limit",       "int",    0,
          "0 = adaptive", min=0, max=500_000, advanced=True),
    Param("quad",             "Quad Mesh",        "bool",   False,
          "Quad topology instead of triangles", advanced=True),
    Param("orientation",      "Orientation",      "select", "default",
          options=["default", "align_image"], advanced=True),
    Param("model_seed",       "Geometry Seed",    "int",    0,
          "0 = random", min=0, max=999_999, advanced=True),
    Param("texture_seed",     "Texture Seed",     "int",    0,
          "0 = random", min=0, max=999_999, advanced=True),
]

_MESHY = [
    Param("should_texture",  "Generate Texture", "bool",   True),
    Param("enable_pbr",      "PBR Maps",         "bool",   False,
          "Metallic, roughness, normal maps"),
    Param("topology",        "Topology",         "select", "triangle",
          options=["triangle", "quad"]),
    Param("target_polycount","Poly Count",        "int",    30_000,
          min=100, max=300_000),
    Param("symmetry_mode",   "Symmetry",         "select", "auto",
          options=["off", "auto", "on"], advanced=True),
    Param("should_remesh",   "Remesh",           "bool",   True,  advanced=True),
    Param("pose_mode",       "Pose Mode",        "select", "",
          options=["", "a-pose", "t-pose"], advanced=True),
    Param("texture_prompt",  "Texture Prompt",   "text",   "",
          "Text prompt to guide texturing", advanced=True),
    Param("enable_rigging",  "Auto Rig",         "bool",   False,
          "Humanoid character auto-rigging", advanced=True),
]

_TRELLIS = [
    Param("texture_size",        "Texture Size",      "select", "2048",
          options=["1024", "2048", "4096"]),
    Param("decimation_target",   "Poly Target",       "int",    500_000,
          "Vertex count — 20k-50k for web use", min=5_000, max=2_000_000),
    Param("ss_sampling_steps",   "Structure Steps",   "int",    12,
          min=1, max=50, advanced=True),
    Param("shape_slat_sampling_steps", "Shape Steps", "int",    12,
          min=1, max=50, advanced=True),
    Param("ss_guidance_strength","Structure Guidance","float",  7.5,
          min=1.0, max=20.0, advanced=True),
    Param("shape_slat_guidance_strength","Shape Guidance","float",7.5,
          min=1.0, max=20.0, advanced=True),
    Param("remesh",              "Remesh",            "bool",   True,  advanced=True),
    Param("seed",                "Seed",              "int",    0,
          "0 = random", min=0, max=999_999, advanced=True),
]

_RODIN = [
    Param("tier",          "Quality Tier", "select", "Gen-2.5-Medium",
          options=["Gen-2.5-Extreme-Low", "Gen-2.5-Low", "Gen-2.5-Medium",
                   "Gen-2.5-High", "Gen-2.5-Extreme-High"]),
    Param("material",      "Material",     "select", "All",
          options=["PBR", "Shaded", "All", "None"]),
    # geometry_file_format is deliberately not exposed. Rodin is the one model
    # that can be asked for a non-GLB mesh, and taking it up would put a format
    # the viewer, retopo and UniRig cannot read onto the graph. Left unset, fal
    # defaults to glb; other formats are offered on the Save Format menu below
    # and produced by conversion.
    Param("geometry_instruct_mode","Style","select", "faithful",
          options=["faithful", "creative"],
          tooltip="Faithful stays close to input; creative allows variation"),
    Param("is_symmetric",  "Symmetry",     "select", "unknown",
          options=["symmetric", "balanced", "asymmetric", "unknown"], advanced=True),
    Param("hd_texture",    "HD Texture",   "bool",   False, advanced=True),
    Param("texture_delight","De-light Tex","bool",   False,
          "Remove baked lighting from texture", advanced=True),
    Param("seed",          "Seed",         "int",    0,
          "0 = random", min=0, max=65535, advanced=True),
]

_MINIMAL = [
    Param("seed", "Seed", "int", 0, "0 = random", min=0, max=999_999, advanced=True),
]

MODEL_PARAMS: dict[str, list[Param]] = {
    "fal-ai/hunyuan3d-v3/image-to-3d":          _HU3,
    "fal-ai/hunyuan-3d/v3.1/pro/image-to-3d":   _HU3,
    "fal-ai/hunyuan3d/v2":                       _MINIMAL,
    "fal-ai/hunyuan3d/v2/multi-view":            _MINIMAL,
    "fal-ai/tripo3d/h3.1/image-to-3d":           _TRIPO,
    "fal-ai/tripo3d/tripo/v2.5/image-to-3d":     _TRIPO,
    "fal-ai/meshy/v6/image-to-3d":               _MESHY,
    "fal-ai/meshy/v6-preview/image-to-3d":       _MESHY,
    "fal-ai/trellis-2":                          _TRELLIS,
    "fal-ai/trellis/multi":                      _TRELLIS,
    "fal-ai/hyper3d/rodin/v2.5":                 _RODIN,
    "fal-ai/hyper3d/rodin/v2":                   _RODIN,
    "fal-ai/sam-3/3d-objects":                   _MINIMAL,
    "fal-ai/sam-3/3d-body":                      _MINIMAL,
    "fal-ai/pixal3d":                            _MINIMAL,
}

# ── Save formats ──────────────────────────────────────────────────────────────
#
# What the Download button can offer, per model. Two different things end up on
# one menu:
#
#   * a native format — the model exported it itself and the URL is already in
#     the response (Meshy returns six at once for the price of one job). Saving
#     one is a download, and it is the model's own export, so topology and UVs
#     are whatever you asked the model for rather than whatever a converter made
#     of the GLB; and
#   * a converted format — derived locally from the GLB on save.
#
# Nothing here changes what travels on the graph: model_url stays GLB for every
# model, because the viewer is glTF-only and retopo/UniRig/GLB→FBX assume it.
NATIVE_SAVE_FORMATS: dict[str, list[str]] = {
    "fal-ai/meshy/v6/image-to-3d":         ["glb", "fbx", "obj", "usdz", "stl"],
    "fal-ai/meshy/v6-preview/image-to-3d": ["glb", "fbx", "obj", "usdz", "stl"],
}

# What the local converter can write from a GLB. trimesh has no usdz or fbx
# exporter, so offering either here would put an option on the menu that only
# fails once the file dialog has already been through.
CONVERTIBLE_SAVE_FORMATS = ["glb", "obj"]


def save_formats_for(model_id: str) -> list[str]:
    """Formats the Download button should offer for model_id."""
    return NATIVE_SAVE_FORMATS.get(model_id) or CONVERTIBLE_SAVE_FORMATS


def save_format_param(model_id: str) -> Param:
    """The Save Format menu, built for whatever the selected model can give."""
    formats = save_formats_for(model_id)
    native = model_id in NATIVE_SAVE_FORMATS
    return Param(
        "save_format", "Save Format", "select", "glb",
        ("Format for the Download button. "
         + ("This model exports these itself — saving one downloads it, no "
            "conversion. " if native
            else "Converted from the GLB on save. ")
         + "The graph always carries GLB."),
        options=formats, client=True)


# Defined in services/fal_models.py so a frozen build carries it as code —
# see that module's docstring for the bug this arrangement fixes.
from services.fal_models import FAL_MODELS  # noqa: E402


# ── Attribute Panel ───────────────────────────────────────────────────────────

class AttributePanel(QWidget):
    """Dynamic form that renders a model's Param list and emits JSON on change."""
    changed = Signal(str)   # emits serialized JSON of current values

    def __init__(self):
        super().__init__()
        self._params:  list[Param] = []
        self._widgets: dict[str, QWidget] = {}
        self._adv_visible = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # scroll area holds the form
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._inner = QWidget()
        self._form  = QFormLayout(self._inner)
        self._form.setContentsMargins(6, 4, 6, 4)
        self._form.setSpacing(5)
        self._form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self._scroll.setWidget(self._inner)
        outer.addWidget(self._scroll)

        # advanced toggle
        self._adv_btn = QPushButton("⊕  Show advanced")
        self._adv_btn.setCheckable(True)
        self._adv_btn.setFlat(True)
        self._adv_btn.setStyleSheet(
            "QPushButton{color:#6b6d75;font-size:10px;text-align:left;border:none;padding:2px 6px;}"
            "QPushButton:checked{color:#4a7fd0;}"
        )
        self._adv_btn.toggled.connect(self._toggle_advanced)
        outer.addWidget(self._adv_btn)

    def load(self, params: list[Param]):
        self._params  = params
        self._widgets = {}
        self._adv_visible = False
        self._adv_btn.setChecked(False)

        # clear form
        while self._form.rowCount():
            self._form.removeRow(0)

        has_adv = any(p.advanced for p in params)
        self._adv_btn.setVisible(has_adv)

        for p in params:
            w = self._make_widget(p)
            self._widgets[p.key] = w
            lbl = QLabel(p.label + ":")
            if p.tooltip:
                lbl.setToolTip(p.tooltip)
                w.setToolTip(p.tooltip)
            lbl.setStyleSheet("color:#8090b0;font-size:11px;")
            self._form.addRow(lbl, w)

            if p.advanced:
                lbl.setVisible(False)
                w.setVisible(False)

        self._update_scroll_height()
        self._emit()

    def values(self) -> dict:
        """fal arguments, with app-only settings nested under "_client".

        The returned dict is submitted to fal as the request body, so a key that
        is not one of the model's inputs cannot sit at the top level. Callers
        pop "_client" before submitting — see GenerateNode._generate and
        pipeline._snap_fal.
        """
        result: dict = {}
        client: dict = {}
        for p in self._params:
            w = self._widgets.get(p.key)
            if w is None:
                continue
            v = self._read(p, w)
            # skip zeros/falsy optional ints (seed=0 means "random" → omit)
            if p.type == "int" and p.advanced and v == 0:
                continue
            if p.type == "text" and not v:
                continue
            if v != p.default or not p.advanced:
                (client if p.client else result)[p.key] = v
        if client:
            result["_client"] = client
        return result

    # ── widget factory ────────────────────────────────────────────────────────

    def _make_widget(self, p: Param) -> QWidget:
        if p.type == "bool":
            w = QCheckBox()
            w.setChecked(bool(p.default))
            w.toggled.connect(self._emit)
            return w

        if p.type == "select":
            w = QComboBox()
            w.addItems([str(o) for o in p.options])
            idx = w.findText(str(p.default))
            if idx >= 0:
                w.setCurrentIndex(idx)
            w.currentIndexChanged.connect(self._emit)
            return w

        if p.type == "int":
            w = QSpinBox()
            w.setRange(
                int(p.min) if p.min is not None else 0,
                int(p.max) if p.max is not None else 9_999_999,
            )
            w.setValue(int(p.default) if p.default else 0)
            w.setSingleStep(max(1, (w.maximum() - w.minimum()) // 100))
            w.valueChanged.connect(self._emit)
            return w

        if p.type == "float":
            w = QDoubleSpinBox()
            w.setRange(
                float(p.min) if p.min is not None else 0.0,
                float(p.max) if p.max is not None else 100.0,
            )
            w.setValue(float(p.default) if p.default else 0.0)
            w.setSingleStep(0.1)
            w.setDecimals(2)
            w.valueChanged.connect(self._emit)
            return w

        # text fallback
        w = QLineEdit(str(p.default) if p.default else "")
        w.textChanged.connect(self._emit)
        return w

    @staticmethod
    def _read(p: Param, w: QWidget) -> Any:
        if p.type == "bool":
            return w.isChecked()
        if p.type == "select":
            return w.currentText()
        if p.type == "int":
            return w.value()
        if p.type == "float":
            return w.value()
        return w.text()

    # ── advanced toggle ───────────────────────────────────────────────────────

    def _toggle_advanced(self, show: bool):
        self._adv_btn.setText("⊖  Hide advanced" if show else "⊕  Show advanced")
        for i in range(self._form.rowCount()):
            lbl_item = self._form.itemAt(i, QFormLayout.ItemRole.LabelRole)
            fld_item = self._form.itemAt(i, QFormLayout.ItemRole.FieldRole)
            if not lbl_item or not fld_item:
                continue
            lbl_w = lbl_item.widget()
            fld_w = fld_item.widget()
            p = self._params[i] if i < len(self._params) else None
            if p and p.advanced:
                lbl_w.setVisible(show)
                fld_w.setVisible(show)
        self._update_scroll_height()

    def _update_scroll_height(self):
        visible = sum(
            1 for p in self._params
            if not p.advanced or self._adv_btn.isChecked()
        )
        self._scroll.setFixedHeight(min(max(visible * 30 + 8, 40), 220))

    def _emit(self, *_):
        self.changed.emit(json.dumps(self.values()))


# ── Model widget + node ───────────────────────────────────────────────────────

class ModelWidget(QWidget):
    attrs_changed = Signal(str)   # JSON

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(5)

        layout.addWidget(QLabel("fal.ai model:"))
        self.combo = QComboBox()
        for name, _ in FAL_MODELS:
            self.combo.addItem(name)
        layout.addWidget(self.combo)

        self._mid_lbl = QLabel()
        self._mid_lbl.setStyleSheet("color:#6b6d75;font-size:9px;")
        self._mid_lbl.setWordWrap(True)
        layout.addWidget(self._mid_lbl)

        # separator
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color:#3a3c42;")
        layout.addWidget(sep)

        # attribute panel
        self.attrs = AttributePanel()
        self.attrs.changed.connect(self.attrs_changed)
        layout.addWidget(self.attrs)

        self.combo.currentIndexChanged.connect(self._on_change)
        self._on_change(0)

    def _on_change(self, idx: int):
        _, mid = FAL_MODELS[idx]
        self._mid_lbl.setText(mid)
        # Save Format last, and rebuilt per model: which formats are on offer
        # depends on what this model exports natively.
        params = list(MODEL_PARAMS.get(mid, _MINIMAL)) + [save_format_param(mid)]
        self.attrs.load(params)

    @property
    def model_id(self) -> str:
        return FAL_MODELS[self.combo.currentIndex()][1]

    @property
    def model_name(self) -> str:
        return FAL_MODELS[self.combo.currentIndex()][0]

    @property
    def attrs_json(self) -> str:
        return json.dumps(self.attrs.values())


class ModelNode(Node):
    def __init__(self):
        super().__init__("Model Selector", "#3b1f5f")

        self._widget = ModelWidget()
        self.set_content(self._widget)

        self.port_model_id   = self.add_output("model_id")
        self.port_model_name = self.add_output("model_name")
        self.port_attrs      = self.add_output("attrs")

        self._widget.combo.currentIndexChanged.connect(self._push)
        self._widget.attrs_changed.connect(
            lambda j: self.port_attrs.set_value(j)
        )
        self._push()

    def _push(self, *_):
        self.port_model_id.set_value(self._widget.model_id)
        self.port_model_name.set_value(self._widget.model_name)
        self.port_attrs.set_value(self._widget.attrs_json)
