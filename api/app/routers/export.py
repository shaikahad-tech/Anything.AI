"""Export endpoints — Obsidian vault, PDF, JSON."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status

from app.auth import CurrentUser
from app.deps import DBDep
from app.middleware.rate_limit import llm_limiter
from app.routers.rabbitholes import get_owned_rabbit_hole
from app.services.export import ExportService, ExportUnavailable
from rhm_shared_types.models import ExportRequest, ExportResponse

router = APIRouter(tags=["export"])


@router.post("/export/{rabbit_hole_id}", response_model=ExportResponse)
async def export_rabbit_hole(
    rabbit_hole_id: uuid.UUID,
    body: ExportRequest,
    user: CurrentUser,
    db: DBDep,
) -> ExportResponse:
    rh = await get_owned_rabbit_hole(rabbit_hole_id, user.id, db)
    await llm_limiter.check(f"export:{user.id}")

    try:
        return await ExportService().export(rh, body.format)
    except ExportUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(exc)
        ) from exc
