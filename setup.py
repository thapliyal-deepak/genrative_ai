#!/usr/bin/env python3
"""First-time installer for AIGenesis.

Downloads ComfyUI-Easy-Install and UniRig, creates the bundle structure,
sets up UniRig's Python venv, and produces a ready-to-run launch.bat.

Usage (Windows):
    python setup.py

Override defaults via environment variables or a setup_config.json:
    COMFYUI_ZIP_URL   — URL to a ComfyUI-Easy-Install zip archive
    UNIRIG_GIT_URL    — Git repo URL for UniRig
    INSTALL_DIR       — Where to create the bundle (default: ../asset-3d-bundle)
"""
from __future__ import annotations
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from app_version import APP_NAME, VERSION_LABEL

HERE = Path(__file__).parent.resolve()

# ── defaults (override via setup_config.json or env vars) ─────────────────────

DEFAULTS = {
    # Zip of ComfyUI-Easy-Install.  Replace with your internal S3/file-server URL
    # if you maintain a customised fork.
    "COMFYUI_ZIP_URL": (
        "https://github.com/comfyanonymous/ComfyUI/releases/latest/download/"
        "ComfyUI_windows_portable_nvidia.7z"
    ),
    # UniRig git repo — swap for a private mirror if needed.
    "UNIRIG_GIT_URL": "https://github.com/VAST-AI-Research/UniRig.git",
    # Default install location (sibling of this repo).
    "INSTALL_DIR": str(HERE.parent / "asset-3d-bundle"),
    # macOS only (see step_comfyui_mac): there is no portable Mac build of
    # ComfyUI, so this is a source checkout instead of a zip/7z archive.
    "COMFYUI_GIT_URL": "https://github.com/Comfy-Org/ComfyUI",
    # macOS only (see step_trellis_mac): Metal/MPS port of TRELLIS.2, run as a
    # sidecar process since it has no ComfyUI node of its own and no
    # CUDA-compatible way to run inside ComfyUI-Trellis2's node code.
    "TRELLIS_MAC_GIT_URL": "https://github.com/shivampkumar/trellis-mac.git",
}

# ComfyUI-Trellis2 and its GGUF variant are CUDA-only (flash_attn, nvdiffrast,
# custom sparse-conv kernels) — actively wrong to install on Darwin, not just
# unsupported, since trellis-mac's sidecar (step_trellis_mac) replaces them.
DARWIN_SKIP_CUSTOM_NODES = {"ComfyUI-Trellis2", "ComfyUI-Trellis2-GGUF"}

# models_manifest.json rows that only exist to feed Trellis2LoadModel —
# unused on Darwin, where trellis-mac fetches its own weights via `hf`.
DARWIN_SKIP_MODEL_PREFIXES = ("models/microsoft/TRELLIS.2-4B", "models/Trellis2/")


def _cfg() -> dict[str, str]:
    cfg = dict(DEFAULTS)
    cfg_file = HERE / "setup_config.json"
    if cfg_file.exists():
        cfg.update(json.loads(cfg_file.read_text()))
    for key in DEFAULTS:
        if key in os.environ:
            cfg[key] = os.environ[key]
    return cfg


# ── helpers ────────────────────────────────────────────────────────────────────

def _check_python() -> None:
    if sys.version_info < (3, 11):
        sys.exit(
            f"Python 3.11+ required (you have {sys.version}).  "
            "Download from https://python.org"
        )


def _run(*args: str, cwd: str | None = None) -> None:
    print(f"  $ {' '.join(args)}")
    result = subprocess.run(args, cwd=cwd)
    if result.returncode != 0:
        sys.exit(f"Command failed (exit {result.returncode}): {' '.join(args)}")


def _download(url: str, dest: Path, label: str, headers: dict[str, str] | None = None) -> None:
    print(f"  Downloading {label}…")
    print(f"  URL: {url}")

    if not headers:
        def _progress(block_num: int, block_size: int, total: int) -> None:
            if total > 0:
                pct = min(100, int(block_num * block_size * 100 / total))
                mb  = block_num * block_size / 1_048_576
                print(f"\r    {pct}%  {mb:.1f} MB", end="", flush=True)

        urllib.request.urlretrieve(url, dest, reporthook=_progress)
        print()
        return

    # urlretrieve has no way to attach headers, so a gated HF download (needs
    # an Authorization: Bearer <token>) streams manually instead.
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req) as resp, open(dest, "wb") as f:
        total = int(resp.headers.get("Content-Length", 0))
        downloaded = 0
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            downloaded += len(chunk)
            if total:
                pct = min(100, int(downloaded * 100 / total))
                mb = downloaded / 1_048_576
                print(f"\r    {pct}%  {mb:.1f} MB", end="", flush=True)
    print()


def _extract_zip(src: Path, dst: Path) -> None:
    print(f"  Extracting to {dst} …")
    dst.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(src) as zf:
        zf.extractall(dst)


def _has_git() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True)
        return True
    except Exception:
        return False


def _git_clone(url: str, dest: Path) -> None:
    if not _has_git():
        sys.exit(
            "git is not on PATH.  Install Git from https://git-scm.com/download/win "
            "or set UNIRIG_GIT_URL to a zip download URL."
        )
    _run("git", "clone", "--depth", "1", url, str(dest))


# ── steps ──────────────────────────────────────────────────────────────────────

def step_comfyui(cfg: dict, install_dir: Path) -> Path:
    comfyui_dst = install_dir / "comfyui"
    if (comfyui_dst / "ComfyUI" / "main.py").exists():
        print("  ComfyUI already installed — skipping.")
        return comfyui_dst

    url = cfg["COMFYUI_ZIP_URL"]
    ext = Path(url).suffix.lower()

    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        _download(url, tmp_path, "ComfyUI-Easy-Install")

        if ext == ".zip":
            _extract_zip(tmp_path, comfyui_dst)
        elif ext in (".7z", ".gz", ".bz2", ".xz"):
            # Requires 7-Zip or tar on PATH.
            comfyui_dst.mkdir(parents=True, exist_ok=True)
            sevenzip = shutil.which("7z") or shutil.which("7za")
            if sevenzip:
                _run(sevenzip, "x", str(tmp_path), f"-o{comfyui_dst}", "-y")
            else:
                sys.exit(
                    "7-Zip not found (needed to extract .7z).  "
                    "Install from https://7-zip.org or provide a .zip URL via COMFYUI_ZIP_URL."
                )
        else:
            sys.exit(f"Unsupported archive format: {ext}")

        # If extracted into a single sub-folder, flatten it.
        children = [c for c in comfyui_dst.iterdir() if c.is_dir()]
        if len(children) == 1 and not (comfyui_dst / "ComfyUI").exists():
            for item in children[0].iterdir():
                shutil.move(str(item), str(comfyui_dst / item.name))
            children[0].rmdir()
    finally:
        tmp_path.unlink(missing_ok=True)

    return comfyui_dst


def step_comfyui_mac(cfg: dict, install_dir: Path) -> Path:
    """git-clone + venv ComfyUI on macOS.

    There is no portable Mac build the way ComfyUI ships one for Windows
    (COMFYUI_ZIP_URL), so this clones the source directly and builds a plain
    venv instead of the python_embeded/ layout step_comfyui extracts.
    services.comfy_server._python_in() recognizes both layouts.
    """
    comfyui_dst = install_dir / "comfyui"
    comfyui_app = comfyui_dst / "ComfyUI"
    if (comfyui_app / "main.py").exists():
        print("  ComfyUI already installed — skipping.")
        return comfyui_dst

    _git_clone(cfg["COMFYUI_GIT_URL"], comfyui_app)

    venv = comfyui_dst / "venv"
    if not (venv / "bin" / "python").exists():
        print("  Creating ComfyUI venv…")
        _run(sys.executable, "-m", "venv", str(venv))

    pip = str(venv / "bin" / "pip")
    print("  Installing torch (macOS ARM64 wheels include MPS support)…")
    _run(pip, "install", "torch", "torchvision", "torchaudio")

    req = comfyui_app / "requirements.txt"
    if req.exists():
        print("  Installing ComfyUI requirements.txt…")
        _run(pip, "install", "-r", str(req))

    return comfyui_dst


def step_unirig(cfg: dict, install_dir: Path) -> Path:
    unirig_dst = install_dir / "unirig"
    if (unirig_dst / "run.py").exists():
        print("  UniRig already installed — skipping.")
        return unirig_dst

    url = cfg["UNIRIG_GIT_URL"]
    if url.endswith(".zip"):
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            _download(url, tmp_path, "UniRig")
            _extract_zip(tmp_path, unirig_dst)
            children = [c for c in unirig_dst.iterdir() if c.is_dir()]
            if len(children) == 1 and not (unirig_dst / "run.py").exists():
                for item in children[0].iterdir():
                    shutil.move(str(item), str(unirig_dst / item.name))
                children[0].rmdir()
        finally:
            tmp_path.unlink(missing_ok=True)
    else:
        _git_clone(url, unirig_dst)

    return unirig_dst


def step_unirig_server(unirig_dst: Path) -> None:
    src = HERE / "unirig_server.py"
    dst = unirig_dst / "unirig_server.py"
    if src.exists() and not dst.exists():
        shutil.copy2(src, dst)
        print("  unirig_server.py copied into unirig/")


def step_unirig_venv(unirig_dst: Path) -> None:
    venv = unirig_dst / "venv"
    if (venv / "Scripts" / "python.exe").exists() or (venv / "bin" / "python").exists():
        print("  UniRig venv already exists — skipping.")
        return

    print("  Creating UniRig venv…")
    _run(sys.executable, "-m", "venv", str(venv))

    pip = (
        str(venv / "Scripts" / "pip.exe")
        if sys.platform == "win32"
        else str(venv / "bin" / "pip")
    )
    print("  Installing server deps (fastapi, uvicorn)…")
    _run(pip, "install", "fastapi", "uvicorn[standard]", "python-multipart")

    req = unirig_dst / "requirements.txt"
    if req.exists():
        print("  Installing UniRig requirements.txt…")
        _run(pip, "install", "-r", str(req), cwd=str(unirig_dst))


def step_headscale_node(comfyui_app_dir: Path) -> None:
    """Copy the HeadScaleNormalize node into ComfyUI's custom_nodes/, and
    install its one real dependency (opencv-python-headless) into whichever
    Python this ComfyUI install actually runs on.

    Not Darwin-only — normalizing head size/position ahead of Trellis is
    useful on the Windows/Trellis2 path too, so this runs on both platforms.
    """
    src = HERE / "vendor" / "ComfyUI-HeadScale"
    dst = comfyui_app_dir / "custom_nodes" / "ComfyUI-HeadScale"
    if not dst.exists():
        shutil.copytree(src, dst)
        print("  ComfyUI-HeadScale node copied into custom_nodes/")
    else:
        print("  ComfyUI-HeadScale node already present — skipping.")

    from services.comfy_server import install_at
    install = install_at(comfyui_app_dir.parent)
    if install is None:
        print("  WARN: could not locate this ComfyUI's python — "
              "install opencv-python-headless into it manually.")
        return
    print("  Installing opencv-python-headless for HeadScaleNormalize…")
    _run(str(install.python), "-m", "pip", "install", "opencv-python-headless")


def step_trellis_mac_node(comfyui_app_dir: Path) -> None:
    """Copy this repo's TrellisMac bridge node into ComfyUI's custom_nodes/.

    Copied, not git-cloned from custom_nodes.json, because it lives in this
    repo (vendor/ComfyUI-TrellisMac/) — it is the bridge to trellis_server.py,
    not a third-party package.
    """
    src = HERE / "vendor" / "ComfyUI-TrellisMac"
    dst = comfyui_app_dir / "custom_nodes" / "ComfyUI-TrellisMac"
    if dst.exists():
        print("  ComfyUI-TrellisMac node already present — skipping.")
        return
    shutil.copytree(src, dst)
    print("  ComfyUI-TrellisMac node copied into custom_nodes/")


def step_trellis_mac(cfg: dict, install_dir: Path) -> Path:
    """Clone + build shivampkumar/trellis-mac (macOS only).

    A standalone Metal/MPS port of TRELLIS.2 — not a ComfyUI node — run as a
    sidecar process the same way UniRig is (step_unirig_server /
    services/service_manager.py). Two steps here are things only the user can
    do: logging into HuggingFace and accepting two gated models' licenses.
    setup.sh itself then clones+patches upstream TRELLIS.2 and builds the
    Metal backends, which is why this step can take a long time even before
    any model weights are downloaded (those come on first real /generate call).
    """
    trellis_dst = install_dir / "trellis-mac"
    if (trellis_dst / "generate.py").exists():
        print("  trellis-mac already installed — skipping.")
        return trellis_dst

    _git_clone(cfg["TRELLIS_MAC_GIT_URL"], trellis_dst)

    print()
    print("  trellis-mac needs HuggingFace access before it can build:")
    print("    1. Run `hf auth login` in another terminal (needs your own HF token).")
    print("    2. Request/accept the gated licenses for:")
    print("         https://huggingface.co/facebook/dinov3-vitl16-pretrain-lvd1689m")
    print("         https://huggingface.co/briaai/RMBG-2.0")
    input("  Press Enter once both are done to continue... ")
    print()

    if shutil.which("xcodebuild"):
        print("  Downloading Metal toolchain component (best-effort)…")
        subprocess.run(["xcodebuild", "-downloadComponent", "MetalToolchain"])

    print("  Running trellis-mac's setup.sh (clones + patches upstream TRELLIS.2,"
          " builds Metal backends)…")
    _run("bash", "setup.sh", cwd=str(trellis_dst))

    src_server = HERE / "trellis_server.py"
    dst_server = trellis_dst / "trellis_server.py"
    if src_server.exists() and not dst_server.exists():
        shutil.copy2(src_server, dst_server)
        print("  trellis_server.py copied into trellis-mac/")

    venv_pip = trellis_dst / ".venv" / "bin" / "pip"
    if venv_pip.exists():
        print("  Installing server deps (fastapi, uvicorn) into trellis-mac's venv…")
        _run(str(venv_pip), "install", "fastapi", "uvicorn[standard]", "python-multipart")

    return trellis_dst


def step_app_deps() -> None:
    req = HERE / "requirements.txt"
    if not req.exists():
        return
    print("  Installing Qt app requirements.txt…")
    _run(sys.executable, "-m", "pip", "install", "-r", str(req))


def step_custom_nodes(comfyui_app_dir: Path) -> None:
    """Clone any custom nodes listed in custom_nodes.json that aren't already present."""
    manifest_path = HERE / "custom_nodes.json"
    if not manifest_path.exists():
        return
    if not _has_git():
        print("  WARNING: git not found — skipping custom node install.")
        return

    nodes = json.loads(manifest_path.read_text())
    if sys.platform == "darwin":
        skipped = [n for n in nodes if n["name"] in DARWIN_SKIP_CUSTOM_NODES]
        if skipped:
            print(f"  Skipping {len(skipped)} CUDA-only node(s) on macOS: "
                  f"{', '.join(n['name'] for n in skipped)}")
        nodes = [n for n in nodes if n["name"] not in DARWIN_SKIP_CUSTOM_NODES]

    custom_nodes_dir = comfyui_app_dir / "custom_nodes"
    custom_nodes_dir.mkdir(parents=True, exist_ok=True)

    missing = [n for n in nodes if not (custom_nodes_dir / n["name"]).exists()]
    if not missing:
        print(f"  All {len(nodes)} custom nodes already present.")
        return

    print(f"  Cloning {len(missing)} custom node(s)…")
    for node in missing:
        dest = custom_nodes_dir / node["name"]
        print(f"    • {node['name']}")
        _run("git", "clone", "--depth", "1", node["url"], str(dest))
        if node.get("commit"):
            subprocess.run(
                ["git", "-C", str(dest), "fetch", "--depth=1", "origin", node["commit"]],
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(dest), "checkout", node["commit"]],
                capture_output=True,
            )


def step_models(comfyui_app_dir: Path) -> None:
    """Download any models listed in models_manifest.json that are missing."""
    manifest_path = HERE / "models_manifest.json"
    if not manifest_path.exists():
        return

    manifest = json.loads(manifest_path.read_text())
    models = manifest.get("models", [])
    if sys.platform == "darwin":
        # Unused on Darwin — these only feed Trellis2LoadModel, and
        # DARWIN_SKIP_CUSTOM_NODES already keeps that node off this platform.
        # trellis-mac fetches its own weights (step_trellis_mac / `hf`).
        before = len(models)
        models = [m for m in models
                  if not m["path"].startswith(DARWIN_SKIP_MODEL_PREFIXES)]
        if len(models) != before:
            print(f"  Skipping {before - len(models)} Trellis2-only model(s) on "
                  f"macOS (trellis-mac fetches its own weights).")
    missing = [m for m in models if not (comfyui_app_dir / m["path"]).exists()]

    if not missing:
        print("  All models already present.")
        return

    total_mb = sum(m.get("size_mb", 0) for m in missing)
    print(f"  {len(missing)} model(s) to download (~{total_mb/1024:.1f} GB):")
    for m in missing:
        print(f"    • {Path(m['path']).name}  ({m.get('size_mb',0)} MB)")
    print()

    hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    hf_headers = {"Authorization": f"Bearer {hf_token}"} if hf_token else None

    for m in missing:
        dest = comfyui_app_dir / m["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)

        try:
            if "url" in m:
                _download(m["url"], dest, Path(m["path"]).name)
            elif "hf_repo" in m:
                hf_url = (
                    f"https://huggingface.co/{m['hf_repo']}/resolve/main/{m['hf_file']}"
                )
                _download(hf_url, dest, Path(m["path"]).name, headers=hf_headers)
            else:
                print(f"  SKIP {m['path']} — no download source in manifest")
        except Exception as exc:
            # A gated repo 401s without a HF_TOKEN (or one lacking access —
            # accepting a license on huggingface.co doesn't retroactively
            # authorize a token minted before that). Only "optional" entries
            # get to swallow that: RMBG-2.0 (marked optional in the manifest
            # precisely for this reason) shouldn't take the whole install
            # down over a node pack nothing bundled references.
            if m.get("optional"):
                print(f"  SKIP {m['path']} — download failed ({exc}); "
                      f"optional, continuing.")
                dest.unlink(missing_ok=True)
            else:
                raise


def step_bundle(install_dir: Path, comfyui_src: Path, unirig_src: Path) -> None:
    _run(
        sys.executable, str(HERE / "bundle.py"),
        "--mode", "dist",
        "--output", str(install_dir),
        "--comfyui-src", str(comfyui_src),
        "--unirig-src", str(unirig_src),
    )


def step_shortcut(install_dir: Path) -> None:
    if sys.platform != "win32":
        return
    try:
        import winreg  # noqa: F401 (just testing availability)
    except ImportError:
        return

    launch_bat = install_dir / "launch.bat"
    if not launch_bat.exists():
        return

    desktop = Path(os.environ.get("USERPROFILE", Path.home())) / "Desktop"
    lnk = desktop / f"{APP_NAME}.lnk"

    # Use PowerShell to create the shortcut (no external deps).
    ps = (
        f'$ws = New-Object -ComObject WScript.Shell; '
        f'$s = $ws.CreateShortcut("{lnk}"); '
        f'$s.TargetPath = "{launch_bat}"; '
        f'$s.WorkingDirectory = "{install_dir}"; '
        f'$s.Description = "{APP_NAME}"; '
        f'$s.Save()'
    )
    try:
        subprocess.run(["powershell", "-Command", ps], check=True, capture_output=True)
        print(f"  Desktop shortcut created: {lnk.name}")
    except Exception as exc:
        print(f"  (shortcut skipped: {exc})")


# ── main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    print("=" * 60)
    print(f"  {APP_NAME} {VERSION_LABEL} — Setup")
    print("=" * 60)
    print()

    _check_python()
    cfg = _cfg()

    install_dir = Path(
        os.environ.get("INSTALL_DIR") or cfg.get("INSTALL_DIR") or DEFAULTS["INSTALL_DIR"]
    ).resolve()

    is_mac = sys.platform == "darwin"
    total = 8 if is_mac else 7

    print(f"Install directory : {install_dir}")
    if is_mac:
        print(f"ComfyUI source    : {cfg['COMFYUI_GIT_URL']} (source checkout — no portable Mac build)")
        print(f"Trellis source    : {cfg['TRELLIS_MAC_GIT_URL']} (Metal/MPS sidecar, replaces ComfyUI-Trellis2)")
    else:
        print(f"ComfyUI source    : {cfg['COMFYUI_ZIP_URL'][:60]}...")
    print(f"UniRig source     : {cfg['UNIRIG_GIT_URL']}")
    print()
    confirm = input("Continue? [Y/n] ").strip().lower()
    if confirm not in ("", "y", "yes"):
        sys.exit("Cancelled.")
    print()

    install_dir.mkdir(parents=True, exist_ok=True)

    # 1. ComfyUI -----------------------------------------------------------------
    print(f"[1/{total}] ComfyUI" + (" (macOS source build)" if is_mac else "-Easy-Install"))
    comfyui_dst = step_comfyui_mac(cfg, install_dir) if is_mac else step_comfyui(cfg, install_dir)
    print()

    # 2. Custom nodes ------------------------------------------------------------
    print(f"[2/{total}] ComfyUI custom nodes")
    comfyui_app = comfyui_dst / "ComfyUI"
    if not comfyui_app.exists():
        comfyui_app = HERE / "vendor" / "ComfyUI" / "ComfyUI"
    step_custom_nodes(comfyui_app)
    step_headscale_node(comfyui_app)
    if is_mac:
        step_trellis_mac_node(comfyui_app)
    print()

    # 3. UniRig ------------------------------------------------------------------
    print(f"[3/{total}] UniRig")
    unirig_dst = step_unirig(cfg, install_dir)
    step_unirig_server(unirig_dst)
    print()

    # 4. Models ------------------------------------------------------------------
    print(f"[4/{total}] Models")
    comfyui_app_dir = install_dir / "comfyui" / "ComfyUI"
    if not comfyui_app_dir.exists():
        comfyui_app_dir = HERE / "vendor" / "ComfyUI" / "ComfyUI"
    step_models(comfyui_app_dir)
    print()

    # 5. UniRig venv -------------------------------------------------------------
    print(f"[5/{total}] UniRig Python environment")
    step_unirig_venv(unirig_dst)
    print()

    step_num = 6
    if is_mac:
        # 6. trellis-mac (macOS only) ---------------------------------------------
        print(f"[{step_num}/{total}] trellis-mac (Metal/MPS)")
        step_trellis_mac(cfg, install_dir)
        print()
        step_num += 1

    # Qt app deps ------------------------------------------------------------
    print(f"[{step_num}/{total}] Qt app dependencies")
    step_app_deps()
    print()
    step_num += 1

    # Bundle + launchers -------------------------------------------------------
    print(f"[{step_num}/{total}] Bundle & launchers")
    # app/ is always copied (dist mode); comfyui/ and unirig/ are already in install_dir
    app_dst = install_dir / "app"
    if not app_dst.exists():
        print("  Copying Qt app…")
        import bundle as _bundle
        _bundle.copy_tree(HERE, app_dst)

    from bundle import write_launchers
    write_launchers(install_dir)
    print("  launch.bat / launch.sh written.")

    step_shortcut(install_dir)
    print()

    print("=" * 60)
    print("  Setup complete!")
    print(f"  Bundle : {install_dir}")
    print(f"  Launch : {install_dir / 'launch.bat'}")
    print("=" * 60)


if __name__ == "__main__":
    main()
