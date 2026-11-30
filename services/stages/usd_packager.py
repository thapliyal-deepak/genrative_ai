"""FBX → structured USD package, headless.

Wraps the standalone `usd-packager` tool (its own self-contained exe with a
bundled Python + USD/pxr libraries — see the usd-packager repo), invoked as a
subprocess by path, exactly like the ComfyUI / Houdini / UniRig integrations:

    usd-packager.exe <fbx> <output_dir> --name <n> --variant <v> --version <ver> [--flat]

The tool writes a layered USD package under <output_dir>; the master layer is
<output_dir>/<name>.usda, which is what downstream stages consume.
"""
from __future__ import annotations

import glob as _glob
import os
import re
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from services import metrics
from services.stages.base import LogFn, StageError, logger, stream


@dataclass(frozen=True)
class Package:
    """Where the package landed. master is the layer to hand downstream."""
    master: str
    output_dir: str


def usd_safe_name(name: str) -> str:
    """Coerce name into something USD can use as a prim identifier.

    A USD prim path segment must match [A-Za-z_][A-Za-z0-9_]* — no spaces, no
    punctuation. An asset called "Maya Arora" made the packager emit
    `Ill-formed SdfPath </Maya Arora> at character 6 (' ')` and then exit
    non-zero, failing the whole item, so names are normalised here rather than
    left to every caller to remember.

    The result is also used for the folder names around the package, so the
    asset, its FBX directory and its layers all agree on one spelling.
    """
    # Accents are folded rather than replaced, so "Sürya" becomes Surya instead
    # of S_rya — studio asset names are not all ASCII.
    folded = unicodedata.normalize("NFKD", (name or "").strip())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", folded).strip("_")
    cleaned = re.sub(r"_{2,}", "_", cleaned)
    if not cleaned:
        return "asset"
    if cleaned[0].isdigit():
        return f"_{cleaned}"          # an identifier cannot start with a digit
    return cleaned


def package_dir(out_dir: str | os.PathLike, name: str) -> str:
    """A directory of its own for one package, under a folder that holds many.

    Everything that consumes a USD package treats the master layer's *folder* as
    the package: api.asset_library.zip_package uploads `master.parent` whole, and
    the library picks a package's root layer by matching a layer's stem against
    its parent directory. Two assets packaged into one directory are therefore
    not two packages but one corrupted one — a library push of either would
    upload both under a single name.

    The default output (a fresh temp directory named after the asset) has this
    level by construction, which is why the app's node never hit it. Any caller
    packaging into a folder the operator chose and keeps using has to add the
    level itself, and there are now three of those: the batch runner, that same
    node once a folder is picked, and the Blender addon.
    """
    return str(Path(out_dir) / f"{usd_safe_name(name)}_usd")


def resolve_tool(tool: str = "") -> str:
    """Find the packager: explicit path, then USD_PACKAGER_EXE, then nearby.

    "Nearby" means next to the app when frozen, then the working directory and
    its parent — which covers a sibling usd-packager checkout in dev and the
    copy build.py places beside the exe. Returns "" when nothing is found.
    """
    if tool and Path(tool).exists():
        return tool
    env = os.environ.get("USD_PACKAGER_EXE", "")
    if env and Path(env).exists():
        return env
    exe = "usd-packager.exe" if sys.platform == "win32" else "usd-packager"
    roots = [Path(sys.executable).parent] if getattr(sys, "frozen", False) else []
    roots += [Path.cwd(), Path.cwd().parent]
    for root in roots:
        for pat in (exe, f"usd-packager/{exe}", f"*/usd-packager/{exe}",
                    f"dist/usd-packager/{exe}"):
            hits = _glob.glob(str(root / pat))
            if hits:
                return hits[0]
    return ""


def build_command(tool: str, fbx_in: str, output_dir: str, name: str,
                  variant: str, version: str, flat: bool) -> list[str]:
    """The argv for one packaging run.

    A raw cli.py is only usable where the interpreter can import pxr (dev); the
    frozen exe and run.bat carry their own runtime, so they are invoked directly.
    """
    if tool.lower().endswith(".py"):
        base = [sys.executable, tool]
    else:
        base = [tool]
    cmd = base + [
        fbx_in, output_dir,
        "--name", name,
        "--variant", variant,
        "--version", version,
    ]
    if flat:
        cmd.append("--flat")
    return cmd


def run(fbx_in: str, *, output_dir: str = "", name: str = "",
        variant: str = "base", version: str = "v001", flat: bool = False,
        tool: str = "", log: Optional[LogFn] = None) -> Package:
    """Package an FBX and return the master layer + the directory it went into.

    name defaults to the FBX stem, which is what makes the GLB→FBX stage's
    naming carry all the way into the published layers. output_dir defaults to
    a fresh temp directory named after the asset.
    """
    say = logger(log)
    if not Path(fbx_in).exists():
        raise StageError(f"Input FBX not found: {fbx_in}")

    exe = resolve_tool(tool)
    if not exe:
        raise StageError(
            "usd-packager not found — set USD_PACKAGER_EXE or pass --tool")

    wanted = name.strip() or Path(fbx_in).stem or "asset"
    asset = usd_safe_name(wanted)
    if asset != wanted:
        say(f"Asset name “{wanted}” is not a valid USD identifier — "
            f"packaging as “{asset}”")
    out_dir = output_dir or tempfile.mkdtemp(prefix=f"usdpkg_{asset}_")
    os.makedirs(out_dir, exist_ok=True)

    cmd = build_command(exe, fbx_in, out_dir, asset,
                        variant.strip() or "base", version.strip() or "v001",
                        flat)
    with metrics.stage("usd_packager", flat=flat):
        say("Running: " + " ".join(Path(c).name if i == 0 else c
                                   for i, c in enumerate(cmd)))
        # cwd is the tool's own folder so run.bat / the frozen exe resolve their
        # bundled runtime relative to themselves.
        parent = Path(exe).parent
        code = stream(cmd, say, cwd=str(parent) if parent.exists() else None)
        if code != 0:
            raise StageError("usd-packager exited with errors — check log")

        master = Path(out_dir) / f"{asset}.usda"
        if not master.exists():
            raise StageError(f"Master layer not written: {master}")

    return Package(master=str(master), output_dir=out_dir)
