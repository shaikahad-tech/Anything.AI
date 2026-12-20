"""
Synchronous Qdrant REST client for Celery workers.

REST rather than the SDK for the same reason as the API side: the SDK's
``search`` method was removed in newer 1.x releases, and a pin bump silently
breaking every upsert is exactly the class of bug this rewrite is removing.
"""

from __future__ import annotations

import os
import time
from typing import Any

import httpx
import structlog

log = structlog.get_logger(__name__)

QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
QDRANT_API_KEY = os.environ.get("QDRANT_API_KEY", "")
COLLECTION_NAME = os.environ.get("QDRANT_COLLECTION", "claims")

TIMEOUT = 30.0


def _headers() -> dict[str, str]:
    headers = {"content-type": "application/json"}
    if QDRANT_API_KEY:
        headers["api-key"] = QDRANT_API_KEY
    return headers


class QdrantSyncStore:
    def __init__(self, url: str = QDRANT_URL, api_key: str = QDRANT_API_KEY) -> None:
        self._url = url.rstrip("/")
        self._api_key = api_key

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["api-key"] = self._api_key
        return headers

    def ensure_collection(self, dimension: int) -> None:
        """
        Create the collection and its payload indexes if absent.

        A 409 (created concurrently by another worker) is success, not failure —
        the original code let that race fail the task.
        """
        with httpx.Client(timeout=TIMEOUT) as client:
            head = client.get(f"{self._url}/collections/{COLLECTION_NAME}", headers=self._headers())
            if head.status_code == 404:
                resp = client.put(
                    f"{self._url}/collections/{COLLECTION_NAME}",
                    headers=self._headers(),
                    json={"vectors": {"size": dimension, "distance": "Cosine"}},
                )
                if resp.status_code == 409:
                    log.info("qdrant.collection_exists_after_race")
                elif resp.status_code >= 400:
                    raise RuntimeError(
                        f"Qdrant collection create failed ({resp.status_code}): {resp.text[:300]}"
                    )
                else:
                    log.info("qdrant.collection_created", dimension=dimension)
            elif head.status_code >= 400:
                raise RuntimeError(
                    f"Qdrant collection check failed ({head.status_code}): {head.text[:300]}"
                )
            else:
                self._assert_dimension(client, dimension)

            for field_name in ("rabbit_hole_id", "source_id", "source_type"):
                client.put(
                    f"{self._url}/collections/{COLLECTION_NAME}/index",
                    headers=self._headers(),
                    json={"field_name": field_name, "field_schema": "keyword"},
                )

    def _assert_dimension(self, client: httpx.Client, expected: int) -> None:
        """Fail loudly if the live collection disagrees with our embedder."""
        info = client.get(f"{self._url}/collections/{COLLECTION_NAME}", headers=self._headers())
        if info.status_code >= 400:
            return
        try:
            size = info.json()["result"]["config"]["params"]["vectors"]["size"]
        except (KeyError, TypeError):
            return
        if int(size) != expected:
            raise RuntimeError(
                f"Qdrant collection {COLLECTION_NAME!r} is {size}-dimensional but the "
                f"configured embedding model produces {expected}. Re-create the "
                f"collection (or fix EMBEDDING_MODEL / EMBEDDING_DIM) before ingesting."
            )

    def upsert(self, points: list[dict[str, Any]], max_attempts: int = 3) -> None:
        if not points:
            return
        last: Exception | None = None
        for attempt in range(max_attempts):
            try:
                with httpx.Client(timeout=TIMEOUT) as client:
                    resp = client.put(
                        f"{self._url}/collections/{COLLECTION_NAME}/points",
                        headers=self._headers(),
                        params={"wait": "true"},
                        json={"points": points},
                    )
                if resp.status_code >= 500:
                    raise RuntimeError(f"Qdrant upsert {resp.status_code}")
                if resp.status_code >= 400:
                    # 4xx will not fix itself; surface it with the body.
                    raise RuntimeError(
                        f"Qdrant rejected the upsert ({resp.status_code}): {resp.text[:400]}"
                    )
                return
            except (httpx.HTTPError, RuntimeError) as exc:
                last = exc
                if attempt < max_attempts - 1:
                    time.sleep(2**attempt)
        raise RuntimeError(f"Qdrant upsert failed after {max_attempts} attempts: {last}")

    def delete_by_rabbit_hole(self, rabbit_hole_id: str) -> None:
        with httpx.Client(timeout=TIMEOUT) as client:
            client.post(
                f"{self._url}/collections/{COLLECTION_NAME}/points/delete",
                headers=self._headers(),
                params={"wait": "true"},
                json={
                    "filter": {
                        "must": [{"key": "rabbit_hole_id", "match": {"value": rabbit_hole_id}}]
                    }
                },
            )

    def delete_stale_for_source(
        self,
        rabbit_hole_id: str,
        source_id: str,
        keep_claim_ids: list[str],
    ) -> int:
        """
        Delete the vectors for one source that a re-extraction no longer produced.

        Claim ids are derived from the verified span, so a retry normally
        reproduces the same ids. When the model quotes a different span the id
        changes, and without this prune the superseded points stay in the index
        and are served by retrieval as claims that no longer exist in the graph.
        Returns the number of points removed.
        """
        keep = set(keep_claim_ids)
        removed = 0
        with httpx.Client(timeout=TIMEOUT) as client:
            resp = client.post(
                f"{self._url}/collections/{COLLECTION_NAME}/points/scroll",
                headers=self._headers(),
                json={
                    "filter": {"must": [{"key": "source_id", "match": {"value": source_id}}]},
                    "limit": 1000,
                    "with_payload": True,
                },
            )
            if resp.status_code >= 400:
                log.warning("qdrant.scroll_failed", source_id=source_id, status=resp.status_code)
                return 0
            points = (resp.json().get("result") or {}).get("points") or []

        stale = [
            point["id"]
            for point in points
            if (point.get("payload") or {}).get("claim_id") not in keep
        ]
        if not stale:
            return 0

        with httpx.Client(timeout=TIMEOUT) as client:
            resp = client.post(
                f"{self._url}/collections/{COLLECTION_NAME}/points/delete",
                headers=self._headers(),
                params={"wait": "true"},
                json={"points": stale},
            )
            if resp.status_code >= 400:
                log.warning(
                    "qdrant.delete_stale_failed", source_id=source_id, status=resp.status_code
                )
                return 0
        removed = len(stale)
        log.info("qdrant.stale_pruned", source_id=source_id, removed=removed)
        return removed
