"""Lifecycle manager for bundled ComfyUI and UniRig services.

Activated when the app is launched from a bundle that has sibling comfyui/
and unirig/ directories (created by bundle.py).  Sets COMFYUI_URL and
UNIRIG_URL in os.environ so the node widgets connect to them automatically.
"""
from __future__ import annotations
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from services import comfy_server

# Prefer an explicit BUNDLE_ROOT env var (set by launch.bat / launch.sh).
# Fall back to inferring it as the parent of the app/ directory.
_env_root = os.environ.get("BUNDLE_ROOT")
BUNDLE_ROOT = Path(_env_root).resolve() if _env_root else Path(__file__).parent.parent.parent

# COMFYUI_CUSTOM_PATH lets users point at any existing portable ComfyUI installation.
# When set the launcher skips all setup; service_manager just starts it.
_custom_comfyui = os.environ.get("COMFYUI_CUSTOM_PATH", "")
COMFYUI_DIR = Path(_custom_comfyui) if _custom_comfyui else BUNDLE_ROOT / "comfyui"
UNIRIG_DIR  = BUNDLE_ROOT / "unirig"
TRELLIS_MAC_DIR = BUNDLE_ROOT / "trellis-mac"

_procs: list[subprocess.Popen] = []
_job = None                     # Windows job object holding the spawned services
_CREATE_NO_WIN = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def is_bundled() -> bool:
    comfy_ok  = (COMFYUI_DIR / "ComfyUI" / "main.py").exists()
    unirig_ok = (UNIRIG_DIR  / "run.py").exists()
    return comfy_ok or unirig_ok


def _find_trellis_mac_python() -> Path | None:
    """The venv python trellis-mac's own setup.sh creates, or None.

    Mac-only in practice — setup.py's Darwin branch is the only thing that
    creates TRELLIS_MAC_DIR, so this is a no-op everywhere else.
    """
    got = TRELLIS_MAC_DIR / ".venv" / "bin" / "python"
    return got if got.exists() else None


def _find_unirig_python() -> Path | None:
    candidates: list[Path] = [
        UNIRIG_DIR / "venv"  / "Scripts" / "python.exe",
        UNIRIG_DIR / "venv"  / "bin"     / "python",
        UNIRIG_DIR / ".venv" / "Scripts" / "python.exe",
        UNIRIG_DIR / ".venv" / "bin"     / "python",
    ]
    for base in ("miniconda3", "anaconda3", "miniforge3"):
        home = Path.home()
        candidates += [
            home / base / "envs" / "UniRig" / "Scripts" / "python.exe",
            home / base / "envs" / "UniRig" / "bin"     / "python",
        ]
    for p in candidates:
        if p.exists():
            return p
    return None


def _kill_with_parent(proc: subprocess.Popen) -> None:
    """Tie a service's lifetime to ours so it cannot outlive the app (Windows).

    stop_services() only runs on a clean exit; a crash or taskkill leaves ComfyUI
    running and holding VRAM, and a later run then talks to that stale server
    instead of a fresh one. A job object with KILL_ON_JOB_CLOSE makes Windows
    reap the service when our process goes away, however it goes away.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                        ("PerJobUserTimeLimit",     wintypes.LARGE_INTEGER),
                        ("LimitFlags",              wintypes.DWORD),
                        ("MinimumWorkingSetSize",   ctypes.c_size_t),
                        ("MaximumWorkingSetSize",   ctypes.c_size_t),
                        ("ActiveProcessLimit",      wintypes.DWORD),
                        ("Affinity",                ctypes.c_size_t),
                        ("PriorityClass",           wintypes.DWORD),
                        ("SchedulingClass",          wintypes.DWORD)]

        class _IO(ctypes.Structure):
            _fields_ = [("ReadOperationCount",  ctypes.c_ulonglong),
                        ("WriteOperationCount", ctypes.c_ulonglong),
                        ("OtherOperationCount", ctypes.c_ulonglong),
                        ("ReadTransferCount",   ctypes.c_ulonglong),
                        ("WriteTransferCount",  ctypes.c_ulonglong),
                        ("OtherTransferCount",  ctypes.c_ulonglong)]

        class _EXT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", _BASIC),
                        ("IoInfo",                _IO),
                        ("ProcessMemoryLimit",    ctypes.c_size_t),
                        ("JobMemoryLimit",        ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed",     ctypes.c_size_t)]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        JobObjectExtendedLimitInformation  = 9
        PROCESS_SET_QUOTA, PROCESS_TERMINATE = 0x0100, 0x0001

        global _job
        if _job is None:
            job = k32.CreateJobObjectW(None, None)
            if not job:
                return
            info = _EXT()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(
                job, JobObjectExtendedLimitInformation,
                ctypes.byref(info), ctypes.sizeof(info),
            ):
                k32.CloseHandle(job)
                return
            _job = job                 # held for our lifetime; closing it kills the jobs

        handle = k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, proc.pid)
        if not handle:
            return
        try:
            k32.AssignProcessToJobObject(_job, handle)
        finally:
            k32.CloseHandle(handle)
    except Exception as exc:
        # Non-fatal: without the job object we simply fall back to stop_services().
        print(f"[services] WARN: could not tie service to app lifetime: {exc}",
              file=sys.stderr)


def _echo_log(log_path: Path, prefix: str, proc: subprocess.Popen) -> None:
    """Daemon thread: echo a service's log file to our terminal with a prefix.

    Tails the log file rather than a pipe from the child. The child owns its own
    handle on that file, so nothing this thread does — dying, blocking, a console
    that cannot encode a line — can affect the child's stdout.
    """
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as lf:
            while True:
                line = lf.readline()
                if line:
                    try:
                        sys.stderr.write(f"{prefix} {line}")
                        sys.stderr.flush()
                    except Exception:
                        return          # no usable console (frozen build) — stop
                elif proc.poll() is not None:
                    return              # service exited and log fully drained
                else:
                    time.sleep(0.2)
    except Exception:
        pass


def _spawn(args: list[str], cwd: str,
           log_path: Path | None = None,
           prefix: str = "[service]",
           env: dict | None = None) -> subprocess.Popen | None:
    """Start a long-lived service, with its output redirected to a log file."""
    # Force UTF-8 on the child's stdout. Otherwise a redirected stdout defaults to
    # the ANSI codepage (cp1252 here) and the first non-Latin-1 character a node
    # prints (e.g. '❌') raises UnicodeEncodeError inside the child — which has
    # already broken ComfyUI's custom-node loading. Also keeps log text readable.
    child_env = dict(env if env is not None else os.environ)
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["PYTHONUTF8"] = "1"

    # Hand the child a real file handle instead of a pipe. With stdout=PIPE the
    # service's stdout only works for as long as we stay alive to drain it: if the
    # app exits without stop_services() (a crash, a taskkill) the service is
    # orphaned, its pipe loses its reader, and every subsequent write raises
    # OSError EINVAL. ComfyUI surfaces that as a failure of whatever node printed
    # next — e.g. "Trellis2LoadModel failed (OSError) [Errno 22]" from a plain
    # print(). A file handle the child owns has no such dependency on us.
    log_handle = None
    if log_path:
        try:
            log_handle = open(log_path, "wb")
        except OSError:
            log_handle = None
    try:
        proc = subprocess.Popen(
            args, cwd=cwd,
            stdout=log_handle if log_handle else subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            creationflags=_CREATE_NO_WIN,
            env=child_env,
        )
    except OSError as exc:
        print(f"[services] spawn failed — {args[0]}: {exc}", file=sys.stderr)
        return None
    finally:
        if log_handle:
            log_handle.close()   # the child inherited its own handle
    _kill_with_parent(proc)
    if log_path:
        threading.Thread(
            target=_echo_log,
            args=(log_path, prefix, proc),
            daemon=True,
            name=f"{prefix.strip('[]')}-log",
        ).start()
    return proc


def start_services() -> None:
    """Launch ComfyUI and UniRig server as background processes (non-blocking)."""
    if not is_bundled():
        return

    # The command, the environment and the network-mode patch all live in
    # comfy_server now: the app's ComfyUI node starts the same server, the CLI's
    # comfyui-serve starts it for the Blender addon, and the three had begun to
    # disagree about the flags. Spawning stays here, because tee-ing to a log file
    # and reaping the server with the app is this caller's business.
    comfy_install = comfy_server.install_at(COMFYUI_DIR)
    if comfy_install:
        comfy_args, comfy_cwd, comfy_env = comfy_server.launch(
            comfy_install, port=8188,
            say=lambda line: print(f"[services] {line}", file=sys.stderr))
        proc = _spawn(
            comfy_args,
            cwd=comfy_cwd,
            log_path=comfy_install.log_path,
            prefix="[comfyui]",
            env=comfy_env,
        )
        if proc:
            _procs.append(proc)
            # 127.0.0.1, not "localhost" — ComfyUI binds IPv4; "localhost" can
            # resolve to IPv6 ::1 first and stall the node's readiness probe.
            os.environ.setdefault("COMFYUI_URL", "http://127.0.0.1:8188")
            print(f"[services] ComfyUI started (pid {proc.pid})"
                  f" — log: {comfy_install.log_path}", file=sys.stderr)

    unirig_py  = _find_unirig_python()
    userver    = UNIRIG_DIR / "unirig_server.py"
    if unirig_py and userver.exists():
        log_path = UNIRIG_DIR / "unirig.log"
        proc = _spawn(
            [str(unirig_py), "-m", "uvicorn", "unirig_server:app",
             "--host", "127.0.0.1", "--port", "8765"],
            cwd=str(UNIRIG_DIR),
            log_path=log_path,
            prefix="[unirig]",
        )
        if proc:
            _procs.append(proc)
            os.environ.setdefault("UNIRIG_URL", "http://localhost:8765")
            print(f"[services] UniRig started (pid {proc.pid})"
                  f" — log: {log_path}", file=sys.stderr)

    # trellis-mac: same shape as UniRig above — its own venv, its own sidecar
    # server, port 8791 (distinct from ComfyUI's 8188 and UniRig's 8765).
    # Only ever present on a Mac install; setup.py's Darwin branch is the only
    # thing that creates TRELLIS_MAC_DIR and copies trellis_server.py into it.
    trellis_py = _find_trellis_mac_python()
    tserver    = TRELLIS_MAC_DIR / "trellis_server.py"
    if trellis_py and tserver.exists():
        log_path = TRELLIS_MAC_DIR / "trellis_server.log"
        proc = _spawn(
            [str(trellis_py), "-m", "uvicorn", "trellis_server:app",
             "--host", "127.0.0.1", "--port", "8791"],
            cwd=str(TRELLIS_MAC_DIR),
            log_path=log_path,
            prefix="[trellis-mac]",
        )
        if proc:
            _procs.append(proc)
            os.environ.setdefault("TRELLIS_MAC_URL", "http://127.0.0.1:8791")
            print(f"[services] trellis-mac started (pid {proc.pid})"
                  f" — log: {log_path}", file=sys.stderr)


def stop_services() -> None:
    """Terminate all managed service processes on app exit."""
    for proc in _procs:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    _procs.clear()
