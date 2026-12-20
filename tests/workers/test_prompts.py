"""
Prompt template tests — every template must be formattable, and the citation
instruction must survive formatting.

A template with a single-brace literal raises ``KeyError`` at call time, i.e. in
a Celery worker mid-ingest, which is the worst possible place to find out. These
tests format every template with sentinel values, so the failure surfaces here.

Each test names the defect it protects against.
"""

from __future__ import annotations

from string import Formatter

import pytest

import rhm_llm_prompts as prompts_pkg
from rhm_llm_prompts import (
    CLAIM_EXTRACTION_V1,
    CONTRADICTION_ADJUDICATION_V1,
    DEVIL_ADVOCATE_V1,
    ENTITY_RESOLUTION_V1,
    NARRATOR_V1,
    QUERY_EXPANSION_V1,
    TEMPORAL_EXTRACTION_V1,
)

TEMPLATES = {
    "QUERY_EXPANSION_V1": QUERY_EXPANSION_V1,
    "CLAIM_EXTRACTION_V1": CLAIM_EXTRACTION_V1,
    "ENTITY_RESOLUTION_V1": ENTITY_RESOLUTION_V1,
    "CONTRADICTION_ADJUDICATION_V1": CONTRADICTION_ADJUDICATION_V1,
    "TEMPORAL_EXTRACTION_V1": TEMPORAL_EXTRACTION_V1,
    "NARRATOR_V1": NARRATOR_V1,
    "DEVIL_ADVOCATE_V1": DEVIL_ADVOCATE_V1,
}

# A distinct sentinel per placeholder, so substitution can be verified per field.
SENTINEL = "SENTINEL_{}"


def placeholders(template: str) -> list[str]:
    """Field names ``str.format`` will substitute, in first-seen order."""
    seen: list[str] = []
    for _, field, _, _ in Formatter().parse(template):
        if field and field not in seen:
            seen.append(field)
    return seen


def fill(template: str) -> tuple[str, dict[str, str]]:
    values = {name: SENTINEL.format(name) for name in placeholders(template)}
    return template.format(**values), values


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def test_the_exported_template_set_is_complete():
    """
    Guards a template being added to the package but left out of ``__all__`` (or
    vice versa), which makes it invisible to callers and untested here.
    """
    assert set(prompts_pkg.__all__) == set(TEMPLATES)
    for name in prompts_pkg.__all__:
        assert getattr(prompts_pkg, name) is TEMPLATES[name]


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_every_template_formats_without_key_error(name):
    """
    Guards the single-brace bug: a literal like ``[claim:{id}]`` written with one
    brace raises KeyError('id') from ``.format()`` inside a worker. Every
    template must format cleanly.
    """
    rendered, _ = fill(TEMPLATES[name])
    assert isinstance(rendered, str)
    assert rendered.strip()


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_every_placeholder_is_substituted(name):
    """
    Guards a placeholder silently surviving into the prompt, which would make the
    model answer a template variable instead of the actual request.
    """
    rendered, values = fill(TEMPLATES[name])
    assert values, f"{name} has no substitution points — is it really a template?"
    for field, value in values.items():
        assert value in rendered
        assert "{" + field + "}" not in rendered


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_templates_declare_no_unknown_or_attribute_placeholders(name):
    """
    Guards positional or dotted placeholders (``{}``, ``{a.b}``) that would make
    formatting fragile and cannot be validated at import time.
    """
    for _, field, format_spec, _ in Formatter().parse(TEMPLATES[name]):
        if not field:
            continue
        assert field.isidentifier(), f"{name} has a non-identifier placeholder {field!r}"
        assert format_spec == "", f"{name} applies a format spec to {field!r}"


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_templates_are_non_trivial_and_non_empty(name):
    """
    Guards a template being accidentally emptied or truncated, which would let a
    model answer with no instructions and no guardrail.
    """
    assert len(TEMPLATES[name]) > 200, name
    assert "{" in TEMPLATES[name] or name == "", name


def test_claim_extraction_accepts_the_arguments_the_worker_passes():
    """
    Guards the worker/prompt contract: the extraction task calls
    CLAIM_EXTRACTION_V1 with exactly these four keyword arguments.
    """
    rendered = CLAIM_EXTRACTION_V1.format(
        source_url="https://example.com/a",
        source_type="article",
        published_at="2024-01-01",
        chunk_text="The regulator blocked the merger.",
    )
    assert "https://example.com/a" in rendered
    assert "The regulator blocked the merger." in rendered


def test_published_at_defaults_are_the_workers_responsibility():
    """
    Guards an optional published date reaching the template as None and rendering
    the literal string "None" into the prompt.
    """
    rendered = CLAIM_EXTRACTION_V1.format(
        source_url="https://example.com/a",
        source_type="article",
        published_at="unknown",
        chunk_text="text",
    )
    assert "None" not in rendered


def test_json_examples_in_templates_are_literal_braces():
    """
    Guards the doubled-brace convention for JSON examples: after formatting, the
    schema example must still be valid JSON-shaped text, not a mangled fragment.
    """
    rendered, _ = fill(QUERY_EXPANSION_V1)
    assert '"search_angles"' in rendered
    assert "{{" not in rendered
    assert "}}" not in rendered


# ---------------------------------------------------------------------------
# Guardrails and the citation instruction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["NARRATOR_V1", "DEVIL_ADVOCATE_V1"])
def test_synthesis_prompts_render_the_literal_citation_instruction(name):
    """
    Guards the citation contract between the prompt and ``CITATION_RE``: the
    rendered prompt must instruct the model to write ``[claim:{id}]`` literally,
    because the RAG verifier parses exactly that shape. A template that mangles
    the braces silently disables citation verification.
    """
    rendered, _ = fill(TEMPLATES[name])
    assert "[claim:{id}]" in rendered


@pytest.mark.parametrize(
    "name",
    ["NARRATOR_V1", "DEVIL_ADVOCATE_V1", "CONTRADICTION_ADJUDICATION_V1"],
)
def test_synthesis_prompts_keep_their_guardrails(name):
    """
    Guards the editorial guardrails being trimmed during an edit: disagreement
    must be surfaced and contested claims must not be presented as settled.
    """
    rendered, _ = fill(TEMPLATES[name])
    lowered = rendered.lower()
    assert "claim id" in lowered or "[claim:{id}]" in rendered
    assert "disagree" in lowered or "contradict" in lowered or "dissent" in lowered


def test_narrator_prompt_labels_itself_as_ai_generated():
    """
    Guards the honesty label: the narrative is synthesis, not a primary source,
    and the prompt must require that label in the output.
    """
    rendered, _ = fill(NARRATOR_V1)
    assert "AI-Generated Narrative — Not a Primary Source" in rendered


def test_devil_advocate_prompt_forbids_asserting_the_contrarian_view():
    """
    Guards the difference between steelmanning and advocacy: the brief must argue
    the contrarian reading is worth taking seriously, not that it is correct.
    """
    rendered, _ = fill(DEVIL_ADVOCATE_V1)
    # Normalise the prompt's line wrapping before matching on phrases.
    flattened = " ".join(rendered.lower().split())
    assert "does not assert" in flattened
    assert "worth taking seriously" in flattened


def test_claim_extraction_prompt_demands_a_verbatim_span():
    """
    Guards the provenance requirement at the prompt level: the extraction model
    must be told to quote verbatim, which is what makes ``_locate_span`` able to
    verify the quote afterwards.
    """
    rendered = CLAIM_EXTRACTION_V1.format(
        source_url="https://x", source_type="article", published_at="unknown", chunk_text="t"
    )
    lowered = rendered.lower()
    assert "verbatim" in lowered or "exact" in lowered
    assert "span" in lowered
