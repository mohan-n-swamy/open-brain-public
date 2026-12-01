#!/usr/bin/env python3
"""
reclassify-untyped.py — backfill `metadata.type` for chunks that lack it.

Why this exists
---------------
Phase 4 vault backfills (Obsidian → Postgres) inserted rows directly via the
`obsidian-vault-import` recipe, bypassing the MCP server's `capture_thought`
tool. `capture_thought` extracts `type` (and other metadata) via llama3.2:3b
during ingest; the bulk path skipped that, so ~10K chunks have NULL `type`.
This script walks untyped chunks, runs them through the same prompt the live
capture path uses, and writes the result back into the chunk's metadata JSON.

Source-of-truth note
--------------------
The extraction prompt below is copied verbatim from
`vendor/k8s-deployment/index.ts:81-112` (the `extractMetadata` function).
If that prompt changes upstream, mirror the change here. There is no
runtime import — the MCP server is Deno/TypeScript, this is Python — so
the prompt strings must be kept in sync by hand.

Failure semantics
-----------------
On any Ollama / parse / validation failure, the chunk's `type` is left
NULL (no 'unknown' fallback). This makes the script re-runnable: a future
run with an improved classifier can pick up the same chunks and try again.

Usage
-----
  python reclassify-untyped.py --dry-run --limit 5      # preview only
  python reclassify-untyped.py --limit 50               # small live batch
  python reclassify-untyped.py                          # all (slow, ~5-6h CPU)

Connection (env-overridable; defaults match the existing Mac-via-SSH-tunnel
pattern used by gmail-import.py / calendar-import.py):

  DB_HOST          default: localhost           (VPS-direct: openbrain-db)
  DB_PORT          default: 5433                (VPS-direct: 5432)
  DB_NAME          default: openbrain
  DB_USER          default: postgres
  DB_PASSWORD      required
  CHAT_API_BASE    default: http://localhost:11435/v1   (VPS-direct: http://openbrain-embed:11434/v1)
  CHAT_API_KEY     default: ollama              (Ollama doesn't validate; any value works)
  CHAT_MODEL       default: llama3.2:3b         (matches compose/.env)
"""

import argparse
import json
import os
import sys
import time
from typing import Optional

import psycopg2
import psycopg2.extras
import requests


# Verbatim from vendor/k8s-deployment/index.ts:94-100 (extractMetadata system prompt).
EXTRACTION_PROMPT = """Extract metadata from the user's captured thought. Return JSON with:
- "people": array of people mentioned (empty if none)
- "action_items": array of implied to-dos (empty if none)
- "dates_mentioned": array of dates YYYY-MM-DD (empty if none)
- "topics": array of 1-3 short topic tags (always at least one)
- "type": one of "observation", "task", "idea", "reference", "person_note"
Only extract what's explicitly there."""

VALID_TYPES = {"observation", "task", "idea", "reference", "person_note"}


def get_db_conn():
    return psycopg2.connect(
        host=os.environ.get("DB_HOST", "localhost"),
        port=int(os.environ.get("DB_PORT", "5433")),
        dbname=os.environ.get("DB_NAME", "openbrain"),
        user=os.environ.get("DB_USER", "postgres"),
        password=os.environ["DB_PASSWORD"],
        connect_timeout=10,
    )


def extract_type(content: str, chat_base: str, chat_model: str, chat_key: str) -> Optional[str]:
    """Return one of VALID_TYPES, or None on any failure (network / parse / invalid value)."""
    try:
        r = requests.post(
            f"{chat_base}/chat/completions",
            headers={
                "Authorization": f"Bearer {chat_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": chat_model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": EXTRACTION_PROMPT},
                    {"role": "user", "content": content},
                ],
            },
            timeout=180,
        )
        if not r.ok:
            return None
        msg = r.json()["choices"][0]["message"]["content"]
        t = json.loads(msg).get("type")
        return t if t in VALID_TYPES else None
    except (requests.RequestException, ValueError, KeyError, IndexError):
        return None


def main():
    parser = argparse.ArgumentParser(description="Backfill metadata.type for untyped chunks.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print decisions; do not write to DB.")
    parser.add_argument("--limit", type=int, default=0,
                        help="Max chunks to process (0 = all).")
    parser.add_argument("--batch-size", type=int, default=100,
                        help="SELECT batch size (default 100).")
    parser.add_argument("--verbose", action="store_true",
                        help="Print per-chunk type decisions.")
    args = parser.parse_args()

    if "DB_PASSWORD" not in os.environ:
        print("DB_PASSWORD not set. See script header for required env.", file=sys.stderr)
        sys.exit(1)

    chat_base = os.environ.get("CHAT_API_BASE", "http://localhost:11435/v1")
    chat_model = os.environ.get("CHAT_MODEL", "llama3.2:3b")
    chat_key = os.environ.get("CHAT_API_KEY", "ollama")

    print(f"chat: {chat_base}  model: {chat_model}")
    print(f"dry-run: {args.dry_run}  limit: {args.limit or 'unbounded'}  batch: {args.batch_size}")
    print()

    conn = get_db_conn()
    conn.autocommit = False

    processed = typed = failed = skipped = 0
    # H6 fix: track consecutive batches with zero successful classifications.
    # If every row in MAX_ZERO_SUCCESS_BATCHES consecutive batches fails (Ollama
    # down, model flaking, all parse errors), the SELECT would return the same
    # rows forever because failed rows stay NULL. Break instead of looping
    # infinitely.
    MAX_ZERO_SUCCESS_BATCHES = 3
    zero_success_batches = 0
    start = time.time()

    try:
        while True:
            remaining = args.limit - processed if args.limit > 0 else args.batch_size
            batch_size = min(args.batch_size, max(0, remaining)) if args.limit > 0 else args.batch_size
            if batch_size <= 0:
                break

            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                cur.execute(
                    """
                    SELECT id, content
                    FROM thoughts
                    WHERE metadata->>'type' IS NULL OR metadata->>'type' = ''
                    ORDER BY id
                    LIMIT %s
                    """,
                    (batch_size,),
                )
                rows = cur.fetchall()

            if not rows:
                break

            batch_typed = 0  # H6: successes in this batch

            for row in rows:
                chunk_id = row["id"]
                content = row["content"]

                if not content or not content.strip():
                    skipped += 1
                    processed += 1
                    continue

                t = extract_type(content, chat_base, chat_model, chat_key)

                if t is None:
                    failed += 1
                    if args.verbose:
                        print(f"  [{chunk_id}] FAIL — leaving NULL")
                else:
                    typed += 1
                    batch_typed += 1  # H6
                    if args.verbose:
                        snippet = content.replace("\n", " ")[:60]
                        print(f"  [{chunk_id}] {t:<14} {snippet}")
                    if not args.dry_run:
                        with conn.cursor() as ucur:
                            ucur.execute(
                                "UPDATE thoughts "
                                "SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{type}', %s::jsonb) "
                                "WHERE id = %s",
                                (json.dumps(t), chunk_id),
                            )

                processed += 1
                if args.limit > 0 and processed >= args.limit:
                    break

            if not args.dry_run:
                conn.commit()

            elapsed = time.time() - start
            rate = processed / elapsed if elapsed > 0 else 0
            print(f"[progress] processed={processed} typed={typed} failed={failed} "
                  f"skipped={skipped} rate={rate:.2f}/s")

            # H6: infinite-loop guard — if this batch produced no successes,
            # every remaining NULL row is likely unclassifiable right now
            # (Ollama down, model consistently failing, all empty after strip).
            # Abort rather than hammering the same rows forever.
            if batch_typed == 0:
                zero_success_batches += 1
                if zero_success_batches >= MAX_ZERO_SUCCESS_BATCHES:
                    print(
                        f"[abort] {MAX_ZERO_SUCCESS_BATCHES} consecutive batches with 0 "
                        f"successful classifications — stopping to avoid infinite loop. "
                        f"Re-run once the classifier is healthy.",
                        file=sys.stderr,
                    )
                    break
            else:
                zero_success_batches = 0  # reset on any progress

            if args.limit > 0 and processed >= args.limit:
                break
    finally:
        conn.close()

    elapsed = time.time() - start
    print()
    print("=== DONE ===")
    print(f"  processed:  {processed}")
    print(f"  typed:      {typed}")
    print(f"  failed:     {failed}  (left NULL, re-runnable)")
    print(f"  skipped:    {skipped}  (empty content)")
    print(f"  elapsed:    {elapsed:.1f}s ({elapsed/60:.1f} min)")
    if processed > 0:
        print(f"  rate:       {processed/elapsed:.2f} chunks/sec")
        if typed > 0:
            print(f"  hit-rate:   {typed/processed*100:.1f}%")


if __name__ == "__main__":
    main()
