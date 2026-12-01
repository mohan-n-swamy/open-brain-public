> **Snapshot:** local `c6eacc2` · vps `19b1b24` · tests 94 OK · 8 MCP tools · generated 2026-07-30T04:45:58Z · first-hand verified this run · safety tag `rebase-pre-20260730-1015`.

# HANDOVER — recreate open-brain from scratch

## BLUF

Three-container Docker Compose stack on knowledge_garden VPS: Postgres+pgvector, Deno MCP, Ollama embeds. Public MCP at `https://brain.knowledge_garden.dev` with header auth. Obsidian → import scripts → DB. Clients never need the vault; vault never needs the DB.

**Local HEAD ≠ served HEAD.** Laptop: `c6eacc2` on `codex/capture-closure-loop`. VPS/served: `19b1b24` on `main`.

---

## The 9 recreate questions

### 1. Runtime + versions
| Piece | Evidence |
|---|---|
| Local git | `c6eacc2` · `codex/capture-closure-loop` · clean · tag `rebase-pre-20260730-1015` |
| VPS git | `/opt/open-brain` · `19b1b24` · `main` · dirty `compose/docker-compose.yml` (+ bak files) |
| Served MCP | `/healthz` build `19b1b24a8a0ec416ecf3eba98bd852b2311027f4` HTTP 200 |
| DB | container `openbrain-db` · image `pgvector/pgvector:pg16` · healthy |
| MCP | container `openbrain-mcp` · image `openbrain-openbrain-mcp` · Deno `vendor/k8s-deployment` |
| Embed | container `openbrain-embed` · **running image `ollama/ollama:latest`** (local compose pins `0.30.6` — drift) |
| Tests | `make test` → **94 OK** this run |

### 2. Env var NAMES (never values)
| Name | Where |
|---|---|
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | `compose/.env` (VPS `/opt/open-brain/compose/.env`) |
| `MCP_ACCESS_KEY` | same `.env` → header `x-brain-key` |
| `EMBEDDING_API_BASE`, `EMBEDDING_API_KEY`, `EMBEDDING_MODEL` | mcp container env from compose |
| `CHAT_PRIMARY_*` / `CHAT_FALLBACK1_*` / `CHAT_FALLBACK2_*` or legacy `CHAT_API_*` | mcp metadata cascade |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | MCP + Python importers (host default port **5433** for tunnel) |
| `PORT` | MCP listen (default 8000) |
| `GIT_SHA` / `BUILD_SHA` | image build identity |
| `RECENCY_HALF_LIFE_DAYS` | optional MCP ranking |
| `OPENROUTER_API_KEY` | **code fallback name only** — must not be live embed path |

Template: `compose/.env.example`.

### 3. External services + auth
| Service | Auth | Notes |
|---|---|---|
| Public MCP `https://brain.knowledge_garden.dev` | `x-brain-key` = `MCP_ACCESS_KEY` | nginx-proxy + Let's Encrypt |
| Internal Ollama | none (compose network) | `http://openbrain-embed:11434/v1` typical |
| Postgres | password | host publish `127.0.0.1:5433` only |
| Google (importers) | `gws` CLI dual HOME `~/.gws/{work,personal}` | gmail/calendar/gdrive scripts |
| SSH deploy | `ssh knowledge_garden` | `ops/ship-mcp.sh` |

### 4. Data stores + schema
| Store | Location |
|---|---|
| Schema bootstrap | `compose/init.sql` — `thoughts` (`vector(1024)`), fingerprint unique, `query_log`, `match_thoughts()` |
| Runtime inserts | `vendor/k8s-deployment/index.ts` (query_log column set may have been live-migrated beyond cold init — verify before cold rebuild) |
| Volumes | compose `./db-data`, named volume for Ollama models |
| Receipts (capture-closure, local branch) | `~/.local/state/open-brain/` |
| Sync logs | importer dirs (`obsidian-sync-log.json`, etc.) |
| Backups | VPS `~/.knowledge_garden-backup/openbrain/` via `sync/backup-pg.sh` |

### 5. Deploy target + exact command
```bash
# ONLY from clean main (script enforces):
./ops/ship-mcp.sh
# SUCCESS · mcp=<sha>
```
VPS path: `/opt/open-brain/compose`. Always `docker restart nginx-proxy` after recreate (script does this).

**Cannot ship from current branch** `codex/capture-closure-loop` without merge to main first.

### 6. Cron / scheduled jobs
| Job | Proven this run? |
|---|---|
| `5 2 * * * /opt/open-brain/sync/backup-pg.sh` | **Yes** — root crontab (duplicate line) |
| `reclassify-untyped-cron.sh` | Script exists; **install not proven** |
| Mac `obsidian-to-openbrain.plist` / `sync/run.sh` | **Not in repo** — [GAP] schedule path |
| In-process query_log 30d purge | Code hourly interval in `index.ts` |
| Capture-closure | Operator CLI / nightly wiring docs on branch — **not on VPS HEAD** |

### 7. Secrets location
| Secret | Location |
|---|---|
| `MCP_ACCESS_KEY`, DB password, embed/chat keys | VPS `/opt/open-brain/compose/.env` (chmod 600 expected) |
| Client copies of MCP key | Claude Desktop config, Claude Code MCP config, iOS Shortcut |
| Google importer auth | `~/.gws/work` + `~/.gws/personal` keyrings |

Never commit `.env`. Docs historically say `BRAIN_ACCESS_KEY` — **wrong name for env**.

### 8. Domains / DNS / ports
| Surface | Binding |
|---|---|
| `brain.knowledge_garden.dev` | public HTTPS → nginx-proxy → `openbrain-mcp:8000` |
| Postgres | `127.0.0.1:5433` → 5432 |
| Ollama | internal 11434 (no host publish in local compose; tunnel docs mention 11435) |
| Networks | `openbrain` bridge, external `proxy-net`, external `voc-ct_voc-ct-net` |

### 9. How to verify it works
```bash
make test
ssh knowledge_garden 'docker ps --filter name=openbrain'
# from VPS with key from compose/.env:
curl -fsS https://brain.knowledge_garden.dev/healthz -H "x-brain-key: $MCP_ACCESS_KEY"
# tools/list must include include_indexes on a tool schema; 8 tools incl. trace_page
./ops/ship-mcp.sh   # after merge to main → SUCCESS · mcp=<sha>
```
This run: healthz 200, tools/list 200, tool_count 8.

---

## Components

| Path | Responsibility |
|---|---|
| `vendor/k8s-deployment/index.ts` | MCP HTTP server + 8 tools |
| `compose/docker-compose.yml` | db / mcp / embed + networks |
| `compose/init.sql` | cold schema |
| `vendor/obsidian-vault-import/import-obsidian.py` | vault → DB |
| `sync/gmail-import.py` etc. | GWS → DB |
| `sync/capture_closure*.py` + `bin/ob-capture-closure*` | land/close MCP captures (branch) |
| `ops/ship-mcp.sh` | deploy + served==built |
| `sync/backup-pg.sh` | nightly dump |
| `sync/active-revision-lint.py` | duplicate active source_key |
| `sync/staleness-detector.py` / `contradictions-lint.py` | F1/F2 wiki guards |
| `tests/` | unittest suite |

## Business rules

| Rule | Why |
|---|---|
| Obsidian SoT; OB derived | One-way; never write vault from OB |
| No cloud embed fallback on live path | KnowledgeGarden PII |
| Auth on every request | including `/healthz` |
| Vault metadata on every row | scoped retrieval |
| Served SHA must equal intended | `ops/ship-mcp.sh` |

## Gotchas

1. Local `c6eacc2` ≠ VPS `19b1b24` — capture-closure / voc-ct-net pin may be laptop-only until merge+ship.
2. VPS `compose/docker-compose.yml` is dirty vs git.
3. Embed image `latest` on VPS vs pin `0.30.6` in local compose.
4. SUCCESS string is `SUCCESS · mcp=` (not `openbrain-mcp=`).
5. `query_log` schema: cold `init.sql` may not match live INSERT columns.
6. Soft-delete hard DELETE (`soft-delete-sweep.py`) vs importer soft-stale — different policies.
7. After compose rebuild: restart `nginx-proxy` (DNS cache).
8. Phantom docs paths: `sync/run.sh`, `obsidian-to-openbrain.plist` — not in tree.

## Open decisions / backlog

- Merge + ship `codex/capture-closure-loop` to production
- Clean VPS compose dirty state / reconcile image pin
- Deduplicate root crontab backup lines
- Prove or rewrite Mac vault sync schedule
- M2: legacy source_key re-key, per-request McpServer, embed timeout, device attribution
- Fix CI pytest vs Makefile unittest divergence

## Quarantined prior docs

See `.rebase-quarantine/2026-07-30/` + `RESTORE.sh` (RUNBOOK, iOS shortcut, fable audit, etc.).

---

## Handover score: 8/9

| # | Status |
|---|---|
| 1 runtime | OK |
| 2 env names | OK |
| 3 external services | OK |
| 4 data stores | OK (schema drift risk noted) |
| 5 deploy | OK |
| 6 cron | Partial — backup proven; Mac launchd **[GAP]** |
| 7 secrets | OK (paths; values never read) |
| 8 domains/ports | OK |
| 9 verify | OK this run |

**[GAP]** Exact Mac LaunchAgent path/schedule for continuous Obsidian→OB sync is not in this repo and was not probed on the Mac this run.
