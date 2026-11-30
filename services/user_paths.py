"""Where AIGenesis keeps the user's own files, and its own scratch state.

Its own module because two callers need the same answers and neither can ask
the other: config imports services (see the note at the top of comfy_server —
services/ resolves its own paths and never imports config), and comfy_server is
what puts these directories on ComfyUI's command line. Defined once, so the
folder a result is written to and the folder the app offers to open cannot drift
apart.

The Blender addon keeps its own copy of the results path (aigenesis_bridge.py):
it runs inside Blender's interpreter with none of this importable, and a bridge
that fails to import is worse than one that repeats four lines.
"""
from __future__ import annotations

import os
from pathlib import Path

# Kept apart from the display name in app_version so a rename there cannot
# silently move everyone's results.
APP_NAME_DIR = "AIGenesis"


def documents_root() -> Path:
    """<Documents>/AIGenesis, or the profile root on a machine without one.

    Somewhere the user can find again, and somewhere Windows will not delete.
    Deliberately not under the install: a frozen build can live in Program
    Files, and results are the user's documents, not the app's.
    """
    base = Path(os.environ.get("USERPROFILE") or Path.home())
    docs = base / "Documents"
    return (docs if docs.is_dir() else base) / APP_NAME_DIR


def results_dir() -> Path:
    """Where finished work goes — pipeline results and ComfyUI's output alike.

    One folder for both, because "where did my render go" should have one
    answer. The batch runner and the ComfyUI node used to disagree: the runner
    wrote here while ComfyUI wrote inside its own installation directory, which
    on an installed build meant somewhere under Program Files that the user
    could neither find nor write to.

    $AIGENESIS_OUTPUT_DIR overrides it, for a studio that keeps work on a
    project drive rather than in a profile.
    """
    override = os.environ.get("AIGENESIS_OUTPUT_DIR", "").strip()
    return Path(override) if override else documents_root() / "output"


def local_root() -> Path:
    """%LOCALAPPDATA%/AIGenesis — per-user machine state, not the user's work.

    Where things go that the user should never have to look at: a downloaded
    engine, a temp folder, a settings database. Distinct from documents_root(),
    which is for things they will look at.
    """
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA")
                    or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_STATE_HOME")
                    or Path.home() / ".local" / "state")
    return base / APP_NAME_DIR


def comfyui_root(beside_exe: Path | None = None) -> Path:
    """Where the ComfyUI tree lives for an installed build.

    Per user, because ComfyUI is not a program directory however much it looks
    like one: pip installs into python_embeded, ComfyUI-Manager clones into
    custom_nodes, the ~19 GB of models are downloaded rather than shipped, and
    the server writes its temp, database and settings inside the same tree. It
    is a mutable working tree that happens to contain executables, and Program
    Files is exactly the place Windows does not let a program modify itself.
    Installing it there produced the failure this all started from — the server
    could not create its own temp folder — and no amount of redirecting
    individual subdirectories changes what Manager and pip need.

    `beside_exe` is the installation directory, where builds before this put it.
    An install already sitting there wins: upgrading a machine must not strand
    23 GB and start the download again. Those keep working through the state
    redirect in comfy_server.state_dir.

    $COMFYUI_INSTALL_DIR overrides both — for a machine whose profile disk is
    too small for the models, which is a real thing on a 256 GB system SSD.
    Distinct from $COMFYUI_CUSTOM_PATH, which points at a ComfyUI somebody else
    installed and puts setup into read-only mode.
    """
    override = os.environ.get("COMFYUI_INSTALL_DIR", "").strip()
    if override:
        return Path(override)
    if beside_exe is not None:
        legacy = Path(beside_exe) / "comfyui"
        if (legacy / "python_embeded" / "python.exe").exists():
            return legacy
    return local_root() / "comfyui"


def state_root() -> Path:
    """Per-user scratch for a ComfyUI that cannot write inside itself.

    Only reached by an install from before ComfyUI moved out of Program Files —
    a per-user engine writes its own temp and database and needs none of this.
    Named comfyui-state rather than comfyui so it cannot be mistaken for, or
    collide with, the engine directory beside it. $COMFYUI_STATE_DIR overrides
    it; comfy_server.state_dir decides whether it is wanted at all.
    """
    return local_root() / "comfyui-state"
