#!/usr/bin/env python3
"""Build distribution bundle for AIGenesis.

Usage:
    python bundle.py                           # dev junctions, default output
    python bundle.py --mode dist               # full copy for shipping
    python bundle.py --output C:\\my\\bundle   # custom output path
    python bundle.py --comfyui-src <path> --unirig-src <path>

Output layout:
    <output>/
    ├── launch.bat          Windows launcher (sets BUNDLE_ROOT, starts app)
    ├── launch.sh           Unix launcher
    ├── install.bat         First-time UniRig dep installer (Windows)
    ├── app/                Qt application (junction in dev mode, copy in dist)
    ├── comfyui/            ComfyUI-Easy-Install
    └── unirig/             UniRig + unirig_server.py
"""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from app_version import APP_NAME

HERE = Path(__file__).parent.resolve()

_SKIP_DIRS  = frozenset({
    "__pycache__", ".git", ".github", ".hg", "node_modules",
    "venv", ".venv", "env", ".env",
    "lightning_logs", "logs", ".pytest_cache", ".mypy_cache",
    "dist", "build",
    # vendor/ contains ComfyUI & UniRig — copied separately as comfyui/ and unirig/
    "vendor",
    # web frontend build artefacts inside ComfyUI custom nodes — not needed at runtime
    # and can exceed Windows MAX_PATH (260 chars)
    "frontend", "demo", "__generated__", "third_party", ".storybook",
    # NOTE: "models" is intentionally NOT here — see _should_skip below.
    # ComfyUI has both a top-level models/ (weight files) and comfy/ldm/models/
    # (Python source). The global set would wrongly skip the source directory.
})
_SKIP_EXTS  = frozenset({".pyc", ".pyo", ".pyd"})
_SKIP_NAMES = frozenset({".DS_Store", "Thumbs.db"})
# Editor temp/undo files
_SKIP_SUFFIXES = frozenset({".un~", ".swp", ".swo", ".tmp", ".bak"})


# ── copy helpers ───────────────────────────────────────────────────────────────

def _should_skip(path: Path) -> bool:
    if path.is_dir() and path.name in _SKIP_DIRS:
        return True
    if path.is_dir() and path.name == "models":
        # Skip ComfyUI's top-level model weights directory (sibling of main.py),
        # but NOT nested source directories like comfy/ldm/models/.
        return (path.parent / "main.py").exists()
    if path.is_file():
        if path.suffix in _SKIP_EXTS or path.name in _SKIP_NAMES:
            return True
        # editor undo/swap files (e.g. ..env.un~, .file.swp)
        if any(path.name.endswith(s) for s in _SKIP_SUFFIXES):
            return True
    return False


def copy_tree(src: Path, dst: Path) -> None:
    if dst.is_symlink():   # remove stale junction left by a previous dev-mode run
        dst.unlink()
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if _should_skip(item):
            continue
        target = dst / item.name
        if item.is_dir():
            copy_tree(item, target)
        else:
            try:
                shutil.copy2(item, target)
            except (shutil.SameFileError, FileNotFoundError, OSError):
                pass


def make_junction(src: Path, dst: Path) -> None:
    if dst.exists() or dst.is_symlink():
        return
    if sys.platform == "win32":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(dst), str(src)],
            check=True, stdout=subprocess.DEVNULL,
        )
    else:
        dst.symlink_to(src)


# ── file generators ────────────────────────────────────────────────────────────

_LAUNCH_BAT = r"""@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

REM Strip trailing backslash so paths compose cleanly.
set "BUNDLE_ROOT=%~dp0"
if "!BUNDLE_ROOT:~-1!"=="\" set "BUNDLE_ROOT=!BUNDLE_ROOT:~0,-1!"

set COMFYUI_URL=http://localhost:8188
set UNIRIG_URL=http://localhost:8765

REM Prefer the bundled Python venv; fall back to system Python.
set "PYTHON=!BUNDLE_ROOT!\python\Scripts\python.exe"
if not exist "!PYTHON!" set "PYTHON=python"

cd /d "!BUNDLE_ROOT!\app"
"!PYTHON!" launcher.py
endlocal
"""

_LAUNCH_SH = """#!/usr/bin/env bash
set -e
BUNDLE_ROOT="$(cd "$(dirname "$0")" && pwd)"
export BUNDLE_ROOT
export COMFYUI_URL="http://localhost:8188"
export UNIRIG_URL="http://localhost:8765"

PYTHON="$BUNDLE_ROOT/python/bin/python"
[ -f "$PYTHON" ] || PYTHON=python3

cd "$BUNDLE_ROOT/app"
"$PYTHON" launcher.py
"""

_INSTALL_BAT = r"""@echo off
echo ============================================================
echo   AIGenesis - First-Time UniRig Setup
echo ============================================================
echo.
echo This creates a Python venv in unirig\venv\ and installs
echo UniRig's dependencies.
echo.
echo Requirements:
echo   - Python 3.11+ on PATH
echo   - NVIDIA GPU with CUDA drivers
echo.
pause

cd /d "%~dp0unirig"

if not exist venv (
    echo Creating virtual environment...
    python -m venv venv
)

call venv\Scripts\activate.bat

echo Installing FastAPI / uvicorn (UniRig server deps)...
pip install fastapi "uvicorn[standard]" python-multipart

echo Installing UniRig core dependencies...
pip install -r requirements.txt

echo.
echo ============================================================
echo   Done! Run launch.bat to start the application.
echo ============================================================
pause
"""


def step_bundle_python(output: Path, python_exe: str) -> Path:
    """Create a self-contained Python env in <output>/python/ from the given interpreter.

    Uses the calling Python (which already has all deps installed) as the base,
    then installs requirements.txt so nothing is missed.
    On Windows, venv copies python.exe + DLLs — no system Python needed at runtime.
    """
    py_dst = output / "python"
    pip_exe = py_dst / "Scripts" / "pip.exe"

    if (py_dst / "Scripts" / "python.exe").exists():
        print("  [skip]      bundled Python already present")
        return py_dst

    print(f"  [venv]      creating from {python_exe} …")
    subprocess.run([python_exe, "-m", "venv", str(py_dst)], check=True)

    req = HERE / "requirements.txt"
    if req.exists():
        print("  [pip]       installing requirements.txt …")
        subprocess.run(
            [str(pip_exe), "install", "-r", str(req),
             "--quiet", "--no-warn-script-location"],
            check=True)

    return py_dst


def step_download_cpu_wheels(comfyui_src: Path, output: Path) -> None:
    """Download CPU-only torch wheels into the bundle for offline first-run installs.

    Uses python_embeded's own Python so the downloaded wheels match the exact
    CPython version (e.g. cp311-win_amd64) that ComfyUI runs under.
    """
    comfy_py = comfyui_src / "python_embeded" / "python.exe"
    if not comfy_py.exists():
        print("  [skip]      python_embeded/python.exe not found — skipping wheel download")
        return

    wheels_dir = output / "comfyui" / "wheels" / "cpu"
    if wheels_dir.exists() and any(wheels_dir.glob("torch*.whl")):
        print(f"  [skip]      CPU torch wheels already present in {wheels_dir.name}/")
        return

    wheels_dir.mkdir(parents=True, exist_ok=True)
    print("  [download]  CPU torch wheels (torch torchvision torchaudio) …")
    subprocess.run(
        [
            str(comfy_py), "-m", "pip", "download",
            "torch", "torchvision", "torchaudio",
            "--index-url", "https://download.pytorch.org/whl/cpu",
            "-d", str(wheels_dir),
            "--quiet",
        ],
        check=True,
    )
    whl_count = sum(1 for _ in wheels_dir.glob("*.whl"))
    total_mb  = sum(f.stat().st_size for f in wheels_dir.glob("*.whl")) // (1024 * 1024)
    print(f"  [wheels]    {whl_count} files, ~{total_mb} MB → {wheels_dir}")


def step_build_exe(output: Path) -> None:
    """Build AIGenesis.exe via PyInstaller and place it in the bundle root."""
    try:
        import PyInstaller.__main__ as _pyi
    except ImportError:
        print("  [skip]      PyInstaller not installed — run: pip install pyinstaller")
        return

    build_dir = output / "_pybuild"
    _pyi.run([
        str(HERE / "stub.py"),
        "--onefile",
        "--windowed",
        "--name", APP_NAME,
        "--distpath", str(output),
        "--workpath", str(build_dir),
        "--specpath", str(build_dir),
        "--noconfirm",
        "--clean",
    ])

    shutil.rmtree(build_dir, ignore_errors=True)
    exe = output / f"{APP_NAME}.exe"
    if exe.exists():
        print(f"  [exe]       {exe}")
    else:
        print("  [warn]      exe not found after PyInstaller run")


def write_launchers(output: Path) -> None:
    (output / "launch.bat").write_text(_LAUNCH_BAT, encoding="utf-8")

    sh = output / "launch.sh"
    sh.write_text(_LAUNCH_SH, encoding="utf-8")
    try:
        sh.chmod(0o755)
    except Exception:
        pass

    (output / "install.bat").write_text(_INSTALL_BAT, encoding="utf-8")


# ── main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Build AIGenesis distribution bundle",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "By default ComfyUI is NOT bundled — the app downloads the official\n"
            "portable on first run (~2 GB, one-time).  Pass --comfyui-src only\n"
            "for offline / version-pinned deployments."
        ),
    )
    ap.add_argument(
        "--output", default=str(HERE.parent / "asset-3d-bundle"),
        help="Destination directory (default: ../asset-3d-bundle)",
    )
    ap.add_argument(
        "--comfyui-src", default="",
        help=(
            "Optional: path to a local ComfyUI-Easy-Install to bundle offline. "
            "Omit to let the app download it on first run."
        ),
    )
    ap.add_argument(
        "--mode", choices=["dev", "dist"], default="dev",
        help=(
            "dev  = directory junctions/symlinks (fast, no disk duplication); "
            "dist = full file copy (self-contained, suitable for distribution)"
        ),
    )
    args = ap.parse_args()

    output     = Path(args.output).resolve()
    comfyui_src = Path(args.comfyui_src).resolve() if args.comfyui_src else None

    if comfyui_src and not comfyui_src.is_dir():
        sys.exit(f"ERROR: --comfyui-src not found: {comfyui_src}")

    print(f"Mode   : {args.mode}")
    print(f"Output : {output}")
    if comfyui_src:
        print(f"ComfyUI: {comfyui_src}  (bundled)")
    else:
        print(f"ComfyUI: downloaded on first run")
    print()

    output.mkdir(parents=True, exist_ok=True)

    # app/ ─────────────────────────────────────────────────────────────────────
    app_dst = output / "app"
    if args.mode == "dev":
        make_junction(HERE, app_dst)
        print(f"  [junction]  app/ -> {HERE}")
    else:
        print("  [copy]      app/ ...")
        copy_tree(HERE, app_dst)

    # comfyui/ — only when --comfyui-src is given ──────────────────────────────
    if comfyui_src:
        comfyui_dst = output / "comfyui"
        if args.mode == "dev":
            make_junction(comfyui_src, comfyui_dst)
            print(f"  [junction]  comfyui/ -> {comfyui_src}")
        else:
            print("  [copy]      comfyui/ ... (this may take a while)")
            copy_tree(comfyui_src, comfyui_dst)

        # Pre-download CPU torch wheels for offline CPU-machine first runs
        if args.mode == "dist":
            print("[+] CPU torch wheels")
            step_download_cpu_wheels(comfyui_src, output)
            print()

    # Bundled Python venv ──────────────────────────────────────────────────────
    if args.mode == "dist":
        print("[+] Bundled Python")
        step_bundle_python(output, sys.executable)
        print()

    # Launchers ────────────────────────────────────────────────────────────────
    write_launchers(output)
    print("  [write]     launch.bat, launch.sh, install.bat")

    # Executable ───────────────────────────────────────────────────────────────
    if args.mode == "dist":
        print()
        print("[+] Executable")
        step_build_exe(output)

    print()
    print(f"Bundle ready: {output}")
    print()
    print("Next steps:")
    print("  Run launch.bat   (starts the app; ComfyUI downloads on first run if needed)")


if __name__ == "__main__":
    main()
