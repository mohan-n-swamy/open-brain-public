# Plan: Capture Closure Loop

**Spec**: ./spec.md
**Status**: implemented; two-disposition canary verified 2026-07-14

## Technical Context

- Language/version: Python 3.12+ local worker; existing TypeScript MCP remains unchanged for first canary.
- Dependencies: Python standard library for core; existing PostgreSQL adapter only at repository boundary.
- Storage: append-safe local receipt JSONL plus full-content pending spool; wiki machine-owned marker blocks.
- Testing framework: repository `unittest` suite.
- Target platform: macOS launchd worker with KnowledgeGarden and engineering-hub vault access.
- Performance/constraints: five-item default breaker; no external LLM; preserve one-way Obsidian-to-OB importer contract.

## Decisions most likely to change

1. **Receipt store:** first canary uses a vault-independent local JSONL ledger with atomic rewrite/index; production may promote receipts into Postgres metadata after API review.
2. **Landing surface:** dedicated `## Captured updates` machine block, not canonical prose and not the five-entry `## Latest` card; a later distiller may promote it.
3. **Routing:** explicit exact target only for v1. Registry/LLM suggestions remain review-only until SC-012.
4. **Original row lifecycle:** preserve MCP provenance and `note_path`; do not stale automatically in v1.
5. **Backlog:** no bulk replay. Operator-selected five-item canary only.

## Approach

### Part A — closure core

- **FUNCTION:** model pending/landed/ephemeral using verified receipts; provide pure rendering, validation, idempotency, and recovery logic.
- **BOUNDARY:** owns `sync/capture_closure.py` and `tests/test_capture_closure.py`; must not touch MCP server, importer, launchd, or live vault.
- **PLACEMENT:** repository `sync/` module plus unit tests.

### Part B — operator command

- **FUNCTION:** expose `list`, `land`, and `close --ephemeral` using exact vault/page arguments and dry-run defaults.
- **BOUNDARY:** owns `sync/capture-closure-cli.py`; must not guess routes or modify original `note_path`.
- **PLACEMENT:** repository `sync/`, installed later through an explicit installer.

### Part C — corrected guard and review spool

- **FUNCTION:** compute pending from active MCP captures minus receipts; preserve full content locally; make failures visible.
- **BOUNDARY:** owns repository worker adapter and health output; must not overwrite human review state or silently empty the last good spool.
- **PLACEMENT:** `sync/` plus focused tests.

### Part D — canary install

- **FUNCTION:** install versioned scripts into the local rig, land one selected durable capture, close one selected ephemeral capture, verify receipts and rerun idempotency.
- **BOUNDARY:** live files only after A-C and adversarial gates pass; maximum two capture dispositions.
- **PLACEMENT:** explicit install command; no new launchd schedule in v1.

## Coupling Map

| State | Set by | Read by | Breakage if wrong |
|---|---|---|---|
| MCP `note_path` | Obsidian importer | revision supersession, trace | falsified provenance; bad trace/supersession |
| closure receipt | capture closure command | pending guard, review spool | capture reappears or closes falsely |
| wiki capture marker | landing command | human/distiller, reconstruction | loss, duplicate, canonical pollution |
| receipt fingerprint | landing readback | retry/recovery | duplicate entry or false success |
| pending spool | guard | operator review | invisible backlog or destructive emptying |

## Source Structure

```text
sync/capture_closure.py
sync/capture-closure-cli.py
tests/test_capture_closure.py
specs/002-capture-closure-loop/{spec.md,plan.md}
```

## Complexity / risks

- Local receipt ledger is single-machine state. Mitigation: every landed receipt is reconstructable from durable wiki markers; production DB receipt remains a later decision.
- Dedicated capture block adds another machine-owned section. Mitigation: explicit begin/end markers, stable IDs, strict byte preservation outside block.
- Manual exact target adds operator effort. Accepted v1 tradeoff: precision and provenance before automation.
- Full-content spool may contain sensitive material. Store locally with restrictive permissions; queue page remains metadata/redacted only.

## Canary receipt — 2026-07-14

- Repository suite: 94 PASS; Ruff and `py_compile` clean.
- Live baseline: 392 active MCP captures, 392 pending, zero receipts.
- Landed capture `1` at `engineering-hub/wiki/open-brain.md`; repeat apply returned the original receipt and one marker.
- Closed test-ping capture `2` as ephemeral; no wiki write.
- Guard readback: active 392, landed 1, ephemeral 1, pending 390, failed 0, unexplained shrink 0.
- Pending spool: `~/.local/state/open-brain/capture-closure-pending.json`, mode `0600`.
- Existing nightly G14 now calls the receipt-aware guard with `--apply --legacy-line`; live status emitted `checked=392`, `capture_gaps=390`, `new_gaps_24h=0`.

## Mechanical / low-risk

- CLI argument parsing.
- JSON serialization with stable sorted keys.
- machine-readable summary counters.
- installer documentation after canary gates pass.
