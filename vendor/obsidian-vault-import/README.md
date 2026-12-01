# vendor/obsidian-vault-import — forked Obsidian vault importer

Parses an Obsidian vault (frontmatter, tags, dates, wikilinks), chunks long notes into atomic thoughts, generates embeddings via local Ollama, and inserts directly into self-hosted Postgres.

**Upstream**: @snapsynapse's [`recipes/obsidian-vault-import/`](https://github.com/NateBJones-Projects/OB1/tree/main/recipes/obsidian-vault-import) pinned at commit `7595a88`. Full divergence list in `UPSTREAM.md`.

## Running from the Mac against the VPS

### One-time setup

```bash
# 1. Python deps (use a venv if you want isolation)
cd vendor/obsidian-vault-import
pip install -r requirements.txt

# 2. Env file
cp .env.example .env
# Edit .env:
#   - DB_PASSWORD: copy from the VPS at /opt/open-brain/compose/.env
```

### Open the SSH tunnel (leave it running in a terminal or as a LaunchAgent)

```bash
ssh knowledge_garden -L 5433:127.0.0.1:5433 -L 11435:127.0.0.1:11435 -N
```

This forwards:
- Mac's `localhost:5433` → VPS `127.0.0.1:5433` → `openbrain-db:5432` (Postgres)
- Mac's `localhost:11435` → VPS `127.0.0.1:11435` → `openbrain-embed:11434` (Ollama)

The `compose/docker-compose.yml` publishes those two container ports on `127.0.0.1` on the VPS (not public) so the tunnel can reach them.

### Run it

```bash
# Dry-run first — no inserts, just a preview + secret scan
python import-obsidian.py "/Users/developer/engineering hub" \
    --vault engineering-hub --dry-run --verbose

# Confidence run — first 20 notes
python import-obsidian.py "/Users/developer/engineering hub" \
    --vault engineering-hub --limit 20 --verbose

# Full run — skip LLM chunking on first pass to keep it fast
python import-obsidian.py "/Users/developer/engineering hub" \
    --vault engineering-hub --no-llm --verbose --report

# KnowledgeGarden vault — same pattern, different --vault tag
python import-obsidian.py \
    "/Users/developer/Library/Mobile Documents/iCloud~md~obsidian/Documents/KnowledgeGarden" \
    --vault knowledge_garden --dry-run --verbose
```

### Useful flags (from upstream, preserved)

| Flag | What |
|---|---|
| `--dry-run` | Preview only, no inserts |
| `--limit N` | First N notes (for test runs) |
| `--min-words N` | Skip notes under N words (default 50) |
| `--skip-folders "A,B,C"` | Additional folders to skip |
| `--force` | Reprocess unchanged notes to reconcile current-vs-stale revisions |
| `--metadata-only` | Refresh existing fingerprint metadata only; never embed or insert missing content |
| `--sanitize-existing-secrets` | Scrub secret-bearing existing Obsidian rows and regenerate sanitized embeddings |
| `--stale-orphaned-legacy` | Mark active legacy chunks stale when their source note is absent from the complete vault scan |
| `--only-path "wiki/index.md"` | Only process a specific vault-relative note path; repeatable |
| `--after YYYY-MM-DD` | Only notes modified after this date |
| `--no-llm` | Skip LLM re-chunking long sections; heading splits only. Faster, no cost difference for local Ollama but cuts latency |
| `--no-embed` | Skip embedding (debug only — rows inserted with null embedding, won't match search) |
| `--no-secret-scan` | Disable secret scanner (not recommended) |
| `--verbose` | Per-note progress |
| `--report` | Write `import-report.md` summary |

## Sanity check

```bash
# After a run, verify rows landed with the right vault tag
ssh knowledge_garden 'docker exec openbrain-db psql -U postgres -d openbrain -c \
  "SELECT metadata->>'\''vault'\'' AS vault, COUNT(*) FROM thoughts GROUP BY 1;"'
```

Then from Claude Desktop: *"search my open brain for <something in the vault>"* — should return the correct note with `vault: engineering-hub` or `vault: knowledge_garden` in the metadata display.

## Gotchas

- **Embedding dim must stay at 1024.** bge-m3 = 1024. `compose/init.sql` pins `vector(1024)`. If you ever change embedding model, update the init SQL, drop + re-embed.
- **Secret scanner is on by default.** Review `--dry-run --verbose` output before a live run — it'll list every flagged note. Whitelisting requires editing the `SECRET_PATTERNS` list in `import-obsidian.py` (tight fork scope — only add if false-positive rate is high).
- **No offline queue.** If Ollama is cold / down mid-run, the importer aborts after 10 consecutive failures. Retry after `docker compose up -d` on the VPS.
- **Cold start**: first embedding after Ollama idle takes ~10s (model warms into RAM). Subsequent calls are fast. This shows up as a slow first row, then ~1s/row steady state.
- **Fork rebasability**: every change is inside `# --- FORK ---` / `# --- END FORK ---` comment markers. Rebasing onto a new upstream = diff + reapply the marked blocks. See `UPSTREAM.md`.

## Licence

FSL-1.1-MIT (inherited from upstream).
