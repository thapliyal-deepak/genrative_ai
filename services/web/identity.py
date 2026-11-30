"""Who is asking — the best answer the request can support, and no better.

Two kinds of user share this service, so there are two answers:

  cognito:<sub>   a verified Cognito token. The signature is checked against
                  the pool's JWKS, so this identity cannot be forged.
  anon:<random>   nobody presented a token, so the service issued a cookie and
                  scopes their work to it.

The second is *separation, not security* — a copied cookie is a copied
identity, and anyone who can read another person's browser storage can read
their gallery. That is a deliberate trade for users with no Cognito access, and
it is worth being blunt about rather than describing this as authentication.

What the two share is that the owner string is always built here, server-side,
from what the request could prove. A client never names its own owner. That is
what stops a cookie user from writing `cognito:someone-else` and inheriting a
real account's work: the `anon:` prefix is applied by this module, and the
`cognito:` prefix is only ever reached through a verified signature.
"""
from __future__ import annotations

import re
import secrets
import threading
from typing import Optional

COOKIE = "aig_owner"
COOKIE_MAX_AGE = 60 * 60 * 24 * 365      # a year; losing it means losing a gallery

_COOKIE_SHAPE = re.compile(r"\A[0-9a-f]{32}\Z")

# PyJWKClient does its own caching, but only per instance — so one instance,
# built once, rather than a JWKS fetch on every request.
_jwks_lock = threading.Lock()
_jwks_client = None


class BadToken(Exception):
    """A token was presented and did not verify. Not the same as none at all."""


def cognito_configured() -> bool:
    from config import COGNITO_USER_POOL_ID
    return bool(COGNITO_USER_POOL_ID)


def _issuer() -> str:
    from config import COGNITO_REGION, COGNITO_USER_POOL_ID
    return (f"https://cognito-idp.{COGNITO_REGION}.amazonaws.com"
            f"/{COGNITO_USER_POOL_ID}")


def _jwks():
    global _jwks_client
    with _jwks_lock:
        if _jwks_client is None:
            from jwt import PyJWKClient
            _jwks_client = PyJWKClient(_issuer() + "/.well-known/jwks.json")
        return _jwks_client


def verify(token: str) -> str:
    """The subject of a valid Cognito token, or raise BadToken.

    Both token kinds Cognito issues are accepted. An id token carries the app
    client in `aud`, an access token in `client_id` — api/auth.py sends the id
    token, but a caller holding an access token is no less the same person, and
    rejecting it would be an accident of which field the claim landed in.
    """
    import jwt
    from config import COGNITO_CLIENT_ID
    try:
        key = _jwks().get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token, key.key, algorithms=["RS256"], issuer=_issuer(),
            # Checked below instead: which claim holds the client depends on
            # the token kind, and PyJWT only knows how to look in `aud`.
            options={"verify_aud": False},
        )
    except Exception as exc:                     # signature, expiry, issuer, network
        raise BadToken(str(exc)) from exc

    client = claims.get("aud") or claims.get("client_id")
    if COGNITO_CLIENT_ID and client != COGNITO_CLIENT_ID:
        raise BadToken("token was issued for a different app client")
    subject = claims.get("sub")
    if not subject:
        raise BadToken("token carries no subject")
    return f"cognito:{subject}"


def resolve(request) -> tuple[str, Optional[str]]:
    """(owner, cookie_value_to_set). Raises BadToken on a token that fails.

    A token that does not verify is an error, not a reason to quietly fall back
    to a cookie: falling back would silently swap someone onto a different
    identity the moment their session expired, and their whole gallery would
    appear to have been deleted.
    """
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        if token:
            if not cognito_configured():
                raise BadToken("this service has no Cognito pool configured")
            return verify(token), None

    existing = request.cookies.get(COOKIE, "")
    if _COOKIE_SHAPE.match(existing):
        return f"anon:{existing}", None

    fresh = secrets.token_hex(16)
    return f"anon:{fresh}", fresh
