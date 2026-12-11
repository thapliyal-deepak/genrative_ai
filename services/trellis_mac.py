"""The trellis-mac sidecar: the server that actually runs Trellis on a Mac.

On a Mac, ComfyUI's image23d_mac graph has one node, TrellisMacImageTo3D, and all it
does is post the image to this sidecar (uvicorn trellis_server:app, port 8791) in
trellis-mac's own venv. With ComfyUI up and the sidecar down, every job fails at that
node with "Cannot connect to host 127.0.0.1:8791".

The desktop app starts it in service_manager.start_services(). The job service did
not, so a ComfyUI it started could never generate on a Mac. This module is what both
can use: find the install, say whether it is up, and start it detached, the way the
job service already starts ComfyUI (it must outlive a restart of this service).

Where it lives: $TRELLIS_MAC_DIR, else next to the ComfyUI install in use
(<bundle>/comfyui -> <bundle>/trellis-mac), else service_manager's bundle root.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from services import comfy_server

DEFAULT_PORT = 8791


def needed() -> bool:
    """Only the Mac graph goes through the sidecar."""
    return sys.platform == "darwin"


def endpoint() -> tuple[str, int]:
    url = urlparse(os.environ.get("TRELLIS_MAC_URL", f"http://127.0.0.1:{DEFAULT_PORT}"))
    return url.hostname or "127.0.0.1", url.port or DEFAULT_PORT


def find_dir(comfy_root: Optional[Path] = None) -> Optional[Path]:
    """The trellis-mac folder that has its venv and trellis_server.py, or None."""
    candidates: list[Path] = []
    if os.environ.get("TRELLIS_MAC_DIR"):
        candidates.append(Path(os.environ["TRELLIS_MAC_DIR"]).expanduser())
    if comfy_root:
        candidates.append(Path(comfy_root).parent / "trellis-mac")
    try:
        from services.service_manager import TRELLIS_MAC_DIR
        candidates.append(TRELLIS_MAC_DIR)
    except Exception:
        pass
    for d in candidates:
        if (d / "trellis_server.py").is_file() and (d / ".venv" / "bin" / "python").exists():
            return d
    return None


def running() -> bool:
    host, port = endpoint()
    return comfy_server.port_bound(host, port)


def start_detached(folder: Path, say=None) -> subprocess.Popen:
    """Start the sidecar so it outlives this process, appending to trellis_server.log."""
    host, port = endpoint()
    if host not in comfy_server._LOCAL_HOSTS:
        raise RuntimeError(f"TRELLIS_MAC_URL points to {host}; start trellis-mac on that machine.")
    argv = [str(folder / ".venv" / "bin" / "python"), "-m", "uvicorn", "trellis_server:app",
            "--host", "127.0.0.1", "--port", str(port)]
    if say:
        say(f"starting trellis-mac on port {port} ({folder})")
    log = open(folder / "trellis_server.log", "a", encoding="utf-8", errors="replace")
    try:
        return subprocess.Popen(argv, cwd=str(folder), stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, close_fds=True, start_new_session=True)
    finally:
        log.close()   # the child holds its own duplicate
