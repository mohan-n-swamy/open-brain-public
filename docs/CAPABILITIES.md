> **Snapshot:** local `c6eacc2` · vps `19b1b24` · tests 94 OK · 8 MCP tools · generated 2026-07-30T04:45:58Z · first-hand verified this run.

# CAPABILITIES — open-brain

Canonical use-case inventory. A capability not in this table is not a supported capability.

**Status key:** `live` = on served VPS or wired local install path · `local-branch` = implemented at local HEAD, not on VPS `19b1b24` · `ops-manual` = runnable, schedule not proven · `behind-flag` = needs explicit CLI flag · `dead-vendored` = upstream recipe not on compose path.

## MCP (HTTPS)

| # | Slug | Use case | Trigger | Entry | Status | Evidence |
|---|---|---|---|---|---|---|
| 1 | hybrid-chunk-search | Semantic+keyword+recency search of corpus | MCP `search_chunks` | `vendor/k8s-deployment/index.ts:209` | live | VPS tools/list 2026-07-30 |
| 2 | summary-search | Search curated wiki/research summaries | MCP `search_summaries` | `index.ts:354` | live | tools/list |
| 3 | list-recent-chunks | Browse recent chunks with filters | MCP `list_chunks` | `index.ts:588` | live | tools/list |
| 4 | corpus-stats | Aggregate type/topic/person counts | MCP `chunk_stats` | `index.ts:701` | live | tools/list |
| 5 | capture-thought | Write a thought with embed+metadata | MCP `capture_thought` | `index.ts:774` | live | tools/list + iOS path |
| 6 | mark-chunk-hygiene | Mark stale/canonical/clear | MCP `mark_chunk` | `index.ts:845` | live | tools/list |
| 7 | failed-query-gaps | List zero-result searches | MCP `failed_queries` | `index.ts:913` | live | tools/list |
| 8 | page-revision-trail | Active+stale trail by note_path | MCP `trace_page` | `index.ts:980` | live | tools/list (8 tools) |
| 9 | healthz-build-identity | Auth health + BUILD_SHA | `GET /healthz` | `index.ts:1107` | live | HTTP 200 build=19b1b24… |

## Deploy & ops

| # | Slug | Use case | Trigger | Entry | Status | Evidence |
|---|---|---|---|---|---|---|
| 10 | ship-mcp-served-equals-built | Rebuild MCP, verify served SHA | `./ops/ship-mcp.sh` | `ops/ship-mcp.sh` | live | script + prior SUCCESS history |
| 11 | nightly-pg-backup | Dump Postgres | cron 02:05 UTC | `sync/backup-pg.sh` | live | root crontab on knowledge_garden |
| 12 | query-log-ttl-purge | Delete old query_log rows | hourly in-process | `index.ts:1114` | live | code present |
| 13 | unit-test-suite | Regression gate | `make test` / pre-push | `Makefile:13` | live | 94 OK this run |

## Ingest

| # | Slug | Use case | Trigger | Entry | Status | Evidence |
|---|---|---|---|---|---|---|
| 14 | obsidian-vault-import | Import vault notes → chunks | CLI import-obsidian.py | `vendor/obsidian-vault-import/import-obsidian.py` | ops-manual | script + tests |
| 15 | orphan-soft-stale | Soft-stale missing notes | `--stale-orphaned [--commit]` | same importer | behind-flag | flags in argparse |
| 16 | repair-missing-embeddings | Re-embed null vectors | `--repair-missing-embeddings` | same | behind-flag | flags |
| 17 | sanitize-existing-secrets | Scrub secret-like rows | `--sanitize-existing-secrets` | same | behind-flag | flags |
| 18 | gmail-import | Primary inbox → OB | CLI gmail-import | `sync/gmail-import.py` | ops-manual | script |
| 19 | calendar-import | Calendar events → OB | CLI calendar-import | `sync/calendar-import.py` | ops-manual | script |
| 20 | gdrive-docs-import | Google Docs → OB | CLI gdrive-import | `sync/gdrive-import.py` | ops-manual | script |
| 21 | reclassify-untyped | Backfill metadata.type | CLI / cron wrapper | `sync/reclassify-untyped.py` | ops-manual | script; cron install unproven |
| 22 | soft-delete-orphans | Hard DELETE orphans | soft-delete-sweep `--commit` | `sync/soft-delete-sweep.py` | behind-flag | default dry-run |
| 23 | active-revision-lint | Duplicate source_key lint | CLI | `sync/active-revision-lint.py` | ops-manual | script + tests |
| 24 | wiki-staleness-detect | F1 Last-updated drift | CLI | `sync/staleness-detector.py` | ops-manual | script |
| 25 | wiki-contradictions-lint | F2 ## Contradictions missing | CLI | `sync/contradictions-lint.py` | ops-manual | script |

## Capture closure (local branch only)

| # | Slug | Use case | Trigger | Entry | Status | Evidence |
|---|---|---|---|---|---|---|
| 26 | capture-closure-list | List pending MCP captures | `ob-capture-closure list` | `sync/capture-closure-cli.py` | local-branch | code @ c6eacc2; not VPS |
| 27 | capture-closure-land | Land capture into vault note | `land … --apply` | same | local-branch | specs/002 canary |
| 28 | capture-closure-close | Close as ephemeral | `close … --ephemeral --apply` | same | local-branch | specs/002 |
| 29 | capture-closure-guard | Spool pending / nightly guard | `ob-capture-closure-guard` | `sync/capture-closure-guard.py` | local-branch | bin + commits |

## Clients

| # | Slug | Use case | Trigger | Entry | Status | Evidence |
|---|---|---|---|---|---|---|
| 30 | ios-shortcut-capture | Phone → capture_thought | iOS Shortcut POST | MCP tool + client | live | tools/list; how-to quarantined |
| 31 | claude-desktop-mcp | Desktop retrieval/capture | Claude Desktop MCP config | remote URL | live | stack design + VPS up |

## Dead / not supported as product surface

| # | Slug | Use case | Trigger | Entry | Status | Evidence |
|---|---|---|---|---|---|---|
| 32 | match-thoughts-rpc | Legacy SQL RPC | SQL function only | `compose/init.sql` | dead-vendored | MCP uses inline hybrid SQL |
| 33 | ob1-supabase-recipes | Upstream Supabase recipes | vendor/ob1-recipes | various | dead-vendored | not in compose |

## Counts

- **live (served or proven ops):** 1–13, 30–31 (approx)
- **local-branch only:** 26–29
- **ops-manual / behind-flag:** 14–25
- **dead:** 32–33
