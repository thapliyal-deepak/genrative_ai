"""Fetch a remote file to disk, headless.

The glue stage. Generation stages hand back hosted URLs (fal returns a
v3.fal.media link, ComfyUI a /view link) while every processing stage reads a
local file, so something has to bridge them — in the GUI that job was buried in
the Viewer's download thread and in the Generate node's save helper.

A local path (or a file:// URL) passes straight through, so a caller can hand
whatever it has to run() and get back something openable:

    mesh = fetch.run(gen.model_url, ext=gen.fmt)   # downloads
    mesh = fetch.run("C:/meshes/a.glb")            # returns it unchanged
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from services import metrics
from services.stages.base import LogFn, StageError, logger

# Kept from the Viewer's downloader, which has been fetching meshes in
# production: some CDNs answer 403 to an unfamiliar User-Agent, and this is the
# value known to work against the hosts the app actually pulls from.
USER_AGENT = "Mozilla/5.0"

TIMEOUT = 60          # per-read, same as the code this replaces
_CHUNK = 256 * 1024   # streamed, so a 200MB mesh doesn't sit in memory twice
_LOG_EVERY = 8 * 1024 * 1024


def local_path(src: str) -> str:
    """Return a local filesystem path for src if it already is one, else "".

    Handles a plain path and a file:// URL. Anything with another scheme, or a
    path that does not exist, returns "" — meaning "this needs downloading".
    """
    if not src:
        return ""
    parsed = urllib.parse.urlparse(src)
    if parsed.scheme == "file":
        path = urllib.request.url2pathname(parsed.path)
        return path if Path(path).exists() else ""
    # A Windows drive letter parses as a one-character scheme ("c:/x" -> "c").
    if parsed.scheme and len(parsed.scheme) > 1:
        return ""
    return src if Path(src).exists() else ""


def ensure_local(src: str, *, ext: str = "",
                 log: Optional[LogFn] = None) -> tuple[str, bool]:
    """Return (local path, is_temp) for src, downloading it only if remote.

    Tools that read from disk — trimesh, Houdini's hython, the native remeshers —
    are handed whatever a node's mesh_in port carries, and a fal result is an
    https CDN URL, not a path. trimesh answers that with "unable to load URL with
    `allow_remote=False`", which reads like a broken install rather than "this
    needs downloading first". Callers must delete the path when is_temp is True.
    """
    have = local_path(src)
    if have:
        return have, False
    return run(src, ext=ext, log=log), True


def filename_for(url: str, ext: str = "") -> str:
    """A safe local filename for url, ensuring it carries an extension.

    Query strings are dropped (presigned URLs carry a signature that is not part
    of the name), and ext fills in when the URL path has none — fal links often
    end in a bare id, and the extension is what tells trimesh/Blender what they
    are looking at.
    """
    raw = Path(urllib.parse.unquote(urllib.parse.urlparse(url).path)).name
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("_")
    if not name:
        name = "download"
    if not Path(name).suffix:
        suffix = (ext or "bin").lstrip(".")
        name = f"{name}.{suffix}"
    return name


def run(url: str, *, dest: str = "", dest_dir: str = "", ext: str = "",
        log: Optional[LogFn] = None) -> str:
    """Download url and return the local path it was written to.

    A local input is returned as-is (copied, if dest names somewhere else).
    dest wins over dest_dir; with neither, the file lands in a fresh temp dir.
    """
    say = logger(log)

    have = local_path(url)
    if have:
        if dest and Path(dest).resolve() != Path(have).resolve():
            os.makedirs(Path(dest).parent, exist_ok=True)
            shutil.copy2(have, dest)
            say(f"Copied local file → {dest}")
            return dest
        say(f"Already local: {have}")
        return have

    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise StageError(f"Cannot fetch {url!r} — not a local file or http(s) URL")

    if dest:
        target = Path(dest)
        os.makedirs(target.parent, exist_ok=True)
    else:
        folder = dest_dir or tempfile.mkdtemp(prefix="fetch_")
        os.makedirs(folder, exist_ok=True)
        target = Path(folder) / filename_for(url, ext)

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with metrics.stage("fetch") as span:
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                say(f"Downloading {target.name}"
                    + (f" ({total / 1e6:.1f} MB)" if total else "") + "…")
                got = 0
                marker = 0
                # Written straight to the target: a .part file plus rename would
                # be safer against a half-finished download, but every caller
                # here treats the returned path as throwaway and re-fetches.
                with open(target, "wb") as f:
                    while True:
                        chunk = resp.read(_CHUNK)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        if got - marker >= _LOG_EVERY:
                            marker = got
                            pct = f" ({got * 100 // total}%)" if total else ""
                            say(f"  {got / 1e6:.1f} MB{pct}")
        except urllib.error.HTTPError as e:
            raise StageError(f"Download failed — HTTP {e.code} {e.reason}")
        except urllib.error.URLError as e:
            raise StageError(f"Download failed — {e.reason}")
        except OSError as e:
            raise StageError(f"Could not write {target}: {e}")

        if not target.exists() or target.stat().st_size == 0:
            raise StageError(f"Downloaded file is empty: {target}")
        span.note(bytes=got)
        say(f"Saved {target} ({got / 1e6:.1f} MB)")

    return str(target)
