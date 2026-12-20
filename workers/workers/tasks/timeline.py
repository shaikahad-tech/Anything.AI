"""
Timeline Extraction Task.

1. Retrieves the claims of a rabbit hole that plausibly contain temporal language.
2. The LLM extracts and normalises temporal expressions (batched, provider-agnostic).
3. Clusters them into ``Event`` nodes per calendar month.
4. Links claims with ``MENTIONS`` and chains the events with ``PRECEDES``.

Fixes over the original, in order of how badly they hurt:

* **Re-runs no longer duplicate the timeline.** Event ids were ``uuid4()``, so
  ``MERGE (e:Event {id: ...})`` never matched and every run of the task stacked
  another full set of Event nodes (and another PRECEDES chain) on top of the last.
  Ids are now a uuid5 of ``(rabbit_hole_id, year-month)``, which makes the whole
  task idempotent, and edges left over from a previous run are swept by run id.
* **The Neo4j driver is closed on every path.** The old code called
  ``driver.close()`` on the happy path and inside one early return; any exception
  leaked the connection pool until the worker ran out.
* **Graph writes are batched with UNWIND.** Events were written one round trip
  each and each claim→event link another, so 100 claims cost 100+ sequential
  Bolt round trips inside a session. Three batched queries replace them.
* **Dates are validated, not trusted.** ``date_start[:7]`` was sliced off whatever
  the model returned, so ``"last spring"`` became the cluster key ``"last sp"``
  and a malformed date silently produced a bogus event. Dates are now parsed
  against ``YYYY[-MM[-DD]]`` with real calendar validation (leap days included),
  a sane year range, and unresolvable values dropped with a log line.
* **Hallucinated claim ids are dropped.** Temporal entries whose ``claim_id`` is
  not one of the claims actually sent to the model are ignored instead of
  producing a dangling ``MATCH`` that silently linked nothing.
* **The provider SDK is gone.** ``anthropic.Anthropic(...)`` plus
  ``claude-haiku-4-5`` is replaced by ``SyncChatClient`` + ``fast_model()``, so
  the timeline follows whatever provider the deployment is configured for. The
  prompt is imported from ``rhm_llm_prompts`` rather than assembled here.
* **Failures are logged with context** (and ``ValueError`` on bad input is not
  retried, because retrying a malformed ``rabbit_hole_id`` cannot succeed).
* **Node labels and relationship types come from the enums** — ``NodeLabel`` and
  ``EdgeType`` — never from model output.

Task name and signature are unchanged: ``workers.tasks.timeline.timeline_task``.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Final

import httpx
import structlog
from neo4j import Driver, GraphDatabase
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from rhm_llm_client import LLMError, SyncChatClient, fast_model
from rhm_llm_prompts import TEMPORAL_EXTRACTION_V1
from rhm_shared_types.models import EdgeType, NodeLabel
from workers.celery_app import app
from workers.utils.db import bump_graph_counts
from workers.utils.pubsub import publish_ws, ws_event

log = structlog.get_logger(__name__)

NEO4J_URI: Final = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER: Final = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD: Final = os.environ.get("NEO4J_PASSWORD", "rabbitholepass")

MAX_CLAIMS_SCAN: Final = 400
CLAIMS_PER_LLM_CALL: Final = 20
MAX_EVENTS: Final = 120
MAX_DESCRIPTION_CHARS: Final = 1000
MAX_TITLE_CHARS: Final = 200
MIN_YEAR: Final = 1000
MAX_YEAR: Final = 2100

# Cypher-side prefilter (Java regex: case-insensitive + DOTALL so a claim whose
# temporal phrase sits after a newline still matches) — keeps the transfer small.
_TEMPORAL_PATTERN: Final = (
    r"(?is).*("
    r"\b(19|20|21)\d{2}\b"
    r"|january|february|march|april|may|june|july|august|september|october|november|december"
    r"|\b(jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\b"
    r"|\b(yesterday|today|tonight|tomorrow|recently|currently|previously|earlier|later)\b"
    r"|\b(since|before|after|during|until|throughout|meanwhile|midway)\b"
    r"|\b(last|this|next|past)\s+(year|month|week|decade|century|season)s?\b"
    r"|\b(decade|century|millennium)s?\s+(ago|earlier|later)\b"
    r"|(early|mid|late)[- ]\d{4}"
    r").*"
)

_TEMPORAL_RE: Final = re.compile(_TEMPORAL_PATTERN, re.IGNORECASE | re.DOTALL)
_DATE_RE: Final = re.compile(r"^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?$")
_NULLISH: Final = frozenset(
    {"", "null", "none", "n/a", "na", "unknown", "unresolved", "present", "ongoing", "current"}
)

EVENT_LABEL: Final = NodeLabel.EVENT.value
CLAIM_LABEL: Final = NodeLabel.CLAIM.value
MENTIONS_REL: Final = EdgeType.MENTIONS.value
PRECEDES_REL: Final = EdgeType.PRECEDES.value


@dataclass(slots=True)
class _Event:
    """One clustered timeline event, ready to be UNWIND-ed into Cypher."""

    id: str
    title: str
    date_start: str
    date_end: str
    description: str
    claim_count: int
    claim_ids: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Task
# ---------------------------------------------------------------------------


@app.task(
    bind=True,
    name="workers.tasks.timeline.timeline_task",
    max_retries=3,
    default_retry_delay=30,
)
def timeline_task(self, rabbit_hole_id: str) -> dict[str, Any]:
    """Build/refresh the Event timeline for one rabbit hole."""
    try:
        rabbit_hole_id = _require_uuid(rabbit_hole_id, "rabbit_hole_id")
        return _run_timeline(rabbit_hole_id)
    except ValueError as exc:
        # A malformed id or payload is not transient — retrying cannot help.
        log.error("timeline.invalid_input", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        raise
    except Exception as exc:
        log.error(
            "timeline.failed",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        raise self.retry(exc=exc)


def _run_timeline(rabbit_hole_id: str) -> dict[str, Any]:
    log.info("timeline.start", rabbit_hole_id=rabbit_hole_id)

    # Short-lived driver: claims are read, the driver is closed, the (slow) LLM
    # calls happen without holding a Bolt connection, then a second driver writes.
    with _neo4j_driver() as driver:
        claims = _load_claims(driver, rabbit_hole_id)

    if not claims:
        log.info("timeline.no_temporal_claims", rabbit_hole_id=rabbit_hole_id)
        return {"rabbit_hole_id": rabbit_hole_id, "events_created": 0, "events_updated": 0}

    retrieved_at = datetime.now(UTC)
    temporal = _extract_all(claims, retrieved_at)
    events = _build_events(rabbit_hole_id, temporal, claims)

    if not events:
        log.info(
            "timeline.no_events",
            rabbit_hole_id=rabbit_hole_id,
            claims_scanned=len(claims),
            temporal_entries=len(temporal),
        )
        return {
            "rabbit_hole_id": rabbit_hole_id,
            "claims_scanned": len(claims),
            "temporal_entries": len(temporal),
            "events_created": 0,
            "events_updated": 0,
        }

    with _neo4j_driver() as driver:
        counts = _write_graph(driver, rabbit_hole_id, events)

    created = counts["events_created"]
    updated = len(events) - created

    for event in events:
        if event.id in counts["new_event_ids"]:
            publish_ws(
                rabbit_hole_id,
                ws_event(
                    "node_added",
                    rabbit_hole_id,
                    {
                        "id": event.id,
                        "type": "eventNode",
                        "label": event.title,
                        "date_start": event.date_start,
                    },
                ),
            )

    if created or counts["edges_created"] or counts["edges_deleted"]:
        bump_graph_counts(
            rabbit_hole_id,
            nodes=created,
            edges=counts["edges_created"] - counts["edges_deleted"],
        )

    log.info(
        "timeline.done",
        rabbit_hole_id=rabbit_hole_id,
        claims_scanned=len(claims),
        temporal_entries=len(temporal),
        events=len(events),
        events_created=created,
        events_updated=updated,
        edges_created=counts["edges_created"],
        edges_deleted=counts["edges_deleted"],
    )
    return {
        "rabbit_hole_id": rabbit_hole_id,
        "claims_scanned": len(claims),
        "temporal_entries": len(temporal),
        "events_created": created,
        "events_updated": updated,
        "edges_created": counts["edges_created"],
        "edges_deleted": counts["edges_deleted"],
    }


@contextmanager
def _neo4j_driver() -> Iterator[Driver]:
    """Neo4j driver that is always closed, including on the error path."""
    driver: Driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
    try:
        yield driver
    finally:
        driver.close()


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


def _load_claims(driver: Driver, rabbit_hole_id: str) -> list[dict[str, str]]:
    """Claims that plausibly mention a date, narrowed twice (Cypher, then Python)."""
    with driver.session() as session:
        records = session.run(
            f"""
            MATCH (c:{CLAIM_LABEL} {{rabbit_hole_id: $rabbit_hole_id}})
            WHERE c.text IS NOT NULL AND c.text =~ $pattern
            RETURN c.id AS id, c.text AS text
            LIMIT $limit
            """,
            {
                "rabbit_hole_id": rabbit_hole_id,
                "pattern": _TEMPORAL_PATTERN,
                "limit": MAX_CLAIMS_SCAN,
            },
        )
        rows = [{"id": r["id"], "text": r["text"]} for r in records]

    # The Cypher regex is a coarse filter; this is the authoritative one and also
    # guards against a Neo4j build that treats the pattern differently.
    claims = [
        row
        for row in rows
        if isinstance(row["id"], str)
        and isinstance(row["text"], str)
        and _TEMPORAL_RE.match(row["text"])
    ]
    log.info("timeline.claims_loaded", candidates=len(rows), temporal=len(claims))
    return claims


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------


def _extract_all(claims: list[dict[str, str]], retrieved_at: datetime) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for start in range(0, len(claims), CLAIMS_PER_LLM_CALL):
        batch = claims[start : start + CLAIMS_PER_LLM_CALL]
        payload = [{"claim_id": c["id"], "text": c["text"]} for c in batch]
        entries.extend(_extract_temporal(payload, retrieved_at))
    return entries


@retry(
    retry=retry_if_exception_type((LLMError, httpx.HTTPError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=20),
    reraise=True,
)
def _extract_temporal(
    claims: list[dict[str, str]],
    retrieved_at: datetime,
) -> list[dict[str, Any]]:
    prompt = TEMPORAL_EXTRACTION_V1.format(
        retrieved_at=retrieved_at.isoformat(),
        claims_json=json.dumps(claims, indent=2, ensure_ascii=False),
    )
    completion = SyncChatClient().complete(
        system="You extract temporal expressions and return only valid JSON.",
        messages=[{"role": "user", "content": prompt}],
        model=fast_model(),
        max_tokens=2048,
        temperature=0.0,
    )
    log.info(
        "timeline.llm",
        claims=len(claims),
        input_tokens=completion.input_tokens,
        output_tokens=completion.output_tokens,
        cost_usd=completion.cost_usd,
    )

    parsed = _parse_json_object(completion.text, context="temporal_extraction")
    raw_entries = parsed.get("temporal_claims")
    if not isinstance(raw_entries, list):
        log.warning("timeline.bad_payload_shape", keys=sorted(parsed)[:10])
        return []
    return [entry for entry in raw_entries if isinstance(entry, dict)]


def _parse_json_object(text: str, *, context: str) -> dict[str, Any]:
    """Extract a JSON object from model output, tolerating fences and prose."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise LLMError(f"empty LLM response for {context!r}")

    if "```" in cleaned:
        parts = cleaned.split("```")
        if len(parts) >= 2 and parts[1].strip():
            body = parts[1].strip()
            if body[:4].lower() == "json":
                body = body[4:].strip()
            cleaned = body

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end <= start:
            raise LLMError(
                f"no JSON object in LLM response for {context!r}: {cleaned[:200]!r}"
            ) from None
        try:
            parsed = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(
                f"unparseable LLM JSON for {context!r} ({exc}): {cleaned[:200]!r}"
            ) from exc

    if not isinstance(parsed, dict):
        raise LLMError(
            f"LLM response for {context!r} was {type(parsed).__name__}, expected an object"
        )
    return parsed


# ---------------------------------------------------------------------------
# Cluster
# ---------------------------------------------------------------------------


def _build_events(
    rabbit_hole_id: str,
    temporal: list[dict[str, Any]],
    claims: list[dict[str, str]],
) -> list[_Event]:
    claim_text = {c["id"]: c["text"] for c in claims}
    clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
    dropped = 0

    for entry in temporal:
        claim_id = entry.get("claim_id") or entry.get("id")
        if not isinstance(claim_id, str) or claim_id not in claim_text:
            dropped += 1
            log.debug("timeline.drop_unknown_claim", claim_id=str(claim_id)[:64])
            continue

        date_start = _normalise_date(entry.get("date_start"))
        if date_start is None:
            dropped += 1
            log.debug(
                "timeline.drop_unparseable_date",
                claim_id=claim_id,
                raw=str(entry.get("date_start"))[:40],
            )
            continue

        date_end = _normalise_date(entry.get("date_end")) or date_start
        if date_end < date_start:
            date_end = date_start

        title = entry.get("event_title")
        title = " ".join(str(title).split())[:MAX_TITLE_CHARS] if title else ""

        clusters[date_start[:7]].append(
            {
                "claim_id": claim_id,
                "date_start": date_start,
                "date_end": date_end,
                "title": title,
                "confidence": _clamp(entry.get("confidence"), 0.0, 1.0, 0.5),
            }
        )

    events: list[_Event] = []
    for date_key in sorted(clusters):
        entries = clusters[date_key]
        claim_ids: list[str] = []
        for entry in entries:
            if entry["claim_id"] not in claim_ids:
                claim_ids.append(entry["claim_id"])

        title = next((e["title"] for e in entries if e["title"]), "") or f"Events of {date_key}"
        description = _describe(claim_ids, claim_text)
        events.append(
            _Event(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:event:{rabbit_hole_id}:{date_key}")),
                title=title,
                date_start=min(e["date_start"] for e in entries),
                date_end=max(e["date_end"] for e in entries),
                description=description,
                claim_count=len(claim_ids),
                claim_ids=claim_ids,
            )
        )

    if len(events) > MAX_EVENTS:
        log.warning("timeline.events_truncated", total=len(events), limit=MAX_EVENTS)
        events = events[:MAX_EVENTS]

    if dropped:
        log.info(
            "timeline.entries_dropped",
            dropped=dropped,
            kept=sum(len(bucket) for bucket in clusters.values()),
        )
    return events


def _describe(claim_ids: list[str], claim_text: dict[str, str]) -> str:
    """A short, human-readable description built from the clustered claims."""
    seen: list[str] = []
    for claim_id in claim_ids[:8]:
        text = " ".join((claim_text.get(claim_id) or "").split())
        if text and text not in seen:
            seen.append(text)
    description = " · ".join(seen)
    return description[:MAX_DESCRIPTION_CHARS]


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------


def _write_graph(driver: Driver, rabbit_hole_id: str, events: list[_Event]) -> dict[str, Any]:
    now_iso = datetime.now(UTC).isoformat()
    run_id = str(uuid.uuid4())
    params_common = {"rabbit_hole_id": rabbit_hole_id, "now": now_iso, "run_id": run_id}

    event_rows = [
        {
            "id": event.id,
            "title": event.title,
            "date_start": event.date_start,
            "date_end": event.date_end,
            "description": event.description,
            "claim_count": event.claim_count,
        }
        for event in events
    ]
    links = [
        {"claim_id": claim_id, "event_id": event.id}
        for event in events
        for claim_id in event.claim_ids
    ]
    ordered = sorted(events, key=lambda e: (e.date_start, e.date_end, e.id))
    pairs = [
        {"from_id": ordered[i].id, "to_id": ordered[i + 1].id} for i in range(len(ordered) - 1)
    ]

    with driver.session() as session:
        created_rows = session.run(
            f"""
            UNWIND $events AS ev
            MERGE (e:{EVENT_LABEL} {{id: ev.id}})
            ON CREATE SET e.created_at = $now
            SET e.title = ev.title,
                e.date_start = ev.date_start,
                e.date_end = ev.date_end,
                e.description = ev.description,
                e.claim_count = ev.claim_count,
                e.kind = 'timeline',
                e.rabbit_hole_id = $rabbit_hole_id,
                e.updated_at = $now
            WITH e, (e.created_at = $now) AS is_new
            RETURN collect(CASE WHEN is_new THEN e.id END) AS new_ids
            """,
            {**params_common, "events": event_rows},
        ).single()
        new_event_ids: list[str] = (
            [str(value) for value in created_rows["new_ids"]] if created_rows else []
        )

        mentions = session.run(
            f"""
            UNWIND $links AS l
            MATCH (c:{CLAIM_LABEL} {{id: l.claim_id, rabbit_hole_id: $rabbit_hole_id}})
            MATCH (e:{EVENT_LABEL} {{id: l.event_id, rabbit_hole_id: $rabbit_hole_id}})
            MERGE (c)-[m:{MENTIONS_REL}]->(e)
            ON CREATE SET m.created_at = $now
            SET m.timeline_run_id = $run_id
            RETURN sum(CASE WHEN m.created_at = $now THEN 1 ELSE 0 END) AS created
            """,
            {**params_common, "links": links},
        ).single()
        mentions_created = _record_int(mentions, "created")

        precedes_created = 0
        if pairs:
            precedes = session.run(
                f"""
                UNWIND $pairs AS p
                MATCH (a:{EVENT_LABEL} {{id: p.from_id, rabbit_hole_id: $rabbit_hole_id}})
                MATCH (b:{EVENT_LABEL} {{id: p.to_id, rabbit_hole_id: $rabbit_hole_id}})
                MERGE (a)-[r:{PRECEDES_REL}]->(b)
                ON CREATE SET r.created_at = $now
                SET r.run_id = $run_id
                RETURN sum(CASE WHEN r.created_at = $now THEN 1 ELSE 0 END) AS created
                """,
                {**params_common, "pairs": pairs},
            ).single()
            precedes_created = _record_int(precedes, "created")

        # Sweep edges this task built on an earlier run but did not rebuild now.
        # Scoped to this rabbit hole, and (for MENTIONS) only to edges timeline
        # created — extraction.py also writes Claim-[:MENTIONS]->Event entity
        # edges, which must survive.
        stale_precedes = session.run(
            f"""
            MATCH (a:{EVENT_LABEL} {{rabbit_hole_id: $rabbit_hole_id}})
                  -[r:{PRECEDES_REL}]->
                  (b:{EVENT_LABEL})
            WHERE r.run_id IS NULL OR r.run_id <> $run_id
            DELETE r
            RETURN count(*) AS deleted
            """,
            params_common,
        ).single()
        stale_mentions = session.run(
            f"""
            MATCH (c:{CLAIM_LABEL})
                  -[m:{MENTIONS_REL}]->
                  (e:{EVENT_LABEL} {{rabbit_hole_id: $rabbit_hole_id}})
            WHERE m.timeline_run_id IS NOT NULL AND m.timeline_run_id <> $run_id
            DELETE m
            RETURN count(*) AS deleted
            """,
            params_common,
        ).single()

    return {
        "events_created": len(new_event_ids),
        "new_event_ids": set(new_event_ids),
        "edges_created": mentions_created + precedes_created,
        "edges_deleted": _record_int(stale_precedes, "deleted")
        + _record_int(stale_mentions, "deleted"),
    }


# ---------------------------------------------------------------------------
# Validators
# ---------------------------------------------------------------------------


def _normalise_date(value: object) -> str | None:
    """Parse ``YYYY[-MM[-DD]]`` (or a datetime) into a validated ISO string."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return None

    text = value.strip()
    if text.lower() in _NULLISH:
        return None

    # Tolerate a full ISO timestamp ("2019-03-04T00:00:00Z"): keep the date part.
    if "T" in text:
        text = text.split("T", 1)[0].strip()
    elif " " in text:
        head = text.split(" ", 1)[0]
        if _DATE_RE.match(head):
            text = head

    match = _DATE_RE.match(text)
    if match is None:
        return None

    year = int(match.group(1))
    if not MIN_YEAR <= year <= MAX_YEAR:
        return None
    if match.group(2) is None:
        return f"{year:04d}"

    month = int(match.group(2))
    if not 1 <= month <= 12:
        return None
    if match.group(3) is None:
        return f"{year:04d}-{month:02d}"

    day = int(match.group(3))
    try:
        date(year, month, day)  # rejects 2023-02-30, 2021-13-01, ...
    except ValueError:
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def _record_int(record: Any, key: str) -> int:
    """Read an integer field from a Neo4j record, tolerating None and nulls."""
    if record is None:
        return 0
    try:
        value = record[key]
    except (KeyError, IndexError, TypeError):
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _require_uuid(value: object, field_name: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a UUID, got {value!r}") from exc


def _clamp(value: object, low: float, high: float, default: float) -> float:
    try:
        return max(low, min(high, float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
