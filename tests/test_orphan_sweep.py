"""spec 001 T-106 — deleted/renamed-note staling (full orphan sweep)."""
import unittest

from helpers import FakeCursor, FakeConnection, load_module, REPO


importer = load_module(
    "import_obsidian_t106",
    REPO / "vendor" / "obsidian-vault-import" / "import-obsidian.py",
)


class OrphanSweepGuardTests(unittest.TestCase):
    """Vault-presence fail-fast against the DB's per-vault note_path baseline
    (the sync log is shared across vaults, so it is NOT the baseline)."""

    @staticmethod
    def _conn(baseline):
        return FakeConnection(FakeCursor(rows=[(baseline,)]))

    def test_refuses_empty_walk(self):
        err = importer.orphan_sweep_guard(self._conn(100), "engineering-hub", 0)
        self.assertIn("0 notes", err)
        self.assertIn("refusing to stale", err)

    def test_refuses_thin_walk(self):
        # unmounted / partially-materialized vault: walk < 50% of DB baseline
        err = importer.orphan_sweep_guard(self._conn(100), "engineering-hub", 49)
        self.assertIn("partially materialized", err)

    def test_passes_healthy_walk(self):
        self.assertIsNone(
            importer.orphan_sweep_guard(self._conn(100), "engineering-hub", 97))

    def test_passes_legacy_only_vault(self):
        # no modern note_path rows -> no baseline; --max-stale-pct still guards
        self.assertIsNone(
            importer.orphan_sweep_guard(self._conn(0), "engineering-hub", 10))

    def test_baseline_is_vault_scoped_and_active_only(self):
        cursor = FakeCursor(rows=[(100,)])
        importer.orphan_sweep_guard(FakeConnection(cursor), "engineering-hub", 97)
        sql, params = cursor.calls[0]
        self.assertIn("metadata->>'vault' = %s", sql)
        self.assertIn("note_path", sql)
        self.assertIn("stale", sql)
        self.assertEqual(params, ("engineering-hub",))


class OrphanBreakerTests(unittest.TestCase):
    def test_aborts_above_threshold(self):
        err = importer.orphan_breaker(30, 100, 20.0)
        self.assertIn("30.0%", err)
        self.assertIn("limit 20%", err)

    def test_passes_below_threshold(self):
        self.assertIsNone(importer.orphan_breaker(5, 100, 20.0))

    def test_zero_candidates_never_trips(self):
        self.assertIsNone(importer.orphan_breaker(0, 100, 20.0))
        self.assertIsNone(importer.orphan_breaker(0, 0, 20.0))


class FindOrphanedChunksTests(unittest.TestCase):
    ROWS = [
        # (id, note_path, folder, title)
        (1, "wiki/kept.md", "wiki", "kept"),          # modern, present
        (2, "wiki/deleted.md", "wiki", "deleted"),    # modern, gone
        (3, None, "wiki", "legacy-kept"),             # legacy, present
        (4, None, "wiki", "legacy-gone"),             # legacy, gone
    ]

    def test_modern_rows_match_on_note_path_legacy_on_identity(self):
        conn = FakeConnection(FakeCursor(rows=self.ROWS))
        orphans, total = importer.find_orphaned_chunks(
            conn, "engineering-hub",
            {("wiki", "legacy-kept")},
            {"wiki/kept.md"},
        )
        self.assertEqual(total, 4)
        self.assertEqual([o[0] for o in orphans], [2, 4])

    def test_rename_unchanged_content_is_candidate_then_self_corrects(self):
        # Rename fixture: old path absent from walk -> candidate; the import
        # pass then refreshes the unchanged fingerprint, which strips stale
        # and attaches the new note_path (existing refresh contract).
        conn = FakeConnection(FakeCursor(rows=[
            (7, "wiki/old-name.md", "wiki", "old-name")]))
        orphans, _ = importer.find_orphaned_chunks(
            conn, "engineering-hub", set(), {"wiki/new-name.md"})
        self.assertEqual([o[0] for o in orphans], [7])

        refresh_cursor = FakeCursor(rowcount=1)
        refresh_conn = FakeConnection(refresh_cursor)
        ok = importer.refresh_chunk_metadata(
            refresh_conn, "fp-rename",
            {"note_path": "wiki/new-name.md", "source_key": "k"})
        self.assertTrue(ok)
        sql, _ = refresh_cursor.calls[0]
        self.assertIn("metadata - 'stale' - 'stale_reason'", sql)


class StaleOrphanedChunksTests(unittest.TestCase):
    def test_flag_only_never_deletes(self):
        cursor = FakeCursor(rowcount=2)
        conn = FakeConnection(cursor)
        count = importer.stale_orphaned_chunks(conn, [2, 4])
        self.assertEqual(count, 2)
        self.assertEqual(conn.commits, 1)
        sql, params = cursor.calls[0]
        self.assertIn("UPDATE thoughts", sql)
        self.assertIn("orphaned_source_note", sql)
        self.assertNotIn("DELETE", sql.upper().replace("UPDATE", ""))
        self.assertEqual(params[0], [2, 4])

    def test_empty_ids_no_op(self):
        cursor = FakeCursor()
        conn = FakeConnection(cursor)
        self.assertEqual(importer.stale_orphaned_chunks(conn, []), 0)
        self.assertEqual(cursor.calls, [])


class FlagHygieneContractTests(unittest.TestCase):
    """String-level contracts on main() flag validation (loops live inline)."""

    SRC = (REPO / "vendor" / "obsidian-vault-import" / "import-obsidian.py").read_text()

    def test_commit_requires_stale_orphaned(self):
        self.assertIn("--commit only applies to --stale-orphaned", self.SRC)

    def test_commit_conflicts_with_dry_run(self):
        self.assertIn("--commit conflicts with --dry-run", self.SRC)

    def test_sweep_conflicts_with_after_window(self):
        self.assertIn("it cannot be combined with --after", self.SRC)


class PurgeSyncLogTests(unittest.TestCase):
    def test_drops_only_staled_paths(self):
        log = {"notes": {"a.md": {}, "b.md": {}, "c.md": {}}}
        removed = importer.purge_sync_log_paths(log, ["b.md", "missing.md", None])
        self.assertEqual(removed, 1)
        self.assertEqual(set(log["notes"]), {"a.md", "c.md"})


if __name__ == "__main__":
    unittest.main()
