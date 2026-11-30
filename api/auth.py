"""Cognito authentication via boto3.

Tokens stored at ~/.mihira/auth.json — shared with the ComfyUI node
so the user only logs in once across both tools.
"""
from __future__ import annotations
import json
import time
from pathlib import Path
from config import COGNITO_REGION, COGNITO_CLIENT_ID

_AUTH_FILE   = Path.home() / ".mihira" / "auth.json"
_EXPIRY_SKEW = 60


def _load() -> dict:
    try:
        return json.loads(_AUTH_FILE.read_text())
    except Exception:
        return {}


def _save(data: dict):
    _AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    _AUTH_FILE.write_text(json.dumps(data, indent=2))


def _log(msg: str) -> None:
    try:
        import sys
        if getattr(sys, "frozen", False):
            # Not beside the exe: that is Program Files on an installed build,
            # where this open fails and the except below hides it.
            from services.user_paths import local_root
            root = local_root()
            root.mkdir(parents=True, exist_ok=True)
            log = root / "setup.log"
        else:
            log = Path(__file__).parent.parent / "setup.log"
        with log.open("a", encoding="utf-8") as f:
            f.write(f"[auth] {msg}\n")
    except Exception:
        pass


def _boto():
    try:
        import boto3
        import botocore.session  # validate botocore is fully importable
    except ImportError as exc:
        raise AuthError(f"boto3 import failed: {exc}") from exc
    try:
        import os, sys
        if getattr(sys, "frozen", False):
            _internal = Path(sys.executable).parent / "_internal"
            _cacert = _internal / "botocore" / "cacert.pem"
            if _cacert.exists():
                os.environ.setdefault("AWS_CA_BUNDLE", str(_cacert))
                os.environ.setdefault("REQUESTS_CA_BUNDLE", str(_cacert))
        return boto3.client("cognito-idp", region_name=COGNITO_REGION)
    except Exception as exc:
        raise AuthError(f"boto3 client error: {exc}") from exc


class AuthError(Exception):
    pass


def login(email: str, password: str):
    _log(f"login attempt for {email}")
    try:
        resp = _boto().initiate_auth(
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": email, "PASSWORD": password},
            ClientId=COGNITO_CLIENT_ID,
        )
    except AuthError:
        raise
    except Exception as e:
        _log(f"login error: {type(e).__name__}: {e}")
        raise AuthError(str(e)) from e

    result = resp.get("AuthenticationResult")
    if not result:
        raise AuthError(f"Auth challenge required: {resp.get('ChallengeName')}. Contact your admin.")

    _save({
        "email":         email,
        "id_token":      result["IdToken"],
        "refresh_token": result["RefreshToken"],
        "expires_at":    time.time() + result.get("ExpiresIn", 3600),
    })
    _log("login succeeded")


def _refresh():
    data = _load()
    rt = data.get("refresh_token")
    if not rt:
        raise AuthError("No session — please sign in.")
    try:
        resp = _boto().initiate_auth(
            AuthFlow="REFRESH_TOKEN_AUTH",
            AuthParameters={"REFRESH_TOKEN": rt},
            ClientId=COGNITO_CLIENT_ID,
        )
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(f"Session expired — please sign in again. ({e})") from e

    result = resp["AuthenticationResult"]
    data["id_token"]   = result["IdToken"]
    data["expires_at"] = time.time() + result.get("ExpiresIn", 3600)
    _save(data)
    return data["id_token"]


def get_access_token() -> str:
    data = _load()
    if not data.get("id_token"):
        raise AuthError("Not signed in.")
    if time.time() >= data.get("expires_at", 0) - _EXPIRY_SKEW:
        return _refresh()
    return data["id_token"]


def logout():
    data = _load()
    for k in ("id_token", "access_token", "refresh_token", "expires_at"):
        data.pop(k, None)
    _save(data)


def is_logged_in() -> bool:
    return bool(_load().get("refresh_token"))


def current_email() -> str:
    return _load().get("email", "")
