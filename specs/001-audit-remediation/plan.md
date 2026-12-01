# Plan: Audit Remediation — M0 + M1

**Spec**: ./spec.md
**Status**: complete (M0+M1 closed 2026-06-11; stamp corrected 2026-07-30 rebase)

> HOW — spec.md End-State + Success Criteria are real; this maps FR/SC → mechanism.

## Technical Context
- Language/version: Python 3.x (importers, psycopg2), Deno/TypeScript (MCP server, Hono + MCP SDK), bash (ops), SQL (Postgres 16 + pgvector).
- Dependencies: vendored `import-obsidian.py` venv (`vendor/obsidian-vault-import/.venv`); gws CLI; ssh access `knowledge_garden` host; Docker Compose on VPS at `/opt/open-brain`.
- Storage: Postgres `thoughts` + `query_log` tables (VPS, localhost:5433 via tunnel); sync logs as JSON files in `sync/`.
- Testing framework: `unittest` (existing `tests/`, 8 tests, currently runnable only under vendor venv).
- Target platform: macOS (dev) + Ubuntu VPS (prod) + Mac mini (backup target, Tailscale `192.0.2.30` / LAN mDNS).
- Performance/constraints: no cloud embedding fallback ever (locked decision); embedding dim 1024 locked; production is live — all DB-touching changes dry-run first; deploy only via `ops/ship-mcp.sh`.

## Approach

**FR-001 (gitignore, SC-001)** — add patterns to root `.gitignore`: `sync/*-sync-log.json`, `sync/*-import-report-*.md`, `sync/download.txt`, `.claude/`, `.stress-test-temp/`. V-gate: `git check-ignore` loop over the six known artifacts exits 0 each.

**FR-002 (compose reconcile, SC-002/003)** — ssh: capture live `/opt/open-brain/compose/docker-compose.yml` + `.env` (keys only) → diff against repo → commit live topology (openbrain-embed service back, header comment citing 2026-06-07 SPOF-kill) as canonical → update `compose/.env.example` (`EMBEDDING_API_BASE=http://openbrain-embed:11434/v1`, add `CHAT_PRIMARY_*`/`CHAT_FALLBACK*_*` vars the compose actually consumes, drop dead `CHAT_API_*`) → on VPS: `git stash` the hand-edit, `git pull --ff-only`, verify diff empty, remove `.bak-spofkill` file. Risk: compose divergence beyond the known edit — full diff read BEFORE any write.

**FR-003 (off-host backup, SC-004)** — extend `sync/backup-pg.sh` or add `sync/backup-offsite.sh` on VPS cron after the 02:05 dump: `scp` newest dump to mini over Tailscale (key-based). Restore drill: scratch Postgres container on MacBook, `gunzip | psql`, count rows. Document in RUNBOOK.

**FR-004 (runnable tests, SC-005)** — root `requirements-dev.txt` (python-frontmatter, psycopg2-binary, etc. — derive from vendor requirements), `Makefile` with `test` target that bootstraps `.venv-dev` if absent and runs `unittest discover -s tests`; `.git/hooks/pre-push` (tracked copy in `ops/hooks/`, installed via `make hooks`) running `make test`.

**FR-005 (embed-failure heal, SC-006)** — `import-obsidian.py` embed-failure branch: add `continue` after recording failure (~line 1208). New flag `--repair-missing-embeddings`: `SELECT id, content FROM thoughts WHERE embedding IS NULL`, re-embed, `UPDATE`. Also fix the misnested dim-assertion block (lines 896-901) while in the file — it belongs in the embed preflight, currently dead/NameError-prone. Unit-test the failure branch with a fake embedder.

**FR-006 (sync-log correctness, SC-007)** — in all three importers: move sync-log write inside insert-success path; extend exit-code computation to include `embed_failures` and account-level RuntimeError; fix gmail's ignored `--no-embed` (honor it like siblings). Minimal surgical edits — the bigger `_common.py` extraction is M2, not here.

**FR-007 (scanner patterns, SC-008)** — `import-obsidian.py:111` SECRET_PATTERNS: add `sk-ant-[a-zA-Z0-9_-]{20,}`, `AIza[0-9A-Za-z_-]{30,}`, `xox[abprs]-[0-9A-Za-z-]{10,}`, `github_pat_[0-9A-Za-z_]{20,}`; extend redaction test in `tests/test_revision_supersession.py` with fixtures. Then one `--sanitize-existing-secrets` run (dry-run → review → commit mode).

**FR-008 (auth, SC-009)** — `index.ts:961`: delete the `searchParams.get("key")` branch; replace `!==` with constant-time compare (e.g. `crypto.subtle`-based or length-checked XOR loop — Deno std `timingSafeEqual`). Verify no client uses `?key=` first: grep VPS nginx access logs for `key=` before removal.

**FR-009 (deploy verify, SC-010)** — Dockerfile: `ARG GIT_SHA` → `ENV BUILD_SHA`; `index.ts`: include `BUILD_SHA` in tools/list serverInfo (or lightweight `/healthz` route above auth gate returning sha only — decide at impl; healthz simpler). `ops/ship-mcp.sh`: add remote `git status --porcelain` empty check; build with `--build-arg GIT_SHA=$(git rev-parse HEAD)`; final curl compares served sha == intended; print `SUCCESS · mcp=<sha>`. Then push `8537f3d` + these commits and deploy through it.

**FR-010 (deleted-note staling, SC-011)** — extend the orphan-staling pass in `import-obsidian.py` (lines 661-739): after building the current note set, mark stale any active obsidian chunk (regardless of `source_key` presence) whose `note_path` is not in the current vault walk for that vault. Vault-scoped, dry-run output first, `--commit` to apply. Unit-test with fake DB rows. This is the riskiest change — V-gate on production: stale count after run == count of actually-deleted notes (manually verified sample).

## Source Structure
- `.gitignore` — FR-001
- `compose/docker-compose.yml`, `compose/.env.example` — FR-002
- `sync/backup-pg.sh` (+ possibly `sync/backup-offsite.sh`), `docs/HANDOVER.md` (RUNBOOK quarantined 2026-07-30) — FR-003
- `Makefile`, `requirements-dev.txt`, `ops/hooks/pre-push` — FR-004
- `vendor/obsidian-vault-import/import-obsidian.py` + `vendor/obsidian-vault-import/UPSTREAM.md` (log divergences) — FR-005, FR-007, FR-010
- `sync/gmail-import.py`, `sync/calendar-import.py`, `sync/gdrive-import.py` — FR-006
- `vendor/k8s-deployment/index.ts`, `vendor/k8s-deployment/Dockerfile`, `vendor/k8s-deployment/UPSTREAM.md` — FR-008, FR-009
- `ops/ship-mcp.sh` — FR-009
- `tests/` — new/extended tests for FR-005/006/007/010

## Complexity / risks
- **Production-live DB**: FR-005/007/010 touch the real `thoughts` table. Every DB-mutating step: dry-run first, row-count V-gate, single transaction where possible. `soft-delete-sweep.py` is the house style — copy its guards (`--commit`, `--max-*` breaker).
- **VPS reconcile ordering**: commit repo-side FIRST, then clean VPS tree, then pull — never `git checkout --` the VPS edit before it's captured in git (would destroy the only record of prod topology).
- **Deploy chicken-and-egg**: FR-009's verify needs the new server to report a SHA; first deploy of the feature can't SHA-verify itself against an old server. Accept one manually-verified deploy, then the gate holds for all future ones.
- **Fork divergence**: FR-005/007/010 deepen `import-obsidian.py` divergence; FR-008/009 deepen `index.ts`. Log every change in the respective UPSTREAM.md ledgers (existing discipline) — keeps the rebase story honest.
- **Pre-push hook is honor-system-adjacent** (local hooks aren't cloned). Mitigant: `make hooks` documented in README; real CI is out of scope here (audit M2+).
