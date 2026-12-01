# compose/ — Docker Compose stack (Phase 1)

Phase 1 output per [`PLAN.md`](../PLAN.md). Three-service stack on the knowledge_garden VPS.

## Files

- `docker-compose.yml` — 3 services: `openbrain-db`, `openbrain-embed`, `openbrain-mcp`.
- `init.sql` — schema with `vector(1024)` for bge-m3. Adapted from @velo's K8s ConfigMap.
- `.env.example` — template; copy to `.env` (gitignored) and fill in.

## First boot

```bash
# On knowledge_garden VPS:
cd /opt/open-brain/compose
cp .env.example .env
# Edit .env: set POSTGRES_PASSWORD and MCP_ACCESS_KEY
#   POSTGRES_PASSWORD=$(openssl rand -hex 24)
#   MCP_ACCESS_KEY=$(openssl rand -hex 32)

docker compose up -d

# Pull models into Ollama (one-time, ~2 GB):
docker compose exec openbrain-embed ollama pull bge-m3
docker compose exec openbrain-embed ollama pull llama3.2:3b

# Wait for mcp to come up (healthcheck on embed must pass first):
docker compose logs -f openbrain-mcp
```

## Wire nginx-proxy + TLS

Add `brain.knowledge_garden.dev` to Cloudflare DNS (A record -> VPS IP) and to the
existing nginx-proxy container. See `wiki/knowledge_garden-vps.md` for the exact
proxy config pattern on this host. After reconfig, remember:

- `docker restart nginx-proxy` (NOT reload — reload fails fast on
  unresolvable upstreams, and compose recreate gives the container a new IP
  that nginx-proxy caches stale otherwise). Per `wiki/knowledge_garden-vps.md`.

## Phase 1 gate

```bash
BRAIN_KEY=$(grep ^MCP_ACCESS_KEY .env | cut -d= -f2)
curl -sS -X POST https://brain.knowledge_garden.dev \
  -H "x-brain-key: $BRAIN_KEY" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}' | jq .
```

Expected: JSON response listing 7 tools (`search_chunks`, `search_summaries`,
`list_chunks`, `chunk_stats`, `capture_thought`, `mark_chunk`, `failed_queries`).
The read-side `*_chunks` tools were renamed from `*_thoughts` in Phase 7
(2026-04-25); old client caches advertising `search_thoughts` etc. will hit
`Tool not found` from the server until the client refreshes its tools/list.
If you see `{"error":"Invalid or missing access key"}`, your `x-brain-key`
header is wrong.

## Known trip-wires

- **Vector dim must match the embedding model's output.** bge-m3 = 1024. If
  you change `EMBEDDING_MODEL` in `.env`, you must also change `init.sql` AND
  drop/re-embed existing rows. Swapping between models is a migration, not
  a config change.
- **Never wire OpenRouter / OpenAI as a fallback for embeddings.** KnowledgeGarden
  vault has PII. If `openbrain-embed` is down, inserts must fail. No silent
  cloud fallback.
- **nginx-proxy DNS cache after `docker compose up --build`**: the recreated
  mcp container gets a new internal IP; nginx-proxy caches the stale one and
  502s until you `docker restart nginx-proxy`. Per `wiki/knowledge_garden-vps.md`.
- **Ollama models persist via `./ollama-data` bind mount.** If you blow that
  away you'll re-download 2 GB of weights on next boot.
- **Postgres data persists via `./db-data` bind mount.** Nightly `pg_dump`
  into `~/.knowledge_garden-backup/` recommended once in production (Phase 6).

## Backout

```bash
docker compose down              # stop but keep data
docker compose down -v           # stop AND delete volumes (destructive)
# db-data/ and ollama-data/ are host directories; remove manually if needed.
```
