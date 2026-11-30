"""Client for the Mihira Asset Library ingest API.

Publishes a USD package produced by the USD Packager node:

    POST {ASSET_LIBRARY_URL}/assets/ingest   (multipart/form-data)
        file, title, description, tags, visibility, product_type
    -> 201 + the created Asset as JSON

Auth: Cognito **IdToken** as a bearer token. Note the difference from
``api.aws_api``, which sends the same token with no "Bearer " prefix because the
AWS API Gateway wants it bare — FastAPI's HTTPBearer here rejects that with a
403. ``auth.get_access_token()`` returns the IdToken despite its name, which is
the one the library verifies (it checks ``token_use=id``).

Deliberately UI-free so both a push node and a "publish when done" checkbox on
the packager can call it without duplicating the upload logic.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Callable, Iterable

import api.auth as auth
from config import ASSET_LIBRARY_URL

# Mirrors backend/app/schemas.py. Anything else comes back as a 422 naming the
# allowed set; "" is the library's own sentinel for "unclassified".
PRODUCT_TYPES = ("environments", "props", "characters", "materials", "rigs", "animations")
VISIBILITIES = ("public", "unlisted", "private")

# The library streams uploads and nginx is configured for 4 GB, so packages are
# never held in memory here either — see _MultipartBody.
_CHUNK = 1024 * 1024

ProgressFn = Callable[[int, int], None]   # (bytes_sent, total_bytes)
LogFn = Callable[[str], None]


class AssetLibraryError(Exception):
    """Upload refused or unreachable. The message is meant to be shown as-is."""


# ── packaging ────────────────────────────────────────────────────────────────

def package_name(master_usda: str | os.PathLike) -> str:
    """The asset's name: the master layer's stem.

    NOT the containing folder's name. The USD Packager stages its output into a
    generated temp directory (``usdpkg_glb2fbx_n21zl6mm_7ajud453``), so the
    folder name is meaningless — it's the layer that carries the ``--name`` the
    operator typed.
    """
    return Path(master_usda).stem


def zip_package(master_usda: str | os.PathLike, dest_zip: str | os.PathLike | None = None,
                log: LogFn | None = None) -> Path:
    """Zip the USD package containing `master_usda` and return the archive path.

    Entries are rewritten under ``<name>/`` where name is the master layer's
    stem, so a package staged in a temp directory still arrives as
    ``rooster/rooster.usda``. That matters: the library picks a package's root
    layer by preferring the one whose filename stem matches its parent
    directory, and passing the temp folder name through would miss that rule and
    leave it guessing via the shallowest-file fallback.
    """
    master = Path(master_usda)
    if not master.is_file():
        raise AssetLibraryError(f"Master layer not found: {master}")
    folder = master.parent
    name = package_name(master)
    out = Path(dest_zip) if dest_zip else Path(tempfile.gettempdir()) / f"{name}.zip"

    files = sorted(p for p in folder.rglob("*") if p.is_file() and p != out)
    if log:
        log(f"Zipping {len(files)} file(s) as {name}/ (from {folder})")
    # ZIP_DEFLATED not ZIP_STORED: .usda text layers compress hard, and the
    # textures that don't are already PNG/JPEG so they cost little to skip over.
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            zf.write(path, arcname=str(Path(name) / path.relative_to(folder)))
    if log:
        log(f"Wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")
    return out


# ── multipart, without buffering the package ─────────────────────────────────

class _MultipartBody(io.RawIOBase):
    """A readable multipart/form-data body that streams the file from disk.

    urllib will happily take a file-like `data`, but it can't size one, so
    Content-Length has to be supplied by hand — hence `length`, computed up
    front from the field bytes plus the file's stat size.
    """

    def __init__(self, fields: dict[str, str], file_path: Path, file_field: str = "file"):
        self.boundary = f"----asset3d{uuid.uuid4().hex}"
        self._file_path = file_path
        self._file = None
        self._sent = 0

        pre = io.BytesIO()
        for key, value in fields.items():
            pre.write(f"--{self.boundary}\r\n".encode())
            pre.write(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode())
            pre.write(f"{value}\r\n".encode("utf-8"))
        pre.write(f"--{self.boundary}\r\n".encode())
        pre.write(
            f'Content-Disposition: form-data; name="{file_field}"; '
            f'filename="{file_path.name}"\r\n'.encode()
        )
        pre.write(b"Content-Type: application/zip\r\n\r\n")

        self._pre = pre.getvalue()
        self._post = f"\r\n--{self.boundary}--\r\n".encode()
        self._file_size = file_path.stat().st_size
        self.length = len(self._pre) + self._file_size + len(self._post)

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = _CHUNK
        if self._sent < len(self._pre):
            chunk = self._pre[self._sent:self._sent + size]
        elif self._sent < len(self._pre) + self._file_size:
            if self._file is None:
                self._file = open(self._file_path, "rb")
            chunk = self._file.read(size)
            if not chunk:  # short file vs. stat: fall through to the trailer
                self._sent = len(self._pre) + self._file_size
                return self.read(size)
        else:
            start = self._sent - len(self._pre) - self._file_size
            chunk = self._post[start:start + size]
        self._sent += len(chunk)
        return chunk

    def close(self) -> None:
        if self._file:
            self._file.close()
        super().close()


class _FileBody(io.RawIOBase):
    """The file itself as a sized request body — for a presigned PUT.

    No multipart wrapper: object storage takes the raw bytes, and anything added
    around them would become part of the stored object.
    """

    def __init__(self, file_path: Path):
        self._file = open(file_path, "rb")
        self.length = file_path.stat().st_size

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = _CHUNK
        return self._file.read(size)

    def close(self) -> None:
        self._file.close()
        super().close()


class _ProgressBody(io.RawIOBase):
    """Wraps a body reader to report bytes sent."""

    def __init__(self, inner: _MultipartBody | _FileBody, progress: ProgressFn):
        self._inner = inner
        self._progress = progress
        self._sent = 0
        self.length = inner.length

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        chunk = self._inner.read(size)
        self._sent += len(chunk)
        self._progress(self._sent, self.length)
        return chunk

    def close(self) -> None:
        self._inner.close()
        super().close()


# ── ingest ───────────────────────────────────────────────────────────────────


def _post_json(url: str, payload: dict, token: str, timeout: int) -> dict:
    """POST JSON with the bearer token and return the decoded response."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _direct_upload(
    archive: Path,
    fields: dict,
    token: str,
    root: str,
    timeout: int,
    progress: ProgressFn | None,
    log: LogFn | None,
) -> dict | None:
    """Upload straight to object storage, then register the package.

    Returns the created Asset, or None when the server has no direct-upload
    route — an older deployment, or one whose storage backend cannot presign.
    The caller then posts the package through the API as before.

    Worth the extra round trips because the single POST it replaces has to
    traverse the proxy's body limit (4 GB) and holds an API worker open for the
    whole transfer, however slow the uploader's link.
    """
    try:
        ticket = _post_json(f"{root}/assets/upload-url",
                            {"filename": archive.name}, token, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code in (404, 405):
            if log:
                log("Server has no direct-upload route — posting through the API")
            return None
        raise AssetLibraryError(_http_message(e)) from e
    except urllib.error.URLError as e:
        raise AssetLibraryError(
            f"Could not reach the asset library at {root}: {e.reason}") from e

    url, key, asset_id = ticket["url"], ticket["key"], ticket["asset_id"]
    body = _FileBody(archive)
    data = _ProgressBody(body, progress) if progress else body
    if log:
        log(f"PUT {key} ({body.length / 1e6:.1f} MB) → storage")

    # Deliberately no Authorization header: the URL is already signed, and this
    # host is the storage provider, not the library — our Cognito token has no
    # business being sent there.
    put = urllib.request.Request(url, data=data, method="PUT")
    put.add_header("Content-Type", "application/octet-stream")
    put.add_header("Content-Length", str(body.length))
    try:
        with urllib.request.urlopen(put, timeout=timeout):
            pass
    except urllib.error.HTTPError as e:
        raise AssetLibraryError(
            f"Upload to storage failed ({e.code}). The signed URL may have "
            f"expired mid-transfer: {_http_message(e)}") from e
    except urllib.error.URLError as e:
        raise AssetLibraryError(f"Could not reach storage: {e.reason}") from e
    finally:
        data.close()

    if log:
        log("Upload complete — registering the package")
    try:
        asset = _post_json(f"{root}/assets/ingest-uploaded",
                           {"asset_id": asset_id, "key": key, **fields},
                           token, timeout=timeout)
    except urllib.error.HTTPError as e:
        # The server deletes the object when it refuses it, so there is nothing
        # to clean up here — its message names what was wrong with the package.
        raise AssetLibraryError(_http_message(e)) from e
    except urllib.error.URLError as e:
        raise AssetLibraryError(
            f"Uploaded, but could not reach {root} to register it: {e.reason}") from e
    return asset

def ingest_package(
    zip_path: str | os.PathLike,
    title: str,
    description: str = "",
    tags: Iterable[str] | str = (),
    visibility: str = "public",
    product_type: str = "",
    base_url: str | None = None,
    timeout: int = 1800,
    progress: ProgressFn | None = None,
    log: LogFn | None = None,
    direct: bool = True,
) -> dict:
    """Upload a package archive and return the created Asset.

    Prefers uploading straight to object storage (two small API calls either
    side of a presigned PUT) and falls back to posting the archive through the
    API when the server offers no such route. Pass direct=False to force the
    posted path — the fallback is automatic, so that is only for testing.

    Raises AssetLibraryError with the server's own message on refusal. The
    library validates hard before storing anything — every USD reference,
    payload, sublayer and texture must resolve inside the archive, and a package
    that declares a mesh must contain extractable geometry — and its 400s name
    the offending files, so they're passed through verbatim rather than
    flattened into "upload failed".
    """
    archive = Path(zip_path)
    if not archive.is_file():
        raise AssetLibraryError(f"Archive not found: {archive}")
    if visibility not in VISIBILITIES:
        raise AssetLibraryError(f"visibility must be one of: {', '.join(VISIBILITIES)}")
    if product_type and product_type not in PRODUCT_TYPES:
        raise AssetLibraryError(f"product_type must be blank or one of: {', '.join(PRODUCT_TYPES)}")

    if not isinstance(tags, str):
        tags = ",".join(t.strip() for t in tags if t.strip())

    try:
        token = auth.get_access_token()          # the IdToken, despite the name
    except auth.AuthError:
        raise                                     # caller shows the sign-in prompt

    root = (base_url or ASSET_LIBRARY_URL).rstrip("/")
    fields = {
        "title": title,
        "description": description,
        "tags": tags,
        "visibility": visibility,
        "product_type": product_type,
    }

    if direct:
        asset = _direct_upload(archive, fields, token, root, timeout, progress, log)
        if asset is not None:
            if log:
                log(f"Ingested as {asset.get('id')} — {asset.get('title')}")
            return asset

    url = f"{root}/assets/ingest"
    body = _MultipartBody(fields, archive)
    data = _ProgressBody(body, progress) if progress else body

    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={body.boundary}")
    req.add_header("Content-Length", str(body.length))
    req.add_header("Authorization", f"Bearer {token}")   # bare token -> 403

    if log:
        log(f"POST {url} ({body.length / 1e6:.1f} MB)")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            asset = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise AssetLibraryError(_http_message(e)) from e
    except urllib.error.URLError as e:
        raise AssetLibraryError(f"Could not reach the asset library at {url}: {e.reason}") from e
    finally:
        data.close()

    if log:
        log(f"Ingested as {asset.get('id')} — {asset.get('title')}")
    return asset


def publish(
    master_usda: str | os.PathLike,
    title: str = "",
    **kwargs,
) -> dict:
    """Zip the package around `master_usda` and ingest it. Returns the Asset.

    Convenience wrapper for the common path — the packager node emits a master
    layer path, and this is everything that has to happen to it. Title defaults
    to the package folder name.
    """
    master = Path(master_usda)
    log = kwargs.get("log")
    # Resolve the session first. Cognito's refresh token can be expired even
    # though a token file exists, and finding that out after zipping means the
    # operator waits through a multi-hundred-megabyte compress to be told to
    # sign in. Raises AuthError, which the caller turns into a login prompt.
    auth.get_access_token()
    archive = zip_package(master, log=log)
    try:
        return ingest_package(archive, title or package_name(master), **kwargs)
    finally:
        try:
            archive.unlink()
        except OSError:
            pass   # temp dir cleanup is best-effort


def _http_message(e: urllib.error.HTTPError) -> str:
    """Turn an HTTPError into the message the user should see.

    FastAPI puts the useful text in a JSON `detail`; 422 nests a list of field
    errors there instead of a string.
    """
    if e.code in (401, 403):
        return "Asset library rejected the session — please sign in again."
    try:
        payload = json.loads(e.read().decode())
        detail = payload.get("detail", "")
    except Exception:  # noqa: BLE001 — non-JSON error page
        detail = ""
    if isinstance(detail, list):
        detail = "; ".join(
            f"{'.'.join(str(p) for p in d.get('loc', [])[1:])}: {d.get('msg', '')}"
            for d in detail
        )
    return detail or f"Asset library returned HTTP {e.code}."
