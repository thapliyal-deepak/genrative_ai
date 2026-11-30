"""AIGenesis bridge — drive the generation pipeline from inside Blender.

Why a subprocess and not an import
----------------------------------
None of this runs in Blender's Python, on purpose. Trellis2 needs ComfyUI's own
interpreter plus torch and a CUDA 13 driver, so local generation is another
process no matter what we do; and importing the app's stage code here would mean
installing Pillow, trimesh and the fal client into Blender's site-packages on
every machine, to be broken again by the next Blender upgrade.

So the addon talks to `python -m services.stages` (or the frozen
aigenesis-cli.exe), which is the same code path the app and the farm use. Each
command prints one JSON object on stdout and progress on stderr, which is what
makes it usable from here: the panel reads the JSON, and the log lines go to the
console as they arrive.

Blender stays responsive because every operator is modal — the subprocess is read
by a thread into a queue, and a timer drains it. A retopo that takes two minutes
does not freeze the window.

Retopo runs in *this* Blender
-----------------------------
`--blender bpy.app.binary_path` is passed on every retopo call, so the remesh
happens in the build you are running rather than whichever install the app's
resolver would have found. On the USD Stage build that also means the remesher
and the stage editor agree about versions.

A queue, thumbnails, and the log in the panel
---------------------------------------------
Generation used to be "pick a file, watch the system console". That console is a
window nobody has open on Windows, so a five-minute run looked like nothing
happening at all, and the image you had picked was invisible once the browser
closed. So the images to generate from live in a queue on the window manager,
drawn as thumbnails with a per-image status; the progress lines the stages print
on stderr are kept in a ring buffer and drawn in the panel as well as the
console; and because a queue of one and a queue of twenty are the same thing to
the runner, batch generation is the same button.

Queued on the window manager rather than the scene so it is never written into a
.blend — a list of image paths from another machine is worse than an empty one.

A graph, in Blender's node editor
---------------------------------
The sidebar runs one stage at a time. The node tree further down runs a chain of
them: pick AIGenesis in a node editor, wire image → generator → retopo → package,
and Run Graph walks it downstream from the Image node for every queued image.
Each node is a stage in services/stages and holds that stage's arguments, which
is the only part of the app's canvas that can live here — its nodes are Qt
widgets, and none of that may be imported (see above). The graph is saved in the
.blend by Blender itself.
"""

bl_info = {
    "name": "AIGenesis Bridge",
    "author": "Mihira Studio",
    "version": (0, 1, 0),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > AIGenesis, and the USD Stage editor sidebar",
    "description": "Generate, retopologise and package 3D assets with AIGenesis",
    "category": "3D View",
}

import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from pathlib import Path

import bpy
import bpy.utils.previews
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty,
                       FloatProperty, IntProperty, PointerProperty,
                       StringProperty)
from bpy.types import (AddonPreferences, Menu, Node, NodeSocket, NodeTree,
                       Operator, Panel, PropertyGroup)

# Hidden on Windows so a generation does not flash a console window every time.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

CLI_NAME = "aigenesis-cli.exe" if sys.platform == "win32" else "aigenesis-cli"

# Stamped by build.py when it copies this file into the distribution: the build
# knows where it is being written, and this file is the only place that knowledge
# survives Blender's "Install from Disk", which copies the .py into the addons
# folder and so throws away every clue about where it came from. Empty in the
# repo, and empty is simply one fewer candidate below.
#
# It is an absolute path from the machine that built it, which is the limit of
# what it can be — a relative one would be resolved against Blender's addons
# folder after Install from Disk, not against the dist. So it is a hint, not an
# answer: copy the dist elsewhere and this points at the original, and the
# search below therefore tries the exe next to this file *first*. When neither
# works the operator sets the path once and the preference remembers it.
_SHIPPED_CLI = ""

# Stamped by build.py from FAL_MODELS in ui/nodes/model_node.py, the app's
# curated list. Empty in the repo, where the fallback below applies.
#
# Stamped rather than written by hand because a hand-written copy drifts and the
# drift is invisible until fal answers 404: "fal-ai/meshy/image-to-3d" was a
# plausible guess for the Meshy endpoint, and the button was simply dead. Nothing
# here may import the app (see the module docstring), so a copy of some kind is
# unavoidable — but a copy the build refreshes cannot go stale on its own.
_SHIPPED_MODELS = []

# The fallback, for a source checkout and for a build whose stamp did not take.
# Kept in step with the app by hand; the ids are what matter, and every one is
# checked against the app's list by the model-drift test.
#
# The app's multi-view entries (trellis/multi, hunyuan3d/v2/multi-view) are left
# out here and filtered at stamp time: they want several images under their own
# field names, and this operator submits exactly one, so they would fail on a
# missing field rather than do anything useful.
_BUILTIN_MODELS = [
    ("fal-ai/hunyuan3d-v3/image-to-3d", "Hunyuan3D v3 — Best Quality",
     "Highest quality, and the slowest"),
    ("fal-ai/tripo3d/h3.1/image-to-3d", "Tripo H3.1 — Fast, High-Res",
     "Fast, high resolution"),
    ("fal-ai/meshy/v6/image-to-3d", "Meshy-6 — Production Ready",
     "Exports glb, fbx, obj, usdz and stl natively"),
    ("fal-ai/trellis-2", "Trellis 2 — Versatile",
     "The same model the local ComfyUI path runs"),
    ("fal-ai/hyper3d/rodin/v2.5", "Rodin v2.5 — Realistic",
     "Realistic assets"),
    ("fal-ai/sam-3/3d-objects", "SAM 3D — Objects",
     "Segment-anything derived, objects"),
    ("fal-ai/tripo3d/tripo/v2.5/image-to-3d", "Tripo v2.5", "Previous Tripo"),
    ("fal-ai/hyper3d/rodin/v2", "Rodin v2", "Previous Rodin"),
    ("fal-ai/pixal3d", "Pixal3D", "Pixal3D"),
    ("fal-ai/hunyuan-3d/v3.1/pro/image-to-3d", "Hunyuan 3D Pro",
     "Hunyuan 3.1 pro"),
    ("fal-ai/hunyuan3d/v2", "Hunyuan3D v2", "Previous Hunyuan"),
    ("fal-ai/meshy/v6-preview/image-to-3d", "Meshy-6 Preview",
     "Cheaper Meshy preview pass"),
    ("fal-ai/sam-3/3d-body", "SAM 3D — Body", "Segment-anything derived, bodies"),
]

# Resolved at import, because the enum below is built in a class body.
FAL_MODELS = [tuple(m) for m in _SHIPPED_MODELS] or _BUILTIN_MODELS


# ── finding the workflows, and the FAL key ────────────────────────────────────

# Everything in this section is called from draw code, which Blender runs many
# times a second, and every one of them touches the disk: a glob of two folders,
# a .env read, a PATH walk inside shutil.which. On a machine whose PATH has a
# network entry on it that walk alone is tens of milliseconds, and the sidebar
# stuttered badly enough that clicking a workflow in the radio list often missed.
# Results are held for a moment instead of recomputed per redraw — long enough to
# cost nothing, short enough that installing a build is noticed while you are
# still looking at the panel.
_SCAN_TTL = 2.0
_SCANS: dict = {}


def _cached(key: tuple, build):
    """build()'s result for this key, recomputed at most every _SCAN_TTL."""
    got = _SCANS.get(key)
    now = time.monotonic()
    if got is not None and now - got[0] < _SCAN_TTL:
        return got[1]
    val = build()
    _SCANS[key] = (now, val)
    return val


CUSTOM_WF = "CUSTOM"

# Blender keeps no reference to the strings an EnumProperty items callback
# returns and frees them while the menu is still on screen, so the result is
# cached at module level. The first version of this did that much, but refilled
# the one list in place on every call, which frees the previous strings even
# though Blender may still be pointing at them — so a new list is built here and
# published only when the contents actually differ, and the lists it replaces are
# kept alive besides, for a menu that was open across a change.
#
# The in-place refill is a hazard rather than a diagnosis; what was measurably
# wrong is below it — _wf_number, and the context=None guard in the callback.
_WF_ITEMS: list = []
_WF_KEEP: list = []
# Custom... is pinned to 0 so that is the item an unset enum lands on, rather
# than whichever workflow happened to be found first.
_WF_NUMS: dict = {CUSTOM_WF: 0}


def _wf_number(identifier: str) -> int:
    """A stable number for one workflow, for the life of the session.

    A dynamic EnumProperty stores the item's *number*, not its identifier, and
    Blender assigns those by position when the items are 3-tuples. A workflow
    folder that gained a file therefore moved the selection to a different
    workflow without anything appearing to change. Numbers are handed out once
    per path here and never reused, so a selection keeps meaning what it meant.
    """
    if identifier not in _WF_NUMS:
        _WF_NUMS[identifier] = len(_WF_NUMS) + 1
    return _WF_NUMS[identifier]


def find_workflows(context) -> list:
    """The workflow .json files shipped with the build, or in a checkout.

    The build already carries image23d_fixed.json inside _internal/workflows, so
    asking the user to browse for a file they were handed is a step for nothing.
    Ordered and de-duplicated by name so the radio list is stable between
    redraws.
    """
    p = prefs(context)
    cli, _src = find_cli(p.cli_path)
    return _cached(("workflows", cli, p.repo_path),
                   lambda: _scan_workflows(cli, p.repo_path))


def _scan_workflows(cli: str, repo_path: str) -> list:
    dirs = []
    if cli:
        dirs.append(Path(cli).parent / "_internal" / "workflows")
    if repo_path:
        dirs.append(Path(bpy.path.abspath(repo_path)) / "workflows")

    out, seen = [], set()
    for folder in dirs:
        if not folder.is_dir():
            continue
        for got in sorted(folder.glob("*.json")):
            # .bak files sit next to the real ones in the shipped folder.
            if got.name in seen or got.suffix != ".json":
                continue
            seen.add(got.name)
            out.append((str(got), got.stem, str(got)))
    return out


def _workflow_items(self, context):
    global _WF_ITEMS
    # Blender is documented as calling an items callback with context None, and
    # it does so before the panel has drawn anything. It also calls it during a
    # reload, when this addon's preferences are momentarily not registered. Both
    # made prefs() raise, and an exception out of an items callback is not an
    # error the user gets told about — it is an empty menu.
    found = []
    try:
        found = find_workflows(context or bpy.context)
    except (AttributeError, KeyError, OSError):
        # Keep whatever was last known good rather than blanking the list.
        found = [item[:3] for item in _WF_ITEMS if item[0] != CUSTOM_WF]

    items = [(path, name, desc, "", _wf_number(path))
             for path, name, desc in found]
    items.append((CUSTOM_WF, "Custom...", "Point at a workflow .json yourself",
                  "", _wf_number(CUSTOM_WF)))
    if items != _WF_ITEMS:
        _WF_KEEP.append(_WF_ITEMS)
        del _WF_KEEP[:-4]
        _WF_ITEMS = items
    return _WF_ITEMS


def first_shipped_workflow(context=None) -> str:
    """The first workflow the build ships, or "".

    An items callback leaves Blender nothing to default to: the enum is unset
    until someone clicks it, so a fresh install resolved no workflow and the
    panel drew "No workflow found" — with an error icon — directly beneath a
    list that plainly contained one. The build ships exactly one workflow, so
    there is nothing for the user to weigh; the click was ceremony.

    Only consulted when the enum is empty, so an explicit choice is never
    overridden — the same rule the retopo combo follows for its own default.
    """
    try:
        items = _workflow_items(None, context)
    except Exception:
        return ""
    for entry in items:
        if entry[0] != CUSTOM_WF:
            return entry[0]
    return ""


def resolved_workflow(context) -> str:
    """The workflow the panel is currently pointing at, or ""."""
    p = prefs(context)
    if p.workflow_choice == CUSTOM_WF:
        got = bpy.path.abspath(p.workflow) if p.workflow else ""
        return got if got and Path(got).is_file() else ""
    got = p.workflow_choice or first_shipped_workflow(context)
    return got if got and Path(got).is_file() else ""


def comfy_root_source(context) -> tuple:
    """(root, where it came from) for the ComfyUI install, or ("", "").

    Only the two answers the addon can give without running anything: what the
    operator typed, and what the environment says. The rest of the search —
    beside the exe, $BUNDLE_ROOT, vendor/ComfyUI — belongs to
    comfy_server.find_install, and the CLI names whichever it picked in the log
    rather than the same guess being written twice and drifting.

    Mirrors find_cli and fal_key_source on purpose: the panel says which source
    won, so an install that is present but not the one you meant is visible
    rather than a surprise two minutes into a start.
    """
    p = prefs(context)
    if p.comfy_path:
        return bpy.path.abspath(p.comfy_path), "this panel"
    got = os.environ.get("COMFYUI_CUSTOM_PATH", "")
    if got:
        return got, "$COMFYUI_CUSTOM_PATH"
    return "", ""


def comfy_root_ok(root: str) -> bool:
    """Whether a folder looks like a portable ComfyUI.

    The same two things comfy_server.install_at requires. Checked here so a path
    with a typo in it is a line in the panel, not a failure a minute into a run.
    """
    if not root:
        return False
    base = Path(root)
    if not (base / "ComfyUI" / "main.py").is_file():
        return False
    return any((base / "python_embeded" / name).exists()
               for name in ("python.exe", "python"))


def comfy_up(url: str) -> bool:
    """Whether something is listening where a ComfyUI run would submit.

    A TCP connect, not a request: this answers "is the port bound", which is all
    that is needed to tell an operator the server is not there. A bound port may
    still be loading weights, and the stage itself handles that — the app's node
    makes the same distinction for the same reason.

    The addon cannot start ComfyUI: the app's ComfyUI node has a Start button and
    the launcher's service manager starts it too, but nothing here spawns it, so
    running this from Blender against a machine where the app was never launched
    fails every time. Saying so up front is the difference between a wrong URL and
    a server nobody started.
    """
    parsed = urllib.parse.urlsplit(url or "")
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return _cached(("comfy_up", host, port), lambda: _port_bound(host, port))


def _port_bound(host: str, port: int) -> bool:
    """bind() locally, connect() remotely — the app's own measurement.

    ComfyUIWidget.port_in_use() records why: on Windows, connecting to a *closed*
    loopback port does not refuse, it burns the whole timeout (405ms against a
    400ms cap). This is called from draw code, so a 400ms answer every couple of
    seconds would be the same sidebar hitch the scan cache exists to remove. A
    bind answers in under a millisecond. Duplicated rather than imported for the
    reason the module docstring gives: nothing here may import the app.
    """
    if host in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
        probe = socket.socket()
        try:
            probe.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True
        finally:
            probe.close()
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError:
        return False


def fal_key_source(context) -> tuple:
    """(key, where it came from) for the FAL key, or ("", "").

    Mirrors find_cli deliberately: the panel says which one is in play, so a key
    that is present but stale is visible rather than a 401 later. The .env check
    is why the addon does not simply demand its own field be filled — a source
    checkout already has a working key the stage will load on its own.
    """
    p = prefs(context)
    if p.fal_key:
        return p.fal_key, "this panel"
    got = os.environ.get("FAL_KEY", "")
    if got:
        return got, "$FAL_KEY"
    cli, _src = find_cli(p.cli_path)
    # The .env read below is the part worth not doing per redraw.
    return _cached(("falkey", cli, p.repo_path),
                   lambda: _scan_fal_env(cli, p.repo_path))


def _scan_fal_env(cli: str, repo_path: str) -> tuple:
    roots = [Path(cli).parent] if cli else []
    if repo_path:
        roots.append(Path(bpy.path.abspath(repo_path)))
    for root in roots:
        env_file = root / ".env"
        try:
            if env_file.is_file() and "FAL_KEY=" in env_file.read_text(
                    encoding="utf-8", errors="replace"):
                return "", f".env beside {root.name}"
        except OSError:
            pass
    return "", ""


# ── preferences ───────────────────────────────────────────────────────────────

class AigPrefs(AddonPreferences):
    bl_idname = __name__

    cli_path: StringProperty(
        name="aigenesis-cli.exe",
        subtype="FILE_PATH",
        description="The frozen CLI shipped beside AIGenesis.exe — the exe itself "
                    "or the folder holding it. Leave empty to search "
                    "$AIGENESIS_CLI, the build this addon shipped with, this "
                    "addon's folder and PATH, or to run from a source checkout",
    )
    repo_path: StringProperty(
        name="Repo",
        subtype="DIR_PATH",
        description="Source checkout, used when no CLI exe is set",
    )
    python_path: StringProperty(
        name="Python",
        default="python",
        description="Interpreter that can import the repo's dependencies. NOT "
                    "Blender's own — it has no Pillow, trimesh or fal client",
    )
    # Which generator the Generate section drives. A radio in the panel rather
    # than two always-visible buttons, so what will run is readable at a glance
    # and each backend shows only its own settings — the FAL key has nothing to
    # do with a ComfyUI run and asking for it there was noise.
    backend: EnumProperty(
        name="Backend",
        items=[
            ("FAL", "fal.ai", "Hosted image-to-3D. Needs a FAL key and credit"),
            ("COMFY", "ComfyUI", "Local Trellis2 through a running ComfyUI server"),
        ],
        default="FAL",
    )
    fal_model: EnumProperty(
        name="Model", items=FAL_MODELS, default=FAL_MODELS[0][0],
        description="Which hosted model to send the image to",
    )
    fal_key: StringProperty(
        name="FAL key",
        subtype="PASSWORD",
        description="key_id:key_secret from fal.ai. Falls back to $FAL_KEY, or a "
                    ".env beside the CLI or the repo",
    )
    comfy_url: StringProperty(
        name="ComfyUI URL",
        default="http://127.0.0.1:8188",
    )
    comfy_path: StringProperty(
        name="ComfyUI install",
        subtype="DIR_PATH",
        description="The folder holding ComfyUI/ and python_embeded/. Empty lets "
                    "the CLI find it: $COMFYUI_CUSTOM_PATH, then beside the exe, "
                    "then vendor/ComfyUI. Set this when it lives somewhere else",
    )
    workflow_choice: EnumProperty(
        name="Workflow", items=_workflow_items,
        description="A workflow shipped with the build, or a file of your own",
    )
    workflow: StringProperty(
        name="Workflow file",
        subtype="FILE_PATH",
        description="ComfyUI workflow .json (editor or API format), used when the "
                    "choice above is Custom",
    )
    out_dir: StringProperty(
        name="Output",
        subtype="DIR_PATH",
        description="Where results are written. Empty uses "
                    "Documents/AIGenesis/output, the same default as the app",
    )
    # How the panel draws, kept here rather than on the session state because
    # they are a taste, set once, and worth surviving a restart.
    thumb_scale: FloatProperty(
        name="Thumbnail size", default=4.0, min=1.0, max=10.0,
        description="How large queued images are drawn in the sidebar",
    )
    log_lines: IntProperty(
        name="Log lines", default=12, min=3, max=60,
        description="How many of the most recent progress lines the panel keeps "
                    "on screen",
    )

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "cli_path")
        # What the search actually resolved to, and which candidate won. Without
        # this the discovery is invisible: a stale $AIGENESIS_CLI pointing at an
        # old build would look identical to a working install until a stage
        # behaved oddly.
        found, source = find_cli(self.cli_path)
        if found:
            col.label(text=f"Using {found}  ({source})", icon="CHECKMARK")
        box = col.box()
        box.label(text="Or run from source:")
        box.prop(self, "repo_path")
        box.prop(self, "python_path")
        col.separator()
        # The generator settings live in the sidebar panel, next to the button
        # that uses them; these are the machine-wide ones worth setting once.
        col.prop(self, "fal_key")
        col.prop(self, "comfy_url")
        col.prop(self, "comfy_path")
        # Same reasoning as the CLI line above: say which source won, and say so
        # before a start rather than after one fails.
        root, root_src = comfy_root_source(context)
        if root and comfy_root_ok(root):
            col.label(text=f"Using {root}  ({root_src})", icon="CHECKMARK")
        elif root:
            col.label(text=f"No ComfyUI/main.py and python_embeded/ under {root} "
                           f"({root_src})", icon="ERROR")
        col.prop(self, "out_dir")
        col.separator()
        row = col.row(align=True)
        row.prop(self, "thumb_scale")
        row.prop(self, "log_lines")
        if not found and not self.repo_path:
            col.label(text=f"No {CLI_NAME} found and no repo set — set one before "
                           f"running anything", icon="ERROR")


def prefs(context) -> AigPrefs:
    return context.preferences.addons[__name__].preferences


# ── the log and the progress the panel shows ──────────────────────────────────

# A module level ring buffer rather than a string property on the scene: the
# timer appends a line every few hundred milliseconds, and a property write per
# line would push an undo step per line and dirty the .blend for a log.
_LOG: list = []
_LOG_MAX = 400


class _Progress:
    """What is running right now, for the panel's status line.

    One instance, because one stage runs at a time — the operators' poll() below
    refuses to start a second while this one is busy, which is also what greys
    the buttons out while a batch is working.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.label = ""      # which stage, e.g. "fal generate"
        self.item = ""       # which unit of work, e.g. "hero_prop.png · Retopo"
        self.node = ""       # the graph node running, drawn on the node itself
        self.line = ""       # the newest progress line
        self.index = 0
        self.total = 0
        self.started = 0.0

    @property
    def running(self) -> bool:
        return bool(self.label)

    def elapsed(self) -> float:
        return time.monotonic() - self.started if self.started else 0.0


_PROGRESS = _Progress()


def log_line(line: str) -> None:
    """One line into the panel's log, and to the console as it always went.

    The console print stays: it is the only record that survives a crash, and it
    is where a developer with a terminal open is already looking.
    """
    print(f"[AIGenesis] {line}")
    _LOG.append(line)
    del _LOG[:-_LOG_MAX]


def _redraw() -> None:
    """Repaint the sidebars this addon draws in.

    A modal timer redraws nothing on its own, so without this the log would only
    appear when the mouse happened to pass over the sidebar — which is how the
    old console-only progress felt even after it was on screen. The node editor
    is in the list for the same reason twice over: its panel holds the log, and
    the node that is running says so on itself.
    """
    wm = getattr(bpy.context, "window_manager", None)
    for window in getattr(wm, "windows", ()) or ():
        for area in window.screen.areas:
            if area.type in ("VIEW_3D", "USD_STAGE", "NODE_EDITOR"):
                area.tag_redraw()


# ── image thumbnails ──────────────────────────────────────────────────────────

# Blender will not draw a file on disk as an icon; a preview collection is the
# supported route, and it is lazy — nothing is read until the panel asks for an
# icon_id, so queueing forty images costs forty dictionary entries.
_PREVIEWS = None


def preview_icon(path: str) -> int:
    """An icon id for an image on disk, or 0 when there is none.

    0 means "no icon" to template_icon, so a PSD or a file that has since been
    moved degrades to a generic image icon instead of raising in a draw handler,
    which in Blender means a panel that never paints again.
    """
    if _PREVIEWS is None or not path:
        return 0
    got = _PREVIEWS.get(path)
    if got is None:
        try:
            got = _PREVIEWS.load(path, path, "IMAGE")
        except Exception as e:  # KeyError on a duplicate, OSError on the read
            print(f"[AIGenesis] no thumbnail for {path}: {e}")
            return 0
    return got.icon_id


# ── the generate queue ────────────────────────────────────────────────────────

_STATUS_ICON = {
    "PENDING": "TIME",
    "RUNNING": "PLAY",
    "DONE": "CHECKMARK",
    "FAILED": "ERROR",
}


class AigImage(PropertyGroup):
    """One image waiting to be generated from, and how its run went."""

    path: StringProperty(subtype="FILE_PATH")
    status: EnumProperty(
        items=[("PENDING", "Pending", "Not sent yet"),
               ("RUNNING", "Running", "Being generated now"),
               ("DONE", "Done", "Imported"),
               ("FAILED", "Failed", "See the note and the log")],
        default="PENDING")
    note: StringProperty(default="")
    result: StringProperty(subtype="FILE_PATH", default="")


class AigState(PropertyGroup):
    """Session state: the queue, and whether the log is unrolled.

    Lives on the window manager, so it is never saved into a .blend. A queue of
    absolute image paths from someone else's machine would be worse than an empty
    one, and a log from last week is noise.
    """

    images: CollectionProperty(type=AigImage)
    show_log: BoolProperty(
        name="Log", default=True,
        description="Show the progress lines the stages print")
    comfy_pid: IntProperty(
        name="ComfyUI pid", default=0,
        description="The server this addon started, so Stop stops that one and "
                    "not a ComfyUI somebody else is using")


def state(context):
    """The session state, or None before register() has attached it."""
    return getattr(context.window_manager, "aigenesis", None)


def queue_item(context, path: str):
    """The queue entry for a path, looked up rather than held on to.

    A Blender property reference can be invalidated by anything that touches the
    collection, and the operators here run for minutes; the path is the key.
    """
    st = state(context)
    for item in getattr(st, "images", ()) or ():
        if item.path == path:
            return item
    return None


def add_images(context, paths) -> int:
    """Queue images, skipping the ones already in it, and return how many landed."""
    st = state(context)
    if st is None:
        return 0
    have = {item.path for item in st.images}
    added = 0
    for path in paths:
        if not path or path in have or not Path(path).is_file():
            continue
        item = st.images.add()
        item.path = path
        item.name = Path(path).name
        have.add(path)
        added += 1
    _redraw()
    return added


def _picked_paths(op) -> list:
    """Every image chosen in a file browser: the multi-selection, or the one file.

    `files` is what makes a batch possible — Blender fills it whenever the
    operator declares it, so one browser serves "this image" and "these twenty".
    """
    directory = bpy.path.abspath(op.directory) if getattr(op, "directory", "") else ""
    names = [f.name for f in getattr(op, "files", ()) if f.name]
    if directory and names:
        return [str(Path(directory) / name) for name in names]
    return [bpy.path.abspath(op.filepath)] if getattr(op, "filepath", "") else []


# ── finding the CLI ───────────────────────────────────────────────────────────

def _as_cli(where: str) -> str:
    """A usable CLI path from a file *or* a folder, or "" if there is none.

    Both spellings are accepted everywhere a path is read, because "the exe" and
    "the folder the exe is in" are equally natural things to have put in an
    environment variable, and guessing wrong should not be a silent no-op.
    """
    if not where:
        return ""
    got = Path(where.strip().strip('"'))
    if got.is_dir():
        got = got / CLI_NAME
    return str(got) if got.is_file() else ""


def find_cli(pref_path: str = "") -> tuple:
    """(path, where it came from), or ("", "") — the CLI search, in priority order.

    An explicit preference wins, then the environment, then the build that
    shipped this file, then a build this file is sitting inside, then PATH. The
    order is most-specific-first: a machine with several builds should obey the
    one the operator named, and a machine with none should still work if the exe
    is on PATH.

    Cached briefly, because the panel calls this three times per redraw and the
    PATH walk at the end of it is not free.
    """
    return _cached(("cli", pref_path, os.environ.get("AIGENESIS_CLI", "")),
                   lambda: _search_cli(pref_path))


def _search_cli(pref_path: str) -> tuple:
    candidates = [
        (pref_path, "the addon preferences"),
        (os.environ.get("AIGENESIS_CLI", ""), "$AIGENESIS_CLI"),
        # Above the stamp deliberately. This fires when the addon is loaded in
        # place from the distribution — the output folder registered as a Scripts
        # path — and it is the only candidate that survives the folder being
        # *moved*, because it is relative to this file rather than absolute.
        # _SHIPPED_CLI is an absolute path recorded on the machine that built it,
        # so on a copied dist it is either missing or, worse, still present and
        # pointing at the build it was copied from: a second dist on the same
        # machine would silently run the older exe sitting beside the addon it
        # was not shipped with. Nearest-first is the only order that cannot do
        # that.
        (str(Path(__file__).parent), "the folder this addon is in"),
        (_SHIPPED_CLI, "the path stamped in at build time"),
    ]
    for raw, source in candidates:
        got = _as_cli(bpy.path.abspath(raw) if raw.startswith("//") else raw)
        if got:
            return got, source
    # Last, and computed only if it is reached: shutil.which walks every entry on
    # PATH, and a PATH with a network share on it makes that a visible pause.
    got = _as_cli(shutil.which(CLI_NAME) or "")
    return (got, "PATH") if got else ("", "")


def _command(context, args: list) -> tuple:
    """(argv, cwd, env) for one stage invocation.

    Two shapes, because a studio machine has the frozen build and a developer has
    the checkout, and neither should have to pretend to be the other.
    """
    p = prefs(context)
    env = dict(os.environ)
    if p.fal_key:
        env["FAL_KEY"] = p.fal_key

    cli, _source = find_cli(p.cli_path)
    if cli:
        # cwd is the exe's folder so the frozen build resolves _internal/ and its
        # sibling tools (usd-packager, comfyui) the same way AIGenesis.exe does.
        return [cli] + args, str(Path(cli).parent), env

    repo = bpy.path.abspath(p.repo_path) if p.repo_path else ""
    if not repo or not Path(repo, "services").is_dir():
        stamped = (f" The path stamped in at build time was {_SHIPPED_CLI}, "
                   f"which is not there — if you copied the distribution, point "
                   f"the CLI path at {CLI_NAME} inside your copy."
                   if _SHIPPED_CLI and not _as_cli(_SHIPPED_CLI) else "")
        raise RuntimeError(
            f"No AIGenesis CLI found. Looked at the addon preferences, "
            f"$AIGENESIS_CLI, this addon's folder, the build-time path and PATH "
            f"for {CLI_NAME}.{stamped} Set the CLI, or point Repo at a checkout "
            f"containing services/, in the addon preferences.")
    python = bpy.path.abspath(p.python_path) if os.sep in p.python_path else p.python_path
    return [python, "-m", "services.stages"] + args, repo, env


# ── running a stage without freezing Blender ──────────────────────────────────

class _Run:
    """One subprocess, its output drained by a thread.

    A reader thread rather than polling the pipe: a blocking read on Windows has
    no timeout, and a modal operator that blocks in its timer is the freeze this
    whole design exists to avoid.
    """

    def __init__(self, argv, cwd, env):
        self.lines: queue.Queue = queue.Queue()
        self.stdout: list = []
        # stderr is kept as well as queued. The queue is consumed by the modal
        # timer for the panel's status line, which only remembers the newest
        # line; error() below needs to look back over several.
        self.stderr: list = []
        self.proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace", creationflags=_NO_WINDOW,
        )
        self._threads = [
            threading.Thread(target=self._drain, args=(self.proc.stdout, True),
                             daemon=True),
            threading.Thread(target=self._drain, args=(self.proc.stderr, False),
                             daemon=True),
        ]
        for t in self._threads:
            t.start()

    def _drain(self, pipe, is_stdout: bool):
        for line in iter(pipe.readline, ""):
            if is_stdout:
                self.stdout.append(line)
            else:
                line = line.rstrip("\n")
                self.stderr.append(line)
                del self.stderr[:-400]
                self.lines.put(line)
        pipe.close()

    def poll(self):
        return self.proc.poll()

    def error(self) -> str:
        """The stage's own error message, whole, or "".

        The CLI prints `error: <message>` on stderr for an expected failure and
        exits 1, and that message can run to several lines — ComfyUI's names the
        URL on the first line and says what to do about it on the second. The
        failure used to be reported as the newest stderr line alone, which is the
        *last* of those: "Start it first, or pass --url for a server elsewhere",
        with the half that said what was unreachable dropped. Everything from the
        marker to the end of the output is the message.
        """
        for i in range(len(self.stderr) - 1, -1, -1):
            if self.stderr[i].startswith("error: "):
                block = [self.stderr[i][len("error: "):]] + self.stderr[i + 1:]
                return " ".join(ln.strip() for ln in block if ln.strip())
        return ""

    def result(self) -> dict:
        """The JSON object the stage printed, or {} when it printed a bare path.

        Tolerant of leading noise on stdout: only the last non-empty line is
        parsed, because a stage's own print is the last thing it does.
        """
        text = "".join(self.stdout).strip()
        if not text:
            return {}
        last = [ln for ln in text.splitlines() if ln.strip()][-1]
        try:
            got = json.loads(last)
            return got if isinstance(got, dict) else {"value": got}
        except ValueError:
            return {"path": last.strip()}

    def cancel(self):
        if self.proc.poll() is None:
            self.proc.terminate()


# argparse's own words for "I have never heard of that subcommand".
_NO_SUCH_COMMAND = re.compile(r"invalid choice: '([A-Za-z0-9_-]+)'")


def _explain_stale_cli(context, note: str) -> str:
    """Turn argparse's "invalid choice" into the thing the operator has to do.

    Every button shells out to whichever aigenesis-cli was resolved, and a build
    made before a command existed answers with argparse's own error — accurate
    and useless: `argument stage: invalid choice: 'comfyui-serve'`. It reads as a
    broken addon rather than as an exe older than the button, which is the one
    failure the addon's own version cannot prevent: the .py is installed into
    Blender by hand and the exe is not.

    The missing command is the one thing argparse does name, so the note can say
    which CLI is too old and where that CLI came from — the same question the
    preferences answer, for the same reason.
    """
    match = _NO_SUCH_COMMAND.search(note or "")
    if not match:
        return note
    cli, source = find_cli(prefs(context).cli_path)
    where = f" Using {cli} (found via {source})." if cli else ""
    # Deliberately not "set Repo": _command() only falls through to a checkout
    # when *no* exe resolves at all, and a shipped addon carries a stamped path,
    # so that advice would not work on the machine most likely to see this.
    return (f"This CLI has no '{match.group(1)}' command — the build predates "
            f"it.{where} Rebuild the app, or point the CLI path in the addon "
            f"preferences at a build that has the command.")


class _StageOperator(Operator):
    """Base for every operator here: run one or more stages, report as they go.

    A subclass provides build_args() and finished(). One with several units of
    work overrides items() — a queue of twenty images is the same machinery as a
    single retopo, one subprocess at a time — and one whose result needs a second
    command calls then() from finished().

    Everything about staying responsive, streaming the log into the panel, and
    failing legibly is handled once, here.
    """

    bl_options = {"REGISTER", "UNDO"}

    label = "stage"

    @classmethod
    def poll(cls, context):
        # One stage at a time: two of these would fight over _PROGRESS, and two
        # ComfyUI jobs would fight over the GPU. It is also what greys the
        # buttons out while a batch works, which is half the feedback.
        return not _PROGRESS.running

    # ── what a subclass fills in ─────────────────────────────────────────────

    def items(self, context) -> list:
        """The units of work. One None by default: a single, itemless run."""
        return [None]

    def build_args(self, context) -> list:
        """The stage arguments for self._item."""
        raise NotImplementedError

    def finished(self, context, data: dict):
        """Handle the result for self._item. May call then()."""
        raise NotImplementedError

    def item_label(self, item) -> str:
        """What to call this unit of work in the panel."""
        return ""

    def item_started(self, context, item):
        pass

    def item_ended(self, context, item, ok: bool, note: str):
        pass

    def then(self, args: list, handler):
        """Queue a second command for the item being worked on.

        The fal path needs it: the model answers with a URL and the download is
        another stage. Running it through the engine rather than with a blocking
        subprocess.run in finished() is what keeps a batch of twenty from
        freezing Blender for the length of twenty downloads.
        """
        self._next = (list(args), handler)

    # ── the engine ───────────────────────────────────────────────────────────

    def execute(self, context):
        self._items = list(self.items(context))
        self._item = None
        self._index = -1
        self._run = None
        self._timer = None
        self._next = None
        self._handler = self.finished
        self._ok = 0
        self._failed = 0
        self._error = ""
        self._line = ""
        if not self._items:
            self.report({"WARNING"}, f"{self.label}: nothing to do")
            return {"CANCELLED"}

        _PROGRESS.reset()
        _PROGRESS.label = self.label
        _PROGRESS.total = len(self._items)
        log_line(f"── {self.label}: {len(self._items)} job(s) ──")

        wm = context.window_manager
        wm.progress_begin(0, 100)
        self._timer = wm.event_timer_add(0.2, window=context.window)
        # The first command starts before the modal handler is added, so a run
        # that dies immediately — no CLI, an unreadable image — can return
        # CANCELLED without having left a modal handler behind waiting for a
        # subprocess that was never launched.
        if not self._start_item(context):
            return self._finish(context)
        wm.modal_handler_add(self)
        self.report({"INFO"}, f"AIGenesis: {self.label} started")
        return {"RUNNING_MODAL"}

    def _start_item(self, context) -> bool:
        """Advance to the next item and start its first command.

        False when the list is exhausted. An item whose arguments cannot even be
        built is failed and skipped, so one unreadable image does not end a batch
        of twenty.
        """
        while True:
            self._index += 1
            if self._index >= len(self._items):
                return False
            self._item = self._items[self._index]
            _PROGRESS.index = self._index + 1
            _PROGRESS.item = self.item_label(self._item)
            _PROGRESS.started = time.monotonic()
            context.window_manager.progress_update(
                int(100 * self._index / max(1, len(self._items))))
            self.item_started(context, self._item)
            try:
                args = self.build_args(context)
            except Exception as e:
                self._fail(context, f"{type(e).__name__}: {e}")
                continue
            if not args:
                # Nothing to shell out for. A graph of only local nodes — an
                # image straight into an import — is finished the moment it is
                # planned, and that is a success, not an empty run.
                self._succeed(context)
                continue
            if self._start(context, args, self.finished):
                return True

    def _start(self, context, args: list, handler) -> bool:
        """Launch one command for the current item."""
        try:
            argv, cwd, env = _command(context, args)
        except Exception as e:
            self._fail(context, str(e))
            return False
        log_line(" ".join(str(a) for a in argv))
        try:
            self._run = _Run(argv, cwd, env)
        except FileNotFoundError as e:
            self._fail(context, f"Could not start the CLI: {e}")
            return False
        except Exception as e:
            self._fail(context, f"{type(e).__name__}: {e}")
            return False
        self._handler = handler
        _redraw()
        return True

    def _drain(self, context):
        """Move whatever the stage has said into the log and the status bar."""
        got = False
        while self._run is not None:
            try:
                line = self._run.lines.get_nowait()
            except queue.Empty:
                break
            if not line.strip():
                continue
            self._line = line.strip()
            log_line(self._line)
            got = True
        if got:
            _PROGRESS.line = self._line
            context.workspace.status_text_set(f"AIGenesis: {self._line[:120]}")

    def _fail(self, context, note: str):
        note = _explain_stale_cli(context, note)
        self._failed += 1
        self._error = note
        log_line(f"{self.label} failed — {note}")
        self.item_ended(context, self._item, False, note)
        _redraw()

    def _succeed(self, context, note: str = ""):
        self._ok += 1
        self.item_ended(context, self._item, True, note)
        _redraw()

    def modal(self, context, event):
        if event.type == "ESC":
            if self._run is not None:
                self._run.cancel()
            log_line(f"{self.label} cancelled")
            self._end(context)
            self.report({"WARNING"}, f"{self.label} cancelled")
            return {"CANCELLED"}
        if event.type != "TIMER":
            return {"PASS_THROUGH"}

        self._drain(context)
        code = self._run.poll() if self._run is not None else 0
        if code is None:
            # The elapsed seconds in the panel only move if something repaints.
            _redraw()
            return {"RUNNING_MODAL"}

        data = self._run.result() if self._run is not None else {}
        stage_error = self._run.error() if self._run is not None else ""
        self._run = None
        if code != 0:
            self._fail(context, data.get("error") or stage_error or self._line
                       or f"exit code {code}")
        else:
            self._next = None
            try:
                self._handler(context, data)
            except Exception as e:
                self._fail(context, f"{type(e).__name__}: {e}")
            else:
                if self._next:
                    args, handler = self._next
                    self._next = None
                    if self._start(context, args, handler):
                        return {"RUNNING_MODAL"}
                else:
                    self._succeed(context)

        if self._start_item(context):
            return {"RUNNING_MODAL"}
        return self._finish(context)

    def _finish(self, context):
        ok, failed, total = self._ok, self._failed, len(self._items)
        self._end(context)
        if total > 1:
            # A batch reports the tally; which image failed and why is on its
            # thumbnail and in the log, where both can be read afterwards.
            self.report({"WARNING" if failed else "INFO"},
                        f"{self.label}: {ok} done, {failed} failed")
            return {"FINISHED"} if ok else {"CANCELLED"}
        if failed:
            self.report({"ERROR"}, f"{self.label} failed — {self._error}")
            return {"CANCELLED"}
        return {"FINISHED"}

    def _end(self, context):
        if self._run is not None:
            self._run.cancel()
            self._run = None
        wm = context.window_manager
        if self._timer is not None:
            wm.event_timer_remove(self._timer)
            self._timer = None
        wm.progress_end()
        context.workspace.status_text_set(None)
        _PROGRESS.reset()
        _redraw()


# ── helpers ───────────────────────────────────────────────────────────────────

def _default_out_dir() -> Path:
    """Documents/AIGenesis/output — where the app puts results too.

    Mirrors config.default_output_dir(), which cannot be imported here, and whose
    docstring records exactly the bug this addon still had: falling back to
    tempfile.mkdtemp() left a finished batch in %TEMP%\\aigenesis_xxxxxxxx under a
    random name that existed only in this session's log. Storage Sense is entitled
    to delete that, and closing Blender lost the only record of where it was.
    Somewhere the user can find again, and not under the addon or the app: a
    frozen install can live in Program Files, and results are the user's
    documents, not the app's.
    """
    base = Path(os.environ.get("USERPROFILE") or Path.home())
    docs = base / "Documents"
    return (docs if docs.is_dir() else base) / "AIGenesis" / "output"


def _out_dir(context) -> str:
    p = bpy.path.abspath(prefs(context).out_dir) if prefs(context).out_dir else ""
    dest = Path(p) if p else _default_out_dir()
    dest.mkdir(parents=True, exist_ok=True)
    return str(dest)


def _package_dir(out_dir: str, asset: str) -> str:
    """A directory of its own for one USD package.

    A USD package is a tree, and everything that consumes one treats the master
    layer's *folder* as the package: `api.asset_library.zip_package` uploads
    `master.parent` whole, and the library then picks the root layer by matching
    a layer's stem against its parent directory's name. Two assets packaged into
    one folder are therefore not two packages — they are one corrupted one, and
    pushing either would upload both under a single name.

    The app's node never hits this because its default is a temp directory per
    asset. The addon writes into a folder the operator chose and keeps using, so
    it has to make the per-asset level itself.

    Mirrors services.stages.usd_packager.package_dir, including its `_usd`
    suffix, so a folder written from Blender and one written by the app's batch
    are laid out identically. Not imported, for the reason the module docstring
    gives — but mirrored to the character, because a copy that only nearly agrees
    is how this repo has been bitten before (the fal model list, the ComfyUI
    flags). The drift test checks the two against each other.
    """
    return str(Path(out_dir) / f"{_usd_safe_name(asset)}_usd")


def _usd_safe_name(name: str) -> str:
    """usd_safe_name from services.stages.usd_packager, kept in step by hand.

    A USD prim path segment must match [A-Za-z_][A-Za-z0-9_]*. Accents are folded
    rather than replaced, so "Sürya" becomes Surya and not S_rya — studio asset
    names are not all ASCII. The character class is ASCII-only on purpose: str
    methods like isalnum() accept 'é', which USD does not.
    """
    folded = unicodedata.normalize("NFKD", (name or "").strip())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", folded).strip("_")
    cleaned = re.sub(r"_{2,}", "_", cleaned)
    if not cleaned:
        return "asset"
    if cleaned[0].isdigit():
        return f"_{cleaned}"          # an identifier cannot start with a digit
    return cleaned


def _import_mesh(path: str, context, name: str = "") -> list:
    """Bring a result file into the scene and return the new objects.

    The new objects are renamed, because an importer names them after whatever
    the exporter called its nodes and a generator has no reason to have called
    them anything useful — a Hunyuan3D GLB arrives as an object named "material".
    Callers pass what the user would recognise (the source image, the object that
    was remeshed); the result file's stem is the fallback, still better than the
    GLB's own idea. Blender appends .001 itself when a name is taken, so several
    objects from one file stay distinguishable.
    """
    before = set(bpy.data.objects)
    ext = Path(path).suffix.lower()
    if ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=path)
    elif ext == ".obj":
        bpy.ops.wm.obj_import(filepath=path)
    else:
        raise RuntimeError(f"Nothing here imports {ext} — the file is at {path}")

    new = [o for o in bpy.data.objects if o not in before]
    label = name or Path(path).stem
    for o in new:
        o.name = label
        # Mesh data too, so the outliner's data layer does not keep the old name.
        # Guarded: an imported empty or light has data this cannot be set on.
        try:
            o.data.name = label
        except AttributeError:
            pass
    return new


def _export_selection(context, name: str = "selection") -> str:
    """Selected objects to a temp GLB, for a stage that reads a file.

    GLB because it is what every stage downstream expects, and because it is the
    one format the app guarantees on the graph.
    """
    if not context.selected_objects:
        raise RuntimeError("Nothing selected.")
    out = Path(tempfile.mkdtemp(prefix="aig_sel_")) / f"{name}.glb"
    bpy.ops.export_scene.gltf(filepath=str(out), export_format="GLB",
                              use_selection=True)
    return str(out)


# ── operators ─────────────────────────────────────────────────────────────────

def _pending(context) -> list:
    """The queued images that have not been generated from yet.

    Re-running skips what is already imported, so a batch where two of twenty
    failed sends two images rather than twenty again.
    """
    st = state(context)
    return [item.path for item in getattr(st, "images", ()) or ()
            if item.status != "DONE"]


class _QueueGenerate(_StageOperator):
    """Generate from every queued image, one subprocess at a time.

    Both backends share this: the queue, the thumbnails, the per-image status and
    the batching are the same in either case, and only the command differs. One
    at a time rather than in parallel because ComfyUI has one GPU and fal charges
    per call — a batch is meant to be left running, not to be fast.
    """

    # Declared on the mixin and inherited: Blender collects annotations up the
    # class tree, so both generators get the same browser. `files` is what makes
    # the batch possible — with it declared, one browser serves "this image" and
    # "these twenty".
    filepath: StringProperty(subtype="FILE_PATH", options={"HIDDEN", "SKIP_SAVE"})
    directory: StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement,
                              options={"HIDDEN", "SKIP_SAVE"})
    filter_image: BoolProperty(default=True, options={"HIDDEN"})
    filter_folder: BoolProperty(default=True, options={"HIDDEN"})

    def unready(self, context) -> str:
        """Why this backend cannot run, or "".

        Checked before the file browser opens, not after: failing once the images
        are chosen wastes the choice, and the message the stage itself raises
        names the app's Generate node, which does not exist here.
        """
        return ""

    def invoke(self, context, event):
        why = self.unready(context)
        if why:
            self.report({"ERROR"}, why)
            return {"CANCELLED"}
        # An empty queue asks for images, so generating from one image is still
        # one click; a queue with something in it just runs, because the
        # thumbnails on screen are what the button is about.
        if not _pending(context):
            context.window_manager.fileselect_add(self)
            return {"RUNNING_MODAL"}
        return self.execute(context)

    def items(self, context):
        # Whatever the browser returned joins the queue first, so it is on screen
        # with the rest of the batch rather than being a hidden extra job.
        add_images(context, _picked_paths(self))
        return _pending(context)

    def item_label(self, item) -> str:
        return Path(item).name

    def item_started(self, context, item):
        entry = queue_item(context, item)
        if entry:
            entry.status = "RUNNING"
            entry.note = ""

    def item_ended(self, context, item, ok: bool, note: str):
        entry = queue_item(context, item)
        if entry:
            entry.status = "DONE" if ok else "FAILED"
            entry.note = note

    def _imported(self, context, mesh: str):
        """Bring a result in and record it against the image it came from."""
        objs = _import_mesh(mesh, context, Path(self._item).stem)
        entry = queue_item(context, self._item)
        if entry:
            entry.result = mesh
        log_line(f"imported {len(objs)} object(s) from {Path(mesh).name}")
        self.report({"INFO"},
                    f"Imported {len(objs)} object(s) from {Path(mesh).name}")


class AIG_OT_generate_fal(_QueueGenerate):
    bl_idname = "aigenesis.generate_fal"
    bl_label = "Generate (fal.ai)"
    bl_description = ("Send the queued images to a hosted image-to-3D model and "
                      "import the results")
    label = "fal generate"

    def unready(self, context):
        key, source = fal_key_source(context)
        if not key and not source:
            return ("No FAL key. Paste it in the sidebar under Generate > fal.ai, "
                    "or set $FAL_KEY.")
        return ""

    def build_args(self, context):
        self._out = _out_dir(context)
        return ["fal-generate", self._item,
                "--model", prefs(context).fal_model, "--json"]

    def finished(self, context, data):
        url = data.get("model_url") or data.get("path", "")
        if not url:
            raise RuntimeError("The model returned no mesh URL.")
        # A hosted URL, so it has to come down before Blender can open it, and
        # fetch is a stage too — which keeps the download logic in one place.
        # Queued through the engine rather than run inline, so a batch of twenty
        # does not stop painting for the length of twenty downloads.
        self.then(["fetch", url, "--out", self._out,
                   "--ext", data.get("format") or "glb"], self.downloaded)

    def downloaded(self, context, data):
        local = data.get("path", "")
        if not local or not Path(local).is_file():
            raise RuntimeError("The download produced no file.")
        self._imported(context, local)


class AIG_OT_comfy_start(_StageOperator):
    bl_idname = "aigenesis.comfy_start"
    bl_label = "Start ComfyUI"
    bl_description = ("Start the bundled ComfyUI server and leave it running. "
                      "Generating needs a server answering at the ComfyUI URL, "
                      "and until now only the app could start one")
    label = "comfyui-serve"

    def build_args(self, context):
        p = prefs(context)
        # A long wait on purpose. The server is detached, so what this waits for
        # is only the report: measured at over 90 seconds on a checkout with a
        # large custom_nodes folder, where the 25s default would have said "still
        # starting" every single time and taught the operator to ignore it. Esc
        # stops the waiting, not the server — which is the right thing for Esc to
        # mean here, and the panel keeps its elapsed seconds meanwhile.
        args = ["comfyui-serve", "--json", "--wait", "180"]
        # The port from the URL this addon would submit to, so Start and Generate
        # cannot end up talking about different servers.
        port = urllib.parse.urlsplit(p.comfy_url or "").port
        if port:
            args += ["--port", str(port)]
        # Only when someone has said where it is. Passing nothing leaves the
        # search to the CLI, which knows more places to look than the addon does.
        root, _source = comfy_root_source(context)
        if root:
            args += ["--root", root]
        return args

    def finished(self, context, data):
        st = state(context)
        if st is not None and data.get("pid"):
            st.comfy_pid = int(data["pid"])
        # The readiness cache was populated while nothing was listening.
        _SCANS.clear()
        if data.get("already"):
            log_line("ComfyUI was already running — connected to it")
        elif not data.get("listening", True):
            log_line("still starting — Generate enables once it answers")
        if data.get("log"):
            log_line(f"server log: {data['log']}")


class AIG_OT_comfy_stop(_StageOperator):
    bl_idname = "aigenesis.comfy_stop"
    bl_label = "Stop ComfyUI"
    bl_description = ("Stop the ComfyUI server this addon started. A server "
                      "started by the app is left alone")
    label = "comfyui-serve"

    @classmethod
    def poll(cls, context):
        st = state(context)
        return (not _PROGRESS.running) and bool(st and st.comfy_pid)

    def build_args(self, context):
        st = state(context)
        return ["comfyui-serve", "--stop", "--pid", str(st.comfy_pid), "--json"]

    def finished(self, context, data):
        st = state(context)
        if st is not None:
            st.comfy_pid = 0
        _SCANS.clear()
        log_line("ComfyUI stopped" if data.get("stopped")
                 else "that server was already gone")


class AIG_OT_generate_comfyui(_QueueGenerate):
    bl_idname = "aigenesis.generate_comfyui"
    bl_label = "Generate (ComfyUI)"
    bl_description = ("Run the configured ComfyUI workflow on the queued images "
                      "and import the meshes. Needs ComfyUI running")
    label = "comfyui"

    def unready(self, context):
        p = prefs(context)
        if not resolved_workflow(context):
            return ("No ComfyUI workflow selected — pick one in the sidebar under "
                    "Generate > ComfyUI.")
        if not comfy_up(p.comfy_url):
            # Before the file browser, so choosing twenty images is not the thing
            # that gets thrown away. Nothing in this addon can start the server —
            # see comfy_up — so the instruction has to be to go and start it.
            return (f"Nothing is listening at {p.comfy_url}. Press Start ComfyUI "
                    f"in the sidebar and wait for it to come up, then generate "
                    f"again. Set ComfyUI URL in the addon preferences if it runs "
                    f"on another machine.")
        return ""

    def build_args(self, context):
        p = prefs(context)
        return ["comfyui", self._item,
                "--workflow", resolved_workflow(context),
                "--url", p.comfy_url,
                "--out", _out_dir(context),
                "--name", Path(self._item).stem,
                "--json"]

    def finished(self, context, data):
        best = data.get("best") or ""
        if not best:
            raise RuntimeError("The job produced no mesh.")
        kinds = ", ".join(data.get("meshes", {}))
        if kinds:
            log_line(f"meshes: {kinds}")
        self._imported(context, best)


# ── the queue, and the log, as buttons ────────────────────────────────────────

class AIG_OT_add_images(Operator):
    bl_idname = "aigenesis.add_images"
    bl_label = "Add Images"
    bl_description = ("Queue images to generate from. Pick several for a batch — "
                      "they run one after another")
    bl_options = {"REGISTER"}

    filepath: StringProperty(subtype="FILE_PATH", options={"HIDDEN", "SKIP_SAVE"})
    directory: StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement,
                              options={"HIDDEN", "SKIP_SAVE"})
    filter_image: BoolProperty(default=True, options={"HIDDEN"})
    filter_folder: BoolProperty(default=True, options={"HIDDEN"})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        added = add_images(context, _picked_paths(self))
        self.report({"INFO"}, f"{added} image(s) queued")
        return {"FINISHED"}


class AIG_OT_remove_image(Operator):
    bl_idname = "aigenesis.remove_image"
    bl_label = "Remove"
    bl_description = "Take this image out of the queue"
    bl_options = {"REGISTER"}

    index: IntProperty(default=-1, options={"HIDDEN"})

    def execute(self, context):
        st = state(context)
        if st and 0 <= self.index < len(st.images):
            st.images.remove(self.index)
            _redraw()
        return {"FINISHED"}


class AIG_OT_clear_images(Operator):
    bl_idname = "aigenesis.clear_images"
    bl_label = "Clear"
    bl_description = "Empty the queue"
    bl_options = {"REGISTER"}

    done_only: BoolProperty(
        name="Only the finished ones", default=False,
        description="Keep what has not been generated yet",
        options={"HIDDEN"})

    def execute(self, context):
        st = state(context)
        if not st:
            return {"CANCELLED"}
        if self.done_only:
            # Backwards, because removing by index shifts everything after it.
            for i in reversed(range(len(st.images))):
                if st.images[i].status == "DONE":
                    st.images.remove(i)
        else:
            st.images.clear()
        _redraw()
        return {"FINISHED"}


class AIG_OT_copy_log(Operator):
    bl_idname = "aigenesis.copy_log"
    bl_label = "Copy"
    bl_description = "Copy the whole log to the clipboard, not just the lines shown"
    bl_options = {"REGISTER"}

    def execute(self, context):
        context.window_manager.clipboard = "\n".join(_LOG)
        self.report({"INFO"}, f"{len(_LOG)} line(s) copied")
        return {"FINISHED"}


class AIG_OT_clear_log(Operator):
    bl_idname = "aigenesis.clear_log"
    bl_label = "Clear"
    bl_description = "Empty the log"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        # Not while a stage is writing to it.
        return not _PROGRESS.running

    def execute(self, context):
        _LOG.clear()
        _redraw()
        return {"FINISHED"}


class AIG_OT_retopo_plan(_StageOperator):
    bl_idname = "aigenesis.retopo_plan"
    bl_label = "Explain Retopo Choice"
    bl_description = ("Ask the router what it would run on the selection, and why, "
                      "without running it")
    label = "retopo plan"

    @classmethod
    def poll(cls, context):
        # ...and not while another stage is running: see _StageOperator.poll.
        return bool(context.selected_objects) and not _PROGRESS.running

    def build_args(self, context):
        mesh = _export_selection(context, "plan")
        return ["retopo", mesh, "--plan", "--blender", bpy.app.binary_path, "--json"]

    def finished(self, context, data):
        algo = data.get("algo", "?")
        msg = f"{algo} · target {data.get('target_faces', 0):,} — {data.get('reason', '')}"
        self.report({"INFO"}, msg)
        for name, why in data.get("passed_over", []):
            print(f"[AIGenesis]   not {name}: {why}")


class AIG_OT_retopo(_StageOperator):
    bl_idname = "aigenesis.retopo"
    bl_label = "Retopologise Selection"
    bl_description = "Remesh the selected objects, choosing the algorithm from the mesh"
    label = "retopo"

    target: IntProperty(
        name="Target faces", default=0, min=0,
        description="0 lets the router choose from the mesh's size and topology")
    replace: BoolProperty(
        name="Replace original", default=False,
        description="Delete the source objects once the result is imported")

    @classmethod
    def poll(cls, context):
        # ...and not while another stage is running: see _StageOperator.poll.
        return bool(context.selected_objects) and not _PROGRESS.running

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def build_args(self, context):
        self._sources = list(context.selected_objects)
        mesh = _export_selection(context, "retopo")
        out = str(Path(_out_dir(context)) / f"{Path(mesh).stem}_retopo.glb")
        args = ["retopo", mesh, "--out", out,
                "--blender", bpy.app.binary_path, "--json"]
        if self.target:
            args += ["--target", str(self.target)]
        return args

    def finished(self, context, data):
        path = data.get("path", "")
        if not path or not Path(path).exists():
            raise RuntimeError("The remesher reported no output file.")
        objs = _import_mesh(path, context,
                            f"{self._sources[0].name}_retopo" if self._sources else "")
        if self.replace:
            for o in self._sources:
                if o.name in bpy.data.objects:
                    bpy.data.objects.remove(o, do_unlink=True)
        self.report({"INFO"},
                    f"{data.get('algo', 'retopo')} → {len(objs)} object(s). "
                    f"{data.get('reason', '')}")


class AIG_OT_package_usd(_StageOperator):
    bl_idname = "aigenesis.package_usd"
    bl_label = "Package to USD"
    bl_description = ("Selection → FBX → USD asset package, then load it into the "
                      "USD Stage editor as a sublayer")
    label = "usd package"

    name: StringProperty(name="Asset name", default="")
    variant: StringProperty(name="Variant", default="base")
    version: StringProperty(name="Version", default="v001")
    flat: BoolProperty(name="Also write a flattened USD", default=False,
                       description="For Unreal, which does not read the layered form")
    load_into_stage: BoolProperty(
        name="Add to USD stage", default=True,
        description="Add the package as a sublayer on the open stage's root layer")

    @classmethod
    def poll(cls, context):
        # ...and not while another stage is running: see _StageOperator.poll.
        return bool(context.selected_objects) and not _PROGRESS.running

    def invoke(self, context, event):
        if not self.name and context.active_object:
            self.name = context.active_object.name
        return context.window_manager.invoke_props_dialog(self)

    def build_args(self, context):
        mesh = _export_selection(context, self.name or "asset")
        # Its own folder under the output dir — see _package_dir. The name here
        # matches what chain will call the asset, so the folder and the master
        # layer's stem agree, which is the pairing the library looks for.
        args = ["chain", mesh, "--json",
                "--out", _package_dir(_out_dir(context), self.name or "asset"),
                "--blender", bpy.app.binary_path,
                "--variant", self.variant, "--version", self.version]
        if self.name:
            args += ["--name", self.name]
        if self.flat:
            args += ["--flat"]
        return args

    def finished(self, context, data):
        master = data.get("path", "")
        if not master:
            raise RuntimeError("The packager reported no master layer.")
        self.report({"INFO"}, f"Packaged: {master}")
        if not self.load_into_stage:
            return
        # add_sublayer wants a stage editor; it answers CANCELLED without one,
        # which is why the window is opened first rather than assuming.
        try:
            if not any(a.type == "USD_STAGE"
                       for w in context.window_manager.windows
                       for a in w.screen.areas):
                bpy.ops.usd_stage.open_window()
            res = bpy.ops.usd_stage.add_sublayer(filepath=master)
            if "CANCELLED" in res:
                self.report({"WARNING"},
                            "Packaged, but the stage would not take it — open the "
                            f"USD Stage editor and add {Path(master).name} by hand.")
        except Exception as e:
            self.report({"WARNING"}, f"Packaged, but loading into the stage failed: {e}")


class AIG_OT_library_push(_StageOperator):
    bl_idname = "aigenesis.library_push"
    bl_label = "Push to Asset Library"
    bl_description = "Publish a USD package to the Mihira Asset Library"
    label = "library push"

    filepath: StringProperty(subtype="FILE_PATH")
    filter_usd: BoolProperty(default=True, options={"HIDDEN"})
    filter_folder: BoolProperty(default=True, options={"HIDDEN"})
    title: StringProperty(name="Title", default="")
    tags: StringProperty(name="Tags", default="", description="Comma-separated")

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def build_args(self, context):
        if not self.filepath:
            raise RuntimeError("Pick the package's master .usda first.")
        args = ["library-push", bpy.path.abspath(self.filepath), "--json"]
        if self.title:
            args += ["--title", self.title]
        if self.tags:
            args += ["--tags", self.tags]
        return args

    def finished(self, context, data):
        self.report({"INFO"}, f"Published: {data.get('id') or data.get('title') or 'ok'}")


# ── UI ────────────────────────────────────────────────────────────────────────

class _AigPanel:
    bl_label = "AIGenesis"
    bl_region_type = "UI"
    bl_category = "AIGenesis"

    def draw(self, context):
        p = prefs(context)
        st = state(context)
        layout = self.layout
        if st is None:
            # Only between a failed register and a reload; without the guard the
            # panel would raise in a draw handler, which in Blender means it
            # never paints again.
            layout.label(text="Addon state missing — reload the addon", icon="ERROR")
            return

        col = layout.column(align=True)
        # find_cli, not the preference: a shipped build stamps the path and a
        # deployment sets $AIGENESIS_CLI, so an empty preference field is the
        # normal case rather than a misconfiguration.
        if not find_cli(p.cli_path)[0] and not p.repo_path:
            col.label(text="Not configured — see preferences", icon="ERROR")

        col.label(text="Generate")
        # A radio, so which generator is armed is readable without opening a
        # dropdown, and only that one's settings are on screen.
        col.prop(p, "backend", expand=True)

        ready = True
        if p.backend == "FAL":
            col.prop(p, "fal_model", text="")
            key, source = fal_key_source(context)
            if key or source:
                # Where the key is coming from, for the same reason the CLI line
                # names its source: a key found elsewhere should not look missing,
                # and a stale one should not look absent.
                col.label(text=f"Key from {source}", icon="CHECKMARK")
            else:
                col.prop(p, "fal_key", text="Key")
        else:
            # No FAL key field here — a ComfyUI run never sees it.
            col.prop(p, "workflow_choice", expand=True)
            if p.workflow_choice == CUSTOM_WF:
                col.prop(p, "workflow", text="")
            wf = resolved_workflow(context)
            if wf:
                col.label(text=Path(wf).name, icon="FILE_SCRIPT")
            else:
                col.label(text="No workflow found", icon="ERROR")
            # Readiness of the server, on screen rather than discovered by a run
            # that fails, with the button that fixes it right underneath.
            up = comfy_up(p.comfy_url)
            if not up:
                col.label(text="ComfyUI not running", icon="UNLINKED")
                root, _src = comfy_root_source(context)
                if root and not comfy_root_ok(root):
                    # Starting would fail on this, so say it next to the button
                    # rather than letting the button find out.
                    col.label(text="ComfyUI install path is wrong — see "
                                   "preferences", icon="ERROR")
                col.operator(AIG_OT_comfy_start.bl_idname, icon="PLAY")
            elif st is not None and st.comfy_pid:
                # Only offered for a server this addon started: it is the one
                # thing here that is safe to stop.
                col.operator(AIG_OT_comfy_stop.bl_idname, icon="QUIT")
            ready = bool(wf) and up

        draw_images(context, layout, p, st)

        pending = len(_pending(context))
        op = (AIG_OT_generate_fal if p.backend == "FAL"
              else AIG_OT_generate_comfyui)
        row = layout.row()
        row.enabled = ready
        # The count in the button, because "Generate 12 images" is the one place
        # a batch can be checked before it starts spending money.
        row.operator(op.bl_idname, icon="WORLD" if p.backend == "FAL" else "DESKTOP",
                     text=self._run_text(op.bl_label, pending))

        col = layout.column(align=True)
        col.label(text="Process")
        col.operator(AIG_OT_retopo_plan.bl_idname, icon="QUESTION")
        col.operator(AIG_OT_retopo.bl_idname, icon="MOD_REMESH")

        col.separator()
        col.label(text="Publish")
        col.operator(AIG_OT_package_usd.bl_idname, icon="PACKAGE")
        col.operator(AIG_OT_library_push.bl_idname, icon="EXPORT")

        col.separator()
        # Where the chained version of all of the above lives. Discoverable from
        # here, because nobody switches an editor to a tree type they have not
        # heard of.
        col.label(text="Graph")
        col.operator(AIG_OT_new_graph.bl_idname, icon="NODETREE")
        col.label(text="…then run it from the node editor", icon="INFO")

        draw_log(context, layout, p, st)

    @staticmethod
    def _run_text(label: str, pending: int) -> str:
        if pending == 0:
            return f"Pick Images and {label}"
        if pending == 1:
            return label
        return label.replace("Generate", f"Generate {pending} Images")


# ── a node graph, in Blender's own node editor ────────────────────────────────
#
# The app's canvas is ~10k lines of Qt, and most of a node there is its widget —
# none of which can come here (see the module docstring). What comes here is the
# part that survives the trip: a node per stage, wired mesh to mesh, run by
# walking the wires. Every stage is a command with arguments, and arguments are
# what a Blender node is good at holding; the graph then saves itself in the
# .blend for nothing.
#
# Missing on purpose: the Asset Picker (an AWS database browser), the Viewer (a
# Qt GL preview — here the scene is the viewer), Houdini retopo, and the rig
# nodes the app itself keeps out of its catalogue.
#
# The rule that keeps this from drifting away from the app: a node here is a
# stage in services/stages, spelled the way services/stages/__main__.py spells
# it. Where the two disagree, the CLI's --help is the arbiter, because it is what
# actually runs.

# kind → (socket label, colour). The kinds are the app's, from ui/port_kinds.py,
# less the ones no stage here consumes (rigged, motion).
_SOCKET_KINDS = {
    "IMAGE": ("Image", (0.85, 0.65, 0.25, 1.0)),
    "VIEWS": ("Views", (0.78, 0.52, 0.20, 1.0)),
    "MODEL": ("Model", (0.62, 0.40, 0.85, 1.0)),
    "MESH":  ("Mesh",  (0.35, 0.70, 0.45, 1.0)),
    "FBX":   ("FBX",   (0.35, 0.55, 0.85, 1.0)),
    "USD":   ("USD",   (0.85, 0.40, 0.45, 1.0)),
}


def _socket_class(kind: str, label: str, colour: tuple):
    """One socket class per kind, made rather than typed out six times.

    Blender needs a registered class per socket type, and the only thing that
    differs between ours is a label and a colour — six near-identical class
    bodies would be six places to keep in step.

    Blender lets any socket link to any other in a custom tree, so these colours
    are the wiring guide, not the enforcement; the planner below reports a wrong
    edge by name before anything runs.
    """
    return type(
        f"AigSocket{kind.title()}", (NodeSocket,),
        {
            "bl_idname": f"AigSocket{kind.title()}",
            "bl_label": label,
            "kind": kind,
            "draw": lambda self, context, layout, node, text: layout.label(text=text),
            "draw_color": lambda self, context, node: colour,
            # 4.x asks for the colour with no node in hand — the add menu and the
            # link-drag search both do.
            "draw_color_simple": classmethod(lambda cls: colour),
        })


_SOCKET_CLASSES = [_socket_class(k, lab, col)
                   for k, (lab, col) in _SOCKET_KINDS.items()]
_SOCKET_BY_KIND = {cls.kind: cls.bl_idname for cls in _SOCKET_CLASSES}


class AigNodeTree(NodeTree):
    """The graph type: pick "AIGenesis" in the node editor's header."""

    bl_idname = "AigNodeTree"
    bl_label = "AIGenesis"
    bl_icon = "NODETREE"


class _AigNode:
    """What every node here provides.

    `phases` is how many commands the node runs: 0 for one that does its work in
    Blender (a source, an import, a copy), 1 for a stage, 2 for a stage whose
    answer has to be fetched before it is a file — which is fal, exactly as in
    the sidebar's generator.
    """

    phases = 1
    needs: tuple = ()        # inputs that must be connected
    needs_any: tuple = ()    # at least one of these must be

    # What the node last produced, kept on the node so a graph you come back to
    # still says what came out of it.
    result: StringProperty(default="")

    @classmethod
    def poll(cls, tree):
        return tree.bl_idname == AigNodeTree.bl_idname

    def sock_in(self, kind: str, name: str):
        return self.inputs.new(_SOCKET_BY_KIND[kind], name)

    def sock_out(self, kind: str, name: str):
        return self.outputs.new(_SOCKET_BY_KIND[kind], name)

    def draw_settings(self, context, layout):
        pass

    def draw_buttons(self, context, layout):
        self.draw_settings(context, layout)
        if _PROGRESS.running and _PROGRESS.node == self.name:
            layout.label(text="running…", icon="SORTTIME")
        elif self.result:
            layout.label(text=Path(self.result).name[:26], icon="CHECKMARK")


# ── sources ───────────────────────────────────────────────────────────────────

class AIG_ND_image(_AigNode, Node):
    bl_idname = "AIG_ND_image"
    bl_label = "Image"
    bl_icon = "IMAGE_DATA"
    phases = 0

    from_queue: BoolProperty(
        name="From the queue", default=True,
        description="Run the whole graph once per queued image — the batch. Off "
                    "runs it once, on the file below")
    path: StringProperty(name="Image", subtype="FILE_PATH")

    def init(self, context):
        self.sock_out("IMAGE", "image")

    def draw_settings(self, context, layout):
        layout.prop(self, "from_queue")
        if self.from_queue:
            layout.label(text=f"{len(_pending(context))} queued",
                         icon="IMAGE_DATA")
            return
        layout.prop(self, "path", text="")
        # The image, on the node. Same reason as the sidebar's thumbnails: a
        # path is not something you can recognise at a glance.
        icon = preview_icon(bpy.path.abspath(self.path)) if self.path else 0
        if icon:
            layout.template_icon(icon_value=icon, scale=5.0)

    def local(self, run):
        # run.item is the image this pass is for, queue or not — items() below
        # has already decided which.
        run.emit(self, "image", run.item)


class AIG_ND_model(_AigNode, Node):
    bl_idname = "AIG_ND_model"
    bl_label = "Model Selector"
    bl_icon = "SETTINGS"
    phases = 0

    model: EnumProperty(name="Model", items=FAL_MODELS, default=FAL_MODELS[0][0])
    extra: StringProperty(
        name="Arguments", default="",
        description="Space-separated key=value pairs passed through as --arg, "
                    "e.g. seed=42 enable_pbr=true")

    def init(self, context):
        self.sock_out("MODEL", "model")

    def draw_settings(self, context, layout):
        layout.prop(self, "model", text="")
        layout.prop(self, "extra", text="")

    def local(self, run):
        run.emit(self, "model", {"id": self.model, "extra": self.extra.split()})


# ── pipeline ──────────────────────────────────────────────────────────────────

class AIG_ND_fal(_AigNode, Node):
    bl_idname = "AIG_ND_fal"
    bl_label = "3D Generator (fal.ai)"
    bl_icon = "WORLD"
    phases = 2
    needs = ("image",)

    def init(self, context):
        self.sock_in("IMAGE", "image")
        self.sock_in("MODEL", "model")
        self.sock_out("MESH", "mesh")

    def draw_settings(self, context, layout):
        if not self.inputs["model"].links:
            # No Model node wired: it still runs, on the sidebar's choice, and
            # saying so beats a node that looks unconfigured.
            layout.label(text=prefs(context).fal_model.split("/")[-1] or "model",
                         icon="INFO")

    def args(self, run, phase):
        if phase == 0:
            model = run.value(self, "model", required=False) or {}
            out = ["fal-generate", run.value(self, "image"),
                   "--model", model.get("id") or prefs(run.context).fal_model,
                   "--json"]
            for pair in model.get("extra") or ():
                out += ["--arg", pair]
            return out
        got = run.stash[self.name]
        return ["fetch", got["url"], "--out", run.out_dir, "--ext", got["fmt"]]

    def absorb(self, run, phase, data):
        if phase == 0:
            url = data.get("model_url") or data.get("path", "")
            if not url:
                raise RuntimeError("The model returned no mesh URL.")
            run.stash[self.name] = {"url": url, "fmt": data.get("format") or "glb"}
        else:
            run.emit(self, "mesh", data.get("path", ""))


class AIG_ND_comfy(_AigNode, Node):
    bl_idname = "AIG_ND_comfy"
    bl_label = "ComfyUI"
    bl_icon = "DESKTOP"
    needs_any = ("image", "views")

    workflow_choice: EnumProperty(
        name="Workflow", items=_workflow_items,
        description="A workflow shipped with the build, or a file of your own")
    workflow: StringProperty(name="Workflow file", subtype="FILE_PATH")
    url: StringProperty(
        name="URL", default="",
        description="ComfyUI server. Empty uses the one in the sidebar")

    def init(self, context):
        self.sock_in("IMAGE", "image")
        self.sock_in("VIEWS", "views")
        self.sock_out("MESH", "mesh")

    def resolved(self) -> str:
        if self.workflow_choice == CUSTOM_WF:
            got = bpy.path.abspath(self.workflow) if self.workflow else ""
            return got if got and Path(got).is_file() else ""
        # Same fallback as the sidebar: a node dropped into a graph and never
        # opened would otherwise fail at run time over a choice nobody was asked
        # to make. See first_shipped_workflow.
        got = self.workflow_choice or first_shipped_workflow()
        return got if got and Path(got).is_file() else ""

    def draw_settings(self, context, layout):
        layout.prop(self, "workflow_choice", text="")
        if self.workflow_choice == CUSTOM_WF:
            layout.prop(self, "workflow", text="")
        if not self.resolved():
            layout.label(text="No workflow", icon="ERROR")
        layout.prop(self, "url", text="")

    def args(self, run, phase):
        wf = self.resolved()
        if not wf:
            raise RuntimeError("This ComfyUI node has no workflow selected.")
        out = ["comfyui"]
        views = run.value(self, "views", required=False)
        if views:
            # Several images, one per image input in node-id order — front back
            # left right for the bundled graphs. The positional argument is left
            # off: it would feed the same image to every input instead.
            out += ["--views", *views]
        else:
            out.append(run.value(self, "image"))
        return out + ["--workflow", wf,
                      "--url", self.url or prefs(run.context).comfy_url,
                      "--out", run.out_dir, "--name", run.stem, "--json"]

    def absorb(self, run, phase, data):
        best = data.get("best") or ""
        if not best:
            raise RuntimeError("The job produced no mesh.")
        kinds = ", ".join(data.get("meshes", {}))
        if kinds:
            log_line(f"meshes: {kinds}")
        run.emit(self, "mesh", best)


class AIG_ND_split(_AigNode, Node):
    bl_idname = "AIG_ND_split"
    bl_label = "Turnaround Split"
    bl_icon = "SEQ_SPLITVIEW"
    needs = ("image",)

    def init(self, context):
        self.sock_in("IMAGE", "image")
        self.sock_out("VIEWS", "views")
        self.sock_out("IMAGE", "front")

    def args(self, run, phase):
        return ["split", run.value(self, "image"), "--out", run.out_dir, "--json"]

    def absorb(self, run, phase, data):
        paths = data.get("paths") or []
        if not paths:
            raise RuntimeError("The sheet did not split into any panels.")
        log_line(data.get("summary") or f"{len(paths)} panel(s)")
        run.emit(self, "views", paths)
        run.emit(self, "front", paths[0])


class AIG_ND_retopo(_AigNode, Node):
    bl_idname = "AIG_ND_retopo"
    bl_label = "Retopologise"
    bl_icon = "MOD_REMESH"
    needs = ("mesh",)

    algo: StringProperty(
        name="Algorithm", default="auto",
        description="auto routes from the mesh; or name a Blender mode")
    target: IntProperty(
        name="Target faces", default=0, min=0,
        description="0 lets the router choose from the mesh")

    def init(self, context):
        self.sock_in("MESH", "mesh")
        self.sock_out("MESH", "mesh")

    def draw_settings(self, context, layout):
        layout.prop(self, "algo", text="")
        layout.prop(self, "target")

    def args(self, run, phase):
        src = run.value(self, "mesh")
        out = str(Path(run.out_dir) / f"{Path(src).stem}_retopo.glb")
        # This Blender, not whichever install the app's resolver would find.
        got = ["retopo", src, "--out", out, "--blender", bpy.app.binary_path,
               "--json"]
        if self.algo and self.algo != "auto":
            got += ["--algo", self.algo]
        if self.target:
            got += ["--target", str(self.target)]
        return got

    def absorb(self, run, phase, data):
        log_line(f"{data.get('algo', 'retopo')} — {data.get('reason', '')}")
        run.emit(self, "mesh", data.get("path", ""))


class AIG_ND_glb_to_fbx(_AigNode, Node):
    bl_idname = "AIG_ND_glb_to_fbx"
    bl_label = "GLB → FBX"
    bl_icon = "FILE_3D"
    needs = ("mesh",)

    def init(self, context):
        self.sock_in("MESH", "mesh")
        self.sock_out("FBX", "fbx")

    def args(self, run, phase):
        return ["glb-to-fbx", run.value(self, "mesh"), "--out", run.out_dir,
                "--blender", bpy.app.binary_path]

    def absorb(self, run, phase, data):
        run.emit(self, "fbx", data.get("path", ""))


# ── publish ───────────────────────────────────────────────────────────────────

class AIG_ND_usd(_AigNode, Node):
    bl_idname = "AIG_ND_usd"
    bl_label = "USD Packager"
    bl_icon = "PACKAGE"
    needs = ("fbx",)

    name_override: StringProperty(
        name="Asset name", default="",
        description="Empty names the asset after the image it came from")
    variant: StringProperty(name="Variant", default="base")
    version: StringProperty(name="Version", default="v001")
    flat: BoolProperty(name="Flattened too", default=False,
                       description="For Unreal, which does not read the layered form")

    def init(self, context):
        self.sock_in("FBX", "fbx")
        self.sock_out("USD", "usd")

    def draw_settings(self, context, layout):
        layout.prop(self, "name_override", text="")
        row = layout.row(align=True)
        row.prop(self, "variant", text="")
        row.prop(self, "version", text="")
        layout.prop(self, "flat")

    def args(self, run, phase):
        asset = self.name_override or run.stem
        # One folder per package, not the shared output dir — see _package_dir.
        # This matters more in a graph than anywhere else: a batch of twenty
        # images used to write twenty packages on top of each other in one
        # directory.
        got = ["usd-package", run.value(self, "fbx"), "--json",
               "--out", _package_dir(run.out_dir, asset),
               "--name", asset,
               "--variant", self.variant, "--version", self.version]
        if self.flat:
            got.append("--flat")
        return got

    def absorb(self, run, phase, data):
        run.emit(self, "usd", data.get("path", ""))


class AIG_ND_library(_AigNode, Node):
    bl_idname = "AIG_ND_library"
    bl_label = "Asset Library Push"
    bl_icon = "EXPORT"
    needs = ("usd",)

    title: StringProperty(name="Title", default="",
                          description="Empty titles it after the layer")
    tags: StringProperty(name="Tags", default="", description="Comma-separated")

    def init(self, context):
        self.sock_in("USD", "usd")

    def draw_settings(self, context, layout):
        layout.prop(self, "title", text="")
        layout.prop(self, "tags", text="")

    def args(self, run, phase):
        got = ["library-push", run.value(self, "usd"), "--json"]
        if self.title:
            got += ["--title", self.title]
        if self.tags:
            got += ["--tags", self.tags]
        return got

    def absorb(self, run, phase, data):
        published = data.get("id") or data.get("title") or "ok"
        log_line(f"published: {published}")
        self.result = str(published)


# ── output ────────────────────────────────────────────────────────────────────

class AIG_ND_import(_AigNode, Node):
    bl_idname = "AIG_ND_import"
    bl_label = "Import to Scene"
    bl_icon = "IMPORT"
    phases = 0
    needs = ("mesh",)

    replace: BoolProperty(
        name="Replace earlier import", default=False,
        description="Delete an object of the same name before importing, so "
                    "re-running a graph does not pile up .001 copies")

    def init(self, context):
        self.sock_in("MESH", "mesh")

    def draw_settings(self, context, layout):
        layout.prop(self, "replace")

    def local(self, run):
        mesh = run.value(self, "mesh")
        if self.replace:
            old = bpy.data.objects.get(run.stem)
            if old:
                bpy.data.objects.remove(old, do_unlink=True)
        objs = _import_mesh(mesh, run.context, run.stem)
        self.result = mesh
        log_line(f"imported {len(objs)} object(s) from {Path(mesh).name}")


class AIG_ND_write(_AigNode, Node):
    bl_idname = "AIG_ND_write"
    bl_label = "Write"
    bl_icon = "FILE_TICK"
    phases = 0
    needs_any = ("mesh", "fbx", "usd")

    folder: StringProperty(name="Folder", subtype="DIR_PATH", default="")

    def init(self, context):
        self.sock_in("MESH", "mesh")
        self.sock_in("FBX", "fbx")
        self.sock_in("USD", "usd")

    def draw_settings(self, context, layout):
        layout.prop(self, "folder", text="")

    def local(self, run):
        dest = bpy.path.abspath(self.folder) if self.folder else run.out_dir
        Path(dest).mkdir(parents=True, exist_ok=True)
        wrote = []
        # Every connected input, not just the first: a graph that keeps both the
        # GLB and the packaged USD wants both files kept.
        for name in ("mesh", "fbx", "usd"):
            src = run.value(self, name, required=False)
            if not src or not Path(src).is_file():
                continue
            if name == "usd":
                wrote.append(self._write_package(src, dest))
            else:
                out = Path(dest) / f"{run.stem}{Path(src).suffix}"
                shutil.copy2(src, out)
                wrote.append(out.name)
        if not wrote:
            raise RuntimeError("Nothing arrived to write.")
        self.result = str(Path(dest) / wrote[0])
        log_line(f"wrote {', '.join(wrote)} to {dest}")

    @staticmethod
    def _write_package(master: str, dest: str) -> str:
        """Copy a whole USD package, not just its master layer.

        A `.usda` master references its sibling layers and its textures by
        relative path, so copying the one file produced a package whose every
        reference resolved to nothing — a file that opens to an empty stage.
        What gets copied is the master's folder, which is what the rest of the
        pipeline means by "the package" too: `api.asset_library.zip_package`
        uploads exactly `master.parent`, and the packager is given a directory of
        its own per asset (see _package_dir) so that folder holds one package and
        nothing else.

        The copy is named after the master's stem rather than the source folder,
        because that stem is the asset's authoritative name — `package_name()`
        says so — and the library picks a package's root layer by preferring the
        layer whose stem matches its parent directory.
        """
        pkg = Path(master).parent
        out = Path(dest) / Path(master).stem
        if out.resolve() == pkg.resolve():
            # Already where it was asked to go: writing into the folder the
            # packager wrote to is not an error, it is a no-op.
            return f"{out.name}/"
        if pkg.resolve() in out.resolve().parents:
            raise RuntimeError(
                f"Refusing to copy the package {pkg.name} into itself — point "
                f"the Write node's folder somewhere outside {pkg}.")
        shutil.copytree(pkg, out, dirs_exist_ok=True)
        return f"{out.name}/"


# ── reading the graph ─────────────────────────────────────────────────────────

_NODE_MENU = [
    # The app's own sections, in the app's order.
    ("Sources", (AIG_ND_image,)),
    ("Model", (AIG_ND_model,)),
    ("Pipeline", (AIG_ND_fal, AIG_ND_comfy, AIG_ND_split, AIG_ND_retopo,
                  AIG_ND_glb_to_fbx)),
    ("Publish", (AIG_ND_usd, AIG_ND_library)),
    ("Output", (AIG_ND_import, AIG_ND_write)),
]
_NODE_CLASSES = tuple(cls for _section, classes in _NODE_MENU for cls in classes)


def edit_tree(context):
    """The AIGenesis graph the editor under the mouse is showing, or None."""
    space = getattr(context, "space_data", None)
    tree = getattr(space, "edit_tree", None) or getattr(space, "node_tree", None)
    if tree is not None and tree.bl_idname == AigNodeTree.bl_idname:
        return tree
    return None


def plan_graph(tree, context) -> tuple:
    """(nodes in run order, the Image node, problems).

    Downstream from the Image node, which is how the app's batch reads its
    canvas: whatever is wired to the source is what runs. A node that is not
    reachable is left out and named as skipped rather than silently ignored —
    a missing wire should be visible before a stage is, not after.
    """
    if tree is None:
        return [], None, ["No AIGenesis graph open."]
    sources = [n for n in tree.nodes if n.bl_idname == AIG_ND_image.bl_idname]
    if not sources:
        return [], None, ["The graph has no Image node to run from."]
    if len(sources) > 1:
        return [], None, [f"{len(sources)} Image nodes — a graph runs from one."]
    source = sources[0]

    reachable, stack = {source}, [source]
    while stack:
        for out in stack.pop().outputs:
            for link in out.links:
                if link.to_node not in reachable:
                    reachable.add(link.to_node)
                    stack.append(link.to_node)

    # Then everything that feeds what we just found. A Model Selector sits beside
    # the generator rather than downstream of the image, so a downstream-only
    # walk left it out and the node was silently ignored — the graph ran on the
    # sidebar's model while the node on screen said otherwise.
    stack = list(reachable)
    while stack:
        for sock in stack.pop().inputs:
            for link in sock.links:
                if link.from_node not in reachable:
                    reachable.add(link.from_node)
                    stack.append(link.from_node)

    # Inputs before outputs. Dependencies outside the reachable set are ignored,
    # so a wire coming in from a node the source does not feed cannot deadlock
    # the sort — it just is not part of this run.
    deps = {n: {link.from_node for sock in n.inputs for link in sock.links
                if link.from_node in reachable} for n in reachable}
    order: list = []
    while len(order) < len(reachable):
        free = [n for n in reachable
                if n not in order and not (deps[n] - set(order))]
        if not free:
            return [], source, ["The graph has a cycle."]
        # Left to right, so two independent branches run in the order they read.
        free.sort(key=lambda n: (n.location.x, n.location.y))
        order.extend(free)

    problems = []
    for node in order:
        if node.mute:
            continue
        for name in getattr(node, "needs", ()):
            sock = node.inputs.get(name)
            if sock is None or not sock.links:
                problems.append(f"{node.bl_label}: '{name}' is not connected.")
        wanted = getattr(node, "needs_any", ())
        if wanted and not any(node.inputs[n].links for n in wanted
                              if n in node.inputs):
            problems.append(f"{node.bl_label}: connect one of "
                            f"{', '.join(wanted)}.")
        # Blender lets any socket link to any other in a custom tree, so a mesh
        # input fed by an image is a wiring nobody is stopped from drawing. It is
        # caught here rather than by the stage, which would take a minute to get
        # to it and then complain about a file instead of a wire.
        for sock in node.inputs:
            for link in sock.links:
                got = getattr(link.from_socket, "kind", "")
                want = getattr(sock, "kind", "")
                if got and want and got != want:
                    problems.append(
                        f"{node.bl_label}: '{sock.name}' takes a "
                        f"{want.lower()}, and has a {got.lower()} wired in.")
    if not any(node.inputs for node in order):
        problems.append("The Image node feeds nothing yet.")
    return order, source, problems


class _GraphRun:
    """One pass over the graph, for one image.

    Values live here rather than on the sockets because a Blender socket has
    nowhere to put a Python object, and because a run must not leave the graph
    holding last week's paths.
    """

    def __init__(self, context, item: str, out_dir: str):
        self.context = context
        self.item = item
        self.out_dir = out_dir
        self.values: dict = {}
        self.stash: dict = {}   # a node's own state between its two phases

    @property
    def stem(self) -> str:
        return Path(self.item).stem

    def emit(self, node, name: str, value):
        sock = node.outputs.get(name)
        if sock is None:
            raise RuntimeError(f"{node.bl_label} has no output named {name!r}")
        self.values[(node.name, sock.identifier)] = value
        if isinstance(value, str):
            node.result = value
            log_line(f"{node.bl_label} → {Path(value).name}")
        else:
            log_line(f"{node.bl_label} → {len(value)} item(s)")

    def value(self, node, name: str, required: bool = True):
        sock = node.inputs.get(name)
        for link in (sock.links if sock else ()):
            got = self.values.get((link.from_node.name,
                                   link.from_socket.identifier))
            if got:
                return got
        if required:
            raise RuntimeError(f"{node.bl_label}: nothing arrived on '{name}'")
        return None

    def pass_through(self, node):
        """A muted node hands its first input on, as Blender users expect."""
        incoming = [self.value(node, sock.name, required=False)
                    for sock in node.inputs]
        got = next((v for v in incoming if v), None)
        for sock in node.outputs:
            if got is not None:
                self.values[(node.name, sock.identifier)] = got


class AIG_OT_run_graph(_QueueGenerate):
    bl_idname = "aigenesis.run_graph"
    bl_label = "Run Graph"
    bl_description = ("Walk the graph downstream from the Image node and run "
                      "every stage on it, once per queued image")
    label = "graph"

    @classmethod
    def poll(cls, context):
        return not _PROGRESS.running

    def unready(self, context):
        _order, _source, problems = plan_graph(edit_tree(context), context)
        return problems[0] if problems else ""

    def invoke(self, context, event):
        why = self.unready(context)
        if why:
            self.report({"ERROR"}, why)
            return {"CANCELLED"}
        _order, source, _p = plan_graph(edit_tree(context), context)
        if source.from_queue and not _pending(context):
            context.window_manager.fileselect_add(self)
            return {"RUNNING_MODAL"}
        return self.execute(context)

    def items(self, context):
        tree = edit_tree(context)
        order, source, problems = plan_graph(tree, context)
        if problems:
            raise RuntimeError(problems[0])
        # Names, not the nodes themselves: this runs for minutes, and a node
        # reference does not survive the graph being edited underneath it.
        self._tree_name = tree.name
        self._plan = [n.name for n in order]
        skipped = [n.bl_label for n in tree.nodes if n not in order]
        log_line(f"graph: {' → '.join(n.bl_label for n in order)}")
        if skipped:
            log_line(f"not wired to the Image node, skipped: {', '.join(skipped)}")
        if source.from_queue:
            add_images(context, _picked_paths(self))
            return _pending(context)
        got = bpy.path.abspath(source.path)
        if not got or not Path(got).is_file():
            raise RuntimeError("The Image node has no file — pick one, or turn "
                               "'From the queue' back on.")
        return [got]

    def _nodes(self) -> list:
        tree = bpy.data.node_groups.get(self._tree_name)
        if tree is None:
            raise RuntimeError("The graph was deleted while it was running.")
        out = []
        for name in self._plan:
            node = tree.nodes.get(name)
            if node is None:
                raise RuntimeError(f"The node {name!r} was deleted mid-run.")
            out.append(node)
        return out

    def item_started(self, context, item):
        super().item_started(context, item)
        self._graph = _GraphRun(context, item, _out_dir(context))
        self._cursor = 0
        self._phase = 0

    def item_ended(self, context, item, ok: bool, note: str):
        super().item_ended(context, item, ok, note)
        _PROGRESS.node = ""

    def build_args(self, context):
        return self._advance(context)

    def _advance(self, context) -> list:
        """The next command, doing the local nodes on the way to it.

        [] when the plan is spent, which the engine reads as this item being
        done — a graph of only local nodes never shells out at all.
        """
        self._graph.context = context
        for node in self._nodes()[self._cursor:]:
            _PROGRESS.node = node.name
            _PROGRESS.item = f"{Path(self._graph.item).name} · {node.bl_label}"
            if node.mute:
                self._graph.pass_through(node)
            elif node.phases == 0:
                node.local(self._graph)
            else:
                self._phase = 0
                return node.args(self._graph, 0)
            self._cursor += 1
        _PROGRESS.node = ""
        return []

    def finished(self, context, data):
        self._graph.context = context
        node = self._nodes()[self._cursor]
        node.absorb(self._graph, self._phase, data)
        if self._phase + 1 < node.phases:
            self._phase += 1
            self.then(node.args(self._graph, self._phase), self.finished)
            return
        self._cursor += 1
        args = self._advance(context)
        if args:
            self.then(args, self.finished)


class AIG_OT_new_graph(Operator):
    bl_idname = "aigenesis.new_graph"
    bl_label = "New AIGenesis Graph"
    bl_description = ("Make a graph with the usual chain already wired: image → "
                      "fal.ai → import")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        tree = bpy.data.node_groups.new("AIGenesis", AigNodeTree.bl_idname)
        image = tree.nodes.new(AIG_ND_image.bl_idname)
        model = tree.nodes.new(AIG_ND_model.bl_idname)
        gen = tree.nodes.new(AIG_ND_fal.bl_idname)
        into = tree.nodes.new(AIG_ND_import.bl_idname)
        image.location, model.location = (-560, 120), (-560, -140)
        gen.location, into.location = (-240, 60), (60, 60)
        tree.links.new(image.outputs["image"], gen.inputs["image"])
        tree.links.new(model.outputs["model"], gen.inputs["model"])
        tree.links.new(gen.outputs["mesh"], into.inputs["mesh"])
        space = context.space_data
        if getattr(space, "type", "") == "NODE_EDITOR":
            space.tree_type = AigNodeTree.bl_idname
            space.node_tree = tree
        self.report({"INFO"}, f"{tree.name}: image → fal.ai → import")
        return {"FINISHED"}


class NODE_MT_aigenesis_add(Menu):
    bl_idname = "NODE_MT_aigenesis_add"
    bl_label = "AIGenesis"

    def draw(self, context):
        layout = self.layout
        for section, classes in _NODE_MENU:
            layout.label(text=section)
            for cls in classes:
                op = layout.operator("node.add_node", text=cls.bl_label,
                                     icon=cls.bl_icon)
                op.type = cls.bl_idname
                # So the new node comes in on the mouse, like every other node.
                op.use_transform = True
            layout.separator()


def _add_menu(self, context):
    """Our submenu inside Add, and only in our own trees."""
    if edit_tree(context) is not None:
        self.layout.menu(NODE_MT_aigenesis_add.bl_idname, icon="NODETREE")


class NODE_PT_aigenesis(Panel):
    """The graph's own sidebar: what will run, the queue, and the log."""

    bl_label = "AIGenesis"
    bl_space_type = "NODE_EDITOR"
    bl_region_type = "UI"
    bl_category = "AIGenesis"

    def draw(self, context):
        layout = self.layout
        p, st = prefs(context), state(context)
        tree = edit_tree(context)
        if tree is None:
            layout.label(text="Set the editor to AIGenesis", icon="INFO")
            layout.operator(AIG_OT_new_graph.bl_idname, icon="ADD")
            return

        order, source, problems = plan_graph(tree, context)
        box = layout.box()
        box.label(text="Graph", icon="NODETREE")
        if problems:
            for why in problems[:4]:
                box.label(text=why, icon="ERROR")
        else:
            chain = box.column(align=True)
            chain.scale_y = 0.7
            for node in order:
                # The same three states the thumbnails use, on the chain: what
                # is running now, what has been through, and what is muted out.
                if _PROGRESS.node == node.name:
                    icon = "PLAY"
                elif node.mute:
                    icon = "RADIOBUT_ON"
                elif node.result:
                    icon = "CHECKMARK"
                else:
                    icon = "RADIOBUT_OFF"
                chain.label(text=node.bl_label, icon=icon)
        skipped = [n for n in tree.nodes if n not in order]
        if skipped:
            box.label(text=f"{len(skipped)} node(s) not wired in", icon="UNLINKED")

        row = layout.row()
        row.enabled = not problems
        pending = len(_pending(context)) if source and source.from_queue else 1
        row.operator(AIG_OT_run_graph.bl_idname, icon="PLAY",
                     text="Run Graph" if pending <= 1
                          else f"Run Graph on {pending} Images")
        if st is None:
            return
        if source and source.from_queue:
            draw_images(context, layout, p, st)
        draw_log(context, layout, p, st)


# ── the panel's boxes, shared by the sidebar and the node editor ─────────────

def draw_images(context, layout, p, st):
    """The queue, as thumbnails with a status each.

    The images were invisible before: the file browser closed and all that
    was left was a filename in a console nobody had open. Seeing them is also
    what makes a batch checkable — twelve thumbnails is a review, "12 files
    selected" is a hope.
    """
    box = layout.box()
    head = box.row(align=True)
    head.label(text="Images", icon="IMAGE_DATA")
    head.operator(AIG_OT_add_images.bl_idname, text="", icon="ADD")
    if st.images:
        if any(item.status == "DONE" for item in st.images):
            head.operator(AIG_OT_clear_images.bl_idname, text="",
                          icon="TRASH").done_only = True
        head.operator(AIG_OT_clear_images.bl_idname, text="",
                      icon="X").done_only = False
    if not st.images:
        box.label(text="Nothing queued — add images, or just hit Generate")
        return

    # columns=0 flows as many thumbnails as the sidebar is wide, so the panel
    # is usable both docked narrow and pulled out.
    grid = box.grid_flow(row_major=True, columns=0, even_columns=True)
    for i, item in enumerate(st.images):
        cell = grid.column(align=True)
        icon_id = preview_icon(item.path)
        if icon_id:
            cell.template_icon(icon_value=icon_id, scale=p.thumb_scale)
        else:
            # A format Blender cannot preview still gets a slot, so the queue
            # and the panel never disagree about how many images there are.
            blank = cell.column()
            blank.scale_y = p.thumb_scale
            blank.label(text="", icon="IMAGE_DATA")
        row = cell.row(align=True)
        row.label(text="", icon=_STATUS_ICON.get(item.status, "DOT"))
        row.label(text=Path(item.path).stem[:12])
        row.operator(AIG_OT_remove_image.bl_idname, text="", icon="X",
                     emboss=False).index = i

    done = sum(1 for item in st.images if item.status == "DONE")
    failed = sum(1 for item in st.images if item.status == "FAILED")
    box.label(text=f"{len(st.images)} queued · {done} done · {failed} failed")
    # Why a thumbnail is red, in words: a status icon cannot say "out of
    # credit", and that is the sentence the operator actually needs.
    for item in st.images:
        if item.status == "FAILED" and item.note:
            box.label(text=f"{Path(item.path).stem}: {item.note[:48]}",
                      icon="ERROR")


def draw_log(context, layout, p, st):
    """The progress lines, in the panel rather than only in the console.

    On Windows that console is a window nobody has open, so a five-minute
    generation looked like nothing happening at all. The elapsed seconds keep
    moving because the modal timer asks for a repaint.
    """
    box = layout.box()
    head = box.row(align=True)
    head.prop(st, "show_log", text="", emboss=False,
              icon="TRIA_DOWN" if st.show_log else "TRIA_RIGHT")
    if _PROGRESS.running:
        where = f" {_PROGRESS.index}/{_PROGRESS.total}" if _PROGRESS.total > 1 else ""
        head.label(text=f"{_PROGRESS.label}{where} · {_PROGRESS.elapsed():.0f}s",
                   icon="SORTTIME")
    else:
        head.label(text="Log", icon="CONSOLE")
    if _PROGRESS.item:
        # On its own line: in the header Blender truncated the elapsed time
        # and the filename together into one unreadable middle ellipsis.
        box.label(text=_PROGRESS.item, icon="IMAGE_DATA")
    if not st.show_log:
        return
    if not _LOG:
        box.label(text="Nothing has run yet")
        return
    lines = box.column(align=True)
    # Tighter than default, so a dozen lines of log are a log and not the
    # whole sidebar.
    lines.scale_y = 0.7
    for line in _LOG[-p.log_lines:]:
        lines.label(text=line[:100])
    row = box.row(align=True)
    row.operator(AIG_OT_copy_log.bl_idname, icon="COPYDOWN")
    row.operator(AIG_OT_clear_log.bl_idname, icon="TRASH")
    if _PROGRESS.running:
        # Spelled out rather than the EVENT_ESC icon, which Blender draws
        # hard against the text: "Esccancels this run".
        box.label(text="Esc cancels this run")


class VIEW3D_PT_aigenesis(_AigPanel, Panel):
    bl_idname = "VIEW3D_PT_aigenesis"
    bl_space_type = "VIEW_3D"


class USDSTAGE_PT_aigenesis(_AigPanel, Panel):
    """The same panel inside the stage editor, where packaging output lands."""
    bl_idname = "USDSTAGE_PT_aigenesis"
    bl_space_type = "USD_STAGE"


_CLASSES = (
    AigImage, AigState, AigPrefs,
    # Sockets before the nodes that ask for them by id, and the tree before the
    # nodes whose poll() names it.
    *_SOCKET_CLASSES, AigNodeTree, *_NODE_CLASSES,
    AIG_OT_generate_fal, AIG_OT_generate_comfyui,
    AIG_OT_comfy_start, AIG_OT_comfy_stop,
    AIG_OT_add_images, AIG_OT_remove_image, AIG_OT_clear_images,
    AIG_OT_copy_log, AIG_OT_clear_log,
    AIG_OT_run_graph, AIG_OT_new_graph, NODE_MT_aigenesis_add,
    AIG_OT_retopo_plan, AIG_OT_retopo,
    AIG_OT_package_usd, AIG_OT_library_push,
    VIEW3D_PT_aigenesis, USDSTAGE_PT_aigenesis, NODE_PT_aigenesis,
)


def register():
    global _PREVIEWS
    for cls in _CLASSES:
        # USD_STAGE only exists in the Mihira USD Stage build. Registering its
        # panel is skipped rather than fatal, so the addon still loads on stock
        # Blender with everything except that one panel.
        try:
            bpy.utils.register_class(cls)
        except Exception as e:
            # One miss is expected, not a fault: USD_STAGE exists only in the
            # Mihira USD Stage build, so on stock Blender this panel cannot
            # register. Blender's own message for that is a validation error
            # quoting all nineteen space types, printed on every load — it reads
            # like something broke. Say what actually happened instead, and keep
            # the raw message for a failure nobody predicted.
            if getattr(cls, "bl_space_type", "") == "USD_STAGE":
                print("[AIGenesis] no USD Stage panel: this Blender has no USD "
                      "Stage editor, which ships in the Mihira build. Everything "
                      "else registered.")
            else:
                print(f"[AIGenesis] skipped {cls.__name__}: {e}")
    _PREVIEWS = bpy.utils.previews.new()
    try:
        bpy.types.WindowManager.aigenesis = PointerProperty(type=AigState)
    except Exception as e:
        # The panel checks for this and says so rather than raising in a draw.
        print(f"[AIGenesis] no session state: {e}")
    # nodeitems_utils is gone in 4.x, so the Add menu is extended by hand.
    bpy.types.NODE_MT_add.append(_add_menu)


def unregister():
    global _PREVIEWS
    try:
        bpy.types.NODE_MT_add.remove(_add_menu)
    except Exception:
        pass
    # Blender holds the loaded thumbnails until the collection is handed back,
    # and says so on exit if it is not.
    if _PREVIEWS is not None:
        bpy.utils.previews.remove(_PREVIEWS)
        _PREVIEWS = None
    if hasattr(bpy.types.WindowManager, "aigenesis"):
        del bpy.types.WindowManager.aigenesis
    for cls in reversed(_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass


if __name__ == "__main__":
    register()
