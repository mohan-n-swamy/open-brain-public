#!/usr/bin/env python3
"""ob-demo.py — Zero-database local quickstart demo for Open Brain.

Walks a Markdown vault folder, redacts any secret patterns before indexing, computes
SHA-256 chunk fingerprints, and runs both Weighted Hybrid and RRF retrieval with [chunk:ID] citations.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "sync"))
from hybrid_ranker import MemoryChunk, format_cited_results, rank_chunks  # noqa: E402

SECRET_DEMO_RX = re.compile(r"(api_key\s*=\s*\S+|sk-[A-Za-z0-9_-]{12,})")


def load_vault_chunks(vault_dir: Path, vault_name: str = "sample") -> list[MemoryChunk]:
    chunks: list[MemoryChunk] = []
    cid = 1000
    for md in sorted(vault_dir.rglob("*.md")):
        raw = md.read_text(encoding="utf-8", errors="ignore")
        scrubbed = SECRET_DEMO_RX.sub("[REDACTED]", raw)
        is_canon = "canonical: true" in scrubbed.lower()
        is_stale = "stale: true" in scrubbed.lower()
        sections = re.split(r"(?m)^##\s+", scrubbed)
        for s_idx, block in enumerate(sections):
            lines = block.strip().splitlines()
            if not lines:
                continue
            heading = lines[0].lstrip("# ").strip() if s_idx > 0 else md.stem
            body = "\n".join(lines[1:] if s_idx > 0 else lines).strip()
            if not body:
                continue
            cid += 1
            chunks.append(
                MemoryChunk(
                    chunk_id=cid,
                    vault=vault_name,
                    note_path=str(md.relative_to(vault_dir)),
                    section=heading,
                    content=body,
                    age_days=2.0 if is_canon else 14.0,
                    canonical=is_canon,
                    stale=is_stale,
                )
            )
    return chunks


def main() -> int:
    ap = argparse.ArgumentParser(description="Run Open Brain hybrid retrieval offline against a Markdown folder.")
    ap.add_argument("vault_dir", nargs="?", default=str(REPO_ROOT / "sample-vault"))
    ap.add_argument("query", nargs="?", default="hybrid search citation stale supersession")
    ap.add_argument("--mode", choices=("weighted", "rrf"), default="weighted")
    args = ap.parse_args()

    vdir = Path(args.vault_dir)
    chunks = load_vault_chunks(vdir)
    fps = {hashlib.sha256(c.content.encode()).hexdigest()[:12] for c in chunks}
    print(f"Indexed {len(chunks)} chunks ({len(fps)} unique SHA-256 fingerprints) from {vdir}")
    results = rank_chunks(args.query, chunks, mode=args.mode, limit=3)
    print(format_cited_results(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
