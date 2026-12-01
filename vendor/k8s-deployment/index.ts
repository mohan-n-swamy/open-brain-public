/**
 * Open Brain MCP Server - Kubernetes Self-Hosted Version
 *
 * This is a modified version of the OB1 server that connects directly to
 * PostgreSQL + pgvector instead of Supabase. All MCP tools and the Hono
 * HTTP layer are preserved; only the data access layer is changed.
 *
 * Environment variables:
 *   DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD - PostgreSQL connection
 *   EMBEDDING_API_BASE - Base URL for OpenAI-compatible embedding API
 *   EMBEDDING_API_KEY - API key for the embedding service
 *   EMBEDDING_MODEL - Model name for embeddings (default: text-embedding-3-small)
 *   CHAT_API_BASE - Base URL for OpenAI-compatible chat API (defaults to EMBEDDING_API_BASE)
 *   CHAT_API_KEY - API key for chat service (defaults to EMBEDDING_API_KEY)
 *   CHAT_MODEL - Model name for metadata extraction (default: gpt-4o-mini)
 *   MCP_ACCESS_KEY - Authentication key for MCP endpoint
 *
 * --- FORK NOTICE ---
 * Diverges from upstream @velo k8s deployment. Full divergence list in
 * vendor/k8s-deployment/UPSTREAM.md. Discrete additive blocks are wrapped
 * in `// --- FORK ---` / `// --- END FORK ---` markers. Pervasive renames
 * (e.g. tool names) are NOT marked — see UPSTREAM.md for transformation list.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StreamableHTTPTransport } from "@hono/mcp";
import { Hono } from "hono";
import { z } from "zod";
import { Pool } from "postgres";

// --- Configuration ---

const DB_HOST = Deno.env.get("DB_HOST") || "127.0.0.1";
const DB_PORT = parseInt(Deno.env.get("DB_PORT") || "5432", 10);
const DB_NAME = Deno.env.get("DB_NAME") || "openbrain";
const DB_USER = Deno.env.get("DB_USER") || "postgres";
const DB_PASSWORD = Deno.env.get("DB_PASSWORD")!;

const EMBEDDING_API_BASE = Deno.env.get("EMBEDDING_API_BASE") || "https://openrouter.ai/api/v1";
const EMBEDDING_API_KEY = Deno.env.get("EMBEDDING_API_KEY") || Deno.env.get("OPENROUTER_API_KEY") || "";
const EMBEDDING_MODEL = Deno.env.get("EMBEDDING_MODEL") || "openai/text-embedding-3-small";
// Recency decay half-life (days) for the hybrid-search recency term.
// Validated to a finite positive number — this value is interpolated into SQL,
// so a non-numeric/negative env must NOT reach the query string.
const RECENCY_HALF_LIFE_DAYS = (() => {
  const parsed = Number(Deno.env.get("RECENCY_HALF_LIFE_DAYS"));
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 90;
})();

// --- FORK (chat cascade, 2026-05-06) ---
// Chat-completion provider chain. Tiers tried in order; on 5xx/429/timeout/
// network error the next tier is tried. 4xx (other config errors) NOT retried.
// Configure via env: CHAT_<TIER>_API_BASE / _API_KEY / _MODEL where
// TIER = PRIMARY | FALLBACK1 | FALLBACK2. Empty BASE = tier skipped.
// Legacy single-provider config (CHAT_API_BASE) honored if no tier set.
type ChatProvider = { name: string; base: string; key: string; model: string };
const CHAT_PROVIDERS: ChatProvider[] = (() => {
  const chain: ChatProvider[] = [];
  for (const tier of ["PRIMARY", "FALLBACK1", "FALLBACK2"] as const) {
    const base = Deno.env.get(`CHAT_${tier}_API_BASE`);
    if (!base) continue;
    chain.push({
      name: tier.toLowerCase(),
      base,
      key: Deno.env.get(`CHAT_${tier}_API_KEY`) || "",
      model: Deno.env.get(`CHAT_${tier}_MODEL`) || "",
    });
  }
  if (!chain.length) {
    chain.push({
      name: "single",
      base: Deno.env.get("CHAT_API_BASE") || EMBEDDING_API_BASE,
      key: Deno.env.get("CHAT_API_KEY") || EMBEDDING_API_KEY,
      model: Deno.env.get("CHAT_MODEL") || "openai/gpt-4o-mini",
    });
  }
  return chain;
})();
console.log(`[init] chat cascade: ${CHAT_PROVIDERS.map((p) => `${p.name}(${p.model})`).join(" -> ")}`);
// --- END FORK ---

const MCP_ACCESS_KEY = Deno.env.get("MCP_ACCESS_KEY")!;
if (!MCP_ACCESS_KEY || !DB_PASSWORD) {
  console.error("FATAL: MCP_ACCESS_KEY and DB_PASSWORD must be set");
  Deno.exit(1);
}
// FORK spec 001 T-108: build identity, baked at image build (Dockerfile ARG
// GIT_SHA -> ENV BUILD_SHA). ship-mcp.sh compares served vs intended SHA.
const BUILD_SHA = Deno.env.get("BUILD_SHA") || "dev";

// Navigation pages are useful for humans, but crowd out answer content in
// semantic retrieval. Titles are normalized because imports preserve casing.
// COALESCE both sides: capture_thought rows have no title (and may lack type),
// and `lower(NULL) IN (...)` is NULL, so `NOT (false OR NULL)` is NULL — which
// silently DROPPED every captured chunk from default search until 2026-06-10
// (found by the T-110 DR drill round-trip).
const ROUTING_PAGE_EXCLUSION = `NOT (
  COALESCE(metadata->>'type', '') = 'index'
  OR lower(COALESCE(metadata->>'title', '')) IN ('index', 'log', 'main', 'projects', 'all files index', 'claude projects index', 'projects index', 'research index', 'daily index', 'skills index', 'handovers index')
)`;

// --- PostgreSQL Connection Pool ---

const pool = new Pool({
  hostname: DB_HOST,
  port: DB_PORT,
  database: DB_NAME,
  user: DB_USER,
  password: DB_PASSWORD,
}, 20);

// --- Embedding & Metadata Extraction ---

async function getEmbedding(text: string): Promise<number[]> {
  const r = await fetch(`${EMBEDDING_API_BASE}/embeddings`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${EMBEDDING_API_KEY}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model: EMBEDDING_MODEL,
      input: text,
    }),
    signal: AbortSignal.timeout(30_000),
  });
  if (!r.ok) {
    const msg = await r.text().catch(() => "");
    throw new Error(`Embedding API failed: ${r.status} ${msg}`);
  }
  const d = await r.json();
  return d.data[0].embedding;
}

async function extractMetadata(text: string): Promise<Record<string, unknown>> {
  // --- FORK (cascade, 2026-05-06) — try each tier; fall through on 5xx/429/timeout/network ---
  const SYSTEM = `Extract metadata from the user's captured thought. Return JSON with:
- "people": array of people mentioned (empty if none)
- "action_items": array of implied to-dos (empty if none)
- "dates_mentioned": array of dates YYYY-MM-DD (empty if none)
- "topics": array of 1-3 short topic tags (always at least one)
- "type": one of "observation", "task", "idea", "reference", "person_note"
Only extract what's explicitly there.`;

  for (const p of CHAT_PROVIDERS) {
    const ctrl = new AbortController();
    const t = setTimeout(() => ctrl.abort(), 30_000); // 30s per tier
    try {
      const r = await fetch(`${p.base}/chat/completions`, {
        method: "POST",
        signal: ctrl.signal,
        headers: {
          Authorization: `Bearer ${p.key}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          model: p.model,
          response_format: { type: "json_object" },
          messages: [
            { role: "system", content: SYSTEM },
            { role: "user", content: text },
          ],
        }),
      });
      clearTimeout(t);

      if (!r.ok) {
        const body = await r.text().catch(() => "");
        // Cascade on ALL non-2xx — different tier may have different key/model/vendor.
        // Config errors (401/404 etc) surface via logs, not by short-circuiting cascade.
        console.warn(`[chat:${p.name}] ${r.status} - falling through. body=${body.slice(0, 200)}`);
        continue;
      }

      const d = await r.json();
      try {
        const meta = JSON.parse(d.choices[0].message.content);
        meta._provider = p.name;
        return meta;
      } catch {
        return { topics: ["uncategorized"], type: "observation", _provider: `${p.name}_parse_fail` };
      }
    } catch (err) {
      clearTimeout(t);
      console.warn(`[chat:${p.name}] error: ${(err as Error).message} - falling through`);
      continue;
    }
  }

  console.error("[chat] all providers failed");
  return { topics: ["uncategorized"], type: "observation", _provider: "all_failed" };
  // --- END FORK ---
}

// --- MCP Server Setup ---

const server = new McpServer({
  name: "open-brain",
  version: "1.0.0",
});

// Tool 1: Semantic Search (replaces supabase.rpc with raw SQL)
//
// NAMING NOTE: A "chunk" = one piece of indexed content (a section of a note,
// a single iOS capture, etc.). NOT a whole Obsidian note. ~7-15 chunks per
// long note (heading-split). Renamed from "thought" 2026-04-25 — "thought"
// primes LLMs to interpret content as opinion/belief; "chunk" is RAG-standard
// vocabulary with maximum LLM recognition and zero semantic collision.
server.registerTool(
  "search_chunks",
  {
    title: "Search Chunks",
    description:
      "Hybrid search across the indexed corpus (semantic + keyword + recency-weighted). A 'chunk' = one piece of content (note section, iOS capture, email, calendar event, etc.) — NOT a whole note. " +
      "Use this when the user asks about a topic, person, or idea they've previously captured or noted. " +
      "Optional filters: vault (knowledge_garden / engineering-hub / gmail-work / calendar-work / etc), folder (ILIKE pattern), after / before (YYYY-MM-DD date range). " +
      "Stale chunks and routing/index/log pages are excluded by default; opt in with include_stale/include_indexes. Canonical chunks get a +0.20 score boost. " +
      "PROTOCOL: every claim you derive from results MUST cite [chunk:<id>] — the id is in each result header. " +
      "Distinguish [Retrieved] (a chunk says it) vs [Inferred] (you derived it across chunks). " +
      "Never fabricate dates/owners/percentages — only repeat what a specific chunk asserts. " +
      "Coverage honesty: state how many chunks you got and that more may exist.",
    inputSchema: {
      query: z.string().describe("What to search for (used for both semantic embed + keyword tsvector match)"),
      limit: z.number().optional().default(10),
      threshold: z.number().optional().default(0.5).describe("Minimum semantic similarity (0-1)"),
      vault: z.string().optional().describe("Filter to a specific vault: knowledge_garden, engineering-hub, gmail-work, gmail-personal, calendar-work, calendar-personal, macbook-air-archive"),
      folder: z.string().optional().describe("Folder ILIKE pattern, e.g. '1.field/projects/CRM%' or '%/meetings/%'"),
      after: z.string().optional().describe("Only chunks with created_at >= this date (YYYY-MM-DD)"),
      before: z.string().optional().describe("Only chunks with created_at <= this date (YYYY-MM-DD)"),
      include_stale: z.boolean().optional().default(false).describe("Include chunks marked stale (default: false). Use mark_chunk to flag chunks."),
      include_indexes: z.boolean().optional().default(false).describe("Include routing/index/log pages (default: false). These are navigation metadata, not answer content."),
    },
  },
  async ({ query, limit, threshold, vault, folder, after, before, include_stale, include_indexes }) => {
    try {
      const qEmb = await getEmbedding(query);
      const embStr = `[${qEmb.join(",")}]`;

      // --- FORK (hybrid-search + filters + stale + query-log, 2026-04-25) ---
      // Build dynamic WHERE; assemble parameter array in lockstep
      const conditions: string[] = [`1 - (embedding <=> $1::vector) >= $2`];
      const params: unknown[] = [embStr, threshold];
      let pIdx = 3;
      if (!include_stale) {
        conditions.push(`(metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')`);
      }
      if (!include_indexes) {
        conditions.push(ROUTING_PAGE_EXCLUSION);
      }
      if (vault) { conditions.push(`metadata->>'vault' = $${pIdx}`); params.push(vault); pIdx++; }
      if (folder) { conditions.push(`metadata->>'folder' ILIKE $${pIdx}`); params.push(folder); pIdx++; }
      if (after) { conditions.push(`created_at >= $${pIdx}::timestamptz`); params.push(after); pIdx++; }
      if (before) { conditions.push(`created_at <= $${pIdx}::timestamptz`); params.push(before); pIdx++; }
      const qTextIdx = pIdx; params.push(query); pIdx++;
      const limitIdx = pIdx; params.push(limit);

      const client = await pool.connect();
      try {
        const result = await client.queryObject<{
          id: number;
          content: string;
          metadata: Record<string, unknown>;
          similarity: number;
          keyword_score: number;
          days_old: number;
          created_at: string;
        }>(
          // Hybrid score: 55% semantic + 20% keyword (BM25-ish via ts_rank)
          // + 15% recency (RECENCY_HALF_LIFE_DAYS half-life decay, default 90) + 20% canonical boost
          `SELECT id, content, metadata, created_at,
                  1 - (embedding <=> $1::vector) AS similarity,
                  COALESCE(ts_rank(content_tsv, plainto_tsquery('english', $${qTextIdx})), 0) AS keyword_score,
                  EXTRACT(EPOCH FROM (NOW() - created_at)) / 86400 AS days_old
           FROM thoughts
           WHERE ${conditions.join(' AND ')}
           ORDER BY (
             0.55 * (1 - (embedding <=> $1::vector))
             + 0.20 * COALESCE(ts_rank(content_tsv, plainto_tsquery('english', $${qTextIdx})), 0)
             + 0.15 * EXP(-EXTRACT(EPOCH FROM (NOW() - created_at)) / (86400.0 * ${RECENCY_HALF_LIFE_DAYS}))
             + CASE WHEN metadata->>'canonical' = 'true' THEN 0.20 ELSE 0 END
           ) DESC
           LIMIT $${limitIdx}`,
          params
        );

        // Log query for failed-query analysis (Phase 8j)
        await client.queryArray(
          `INSERT INTO query_log (tool, query, filters, result_count) VALUES ($1, $2, $3::jsonb, $4)`,
          ['search_chunks', query, JSON.stringify({vault, folder, after, before, include_stale, include_indexes, limit, threshold}), result.rows.length]
        );
        // --- END FORK ---

        if (!result.rows.length) {
          return {
            content: [{ type: "text" as const, text: `No chunks found matching "${query}". (Logged. If this is a topic you should have notes on, consider writing one.)` }],
          };
        }

        const results = result.rows.map((t, i) => {
          const m = t.metadata || {};
          const ageStr = t.days_old < 1 ? "today" : t.days_old < 7 ? `${Math.round(t.days_old)}d ago` : t.days_old < 30 ? `${Math.round(t.days_old/7)}w ago` : t.days_old < 365 ? `${Math.round(t.days_old/30)}mo ago` : `${Math.round(t.days_old/365)}y ago`;
          const parts = [
            `--- Result ${i + 1} [chunk:${t.id}] (sem ${(t.similarity * 100).toFixed(0)}% · kw ${(t.keyword_score * 100).toFixed(1)} · ${ageStr}) ---`,
          ];
          if (m.canonical === 'true') parts.push(`🔵 CANONICAL — manually marked authoritative`);
          parts.push(`Captured: ${new Date(t.created_at).toLocaleDateString()}`);
          parts.push(`Type: ${m.type || "unknown"}`);
          if (m.vault) parts.push(`Vault: ${m.vault}`);
          if (m.folder) parts.push(`Folder: ${m.folder}`);
          if (m.title) parts.push(`Title: ${m.title}`);
          if (m.section) parts.push(`Section: ${m.section}`);
          if (Array.isArray(m.topics) && m.topics.length)
            parts.push(`Topics: ${(m.topics as string[]).join(", ")}`);
          if (Array.isArray(m.people) && m.people.length)
            parts.push(`People: ${(m.people as string[]).join(", ")}`);
          if (Array.isArray(m.action_items) && m.action_items.length)
            parts.push(`Actions: ${(m.action_items as string[]).join("; ")}`);
          parts.push(`\n${t.content}`);
          return parts.join("\n");
        });

        return {
          content: [
            {
              type: "text" as const,
              text: `Found ${result.rows.length} chunk(s) via hybrid score (semantic + keyword + recency). REMINDER: cite [chunk:<id>] for every claim you derive; never fabricate metadata not stated in a chunk.\n\n${results.join("\n\n")}`,
            },
          ],
        };
      } finally {
        client.release();
      }
    } catch (err: unknown) {
      return {
        content: [{ type: "text" as const, text: `Error: ${(err as Error).message}` }],
        isError: true,
      };
    }
  }
);

// --- FORK vs upstream 7239d83 (k8s-deployment/index.ts) ---
// New tool `search_summaries`: semantic search, scoped to curated-summary
// folders across all vaults. Use this FIRST for distilled knowledge; fall
// back to `search_chunks` only if summaries don't satisfy.
//
// "Summary-folder" markers (anchored to our actual vault layouts):
//   engineering hub:       wiki/*, research/*
//   KnowledgeGarden:            3.garden/**
//   macbook-air-archive: 1. GARDEN/**
//
// If vault conventions change, update the SUMMARY_FOLDER_CLAUSE below.
// --- END FORK ---
server.registerTool(
  "search_summaries",
  {
    title: "Search Summaries",
    description:
      "Hybrid search (semantic + keyword + recency) across curated, summary-level chunks only (wiki pages, research summaries, evergreen garden notes). " +
      "A 'chunk' = one piece of content (note section, etc.) — NOT a whole note. " +
      "By default excludes glossary entries and routing/index/log pages which crowd out answer content — set include_glossary/include_indexes to opt in. " +
      "Stale chunks excluded by default. Canonical chunks boosted. Optional vault/folder/after/before filters. " +
      "Use this for 'what is X' questions; for 'what's my plan for X' questions PREFER `search_chunks` (this tool returns high-level summaries, not specifics like dates/owners/percentages). " +
      "PROTOCOL: cite [chunk:<id>] for every claim derived from results. Distinguish [Retrieved] vs [Inferred]. Never fabricate metadata.",
    inputSchema: {
      query: z.string().describe("What to search for"),
      limit: z.number().optional().default(10),
      threshold: z.number().optional().default(0.4),
      // --- FORK (glossary-noise-filter, 2026-04-25) ---
      include_glossary: z.boolean().optional().default(false).describe("Include glossary/term-definition entries (default: false to avoid noise on common-word queries)"),
      // --- END FORK ---
      // --- FORK (filters + stale, 2026-04-25 Phase 8) ---
      vault: z.string().optional().describe("Filter to a specific vault: knowledge_garden, engineering-hub, gmail-work, etc."),
      folder: z.string().optional().describe("Folder ILIKE pattern, e.g. 'wiki/claude%'"),
      after: z.string().optional().describe("Only chunks created on or after YYYY-MM-DD"),
      before: z.string().optional().describe("Only chunks created on or before YYYY-MM-DD"),
      include_stale: z.boolean().optional().default(false).describe("Include chunks marked stale (default: false)"),
      include_indexes: z.boolean().optional().default(false).describe("Include routing/index/log pages (default: false)"),
      // --- END FORK ---
    },
  },
  async ({ query, limit, threshold, include_glossary, vault, folder, after, before, include_stale, include_indexes }) => {
    try {
      const qEmb = await getEmbedding(query);
      const embStr = `[${qEmb.join(",")}]`;

      // --- FORK (glossary-noise-filter, 2026-04-25) ---
      // Verified against actual chunk metadata 2026-04-25:
      //  - knowledge_garden wiki/glossary page → 16 chunks all with metadata.title='glossary' (lowercase)
      //  - Other pages with a "Glossary" sub-section → caught by section ILIKE 'Glossary%'
      //  - Any page in a folder named "glossary" → caught by folder ILIKE '%glossary%'
      const glossaryFilter = include_glossary
        ? ""
        : `AND NOT (
             metadata->>'title' ILIKE 'glossary'
             OR metadata->>'section' ILIKE 'Glossary%'
             OR metadata->>'folder' ILIKE '%glossary%'
           )`;
      // --- END FORK ---

      // --- FORK (hybrid + filters + stale + log, 2026-04-25 Phase 8) ---
      // Build dynamic conditions on top of the summary-folder + glossary filters
      const conditions: string[] = [
        `1 - (embedding <=> $1::vector) >= $2`,
        `(metadata->>'folder' IN ('wiki', 'research')
          OR metadata->>'folder' LIKE 'wiki/%'
          OR metadata->>'folder' LIKE 'research/%'
          OR metadata->>'folder' LIKE '3.garden%'
          OR metadata->>'folder' LIKE '1. GARDEN%')`,
      ];
      const params: unknown[] = [embStr, threshold];
      let pIdx = 3;
      if (!include_stale) {
        conditions.push(`(metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')`);
      }
      if (!include_indexes) {
        conditions.push(ROUTING_PAGE_EXCLUSION);
      }
      if (vault) { conditions.push(`metadata->>'vault' = $${pIdx}`); params.push(vault); pIdx++; }
      if (folder) { conditions.push(`metadata->>'folder' ILIKE $${pIdx}`); params.push(folder); pIdx++; }
      if (after) { conditions.push(`created_at >= $${pIdx}::timestamptz`); params.push(after); pIdx++; }
      if (before) { conditions.push(`created_at <= $${pIdx}::timestamptz`); params.push(before); pIdx++; }
      const qTextIdx = pIdx; params.push(query); pIdx++;
      const limitIdx = pIdx; params.push(limit);
      // --- END FORK ---

      const client = await pool.connect();
      try {
        const result = await client.queryObject<{
          id: number;
          content: string;
          metadata: Record<string, unknown>;
          similarity: number;
          keyword_score: number;
          days_old: number;
          created_at: string;
        }>(
          `SELECT id, content, metadata, created_at,
                  1 - (embedding <=> $1::vector) AS similarity,
                  COALESCE(ts_rank(content_tsv, plainto_tsquery('english', $${qTextIdx})), 0) AS keyword_score,
                  EXTRACT(EPOCH FROM (NOW() - created_at)) / 86400 AS days_old
           FROM thoughts
           WHERE ${conditions.join(' AND ')}
             ${glossaryFilter}
           ORDER BY (
             0.55 * (1 - (embedding <=> $1::vector))
             + 0.20 * COALESCE(ts_rank(content_tsv, plainto_tsquery('english', $${qTextIdx})), 0)
             + 0.15 * EXP(-EXTRACT(EPOCH FROM (NOW() - created_at)) / (86400.0 * ${RECENCY_HALF_LIFE_DAYS}))
             + CASE WHEN metadata->>'canonical' = 'true' THEN 0.20 ELSE 0 END
           ) DESC
           LIMIT $${limitIdx}`,
          params
        );

        // --- FORK: query log (Phase 8j) ---
        await client.queryArray(
          `INSERT INTO query_log (tool, query, filters, result_count) VALUES ($1, $2, $3::jsonb, $4)`,
          ['search_summaries', query, JSON.stringify({vault, folder, after, before, include_stale, include_indexes, include_glossary, limit, threshold}), result.rows.length]
        );
        // --- END FORK ---

        if (!result.rows.length) {
          return {
            content: [{
              type: "text" as const,
              text: `No curated summaries found matching "${query}". ` +
                    `Try \`search_chunks\` for raw detail (captures, full notes).`,
            }],
          };
        }

        // --- FORK: surface "don't lose" sections from matched pages ---
        // Contradictions / Risks / Gotchas / Business rules sections often
        // don't score high against a topical query, but they MUST surface
        // alongside their parent page. Second query: pull those sections
        // for the set of page titles the first query returned.
        const matchedTitles = [
          ...new Set(
            result.rows
              .map((r) => (r.metadata as Record<string, unknown> | null)?.title as string | undefined)
              .filter((t): t is string => typeof t === "string" && t.length > 0)
          ),
        ];

        const alreadyReturnedFingerprints = new Set(
          result.rows
            .map((r) => (r.metadata as Record<string, unknown> | null)?.content_fingerprint as string | undefined)
            .filter((f): f is string => !!f)
        );

        let critical: {
          content: string;
          metadata: Record<string, unknown>;
          created_at: string;
        }[] = [];

        if (matchedTitles.length) {
          const criticalResult = await client.queryObject<{
            id: number;
            content: string;
            metadata: Record<string, unknown>;
            created_at: string;
          }>(
            `SELECT id, content, metadata, created_at
             FROM thoughts
             WHERE metadata->>'title' = ANY($1::text[])
               AND (
                    metadata->>'section' ILIKE 'Contradictions%'
                 OR metadata->>'section' ILIKE 'Known risks%'
                 OR metadata->>'section' ILIKE 'Open risks%'
                 OR metadata->>'section' ILIKE 'Risks and%'
                 OR metadata->>'section' ILIKE 'Risks%'
                 OR metadata->>'section' ILIKE 'Gotchas%'
                 OR metadata->>'section' ILIKE 'Business rules%'
                 OR metadata->>'section' ILIKE 'Watch-outs%'
               )
             ORDER BY metadata->>'title', metadata->>'section'
             LIMIT 30`,
            [matchedTitles],
          );
          critical = criticalResult.rows.filter((r) => {
            const fp = (r.metadata as Record<string, unknown> | null)?.content_fingerprint as
              | string
              | undefined;
            return !fp || !alreadyReturnedFingerprints.has(fp);
          });
        }
        // --- END FORK ---

        const results = result.rows.map((t, i) => {
          const m = t.metadata || {};
          const ageStr = t.days_old < 1 ? "today" : t.days_old < 7 ? `${Math.round(t.days_old)}d ago` : t.days_old < 30 ? `${Math.round(t.days_old/7)}w ago` : t.days_old < 365 ? `${Math.round(t.days_old/30)}mo ago` : `${Math.round(t.days_old/365)}y ago`;
          const parts = [
            `--- Summary ${i + 1} [chunk:${t.id}] (sem ${(t.similarity * 100).toFixed(0)}% · kw ${(t.keyword_score * 100).toFixed(1)} · ${ageStr}) ---`,
          ];
          if (m.canonical === 'true') parts.push(`🔵 CANONICAL`);
          parts.push(`Source: ${m.vault || m.source || "?"} / ${m.folder || "?"}`);
          parts.push(`Captured: ${new Date(t.created_at).toLocaleDateString()}`);
          if (Array.isArray(m.topics) && m.topics.length)
            parts.push(`Topics: ${(m.topics as string[]).join(", ")}`);
          if (m.title) parts.push(`Title: ${m.title}`);
          if (m.section) parts.push(`Section: ${m.section}`);
          parts.push(`\n${t.content}`);
          return parts.join("\n");
        });

        // --- FORK: format critical sections as a trailing block ---
        let criticalBlock = "";
        if (critical.length) {
          const criticalFormatted = critical.map((t) => {
            const m = t.metadata || {};
            const parts = [
              `--- [chunk:${t.id}] From "${m.title}" / ${m.section} (surfaced because the page matched) ---`,
            ];
            parts.push(t.content);
            return parts.join("\n");
          });
          criticalBlock = `\n\n=== DON'T-LOSE SECTIONS from matched pages ===\n\n` +
                          criticalFormatted.join("\n\n");
        }
        // --- END FORK ---

        return {
          content: [{
            type: "text" as const,
            text: `Found ${result.rows.length} summary result(s):\n\n` +
                  `${results.join("\n\n")}` +
                  `${criticalBlock}\n\n` +
                  `(If you need deeper detail or context not in a curated summary, ` +
                  `call \`search_chunks\` with the same query.) ` +
                  `REMINDER: cite [chunk:<id>] for every claim; never fabricate metadata.`,
          }],
        };
      } finally {
        client.release();
      }
    } catch (err: unknown) {
      return {
        content: [{ type: "text" as const, text: `Error: ${(err as Error).message}` }],
        isError: true,
      };
    }
  }
);
// --- END FORK (search_summaries) ---

// Tool 2: List Recent (replaces supabase query builder with raw SQL)
server.registerTool(
  "list_chunks",
  {
    title: "List Recent Chunks",
    description:
      "List recently captured chunks (note sections, iOS captures, etc. — NOT whole notes) with optional filters by type, topic, person, or time range. " +
      "PROTOCOL: cite [chunk:<id>] for every claim derived. Distinguish [Retrieved] vs [Inferred]. Never fabricate metadata.",
    inputSchema: {
      limit: z.number().optional().default(10),
      type: z.string().optional().describe("Filter by type: observation, task, idea, reference, person_note"),
      topic: z.string().optional().describe("Filter by topic tag"),
      person: z.string().optional().describe("Filter by person mentioned"),
      days: z.number().int().positive().optional().describe("Only chunks from the last N days"),
      // --- FORK (filters + stale, 2026-04-25 Phase 8) ---
      vault: z.string().optional().describe("Filter to a specific vault: knowledge_garden, engineering-hub, gmail-work, etc."),
      folder: z.string().optional().describe("Folder ILIKE pattern, e.g. '1.field/projects/CRM%'"),
      after: z.string().optional().describe("Only chunks created on or after YYYY-MM-DD"),
      before: z.string().optional().describe("Only chunks created on or before YYYY-MM-DD"),
      include_stale: z.boolean().optional().default(false).describe("Include chunks marked stale (default: false)"),
      // --- END FORK ---
    },
  },
  async ({ limit, type, topic, person, days, vault, folder, after, before, include_stale }) => {
    try {
      const conditions: string[] = [];
      const params: unknown[] = [];
      let paramIdx = 1;

      if (type) {
        conditions.push(`metadata->>'type' = $${paramIdx}`);
        params.push(type);
        paramIdx++;
      }
      if (topic) {
        conditions.push(`metadata->'topics' ? $${paramIdx}`);
        params.push(topic);
        paramIdx++;
      }
      if (person) {
        conditions.push(`metadata->'people' ? $${paramIdx}`);
        params.push(person);
        paramIdx++;
      }
      if (days) {
        const safeDays = Math.floor(Math.max(1, Number(days)));
        conditions.push(`created_at >= NOW() - INTERVAL '${safeDays} days'`);
      }
      // --- FORK (filters + stale, Phase 8) ---
      if (!include_stale) {
        conditions.push(`(metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')`);
      }
      if (vault) { conditions.push(`metadata->>'vault' = $${paramIdx}`); params.push(vault); paramIdx++; }
      if (folder) { conditions.push(`metadata->>'folder' ILIKE $${paramIdx}`); params.push(folder); paramIdx++; }
      if (after) { conditions.push(`created_at >= $${paramIdx}::timestamptz`); params.push(after); paramIdx++; }
      if (before) { conditions.push(`created_at <= $${paramIdx}::timestamptz`); params.push(before); paramIdx++; }
      // --- END FORK ---

      const whereClause = conditions.length ? `WHERE ${conditions.join(" AND ")}` : "";

      const client = await pool.connect();
      try {
        const result = await client.queryObject<{
          id: number;
          content: string;
          metadata: Record<string, unknown>;
          created_at: string;
        }>(
          `SELECT id, content, metadata, created_at
           FROM thoughts
           ${whereClause}
           ORDER BY created_at DESC
           LIMIT $${paramIdx}`,
          [...params, limit]
        );

        // --- FORK: query log (Phase 8j) ---
        await client.queryArray(
          `INSERT INTO query_log (tool, query, filters, result_count) VALUES ($1, NULL, $2::jsonb, $3)`,
          ['list_chunks', JSON.stringify({type, topic, person, days, vault, folder, after, before, include_stale, limit}), result.rows.length]
        );
        // --- END FORK ---

        if (!result.rows.length) {
          return { content: [{ type: "text" as const, text: "No chunks found." }] };
        }

        const results = result.rows.map((t, i) => {
          const m = t.metadata || {};
          const tags = Array.isArray(m.topics) ? (m.topics as string[]).join(", ") : "";
          return `${i + 1}. [chunk:${t.id}] [${new Date(t.created_at).toLocaleDateString()}] (${m.type || "??"}${tags ? " - " + tags : ""})\n   ${t.content}`;
        });

        return {
          content: [
            {
              type: "text" as const,
              text: `${result.rows.length} recent chunk(s). REMINDER: cite [chunk:<id>] for every claim; never fabricate metadata.\n\n${results.join("\n\n")}`,
            },
          ],
        };
      } finally {
        client.release();
      }
    } catch (err: unknown) {
      return {
        content: [{ type: "text" as const, text: `Error: ${(err as Error).message}` }],
        isError: true,
      };
    }
  }
);

// Tool 3: Stats (replaces supabase queries with raw SQL)
server.registerTool(
  "chunk_stats",
  {
    title: "Chunk Statistics",
    description: "Get a summary of all indexed chunks (note sections + iOS captures): totals, types, top topics, people. Returns aggregate counts only — no chunk-level claims to cite.",
    inputSchema: {},
  },
  async () => {
    try {
      const client = await pool.connect();
      try {
        // SQL-side aggregation — no full-table fetch into JS.
        const summaryResult = await client.queryObject<{
          count: number;
          min_created: string | null;
          max_created: string | null;
        }>(
          "SELECT COUNT(*)::int AS count, MIN(created_at) AS min_created, MAX(created_at) AS max_created FROM thoughts"
        );

        const typeResult = await client.queryObject<{ type: string; count: number }>(
          "SELECT COALESCE(metadata->>'type', 'unknown') AS type, COUNT(*)::int AS count FROM thoughts GROUP BY 1 ORDER BY 2 DESC"
        );

        const topicResult = await client.queryObject<{ topic: string; count: number }>(
          "SELECT jsonb_array_elements_text(metadata->'topics') AS topic, COUNT(*)::int AS count FROM thoughts WHERE metadata->'topics' IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 20"
        );

        const personResult = await client.queryObject<{ person: string; count: number }>(
          "SELECT jsonb_array_elements_text(metadata->'people') AS person, COUNT(*)::int AS count FROM thoughts WHERE metadata->'people' IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 20"
        );

        const summary = summaryResult.rows[0];
        const count = summary?.count || 0;

        const lines: string[] = [
          `Total chunks: ${count}`,
          `Date range: ${
            summary?.min_created && summary?.max_created
              ? new Date(summary.min_created).toLocaleDateString() +
                " -> " +
                new Date(summary.max_created).toLocaleDateString()
              : "N/A"
          }`,
          "",
          "Types:",
          ...typeResult.rows.map((r) => `  ${r.type}: ${r.count}`),
        ];

        if (topicResult.rows.length) {
          lines.push("", "Top topics:");
          for (const r of topicResult.rows) lines.push(`  ${r.topic}: ${r.count}`);
        }

        if (personResult.rows.length) {
          lines.push("", "People mentioned:");
          for (const r of personResult.rows) lines.push(`  ${r.person}: ${r.count}`);
        }

        return { content: [{ type: "text" as const, text: lines.join("\n") }] };
      } finally {
        client.release();
      }
    } catch (err: unknown) {
      return {
        content: [{ type: "text" as const, text: `Error: ${(err as Error).message}` }],
        isError: true,
      };
    }
  }
);

// Tool 4: Capture Thought (replaces supabase insert with raw SQL)
server.registerTool(
  "capture_thought",
  {
    title: "Capture Thought",
    description:
      "Write a new chunk to Open Brain (Mohan's persistent memory). Generates an embedding and " +
      "auto-extracts metadata (type, topics, people, action_items) — you do NOT pass those. " +
      "CALL THIS when Mohan states a decision, fact, preference, or learning worth recalling in a " +
      "future cleared session (every session loses context; Open Brain does not). Do NOT capture " +
      "transient chit-chat, anything already saved in a note, or secrets (credentials are auto-rejected). " +
      "Returns a confirmation line with the extracted type + topics + people + action_items, so you " +
      "can verify the auto-extraction before relying on it.",
    inputSchema: {
      content: z.string().describe("The thought to capture"),
    },
  },
  async ({ content }) => {
    const SECRET_RE = /(?:sk-[a-zA-Z0-9]{20,}|xoxb-[a-zA-Z0-9-]+|AKIA[0-9A-Z]{16}|ghp_[a-zA-Z0-9]{36}|(?:api[_-]?key|password|secret|token)\s*[=:]\s*[^\s]{8,})/i;
    if (SECRET_RE.test(content)) {
      return {
        content: [{ type: "text" as const, text: "Capture rejected: content appears to contain a secret or credential. Redact and retry." }],
        isError: true,
      };
    }
    try {
      const [embedding, metadata] = await Promise.all([
        getEmbedding(content),
        extractMetadata(content),
      ]);

      const embStr = `[${embedding.join(",")}]`;
      const meta = { ...metadata, source: "mcp" };

      const client = await pool.connect();
      try {
        await client.queryObject(
          `INSERT INTO thoughts (content, embedding, metadata)
           VALUES ($1, $2::vector, $3::jsonb)`,
          [content, embStr, JSON.stringify(meta)]
        );
      } finally {
        client.release();
      }

      let confirmation = `Captured as ${meta.type || "thought"}`;
      if (Array.isArray(meta.topics) && meta.topics.length)
        confirmation += ` -- ${(meta.topics as string[]).join(", ")}`;
      if (Array.isArray(meta.people) && meta.people.length)
        confirmation += ` | People: ${(meta.people as string[]).join(", ")}`;
      if (Array.isArray(meta.action_items) && meta.action_items.length)
        confirmation += ` | Actions: ${(meta.action_items as string[]).join("; ")}`;

      return {
        content: [{ type: "text" as const, text: confirmation }],
      };
    } catch (err: unknown) {
      return {
        content: [{ type: "text" as const, text: `Error: ${(err as Error).message}` }],
        isError: true,
      };
    }
  }
);

// --- FORK (mark_chunk + failed_queries, Phase 8 — 2026-04-25) ---

// Tool 5: Mark a chunk stale or canonical
//
// stale=true → excluded from default search/list (opt-in via include_stale)
// canonical=true → +0.20 boost in hybrid search ranking
// Both flags live in metadata jsonb (no schema change needed)
server.registerTool(
  "mark_chunk",
  {
    title: "Mark Chunk (stale / canonical)",
    description:
      "Tag a chunk with stale=true (exclude from search) or canonical=true (boost in ranking). " +
      "Use stale when content is outdated or superseded. Use canonical to elevate a chunk as the authoritative answer for its topic. " +
      "Pass action='clear' to remove both flags. Returns the updated metadata snapshot for confirmation.",
    inputSchema: {
      chunk_id: z.number().describe("The chunk_id to mark (from any [chunk:N] citation)"),
      action: z.enum(["stale", "canonical", "clear"]).describe("stale=mark outdated, canonical=mark authoritative, clear=remove both flags"),
    },
  },
  async ({ chunk_id, action }) => {
    try {
      const client = await pool.connect();
      try {
        let updateExpr: string;
        if (action === "stale") {
          // Set stale=true, clear canonical
          updateExpr = `metadata = (metadata - 'canonical') || '{"stale":"true"}'::jsonb`;
        } else if (action === "canonical") {
          // Set canonical=true, clear stale
          updateExpr = `metadata = (metadata - 'stale') || '{"canonical":"true"}'::jsonb`;
        } else {
          // Clear both flags
          updateExpr = `metadata = metadata - 'stale' - 'canonical'`;
        }

        const result = await client.queryObject<{
          id: number;
          metadata: Record<string, unknown>;
          content: string;
        }>(
          `UPDATE thoughts SET ${updateExpr} WHERE id = $1 RETURNING id, metadata, LEFT(content, 100) AS content`,
          [chunk_id]
        );

        if (!result.rows.length) {
          return { content: [{ type: "text" as const, text: `chunk:${chunk_id} not found.` }], isError: true };
        }

        const r = result.rows[0];
        const stale = r.metadata.stale === "true" ? "✅ STALE" : "—";
        const canon = r.metadata.canonical === "true" ? "✅ CANONICAL" : "—";

        return {
          content: [{
            type: "text" as const,
            text: `Marked [chunk:${r.id}]: stale=${stale} canonical=${canon}\n\nPreview: ${r.content}...\n\nFlags now in metadata. Effective on next search.`,
          }],
        };
      } finally {
        client.release();
      }
    } catch (err: unknown) {
      return {
        content: [{ type: "text" as const, text: `Error: ${(err as Error).message}` }],
        isError: true,
      };
    }
  }
);

// Tool 6: Failed queries — surface gaps in the corpus
//
// Returns recent searches that returned 0 results. Useful for "what topics
// have I been asking about but have no notes on?" → suggests notes to write.
server.registerTool(
  "failed_queries",
  {
    title: "Failed Queries (gap detection)",
    description:
      "List recent searches that returned 0 results. Surfaces topics Mohan asked about but has no chunks on — i.e., gaps in the corpus that should be filled by writing a note. " +
      "Use this to suggest 'you've searched for X N times in the last 7 days and have nothing on it — should you write a note?'.",
    inputSchema: {
      days: z.number().int().positive().optional().default(7).describe("Look back N days (default 7)"),
      limit: z.number().optional().default(20).describe("Max queries to return"),
    },
  },
  async ({ days, limit }) => {
    try {
      const safeDays = Math.floor(Math.max(1, Number(days)));
      const client = await pool.connect();
      try {
        const result = await client.queryObject<{
          query: string;
          tool: string;
          times_asked: number;
          last_asked: string;
        }>(
          `SELECT query, tool, COUNT(*)::int AS times_asked, MAX(ran_at) AS last_asked
           FROM query_log
           WHERE result_count = 0
             AND query IS NOT NULL
             AND ran_at >= NOW() - INTERVAL '${safeDays} days'
           GROUP BY query, tool
           ORDER BY times_asked DESC, last_asked DESC
           LIMIT $1`,
          [limit]
        );

        if (!result.rows.length) {
          return {
            content: [{ type: "text" as const, text: `No zero-result queries in the last ${days} days. Either coverage is great, or no one's been searching.` }],
          };
        }

        const lines = result.rows.map((r, i) =>
          `${i + 1}. "${r.query}" — asked ${r.times_asked}× via ${r.tool} · last: ${new Date(r.last_asked).toLocaleString()}`
        );

        return {
          content: [{
            type: "text" as const,
            text: `Found ${result.rows.length} unique zero-result queries in last ${days} days. These are gaps — topics Mohan searched but has no chunks on. Consider writing notes:\n\n${lines.join("\n")}`,
          }],
        };
      } finally {
        client.release();
      }
    } catch (err: unknown) {
      return {
        content: [{ type: "text" as const, text: `Error: ${(err as Error).message}` }],
        isError: true,
      };
    }
  }
);

// Tool 8 (FORK 004 C405): trace_page — the PATH function. A wiki page's machine
// revision trail: every chunk ever indexed for a note_path, active AND stale,
// newest first. Complements the on-page ## Path ledger (the durable artifact);
// this is the forensic view of how OB saw the page evolve (superseded_source_revision,
// topic_compacted, orphaned_source_note). Read-only.
server.registerTool(
  "trace_page",
  {
    title: "Trace Page (revision trail)",
    description:
      "Machine revision trail for one wiki page: all chunks (active + stale) for a note_path, newest first, with created_at and stale_reason. " +
      "Use when the user asks how a page evolved / what changed / the path from t0 to now. For current state, read the page (or search_chunks) instead.",
    inputSchema: {
      note_path: z.string().min(2).describe("Vault-relative note path or distinctive fragment, e.g. 'wiki/open-brain.md'"),
      vault: z.string().optional().describe("Optional vault filter: knowledge_garden | engineering-hub | ..."),
      limit: z.number().int().positive().optional().default(50).describe("Max chunks (default 50)"),
    },
  },
  async ({ note_path, vault, limit }) => {
    try {
      const client = await pool.connect();
      try {
        // 004 C405 fix (adversarial finding, specs/004 §9.6): match EXACT note_path
        // first — a substring ILIKE fuses distinct pages (wiki/foo.md, wiki/foobar.md,
        // docs/foo-old.md) into one "trail" the reader can't disambiguate. Fall back to
        // substring only when the exact path yields nothing (fragment convenience), and
        // ALWAYS carry note_path per row so a fused multi-page result is legible, not silent.
        const runQuery = (exact: boolean) =>
          client.queryObject<{
            id: number;
            created_at: string;
            note_path: string;
            stale: string | null;
            reason: string | null;
            section: string | null;
            head: string;
          }>(
            `SELECT id, created_at,
                    metadata->>'note_path' AS note_path,
                    metadata->>'stale' AS stale,
                    metadata->>'stale_reason' AS reason,
                    metadata->>'section' AS section,
                    LEFT(content, 120) AS head
             FROM thoughts
             WHERE metadata->>'note_path' ${exact ? "= $1" : "ILIKE '%' || $1 || '%'"}
               AND ($2::text IS NULL OR metadata->>'vault' = $2)
             ORDER BY created_at DESC
             LIMIT $3`,
            [note_path, vault ?? null, limit]
          );
        let result = await runQuery(true);
        let matchMode: "exact" | "fragment" = "exact";
        if (!result.rows.length) {
          result = await runQuery(false);
          matchMode = "fragment";
        }
        if (!result.rows.length) {
          return {
            content: [{ type: "text" as const, text: `No chunks found for note_path "${note_path}"${vault ? ` in vault ${vault}` : ""} (tried exact then fragment). Check the path (vault-relative) or drop the vault filter.` }],
          };
        }
        // How many distinct pages did this match? Fragment matches can span pages;
        // surface that count so the reader never mistakes a fused view for one page's history.
        const distinctPaths = new Set(result.rows.map((r) => r.note_path));
        const lines = result.rows.map((r) => {
          const state = r.stale === "true" ? `stale(${r.reason ?? "?"})` : "ACTIVE";
          const sect = r.section ? ` · §${r.section}` : "";
          return `[chunk:${r.id}] ${new Date(r.created_at).toISOString().slice(0, 16)} · ${state} · ${r.note_path}${sect} · ${r.head.replace(/\n/g, " ")}`;
        });
        const header = matchMode === "exact"
          ? `Revision trail for "${note_path}" (${result.rows.length} chunks, newest first).`
          : `Fragment "${note_path}" matched ${distinctPaths.size} distinct page(s), ${result.rows.length} chunks total (newest first). ` +
            (distinctPaths.size > 1 ? `⚠ This is NOT one page's history — each row shows its own note_path; pass an exact path for a single-page trail.` : `Only one page matched; treat as that page's trail.`);
        return {
          content: [{
            type: "text" as const,
            text: `${header} ACTIVE = current index; stale(reason) = superseded history:\n\n${lines.join("\n")}`,
          }],
        };
      } finally {
        client.release();
      }
    } catch (err: unknown) {
      return {
        content: [{ type: "text" as const, text: `Error: ${(err as Error).message}` }],
        isError: true,
      };
    }
  }
);
// --- END FORK (mark_chunk + failed_queries + trace_page) ---

// --- Hono App with Auth Check ---

// FORK spec 001 T-107: timing-safe key comparison. Hashing both sides first
// makes input length/content uncorrelated with comparison time; the XOR loop
// over fixed-length digests never short-circuits.
const keyEncoder = new TextEncoder();
async function timingSafeKeyMatch(provided: string, expected: string): Promise<boolean> {
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", keyEncoder.encode(provided)),
    crypto.subtle.digest("SHA-256", keyEncoder.encode(expected)),
  ]);
  const av = new Uint8Array(a);
  const bv = new Uint8Array(b);
  let diff = 0;
  for (let i = 0; i < av.length; i++) diff |= av[i] ^ bv[i];
  return diff === 0;
}

const app = new Hono();

// C-3 fix: connect the MCP server to a single StreamableHTTPTransport ONCE at
// startup, not per-request. @hono/mcp@0.1.1 StreamableHTTPTransport.start() is a
// no-op that throws on second call ("Transport already started"); connections are
// managed per-request inside handleRequest(ctx) via per-request streamId maps. The
// previous per-request `new StreamableHTTPTransport()` + `server.connect()` double-
// registered listeners on the singleton McpServer under any concurrency (race).
const transport = new StreamableHTTPTransport();
await server.connect(transport);

app.all("*", async (c) => {
  // FORK spec 001 T-107: header-only auth — the ?key= query branch leaked the
  // key into proxy access logs and client URL history. Verified unused before
  // removal (nginx window + iOS Shortcut confirmed header auth, 2026-06-10).
  const provided = c.req.header("x-brain-key");
  if (!provided || !(await timingSafeKeyMatch(provided, MCP_ACCESS_KEY))) {
    return c.json({ error: "Invalid or missing access key" }, 401);
  }

  // FORK spec 001 T-108: deploy-verify endpoint (authed — the SHA identifies
  // a private repo state, no reason to serve it anonymously).
  if (c.req.method === "GET" && new URL(c.req.url).pathname === "/healthz") {
    return c.json({ ok: true, build: BUILD_SHA });
  }

  return transport.handleRequest(c);
});

setInterval(async () => {
  try {
    const c = await pool.connect();
    try { await c.queryArray(`DELETE FROM query_log WHERE ran_at < NOW() - INTERVAL '30 days'`); }
    finally { c.release(); }
  } catch { /* non-critical */ }
}, 3600_000);

Deno.serve({ port: parseInt(Deno.env.get("PORT") || "8000", 10) }, app.fetch);
