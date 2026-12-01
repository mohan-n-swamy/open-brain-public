from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest


SYNC_DIR = Path(__file__).parents[1] / "sync"
sys.path.insert(0, str(SYNC_DIR))
SPEC = importlib.util.spec_from_file_location(
    "capture_closure_cli", SYNC_DIR / "capture-closure-cli.py"
)
assert SPEC and SPEC.loader
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.sql = None
        self.params = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params):
        self.sql = sql
        self.params = params

    def fetchall(self):
        if self.params:
            capture_id = self.params[0]
            return [row for row in self.rows if str(row[0]) == capture_id]
        return list(self.rows)


class FakeConnection:
    def __init__(self, rows):
        self.cursor_instance = FakeCursor(rows)
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def close(self):
        self.closed = True


def row(capture_id: int, content: str):
    return (
        capture_id,
        content,
        {"source": "mcp", "device": "test"},
        datetime(2026, 7, 14, capture_id % 24, tzinfo=timezone.utc),
    )


class CaptureClosureCliTests(unittest.TestCase):
    def test_default_receipt_path_uses_guard_state_namespace(self):
        self.assertEqual(
            Path.home() / ".local/state/open-brain/capture-closure-receipts.jsonl",
            cli.DEFAULT_RECEIPT_PATH,
        )

    def invoke(self, argv, connection, *, roots=None):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = cli.main(
                argv,
                connection_factory=lambda: connection,
                vault_roots=roots,
            )
        return code, json.loads(stdout.getvalue())

    def test_list_defaults_to_five_redacted_pending_captures_and_exact_db_scope(self):
        with tempfile.TemporaryDirectory() as temp:
            connection = FakeConnection([row(i, f"full capture {i}") for i in range(1, 7)])
            code, output = self.invoke(
                ["--receipt-path", f"{temp}/receipts.jsonl", "list"], connection
            )

        self.assertEqual(0, code)
        self.assertEqual(6, output["pending"])
        self.assertEqual(5, output["shown"])
        self.assertEqual("1", output["captures"][0]["id"])
        self.assertNotIn("content", output["captures"][0])
        self.assertNotIn("source_metadata", output["captures"][0])
        sql = connection.cursor_instance.sql
        self.assertIn("metadata->>'source' = 'mcp'", sql)
        self.assertIn("metadata->>'stale'", sql)
        self.assertNotIn("UPDATE", sql.upper())
        self.assertNotIn("note_path", sql)
        self.assertEqual([], connection.cursor_instance.params)
        self.assertTrue(connection.closed)

    def test_list_show_content_is_explicit_and_warns(self):
        with tempfile.TemporaryDirectory() as temp:
            connection = FakeConnection([row(1, "private full capture")])
            code, output = self.invoke(
                [
                    "--receipt-path",
                    f"{temp}/receipts.jsonl",
                    "list",
                    "--show-content",
                ],
                connection,
            )

        self.assertEqual(0, code)
        self.assertEqual("private full capture", output["captures"][0]["content"])
        self.assertEqual("test", output["captures"][0]["source_metadata"]["device"])
        self.assertIn("stdout", output["sensitive_output_warning"])

    def test_list_fingerprint_mismatch_stays_pending_and_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            receipt_path = Path(temp) / "receipts.jsonl"
            cli.close_ephemeral(cli.Capture("1", "old content"), cli.ReceiptStore(receipt_path))
            connection = FakeConnection([row(1, "changed content")])

            code, output = self.invoke(
                ["--receipt-path", str(receipt_path), "list"], connection
            )

        self.assertNotEqual(0, code)
        self.assertEqual(1, output["pending"])
        self.assertEqual(1, output["failed"])
        self.assertEqual(["1"], output["mismatched_receipt_ids"])

    def test_bad_db_row_shape_is_failed_not_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            connection = FakeConnection([(1, "content", "not-metadata", None)])
            code, output = self.invoke(
                ["--receipt-path", f"{temp}/receipts.jsonl", "list"], connection
            )

        self.assertNotEqual(0, code)
        self.assertEqual(1, output["failed"])
        self.assertEqual(0, output["rejected"])

    def test_list_subtracts_receipts_without_using_note_path(self):
        with tempfile.TemporaryDirectory() as temp:
            receipt_path = Path(temp) / "receipts.jsonl"
            capture = cli.Capture("1", "already handled")
            cli.close_ephemeral(capture, cli.ReceiptStore(receipt_path))
            connection = FakeConnection([row(1, "already handled"), row(2, "pending")])

            code, output = self.invoke(
                ["--receipt-path", str(receipt_path), "list"], connection
            )

        self.assertEqual(0, code)
        self.assertEqual(1, output["pending"])
        self.assertEqual("2", output["captures"][0]["id"])

    def test_list_requires_landed_receipt_target_to_still_verify(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "vault"
            page = root / "wiki" / "topic.md"
            page.parent.mkdir(parents=True)
            page.write_text("# Topic\n", encoding="utf-8")
            receipt_path = Path(temp) / "receipts.jsonl"
            capture = cli.Capture(
                "1",
                "durable content",
                source_metadata={"source": "mcp", "device": "test"},
                created_at=datetime(2026, 7, 14, 1, tzinfo=timezone.utc).isoformat(),
            )
            cli.land_capture(
                capture,
                vault_name="engineering-hub",
                vault_root=root,
                note_path="wiki/topic.md",
                receipts=cli.ReceiptStore(receipt_path),
            )

            code, output = self.invoke(
                ["--receipt-path", str(receipt_path), "list"],
                FakeConnection([row(1, "durable content")]),
                roots={"engineering-hub": root},
            )
            self.assertEqual(0, code)
            self.assertEqual(0, output["pending"])

            page.write_text("# Topic\n", encoding="utf-8")
            code, output = self.invoke(
                ["--receipt-path", str(receipt_path), "list"],
                FakeConnection([row(1, "durable content")]),
                roots={"engineering-hub": root},
            )

        self.assertNotEqual(0, code)
        self.assertEqual(1, output["pending"])
        self.assertEqual(["1"], output["mismatched_receipt_ids"])

    def test_land_is_dry_run_by_default_then_apply_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "vault"
            page = root / "wiki" / "page.md"
            page.parent.mkdir(parents=True)
            page.write_text("# Page\n", encoding="utf-8")
            receipt_path = Path(temp) / "receipts.jsonl"
            argv = [
                "--receipt-path",
                str(receipt_path),
                "land",
                "7",
                "engineering-hub",
                "wiki/page.md",
            ]

            code, output = self.invoke(
                argv,
                FakeConnection([row(7, "durable full content")]),
                roots={"engineering-hub": root},
            )
            self.assertEqual(0, code)
            self.assertFalse(output["apply"])
            self.assertEqual(1, output["pending"])
            self.assertEqual("# Page\n", page.read_text(encoding="utf-8"))
            self.assertFalse(receipt_path.exists())

            code, output = self.invoke(
                argv + ["--apply"],
                FakeConnection([row(7, "durable full content")]),
                roots={"engineering-hub": root},
            )
            self.assertEqual(0, code)
            self.assertEqual(1, output["landed"])
            landed = page.read_text(encoding="utf-8")
            self.assertIn("durable full content", landed)
            self.assertEqual(1, landed.count("capture-closure:item-begin capture_id=7"))

            code, _ = self.invoke(
                argv + ["--apply"],
                FakeConnection([row(7, "durable full content")]),
                roots={"engineering-hub": root},
            )
            self.assertEqual(0, code)
            self.assertEqual(landed, page.read_text(encoding="utf-8"))
            self.assertEqual(1, len(receipt_path.read_text().splitlines()))

    def test_close_ephemeral_is_dry_run_by_default_then_apply_writes_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            receipt_path = Path(temp) / "receipts.jsonl"
            argv = ["--receipt-path", str(receipt_path), "close", "9", "--ephemeral"]

            code, output = self.invoke(argv, FakeConnection([row(9, "throwaway")]))
            self.assertEqual(0, code)
            self.assertEqual(1, output["pending"])
            self.assertFalse(receipt_path.exists())

            code, output = self.invoke(argv + ["--apply"], FakeConnection([row(9, "throwaway")]))
            self.assertEqual(0, code)
            self.assertEqual(1, output["ephemeral"])
            receipt = json.loads(receipt_path.read_text().strip())
            self.assertEqual("ephemeral", receipt["disposition"])
            self.assertIsNone(receipt["target_note_path"])

    def test_land_fails_closed_for_missing_capture(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "vault"
            root.mkdir()
            receipt_path = Path(temp) / "receipts.jsonl"
            code, output = self.invoke(
                [
                    "--receipt-path",
                    str(receipt_path),
                    "land",
                    "404",
                    "engineering-hub",
                    "wiki/missing.md",
                    "--apply",
                ],
                FakeConnection([]),
                roots={"engineering-hub": root},
            )

        self.assertEqual(1, code)
        self.assertEqual(1, output["rejected"])
        self.assertEqual(0, output["failed"])
        self.assertIn("found 0", output["error"])
        self.assertFalse(receipt_path.exists())

    def test_contradiction_rejection_changes_neither_page_nor_receipts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "vault"
            page = root / "page.md"
            root.mkdir()
            page.write_text("# State\n", encoding="utf-8")
            receipt_path = Path(temp) / "receipts.jsonl"
            code, output = self.invoke(
                [
                    "--receipt-path",
                    str(receipt_path),
                    "land",
                    "3",
                    "engineering-hub",
                    "page.md",
                    "--contradiction",
                    "--apply",
                ],
                FakeConnection([row(3, "conflicting claim")]),
                roots={"engineering-hub": root},
            )

            self.assertEqual(1, code)
            self.assertEqual(1, output["rejected"])
            self.assertEqual("# State\n", page.read_text(encoding="utf-8"))
            self.assertFalse(receipt_path.exists())

    def test_db_failure_is_machine_readable_and_nonzero(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = cli.main(
                ["list"],
                connection_factory=lambda: (_ for _ in ()).throw(RuntimeError("DB down")),
            )

        output = json.loads(stdout.getvalue())
        self.assertEqual(1, code)
        self.assertEqual(1, output["failed"])
        self.assertEqual(0, output["rejected"])
        self.assertEqual("DB down", output["error"])


if __name__ == "__main__":
    unittest.main()
