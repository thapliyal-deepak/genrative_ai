"""First-run setup launcher for AIGenesis.

Checks custom nodes, models, and UniRig venv on every launch.
Installs / downloads anything missing, then starts the main app.
"""
from __future__ import annotations
import hashlib
import json
import os
import queue
from collections import deque
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app_version import APP_NAME, VERSION, VERSION_LABEL

# Set by the installer, which runs this to completion and waits on it. Two
# behaviours change: the window does not go on to become the application when
# setup finishes, and a failure exits non-zero so Setup can report it. Without
# this the installer's "waituntilterminated" would never return — the process
# would still be alive, having quietly turned into AIGenesis.
SETUP_ONLY = "--setup-only" in sys.argv

_COMFYUI_PORTABLE_URL = (
    "https://github.com/Comfy-Org/ComfyUI/releases/latest/download/"
    "ComfyUI_windows_portable_nvidia.7z"
)

# Where Python's own dev files come from. The *embeddable* distribution the
# ComfyUI portable is built on ships no include/ and no libs/ — no Python.h, no
# pythonXY.lib — because nothing in a plain ComfyUI run compiles C.
#
# Triton does, at runtime. The first sparse-conv kernel Trellis2 reaches makes it
# JIT-build a CUDA shim (triton/runtime/build.py → subprocess.check_call(cc_cmd)),
# and that compile includes Python.h and links pythonXY.lib. Without them a cold
# install downloads ~23 GB, loads the models, runs ~80 seconds of real diffusion
# and then dies inside a C compiler — the most expensive possible place to
# discover a missing header.
#
# NuGet publishes the full dev files for every CPython release as an ordinary zip
# (a .nupkg), which is the only source that is version-matched and needs no
# installer to be run. The flat-container index is asked which versions exist so a
# patch release NuGet happens not to carry falls back to the same minor rather
# than 404-ing.
_PY_NUGET_INDEX = "https://api.nuget.org/v3-flatcontainer/python/index.json"
_PY_NUGET_PKG   = ("https://api.nuget.org/v3-flatcontainer/python/"
                   "{v}/python.{v}.nupkg")


# Packages with no compatible pre-built wheel for the ComfyUI embedded Python
# (Python 3.13, Windows).  Lines matching these names are commented out so pip
# never attempts a source build that would fail without MSVC / matching CUDA headers.
_PIP_SKIP = {
    "torch-scatter",          # C++ ext; no Windows py3.13 wheel; requires MSVC + exact CUDA
    "torch_scatter",
    "open3d",                 # no Python 3.13 Windows wheel on PyPI
    # triton — Linux-only package; source build fails on Windows embedded Python.
    # pytorch-triton-windows is installed separately in _setup_comfyui_torch
    # from the PyTorch whl channel that matches the installed CUDA version.
    "triton",
    "pytorch-triton-windows", # handled in _setup_comfyui_torch; version must match torch
    "flash-attn",             # no Python 3.13 wheels published; source build needs full CUDA toolkit
    "flash_attn",
    # Not on PyPI at all — https://pypi.org/pypi/comfy-dynamic-widgets returns
    # 404, so relaxing the version pin (where this used to live) cannot help:
    # pip fails the whole requirements file with "No matching distribution",
    # taking the node's other, installable dependencies down with it.
    "comfy-dynamic-widgets",
    "comfy_dynamic_widgets",
}

# Packages whose exact version pins are yanked / never published but whose
# latest release is API-compatible.  We drop the version specifier entirely.
_PIP_RELAX = {
    "comfy-env",
    "comfy_env",
}


def _is_pip_cache_error(exc: BaseException) -> bool:
    """Did this pip run fail because its *cache* is unreadable, not the package?

    pip builds wheels into %LOCALAPPDATA%\\pip\\cache\\wheels and reuses them.
    When one of those files cannot be read back — a different account built it,
    or something holds it — pip aborts the whole install with

        ERROR: Could not install packages due to an OSError:
        [Errno 13] Permission denied: '…\\pip\\cache\\wheels\\…\\iopath-….whl'

    even though the package itself is perfectly available. Worth distinguishing
    because the fix is to skip the cache, not to give up on the node.
    """
    out = f"{getattr(exc, 'output', '') or ''}\n{exc}"
    low = out.lower()
    return ("pip" in low and "cache" in low
            and ("permission denied" in low or "errno 13" in low))


def _rmtree_force(path) -> None:
    """rmtree that can also delete read-only files.

    Git marks everything under .git/objects/pack read-only, and on Windows
    unlinking a read-only file raises PermissionError (WinError 5) — so a plain
    rmtree over any tree containing a git checkout dies partway through, having
    already deleted some of it. The ComfyUI portable ships .git directories,
    which is why this bites the install and not, say, a models folder.

    Used instead of ignore_errors=True as well: that hides the same failure and
    leaves a half-deleted tree behind for the next run to trip over.
    """
    def _clear_readonly(func, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass          # genuinely locked — leave it rather than fail the run

    p = Path(path)
    if not p.exists():
        return
    try:
        shutil.rmtree(p, onexc=_clear_readonly)              # Python 3.12+
    except TypeError:
        shutil.rmtree(p, onerror=_clear_readonly)            # 3.11 and earlier


class _Cancelled(Exception):
    """The user pressed Cancel. Not a failure — nothing is broken, it stopped.

    Raised from the two places setup actually spends its time: the download chunk
    loop and the subprocess poll. Anywhere else, cancelling would mean waiting out
    a 23 GB download to be told it had been abandoned.
    """


class _ChecksumError(Exception):
    """A download completed but its bytes are not the ones we asked for.

    Its own type because it is not a network failure and must not be retried
    the same way: retrying a wrong file gets the wrong file again. Three of the
    manifest's models come from a third-party re-upload, so "the bytes are what
    the manifest recorded" is the only thing standing between a swapped file
    and a GPU loading it.
    """


def _posix_parent(path: str) -> str:
    """The folder a manifest path lands in, as written — 'models/foo/bar.bin' →
    'models/foo'. Manifest paths are always POSIX-style, so this must not go
    through Path(), which would rewrite the separators on Windows and make the
    same model look like two different ones depending on the platform."""
    return path.rsplit("/", 1)[0] if "/" in path else path


def _req_pkg_name(line: str) -> str:
    """Return the normalised package name from a requirements line."""
    name = line.strip().split("[")[0]          # drop extras
    for ch in ("=", ">", "<", "!", "@", ";"):  # drop version / markers
        name = name.split(ch)[0]
    return name.strip().lower().replace("_", "-")


def _parse_comfyui_extras(req_file: Path, mode: str) -> list[str]:
    """Parse comfyui_extra_requirements.txt; return package lines for `mode`.

    The file uses two section headers:
      [common] — installed regardless of GPU
      [cuda]   — installed only in CUDA mode

    Comment lines (#) and blank lines are ignored.
    Lines that are not a package spec (e.g. other [section] headers) are skipped.
    """
    packages: list[str] = []
    active = False
    for raw in req_file.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            section = stripped.strip("[]").lower()
            active = section == "common" or (section == "cuda" and mode == "cuda")
            continue
        if active:
            packages.append(stripped)
    return packages


def _patch_requirements(req_file: Path) -> Path:
    """Return a patched copy of requirements.txt with known-broken entries fixed."""
    lines = []
    for raw in req_file.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            lines.append(raw)
            continue
        pkg = _req_pkg_name(stripped)
        if pkg in _PIP_SKIP:
            lines.append(f"# skipped (no compatible wheel for this env): {raw}")
        elif pkg in _PIP_RELAX:
            lines.append(pkg)   # install latest; drop broken exact pin
        else:
            lines.append(raw)
    tmp = tempfile.NamedTemporaryFile(
        mode="w", suffix=".txt", delete=False,
        encoding="utf-8", prefix="req_patched_",
    )
    tmp.write("\n".join(lines))
    tmp.close()
    return Path(tmp.name)


def _find_7z() -> str:
    """Return path to 7z.exe: _MEIPASS (frozen) → vendor/ (source) → system PATH."""
    candidates = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys._MEIPASS) / "7z.exe")
    candidates.append(Path(__file__).parent / "vendor" / "7z.exe")
    for p in candidates:
        if p.exists():
            return str(p)
    found = shutil.which("7z") or shutil.which("7za")
    if found:
        return found
    raise RuntimeError(
        "7-Zip not found. Please install it from https://7-zip.org and relaunch."
    )

# Force UTF-8 stdout/stderr so third-party libraries (fal_client, httpx) that
# print progress strings with non-ASCII characters (→, …) don't crash on
# Windows consoles whose default encoding is cp1252 or ASCII.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


# Centralised crash logging — main-thread + worker-thread exceptions and
# native faults, all appended (with timestamps) to crash.log. Installed here
# for the installer entry point; main.py installs it independently for the
# fast-launch entry point.
import crashlog
crashlog.install()

# Disable the cyclic GC — see the detailed rationale in main.py. A GC pass
# firing on a background QThread (SetupWorker's subprocess/JSON handling, or the
# MainWindow workers after handoff) faults in this frozen PySide6 build. Ref
# counting still frees everything but reference cycles.
import gc
gc.disable()

# Bypass any system HTTP proxy for loopback — see main.py for rationale. Keeps
# the node's readiness probe and ComfyUI API calls working on locked-down boxes.
for _k in ("NO_PROXY", "no_proxy"):
    _cur = os.environ.get(_k, "")
    os.environ[_k] = f"{_cur},127.0.0.1,localhost" if _cur else "127.0.0.1,localhost"


def _write_crash_log(text: str) -> None:
    """Append a pre-formatted traceback string to the shared crash log."""
    crashlog.log_message(text, source="launcher")

# Tell QtWebEngine where its renderer process and resource files are.
# Must run before QApplication is created, in both frozen and venv modes.
# Without these, the web view is blank on machines where Qt can't locate the
# renderer automatically (common when launched via subprocess from stub.py).
def _setup_webengine_paths() -> None:
    _frozen = getattr(sys, "frozen", False)
    _exe_dir = Path(sys.executable).parent

    if _frozen:
        _meipass = Path(getattr(sys, "_MEIPASS", _exe_dir))
        _logfile = _exe_dir / "webengine_debug.log"
        _proc_candidates = [
            _meipass / "PySide6" / "QtWebEngineProcess.exe",  # primary: PySide6/ subdir
            _meipass / "QtWebEngineProcess.exe",               # legacy flat layout
            _exe_dir  / "QtWebEngineProcess.exe",
            _exe_dir  / "_internal" / "QtWebEngineProcess.exe",
        ]
        _res_candidates = [
            _meipass / "resources",
            _meipass / "PySide6" / "resources",
        ]
        _loc_candidates = [
            _meipass / "qtwebengine_locales",
            _meipass / "PySide6" / "translations" / "qtwebengine_locales",
        ]
    else:
        # Venv / source mode: locate PySide6 package directory.
        # stub.py launches us as a subprocess so sys.frozen is False, but
        # QtWebEngineProcess.exe still needs an explicit path to be found.
        try:
            import importlib.util as _ilu
            _spec = _ilu.find_spec("PySide6")
            _ps6_dir = Path(_spec.origin).parent if (_spec and _spec.origin) else None
        except Exception:
            _ps6_dir = None
        if _ps6_dir is None:
            return  # can't help without knowing where PySide6 lives
        _logfile = _exe_dir / "webengine_debug.log"
        _proc_candidates = [
            _ps6_dir / "QtWebEngineProcess.exe",
            _ps6_dir / "Qt6" / "bin" / "QtWebEngineProcess.exe",
        ]
        _res_candidates = [
            _ps6_dir / "resources",
            _ps6_dir / "Qt" / "resources",
            _ps6_dir / "Qt6" / "resources",
        ]
        _loc_candidates = [
            _ps6_dir / "translations" / "qtwebengine_locales",
            _ps6_dir / "Qt" / "translations" / "qtwebengine_locales",
            _ps6_dir / "Qt6" / "translations" / "qtwebengine_locales",
        ]

    def _weblog(msg: str) -> None:
        try:
            with open(_logfile, "a", encoding="utf-8") as _f:
                _f.write(msg + "\n")
        except Exception:
            pass

    _weblog(f"=== WebEngine init (frozen={_frozen}) ===")
    _weblog(f"exe      : {sys.executable}")

    for _c in _proc_candidates:
        if _c.exists():
            os.environ.setdefault("QTWEBENGINEPROCESS_PATH", str(_c))
            _weblog(f"process  : {_c}  [SET]")
            break
    else:
        _weblog(f"process  : NOT FOUND (tried {[str(p) for p in _proc_candidates]})")

    for _r in _res_candidates:
        if _r.is_dir():
            os.environ.setdefault("QTWEBENGINE_RESOURCES_PATH", str(_r))
            _weblog(f"resources: {_r}  [SET]")
            break
    else:
        _weblog(f"resources: NOT FOUND (tried {[str(p) for p in _res_candidates]})")

    for _l in _loc_candidates:
        if _l.is_dir():
            os.environ.setdefault("QTWEBENGINE_LOCALES_PATH", str(_l))
            _weblog(f"locales  : {_l}  [SET]")
            break
    else:
        _weblog(f"locales  : NOT FOUND (tried {[str(p) for p in _loc_candidates]})")


_setup_webengine_paths()

os.environ.setdefault(
    "QTWEBENGINE_CHROMIUM_FLAGS",
    "--disable-gpu-sandbox --no-sandbox --ignore-gpu-blocklist",
)

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication, QLabel, QPlainTextEdit, QProgressBar,
    QPushButton, QVBoxLayout, QWidget,
)

if getattr(sys, "frozen", False):
    HERE = Path(sys.executable).parent          # next to the .exe
    os.environ["BUNDLE_ROOT"] = str(HERE)
else:
    HERE = Path(__file__).parent.resolve()      # dev / launch.bat mode

_SETUP_LOG = HERE / "setup.log"
_setup_log_lock = threading.Lock()


def _log_to_file(msg: str) -> None:
    try:
        with _setup_log_lock:
            with _SETUP_LOG.open("a", encoding="utf-8") as f:
                f.write(msg + "\n")
    except Exception:
        pass


# ── helpers ────────────────────────────────────────────────────────────────────

_NO_WINDOW = (
    subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
)


def _has_git() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True,
                       check=True, creationflags=_NO_WINDOW)
        return True
    except Exception:
        return False


def _has_git_lfs() -> bool:
    try:
        subprocess.run(["git", "lfs", "version"], capture_output=True,
                       check=True, creationflags=_NO_WINDOW)
        return True
    except Exception:
        return False


def _run(*args: str, cwd: str | None = None) -> None:
    subprocess.run(list(args), cwd=cwd, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   creationflags=_NO_WINDOW)


def _find_system_python() -> str | None:
    import shutil as _sh
    for name in ("python3", "python"):
        p = _sh.which(name)
        if p:
            try:
                r = subprocess.run([p, "-c", "import ensurepip"],
                                   capture_output=True, creationflags=_NO_WINDOW)
                if r.returncode == 0:
                    return p
            except Exception:
                pass
    return None


def _has_cuda() -> bool:
    """Return True if at least one CUDA-capable GPU is visible via nvidia-smi."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True, timeout=5, creationflags=_NO_WINDOW,
        )
        return result.returncode == 0 and bool(result.stdout.strip())
    except (FileNotFoundError, OSError):
        return False


# ── setup worker ───────────────────────────────────────────────────────────────

class SetupWorker(QThread):
    status   = Signal(str)          # short one-liner shown in header
    log      = Signal(str)          # appended to the log box
    progress = Signal(int, int)     # (current_bytes, total_bytes) or (step, total_steps)
    done      = Signal()
    failed    = Signal(str)
    cancelled = Signal()

    def run(self):
        try:
            self._setup()
            self.done.emit()
        except _Cancelled:
            _log_to_file("setup cancelled by the user")
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(traceback.format_exc())

    def _check_cancel(self) -> None:
        """Raise if Cancel was pressed. Called where the time actually goes."""
        if self.isInterruptionRequested():
            raise _Cancelled()

    def _run_logged(self, *args: str, cwd: str | None = None, timeout: int = 300,
                    env: dict | None = None) -> None:
        """Run a subprocess, stream output to the log box and setup.log, with timeout."""
        cmd_str = " ".join(str(a) for a in args)
        _log_to_file(f"$ {cmd_str}")
        proc = subprocess.Popen(
            list(args), cwd=cwd, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            creationflags=_NO_WINDOW,
        )
        q: queue.Queue[str | None] = queue.Queue()
        # Last lines of the child's output, so the raised error can carry the
        # reason. Callers otherwise get a bare "exit status 1" and cannot tell a
        # missing package from an unreadable cache.
        tail: deque[str] = deque(maxlen=40)

        def _reader() -> None:
            try:
                for line in proc.stdout:
                    q.put(line)
            finally:
                q.put(None)

        threading.Thread(target=_reader, daemon=True).start()

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                msg = f"Timed out after {timeout}s: {args[0]}"
                _log_to_file(f"TIMEOUT: {msg}")
                raise TimeoutError(msg)
            # The poll below wakes at least once a second, which is what makes
            # Cancel usable during a pip install that has no output for minutes.
            if self.isInterruptionRequested():
                proc.kill()
                _log_to_file(f"cancelled, killed: {cmd_str}")
                raise _Cancelled()
            try:
                line = q.get(timeout=min(remaining, 1.0))
                if line is None:
                    break
                stripped = line.rstrip()
                if stripped:
                    tail.append(stripped)
                    _log_to_file(stripped)
                    self.log.emit("    " + stripped)
            except queue.Empty:
                if proc.poll() is not None:
                    break  # process finished, drain remaining
        # drain any remaining lines after process exits
        while True:
            try:
                line = q.get_nowait()
                if line is None:
                    break
                stripped = line.rstrip()
                if stripped:
                    tail.append(stripped)
                    _log_to_file(stripped)
                    self.log.emit("    " + stripped)
            except queue.Empty:
                break

        proc.wait()
        _log_to_file(f"exit code: {proc.returncode}")
        if proc.returncode != 0:
            raise subprocess.CalledProcessError(
                proc.returncode, args, output="\n".join(tail))

    _REQ_MARKER = ".requirements_installed"

    def _install_node_requirements(self, dest: Path) -> bool:
        """Install a node's requirements.txt, and remember that it worked.

        The marker is the point. Until now a node's dependencies were installed
        exactly once, when it was cloned, and success was inferred from the
        folder existing — so a pip failure was *permanent*: every later run saw
        the folder, called the node done, and never retried. One bad afternoon
        with an unreadable pip cache left nine nodes importable-but-broken with
        no way to repair them short of deleting the folders.
        """
        from config import COMFYUI_PYTHON

        req_file = dest / "requirements.txt"
        if not req_file.exists() or not COMFYUI_PYTHON.exists():
            return True                      # nothing to install is not a failure
        if (dest / self._REQ_MARKER).exists():
            return True

        self.log.emit("    pip install requirements…")
        patched = _patch_requirements(req_file)
        pip_base = [
            str(COMFYUI_PYTHON), "-s", "-m", "pip", "install",
            "-r", str(patched),
            "--prefer-binary",              # use wheels; skip source builds
            "--quiet", "--no-warn-script-location",
        ]
        ok = False
        try:
            self._run_logged(*pip_base, cwd=str(dest), timeout=300)
            ok = True
        except Exception as e:
            # A poisoned pip wheel cache fails nodes that are otherwise fine:
            # pip cannot read a wheel it built earlier ("[Errno 13] Permission
            # denied: …\\pip\\cache\\wheels\\…\\iopath-0.1.10-py3-none-any.whl").
            # The package is available; only the cache is unusable, so retry
            # without it rather than leaving the node broken.
            if _is_pip_cache_error(e):
                self.log.emit("    pip cache unreadable — retrying without it")
                try:
                    self._run_logged(*pip_base, "--no-cache-dir",
                                     cwd=str(dest), timeout=600)
                    ok = True
                except Exception as e2:
                    self.log.emit(f"    WARN pip: {str(e2)[:120]}")
            else:
                self.log.emit(f"    WARN pip: {str(e)[:120]}")
        finally:
            patched.unlink(missing_ok=True)

        if ok:
            try:
                (dest / self._REQ_MARKER).touch()
            except OSError:
                pass                        # retrying next run is harmless
        return ok

    def _ensure_comfyui_installed(self, comfy_dir: Path) -> None:
        """Download and extract the official ComfyUI Windows portable if not present."""
        if (comfy_dir / "python_embeded" / "python.exe").exists():
            self.log.emit("  ComfyUI — present")
            return

        # An existing install on a share is fine to *use* (handled above); it is
        # creating one that is not. Extracting ~15 GB over SMB measured at ~59
        # minutes, with no sign to the user that anything is wrong.
        from config import is_network_path
        if is_network_path(comfy_dir):
            raise RuntimeError(
                f"ComfyUI would be installed onto a network location:\n    {comfy_dir}\n\n"
                "Extracting it over the network takes about an hour and often fails.\n"
                "Copy the app to a local disk and run it from there, or point\n"
                "COMFYUI_CUSTOM_PATH in your .env at an existing local ComfyUI folder."
            )

        self.log.emit(f"  ComfyUI not found at {comfy_dir}")

        archive = comfy_dir.parent / "_comfyui_download.7z"
        if archive.exists():
            self.log.emit(f"  Resuming from existing archive ({archive.stat().st_size // (1024*1024)} MB on disk)…")
        else:
            self.log.emit(f"  Downloading portable from GitHub (one-time, ~2 GB)…")
            try:
                def _report(block_num, block_size, total):
                    if total > 0:
                        done = min(block_num * block_size, total)
                        mb_done  = done  // (1024 * 1024)
                        mb_total = total // (1024 * 1024)
                        self.progress.emit(done, total)
                        self.status.emit(
                            f"Downloading ComfyUI portable… {mb_done} / {mb_total} MB")

                self.status.emit("Downloading ComfyUI portable (this takes a few minutes)…")
                self.progress.emit(0, 0)
                urllib.request.urlretrieve(_COMFYUI_PORTABLE_URL, archive, reporthook=_report)
            except Exception as e:
                archive.unlink(missing_ok=True)
                raise RuntimeError(
                    f"ComfyUI download failed: {e}\n"
                    f"Check your internet connection, then relaunch."
                )

        archive_mb = archive.stat().st_size // (1024 * 1024)
        self.status.emit(f"Extracting ComfyUI portable… 0%  ({archive_mb} MB archive)")
        self.progress.emit(0, 100)
        # ~4 GB unpacked, measured on the 2033 MB archive — not the ~10 GB this
        # line used to claim, which made a normal extraction look stalled.
        self.log.emit(f"  Extracting {archive_mb} MB → ~4 GB. This takes a few minutes.")
        _log_to_file(f"Extracting {archive}")

        extract_tmp = comfy_dir.parent / "_comfyui_extract_tmp"
        # exist_ok, and a forceful clean: a previous run that died mid-move
        # leaves this behind, and a plain mkdir would then fail before the
        # install could retry — turning one failure into a permanent one.
        _rmtree_force(extract_tmp)
        extract_tmp.mkdir(parents=True, exist_ok=True)

        # -bsp1 puts 7-Zip's percentage on stdout. Without it this stage is
        # several silent minutes on an indeterminate bar, which is impossible to
        # tell apart from a hang — the reason to stream rather than capture.
        try:
            sevenzip = _find_7z()
            proc = subprocess.Popen(
                [sevenzip, "x", str(archive), f"-o{extract_tmp}", "-y", "-bsp1"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=_NO_WINDOW,
            )
        except Exception as e:
            _rmtree_force(extract_tmp)
            archive.unlink(missing_ok=True)
            raise RuntimeError(f"Could not run 7-Zip: {e}") from e

        # Progress is written with \r, not \n, so read raw chunks and scan them
        # rather than iterating lines — a line loop would block until the end.
        # read1() and not read(n): read(n) blocks until n bytes have accumulated,
        # which batches several percentage updates into one and makes the bar
        # jump. read1 hands over whatever 7-Zip has already written.
        tail, last_pct = b"", -1
        while True:
            buf = proc.stdout.read1(8192)
            if not buf:
                break
            tail = (tail + buf)[-4096:]
            hits = re.findall(rb"(\d{1,3})%", buf)
            if hits:
                pct = min(100, int(hits[-1]))
                if pct != last_pct:
                    last_pct = pct
                    self.progress.emit(pct, 100)
                    self.status.emit(
                        f"Extracting ComfyUI portable… {pct}%  ({archive_mb} MB archive)")
        rc = proc.wait()

        if rc != 0:
            _rmtree_force(extract_tmp)
            archive.unlink(missing_ok=True)
            raise RuntimeError(
                f"7-Zip extraction failed:\n"
                f"{tail.decode('utf-8', 'replace')}\n"
                "The download may have been corrupted. Relaunch to re-download."
            )
        self.status.emit("Extracting ComfyUI portable… moving files into place")

        # The 7z contains a single root folder — find it and move it into place.
        roots = [d for d in extract_tmp.iterdir() if d.is_dir()]
        extracted_root = roots[0] if len(roots) == 1 else extract_tmp

        if comfy_dir.exists():
            _rmtree_force(comfy_dir)
        try:
            # Both paths are siblings under the output folder, so this is a
            # rename: instant, and it copies nothing. shutil.move would only
            # reach for a copy if this fails.
            os.replace(str(extracted_root), str(comfy_dir))
        except OSError:
            # Different volume, or a handle still open somewhere in the tree.
            # Copy and remove the source ourselves rather than calling
            # shutil.move: its cleanup is a plain rmtree, which is exactly what
            # failed here on git's read-only pack files.
            self.log.emit("  (rename unavailable — copying instead, slower)")
            shutil.copytree(str(extracted_root), str(comfy_dir), dirs_exist_ok=True)
            _rmtree_force(extracted_root)

        _rmtree_force(extract_tmp)
        archive.unlink(missing_ok=True)

        self.log.emit("  ComfyUI portable installed.")
        _log_to_file("ComfyUI extraction complete")

    def _ensure_python_dev_files(self, comfy_dir: Path) -> None:
        """Give python_embeded the include/ and libs/ that Triton compiles against.

        Cheap to re-check, so it runs on every launch rather than only after a
        fresh extraction: the installs already out in the field are missing these
        too, and this is what repairs them.

        Never fatal. Someone using only the fal.ai path never triggers a Triton
        compile, and refusing to finish setup over a dependency their pipeline
        does not reach would be worse than the warning. The check runs again next
        launch, so a transient NuGet failure costs nothing permanent.
        """
        import zipfile

        pe = comfy_dir / "python_embeded"
        py = pe / "python.exe"
        if not py.exists():
            return

        # Ask the interpreter rather than parsing pythonXY.dll: the answer has to
        # match the one sysconfig gives Triton at compile time, and that is this
        # interpreter's opinion, not ours. -E -s for the reason the torch probe
        # gives — our own frozen PYTHONHOME must not reach a foreign interpreter.
        try:
            r = subprocess.run(
                [str(py), "-E", "-s", "-c",
                 "import sys; print('%d.%d.%d' % sys.version_info[:3]); "
                 "print('%d%d' % sys.version_info[:2])"],
                capture_output=True, text=True, creationflags=_NO_WINDOW,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            self.log.emit(f"  WARN python dev files: version probe failed ({type(e).__name__})")
            return
        lines = r.stdout.strip().splitlines() if r.stdout else []
        if r.returncode != 0 or len(lines) < 2:
            self.log.emit("  WARN python dev files: could not read the embedded Python version")
            return
        full, tag = lines[0].strip(), lines[1].strip()

        header = pe / "include" / "Python.h"
        implib = pe / "libs" / f"python{tag}.lib"
        if header.exists() and implib.exists():
            self.log.emit(f"  Python dev files — present (python{tag})")
            return

        self.log.emit(f"  Python dev files missing for {full} — fetching (needed by Triton)")

        # Which version to take them from: this exact release if NuGet has it,
        # otherwise the newest of the same major.minor. Headers and the import
        # library are stable across a patch release, so 3.13.5's dev files link
        # fine against 3.13.7 — a wrong *minor* would not.
        want = full
        try:
            with urllib.request.urlopen(_PY_NUGET_INDEX, timeout=30) as resp:
                versions = json.loads(resp.read().decode()).get("versions", [])
        except Exception as e:
            self.log.emit(f"  WARN python dev files: NuGet index unreachable ({e})")
            return
        if want not in versions:
            minor = ".".join(full.split(".")[:2]) + "."
            same_minor = [v for v in versions if v.startswith(minor)]
            if not same_minor:
                self.log.emit(
                    f"  WARN python dev files: NuGet has nothing for Python {minor}x — "
                    "Trellis2 will fail when Triton tries to compile.")
                return
            want = same_minor[-1]
            self.log.emit(f"    (NuGet has no {full}; using {want} — same minor, compatible)")

        tmp_pkg = Path(tempfile.gettempdir()) / f"python-devfiles-{want}.nupkg"
        try:
            self.status.emit(f"Fetching Python dev files ({want})…")
            urllib.request.urlretrieve(_PY_NUGET_PKG.format(v=want), tmp_pkg)

            copied = 0
            with zipfile.ZipFile(tmp_pkg) as z:
                for info in z.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename.replace("\\", "/")
                    # Only the two directories we are here for. The package is a
                    # complete Python install; unpacking the rest of it over the
                    # portable would replace the interpreter ComfyUI was built on.
                    if name.startswith("tools/include/"):
                        rel = name[len("tools/include/"):]
                        dst = pe / "include" / rel
                    elif name.startswith("tools/libs/"):
                        rel = name[len("tools/libs/"):]
                        dst = pe / "libs" / rel
                    else:
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(info) as src, open(dst, "wb") as out:
                        shutil.copyfileobj(src, out)
                    copied += 1
        except Exception as e:
            self.log.emit(f"  WARN python dev files: {type(e).__name__}: {e}")
            self.log.emit("       Trellis2 will fail when Triton tries to compile a kernel.")
            return
        finally:
            tmp_pkg.unlink(missing_ok=True)

        # Say whether it actually worked, in the terms the failure would use.
        if header.exists() and implib.exists():
            self.log.emit(f"  Python dev files installed ({copied} files, python{tag}.lib present)")
        else:
            missing = [str(p.relative_to(pe)) for p in (header, implib) if not p.exists()]
            self.log.emit(f"  WARN python dev files: still missing {', '.join(missing)}")

    def _setup_comfyui_torch(self, comfy_dir: Path, comfy_py: Path) -> None:
        """Ensure torch, torchvision, torchaudio and flash_attn are installed.

        GPU mode is detected once and cached in .torch_mode.  On every subsequent
        launch a fast import probe replaces the hard early-return so a wiped or
        partially-installed environment is automatically repaired.
        """
        if not comfy_py.exists():
            return

        # ── GPU detection (cached after first run) ────────────────────────────
        marker = comfy_dir / ".torch_mode"
        if marker.exists():
            mode = marker.read_text().strip()
            self.log.emit(f"  torch mode: {mode} (cached)")
        else:
            self.status.emit("Detecting GPU…")
            has_cuda = _has_cuda()
            mode = "cuda" if has_cuda else "cpu"
            self.log.emit(
                "  GPU check: "
                + ("CUDA GPU found — using CUDA torch"
                   if has_cuda else "no CUDA GPU — will install CPU-only torch")
            )

        # ── torch / torchvision / torchaudio ─────────────────────────────────
        torch_probe = subprocess.run(
            [str(comfy_py), "-c", "import torch, torchvision, torchaudio"],
            capture_output=True, creationflags=_NO_WINDOW,
        )
        if torch_probe.returncode != 0:
            label = "CUDA" if mode == "cuda" else "CPU"
            self.status.emit(f"Installing PyTorch stack ({label}, one-time)…")
            self.progress.emit(0, 0)
            wheels_dir = comfy_dir / "wheels" / mode
            bundled = wheels_dir.exists() and any(wheels_dir.glob("torch*.whl"))
            try:
                if bundled:
                    self.log.emit("  Installing from bundled wheels (offline)…")
                    self._run_logged(
                        str(comfy_py), "-m", "pip", "install",
                        "torch", "torchvision", "torchaudio",
                        "--no-index", "--find-links", str(wheels_dir),
                        timeout=300,
                    )
                elif mode == "cuda":
                    # Pinned to 2.10.0 (not "latest") because the bundled custom
                    # nodes (ComfyUI-Trellis2, ComfyUI-SegviGen) ship precompiled
                    # CUDA extensions (o_voxel, cumesh, flex_gemm, nvdiffrast, …)
                    # in their wheels/Windows/Torch2100/ folders — built against
                    # the torch 2.10 ABI. Any other torch version breaks them:
                    #   - a NEWER torch (2.11/2.12) fails to load the .pyd with a
                    #     native crash (STATUS_ENTRYPOINT_NOT_FOUND) at startup;
                    #   - an OLDER torch (2.9) doesn't match the Torch2100 wheel
                    #     folder, so _install_node_wheels can't use the vendored
                    #     o_voxel and Trellis2 fails at runtime with a missing
                    #     'tiled_flexible_dual_grid_to_mesh' import.
                    self.log.emit("  Downloading CUDA torch 2.10.0 (cu130) from pytorch.org…")
                    self._run_logged(
                        str(comfy_py), "-m", "pip", "install",
                        "torch==2.10.0", "torchvision==0.25.0", "torchaudio==2.10.0",
                        "--index-url", "https://download.pytorch.org/whl/cu130",
                        timeout=600,
                    )
                else:
                    self.log.emit("  Downloading CPU torch from pytorch.org…")
                    self._run_logged(
                        str(comfy_py), "-m", "pip", "install",
                        "torch", "torchvision", "torchaudio",
                        "--index-url", "https://download.pytorch.org/whl/cpu",
                        timeout=600,
                    )
                self.log.emit(f"  PyTorch stack ({label}) installed.")
            except Exception as e:
                self.log.emit(
                    f"  WARN: torch install failed ({str(e)[:120]})"
                    " — ComfyUI will fall back to --cpu flag"
                )
        else:
            self.log.emit("  torch / torchvision / torchaudio — present")

        # ── Extra packages from comfyui_extra_requirements.txt ───────────────
        extras_file = HERE / "comfyui_extra_requirements.txt"
        if not extras_file.exists() and getattr(sys, "frozen", False):
            extras_file = Path(sys._MEIPASS) / "comfyui_extra_requirements.txt"
        if extras_file.exists():
            pkgs = _parse_comfyui_extras(extras_file, mode)
            for pkg in pkgs:
                pkg_import = _req_pkg_name(pkg).replace("-", "_")
                probe = subprocess.run(
                    [str(comfy_py), "-c", f"import {pkg_import}"],
                    capture_output=True, creationflags=_NO_WINDOW,
                )
                if probe.returncode == 0:
                    self.log.emit(f"  {pkg_import} — present")
                    continue
                self.status.emit(f"Installing {pkg_import}…")
                self.progress.emit(0, 0)
                self.log.emit(
                    f"  Installing {pkg} (pre-built wheel, may take a few minutes)…"
                )
                try:
                    self._run_logged(
                        str(comfy_py), "-m", "pip", "install",
                        pkg,
                        "--prefer-binary",
                        "--no-build-isolation",
                        "--quiet", "--no-warn-script-location",
                        timeout=300,
                    )
                    self.log.emit(f"  {pkg_import} installed.")
                except Exception as e:
                    self.log.emit(
                        f"  WARN {pkg_import}: {str(e)[:120]}"
                        " — skipping; slower fallback will be used"
                    )
        else:
            self.log.emit("  comfyui_extra_requirements.txt not found — skipping extras")

        # ── pytorch-triton-windows ────────────────────────────────────────────
        # triton (Linux) and pytorch-triton-windows are both in _PIP_SKIP so
        # node requirements.txt never triggers a doomed source build.  We install
        # the Windows port here instead, from the PyTorch whl channel that matches
        # the installed CUDA version.  Only needed in CUDA mode.
        if mode == "cuda":
            triton_probe = subprocess.run(
                [str(comfy_py), "-c", "import triton"],
                capture_output=True, creationflags=_NO_WINDOW,
            )
            if triton_probe.returncode != 0:
                # Derive the CUDA channel tag from the installed torch build
                # e.g. torch.version.cuda == "13.0"  →  "cu130"
                cuda_r = subprocess.run(
                    [str(comfy_py), "-c",
                     "import torch; c=torch.version.cuda; "
                     "print('cu' + c.replace('.', '') if c else 'cpu')"],
                    capture_output=True, text=True, creationflags=_NO_WINDOW,
                )
                cuda_tag   = cuda_r.stdout.strip() if cuda_r.returncode == 0 else "cu124"
                index_url  = f"https://download.pytorch.org/whl/{cuda_tag}"
                self.log.emit(f"  Installing pytorch-triton-windows ({cuda_tag})…")
                self.status.emit("Installing triton (Windows port)…")
                self.progress.emit(0, 0)
                try:
                    self._run_logged(
                        str(comfy_py), "-m", "pip", "install",
                        "pytorch-triton-windows",
                        "--index-url", index_url,
                        "--prefer-binary",
                        "--quiet", "--no-warn-script-location",
                        timeout=300,
                    )
                    self.log.emit("  pytorch-triton-windows installed.")
                except Exception as e:
                    self.log.emit(
                        f"  WARN triton: {str(e)[:120]}"
                        " — some nodes requiring triton may be slower or unavailable"
                    )
            else:
                self.log.emit("  triton — present")

        # ── Persist mode marker ───────────────────────────────────────────────
        if not marker.exists():
            try:
                marker.write_text(mode)
            except OSError:
                pass

    def _install_node_wheels(self, node_dir: Path, comfy_py: Path,
                             torch_ver: str, py_tag: str) -> None:
        """Install pre-built .whl files from node_dir/wheels/{OS}/{TorchVersion}/.

        Works without any 'wheels_windows' key in custom_nodes.json — it
        discovers the right folder purely from the filesystem.

        Folder-name convention used by Trellis2 / FaithContouring / GGUF:
          Torch270  → torch 2.7.x
          Torch280  → torch 2.8.x
          Torch2100 → torch 2.10.x
        (strip 'Torch', drop the trailing patch '0', first digit = major,
         remaining digits = minor)

        Also scans immediate subdirectories (handles the 'CUDA 13.1/' folder
        inside Trellis2/wheels/Windows/Torch2100/).

        A marker file prevents re-running on every launch.
        """
        os_name  = "Windows" if sys.platform == "win32" else "Linux"
        whl_plat = "win_amd64" if sys.platform == "win32" else "linux_x86_64"
        wheels_root = node_dir / "wheels" / os_name
        if not wheels_root.is_dir():
            return

        # Parse installed torch major.minor
        try:
            p = torch_ver.split(".")
            installed = (int(p[0]), int(p[1]))
        except (ValueError, IndexError):
            self.log.emit(f"    WARN wheels: bad torch version '{torch_ver}'")
            return

        def _folder_ver(name: str) -> tuple[int, int] | None:
            """'Torch270' → (2,7), 'Torch2100' → (2,10), else None."""
            if not name.startswith("Torch") or len(name) < 7:
                return None
            try:
                digits = name[5:-1]  # strip 'Torch' prefix and trailing patch '0'
                return (int(digits[0]), int(digits[1:]))
            except (ValueError, IndexError):
                return None

        versioned = [
            (v, d) for d in wheels_root.iterdir()
            if d.is_dir() and (v := _folder_ver(d.name)) is not None
        ]
        if not versioned:
            return

        # Exact match; otherwise use the nearest lower version folder
        exact = [d for v, d in versioned if v == installed]
        if exact:
            target_dir = exact[0]
        else:
            lower = sorted(((v, d) for v, d in versioned if v <= installed),
                           key=lambda x: x[0])
            if not lower:
                self.log.emit(
                    f"    WARN {node_dir.name}: no wheel folder for"
                    f" torch {torch_ver} (available:"
                    f" {[d.name for _, d in versioned]})"
                )
                return
            target_dir = lower[-1][1]

        # Marker: skip if this torch+python combo was already installed
        marker_name = f".wheels_{py_tag}_torch{''.join(str(x) for x in installed)}"
        if (node_dir / marker_name).exists():
            return

        # Collect wheels from target_dir and its immediate subdirectories
        whl_glob = f"*-{py_tag}-{py_tag}-{whl_plat}.whl"
        wheels: list[Path] = list(target_dir.glob(whl_glob))
        for sub in target_dir.iterdir():
            if sub.is_dir():
                wheels.extend(sub.glob(whl_glob))

        if not wheels:
            self.log.emit(
                f"    WARN {node_dir.name}: no {py_tag} wheels"
                f" in {target_dir.name}"
            )
            return

        self.log.emit(
            f"    {node_dir.name}: installing {len(wheels)} wheel(s)"
            f" from {target_dir.name}…"
        )
        all_ok = True
        for whl in sorted(wheels):
            try:
                self._run_logged(
                    str(comfy_py), "-m", "pip", "install", str(whl),
                    "--quiet", "--no-warn-script-location", timeout=120,
                )
            except Exception as e:
                self.log.emit(f"    WARN {whl.stem}: {str(e)[:80]}")
                all_ok = False

        if all_ok:
            try:
                (node_dir / marker_name).touch()
            except OSError:
                pass

    # ── model downloads ──────────────────────────────────────────────────────
    #
    # Downloads run concurrently because these are ~9 GB of independent files
    # from one host, and a single stream leaves most of a studio connection
    # idle — the bottleneck is per-connection throughput, not bandwidth. What
    # that costs is per-file progress: with N files in flight at once, "42% of
    # shape_dec.safetensors" describes nothing the user can act on. So progress
    # is aggregate — bytes and files across the whole set — which is also the
    # number someone waiting actually wants.

    _DL_JOBS_DEFAULT = 4

    def _download_stream(self, url: str, dest: Path, headers: dict,
                         on_bytes, on_size=None, sha256: str = "") -> None:
        """Stream url into dest via a .part file, renamed only on success.

        on_bytes(n) is called per chunk, on_size(n) once with Content-Length.

        When `sha256` is given the digest is computed from the same chunks on
        the way past — no second pass over a 1.4GB file — and checked before
        the rename, so a file that fails never appears at its final path and
        cannot be mistaken for a good one on the next run.
        """
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(url, headers=headers)
        digest = hashlib.sha256() if sha256 else None
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                if on_size is not None:
                    on_size(int(resp.headers.get("Content-Length", 0)))
                with open(tmp, "wb") as f:
                    while True:
                        # Every 256 KB, so Cancel is felt immediately rather than
                        # at the end of a multi-gigabyte file.
                        self._check_cancel()
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        if digest is not None:
                            digest.update(chunk)
                        on_bytes(len(chunk))
            if digest is not None:
                got = digest.hexdigest()
                if got != sha256.lower():
                    raise _ChecksumError(
                        f"expected {sha256[:12]}…, got {got[:12]}…")
            tmp.replace(dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _warn_if_gated(self, repo_id: str, gated) -> None:
        """Say what a gated repo needs *before* its files start refusing.

        HuggingFace has two kinds, and only one of them a token can satisfy:

          "auto"   — accept the terms once on the model page while signed in as
                     the account that owns HF_TOKEN, and downloads work at once.
          "manual" — the owner approves each request by hand. Nothing you can
                     put in .env changes that until they do; facebook/dinov3-*
                     is one of these.

        Both list their files to anyone, so the failure lands one step later as
        a 403 per file, which reads like a broken download rather than an
        access problem.
        """
        if not gated:
            return
        have_token = bool(os.environ.get("HF_TOKEN"))
        self.log.emit(f"    NOTE {repo_id} is a gated repo (gated={gated}).")
        if gated == "manual":
            self.log.emit(
                f"      Access is granted by hand: request it at "
                f"https://huggingface.co/{repo_id} and wait to be approved. "
                f"A token alone will not download this one.")
        else:
            self.log.emit(
                f"      Accept the licence at https://huggingface.co/{repo_id} "
                f"while signed in as the owner of HF_TOKEN.")
        if not have_token:
            self.log.emit(
                "      No HF_TOKEN is set — add it to .env, or every file here "
                "will fail with HTTP 403.")

    def _plan_downloads(self, missing: list, root: Path, hf_headers: dict):
        """Expand manifest entries into a flat list of individual file downloads.

        Snapshot repos are listed here, serially, because each is one cheap API
        call and knowing every file up front is what makes a single aggregate
        progress figure possible at all. Returns (file_jobs, git_clone_entries).
        """
        plain_headers = {"User-Agent": f"{APP_NAME}/{VERSION}"}
        jobs: list[dict] = []
        clones: list[dict] = []

        for m in missing:
            dest = root / m["path"]

            if "git_clone" in m:
                clones.append(m)
                continue

            if "hf_snapshot" in m:
                repo_id = m["hf_snapshot"]
                self.status.emit(f"Listing files in {repo_id}…")
                self.log.emit(f"  listing  {repo_id}")
                try:
                    # ?blobs=true so each file carries its size. Without it every
                    # snapshot file is an unknown, and the plan announces "23
                    # file(s) (~0.9 GB)" for a 16 GB download — the estimate only
                    # counting the entries whose size the manifest happens to
                    # know. The total self-corrects as Content-Length arrives,
                    # but by then someone has already decided how long to wait.
                    req = urllib.request.Request(
                        f"https://huggingface.co/api/models/{repo_id}?blobs=true",
                        headers=hf_headers)
                    with urllib.request.urlopen(req, timeout=30) as r:
                        meta = json.loads(r.read())
                    siblings = meta.get("siblings", [])
                except Exception as e:
                    # 401/403 on a public-looking repo means gated, and the
                    # generic message sends people to check their network.
                    # facebook/dinov3-* is gated=manual: access is requested on
                    # the model page and granted by hand.
                    code = getattr(e, "code", None)
                    if code in (401, 403):
                        why = ("the HF_TOKEN in use has not been granted access"
                               if HF_TOKEN else "no HF_TOKEN is set")
                        self.log.emit(
                            f"    ERROR {repo_id} refused the request ({code}) — "
                            f"it is a gated repository and {why}. Request access "
                            f"on https://huggingface.co/{repo_id} and put a token "
                            f"from that account in .env as HF_TOKEN. Skipping: "
                            f"nodes needing this model will fail at run time.")
                    else:
                        self.log.emit(f"    ERROR fetching repo metadata: {e}")
                    continue
                # Metadata stays public on a gated repo — only the file bodies
                # are refused. Without this the run lists every file, 403s on
                # each one, and "finishes" with the model missing.
                self._warn_if_gated(repo_id, meta.get("gated"))
                for sib in siblings:
                    rfilename = sib["rfilename"]
                    file_dest = dest / rfilename
                    if file_dest.exists():
                        continue
                    jobs.append({
                        "url": (f"https://huggingface.co/{repo_id}"
                                f"/resolve/main/{rfilename}"),
                        "dest": file_dest,
                        "headers": hf_headers,
                        "label": f"{Path(m['path']).name}/{rfilename}",
                        # From ?blobs=true above; lfs.size for the big weights,
                        # size for plain files. 0 only if the Hub omits both,
                        # in which case Content-Length corrects it on the fly.
                        "size": int((sib.get("lfs") or {}).get("size")
                                    or sib.get("size") or 0),
                        # Files of one repo share a fate: if the first is
                        # refused the rest will be too, so they are grouped and
                        # the group is abandoned as a whole.
                        "group": repo_id,
                    })
                continue

            # Only send the HF bearer token to huggingface.co URLs — never to
            # arbitrary third-party "url" entries.
            if "url" in m:
                url, headers = m["url"], plain_headers
            elif "hf_repo" in m:
                url = (f"https://huggingface.co/{m['hf_repo']}"
                       f"/resolve/main/{m['hf_file']}")
                headers = hf_headers
            else:
                self.log.emit(f"    SKIP {m['path']} — no download source")
                continue

            jobs.append({
                "url": url, "dest": dest, "headers": headers,
                "label": Path(m["path"]).name,
                "size": int(m.get("size_mb", 0)) * 1024 * 1024,
                # Absent for snapshot repos, whose per-file digests are not in
                # the manifest — those download unverified, as before.
                "sha256": m.get("sha256", ""),
                # Not needed by any bundled workflow. Missing is not a problem
                # to report as one — see _report_models.
                "optional": bool(m.get("optional")),
                # The repo when there is one, else the folder the file lands in.
                # Never the filename: that would make every file its own model,
                # so nothing could ever be abandoned as a unit and a refused
                # repo would still be asked once per file.
                "group": m.get("hf_repo") or _posix_parent(m["path"]),
            })

        return jobs, clones

    def _fetch_models(self, missing: list, root: Path, hf_headers: dict) -> None:
        jobs, clones = self._plan_downloads(missing, root, hf_headers)

        for m in clones:
            dest = root / m["path"]
            if not _has_git():
                self.log.emit("    ERROR: git not found — install Git for Windows and retry")
                continue
            if not _has_git_lfs():
                self.log.emit(
                    "    WARN: git-lfs not installed — large model weight files may "
                    "download as pointer stubs. Install git-lfs and re-run setup.")
            self.status.emit(f"Cloning {Path(m['path']).name}…")
            self.log.emit(f"    git clone {m['git_clone']}")
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                self._run_logged("git", "clone", m["git_clone"], str(dest), timeout=1800)
                self.log.emit(f"    cloned → {dest.name}/")
            except Exception as e:
                self.log.emit(f"    ERROR (git clone): {str(e)[:120]}")

        if not jobs:
            return

        try:
            workers = int(os.environ.get("AIGENESIS_DL_JOBS",
                                         self._DL_JOBS_DEFAULT))
        except ValueError:
            workers = self._DL_JOBS_DEFAULT
        workers = max(1, min(8, workers))

        n_files = len(jobs)
        gb = sum(j["size"] for j in jobs) / 1e9
        self.log.emit(f"  {n_files} file(s) to download"
                      f"{f' (~{gb:.1f} GB)' if gb else ''}"
                      f" — {workers} at a time")

        lock = threading.Lock()
        state = {"bytes": 0, "total": sum(j["size"] for j in jobs),
                 "files": 0, "last": 0.0}

        def _tick(delta: int = 0, size_fix: int = 0, finished: bool = False):
            """Fold one thread's update in; return a snapshot worth emitting.

            Returns None when throttled — signals fire per 256KB chunk across
            every worker, which is thousands a second into the GUI thread.
            """
            with lock:
                state["bytes"] += delta
                state["total"] += size_fix
                if finished:
                    state["files"] += 1
                now = time.monotonic()
                if not finished and now - state["last"] < 0.3:
                    return None
                state["last"] = now
                return state["bytes"], max(state["total"], 1), state["files"]

        def _emit(snap) -> None:
            if snap is None:
                return
            done_bytes, total_bytes, done_files = snap
            self.progress.emit(done_bytes, total_bytes)
            if total_bytes >= 1024 ** 3:
                size = (f"{done_bytes / 1024 ** 3:.1f} / "
                        f"{total_bytes / 1024 ** 3:.1f} GB")
            else:
                size = (f"{done_bytes // 1024 ** 2} / "
                        f"{total_bytes // 1024 ** 2} MB")
            self.status.emit(
                f"Downloading models — {done_files}/{n_files} files, {size}")

        # One model being unavailable must not cost the others. A repo whose
        # first file is refused is abandoned whole — every other file in it
        # would fail identically, and six 403s say nothing the first did not.
        given_up: dict[str, str] = {}      # group -> why

        def _one(job: dict) -> None:
            group = job.get("group", "")
            estimate = {"size": job["size"]}

            with lock:
                why = given_up.get(group)
            if why:
                _emit(_tick(finished=True))
                return

            def on_size(real: int) -> None:
                # Swap the manifest's estimate for the server's real length, so
                # the total stops drifting as snapshot files (size 0) start.
                if real:
                    _emit(_tick(size_fix=real - estimate["size"]))
                    estimate["size"] = real

            try:
                self._download_stream(job["url"], job["dest"], job["headers"],
                                      lambda k: _emit(_tick(k)), on_size,
                                      sha256=job.get("sha256", ""))
                self.log.emit(f"    ✓ {job['label']}"
                              + ("  (sha256 ok)" if job.get("sha256") else ""))
            except _ChecksumError as e:
                # Deliberately not folded in with the network errors: this file
                # arrived intact and is the wrong file. Relaunching re-downloads
                # it and it will fail again — the source is what has to change.
                with lock:
                    given_up.setdefault(group, "failed (checksum mismatch)")
                self.log.emit(
                    f"    CORRUPT {job['label']} — {e}. Discarded. The source "
                    f"is serving different bytes than the manifest records; "
                    f"re-downloading will not fix it.")
            except Exception as e:
                code = getattr(e, "code", None)
                if code in (401, 403):
                    reason = ("no HF_TOKEN set" if not os.environ.get("HF_TOKEN")
                              else "this token has no access to it")
                    first = False
                    with lock:
                        if group not in given_up:
                            given_up[group] = f"denied ({reason})"
                            first = True
                    if first:
                        self.log.emit(
                            f"    DENIED {group} (HTTP {code}) — {reason}. "
                            f"Skipping the rest of this model and moving on.")
                else:
                    with lock:
                        given_up.setdefault(group, f"failed ({type(e).__name__})")
                    self.log.emit(f"    ERROR {job['label']}: {e}")
            _emit(_tick(finished=True))

        _emit((0, max(state["total"], 1), 0))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_one, jobs))

        self._report_models(jobs, clones, given_up, root)

    def _report_models(self, jobs: list, clones: list, given_up: dict,
                       root: Path) -> None:
        """Close the model step with what arrived and what did not.

        Written as a per-model summary rather than a file count because that is
        the unit anyone acts on: a workflow needs a whole model, and "6 files
        failed" does not say which one is missing or whether it matters.
        """
        by_group: dict[str, list] = {}
        for j in jobs:
            by_group.setdefault(j.get("group", ""), []).append(j)
        for m in clones:
            by_group.setdefault(m.get("git_clone", m["path"]), []).append(
                {"dest": root / m["path"], "group": m.get("git_clone", "")})

        if not by_group:
            return

        ok_groups, bad_groups, skipped = [], [], []
        self.log.emit("  ── models ─────────────────────────────────────────")
        for group, items in by_group.items():
            done = sum(1 for j in items if j["dest"].exists())
            total = len(items)
            why = given_up.get(group, "")
            # Optional only if nothing required lives in the group.
            optional = bool(items) and all(j.get("optional") for j in items)
            if done == total and not why:
                ok_groups.append(group)
                self.log.emit(f"    ✓ {group}  ({total} file(s))")
            elif optional:
                # Reported, but not as a failure: no bundled workflow asks for
                # it, so an install without it is complete, not broken. Saying
                # otherwise trains people to ignore the line that matters.
                skipped.append(group)
                # why already reads "denied (…)", so append it as its own clause
                # rather than wrapping it in a second set of brackets.
                self.log.emit(f"    · {group}  — optional, not installed"
                              + (f" — {why}" if why else ""))
            else:
                bad_groups.append(group)
                detail = why or "incomplete"
                self.log.emit(f"    ✗ {group}  — {detail}, {done}/{total} file(s)")
        self.log.emit("  ───────────────────────────────────────────────────")

        tail = (f" {len(skipped)} optional model(s) were not installed; nothing "
                f"in the bundled workflows uses them." if skipped else "")
        if bad_groups:
            self.log.emit(
                f"  {len(ok_groups)} model(s) ready, {len(bad_groups)} missing. "
                f"Setup continues — the app starts, but a workflow needing a "
                f"missing model will fail when it runs. Fix access and relaunch; "
                f"finished files are kept and only the gaps are fetched." + tail)
            self.status.emit(
                f"Models: {len(ok_groups)} ready, {len(bad_groups)} unavailable")
        elif ok_groups:
            # "downloaded", not "present": this report covers what this run
            # fetched, and models already on disk never reach it — a rerun that
            # had nothing to do used to announce "all 0 required model(s)
            # present", which reads like an empty install.
            #
            # Verified is counted, not assumed: snapshot repos carry no per-file
            # digests, so a run can download 22 files and check none of them.
            # Saying "downloaded and verified" there claims an assurance that
            # does not exist.
            done_jobs = [j for j in jobs if j["dest"].exists()]
            checked = sum(1 for j in done_jobs if j.get("sha256"))
            opt = sum(1 for g in ok_groups
                      if all(j.get("optional") for j in by_group.get(g, [])))
            req = len(ok_groups) - opt
            what = f"{req} required" + (f" + {opt} optional" if opt else "")
            how = (f"{checked} of {len(done_jobs)} file(s) checksum-verified"
                   if checked else "no checksums in the manifest for these")
            self.log.emit(f"  {what} model(s) downloaded — {how}." + tail)
            if skipped:
                self.status.emit(
                    f"Models: {len(ok_groups)} ready, {len(skipped)} optional skipped")
        else:
            # Only optional models were attempted, or none at all — everything
            # required was already on disk.
            self.log.emit("  nothing required was missing." + tail)
            self.status.emit("Models: up to date"
                             + (f", {len(skipped)} optional skipped" if skipped else ""))

    def _setup(self):
        from config import (COMFYUI_APP_DIR, COMFYUI_DIR, COMFYUI_PYTHON,
                            COMFYUI_CUSTOM_PATH, UNIRIG_DIR, HF_TOKEN)
        _hf_headers = {"User-Agent": f"{APP_NAME}/{VERSION}"}
        if HF_TOKEN:
            _hf_headers["Authorization"] = f"Bearer {HF_TOKEN}"

        # Bundled read-only data (json manifests) live in sys._MEIPASS when frozen
        _data_root = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else HERE

        if COMFYUI_CUSTOM_PATH:
            self.log.emit(f"  ComfyUI — external path: {COMFYUI_CUSTOM_PATH}")
            self.log.emit("  Setup skipped (read-only mode — not modifying external ComfyUI)")
        else:
            # ── 0a. Ensure ComfyUI portable is downloaded and extracted ───────
            self._ensure_comfyui_installed(COMFYUI_DIR)

            # ── 0a-ii. The dev files Triton compiles against ───────────────────
            # Outside _ensure_comfyui_installed on purpose: that returns early
            # when ComfyUI is already there, and the installs already in the
            # field are exactly the ones missing these.
            self._ensure_python_dev_files(COMFYUI_DIR)

            # ── 0b. GPU detection + torch configuration (runs once) ───────────
            self._setup_comfyui_torch(COMFYUI_DIR, COMFYUI_PYTHON)

        # ── 1. Custom nodes ───────────────────────────────────────────────────
        manifest = _data_root / "custom_nodes.json"
        if manifest.exists() and _has_git() and not COMFYUI_CUSTOM_PATH:
            nodes = json.loads(manifest.read_text())
            nodes_dir = COMFYUI_APP_DIR / "custom_nodes"
            nodes_dir.mkdir(parents=True, exist_ok=True)
            missing = [n for n in nodes if not (nodes_dir / n["name"]).exists()]
            total = len(missing)

            # Detect torch version once — needed for nodes with wheels_windows
            _torch_ver: str | None = None
            _py_tag: str | None = None

            def _get_torch_info() -> tuple[str, str]:
                """Version of torch inside python_embeded, and its cp tag.

                Two things this has to be careful about, both learned from a
                cold install that logged "bad torch version ''" four times and
                silently skipped every bundled wheel:

                -E -s: we are a frozen app spawning a *different* interpreter.
                Whatever PYTHONHOME / PYTHONPATH our own bootloader leaves in
                the environment would point that interpreter at the wrong
                stdlib, so the probe fails for a reason that has nothing to do
                with torch. The pip calls already pass -s for the same reason.

                A failure is not cached. The result used to be memoised on
                first use even when it was empty, so one transient failure —
                the probe running while a node's requirements were mid-upgrade
                of numpy, say — poisoned every later lookup in the run.
                """
                nonlocal _torch_ver, _py_tag
                if _torch_ver:
                    return _torch_ver, _py_tag
                try:
                    r = subprocess.run(
                        [str(COMFYUI_PYTHON), "-E", "-s", "-c",
                         "import torch,sys; print(torch.__version__.split('+')[0]); "
                         "print(f'cp{sys.version_info.major}{sys.version_info.minor}')"],
                        capture_output=True, text=True, creationflags=_NO_WINDOW,
                        timeout=120,
                    )
                except (OSError, subprocess.TimeoutExpired) as e:
                    self.log.emit(f"    WARN torch probe: {type(e).__name__}")
                    return "", "cp313"
                lines = r.stdout.strip().splitlines() if r.stdout else []
                if r.returncode == 0 and lines:
                    _torch_ver = lines[0]
                    _py_tag    = lines[1] if len(lines) > 1 else "cp313"
                    return _torch_ver, _py_tag
                # Say why, rather than leaving "bad torch version ''" as the
                # only trace of an import that never worked.
                detail = (r.stderr or r.stdout or "").strip().splitlines()
                self.log.emit("    WARN torch probe failed "
                              f"(exit {r.returncode}): "
                              f"{detail[-1][:110] if detail else 'no output'}")
                return "", "cp313"

            for i, node in enumerate(missing, 1):
                self.status.emit(f"Installing custom nodes  ({i}/{total})  —  {node['name']}")
                self.log.emit(f"  clone  {node['name']}")
                self.progress.emit(i, total)
                dest = nodes_dir / node["name"]
                try:
                    _run("git", "clone", "--depth", "1", node["url"], str(dest))
                    if node.get("commit"):
                        subprocess.run(
                            ["git", "-C", str(dest), "fetch", "--depth=1",
                             "origin", node["commit"]],
                            capture_output=True, creationflags=_NO_WINDOW)
                        subprocess.run(
                            ["git", "-C", str(dest), "checkout", node["commit"]],
                            capture_output=True, creationflags=_NO_WINDOW)
                except Exception as e:
                    self.log.emit(f"    WARN clone: {e}")
                    continue

                # Install requirements.txt into python_embeded
                self._install_node_requirements(dest)

                # Install bundled platform wheels (auto-discovered from wheels/{OS}/)
                if COMFYUI_PYTHON.exists():
                    _tv, _pt = _get_torch_info()
                    self._install_node_wheels(dest, COMFYUI_PYTHON, _tv, _pt)

                # Install extra pip packages (e.g. pytorch-triton-windows for Trellis2)
                for pkg in node.get("extra_pip", []):
                    chk = subprocess.run(
                        [str(COMFYUI_PYTHON), "-c", f"import {pkg.replace('-','_').split('==')[0]}"],
                        capture_output=True, creationflags=_NO_WINDOW,
                    )
                    if chk.returncode != 0:
                        self.log.emit(f"    pip install {pkg}…")
                        try:
                            self._run_logged(
                                str(COMFYUI_PYTHON), "-m", "pip", "install", pkg,
                                "--quiet", "--no-warn-script-location", timeout=300,
                            )
                        except Exception as e:
                            self.log.emit(f"    WARN {pkg}: {str(e)[:80]}")

            if not missing:
                self.log.emit("  custom nodes — all present")

            # Repair pass over nodes that were already on disk. Cloning is not
            # the only way a node ends up present-but-unusable: a requirements
            # install that failed (an unreadable pip cache, a package pulled
            # from PyPI, a dropped connection) used to be permanent, because the
            # next run saw the folder and moved on. The marker distinguishes
            # "installed" from "merely cloned", so relaunching now fixes it.
            present = [n for n in nodes if (nodes_dir / n["name"]).is_dir()]
            unfinished = [n for n in present
                          if (nodes_dir / n["name"] / "requirements.txt").exists()
                          and not (nodes_dir / n["name"] / self._REQ_MARKER).exists()]
            if unfinished and COMFYUI_PYTHON.exists():
                self.log.emit(f"  {len(unfinished)} node(s) missing their "
                              f"dependencies — installing")
                for i, node in enumerate(unfinished, 1):
                    self.status.emit(f"Installing node dependencies  "
                                     f"({i}/{len(unfinished)})  —  {node['name']}")
                    self.log.emit(f"  deps   {node['name']}")
                    self._install_node_requirements(nodes_dir / node["name"])

            # Ensure wheels are installed for nodes that were already present on
            # a previous run (marker makes this near-instant when up to date).
            if COMFYUI_PYTHON.exists():
                _tv, _pt = _get_torch_info()
                for node in nodes:
                    node_dest = nodes_dir / node["name"]
                    if node_dest.is_dir() and (node_dest / "wheels").is_dir():
                        self._install_node_wheels(node_dest, COMFYUI_PYTHON, _tv, _pt)

        # ── 2. Models ─────────────────────────────────────────────────────────
        models_manifest = _data_root / "models_manifest.json"
        if models_manifest.exists() and not COMFYUI_CUSTOM_PATH:
            data = json.loads(models_manifest.read_text())
            models = data.get("models", [])
            def _model_present(m: dict) -> bool:
                p = COMFYUI_APP_DIR / m["path"]
                if "hf_snapshot" in m or "git_clone" in m:
                    # directory must exist and contain at least one file
                    return p.is_dir() and any(p.iterdir())
                return p.exists()

            missing = [m for m in models if not _model_present(m)]
            if not missing:
                self.log.emit("  models — all present")
            else:
                self._fetch_models(missing, COMFYUI_APP_DIR, _hf_headers)

        # ── 3. UniRig venv ────────────────────────────────────────────────────
        if UNIRIG_DIR.is_dir():
            venv = UNIRIG_DIR / "venv"
            py_win = venv / "Scripts" / "python.exe"
            py_lin = venv / "bin" / "python"
            if not py_win.exists() and not py_lin.exists():
                self.status.emit("Setting up UniRig Python environment…")
                self.progress.emit(0, 0)
                _log_to_file("=== UniRig venv setup ===")
                try:
                    base_py = _find_system_python()
                    if not base_py and getattr(sys, "frozen", False):
                        comfyui_py = HERE / "comfyui" / "python_embeded" / "python.exe"
                        if comfyui_py.exists():
                            base_py = str(comfyui_py)
                    if not base_py:
                        self.log.emit("  WARN: no suitable Python for UniRig venv — skipping")
                        _log_to_file("WARN: no suitable Python found")
                    else:
                        _log_to_file(f"Using Python: {base_py}")
                        self.log.emit(f"  using Python: {base_py}")

                        # --without-pip skips pip bootstrap which hangs on some setups;
                        # ensurepip installs pip from the bundled wheel (no network needed).
                        self.log.emit("  creating venv (--without-pip)…")
                        self._run_logged(base_py, "-m", "venv", "--without-pip",
                                         str(venv), timeout=60)

                        if sys.platform == "win32":
                            venv_py = str(venv / "Scripts" / "python.exe")
                        else:
                            venv_py = str(venv / "bin" / "python")

                        self.log.emit("  bootstrapping pip…")
                        self._run_logged(venv_py, "-m", "ensurepip", "--upgrade",
                                         timeout=60)

                        self.log.emit("  installing server deps…")
                        self._run_logged(venv_py, "-m", "pip", "install", "fastapi",
                                         "uvicorn[standard]", "python-multipart",
                                         timeout=180)
                        req_file = UNIRIG_DIR / "requirements.txt"
                        if req_file.exists():
                            self.log.emit("  installing UniRig requirements…")
                            # flash_attn extracts deeply-nested C++ sources that
                            # exceed Windows MAX_PATH (260 chars) when TEMP is long.
                            # Use a short TEMP to keep extracted paths under the limit.
                            short_tmp = Path("C:/T")
                            short_tmp.mkdir(exist_ok=True)
                            pip_env = os.environ.copy()
                            pip_env["TEMP"] = str(short_tmp)
                            pip_env["TMP"]  = str(short_tmp)
                            self._run_logged(venv_py, "-m", "pip", "install",
                                             "-r", str(req_file),
                                             cwd=str(UNIRIG_DIR), timeout=600,
                                             env=pip_env)
                except (TimeoutError, subprocess.CalledProcessError) as e:
                    msg = f"UniRig venv setup failed: {e}"
                    self.log.emit(f"  WARN: {msg}")
                    _log_to_file(f"ERROR: {msg}")
                except Exception as e:
                    self.log.emit(f"  WARN UniRig venv: {e}")
                    _log_to_file(f"ERROR: {traceback.format_exc()}")
            else:
                self.log.emit("  UniRig venv — present")

        self.status.emit("Setup complete — launching…")
        self.progress.emit(1, 1)


# ── launcher window ────────────────────────────────────────────────────────────

class LauncherWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} {VERSION_LABEL}")
        self.setMinimumWidth(520)
        self.setWindowFlags(Qt.WindowType.Window |
                            Qt.WindowType.WindowTitleHint |
                            Qt.WindowType.CustomizeWindowHint)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 20)
        layout.setSpacing(12)

        title = QLabel(APP_NAME)
        title.setFont(QFont("Segoe UI", 16, QFont.Weight.Bold))
        title.setStyleSheet("color:#c0c4d8;")
        layout.addWidget(title)

        ver = QLabel(VERSION_LABEL)
        ver.setStyleSheet("color:#7080a8;font-size:10px;")
        layout.addWidget(ver)

        self._status = QLabel("Checking installation…")
        self._status.setStyleSheet("color:#7080a8;font-size:11px;")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        self._bar = QProgressBar()
        self._bar.setRange(0, 100)
        self._bar.setValue(0)
        self._bar.setTextVisible(False)
        self._bar.setFixedHeight(6)
        self._bar.setStyleSheet(
            "QProgressBar{background:#1a1f35;border-radius:3px;}"
            "QProgressBar::chunk{background:#3b6abf;border-radius:3px;}")
        layout.addWidget(self._bar)

        self._log = QPlainTextEdit()
        self._log.setReadOnly(True)
        self._log.setFixedHeight(180)
        self._log.setStyleSheet(
            "background:#0d1020;color:#505878;font-size:9px;"
            "font-family:Consolas,monospace;border:none;")
        layout.addWidget(self._log)

        self._skip_btn = QPushButton("Skip setup and launch")
        self._skip_btn.setStyleSheet(
            "QPushButton{background:transparent;color:#3b6abf;"
            "font-size:10px;border:none;text-decoration:underline;}"
            "QPushButton:hover{color:#60a5fa;}")
        self._skip_btn.clicked.connect(self._launch_app)
        layout.addWidget(self._skip_btn, alignment=Qt.AlignmentFlag.AlignRight)

        self._worker = SetupWorker()
        self._worker.status.connect(self._status.setText)
        self._worker.log.connect(self._log.appendPlainText)
        self._worker.log.connect(_log_to_file)
        self._worker.progress.connect(self._on_progress)
        self._worker.done.connect(
            self._finish_setup_only if SETUP_ONLY else self._launch_app)
        self._worker.failed.connect(self._on_failed)
        self._worker.cancelled.connect(self._on_cancelled)
        # "Skip" exists so someone waiting on a download can get to the app. Under
        # the installer there is no app to skip to yet, so the useful button is the
        # one that stops a 23 GB download you did not mean to start.
        if SETUP_ONLY:
            self._skip_btn.setText("Cancel install")
            self._skip_btn.clicked.disconnect()
            self._skip_btn.clicked.connect(self._cancel_setup)
        self._worker.start()

    def _on_progress(self, current: int, total: int):
        if total <= 0:
            self._bar.setRange(0, 0)
        elif total <= 100:
            self._bar.setRange(0, total)
            self._bar.setValue(current)
        else:
            pct = int(current * 100 / total)
            self._bar.setRange(0, 100)
            self._bar.setValue(pct)

    def _cancel_setup(self):
        """Ask the worker to stop. It notices inside the download chunk loop or
        the subprocess poll, so this is felt in under a second either way."""
        self._skip_btn.setEnabled(False)
        self._skip_btn.setText("Cancelling…")
        self._status.setText("Cancelling — stopping the current step…")
        self._worker.requestInterruption()

    def _on_cancelled(self):
        """Cancelled cleanly. Exit 2 so it is distinguishable from success and
        from failure, and say plainly that nothing is broken: the application is
        installed, only the engine is not, and launching it will offer setup
        again."""
        self._worker.quit()
        self._status.setText(
            "Setup cancelled — the engine was not installed. "
            "Launch AIGenesis to set it up later.")
        self._bar.setRange(0, 1)
        self._bar.setValue(0)
        _log_to_file("setup-only: cancelled, exiting 2")
        QTimer.singleShot(2500, lambda: QApplication.instance().exit(2))

    def closeEvent(self, event):
        """Closing the window mid-setup is a cancel, not a success.

        Without this the process would exit 0 with the download abandoned, and
        the installer — which is waiting on exactly that exit — would report the
        engine installed."""
        if SETUP_ONLY and self._worker.isRunning():
            event.ignore()
            self._cancel_setup()
            return
        super().closeEvent(event)

    def _finish_setup_only(self):
        """Setup is done and nothing should launch — the installer is waiting."""
        self._worker.quit()
        self._status.setText("ComfyUI setup complete.")
        self._bar.setRange(0, 1)
        self._bar.setValue(1)
        _log_to_file("setup-only: complete, exiting 0")
        QTimer.singleShot(1200, lambda: QApplication.instance().exit(0))

    def _on_failed(self, tb: str):
        self._status.setText("Setup encountered errors — check log")
        self._log.appendPlainText(tb)
        self._bar.setRange(0, 1)
        self._bar.setValue(0)
        if SETUP_ONLY:
            # Non-zero so Setup can say the engine did not install, rather than
            # the wizard finishing green over a failed download.
            _log_to_file("setup-only: failed, exiting 1")
            QTimer.singleShot(2500, lambda: QApplication.instance().exit(1))
            return
        self._skip_btn.setText("Launch anyway")

    def _launch_app(self):
        self._worker.quit()
        self._status.setText("Loading application…")
        self._bar.setRange(0, 0)
        self._launch_thread = _LaunchWorker()
        self._launch_thread.step.connect(self._status.setText)
        self._launch_thread.imports_ready.connect(self._on_imports_ready)
        self._launch_thread.failed.connect(self._on_failed)
        self._launch_thread.start()

    def _on_imports_ready(self) -> None:
        # Runs on the main GUI thread — safe to construct QtWebEngine widgets here
        try:
            self._status.setText("Initialising…")
            _log_to_file("MainWindow() on GUI thread")
            from ui.main_window import MainWindow
            self._main = MainWindow()
            _log_to_file("MainWindow ready")
            stop_services = getattr(self._launch_thread, "_stop_services", None)
            if stop_services:
                QApplication.instance().aboutToQuit.connect(stop_services)
            self.close()
            self._main.show()
        except BaseException:
            tb = traceback.format_exc()
            _log_to_file(f"LAUNCH ERROR:\n{tb}")
            _write_crash_log(tb)
            self._on_failed(tb)


class _LaunchWorker(QThread):
    step   = Signal(str)
    # imports done — main thread must call MainWindow() from here
    imports_ready = Signal()
    failed = Signal(str)

    def run(self) -> None:
        try:
            _log_to_file("=== launch sequence ===")
            self.step.emit("Starting services…")
            from services.service_manager import start_services, stop_services
            _log_to_file("start_services()")
            start_services()
            _log_to_file("services started")
            self._stop_services = stop_services
            # All UI/WebEngine imports must happen on the main GUI thread
            _log_to_file("handing off to GUI thread")
            self.imports_ready.emit()
        except BaseException:
            tb = traceback.format_exc()
            _log_to_file(f"LAUNCH ERROR:\n{tb}")
            _write_crash_log(tb)
            self.failed.emit(tb)


# ── entry point ────────────────────────────────────────────────────────────────

# Must run before QApplication regardless of how the module is loaded.
# In a PyInstaller frozen exe the entry script may not always see
# __name__ == "__main__", so call this unconditionally at import time.
from PySide6.QtWebEngineQuick import QtWebEngineQuick
QtWebEngineQuick.initialize()

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(VERSION)
    app.setOrganizationName("Mihira Studios")

    # Bundled data files live in sys._MEIPASS (_internal/) when frozen,
    # next to this script in dev mode.
    _data_root = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else HERE
    qss = _data_root / "styles" / "dark.qss"
    if qss.exists():
        app.setStyleSheet(qss.read_text())

    win = LauncherWindow()
    win.show()
    sys.exit(app.exec())
