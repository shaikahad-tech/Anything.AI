"""
Crawler SSRF guard (audit S6).

The crawler fetches URLs chosen by a search engine, follows redirects, and hands
pages to Playwright whose JS can issue its own requests. Without a guard, a page
that redirects to the cloud metadata endpoint or to an internal service turns the
worker into a proxy.
"""

from __future__ import annotations

import pytest

from workers.tasks.crawl_article import _is_public_http_url


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/x",
        "http://127.0.0.1:8000/api/v1/rabbitholes",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://localhost:8000/health",
        "http://[::1]/",
        "file:///etc/passwd",
        "gopher://example.com/",
        "http://qdrant:6333/collections/claims",
        "http://redis:6379/",
    ],
)
def test_non_public_and_non_http_urls_are_refused(url: str) -> None:
    allowed, reason = _is_public_http_url(url)

    assert allowed is False, f"{url} should have been refused"
    assert reason


def test_a_normal_public_url_is_allowed() -> None:
    """The guard must not block ordinary crawling."""
    allowed, reason = _is_public_http_url("https://example.com/an-article")

    assert allowed is True, reason


def test_a_malformed_url_is_refused_rather_than_raising() -> None:
    allowed, reason = _is_public_http_url("http://")

    assert allowed is False
    assert reason
