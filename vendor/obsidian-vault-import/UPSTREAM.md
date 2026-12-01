# Upstream pin

- **Source**: [NateBJones-Projects/OB1 `recipes/obsidian-vault-import/`](https://github.com/NateBJones-Projects/OB1/tree/main/recipes/obsidian-vault-import)
- **Author**: Sam Rogers (@snapsynapse)
- **Commit pinned**: `7595a88` (2026-03-23)
- **Licence**: FSL-1.1-MIT (per OB1 repo root).

## Forked files

| File | Upstream | Our version |
|---|---|---|
| `import-obsidian.py` | verbatim + surgical `# --- FORK ---` edits | 7 divergence points, each wrapped in `FORK` / `END FORK` comment markers |
| `requirements.txt` | `python-frontmatter, requests` | + `psycopg2-binary` |
| `.env.example` | Supabase + OpenRouter env | our self-hosted Postgres + local Ollama env |
| `.gitignore`, `metadata.json` | unchanged | unchanged |

## Divergence list (in `import-obsidian.py`)

1. **Module top** — added `psycopg2` import; hoisted `.env` loader to module level so constants below see it.
2. **Config constants** — `EMBEDDING_API_BASE`, `EMBEDDING_API_KEY`, `CHAT_API_BASE`, `CHAT_API_KEY` env-overridable; defaults point at local Ollama `http://localhost:11435/v1`. `EMBEDDING_DIMS` 1536 → 1024 (bge-m3). Default models: bge-m3 (embed), llama3.2:3b (chat).
3. **`generate_embedding()`** — URL switched to `EMBEDDING_API_BASE/embeddings`. `api_key` arg kept for signature compat; actual key read from module-level `EMBEDDING_API_KEY`. Timeout 30 → 60 s (CPU Ollama is slower than OpenRouter).
4. **`llm_distill()`** — URL switched to `CHAT_API_BASE/chat/completions`; same timeout bump.
5. **`insert_thought()`** — entire function body replaced. Upstream POSTed to `supabase_url/rest/v1/thoughts` with API keys; fork uses a shared `psycopg2` connection and `INSERT ... VALUES (%s, %s::vector, %s, %s)`. Duplicate detection: catches `psycopg2.errors.UniqueViolation` (raised by the `thoughts_content_fingerprint_idx` UNIQUE index defined in `../../compose/init.sql`). Signature changes `supabase_url, supabase_key` → `conn`.
6. **Secret and legacy handling** — detected secret values are deterministically redacted before fingerprinting and embedding. `--sanitize-existing-secrets` scrubs existing Obsidian rows and regenerates sanitized embeddings; `--metadata-only` supports broad identity reconciliation without inserting missing content; `--stale-orphaned-legacy` removes active retrieval coverage for legacy rows whose source note no longer exists.
6. **`main()`** — Supabase/OpenRouter env reads replaced with `DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD`. Added required `--vault <name>` arg (tags metadata for source-scoped retrieval). Opens one `db_conn` after preflight, reuses across inserts, closes at end. Preflight swaps Supabase `GET /rest/v1/thoughts?limit=1` for Postgres `SELECT 1 FROM thoughts LIMIT 1`; adds an embedding-dim assertion (1024) so a model/schema mismatch fails fast. `use_llm` no longer tied to an OpenRouter key — local Ollama has no per-request cost.
7. **Thought metadata dict** — added `metadata['vault']` from `--vault` arg.
8. **Insert call site** — passes `conn=db_conn` instead of `supabase_url, supabase_key`.
9. **Cosmetic** — docstring, one error-message string, and the consecutive-failure hint updated to say "Postgres + SSH tunnel" instead of "Supabase".
10. **Fingerprint pre-check** — new helper `fingerprint_exists(conn, fp)` does a fast index lookup on `metadata->>'content_fingerprint'` (the UNIQUE partial index from `init.sql`). Called in the main loop **before** `generate_embedding()` so duplicates short-circuit without paying for a ~3s bge-m3 call. Biggest win: resuming a SIGTERM'd backfill. Upstream embeds first and catches `UniqueViolation` at insert (correct but wastes embed time).
11. **Current-revision identity + supersession** — each Obsidian chunk gets `note_path`, `note_hash`, `source_key`, and `chunk_index` metadata. After every current chunk for a note is represented, prior active chunks from that note are marked `stale=true` with `stale_reason=superseded_source_revision`. History stays queryable via `include_stale=true`; incomplete imports leave the prior revision active.
12. **Targeted reconciliation controls** — `--force` bypasses sync-log content-hash skipping so unchanged notes can be reprocessed after importer logic changes. `--only-path <vault-relative-path>` limits that reconciliation to one or more exact notes. Existing fingerprints skip embedding; obsolete revisions are staled.
13. **Spec 001 T-101 (2026-06-10)** — embed-failure branch in the main loop now `continue`s instead of falling through to `insert_thought()` with `embedding=None` (pre-fix: vector-less row + fingerprint entrenchment = permanent semantic-search hole). The embedding-dim assertion moved from inside the `--sanitize-existing-secrets` block (misnested: dead on normal runs, NameError under `--no-embed --sanitize-existing-secrets`) into the embed preflight where divergence #6 always claimed it lived.
14. **Spec 001 T-102 (2026-06-10)** — new `repair_missing_embeddings()` + `--repair-missing-embeddings` standalone mode: re-embeds rows `WHERE embedding IS NULL` (any source) then exits; honors `--dry-run` as count-only (connects to DB even under dry-run for the count). Repairs rows left by the pre-T-101 bug and by `--no-embed` runs.
15. **Spec 001 T-103 (2026-06-10)** — four secret patterns prepended: Anthropic `sk-ant-…` (hyphens defeat the OpenAI pattern's char class), Google `AIza…`, Slack `xox[abprs]-…`, GitHub fine-grained `github_pat_…`. Test fixtures in `tests/test_m1_fixes.py`.
16. **Spec 001 T-102 follow-up (2026-06-10)** — `generate_embedding()` shrinks its input slice 8000→4000→2000→1000 chars on each HTTP 400 (`input length exceeds the context length`) instead of backoff-retrying the identical payload. Char-slicing is a token proxy; emoji/table-heavy notes were observed near 1 token/char, so `text[:8000]` overshot the bge-m3 context (Ollama loads it at 4096). Backoff retries remain for transient errors only. Found by the first prod repair run: 14/47 vector-less rows 400'd.
17. **Spec 001 T-106 (2026-06-10)** — full orphan sweep `--stale-orphaned`: stales active chunks (modern `note_path` rows AND legacy `(folder,title)` rows) whose source note is absent from the vault walk. List-only by default; `--commit` applies; `--max-stale-pct` (default 20) circuit-breaks implausible sweeps. Guards: `orphan_sweep_guard` refuses on a 0-note walk or a walk thinner than 50% of the DB's distinct active `note_path` count for the vault (unmounted / partially materialized vault). The sync log is NOT the baseline — it is shared across vaults (`vault_path` flips per import; `notes` mixes both vaults' relative paths) and would refuse the first vault of every sync cycle. Flag-only — never deletes. Self-correction: committed staling drops the affected paths from the sync log so a re-presented note re-imports and the fingerprint refresh strips the stale flag (also covers unchanged-content renames). `--stale-orphaned-legacy` kept for compat (subsumed). Refuses `--after` (moves don't change mtime; the date filter would block the self-correcting re-import). Tests in `tests/test_orphan_sweep.py`. Prod finding 2026-06-10: knowledge_garden dry-run listed 2,564 candidates (19.4% of active) — overwhelmingly notes MOVED between folders, alive on disk; old-folder rows stay active because the embed prefix includes the folder, so a move changes the fingerprint and dedup never fires.


## Rebasing onto a newer upstream

When a new upstream release drops:

1. `curl` / `gh api` the new `import-obsidian.py` into `/tmp/new-upstream.py`.
2. `diff -u /tmp/new-upstream.py import-obsidian.py` — everything inside `# --- FORK ---` / `# --- END FORK ---` markers is ours; everything outside should re-apply cleanly.
3. If upstream touched one of the forked regions, three-way merge the block by hand. Update the `7595a88` pin above to the new SHA and record the diff summary.

Keep the fork surgical. If we end up rewriting large portions, the rebase story dies and this folder becomes a true divergent fork — at that point cut a clean `import-obsidian-local.py` and drop the pin.
