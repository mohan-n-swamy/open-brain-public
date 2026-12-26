# Open Brain — Personal Semantic Memory MCP Server

[![Start](https://github.com/mohan-n-swamy/open-brain-public/actions/workflows/start.yml/badge.svg)](https://github.com/mohan-n-swamy/open-brain-public/actions/workflows/start.yml)

Open Brain is a self-hosted Model Context Protocol (MCP) server backed by PostgreSQL 16 and pgvector that gives Claude Code, Cursor, Codex, and desktop AI clients shared hybrid semantic-and-keyword memory over your Obsidian Markdown vaults.

![Open Brain — Personal Semantic Memory MCP Server Overview](docs/screens/overview.png)

![Workflow & Execution Surface](docs/screens/workflow.png)

## Why This Exists

Standard RAG setups over personal notes fail in three predictable ways: pure vector similarity misses exact identifiers and error codes, edited or moved notes leave duplicate zombie chunks in the index, and LLMs invent dates or owners when retrieved snippets lack stable chunk IDs. Open Brain solves all three with hybrid BM25 + pgvector + recency/RRF ranking, hash-based revision supersession, and mandatory `[chunk:ID]` citation headers.

## Key Capabilities

- Hybrid retrieval (`search_chunks`, `search_summaries`) supporting both calibrated weighted scoring (0.55 cosine + 0.20 BM25 + 0.15 recency + 0.20 canonical) and Reciprocal Rank Fusion (`RRF k=60`).
- Instant zero-database CLI demo (`python3 bin/ob-demo.py ./sample-vault`) to test chunking, secret scrubbing, and cited retrieval in under one second.
- Citation-enforced payloads: every result header carries `[chunk:<id>]` plus similarity, keyword score, and age metadata.
- One-way Obsidian importer (`import-obsidian.py`) with pre-embedding secret redaction, SHA-256 fingerprint short-circuiting, revision supersession, and 50% mount-guard orphan circuit breakers.
- Zero-egress local embeddings by default via Ollama `bge-m3` (1024 dimensions), with `.env` overrides for any OpenAI-compatible embedding API.
- Constant-time SHA-256 `x-brain-key` header authentication, `failed_queries` knowledge-gap telemetry, and `mcp/vault_save_mcp.py` stdio push tool.

## Quickstart

```bash
git clone https://github.com/mohan-n-swamy/open-brain-public.git && cd open-brain-public && make start
```

When it works, you see ranked `[chunk:...]` search output from `bin/ob-demo.py`, `OK` from the `unittest` suite, and `5 passed` from `pytest`.

Prerequisites: Python 3.10+ (with `venv` and `pip`), `make`.

Next: copy `compose/.env.example` to `compose/.env`, start PostgreSQL and pgvector with `docker compose -f compose/docker-compose.yml up -d`, pull the embedding model with `ollama pull bge-m3`, and index the sample vault with `.venv-dev/bin/python vendor/obsidian-vault-import/import-obsidian.py --vault main --vault-path ./sample-vault`.

## Configure for Your Organization

Set your inputs in `.env` (see `.env.example` for every option):

| Variable | Example | Purpose |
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

## Adaptation Steps

1. Run `python3 bin/ob-demo.py ./sample-vault` right after cloning to verify chunking, secret scrubbing, and cited retrieval locally.
2. Copy `.env.example` to `.env` and `compose/.env.example` to `compose/.env`, setting a strong `DB_PASSWORD` and `OPENBRAIN_API_KEY`.
3. If using a 1536-dim cloud embedding model instead of local 1024-dim `bge-m3`, update `EMBEDDING_DIMS` in `.env` and `vector(1024)` in `compose/init.sql` before first boot.
4. Point `VAULT_PATH` at your Obsidian vault directory and schedule `import-obsidian.py` every 15-30 minutes via cron, systemd timer, or launchd.
5. Register `http://127.0.0.1:8080/mcp` with header `x-brain-key: <OPENBRAIN_API_KEY>` in Claude Code (`~/.claude.json`), Cursor, or Codex.

## Documentation & AI Agent Discovery

- **[AI-README.md](AI-README.md)** — Machine-readable capabilities, required inputs, and adaptation playbook for Claude Code, Codex, Cursor, and AI agents.
- **Live Web & AI Index Page:** `https://mohan-n-swamy.github.io/repos/open-brain-public/`
- **[llms.txt](llms.txt)** & **[llms-full.txt](llms-full.txt)** — Structured `llmstxt.org` index and single-file complete specification corpus.
- **[ai-manifest.json](ai-manifest.json)** & **[.well-known/agent.json](.well-known/agent.json)** — Schema.org `SoftwareSourceCode` & Agent Card JSON metadata.
- **[AGENTS.md](AGENTS.md)** — Repository commands and invariants for coding agents.
- **[Product Requirements (PRD)](docs/PRD.md)** — Personas, jobs-to-be-done, inputs, and phasing.
- **[Working-Backwards PR-FAQ](docs/PR-FAQ.md)** — Press release, adopter FAQ, and engineering FAQ.
- **[High-Level Design (HLD)](docs/HLD.md)** — Mermaid architecture diagram, decisions, and scaling boundaries.
- **[Low-Level Design & Runbook (LLD)](docs/LLD.md)** — Module map, `.env` contract, and operational runbook.
- **[2026 Research & Landscape Notes](docs/RESEARCH-2026.md)** — Ecosystem comparison, standards alignment, and modernization decisions.

## Search Keywords

`mcp-server`, `model-context-protocol`, `pgvector`, `semantic-search`, `hybrid-search`, `second-brain`, `obsidian`, `long-term-memory`, `rag`, `personal-ai`, `postgresql`, `python`

## License

MIT — see [LICENSE](LICENSE).
