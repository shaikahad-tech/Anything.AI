"""
Article Crawler Task.

Uses trafilatura for clean text extraction from news/blog articles.
Playwright is used as fallback for JS-heavy pages.
Always checks robots.txt via protego before fetching.
Raw HTML is stored in S3/MinIO for audit trail and re-processing.

Pipeline contract
-----------------
The crawl no longer hands extraction a bare URL: every source is handed over as
a typed :class:`workers.ExtractionPayload` carrying ``source_title`` and
``credibility_score``, which extraction writes into the Qdrant payload the
retriever reads. Hand-off is either

* ``defer_extraction=True`` — the crawl is a chord header, so it *returns* its
  payloads and the chord callback fans extraction out as a second chord (this is
  what makes the single contradiction pass run after every extraction), or
* ``defer_extraction=False`` — the legacy path (``expand_topic_task``'s plain
  group): the crawl dispatches extraction itself and arms the quiet-period
  finaliser.

A crawl that exhausts its retries calls ``mark_crawl_failed`` so the job
row is terminated with the error instead of sitting in ``running`` forever.

Idempotent on retry: the source id is ``uuid5("rhm:source:{hole}:{url}")`` and
``insert_source`` upserts on ``(rabbit_hole_id, url)``, so a redelivered crawl
updates the same row and the same S3 blob key instead of duplicating them.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import os
import socket
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote_plus, urlparse

import httpx
import structlog
import trafilatura
from celery.exceptions import SoftTimeLimitExceeded
from protego import Protego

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

SEARCH_API_KEY = os.environ.get("SERPER_API_KEY", "")  # or use SerpAPI / DuckDuckGo
USER_AGENT = "RabbitHoleMapper/1.0 (research tool; respects robots.txt)"

MAX_RESULTS = 5
MIN_TEXT_CHARS = 100


@app.task(
    bind=True,
    name="workers.tasks.crawl_article.crawl_article_task",
    max_retries=3,
    default_retry_delay=30,
    rate_limit="30/m",  # 30 requests per minute max
    soft_time_limit=900,
    time_limit=1020,
)
def crawl_article_task(
    self,
    rabbit_hole_id: str,
    query: str,
    depth: int = 1,
    *,
    defer_extraction: bool = False,
) -> dict[str, Any]:
    """
    Search, fetch and register articles for one search angle.

    ``asyncio.run`` rather than ``get_event_loop().run_until_complete``: there is
    no current event loop inside a prefork worker child, so the old call raised
    ``RuntimeError: There is no current event loop`` on Python 3.12.
    """
    try:
        payloads = asyncio.run(_crawl_article_async(rabbit_hole_id, query, depth))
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
            "crawl_article.retry",
            rabbit_hole_id=rabbit_hole_id,
            query=query,
            attempt=retries + 1,
            max_retries=max_retries,
            error=str(exc),
        )
        raise self.retry(exc=exc)

    return finish_crawl(rabbit_hole_id, payloads, defer_extraction=defer_extraction)


async def _crawl_article_async(
    rabbit_hole_id: str, query: str, depth: int
) -> list[ExtractionPayload]:
    log.info("crawl_article.start", rabbit_hole_id=rabbit_hole_id, query=query, depth=depth)

    urls = await _search_urls(query, max_results=MAX_RESULTS)
    if not urls:
        log.warning("crawl_article.no_results", rabbit_hole_id=rabbit_hole_id, query=query)
        return []

    payloads: list[ExtractionPayload] = []
    url_errors = 0

    for url in urls:
        try:
            if not await _robots_allowed(url):
                log.info("crawl_article.robots_blocked", url=url)
                continue

            raw_html, text, metadata = await _fetch_and_extract(url)
            if not text or len(text) < MIN_TEXT_CHARS:
                log.info("crawl_article.too_short", url=url, chars=len(text or ""))
                continue

            blob_key = f"blobs/{rabbit_hole_id}/{hashlib.sha256(url.encode()).hexdigest()}.html"
            # upload_blob is synchronous (boto3); calling it directly inside an
            # async function blocked the loop, and the old ``await upload_blob``
            # awaited a str and raised TypeError for every single URL.
            await asyncio.to_thread(upload_blob, blob_key, raw_html.encode())

            # Deterministic from the URL: re-crawling the same page updates the
            # existing source instead of creating a duplicate row and a duplicate
            # claim set.
            source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:source:{rabbit_hole_id}:{url}"))
            # insert_source is synchronous too; ``await insert_source(...)``
            # awaited None and raised TypeError, which the per-URL handler then
            # swallowed — every article crawl reported "0 sources" and did nothing.
            persisted_id = await asyncio.to_thread(
                insert_source,
                {
                    "id": source_id,
                    "rabbit_hole_id": rabbit_hole_id,
                    "url": url,
                    "source_type": "article",
                    "title": metadata.get("title"),
                    "author": metadata.get("author"),
                    "published_at": metadata.get("date"),
                    "s3_blob_key": blob_key,
                },
            )
            # P16: insert_source returns the id that is *actually* persisted. The
            # upsert keeps the existing row's primary key on conflict, so the id
            # minted above is not necessarily the one in Postgres - handing it to
            # extraction made its Source MATCH silently miss.
            if persisted_id != source_id:
                log.info(
                    "crawl_article.source_rekeyed",
                    url=url,
                    requested_id=source_id,
                    persisted_id=persisted_id,
                )
            source_id = persisted_id

            title = metadata.get("title") or url
            publish_ws(
                rabbit_hole_id,
                {
                    "type": "node_added",
                    "rabbit_hole_id": rabbit_hole_id,
                    "payload": {
                        "id": source_id,
                        "type": "sourceNode",
                        "label": title,
                        "url": url,
                        "source_type": "article",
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
                    source_type="article",
                    published_at=metadata.get("date"),
                    source_title=title,
                    credibility_score=await asyncio.to_thread(
                        score_source, source_id, url, "article"
                    ),
                )
            )

        except Exception as exc:
            url_errors += 1
            log.warning(
                "crawl_article.url_error", url=url, error=str(exc), error_type=type(exc).__name__
            )
            continue

    if not payloads and url_errors and url_errors >= len(urls):
        # Every single URL blew up: that is a systemic failure (network, proxy,
        # DB), not an empty result, so let the retry policy see it.
        raise PipelineError(f"all {url_errors} article fetches failed for query {query!r}")

    log.info(
        "crawl_article.done",
        rabbit_hole_id=rabbit_hole_id,
        query=query,
        sources=len(payloads),
        url_errors=url_errors,
    )
    return payloads


async def _search_urls(query: str, max_results: int = MAX_RESULTS) -> list[str]:
    """
    Search for article URLs. Uses Serper.dev if API key is set,
    falls back to DuckDuckGo HTML scrape.
    """
    if SEARCH_API_KEY:
        return await _serper_search(query, max_results)
    return await _ddg_search(query, max_results)


async def _serper_search(query: str, max_results: int) -> list[str]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            "https://google.serper.dev/search",
            headers={"X-API-KEY": SEARCH_API_KEY, "Content-Type": "application/json"},
            json={"q": query, "num": max_results},
        )
        resp.raise_for_status()
        data = resp.json()
        return [r["link"] for r in data.get("organic", [])[:max_results] if "link" in r]


async def _ddg_search(query: str, max_results: int) -> list[str]:
    """DuckDuckGo HTML fallback (no official API needed)."""
    import re

    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
        timeout=10.0,
    ) as client:
        try:
            resp = await client.get(f"https://html.duckduckgo.com/html/?q={quote_plus(query)}")
            urls = re.findall(r'href="(https?://[^"&]+)"', resp.text)
            seen: set[str] = set()
            results: list[str] = []
            for candidate in urls:
                parsed = urlparse(candidate)
                if parsed.netloc and "duckduckgo" not in parsed.netloc and candidate not in seen:
                    seen.add(candidate)
                    results.append(candidate)
                if len(results) >= max_results:
                    break
            return results
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("crawl_article.ddg_search_failed", query=query, error=str(exc))
            return []


# ---------------------------------------------------------------------------
# SSRF guard (audit S6)
# ---------------------------------------------------------------------------
# The crawler fetches URLs chosen by a search engine, follows redirects, and then
# hands the page to Playwright, whose JS can issue requests of its own. Without a
# check, a page that redirects to 169.254.169.254 or to an internal service turns
# the worker into a proxy. Qdrant and Redis now require auth, which removes the
# easiest payload, but the request itself must still be refused.

BLOCKED_HOST_SUFFIXES = (".internal", ".local", ".localhost", ".svc", ".cluster.local")


def _is_public_http_url(url: str) -> tuple[bool, str]:
    """
    Return (allowed, reason).

    Rejects anything that is not plain HTTP(S) to a globally routable address.
    """
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        return False, f"unparseable url: {exc}"

    if parsed.scheme not in ("http", "https"):
        return False, f"scheme {parsed.scheme!r} is not http(s)"

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "no host"
    if host == "localhost" or host.endswith(BLOCKED_HOST_SUFFIXES):
        return False, f"blocked host {host!r}"

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        return False, f"dns resolution failed: {exc}"

    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
        ):
            return False, f"{host!r} resolves to non-public address {addr}"

    return True, "ok"


async def _robots_allowed(url: str) -> bool:
    try:
        parsed = urlparse(url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(robots_url, follow_redirects=True)
            if resp.status_code != 200:
                return True  # no robots.txt = allowed
            robot = Protego.parse(resp.text)
            return robot.can_fetch(url, USER_AGENT)
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("crawl_article.robots_check_failed", url=url, error=str(exc))
        return True  # on error, assume allowed (robots.txt is advisory here)


async def _fetch_and_extract(url: str) -> tuple[str, str, dict[str, Any]]:
    """Fetch URL and extract clean text via trafilatura. Falls back to Playwright."""
    allowed, reason = _is_public_http_url(url)
    if not allowed:
        log.warning("crawl_article.blocked_url", url=url, reason=reason)
        raise ValueError(f"refusing to fetch {url}: {reason}")

    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
            timeout=20.0,
        ) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            # A redirect can land anywhere, so re-check the final URL.
            final_allowed, final_reason = _is_public_http_url(str(resp.url))
            if not final_allowed:
                log.warning(
                    "crawl_article.blocked_redirect",
                    url=url,
                    final_url=str(resp.url),
                    reason=final_reason,
                )
                raise ValueError(f"refusing redirected url {resp.url}: {final_reason}")
            raw_html = resp.text

        text = (
            trafilatura.extract(
                raw_html,
                include_links=False,
                include_images=False,
                include_tables=False,
                no_fallback=False,
            )
            or ""
        )
        metadata = trafilatura.extract_metadata(raw_html)
        meta: dict[str, Any] = {}
        if metadata is not None:
            meta = {"title": metadata.title, "author": metadata.author, "date": metadata.date}
        return raw_html, text, meta
    except (httpx.HTTPError, ValueError) as exc:
        log.info("crawl_article.trafilatura_failed", url=url, error=str(exc), fallback="playwright")
        return await _playwright_fetch(url)


async def _playwright_fetch(url: str) -> tuple[str, str, dict[str, Any]]:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page(user_agent=USER_AGENT)
            # Rendering is a second fetch path: a page that only fails
            # trafilatura still must not be pointed at an internal address.
            pw_allowed, pw_reason = _is_public_http_url(url)
            if not pw_allowed:
                raise ValueError(f"refusing to render {url}: {pw_reason}")
            await page.goto(url, wait_until="networkidle", timeout=30000)
            html = await page.content()
            text = await page.inner_text("body")
            title = await page.title()
            return html, text[:50000], {"title": title}
        finally:
            await browser.close()
