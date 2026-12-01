# Low-Level Design (LLD) & Operations Runbook — Open Brain — Personal Semantic Memory MCP Server

This document defines the module responsibilities, environment contract, and operational procedures for `open-brain-public`.

## 1. Module and File Inventory

| Path | Responsibility |
|---|---|
| `bin/ob-demo.py` | Zero-database local demo CLI indexing `./sample-vault` and running Weighted/RRF cited queries |
| `sync/hybrid_ranker.py` | Reference Weighted-Hybrid and Reciprocal Rank Fusion (`k=60`) ranker + `[chunk:ID]` formatter |
| `compose/docker-compose.yml` | PostgreSQL 16 (`pgvector/pgvector:pg16`) + Deno MCP server container stack |
| `compose/init.sql` | Schema definition: `thoughts` table, `vector(1024)` index, generated `content_tsv` GIN index, fingerprint unique index, and `query_log` |
| `vendor/k8s-deployment/index.ts` | Deno HTTP MCP server implementing the 7 retrieval, capture, marking, and gap-detection tools |
| `vendor/obsidian-vault-import/import-obsidian.py` | Markdown chunker, secret scrubber, fingerprint pre-checker, revision superseder, and `--stale-orphaned` sweeper |
| `sync/capture_closure.py` | Deterministic operator workflow to promote a reviewed fleeting capture into a target vault page with receipt verification |
| `mcp/vault_save_mcp.py` | Lightweight Python stdio MCP tool (`save_to_vault`) for Claude Desktop / CLI note creation |
| `tests/` | 104-test suite covering search contracts, secret redaction, revision supersession, orphan circuit breakers, RRF ranking, and capture closure |

## 2. Environment Variable Contract

| Variable | Default / Example | Required | Description |
|---|---|---|---|
| `DB_HOST` | `127.0.0.1` | Yes | PostgreSQL 16 + pgvector host address |
| `DB_PORT` | `5432` | Yes | PostgreSQL port |
| `DB_NAME` | `openbrain` | Yes | Database name initialized by compose/init.sql |
| `DB_USER` | `openbrain` | Yes | Database user |
| `DB_PASSWORD` | `change-me-local-dev-password` | Yes | Database password |
| `OPENBRAIN_API_KEY` | `generate-a-32-byte-random-hex-token` | Yes | Shared secret verified via x-brain-key HTTP header |
| `OPENBRAIN_FUSION_MODE` | `weighted` | Yes | Ranking fusion strategy: weighted or rrf |
| `EMBEDDING_API_BASE` | `http://127.0.0.1:11434/v1` | Yes | Ollama or OpenAI-compatible /v1 embeddings base URL |
| `EMBEDDING_MODEL` | `bge-m3` | Yes | Embedding model name (1024-dim default matches compose/init.sql) |
| `VAULT_PATH` | `./sample-vault` | Yes | Path to your local Markdown/Obsidian vault |

## 3. Extension Recipe

1. Run `python3 bin/ob-demo.py ./sample-vault` right after cloning to verify chunking, secret scrubbing, and cited retrieval locally.
2. Copy `.env.example` to `.env` and `compose/.env.example` to `compose/.env`, setting a strong `DB_PASSWORD` and `OPENBRAIN_API_KEY`.
3. If using a 1536-dim cloud embedding model instead of local 1024-dim `bge-m3`, update `EMBEDDING_DIMS` in `.env` and `vector(1024)` in `compose/init.sql` before first boot.
4. Point `VAULT_PATH` at your Obsidian vault directory and schedule `import-obsidian.py` every 15-30 minutes via cron, systemd timer, or launchd.
5. Register `http://127.0.0.1:8080/mcp` with header `x-brain-key: <OPENBRAIN_API_KEY>` in Claude Code (`~/.claude.json`), Cursor, or Codex.

## 4. Operations Runbook

### 1. Run zero-DB local verification demo

```bash
python3 bin/ob-demo.py ./sample-vault "hybrid search" --mode rrf
```

### 2. Start or restart the database and MCP stack

```bash
docker compose -f compose/docker-compose.yml up -d --build
docker compose -f compose/docker-compose.yml ps
```

### 3. Run incremental vault import and safe orphan dry-run

```bash
python3 vendor/obsidian-vault-import/import-obsidian.py --vault primary --vault-path "$VAULT_PATH"
python3 vendor/obsidian-vault-import/import-obsidian.py --vault primary --vault-path "$VAULT_PATH" --stale-orphaned
```

### 4. Repair any rows missing embeddings after an interrupted run

```bash
python3 vendor/obsidian-vault-import/import-obsidian.py --repair-missing-embeddings
```

### 5. Backup PostgreSQL database & rotate API key

```bash
bash sync/backup-pg.sh
openssl rand -hex 32  # update OPENBRAIN_API_KEY in compose/.env and restart openbrain-mcp
```
