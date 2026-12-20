"""Narrator + Devil's Advocate endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status

from app.auth import CurrentUser
from app.deps import DBDep
from app.middleware.rate_limit import llm_limiter
from app.routers.rabbitholes import get_owned_rabbit_hole
from app.services.narrator import NarratorService
from rhm_llm_client import LLMNotConfigured
from rhm_shared_types.models import NarrativeResponse, NarrativeType

router = APIRouter(tags=["narrator"])


@router.post(
    "/rabbitholes/{rabbit_hole_id}/narrative", response_model=NarrativeResponse
)
async def generate_narrative(
    rabbit_hole_id: uuid.UUID,
    user: CurrentUser,
    db: DBDep,
) -> NarrativeResponse:
    """Generate a documentary-style AI narrative walkthrough of this rabbit hole."""
    rh = await get_owned_rabbit_hole(rabbit_hole_id, user.id, db)
    await llm_limiter.check(f"narrative:{user.id}")

    try:
        text = await NarratorService().generate_narrative(str(rh.id), rh.topic)
    except LLMNotConfigured as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No language model is configured: {exc}",
        ) from exc
    return NarrativeResponse(text=text, type=NarrativeType.NARRATIVE)


@router.post(
    "/rabbitholes/{rabbit_hole_id}/devils-advocate", response_model=NarrativeResponse
)
async def generate_devils_advocate(
    rabbit_hole_id: uuid.UUID,
    user: CurrentUser,
    db: DBDep,
) -> NarrativeResponse:
    """Generate a Devil's Advocate brief arguing the minority/contrarian reading."""
    rh = await get_owned_rabbit_hole(rabbit_hole_id, user.id, db)
    await llm_limiter.check(f"devils_advocate:{user.id}")

    try:
        text = await NarratorService().generate_devils_advocate(str(rh.id), rh.topic)
    except LLMNotConfigured as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No language model is configured: {exc}",
        ) from exc
    return NarrativeResponse(text=text, type=NarrativeType.DEVILS_ADVOCATE)
