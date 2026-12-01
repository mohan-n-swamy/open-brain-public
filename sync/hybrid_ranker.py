#!/usr/bin/env python3
"""hybrid_ranker.py — Reference Weighted-Hybrid and Reciprocal Rank Fusion (RRF) scorer
with temporal validity decay, canonical boosting, stale filtering, and [chunk:ID] formatting.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class MemoryChunk:
    chunk_id: int
    vault: str
    note_path: str
    section: str
    content: str
    age_days: float = 0.0
    canonical: bool = False
    stale: bool = False
    is_index: bool = False
    tags: tuple[str, ...] = field(default_factory=tuple)


def tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_]{2,}", text.lower())


def lexical_bm25_proxy(query: str, content: str) -> float:
    q_terms = tokenize(query)
    if not q_terms:
        return 0.0
    c_terms = tokenize(content)
    if not c_terms:
        return 0.0
    freq = {}
    for t in c_terms:
        freq[t] = freq.get(t, 0) + 1
    k1, b, avgdl = 1.5, 0.75, 120.0
    dl = float(len(c_terms))
    raw = 0.0
    for qt in set(q_terms):
        tf = freq.get(qt, 0)
        if tf > 0:
            raw += (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / avgdl)))
    return min(1.0, raw / max(1.0, len(set(q_terms)) * 1.6))


def char_ngram_cosine(a: str, b: str, n: int = 3) -> float:
    """Deterministic offline semantic-similarity proxy when no embedding server is running."""
    sa, sb = a.lower(), b.lower()
    if len(sa) < n or len(sb) < n:
        return 0.0
    va: dict[str, int] = {}
    vb: dict[str, int] = {}
    for i in range(len(sa) - n + 1):
        g = sa[i : i + n]
        va[g] = va.get(g, 0) + 1
    for i in range(len(sb) - n + 1):
        g = sb[i : i + n]
        vb[g] = vb.get(g, 0) + 1
    dot = sum(cnt * vb.get(g, 0) for g, cnt in va.items())
    na = math.sqrt(sum(c * c for c in va.values()))
    nb = math.sqrt(sum(c * c for c in vb.values()))
    return dot / (na * nb) if na and nb else 0.0


def weighted_hybrid_score(semantic: float, bm25: float, age_days: float, canonical: bool) -> float:
    recency = math.exp(-max(0.0, age_days) / 90.0)
    canon_bonus = 0.20 if canonical else 0.0
    return (0.55 * semantic) + (0.20 * bm25) + (0.15 * recency) + canon_bonus


def rank_chunks(
    query: str,
    chunks: list[MemoryChunk],
    mode: str = "weighted",
    include_stale: bool = False,
    include_indexes: bool = False,
    vault: str | None = None,
    limit: int = 5,
    rrf_k: int = 60,
) -> list[tuple[MemoryChunk, float, float, float]]:
    eligible = [
        c for c in chunks
        if (include_stale or not c.stale)
        and (include_indexes or not c.is_index)
        and (vault is None or c.vault == vault)
    ]
    if not eligible:
        return []

    sem_scores = {c.chunk_id: char_ngram_cosine(query, f"{c.section} {c.content}") for c in eligible}
    kw_scores = {c.chunk_id: lexical_bm25_proxy(query, f"{c.section} {c.content}") for c in eligible}

    if mode == "rrf":
        sem_order = sorted(eligible, key=lambda c: sem_scores[c.chunk_id], reverse=True)
        kw_order = sorted(eligible, key=lambda c: kw_scores[c.chunk_id], reverse=True)
        sem_rank = {c.chunk_id: idx + 1 for idx, c in enumerate(sem_order)}
        kw_rank = {c.chunk_id: idx + 1 for idx, c in enumerate(kw_order)}
        scored = []
        for c in eligible:
            rrf = (1.0 / (rrf_k + sem_rank[c.chunk_id])) + (1.0 / (rrf_k + kw_rank[c.chunk_id]))
            if c.canonical:
                rrf += 0.005
            scored.append((c, rrf, sem_scores[c.chunk_id], kw_scores[c.chunk_id]))
    else:
        scored = [
            (
                c,
                weighted_hybrid_score(sem_scores[c.chunk_id], kw_scores[c.chunk_id], c.age_days, c.canonical),
                sem_scores[c.chunk_id],
                kw_scores[c.chunk_id],
            )
            for c in eligible
        ]

    scored.sort(key=lambda row: row[1], reverse=True)
    return scored[:limit]


def format_cited_results(results: list[tuple[MemoryChunk, float, float, float]]) -> str:
    if not results:
        return "Found 0 chunk(s). Log recorded in failed_queries."
    lines = [
        f"Found {len(results)} chunk(s). REMINDER: cite [chunk:<id>] for every derived claim.",
        "",
    ]
    for idx, (c, score, sem, kw) in enumerate(results, 1):
        canon = " [CANONICAL]" if c.canonical else ""
        lines.append(
            f"--- Result {idx} [chunk:{c.chunk_id}]{canon} (score {score:.3f} · sem {sem*100:.0f}% · kw {kw*100:.0f}% · {int(c.age_days)}d ago) ---"
        )
        lines.append(f"Vault: {c.vault} | Note: {c.note_path} > {c.section}")
        lines.append(c.content.strip())
        lines.append("")
    return "\n".join(lines)
