import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "sync"))
from hybrid_ranker import MemoryChunk, format_cited_results, rank_chunks  # noqa: E402


class HybridRankerTests(unittest.TestCase):
    def setUp(self):
        self.chunks = [
            MemoryChunk(101, "eng", "wiki/search.md", "Hybrid Formula", "Combines pgvector cosine similarity with BM25 ts_rank and recency decay.", age_days=3, canonical=True),
            MemoryChunk(102, "eng", "wiki/old.md", "Old Search", "Combines pgvector cosine similarity with legacy settings.", age_days=180, stale=True),
            MemoryChunk(103, "eng", "wiki/index.md", "Index", "Navigation links for search pages.", age_days=1, is_index=True),
            MemoryChunk(104, "ops", "notes/sla.md", "SLA Rules", "First response threshold is 15 minutes.", age_days=5),
        ]

    def test_excludes_stale_and_index_by_default(self):
        res = rank_chunks("pgvector cosine similarity", self.chunks, mode="weighted")
        ids = [c.chunk_id for c, *_ in res]
        self.assertIn(101, ids)
        self.assertNotIn(102, ids)
        self.assertNotIn(103, ids)

    def test_rrf_mode_ranks_relevant_chunk_first_and_formats_citations(self):
        res = rank_chunks("BM25 ts_rank pgvector", self.chunks, mode="rrf")
        self.assertEqual(res[0][0].chunk_id, 101)
        rendered = format_cited_results(res)
        self.assertIn("[chunk:101]", rendered)
        self.assertIn("[CANONICAL]", rendered)

    def test_offline_cli_demo_runs_zero_config(self):
        proc = subprocess.run(
            [sys.executable, str(REPO / "bin" / "ob-demo.py"), str(REPO / "sample-vault"), "hybrid search", "--mode", "rrf"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("[chunk:", proc.stdout)
