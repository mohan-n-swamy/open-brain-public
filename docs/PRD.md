# Product Requirements Document — Open Brain — Personal Semantic Memory MCP Server

Open Brain is a self-hosted Model Context Protocol (MCP) server backed by PostgreSQL 16 and pgvector that gives Claude Code, Cursor, Codex, and desktop AI clients shared hybrid semantic-and-keyword memory over your Obsidian Markdown vaults.

## 1. Problem

Standard RAG setups over personal notes fail in three predictable ways: pure vector similarity misses exact identifiers and error codes, edited or moved notes leave duplicate zombie chunks in the index, and LLMs invent dates or owners when retrieved snippets lack stable chunk IDs. Open Brain solves all three with hybrid BM25 + pgvector + recency/RRF ranking, hash-based revision supersession, and mandatory `[chunk:ID]` citation headers.

## 2. Users and Jobs-to-be-Done

| Persona | Job-to-be-Done |
|---|---|
| AI-Native Operator / Engineer | Give every CLI and desktop AI session instant, cited recall across thousands of Markdown notes without sending private vaults to third-party SaaS indexes. |
| PKM / Obsidian Maintainer | Keep Markdown files as the single editable source of truth while automatically staling moved or rewritten note chunks. |
| Autonomous Agent / Bot | Query scoped project memory (`vault`, `folder`, `after`) and log zero-hit searches via `failed_queries` without write access to authored notes. |

## 3. Core Capabilities

- Hybrid retrieval (`search_chunks`, `search_summaries`) supporting both calibrated weighted scoring (0.55 cosine + 0.20 BM25 + 0.15 recency + 0.20 canonical) and Reciprocal Rank Fusion (`RRF k=60`).
- Instant zero-database CLI demo (`python3 bin/ob-demo.py ./sample-vault`) to test chunking, secret scrubbing, and cited retrieval in under one second.
- Citation-enforced payloads: every result header carries `[chunk:<id>]` plus similarity, keyword score, and age metadata.
- One-way Obsidian importer (`import-obsidian.py`) with pre-embedding secret redaction, SHA-256 fingerprint short-circuiting, revision supersession, and 50% mount-guard orphan circuit breakers.
- Zero-egress local embeddings by default via Ollama `bge-m3` (1024 dimensions), with `.env` overrides for any OpenAI-compatible embedding API.
- Constant-time SHA-256 `x-brain-key` header authentication, `failed_queries` knowledge-gap telemetry, and `mcp/vault_save_mcp.py` stdio push tool.

## 4. Configurable Inputs

Adopters configure the system for their own organization without editing core application logic:

| Variable | Default / Example | Purpose |
|---|---|---|
| `DB_HOST` | `127.0.0.1` | PostgreSQL 16 + pgvector host address |
| `DB_PORT` | `5432` | PostgreSQL port |
| `DB_NAME` | `openbrain` | Database name initialized by compose/init.sql |
| `DB_USER` | `openbrain` | Database user |
| `DB_PASSWORD` | `change-me-local-dev-password` | Database password |
| `OPENBRAIN_API_KEY` | `generate-a-32-byte-random-hex-token` | Shared secret verified via x-brain-key HTTP header |
| `OPENBRAIN_FUSION_MODE` | `weighted` | Ranking fusion strategy: weighted or rrf |
| `EMBEDDING_API_BASE` | `http://127.0.0.1:11434/v1` | Ollama or OpenAI-compatible /v1 embeddings base URL |
| `EMBEDDING_MODEL` | `bge-m3` | Embedding model name (1024-dim default matches compose/init.sql) |
| `VAULT_PATH` | `./sample-vault` | Path to your local Markdown/Obsidian vault |

## 5. Phasing and Stability Exit Criteria

1. **Phase 1 (Local Synthetic Run):** Clone the repository, copy `.env.example` to `.env`, and run the quickstart commands against synthetic seed data. Exit criterion: smoke checks pass with zero external credentials.
2. **Phase 2 (Read-Only Shadow Wiring):** Connect read-only credentials or webhook listeners in shadow/dry-run mode. Exit criterion: 100 consecutive events or queries reconcile cleanly against source records.
3. **Phase 3 (Production Cutover):** Enable live writes, alerts, or routing behind bounded retry and idempotency guards.

## 6. Non-Goals

- Shipping organization-specific business rules hardcoded in application source.
- Storing credentials, personal customer records, or tenant URLs inside version control.
- Replacing deterministic validation or arithmetic with unconstrained model prompts.
