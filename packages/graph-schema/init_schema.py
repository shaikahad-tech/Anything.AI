"""
Initialise the Neo4j schema (constraints, indexes, full-text indexes).

Usage:
    python packages/graph-schema/init_schema.py

Safe to re-run: every statement is guarded with IF NOT EXISTS.

Fixed from the original: statements preceded by a comment line were being
silently skipped, because the parser split on ';' and then discarded any chunk
whose first line was a '//' comment. That meant most of the schema was never
applied on a fresh database, and the script still printed "complete".
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from neo4j import GraphDatabase

NEO4J_URI = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD", "rabbitholepass")


def parse_statements(cypher: str) -> list[str]:
    """
    Split a .cypher file into executable statements.

    Comment lines are stripped per chunk rather than dropping the whole chunk,
    so a statement that follows a comment still runs.
    """
    statements: list[str] = []
    for chunk in cypher.split(";"):
        lines = [
            line
            for line in chunk.splitlines()
            if line.strip() and not line.strip().startswith("//")
        ]
        statement = "\n".join(lines).strip()
        if statement:
            statements.append(statement)
    return statements


def main() -> int:
    cypher_file = Path(__file__).parent / "constraints.cypher"
    if not cypher_file.exists():
        print(f"error: {cypher_file} not found", file=sys.stderr)
        return 1

    statements = parse_statements(cypher_file.read_text())
    if not statements:
        print("error: no statements parsed from constraints.cypher", file=sys.stderr)
        return 1

    print(f"Applying {len(statements)} statements to {NEO4J_URI} ...")
    failures = 0
    driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
    try:
        with driver.session() as session:
            for statement in statements:
                summary = " ".join(statement.split())[:70]
                try:
                    # Consume the result so the statement actually executes
                    # before we move on and report success.
                    session.run(statement).consume()
                    print(f"  ok    {summary}")
                except Exception as exc:  # noqa: BLE001 — report and continue
                    failures += 1
                    print(f"  FAIL  {summary}\n        {exc}")
    finally:
        driver.close()

    if failures:
        print(f"\n{failures} statement(s) failed.", file=sys.stderr)
        return 1

    print("\nSchema initialisation complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
