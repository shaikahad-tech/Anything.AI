"""
FastAPI dependency wiring.

Services are constructed here rather than inside routers so that tests can
override a single dependency and swap in fakes.
"""

from __future__ import annotations

import uuid
from typing import Annotated

import structlog
from fastapi import Depends
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import AuthUser, CurrentUser
from app.config import settings
from app.db.models import User
from app.db.neo4j_client import run_query
from app.db.postgres import get_db
from app.services.rag import RAGDeps, RAGService
from app.services.retrieval import (
    ClaimRetriever,
    Neo4jGraphStore,
    QdrantRestStore,
)
from rhm_llm_client import ChatClient, EmbeddingClient

log = structlog.get_logger(__name__)

_retriever: ClaimRetriever | None = None


def get_retriever() -> ClaimRetriever:
    global _retriever
    if _retriever is None:
        _retriever = ClaimRetriever(
            vector_store=QdrantRestStore(settings.QDRANT_URL, settings.QDRANT_API_KEY),
            graph_store=Neo4jGraphStore(run_query),
            embedder=EmbeddingClient(),
            context_budget_tokens=settings.RAG_CONTEXT_BUDGET_TOKENS,
        )
    return _retriever


def get_rag_service() -> RAGService:
    return RAGService(RAGDeps(retriever=get_retriever(), chat=ChatClient()))


async def get_narrator_service():  # type: ignore[no-untyped-def]
    from app.services.narrator import NarratorService

    return NarratorService()


RetrieverDep = Annotated[ClaimRetriever, Depends(get_retriever)]
RAGDep = Annotated[RAGService, Depends(get_rag_service)]
DBDep = Annotated[AsyncSession, Depends(get_db)]


async def ensure_user(db: AsyncSession, auth_user: AuthUser) -> uuid.UUID:
    """
    Make sure a ``users`` row exists for this identity, and return its id.

    ``rabbit_holes.user_id`` has a foreign key to ``users.id``, but nothing in the
    original codebase ever inserted a user — so the very first POST /rabbitholes
    failed with a foreign-key violation. This upsert closes that hole without
    adding a database round trip to read-only endpoints.
    """
    stmt = (
        pg_insert(User)
        .values(
            id=auth_user.id,
            clerk_user_id=auth_user.clerk_user_id,
            email=auth_user.email or f"{auth_user.clerk_user_id}@unknown.local",
        )
        .on_conflict_do_nothing(index_elements=[User.id])
    )
    await db.execute(stmt)
    return auth_user.id


async def get_db_user(user: CurrentUser, db: DBDep) -> uuid.UUID:
    """Dependency for write endpoints: authenticated user, guaranteed persisted."""
    return await ensure_user(db, user)


DBUserDep = Annotated[uuid.UUID, Depends(get_db_user)]
