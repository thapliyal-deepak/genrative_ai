"""Centralised crash logging.

Captures every class of failure and appends it (with a timestamp) to
crash.log next to the executable (frozen) or the project root (dev):

  1. Uncaught exceptions on the main thread        -> sys.excepthook
  2. Uncaught exceptions in worker/QThread bodies  -> threading.excepthook
  3. Native fatal faults (segfaults, access
     violations, C++ abort() from Qt — e.g.
     "QThread: Destroyed while thread is still
     running", or a mismatched native .pyd)        -> faulthandler

Only faulthandler can capture (3): those never raise a Python exception, so
sys.excepthook never sees them. This is the same mechanism that surfaces
"Windows fatal exception: code 0x…" lines.

install() is idempotent and must be called as early as possible in every
entry point (main.py, launcher.py) — before QApplication is created and
before any QThread is started.
"""
from __future__ import annotations

import faulthandler
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path


def _crash_log_path() -> Path:
    """Where the crash log goes.

    Beside the exe meant inside Program Files for every installed build, where
    the app runs unelevated and the open fails. Both writers here catch and
    ignore that — correctly, since a crash handler that raises is worse than one
    that stays quiet — so the file simply never appeared on the machines whose
    crashes it exists to explain. Per user now.
    """
    if getattr(sys, "frozen", False):
        from services.user_paths import local_root
        root = local_root()
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            return Path(sys.executable).parent / "crash.log"
        return root / "crash.log"
    return Path(__file__).parent / "crash.log"


_LOG_PATH = _crash_log_path()
_lock = threading.Lock()
_fault_file = None       # kept open for the whole process — faulthandler needs it
_installed = False
_qt_installed = False


def _append(text: str) -> None:
    try:
        with _lock:
            with _LOG_PATH.open("a", encoding="utf-8", errors="replace") as f:
                f.write(text)
                if not text.endswith("\n"):
                    f.write("\n")
    except Exception:
        pass


def log_exception(exc_type, exc_value, exc_tb, *, source: str = "main") -> None:
    """Append a formatted traceback. Safe to call directly from except blocks."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    body = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    _append(f"\n===== CRASH [{source}] {ts} =====\n{body}")


def log_message(msg: str, *, source: str = "app") -> None:
    """Append a plain message (e.g. a handled-but-notable error)."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _append(f"\n----- NOTE [{source}] {ts} -----\n{msg}")


def flush() -> None:
    """Flush the fault-handler file. Required before os._exit, which does not."""
    if _fault_file is not None:
        try:
            _fault_file.flush()
        except Exception:
            pass


def install_qt_handler() -> None:
    """Mirror Qt's own critical/fatal messages into crash.log.

    faulthandler does NOT capture a Qt qFatal(), despite what point (3) above
    suggests: on MSVC, abort() becomes __fastfail(FAST_FAIL_FATAL_APP_EXIT),
    a non-continuable fail-fast that bypasses the SEH handler faulthandler
    installs. The process disappears with nothing in crash.log and only a WER
    "Application Error" (exception 0xc0000409, faulting module Qt6Core.dll) to
    show for it — which names no cause.

    Qt writes the reason ("QThread: Destroyed while thread is still running",
    "Cannot send events to objects owned by a different thread", …) through
    this handler immediately before aborting, so this is the only place the
    cause can be recovered. Call after PySide6 is importable; a QApplication
    need not exist yet.
    """
    global _qt_installed
    if _qt_installed:
        return
    from PySide6.QtCore import QtMsgType, qInstallMessageHandler
    _qt_installed = True

    label = {
        QtMsgType.QtDebugMsg: "debug",
        QtMsgType.QtInfoMsg: "info",
        QtMsgType.QtWarningMsg: "warning",
        QtMsgType.QtCriticalMsg: "critical",
        QtMsgType.QtFatalMsg: "FATAL",
    }

    def _handler(mode, context, message):
        kind = label.get(mode, str(mode))
        if mode in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            where = f"{context.file}:{context.line}" if context.file else "?"
            _append(f"\n===== QT {kind} {ts} =====\n{message}\n(at {where})")
            # The process is about to abort — dump every thread's Python stack
            # now, while there is still a process to dump it from. This is what
            # turns "Qt6Core.dll crashed" into a specific line of our code.
            if mode == QtMsgType.QtFatalMsg and _fault_file is not None:
                try:
                    faulthandler.dump_traceback(file=_fault_file, all_threads=True)
                    _fault_file.flush()
                except Exception:
                    pass
        # Echo everything to the real stderr; Qt's default handler is replaced,
        # so without this the ordinary warnings stop reaching the terminal.
        try:
            if sys.__stderr__ is not None:
                sys.__stderr__.write(f"[qt:{kind}] {message}\n")
                sys.__stderr__.flush()
        except Exception:
            pass

    qInstallMessageHandler(_handler)


def install() -> None:
    global _installed, _fault_file
    if _installed:
        return
    _installed = True

    # 1. Main-thread uncaught exceptions (also how PySide6 reports unhandled
    #    exceptions raised inside Qt slots / virtual overrides).
    _prev_excepthook = sys.excepthook

    def _excepthook(exc_type, exc_value, exc_tb):
        log_exception(exc_type, exc_value, exc_tb, source="main")
        try:
            _prev_excepthook(exc_type, exc_value, exc_tb)
        except Exception:
            sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = _excepthook

    # 2. Worker-thread uncaught exceptions (QThread.run bodies, thread pools).
    if hasattr(threading, "excepthook"):
        _prev_thread_hook = threading.excepthook

        def _thread_excepthook(args):
            thread_name = getattr(args.thread, "name", "?")
            log_exception(args.exc_type, args.exc_value, args.exc_traceback,
                          source=f"thread:{thread_name}")
            try:
                _prev_thread_hook(args)
            except Exception:
                pass

        threading.excepthook = _thread_excepthook

    # 3. Native fatal faults — segfaults / access violations / abort().
    try:
        _fault_file = _LOG_PATH.open("a", encoding="utf-8", errors="replace")
        _fault_file.write(
            f"\n===== SESSION START {datetime.now():%Y-%m-%d %H:%M:%S} "
            f"(pid {__import__('os').getpid()}) =====\n"
        )
        _fault_file.flush()
        # all_threads=True dumps every thread's stack at fault time — essential
        # for diagnosing crashes that originate in a background QThread.
        faulthandler.enable(file=_fault_file, all_threads=True)
    except Exception:
        pass
