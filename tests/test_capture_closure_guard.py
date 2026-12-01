import json
import io
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from helpers import FakeConnection, FakeCursor, REPO, load_module


guard = load_module(
    "capture_closure_guard",
    REPO / "sync" / "capture-closure-guard.py",
)
core = guard.sys.modules["capture_closure"]


def capture(capture_id: str, content: str = "full capture"):
    return core.Capture(
        id=capture_id,
        content=content,
        source_metadata={"source": "mcp", "note_path": "original/path.md"},
        created_at="2026-07-14T00:00:00+00:00",
    )


class CaptureQueryTests(unittest.TestCase):
    def test_queries_active_mcp_rows_without_note_path_predicate(self):
        cursor = FakeCursor(rows=[(
            41,
            "complete payload",
            {"source": "mcp", "note_path": "must/stay.md"},
            datetime(2026, 7, 14, tzinfo=timezone.utc),
        )])

        captures = guard.fetch_active_mcp_captures(FakeConnection(cursor))

        sql, params = cursor.calls[0]
        self.assertIn("metadata->>'source' = 'mcp'", sql)
        self.assertIn("metadata->>'stale'", sql)
        self.assertNotIn("note_path", sql)
        self.assertIsNone(params)
        self.assertEqual(captures[0].source_metadata["note_path"], "must/stay.md")


class SpoolTests(unittest.TestCase):
    def test_counts_new_pending_in_last_24_hours(self):
        now = datetime(2026, 7, 14, tzinfo=timezone.utc)
        recent = capture("recent")
        old = core.Capture(
            id="old",
            content="old",
            source_metadata={"source": "mcp"},
            created_at="2026-07-12T23:59:59+00:00",
        )

        self.assertEqual(1, guard.count_new_pending([recent, old], now=now))

    def test_atomic_spool_is_private_and_keeps_full_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            payload = guard.build_spool([capture("1", "x" * 500)])

            guard.atomic_write_private_json(path, payload)

            saved = json.loads(path.read_text())
            self.assertEqual(saved["items"][0]["content"], "x" * 500)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_dry_run_counts_full_pending_but_reports_only_five(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            captures = [capture(str(i)) for i in range(8)]
            original_fetch = guard.fetch_active_mcp_captures
            original_pending = guard.pending_captures
            guard.fetch_active_mcp_captures = lambda conn: captures
            guard.pending_captures = lambda active, receipts: active
            try:
                code, report = guard.run_guard(
                    object(), type("Store", (), {"all": lambda self: ()})(), path,
                    apply=False,
                )
            finally:
                guard.fetch_active_mcp_captures = original_fetch
                guard.pending_captures = original_pending

            self.assertEqual(code, 0)
            self.assertEqual(report["pending_count"], 8)
            self.assertEqual(report["reported_count"], 5)
            self.assertEqual(len(report["reported_capture_ids"]), 5)
            self.assertFalse(path.exists())

    def test_apply_writes_every_pending_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            captures = [capture(str(i), f"payload {i}") for i in range(8)]
            original_fetch = guard.fetch_active_mcp_captures
            original_pending = guard.pending_captures
            guard.fetch_active_mcp_captures = lambda conn: captures
            guard.pending_captures = lambda active, receipts: active
            try:
                store = type("Store", (), {"all": lambda self: ()})()
                code, report = guard.run_guard(object(), store, path, apply=True)
            finally:
                guard.fetch_active_mcp_captures = original_fetch
                guard.pending_captures = original_pending

            saved = json.loads(path.read_text())
            self.assertEqual(code, 0)
            self.assertTrue(report["spool_written"])
            self.assertEqual(saved["pending_count"], 8)
            self.assertEqual(len(saved["items"]), 8)

    def test_empty_db_preserves_prior_nonempty_spool_and_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            old = b'{"pending_count": 1, "items": [{"content": "keep"}]}\n'
            path.write_bytes(old)
            original_fetch = guard.fetch_active_mcp_captures
            guard.fetch_active_mcp_captures = lambda conn: []
            try:
                code, report = guard.run_guard(object(), object(), path, apply=True)
            finally:
                guard.fetch_active_mcp_captures = original_fetch

            self.assertNotEqual(code, 0)
            self.assertEqual(report["status"], "anomalous_empty")
            self.assertTrue(report["spool_preserved"])
            self.assertEqual(path.read_bytes(), old)

    def test_receipt_fingerprint_mismatch_stays_pending_and_fails_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            active = capture("41", "current content")
            mismatched = core.ClosureReceipt(
                capture_id="41",
                disposition="ephemeral",
                target_vault=None,
                target_note_path=None,
                target_fingerprint="0" * 64,
                closed_at="2026-07-14T00:00:00Z",
            )
            store = type("Store", (), {"all": lambda self: (mismatched,)})()
            original_fetch = guard.fetch_active_mcp_captures
            guard.fetch_active_mcp_captures = lambda conn: [active]
            try:
                code, report = guard.run_guard(object(), store, path, apply=True)
            finally:
                guard.fetch_active_mcp_captures = original_fetch

            saved = json.loads(path.read_text())
            self.assertNotEqual(code, 0)
            self.assertEqual(report["status"], "receipt_mismatch")
            self.assertEqual(report["failed_count"], 1)
            self.assertEqual(report["pending_count"], 1)
            self.assertEqual(saved["items"][0]["capture_id"], "41")

    def test_landed_receipt_without_verified_target_stays_pending_and_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            root = Path(tmp) / "vault"
            root.mkdir()
            active = capture("41", "current content")
            forged = core.ClosureReceipt(
                capture_id="41",
                disposition="landed",
                target_vault="engineering-hub",
                target_note_path="wiki/does-not-exist.md",
                target_fingerprint=active.fingerprint,
                closed_at="2026-07-14T00:00:00Z",
            )
            store = type("Store", (), {"all": lambda self: (forged,)})()
            original_fetch = guard.fetch_active_mcp_captures
            guard.fetch_active_mcp_captures = lambda conn: [active]
            try:
                code, report = guard.run_guard(
                    object(), store, path, apply=True,
                    vault_roots={"engineering-hub": root},
                )
            finally:
                guard.fetch_active_mcp_captures = original_fetch

            saved = json.loads(path.read_text())
            self.assertNotEqual(code, 0)
            self.assertEqual("receipt_mismatch", report["status"])
            self.assertEqual(1, report["pending_count"])
            self.assertEqual(["41"], report["mismatched_receipt_ids"])
            self.assertEqual("41", saved["items"][0]["capture_id"])

    def test_landed_receipt_with_exact_marker_closes_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            root = Path(tmp) / "vault"
            page = root / "wiki" / "topic.md"
            page.parent.mkdir(parents=True)
            active = capture("41", "current content")
            rendered, _ = core.render_landing("# Topic\n", active)
            page.write_text(rendered, encoding="utf-8")
            receipt = core.ClosureReceipt(
                capture_id="41",
                disposition="landed",
                target_vault="engineering-hub",
                target_note_path="wiki/topic.md",
                target_fingerprint=active.fingerprint,
                closed_at="2026-07-14T00:00:00Z",
            )
            store = type("Store", (), {"all": lambda self: (receipt,)})()
            original_fetch = guard.fetch_active_mcp_captures
            guard.fetch_active_mcp_captures = lambda conn: [active]
            try:
                code, report = guard.run_guard(
                    object(), store, path,
                    vault_roots={"engineering-hub": root},
                )
            finally:
                guard.fetch_active_mcp_captures = original_fetch

            self.assertEqual(0, code)
            self.assertEqual(0, report["pending_count"])
            self.assertEqual(1, report["landed_count"])

    def test_accept_empty_requires_apply_and_explicitly_clears_spool(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            path.write_text('{"pending_count": 1, "items": [{"content": "keep"}]}\n')
            original_fetch = guard.fetch_active_mcp_captures
            guard.fetch_active_mcp_captures = lambda conn: []
            store = type("Store", (), {"all": lambda self: ()})()
            try:
                with self.assertRaises(ValueError):
                    guard.run_guard(
                        object(), store, path, accept_empty=True, apply=False
                    )
                code, report = guard.run_guard(
                    object(), store, path, accept_empty=True, apply=True
                )
            finally:
                guard.fetch_active_mcp_captures = original_fetch

            saved = json.loads(path.read_text())
            self.assertEqual(0, code)
            self.assertEqual("accepted_empty", report["status"])
            self.assertEqual(0, saved["pending_count"])
            self.assertEqual([], saved["items"])

    def test_partial_db_shrink_without_receipt_preserves_prior_spool(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            prior = [capture("1", "one"), capture("2", "two")]
            guard.atomic_write_private_json(path, guard.build_spool(prior))
            old = path.read_bytes()
            original_fetch = guard.fetch_active_mcp_captures
            guard.fetch_active_mcp_captures = lambda conn: [prior[0]]
            store = type("Store", (), {"all": lambda self: ()})()
            try:
                code, report = guard.run_guard(object(), store, path, apply=True)
            finally:
                guard.fetch_active_mcp_captures = original_fetch

            self.assertNotEqual(0, code)
            self.assertEqual("anomalous_shrink", report["status"])
            self.assertEqual(["2"], report["unexplained_removed_ids"])
            self.assertTrue(report["spool_preserved"])
            self.assertEqual(old, path.read_bytes())

    def test_verified_receipt_explains_removed_prior_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            prior = [capture("1", "one"), capture("2", "two")]
            guard.atomic_write_private_json(path, guard.build_spool(prior))
            receipt = core.ClosureReceipt(
                capture_id="2",
                disposition="ephemeral",
                target_vault=None,
                target_note_path=None,
                target_fingerprint=prior[1].fingerprint,
                closed_at="2026-07-14T00:00:00Z",
            )
            store = type("Store", (), {"all": lambda self: (receipt,)})()
            original_fetch = guard.fetch_active_mcp_captures
            guard.fetch_active_mcp_captures = lambda conn: [prior[0]]
            try:
                code, report = guard.run_guard(object(), store, path, apply=True)
            finally:
                guard.fetch_active_mcp_captures = original_fetch

            saved = json.loads(path.read_text())
            self.assertEqual(0, code)
            self.assertEqual("ok", report["status"])
            self.assertEqual(["1"], [item["capture_id"] for item in saved["items"]])

    def test_accept_shrink_requires_apply_and_overrides_partial_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            prior = [capture("1", "one"), capture("2", "two")]
            guard.atomic_write_private_json(path, guard.build_spool(prior))
            original_fetch = guard.fetch_active_mcp_captures
            guard.fetch_active_mcp_captures = lambda conn: [prior[0]]
            store = type("Store", (), {"all": lambda self: ()})()
            try:
                with self.assertRaises(ValueError):
                    guard.run_guard(
                        object(), store, path, accept_shrink=True, apply=False
                    )
                code, report = guard.run_guard(
                    object(), store, path, accept_shrink=True, apply=True
                )
            finally:
                guard.fetch_active_mcp_captures = original_fetch

            saved = json.loads(path.read_text())
            self.assertEqual(0, code)
            self.assertEqual("accepted_shrink", report["status"])
            self.assertEqual(["1"], [item["capture_id"] for item in saved["items"]])

    def test_accept_overrides_without_apply_are_rejected_before_db_open(self):
        for flag in ("--accept-empty", "--accept-shrink"):
            with self.subTest(flag=flag):
                opened = False
                original_open = guard.open_db_connection

                def unexpected_open():
                    nonlocal opened
                    opened = True
                    raise AssertionError("DB must not open for invalid arguments")

                guard.open_db_connection = unexpected_open
                try:
                    with self.assertRaises(SystemExit) as raised:
                        guard.main([flag])
                finally:
                    guard.open_db_connection = original_open

                self.assertEqual(2, raised.exception.code)
                self.assertFalse(opened)

    def test_db_failure_emits_machine_status_and_preserves_spool(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pending.json"
            receipts = Path(tmp) / "receipts.jsonl"
            old = b'{"pending_count": 1, "items": [{"content": "keep"}]}\n'
            path.write_bytes(old)
            original_open = guard.open_db_connection
            guard.open_db_connection = lambda: (_ for _ in ()).throw(
                RuntimeError("query unavailable")
            )
            output = io.StringIO()
            try:
                with redirect_stdout(output):
                    code = guard.main([
                        "--apply", "--spool", str(path), "--receipts", str(receipts)
                    ])
            finally:
                guard.open_db_connection = original_open

            report = json.loads(output.getvalue())
            self.assertNotEqual(code, 0)
            self.assertEqual(report["status"], "db_or_guard_error")
            self.assertEqual(report["failed_count"], 1)
            self.assertTrue(report["spool_preserved"])
            self.assertEqual(path.read_bytes(), old)


if __name__ == "__main__":
    unittest.main()
