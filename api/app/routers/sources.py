"""Sources / credibility endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select

from app.auth import CurrentUser
from app.db.models import RabbitHole, Source
from app.deps import DBDep
from rhm_shared_types.models import (
    CredibilityBreakdown,
    CredibilityResponse,
    SourceResponse,
    SourceType,
)

router = APIRouter(tags=["sources"])


@router.get("/sources/{source_id}", response_model=SourceResponse)
async def get_source(
    source_id: uuid.UUID,
    user: CurrentUser,
    db: DBDep,
) -> SourceResponse:
    source = await _get_owned_source(source_id, user.id, db)
    return SourceResponse.model_validate(source)


@router.get("/sources/{source_id}/credibility", response_model=CredibilityResponse)
async def get_source_credibility(
    source_id: uuid.UUID,
    user: CurrentUser,
    db: DBDep,
) -> CredibilityResponse:
    source = await _get_owned_source(source_id, user.id, db)

    # A source is only reachable if it belongs to a rabbit hole this user owns.
    # The original query selected by source id alone — an IDOR across tenants.
    try:
        source_type = SourceType(source.source_type)
    except ValueError:
        source_type = SourceType.ARTICLE

    return CredibilityResponse(
        source_id=source.id,
        url=source.url,
        source_type=source_type,
        credibility_score=source.credibility_score,
        bias_score=source.bias_score,
        retrieved_at=source.retrieved_at,
        breakdown=CredibilityBreakdown(),
    )


async def _get_owned_source(source_id: uuid.UUID, user_id: uuid.UUID, db) -> Source:
    result = await db.execute(
        select(Source)
        .join(RabbitHole, RabbitHole.id == Source.rabbit_hole_id)
        .where(Source.id == source_id, RabbitHole.user_id == user_id)
    )
    source = result.scalar_one_or_none()
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found")
    return source
