#!/usr/bin/env python3
"""
gdrive-import.py — Import Google Docs from one or both Google accounts into
Open Brain as searchable thoughts.

Scope locked 2026-04-24 (historical diary now under `.rebase-quarantine/2026-07-30/docs/superpowers/STATUS.md`):
  - Google Docs only (no Sheets, PDFs, Slides, or media for now)
  - My Drive only (ownedByMe, trashed=false)
  - Both accounts (work + personal) — dual-account HOME isolation per
    ~/.claude/rules/skill-routing.md
  - All-time backfill (no --after cutoff by default)
  - Daily delta sync — launchd cadence TBD in Phase 5

Reuses the Obsidian importer's chunking / secret-scan / embed / insert
pipeline via importlib (no code duplication; no refactor of that fork).

Usage
-----
  python gdrive-import.py --account work --dry-run --verbose
  python gdrive-import.py --account work --limit 5
  python gdrive-import.py --account both
  python gdrive-import.py --account personal --after 2025-01-01

Env vars (same as Obsidian importer; read from .env file or shell):
  DB_HOST / DB_PORT / DB_NAME / DB_USER / DB_PASSWORD
  EMBEDDING_API_BASE / EMBEDDING_API_KEY / EMBEDDING_MODEL

Exit code: 0 on success, 1 on any per-doc failure aborting the run.
"""

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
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
chunk_by_headings = obs.chunk_by_headings
word_count = obs.word_count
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

# Drive query: Google Docs, owned-by-me, not in Trash.
DRIVE_QUERY = 'mimeType="application/vnd.google-apps.document" and "me" in owners and trashed=false'

# Fields we want per file (keep narrow — every field costs bytes and quota)
DRIVE_FIELDS = "nextPageToken, files(id,name,parents,modifiedTime,createdTime,webViewLink)"

# Sync log lives next to this script
SYNC_LOG_PATH = _this.parent / "gdrive-sync-log.json"

# Chunking threshold for whole-doc fallback (from obs fork)
WHOLE_NOTE_THRESHOLD = obs.WHOLE_NOTE_THRESHOLD

# Retry / rate-limit constants
MAX_RETRIES = 3
RETRY_BACKOFF = 2


# ── gws CLI wrapper ─────────────────────────────────────────────────────────

def _gws_env(account: str) -> dict:
    home = ACCOUNT_HOMES[account]
    env = os.environ.copy()
    env["HOME"] = home
    env["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"] = "file"
    return env


def gws_list_docs(account: str, after: str | None = None, verbose: bool = False) -> list[dict]:
    """List all Google Docs owned by me in the given account's My Drive."""
    q = DRIVE_QUERY
    if after:
        q = f'{q} and modifiedTime > "{after}T00:00:00"'

    params = json.dumps({"q": q, "pageSize": 1000, "fields": DRIVE_FIELDS})
    cmd = [
        "gws", "drive", "files", "list",
        "--params", params,
        "--page-all", "--page-limit", "50",
    ]
    if verbose:
        print(f"  [gws {account}] listing docs...", flush=True)

    result = subprocess.run(
        cmd, env=_gws_env(account),
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip()
        raise RuntimeError(f"gws list failed on {account}: {stderr}")

    # NDJSON: one page per line
    docs = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            page = json.loads(line)
        except json.JSONDecodeError as e:
            print(f"  WARN: skipping malformed page: {e}", file=sys.stderr)
            continue
        for f in page.get("files", []):
            docs.append(f)
    return docs


def gws_get_folder_name(account: str, folder_id: str) -> str | None:
    """Resolve a folder ID to its name (one extra API call per unique folder)."""
    params = json.dumps({"fileId": folder_id, "fields": "name"})
    cmd = ["gws", "drive", "files", "get", "--params", params]
    result = subprocess.run(
        cmd, env=_gws_env(account),
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout).get("name")
    except json.JSONDecodeError:
        return None


def gws_export_doc_markdown(account: str, file_id: str) -> str | None:
    """Export a Google Doc as text/markdown via `gws drive files export`.

    Markdown preserves heading structure so the heading chunker works.
    Falls back to text/plain if markdown export fails.
    """
    for mime in ("text/markdown", "text/plain"):
        params = json.dumps({"fileId": file_id, "mimeType": mime})
        cmd = ["gws", "drive", "files", "export", "--params", params]
        result = subprocess.run(
            cmd, env=_gws_env(account),
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0 and result.stdout:
            return result.stdout
        # Log and try next mime type
        if result.stderr and "not supported" not in result.stderr.lower():
            print(f"  WARN: export {file_id} as {mime} failed: {result.stderr.strip()[:120]}",
                  file=sys.stderr)
    return None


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


# ── Per-doc processing ──────────────────────────────────────────────────────

def chunk_doc(title: str, md_body: str) -> list[dict]:
    """Chunk a Doc's markdown export into thoughts.

    Mirrors the Obsidian importer's rules: short docs → one thought, otherwise
    split by `##` / `###` headings.
    """
    if word_count(md_body) < WHOLE_NOTE_THRESHOLD:
        return [{"section": "", "content": md_body.strip()}]
    return chunk_by_headings(md_body, title)


def build_thought(chunk: dict, doc: dict, folder_path: str, account: str) -> dict:
    section_part = f" > {chunk['section']}" if chunk.get("section") else ""
    prefix = f"[Gdrive: {doc['name']} | {folder_path}{section_part}]"
    content = f"{prefix} {chunk['content']}"
    metadata = {
        "source": "gdrive",
        "account": account,
        "drive_file_id": doc["id"],
        "name": doc["name"],
        "folder_path": folder_path,
        "modified_time": doc.get("modifiedTime"),
        "created_time": doc.get("createdTime"),
        "web_link": doc.get("webViewLink"),
    }
    if chunk.get("section"):
        metadata["section"] = chunk["section"]
    return {
        "content": content,
        "fingerprint": content_fingerprint(content),
        "metadata": metadata,
        "created_at": doc.get("createdTime") or doc.get("modifiedTime"),
    }


# ── Main ────────────────────────────────────────────────────────────────────

def process_account(account: str, args, sync_log: dict, db_conn) -> dict:
    """Process one account. Returns stats dict."""
    stats = {"scanned": 0, "skipped_unchanged": 0, "short": 0,
             "chunks": 0, "inserted": 0, "duplicates": 0,
             "secrets_skipped": 0, "embed_failures": 0, "insert_failures": 0,
             "export_failures": 0}

    account_log = sync_log.setdefault(account, {"files": {}})
    files_log: dict = account_log["files"]

    print(f"\n=== account: {account} ===")

    # List
    try:
        docs = gws_list_docs(account, after=args.after or None, verbose=args.verbose)
    except RuntimeError as e:
        print(f"  ERROR listing {account}: {e}", file=sys.stderr)
        # spec 001 T-105: surface account-level failure in the exit code.
        stats["account_failed"] = 1
        return stats

    print(f"  found {len(docs)} docs matching My Drive / Docs / owned-by-me / not-trashed")
    stats["scanned"] = len(docs)

    # Resolve parent folder names lazily (one call per unique folder id)
    folder_name_cache: dict[str, str] = {"root": "My Drive"}

    # Apply limit
    if args.limit and args.limit > 0:
        docs = docs[:args.limit]

    for i, doc in enumerate(docs):
        did = doc["id"]

        # Dedup via sync log (modified_time unchanged)
        prev = files_log.get(did)
        if prev and prev.get("modified_time") == doc.get("modifiedTime") and not args.force:
            stats["skipped_unchanged"] += 1
            if args.verbose:
                print(f"  [{i+1}/{len(docs)}] unchanged: {doc['name']}")
            continue

        # Resolve folder name
        parents = doc.get("parents") or []
        folder_id = parents[0] if parents else "root"
        folder_name = folder_name_cache.get(folder_id)
        if folder_name is None:
            folder_name = gws_get_folder_name(account, folder_id) or "(unknown)"
            folder_name_cache[folder_id] = folder_name
        folder_path = folder_name

        if args.verbose:
            print(f"  [{i+1}/{len(docs)}] {doc['name']}  ({folder_path})")

        if args.dry_run:
            continue

        # Export markdown
        md = gws_export_doc_markdown(account, did)
        if md is None:
            print(f"    EXPORT FAILED: {doc['name']} ({did})", file=sys.stderr)
            stats["export_failures"] += 1
            continue

        # Chunk
        chunks = chunk_doc(doc["name"], md)
        if not chunks:
            stats["short"] += 1
            continue
        stats["chunks"] += len(chunks)

        # For each chunk: scan secrets → embed → insert
        # spec 001 T-105: doc-atomic logging — any failed chunk keeps the doc
        # out of the sync log so the next run retries the whole doc (matches
        # the obsidian importer's note-atomic supersession discipline).
        doc_failed = False
        for chunk in chunks:
            thought = build_thought(chunk, doc, folder_path, account)

            if not args.no_secret_scan:
                secret = scan_for_secrets(thought["content"])
                if secret:
                    stats["secrets_skipped"] += 1
                    print(f"    SKIPPED (secret: {secret}): {doc['name']}", file=sys.stderr)
                    continue

            embedding = None
            if not args.no_embed:
                embedding = generate_embedding(thought["content"], EMBEDDING_API_KEY)
                if not embedding:
                    stats["embed_failures"] += 1
                    doc_failed = True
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
                doc_failed = True

        if doc_failed:
            continue

        # Record in sync log (after the whole doc processed cleanly)
        files_log[did] = {
            "modified_time": doc.get("modifiedTime"),
            "thoughts_created": len(chunks),
            "imported_at": datetime.now(tz=timezone.utc).isoformat(),
        }

        # Progress every 10 docs
        if (i + 1) % 10 == 0:
            print(f"    progress: {i+1}/{len(docs)} docs processed "
                  f"(inserted={stats['inserted']}, dup={stats['duplicates']})",
                  flush=True)

    return stats


def main():
    parser = argparse.ArgumentParser(
        description="Import Google Docs into Open Brain (self-hosted, local Ollama)."
    )
    parser.add_argument("--account", required=True, choices=["work", "personal", "both"])
    parser.add_argument("--dry-run", action="store_true",
                        help="List + plan only; no exports, embeds, or inserts.")
    parser.add_argument("--limit", type=int, default=0,
                        help="Process only the first N docs per account.")
    parser.add_argument("--after", type=str, default="",
                        help="Only docs modified after YYYY-MM-DD.")
    parser.add_argument("--force", action="store_true",
                        help="Re-import even if sync log says unchanged.")
    parser.add_argument("--no-embed", action="store_true",
                        help="Skip embedding generation (debug only; inserts null vectors).")
    parser.add_argument("--no-secret-scan", action="store_true",
                        help="Disable secret detection (not recommended).")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    # Date format sanity
    if args.after:
        try:
            datetime.strptime(args.after, "%Y-%m-%d")
        except ValueError:
            print(f"Error: --after must be YYYY-MM-DD, got {args.after}", file=sys.stderr)
            sys.exit(1)

    # Open Postgres connection via the obs fork's pattern (read env directly)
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

        # Preflight embedding — catches cold-ollama / dim mismatch fast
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

    # Summary
    print("\n=== IMPORT COMPLETE ===")
    for acct, s in all_stats.items():
        print(f"  {acct}:")
        for k, v in s.items():
            if v:
                print(f"    {k:22s} {v}")

    # Non-zero exit if any failures (spec 001 T-105: embed + account-level too)
    any_fail = any(
        s.get("insert_failures", 0)
        or s.get("export_failures", 0)
        or s.get("embed_failures", 0)
        or s.get("account_failed", 0)
        for s in all_stats.values()
    )
    sys.exit(1 if any_fail else 0)


if __name__ == "__main__":
    main()
