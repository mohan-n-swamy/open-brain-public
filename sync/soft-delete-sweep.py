#!/usr/bin/env python3
"""
soft-delete-sweep.py — remove Open Brain chunks whose source Obsidian note
no longer exists on disk.

When Mohan deletes a note from a vault (KnowledgeGarden or engineering hub), the
incremental sync (`openbrain-sync.sh` → `import-obsidian.py`) does NOT
remove the existing chunks — it only inserts/updates. Over time this
creates ghost knowledge: queries return content for notes that have
been intentionally deleted.

Strategy
--------
For each vault:
  1. Walk the filesystem, collect the set of current note titles
     (filename without `.md`, mirroring the importer's title convention
     in `iter_notes()` of import-obsidian.py).
  2. Query Postgres for the set of (vault, title) currently indexed
     under `metadata->>'source' = 'obsidian'`.
  3. Compute set difference: titles in DB but not on disk → orphans.
  4. Delete chunks for those orphans (vault-scoped).

Safety
------
- Default mode is dry-run. The user MUST pass `--commit` to actually
  delete. This mirrors how dangerous destructive jobs (rm, drop) get
  gated.
- The DELETE is wrapped in a single transaction; on any error we
  rollback. Either every orphan in the run goes or none do.
- The DELETE filter is anchored on `metadata->>'source' = 'obsidian'`
  so iOS captures, macbook-air-archive imports, gdrive dumps, etc. are
  never touched even if they happen to share a title.
- We print every (vault, title) we plan to delete BEFORE issuing the
  statement, so an aborted run still leaves a paper trail in stdout.

Usage
-----
  python soft-delete-sweep.py                       # dry-run, all vaults
  python soft-delete-sweep.py --commit              # actually delete
  python soft-delete-sweep.py --vault knowledge_garden      # one vault only
  python soft-delete-sweep.py --json                # machine-readable
  python soft-delete-sweep.py --max-deletes 100     # safety circuit-breaker

Connection
----------
Reads DB_HOST / DB_PORT / DB_NAME / DB_USER / DB_PASSWORD from the
environment (same convention as `import-obsidian.py` and
`gdrive-import.py`). The wrapper script `openbrain-soft-delete.sh`
sources `vendor/obsidian-vault-import/.env` and opens the SSH tunnel
to the VPS Postgres.

Exit codes
----------
  0 — success (dry-run or commit)
  1 — connection / query / vault-walk error
  2 — circuit-breaker tripped (would have deleted more than --max-deletes)
"""

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

import psycopg2

# Vault registry — name → on-disk path. Names MUST match the
# `metadata.vault` strings the importer writes (see openbrain-sync.sh:
# `--vault knowledge_garden` and `--vault engineering-hub`).
# The same env vars as local-bin openbrain-sync.sh, so the sweep walks what the sync indexed. macOS keeps
# its paths; Linux (worker_node, where Open Brain lives) reads ~/vaults, where vault-sync keeps both vaults.
def _default_vaults() -> dict[str, Path]:
    if sys.platform == "darwin":
        knowledge_garden = ("/Users/developer/Library/Mobile Documents/"
                    "iCloud~md~obsidian/Documents/KnowledgeGarden")
        code = "/Users/developer/engineering hub"
    else:
        knowledge_garden = Path.home() / "vaults" / "KnowledgeGarden"
        code = Path.home() / "vaults" / "engineering-hub"
    return {
        "knowledge_garden": Path(os.environ.get("KNOWLEDGE_VAULT") or knowledge_garden),
        "engineering-hub": Path(os.environ.get("engineering_hub") or code),
    }


VAULTS: dict[str, Path] = _default_vaults()

# More roots indexed under a vault's label: openbrain-sync indexes ~/.agents/specs as engineering-hub with
# --path-prefix agents-specs. Titles are filename stems, so without these roots every specs chunk would
# read as an orphan of the engineering-hub walk and be deleted. A missing extra root is skipped; it can only
# add titles, so it never causes a delete.
EXTRA_ROOTS: dict[str, list[Path]] = {
    "engineering-hub": [Path(os.environ.get("AGENTS_SPECS") or Path.home() / ".agents" / "specs")],
}

# Mirror the importer's skip set (import-obsidian.py:80) so our
# on-disk title set matches what was indexed in the first place.
ALWAYS_SKIP = {".obsidian", ".trash", ".git", "node_modules"}

# Hard ceiling on a single sweep — if the diff is bigger than this,
# something is probably wrong (vault unmounted, accidental rename of a
# top-level dir, etc.). Bail out instead of nuking the index.
DEFAULT_MAX_DELETES = 500


@dataclass
class VaultReport:
    vault: str
    on_disk_titles: int = 0
    in_db_titles: int = 0
    orphan_titles: list[str] = field(default_factory=list)
    deleted_chunks: int = 0
    walk_error: str = ""

    def to_dict(self) -> dict:
        return {
            "vault": self.vault,
            "on_disk_titles": self.on_disk_titles,
            "in_db_titles": self.in_db_titles,
            "orphan_count": len(self.orphan_titles),
            "orphan_titles": self.orphan_titles,
            "deleted_chunks": self.deleted_chunks,
            "walk_error": self.walk_error or None,
        }


def walk_vault_titles(vault_root: Path) -> set[str]:
    """Mirror import-obsidian.py:iter_notes() — title = filename
    without the .md suffix. We only care about titles, not paths.

    Two notes with the same filename in different folders collapse to
    the same title in the index (the importer makes no attempt to
    disambiguate beyond `metadata.folder`). For soft-delete that's
    correct: if any file with that title still exists in the vault,
    we keep the chunks.
    """
    titles: set[str] = set()
    for root, dirs, files in os.walk(vault_root):
        # Mutate in place to prune walk (same trick the importer uses)
        dirs[:] = [d for d in dirs if d not in ALWAYS_SKIP and not d.startswith(".")]
        for fname in files:
            if fname.endswith(".md"):
                titles.add(fname[:-3])
    return titles


def on_disk_titles(name: str) -> set[str]:
    """Titles on disk for a vault: its root, plus every extra root that exists."""
    titles = walk_vault_titles(VAULTS[name])
    for extra in EXTRA_ROOTS.get(name, []):
        if extra.is_dir():
            titles |= walk_vault_titles(extra)
    return titles


def fetch_db_titles(conn, vault: str) -> set[str]:
    """Distinct (title) currently indexed for this vault under the
    Obsidian source. We restrict to source='obsidian' so non-vault
    sources (iOS captures, gdrive, archive imports) are out of scope
    for soft-delete entirely — they don't have an on-disk file to
    diff against.
    """
    sql = (
        "SELECT DISTINCT metadata->>'title' AS title "
        "FROM thoughts "
        "WHERE metadata->>'source' = 'obsidian' "
        "  AND metadata->>'vault' = %s "
        "  AND metadata->>'title' IS NOT NULL"
    )
    with conn.cursor() as cur:
        cur.execute(sql, (vault,))
        return {row[0] for row in cur.fetchall() if row[0]}


def delete_orphan_chunks(conn, vault: str, titles: list[str]) -> int:
    """Delete chunks for the given (vault, titles) tuple. Single
    statement, single transaction. Returns the row count.

    The WHERE clause re-asserts source='obsidian' for defence in
    depth — even if the caller somehow passes a non-obsidian title
    that collides, we still won't touch other sources.
    """
    if not titles:
        return 0
    sql = (
        "DELETE FROM thoughts "
        "WHERE metadata->>'source' = 'obsidian' "
        "  AND metadata->>'vault' = %s "
        "  AND metadata->>'title' = ANY(%s)"
    )
    with conn.cursor() as cur:
        cur.execute(sql, (vault, titles))
        return cur.rowcount


def open_db_connection() -> "psycopg2.extensions.connection":
    db_host = os.environ.get("DB_HOST", "localhost")
    db_port = int(os.environ.get("DB_PORT", "5433"))
    db_name = os.environ.get("DB_NAME", "openbrain")
    db_user = os.environ.get("DB_USER", "postgres")
    db_password = os.environ.get("DB_PASSWORD", "")
    if not db_password:
        print(
            "Error: DB_PASSWORD not set. Source "
            "vendor/obsidian-vault-import/.env or export it.",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        return psycopg2.connect(
            host=db_host,
            port=db_port,
            dbname=db_name,
            user=db_user,
            password=db_password,
            connect_timeout=10,
        )
    except psycopg2.Error as e:
        print(f"DB connect failed: {e}", file=sys.stderr)
        sys.exit(1)


def format_human_report(report: VaultReport, committed: bool) -> str:
    if report.walk_error:
        return (
            f"[{report.vault}] WALK ERROR: {report.walk_error}\n"
            f"           skipped — no DB changes attempted"
        )
    verb = "deleted" if committed else "would delete"
    lines = [
        f"[{report.vault}] on-disk titles: {report.on_disk_titles}, "
        f"in-DB titles: {report.in_db_titles}, "
        f"orphans: {len(report.orphan_titles)}, "
        f"{verb} chunks: {report.deleted_chunks}",
    ]
    if report.orphan_titles:
        lines.append(f"  orphan titles ({verb}):")
        for t in sorted(report.orphan_titles):
            lines.append(f"    - {t}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument(
        "--vault",
        choices=list(VAULTS.keys()),
        action="append",
        default=None,
        help="Vault name to sweep (can be passed multiple times). "
        "Default: all registered vaults.",
    )
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Actually issue DELETEs. Without this flag the script "
        "runs in dry-run mode (default — safety).",
    )
    parser.add_argument(
        "--max-deletes",
        type=int,
        default=DEFAULT_MAX_DELETES,
        help=f"Abort if total chunks to delete exceeds N "
        f"(default {DEFAULT_MAX_DELETES}, circuit-breaker for "
        f"vault-unmounted / mass-rename scenarios).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON to stdout (overrides human format).",
    )
    args = parser.parse_args()

    selected = args.vault if args.vault else list(VAULTS.keys())

    # Validate vault paths first — fail fast if a vault is unmounted,
    # to avoid the case where `walk_vault_titles` returns an empty set
    # and we then "orphan" every chunk in that vault.
    for name in selected:
        path = VAULTS[name]
        if not path.is_dir():
            print(
                f"FATAL: vault '{name}' path not found: {path}\n"
                f"       refusing to proceed (would falsely orphan all chunks).",
                file=sys.stderr,
            )
            sys.exit(1)

    conn = open_db_connection()
    reports: list[VaultReport] = []

    try:
        # Phase 1: gather. No writes.
        for name in selected:
            r = VaultReport(vault=name)
            try:
                on_disk = on_disk_titles(name)
            except OSError as e:
                r.walk_error = str(e)
                reports.append(r)
                continue
            in_db = fetch_db_titles(conn, name)
            orphans = sorted(in_db - on_disk)
            r.on_disk_titles = len(on_disk)
            r.in_db_titles = len(in_db)
            r.orphan_titles = orphans
            reports.append(r)

        # Phase 1.5: print plan BEFORE any writes (so an aborted commit
        # still leaves the orphan list in the log).
        if not args.json:
            mode = "COMMIT" if args.commit else "DRY-RUN"
            print(f"=== soft-delete-sweep ({mode}) ===")
            for r in reports:
                # Pre-print without deleted_chunks (still 0 here)
                print(format_human_report(r, committed=False))
                print()

        # Circuit-breaker: count titles, not chunks (chunks unknown
        # until DELETE returns rowcount). Per-title chunk counts can
        # easily be 5-30, so the title ceiling is the conservative gate.
        total_orphan_titles = sum(len(r.orphan_titles) for r in reports)
        if total_orphan_titles > args.max_deletes:
            print(
                f"\nCIRCUIT-BREAKER: {total_orphan_titles} orphan titles "
                f"exceeds --max-deletes={args.max_deletes}.\n"
                f"Investigate (vault unmounted? mass rename?) and rerun "
                f"with a higher --max-deletes if intentional.",
                file=sys.stderr,
            )
            conn.close()
            sys.exit(2)

        # Phase 2: execute. Single transaction across all vaults so a
        # failure mid-way leaves the index untouched.
        if args.commit:
            try:
                for r in reports:
                    if r.orphan_titles:
                        r.deleted_chunks = delete_orphan_chunks(
                            conn, r.vault, r.orphan_titles
                        )
                conn.commit()
            except psycopg2.Error as e:
                conn.rollback()
                print(f"\nDELETE failed, rolled back: {e}", file=sys.stderr)
                conn.close()
                sys.exit(1)

        # Final output
        if args.json:
            out = {
                "committed": args.commit,
                "max_deletes": args.max_deletes,
                "vaults": [r.to_dict() for r in reports],
            }
            print(json.dumps(out, indent=2))
        else:
            if args.commit:
                print("=== POST-COMMIT ===")
                for r in reports:
                    print(format_human_report(r, committed=True))
                    print()
            else:
                print(
                    "(dry-run — no rows deleted. "
                    "Re-run with --commit to apply.)"
                )
    finally:
        conn.close()

    sys.exit(0)


if __name__ == "__main__":
    main()
