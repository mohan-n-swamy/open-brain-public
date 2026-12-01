#!/usr/bin/env python3
"""
active-revision-lint.py — detect multiple active Open Brain chunks for one
stable Obsidian source key.

The Obsidian importer writes metadata.source_key for each note chunk position
and marks superseded revisions stale. More than one non-stale row for a
source_key means revision supersession failed or was interrupted.

Read-only. Exit 0 when clean, 1 when duplicates or uncovered legacy chunks
exist, 2 on connection error.
"""

import argparse
import json
import os
import sys

import psycopg2


def open_connection():
    return psycopg2.connect(
        host=os.environ.get("DB_HOST", "localhost"),
        port=int(os.environ.get("DB_PORT", "5433")),
        dbname=os.environ.get("DB_NAME", "openbrain"),
        user=os.environ.get("DB_USER", "postgres"),
        password=os.environ.get("DB_PASSWORD") or sys.exit("FATAL: DB_PASSWORD not set"),
        connect_timeout=10,
    )


def find_duplicate_active_source_keys(conn, vault: str | None = None) -> list[dict]:
    conditions = [
        "metadata->>'source' = 'obsidian'",
        "metadata->>'source_key' IS NOT NULL",
        "(metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')",
    ]
    params = []
    if vault:
        conditions.append("metadata->>'vault' = %s")
        params.append(vault)

    sql = f"""
        SELECT
          metadata->>'vault' AS vault,
          metadata->>'note_path' AS note_path,
          metadata->>'section' AS section,
          metadata->>'source_key' AS source_key,
          COUNT(*) AS active_count,
          ARRAY_AGG(id ORDER BY id) AS chunk_ids
        FROM thoughts
        WHERE {' AND '.join(conditions)}
        GROUP BY
          metadata->>'vault',
          metadata->>'note_path',
          metadata->>'section',
          metadata->>'source_key'
        HAVING COUNT(*) > 1
        ORDER BY active_count DESC, vault, note_path, section
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return [
            {
                "vault": row[0],
                "note_path": row[1],
                "section": row[2],
                "source_key": row[3],
                "active_count": row[4],
                "chunk_ids": row[5],
            }
            for row in cur.fetchall()
        ]


def find_active_chunks_without_source_key(conn, vault: str | None = None) -> list[dict]:
    conditions = [
        "metadata->>'source' = 'obsidian'",
        "metadata->>'source_key' IS NULL",
        "(metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')",
    ]
    params = []
    if vault:
        conditions.append("metadata->>'vault' = %s")
        params.append(vault)

    sql = f"""
        SELECT
          metadata->>'vault' AS vault,
          metadata->>'folder' AS folder,
          metadata->>'title' AS title,
          COUNT(*) AS active_count,
          ARRAY_AGG(id ORDER BY id) AS chunk_ids
        FROM thoughts
        WHERE {' AND '.join(conditions)}
        GROUP BY
          metadata->>'vault',
          metadata->>'folder',
          metadata->>'title'
        ORDER BY active_count DESC, vault, folder, title
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return [
            {
                "vault": row[0],
                "folder": row[1],
                "title": row[2],
                "active_count": row[3],
                "chunk_ids": row[4],
            }
            for row in cur.fetchall()
        ]


def render_text(duplicates: list[dict], legacy: list[dict] | None = None) -> str:
    legacy = legacy or []
    if not duplicates and not legacy:
        return "OK: all active Obsidian chunks have source keys and no duplicates."

    lines = []
    if duplicates:
        lines.append(f"FAIL: {len(duplicates)} duplicate active Obsidian source keys.")
    for row in duplicates:
        lines.append(
            f"- {row['vault']}:{row['note_path']} > {row['section'] or '(root)'} "
            f"active={row['active_count']} chunks={row['chunk_ids']}"
        )
    if legacy:
        lines.append(f"FAIL: {len(legacy)} active Obsidian notes have chunks without source keys.")
    for row in legacy:
        folder = row["folder"] or "."
        lines.append(
            f"- {row['vault']}:{folder}/{row['title']} "
            f"active={row['active_count']} chunks={row['chunk_ids']}"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vault", help="Optional metadata.vault filter")
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    args = parser.parse_args()

    try:
        conn = open_connection()
        duplicates = find_duplicate_active_source_keys(conn, args.vault)
        legacy = find_active_chunks_without_source_key(conn, args.vault)
        conn.close()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({
            "duplicate_active_source_keys": duplicates,
            "active_chunks_without_source_key": legacy,
        }, indent=2, default=str))
    else:
        print(render_text(duplicates, legacy))
    return 1 if duplicates or legacy else 0


if __name__ == "__main__":
    raise SystemExit(main())
