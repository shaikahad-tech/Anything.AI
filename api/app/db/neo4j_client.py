"""Neo4j driver — async singleton with retry and a query-safety helper."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

import structlog
from neo4j import AsyncDriver, AsyncGraphDatabase
from neo4j.exceptions import ServiceUnavailable, SessionExpired, TransientError

from app.config import settings

log = structlog.get_logger(__name__)

_driver: AsyncDriver | None = None

RETRYABLE = (ServiceUnavailable, SessionExpired, TransientError)


def get_driver() -> AsyncDriver:
    global _driver
    if _driver is None:
        _driver = AsyncGraphDatabase.driver(
            settings.NEO4J_URI,
            auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
            max_connection_pool_size=50,
            connection_acquisition_timeout=30,
        )
    return _driver


@asynccontextmanager
async def neo4j_session() -> Any:
    async with get_driver().session() as session:
        yield session


async def close_driver() -> None:
    global _driver
    if _driver is not None:
        await _driver.close()
        _driver = None


async def verify_connectivity() -> bool:
    try:
        await get_driver().verify_connectivity()
        return True
    except Exception as exc:
        log.warning("neo4j.unreachable", error=str(exc))
        return False


async def run_query(
    query: str,
    parameters: dict[str, Any] | None = None,
    *,
    max_attempts: int = 3,
) -> list[dict[str, Any]]:
    """
    Execute a parameterized Cypher query and return plain dicts.

    Retries transient driver errors only. Never retries a query error, because a
    malformed statement will fail identically on every attempt.

    NEVER build Cypher by interpolating user input. Node labels and relationship
    types must come from the ``NodeLabel`` / ``EdgeType`` enums — see
    ``app.services.graph``, which validates them before they reach this function.
    """
    last: Exception | None = None
    for attempt in range(max_attempts):
        try:
            async with neo4j_session() as session:
                result = await session.run(query, parameters or {})
                return [dict(record) async for record in result]
        except RETRYABLE as exc:
            last = exc
            if attempt < max_attempts - 1:
                await asyncio.sleep(0.5 * (2**attempt))
    raise RuntimeError(f"Neo4j query failed after {max_attempts} attempts: {last}")
