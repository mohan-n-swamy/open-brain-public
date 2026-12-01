#!/usr/bin/env bash
# ship-mcp.sh — canonical openbrain-mcp deploy wrapper (spec 001 T-108).
# Records built identity, applies, probes the SERVED state, compares
# served vs intended, exits loud on mismatch, prints SUCCESS · mcp=<sha>.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if [[ "$(git branch --show-current)" != "main" ]]; then
  echo "ERROR: ship-mcp requires the main branch" >&2
  exit 1
fi

if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "ERROR: ship-mcp requires no uncommitted tracked changes" >&2
  exit 1
fi

intended_sha="$(git rev-parse HEAD)"
# Read-only deploy key on VPS can't push; the build reads the local HEAD,
# so a failed push is non-fatal. Origin sync happens from a write-capable machine.
git push origin main || echo "WARN: push skipped (read-only deploy key) — VPS already at HEAD, origin sync deferred" >&2

# Remote-clean check + pull + build with baked identity. nginx-proxy restart
# is mandatory after up --build (it caches container DNS at startup).
ssh knowledge_garden "
  set -e
  cd /opt/open-brain
  test -z \"\$(git status --porcelain --untracked-files=no)\" || {
    echo 'ERROR: VPS tree has uncommitted tracked changes' >&2; exit 1; }
  git pull --ff-only origin main
  test \"\$(git rev-parse HEAD)\" = \"$intended_sha\"
  cd compose
  GIT_SHA=$intended_sha docker compose up -d --build --force-recreate openbrain-mcp
  docker restart nginx-proxy >/dev/null
"

sleep 5

# Served==built: the running container must report the intended SHA through
# the external HTTPS surface (proves image, route, and auth in one probe).
served_build="$(ssh knowledge_garden "
  BRAIN_KEY=\$(grep '^MCP_ACCESS_KEY=' /opt/open-brain/compose/.env | cut -d= -f2-)
  curl -fsS https://brain.knowledge_garden.dev/healthz -H \"x-brain-key: \$BRAIN_KEY\"
" | python3 -c 'import sys, json; print(json.load(sys.stdin)["build"])')"

if [[ "$served_build" != "$intended_sha" ]]; then
  echo "ERROR: served build $served_build != intended $intended_sha" >&2
  exit 1
fi

# Functional smoke: tools/list answers over the same surface.
ssh knowledge_garden "
  set -e
  BRAIN_KEY=\$(grep '^MCP_ACCESS_KEY=' /opt/open-brain/compose/.env | cut -d= -f2-)
  curl -fsS -X POST https://brain.knowledge_garden.dev/ \
    -H \"x-brain-key: \$BRAIN_KEY\" \
    -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -d '{\"jsonrpc\":\"2.0\",\"method\":\"tools/list\",\"id\":1}' \
    | grep -q include_indexes
"

printf 'SUCCESS · mcp=%s\n' "$served_build"
