// Neo4j constraints and indexes for Rabbit Hole Mapper.
// Run once on a fresh database:  python packages/graph-schema/init_schema.py
//
// Every statement here is idempotent (IF NOT EXISTS), so the script is safe to
// re-run after an upgrade.
//
// ─── Tenant scoping (audit C1) ────────────────────────────────────────────────
// Every node belongs to exactly one rabbit hole and carries `rabbit_hole_id`.
// Uniqueness stays on `id` alone — but that is only safe because entity ids are
// themselves tenant-scoped by the producer:
//
//     uuid5(NAMESPACE_URL, f"rhm:{rabbit_hole_id}:{label}:{name.lower()}")
//
// The write path (api/app/services/graph.py) merges on `(id, rabbit_hole_id)` and
// rejects an entity write whose id does not match that format, so a producer
// still minting the old global `uuid5(rhm:{label}:{name})` fails loudly instead
// of sharing one node between tenants. The composite indexes below are what let
// Neo4j serve that tenant-scoped MERGE from an index rather than a scan.

// ─── Uniqueness constraints ───────────────────────────────────────────────────
// These are what make MERGE-by-id safe and let the extraction task be retried
// without creating duplicate nodes.

CREATE CONSTRAINT topic_id_unique IF NOT EXISTS
FOR (n:Topic) REQUIRE n.id IS UNIQUE;

CREATE CONSTRAINT source_id_unique IF NOT EXISTS
FOR (n:Source) REQUIRE n.id IS UNIQUE;

CREATE CONSTRAINT claim_id_unique IF NOT EXISTS
FOR (n:Claim) REQUIRE n.id IS UNIQUE;

CREATE CONSTRAINT person_id_unique IF NOT EXISTS
FOR (n:Person) REQUIRE n.id IS UNIQUE;

CREATE CONSTRAINT org_id_unique IF NOT EXISTS
FOR (n:Organization) REQUIRE n.id IS UNIQUE;

CREATE CONSTRAINT event_id_unique IF NOT EXISTS
FOR (n:Event) REQUIRE n.id IS UNIQUE;

// ─── Tenant-scoping indexes ──────────────────────────────────────────────────
// The graph read path is label-anchored precisely so these indexes can be used.
// A query like `MATCH (n) WHERE n.rabbit_hole_id = $id` cannot use any index —
// Neo4j needs a label to choose one — and degrades to a full scan of the store.
// Every label therefore carries its own rabbit_hole_id index.

CREATE INDEX claim_rabbit_hole IF NOT EXISTS
FOR (n:Claim) ON (n.rabbit_hole_id);

CREATE INDEX source_rabbit_hole IF NOT EXISTS
FOR (n:Source) ON (n.rabbit_hole_id);

CREATE INDEX topic_rabbit_hole IF NOT EXISTS
FOR (n:Topic) ON (n.rabbit_hole_id);

CREATE INDEX person_rabbit_hole IF NOT EXISTS
FOR (n:Person) ON (n.rabbit_hole_id);

CREATE INDEX org_rabbit_hole IF NOT EXISTS
FOR (n:Organization) ON (n.rabbit_hole_id);

CREATE INDEX event_rabbit_hole IF NOT EXISTS
FOR (n:Event) ON (n.rabbit_hole_id);

// ─── Tenant-scoped lookup indexes (composite) ────────────────────────────────
// These support `MERGE (n:Label {id: $id, rabbit_hole_id: $rh})` — the tenant-
// scoped write path — and any read that resolves a node by id within one hole.
// Uniqueness is still enforced on `id` by the constraints above; these are
// lookup indexes only, so a colliding id from another tenant is a loud
// constraint violation rather than a silent cross-tenant merge.

CREATE INDEX claim_rabbit_hole_id IF NOT EXISTS
FOR (n:Claim) ON (n.rabbit_hole_id, n.id);

CREATE INDEX source_rabbit_hole_id IF NOT EXISTS
FOR (n:Source) ON (n.rabbit_hole_id, n.id);

CREATE INDEX topic_rabbit_hole_id IF NOT EXISTS
FOR (n:Topic) ON (n.rabbit_hole_id, n.id);

CREATE INDEX person_rabbit_hole_id IF NOT EXISTS
FOR (n:Person) ON (n.rabbit_hole_id, n.id);

CREATE INDEX org_rabbit_hole_id IF NOT EXISTS
FOR (n:Organization) ON (n.rabbit_hole_id, n.id);

CREATE INDEX event_rabbit_hole_id IF NOT EXISTS
FOR (n:Event) ON (n.rabbit_hole_id, n.id);

// ─── Lookup indexes ──────────────────────────────────────────────────────────

CREATE INDEX event_date IF NOT EXISTS
FOR (n:Event) ON (n.date_start);

CREATE INDEX source_url IF NOT EXISTS
FOR (n:Source) ON (n.url);

CREATE INDEX person_name IF NOT EXISTS
FOR (n:Person) ON (n.name);

CREATE INDEX org_name IF NOT EXISTS
FOR (n:Organization) ON (n.name);

// ─── Full-text indexes ───────────────────────────────────────────────────────
// claim_text_search is the lexical arm of hybrid retrieval. It existed before
// but nothing in Python ever referenced it, so retrieval was dense-only.

CREATE FULLTEXT INDEX claim_text_search IF NOT EXISTS
FOR (n:Claim) ON EACH [n.text, n.source_span_text];

CREATE FULLTEXT INDEX source_title_search IF NOT EXISTS
FOR (n:Source) ON EACH [n.title, n.url];

CREATE FULLTEXT INDEX entity_name_search IF NOT EXISTS
FOR (n:Person|Organization|Event) ON EACH [n.name];
