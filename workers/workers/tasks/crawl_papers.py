"""
Academic Papers Crawler Task.

Uses arXiv API and Semantic Scholar API.
Does NOT scrape PDFs — uses abstracts as the text source.
Full text extraction from PDFs is a future enhancement.

Pipeline contract (same as every crawler)
-----------------------------------------
* Every source is handed to extraction as a typed
  :class:`workers.ExtractionPayload` with ``source_title`` and
  ``credibility_score`` (papers carry the highest baseline, so losing the score
  hurt retrieval most here).
* ``defer_extraction=True`` (chord header) returns payloads for the chord
  callback; ``False`` (legacy group path) dispatches extraction here and arms the
  quiet-period finaliser.
* A per-paper failure is logged and skipped instead of aborting the batch, and a
  crawl that exhausts its retries calls ``mark_crawl_failed`` so the job
  is terminated rather than left ``running``.

Idempotent on retry: deterministic source ids + ``insert_source`` upsert on
``(rabbit_hole_id, url)``.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import Any

import arxiv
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

log = structlog.get_logger(__name__)

SEMANTIC_SCHOLAR_API_KEY = os.environ.get("SEMANTIC_SCHOLAR_API_KEY", "")
MAX_RESULTS = 3
MIN_TEXT_CHARS = 50


@app.task(
    bind=True,
    name="workers.tasks.crawl_papers.crawl_papers_task",
    max_retries=3,
    default_retry_delay=30,
    rate_limit="10/m",
    soft_time_limit=300,
    time_limit=420,
)
def crawl_papers_task(
    self,
    rabbit_hole_id: str,
    query: str,
    depth: int = 1,
    *,
    defer_extraction: bool = False,
) -> dict[str, Any]:
    try:
        payloads = _crawl_papers(rabbit_hole_id, query, depth)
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
            "crawl_papers.retry",
            rabbit_hole_id=rabbit_hole_id,
            query=query,
            attempt=retries + 1,
            error=str(exc),
        )
        raise self.retry(exc=exc)

    return finish_crawl(rabbit_hole_id, payloads, defer_extraction=defer_extraction)


def _crawl_papers(rabbit_hole_id: str, query: str, depth: int) -> list[ExtractionPayload]:
    log.info("crawl_papers.start", rabbit_hole_id=rabbit_hole_id, query=query, depth=depth)

    payloads: list[ExtractionPayload] = []
    paper_errors = 0
    seen = 0

    client = arxiv.Client()
    search = arxiv.Search(
        query=query,
        max_results=MAX_RESULTS,
        sort_by=arxiv.SortCriterion.Relevance,
    )

    for paper in client.results(search):
        seen += 1
        try:
            published_at = paper.published.isoformat() if paper.published else None
            text = (
                f"Title: {paper.title}\n"
                f"Authors: {', '.join(str(a) for a in paper.authors)}\n"
                f"Published: {published_at or 'unknown'}\n"
                f"Categories: {', '.join(paper.categories)}\n\n"
                f"Abstract:\n{paper.summary}"
            )
            if len(text) < MIN_TEXT_CHARS:
                log.info("crawl_papers.too_short", title=paper.title)
                continue

            url = str(paper.entry_id)
            source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:source:{rabbit_hole_id}:{url}"))
            persisted_id = insert_source(
                {
                    "id": source_id,
                    "rabbit_hole_id": rabbit_hole_id,
                    "url": url,
                    "source_type": "paper",
                    "title": paper.title,
                    "author": ", ".join(str(a) for a in paper.authors[:3]),
                    "published_at": published_at,
                    "s3_blob_key": None,
                }
            )
            # P16: insert_source returns the id that is *actually* persisted. The
            # upsert keeps the existing row's primary key on conflict, so the id
            # minted above is not necessarily the one in Postgres - handing it to
            # extraction made its Source MATCH silently miss.
            if persisted_id != source_id:
                log.info(
                    "crawl_papers.source_rekeyed",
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
                        "label": paper.title,
                        "url": url,
                        "source_type": "paper",
                    },
                    "timestamp": datetime.now(UTC).isoformat(),
                },
            )

            payloads.append(
                build_payload(
                    rabbit_hole_id=rabbit_hole_id,
                    source_id=source_id,
                    url=url,
                    text=text,
                    source_type="paper",
                    published_at=published_at,
                    source_title=paper.title,
                    credibility_score=score_source(source_id, url, "paper"),
                )
            )

        except Exception as exc:
            paper_errors += 1
            log.warning(
                "crawl_papers.paper_error",
                title=getattr(paper, "title", None),
                error=str(exc),
                error_type=type(exc).__name__,
            )
            continue

    if not payloads and paper_errors and paper_errors >= seen:
        raise PipelineError(f"all {paper_errors} arXiv results failed for query {query!r}")

    log.info(
        "crawl_papers.done",
        rabbit_hole_id=rabbit_hole_id,
        query=query,
        sources=len(payloads),
        paper_errors=paper_errors,
    )
    return payloads
