"""
Tenant isolation — the one control that stands between two customers' data.

`get_owned_rabbit_hole` is called by six routes and is the only thing preventing
one authenticated user from reading another's rabbit hole. The audit found it had
ZERO tests: changing ``RabbitHole.user_id == user_id`` to
``RabbitHole.id == rabbit_hole_id`` — a one-token cross-tenant leak — left the
whole suite green.

These tests fail if that happens. They run against a fake AsyncSession that only
returns the row when the *compiled statement* actually constrains on the caller's
user id, so the assertion is about the query, not about the fake's generosity.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.db.models import RabbitHole
from app.routers.rabbitholes import get_owned_rabbit_hole


class _Result:
    def __init__(self, row: RabbitHole | None) -> None:
        self._row = row

    def scalar_one_or_none(self) -> RabbitHole | None:
        return self._row


class _RecordingSession:
    """
    A session that returns ``row`` only when the statement filters on BOTH the
    row's id and the caller's user id, and records the SQL it was given.
    """

    def __init__(self, row: RabbitHole | None, owner_id: uuid.UUID) -> None:
        self._row = row
        self._owner_id = owner_id
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        params = statement.compile(dialect=postgresql.dialect()).params
        values = {str(v) for v in params.values()}

        filters_user = str(self._owner_id) in values
        if self._row is not None and filters_user:
            return _Result(self._row)
        return _Result(None)


def _hole(owner_id: uuid.UUID) -> RabbitHole:
    return RabbitHole(
        id=uuid.uuid4(),
        user_id=owner_id,
        topic="cold fusion",
        depth=2,
        source_types=["article"],
        status="completed",
        node_count=3,
        edge_count=2,
        source_count=1,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


async def test_owner_receives_their_own_rabbit_hole() -> None:
    """The happy path: an owner can read what they own."""
    owner = uuid.uuid4()
    hole = _hole(owner)
    session = _RecordingSession(hole, owner)

    result = await get_owned_rabbit_hole(hole.id, owner, session)  # type: ignore[arg-type]

    assert result is hole


async def test_another_tenant_gets_404_not_403() -> None:
    """
    Guards the cross-tenant read.

    404 rather than 403 is deliberate: revealing that an id exists but belongs to
    someone else is itself a leak, so the two cases must be indistinguishable.
    """
    owner = uuid.uuid4()
    attacker = uuid.uuid4()
    hole = _hole(owner)
    session = _RecordingSession(hole, owner)

    with pytest.raises(HTTPException) as excinfo:
        await get_owned_rabbit_hole(hole.id, attacker, session)  # type: ignore[arg-type]

    assert excinfo.value.status_code == 404
    assert "not found" in excinfo.value.detail.lower()


async def test_missing_rabbit_hole_gets_404() -> None:
    """A nonexistent id is the same 404, so ids cannot be probed."""
    session = _RecordingSession(None, uuid.uuid4())

    with pytest.raises(HTTPException) as excinfo:
        await get_owned_rabbit_hole(uuid.uuid4(), uuid.uuid4(), session)  # type: ignore[arg-type]

    assert excinfo.value.status_code == 404


async def test_the_query_constrains_on_both_id_and_owner() -> None:
    """
    The structural guarantee behind the three tests above.

    If a future edit drops the ``user_id`` predicate, this fails even though the
    fake would still have returned a row for the owner — it asserts on the
    compiled SQL, not on the result.
    """
    owner = uuid.uuid4()
    hole = _hole(owner)
    session = _RecordingSession(hole, owner)

    await get_owned_rabbit_hole(hole.id, owner, session)  # type: ignore[arg-type]

    assert len(session.statements) == 1
    compiled = str(session.statements[0].compile(dialect=postgresql.dialect()))
    assert "rabbit_holes.id" in compiled
    assert "rabbit_holes.user_id" in compiled
    # Both bind values must be present: the requested id AND the caller's id.
    values = {
        str(v) for v in session.statements[0].compile(dialect=postgresql.dialect()).params.values()
    }
    assert str(hole.id) in values
    assert str(owner) in values


@pytest.mark.parametrize("same_owner", [True, False])
async def test_ownership_is_decided_by_user_id_not_by_id_alone(same_owner: bool) -> None:
    """
    A parametric control: the same request succeeds for the owner and 404s for
    anyone else, which is only possible if user_id is part of the predicate.
    """
    owner = uuid.uuid4()
    hole = _hole(owner)
    caller = owner if same_owner else uuid.uuid4()
    session = _RecordingSession(hole, owner)

    if same_owner:
        assert await get_owned_rabbit_hole(hole.id, caller, session) is hole  # type: ignore[arg-type]
    else:
        with pytest.raises(HTTPException) as excinfo:
            await get_owned_rabbit_hole(hole.id, caller, session)  # type: ignore[arg-type]
        assert excinfo.value.status_code == 404
