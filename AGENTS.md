# AGENTS.md — Open Brain — Personal Semantic Memory MCP Server

Read this file first before modifying `open-brain-public`.

## Purpose

Open Brain is a self-hosted Model Context Protocol (MCP) server backed by PostgreSQL 16 and pgvector that gives Claude Code, Cursor, Codex, and desktop AI clients shared hybrid semantic-and-keyword memory over your Obsidian Markdown vaults.

## Commands

```bash
python3 bin/ob-demo.py ./sample-vault "hybrid search" --mode rrf   # instant zero-DB local demo
cp compose/.env.example compose/.env && docker compose -f compose/docker-compose.yml up -d
ollama pull bge-m3 && python3 vendor/obsidian-vault-import/import-obsidian.py --vault main --vault-path ./sample-vault
```

## Module Map

  - `bin/ob-demo.py`: Zero-database local demo CLI indexing `./sample-vault` and running Weighted/RRF cited queries
  - `sync/hybrid_ranker.py`: Reference Weighted-Hybrid and Reciprocal Rank Fusion (`k=60`) ranker + `[chunk:ID]` formatter
  - `compose/docker-compose.yml`: PostgreSQL 16 (`pgvector/pgvector:pg16`) + Deno MCP server container stack
  - `compose/init.sql`: Schema definition: `thoughts` table, `vector(1024)` index, generated `content_tsv` GIN index, fingerprint unique index, and `query_log`
  - `vendor/k8s-deployment/index.ts`: Deno HTTP MCP server implementing the 7 retrieval, capture, marking, and gap-detection tools
  - `vendor/obsidian-vault-import/import-obsidian.py`: Markdown chunker, secret scrubber, fingerprint pre-checker, revision superseder, and `--stale-orphaned` sweeper
  - `sync/capture_closure.py`: Deterministic operator workflow to promote a reviewed fleeting capture into a target vault page with receipt verification
  - `mcp/vault_save_mcp.py`: Lightweight Python stdio MCP tool (`save_to_vault`) for Claude Desktop / CLI note creation
  - `tests/`: 104-test suite covering search contracts, secret redaction, revision supersession, orphan circuit breakers, RRF ranking, and capture closure

## Invariants

1. Keep all organization names, credentials, domains, and thresholds in `.env` or external config files. Never hardcode company names, host IPs, or secrets in source files.
2. Deterministic business logic belongs in code and lookup tables, not inside LLM prompts.
3. Update `docs/HLD.md`, `docs/LLD.md`, and `.env.example` in the same commit whenever an interface or environment variable changes.
4. Run the repository smoke check and secret scan before opening a pull request.
