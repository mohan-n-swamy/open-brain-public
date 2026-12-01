# gmail-import.py

Imports Gmail messages from one or both Google accounts into Open Brain as
searchable thoughts. Mirrors `gdrive-import.py`.

## Scope (locked 2026-04-25)

- **Both accounts** (work + personal) by default — uses the dual-account
  `HOME` isolation pattern from `~/.claude/rules/skill-routing.md`:
  - work     → `HOME=$HOME/.gws/work`
  - personal → `HOME=$HOME/.gws/personal`
  - keyring  → `GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND=file`
- **All-time backfill** by default. `--after YYYY-MM-DD` is optional.
- **Primary inbox only.** Filter:
  `in:inbox -category:promotions -category:social -category:forums
  -category:updates`. Spam/Trash excluded by default
  (`includeSpamTrash=false`).
- **One thought per message.** Threads are NOT collapsed — each message in a
  thread is its own thought, stitched at retrieval time via
  `metadata.thread_id`.
- **Body extraction:** prefer `text/plain`; fall back to a tag-stripped
  `text/html`. Truncated to 16 000 chars.
- **Secret scan MANDATORY** (reuses `scan_for_secrets` from the Obsidian
  importer). Override with `--no-secret-scan` (NOT recommended).

## Prerequisites

1. SSH tunnels open from Mac → VPS:
   ```bash
   ssh knowledge_garden -L 5433:127.0.0.1:5433 -L 11435:127.0.0.1:11435 -N &
   ```
2. `.env` populated at `vendor/obsidian-vault-import/.env`:
   ```
   DB_HOST=localhost
   DB_PORT=5433
   DB_NAME=openbrain
   DB_USER=postgres
   DB_PASSWORD=...
   EMBEDDING_API_BASE=http://localhost:11435/v1
   EMBEDDING_MODEL=bge-m3
   ```
3. Vendor venv has the deps:
   ```bash
   /Users/developer/code\ workshop/claude\ projects/Personal/open-brain/vendor/obsidian-vault-import/.venv/bin/python3 \
     -c 'import frontmatter, requests, psycopg2; print("ok")'
   ```

Always invoke via the vendor venv interpreter — it has `python-frontmatter`,
`requests`, and `psycopg2-binary` pre-installed and is the same interpreter
`gdrive-import.py` runs against.

## CLI flags

| Flag | Default | Notes |
|---|---|---|
| `--account work\|personal\|both` | `both` | Which Gmail account |
| `--after YYYY-MM-DD` | none | Optional cutoff (Gmail `after:` operator) |
| `--limit N` | 0 (no limit) | Cap per-account fetches; great for testing |
| `--dry-run` | off | List + parse only — no embeds, no DB inserts |
| `--force` | off | Re-import even if sync log marks it imported |
| `--no-embed` | off | Insert null vectors (debug only) |
| `--no-secret-scan` | off | Disable secret detection — NOT recommended |
| `--verbose` | off | Print every fetched message |
| `--report` | off | Write per-account `gmail-import-report-<acct>.md` |

## Metadata attached per chunk

```json
{
  "source": "gmail",
  "account": "work" | "personal",
  "vault": "gmail-work" | "gmail-personal",
  "thread_id": "<gmail thread id>",
  "message_id": "<gmail message id>",
  "rfc_message_id": "<RFC-822 Message-ID>",
  "from": "sender@example.com",
  "to": ["a@x.com", "b@x.com"],
  "cc": ["c@x.com"],
  "subject": "...",
  "received_at": "ISO-8601 UTC",
  "labels": ["INBOX", "IMPORTANT", ...]
}
```

`vault` is the retrieval-scoping field (mirrors how Obsidian sub-vaults are
labeled), so a single search can be filtered to "only my work email" without
a join.

## Sync log

`sync/gmail-sync-log.json` — per-account per-message-ID record. Re-running
imports skip already-recorded message IDs unless `--force`.

## Examples

```bash
# Smoke test (fetches 5 work messages, no DB writes, writes report)
.venv/bin/python3 sync/gmail-import.py \
    --account work --dry-run --limit 5 --verbose --report

# Backfill personal, last six months
.venv/bin/python3 sync/gmail-import.py \
    --account personal --after 2025-10-25

# Full backfill, both accounts (live)
.venv/bin/python3 sync/gmail-import.py --account both --report
```

(Replace `.venv/bin/python3` with the absolute path to
`vendor/obsidian-vault-import/.venv/bin/python3`.)
