"""Chat / RAG endpoint."""

from __future__ import annotations

import structlog
from fastapi import APIRouter, HTTPException, status

from app.auth import CurrentUser
from app.deps import DBDep, RAGDep
from app.middleware.rate_limit import llm_limiter
from app.routers.rabbitholes import get_owned_rabbit_hole
from rhm_llm_client import LLMNotConfigured
from rhm_shared_types.models import ChatRequest, ChatResponse

log = structlog.get_logger(__name__)
router = APIRouter(tags=["chat"])


@router.post("/chat", response_model=ChatResponse)
async def chat(
    body: ChatRequest,
    user: CurrentUser,
    db: DBDep,
    rag: RAGDep,
) -> ChatResponse:
    """
    RAG-grounded chat over a rabbit hole's knowledge graph.

    Ownership is resolved before retrieval. The original handler passed
    ``user_id`` into the service and the service ignored it, so any authenticated
    caller could read any rabbit hole by UUID.
    """
    rh = await get_owned_rabbit_hole(body.rabbit_hole_id, user.id, db)

    await llm_limiter.check(str(user.id))

    try:
        return await rag.answer(body, rabbit_hole_id=rh.id)
    except LLMNotConfigured as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No language model is configured: {exc}",
        ) from exc
