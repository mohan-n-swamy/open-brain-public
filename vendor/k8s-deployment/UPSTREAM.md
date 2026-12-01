# Upstream pin — k8s-deployment

- **Source**: ported from @velo's K8s StatefulSet (referenced in commit `84834d4` "feat(phase-1): docker compose stack + vendored MCP server", 2026-04-24)
- **Pin**: no upstream commit pinned at vendoring time — original "vendored verbatim" claim was approximate. Treat divergence list below as the canonical record.
- **Rebasing strategy**: when @velo publishes an update, three-way merge using this file as the divergence map. FORK markers in `index.ts` flag the additive blocks; rename transformations live only in this doc (search/replace at rebase time).

## Files vendored

| File | Status |
|---|---|
| `index.ts` | divergent — see divergence list |
| `Dockerfile` | unchanged |
| `deno.json` | unchanged |
| `README.md` | (vendor blurb only; not load-bearing) |

## Divergence list — `index.ts`

### From initial vendoring (commit `84834d4`, 2026-04-24)

1. **Data layer** — Supabase REST → direct Postgres via `postgres` Pool. `getEmbedding` URL templated on `EMBEDDING_API_BASE` (defaults Ollama for local, OpenRouter for upstream parity). `extractMetadata` same.
2. **Vector dimensions** — `vector(1024)` for bge-m3 instead of upstream's 1536 (text-embedding-3-small).

### From `feat(mcp): search_summaries` (commit `ef08e0d`, 2026-04-24)

3. **New tool `search_summaries`** — added below `search_thoughts`. Scoped to wiki/research/garden folders. Wrapped in `// --- FORK ---` markers.
4. **Critical-section second query** inside `search_summaries` — surfaces Contradictions / Risks / Gotchas / Business rules sections from any matched page, even if they didn't score top-K. Wrapped in `// --- FORK ---` markers.

### From 2026-04-25 (chunk-rename + protocol + glossary-filter)

5. **Tool renames** — pervasive transformation, NOT wrapped in FORK markers:
   - `search_thoughts` → `search_chunks`
   - `list_thoughts` → `list_chunks`
   - `thought_stats` → `chunk_stats`
   - `capture_thought` — **kept unchanged** (iOS Shortcut UX uses "thought" semantically; capture is one-message-one-thought, asymmetric with retrieval intentionally)
   - All response text "thought(s)" → "chunk(s)"
   - All comments mentioning the old tool names updated
   - **Why**: term "thought" primes consuming LLMs to interpret content as opinion/belief; "chunk" is RAG-standard vocabulary with maximum recognition and zero semantic-frame collision. Caught in 2026-04-25 cross-client query test where downstream LLM hallucinated metadata. See client citation discipline in openbrain-protocol + docs/HANDOVER.md.

6. **Expose `id` in retrieval payloads** — added `id` to:
   - SQL `SELECT` for `search_chunks`, `search_summaries` (both queries), `list_chunks`
   - TypeScript `queryObject<{ id: number; ... }>` type defs
   - Response formatting: `[chunk:${t.id}]` marker in result headers
   - **Why**: enables citation discipline in client protocol. Without `id` exposed, LLMs cannot cite specific chunks for facts they assert.

7. **Protocol reminder text** — appended to:
   - Tool descriptions for `search_chunks`, `search_summaries`, `list_chunks` (~3-4 lines each)
   - Final response text of all retrieval tools ("REMINDER: cite [chunk:<id>]…")
   - **Why**: LLMs consuming OB results were fabricating metadata not in any source chunk. Reminding at retrieval-time is more reliable than only at tools/list time.

8. **Glossary noise filter on `search_summaries`** — wrapped in `// --- FORK ---` markers:
   - New optional input `include_glossary: boolean` (default `false`)
   - Conditional SQL `glossaryFilter` injection — excludes chunks where `title ILIKE 'glossary'` OR `section ILIKE 'Glossary%'` OR `folder ILIKE '%glossary%'`
   - **Why**: KnowledgeGarden's CLAUDE.md §9 mandates a "Glossary-first rule" → glossary entries are dense, well-formed, embed brilliantly, win common-word queries. Default-exclude keeps them out of the noise; opt-in flag preserves access.
   - **Verified against actual chunk metadata** 2026-04-25 — see comment block in code.

## Out-of-scope for this fork (yet)

- Schema rename `thoughts` table → `chunks`. Keeping table name for cheap legacy compatibility; LLMs never see the table name. Schema migration is high-risk + zero LLM benefit.
- `capture_thought` rename to `capture_chunk` — would break iOS Shortcut. Keep asymmetric.
- Phase 7b: client-side citation auditor (sampling LLM that flags citations not matching retrieved chunks). Deferred — needs Phase 6 (staleness/contradictions) infra first.

### From 2026-04-25 Phase 8 — second-brain usefulness improvements

9. **Hybrid search** (semantic + keyword + recency + canonical boost) on `search_chunks` and `search_summaries`. Wrapped in `// --- FORK ---` markers.
   - Schema additions (run on VPS Postgres, NOT in code): `ALTER TABLE thoughts ADD COLUMN content_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED` + `CREATE INDEX idx_thoughts_content_tsv ON thoughts USING GIN(content_tsv)`. Generated column = zero backfill needed.
   - SQL ranking formula: `0.55 × semantic + 0.20 × ts_rank + 0.15 × exp(-age_days/90) + 0.20 × canonical`. Threshold check still uses semantic only (quality minimum).
   - Result format adds `(sem 52% · kw 32.9 · 2d ago)` per result for transparency.
   - **Why**: catches exact-name / entity / error-code matches that pure cosine misses. Recency component keeps "what's happening now" actually current.

10. **Filter inputs** — added optional `vault`, `folder`, `after`, `before`, `include_stale` to `search_chunks`, `search_summaries`, `list_chunks`. Wrapped in `// --- FORK ---` markers.
    - **Why**: scope retrieval to a specific vault / project folder / date window without re-indexing.

11. **Stale + canonical metadata flags** — `metadata.stale='true'` excluded by default (override with `include_stale: true`); `metadata.canonical='true'` gets +0.20 hybrid score boost.
    - **Why**: lets Mohan mark a chunk outdated/superseded (auto-deprioritized) or authoritative (auto-elevated). No schema change; flags live in metadata jsonb.

12. **Two new tools — `mark_chunk` + `failed_queries`**. Wrapped in `// --- FORK ---` markers.
    - `mark_chunk(chunk_id, action: stale|canonical|clear)` — sets/clears the flags above. Returns updated metadata.
    - `failed_queries(days, limit)` — surfaces recent searches that returned 0 results. Useful for "topics Mohan asked but has no notes on → suggest writing one."

13. **Query log table** (run on VPS Postgres, NOT in code):
    ```sql
    CREATE TABLE query_log (id BIGSERIAL PRIMARY KEY, tool TEXT NOT NULL, query TEXT, filters JSONB, result_count INT NOT NULL, ran_at TIMESTAMPTZ DEFAULT NOW());
    CREATE INDEX idx_query_log_ran_at ON query_log(ran_at DESC);
    CREATE INDEX idx_query_log_zero_results ON query_log(ran_at DESC) WHERE result_count = 0;
    ```
    Every `search_chunks` / `search_summaries` / `list_chunks` call inserts a row. `failed_queries` reads from this table.
13. **Index-page noise filter** — `search_chunks` and `search_summaries` accept `include_indexes` (default `false`). Default queries exclude `metadata.type='index'` plus known routing/index/log titles so navigation metadata does not crowd out answer content.
    - **Why**: gap detection — surfaces what you ask about but have nothing on. Audit trail of how OB is used.

### From 2026-06-10 spec 001 T-107 — auth hardening

14. **Header-only auth + timing-safe compare** — the `?key=` query-param branch is removed (it leaked the access key into proxy access logs and client URL history; verified unused 2026-06-10: 26h nginx window 25 `/mcp` POSTs all header-auth, iOS Shortcut confirmed `x-brain-key` header). Key comparison now goes through `timingSafeKeyMatch()`: SHA-256 both sides, constant-time XOR over fixed-length digests (no short-circuit, no length leak). Contract test in `tests/test_search_contract.py`.

### Phase 8 deploy verification (2026-04-25)

```bash
# tools/list shows 7:
search_chunks · search_summaries · list_chunks · chunk_stats · capture_thought · mark_chunk · failed_queries

# search_chunks with after filter:
{"name":"search_chunks","arguments":{"query":"OKR rollup","limit":2,"after":"2026-04-20"}}
# Returns: --- Result 1 [chunk:8300] (sem 52% · kw 32.9 · 2d ago) ---  ✓ hybrid score, age, filter all working
```

## Rebase recipe

When @velo publishes an updated `index.ts`:

1. `curl` / `gh api` the new file to `/tmp/new-upstream.ts`.
2. `diff -u /tmp/new-upstream.ts vendor/k8s-deployment/index.ts` — note non-FORK regions where upstream changed.
3. For each upstream change in a non-FORK region:
   - If it's outside our renames → reapply directly.
   - If it's in a region we renamed (e.g. they renamed `search_thoughts` to something else, or added a new param) → re-apply manually with our chunk vocabulary.
4. For `// --- FORK ---` blocks → keep ours unless upstream now provides the same feature; in that case remove ours and use theirs (note in this doc).
5. Update the "From X" headers in this doc with the new upstream commit/version.
