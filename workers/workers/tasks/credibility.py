"""
Credibility Scoring Task.

Scores each source on:

- **Domain reputation** tier (curated allowlist, longest-suffix matched)
- **Source type** baseline (paper > article > reddit > youtube)
- **Recency** of the publication (newer = slightly higher)
- **Independent corroboration** - how many *other* sources in the graph support
  this source's claims via ``SUPPORTS`` edges

Bias is a **range estimate**, not a single number: it is stored as ``bias_low`` /
``bias_high`` on the graph node with the midpoint in ``bias_score`` for sorting,
so the UI never presents it as measured fact.

Fixes over the original, in order of how badly they hurt:

* **The Neo4j driver is always closed.** It was closed on the happy path only, so
  every retry-exhausted scoring attempt leaked a connection pool - the classic
  way a worker dies hours later with "too many open files".
* **The Postgres cast is real SQL.** ``WHERE id = :id::uuid`` inside a
  SQLAlchemy ``text()`` block is parsed as bind parameter ``id`` followed by a
  stray ``::uuid`` and raises at execution time - the credibility score was
  therefore *never* written to Postgres. It is now ``CAST(:id AS uuid)``.
* **The engine is pooled.** A brand-new ``create_engine`` (and TLS handshake) per
  source, disposed immediately, was both slow and unbounded under fan-out. One
  lazily-created pooled engine, ``pool_pre_ping=True``, shared by the process.
* **Failures are logged, not swallowed.** ``_extract_domain``'s
  ``except Exception: return ""`` hid malformed URLs; the task's bare
  ``except Exception: raise self.retry(...)`` retried permanent input errors three
  times and left no log line explaining why a source had no score.
* **The score means what the docstring says.** Corroboration and recency were
  documented and then ignored. Recency is now computed from ``published_at``
  (falling back to ``retrieved_at``) and corroboration is counted from
  ``SUPPORTS`` edges, so two sources making the same claim no longer score
  identically to one shouting into the void.
* **Subdomains match their tier.** ``edition.cnn.com`` and ``www.bbc.co.uk`` used
  to fall through to the 0.50 default because only an exact netloc match counted.
* **Every write is checked.** A ``MATCH`` that updates zero nodes (source not yet
  in the graph) is logged instead of silently reporting success.

Task name and signature are unchanged:
``workers.tasks.credibility.score_source_task``.
"""

from __future__ import annotations

import math
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import urlparse

import structlog
from neo4j import Driver, GraphDatabase
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from rhm_shared_types.models import EdgeType, NodeLabel, SourceType
from workers.celery_app import app

log = structlog.get_logger(__name__)

NEO4J_URI: Final = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER: Final = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD: Final = os.environ.get("NEO4J_PASSWORD", "rabbitholepass")
SYNC_DATABASE_URL: Final = os.environ.get(
    "SYNC_DATABASE_URL", "postgresql://rhm:rhm@localhost:5432/rabbithole"
)

# Domain reputation tiers (0.0-1.0)
DOMAIN_TIERS: Final[dict[str, float]] = {
    # Tier 1 - high credibility reference sources
    "reuters.com": 0.92,
    "apnews.com": 0.92,
    "bbc.com": 0.88,
    "bbc.co.uk": 0.88,
    "nature.com": 0.95,
    "science.org": 0.95,
    "thelancet.com": 0.95,
    "nejm.org": 0.95,
    "arxiv.org": 0.85,
    "pubmed.ncbi.nlm.nih.gov": 0.90,
    "economist.com": 0.85,
    "ft.com": 0.85,
    "nytimes.com": 0.80,
    "theguardian.com": 0.78,
    "washingtonpost.com": 0.78,
    # Tier 2 - moderate credibility
    "cnn.com": 0.65,
    "foxnews.com": 0.55,
    "huffpost.com": 0.60,
    "reddit.com": 0.40,
    "youtube.com": 0.35,
}

SOURCE_TYPE_BASELINE: Final[dict[SourceType, float]] = {
    SourceType.PAPER: 0.85,
    SourceType.ARTICLE: 0.60,
    SourceType.REDDIT: 0.35,
    SourceType.YOUTUBE: 0.40,
}

# Bias is an estimate band, never a point measurement.
BIAS_BANDS: Final[dict[SourceType, tuple[float, float]]] = {
    SourceType.PAPER: (0.00, 0.15),
    SourceType.ARTICLE: (0.05, 0.30),
    SourceType.REDDIT: (0.10, 0.45),
    SourceType.YOUTUBE: (0.15, 0.50),
}
DEFAULT_BIAS_BAND: Final = (0.10, 0.40)

DEFAULT_DOMAIN_SCORE: Final = 0.50
DEFAULT_TYPE_SCORE: Final = 0.50
DOMAIN_WEIGHT: Final = 0.55
TYPE_WEIGHT: Final = 0.35
RECENCY_WEIGHT: Final = 0.10
CORROBORATION_BONUS_PER_SOURCE: Final = 0.03
CORROBORATION_BONUS_CAP: Final = 0.09
MIN_SCORE: Final = 0.10
MAX_SCORE: Final = 0.95

RECENCY_FRESH_DAYS: Final = 30.0
RECENCY_HORIZON_DAYS: Final = 365.0 * 5

_engine: Engine | None = None
_engine_lock = threading.Lock()

SOURCE_LABEL: Final = NodeLabel.SOURCE.value
CLAIM_LABEL: Final = NodeLabel.CLAIM.value
SUPPORTS_REL: Final = EdgeType.SUPPORTS.value


@dataclass(slots=True)
class _Assessment:
    credibility_score: float
    domain_score: float
    type_score: float
    recency_score: float
    corroboration_count: int
    bias_low: float
    bias_high: float

    @property
    def bias_score(self) -> float:
        return round((self.bias_low + self.bias_high) / 2, 4)

    def as_dict(self) -> dict[str, float | int]:
        return {
            "credibility_score": self.credibility_score,
            "domain_reputation": self.domain_score,
            "source_type_baseline": self.type_score,
            "recency": self.recency_score,
            "corroboration_count": self.corroboration_count,
            "bias_score": self.bias_score,
            "bias_low": self.bias_low,
            "bias_high": self.bias_high,
        }


# ---------------------------------------------------------------------------
# Task
# ---------------------------------------------------------------------------


@app.task(
    bind=True,
    name="workers.tasks.credibility.score_source_task",
    max_retries=3,
    default_retry_delay=10,
)
def score_source_task(self, source_id: str, url: str, source_type: str) -> dict[str, Any]:
    """Score one source and persist the result to Postgres and Neo4j."""
    try:
        source_uuid = _require_uuid(source_id, "source_id")
        parsed_type = _parse_source_type(source_type)
        if not isinstance(url, str) or not url.strip():
            raise ValueError(f"url must be a non-empty string, got {url!r}")

        assessment = _assess(source_uuid, url.strip(), parsed_type)

        _update_source_credibility(source_uuid, assessment)
        graph_updated = _update_graph(source_uuid, assessment)

        result: dict[str, Any] = {
            "source_id": source_uuid,
            "url": url,
            "source_type": parsed_type.value,
            "graph_node_updated": graph_updated,
            **assessment.as_dict(),
        }
        log.info("credibility.scored", **result)
        return result

    except ValueError as exc:
        # Malformed input is permanent; retrying only burns three attempts.
        log.error("credibility.invalid_input", source_id=source_id, url=url, error=str(exc))
        raise
    except Exception as exc:
        log.error(
            "credibility.failed",
            source_id=source_id,
            url=url,
            source_type=source_type,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        raise self.retry(exc=exc)


def _assess(source_id: str, url: str, source_type: SourceType) -> _Assessment:
    domain = _extract_domain(url)
    domain_score = _domain_tier(domain)
    type_score = SOURCE_TYPE_BASELINE.get(source_type, DEFAULT_TYPE_SCORE)
    bias_low, bias_high = BIAS_BANDS.get(source_type, DEFAULT_BIAS_BAND)

    published_at, retrieved_at = _fetch_source_times(source_id)
    recency_score = _recency_score(published_at or retrieved_at)
    corroboration = _corroboration_count(source_id)

    raw = (
        domain_score * DOMAIN_WEIGHT
        + type_score * TYPE_WEIGHT
        + recency_score * RECENCY_WEIGHT
        + min(CORROBORATION_BONUS_CAP, corroboration * CORROBORATION_BONUS_PER_SOURCE)
    )
    score = _clamp_score(raw)

    log.debug(
        "credibility.components",
        source_id=source_id,
        domain=domain,
        domain_score=domain_score,
        type_score=type_score,
        recency_score=recency_score,
        corroboration=corroboration,
        raw=raw,
        score=score,
    )
    return _Assessment(
        credibility_score=score,
        domain_score=domain_score,
        type_score=type_score,
        recency_score=round(recency_score, 4),
        corroboration_count=corroboration,
        bias_low=bias_low,
        bias_high=bias_high,
    )


# ---------------------------------------------------------------------------
# Scoring helpers
# ---------------------------------------------------------------------------


def _extract_domain(url: str) -> str:
    """Hostname of a URL, tolerating scheme-less input and userinfo/ports."""
    candidate = url.strip()
    parsed = urlparse(candidate)
    if not parsed.netloc:
        # "example.com/path" - urlparse reads the whole thing as a path.
        parsed = urlparse(f"//{candidate}")
    netloc = parsed.netloc.lower()
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    host = netloc.split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    if not host:
        log.warning("credibility.domain_unparseable", url=url[:200])
    return host


def _domain_tier(domain: str) -> float:
    """Exact match first, then longest registered-suffix match."""
    if not domain:
        return DEFAULT_DOMAIN_SCORE
    if domain in DOMAIN_TIERS:
        return DOMAIN_TIERS[domain]
    best: float | None = None
    best_len = 0
    for known, tier in DOMAIN_TIERS.items():
        if domain.endswith(f".{known}") and len(known) > best_len:
            best, best_len = tier, len(known)
    return best if best is not None else DEFAULT_DOMAIN_SCORE


def _recency_score(reference: datetime | None) -> float:
    """1.0 for fresh material, decaying to 0.0 across the horizon; 0.5 if unknown."""
    if reference is None:
        return 0.5
    moment = reference
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    age_days = (datetime.now(UTC) - moment).total_seconds() / 86400.0
    if age_days <= RECENCY_FRESH_DAYS:
        return 1.0
    if age_days >= RECENCY_HORIZON_DAYS:
        return 0.0
    span = RECENCY_HORIZON_DAYS - RECENCY_FRESH_DAYS
    return max(0.0, min(1.0, 1.0 - (age_days - RECENCY_FRESH_DAYS) / span))


def _clamp_score(value: float) -> float:
    if not math.isfinite(value):
        log.warning("credibility.non_finite_score", value=str(value))
        return DEFAULT_TYPE_SCORE
    return round(max(MIN_SCORE, min(MAX_SCORE, value)), 4)


def _parse_source_type(value: object) -> SourceType:
    if isinstance(value, SourceType):
        return value
    if isinstance(value, str):
        try:
            return SourceType(value.strip().lower())
        except ValueError:
            log.warning("credibility.unknown_source_type", value=value[:60])
    else:
        log.warning("credibility.unknown_source_type", value=type(value).__name__)
    return SourceType.ARTICLE


def _require_uuid(value: object, field_name: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a UUID, got {value!r}") from exc


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _get_engine() -> Engine:
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = create_engine(
                    SYNC_DATABASE_URL,
                    pool_pre_ping=True,
                    pool_size=5,
                    max_overflow=5,
                    pool_recycle=1800,
                )
    return _engine


def _fetch_source_times(source_id: str) -> tuple[datetime | None, datetime | None]:
    """Publication and retrieval timestamps for recency, or (None, None)."""
    with _get_engine().connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT published_at, retrieved_at
                FROM sources
                WHERE id = CAST(:id AS uuid)
                """
            ),
            {"id": source_id},
        ).first()

    if row is None:
        log.warning("credibility.source_row_missing", source_id=source_id)
        return None, None
    return row.published_at, row.retrieved_at


def _corroboration_count(source_id: str) -> int:
    """Distinct other sources whose claims support this source's claims.

    Read from ``SUPPORTS`` edges, which the contradiction pass writes. With no
    corroborating sources yet in the graph this is 0 - an honest zero rather than
    a fabricated estimate.
    """
    driver: Driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
    try:
        with driver.session() as session:
            record = session.run(
                f"""
                MATCH (s:{SOURCE_LABEL} {{id: $source_id}})-[:CONTAINS_CLAIM]->(c:{CLAIM_LABEL})
                MATCH (other:{SOURCE_LABEL})-[:CONTAINS_CLAIM]->(oc:{CLAIM_LABEL})
                MATCH (oc)-[:{SUPPORTS_REL}]-(c)
                WHERE other.id <> $source_id
                RETURN count(DISTINCT other.id) AS corroboration
                """,
                {"source_id": source_id},
            ).single()
    finally:
        driver.close()

    if record is None:
        return 0
    try:
        return int(record["corroboration"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        return 0


def _update_source_credibility(source_id: str, assessment: _Assessment) -> None:
    with _get_engine().begin() as conn:
        result = conn.execute(
            text(
                """
                UPDATE sources
                SET credibility_score = :score,
                    bias_score = :bias
                WHERE id = CAST(:id AS uuid)
                """
            ),
            {"score": assessment.credibility_score, "bias": assessment.bias_score, "id": source_id},
        )
    if result.rowcount == 0:
        log.warning("credibility.postgres_no_row", source_id=source_id)


def _update_graph(source_id: str, assessment: _Assessment) -> bool:
    """Mirror the score onto the Source node. Returns True when a node matched."""
    now_iso = datetime.now(UTC).isoformat()
    driver: Driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
    try:
        with driver.session() as session:
            record = session.run(
                f"""
                MATCH (s:{SOURCE_LABEL} {{id: $source_id}})
                SET s.credibility_score = $score,
                    s.bias_score = $bias_score,
                    s.bias_low = $bias_low,
                    s.bias_high = $bias_high,
                    s.domain_reputation = $domain_reputation,
                    s.source_type_baseline = $source_type_baseline,
                    s.recency_score = $recency,
                    s.corroboration_count = $corroboration_count,
                    s.credibility_scored_at = $now
                RETURN count(s) AS updated
                """,
                {
                    "source_id": source_id,
                    "score": assessment.credibility_score,
                    "bias_score": assessment.bias_score,
                    "bias_low": assessment.bias_low,
                    "bias_high": assessment.bias_high,
                    "domain_reputation": assessment.domain_score,
                    "source_type_baseline": assessment.type_score,
                    "recency": assessment.recency_score,
                    "corroboration_count": assessment.corroboration_count,
                    "now": now_iso,
                },
            ).single()
    finally:
        driver.close()

    updated = 0
    if record is not None:
        try:
            updated = int(record["updated"] or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            updated = 0
    if updated == 0:
        log.warning("credibility.graph_node_missing", source_id=source_id)
    return updated > 0
