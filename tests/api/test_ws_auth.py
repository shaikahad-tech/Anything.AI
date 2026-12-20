"""
WebSocket authentication.

The audit found that replacing ``authenticate_websocket`` with ``return None``
left 28 of 29 security tests green, because every rejection test asserted only
that the function returned ``None`` — which a function that always returns
``None`` satisfies perfectly.

These tests exercise the POSITIVE path and the forgery paths, so the function has
to actually verify a signature to pass them.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from jose import jwt

from app.auth import authenticate_websocket
from app.config import settings

# A throwaway RSA keypair is generated per module. It signs the tokens these
# tests mint; nothing here touches a real identity provider.

ISSUER = "https://clerk.example.test"
KID = "test-key-1"


@pytest.fixture(scope="module")
def rsa_key() -> Any:
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def public_jwk(rsa_key: Any) -> dict[str, Any]:
    from jose import jwk as jose_jwk

    # The JWKS must serve the PUBLIC half: a private-key JWK makes jose attempt
    # verification with a private key, which fails (and warns).
    key = jose_jwk.construct(rsa_key.public_key(), algorithm="RS256")
    data = key.to_dict()
    data["kid"] = KID
    data["use"] = "sig"
    data["alg"] = "RS256"
    return data


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-dev auth with a known issuer and a non-wildcard origin allowlist."""
    # `dev_auth_bypass` is a property, so it is patched on the type; the rest are
    # pydantic fields stored on the INSTANCE, so patching the class has no effect.
    monkeypatch.setattr(type(settings), "dev_auth_bypass", property(lambda self: False))
    monkeypatch.setattr(settings, "CLERK_ISSUER", ISSUER)
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["https://app.example.test"])
    monkeypatch.setattr(settings, "REQUIRE_TOKEN_AZP", True)
    monkeypatch.setattr(settings, "CLERK_AUDIENCE", "")


@pytest.fixture(autouse=True)
def jwks(monkeypatch: pytest.MonkeyPatch, public_jwk: dict[str, Any]) -> None:
    """Serve the test key from the cache without any network call."""

    async def fake_get(*, force: bool = False) -> list[dict[str, Any]]:
        return [public_jwk]

    import app.auth as auth_module

    monkeypatch.setattr(auth_module._jwks, "get", fake_get)


def _pem(private_key: Any) -> bytes:
    """
    Serialise the signing key to PEM bytes.

    python-jose only accepts a private-key *object* from 3.5 onward; the pinned
    3.4.0 raises `JWSError: Unable to parse an RSA_JWK from key` before the code
    under test runs. Passing PEM bytes works on every version, which is why the
    suite must do it this way — otherwise it passes on a developer's machine and
    fails in CI, which is the worst possible outcome for a security test.
    """
    from cryptography.hazmat.primitives import serialization

    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def mint(rsa_key: Any, **overrides: Any) -> str:
    claims: dict[str, Any] = {
        "sub": "user_2testsubject",
        "iss": ISSUER,
        "exp": 4_102_444_800,  # 2100-01-01
        "iat": 1_700_000_000,
        "azp": "https://app.example.test",
    }
    claims.update(overrides)
    return jwt.encode(claims, _pem(rsa_key), algorithm="RS256", headers={"kid": KID})


async def test_a_valid_token_authenticates(rsa_key: Any) -> None:
    """The positive path. Without this, a function returning None would pass."""
    token = mint(rsa_key)

    user = await authenticate_websocket(token)

    assert user is not None
    assert user.clerk_user_id == "user_2testsubject"


async def test_the_same_subject_maps_to_a_stable_uuid(rsa_key: Any) -> None:
    """Identity must be deterministic, so the same user gets the same row."""
    first = await authenticate_websocket(mint(rsa_key))
    second = await authenticate_websocket(mint(rsa_key))

    assert first is not None and second is not None
    assert first.id == second.id
    assert isinstance(first.id, uuid.UUID)


async def test_a_forged_signature_is_rejected(rsa_key: Any) -> None:
    """A token signed with a different key must not authenticate."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    attacker_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forged = jwt.encode(
        {"sub": "user_2testsubject", "iss": ISSUER, "exp": 4_102_444_800},
        _pem(attacker_key),
        algorithm="RS256",
        headers={"kid": KID},
    )

    assert await authenticate_websocket(forged) is None


async def test_an_unsigned_token_is_rejected(rsa_key: Any) -> None:
    """alg:none must never be accepted."""
    unsigned = jwt.encode(
        {"sub": "user_2testsubject", "iss": ISSUER, "exp": 4_102_444_800},
        "secret",
        algorithm="HS256",
        headers={"kid": KID},
    )

    assert await authenticate_websocket(unsigned) is None


async def test_an_expired_token_is_rejected(rsa_key: Any) -> None:
    """exp is enforced, not merely present."""
    expired = mint(rsa_key, exp=1_000_000_000)

    assert await authenticate_websocket(expired) is None


async def test_a_token_with_no_expiry_is_rejected(rsa_key: Any) -> None:
    """
    Guards S2.

    python-jose only validates ``exp`` when the claim is present, so a token
    without one was previously accepted forever. ``_decode`` now passes
    ``require_exp``, which this test pins.
    """
    token = jwt.encode(
        {"sub": "user_2testsubject", "iss": ISSUER},
        _pem(rsa_key),
        algorithm="RS256",
        headers={"kid": KID},
    )

    assert await authenticate_websocket(token) is None


async def test_an_unknown_kid_is_rejected(rsa_key: Any) -> None:
    """A kid we do not have a key for must not authenticate."""
    token = jwt.encode(
        {"sub": "user_2testsubject", "iss": ISSUER, "exp": 4_102_444_800},
        _pem(rsa_key),
        algorithm="RS256",
        headers={"kid": "not-a-real-kid"},
    )

    assert await authenticate_websocket(token) is None


async def test_a_token_from_another_issuer_is_rejected(rsa_key: Any) -> None:
    """issuer verification, not just signature verification."""
    token = mint(rsa_key, iss="https://someone-else.example.test")

    assert await authenticate_websocket(token) is None


async def test_a_token_for_another_origin_is_rejected(rsa_key: Any) -> None:
    """
    Guards S1: the azp binding.

    A token minted for a different application on the same Clerk instance must
    not be replayable here. Without this check, ``iss`` alone is not enough —
    it identifies the instance, which every origin on it shares.
    """
    token = mint(rsa_key, azp="https://evil.example.test")

    assert await authenticate_websocket(token) is None


async def test_a_token_with_no_azp_is_rejected_when_required(rsa_key: Any) -> None:
    """Guards the other half of S1: a missing azp was skipped, not rejected."""
    token = jwt.encode(
        {"sub": "user_2testsubject", "iss": ISSUER, "exp": 4_102_444_800},
        _pem(rsa_key),
        algorithm="RS256",
        headers={"kid": KID},
    )

    assert await authenticate_websocket(token) is None


@pytest.mark.parametrize("token", [None, "", "not-a-jwt", "a.b.c"])
async def test_malformed_tokens_return_none_without_raising(token: str | None) -> None:
    """A bad handshake closes the socket cleanly; it never raises into the hub."""
    assert await authenticate_websocket(token) is None
