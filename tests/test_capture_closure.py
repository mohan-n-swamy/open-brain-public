import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SYNC = ROOT / "sync"
sys.path.insert(0, str(SYNC))

from capture_closure import (  # noqa: E402
    Capture,
    ClosureError,
    ConcurrentWriteError,
    MarkerError,
    ReceiptConflictError,
    ReceiptStore,
    UnsafeCaptureError,
    UnsafeTargetError,
    atomic_compare_and_swap,
    close_ephemeral,
    land_capture,
    pending_captures,
    render_landing,
    subtract_closed,
)


class CaptureClosureTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "vault"
        self.root.mkdir()
        self.note = self.root / "wiki" / "topic.md"
        self.note.parent.mkdir()
        self.note.write_text("# Topic\n\nHuman text.\n", encoding="utf-8")
        self.receipts = ReceiptStore(Path(self.temp.name) / "state" / "receipts.jsonl")
        self.capture = Capture(
            "capture-1", "Full durable thought.\nSecond line.", {"client": "ios"}, "2026-07-14T00:00:00Z"
        )

    def tearDown(self):
        self.temp.cleanup()

    def land(self, capture=None, **kwargs):
        return land_capture(
            capture or self.capture,
            vault_name="engineering-hub",
            vault_root=self.root,
            note_path="wiki/topic.md",
            receipts=self.receipts,
            **kwargs,
        )

    def test_land_full_content_then_receipt_and_preserve_human_text(self):
        receipt = self.land()
        page = self.note.read_text(encoding="utf-8")
        self.assertIn("Human text.", page)
        self.assertIn("capture_id=capture-1", page)
        self.assertIn("Full durable thought.", page)
        self.assertEqual("landed", receipt.disposition)
        self.assertEqual("wiki/topic.md", receipt.target_note_path)
        stored = self.receipts.get("capture-1")
        self.assertEqual(receipt, stored)

    def test_receipt_is_written_only_after_landing_readback(self):
        with mock.patch("capture_closure.verify_landing", side_effect=MarkerError("bad readback")):
            with self.assertRaises(MarkerError):
                self.land()
        self.assertEqual((), self.receipts.all())

    def test_retry_after_success_is_idempotent(self):
        first = self.land()
        page = self.note.read_bytes()
        second = self.land()
        self.assertEqual(first, second)
        self.assertEqual(page, self.note.read_bytes())
        self.assertEqual(1, self.note.read_text().count("capture_id=capture-1 fingerprint="))
        self.assertEqual(1, len(self.receipts.all()))

    def test_retry_after_file_write_before_receipt_recovers(self):
        original = self.note.read_text()
        rendered, _ = render_landing(original, self.capture)
        self.note.write_text(rendered)
        stale_lock = self.note.with_name(f".{self.note.name}.capture-closure.lock")
        stale_lock.write_text("99999999\n")
        self.land()
        self.assertFalse(stale_lock.exists())
        self.assertEqual(1, self.note.read_text().count("capture_id=capture-1 fingerprint="))
        self.assertEqual("landed", self.receipts.get("capture-1").disposition)

    def test_existing_capture_id_with_different_content_fails_closed(self):
        self.land()
        changed = Capture("capture-1", "Different durable thought")
        before = self.note.read_bytes()
        with self.assertRaises((ReceiptConflictError, MarkerError)):
            self.land(changed)
        self.assertEqual(before, self.note.read_bytes())
        self.assertEqual(1, len(self.receipts.all()))

    def test_ephemeral_closes_without_wiki_change(self):
        before = self.note.read_bytes()
        receipt = close_ephemeral(self.capture, self.receipts)
        self.assertEqual("ephemeral", receipt.disposition)
        self.assertIsNone(receipt.target_note_path)
        self.assertEqual(before, self.note.read_bytes())
        self.assertEqual([], subtract_closed(["capture-1"], self.receipts.all()))

    def test_dry_runs_change_nothing(self):
        before = self.note.read_bytes()
        receipt = self.land(dry_run=True)
        self.assertEqual("landed", receipt.disposition)
        close_ephemeral(Capture("capture-2", "Transient"), self.receipts, dry_run=True)
        self.assertEqual(before, self.note.read_bytes())
        self.assertEqual((), self.receipts.all())
        self.assertFalse(self.receipts.path.parent.exists())

    def test_pending_subtracts_receipts_not_note_path(self):
        other = Capture("capture-2", "Still pending", {"note_path": "not-a-closure-flag"})
        close_ephemeral(self.capture, self.receipts)
        self.assertEqual(["capture-2"], subtract_closed(["capture-1", "capture-2"], self.receipts.all()))
        self.assertEqual([other], pending_captures([self.capture, other], self.receipts.all()))

    def test_rejects_pii_secrets_reserved_markers_and_contradiction(self):
        unsafe = (
            "mail me at person@example.com",
            "api_key=abcdefghijklmnop",
            "<!-- capture-closure:item-begin -->",
            "PAN: abcde1234f",
            "Call +91 98765 43210",
            "slack token xoxb-EXAMPLE-REDACTED-TOKEN",
            "Google key " + "AIza" + ("A" * 35),
            "Fine-grained token github_pat_" + ("B" * 30),
            "Patient MRN: ORG-123456",
            "Home: 221B Baker Street",
            "Address: 12, MG Road",
        )
        for index, content in enumerate(unsafe):
            with self.subTest(content=content):
                capture = Capture(f"unsafe-{index}", content)
                with self.assertRaises(UnsafeCaptureError):
                    self.land(capture)
        with self.assertRaises(UnsafeCaptureError):
            self.land(Capture("conflict", "Safe text"), contradiction=True)
        self.assertNotIn("unsafe-", self.note.read_text())
        self.assertEqual((), self.receipts.all())

    def test_rejects_path_traversal_absolute_missing_and_symlink(self):
        outside = Path(self.temp.name) / "outside.md"
        outside.write_text("outside")
        symlink = self.root / "wiki" / "link.md"
        symlink.symlink_to(outside)
        paths = (
            "../outside.md",
            str(outside),
            "wiki//topic.md",
            "wiki/missing.md",
            "wiki/link.md",
        )
        for path in paths:
            with self.subTest(path=path), self.assertRaises(UnsafeTargetError):
                land_capture(
                    self.capture,
                    vault_name="engineering-hub",
                    vault_root=self.root,
                    note_path=path,
                    receipts=self.receipts,
                )
        self.assertEqual("outside", outside.read_text())
        self.assertEqual((), self.receipts.all())

    def test_malformed_multiple_or_foreign_marker_fails_closed(self):
        bad_pages = (
            "# T\n<!-- capture-closure:section-begin -->\n",
            "# T\n<!-- capture-closure:section-begin -->\n<!-- capture-closure:section-end -->\n"
            "<!-- capture-closure:section-begin -->\n<!-- capture-closure:section-end -->\n",
            "# T\n<!-- capture-closure:unknown -->\n",
            "# T\n## Captured updates\n",
            "# T\n<!-- capture-closure:section-begin -->\n<!-- capture-closure:section-end -->\n",
        )
        for page in bad_pages:
            with self.subTest(page=page):
                self.note.write_text(page)
                before = self.note.read_bytes()
                with self.assertRaises(MarkerError):
                    self.land()
                self.assertEqual(before, self.note.read_bytes())
        self.assertEqual((), self.receipts.all())

    def test_cas_rejects_concurrent_page_change(self):
        original = self.note.read_text()

        def race(path, expected, replacement):
            self.note.write_text(original + "Concurrent human edit.\n")
            raise ConcurrentWriteError("target changed")

        with mock.patch("capture_closure.atomic_compare_and_swap", side_effect=race):
            with self.assertRaises(ConcurrentWriteError):
                self.land()
        self.assertIn("Concurrent human edit.", self.note.read_text())
        self.assertNotIn("capture_id=capture-1", self.note.read_text())
        self.assertEqual((), self.receipts.all())

    def test_parent_swap_cannot_redirect_write_or_readback_outside_vault(self):
        outside_dir = Path(self.temp.name) / "outside"
        outside_dir.mkdir()
        outside_note = outside_dir / "topic.md"
        outside_note.write_text("# Outside\n\nMust remain unchanged.\n", encoding="utf-8")
        original_parent = self.root / "wiki-original"
        real_cas = atomic_compare_and_swap

        def swap_parent_then_cas(target, expected, replacement):
            self.note.parent.rename(original_parent)
            (self.root / "wiki").symlink_to(outside_dir, target_is_directory=True)
            return real_cas(target, expected, replacement)

        with mock.patch(
            "capture_closure.atomic_compare_and_swap", side_effect=swap_parent_then_cas
        ):
            with self.assertRaises(ConcurrentWriteError):
                self.land()

        self.assertEqual("# Outside\n\nMust remain unchanged.\n", outside_note.read_text())
        anchored_note = original_parent / "topic.md"
        self.assertNotIn("capture_id=capture-1", anchored_note.read_text())
        self.assertEqual((), self.receipts.all())

    def test_crash_after_page_write_rejects_retry_to_different_target(self):
        other_note = self.root / "wiki" / "other.md"
        other_note.write_text("# Other\n", encoding="utf-8")
        with mock.patch.object(
            self.receipts, "_record_locked", side_effect=RuntimeError("crash before receipt")
        ):
            with self.assertRaisesRegex(RuntimeError, "crash before receipt"):
                self.land()

        self.assertIn("capture_id=capture-1", self.note.read_text())
        self.assertIsNotNone(self.receipts._get_intent_locked(self.capture.id))
        with self.assertRaises(ReceiptConflictError):
            land_capture(
                self.capture,
                vault_name="engineering-hub",
                vault_root=self.root,
                note_path="wiki/other.md",
                receipts=self.receipts,
                dry_run=True,
            )
        with self.assertRaises(ReceiptConflictError):
            close_ephemeral(self.capture, self.receipts, dry_run=True)
        with self.assertRaises(ReceiptConflictError):
            land_capture(
                self.capture,
                vault_name="engineering-hub",
                vault_root=self.root,
                note_path="wiki/other.md",
                receipts=self.receipts,
            )

        self.assertNotIn("capture_id=capture-1", other_note.read_text())
        self.assertEqual((), self.receipts.all())
        self.assertIsNotNone(self.receipts._get_intent_locked(self.capture.id))

    def test_crash_after_page_write_resumes_only_same_target(self):
        with mock.patch.object(
            self.receipts, "_record_locked", side_effect=RuntimeError("crash before receipt")
        ):
            with self.assertRaisesRegex(RuntimeError, "crash before receipt"):
                self.land()

        recovered = self.land()

        self.assertEqual("wiki/topic.md", recovered.target_note_path)
        self.assertEqual(1, self.note.read_text().count("capture_id=capture-1 fingerprint="))
        self.assertEqual(recovered, self.receipts.get(self.capture.id))
        self.assertIsNone(self.receipts._get_intent_locked(self.capture.id))

    def test_dry_run_does_not_clean_intent_left_after_receipt_commit(self):
        with mock.patch.object(
            self.receipts,
            "_remove_intent_locked",
            side_effect=RuntimeError("crash after receipt"),
        ):
            with self.assertRaisesRegex(RuntimeError, "crash after receipt"):
                self.land()

        self.assertIsNotNone(self.receipts.get(self.capture.id))
        self.assertIsNotNone(self.receipts._get_intent_locked(self.capture.id))
        self.land(dry_run=True)
        self.assertIsNotNone(self.receipts._get_intent_locked(self.capture.id))

    def test_concurrent_land_to_different_targets_mutates_only_winner(self):
        other_note = self.root / "wiki" / "other.md"
        other_note.write_text("# Other\n", encoding="utf-8")
        barrier = threading.Barrier(2)
        base_transaction = self.receipts.capture_transaction

        @contextmanager
        def synchronized_transaction(capture_id):
            barrier.wait()
            with base_transaction(capture_id):
                yield

        self.receipts.capture_transaction = synchronized_transaction
        outcomes = []

        def land_at(note_path):
            try:
                receipt = land_capture(
                    self.capture,
                    vault_name="engineering-hub",
                    vault_root=self.root,
                    note_path=note_path,
                    receipts=self.receipts,
                )
                outcomes.append(("ok", receipt.target_note_path))
            except (ConcurrentWriteError, ReceiptConflictError):
                outcomes.append(("rejected", note_path))

        workers = [
            threading.Thread(target=land_at, args=("wiki/topic.md",)),
            threading.Thread(target=land_at, args=("wiki/other.md",)),
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=2)

        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(1, sum(result == "ok" for result, _ in outcomes))
        self.assertEqual(1, sum(result == "rejected" for result, _ in outcomes))
        stored = self.receipts.get(self.capture.id)
        self.assertIsNotNone(stored)
        marker_counts = {
            "wiki/topic.md": self.note.read_text().count("capture_id=capture-1 fingerprint="),
            "wiki/other.md": other_note.read_text().count("capture_id=capture-1 fingerprint="),
        }
        self.assertEqual(1, sum(marker_counts.values()))
        self.assertEqual(1, marker_counts[stored.target_note_path])

    def test_concurrent_land_and_ephemeral_close_leave_coherent_disposition(self):
        barrier = threading.Barrier(2)
        base_transaction = self.receipts.capture_transaction

        @contextmanager
        def synchronized_transaction(capture_id):
            barrier.wait()
            with base_transaction(capture_id):
                yield

        self.receipts.capture_transaction = synchronized_transaction
        outcomes = []

        def land():
            try:
                self.land()
                outcomes.append("landed")
            except (ConcurrentWriteError, ReceiptConflictError):
                outcomes.append("land-rejected")

        def close():
            try:
                close_ephemeral(self.capture, self.receipts)
                outcomes.append("ephemeral")
            except (ConcurrentWriteError, ReceiptConflictError):
                outcomes.append("close-rejected")

        workers = [threading.Thread(target=land), threading.Thread(target=close)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=2)

        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(2, len(outcomes))
        stored = self.receipts.get(self.capture.id)
        self.assertIsNotNone(stored)
        marker_count = self.note.read_text().count("capture_id=capture-1 fingerprint=")
        self.assertEqual(int(stored.disposition == "landed"), marker_count)
        self.assertEqual(1, len(self.receipts.all()))

    def test_corrupt_or_duplicate_receipt_ledger_fails_loud(self):
        self.receipts.path.parent.mkdir()
        self.receipts.path.write_text("not-json\n")
        with self.assertRaises(ClosureError):
            self.receipts.all()

        receipt = {
            "capture_id": "capture-1",
            "disposition": "ephemeral",
            "target_vault": None,
            "target_note_path": None,
            "target_fingerprint": self.capture.fingerprint,
            "closed_at": "2026-07-14T00:00:00Z",
            "router_version": "capture-closure-v1",
        }
        line = json.dumps(receipt)
        self.receipts.path.write_text(line + "\n" + line + "\n")
        with self.assertRaises(ClosureError):
            self.receipts.all()

    def test_receipt_conflict_cannot_change_disposition(self):
        close_ephemeral(self.capture, self.receipts)
        before = self.note.read_bytes()
        with self.assertRaises(ReceiptConflictError):
            self.land()
        self.assertEqual(before, self.note.read_bytes())


if __name__ == "__main__":
    unittest.main()
