# Vendored — @velo's K8s deployment

Exact copy of `integrations/kubernetes-deployment/` from the [OB1 repo](https://github.com/NateBJones-Projects/OB1/tree/main/integrations/kubernetes-deployment), used as the build context for `openbrain-mcp` in our Docker Compose stack.

Kept verbatim so upstream changes rebase cleanly. Any patches we apply go in a separate commit on top, with a clear diff.

## Files

- `Dockerfile` — Deno 2.3.3 base, `deno install` caches deps, runs `deno run --allow-net --allow-env --allow-read index.ts` as the non-root `deno` user. Exposes 8000.
- `deno.json` — deps: `@hono/mcp`, `@modelcontextprotocol/sdk`, `hono`, `zod`, `deno.land/x/postgres`.
- `index.ts` — MCP server. Connects to Postgres via `deno.land/x/postgres`, exposes 4 tools (`search_thoughts`, `list_thoughts`, `thought_stats`, `capture_thought`) over Hono-wrapped StreamableHTTP transport. Auth is an `x-brain-key` header check against `MCP_ACCESS_KEY` env var.

## How it's used here

The parent `compose/docker-compose.yml` builds this directory as the `openbrain-mcp` image. Env vars override the OpenRouter defaults to point at local Ollama (`openbrain-embed:11434/v1`) — see `compose/.env.example`.

## Upstream licence

FSL-1.1-MIT. See the OB1 repo root `LICENSE.md`.
