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

Security fixes on top of that (audit S1, S2, S3):

* **S1 — ``_verify_authorized_party`` fails closed.** It used to ``return``
  (accept) whenever the allowed set came out empty, which is exactly what
  ``CORS_ORIGINS=["*"]`` produces, and it skipped any token that carried no
  ``azp``. A wildcard or empty allowlist is now a hard 503 misconfiguration
  error, and a missing ``azp`` is rejected outright unless
  ``REQUIRE_TOKEN_AZP`` is deliberately turned off (the production guard in
  ``app.config`` refuses to start with it off). See ``_verify_authorized_party``.
* **S2 — ``exp`` is required.** python-jose's ``_validate_exp`` returns early
  when the claim is absent, so a token minted without ``exp`` verified forever.
  ``_decode`` now passes ``require_exp`` (which also forces ``verify_exp``), so a
  token with no expiry is rejected as a malformed claim.
* **S3 — the JWKS refresh is bounded.** An unknown ``kid`` used to trigger
  ``_jwks.get(force=True)`` on *every* request: unbounded outbound fetches
  drivable by unauthenticated traffic, no lock (a thundering herd), no memory of
  a rejected key, and ``httpx.HTTPStatusError`` escaping as a 500. Now a refresh
  runs under an ``asyncio.Lock``, forced refreshes are rate limited to one per
  ``JWKS_MIN_REFRESH_SECONDS``, rejected kids land in a small TTL'd negative
  cache, and every identity-provider failure surfaces as 503 rather than 500.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import OrderedDict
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

_UNAUTHORIZED = status.HTTP_401_UNAUTHORIZED
_UNAVAILABLE = status.HTTP_503_SERVICE_UNAVAILABLE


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


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


class _JWKSCache:
    """
    Cached signing keys, with a bounded refresh path.

    Three separate bounds, because they stop three different attacks:

    * ``_lock`` serialises refreshes, so a burst of requests carrying the same
      unknown ``kid`` performs one fetch instead of one per request.
    * ``_last_attempt`` enforces a minimum interval between refreshes, so
      unauthenticated traffic cannot turn the identity provider into a fetch
      amplifier (``JWKS_MIN_REFRESH_SECONDS``). While cooling down we serve the
      cached set — stale keys are still cryptographically valid keys.
    * ``_rejected`` is a small TTL'd negative cache, so a ``kid`` the provider
      does not know about costs at most one refresh per
      ``JWKS_REJECTED_KID_TTL_SECONDS`` instead of one per request.
    """

    def __init__(self) -> None:
        self._keys: list[dict[str, Any]] = []
        self._fetched_at: float = 0.0
        self._last_attempt: float = 0.0
        self._lock = asyncio.Lock()
        self._rejected: OrderedDict[str, float] = OrderedDict()
        self._refresh_count = 0

    # -- introspection (used by tests and the health/metrics paths) ----------

    @property
    def last_attempt(self) -> float:
        """When the last refresh *attempt* started, successful or not."""
        return self._last_attempt

    @property
    def refresh_count(self) -> int:
        """How many outbound JWKS fetches have been issued."""
        return self._refresh_count

    def reset(self) -> None:
        self._keys = []
        self._fetched_at = 0.0
        self._last_attempt = 0.0
        self._rejected.clear()
        self._refresh_count = 0

    # -- negative cache ------------------------------------------------------

    def is_rejected(self, kid: str) -> bool:
        expiry = self._rejected.get(kid)
        if expiry is None:
            return False
        if expiry <= time.time():
            self._rejected.pop(kid, None)
            return False
        return True

    def remember_rejected(self, kid: str) -> None:
        """Record a kid the provider does not serve, so it cannot drive fetches."""
        self._rejected[kid] = time.time() + settings.JWKS_REJECTED_KID_TTL_SECONDS
        self._rejected.move_to_end(kid)
        while len(self._rejected) > settings.JWKS_REJECTED_KID_MAX:
            self._rejected.popitem(last=False)
        log.warning("auth.jwks_unknown_kid", kid=kid)

    # -- fetch ---------------------------------------------------------------

    def _stale(self) -> bool:
        return (time.time() - self._fetched_at) > settings.JWKS_CACHE_TTL_SECONDS

    async def get(self, *, force: bool = False) -> list[dict[str, Any]]:
        # Fast path: nothing to do, and no lock is taken.
        if self._keys and not self._stale():
            if not force:
                return self._keys
            if (time.time() - self._last_attempt) < settings.JWKS_MIN_REFRESH_SECONDS:
                # Cooling down. Serve the cached set rather than fetching again.
                return self._keys

        async with self._lock:
            # Re-check under the lock: another waiter may have just refreshed.
            if self._keys and not self._stale() and not force:
                return self._keys
            now = time.time()
            if (now - self._last_attempt) < settings.JWKS_MIN_REFRESH_SECONDS:
                if self._keys:
                    return self._keys
                raise HTTPException(
                    status_code=_UNAVAILABLE,
                    detail="Identity provider unavailable; retry shortly",
                )
            self._last_attempt = now
            await self._refresh()

        return self._keys

    async def _refresh(self) -> None:
        url = self._jwks_url()
        self._refresh_count += 1
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                payload = resp.json()
        except httpx.HTTPError as exc:
            # A 4xx/5xx from the identity provider, a timeout or a connection
            # error is an outage, not a bug in this process: 503, never 500.
            log.error("auth.jwks_unavailable", url=url, error=str(exc))
            raise HTTPException(
                status_code=_UNAVAILABLE,
                detail="Identity provider is unavailable",
            ) from exc
        except ValueError as exc:  # malformed JSON body
            log.error("auth.jwks_unparseable", url=url, error=str(exc))
            raise HTTPException(
                status_code=_UNAVAILABLE,
                detail="Identity provider returned an unreadable document",
            ) from exc

        keys = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(keys, list) or not keys:
            log.error("auth.jwks_empty", url=url)
            raise HTTPException(
                status_code=_UNAVAILABLE,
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
            status_code=_UNAVAILABLE,
            detail="Authentication is not configured",
        )


_jwks = _JWKSCache()


def _decode(token: str, key: dict[str, Any]) -> dict[str, Any]:
    """
    Verify signature, expiry, issuer and — when configured — audience.

    Clerk session tokens generally carry no ``aud`` claim, so audience
    verification is conditional; the party binding Clerk actually provides is
    ``azp``, which is checked separately in ``_verify_authorized_party``.

    ``require_exp`` is what closes audit finding S2: python-jose's
    ``_validate_exp`` silently returns when ``exp`` is absent, so without this
    option a token minted with no expiry (or one whose expiry was stripped) is
    accepted forever. Setting ``require_*`` also forces the matching
    ``verify_*`` option on, so a present ``exp`` is still checked against the
    clock.
    """
    options: dict[str, Any] = {
        "verify_aud": bool(settings.CLERK_AUDIENCE),
        "verify_iss": True,
        "verify_exp": True,
        "verify_nbf": True,
        "require_exp": True,
    }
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

    Fail-closed policy (audit S1). The previous version ``return``ed — i.e.
    accepted every token — in two situations:

    1. ``CORS_ORIGINS`` was ``["*"]``, which filtered down to an empty allowlist.
       A wildcard says "any browser may call this API"; it says nothing about
       which application a token was minted for, so it cannot be read as "no
       binding required". It is now a hard misconfiguration error (503), and
       ``Settings`` refuses to construct in production with a wildcard at all.
    2. The token carried no ``azp``. Clerk omits ``azp`` for tokens minted
       outside a browser session, which is precisely the case where the origin
       binding is the only remaining control. Missing ``azp`` is therefore
       rejected by default. ``REQUIRE_TOKEN_AZP=False`` is the deliberate,
       documented escape hatch for a deployment whose tokens legitimately have
       no ``azp``; the production guard refuses to start with it disabled.
    """
    origins = [o.strip() for o in settings.CORS_ORIGINS if o and o.strip()]

    if "*" in origins:
        log.error("auth.azp_wildcard_cors", cors_origins=origins)
        raise HTTPException(
            status_code=_UNAVAILABLE,
            detail=(
                "Authentication is misconfigured: CORS_ORIGINS is a wildcard, so a "
                "token cannot be bound to an authorized party. List the real "
                "frontend origins instead."
            ),
        )

    allowed = {o.rstrip("/") for o in origins}
    if not allowed:
        log.error("auth.azp_empty_cors")
        raise HTTPException(
            status_code=_UNAVAILABLE,
            detail=(
                "Authentication is misconfigured: CORS_ORIGINS is empty, so a token "
                "cannot be bound to an authorized party."
            ),
        )

    azp = payload.get("azp")
    if azp is None:
        # Deliberate decision, not a silent pass. Rejected unless the operator
        # has explicitly opted out via REQUIRE_TOKEN_AZP=False.
        log.warning(
            "auth.azp_missing",
            required=settings.REQUIRE_TOKEN_AZP,
            subject=payload.get("sub"),
        )
        if settings.REQUIRE_TOKEN_AZP:
            raise _unauthorized("Token has no authorized party (azp) claim")
        return

    if str(azp).rstrip("/") not in allowed:
        log.warning("auth.azp_rejected", azp=azp)
        raise _unauthorized("Token was issued for a different application")


def _find_key(keys: list[dict[str, Any]], kid: str) -> dict[str, Any] | None:
    return next((k for k in keys if k.get("kid") == kid), None)


async def _signing_key(kid: str) -> dict[str, Any] | None:
    """
    Resolve ``kid`` to a JWK, allowing at most one rate-limited refetch.

    Bounded on purpose (audit S3): a rejected kid is remembered, so a flood of
    tokens carrying an unknown kid cannot drive an outbound fetch per request.
    """
    if _jwks.is_rejected(kid):
        return None

    matching = _find_key(await _jwks.get(), kid)
    if matching is not None:
        return matching

    # Unknown kid: this may be key rotation, so allow one refetch.
    before = _jwks.last_attempt
    matching = _find_key(await _jwks.get(force=True), kid)
    if matching is not None:
        return matching

    if _jwks.last_attempt > before:
        # The key set is provably current as of this request, so this kid is
        # genuinely unknown: remember it instead of retrying on every request.
        _jwks.remember_rejected(kid)
    return None


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> AuthUser:
    if settings.dev_auth_bypass:
        return _DEV_USER

    if not credentials:
        raise _unauthorized("Not authenticated")

    token = credentials.credentials

    try:
        header = jwt.get_unverified_header(token)
    except JWTError as exc:
        raise _unauthorized("Malformed token") from exc

    kid = header.get("kid")
    if not kid:
        raise _unauthorized("Token missing key id")

    matching = await _signing_key(kid)
    if matching is None:
        raise _unauthorized("Unknown signing key")

    try:
        payload = _decode(token, matching)
    except (JWTError, JWKError) as exc:
        log.warning("auth.token_rejected", error=str(exc))
        raise _unauthorized("Could not validate credentials") from exc

    _verify_authorized_party(payload)

    clerk_user_id = payload.get("sub")
    if not clerk_user_id:
        raise _unauthorized("Token missing subject")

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
    socket with an explicit policy-violation code. Identity-provider outages
    (HTTPException 503) are also mapped to None: the socket is closed rather than
    left half-open, and the reason is logged by the caller.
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
        matching = await _signing_key(kid)
        if matching is None:
            return None
        payload = _decode(token, matching)
        _verify_authorized_party(payload)
    except (JWTError, JWKError):
        return None
    except HTTPException as exc:
        # 503 from the JWKS path: the provider is down or misconfigured. Close
        # the socket; do not leak the internal reason to the client.
        log.warning("auth.ws_unavailable", status=exc.status_code)
        return None

    sub = payload.get("sub")
    if not sub:
        return None
    return AuthUser(
        id=uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:{sub}"),
        clerk_user_id=str(sub),
        email=str(payload.get("email") or ""),
    )
