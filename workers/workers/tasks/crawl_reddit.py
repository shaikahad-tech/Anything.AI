"""
Reddit Crawler Task.

Uses PRAW (official API) — respects Reddit ToS.
Fetches top posts matching a query and their top comments.

Pipeline contract (same as every crawler)
-----------------------------------------
* Every source is handed to extraction as a typed
  :class:`workers.ExtractionPayload` with ``source_title`` and
  ``credibility_score`` — the old hand-off passed neither, so every Reddit
  citation lost its credibility score in the Qdrant payload.
* ``defer_extraction=True`` (chord header) returns the payloads for the chord
  callback; ``False`` (legacy group path) dispatches extraction here and arms the
  quiet-period finaliser.
* A crawl that exhausts its retries calls ``mark_crawl_failed`` so the
  job is terminated with the error instead of staying ``running``.

Idempotent on retry: the source id is ``uuid5("rhm:source:{hole}:{url}")`` and
``insert_source`` upserts on ``(rabbit_hole_id, url)``.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import Any

import praw
import structlog
from celery.exceptions import SoftTimeLimitExceeded

from workers.celery_app import app
from workers.pipeline import (
    ExtractionPayload,
    PipelineError,
    build_payload,
    finish_crawl,
    mark_crawl_failed,
    score_source,
)
from workers.utils.db import insert_source
from workers.utils.pubsub import publish_ws
from workers.utils.s3 import upload_blob

log = structlog.get_logger(__name__)

MAX_SUBMISSIONS = 5
MAX_COMMENTS = 20
MIN_TEXT_CHARS = 50


def _get_reddit() -> praw.Reddit:
    return praw.Reddit(
        client_id=os.environ.get("REDDIT_CLIENT_ID", ""),
        client_secret=os.environ.get("REDDIT_CLIENT_SECRET", ""),
        user_agent=os.environ.get("REDDIT_USER_AGENT", "RabbitHoleMapper/1.0"),
        read_only=True,
    )


def _iso(value: float | None) -> str | None:
    """UTC ISO-8601 from a Reddit epoch stamp.

    ``datetime.utcfromtimestamp`` is deprecated in 3.12 and gone in 3.13, and it
    returned a naive datetime whose ``.isoformat()`` was then treated as UTC by
    PostgreSQL only by luck. This is explicit.
    """
    if not value:
        return None
    return datetime.fromtimestamp(float(value), tz=UTC).isoformat()


@app.task(
    bind=True,
    name="workers.tasks.crawl_reddit.crawl_reddit_task",
    max_retries=3,
    default_retry_delay=60,
    rate_limit="10/m",
    soft_time_limit=600,
    time_limit=720,
)
def crawl_reddit_task(
    self,
    rabbit_hole_id: str,
    query: str,
    depth: int = 1,
    *,
    defer_extraction: bool = False,
) -> dict[str, Any]:
    try:
        payloads = _crawl_reddit(rabbit_hole_id, query, depth)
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
            "crawl_reddit.retry",
            rabbit_hole_id=rabbit_hole_id,
            query=query,
            attempt=retries + 1,
            error=str(exc),
        )
        raise self.retry(exc=exc)

    return finish_crawl(rabbit_hole_id, payloads, defer_extraction=defer_extraction)


def _crawl_reddit(rabbit_hole_id: str, query: str, depth: int) -> list[ExtractionPayload]:
    log.info("crawl_reddit.start", rabbit_hole_id=rabbit_hole_id, query=query, depth=depth)

    reddit = _get_reddit()
    payloads: list[ExtractionPayload] = []
    submission_errors = 0
    seen = 0

    for submission in reddit.subreddit("all").search(
        query, sort="relevance", limit=MAX_SUBMISSIONS
    ):
        seen += 1
        try:
            submission.comments.replace_more(limit=0)
            top_comments = [
                str(comment.body)
                for comment in submission.comments.list()[:MAX_COMMENTS]
                if hasattr(comment, "body")
            ]

            full_text = f"Title: {submission.title}\n\n"
            if submission.selftext:
                full_text += f"{submission.selftext}\n\n"
            if top_comments:
                full_text += "Top comments:\n" + "\n---\n".join(top_comments)
            if len(full_text) < MIN_TEXT_CHARS:
                log.info("crawl_reddit.too_short", submission_id=submission.id)
                continue

            url = f"https://www.reddit.com{submission.permalink}"
            published_at = _iso(submission.created_utc)
            blob_key = f"blobs/{rabbit_hole_id}/reddit_{submission.id}.txt"
            upload_blob(blob_key, full_text.encode())

            source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:source:{rabbit_hole_id}:{url}"))
            persisted_id = insert_source(
                {
                    "id": source_id,
                    "rabbit_hole_id": rabbit_hole_id,
                    "url": url,
                    "source_type": "reddit",
                    "title": submission.title,
                    "author": str(submission.author) if submission.author else None,
                    "published_at": published_at,
                    "s3_blob_key": blob_key,
                }
            )
            # P16: insert_source returns the id that is *actually* persisted. The
            # upsert keeps the existing row's primary key on conflict, so the id
            # minted above is not necessarily the one in Postgres - handing it to
            # extraction made its Source MATCH silently miss.
            if persisted_id != source_id:
                log.info(
                    "crawl_reddit.source_rekeyed",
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
                        "label": submission.title,
                        "url": url,
                        "source_type": "reddit",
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
                    source_type="reddit",
                    published_at=published_at,
                    source_title=submission.title,
                    credibility_score=score_source(source_id, url, "reddit"),
                )
            )

        except Exception as exc:
            submission_errors += 1
            log.warning(
                "crawl_reddit.submission_error",
                submission_id=getattr(submission, "id", None),
                error=str(exc),
                error_type=type(exc).__name__,
            )
            continue

    if not payloads and submission_errors and submission_errors >= seen:
        raise PipelineError(
            f"all {submission_errors} reddit submissions failed for query {query!r}"
        )

    log.info(
        "crawl_reddit.done",
        rabbit_hole_id=rabbit_hole_id,
        query=query,
        sources=len(payloads),
        submission_errors=submission_errors,
    )
    return payloads
