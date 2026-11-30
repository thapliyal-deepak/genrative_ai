"""Design tokens for the whole app — the single source of truth.

Direction: Material Design's system (role-named surfaces, tonal elevation, state
layers, an 8px grid, the M3 shape and type scales) rendered in neutral graphite
with a sans UI face. Density follows desktop-tool convention rather than
Material's touch sizing: 24px controls, 30px for primary actions.

Pure Python by design — no Qt imports — so both the app (main.py) and the
installer (launcher.py) can use it, and so tests can read a colour without
starting a QApplication. Code that needs a colour imports the constant instead of
writing a hex literal; everything a stylesheet can describe lives in stylesheet().

Density lives in CONTROL_H / FIELD_H / ROW_H alone — changing those three is the
whole knob, as the switch from Material's 40/56px to 24px demonstrated.
"""
from __future__ import annotations

# ── surfaces ──────────────────────────────────────────────────────────────────
# Six tonal steps. Depth is a step change, not a shadow — Material's tonal
# elevation. The greys carry a very slight cool bias so they sit with the accent
# instead of fighting it.
VOID          = "#141517"   # canvas ground, log wells
PANEL         = "#191a1d"   # side panels, activity strip
CHROME        = "#1b1c1f"   # header bar
CTRL          = "#232428"   # buttons, inputs, combos at rest
CTRL_HOVER    = "#2d2f34"   # hover, selected row
CTRL_PRESSED  = "#383a40"   # active press

# ── line & ink ────────────────────────────────────────────────────────────────
OUTLINE       = "#3a3c42"   # input borders, node edges
DIVIDER       = "#26282c"   # panel seams, internal rules
INK           = "#e6e7ea"   # primary text — 13.9:1 on VOID
INK_DIM       = "#9b9da5"   # secondary labels — 6.4:1
INK_MUTED     = "#6b6d75"   # hints, disabled, eyebrows

# ── accent & semantic state ───────────────────────────────────────────────────
# Semantic colours are deliberately not the accent, so "selected" never reads as
# "succeeded".
PRIMARY       = "#4a7fd0"
PRIMARY_HOVER = "#5b8fe0"
PRIMARY_PRESS = "#3c6bb4"
ON_PRIMARY    = "#ffffff"
OK            = "#6fbf73"
WARN          = "#d9a54c"
ERR           = "#e0675f"
INFO          = "#6aa9e8"

# Tonal containers for chips/badges — the semantic hue at low luminance.
OK_CONTAINER   = "#1e3524"
WARN_CONTAINER = "#3a2f16"
ERR_CONTAINER  = "#3d2020"
INFO_CONTAINER = "#1d2f4a"

# ── geometry: DCC density ─────────────────────────────────────────────────────
# Material's *system* at a desktop tool's sizing. Material's own 40/56px targets
# are built for fingers, and inside a 300px node they clipped their own contents —
# spinboxes showed 3 instead of 13, "GLB" rendered as "GLI". Uniform 24px is what
# makes a dense toolbar read as engineered rather than crowded.
CONTROL_H    = 24   # buttons, combos, inputs, toggles — everything but primary
CONTROL_H_LG = 30   # primary actions only: Generate, Start batch
FIELD_H      = 24   # same as controls: one height is the whole point
ROW_H        = 36   # queue rows — the 28px thumbnail sets the floor
ICON_BTN     = 24
HEADER_H     = 34

# Shape scale — 4px on controls, per the Blender reference; the larger steps stay
# for cards and menus.
R_XS = 3
R_SM = 4
R_MD = 8
R_LG = 12
R_FULL = 20        # unused on controls at this density; kept for pills/chips

# 4px spacing grid at this scale
SP_1, SP_2, SP_3, SP_4, SP_6 = 2, 4, 6, 8, 14

# ── type ──────────────────────────────────────────────────────────────────────
# Sans for chrome, mono kept for data — paths, logs, counts, timings — where
# character alignment is real information.
# One family per token, not a CSS fallback list: Qt's QSS parser treats a
# comma-separated list inconsistently and CSS keywords like `system-ui` can make
# the whole declaration fail to resolve — which renders every label as tofu boxes.
# Qt's own font substitution covers the missing-family case.
FAMILY_UI   = "Segoe UI"      # for QFont(...) in hand-painted code
FAMILY_MONO = "Consolas"
FONT_UI   = f'"{FAMILY_UI}"'  # quoted, for QSS
FONT_MONO = f'"{FAMILY_MONO}"'

FS_BODY   = 11     # labels, buttons, menus, node titles
FS_SMALL  = 10     # field labels, captions inside nodes
FS_LABEL  =  9     # eyebrows — ACTIVITY, BATCH QUEUE, NODES
FS_TITLE  = 13     # panel titles

# ── canvas nodes (hand-painted, so QSS cannot reach them) ─────────────────────
NODE_BODY      = "#202125"
NODE_HEADER    = "#2a2c33"
NODE_SOCKETS   = "#1c1d21"
NODE_BORDER    = OUTLINE
NODE_BORDER_SEL = PRIMARY
NODE_SHADOW_A  = 90       # alpha of the drop shadow
PORT_IN        = OK       # direction is also encoded by position; colour helps
PORT_OUT       = INFO
PORT_CORE      = VOID


def stylesheet() -> str:
    """The application-wide QSS, built from the tokens above.

    Variants are selected by dynamic property rather than by inline styles, so no
    widget needs to carry its own colours:

        btn.setProperty("variant", "primary")   ->  QPushButton[variant="primary"]

    Available: variant = primary | danger | ghost; and role = eyebrow | caption |
    mono | status on QLabel.
    """
    return f"""
/* ── base ──────────────────────────────────────────────────────────────── */
QWidget {{
    background-color: {VOID};
    color: {INK};
    font-family: {FONT_UI};
    font-size: {FS_BODY}px;
}}
QMainWindow, QDialog {{ background: {VOID}; }}
QToolTip {{
    background: {CTRL_HOVER};
    color: {INK};
    border: 1px solid {OUTLINE};
    border-radius: {R_XS}px;
    padding: {SP_1}px {SP_2}px;
    font-size: {FS_SMALL}px;
}}

/* ── buttons ───────────────────────────────────────────────────────────── */
QPushButton {{
    background: {CTRL};
    color: {INK};
    border: 1px solid {OUTLINE};
    border-radius: {R_SM}px;
    padding: 0 {SP_4}px;
    min-height: {CONTROL_H}px;
    font-size: {FS_BODY}px;
    font-weight: 500;
}}
QPushButton:hover   {{ background: {CTRL_HOVER}; border-color: {INK_MUTED}; }}
QPushButton:pressed {{ background: {CTRL_PRESSED}; }}
QPushButton:disabled {{ color: {INK_MUTED}; border-color: {DIVIDER}; background: {PANEL}; }}
QPushButton:focus {{ border: 2px solid {PRIMARY}; }}

QPushButton[variant="primary"], QPushButton#generateBtn {{
    background: {PRIMARY};
    color: {ON_PRIMARY};
    border: none;
    font-weight: 600;
    min-height: {CONTROL_H_LG}px;
}}
QPushButton[variant="primary"]:hover, QPushButton#generateBtn:hover {{ background: {PRIMARY_HOVER}; }}
QPushButton[variant="primary"]:pressed, QPushButton#generateBtn:pressed {{ background: {PRIMARY_PRESS}; }}
QPushButton[variant="primary"]:disabled, QPushButton#generateBtn:disabled {{
    background: {CTRL}; color: {INK_MUTED};
}}

QPushButton[variant="danger"] {{ background: {ERR}; color: {ON_PRIMARY}; border: none; font-weight: 600; }}

QPushButton[variant="ghost"] {{
    background: transparent;
    border: none;
    color: {INK_DIM};
    border-radius: {R_SM}px;
    min-height: {CONTROL_H}px;
    font-weight: 500;
}}
QPushButton[variant="ghost"]:hover {{ background: {CTRL_HOVER}; color: {INK}; }}
QPushButton[variant="ghost"]:checked {{ background: {PRIMARY}; color: {ON_PRIMARY}; font-weight: 600; }}

QPushButton:checked {{ background: {PRIMARY}; color: {ON_PRIMARY}; border-color: {PRIMARY}; }}

/* ── text entry ────────────────────────────────────────────────────────── */
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox {{
    background: {CTRL};
    color: {INK};
    border: 1px solid {OUTLINE};
    border-radius: {R_XS}px;
    padding: 0 {SP_3}px;
    selection-background-color: {PRIMARY};
    selection-color: {ON_PRIMARY};
}}
QLineEdit, QSpinBox, QDoubleSpinBox {{ min-height: {CONTROL_H}px; }}
QLineEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover {{ border-color: {INK_MUTED}; }}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus,
QSpinBox:focus, QDoubleSpinBox:focus {{ border: 2px solid {PRIMARY}; }}
QLineEdit:disabled {{ color: {INK_MUTED}; background: {PANEL}; }}
QPlainTextEdit, QTextEdit {{ font-family: {FONT_MONO}; font-size: {FS_SMALL}px; padding: {SP_2}px; }}

/* ── combo ─────────────────────────────────────────────────────────────── */
QComboBox {{
    background: {CTRL};
    color: {INK};
    border: 1px solid {OUTLINE};
    border-radius: {R_XS}px;
    padding: 0 {SP_3}px;
    min-height: {CONTROL_H}px;
}}
QComboBox:hover {{ border-color: {INK_MUTED}; }}
QComboBox:focus {{ border: 2px solid {PRIMARY}; }}
QComboBox::drop-down {{ border: none; width: {SP_6}px; }}
QComboBox QAbstractItemView {{
    background: {CTRL};
    color: {INK};
    border: 1px solid {OUTLINE};
    border-radius: {R_SM}px;
    selection-background-color: {PRIMARY};
    selection-color: {ON_PRIMARY};
    outline: none;
}}

/* ── lists ─────────────────────────────────────────────────────────────── */
QListWidget {{
    background: {CTRL};
    color: {INK};
    border: 1px solid {OUTLINE};
    border-radius: {R_SM}px;
    outline: none;
}}
QListWidget::item {{ padding: {SP_2}px {SP_3}px; border-radius: {R_XS}px; }}
QListWidget::item:hover {{ background: {CTRL_HOVER}; }}
QListWidget::item:selected {{ background: {PRIMARY}; color: {ON_PRIMARY}; }}

/* ── progress ──────────────────────────────────────────────────────────── */
QProgressBar {{
    background: {CTRL};
    border: none;
    border-radius: {R_XS}px;
    max-height: {SP_1}px;
    text-align: center;
}}
QProgressBar::chunk {{ background: {PRIMARY}; border-radius: {R_XS}px; }}

/* ── choice controls ───────────────────────────────────────────────────── */
QCheckBox, QRadioButton {{ color: {INK_DIM}; spacing: {SP_2}px; font-size: {FS_SMALL}px; }}
QCheckBox::indicator, QRadioButton::indicator {{ width: 18px; height: 18px; }}
QCheckBox::indicator {{ border: 2px solid {INK_MUTED}; border-radius: {R_XS}px; background: transparent; }}
QCheckBox::indicator:checked {{ background: {PRIMARY}; border-color: {PRIMARY}; }}
QRadioButton::indicator {{ border: 2px solid {INK_MUTED}; border-radius: 9px; background: transparent; }}
QRadioButton::indicator:checked {{ background: {PRIMARY}; border-color: {PRIMARY}; }}

/* ── labels: roles by property ─────────────────────────────────────────── */
QLabel {{ background: transparent; color: {INK}; }}
QLabel[role="eyebrow"] {{
    color: {INK_MUTED};
    font-size: {FS_LABEL}px;
    font-weight: 600;
    letter-spacing: 1.6px;
}}
QLabel[role="caption"] {{ color: {INK_DIM}; font-size: {FS_SMALL}px; }}
QLabel[role="mono"] {{ font-family: {FONT_MONO}; font-size: {FS_SMALL}px; color: {INK_DIM}; }}
QLabel[role="title"] {{ font-size: {FS_TITLE}px; font-weight: 600; }}

/* ── containers ────────────────────────────────────────────────────────── */
QSplitter::handle {{ background: {DIVIDER}; }}
QSplitter::handle:hover {{ background: {PRIMARY}; }}
QScrollArea {{ border: none; background: transparent; }}
QMenu {{
    background: {CTRL};
    color: {INK};
    border: 1px solid {OUTLINE};
    border-radius: {R_SM}px;
    padding: {SP_1}px;
}}
QMenu::item {{ padding: {SP_2}px {SP_4}px; border-radius: {R_XS}px; }}
QMenu::item:selected {{ background: {PRIMARY}; color: {ON_PRIMARY}; }}
QMenu::separator {{ height: 1px; background: {DIVIDER}; margin: {SP_1}px 0; }}

/* ── scrollbars ────────────────────────────────────────────────────────── */
QScrollBar:vertical {{ background: transparent; width: {SP_3}px; margin: 0; }}
QScrollBar::handle:vertical {{
    background: {CTRL_PRESSED}; border-radius: {R_XS}px; min-height: {SP_6}px;
}}
QScrollBar::handle:vertical:hover {{ background: {INK_MUTED}; }}
QScrollBar:horizontal {{ background: transparent; height: {SP_3}px; margin: 0; }}
QScrollBar::handle:horizontal {{
    background: {CTRL_PRESSED}; border-radius: {R_XS}px; min-width: {SP_6}px;
}}
QScrollBar::handle:horizontal:hover {{ background: {INK_MUTED}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
"""


# ── helpers for code that must style dynamically ──────────────────────────────

def write_qss(path=None) -> str:
    """Regenerate styles/dark.qss from these tokens.

    The file is a build artifact, not the source — but it must exist and be
    correct, because entry points other than main.py load it (launcher.py, and
    aigenesis.spec bundles the styles/ folder). Emptying it once left every such
    caller with no stylesheet at all, which falls back to Fusion's default light
    palette: a white, broken-looking window.

        python -m ui.theme        # rewrite styles/dark.qss
    """
    from pathlib import Path
    target = Path(path) if path else Path(__file__).resolve().parent.parent / "styles" / "dark.qss"
    header = ("/* GENERATED from ui/theme.py — do not edit.\n"
              " * Regenerate with:  python -m ui.theme\n"
              " */\n")
    target.write_text(header + stylesheet(), encoding="utf-8")
    return str(target)


def status_color(kind: str) -> str:
    """Semantic colour by name, for status text set from code."""
    return {
        "ok": OK, "success": OK, "done": OK,
        "warn": WARN, "warning": WARN, "held": WARN,
        "err": ERR, "error": ERR, "failed": ERR,
        "info": INFO, "running": INFO, "busy": INFO,
        "muted": INK_MUTED, "dim": INK_DIM,
    }.get(kind, INK_DIM)


def chip(kind: str) -> str:
    """Inline QSS for a small status pill."""
    fg = status_color(kind)
    bg = {"ok": OK_CONTAINER, "warn": WARN_CONTAINER,
          "err": ERR_CONTAINER, "info": INFO_CONTAINER}.get(kind, CTRL)
    return (f"background:{bg};color:{fg};border-radius:{R_SM}px;"
            f"padding:2px {SP_2}px;font-size:{FS_LABEL}px;font-weight:600;")


if __name__ == "__main__":
    print("wrote", write_qss())
