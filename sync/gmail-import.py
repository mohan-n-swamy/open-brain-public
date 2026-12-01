#!/usr/bin/env python3
"""
gmail-import.py — Import Gmail messages from one or both Google accounts into
Open Brain as searchable thoughts.

Mirrors gdrive-import.py:
  - Both accounts (work + personal) — dual-account HOME isolation per
    ~/.claude/rules/skill-routing.md (HOME=$HOME/.gws/<acct>).
  - All-time backfill (no --after cutoff by default).
  - Default: skip promotions/social/forums/updates/spam/trash; only "primary"
    inbox category gets indexed by default.
  - Each Gmail message = one chunk (subject + headers + body). Threads are
    NOT collapsed — every message in a thread becomes its own chunk. Cross-
    message stitching is done at retrieval time via metadata.thread_id.
  - HTML stripped; text/plain part preferred.
  - PII / secret scan MANDATORY (reuses scan_for_secrets from the Obsidian
    importer). Opt out only with --no-secret-scan.

Reuses the Obsidian importer's secret-scan / embed / insert pipeline via
importlib (no code duplication).

Usage
-----
  python gmail-import.py --account work --dry-run --limit 5 --verbose
  python gmail-import.py --account both --report
  python gmail-import.py --account personal --after 2025-01-01

Env vars (same as gdrive-import.py; read from
vendor/obsidian-vault-import/.env or shell):
  DB_HOST / DB_PORT / DB_NAME / DB_USER / DB_PASSWORD
  EMBEDDING_API_BASE / EMBEDDING_API_KEY / EMBEDDING_MODEL

Exit code: 0 on success, 1 on any per-message failure aborting the run.
"""

import argparse
import base64
import html
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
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

# Shared helpers
scan_for_secrets = obs.scan_for_secrets
generate_embedding = obs.generate_embedding
insert_thought = obs.insert_thought
content_fingerprint = obs.content_fingerprint

# Shared config
EMBEDDING_DIMS = obs.EMBEDDING_DIMS
EMBEDDING_API_BASE = obs.EMBEDDING_API_BASE
EMBEDDING_API_KEY = obs.EMBEDDING_API_KEY
EMBEDDING_MODEL = obs.EMBEDDING_MODEL


# ── Account env templates (per ~/.claude/rules/skill-routing.md) ────────────

ACCOUNT_HOMES = {
    "work":     os.path.expanduser("~/.gws/work"),
    "personal": os.path.expanduser("~/.gws/personal"),
}

# Vault-style scoping label for retrieval (mirrors gdrive's "vault" semantics).
VAULT_NAME = {
    "work":     "gmail-work",
    "personal": "gmail-personal",
}

# Gmail search query — only "Primary" inbox category by default.
# Negated category filters cover Promotions / Social / Forums / Updates.
# `in:inbox` excludes Sent/Drafts; spam/trash excluded by default
# (includeSpamTrash=false on list).
PRIMARY_INBOX_QUERY = (
    "in:inbox "
    "-category:promotions "
    "-category:social "
    "-category:forums "
    "-category:updates"
)

# Page size for messages.list — 500 is the API max.
LIST_PAGE_SIZE = 500

# Sync log + report live next to this script
SYNC_LOG_PATH = _this.parent / "gmail-sync-log.json"
REPORT_DIR = _this.parent

# Body truncation — protect against megabyte-scale newsletters that slip past
# the primary filter. bge-m3 has an 8K token window; keep well under it.
MAX_BODY_CHARS = 16000

MAX_RETRIES = 3
RETRY_BACKOFF = 2


# ── gws CLI wrapper ─────────────────────────────────────────────────────────

def _gws_env(account: str) -> dict:
    home = ACCOUNT_HOMES[account]
    env = os.environ.copy()
    env["HOME"] = home
    env["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"] = "file"
    return env


def _gws_run(account: str, args: list[str]) -> tuple[int, str, str]:
    """Run a gws command; strip the 'Using keyring backend: file' chatter
    that gws emits on stdout when GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND=file."""
    result = subprocess.run(
        args, env=_gws_env(account),
        capture_output=True, text=True, check=False,
    )
    out = result.stdout
    if out.startswith("Using keyring backend: "):
        # Strip first line
        out = out.split("\n", 1)[1] if "\n" in out else ""
    return result.returncode, out, result.stderr


def gws_list_messages(account: str, query: str, verbose: bool = False) -> list[dict]:
    """List all messages matching `query` in the given account.

    Pages through messages.list until nextPageToken is empty. Returns the raw
    [{id, threadId}, ...] stubs from Gmail.
    """
    all_msgs: list[dict] = []
    page_token: str | None = None
    page_num = 0

    while True:
        params: dict = {
            "userId": "me",
            "maxResults": LIST_PAGE_SIZE,
            "q": query,
        }
        if page_token:
            params["pageToken"] = page_token

        cmd = [
            "gws", "gmail", "users", "messages", "list",
            "--params", json.dumps(params),
        ]
        rc, stdout, stderr = _gws_run(account, cmd)
        if rc != 0:
            raise RuntimeError(f"gws list failed on {account}: {stderr.strip()}")

        try:
            page = json.loads(stdout) if stdout.strip() else {}
        except json.JSONDecodeError as e:
            raise RuntimeError(f"gws list returned non-JSON on {account}: {e}\n"
                               f"stdout[:200]={stdout[:200]}")

        msgs = page.get("messages", []) or []
        all_msgs.extend(msgs)
        page_num += 1
        if verbose:
            print(f"  [gws {account}] page {page_num}: +{len(msgs)} "
                  f"(running total: {len(all_msgs)})", flush=True)

        page_token = page.get("nextPageToken")
        if not page_token:
            break

    return all_msgs


def gws_get_message_full(account: str, msg_id: str) -> dict | None:
    """Fetch a full message (headers + body parts) via messages.get."""
    params = {"userId": "me", "id": msg_id, "format": "full"}
    cmd = ["gws", "gmail", "users", "messages", "get",
           "--params", json.dumps(params)]
    rc, stdout, stderr = _gws_run(account, cmd)
    if rc != 0:
        print(f"  WARN: get {msg_id} failed on {account}: {stderr.strip()[:160]}",
              file=sys.stderr)
        return None
    try:
        return json.loads(stdout) if stdout.strip() else None
    except json.JSONDecodeError as e:
        print(f"  WARN: get {msg_id} non-JSON: {e}", file=sys.stderr)
        return None


# ── Message parsing ─────────────────────────────────────────────────────────

def _b64url_decode(data: str) -> bytes:
    """Gmail returns body bytes as URL-safe base64. Add padding as needed."""
    pad = (-len(data)) % 4
    return base64.urlsafe_b64decode(data + ("=" * pad))


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_STYLE_RE = re.compile(r"<style[^>]*>.*?</style>", re.DOTALL | re.IGNORECASE)
_HTML_SCRIPT_RE = re.compile(r"<script[^>]*>.*?</script>", re.DOTALL | re.IGNORECASE)
_WS_RE = re.compile(r"[ \t]+")
_NEWLINES_RE = re.compile(r"\n{3,}")


def html_to_text(s: str) -> str:
    """Cheap HTML → text (no bs4 dep). Strip script/style, drop tags,
    decode entities, collapse whitespace."""
    s = _HTML_STYLE_RE.sub(" ", s)
    s = _HTML_SCRIPT_RE.sub(" ", s)
    # Convert common block tags to newlines BEFORE generic stripping
    s = re.sub(r"</(p|div|tr|li|h[1-6]|br)\s*>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = _HTML_TAG_RE.sub("", s)
    s = html.unescape(s)
    s = _WS_RE.sub(" ", s)
    s = _NEWLINES_RE.sub("\n\n", s)
    return s.strip()


def _walk_parts(payload: dict):
    """Yield every leaf part in a Gmail payload tree."""
    parts = payload.get("parts")
    if not parts:
        yield payload
        return
    for p in parts:
        yield from _walk_parts(p)


def extract_body(payload: dict) -> str:
    """Pick text/plain if available; else convert text/html. Returns plain str."""
    text_plain = []
    text_html = []
    for part in _walk_parts(payload):
        mime = (part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        data = body.get("data")
        if not data:
            continue
        try:
            raw = _b64url_decode(data)
        except Exception:
            continue
        try:
            decoded = raw.decode("utf-8", errors="replace")
        except Exception:
            continue
        if mime == "text/plain":
            text_plain.append(decoded)
        elif mime == "text/html":
            text_html.append(decoded)

    if text_plain:
        return "\n\n".join(s.strip() for s in text_plain if s.strip()).strip()
    if text_html:
        return html_to_text("\n\n".join(text_html))
    return ""


def headers_dict(payload: dict) -> dict[str, str]:
    """Flatten Gmail's [{name,value}, ...] header list into a dict.
    Last value wins on duplicates (rare for the headers we care about)."""
    out: dict[str, str] = {}
    for h in payload.get("headers", []) or []:
        name = (h.get("name") or "").strip()
        value = h.get("value") or ""
        if name:
            out[name] = value
    return out


_ADDR_RE = re.compile(r'^\s*(?:"?([^"<]*?)"?\s*)?<?([^<>,;\s]+@[^<>,;\s]+)>?\s*$')


def parse_addr_list(raw: str) -> list[str]:
    """Split a To/Cc-style header value into a list of email addresses
    (lowercased). Display names dropped — we want the address."""
    if not raw:
        return []
    out = []
    # email.utils.getaddresses is more correct but treats commas inside quoted
    # display names; for our metadata-only purpose a simple split is fine.
    for piece in raw.split(","):
        m = _ADDR_RE.match(piece)
        if m:
            out.append(m.group(2).strip().lower())
        else:
            stripped = piece.strip().lower()
            if "@" in stripped:
                out.append(stripped)
    return out


def parse_addr_single(raw: str) -> str:
    """Extract one email address from a From-style header (lowercased)."""
    addrs = parse_addr_list(raw)
    return addrs[0] if addrs else (raw or "").strip().lower()


def parse_received_at(payload_headers: dict, internal_date_ms: str | None) -> str:
    """Return ISO-8601 UTC timestamp.

    Prefer Gmail's internalDate (ms since epoch, UTC) — it's authoritative and
    not subject to client clock skew. Fall back to parsing the Date header.
    """
    if internal_date_ms:
        try:
            ts = int(internal_date_ms) / 1000.0
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        except (ValueError, OSError):
            pass
    date_hdr = payload_headers.get("Date") or payload_headers.get("date")
    if date_hdr:
        try:
            dt = parsedate_to_datetime(date_hdr)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError):
            pass
    return ""


# ── Build thought from message ──────────────────────────────────────────────

def build_thought(msg: dict, account: str) -> dict | None:
    """Convert a fetched Gmail message dict into a thought dict.
    Returns None if there's no extractable body+subject."""
    payload = msg.get("payload") or {}
    hdrs = headers_dict(payload)

    subject = (hdrs.get("Subject") or "").strip()
    from_raw = hdrs.get("From") or ""
    to_raw = hdrs.get("To") or ""
    cc_raw = hdrs.get("Cc") or ""
    rfc_msg_id = (hdrs.get("Message-ID") or hdrs.get("Message-Id") or "").strip().strip("<>")

    sender = parse_addr_single(from_raw)
    to_list = parse_addr_list(to_raw)
    cc_list = parse_addr_list(cc_raw)

    received_at = parse_received_at(hdrs, msg.get("internalDate"))
    labels = msg.get("labelIds") or []

    body = extract_body(payload)
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS] + "\n[... truncated]"

    snippet = (msg.get("snippet") or "").strip()
    if not body:
        # Some messages (calendar invites, no-text inlines) only have a snippet.
        body = snippet
    if not subject and not body:
        return None

    # Render content. Format mirrors gdrive's prefix style so retrieval can
    # spot the source family at a glance.
    vault = VAULT_NAME[account]
    when = received_at or "(unknown date)"
    prefix = f"[Gmail: {vault} | {when} | {sender or '(no sender)'} → {subject or '(no subject)'}]"
    header_block = (
        f"From: {from_raw}\n"
        f"To: {to_raw}\n"
        + (f"Cc: {cc_raw}\n" if cc_raw else "")
        + f"Date: {received_at}\n"
        f"Subject: {subject}\n"
    )
    content = f"{prefix}\n{header_block}\n{body}".strip()

    metadata = {
        "source": "gmail",
        "account": account,
        "vault": vault,
        "thread_id": msg.get("threadId"),
        "message_id": msg.get("id"),
        "rfc_message_id": rfc_msg_id,
        "from": sender,
        "to": to_list,
        "cc": cc_list,
        "subject": subject,
        "received_at": received_at,
        "labels": labels,
    }

    return {
        "content": content,
        "fingerprint": content_fingerprint(content),
        "metadata": metadata,
        "created_at": received_at or None,
    }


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


# ── Per-account processing ──────────────────────────────────────────────────

def process_account(account: str, args, sync_log: dict, db_conn) -> dict:
    """Process one account. Returns stats dict (and a 'samples' list when
    --dry-run for the report)."""
    stats = {
        "listed": 0, "fetched": 0, "skipped_unchanged": 0,
        "no_body": 0, "secrets_skipped": 0,
        "embed_failures": 0, "insert_failures": 0,
        "inserted": 0, "duplicates": 0, "fetch_failures": 0,
    }
    samples: list[dict] = []  # used in dry-run / report

    account_log = sync_log.setdefault(account, {"messages": {}})
    msgs_log: dict = account_log["messages"]

    print(f"\n=== account: {account} ===")

    # Build query
    query = PRIMARY_INBOX_QUERY
    if args.after:
        query = f'{query} after:{args.after.replace("-", "/")}'

    if args.verbose:
        print(f"  query: {query}")

    # List
    try:
        msg_stubs = gws_list_messages(account, query, verbose=args.verbose)
    except RuntimeError as e:
        print(f"  ERROR listing {account}: {e}", file=sys.stderr)
        # spec 001 T-105: account-level failure must surface in the exit code —
        # pre-fix this returned zeroed stats and the run exited 0 (green cron
        # on auth expiry).
        stats["account_failed"] = 1
        return {"stats": stats, "samples": samples}

    print(f"  listed {len(msg_stubs)} messages matching primary-inbox filter")
    stats["listed"] = len(msg_stubs)

    # Apply --limit
    if args.limit and args.limit > 0:
        msg_stubs = msg_stubs[: args.limit]

    for i, stub in enumerate(msg_stubs):
        msg_id = stub["id"]

        # Dedup via sync log (we use historyId/internalDate as the freshness
        # signal — for now just presence in the log = skip; Gmail messages are
        # immutable except for label changes which we ignore on resync).
        if msg_id in msgs_log and not args.force:
            stats["skipped_unchanged"] += 1
            if args.verbose:
                print(f"  [{i+1}/{len(msg_stubs)}] skip (already imported): {msg_id}")
            continue

        # Fetch full message
        msg = gws_get_message_full(account, msg_id)
        if msg is None:
            stats["fetch_failures"] += 1
            continue
        stats["fetched"] += 1

        thought = build_thought(msg, account)
        if thought is None:
            stats["no_body"] += 1
            if args.verbose:
                print(f"  [{i+1}/{len(msg_stubs)}] skip (no body/subject): {msg_id}")
            continue

        if args.verbose or args.dry_run:
            md = thought["metadata"]
            print(
                f"  [{i+1}/{len(msg_stubs)}] {md['received_at'][:19] or '????'} "
                f"{md['from'][:35]:35s}  thread={md['thread_id']}  "
                f"subj={md['subject'][:50]!r}"
            )

        # Secret scan (mandatory unless --no-secret-scan)
        if not args.no_secret_scan:
            secret = scan_for_secrets(thought["content"])
            if secret:
                stats["secrets_skipped"] += 1
                print(f"    SKIPPED (secret: {secret}): {msg_id} "
                      f"subj={thought['metadata']['subject'][:60]!r}",
                      file=sys.stderr)
                continue

        if args.dry_run:
            samples.append({
                "metadata": thought["metadata"],
                "content_preview": thought["content"][:400],
                "content_chars": len(thought["content"]),
            })
            continue

        # spec 001 T-105: honor --no-embed (was declared but ignored — drift
        # from the calendar/gdrive siblings). Vector-less rows are repairable
        # via import-obsidian.py --repair-missing-embeddings.
        embedding = None
        if not args.no_embed:
            embedding = generate_embedding(thought["content"], EMBEDDING_API_KEY)
            if not embedding:
                stats["embed_failures"] += 1
                continue
            time.sleep(0.15)

        result = insert_thought(
            content=thought["content"],
            embedding=embedding,
            metadata=thought["metadata"],
            conn=db_conn,
            created_at=thought.get("created_at"),
            fingerprint=thought.get("fingerprint"),
        )
        if result == "inserted":
            stats["inserted"] += 1
        elif result == "duplicate":
            stats["duplicates"] += 1
        else:
            stats["insert_failures"] += 1
            # spec 001 T-105: do NOT record a failed insert in the sync log —
            # pre-fix it was logged as imported and skipped on every later run
            # (data silently missing forever). Unlogged → next run retries.
            continue

        msgs_log[msg_id] = {
            "thread_id": msg.get("threadId"),
            "internal_date": msg.get("internalDate"),
            "imported_at": datetime.now(tz=timezone.utc).isoformat(),
        }

        if (i + 1) % 25 == 0:
            print(f"    progress: {i+1}/{len(msg_stubs)} "
                  f"(inserted={stats['inserted']}, dup={stats['duplicates']})",
                  flush=True)

    return {"stats": stats, "samples": samples}


# ── Report ──────────────────────────────────────────────────────────────────

def write_report(account: str, result: dict, args) -> Path:
    stats = result["stats"]
    samples = result["samples"]
    out = REPORT_DIR / f"gmail-import-report-{account}.md"
    lines = [
        f"# Gmail import report — {account}",
        "",
        f"- generated: {datetime.now(tz=timezone.utc).isoformat()}",
        f"- mode: {'dry-run' if args.dry_run else 'live'}",
        f"- query: `{PRIMARY_INBOX_QUERY}`"
        + (f" + after:{args.after}" if args.after else ""),
        f"- limit: {args.limit or '(none)'}",
        "",
        "## Stats",
        "",
    ]
    for k, v in stats.items():
        lines.append(f"- {k}: {v}")

    if samples:
        lines.append("")
        lines.append(f"## Sample messages (first {len(samples)})")
        lines.append("")
        for s in samples:
            md = s["metadata"]
            lines.append(f"### {md.get('subject') or '(no subject)'}")
            lines.append("")
            lines.append(f"- **from:** {md.get('from')}")
            lines.append(f"- **to:** {', '.join(md.get('to') or [])}")
            if md.get("cc"):
                lines.append(f"- **cc:** {', '.join(md['cc'])}")
            lines.append(f"- **received_at:** {md.get('received_at')}")
            lines.append(f"- **thread_id:** {md.get('thread_id')}")
            lines.append(f"- **message_id:** {md.get('message_id')}")
            lines.append(f"- **labels:** {', '.join(md.get('labels') or [])}")
            lines.append(f"- **content chars:** {s['content_chars']}")
            lines.append("")
            lines.append("```")
            lines.append(s["content_preview"])
            lines.append("```")
            lines.append("")

    out.write_text("\n".join(lines))
    return out


# ── Main ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Import Gmail messages into Open Brain (self-hosted)."
    )
    parser.add_argument("--account", default="both",
                        choices=["work", "personal", "both"],
                        help="Which Gmail account(s) to import (default: both)")
    parser.add_argument("--after", type=str, default="",
                        help="Only messages after YYYY-MM-DD (default: no cutoff).")
    parser.add_argument("--limit", type=int, default=0,
                        help="Process only the first N messages per account.")
    parser.add_argument("--dry-run", action="store_true",
                        help="List + parse only; no embeds, no DB inserts.")
    parser.add_argument("--force", action="store_true",
                        help="Re-import even if sync log says already imported.")
    parser.add_argument("--no-embed", action="store_true",
                        help="Skip embeddings (debug; inserts null vectors).")
    parser.add_argument("--no-secret-scan", action="store_true",
                        help="Disable PII / secret detection (NOT recommended).")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--report", action="store_true",
                        help="Write per-account import-report markdown.")
    args = parser.parse_args()

    if args.after:
        try:
            datetime.strptime(args.after, "%Y-%m-%d")
        except ValueError:
            print(f"Error: --after must be YYYY-MM-DD, got {args.after}",
                  file=sys.stderr)
            sys.exit(1)

    # Open Postgres connection (skipped on dry-run)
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

        # Preflight embedding probe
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

    all_results: dict[str, dict] = {}
    for acct in accounts:
        all_results[acct] = process_account(acct, args, sync_log, db_conn)

    if not args.dry_run:
        save_sync_log(sync_log)
        if db_conn is not None:
            db_conn.close()

    # Optional report
    if args.report:
        for acct, result in all_results.items():
            path = write_report(acct, result, args)
            print(f"  report written: {path}")

    # Summary
    print("\n=== IMPORT COMPLETE ===")
    for acct, result in all_results.items():
        s = result["stats"]
        print(f"  {acct}:")
        for k, v in s.items():
            if v:
                print(f"    {k:22s} {v}")

    # spec 001 T-105: embed failures + whole-account failures count too —
    # pre-fix a token-expired account printed ERROR and exited 0.
    any_fail = any(
        result["stats"].get("insert_failures", 0)
        or result["stats"].get("fetch_failures", 0)
        or result["stats"].get("embed_failures", 0)
        or result["stats"].get("account_failed", 0)
        for result in all_results.values()
    )
    sys.exit(1 if any_fail else 0)


if __name__ == "__main__":
    main()
