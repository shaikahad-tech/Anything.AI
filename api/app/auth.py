"""
JWT authentication against Clerk.

Fixes over the original:

* **Audience and issuer are verified.** The old decode passed
  ``options={"verify_aud": False}`` and never checked ``iss``, so a token minted
  for any other Clerk application was accepted here.
* **The JWKS URL is correct.** JWKS is a public document; the old code fetched
  ``api.clerk.dev/v1/jwks`` with the *secret key* as a Bearer token, which is both
  the wrong host and the wrong auth model.
* **The dev bypass cannot reach production.** It now requires
  ENVIRONMENT=development AND DEBUG AND no Clerk secret. ``Settings`` also refuses
  to construct in production with the defaults in place.
* **JWKS is cached with a TTL and refreshed on an unknown ``kid``**, so key
  rotation does not lock everyone out until restart.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Annotated, Any

import httpx
import structlog
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from jose.exceptions import JWKError

from app.config import settings

log = structlog.get_logger(__name__)

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True, slots=True)
class AuthUser:
    id: uuid.UUID
    clerk_user_id: str
    email: str

    @property
    def is_dev(self) -> bool:
        return self.clerk_user_id == "dev_user"


_DEV_USER = AuthUser(
    id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
    clerk_user_id="dev_user",
    email="dev@localhost",
)


class _JWKSCache:
    def __init__(self) -> None:
        self._keys: list[dict[str, Any]] = []
        self._fetched_at: float = 0.0

    def _stale(self) -> bool:
        return (time.time() - self._fetched_at) > settings.JWKS_CACHE_TTL_SECONDS

    async def get(self, *, force: bool = False) -> list[dict[str, Any]]:
        if self._keys and not force and not self._stale():
            return self._keys
        await self._refresh()
        return self._keys

    async def _refresh(self) -> None:
        url = self._jwks_url()
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            payload = resp.json()
        keys = payload.get("keys")
        if not isinstance(keys, list) or not keys:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Identity provider returned no signing keys",
            )
        self._keys = keys
        self._fetched_at = time.time()
        log.info("auth.jwks_refreshed", url=url, keys=len(keys))

    @staticmethod
    def _jwks_url() -> str:
        if settings.CLERK_JWKS_URL:
            return settings.CLERK_JWKS_URL
        if settings.CLERK_ISSUER:
            return f"{settings.CLERK_ISSUER.rstrip('/')}/.well-known/jwks.json"
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is not configured",
        )


_jwks = _JWKSCache()


def _decode(token: str, key: dict[str, Any]) -> dict[str, Any]:
    """
    Verify signature, expiry, issuer and — when configured — audience.

    Clerk session tokens generally carry no ``aud`` claim, so audience
    verification is conditional; the party binding Clerk actually provides is
    ``azp``, which is checked separately in ``_verify_authorized_party``.
    """
    options = {"verify_aud": bool(settings.CLERK_AUDIENCE), "verify_iss": True}
    kwargs: dict[str, Any] = {
        "algorithms": ["RS256"],
        "options": options,
        "issuer": settings.CLERK_ISSUER,
    }
    if settings.CLERK_AUDIENCE:
        kwargs["audience"] = settings.CLERK_AUDIENCE
    return jwt.decode(token, key, **kwargs)


def _verify_authorized_party(payload: dict[str, Any]) -> None:
    """
    Reject tokens minted for an origin this deployment does not serve.

    Clerk documents ``azp`` as the binding that stops a token issued for another
    application on the same instance being replayed here. Without this check,
    audience verification alone does not close that hole.
    """
    allowed = {o.rstrip("/") for o in settings.CORS_ORIGINS if o != "*"}
    if not allowed:
        return

    azp = payload.get("azp")
    if azp is None:
        # Older tokens omit azp entirely; issuer verification still applies.
        return
    if str(azp).rstrip("/") not in allowed:
        log.warning("auth.azp_rejected", azp=azp)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token was issued for a different application",
        )


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> AuthUser:
    if settings.dev_auth_bypass:
        return _DEV_USER

    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials

    try:
        header = jwt.get_unverified_header(token)
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed token"
        ) from exc

    kid = header.get("kid")
    if not kid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing key id"
        )

    keys = await _jwks.get()
    matching = next((k for k in keys if k.get("kid") == kid), None)
    if matching is None:
        # Key rotation — refetch once before rejecting.
        keys = await _jwks.get(force=True)
        matching = next((k for k in keys if k.get("kid") == kid), None)
    if matching is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Unknown signing key"
        )

    try:
        payload = _decode(token, matching)
        _verify_authorized_party(payload)
    except (JWTError, JWKError) as exc:
        log.warning("auth.token_rejected", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    clerk_user_id = payload.get("sub")
    if not clerk_user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing subject"
        )

    return AuthUser(
        # Deterministic so the same Clerk user maps to the same row across
        # restarts and across the API and worker processes.
        id=uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:{clerk_user_id}"),
        clerk_user_id=str(clerk_user_id),
        email=str(payload.get("email") or ""),
    )


CurrentUser = Annotated[AuthUser, Depends(get_current_user)]


async def authenticate_websocket(token: str | None) -> AuthUser | None:
    """
    WebSocket auth, since the HTTPBearer dependency cannot be used there.

    Returns None when the token is absent or invalid, so the caller can close the
    socket with an explicit policy-violation code.
    """
    if settings.dev_auth_bypass:
        return _DEV_USER
    if not token:
        return None
    try:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if not kid:
            return None
        keys = await _jwks.get()
        matching = next((k for k in keys if k.get("kid") == kid), None)
        if matching is None:
            keys = await _jwks.get(force=True)
            matching = next((k for k in keys if k.get("kid") == kid), None)
        if matching is None:
            return None
        payload = _decode(token, matching)
        _verify_authorized_party(payload)
    except (JWTError, JWKError, HTTPException):
        return None

    sub = payload.get("sub")
    if not sub:
        return None
    return AuthUser(
        id=uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:{sub}"),
        clerk_user_id=str(sub),
        email=str(payload.get("email") or ""),
    )
