"""
Direct PostgreSQL connection to AWS RDS / Aurora.
Exposes the asset + project structure the Asset Picker consumes,
so the rest of the app treats both sources identically.
"""
from __future__ import annotations
from typing import Any
from config import (
    AWS_DB_HOST, AWS_DB_PORT, AWS_DB_NAME,
    AWS_DB_USER, AWS_DB_PASSWORD, AWS_DB_SCHEMA,
)


def _is_configured() -> bool:
    return bool(AWS_DB_HOST and AWS_DB_NAME and AWS_DB_USER)


def _connect():
    try:
        import psycopg2
        import psycopg2.extras
    except ImportError:
        raise RuntimeError("psycopg2-binary not installed. Run: python -m pip install psycopg2-binary")

    return psycopg2.connect(
        host=AWS_DB_HOST,
        port=AWS_DB_PORT,
        dbname=AWS_DB_NAME,
        user=AWS_DB_USER,
        password=AWS_DB_PASSWORD,
        connect_timeout=10,
        options=f"-c search_path={AWS_DB_SCHEMA},public",
    )


def _rows_to_dicts(cursor) -> list[dict]:
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


# ── Public API ────────────────────────────────────────────────────────────────

def list_projects() -> list[dict]:
    """Return [{id, name, code, status}, …] from the projects table."""
    if not _is_configured():
        raise RuntimeError("AWS DB not configured. Fill AWS_DB_* values in .env")

    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id::text, name, code, status
                FROM projects
                ORDER BY name
            """)
            return _rows_to_dicts(cur)


def list_assets(project_id: str | None = None) -> list[dict]:
    """
    Return assets in the shape the Asset Picker expects:
    [{id, name, code, status, meta, thumbnail_path, path, project_id}, …]

    Fetches the latest version's thumbnail_path / path via a lateral join.
    """
    if not _is_configured():
        raise RuntimeError("AWS DB not configured. Fill AWS_DB_* values in .env")

    with _connect() as conn:
        with conn.cursor() as cur:
            params: list[Any] = []
            where = ""
            if project_id:
                where = "WHERE a.project_id = %s::uuid"
                params.append(project_id)

            cur.execute(f"""
                SELECT
                    a.id::text           AS id,
                    a.project_id::text   AS project_id,
                    a.name,
                    a.code,
                    a.status,
                    a.meta,
                    a.created_at,
                    lv.thumbnail_path,
                    lv.path
                FROM assets a
                LEFT JOIN LATERAL (
                    SELECT v.thumbnail_path, v.path
                    FROM   products p
                    JOIN   versions v ON v.product_id = p.id
                    WHERE  p.owner_kind = 'asset'
                      AND  p.owner_id  = a.id
                    ORDER  BY v.created_at DESC
                    LIMIT  1
                ) lv ON true
                {where}
                ORDER BY a.created_at DESC
            """, params)

            rows = _rows_to_dicts(cur)

    # Normalise meta: psycopg2 returns JSONB as dict already
    for r in rows:
        if r.get("meta") is None:
            r["meta"] = {}
        # Ensure thumbnail_path falls back to meta if version has none
        if not r.get("thumbnail_path"):
            r["thumbnail_path"] = (r["meta"] or {}).get("thumbnail_path") or ""
        if r.get("created_at"):
            r["created_at"] = r["created_at"].isoformat()

    return rows


def list_asset_types(project_id: str | None = None) -> list[dict]:
    """Top-level groupings: Characters, Props, Environments…"""
    if not _is_configured():
        raise RuntimeError("AWS DB not configured.")
    with _connect() as conn:
        with conn.cursor() as cur:
            if project_id:
                cur.execute(
                    "SELECT id::text, name, project_id::text FROM asset_types "
                    "WHERE project_id = %s::uuid ORDER BY name",
                    (project_id,),
                )
            else:
                cur.execute(
                    "SELECT id::text, name, project_id::text FROM asset_types ORDER BY name"
                )
            return _rows_to_dicts(cur)


def list_asset_categories(project_id: str | None = None) -> list[dict]:
    """Sub-types: heroes, villains, underwater… linked to asset_types via asset_type_id."""
    if not _is_configured():
        raise RuntimeError("AWS DB not configured.")
    with _connect() as conn:
        with conn.cursor() as cur:
            if project_id:
                cur.execute(
                    "SELECT id::text, name, asset_type_id::text, project_id::text "
                    "FROM asset_categories WHERE project_id = %s::uuid ORDER BY name",
                    (project_id,),
                )
            else:
                cur.execute(
                    "SELECT id::text, name, asset_type_id::text, project_id::text "
                    "FROM asset_categories ORDER BY name"
                )
            return _rows_to_dicts(cur)


def test_connection() -> str:
    """Returns a short status string — used by the UI to validate credentials."""
    if not _is_configured():
        return "Not configured (fill AWS_DB_* in .env)"
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM assets")
                count = cur.fetchone()[0]
        return f"Connected — {count} assets"
    except Exception as e:
        return f"Error: {e}"
