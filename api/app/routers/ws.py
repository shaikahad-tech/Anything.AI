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
"""

from __future__ import annotations

import asyncio
import json
import uuid

import structlog
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select

from app.auth import AuthUser, authenticate_websocket
from app.db.models import RabbitHole
from app.db.postgres import AsyncSessionLocal
from app.pubsub import PubSub

log = structlog.get_logger(__name__)
router = APIRouter(tags=["websocket"])

POLICY_VIOLATION = status.WS_1008_POLICY_VIOLATION


async def _authorize(websocket: WebSocket, rabbit_hole_id: str) -> AuthUser | None:
    """Authenticate the connection and confirm the caller owns this rabbit hole."""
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

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(RabbitHole.id).where(
                RabbitHole.id == rh_uuid, RabbitHole.user_id == user.id
            )
        )
        if result.scalar_one_or_none() is None:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return None
    return user


@router.websocket("/ws/rabbitholes/{rabbit_hole_id}")
async def rabbit_hole_ws(websocket: WebSocket, rabbit_hole_id: str) -> None:
    user = await _authorize(websocket, rabbit_hole_id)
    if user is None:
        return

    await websocket.accept()
    channel = f"rhm:graph:{rabbit_hole_id}"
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
        log.info("ws.graph.disconnected", rabbit_hole_id=rabbit_hole_id, user=str(user.id))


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
    user = await _authorize(websocket, rabbit_hole_id)
    if user is None:
        return

    await websocket.accept()
    channel = f"rhm:collab:{rabbit_hole_id}"
    peer_id = uuid.uuid4().hex
    pubsub = PubSub()

    try:
        async with pubsub.subscribe(channel) as queue:
            relay = asyncio.create_task(_collab_relay_out(websocket, queue, peer_id))
            ingest = asyncio.create_task(
                _collab_relay_in(websocket, pubsub, channel, peer_id)
            )
            done, pending = await asyncio.wait(
                {relay, ingest}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    log.warning("ws.collab.task_error", error=str(exc))
    except WebSocketDisconnect:
        pass
    finally:
        log.info("ws.collab.disconnected", rabbit_hole_id=rabbit_hole_id)


async def _collab_relay_out(
    websocket: WebSocket, queue: asyncio.Queue, peer_id: str
) -> None:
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
