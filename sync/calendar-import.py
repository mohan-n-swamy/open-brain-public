#!/usr/bin/env python3
"""
calendar-import.py — Import Google Calendar events from one or both Google
accounts into Open Brain as searchable thoughts.

Scope locked 2026-04-25:
  - Both accounts (work + personal) — dual-account HOME isolation per
    ~/.claude/rules/skill-routing.md
  - Each event = one chunk
        Title

        When: <start> – <end>
        Where: <location>
        With: <attendees>

        <description>
  - Default window: past 12 months → next 3 months
  - Skip declined events + cancelled events by default
  - Recurring events: import the master (meta) event only by default;
    pass --expand-recurring to materialize per-instance occurrences

Reuses the Obsidian importer's secret-scan / embed / insert pipeline via
importlib (no code duplication; no refactor of that fork).

Usage
-----
  python calendar-import.py --account work --dry-run --limit 10 --verbose
  python calendar-import.py --account both
  python calendar-import.py --account personal --after 2025-01-01 --before 2026-12-31
  python calendar-import.py --account work --expand-recurring
  python calendar-import.py --account both --report

Env vars (same as gdrive-import.py; read from .env file or shell):
  DB_HOST / DB_PORT / DB_NAME / DB_USER / DB_PASSWORD
  EMBEDDING_API_BASE / EMBEDDING_API_KEY / EMBEDDING_MODEL

Exit code: 0 on success, 1 on any per-event failure aborting the run.
"""

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# --- Import the Obsidian fork via importlib (its module name has a hyphen) ---
_this = Path(__file__).resolve()
_obs_path = _this.parent.parent / "vendor" / "obsidian-vault-import" / "import-obsidian.py"
if not _obs_path.is_file():
    print(f"ERROR: cannot find obsidian importer at {_obs_path}", file=sys.stderr)
    sys.exit(2)

_spec = importlib.util.spec_from_file_location("obs_importer", _obs_path)
obs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(obs)

# Shared helpers (reuse so bge-m3 / 1024-dim / content_fingerprint stay consistent)
scan_for_secrets = obs.scan_for_secrets
generate_embedding = obs.generate_embedding
insert_thought = obs.insert_thought
content_fingerprint = obs.content_fingerprint

# Shared config (module-level in the obs fork)
EMBEDDING_DIMS = obs.EMBEDDING_DIMS
EMBEDDING_API_BASE = obs.EMBEDDING_API_BASE
EMBEDDING_API_KEY = obs.EMBEDDING_API_KEY
EMBEDDING_MODEL = obs.EMBEDDING_MODEL

# --- Account env templates (from ~/.claude/rules/skill-routing.md) ---

ACCOUNT_HOMES = {
    "work":     os.path.expanduser("~/.gws/work"),
    "personal": os.path.expanduser("~/.gws/personal"),
}

# Vault label per account (for retrieval scoping inside the metadata)
VAULT_LABEL = {
    "work":     "calendar-work",
    "personal": "calendar-personal",
}

# Sync log (per-account event records, for incremental re-runs)
SYNC_LOG_PATH = _this.parent / "calendar-sync-log.json"

# Report path template (per account)
REPORT_PATH_TEMPLATE = str(_this.parent / "calendar-import-report-{account}.md")

# Calendar API field projection — keep narrow but covering everything we surface
EVENT_FIELDS = (
    "nextPageToken,items("
    "id,summary,description,location,status,"
    "start,end,attendees,creator,organizer,"
    "recurrence,recurringEventId,htmlLink,created,updated,eventType"
    ")"
)


# ── gws CLI wrapper ─────────────────────────────────────────────────────────

def _gws_env(account: str) -> dict:
    home = ACCOUNT_HOMES[account]
    env = os.environ.copy()
    env["HOME"] = home
    env["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"] = "file"
    return env


def gws_list_calendars(account: str, verbose: bool = False) -> list[dict]:
    """List user's calendars (we only consume primary by default)."""
    params = json.dumps({
        "maxResults": 250,
        "fields": "items(id,summary,primary,accessRole)",
    })
    cmd = ["gws", "calendar", "calendarList", "list", "--params", params]
    if verbose:
        print(f"  [gws {account}] listing calendars...", flush=True)
    result = subprocess.run(
        cmd, env=_gws_env(account),
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"gws calendarList failed on {account}: {result.stderr.strip()}")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"calendarList JSON parse error: {e}")
    return payload.get("items") or []


def gws_list_events(account: str, calendar_id: str,
                    time_min: str, time_max: str,
                    expand_recurring: bool,
                    show_deleted: bool,
                    verbose: bool = False) -> list[dict]:
    """List events on a calendar within [time_min, time_max].

    `expand_recurring=False` returns the recurring master events (not their
    instances). `expand_recurring=True` flips singleEvents=True so the API
    materializes each occurrence.
    """
    params = {
        "calendarId": calendar_id,
        "timeMin": time_min,
        "timeMax": time_max,
        "singleEvents": expand_recurring,
        "showDeleted": show_deleted,
        "maxResults": 250,
        "fields": EVENT_FIELDS,
    }
    # When singleEvents=True, the API allows orderBy=startTime; otherwise default order.
    if expand_recurring:
        params["orderBy"] = "startTime"

    cmd = [
        "gws", "calendar", "events", "list",
        "--params", json.dumps(params),
        "--page-all", "--page-limit", "200",
    ]
    if verbose:
        print(f"  [gws {account}] listing events on {calendar_id}...", flush=True)

    result = subprocess.run(
        cmd, env=_gws_env(account),
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"gws events list failed on {account}: {result.stderr.strip()}")

    events: list[dict] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            page = json.loads(line)
        except json.JSONDecodeError as e:
            print(f"  WARN: skipping malformed page: {e}", file=sys.stderr)
            continue
        for ev in page.get("items", []):
            events.append(ev)
    return events


# ── Sync log ────────────────────────────────────────────────────────────────

def load_sync_log() -> dict:
    if SYNC_LOG_PATH.exists():
        try:
            return json.loads(SYNC_LOG_PATH.read_text())
        except json.JSONDecodeError:
            print(f"  WARN: sync log corrupt at {SYNC_LOG_PATH}, starting fresh",
                  file=sys.stderr)
    return {}


def save_sync_log(log: dict):
    log["last_run"] = datetime.now(tz=timezone.utc).isoformat()
    SYNC_LOG_PATH.write_text(json.dumps(log, indent=2, sort_keys=True))


# ── Event filtering + parsing ───────────────────────────────────────────────

def _self_attendee(event: dict) -> dict | None:
    """Return the attendee record for `self`, if present."""
    for a in event.get("attendees") or []:
        if a.get("self"):
            return a
    return None


def is_declined(event: dict) -> bool:
    """True if the user (self) RSVPed declined."""
    me = _self_attendee(event)
    return bool(me and me.get("responseStatus") == "declined")


def is_cancelled(event: dict) -> bool:
    return event.get("status") == "cancelled"


def is_recurring_master(event: dict) -> bool:
    """A recurring master event has a `recurrence` field; instances have
    `recurringEventId` instead."""
    return bool(event.get("recurrence"))


def event_start_iso(event: dict) -> str | None:
    s = event.get("start") or {}
    return s.get("dateTime") or s.get("date")


def event_end_iso(event: dict) -> str | None:
    e = event.get("end") or {}
    return e.get("dateTime") or e.get("date")


def _format_when(start_iso: str | None, end_iso: str | None) -> str:
    if not start_iso and not end_iso:
        return "(no time)"
    if start_iso and end_iso:
        return f"{start_iso} – {end_iso}"
    return start_iso or end_iso or "(no time)"


def _format_attendees(event: dict) -> str:
    atts = event.get("attendees") or []
    if not atts:
        return "(none)"
    emails = [a.get("email", "?") for a in atts if a.get("email")]
    return ", ".join(emails) if emails else "(none)"


def build_event_content(event: dict) -> str:
    """Compose the chunk content per the locked spec."""
    title = (event.get("summary") or "(no title)").strip()
    when = _format_when(event_start_iso(event), event_end_iso(event))
    where = (event.get("location") or "").strip() or "(no location)"
    with_ = _format_attendees(event)
    description = (event.get("description") or "").strip()

    body_lines = [
        title,
        "",
        f"When: {when}",
        f"Where: {where}",
        f"With: {with_}",
    ]
    if description:
        body_lines.append("")
        body_lines.append(description)
    return "\n".join(body_lines)


def build_event_metadata(event: dict, account: str) -> dict:
    attendees_emails = [
        a.get("email") for a in (event.get("attendees") or []) if a.get("email")
    ]
    md = {
        "source": "calendar",
        "account": account,
        "vault": VAULT_LABEL[account],
        "event_id": event.get("id"),
        "title": event.get("summary") or "(no title)",
        "start": event_start_iso(event),
        "end": event_end_iso(event),
        "location": event.get("location") or "",
        "attendees": attendees_emails,
        "creator": (event.get("creator") or {}).get("email"),
        "organizer": (event.get("organizer") or {}).get("email"),
        "status": event.get("status"),
        "html_link": event.get("htmlLink"),
        "created_time": event.get("created"),
        "updated_time": event.get("updated"),
    }
    if event.get("recurringEventId"):
        md["recurrence_id"] = event["recurringEventId"]
    if event.get("recurrence"):
        # RRULE list lives here for master events
        md["recurrence_rules"] = event["recurrence"]
    return md


# ── Date helpers ────────────────────────────────────────────────────────────

def _default_after() -> str:
    return (datetime.now(tz=timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%d")


def _default_before() -> str:
    # 3 months future ≈ 92 days
    return (datetime.now(tz=timezone.utc) + timedelta(days=92)).strftime("%Y-%m-%d")


def _to_rfc3339_start(date_str: str) -> str:
    return f"{date_str}T00:00:00Z"


def _to_rfc3339_end(date_str: str) -> str:
    return f"{date_str}T23:59:59Z"


# ── Per-account processing ──────────────────────────────────────────────────

def process_account(account: str, args, sync_log: dict, db_conn) -> dict:
    stats = {
        "scanned": 0,
        "skipped_declined": 0,
        "skipped_cancelled": 0,
        "skipped_recurring_instance": 0,
        "skipped_unchanged": 0,
        "candidates": 0,
        "inserted": 0,
        "duplicates": 0,
        "secrets_skipped": 0,
        "embed_failures": 0,
        "insert_failures": 0,
    }

    account_log = sync_log.setdefault(account, {"events": {}})
    events_log: dict = account_log["events"]

    print(f"\n=== account: {account} ===")

    # Resolve primary calendar id
    try:
        cals = gws_list_calendars(account, verbose=args.verbose)
    except RuntimeError as e:
        print(f"  ERROR listing calendars on {account}: {e}", file=sys.stderr)
        # spec 001 T-105: surface account-level failure in the exit code.
        stats["account_failed"] = 1
        return stats

    primary_id = None
    for c in cals:
        if c.get("primary"):
            primary_id = c["id"]
            break
    if primary_id is None:
        primary_id = "primary"  # fall back to API alias
    if args.verbose:
        print(f"  primary calendar: {primary_id}")

    time_min = _to_rfc3339_start(args.after or _default_after())
    time_max = _to_rfc3339_end(args.before or _default_before())
    print(f"  window: {time_min} → {time_max}")
    print(f"  expand_recurring: {args.expand_recurring}")

    # List events
    try:
        events = gws_list_events(
            account, primary_id, time_min, time_max,
            expand_recurring=args.expand_recurring,
            show_deleted=args.include_cancelled,
            verbose=args.verbose,
        )
    except RuntimeError as e:
        print(f"  ERROR listing events on {account}: {e}", file=sys.stderr)
        # spec 001 T-105: surface account-level failure in the exit code.
        stats["account_failed"] = 1
        return stats

    stats["scanned"] = len(events)
    print(f"  fetched {len(events)} raw events")

    # Filter
    filtered: list[dict] = []
    for ev in events:
        if is_cancelled(ev) and not args.include_cancelled:
            stats["skipped_cancelled"] += 1
            continue
        if is_declined(ev) and not args.include_declined:
            stats["skipped_declined"] += 1
            continue
        # If we're NOT expanding, and this event is an instance of a recurring
        # series (recurringEventId set, but no recurrence rules of its own),
        # skip. Practically this can't happen with singleEvents=False unless
        # someone modified a single instance — be defensive.
        if (not args.expand_recurring
                and ev.get("recurringEventId")
                and not ev.get("recurrence")):
            stats["skipped_recurring_instance"] += 1
            continue
        filtered.append(ev)

    if args.limit and args.limit > 0:
        filtered = filtered[:args.limit]
    stats["candidates"] = len(filtered)
    print(f"  candidates after filter: {len(filtered)}")

    # Optional report rows (collected even in dry-run)
    report_rows: list[dict] = []

    for i, ev in enumerate(filtered):
        eid = ev.get("id")
        updated = ev.get("updated")

        # Dedup via sync log (updated unchanged)
        prev = events_log.get(eid)
        if prev and prev.get("updated") == updated and not args.force:
            stats["skipped_unchanged"] += 1
            if args.verbose:
                print(f"  [{i+1}/{len(filtered)}] unchanged: {ev.get('summary')}")
            continue

        content = build_event_content(ev)
        metadata = build_event_metadata(ev, account)
        fp = content_fingerprint(content)

        if args.verbose or args.dry_run:
            print(f"  [{i+1}/{len(filtered)}] {metadata['title']}")
            print(f"      when:      {metadata['start']} → {metadata['end']}")
            print(f"      where:     {metadata['location'] or '(none)'}")
            print(f"      attendees: {len(metadata['attendees'])}  status: {metadata['status']}")
            if metadata.get("recurrence_rules"):
                print(f"      recurring master ({len(metadata['recurrence_rules'])} rule(s))")

        if args.report:
            report_rows.append({
                "title": metadata["title"],
                "start": metadata["start"],
                "end": metadata["end"],
                "location": metadata["location"],
                "attendees": metadata["attendees"],
                "status": metadata["status"],
                "event_id": eid,
                "would_insert": (not args.dry_run),
            })

        if args.dry_run:
            continue

        if not args.no_secret_scan:
            secret = scan_for_secrets(content)
            if secret:
                stats["secrets_skipped"] += 1
                print(f"    SKIPPED (secret: {secret}): {metadata['title']}", file=sys.stderr)
                continue

        embedding = None
        if not args.no_embed:
            embedding = generate_embedding(content, EMBEDDING_API_KEY)
            if not embedding:
                stats["embed_failures"] += 1
                continue
            time.sleep(0.15)

        result = insert_thought(
            content=content,
            embedding=embedding,
            metadata=metadata,
            conn=db_conn,
            created_at=metadata.get("start") or metadata.get("created_time"),
            fingerprint=fp,
        )
        if result == "inserted":
            stats["inserted"] += 1
        elif result == "duplicate":
            stats["duplicates"] += 1
        else:
            stats["insert_failures"] += 1
            # spec 001 T-105: failed insert must NOT enter the sync log —
            # logged-as-imported meant permanently skipped. Next run retries.
            continue

        events_log[eid] = {
            "updated": updated,
            "imported_at": datetime.now(tz=timezone.utc).isoformat(),
        }

        if (i + 1) % 25 == 0:
            print(f"    progress: {i+1}/{len(filtered)} events processed "
                  f"(inserted={stats['inserted']}, dup={stats['duplicates']})",
                  flush=True)

    if args.report:
        write_report(account, report_rows, stats, args)

    return stats


# ── Report writer ───────────────────────────────────────────────────────────

def write_report(account: str, rows: list[dict], stats: dict, args):
    path = Path(REPORT_PATH_TEMPLATE.format(account=account))
    lines = []
    lines.append(f"# Calendar import report — {account}")
    lines.append("")
    lines.append(f"- run at: {datetime.now(tz=timezone.utc).isoformat()}")
    lines.append(f"- window: {args.after or _default_after()} → {args.before or _default_before()}")
    lines.append(f"- dry_run: {args.dry_run}")
    lines.append(f"- expand_recurring: {args.expand_recurring}")
    lines.append("")
    lines.append("## Stats")
    for k, v in stats.items():
        lines.append(f"- {k}: {v}")
    lines.append("")
    lines.append("## Events")
    lines.append("")
    lines.append("| When | Title | Where | Attendees | Status |")
    lines.append("|------|-------|-------|-----------|--------|")
    for r in rows:
        title = (r["title"] or "").replace("|", "\\|")
        where = (r["location"] or "").replace("|", "\\|")
        atts = ", ".join(r["attendees"][:5])
        if len(r["attendees"]) > 5:
            atts += f" (+{len(r['attendees'])-5})"
        lines.append(f"| {r['start']} | {title} | {where} | {atts} | {r['status']} |")
    path.write_text("\n".join(lines))
    print(f"  report written: {path}")


# ── Main ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Import Google Calendar events into Open Brain."
    )
    parser.add_argument("--account", default="both",
                        choices=["work", "personal", "both"])
    parser.add_argument("--after", type=str, default="",
                        help="Window start YYYY-MM-DD (default: 12 months ago).")
    parser.add_argument("--before", type=str, default="",
                        help="Window end YYYY-MM-DD (default: 3 months future).")
    parser.add_argument("--include-declined", action="store_true",
                        help="Import events you declined (default: skip).")
    parser.add_argument("--include-cancelled", action="store_true",
                        help="Import cancelled events (default: skip).")
    parser.add_argument("--expand-recurring", action="store_true",
                        help="Materialize each instance of recurring events "
                             "(default: import master only).")
    parser.add_argument("--limit", type=int, default=0,
                        help="Process only the first N events per account.")
    parser.add_argument("--force", action="store_true",
                        help="Re-import even if sync log says unchanged.")
    parser.add_argument("--no-embed", action="store_true",
                        help="Skip embedding (debug only; inserts null vectors).")
    parser.add_argument("--no-secret-scan", action="store_true",
                        help="Disable secret detection (not recommended).")
    parser.add_argument("--dry-run", action="store_true",
                        help="List + plan only; no embeds, no inserts.")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--report", action="store_true",
                        help="Write a per-account markdown report next to this script.")
    args = parser.parse_args()

    # Date format sanity
    for label, val in (("--after", args.after), ("--before", args.before)):
        if val:
            try:
                datetime.strptime(val, "%Y-%m-%d")
            except ValueError:
                print(f"Error: {label} must be YYYY-MM-DD, got {val}", file=sys.stderr)
                sys.exit(1)

    # Open Postgres connection (skip in dry-run)
    import psycopg2
    db_conn = None
    if not args.dry_run:
        db_host = os.environ.get("DB_HOST", "localhost")
        db_port = int(os.environ.get("DB_PORT", "5433"))
        db_name = os.environ.get("DB_NAME", "openbrain")
        db_user = os.environ.get("DB_USER", "postgres")
        db_password = os.environ.get("DB_PASSWORD", "")
        if not db_password:
            print("Error: DB_PASSWORD not set. Export it or put it in "
                  "vendor/obsidian-vault-import/.env.", file=sys.stderr)
            sys.exit(1)
        try:
            db_conn = psycopg2.connect(
                host=db_host, port=db_port, dbname=db_name,
                user=db_user, password=db_password, connect_timeout=10,
            )
        except psycopg2.Error as e:
            print(f"DB connect failed: {e}", file=sys.stderr)
            sys.exit(1)

        # Preflight embedding
        test = generate_embedding("preflight", EMBEDDING_API_KEY)
        if not test:
            print(f"Embedding preflight failed. EMBEDDING_API_BASE={EMBEDDING_API_BASE} "
                  f"EMBEDDING_MODEL={EMBEDDING_MODEL}", file=sys.stderr)
            sys.exit(1)
        if len(test) != EMBEDDING_DIMS:
            print(f"Embedding dim mismatch: got {len(test)}, expected {EMBEDDING_DIMS}",
                  file=sys.stderr)
            sys.exit(1)
        print(f"Preflight OK: Postgres + embed ({EMBEDDING_API_BASE}, "
              f"{EMBEDDING_MODEL}, {EMBEDDING_DIMS}d)")

    sync_log = load_sync_log()
    accounts = ["work", "personal"] if args.account == "both" else [args.account]

    all_stats = {}
    for acct in accounts:
        all_stats[acct] = process_account(acct, args, sync_log, db_conn)

    if not args.dry_run:
        save_sync_log(sync_log)
        if db_conn is not None:
            db_conn.close()

    print("\n=== IMPORT COMPLETE ===")
    for acct, s in all_stats.items():
        print(f"  {acct}:")
        for k, v in s.items():
            if v:
                print(f"    {k:26s} {v}")

    # spec 001 T-105: embed + account-level failures count too.
    any_fail = any(
        s.get("insert_failures", 0)
        or s.get("embed_failures", 0)
        or s.get("account_failed", 0)
        for s in all_stats.values()
    )
    sys.exit(1 if any_fail else 0)


if __name__ == "__main__":
    main()
