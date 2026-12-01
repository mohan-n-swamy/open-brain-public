# Attributions & License Notes

- Original orchestration, hybrid search ranking (`search_chunks`, `search_summaries`, `mark_chunk`, `failed_queries`), `sync/hybrid_ranker.py` (Weighted + RRF), `bin/ob-demo.py`, timing-safe `x-brain-key` header auth, revision supersession, orphan circuit-breakers, capture-closure CLI, `mcp/vault_save_mcp.py`, and test suite are released under the **MIT License** (see `LICENSE`).
- Files under `vendor/k8s-deployment/` and `vendor/obsidian-vault-import/` adapt community recipes from [NateBJones-Projects/OB1](https://github.com/NateBJones-Projects/OB1) (@velo and @snapsynapse, upstream FSL-1.1-MIT); see `vendor/*/UPSTREAM.md` for exact divergence logs.
