#!/usr/bin/env python3
"""Build the local review spool for unclosed Open Brain MCP captures.

Read-only unless ``--apply`` is explicit.  Closure comes from verified receipts;
``metadata.note_path`` remains importer provenance and is never a predicate.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import psycopg2

sys.path.insert(0, str(Path(__file__).resolve().parent))
from capture_closure import (  # noqa: E402
    Capture,
    ClosureError,
    ReceiptStore,
    open_vault_target,
    pending_captures,
    verify_landing,
)


DEFAULT_MAX_REPORT = 5
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "open-brain"
DEFAULT_RECEIPTS = DEFAULT_STATE_DIR / "capture-closure-receipts.jsonl"
DEFAULT_SPOOL = DEFAULT_STATE_DIR / "capture-closure-pending.json"
DEFAULT_VAULT_ROOTS = {
    "knowledge_garden": Path(
        "/Users/developer/Library/Mobile Documents/"
        "iCloud~md~obsidian/Documents/KnowledgeGarden"
    ),
    "engineering-hub": Path("/Users/developer/engineering hub"),
}


def open_db_connection():
    password = os.environ.get("DB_PASSWORD", "")
    if not password:
        raise RuntimeError("DB_PASSWORD not set")
    return psycopg2.connect(
        host=os.environ.get("DB_HOST", "localhost"),
        port=int(os.environ.get("DB_PORT", "5433")),
        dbname=os.environ.get("DB_NAME", "openbrain"),
        user=os.environ.get("DB_USER", "postgres"),
        password=password,
        connect_timeout=10,
    )


def fetch_active_mcp_captures(conn) -> list[Capture]:
    """Return active native captures without interpreting ``note_path``."""
    sql = """
        SELECT id, content, metadata, created_at
        FROM thoughts
        WHERE metadata->>'source' = 'mcp'
          AND (metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')
        ORDER BY created_at ASC, id ASC
    """
    with conn.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()

    captures: list[Capture] = []
    for capture_id, content, metadata, created_at in rows:
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        captures.append(
            Capture(
                id=str(capture_id),
                content=content,
                source_metadata=dict(metadata or {}),
                created_at=(
                    created_at.isoformat()
                    if hasattr(created_at, "isoformat")
                    else str(created_at) if created_at is not None else None
                ),
            )
        )
    return captures


def capture_to_spool_item(capture: Capture) -> dict[str, Any]:
    created_at = capture.created_at
    if hasattr(created_at, "isoformat"):
        created_at = created_at.isoformat()
    return {
        "capture_id": capture.id,
        "content": capture.content,
        "content_fingerprint": capture.fingerprint,
        "created_at": created_at,
        # Full source metadata is retained, including any original note_path.
        "metadata": dict(capture.source_metadata),
    }


def spool_has_pending(path: Path) -> bool:
    """Conservatively treat unreadable non-empty state as evidence to preserve."""
    if not path.exists():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return path.stat().st_size > 0
    if isinstance(payload, list):
        return bool(payload)
    return bool(payload.get("pending_count", 0) or payload.get("items"))


def atomic_write_private_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically replace ``path`` with a complete owner-readable JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        tmp_path.unlink(missing_ok=True)
        raise


def build_spool(captures: list[Capture]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "pending_count": len(captures),
        "items": [capture_to_spool_item(capture) for capture in captures],
    }


def count_new_pending(captures: list[Capture], *, now: datetime | None = None) -> int:
    threshold = (now or datetime.now(timezone.utc)) - timedelta(hours=24)
    count = 0
    for capture in captures:
        if capture.created_at is None:
            raise ClosureError(f"capture {capture.id} has no created_at")
        try:
            created = datetime.fromisoformat(str(capture.created_at).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ClosureError(f"capture {capture.id} has invalid created_at") from exc
        if created.tzinfo is None:
            raise ClosureError(f"capture {capture.id} created_at has no timezone")
        count += created >= threshold
    return count


def read_valid_spool_captures(path: Path) -> dict[str, Capture] | None:
    """Return prior pending captures only when the complete spool is coherent."""
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        items = payload["items"]
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != 1
            or not isinstance(items, list)
            or payload.get("pending_count") != len(items)
        ):
            return None
        captures: dict[str, Capture] = {}
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("metadata"), dict):
                return None
            capture = Capture(
                id=str(item["capture_id"]),
                content=item["content"],
                source_metadata=item["metadata"],
                created_at=item.get("created_at"),
            )
            if item.get("content_fingerprint") != capture.fingerprint:
                return None
            if capture.id in captures:
                return None
            captures[capture.id] = capture
        return captures
    except (KeyError, OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _receipt_matches_capture(receipt, capture: Capture, roots: Mapping[str, Path]) -> bool:
    if receipt.target_fingerprint != capture.fingerprint:
        return False
    if receipt.disposition == "ephemeral":
        return True
    if receipt.disposition != "landed":
        return False
    root = roots.get(receipt.target_vault or "")
    if root is None or receipt.target_note_path is None:
        return False
    try:
        with open_vault_target(root, receipt.target_note_path) as target:
            verify_landing(target.read_text(encoding="utf-8"), capture)
            return target.parent_binding_matches()
    except (ClosureError, OSError, UnicodeError):
        return False


def run_guard(
    conn,
    receipt_store: ReceiptStore,
    spool_path: Path,
    *,
    apply: bool = False,
    max_report: int = DEFAULT_MAX_REPORT,
    accept_empty: bool = False,
    accept_shrink: bool = False,
    vault_roots: Mapping[str, Path] | None = None,
) -> tuple[int, dict[str, Any]]:
    if max_report < 1:
        raise ValueError("max_report must be at least 1")
    if accept_empty and not apply:
        raise ValueError("accept_empty requires apply=True")
    if accept_shrink and not apply:
        raise ValueError("accept_shrink requires apply=True")

    prior_captures = read_valid_spool_captures(spool_path)
    active = fetch_active_mcp_captures(conn)
    if (
        not active
        and spool_has_pending(spool_path)
        and prior_captures is None
        and not (accept_empty or accept_shrink)
    ):
        return 3, {
            "status": "anomalous_empty",
            "mode": "apply" if apply else "dry-run",
            "active_count": 0,
            "pending_count": None,
            "landed_count": None,
            "ephemeral_count": None,
            "rejected_count": 0,
            "failed_count": 1,
            "reported_count": 0,
            "spool_written": False,
            "spool_preserved": True,
        }

    receipts = receipt_store.all()
    active_by_id = {capture.id: capture for capture in active}
    roots = dict(DEFAULT_VAULT_ROOTS if vault_roots is None else vault_roots)
    candidates = dict(prior_captures or {})
    candidates.update(active_by_id)
    mismatched_receipts = []
    verified_receipt_ids: set[str] = set()
    for receipt in receipts:
        capture = candidates.get(receipt.capture_id)
        if capture is None:
            continue
        if not _receipt_matches_capture(receipt, capture, roots):
            mismatched_receipts.append(receipt)
            continue
        verified_receipt_ids.add(receipt.capture_id)
    verified_receipts = [receipt for receipt in receipts if receipt not in mismatched_receipts]
    pending = list(pending_captures(active, verified_receipts))
    pending_ids = {capture.id for capture in pending}
    prior_ids = set(prior_captures or {})
    unexplained_removed_ids = sorted(
        prior_ids - pending_ids - verified_receipt_ids
    )
    accepted_shrink = bool(
        unexplained_removed_ids and (accept_shrink or (not active and accept_empty))
    )
    if unexplained_removed_ids and not accepted_shrink:
        return 5, {
            "status": "anomalous_shrink",
            "mode": "apply" if apply else "dry-run",
            "active_count": len(active),
            "pending_count": len(pending),
            "landed_count": None,
            "ephemeral_count": None,
            "rejected_count": 0,
            "failed_count": len(unexplained_removed_ids),
            "reported_count": min(len(unexplained_removed_ids), max_report),
            "spool_written": False,
            "spool_preserved": spool_path.exists(),
            "unexplained_removed_ids": unexplained_removed_ids[:max_report],
        }
    active_ids = set(active_by_id)
    landed_count = sum(
        receipt.capture_id in active_ids and receipt.disposition == "landed"
        for receipt in verified_receipts
    )
    ephemeral_count = sum(
        receipt.capture_id in active_ids and receipt.disposition == "ephemeral"
        for receipt in verified_receipts
    )
    payload = build_spool(pending)
    if apply:
        atomic_write_private_json(spool_path, payload)

    accepted_empty = bool(accept_empty and not active)
    return (4 if mismatched_receipts else 0), {
        "status": (
            "receipt_mismatch"
            if mismatched_receipts
            else "accepted_shrink" if accepted_shrink
            else "accepted_empty" if accepted_empty else "ok"
        ),
        "mode": "apply" if apply else "dry-run",
        "active_count": len(active),
        "closed_count": len(active) - len(pending),
        "pending_count": len(pending),
        "new_pending_24h": count_new_pending(pending),
        "landed_count": landed_count,
        "ephemeral_count": ephemeral_count,
        "rejected_count": 0,
        "failed_count": len(mismatched_receipts),
        "reported_count": min(len(pending), max_report),
        "max_report": max_report,
        "spool_path": str(spool_path),
        "spool_written": apply,
        "spool_preserved": not apply and spool_path.exists(),
        "reported_capture_ids": [
            capture.id for capture in pending[:max_report]
        ],
        "mismatched_receipt_ids": [
            receipt.capture_id for receipt in mismatched_receipts[:max_report]
        ],
        "unexplained_removed_ids": unexplained_removed_ids[:max_report],
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--receipts", type=Path, default=DEFAULT_RECEIPTS)
    parser.add_argument("--spool", type=Path, default=DEFAULT_SPOOL)
    parser.add_argument(
        "--max-report", type=int, default=DEFAULT_MAX_REPORT,
        help="Maximum capture IDs included in output; full pending count/spool remain complete.",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Write the spool. Default is dry-run and performs no state change.",
    )
    parser.add_argument(
        "--accept-empty",
        action="store_true",
        help="With --apply, explicitly accept a terminal zero-row result and clear the spool.",
    )
    parser.add_argument(
        "--accept-shrink",
        action="store_true",
        help="With --apply, explicitly accept unexplained removal from a prior valid spool.",
    )
    parser.add_argument(
        "--legacy-line",
        action="store_true",
        help="Also print the CAPTURE-CLOSURE status line consumed by ob-thin-maintain.sh.",
    )
    args = parser.parse_args(argv)
    if args.accept_empty and not args.apply:
        parser.error("--accept-empty requires --apply")
    if args.accept_shrink and not args.apply:
        parser.error("--accept-shrink requires --apply")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    conn = None
    try:
        conn = open_db_connection()
        code, report = run_guard(
            conn,
            ReceiptStore(args.receipts),
            args.spool,
            apply=args.apply,
            max_report=args.max_report,
            accept_empty=args.accept_empty,
            accept_shrink=args.accept_shrink,
        )
    except Exception as exc:
        code = 2
        report = {
            "status": "db_or_guard_error",
            "mode": "apply" if args.apply else "dry-run",
            "error": str(exc),
            "pending_count": None,
            "landed_count": None,
            "ephemeral_count": None,
            "rejected_count": 0,
            "failed_count": 1,
            "spool_written": False,
            "spool_preserved": args.spool.exists(),
        }
    finally:
        if conn is not None:
            conn.close()

    print(json.dumps(report, sort_keys=True))
    if args.legacy_line:
        print(
            "CAPTURE-CLOSURE "
            f"checked={report.get('active_count', -1)} "
            f"capture_gaps={report.get('pending_count', -1)} "
            f"new_gaps_24h={report.get('new_pending_24h', -1)} "
            f"backlog_gaps={report.get('pending_count', -1)}"
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
