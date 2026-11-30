"""Locating and launching the bundled ComfyUI server, without Qt.

Three callers start the same server: the launcher's service manager when the app
comes up, the app's ComfyUI node when you press Start, and the CLI's
`comfyui-serve` — which exists because the Blender addon can only submit to a
URL, so on a machine where the app was never launched every ComfyUI run from
Blender failed with nothing listening on 8188.

The two copies that already existed had drifted. The node's command was missing
`--disable-metadata` and `--preview-method none`, so a server it started read
metadata off every model file and built a preview renderer the app never uses,
and it never applied ComfyUI-Manager's network mode — which is worth ~2 minutes
of registry fetches at every startup that a launcher-started server skips. A
third hand-written copy for the CLI would have been the fal model list all over
again, so the command lives here once.

What is deliberately *not* shared is how output is captured and how the server's
lifetime is tied to its parent, because those genuinely differ: the service
manager tees to a log file and reaps the server with the app, the node keeps a
pipe to stream into its own log panel, and the CLI must leave a server running
*after it exits*. launch() takes no view on any of that — it returns a command,
a working directory and an environment, and the caller spawns it.

Nothing here imports config. services/ resolves its own paths, as
service_manager already did, and a caller that has config passes its root in.
"""
from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .user_paths import comfyui_root, results_dir, state_root

DEFAULT_PORT = 8188
# 127.0.0.1, not "localhost" — ComfyUI binds IPv4, and "localhost" can resolve to
# IPv6 ::1 first, which stalls a readiness probe until it times out.
DEFAULT_URL = f"http://127.0.0.1:{DEFAULT_PORT}"

_CREATE_NO_WIN = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


@dataclass(frozen=True)
class Install:
    """A portable ComfyUI: the folder holding ComfyUI/ and python_embeded/."""
    root: Path
    python: Path
    main_py: Path

    @property
    def log_path(self) -> Path:
        """Where this install's server log goes.

        Beside the install while that is writable, and in the per-user state
        directory when it is not. Under Program Files this file could not be
        opened at all, which cost the CLI its server outright — start_detached
        opens the log *before* spawning — and cost the app its ComfyUI log
        silently, because service_manager falls back to DEVNULL on OSError. The
        log of a server that will not start is the one worth keeping.
        """
        return (state_dir(self.root) or self.root) / "comfyui.log"


def _python_in(root: Path) -> Path | None:
    for name in ("python.exe", "python"):
        got = root / "python_embeded" / name
        if got.exists():
            return got
    # A Mac (or any non-portable) dev install: setup.py's Darwin branch
    # creates a plain venv beside ComfyUI/ instead of shipping python_embeded.
    got = root / "venv" / "bin" / "python"
    if got.exists():
        return got
    return None


def install_at(root) -> Install | None:
    """The install rooted at `root`, or None if it is not one."""
    if not root:
        return None
    root = Path(root)
    python = _python_in(root)
    main_py = root / "ComfyUI" / "main.py"
    if python and main_py.exists():
        return Install(root=root, python=python, main_py=main_py)
    return None


def find_install(root=None) -> Install | None:
    """The ComfyUI install to use, or None.

    `root` short-circuits everything — that is how the app passes
    config.COMFYUI_DIR, which already accounts for COMFYUI_CUSTOM_PATH and for
    being frozen. The search below is for callers that have no config: the CLI,
    and so the Blender addon behind it.
    """
    if root:
        return install_at(root)

    candidates = [os.environ.get("COMFYUI_CUSTOM_PATH", "")]
    if getattr(sys, "frozen", False):
        # Per user, with an engine beside the exe — where builds before the move
        # put it — preferred when one is actually there. Both are listed because
        # this runs in the CLI, which a machine mid-upgrade may reach first.
        exe_dir = Path(sys.executable).parent
        candidates.append(comfyui_root(beside_exe=exe_dir))
        candidates.append(exe_dir / "comfyui")
    if os.environ.get("BUNDLE_ROOT"):
        candidates.append(Path(os.environ["BUNDLE_ROOT"]) / "comfyui")
    # A source checkout: services/comfy_server.py -> <repo>/vendor/ComfyUI.
    candidates.append(Path(__file__).parent.parent / "vendor" / "ComfyUI")

    for got in candidates:
        found = install_at(got)
        if found:
            return found
    return None


def device_kind(install: Install) -> str:
    """"cuda", "mps" or "cpu" — which device this install should start on.

    Reads the marker the first-run launcher writes, and otherwise probes: MPS
    on Darwin (Apple Silicon's Metal backend — auto-detected by ComfyUI itself
    at runtime with no CLI flag, so this only decides whether `--cpu` is
    needed), nvidia-smi everywhere else.
    """
    marker = install.root / ".torch_mode"
    if marker.exists():
        try:
            mode = marker.read_text().strip()
            if mode in ("cuda", "mps", "cpu"):
                return mode
        except OSError:
            pass

    if sys.platform == "darwin":
        try:
            done = subprocess.run(
                [str(install.python), "-c",
                 "import torch,sys;sys.exit(0 if torch.backends.mps.is_available() else 1)"],
                capture_output=True, timeout=15)
            return "mps" if done.returncode == 0 else "cpu"
        except (FileNotFoundError, OSError, subprocess.SubprocessError):
            return "cpu"

    try:
        done = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True, timeout=5, creationflags=_CREATE_NO_WIN)
        return "cuda" if done.returncode == 0 and bool(done.stdout.strip()) else "cpu"
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return "cpu"


def has_cuda(install: Install) -> bool:
    """Whether this install should start with GPU flags. Kept for callers
    that only care about the cuda/non-cuda distinction; see device_kind()."""
    return device_kind(install) == "cuda"


def apply_manager_network_mode(install: Install, mode: str, say=None) -> None:
    """Set ComfyUI-Manager's network_mode in its config.ini before ComfyUI starts.

    Manager reads network_mode ONLY from config.ini — no CLI flag, no env
    override — so controlling it at launch means patching the file. 'offline'
    skips Manager's registry fetches and GitHub cache updates at every startup;
    on a locked release (pinned nodes, pre-downloaded models) that removes ~2 min
    of startup network chatter with no downside.
    """
    if mode not in ("public", "private", "offline"):
        return
    # Under ComfyUI's *user* directory, which is not always the one inside the
    # install: launch() moves it when the install is read-only, and Manager
    # reads its config from wherever ComfyUI's user directory ends up. Writing
    # the copy in the install would be doubly wrong there — unwritable, and
    # ignored if it somehow succeeded.
    base = state_dir(install.root) or (install.root / "ComfyUI")
    cfg = base / "user" / "__manager" / "config.ini"
    try:
        import configparser
        cp = configparser.ConfigParser()
        cp.optionxform = str          # preserve key case
        if cfg.exists():
            cp.read(cfg, encoding="utf-8")
        if not cp.has_section("default"):
            cp.add_section("default")
        if cp["default"].get("network_mode") == mode:
            return                    # already set — avoid needless rewrite
        cp["default"]["network_mode"] = mode
        cfg.parent.mkdir(parents=True, exist_ok=True)
        with cfg.open("w", encoding="utf-8") as f:
            cp.write(f)
        if say:
            say(f"ComfyUI-Manager network_mode = {mode}")
    except Exception as exc:
        if say:
            say(f"WARN: could not set Manager network_mode: {exc}")


# ── writable state ────────────────────────────────────────────────────────────
# ComfyUI keeps temp/, output/, input/ and user/ — the last holding comfyui.db
# and the settings json — inside its own folder. Fine for a checkout, impossible
# for an install: the installer puts the app under {autopf}, so ComfyUI lives in
# C:\Program Files\AIGenesis\comfyui and the app that starts it runs unelevated.
# SQLAlchemy fails to open the database, and then the first thing main.py does —
# makedirs(temp) — raises WinError 5 and takes the server down before it binds.
# Both are one fact: the program directory is not writable by the user running
# the program, which on Windows is the normal state of affairs and not a
# misconfiguration.
#
# So ComfyUI's state moves to the per-user location Windows keeps for exactly
# this, and only when it has to. Models and custom_nodes deliberately stay put:
# --base-directory would move those too, and they are ~19 GB that the installer
# already placed and a first run already downloaded.

def _writable(path: Path) -> bool:
    """Whether this process can actually create a file in `path`.

    By writing one, not by asking os.access: on Windows os.access(W_OK) reports
    the read-only *attribute* and answers True for a directory whose ACL denies
    the write, which is precisely the case here.
    """
    probe = path / f".aigenesis-write-probe-{os.getpid()}"
    try:
        probe.touch()
        probe.unlink()
        return True
    except OSError:
        return False


def _nearest_existing(path: Path) -> Path:
    """`path` if it exists, else its closest ancestor that does.

    A probe should not create the directory it is asking about, and on a machine
    where ComfyUI has not been downloaded yet the question is still answerable:
    whether the parent it would be created in can be written to.
    """
    for cand in (path, *path.parents):
        if cand.exists():
            return cand
    return path


def state_dir(comfyui_root) -> Path | None:
    """Where ComfyUI should keep its writable state, or None to leave it alone.

    `comfyui_root` is the folder holding ComfyUI/ and python_embeded/ — an
    Install.root, or config.COMFYUI_DIR. $COMFYUI_STATE_DIR overrides the answer
    outright. Otherwise a directory is only returned when ComfyUI's own folder
    cannot be written to, so a developer's outputs and settings stay exactly
    where they have always been.
    """
    override = os.environ.get("COMFYUI_STATE_DIR", "").strip()
    if override:
        return Path(override)
    if not comfyui_root:
        return None
    if _writable(_nearest_existing(Path(comfyui_root) / "ComfyUI")):
        return None
    return state_root()


def _supported_flags(install: Install) -> set[str]:
    """Every --flag this install's ComfyUI accepts, read from its cli_args.py.

    Read rather than probed with --help, which costs a full interpreter start
    and a torch import. Worth checking at all because the portable is fetched
    from /releases/latest: the version on any given machine is whatever shipped
    the day it was installed, and passing a flag an older one has never heard of
    makes argparse exit(2) before the server binds — trading a crash we can
    explain for one we cannot.

    An empty set means "could not tell", and the caller then passes its flags
    anyway: the state is unreachable either way, so the attempt costs nothing.
    """
    try:
        text = (install.main_py.parent / "comfy" / "cli_args.py").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return set()
    return set(re.findall(r'"(--[a-z0-9-]+)"', text))


def paths_argv(install: Install, say=None) -> list[str]:
    """Every directory argument this install needs.

    Two different questions, deliberately answered differently. *Where finished
    renders go* is a product decision and does not depend on file permissions,
    so --output-directory is always set, to the same folder the batch runner
    writes to. *Where ComfyUI's scratch goes* is a permissions question, so the
    rest is set only when ComfyUI's own folder cannot be written to.
    """
    wanted = [("--output-directory", str(results_dir()))]

    state = state_dir(install.root)
    if state:
        if say:
            say(f"ComfyUI's folder is not writable — keeping its temp, input "
                f"and user state in {state}")
        wanted += [
            ("--temp-directory",  str(state / "temp")),
            ("--input-directory", str(state / "input")),
            ("--user-directory",  str(state / "user")),
            # Not covered by --user-directory: cli_args.py computes the default
            # database path from its own __file__ at import time, so the db
            # stays inside the install however the user directory moves.
            ("--database-url",    f"sqlite:///{state / 'user' / 'comfyui.db'}"),
        ]

    known = _supported_flags(install)
    argv: list[str] = []
    for flag, value in wanted:
        if known and flag not in known:
            if say:
                say(f"WARN: this ComfyUI does not accept {flag} — that "
                    f"part of its state stays where ComfyUI puts it by default")
            continue
        # --user-directory is validated with is_valid_directory, which rejects a
        # path that does not exist yet, so each is created before it is named.
        if flag != "--database-url":
            try:
                Path(value).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                if say:
                    say(f"WARN: cannot create {value} ({exc}) — leaving "
                        f"{flag} to ComfyUI")
                continue
        argv += [flag, value]
    return argv


def launch(install: Install, port: int = DEFAULT_PORT, cpu: bool | None = None,
           network_mode: str = "", say=None) -> tuple:
    """(argv, cwd, env) for starting this install. Spawning is the caller's job.

    cpu None means decide from the machine; True and False are the node's
    checkbox, which overrides. network_mode defaults to $COMFYUI_NETWORK_MODE and
    then to offline, the fast path for a locked release.
    """
    mode = (network_mode or os.environ.get("COMFYUI_NETWORK_MODE", "offline")).lower()
    apply_manager_network_mode(install, mode, say=say)

    if cpu is None:
        # Not "not has_cuda(install)" — that treated Apple Silicon's MPS
        # backend as "no GPU" and forced --cpu on every Mac. MPS needs no
        # flag at all (ComfyUI auto-detects torch.backends.mps.is_available()
        # in model_management.py); only a genuine cpu-only machine does.
        cpu = device_kind(install) == "cpu"
    argv = [
        str(install.python), "-s", str(install.main_py),
        "--port", str(port),
        "--disable-metadata",          # skip reading metadata off every model file
        "--preview-method", "none",    # skip preview renderer init
    ]
    if install.python.parent.name == "python_embeded":
        # Only meaningful for the actual portable Windows build this install
        # detection matches on python_embeded/; a Mac source+venv checkout
        # is not one, and the flag has no defined meaning there.
        argv.append("--windows-standalone-build")
    argv.append("--cpu" if cpu else "--disable-dynamic-vram")
    if cpu and say:
        say("No GPU backend detected — starting ComfyUI in CPU mode")

    argv += paths_argv(install, say=say)

    env = os.environ.copy()
    env.update({
        # Force UTF-8 in the child so a CUDA or Trellis message with a non-ASCII
        # character does not corrupt the pipe on a cp125x console.
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        # tqdm rewrites progress lines with a bare \r, which through ComfyUI's
        # double-wrapped stderr raises [Errno 22] on Windows and can take down a
        # node whose GPU work actually succeeded. The volume alone (~1000 lines
        # per asset) also swamps whatever is reading the pipe.
        "TQDM_DISABLE": "1",
    })
    if mode == "offline":
        # Resolve already-downloaded models from the local HuggingFace cache
        # without contacting the Hub. Safe only when the models are present,
        # which is what choosing offline asserts.
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
    return argv, str(install.root), env


_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def port_bound(host: str = "127.0.0.1", port: int = DEFAULT_PORT,
               timeout: float = 0.4) -> bool:
    """Whether something is holding the port. Not whether it is ready.

    A bound port may still be loading weights, and every caller makes that
    distinction: this answers "would starting a second server collide", and the
    readiness probes answer "can I submit yet".

    Locally this asks with bind() rather than connect(), which is the trick
    ComfyUIWidget.port_in_use() documents from measurement: on Windows,
    connecting to a *closed* loopback port does not refuse, it burns the whole
    timeout (405ms against a 400ms cap). A bind answers in under a millisecond
    whatever state the holder is in. Only a remote host needs the connect.
    """
    if host in _LOCAL_HOSTS:
        probe = socket.socket()
        try:
            probe.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True
        finally:
            probe.close()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_port(host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                  timeout: float = 25.0, proc=None, say=None) -> bool:
    """Poll until the port is bound, the process dies, or the timeout runs out.

    Returns early on a dead process: a ComfyUI that exits on an import error would
    otherwise cost the whole timeout before anyone was told, and the exit code is
    the useful part of that answer.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    told = False
    while time.monotonic() < deadline:
        if port_bound(host, port, timeout=0.3):
            return True
        if proc is not None and proc.poll() is not None:
            return False
        if say and not told:
            say("waiting for the port to bind…")
            told = True
        time.sleep(0.5)
    return port_bound(host, port, timeout=0.3)


def stop_pid(pid: int) -> bool:
    """Terminate a server this tool started, by pid. True if it was running.

    Checked against the process still being alive rather than fired blindly: a
    pid is reused, and terminating whatever inherited it later would be a bug
    with no symptom here and a bad one somewhere else.
    """
    try:
        if sys.platform == "win32":
            done = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                  capture_output=True, timeout=15,
                                  creationflags=_CREATE_NO_WIN)
            return done.returncode == 0
        os.kill(pid, signal.SIGTERM)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def start_detached(install: Install, port: int = DEFAULT_PORT,
                   cpu: bool | None = None, say=None) -> subprocess.Popen:
    """Start a server that outlives this process, logging to install.log_path.

    For the CLI, whose whole job is to leave a server running behind it. The
    output has to go somewhere real: a detached process on Windows has no console,
    and a write to an inherited-but-closed handle is an error inside ComfyUI
    rather than a discarded line. Deliberately not tied to this process with a
    job object the way the app ties its own server — being an orphan is the point.
    """
    argv, cwd, env = launch(install, port=port, cpu=cpu, say=say)
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    log = open(install.log_path, "a", encoding="utf-8", errors="replace")
    try:
        return subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT,
                                creationflags=flags, close_fds=True)
    finally:
        # The child holds its own duplicate of the handle.
        log.close()
