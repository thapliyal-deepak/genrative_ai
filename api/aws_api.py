"""HTTP client for the Mihira AWS API Gateway.

Route structure (no /asset-categories in AWS):
  GET /projects                          → list projects
  GET /asset-types?project_id=X          → list asset types for a project
  GET /{asset_type_slug}/{project_id}    → list assets of that type
  POST /records                          → write a row (see create_record)

Auth: Cognito IdToken in Authorization header (no "Bearer " prefix).
"""
from __future__ import annotations
import json
import urllib.error
import urllib.parse
import urllib.request
from config import AWS_API_URL
import api.auth as auth

_BASE = AWS_API_URL.rstrip("/")


def _get(path: str, params: dict | None = None) -> list | dict | None:
    url = _BASE + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v})
    try:
        token = auth.get_access_token()
    except auth.AuthError:
        raise
    req = urllib.request.Request(url)
    req.add_header("Authorization", token)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise auth.AuthError("Session rejected — please sign in again.")
        print(f"[AWS API] {url}: HTTP {e.code}")
        return None
    except Exception as e:
        print(f"[AWS API] {url}: {e}")
        return None


def _normalise_project(p: dict) -> dict:
    """Ensure project dict always has 'id' regardless of API key casing."""
    if "id" not in p and "projectId" in p:
        p = {**p, "id": p["projectId"]}
    return p


def list_projects() -> list:
    r = _get("/projects")
    raw: list = []
    if isinstance(r, list):
        raw = r
    elif isinstance(r, dict):
        for key in ("projects", "data", "items", "results"):
            if isinstance(r.get(key), list):
                raw = r[key]
                break
    return [_normalise_project(p) for p in raw]


# Hardcoded asset types — AWS has no /asset-types endpoint.
# Add more slugs here as the backend exposes them.
_AWS_ASSET_TYPES = [
    {"id": "characters",   "name": "Characters"},
    {"id": "props",        "name": "Props"},
    {"id": "environments", "name": "Environments"},
]

# Per-type field that holds the item's UUID.
_ID_FIELD = {
    "characters":   "characterId",
    "props":        "propId",
    "environments": "environmentId",
}


def _normalise_asset(item: dict, type_slug: str) -> dict:
    """Remap type-specific fields to the common shape the UI expects."""
    id_field = _ID_FIELD.get(type_slug, "id")
    if "id" not in item and id_field in item:
        item = {**item, "id": item[id_field]}

    # Pick the best available thumbnail URL.
    # Prefer the locked concept (final approved art), fall back to first concept art.
    thumb = item.get("lockedConceptUrl") or item.get("lockedTurnaroundUrl") or ""
    if not thumb:
        concepts = item.get("conceptArts") or item.get("turnarounds") or []
        if concepts:
            thumb = concepts[0].get("url", "")

    # Pick the best turnaround URL (used for image-to-3D).
    turnaround = item.get("lockedTurnaroundUrl") or ""
    if not turnaround:
        for t in (item.get("turnarounds") or []):
            if t.get("url"):
                turnaround = t["url"]
                break

    return {**item, "asset_type_id": type_slug, "thumbnail_path": thumb, "turnaround_path": turnaround}


def list_asset_types(project_id: str | None = None) -> list:
    return list(_AWS_ASSET_TYPES)


def list_assets(project_id: str | None = None,
                asset_type_slug: str | None = None) -> list:
    slug = asset_type_slug or "characters"
    if not project_id:
        return []
    r = _get(f"/{slug}/{project_id}")
    if isinstance(r, list):
        raw = r
    elif isinstance(r, dict):
        # Response is {"props": [...]} / {"characters": [...]} etc.
        raw = r.get(slug) or []
        if not isinstance(raw, list):
            raw = []
    else:
        return []
    return [_normalise_asset(item, slug) for item in raw]


def list_asset_categories(project_id: str | None = None) -> list:
    return []


class ApiError(Exception):
    """A write the API refused, carrying whatever it said about why.

    _get answers None on failure, which is fine for a list that can be empty on
    screen. A write cannot do that: "the record was not created" and "the record
    was created" must not look the same to the caller, or a package sits on the
    share with nothing in the database pointing at it and no one knows.
    """


def _post(path: str, body: dict, timeout: float = 15.0) -> dict:
    url = _BASE + path
    token = auth.get_access_token()          # raises AuthError when signed out
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", token)   # no "Bearer " prefix — see module docstring
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:400]
        except Exception:
            pass
        if e.code in (401, 403):
            raise auth.AuthError("Session rejected — please sign in again.")
        raise ApiError(f"{path} refused the record: HTTP {e.code} {detail}".strip())
    except urllib.error.URLError as e:
        raise ApiError(f"Could not reach the API at {_BASE}: {e.reason}")
    except json.JSONDecodeError:
        raise ApiError(f"{path} answered with something that is not JSON.")


def create_record(*, project_id: str, product_type_id: str, asset_id: str,
                  nas_key: str, status: str = "active",
                  table: str = "products") -> dict:
    """Register a package on the share as a row in the products table.

    The package is already written when this runs. This is the half that makes
    it findable: nas_key is the storage pointer, and without a row carrying it
    the archive is a file on a share that nothing references.

    Keys are the API's own spelling — projectId camelCase beside
    product_type_id snake_case — and are deliberately not tidied up here.
    """
    return _post("/records", {
        "table": table,
        "projectId": project_id,
        "product_type_id": product_type_id,
        "assetId": asset_id,
        "nas_key": nas_key,
        "status": status,
    })


def test_connection() -> str:
    if not auth.is_logged_in():
        return "Not signed in"
    try:
        projects = list_projects()
        return f"Connected as {auth.current_email()} — {len(projects)} projects"
    except auth.AuthError as e:
        return f"Auth error: {e}"
    except Exception as e:
        return f"Error: {e}"
