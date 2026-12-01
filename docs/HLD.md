# High-Level Design (HLD) — Open Brain — Personal Semantic Memory MCP Server

Open Brain is a self-hosted Model Context Protocol (MCP) server backed by PostgreSQL 16 and pgvector that gives Claude Code, Cursor, Codex, and desktop AI clients shared hybrid semantic-and-keyword memory over your Obsidian Markdown vaults.

## 1. System Topology

```mermaid
flowchart LR
    Vault["Obsidian Vault (.md)"] -->|"one-way sync + secret scrub"| Importer["import-obsidian.py"]
    Importer -->|"embed via bge-m3"| Ollama["Ollama / OpenAI-Compatible API"]
    Importer -->|"upsert + supersede stale"| PG[("PostgreSQL 16 + pgvector + GIN tsvector")]
    Capture["Mobile / CLI capture_thought"] --> MCP["Deno MCP Server (x-brain-key)"]
    MCP <-->|"Weighted Hybrid / RRF + query_log"| PG
    Agents["Claude Code · Cursor · Codex"] <-->|"HTTPS / HTTP MCP"| MCP
    Agents -->|"stdio push"| SaveMCP["mcp/vault_save_mcp.py"]
    SaveMCP -->|"append inbox .md"| Vault
```

## 2. Architectural Decisions and Rejected Alternatives

| Decision | Why It Holds | Rejected Alternative |
|---|---|---|
| Obsidian -> Postgres is strictly one-way | Prevents split-brain edits between vector rows and Markdown files; Postgres index is always rebuildable from disk. | Two-way sync mutating Markdown from DB triggers |
| Hybrid SQL + RRF fusion in Postgres | Catches exact acronyms, ticket IDs, and recent notes that pure cosine similarity ranks poorly, with zero external reranker service. | Separate Pinecone + Elasticsearch dual stack |
| Stale flag (`metadata.stale='true'`) instead of hard DELETE on edit/move | Preserves historical provenance for `include_stale=true` queries and prevents accidental mass deletion if a vault is unmounted (50% orphan circuit breaker). | Immediate row deletion on missing file |
| Header-only `x-brain-key` with SHA-256 constant-time compare | Eliminates reverse-proxy access-log token leaks from `?key=` URL params and prevents timing side channels. | Query-string API token check |

## 3. Data Flow and Failure Boundaries

1. **Configuration Boundary:** Startup validates `.env` variables and declarative config schemas before accepting traffic or running scheduled jobs.
2. **Adapter Boundary:** External services (databases, chat channels, HRMS, warehouses, or LLM providers) sit behind explicit adapter modules so failures stay isolated and testable with local mocks.
3. **Observability and Audit:** State transitions and job executions emit structured logs and deterministic status records rather than mutating state silently.

## 4. Scaling Notes

- **1x to 10x load:** Single-node Docker Compose or process supervisor handles standard team workloads with indexed database queries and bounded worker concurrency.
- **First bottleneck at 10x+:** High-frequency webhook or batch ingestion queues; mitigate by separating the stateless HTTP receiver from background worker processes sharing Redis or PostgreSQL locks.
