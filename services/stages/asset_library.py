"""Publish a USD package to the Mihira Asset Library, headless.

The pipeline's terminal stage: it takes the master layer the USD Packager wrote
and hands the zipped package to the library's ingest endpoint.

Auth is *checked*, never *obtained*, here. A batch cannot answer a login prompt,
so the session is resolved on the GUI thread before the job starts (see
ui/auth_gate.py) and this stage only mints a token from what is already stored —
raising StageError with "sign in" advice if that fails. Cognito's refresh happens
inside auth.get_access_token(), so a long batch keeps working from one sign-in.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import api.auth as auth
from api import asset_library as _lib
from services import metrics
from services.stages.base import LogFn, StageError, logger


def run(master_usda: str, *, title: str = "", description: str = "",
        tags: str = "", visibility: str = "public", product_type: str = "",
        base_url: str = "", log: Optional[LogFn] = None) -> str:
    """Publish the package around master_usda and return the created asset id.

    title defaults to the package folder name, which for a batch is the item
    name the USD Packager stage used — so a queue of fifty assets publishes as
    fifty distinctly-named library entries.
    """
    say = logger(log)
    master = Path(master_usda)
    if not master.is_file():
        raise StageError(f"Master USD layer not found: {master_usda}")

    with metrics.stage("push.asset_library"):
        try:
            asset = _lib.publish(
                master,
                title=title.strip() or _lib.package_name(master),
                description=description.strip(),
                tags=tags.strip(),
                visibility=visibility or "public",
                product_type=product_type,
                base_url=base_url.strip() or None,
                log=say,
            )
        except auth.AuthError as e:
            # Reached only if the session died after the pre-flight check.
            raise StageError(f"{e} Sign in and start the batch again.")
        except _lib.AssetLibraryError as e:
            # The library's 400s name the exact files that failed validation.
            raise StageError(str(e))

    asset_id = str(asset.get("id", ""))
    say(f"Published “{asset.get('title', '')}” — asset id {asset_id}")
    return asset_id
