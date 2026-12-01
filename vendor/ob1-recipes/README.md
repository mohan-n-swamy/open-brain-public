# Vendored OB1 recipes — reference cache

Three community recipes from the [OB1 repo](https://github.com/NateBJones-Projects/OB1/tree/main/recipes) mirrored here verbatim so we can read and adapt them without re-hitting GitHub. **None are running yet** — these are reference implementations that we'll fork into our own `sync/` pipeline when we act on them.

The three we deliberately vendored (out of ~20 in the OB1 recipes folder):

| Folder | Upstream SHA (last touched) | Why we vendored |
|---|---|---|
| `fingerprint-dedup-backfill/` | `3285d04` (2026-04-13) | Backfills `content_fingerprint` for existing thoughts + removes duplicates. Our schema already has the UNIQUE partial index (`WHERE content_fingerprint IS NOT NULL`), but the MCP capture path (iPhone Shortcut, Claude Desktop direct `capture_thought`) doesn't currently set the fingerprint — so a double-tap Shortcut could insert the same thought twice. Plan: read @alanshurafa's approach, port to our single-file Python pattern, run once to backfill existing rows + ideally patch the MCP server to set fingerprint at insert. |
| `daily-digest/` | `500076e` (2026-04-16) | Daily summary of captured thoughts via email / Slack. Reference impl for our Phase 6 nightly digest (row-count delta + staleness detector findings + contradictions-lint + secret-scanner hits). If the output shape is close to what we want, we'll rebase onto it instead of writing ours from scratch. |
| `email-history-import/` | `fc62d60` (2026-03-16) | Gmail archive → thoughts. TypeScript. Deliberately parked: real volume is large (years of email × 2 accounts) and the privacy posture on work email is the same question as Google Drive work content. Revisit after the current Obsidian + Drive backfills land and we've lived with the brain for a week. |

## Rebasing

Same discipline as `vendor/obsidian-vault-import/` and `vendor/k8s-deployment/`: when we actually adapt one of these, mark our changes with `# --- FORK ---` / `# --- END FORK ---` comment blocks so a future rebase onto a newer upstream stays diff-friendly. Update the SHA table above.

## What we explicitly did NOT vendor

(Avoid vendor-creep. We can always pull a recipe later.)

- Narrow data-source imports we don't need today: `chatgpt-conversation-import/`, `perplexity-conversation-import/`, `x-twitter-import/`, `instagram-import/`, `grok-export-import/`, `journals-blogger-import/`, `google-activity-import/` (superseded for Docs by our live `sync/gdrive-import.py`).
- Capture integrations competing with our choice: `slack-capture/`, `discord-capture/` (we picked iOS Shortcut).
- Agent skills / workflow packs: `panning-for-gold/`, `claudeception/` (aiception), `life-engine/`, `work-operating-model-activation/`, `world-model-diagnostic-activation/`, `research-to-decision-workflow/`, `bring-your-own-context/`, `schema-aware-routing/`, `source-filtering/`, `auto-capture/`. These are separate-track evaluations against the existing gstack skill pack; not infra recipes.

Licence: FSL-1.1-MIT, inherited from OB1 repo root.
