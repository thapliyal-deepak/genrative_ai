"""The local job service and the tray it serves.

`create_app()` builds the FastAPI application; `serve()` binds a port and opens
a browser at it, the way ComfyUI does. Imported lazily by the CLI so that a
build without FastAPI installed still runs every other command.
"""
from .app import create_app
from .serve import serve

__all__ = ["create_app", "serve"]
