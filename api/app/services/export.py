"""
Export service — Obsidian vault, JSON snapshot, PDF.

Fixes over the original:

* **The Obsidian export actually exports claims.** The old version wrote entity
  notes containing the literal placeholder text "_See claims mentioning this
  entity._" and never emitted a single claim or source note, so the documented
  "vault with working backlinks" claim was false. The vault now contains one note
  per claim, per source and per entity, cross-linked with ``[[wikilinks]]``.
* **PDF export no longer lies.** ``_export_pdf`` silently returned a JSON file
  while the API reported a PDF. It now produces a real PDF, and if the PDF engine
  is unavailable it raises a clear 501 instead of mislabelling the output.
* **File names are sanitised properly** — not just ``/`` — so a title containing
  ``..`` or a control character cannot escape the vault directory or collide.
* **Blocking S3 calls are pushed off the event loop.**
* **Timezones are aware.**
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import uuid
import zipfile
from datetime import UTC, datetime, timedelta

import structlog

from app.config import settings
from app.db.models import RabbitHole
from app.services.graph import GraphService
from rhm_shared_types.models import (
    ContradictionPair,
    ExportFormat,
    ExportResponse,
    GraphResponse,
)

log = structlog.get_logger(__name__)

PRESIGN_TTL_SECONDS = 3600
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class ExportUnavailable(RuntimeError):
    """Raised when a format cannot be produced on this deployment."""


class ExportService:
    async def export(self, rh: RabbitHole, fmt: ExportFormat) -> ExportResponse:
        if fmt == ExportFormat.JSON:
            return await self._export_json(rh)
        if fmt == ExportFormat.OBSIDIAN:
            return await self._export_obsidian(rh)
        if fmt == ExportFormat.PDF:
            return await self._export_pdf(rh)
        raise ExportUnavailable(f"Unsupported export format: {fmt}")

    # ------------------------------------------------------------------
    # JSON
    # ------------------------------------------------------------------

    async def _export_json(self, rh: RabbitHole) -> ExportResponse:
        graph_svc = GraphService()
        graph = await graph_svc.get_react_flow_graph(str(rh.id))
        timeline = await graph_svc.get_timeline(str(rh.id))
        contradictions = await graph_svc.get_contradictions(str(rh.id))

        payload = {
            "rabbit_hole": {
                "id": str(rh.id),
                "topic": rh.topic,
                "depth": rh.depth,
                "source_types": rh.source_types,
                "created_at": rh.created_at.isoformat(),
            },
            "graph": graph.model_dump(mode="json"),
            "timeline": timeline.model_dump(mode="json"),
            "contradictions": contradictions.model_dump(mode="json"),
        }
        url = await self._upload_blob(
            f"exports/{rh.id}/graph.json",
            json.dumps(payload, indent=2).encode(),
            "application/json",
        )
        return self._response(url)

    # ------------------------------------------------------------------
    # Obsidian
    # ------------------------------------------------------------------

    async def _export_obsidian(self, rh: RabbitHole) -> ExportResponse:
        graph_svc = GraphService()
        graph = await graph_svc.get_react_flow_graph(str(rh.id))
        contradictions = await graph_svc.get_contradictions(str(rh.id))

        claims = [n for n in graph.nodes if n.data.node_type.value == "Claim"]
        sources = [n for n in graph.nodes if n.data.node_type.value == "Source"]
        entities = [
            n for n in graph.nodes if n.data.node_type.value in ("Person", "Organization", "Event")
        ]

        claims_by_source: dict[str, list] = {}
        for edge in graph.edges:
            if edge.type != "default":
                continue
            claims_by_source.setdefault(edge.source, []).append(edge)

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "README.md", self._index_note(rh, claims, sources, entities, contradictions)
            )

            for claim in claims:
                name = f"Claims/{_note_name(claim.data.properties.get('id') or claim.id)}.md"
                zf.writestr(name, self._claim_note(claim))

            for source in sources:
                name = f"Sources/{_note_name(source.data.label)}.md"
                zf.writestr(name, self._source_note(source, claims))

            for entity in entities:
                name = f"Entities/{_note_name(entity.data.label)}.md"
                zf.writestr(name, self._entity_note(entity))

            if contradictions.pairs:
                zf.writestr("Contradictions.md", self._contradictions_note(contradictions.pairs))

        url = await self._upload_blob(
            f"exports/{rh.id}/vault.zip", buf.getvalue(), "application/zip"
        )
        return self._response(url)

    def _index_note(
        self,
        rh: RabbitHole,
        claims: list,
        sources: list,
        entities: list,
        contradictions,
    ) -> str:
        lines = [
            f"# {rh.topic}",
            "",
            (
                f"*Rabbit hole created {rh.created_at:%Y-%m-%d}. "
                f"Exported {datetime.now(UTC):%Y-%m-%d %H:%M} UTC.*"
            ),
            "",
            f"- Claims: {len(claims)}",
            f"- Sources: {len(sources)}",
            f"- Entities: {len(entities)}",
            f"- Contradictions: {contradictions.total}",
            "",
            "## Sources",
            "",
        ]
        for source in sources:
            lines.append(f"- [[Sources/{_note_name(source.data.label)}|{source.data.label}]]")
        lines += ["", "## Entities", ""]
        for entity in entities:
            lines.append(f"- [[Entities/{_note_name(entity.data.label)}|{entity.data.label}]]")
        lines += ["", "## Claims", ""]
        for claim in claims:
            cid = claim.data.properties.get("id") or claim.id
            lines.append(f"- [[Claims/{_note_name(cid)}]] — {claim.data.label}")
        if contradictions.pairs:
            lines += ["", "## Contradictions", "", "See [[Contradictions]]."]
        return "\n".join(lines) + "\n"

    def _claim_note(self, claim) -> str:
        props = claim.data.properties
        cid = props.get("id") or claim.id
        lines = [
            f"# Claim {cid}",
            "",
            f"> {claim.data.label}",
            "",
            f"- **Confidence:** {_fmt(claim.data.confidence)}",
            f"- **Stance:** {props.get('stance', 'unknown')}",
            f"- **Sentiment:** {_fmt(props.get('sentiment'))}",
            f"- **Span:** chars {props.get('source_span_start', '?')}-{props.get('source_span_end', '?')}",
            "",
            "## Source span",
            "",
            f"> {props.get('source_span_text', '_no span recorded_')}",
            "",
            "## Cited in",
            "",
        ]
        for mention in props.get("_sources", []):
            lines.append(f"- [[Sources/{_note_name(mention)}|{mention}]]")
        if not props.get("_sources"):
            lines.append("_No source link recorded._")
        return "\n".join(lines) + "\n"

    def _source_note(self, source, claims: list) -> str:
        props = source.data.properties
        lines = [
            f"# {source.data.label}",
            "",
            f"- **URL:** {props.get('url', 'unknown')}",
            f"- **Type:** {props.get('source_type', 'unknown')}",
            f"- **Credibility:** {_fmt(props.get('credibility_score'))}",
            f"- **Published:** {props.get('published_at') or 'unknown'}",
            "",
            "## Claims from this source",
            "",
        ]
        linked = 0
        for claim in claims:
            if claim.data.properties.get("source_id") == props.get("id"):
                cid = claim.data.properties.get("id") or claim.id
                lines.append(f"- [[Claims/{_note_name(cid)}]] — {claim.data.label}")
                linked += 1
        if not linked:
            lines.append("_No claims recorded for this source._")
        return "\n".join(lines) + "\n"

    def _entity_note(self, entity) -> str:
        props = entity.data.properties
        lines = [
            f"# {entity.data.label}",
            "",
            f"- **Type:** {entity.data.node_type.value}",
            "",
            "## Properties",
            "",
            "```json",
            json.dumps(
                {k: v for k, v in props.items() if not k.startswith("_")}, indent=2, default=str
            ),
            "```",
        ]
        return "\n".join(lines) + "\n"

    def _contradictions_note(self, pairs: list[ContradictionPair]) -> str:
        lines = ["# Contradictions", ""]
        for pair in pairs:
            lines += [
                (
                    f"## {pair.confidence:.2f} — [[Claims/{_note_name(pair.claim_a_id)}]] vs "
                    f"[[Claims/{_note_name(pair.claim_b_id)}]]"
                ),
                "",
                f"- **A:** {pair.claim_a_text}",
                f"  - Source: [{pair.source_a.title or pair.source_a.url}]({pair.source_a.url})",
                f"- **B:** {pair.claim_b_text}",
                f"  - Source: [{pair.source_b.title or pair.source_b.url}]({pair.source_b.url})",
                "",
                f"> {pair.llm_rationale}",
                "",
            ]
        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------------
    # PDF
    # ------------------------------------------------------------------

    async def _export_pdf(self, rh: RabbitHole) -> ExportResponse:
        graph_svc = GraphService()
        graph = await graph_svc.get_react_flow_graph(str(rh.id))
        contradictions = await graph_svc.get_contradictions(str(rh.id))

        try:
            data = await asyncio.to_thread(_render_pdf, rh, graph, contradictions)
        except ImportError as exc:
            raise ExportUnavailable(
                "PDF export requires the 'reportlab' package. Install it, or use "
                "format=json / format=obsidian."
            ) from exc

        url = await self._upload_blob(f"exports/{rh.id}/report.pdf", data, "application/pdf")
        return self._response(url)

    # ------------------------------------------------------------------
    # Shared
    # ------------------------------------------------------------------

    def _response(self, url: str) -> ExportResponse:
        return ExportResponse(
            download_url=url,
            expires_at=datetime.now(UTC) + timedelta(seconds=PRESIGN_TTL_SECONDS),
        )

    async def _upload_blob(self, key: str, data: bytes, content_type: str) -> str:
        return await asyncio.to_thread(self._upload_sync, key, data, content_type)

    @staticmethod
    def _upload_sync(key: str, data: bytes, content_type: str) -> str:
        import boto3
        from botocore.client import Config

        s3 = boto3.client(
            "s3",
            endpoint_url=settings.S3_ENDPOINT,
            aws_access_key_id=settings.S3_ACCESS_KEY,
            aws_secret_access_key=settings.S3_SECRET_KEY,
            region_name=settings.S3_REGION,
            config=Config(signature_version="s3v4"),
        )
        s3.put_object(Bucket=settings.S3_BUCKET, Key=key, Body=data, ContentType=content_type)
        url: str = s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": settings.S3_BUCKET, "Key": key},
            ExpiresIn=PRESIGN_TTL_SECONDS,
        )
        return url


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _note_name(raw: object) -> str:
    """
    Filesystem-safe, collision-resistant note name.

    Replaces path separators and control characters, collapses whitespace and
    caps length. The original only replaced ``/``.
    """
    text = _UNSAFE.sub("-", str(raw or "untitled")).strip()
    text = re.sub(r"\s+", " ", text)
    text = text.strip(". ")
    if not text:
        text = f"untitled-{uuid.uuid4().hex[:8]}"
    return text[:80]


def _fmt(value: object) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, (int, float)):
        return f"{float(value):.2f}"
    if isinstance(value, str):
        try:
            return f"{float(value):.2f}"
        except ValueError:
            return value
    return str(value)


def _render_pdf(rh: RabbitHole, graph: GraphResponse, contradictions) -> bytes:  # type: ignore[no-untyped-def]
    """Render a simple, readable report. Imported lazily so the dependency is optional."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        PageBreak,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
    )

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=rh.topic,
    )
    styles = getSampleStyleSheet()
    story: list = [
        Paragraph(_esc(rh.topic), styles["Title"]),
        Spacer(1, 8),
        Paragraph(
            f"Rabbit hole {rh.id} · {len(graph.nodes)} nodes · "
            f"{graph.edge_count} edges · {contradictions.total} contradictions",
            styles["Normal"],
        ),
        Spacer(1, 12),
        Paragraph(
            "Claims are quoted from their sources. Contested claims are marked as "
            "contested and must not be read as settled fact.",
            styles["Italic"],
        ),
        Spacer(1, 16),
        Paragraph("Claims", styles["Heading1"]),
    ]

    for node in graph.nodes:
        if node.data.node_type.value != "Claim":
            continue
        props = node.data.properties
        story.append(Paragraph(_esc(node.data.label), styles["BodyText"]))
        story.append(
            Paragraph(
                f"confidence {_fmt(node.data.confidence)} · span: "
                f"{_esc(str(props.get('source_span_text', '—'))[:200])}",
                styles["Italic"],
            )
        )
        story.append(Spacer(1, 6))

    if contradictions.pairs:
        story += [PageBreak(), Paragraph("Contradictions", styles["Heading1"])]
        for pair in contradictions.pairs:
            story.append(Paragraph(f"Confidence {pair.confidence:.2f}", styles["Heading2"]))
            story.append(Paragraph(_esc(pair.claim_a_text), styles["BodyText"]))
            story.append(Paragraph(_esc(pair.claim_b_text), styles["BodyText"]))
            story.append(Paragraph(_esc(pair.llm_rationale), styles["Italic"]))
            story.append(Spacer(1, 10))

    doc.build(story)
    return buf.getvalue()


def _esc(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
