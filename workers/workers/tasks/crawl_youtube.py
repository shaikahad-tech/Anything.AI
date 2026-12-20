"""
YouTube Crawler Task.

Uses YouTube Data API v3 for metadata (search + video details).
Uses youtube-transcript-api for captions as a supplemental source.
Rate-limit aware: respects YouTube API quota (10,000 units/day by default).

Pipeline contract (same as every crawler)
-----------------------------------------
* Every source is handed to extraction as a typed
  :class:`workers.ExtractionPayload` with ``source_title`` and
  ``credibility_score``.
* ``defer_extraction=True`` (chord header) returns payloads for the chord
  callback; ``False`` (legacy group path) dispatches extraction here and arms the
  quiet-period finaliser.
* A per-video failure is logged and skipped. The whole loop used to sit inside
  one ``try``, so a single bad video retried the entire crawl and re-dispatched
  extraction for every video it had already processed (extra LLM spend).
* A crawl that exhausts its retries calls ``mark_crawl_failed`` so the
  job is terminated rather than left ``running``.

Idempotent on retry: deterministic source ids + ``insert_source`` upsert on
``(rabbit_hole_id, url)``.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from celery.exceptions import SoftTimeLimitExceeded
from googleapiclient.discovery import build
from youtube_transcript_api import NoTranscriptFound, TranscriptsDisabled, YouTubeTranscriptApi

from workers.celery_app import app
from workers.pipeline import (
    ExtractionPayload,
    PipelineError,
    build_payload,
    finish_crawl,
    mark_crawl_failed,
    on_crawl_skipped,
    score_source,
)
from workers.utils.db import insert_source
from workers.utils.pubsub import publish_ws
from workers.utils.s3 import upload_blob

log = structlog.get_logger(__name__)

YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "")
MAX_RESULTS = 5
MIN_TEXT_CHARS = 50


@app.task(
    bind=True,
    name="workers.tasks.crawl_youtube.crawl_youtube_task",
    max_retries=3,
    default_retry_delay=60,
    rate_limit="5/m",  # conservative — YouTube quota is precious
    soft_time_limit=420,
    time_limit=540,
)
def crawl_youtube_task(
    self,
    rabbit_hole_id: str,
    query: str,
    depth: int = 1,
    *,
    defer_extraction: bool = False,
) -> dict[str, Any]:
    if not YOUTUBE_API_KEY:
        # Not an error: the source type is simply not configured. Report it, hand
        # zero sources back, and let the chord/finaliser continue — the old code
        # returned silently, which looked identical to "no videos matched".
        log.warning(
            "crawl_youtube.no_api_key",
            rabbit_hole_id=rabbit_hole_id,
            query=query,
            action="source type skipped",
        )
        on_crawl_skipped(rabbit_hole_id, source_type="youtube", reason="YOUTUBE_API_KEY unset")
        return finish_crawl(rabbit_hole_id, [], defer_extraction=defer_extraction)

    try:
        payloads = _crawl_youtube(rabbit_hole_id, query, depth)
    except SoftTimeLimitExceeded as exc:
        mark_crawl_failed(
            rabbit_hole_id,
            task_id=self.request.id,
            error=f"soft time limit exceeded: {exc}",
        )
        raise
    except Exception as exc:
        retries = int(self.request.retries or 0)
        max_retries = int(self.max_retries or 0)
        if retries >= max_retries:
            mark_crawl_failed(rabbit_hole_id, task_id=self.request.id, error=str(exc))
            raise
        log.warning(
            "crawl_youtube.retry",
            rabbit_hole_id=rabbit_hole_id,
            query=query,
            attempt=retries + 1,
            error=str(exc),
        )
        raise self.retry(exc=exc)

    return finish_crawl(rabbit_hole_id, payloads, defer_extraction=defer_extraction)


def _crawl_youtube(rabbit_hole_id: str, query: str, depth: int) -> list[ExtractionPayload]:
    log.info("crawl_youtube.start", rabbit_hole_id=rabbit_hole_id, query=query, depth=depth)

    youtube = build("youtube", "v3", developerKey=YOUTUBE_API_KEY)
    search_response = (
        youtube.search()
        .list(
            q=query,
            part="id,snippet",
            type="video",
            maxResults=MAX_RESULTS,
            relevanceLanguage="en",
        )
        .execute()
    )

    payloads: list[ExtractionPayload] = []
    item_errors = 0
    seen = 0

    for item in search_response.get("items", []):
        seen += 1
        video_id = (item.get("id") or {}).get("videoId")
        snippet = item.get("snippet") or {}
        if not video_id or not snippet.get("title"):
            log.warning("crawl_youtube.bad_item", query=query, keys=sorted(item.keys()))
            continue

        try:
            url = f"https://www.youtube.com/watch?v={video_id}"
            transcript_text = _transcript(video_id, snippet)
            if not transcript_text or len(transcript_text) < MIN_TEXT_CHARS:
                log.info("crawl_youtube.no_text", video_id=video_id)
                continue

            full_text = (
                f"Title: {snippet['title']}\n"
                f"Channel: {snippet.get('channelTitle', 'unknown')}\n"
                f"Published: {snippet.get('publishedAt', 'unknown')}\n\n"
                f"Description:\n{snippet.get('description', '')}\n\n"
                f"Transcript:\n{transcript_text}"
            )

            blob_key = f"blobs/{rabbit_hole_id}/youtube_{video_id}.txt"
            upload_blob(blob_key, full_text.encode())

            source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:source:{rabbit_hole_id}:{url}"))
            persisted_id = insert_source(
                {
                    "id": source_id,
                    "rabbit_hole_id": rabbit_hole_id,
                    "url": url,
                    "source_type": "youtube",
                    "title": snippet["title"],
                    "author": snippet.get("channelTitle"),
                    "published_at": snippet.get("publishedAt"),
                    "s3_blob_key": blob_key,
                }
            )
            # P16: insert_source returns the id that is *actually* persisted. The
            # upsert keeps the existing row's primary key on conflict, so the id
            # minted above is not necessarily the one in Postgres - handing it to
            # extraction made its Source MATCH silently miss.
            if persisted_id != source_id:
                log.info(
                    "crawl_youtube.source_rekeyed",
                    url=url,
                    requested_id=source_id,
                    persisted_id=persisted_id,
                )
            source_id = persisted_id

            publish_ws(
                rabbit_hole_id,
                {
                    "type": "node_added",
                    "rabbit_hole_id": rabbit_hole_id,
                    "payload": {
                        "id": source_id,
                        "type": "sourceNode",
                        "label": snippet["title"],
                        "url": url,
                        "source_type": "youtube",
                    },
                    "timestamp": datetime.now(UTC).isoformat(),
                },
            )

            payloads.append(
                build_payload(
                    rabbit_hole_id=rabbit_hole_id,
                    source_id=source_id,
                    url=url,
                    text=full_text,
                    source_type="youtube",
                    published_at=snippet.get("publishedAt"),
                    source_title=snippet["title"],
                    credibility_score=score_source(source_id, url, "youtube"),
                )
            )

        except Exception as exc:
            item_errors += 1
            log.warning(
                "crawl_youtube.item_error",
                video_id=video_id,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            continue

    if not payloads and item_errors and item_errors >= seen:
        raise PipelineError(f"all {item_errors} youtube videos failed for query {query!r}")

    log.info(
        "crawl_youtube.done",
        rabbit_hole_id=rabbit_hole_id,
        query=query,
        sources=len(payloads),
        item_errors=item_errors,
    )
    return payloads


def _transcript(video_id: str, snippet: dict[str, Any]) -> str:
    """Caption text, falling back to the description when captions are absent."""
    description = str(snippet.get("description") or "")
    try:
        transcript = YouTubeTranscriptApi.get_transcript(video_id)
        return " ".join(str(part.get("text") or "") for part in transcript)
    except (TranscriptsDisabled, NoTranscriptFound):
        log.info("crawl_youtube.no_transcript", video_id=video_id, fallback="description")
        return description
    except Exception as exc:
        log.warning(
            "crawl_youtube.transcript_error",
            video_id=video_id,
            error=str(exc),
            fallback="description",
        )
        return description
