# calendar-import.py

Import Google Calendar events from one or both Google accounts into Open Brain
as searchable thoughts. Mirrors `gdrive-import.py`: reuses the Obsidian
importer's secret-scan / embed / insert pipeline via `importlib`.

## What it does

- Pulls events from each account's **primary calendar** (resolved via
  `calendarList`) within a configurable time window.
- Default window: **past 12 months → next 3 months**.
- Default filters: **skip declined**, **skip cancelled** (RSVP `declined` or
  `status: cancelled`).
- Recurring events: **master only by default** — pass `--expand-recurring` to
  materialize per-instance occurrences.
- One event = one chunk:

  ```
  Title

  When: <start ISO> – <end ISO>
  Where: <location>
  With: <attendees>

  <description>
  ```

- Per-chunk metadata: `source: calendar`, `account`, `vault`
  (`calendar-work` / `calendar-personal`), `event_id`, `title`, `start`, `end`,
  `location`, `attendees[]`, `creator`, `organizer`, `status`,
  `recurrence_id`, `recurrence_rules`, `html_link`, `created_time`,
  `updated_time`.
- Dedup: per-event sync log keyed on event `id` + `updated`. Re-runs only
  re-embed events whose `updated` timestamp changed (or pass `--force`).

## Dual-account isolation

Per `~/.claude/rules/skill-routing.md`:

```
HOME=$HOME/.gws/work     GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND=file gws ...
HOME=$HOME/.gws/personal GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND=file gws ...
```

The script sets these env vars per subprocess; the parent shell never sees
them. Never run plain `gws`.

## Required env (same as gdrive-import.py)

```
DB_HOST DB_PORT DB_NAME DB_USER DB_PASSWORD
EMBEDDING_API_BASE EMBEDDING_API_KEY EMBEDDING_MODEL
```

Read from shell env or from `vendor/obsidian-vault-import/.env`.

## CLI

```
--account work | personal | both     (default: both)
--after YYYY-MM-DD                   (default: 12 months ago)
--before YYYY-MM-DD                  (default: 3 months future)
--include-declined                   (opt-in)
--include-cancelled                  (opt-in)
--expand-recurring                   (opt-in; default: master event only)
--limit N                            (testing)
--force                              (re-import unchanged events)
--no-embed                           (debug)
--no-secret-scan                     (not recommended)
--dry-run                            (no DB inserts; still lists + parses)
--verbose
--report                             (writes calendar-import-report-<account>.md)
```

## Examples

```bash
# Smoke test: 10 events, work account, no DB writes
python sync/calendar-import.py --account work --dry-run --limit 10 --verbose

# Full backfill, both accounts, default window (past 12mo + next 3mo)
python sync/calendar-import.py --account both

# Custom window
python sync/calendar-import.py --account personal --after 2025-01-01 --before 2026-12-31

# Materialize each occurrence of recurring events
python sync/calendar-import.py --account work --expand-recurring

# Generate report files
python sync/calendar-import.py --account both --report
```

## Files written

- `sync/calendar-sync-log.json` — per-account event ID + `updated` map
- `sync/calendar-import-report-<account>.md` — when `--report` is passed

## Caveats

- **Primary calendar only.** Shared / secondary calendars are ignored. Add
  them later by extending the `calendarList` filter in `process_account`.
- **Recurring master content** has no concrete `start`/`end` on the master —
  the API still returns `start`/`end` of the first instance, which we store.
  If you need every occurrence, use `--expand-recurring`.
- **PII / secrets** are scanned per chunk via the obs importer's
  `scan_for_secrets` and skipped (logged to stderr).
