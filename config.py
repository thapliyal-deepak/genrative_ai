import os
import sys
from pathlib import Path

from services.user_paths import local_root

# ── configuration ─────────────────────────────────────────────────────────────
# Layered, most specific first, and *every* layer is read: setdefault means the
# first file to define a key wins, so a value this user set beats one the studio
# deployed, and both beat a default written below.
#
#   1. %LOCALAPPDATA%/AIGenesis/.env   what this user set — pickers, their fal key
#   2. <exe>/.env                      hand-placed beside the exe, or left by an
#                                      older build that wrote its config there
#   3. <exe>/.env.deploy               written by build.py, refreshed every install
#
# Reading only the first file that existed is what left an installed app with no
# HuggingFace token. The app writes LAST_OUT_DIR the first time someone picks an
# output folder, and that one-line file then shadowed the whole deployed config —
# so ComfyUI's setup got no token, skipped the gated model repos with a logged
# warning nobody reads, and Trellis failed an hour later with "Facebook Dinov3
# model not found". Layering costs nothing and cannot fail that way.
def _env_files() -> list[Path]:
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).parent
        return [local_root() / ".env", exe_dir / ".env", exe_dir / ".env.deploy"]
    here = Path(__file__).parent
    return [here / ".env", here / ".env.deploy"]


for _env in _env_files():
    if not _env.exists():
        continue
    for line in _env.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

# ── paths ──────────────────────────────────────────────────────────────────────
# Frozen (PyInstaller exe): everything lives next to the .exe
# Bundle  (launch.bat):     BUNDLE_ROOT env var points to the bundle folder
# Dev     (python main.py): vendor/ inside the project directory
if getattr(sys, "frozen", False):
    _root  = Path(sys.executable).parent
    APP_DIR = _root
elif os.environ.get("BUNDLE_ROOT"):
    _root   = Path(os.environ["BUNDLE_ROOT"])
    APP_DIR = _root / "app"
else:
    _root   = None
    APP_DIR = Path(__file__).parent

from services.user_paths import APP_NAME_DIR, comfyui_root  # noqa: E402

VENDOR_DIR      = APP_DIR / "vendor"
if getattr(sys, "frozen", False):
    # Per user — see services.user_paths.comfyui_root. An engine already beside
    # the exe, from a build before the move, is preferred by that function.
    COMFYUI_DIR = comfyui_root(beside_exe=_root)
elif _root:
    COMFYUI_DIR = _root / "comfyui"    # a portable bundle, unpacked somewhere writable
else:
    COMFYUI_DIR = VENDOR_DIR / "ComfyUI"
COMFYUI_APP_DIR = COMFYUI_DIR / "ComfyUI"
COMFYUI_PYTHON  = COMFYUI_DIR / "python_embeded" / "python.exe"
UNIRIG_DIR      = (_root / "unirig")           if _root else (VENDOR_DIR / "UniRig")
# COMFYUI_OUTPUT is deliberately not derived from COMFYUI_APP_DIR — it is set
# below, once, to the folder ComfyUI is actually launched with.

# APP_NAME_DIR is imported from services.user_paths with the paths above; it is
# re-exported here because this is where the rest of the app looks for it.


def default_output_dir() -> Path:
    """Where results go when nobody has said otherwise.

    The batch runner used to fall back to tempfile.mkdtemp() for any chain that
    named no folder of its own — the fal ones — which meant a finished batch sat
    in %TEMP%\\batch_xxxxxxxx under a random name that existed only in memory:
    Storage Sense is entitled to delete it, and closing the app lost the only
    record of where it was.

    The path itself lives in services.user_paths, because ComfyUI is told to
    write its output to the same folder and neither definition may drift from
    the other. See results_dir() there for why it is where it is.
    """
    from services.user_paths import results_dir
    return results_dir()


def is_network_path(p) -> bool:
    """True if p sits on a mapped network drive or a UNC share.

    A frozen build installs ComfyUI next to its own exe (COMFYUI_DIR above), so
    running the app from a share silently targets the share: ~15 GB of 7z
    extraction over SMB, measured at ~59 minutes against \\\\nas01\\devs. Callers
    use this to refuse with an explanation instead of starting that.
    """
    try:
        s = str(Path(p).resolve())
    except OSError:
        s = str(p)
    if s.startswith("\\\\") or s.startswith("//"):
        return True                      # UNC, regardless of platform
    if os.name != "nt":
        return False
    drive = os.path.splitdrive(s)[0]
    if not drive:
        return False
    try:
        import ctypes
        DRIVE_REMOTE = 4
        return ctypes.windll.kernel32.GetDriveTypeW(f"{drive}\\") == DRIVE_REMOTE
    except Exception:
        return False                     # never block an install over a probe bug


# ── External / custom ComfyUI path ────────────────────────────────────────────
# Set COMFYUI_CUSTOM_PATH in .env to point at any portable ComfyUI installation
# (the folder that contains both ComfyUI/ and python_embeded/).
# When set the launcher will NOT download, install, or modify that folder in any
# way — it will only start ComfyUI from it.
COMFYUI_CUSTOM_PATH: str = os.environ.get("COMFYUI_CUSTOM_PATH", "")
if COMFYUI_CUSTOM_PATH:
    COMFYUI_DIR     = Path(COMFYUI_CUSTOM_PATH)
    COMFYUI_APP_DIR = COMFYUI_DIR / "ComfyUI"
    COMFYUI_PYTHON  = COMFYUI_DIR / "python_embeded" / "python.exe"
    # Not COMFYUI_OUTPUT: an external ComfyUI is still launched by us, with the
    # same --output-directory as any other, so its renders land in the same
    # place. Pointing this at the external tree's own output/ would have the
    # node hunting for finished files in a folder nothing writes to.

# Computed after the override so they reflect the path actually used.
COMFYUI_ON_NETWORK = is_network_path(COMFYUI_DIR)

# Where ComfyUI keeps temp/output/input/user when its own folder is read-only —
# None when it is writable and nothing needs to move. The policy lives in
# services.comfy_server because that is what puts the paths on ComfyUI's command
# line, and all three callers that start a server go through it; importing it
# here keeps the folder the node reads results from in step with the folder
# ComfyUI was told to write them to. Safe to import: it is stdlib-only and does
# not import config back.
from services.comfy_server import state_dir as _comfyui_state_dir  # noqa: E402

COMFYUI_STATE = _comfyui_state_dir(COMFYUI_DIR)

# ComfyUI is launched with --output-directory pointing here whatever the state
# decision was, so the node looks for a finished file in the folder ComfyUI was
# actually told to write it to. Getting this wrong costs nothing visible — the
# node just falls back to fetching the file over HTTP — which is exactly why it
# is worth deriving rather than assuming.
COMFYUI_OUTPUT = default_output_dir()

# Bundled read-only data (workflows, styles) lives in sys._MEIPASS when frozen
_data_root    = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else APP_DIR
WORKFLOWS_DIR = _data_root / "workflows"

FAL_KEY:      str = os.environ.get("FAL_KEY", "")

# Mihira Asset Library. The default is the local docker stack, whose nginx
# proxies /api to the FastAPI backend; point it at the deployed host in prod.
ASSET_LIBRARY_URL: str = os.environ.get("ASSET_LIBRARY_URL", "http://localhost:8080/api")

# HuggingFace token — required to download the gated repos in
# models_manifest.json (facebook/dinov3-*, briaai/RMBG-2.0). The Trellis repos
# are not gated and need no token. Get one at
# https://huggingface.co/settings/tokens.
#
# A token is necessary but not always sufficient: a gated=auto repo needs its
# licence accepted once by this token's owner, and a gated=manual one (dinov3)
# needs the owner to approve the request by hand — until then every file is a
# 403 whatever token is sent. See .env.example.
HF_TOKEN:     str = os.environ.get("HF_TOKEN", "")

# huggingface_hub reads HF_TOKEN in current releases and HUGGING_FACE_HUB_TOKEN
# in older ones. ComfyUI's embedded Python has its own pinned version, and its
# custom nodes download models at runtime, so export both rather than depend on
# which one that interpreter happens to honour — the child inherits this env.
if HF_TOKEN:
    os.environ.setdefault("HUGGING_FACE_HUB_TOKEN", HF_TOKEN)

# ── writable .env path ─────────────────────────────────────────────────────────
# Per user when frozen, not beside the exe: an installed app runs unelevated
# against its own program directory, so that write raised OSError and
# save_env_key swallowed it — every picker the user set, and any fal key they
# pasted, was forgotten on restart with nothing said. Layer 1 of _env_files(),
# so what is written here outranks both shipped files when it is read back.
_writable_env: Path = (
    local_root() / ".env"
    if getattr(sys, "frozen", False)
    else Path(__file__).parent / ".env"
)


def save_env_key(key_name: str, value: str) -> None:
    """Persist key_name=value to the .env file and update os.environ immediately.

    Safe to call at any time — creates the file if it doesn't exist, updates the
    line in-place if the key already exists, appends otherwise.
    """
    lines: list[str] = []
    updated = False
    if _writable_env.exists():
        for line in _writable_env.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith(f"{key_name}=") or line.strip().startswith(f"{key_name} ="):
                lines.append(f"{key_name}={value}")
                updated = True
            else:
                lines.append(line)
    if not updated:
        lines.append(f"{key_name}={value}")
    try:
        _writable_env.parent.mkdir(parents=True, exist_ok=True)
        _writable_env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError as exc:
        # Still swallowed — a settings write must not take the app down — but no
        # longer silent: this is the difference between "my picker did not stick"
        # and an afternoon of guessing.
        print(f"WARNING: could not save {key_name} to {_writable_env}: {exc}",
              file=sys.stderr)
    os.environ[key_name] = value

# AWS API Gateway
AWS_API_URL: str = os.environ.get("AWS_API_URL", "https://qnumxqnkhe.execute-api.us-east-1.amazonaws.com/beta")

# Cognito
COGNITO_REGION:       str = os.environ.get("COGNITO_REGION",       "ap-south-2")
COGNITO_USER_POOL_ID: str = os.environ.get("COGNITO_USER_POOL_ID", "ap-south-2_VjrtysHOV")
COGNITO_CLIENT_ID:    str = os.environ.get("COGNITO_CLIENT_ID",    "5fdb1egc61fc3c2867ah4mmkm7")


# AWS RDS direct connection
AWS_DB_HOST:     str = os.environ.get("AWS_DB_HOST", "")
AWS_DB_PORT:     int = int(os.environ.get("AWS_DB_PORT", "5432"))
AWS_DB_NAME:     str = os.environ.get("AWS_DB_NAME", "")
AWS_DB_USER:     str = os.environ.get("AWS_DB_USER", "")
AWS_DB_PASSWORD: str = os.environ.get("AWS_DB_PASSWORD", "")
AWS_DB_SCHEMA:   str = os.environ.get("AWS_DB_SCHEMA", "public")
