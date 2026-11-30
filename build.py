"""Build the AIGenesis distribution.

Usage:
    python build.py
    python build.py --output D:\\releases\\AIGenesis
    python build.py --skip-comfyui   # if ComfyUI already in output
    python build.py --skip-unirig    # if UniRig already in output
    python build.py --usd-packager-ref dev   # build usd-packager from dev, not main
    python build.py --jobs 16        # parallel file-copy threads (default: cpu_count*2)

Steps (run in parallel)
-----------------------
1. PyInstaller  → dist/AIGenesis/{AIGenesis,comfyui-installer}.exe
                  (two exes, one shared _internal/ — see aigenesis.spec)
2. Copy comfyui → <output>/comfyui/   (no models — downloaded on first run)
3. Copy unirig  → <output>/unirig/
4. Freeze usd-packager from vendor/usd_packager (its own PyInstaller run, in its
   own venv under build/) → <output>/usd-packager/
5. Move exe folder into <output>

Final layout
------------
<output>/
├── AIGenesis.exe          ← user double-clicks this. Runs ComfyUI directly if
│                            already installed; otherwise launches comfyui-installer.exe.
├── comfyui-installer.exe  ← setup/download flow (custom nodes, models, torch).
│                            Only invoked automatically when needed.
├── aigenesis-cli.exe      ← the stages without a GUI; what the Blender addon and
│                            a farm task call. Console app: result on stdout.
├── _internal/             ← PyInstaller runtime (Python + PySide6 etc.), shared
│                            by both exes above
├── comfyui/                ← ComfyUI without models
├── unirig/                 ← UniRig source
├── usd-packager/           ← usd-packager, frozen from the vendor/usd_packager
│                           submodule (USD Packager node auto-detects it).
│                           .source records the commit and FBX backend it was
│                           built from
├── README.md / SYSTEM_REQUIREMENTS.md / RELEASE_NOTES.md
│                           ← read before running; copied on every build
├── aigenesis_bridge.py    ← the Blender addon, stamped with this folder's CLI
│                            path so it needs no configuring. Install it from
│                            Blender: Preferences → Add-ons → Install from Disk
└── custom_nodes.json / models_manifest.json  (inside _internal/ via spec datas)
"""
from __future__ import annotations
import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from app_version import APP_NAME, VERSION

# Force UTF-8 stdout/stderr so log lines containing non-ASCII characters (→, …)
# don't raise UnicodeEncodeError on Windows consoles whose default code page is
# cp1252. Without this, printing a "done → path" line aborts the whole build
# even after PyInstaller has succeeded.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).parent.resolve()
_MANIFEST = HERE / "build" / ".build_manifest.json"

# Directories / suffixes that count as PyInstaller inputs
_SRC_DIRS    = ["ui", "services", "api"]
_SRC_GLOB    = "**/*.py"
_SPEC_FILES  = ["aigenesis.spec", "requirements.txt", "launcher.py", "main.py", "config.py",
                "app_version.py", "cli.py"]

# Bundled data (spec `datas`) that can change independently of any .py. Tracked
# in the fingerprint so editing only a workflow / manifest / extra-requirements
# still invalidates the cache and forces a rebundle — otherwise the incremental
# skip would silently ship a stale copy of these files.
_DATA_DIRS   = {"workflows": "**/*.json", "styles": "**/*"}
_DATA_FILES  = ["comfyui_extra_requirements.txt", "custom_nodes.json",
                "models_manifest.json"]


def _hash_file(p: Path) -> str:
    h = hashlib.md5()
    h.update(p.read_bytes())
    return h.hexdigest()


def _source_fingerprint() -> str:
    """MD5 over every source .py + spec file + bundled data file.

    Covers both code (ui/services/api + spec/entry files) and the spec `datas`
    that change independently of code (workflows, styles, manifests,
    extra-requirements), so a workflow-only edit still forces a rebuild.
    """
    h = hashlib.md5()
    files: list[Path] = []
    for d in _SRC_DIRS:
        files += sorted((HERE / d).glob(_SRC_GLOB))
    for d, glob in _DATA_DIRS.items():
        files += sorted(p for p in (HERE / d).glob(glob) if p.is_file())
    for f in _SPEC_FILES + _DATA_FILES:
        p = HERE / f
        if p.exists():
            files.append(p)
    for p in files:
        h.update(p.read_bytes())
    return h.hexdigest()


def _manifest_fingerprint() -> str | None:
    if _MANIFEST.exists():
        try:
            return json.loads(_MANIFEST.read_text()).get("fingerprint")
        except Exception:
            pass
    return None


def _save_manifest(fingerprint: str) -> None:
    _MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    _MANIFEST.write_text(json.dumps({"fingerprint": fingerprint}))


_SKIP_DIRS = frozenset({
    "__pycache__", ".git", ".github", ".hg", "node_modules",
    "venv", ".venv", "env", "dist", "build",
    "vendor",
    "models",                                       # downloaded on first run
    "frontend", "demo", "__generated__", "third_party", ".storybook",
})
_SKIP_SUFFIXES = frozenset({".pyc", ".pyo", ".pyd", ".un~", ".swp", ".swo"})
_SKIP_NAMES    = frozenset({".DS_Store", "Thumbs.db"})

# Vendor files we've patched — always re-synced even when comfyui/ already exists.
_COMFYUI_PATCHED = [
    "ComfyUI/app/logger.py",
    "ComfyUI/custom_nodes/comfyui-manager/prestartup_script.py",
    "ComfyUI/custom_nodes/ComfyUI-Trellis2/trellis2/pipelines/samplers/flow_euler.py",
    "ComfyUI/custom_nodes/ComfyUI-Trellis2/nodes.py",
]

_print_lock = threading.Lock()


def _log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def _skip(p: Path, skip_dirs: frozenset[str] = _SKIP_DIRS) -> bool:
    if p.is_dir()  and p.name in skip_dirs:         return True
    if p.is_file() and (p.suffix in _SKIP_SUFFIXES or p.name in _SKIP_NAMES): return True
    if p.is_file() and any(p.name.endswith(s) for s in _SKIP_SUFFIXES):       return True
    return False


def _collect_files(src: Path, dst: Path, pairs: list[tuple[Path, Path]],
                   skip_dirs: frozenset[str] = _SKIP_DIRS) -> None:
    """Walk src recursively, create dst dirs, collect (src_file, dst_file) pairs."""
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if _skip(item, skip_dirs):
            continue
        target = dst / item.name
        if item.is_dir():
            _collect_files(item, target, pairs, skip_dirs)
        else:
            pairs.append((item, target))


def _copy_file(src: Path, dst: Path) -> None:
    try:
        shutil.copy2(src, dst)
    except (shutil.SameFileError, FileNotFoundError, OSError):
        pass


def copy_tree(src: Path, dst: Path, jobs: int,
              skip_dirs: frozenset[str] = _SKIP_DIRS) -> None:
    """Copy directory tree using a thread pool for parallel file copies."""
    if dst.is_symlink():
        dst.unlink()
    pairs: list[tuple[Path, Path]] = []
    _collect_files(src, dst, pairs, skip_dirs)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futs = [pool.submit(_copy_file, s, d) for s, d in pairs]
        for f in as_completed(futs):
            f.result()


def step_pyinstaller(output: Path, clean: bool = False, force: bool = False) -> Path:
    build_dir = HERE / "build"
    dist_dir  = HERE / "dist"
    exe_dst   = output / "_internal"   # exists after a successful prior build

    # ── CMake-style skip: nothing changed since last build ─────────────────────
    fingerprint = _source_fingerprint()
    if not clean and not force and exe_dst.exists() and _manifest_fingerprint() == fingerprint:
        _log("[pyinstaller] sources unchanged — skipping (use --force to override)")
        # Return the already-flattened output folder sentinel
        return output / "__already_flat__"

    cmd = [
        sys.executable, "-m", "PyInstaller",
        str(HERE / "aigenesis.spec"),
        "--distpath", str(dist_dir),
        "--workpath", str(build_dir),
        "--noconfirm",
    ]
    if clean:
        cmd.append("--clean")
        _log("[pyinstaller] full clean build…")
    else:
        _log("[pyinstaller] incremental build (sources changed)…")

    subprocess.run(cmd, check=True)

    exe_folder = dist_dir / APP_NAME
    if not exe_folder.exists():
        sys.exit(f"ERROR: PyInstaller did not produce dist/{APP_NAME}/")
    # Every exe the installer's shortcuts and [Run] entries name. A spec that
    # stops producing one is otherwise found by whoever installs the build and
    # cannot find the program — which is exactly how AIGenesis-Web.exe went
    # missing once. Failing here names the file and the file to fix.
    for exe_name in (f"{APP_NAME}.exe", "comfyui-installer.exe",
                     "aigenesis-cli.exe", "AIGenesis-Web.exe"):
        if not (exe_folder / exe_name).exists():
            sys.exit(f"ERROR: PyInstaller did not produce {exe_name} — check aigenesis.spec")

    dst = output / f"{APP_NAME}_app"
    if dst.exists():
        shutil.rmtree(dst)
    shutil.move(str(exe_folder), str(dst))

    # Keep build/ cache — only wipe dist/ (already moved)
    shutil.rmtree(dist_dir, ignore_errors=True)

    _save_manifest(fingerprint)
    _log(f"[pyinstaller] done → {dst / f'{APP_NAME}.exe'} + {dst / 'comfyui-installer.exe'}")
    return dst


def step_copy_comfyui(src: Path, output: Path, jobs: int,
                      include_models: bool = False) -> None:
    dst = output / "comfyui"
    if dst.exists():
        _log("[comfyui] already present — syncing…")
        # Always sync patched vendor files
        for rel in _COMFYUI_PATCHED:
            s = src / rel
            d = dst / rel
            if s.exists() and d.exists():
                shutil.copy2(s, d)
        # Copy python_embeded/ if missing — required for can_spawn()
        py_src = src / "python_embeded"
        py_dst = dst / "python_embeded"
        if not py_dst.exists() and py_src.is_dir():
            _log("[comfyui] python_embeded missing — copying (may take a while)…")
            copy_tree(py_src, py_dst, jobs, skip_dirs=frozenset())
        # Copy ComfyUI/main.py if missing
        main_src = src / "ComfyUI" / "main.py"
        main_dst = dst / "ComfyUI" / "main.py"
        if not main_dst.exists() and main_src.exists():
            main_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(main_src, main_dst)
        _log("[comfyui] sync done")
        return
    if include_models:
        skip_dirs = _SKIP_DIRS - {"models"}
        _log("[comfyui] copying (including models)…")
    else:
        skip_dirs = _SKIP_DIRS
        _log("[comfyui] copying (no models)…")
    copy_tree(src, dst, jobs, skip_dirs)
    _log(f"[comfyui] done → {dst}")


def step_copy_unirig(src: Path, output: Path, jobs: int) -> None:
    dst = output / "unirig"
    if dst.exists():
        _log("[unirig] already present — skipping")
        return
    _log("[unirig] copying…")
    copy_tree(src, dst, jobs)
    _log(f"[unirig] done → {dst}")


# ── usd-packager ─────────────────────────────────────────────────────────────
# Built from source at vendor/usd_packager (a submodule) rather than vendored as
# a binary blob. Two things make it a build step of its own instead of a copy:
#
#   • it freezes with its *own* PyInstaller run, because it carries a bundled
#     Python plus the USD (pxr) libraries — a few hundred MB this app never
#     imports. Those deps live in a throwaway venv under build/, so nobody
#     building AIGenesis has to install USD into their own interpreter.
#   • its native FBX reader is C++ and needs the Autodesk FBX SDK. Without the
#     SDK the freeze still succeeds — usd-packager falls back to ufbx, which
#     reads geometry and skeletons but no skin weights. That is a real downgrade
#     for a rigged asset, so it is warned about here and again in the final
#     summary, and --require-usd-native turns it into an error for a release.
_USD_EXE    = "usd-packager.exe" if os.name == "nt" else "usd-packager"
_USD_VENV   = HERE / "build" / "usd-packager-venv"
_USD_DIST   = HERE / "build" / "usd-packager-dist"
_USD_STAMP  = ".source"      # provenance written into the bundle: sha, backend, ref
_USD_BRANCH = "main"         # only a fallback — .gitmodules is the real default


def _run_tagged(cmd: list[str], tag: str, cwd: Path | None = None) -> int:
    """Run cmd, echoing its output one prefixed line at a time.

    Prefixed because this runs concurrently with the app's own PyInstaller,
    whose output goes straight to the console — two unlabelled builds
    interleaved is unreadable.
    """
    # PYTHONIOENCODING because a piped child writes in the console code page by
    # default: usd-packager's own log lines contain em-dashes, and cp1252 bytes
    # arriving in a utf-8 pipe come out as mojibake.
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.Popen(
        cmd, cwd=str(cwd) if cwd else None, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1)
    for line in proc.stdout or ():
        line = line.rstrip()
        if line:
            _log(f"[{tag}] {line}")
    return proc.wait()


def _git(src: Path, *args: str, check: bool = False) -> str:
    got = subprocess.run(["git", *args], cwd=str(src), capture_output=True,
                         text=True, encoding="utf-8", errors="replace")
    if check and got.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {got.stderr.strip()}")
    return got.stdout.strip()


def usd_packager_branch() -> str:
    """The branch .gitmodules pins the submodule to.

    Read rather than hardcoded so the --usd-packager-ref default and
    `git submodule update --remote` cannot drift apart.
    """
    got = subprocess.run(
        ["git", "config", "-f", str(HERE / ".gitmodules"), "--get",
         "submodule.vendor/usd_packager.branch"],
        cwd=str(HERE), capture_output=True, text=True)
    return got.stdout.strip() or _USD_BRANCH


def _usd_packager_sync(src: Path, ref: str) -> str:
    """Put the checkout on `ref`; return the short sha it lands on.

    A branch is taken from the remote tip (origin/<ref>), so "build from main"
    means main as it is today and not whatever commit the submodule pointer
    happens to record. A tag or sha is checked out as given. Local work beats
    both — a dirty tree, or commits no remote branch has yet, are built as they
    stand: resetting someone's work in progress to a branch tip is not a build
    script's call to make.
    """
    if not (src / "build.py").exists():
        _log(f"[usd-packager] {src} is empty — git submodule update --init…")
        if subprocess.run(["git", "submodule", "update", "--init", "--", str(src)],
                          cwd=str(HERE)).returncode != 0:
            raise RuntimeError(
                f"could not initialise the submodule at {src} — clone with "
                f"--recurse-submodules, or pass --usd-packager-bundle / "
                f"--skip-usd-packager")

    if _git(src, "status", "--porcelain", "--untracked-files=no"):
        sha = _git(src, "rev-parse", "--short", "HEAD")
        _log(f"[usd-packager] WARNING: {src} has uncommitted changes — building "
             f"it as it stands ({sha}), not switching to '{ref}'")
        return sha

    if subprocess.run(["git", "fetch", "--quiet", "origin", ref], cwd=str(src),
                      capture_output=True).returncode != 0:
        _log(f"[usd-packager] WARNING: could not fetch '{ref}' from origin "
             f"(offline, or no such ref) — trying the local checkout")

    # Commits that no remote branch contains exist only in this checkout, and
    # the -B below would move the branch off them — recoverable from the reflog,
    # but only by someone who knows to look. Asked for a *different* branch this
    # does not trigger: HEAD is then contained by the remote branch it came from.
    if not _git(src, "branch", "--remotes", "--contains", "HEAD"):
        sha = _git(src, "rev-parse", "--short", "HEAD")
        _log(f"[usd-packager] WARNING: {src} has commits no remote branch has "
             f"({sha}) — building those rather than resetting to '{ref}'")
        return sha

    # A branch resolves through origin/, so the build follows the remote tip;
    # -B moves the local branch there instead of leaving a detached HEAD.
    if _git(src, "rev-parse", "--verify", "--quiet", f"origin/{ref}"):
        _git(src, "checkout", "-B", ref, f"origin/{ref}", check=True)
    elif _git(src, "rev-parse", "--verify", "--quiet", ref):
        _git(src, "checkout", "--detach", ref, check=True)
    else:
        raise RuntimeError(f"'{ref}' is not a branch, tag or commit in {src}")

    sha = _git(src, "rev-parse", "--short", "HEAD")
    _log(f"[usd-packager] source: {ref} @ {sha}")
    return sha


def _fbx_sdk_root(src: Path, explicit: str | None) -> Path | None:
    """Locate an Autodesk FBX SDK for usd-packager's native reader, or None.

    usd-packager's CMakeLists defaults to a hand-extracted "FBX SDK/<version>"
    in its own root — where a developer who unzipped it puts it, but a fresh
    submodule clone has nothing there, so the normal install location is
    checked too.
    """
    if explicit:
        root = Path(explicit).resolve()
        if not (root / "include" / "fbxsdk.h").exists():
            sys.exit(f"ERROR: no include/fbxsdk.h under "
                     f"--usd-packager-sdk-root {root}")
        return root

    for var in ("FBX_SDK_ROOT", "FBXSDK_ROOT"):
        val = os.environ.get(var, "").strip()
        if val and (Path(val) / "include" / "fbxsdk.h").exists():
            return Path(val).resolve()

    found: list[Path] = []
    for base in (src / "FBX SDK", Path(r"C:/Program Files/Autodesk/FBX/FBX SDK")):
        if base.is_dir():
            found += [p for p in base.iterdir()
                      if (p / "include" / "fbxsdk.h").exists()]
    return max(found, key=lambda p: p.name) if found else None


def _usd_packager_python(src: Path, clean: bool) -> Path:
    """A venv holding usd-packager's build deps; created once, reused after.

    Deliberately not the build interpreter: usd-core is a few hundred MB of USD
    libraries only the frozen tool ever imports, and making everyone who builds
    the app carry them would be a poor trade for one bundled exe.
    """
    py = _USD_VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    req = src / "requirements.txt"
    stamp = _USD_VENV / ".deps"
    want = _hash_file(req) if req.exists() else "no-requirements"

    if not clean and py.exists() and stamp.exists() \
            and stamp.read_text().strip() == want:
        _log(f"[usd-packager] reusing build venv → {_USD_VENV}")
        return py

    if clean and _USD_VENV.exists():
        shutil.rmtree(_USD_VENV, ignore_errors=True)
    if not py.exists():
        _log("[usd-packager] creating build venv…")
        if _run_tagged([sys.executable, "-m", "venv", str(_USD_VENV)], "usd-packager"):
            raise RuntimeError("could not create the usd-packager build venv")

    _log("[usd-packager] installing build deps (usd-core, pyufbx, PyInstaller)…")
    pip = [str(py), "-m", "pip", "install", "--disable-pip-version-check", "-q"]
    if _run_tagged(pip + (["-r", str(req)] if req.exists() else []) + ["pyinstaller"],
                   "usd-packager"):
        raise RuntimeError(
            "installing usd-packager's build deps failed — see the log above. "
            "No network? Pass --usd-packager-bundle to copy a prebuilt bundle "
            "instead, or --skip-usd-packager to build without the tool")
    stamp.write_text(want, encoding="utf-8")
    return py


def _usd_packager_smoke(bundle: Path, src: Path, backend: str) -> None:
    """Make the frozen tool package one FBX for real, and fail the build if it can't.

    A freeze can succeed and still produce a tool with no working FBX backend.
    usd-packager picks its backend at runtime and each candidate reports itself
    "unavailable" by swallowing an ImportError, so a dependency missing from the
    bundle is indistinguishable from a machine that simply has no FBX SDK — the
    tool starts, prints its banner, and then declines to read anything. Nothing
    about the folder shows it, and `--help` passes either way. So it is made to
    do its actual job once, here, where the failure is a build failure and not
    an artist's.

    The reader is pinned rather than left on "auto" because the auto chain ends
    at a stub backend that is *always* available and writes valid, empty USD: it
    exits 0 and produces every layer the check would otherwise look for. Naming
    the backend this build was frozen for makes an unavailable one an error.

    The fixture is the rooster in usd-packager's own repo: a skinned mesh with
    textures, which is the shape of thing this stage exists to package.
    """
    reader = "fbx-native" if backend == "native" else "ufbx"
    fixture = src / "examples" / "resources" / "rooster" / "rooster.Fbx"
    if not fixture.exists():
        _log(f"[usd-packager] WARNING: no fixture at {fixture} — cannot verify "
             f"the frozen tool reads an FBX")
        return

    out = _USD_DIST / "smoke"
    shutil.rmtree(out, ignore_errors=True)
    _log(f"[usd-packager] smoke test: packaging the rooster fixture with "
         f"--reader {reader}…")
    # cwd is the bundle, matching how services/stages/usd_packager.py invokes it.
    got = subprocess.run(
        [str(bundle / _USD_EXE), str(fixture), str(out),
         "--name", "smoke", "--reader", reader],
        cwd=str(bundle), capture_output=True, text=True,
        encoding="utf-8", errors="replace")

    if got.returncode == 0 and (out / "smoke.usda").exists():
        _log("[usd-packager] smoke test passed")
        shutil.rmtree(out, ignore_errors=True)
        return

    for line in (got.stdout + got.stderr).splitlines()[-20:]:
        if line.strip():
            _log(f"[usd-packager] | {line.rstrip()}")
    raise RuntimeError(
        f"the frozen usd-packager cannot package an FBX with its '{reader}' "
        f"backend (see the tail above). Where that backend is ufbx, the usual "
        f"cause is usd_packager.spec not collecting something ufbx imports at "
        f"runtime. Rebuild with --usd-packager-sdk-root for the native reader, "
        f"or copy a bundle known to work with --usd-packager-bundle")


def step_build_usd_packager(src: Path, output: Path, *, ref: str,
                            sdk_root: str | None, require_native: bool,
                            clean: bool, force: bool) -> str | None:
    """Freeze usd-packager from source → <output>/usd-packager/.

    Returns a caveat about the FBX backend for the build summary, or None when
    there is nothing to warn about.
    """
    dst = output / "usd-packager"
    sha = _usd_packager_sync(src, ref)

    # Resolved before the up-to-date check, so a build that gained (or lost) the
    # SDK since last time rebuilds rather than shipping the other backend, and
    # so --require-usd-native fails immediately instead of after a cached skip.
    sdk = _fbx_sdk_root(src, sdk_root)
    if sdk and not shutil.which("cmake"):
        msg = (f"an FBX SDK is present at {sdk} but cmake is not on PATH — "
               f"the native FBX reader cannot be compiled")
        if require_native:
            raise RuntimeError(msg)
        _log(f"[usd-packager] WARNING: {msg}")
        sdk = None
    note = None
    if not sdk:
        msg = ("no Autodesk FBX SDK found — usd-packager falls back to ufbx, "
               "which reads geometry and skeletons but no skin weights, so a "
               "rigged asset packages unskinned. Pass --usd-packager-sdk-root "
               "or set FBX_SDK_ROOT")
        if require_native:
            raise RuntimeError(f"--require-usd-native: {msg}")
        _log(f"[usd-packager] WARNING: {msg}")
        note = "ufbx fallback — no skin weights"
    backend = "native" if sdk else "ufbx"

    stamp = dst / _USD_STAMP
    if not clean and not force and (dst / _USD_EXE).exists() and stamp.exists() \
            and stamp.read_text().split()[:2] == [sha, backend]:
        _log(f"[usd-packager] {sha} ({backend}) already built — skipping "
             f"(--force to rebuild)")
        return note

    py = _usd_packager_python(src, clean)
    cmd = [str(py), str(src / "build.py"), "--freeze", "-o", str(_USD_DIST)]
    cmd += ["--sdk-root", str(sdk)] if sdk else ["--skip-native"]
    if clean:
        cmd.append("--clean")

    _log(f"[usd-packager] freezing {ref} @ {sha} ({backend} FBX backend)…")
    if _run_tagged(cmd, "usd-packager", cwd=src):
        raise RuntimeError("usd-packager's build.py --freeze failed — see above")

    produced = _USD_DIST / "usd-packager"
    if not (produced / _USD_EXE).exists():
        raise RuntimeError(f"the freeze produced no {produced / _USD_EXE}")

    # Before the copy, so a tool that cannot read an FBX never reaches <output>.
    _usd_packager_smoke(produced, src, backend)
    step_copy_usd_packager(produced, output, replace=True)
    stamp.write_text(f"{sha} {backend} ({ref})\n", encoding="utf-8")
    return note


def step_copy_usd_packager(src: Path, output: Path, replace: bool = False) -> None:
    """Copy a frozen usd-packager bundle → <output>/usd-packager/.

    The USD Packager node auto-detects it there (next to the app exe). This is a
    PyInstaller onedir bundle, so it MUST be copied byte-for-byte — copy_tree()'s
    _skip() would strip .pyd/.pyc and break the frozen runtime, hence copytree.
    """
    dst = output / "usd-packager"
    if dst.exists():
        if not replace:
            _log("[usd-packager] already present — skipping (delete to refresh)")
            return
        shutil.rmtree(dst)
    _log("[usd-packager] copying frozen bundle…")
    shutil.copytree(src, dst)
    _log(f"[usd-packager] done → {dst / _USD_EXE}")


# Documentation shipped next to the exe. Deliberately *not* in the spec's
# `datas`: anything under _internal/ is a file nobody opens, and these are meant
# to be read before the app is run at all — the requirements sheet especially,
# which answers "will this machine even work" without launching anything.
_DOCS = ["README.md", "SYSTEM_REQUIREMENTS.md", "RELEASE_NOTES.md"]

# The IT deployment script, shipped in the output root beside the exe it
# installs. It defaults -Source to its own folder, so a technician can run it
# from the distribution with no arguments at all.
_INSTALLER = Path("tools") / "install-aigenesis.ps1"

_ADDON = Path("blender_addon") / "aigenesis_bridge.py"
# Ships beside the addon so the installer can drop it into a Blender
# "scripts/startup" folder. Not stamped and not edited — it finds the addon
# by scanning Blender's own script paths, so one copy works for a per-user
# install and a machine-wide one alike.
_AUTOENABLE = Path("blender_addon") / "aigenesis_autoenable.py"
_ISS = Path("installer") / "aigenesis.iss"
_MODEL_SOURCE = Path("services") / "fal_models.py"


def _app_fal_models() -> list:
    """(id, label) for every fal model the app offers, parsed rather than imported.

    ast, because importing ui.nodes would pull PySide6 into the build process to
    read a list of strings — and would fail outright in an environment that has
    the repo but not Qt.
    """
    text = (HERE / _MODEL_SOURCE).read_text(encoding="utf-8")
    for node in ast.parse(text).body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(getattr(t, "id", "") == "FAL_MODELS" for t in node.targets):
            continue
        # The app stores (label, id); the addon's enum wants the id first.
        return [(mid, label) for label, mid in ast.literal_eval(node.value)]
    return []


def _model_stamp() -> str:
    """The _SHIPPED_MODELS block to write into the addon, or "" if unreadable."""
    try:
        models = _app_fal_models()
    except (OSError, SyntaxError, ValueError) as exc:
        _log(f"[addon] WARN: could not read {_MODEL_SOURCE.as_posix()}: {exc}")
        return ""
    # Multi-view models want several images under their own field names; the
    # addon's operator submits one, so they would only ever fail there.
    models = [(mid, label) for mid, label in models if "multi" not in mid]
    if not models:
        return ""
    lines = ["_SHIPPED_MODELS = ["]
    # The id doubles as the tooltip: knowing the exact endpoint is what you want
    # when a model misbehaves.
    lines += [f"    ({mid!r}, {label!r}, {mid!r})," for mid, label in models]
    lines.append("]")
    return "\n".join(lines)


def step_copy_blender_addon(output: Path) -> str:
    """Copy the Blender addon into the output, stamped with this build's CLI path.

    Shipped next to the exe because that is where an operator looks for it: the
    addon is installed through Blender, from the same folder they were handed.

    Stamped rather than copied verbatim because Blender's "Install from Disk"
    copies the .py into its own addons folder, so at runtime the addon cannot see
    where it came from — __file__ points at the copy. Writing the absolute CLI
    path into the file is the one clue that survives, and it is what makes the
    addon work with no configuration at all on a machine with one build.

    Runs with the docs, outside the PyInstaller fingerprint, so editing the addon
    and rebuilding refreshes it without a --force.
    """
    src = HERE / _ADDON
    if not src.exists():
        _log(f"[addon] {_ADDON.as_posix()} not found — skipping")
        return ""
    cli = output / "aigenesis-cli.exe"
    text = src.read_text(encoding="utf-8")
    # repr() rather than quoting it ourselves: the path is full of backslashes,
    # and both re's replacement template and the resulting Python source would
    # read them as escapes. A lambda repl for the same reason — a template
    # expands \U, which is any path under C:\Users.
    stamp = f"_SHIPPED_CLI = {str(cli)!r}"
    patched, n = re.subn(r'^_SHIPPED_CLI = ""$', lambda _m: stamp, text,
                         count=1, flags=re.M)
    if not n:
        # The placeholder is the contract between the two files; a silent
        # unstamped copy would look installed and then find no CLI.
        _log("[addon] WARN: no _SHIPPED_CLI placeholder to stamp — copying as is")

    # The model list, from the same source the app's own menu reads. The addon
    # cannot import it, and the hand-written copy it fell back on drifted until
    # Meshy answered 404 — so the build refreshes it on every copy.
    models = _model_stamp()
    if models:
        patched, m = re.subn(r"^_SHIPPED_MODELS = \[\]$", lambda _x: models,
                             patched, count=1, flags=re.M)
        if not m:
            _log("[addon] WARN: no _SHIPPED_MODELS placeholder — keeping the "
                 "addon's built-in list")
    else:
        m = 0
        _log("[addon] WARN: no fal models read — keeping the addon's built-in list")

    dst = output / _ADDON.name
    dst.write_text(patched, encoding="utf-8")
    detail = f" (CLI: {cli})" if n else ""
    if m:
        detail += f" ({models.count(chr(10)) - 1} fal models)"
    _log(f"[addon] {dst.name} → {output}{detail}")

    # The installer's machine-wide Blender step needs this beside the addon.
    auto = HERE / _AUTOENABLE
    if auto.exists():
        shutil.copy2(auto, output / auto.name)
    else:
        _log(f"[addon] WARN: {auto.name} not found — the installer's Blender "
             f"component will have nothing to auto-enable with")
    return dst.name


def find_iscc() -> Path | None:
    """Inno Setup's command-line compiler, or None.

    winget installs it per-user, under %LOCALAPPDATA%, which is neither on PATH
    nor under either Program Files — so look there before giving up. Build-machine
    only: nothing about an installed AIGenesis needs Inno.
    """
    got = shutil.which("ISCC.exe")
    if got:
        return Path(got)
    for base in (os.environ.get("LOCALAPPDATA", ""),
                 os.environ.get("ProgramW6432", ""),
                 os.environ.get("ProgramFiles(x86)", "")):
        if not base:
            continue
        for rel in (Path("Programs") / "Inno Setup 6", Path("Inno Setup 6")):
            cand = Path(base) / rel / "ISCC.exe"
            if cand.exists():
                return cand
    return None


def step_build_installer(output: Path, out_dir: Path) -> str | None:
    """Compile the single-file installer from the finished layout.

    The payload is this build minus comfyui\ — ~840 MB against ~29 GB, and the
    engine is fetched by comfyui-installer.exe rather than carried. Excluded in
    the .iss rather than here, so the distribution folder stays complete and only
    the packaged copy is trimmed.
    """
    iscc = find_iscc()
    if iscc is None:
        _log("[installer] Inno Setup not found — skipping "
             "(winget install JRSoftware.InnoSetup)")
        return None
    iss = HERE / _ISS
    if not iss.exists():
        _log(f"[installer] {iss.name} not found — skipping")
        return None

    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [str(iscc),
           f"/DPayload={output}",
           f"/DAppVersion={VERSION}",
           f"/DOutDir={out_dir}",
           str(iss)]
    _log(f"[installer] compiling {iss.name} (a few minutes — it recompresses "
         f"the whole payload)…")
    got = subprocess.run(cmd, capture_output=True, text=True,
                         encoding="utf-8", errors="replace")
    if got.returncode != 0:
        _log(f"[installer] FAILED (exit {got.returncode})")
        # stderr first, and always: ISCC reports the actual error there and puts
        # only progress on stdout, so printing the stdout tail alone showed six
        # lines of "Compressing: ..." and hid the reason completely.
        for line in (got.stderr or "").strip().splitlines():
            _log(f"[installer]   {line}")
        for line in (got.stdout or "").strip().splitlines()[-4:]:
            _log(f"[installer]   | {line}")
        # The one failure the message alone will not explain. ISCC is not
        # long-path aware whatever the OS is set to, and PyInstaller bundles
        # paths (pkg_resources test data) that leave little headroom.
        longest = max((len(str(p)) for p in output.rglob("*")), default=0)
        if longest > 240:
            _log(f"[installer]   NOTE: the longest path in the payload is "
                 f"{longest} characters, against a 260 limit ISCC still obeys. "
                 f"Build to a shorter --output.")
        return None

    made = sorted(out_dir.glob(f"{APP_NAME}-Setup-*.exe"),
                  key=lambda p: p.stat().st_mtime)
    if not made:
        _log("[installer] compiler reported success but produced no exe")
        return None
    exe = made[-1]
    _log(f"[installer] {exe.name} → {out_dir}  "
         f"({exe.stat().st_size / (1024 * 1024):.0f} MB)")
    return str(exe)


# What a deployed .env may contain. An allowlist, not a denylist: the developer
# .env this is read from also holds LAST_OUT_DIR (a personal path), test-account
# credentials, and whatever else someone was debugging with. A denylist would ship
# the next key nobody remembered to exclude.
# ASSET_NAS_ROOT belongs here with the other endpoints: it is a share path the
# whole studio writes to, not a secret, and Upload refuses outright without it
# ("No share configured"). Left out, every installed machine had the feature and
# nowhere to put the result — the code shipped and the configuration did not.
_ENV_SHIP = ("THEATER_URL", "AWS_API_URL", "ASSET_NAS_ROOT", "HF_TOKEN")
# Present so the file documents them, but never carried: a fal key is billed per
# call, and one shared across the studio cannot be attributed or rotated cheaply.
_ENV_BLANK = ("FAL_KEY",)


def step_copy_env(output: Path, env_src: Path | None = None) -> str | None:
    """Write a deployable .env beside the exe — endpoints and HF_TOKEN, no more.

    config.py reads this as the lowest of three layers beside the exe, so without
    it an installed app has no Asset Library URL and no HuggingFace token — and
    ComfyUI's setup then skips the gated model repos (dinov3-*) with a logged
    warning, leaving Trellis to fail much later with a missing DINOv3.

    Kept under its own name rather than renamed to .env by the installer. That
    rename came with onlyifdoesntexist, and the app creates .env itself the first
    time someone picks an output folder — so on any machine that had been used
    once, every later install quietly declined to deploy the config at all.

    The developer .env is the source but never the thing shipped. Only _ENV_SHIP
    crosses over, and the values live in an untracked file — nothing secret is in
    the repository, and the list of what ships is reviewable in this one.
    """
    src = env_src or (HERE / ".env")
    if not src.exists():
        _log(f"[env] {src.name} not found — the build ships no .env, so a machine "
             f"will have no endpoints or HF token")
        return None

    found: dict[str, str] = {}
    for line in src.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        found[k.strip()] = v.strip()

    lines = [
        "# AIGenesis — deployed configuration.",
        "# Written by build.py. Endpoints and the HuggingFace token needed for",
        "# ComfyUI's model downloads; no fal.ai key — add yours below.",
        "",
    ]
    carried, missing = [], []
    for key in _ENV_SHIP:
        if found.get(key):
            lines.append(f"{key}={found[key]}")
            carried.append(key)
        else:
            missing.append(key)
    lines.append("")
    for key in _ENV_BLANK:
        lines.append(f"{key}=")
    lines.append("")

    # .env.deploy, not .env: the output folder is also the developer's working
    # build, and its .env holds the fal key they test with. The installer renames
    # this to .env on the way in.
    dst = output / ".env.deploy"
    dst.write_text(chr(10).join(lines), encoding="utf-8")
    note = f"{len(carried)} carried ({', '.join(carried)})"
    if missing:
        note += f", MISSING: {', '.join(missing)}"
    _log(f"[env] .env.deploy → {output}  ({note}; "
         f"{', '.join(_ENV_BLANK)} left blank) — read beneath any .env")
    return ".env.deploy"


def step_copy_docs(output: Path) -> list[str]:
    """Copy the shipped docs into the output root, overwriting older copies.

    Runs on every build including the sources-unchanged fast path, so editing a
    doc and rebuilding updates it without a --force: the docs are not part of the
    PyInstaller fingerprint, precisely so a typo fix does not cost a rebundle.
    """
    written: list[str] = []
    for name in _DOCS:
        src = HERE / name
        if not src.exists():
            _log(f"[docs] {name} not found — skipping")
            continue
        shutil.copy2(src, output / name)
        written.append(name)
    installer = HERE / _INSTALLER
    if installer.exists():
        shutil.copy2(installer, output / installer.name)
        written.append(installer.name)
    else:
        _log(f"[docs] {_INSTALLER} not found — skipping")
    _log(f"[docs] copied {', '.join(written)}" if written else "[docs] none found")
    return written


def flatten_exe(exe_folder: Path, output: Path) -> None:
    """Move AIGenesis.exe + _internal/ up into output root."""
    for item in exe_folder.iterdir():
        target = output / item.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        shutil.move(str(item), str(output))
    exe_folder.rmdir()


def main() -> None:
    ap = argparse.ArgumentParser(description=f"Build the {APP_NAME} distribution")
    ap.add_argument("--output", default=str(HERE.parent / f"{APP_NAME}-dist"),
                    help=f"Output directory (default: ../{APP_NAME}-dist)")
    ap.add_argument("--comfyui-src", default=str(HERE / "vendor" / "ComfyUI"),
                    help="ComfyUI source directory")
    ap.add_argument("--unirig-src",  default=str(HERE / "vendor" / "UniRig"),
                    help="UniRig source directory")
    ap.add_argument("--skip-comfyui",    action="store_true")
    ap.add_argument("--include-unirig",  action="store_true",
                    help="Bundle UniRig into the output (skipped by default)")
    ap.add_argument("--include-models",  action="store_true",
                    help="Bundle ComfyUI models into the output (large — skipped by default)")
    ap.add_argument("--usd-packager-src", default=str(HERE / "vendor" / "usd_packager"),
                    help="usd-packager checkout to build from "
                         "(default: vendor/usd_packager, a submodule)")
    ap.add_argument("--usd-packager-ref", default=None,
                    help="Branch, tag or commit of usd-packager to build "
                         f"(default: the branch .gitmodules pins — "
                         f"currently '{usd_packager_branch()}'). A branch is "
                         "taken from its remote tip, not the submodule pointer.")
    ap.add_argument("--usd-packager-sdk-root", default=None,
                    help="Autodesk FBX SDK root for usd-packager's native FBX "
                         "reader. Auto-detected from $FBX_SDK_ROOT and the "
                         "usual install paths; without it the tool falls back "
                         "to ufbx (no skin weights)")
    ap.add_argument("--require-usd-native", action="store_true",
                    help="Fail the build rather than freeze usd-packager with "
                         "the ufbx fallback — use this for a release")
    ap.add_argument("--usd-packager-bundle", default=None,
                    help="Copy this already-frozen usd-packager bundle instead "
                         "of building one from source")
    ap.add_argument("--skip-usd-packager", action="store_true",
                    help="Don't bundle usd-packager at all")
    ap.add_argument("--clean",           action="store_true",
                    help="Wipe PyInstaller cache before building (slow — first build or after dep changes)")
    ap.add_argument("--force",           action="store_true",
                    help="Force PyInstaller even if sources are unchanged")
    ap.add_argument("--launcher-only",   action="store_true",
                    help="Patch launcher.py into an existing build without re-running PyInstaller")
    ap.add_argument("--env-file", default=None,
                    help="Source for the deployed .env (default: ./.env). Only the "
                         "allowlisted keys cross over — see _ENV_SHIP")
    ap.add_argument("--installer", action="store_true",
                    help="Also compile the single-file installer with Inno Setup "
                         "(adds a few minutes — it recompresses the whole payload)")
    ap.add_argument("--installer-out", default=None,
                    help="Where the Setup exe goes (default: alongside the output "
                         "folder, not inside it — the installer must not package "
                         "a copy of itself)")
    ap.add_argument("--jobs", type=int,
                    default=min(32, (os.cpu_count() or 4) * 2),
                    help="Parallel file-copy threads (default: cpu_count*2)")
    args = ap.parse_args()

    output           = Path(args.output).resolve()
    # PyInstaller stages into <repo>/dist and step_pyinstaller deletes that
    # folder once it has moved the exes out. Pointing --output at it means the
    # build wipes its own result at the end, having reported success — so refuse
    # the one directory name that looks like the obvious place to put a build.
    if output == HERE / "dist":
        sys.exit(f"ERROR: --output cannot be {output} — PyInstaller stages there "
                 f"and the build deletes it afterwards. Use ../{APP_NAME}-dist "
                 f"(the default), or any other folder.")
    comfyui_src      = Path(args.comfyui_src).resolve()
    unirig_src       = Path(args.unirig_src).resolve()
    usd_packager_src = Path(args.usd_packager_src).resolve()

    print(f"Output : {output}")
    print(f"Jobs   : {args.jobs} file-copy threads")
    print()

    output.mkdir(parents=True, exist_ok=True)

    # ── launcher-only fast path ────────────────────────────────────────────────
    if args.launcher_only:
        internal = output / "_internal"
        if not internal.is_dir():
            sys.exit(f"ERROR: no _internal/ found in {output} — run a full build first")
        import compileall, py_compile
        src = HERE / "launcher.py"
        # Recompile launcher.py and overwrite the cached .pyc in _internal/
        import importlib.util, marshal, struct, time as _time
        py_compile.compile(str(src), optimize=0)
        pyc_src = HERE / "__pycache__"
        # Find the compiled file and copy it to _internal/
        pyc_files = list(pyc_src.glob("launcher.cpython-*.pyc"))
        if not pyc_files:
            sys.exit("ERROR: could not find compiled launcher.pyc")
        import glob as _glob
        dst_pyc = list(internal.glob("launcher.cpython-*.pyc"))
        target = dst_pyc[0] if dst_pyc else internal / pyc_files[0].name
        shutil.copy2(pyc_files[0], target)
        print(f"launcher patched → {target}")
        return

    # PyInstaller + both copies run concurrently
    tasks: list[tuple[str, callable]] = [
        ("pyinstaller", lambda: step_pyinstaller(output, clean=args.clean, force=args.force)),
    ]
    if not args.skip_comfyui:
        if not comfyui_src.is_dir():
            print(f"  WARN: ComfyUI not found at {comfyui_src} — skipping")
        else:
            py_embeded = comfyui_src / "python_embeded"
            if not py_embeded.is_dir():
                sys.exit(
                    f"ERROR: python_embeded/ not found at {py_embeded}\n"
                    "       This is the portable Python runtime required to run ComfyUI.\n"
                    "       Fix: run  python setup.py  first, or download the ComfyUI\n"
                    "       Windows portable and place it at:\n"
                    f"         {comfyui_src}\n"
                    "       so that  python_embeded/python.exe  exists inside it.\n"
                    "       (or pass  --skip-comfyui  to build without ComfyUI)"
                )
            tasks.append(("comfyui", lambda: step_copy_comfyui(
                comfyui_src, output, args.jobs, args.include_models)))
    if args.include_unirig:
        if not unirig_src.is_dir():
            print(f"  WARN: UniRig not found at {unirig_src} — skipping")
        else:
            tasks.append(("unirig", lambda: step_copy_unirig(unirig_src, output, args.jobs)))
    if args.skip_usd_packager:
        print("  usd-packager: skipped — the USD Packager node will find no tool")
    elif args.usd_packager_bundle:
        bundle = Path(args.usd_packager_bundle).resolve()
        if not (bundle / _USD_EXE).exists():
            sys.exit(f"ERROR: no {_USD_EXE} in --usd-packager-bundle {bundle}")
        tasks.append(("usd-packager",
                      lambda: step_copy_usd_packager(bundle, output, replace=True)))
    else:
        tasks.append(("usd-packager", lambda: step_build_usd_packager(
            usd_packager_src, output,
            ref=args.usd_packager_ref or usd_packager_branch(),
            sdk_root=args.usd_packager_sdk_root,
            require_native=args.require_usd_native,
            clean=args.clean, force=args.force)))

    results: dict[str, object] = {}
    errors:  list[BaseException] = []

    def run(name: str, fn) -> None:
        try:
            results[name] = fn()
        except Exception as exc:
            errors.append(exc)
            _log(f"[{name}] FAILED: {exc}")

    threads = [threading.Thread(target=run, args=(name, fn), daemon=True)
               for name, fn in tasks]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    if errors:
        sys.exit(f"Build failed: {errors[0]}")

    exe_folder = results["pyinstaller"]

    already_flat = str(exe_folder).endswith("__already_flat__")
    if not already_flat:
        print()
        print("Finalising layout…")
        flatten_exe(exe_folder, output)

    # After flatten, so the docs cannot be clobbered by a same-named file moved
    # up from the exe folder, and outside the `if` so an unchanged-sources build
    # still refreshes them.
    docs = step_copy_docs(output)
    # After the CLI exe is in place, since the stamp is a path to it — the file
    # need not exist to be named, but a build that skipped it should say so.
    addon = step_copy_blender_addon(output)
    env = step_copy_env(output,
                        Path(args.env_file).resolve() if args.env_file else None)

    # Last, and deliberately outside the output folder: the payload is globbed
    # whole, so a Setup.exe written into it would be swallowed by the next build's
    # own installer.
    setup_exe = None
    if args.installer:
        installer_out = (Path(args.installer_out).resolve()
                         if args.installer_out else output.parent / "installers")
        setup_exe = step_build_installer(output, installer_out)

    print()
    print("=" * 60)
    if already_flat:
        print("  Build skipped — sources unchanged")
    else:
        print("  Build complete!")
    print(f"  Folder    : {output}")
    print(f"  App exe   : {output / f'{APP_NAME}.exe'}")
    if (output / "AIGenesis-Web.exe").exists():
        print(f"  Web tray  : {output / 'AIGenesis-Web.exe'}  (the Start Menu's "
              f"{APP_NAME} entry)")
    print(f"  Installer : {output / 'comfyui-installer.exe'}")
    if (output / "aigenesis-cli.exe").exists():
        print(f"  CLI       : {output / 'aigenesis-cli.exe'}")
    if (output / "usd-packager").exists():
        # results holds the backend caveat when the tool was built here — a
        # ufbx-only freeze is easy to miss in a long log and impossible to spot
        # in the folder, so it is repeated where the build is signed off.
        caveat = results.get("usd-packager")
        print(f"  USD tool  : {output / 'usd-packager' / _USD_EXE}"
              + (f"  ({caveat})" if caveat else ""))
    if docs:
        print(f"  Docs      : {', '.join(docs)}")
    if addon:
        print(f"  Blender   : {output / addon}  (install from Blender's "
              f"Preferences → Add-ons → Install from Disk)")
    if env:
        print(f"  Config    : {output / env}  (endpoints + HF_TOKEN, no fal key)")
    if setup_exe:
        print(f"  Setup     : {setup_exe}")
    print("=" * 60)


if __name__ == "__main__":
    main()
