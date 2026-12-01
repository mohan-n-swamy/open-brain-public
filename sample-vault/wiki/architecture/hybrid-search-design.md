---
date: 2026-12-01
type: note
canonical: true
tags: [architecture, search, pgvector]
---

# Hybrid Search Ranking Formula

Retrieval combines dense cosine similarity, PostgreSQL English tsvector keyword rank, exponential recency decay, and an explicit canonical boost:

`score = 0.55 * semantic + 0.20 * ts_rank + 0.15 * exp(-age_days / 90) + 0.20 * canonical`

## Citation Contract

Every claim derived from a retrieved chunk must cite `[chunk:<id>]`. Superseded note revisions are marked `stale=true` rather than deleted, preserving historical auditability via `include_stale=true`.
