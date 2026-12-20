"""
Initialise the Neo4j schema (constraints, indexes, full-text indexes).

Usage:
    python packages/graph-schema/init_schema.py

Safe to re-run: every statement is guarded with IF NOT EXISTS.

Fixed from the original: statements preceded by a comment line were being
silently skipped, because the parser split on ';' and then discarded any chunk
whose first line was a '//' comment. That meant most of the schema was never
applied on a fresh database, and the script still printed "complete".

Also added: ``validate_statements`` refuses to run a schema file that contains an
unguarded statement (a CREATE without IF NOT EXISTS would fail on the second
run) or a statement that is not a CREATE at all, so a bad edit is caught before
it half-applies. The tenant-scoped composite indexes on (rabbit_hole_id, id) that
the write path relies on live in constraints.cypher; see the GRAPH_ID_SCHEME note
in api/app/services/graph.py for the entity id format they serve.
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

    Comments are stripped *per line, before* the split on ';'. The original
    dropped whole chunks whose first line was a comment (so most of the schema
    never ran), and stripping after the split was still wrong: a semicolon
    inside a comment cut a chunk in half and left comment prose glued to the
    front of the next statement. No statement in this file contains "//" inside
    a string literal, so a plain trailing-comment strip is safe here.
    """
    uncommented: list[str] = []
    for line in cypher.splitlines():
        code = line.split("//", 1)[0]
        if code.strip():
            uncommented.append(code)

    statements: list[str] = []
    for chunk in "\n".join(uncommented).split(";"):
        statement = chunk.strip()
        if statement:
            statements.append(statement)
    return statements


#: Every statement in constraints.cypher must be an idempotent CREATE. Anything
#: else either fails on a re-run or is a mistake in the file.
_ALLOWED_PREFIXES = ("CREATE CONSTRAINT", "CREATE INDEX", "CREATE FULLTEXT INDEX")


def validate_statements(statements: list[str]) -> list[str]:
    """
    Return a list of problems with a parsed schema file (empty when it is sane).

    Guards two real failure modes: a statement that is not idempotent (so a
    re-run aborts half-way) and a chunk that is not a schema statement at all.
    """
    problems: list[str] = []
    for statement in statements:
        flat = " ".join(statement.split())
        if not flat.upper().startswith(_ALLOWED_PREFIXES):
            problems.append(f"not a CREATE statement: {flat[:70]}")
        elif "IF NOT EXISTS" not in flat.upper():
            problems.append(f"not idempotent (no IF NOT EXISTS): {flat[:70]}")
    return problems


def main() -> int:
    cypher_file = Path(__file__).parent / "constraints.cypher"
    if not cypher_file.exists():
        print(f"error: {cypher_file} not found", file=sys.stderr)
        return 1

    statements = parse_statements(cypher_file.read_text())
    if not statements:
        print("error: no statements parsed from constraints.cypher", file=sys.stderr)
        return 1

    problems = validate_statements(statements)
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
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
                except Exception as exc:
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
