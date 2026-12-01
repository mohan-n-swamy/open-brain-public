> **Snapshot:** local `c6eacc2` · vps `19b1b24` · tests 94 OK · 8 MCP tools · generated 2026-07-30T04:45:58Z · first-hand verified this run.

# EXPLAINER — open-brain (non-technical)

## In one paragraph

Open Brain is a private library of everything Mohan has written down — Obsidian notes, phone captures, some mail and calendar — that AI assistants can search. Notes stay in Obsidian as the master copy. A database on a personal server (knowledge_garden) holds searchable pieces (“chunks”) with mathematical fingerprints of their meaning. Any approved AI client asks the server over a secure link (`brain.knowledge_garden.dev`) and gets answers with citations.

## Who uses it and how

| Person / surface | What they do |
|---|---|
| Mohan in Claude Code | Protocol forces search before “I remember…” |
| Claude Desktop (Mac / iOS) | Same remote MCP |
| iPhone Shortcut | Instant capture into the brain |
| Operator (Mohan) | Import vaults, ship updates, run backups |

## Main pipeline

```mermaid
flowchart LR
  subgraph SoT["Source of truth"]
    O[Obsidian vaults]
    C[Phone / MCP capture]
  end
  subgraph VPS["knowledge_garden VPS"]
    I[Importers / MCP write]
    DB[(Postgres + pgvector)]
    E[Ollama bge-m3 embed]
    M[MCP server]
  end
  subgraph Clients
    AI[AI clients]
  end
  O --> I
  C --> M
  I --> E
  M --> E
  E --> DB
  I --> DB
  M --> DB
  AI -->|HTTPS x-brain-key| M
```

## What happens when you ask a question

```mermaid
sequenceDiagram
  participant U as You / AI client
  participant M as MCP brain.knowledge_garden.dev
  participant E as Ollama embed
  participant DB as Postgres
  U->>M: search_chunks(query) + x-brain-key
  M->>E: embed query text
  E-->>M: 1024-dim vector
  M->>DB: hybrid score semantic+keyword+recency
  DB-->>M: ranked chunks with ids
  M-->>U: results for [chunk:N] citations
```

## Key ideas in plain language

- **Wiki / vault = narrative.** Humans browse Obsidian.
- **Open Brain = index.** Machines locate and cite.
- **One-way street.** The database never rewrites your notes.
- **Private by design.** Embeddings run on your server, not a cloud AI embed API on the live path.
- **Auth everywhere.** No key, no answer — including health checks.

## What “live” means today (2026-07-30)

- The public MCP is up and serving build **`19b1b24`** with **eight** tools (search, summaries, list, stats, capture, mark, failed queries, page trail).
- Nightly database backup cron is installed on the VPS.
- A newer local branch (`c6eacc2`) adds “capture closure” (land phone captures into wiki cleanly). That branch is **not** what the server is running yet.

## What can go wrong (the honest list)

1. **Stale wiki prose indexed as truth** — confident wrong notes look true in search. Mitigation: staleness detector + required Contradictions sections.
2. **Served code lags laptop** — laptop docs describe features the server does not run until `ops/ship-mcp.sh` from `main`.
3. **Key on phone/laptop** — device loss means rotate `MCP_ACCESS_KEY` everywhere.
4. **Embed container down** — new captures fail; no silent cloud fallback.

## Where to go next

- Rebuild from scratch: `docs/HANDOVER.md`
- What the system can do: `docs/CAPABILITIES.md`
- Product framing: `docs/PR-FAQ.md`
- History: `docs/CHANGELOG.md`
