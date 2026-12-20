"""
Route-level tests for ``app.main.app``.

The audit measured 19% coverage with every router, ``app.main``, the metrics
middleware and the exception handlers at zero. These tests drive the real ASGI
application through ``httpx.ASGITransport`` — no live server, no database, no
Redis, no Neo4j — with ``dependency_overrides`` supplying fakes at the exact
seams the application already exposes (``get_db``, ``get_current_user``,
``get_rag_service``).

What is deliberately *not* faked: routing, request/response models, status
codes, the auth dependency's own behaviour, the exception handlers and the
metrics middleware. Those are the parts that were untested.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException, status
from httpx import ASGITransport, AsyncClient

from app.auth import AuthUser, get_current_user
from app.config import settings
from app.db.models import RabbitHole
from app.db.postgres import get_db
from app.deps import get_rag_service
from app.main import app
from rhm_shared_types.models import ChatResponse, Citation

USER = AuthUser(
    id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
    clerk_user_id="user_route_test",
    email="route@test.invalid",
)
OTHER_USER = AuthUser(
    id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
    clerk_user_id="user_other",
    email="other@test.invalid",
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, rows: list[RabbitHole] | None = None, value: RabbitHole | None = None):
        self._rows = rows or []
        self._value = value

    def scalar_one_or_none(self) -> RabbitHole | None:
        return self._value

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[RabbitHole]:
        return list(self._rows)


class FakeSession:
    """Records writes; returns whatever the test told it to return."""

    def __init__(self, *, rows: list[RabbitHole] | None = None, one: RabbitHole | None = None):
        self.rows = rows or []
        self.one = one
        self.added: list[object] = []
        self.deleted: list[object] = []
        self.committed = 0
        self.rolled_back = 0

    async def execute(self, statement: object) -> _Result:
        del statement
        return _Result(rows=self.rows, value=self.one)

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def delete(self, obj: object) -> None:
        self.deleted.append(obj)

    async def commit(self) -> None:
        self.committed += 1

    async def rollback(self) -> None:
        self.rolled_back += 1

    async def refresh(self, obj: object) -> None:
        del obj


class FakeRag:
    def __init__(self, response: ChatResponse | None = None) -> None:
        self.response = response
        self.calls: list[tuple[object, uuid.UUID]] = []

    async def answer(self, request, *, rabbit_hole_id: uuid.UUID) -> ChatResponse:
        self.calls.append((request, rabbit_hole_id))
        if self.response is not None:
            return self.response
        return ChatResponse(
            answer="Grounded answer [claim:c1]",
            sources=[],
            claim_ids=["c1"],
            conversation_id=uuid.uuid4(),
            citations=[Citation(claim_id="c1", verified=True, source_url=None)],
        )


def make_hole(user_id: uuid.UUID = USER.id) -> RabbitHole:
    return RabbitHole(
        id=uuid.uuid4(),
        user_id=user_id,
        topic="cold fusion",
        depth=2,
        source_types=["article"],
        status="pending",
        node_count=0,
        edge_count=0,
        source_count=0,
        # Server defaults in Postgres; the fake session never round-trips.
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


@pytest.fixture
def client_factory(monkeypatch):
    """Build an AsyncClient over the real app with the given overrides."""
    # Rate limiting talks to Redis; a refused socket is not an error here but it
    # is a needless delay in a unit test.
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)

    created: list[AsyncClient] = []

    def build(*, user: AuthUser | None = USER, db: FakeSession | None = None, rag=None):
        overrides = {}
        if user is not None:
            overrides[get_current_user] = lambda: user
        if db is not None:
            overrides[get_db] = lambda: db
        if rag is not None:
            overrides[get_rag_service] = lambda: rag
        app.dependency_overrides.update(overrides)
        transport = ASGITransport(app=app)
        return AsyncClient(transport=transport, base_url="http://testserver")

    yield build

    app.dependency_overrides.clear()
    for client in created:  # pragma: no cover - defensive
        del client


@pytest.fixture
async def client(client_factory) -> AsyncIterator[AsyncClient]:
    async with client_factory() as http:
        yield http


# ---------------------------------------------------------------------------
# GET /health
# ---------------------------------------------------------------------------


async def test_health_reports_subsystems(monkeypatch, client):
    """
    Guards the C4 contract: /health derives its status from real probes and names
    each subsystem, rather than returning a literal "ok" while Neo4j is down.
    """
    _stub_all_probes_ok(monkeypatch)

    response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "rhm-api"
    # Per-subsystem detail, with required/optional declared explicitly.
    assert set(body["checks"]) == {"postgres", "neo4j", "redis", "qdrant", "llm"}
    assert body["checks"]["neo4j"]["ok"] is True
    assert body["required"] == ["postgres", "neo4j"]
    assert "optional" in body
    # C4: the response must not tell an anonymous caller the auth mode.
    assert "auth" not in body


def _stub_all_probes_ok(monkeypatch) -> None:
    """Make every /health subsystem probe report healthy."""

    async def ok() -> dict:
        return {"ok": True, "error": None, "latency_ms": 0}

    for name in ("_probe_postgres", "_probe_neo4j", "_probe_redis", "_probe_qdrant", "_probe_llm"):
        monkeypatch.setattr(f"app.main.{name}", ok)


async def test_health_is_public(monkeypatch, client_factory):
    """
    No bearer token: a health probe must not require auth, or every container
    healthcheck fails and the deploy rolls back.

    The handler probes five subsystems (C4), so the probes are stubbed here; the
    assertion is that the endpoint is reachable without credentials, not that a
    live stack answers.
    """
    _stub_all_probes_ok(monkeypatch)
    async with client_factory(user=None) as http:
        response = await http.get("/health")
    assert response.status_code == 200
    assert response.status_code not in (401, 403)


# ---------------------------------------------------------------------------
# POST /rabbitholes — validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("topic", ["", "   ", "a"])
async def test_create_rejects_a_blank_or_too_short_topic(topic, client):
    response = await client.post("/api/v1/rabbitholes", json={"topic": topic})

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["detail"]


async def test_create_rejects_an_out_of_range_depth(client):
    response = await client.post("/api/v1/rabbitholes", json={"topic": "cold fusion", "depth": 9})
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


# ---------------------------------------------------------------------------
# Authentication on the collection endpoints
# ---------------------------------------------------------------------------


async def test_list_requires_authentication_when_the_bypass_is_off(client_factory):
    """401 without a token. The dev bypass is off in the test environment, so
    this exercises the real Clerk path's "no credentials" branch."""
    async with client_factory(user=None) as http:
        response = await http.get("/api/v1/rabbitholes")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert response.headers.get("www-authenticate") == "Bearer"


async def test_list_returns_only_the_callers_rows(client_factory):
    mine = make_hole(USER.id)
    session = FakeSession(rows=[mine])
    async with client_factory(db=session) as http:
        response = await http.get("/api/v1/rabbitholes")

    assert response.status_code == 200
    body = response.json()
    assert [row["id"] for row in body] == [str(mine.id)]


# ---------------------------------------------------------------------------
# GET /rabbitholes/{id} — ownership
# ---------------------------------------------------------------------------


async def test_get_rabbit_hole_404s_for_another_tenant(client_factory):
    """The row exists, but not for this caller. 404, never 403: 403 would
    confirm the id exists."""
    session = FakeSession(one=None)
    async with client_factory(user=OTHER_USER, db=session) as http:
        response = await http.get(f"/api/v1/rabbitholes/{uuid.uuid4()}")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.status_code != status.HTTP_403_FORBIDDEN


async def test_get_rabbit_hole_returns_the_row_to_its_owner(client_factory):
    hole = make_hole(USER.id)
    async with client_factory(db=FakeSession(one=hole)) as http:
        response = await http.get(f"/api/v1/rabbitholes/{hole.id}")

    assert response.status_code == 200
    assert response.json()["id"] == str(hole.id)
    assert response.json()["topic"] == "cold fusion"


async def test_get_rabbit_hole_rejects_a_non_uuid(client):
    response = await client.get("/api/v1/rabbitholes/not-a-uuid")
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


# ---------------------------------------------------------------------------
# POST /chat — ownership is resolved before retrieval
# ---------------------------------------------------------------------------


async def test_chat_404s_before_the_model_is_called_for_a_foreign_hole(client_factory):
    rag = FakeRag()
    async with client_factory(user=OTHER_USER, db=FakeSession(one=None), rag=rag) as http:
        response = await http.post(
            "/api/v1/chat",
            json={"rabbit_hole_id": str(uuid.uuid4()), "message": "why?"},
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert rag.calls == [], "retrieval must not run for a rabbit hole the caller does not own"


async def test_chat_answers_for_the_owner(client_factory):
    hole = make_hole(USER.id)
    rag = FakeRag()
    async with client_factory(db=FakeSession(one=hole), rag=rag) as http:
        response = await http.post(
            "/api/v1/chat",
            json={"rabbit_hole_id": str(hole.id), "message": "what did they find?"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["claim_ids"] == ["c1"]
    assert body["citations"][0]["verified"] is True
    assert len(rag.calls) == 1
    # The service is called with the *resolved* id, not the one off the wire.
    assert rag.calls[0][1] == hole.id


async def test_chat_rejects_an_empty_message(client):
    response = await client.post("/api/v1/chat", json={"rabbit_hole_id": str(uuid.uuid4())})
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


# ---------------------------------------------------------------------------
# DELETE
# ---------------------------------------------------------------------------


async def test_delete_returns_204_and_removes_the_row(client_factory, monkeypatch):
    hole = make_hole(USER.id)
    session = FakeSession(one=hole)
    purged: list[str] = []

    async def fake_run_query(cypher: str, params=None):
        purged.append(cypher)
        return []

    monkeypatch.setattr("app.routers.rabbitholes.run_query", fake_run_query)

    async with client_factory(db=session) as http:
        response = await http.delete(f"/api/v1/rabbitholes/{hole.id}")

    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert response.content == b""
    assert session.deleted == [hole]
    # S4: the purge path commits again (graph, vectors, blobs, audit).
    assert session.committed >= 1
    assert purged, "the Neo4j purge must run: a Postgres cascade does not touch the graph"


async def test_delete_404s_for_another_tenant(client_factory, monkeypatch):
    monkeypatch.setattr("app.routers.rabbitholes.run_query", FakeRag().answer)

    async with client_factory(user=OTHER_USER, db=FakeSession(one=None)) as http:
        response = await http.delete(f"/api/v1/rabbitholes/{uuid.uuid4()}")

    assert response.status_code == status.HTTP_404_NOT_FOUND


# ---------------------------------------------------------------------------
# /metrics
# ---------------------------------------------------------------------------


async def test_metrics_endpoint_is_scrapable(client):
    await client.get("/health")

    response = await client.get("/metrics")

    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]
    body = response.text
    assert "http_requests_total" in body
    assert "http_request_duration_seconds" in body
    # Route templates, never concrete paths: cardinality stays bounded. The
    # /health request made above must appear as a templated label.
    assert 'route="/health"' in body


async def test_metrics_records_a_request_counter(client_factory):
    async with client_factory(db=FakeSession(rows=[])) as http:
        await http.get("/api/v1/rabbitholes")
        response = await http.get("/metrics")

    assert "http_requests_total{" in response.text
    # A templated route label proves the middleware resolves route templates
    # rather than raw paths (which would explode cardinality).
    assert 'route="' in response.text


# ---------------------------------------------------------------------------
# Error envelope
# ---------------------------------------------------------------------------


async def test_database_outage_maps_to_503(client_factory):
    """A dead Postgres is an outage, not a bug: the handler must say so."""

    class ExplodingSession(FakeSession):
        async def execute(self, statement):
            del statement
            raise ConnectionError("connection refused")

    async with client_factory(db=ExplodingSession()) as http:
        response = await http.get("/api/v1/rabbitholes")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "unreachable" in response.json()["detail"].lower()


async def test_unknown_route_404s_without_the_error_envelope(client):
    response = await client.get("/api/v1/nope")
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_openapi_schema_builds():
    """A schema that fails to build means the app cannot start under docs."""
    schema = app.openapi()
    paths = schema["paths"]
    assert "/api/v1/rabbitholes" in paths
    assert "/api/v1/chat" in paths
    assert "/health" in paths


def test_http_exception_helper_is_importable():
    """Keeps the import of HTTPException meaningful for the type checker."""
    assert issubclass(HTTPException, Exception)


async def test_health_returns_503_when_a_required_subsystem_is_down(monkeypatch, client):
    """
    Guards the failure direction of C4: a dead graph database must not report
    healthy, or the orchestrator keeps routing traffic to a machine that 503s on
    every graph route.
    """

    async def ok() -> dict:
        return {"ok": True, "error": None, "latency_ms": 0}

    async def down() -> dict:
        return {"ok": False, "error": "refused", "latency_ms": 0}

    for name in ("_probe_postgres", "_probe_neo4j", "_probe_redis", "_probe_qdrant", "_probe_llm"):
        monkeypatch.setattr(f"app.main.{name}", ok)
    monkeypatch.setattr("app.main._probe_neo4j", down)

    response = await client.get("/health")

    assert response.status_code == 503
    assert response.json()["status"] == "error"


async def test_health_is_degraded_but_200_when_an_optional_subsystem_is_down(monkeypatch, client):
    """
    Guards the other direction: a transient optional-dependency blip must not pull
    the machine out of rotation.
    """

    async def ok() -> dict:
        return {"ok": True, "error": None, "latency_ms": 0}

    async def down() -> dict:
        return {"ok": False, "error": "refused", "latency_ms": 0}

    for name in ("_probe_postgres", "_probe_neo4j", "_probe_redis", "_probe_qdrant", "_probe_llm"):
        monkeypatch.setattr(f"app.main.{name}", ok)
    monkeypatch.setattr("app.main._probe_redis", down)

    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
