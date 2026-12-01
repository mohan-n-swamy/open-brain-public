> **Snapshot:** local `c6eacc2` · vps `19b1b24` · tests 94 OK · 8 MCP tools · generated 2026-07-30T04:45:58Z · first-hand verified this run.

# CHANGELOG — open-brain

Git trail grouped by theme. Full SHAs available via `git log`. Served production as of this snapshot: **`19b1b24`**. Local tip: **`c6eacc2`** (not served).

## Unreleased / local branch `codex/capture-closure-loop` (not on VPS)

| SHA | Summary |
|---|---|
| `c6eacc2` | infra: attach openbrain-embed to voc-ct-net |
| `37b9cd0` | docs: record nightly closure wiring |
| `075e8ea` | feat: expose receipt-aware nightly status |
| `589f876` | docs: record capture closure canary |
| `66f8724` | fix: unify capture closure state path |
| `d91636e` | feat: add capture closure CLI and guard |
| `400d4cb` | feat: add crash-safe capture closure core |
| `6b40171` | spec: define safe capture closure loop |

## Served tip — `19b1b24` (2026-07-12) · specs/004 trace_page

| SHA | Summary |
|---|---|
| `19b1b24` | fix(mcp): trace_page exact-match default + per-row note_path |
| `daa21d0` | Merge PR #2 feat/trace-page-tool |
| `cb2a914` | feat(mcp): trace_page revision-trail tool |
| `6561ec0` | fix(importer): atomize long headingless notes + oversized sections |
| `93f55c8` | ops: ship-mcp push non-fatal (VPS deploy key read-only) |
| `87c058e` | mcp: capture_thought description quality |

## 2026-06-12 A+ hardening

| SHA | Summary |
|---|---|
| `0c8493b` | security: secret scan, TTL purge, test helpers, dep guards, ollama pin |
| `d97f822` | fix: security, schema, perf, CI |

## 2026-06-10…11 · spec 001 COMPLETE (M0+M1)

| SHA | Summary |
|---|---|
| `03ebf5c` | T-112 CLOSED — SPEC 001 COMPLETE |
| `5ddf53e` | T-109 + T-111: phone capture SC-014; watchdog guards |
| `0b539ea` / `ac82f94` | NULL-title search exclusion; cold-rebuild DR drill PASS |
| `f72b570` / `3cf3642` | ship-mcp served==built; T-108 SHA-baked identity |
| `3e69b61` | knowledge_garden orphan sweep (3,413 staled) |
| `8cca8e4` | T-107 auth live (served on T-109) |

## Earlier landmarks (from project history / wiki — not re-verified commit-by-commit this run)

- **2026-06-07** — `openbrain-embed` restored on VPS (left Mac Mini embed path)
- **2026-06-04** — revision supersession, routing exclusion, `ops/ship-mcp.sh`
- **2026-04-25** — Phase 7 tool rename `*_thoughts` → `*_chunks`; surface grew to 7 tools
- **2026-04-24** — project scaffold; 6 locked decisions; Phase 1 compose live

## Knowledge rebase 2026-07-30

- Canonical docs replaced prior `docs/*` surface (quarantined under `.rebase-quarantine/2026-07-30/`)
- Safety tag: `rebase-pre-20260730-1015`
- First-hand VPS probe recorded in `docs/.rebase-snapshot.json`

---

## Component / service index

| Path | Job |
|---|---|
| `vendor/k8s-deployment/index.ts` | MCP tools + auth + healthz |
| `vendor/k8s-deployment/Dockerfile` | Deno image, `BUILD_SHA` |
| `compose/docker-compose.yml` | stack topology |
| `compose/init.sql` | cold schema vector(1024) |
| `ops/ship-mcp.sh` | deploy V-gate |
| `vendor/obsidian-vault-import/import-obsidian.py` | vault ingest |
| `sync/*-import.py` | GWS ingest |
| `sync/capture_closure*.py` | capture land/close (branch) |
| `sync/backup-pg.sh` | nightly dump |
| `sync/active-revision-lint.py` | supersession lint |
| `Makefile` | test / hooks / install CLIs |

| Service | Endpoint | Auth |
|---|---|---|
| MCP public | `https://brain.knowledge_garden.dev` | `x-brain-key` |
| Postgres | `127.0.0.1:5433` (host) / `openbrain-db:5432` | password |
| Ollama embed | compose-internal `:11434/v1` | none / bearer stub |
| gws Google | dual account | keyring file backend |
