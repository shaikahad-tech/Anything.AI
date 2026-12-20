"""Shared fixtures. No external services are required to run this suite."""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

# Make the local packages importable without an editable install.
ROOT = Path(__file__).resolve().parent.parent
for rel in (
    "api",
    "workers",
    "packages/shared-types",
    "packages/llm-client",
    "packages/llm-prompts",
):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("DEBUG", "true")
# Deterministic embedding configuration for the whole suite.
os.environ.setdefault("EMBEDDING_PROVIDER", "openai")
os.environ.setdefault("EMBEDDING_MODEL", "text-embedding-3-small")
os.environ.setdefault("OPENAI_API_KEY", "test-key")

import pytest


@pytest.fixture
def rh_id() -> str:
    return str(uuid.uuid4())


@pytest.fixture
def source_id() -> str:
    return str(uuid.uuid4())
