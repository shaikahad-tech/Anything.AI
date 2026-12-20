"""
Security configuration tests — production guards and WebSocket auth.

These assert that a misconfigured production deployment cannot start, and that
the dev auth bypass cannot be reached from a non-development environment. No
network calls are made: the JWKS fetch is never allowed to run.

Each test names the defect it protects against.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.auth import _DEV_USER, AuthUser, authenticate_websocket, get_current_user
from app.config import Settings, settings

SAFE_SECRET = "a" * 48


def build(**overrides) -> Settings:
    """Construct Settings from explicit values only, ignoring .env and env vars."""
    base = dict(
        ENVIRONMENT="production",
        DEBUG=False,
        SECRET_KEY=SAFE_SECRET,
        CLERK_SECRET_KEY="sk_live_example",
        CLERK_ISSUER="https://clerk.example.com",
        CORS_ORIGINS=["https://app.example.com"],
        NEO4J_PASSWORD="a-real-graph-password",
        S3_SECRET_KEY="a-real-blob-secret",
    )
    base.update(overrides)
    return Settings(_env_file=None, **base)


@pytest.fixture
def no_dev_bypass(monkeypatch):
    """
    Force ``settings.dev_auth_bypass`` off for the duration of a test, so the
    token checks run regardless of how the suite's environment is configured.
    """
    monkeypatch.setattr(type(settings), "dev_auth_bypass", property(lambda self: False))
    return settings


# ---------------------------------------------------------------------------
# Production guards
# ---------------------------------------------------------------------------


def test_production_settings_construct_when_safe():
    """
    Guards against an over-strict guard that would block a legitimate production
    deployment from starting.
    """
    s = build()
    assert s.ENVIRONMENT == "production"
    assert s.auth_configured is True


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"DEBUG": True}, "DEBUG"),
        ({"SECRET_KEY": "dev-secret-key-change-in-production-min32"}, "SECRET_KEY"),
        ({"CLERK_SECRET_KEY": ""}, "CLERK_SECRET_KEY"),
        ({"CLERK_ISSUER": ""}, "CLERK_ISSUER"),
        ({"CORS_ORIGINS": ["*"]}, "CORS_ORIGINS"),
        ({"NEO4J_PASSWORD": "rabbitholepass"}, "NEO4J_PASSWORD"),
        ({"S3_SECRET_KEY": "minioadmin"}, "S3_SECRET_KEY"),
    ],
)
def test_production_refuses_unsafe_configuration(overrides, needle):
    """
    Guards the original hole where a production deployment could boot with
    development defaults: DEBUG on, the default signing key, and no Clerk
    configuration, which together made the dev bypass live in production.
    """
    with pytest.raises(ValidationError) as excinfo:
        build(**overrides)
    assert needle in str(excinfo.value)
    assert "unsafe production configuration" in str(excinfo.value)


def test_production_reports_every_problem_at_once():
    """
    Guards against the whack-a-mole startup loop where an operator fixes one
    unsafe value only to be told about the next one on the following boot.
    """
    with pytest.raises(ValidationError) as excinfo:
        build(
            DEBUG=True, SECRET_KEY="dev-secret-key-change-in-production-min32", CLERK_SECRET_KEY=""
        )
    message = str(excinfo.value)
    assert "DEBUG" in message
    assert "SECRET_KEY" in message
    assert "CLERK_SECRET_KEY" in message


@pytest.mark.parametrize("env", ["development", "test"])
def test_non_production_settings_allow_development_defaults(env):
    """
    Guards local usability: the guards must apply to production only, so a
    developer can still boot with the defaults.
    """
    s = Settings(_env_file=None, ENVIRONMENT=env, DEBUG=True)
    assert s.ENVIRONMENT == env


# ---------------------------------------------------------------------------
# Dev auth bypass gating
# ---------------------------------------------------------------------------


def test_dev_auth_bypass_is_impossible_in_production():
    """
    Guards the bypass itself: it used to be gated on DEBUG alone, so a production
    deployment with DEBUG=true and no Clerk key accepted every request as one
    synthetic user. The production validator blocks that combination outright;
    the gate is defence in depth, so it is tested on the pathological state the
    validator would normally refuse to build.
    """
    # A constructible production config never bypasses.
    assert build().dev_auth_bypass is False

    # Force the unsafe state past the validator (assignment skips validation)
    # and confirm the bypass gate itself still refuses.
    unsafe = build()
    unsafe.DEBUG = True
    unsafe.CLERK_SECRET_KEY = ""
    assert unsafe.dev_auth_bypass is False


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"ENVIRONMENT": "development", "DEBUG": True, "CLERK_SECRET_KEY": ""}, True),
        ({"ENVIRONMENT": "development", "DEBUG": False, "CLERK_SECRET_KEY": ""}, False),
        ({"ENVIRONMENT": "development", "DEBUG": True, "CLERK_SECRET_KEY": "sk_test"}, False),
        ({"ENVIRONMENT": "test", "DEBUG": True, "CLERK_SECRET_KEY": ""}, False),
        ({"ENVIRONMENT": "staging_typo", "DEBUG": True, "CLERK_SECRET_KEY": ""}, "invalid"),
    ],
)
def test_dev_auth_bypass_requires_all_three_conditions(overrides, expected):
    """
    Guards the exact gate: bypass needs development AND debug AND no Clerk
    secret. Any unknown ENVIRONMENT value must be rejected outright rather than
    silently treated as non-production.
    """
    if expected == "invalid":
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **overrides)
        return
    assert Settings(_env_file=None, **overrides).dev_auth_bypass is expected


def test_auth_configured_requires_both_clerk_values():
    """
    Guards the readiness signal: a half-configured Clerk (secret but no issuer)
    must not report authentication as configured, because issuer checks are on.
    """
    assert build(CLERK_SECRET_KEY="sk", CLERK_ISSUER="https://i").auth_configured is True

    half = build()
    half.CLERK_ISSUER = ""
    assert half.auth_configured is False
    half = build()
    half.CLERK_SECRET_KEY = ""
    assert half.auth_configured is False


# ---------------------------------------------------------------------------
# WebSocket authentication
# ---------------------------------------------------------------------------


async def test_websocket_auth_returns_none_without_a_token(no_dev_bypass):
    """
    Guards the WebSocket handshake: a missing token must return None so the
    caller can close with a policy-violation code — it must not raise, which
    would surface as an unhandled error on the socket.
    """
    assert await authenticate_websocket(None) is None
    assert await authenticate_websocket("") is None


@pytest.mark.parametrize(
    "token",
    ["not-a-jwt", "a.b.c", "eyJhbGciOiJSUzI1NiJ9.not-base64.sig"],
)
async def test_websocket_auth_returns_none_for_malformed_tokens(no_dev_bypass, token):
    """
    Guards against a malformed token raising out of the socket handler instead of
    being rejected cleanly.
    """
    assert await authenticate_websocket(token) is None


async def test_websocket_auth_returns_none_when_key_id_is_missing(no_dev_bypass):
    """
    Guards the JWKS lookup: a token with no ``kid`` cannot be matched to a
    signing key, so it must be rejected without any network fetch.
    """
    from jose import jwt

    token = jwt.encode({"sub": "user_1"}, "secret", algorithm="HS256", headers={"kid": ""})
    assert await authenticate_websocket(token) is None


async def test_websocket_auth_bypass_returns_the_dev_user(monkeypatch):
    """
    Documents the bypass path itself: when the gate is open the dev user is
    returned, so local development needs no identity provider.
    """
    monkeypatch.setattr(type(settings), "dev_auth_bypass", property(lambda self: True))
    assert await authenticate_websocket(None) == _DEV_USER
    assert _DEV_USER.is_dev is True


async def test_websocket_auth_never_fetches_jwks_without_a_usable_token(no_dev_bypass, monkeypatch):
    """
    Guards against a network call on the unauthenticated path — an anonymous
    socket connection must not be able to trigger an identity-provider fetch.
    """
    from app import auth as auth_mod

    async def boom(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("JWKS must not be fetched without a usable token")

    monkeypatch.setattr(auth_mod._jwks, "get", boom)
    assert await authenticate_websocket(None) is None
    assert await authenticate_websocket("garbage") is None


# ---------------------------------------------------------------------------
# HTTP authentication
# ---------------------------------------------------------------------------


async def test_http_auth_rejects_missing_credentials_with_401(no_dev_bypass):
    """
    Guards against an unauthenticated HTTP request being let through: it must be
    a 401 with a WWW-Authenticate challenge, not a 500 or a silent pass.
    """
    with pytest.raises(HTTPException) as excinfo:
        await get_current_user(None)
    assert excinfo.value.status_code == 401
    assert excinfo.value.headers == {"WWW-Authenticate": "Bearer"}


async def test_http_auth_returns_dev_user_when_bypass_is_open(monkeypatch):
    """
    Documents the local-development path for the HTTP dependency as well.
    """
    monkeypatch.setattr(type(settings), "dev_auth_bypass", property(lambda self: True))
    assert await get_current_user(None) == _DEV_USER


def test_auth_user_dev_flag_is_derived_from_the_clerk_id():
    """
    Guards the ``is_dev`` flag drifting away from the synthetic dev user: it must
    be True only for the literal ``dev_user`` clerk id.
    """
    assert _DEV_USER.is_dev is True
    other = AuthUser(id=uuid.uuid4(), clerk_user_id="user_2abc", email="a@b.c")
    assert other.is_dev is False


def test_dev_user_id_is_fixed():
    """
    Guards against the synthetic dev user getting a random id, which would make
    locally created rows unreachable after a restart.
    """
    assert _DEV_USER.id == uuid.UUID("00000000-0000-0000-0000-000000000001")
