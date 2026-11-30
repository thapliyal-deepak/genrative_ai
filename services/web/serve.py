"""Bind the port, open the browser.

Deliberately the same gesture ComfyUI makes (vendor/ComfyUI/ComfyUI/main.py:510)
— a local server plus a browser tab is the interaction an artist here already
has with the other half of the pipeline, so the tray should not need explaining.
"""
from __future__ import annotations

import socket
import threading
import time
import webbrowser
from typing import Optional

DEFAULT_PORT = 8190          # ComfyUI holds 8188, UniRig 8765


def port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) != 0


def serve(host: str = "127.0.0.1", port: int = DEFAULT_PORT,
          open_browser: bool = True, db_path: Optional[str] = None) -> int:
    """Run the service until interrupted. Returns a process exit code."""
    import uvicorn
    from services.jobs import JobStore
    from .app import create_app

    if not port_free(host, port):
        print(f"ERROR: something is already listening on {host}:{port}.\n"
              f"       Another copy of the job service, most likely — its tray "
              f"is at http://{host}:{port}/ui/.\n"
              f"       Use --port to run a second one.")
        return 1

    # Only the store: create_app makes the runner and therefore owns it, which
    # is what makes it start the workers and reap what the last run left behind.
    # Handing it one here meant neither happened and every job sat queued.
    store = JobStore(db_path) if db_path else JobStore()
    app = create_app(store)

    if open_browser:
        # After the server is actually accepting, not before: a browser that
        # arrives first shows a connection error and the user reloads by hand,
        # which is a worse first impression than a second of nothing.
        def open_when_up() -> None:
            for _ in range(80):                      # ~8 seconds
                if not port_free(host, port):
                    webbrowser.open(f"http://{host}:{port}/ui/")
                    return
                time.sleep(0.1)
        threading.Thread(target=open_when_up, daemon=True).start()

    print(f"[jobs] {store.path}")
    print(f"[jobs] tray at http://{host}:{port}/ui/")
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0
