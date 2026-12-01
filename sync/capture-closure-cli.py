#!/usr/bin/env python3
"""Operator CLI for explicitly closing active Open Brain MCP captures."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime
import json
import os
from pathlib import Path
from typing import Callable, Mapping, Sequence

from capture_closure import (
    Capture,
    ClosureError,
    ReceiptStore,
    close_ephemeral,
    land_capture,
    open_vault_target,
    pending_captures,
    verify_landing,
)


DEFAULT_RECEIPT_PATH = Path(
    "~/.local/state/open-brain/capture-closure-receipts.jsonl"
).expanduser()
DEFAULT_VAULT_ROOTS = {
    "knowledge_garden": Path(
        "/Users/developer/Library/Mobile Documents/"
        "iCloud~md~obsidian/Documents/KnowledgeGarden"
    ),
    "engineering-hub": Path("/Users/developer/engineering hub"),
}


class DataShapeError(RuntimeError):
    """Database row cannot be represented as a capture."""


def open_connection():
    """Open the read-only-at-call-site Postgres boundary."""
    import psycopg2

    password = os.environ.get("DB_PASSWORD")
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


def _timestamp(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def fetch_active_mcp_captures(conn, capture_id: str | None = None) -> list[Capture]:
    """Fetch only active native captures. This boundary never updates rows."""
    conditions = [
        "metadata->>'source' = 'mcp'",
        "(metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')",
    ]
    params: list[str] = []
    if capture_id is not None:
        conditions.append("id::text = %s")
        params.append(str(capture_id))

    sql = f"""
        SELECT id, content, metadata, created_at
        FROM thoughts
        WHERE {' AND '.join(conditions)}
        ORDER BY created_at DESC, id DESC
    """
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()

    captures = []
    for row_number, row in enumerate(rows, 1):
        try:
            row_id, content, metadata, created_at = row
            if not isinstance(metadata, Mapping):
                raise DataShapeError(f"capture {row_id} metadata is not a mapping")
            source_metadata: Mapping = metadata
            captures.append(
                Capture(
                    id=str(row_id),
                    content=content,
                    source_metadata=source_metadata,
                    created_at=_timestamp(created_at),
                )
            )
        except DataShapeError:
            raise
        except (TypeError, ValueError) as exc:
            raise DataShapeError(f"capture row {row_number} has invalid shape or values") from exc
    return captures


def _summary(command: str, *, apply: bool) -> dict:
    return {
        "command": command,
        "apply": apply,
        "pending": 0,
        "landed": 0,
        "ephemeral": 0,
        "rejected": 0,
        "failed": 0,
    }


def _capture_dict(capture: Capture, *, show_content: bool = False) -> dict:
    result = {
        "id": capture.id,
        "created_at": capture.created_at,
        "content_fingerprint": capture.fingerprint,
    }
    if show_content:
        result["content"] = capture.content
        result["source_metadata"] = dict(capture.source_metadata)
    return result


def _receipt_dict(receipt) -> dict | None:
    return asdict(receipt) if receipt is not None else None


def _receipt_matches_live_capture(receipt, capture: Capture, roots: Mapping[str, Path]) -> bool:
    """Accept closure only when content and any claimed landing still verify."""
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--receipt-path",
        type=Path,
        default=DEFAULT_RECEIPT_PATH,
        help="Closure receipt JSONL path",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    list_parser = commands.add_parser("list", help="List pending native captures")
    list_parser.add_argument("--max", type=int, default=5, dest="max_items")
    list_parser.add_argument(
        "--show-content",
        action="store_true",
        help="Include sensitive full content and source metadata in stdout",
    )

    land_parser = commands.add_parser("land", help="Land one capture at an exact page")
    land_parser.add_argument("capture_id")
    land_parser.add_argument("vault", choices=tuple(DEFAULT_VAULT_ROOTS))
    land_parser.add_argument("note_path", help="Exact vault-relative Markdown path")
    land_parser.add_argument("--contradiction", action="store_true")
    land_parser.add_argument("--apply", action="store_true")

    close_parser = commands.add_parser("close", help="Close one capture as ephemeral")
    close_parser.add_argument("capture_id")
    close_parser.add_argument("--ephemeral", action="store_true", required=True)
    close_parser.add_argument("--apply", action="store_true")
    return parser


def _one_capture(conn, capture_id: str) -> Capture:
    captures = fetch_active_mcp_captures(conn, capture_id)
    if len(captures) != 1:
        raise ValueError(
            f"expected one active source=mcp capture for id={capture_id}; "
            f"found {len(captures)}"
        )
    return captures[0]


def run(
    args: argparse.Namespace,
    *,
    connection_factory: Callable = open_connection,
    vault_roots: Mapping[str, Path] | None = None,
) -> tuple[int, dict]:
    roots = dict(vault_roots or DEFAULT_VAULT_ROOTS)
    receipts = ReceiptStore(args.receipt_path)
    apply = bool(getattr(args, "apply", False))
    summary = _summary(args.command, apply=apply)

    if args.command == "list" and args.max_items < 1:
        raise ValueError("--max must be at least 1")

    conn = connection_factory()
    try:
        if args.command == "list":
            active = fetch_active_mcp_captures(conn)
            stored_receipts = receipts.all()
            active_by_id = {capture.id: capture for capture in active}
            mismatched = [
                receipt
                for receipt in stored_receipts
                if receipt.capture_id in active_by_id
                and not _receipt_matches_live_capture(
                    receipt, active_by_id[receipt.capture_id], roots
                )
            ]
            verified_receipts = [receipt for receipt in stored_receipts if receipt not in mismatched]
            pending = pending_captures(active, verified_receipts)
            summary["pending"] = len(pending)
            summary["shown"] = min(len(pending), args.max_items)
            summary["captures"] = [
                _capture_dict(capture, show_content=args.show_content)
                for capture in pending[: args.max_items]
            ]
            summary["mismatched_receipt_ids"] = [receipt.capture_id for receipt in mismatched]
            if args.show_content:
                summary["sensitive_output_warning"] = (
                    "full capture content and source metadata included in stdout"
                )
            if mismatched:
                summary["failed"] = len(mismatched)
                return 1, summary
            return 0, summary

        capture = _one_capture(conn, args.capture_id)
        if args.command == "land":
            if args.vault not in roots:
                raise ValueError(f"vault root not configured: {args.vault}")
            receipt = land_capture(
                capture,
                vault_name=args.vault,
                vault_root=roots[args.vault],
                note_path=args.note_path,
                receipts=receipts,
                contradiction=args.contradiction,
                dry_run=not args.apply,
            )
            summary["landed"] = int(args.apply)
            summary["pending"] = int(not args.apply)
            summary["receipt"] = _receipt_dict(receipt)
            return 0, summary

        receipt = close_ephemeral(capture, receipts, dry_run=not args.apply)
        summary["ephemeral"] = int(args.apply)
        summary["pending"] = int(not args.apply)
        summary["receipt"] = _receipt_dict(receipt)
        return 0, summary
    finally:
        conn.close()


def main(
    argv: Sequence[str] | None = None,
    *,
    connection_factory: Callable = open_connection,
    vault_roots: Mapping[str, Path] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        code, output = run(
            args,
            connection_factory=connection_factory,
            vault_roots=vault_roots,
        )
    except (ClosureError, ValueError) as exc:
        output = _summary(args.command, apply=bool(getattr(args, "apply", False)))
        output["rejected"] = 1
        output["error"] = str(exc)
        code = 1
    except Exception as exc:
        output = _summary(args.command, apply=bool(getattr(args, "apply", False)))
        output["failed"] = 1
        output["error"] = str(exc)
        code = 1
    print(json.dumps(output, sort_keys=True, default=str))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
