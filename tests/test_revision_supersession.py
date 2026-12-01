import unittest

from helpers import FakeCursor, FakeConnection, load_module, REPO


importer = load_module(
    "import_obsidian",
    REPO / "vendor" / "obsidian-vault-import" / "import-obsidian.py",
)
revision_lint = load_module(
    "active_revision_lint",
    REPO / "sync" / "active-revision-lint.py",
)


class RevisionSupersessionTests(unittest.TestCase):
    def test_source_key_is_stable_and_position_sensitive(self):
        a = importer.source_key("engineering-hub", "wiki/page.md", "Summary", 0)
        b = importer.source_key("engineering-hub", "wiki/page.md", "Summary", 0)
        c = importer.source_key("engineering-hub", "wiki/page.md", "Summary", 1)

        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(len(a), 64)

    def test_redact_secrets_preserves_context_and_removes_values(self):
        text = (
            "api_key=" + "abcdefghijklmnop" + "qrstuvwxyz123456 "
            "postgres://user:password@example.test/db"
        )

        redacted, labels = importer.redact_secrets(text)

        self.assertNotIn("abcdefghijklmnopqrstuvwxyz123456", redacted)
        self.assertNotIn("user:password", redacted)
        self.assertIn("api_key=[REDACTED]", redacted)
        self.assertIn("postgres://[REDACTED]@", redacted)
        self.assertIn("Generic secret assignment", labels)
        self.assertIn("Connection string with credentials", labels)
        self.assertIsNone(importer.scan_for_secrets(redacted))

    def test_refresh_chunk_metadata_reactivates_existing_fingerprint(self):
        cursor = FakeCursor(rowcount=1)
        conn = FakeConnection(cursor)

        ok = importer.refresh_chunk_metadata(
            conn,
            "fp-1",
            {"source_key": "key-1", "note_path": "wiki/page.md"},
        )

        self.assertTrue(ok)
        self.assertEqual(conn.commits, 1)
        sql, params = cursor.calls[0]
        self.assertIn("metadata - 'stale' - 'stale_reason'", sql)
        self.assertEqual(params[1], "fp-1")

    def test_mark_obsolete_note_chunks_stale_preserves_current_fingerprints(self):
        cursor = FakeCursor(rowcount=3)
        conn = FakeConnection(cursor)

        count = importer.mark_obsolete_note_chunks_stale(
            conn,
            "engineering-hub",
            "wiki/page.md",
            "page",
            "wiki",
            {"fp-current-a", "fp-current-b"},
        )

        self.assertEqual(count, 3)
        self.assertEqual(conn.commits, 1)
        sql, params = cursor.calls[0]
        self.assertIn("superseded_source_revision", sql)
        self.assertIn("metadata->>'note_path' = %s", sql)
        self.assertEqual(set(params[4]), {"fp-current-a", "fp-current-b"})

    def test_mark_orphaned_legacy_chunks_stale_only_marks_missing_notes(self):
        cursor = FakeCursor(rowcount=1, rows=[
            (10, "wiki", "existing"),
            (11, "wiki", "missing"),
        ])
        conn = FakeConnection(cursor)

        count = importer.mark_orphaned_legacy_chunks_stale(
            conn,
            "engineering-hub",
            {("wiki", "existing")},
        )

        self.assertEqual(count, 1)
        self.assertEqual(conn.commits, 1)
        update_sql, update_params = cursor.calls[1]
        self.assertIn("orphaned_source_note", update_sql)
        self.assertEqual(update_params[0], [11])

    def test_active_revision_lint_renders_duplicate_source_keys(self):
        rows = [
            {
                "vault": "engineering-hub",
                "note_path": "wiki/page.md",
                "section": "Summary",
                "source_key": "key-1",
                "active_count": 2,
                "chunk_ids": [10, 11],
            }
        ]

        text = revision_lint.render_text(rows, [])

        self.assertIn("FAIL: 1 duplicate active Obsidian source keys.", text)
        self.assertIn("wiki/page.md > Summary", text)
        self.assertIn("chunks=[10, 11]", text)

    def test_active_revision_lint_renders_legacy_coverage_gap(self):
        rows = [
            {
                "vault": "engineering-hub",
                "folder": "wiki",
                "title": "page",
                "active_count": 2,
                "chunk_ids": [10, 11],
            }
        ]

        text = revision_lint.render_text([], rows)

        self.assertIn("FAIL: 1 active Obsidian notes have chunks without source keys.", text)
        self.assertIn("engineering-hub:wiki/page", text)
        self.assertIn("chunks=[10, 11]", text)


if __name__ == "__main__":
    unittest.main()
