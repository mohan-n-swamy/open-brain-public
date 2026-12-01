# Feature: Audit Remediation — M0 Safety Net + M1 Critical Fixes

**Status**: complete (M0+M1 closed 2026-06-11; stamp corrected 2026-07-30 rebase)
**Created**: 2026-06-10
**Input**: Remediate Critical/High findings from the 2026-06-10 principal-level repo audit — Milestone 0 (safety net) + Milestone 1 (critical correctness/security) as one spec.

> WHAT and WHY only — NO tech stack, frameworks, APIs, or code. That lives in plan.md.

## End-State

The repo is once again the single source of truth for production, no failure mode records itself as success, and the PII/secret boundary is enforced by mechanism instead of vigilance. Concretely, when this is done:

1. **No PII artifact can reach git.** Every sync-generated artifact (gmail/calendar sync logs, import reports, downloaded attachments) is matched by an ignore pattern. `git status` in a dirty working tree shows zero files containing email addresses or calendar titles.
2. **Production is rebuildable from the repo.** The live VPS compose state (embedder re-added 2026-06-07) is committed; the VPS working tree is clean; a fresh `docker compose up` from a clean checkout produces a stack where capture (embed + insert) works. The env template produces a working `.env` (embedding base + chat cascade vars match what the compose file consumes).
3. **Non-derivable data survives VPS disk loss.** A nightly copy of the latest DB dump lands on a second machine (Mac mini). One restore has been performed from that copy and verified (row counts match source within the day's delta).
4. **Tests run anywhere, automatically.** A fresh checkout can run the full test suite with one documented command; a pre-push gate refuses to push when tests fail.
5. **Import failures heal instead of entrench.** A chunk whose embedding failed is never inserted vector-less; rows already in that state are repaired by a sweep that ends at zero remaining. A failed DB insert is retried on the next run instead of being logged as imported. A run where an account totally fails, or any embeds fail, exits non-zero so schedulers see red.
6. **The secret scanner catches the keys actually in use.** Anthropic (`sk-ant-…`), Google (`AIza…`), Slack (`xox[bp]-…`), and GitHub fine-grained (`github_pat_…`) tokens are redacted on import, covered by test fixtures, and previously-imported rows have been re-sanitized.
7. **The auth key never transits a URL.** The MCP endpoint accepts the access key only via header, compared in constant time. Proxy access logs contain no credential material.
8. **A deploy proves itself.** The deploy wrapper refuses a dirty remote tree, and ends by comparing the SHA the server says it is running against the SHA that was built — printing `SUCCESS · mcp=<sha>` only on match. The currently-undeployed commit (`8537f3d`, recency half-life) is live in production through this path.
9. **Deleting or renaming a note removes it from retrieval — without ever being able to mass-destroy retrieval.** Chunks of notes that no longer exist at their recorded path are marked stale on the next import run; search never serves a deleted note's content as active truth. The staling pass is double-guarded (refuses to run against a missing/partially-synced vault; aborts if it would stale more than a bounded share of active chunks), flag-only (never deletes; recovery is clearing the flag), and refuses to stale on a machine with no sync history.
10. **The whole system has been rebuilt cold, once, with evidence.** A clean checkout at the shipped SHA was brought up from scratch, the off-host dump restored into it, and a capture→search round-trip succeeded — proving "rebuildable from repo" as a whole, not as parts (GitLab-postmortem lesson: backups "in place" ≠ recovery works).
11. **Drift and rot are detected, not remembered.** The ops watchdog alerts when any import source hasn't succeeded in 48h, when vector-less rows reappear, or when the off-host dump goes stale; the deploy wrapper blocks on any hand-edited remote tree, turning silent drift into a loud failure at the next touch.

## Success Criteria

- SC-001: `git check-ignore` exits 0 for every file currently untracked under `sync/` that contains imported content (both sync logs, all import reports, `download.txt`), plus `.claude/` and `.stress-test-temp/`.
- SC-002: `ssh` to the VPS: `git -C /opt/open-brain status --porcelain` is empty, and `diff` between repo compose dir and VPS compose dir shows no differences (`.env` excluded).
- SC-003: On a scratch checkout (or temp dir), rendering `.env` from the example template and running config validation (compose config) resolves every variable the compose file consumes — zero empty-string substitutions for embed/chat vars.
- SC-004: A dump file with today's date exists on the Mac mini; a restore of it into a scratch database succeeds and `SELECT count(*) FROM thoughts` is within the daily delta of production.
- SC-005: On a fresh shell with no venv activated, one documented command runs the entire test suite and exits 0; `git push` with a deliberately broken test is refused by the pre-push gate.
- SC-006: `SELECT count(*) FROM thoughts WHERE embedding IS NULL` returns 0 after the repair sweep; killing the embedder mid-import then re-running produces 0 vector-less rows and the interrupted note's chunks are fully represented.
- SC-007: With the DB insert forced to fail for one item, that item's id is absent from the sync log after the run, the run exits non-zero, and the next run imports it successfully.
- SC-008: A test fixture note containing a fake `sk-ant-api03-…` key (and one each of `AIza`, `xoxb-`, `github_pat_`) imports with all keys redacted; a DB grep for those literal prefixes over active chunks returns 0 rows.
- SC-009: A request to the MCP endpoint authenticating via `?key=<correct key>` is rejected (401); the same key via header succeeds.
- SC-010: `ops/ship-mcp.sh` run output ends with `SUCCESS · mcp=<sha>` where `<sha>` equals local `git rev-parse HEAD`; the served version endpoint/tools response reports that same SHA; production serves commit `8537f3d` or later.
- SC-011: Deleting a test note from the vault and re-running the importer marks all of that note's chunks stale; a search for the note's distinctive content returns no active chunk. AND the guards hold: (a) running the staling pass against an unmounted/empty vault path aborts without staling anything; (b) a run that would stale more than the configured percentage of active chunks aborts; (c) a renamed note with unchanged content survives the pass (metadata refresh wins); (d) re-running after a false staling un-stales the re-present note.
- SC-012: Existing behavior preserved: full test suite green after every change; supersession invariants (note-atomic staling, fingerprint dedup) still hold per the existing tests.
- SC-013: Cold-rebuild drill passed once with evidence: clean checkout at shipped SHA → stack up from rendered env template → off-host dump restored → `capture_thought` round-trips into `search_chunks` results → torn down; numbers recorded in the runbook.
- SC-014: The iOS Shortcut capture path is verified working AFTER query-param auth removal (proxy logs checked for `?key=` usage before removal; Shortcut migrated to header auth first if needed).
- SC-015: Watchdog G-guards live: per-source last-successful-import age >48h alerts; `embedding IS NULL` count >0 alerts; off-host dump older than 48h alerts.

## User Scenarios

### P1 — Importer failure heals itself
- **Given** Ollama is down mid-import, **When** the run hits an embed failure, **Then** the chunk is skipped (not inserted vector-less), the run exits non-zero, and the next run with Ollama up imports it completely.

### P1 — Deploy proves SERVED == BUILT
- **Given** a committed change to the MCP server, **When** `ops/ship-mcp.sh` runs, **Then** it refuses dirty local OR remote trees, builds with the SHA baked in, and succeeds only when the served SHA equals the built SHA.

### P1 — PII cannot be committed
- **Given** sync jobs have produced logs/reports with email content, **When** anyone runs `git add .` and commits, **Then** no PII-bearing file is staged.

### P2 — Secret in a note never reaches the index unredacted
- **Given** a vault note containing an Anthropic API key, **When** it is imported, **Then** the stored chunk shows a redaction marker where the key was.

### P2 — Deleted note leaves retrieval
- **Given** a note deleted from the vault, **When** the next import runs, **Then** its chunks are stale and excluded from search.

### P3 — VPS disk loss is recoverable
- **Given** the VPS disk is lost, **When** restoring from the mini's copy, **Then** all chunks (including iOS captures, Gmail/Calendar/Drive imports) up to the last nightly dump are recovered.

## Requirements

- FR-001: Ignore patterns MUST cover all sync-generated PII artifacts by pattern (not exact filename), plus `.claude/` and `.stress-test-temp/`.
- FR-002: The committed compose definition MUST match live VPS production (embedder service included); the env template MUST define every variable the compose file consumes.
- FR-003: A scheduled job MUST copy the newest DB dump to the Mac mini nightly; a restore drill MUST be performed once and documented.
- FR-004: The repo MUST have a single documented command that installs test deps and runs all tests; a pre-push hook MUST run it.
- FR-005: The Obsidian importer MUST NOT insert a chunk whose embedding failed; a repair mode MUST re-embed any existing vector-less rows.
- FR-006: Gmail/Calendar/GDrive importers MUST record an item in the sync log only after successful insert, and MUST exit non-zero when any account fails entirely or any embeds/inserts fail.
- FR-007: The secret scanner MUST detect Anthropic, Google, Slack, and GitHub token formats; existing rows MUST be re-sanitized once after the pattern update.
- FR-008: The MCP server MUST reject query-parameter authentication and MUST compare the access key in constant time.
- FR-009: The deploy wrapper MUST verify remote tree cleanliness before pulling and MUST verify the served build SHA equals the intended SHA after deploy.
- FR-010: The importer MUST mark chunks stale when their source note no longer exists at the recorded path (covering `source_key`-bearing rows, not only legacy rows), gated behind a dry-run-first flow AND two independent in-code guards: a vault-presence fail-fast (walked note count sanity-checked against last successful sync history; refuses to stale with no history) and a max-stale-percentage circuit breaker (operator-overridable flag). Staling MUST be flag-only and self-correcting (a re-present note is un-staled/not re-staled on the next run).
- FR-011: A cold-rebuild DR drill MUST be performed once as part of this work (clean checkout → stack up → dump restore → capture/search round-trip) and documented with a quarterly-repeat note in the runbook.
- FR-012: The ops watchdog MUST gain three checks: per-source import freshness (>48h), vector-less active rows (>0), off-host dump freshness (>48h).
- FR-013: Query-param auth MUST NOT be removed until proxy logs confirm no client uses it; the iOS Shortcut MUST be migrated to header auth first if it does.

## Key Entities

- **Chunk (thoughts row)**: content, embedding (nullable today — must become effectively non-null for active rows), metadata{vault, note_path, source_key, content_fingerprint, stale}.
- **Sync log**: per-source JSON map item-id → import record; an entry's presence means "fully imported" — invariant currently violated by failed inserts.
- **Dump**: nightly gzip on VPS; new: mirrored copy on mini.
- **Build SHA**: new identity stamped into the MCP image at build, reported by the running server.
