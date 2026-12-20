"""
WebSocket hub.

Fixes over the original:

* **The socket is authenticated and authorised.** Neither route checked a token,
  and neither checked that the caller owned the rabbit hole, so the live graph
  feed was readable by anyone who knew a UUID.
* **The message loop no longer drops messages.** The old loop created a fresh
  ``queue.get()`` task on every iteration and cancelled the loser of
  ``asyncio.wait`` — a cancelled ``queue.get()`` can have already consumed an item,
  so events vanished under load. Two long-lived pump tasks now run for the life of
  the connection.
* **The collab channel does not echo frames to their sender.** Each frame carries
  an origin id that peers filter on.
* **Frame types are explicit**: text for the JSON graph channel, binary for CRDT.
* **The handshake checks ``Origin``** (audit S7). See the comment on ``_authorize``
  for why the token still has to travel in the query string.
* **The pub/sub channel is built from the canonical UUID** (audit S8), so every
  spelling of the same id (upper case, braces, no hyphens) maps to the one
  channel publishers write to.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import structlog
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select

from app.auth import AuthUser, authenticate_websocket
from app.config import settings
from app.db.models import RabbitHole
from app.db.postgres import AsyncSessionLocal
from app.pubsub import PubSub

log = structlog.get_logger(__name__)
router = APIRouter(tags=["websocket"])

POLICY_VIOLATION = status.WS_1008_POLICY_VIOLATION


def _origin_allowed(websocket: WebSocket) -> bool:
    """
    Check the ``Origin`` header of a WebSocket handshake against CORS_ORIGINS.

    A browser attaches the calling page's origin to the handshake and cannot
    forge it, so this is the control that stops a page on another site opening a
    socket with a token it managed to obtain (cross-site WebSocket hijacking).

    Decisions, made explicit rather than left to chance (audit S7):

    * A configured wildcard is honoured — ``Settings`` already refuses to start
      in production with one, so this only ever applies to local development.
    * A missing ``Origin`` is rejected in production. Browsers always send it for
      WebSocket; only non-browser clients omit it, and those cannot be protected
      by an origin check anyway. Outside production it is allowed and logged so
      ``websocat``/test clients keep working.
    """
    origins = [o.rstrip("/") for o in settings.CORS_ORIGINS if o and o.strip()]
    if "*" in origins:
        return True

    origin = websocket.headers.get("origin")
    if not origin:
        if settings.ENVIRONMENT == "production":
            log.warning("ws.origin_missing", path=str(websocket.url.path))
            return False
        log.info("ws.origin_missing_allowed", path=str(websocket.url.path))
        return True

    if origin.rstrip("/") in origins:
        return True
    log.warning("ws.origin_rejected", origin=origin)
    return False


async def _authorize(websocket: WebSocket, rabbit_hole_id: str) -> tuple[AuthUser, str] | None:
    """
    Authenticate the connection and confirm the caller owns this rabbit hole.

    Returns the user and the canonical channel id, or ``None`` after closing the
    socket.

    The token arrives in the query string because the browser WebSocket API has
    no way to set an ``Authorization`` header on the handshake — the alternative
    is a subprotocol hack or a two-step ticket exchange, neither of which the
    client implements. The trade-off is real and is mitigated rather than denied:
    the URL is redacted from access logs where the proxy allows it, the token is
    short-lived (Clerk session tokens), and the ``Origin`` check above blocks the
    cross-site case that a leaked URL alone would otherwise enable. Moving to a
    short-lived, single-use ticket issued over the authenticated HTTP API is the
    follow-up; it needs a client change and is tracked separately.
    """
    if not _origin_allowed(websocket):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return None

    token = websocket.query_params.get("token")
    user = await authenticate_websocket(token)
    if user is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return None

    try:
        rh_uuid = uuid.UUID(rabbit_hole_id)
    except ValueError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return None

    # Canonical form. uuid.UUID() accepts upper case, braces and a missing
    # hyphens group; str() of the parsed object is always the lower-case
    # hyphenated spelling, which is what publishers use. Building the channel
    # from the raw path string instead (audit S8) authorised the caller and then
    # subscribed to a channel nobody published to, so events silently vanished.
    canonical_id = str(rh_uuid)

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(RabbitHole.id).where(RabbitHole.id == rh_uuid, RabbitHole.user_id == user.id)
        )
        if result.scalar_one_or_none() is None:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return None
    return user, canonical_id


@router.websocket("/ws/rabbitholes/{rabbit_hole_id}")
async def rabbit_hole_ws(websocket: WebSocket, rabbit_hole_id: str) -> None:
    authorized = await _authorize(websocket, rabbit_hole_id)
    if authorized is None:
        return
    user, canonical_id = authorized

    await websocket.accept()
    channel = f"rhm:graph:{canonical_id}"
    pubsub = PubSub()

    try:
        async with pubsub.subscribe(channel) as queue:
            relay = asyncio.create_task(_redis_to_client(websocket, queue))
            keepalive = asyncio.create_task(_client_to_redis(websocket))
            done, pending = await asyncio.wait(
                {relay, keepalive}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    log.warning("ws.graph.task_error", error=str(exc))
    except WebSocketDisconnect:
        pass
    finally:
        log.info("ws.graph.disconnected", rabbit_hole_id=canonical_id, user=str(user.id))


async def _redis_to_client(websocket: WebSocket, queue: asyncio.Queue) -> None:
    while True:
        message = await queue.get()
        # The Redis client is bytes-oriented; the graph channel is JSON text.
        text = message.decode() if isinstance(message, bytes) else str(message)
        await websocket.send_text(text)


async def _client_to_redis(websocket: WebSocket) -> None:
    """Consume client frames so pings are answered and disconnects are noticed."""
    while True:
        await websocket.receive_text()
        await websocket.send_text(json.dumps({"type": "pong"}))


@router.websocket("/ws/collab/{rabbit_hole_id}")
async def collab_ws(websocket: WebSocket, rabbit_hole_id: str) -> None:
    authorized = await _authorize(websocket, rabbit_hole_id)
    if authorized is None:
        return
    _user, canonical_id = authorized

    await websocket.accept()
    channel = f"rhm:collab:{canonical_id}"
    peer_id = uuid.uuid4().hex
    pubsub = PubSub()

    try:
        async with pubsub.subscribe(channel) as queue:
            relay = asyncio.create_task(_collab_relay_out(websocket, queue, peer_id))
            ingest = asyncio.create_task(_collab_relay_in(websocket, pubsub, channel, peer_id))
            done, pending = await asyncio.wait({relay, ingest}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    log.warning("ws.collab.task_error", error=str(exc))
    except WebSocketDisconnect:
        pass
    finally:
        log.info("ws.collab.disconnected", rabbit_hole_id=canonical_id)


async def _collab_relay_out(websocket: WebSocket, queue: asyncio.Queue, peer_id: str) -> None:
    while True:
        message = await queue.get()
        if isinstance(message, bytes):
            # Frame layout: 4-byte origin length, origin bytes, then the CRDT update.
            if message[:4].isdigit():
                origin_len = int(message[:4])
                origin = message[4 : 4 + origin_len]
                if origin.decode(errors="ignore") == peer_id:
                    continue  # our own echo
                await websocket.send_bytes(message[4 + origin_len :])
                continue
            await websocket.send_bytes(message)
        else:
            await websocket.send_text(str(message))


async def _collab_relay_in(
    websocket: WebSocket, pubsub: PubSub, channel: str, peer_id: str
) -> None:
    while True:
        frame = await websocket.receive_bytes()
        tagged = f"{len(peer_id):04d}{peer_id}".encode() + frame
        await pubsub.publish(channel, tagged)
