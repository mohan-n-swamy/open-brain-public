# 2026 MCP Memory Ecosystem Research & Architecture Notes — Open Brain

Open Brain gives AI coding agents and desktop assistants persistent, cited recall over local Markdown vaults using PostgreSQL 16, `pgvector`, and native full-text search.

## 1. 2026 MCP Memory Landscape Comparison

Four architectures dominate open-source MCP memory servers in 2026:

| System | Storage Substrate | Retrieval Strategy | Temporal Fact Evolution | Tradeoff vs. Open Brain |
|---|---|---|---|---|
| **Open Brain (This Repo)** | Local Obsidian Markdown (authoritative) + PostgreSQL 16 (`pgvector` + `tsvector`) | Weighted Hybrid (`0.55 sem + 0.20 BM25 + 0.15 recency + 0.20 canonical`) and Reciprocal Rank Fusion (`RRF k=60`) | Automatic `note_hash` revision staling (`stale=true`), `mark_chunk` tool, and 50% orphan circuit breaker | Requires one Postgres container for full multi-host HTTP MCP; includes `bin/ob-demo.py` for zero-DB local runs. |
| **Basic Memory** | Local Markdown files via `stdio` | Wikilink traversal + local text search | Manual edits and git history | Zero DB setup, but AGPL-3.0 licensed and lacks hybrid vector+BM25 ranking or cross-host HTTP MCP. |
| **Mem0** | Qdrant / Chroma / Managed Cloud | LLM fact distillation + hybrid search | Appends/updates extracted facts | Strong conversational fact extraction, but detached from human-edited Obsidian vaults. |
| **Graphiti (Zep)** | Neo4j / FalkorDB temporal graph | Bi-temporal graph edge traversal | Explicit edge validity windows | Strongest entity-relationship timeline modeling, at the cost of operating a graph database. |

## 2. Upgrades Applied from 2026 Research

1. **Dual Fusion Modes (`Weighted` + `RRF`):** Added `sync/hybrid_ranker.py` supporting both calibrated linear combination and parameter-free Reciprocal Rank Fusion (`k=60`) when combining dense cosine rankings with sparse BM25 rankings.
2. **Zero-Database Instant Evaluation (`bin/ob-demo.py`):** New adopters can run `python3 bin/ob-demo.py ./sample-vault "hybrid search"` immediately after cloning — exercising secret redaction, SHA-256 chunk fingerprinting, stale/index exclusion, and `[chunk:ID]` citation formatting before spinning up Docker.
3. **Citation-First Anti-Hallucination Framing:** Retrieval payloads expose `chunk_id`, similarity score, keyword score, and age in every header while naming items `chunks` rather than `thoughts` so consuming models treat results as grounded evidence rather than unverified opinion.
