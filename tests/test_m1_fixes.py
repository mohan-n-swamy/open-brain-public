"""spec 001 M1 fixes — T-101/T-102/T-103/T-105 (audit 2026-06-10)."""
import importlib.util
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


importer = load_module(
    "import_obsidian_m1",
    REPO / "vendor" / "obsidian-vault-import" / "import-obsidian.py",
)


class FakeCursor:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, rows=None):
        self.cursor_obj = FakeCursor(rows)
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class ScannerPatternTests(unittest.TestCase):
    """T-103: modern token formats must be caught (audit H3: sk-ant sailed through)."""

    # Fixtures built by concatenation so neither gitleaks nor the importer's
    # own scanner ever sees a literal token-shaped string in this file.
    FIXTURES = [
        ("Anthropic API key", "sk-ant-" + "api03-" + "A1b2C3d4" * 3),
        ("Google API key", "AIza" + "SyA" + "x1y2z3w4" * 4),
        ("Slack token", "xoxb-" + "1234567890-" + "abcdefghij"),
        ("GitHub fine-grained PAT", "github_pat_" + "11ABCDEF01" + "23456789_abcdef"),
    ]

    def test_new_patterns_redact(self):
        for label, secret in self.FIXTURES:
            text = f"note containing {secret} in prose"
            redacted, labels = importer.redact_secrets(text)
            self.assertIn(label, labels, f"{label} not detected in {text!r}")
            self.assertNotIn(secret, redacted)
            self.assertIn("[REDACTED SECRET]", redacted)

    def test_anthropic_key_not_swallowed_by_openai_pattern(self):
        redacted, labels = importer.redact_secrets(
            "sk-ant-" + "api03-" + "A1b2C3d4" * 3)
        self.assertIn("Anthropic API key", labels)

    def test_plain_prose_untouched(self):
        text = "ask anthropic about the xbox slack channel AIspectrum"
        redacted, labels = importer.redact_secrets(text)
        self.assertEqual(redacted, text)
        self.assertEqual(labels, [])


class RepairMissingEmbeddingsTests(unittest.TestCase):
    """T-102: repair sweep re-embeds vector-less rows; dry-run counts only."""

    def setUp(self):
        self._orig = importer.generate_embedding
        importer.time.sleep = lambda *_: None

    def tearDown(self):
        importer.generate_embedding = self._orig

    def test_dry_run_counts_without_updates(self):
        conn = FakeConn(rows=[(1, "a"), (2, "b")])
        stats = importer.repair_missing_embeddings(conn, "key", dry_run=True)
        self.assertEqual(stats["found"], 2)
        self.assertEqual(stats["repaired"], 0)
        update_calls = [c for c in conn.cursor_obj.calls if "UPDATE" in c[0]]
        self.assertEqual(update_calls, [])

    def test_repairs_and_counts_failures(self):
        conn = FakeConn(rows=[(1, "ok"), (2, "fail")])
        importer.generate_embedding = (
            lambda content, key: [0.1] * 4 if content == "ok" else None)
        stats = importer.repair_missing_embeddings(conn, "key", dry_run=False)
        self.assertEqual(stats["found"], 2)
        self.assertEqual(stats["repaired"], 1)
        self.assertEqual(stats["failed"], 1)
        update_calls = [c for c in conn.cursor_obj.calls if "UPDATE" in c[0]]
        self.assertEqual(len(update_calls), 1)
        self.assertEqual(conn.commits, 1)


class EmbedShrinkOn400Tests(unittest.TestCase):
    """T-102 follow-up: char-truncation overshoots tokens on emoji/table-heavy
    notes; a 400 (input exceeds context) must shrink the slice, never
    backoff-retry the identical payload."""

    def setUp(self):
        self._post = importer.requests.post
        self._sleep = importer.time.sleep
        importer.time.sleep = lambda *_: None

    def tearDown(self):
        importer.requests.post = self._post
        importer.time.sleep = self._sleep

    @staticmethod
    def _reject_400():
        resp = importer.requests.Response()
        resp.status_code = 400
        return importer.requests.HTTPError(response=resp)

    def test_shrinks_until_fits(self):
        sent = []

        class OK:
            def raise_for_status(self):
                pass

            def json(self):
                return {"data": [{"embedding": [0.1] * 4}]}

        def fake_post(url, headers=None, json=None, timeout=None):
            sent.append(len(json["input"]))
            if len(json["input"]) > 3000:
                raise self._reject_400()
            return OK()

        importer.requests.post = fake_post
        emb = importer.generate_embedding("x" * 10000, "key")
        self.assertEqual(emb, [0.1] * 4)
        self.assertEqual(sent, [8000, 4000, 2000])

    def test_gives_up_after_floor(self):
        sent = []

        def fake_post(url, headers=None, json=None, timeout=None):
            sent.append(len(json["input"]))
            raise self._reject_400()

        importer.requests.post = fake_post
        emb = importer.generate_embedding("x" * 10000, "key")
        self.assertIsNone(emb)
        # all four sizes tried once, then retry budget burns at the floor
        self.assertEqual(sent[:4], [8000, 4000, 2000, 1000])
        self.assertTrue(all(s == 1000 for s in sent[4:]))


class SourceContractTests(unittest.TestCase):
    """T-101/T-105 contracts: failure paths never record success.

    String-level contracts on purpose (same style as test_search_contract):
    the loops live inline in main() — full extraction is M2 (_common.py).
    """

    OBSIDIAN = (REPO / "vendor" / "obsidian-vault-import" / "import-obsidian.py").read_text()
    GMAIL = (REPO / "sync" / "gmail-import.py").read_text()
    CALENDAR = (REPO / "sync" / "calendar-import.py").read_text()
    GDRIVE = (REPO / "sync" / "gdrive-import.py").read_text()

    def test_obsidian_embed_failure_continues(self):
        # T-101: the embed-failure branch must skip the insert.
        idx = self.OBSIDIAN.index("never insert a vector-less row")
        window = self.OBSIDIAN[idx: idx + 600]
        self.assertIn("continue", window)

    def test_importers_surface_account_failure(self):
        for name, src in [("gmail", self.GMAIL), ("calendar", self.CALENDAR),
                          ("gdrive", self.GDRIVE)]:
            self.assertIn('stats["account_failed"] = 1', src, name)
            self.assertIn('account_failed', src.split("=== IMPORT COMPLETE ===")[1], name)

    def test_importers_count_embed_failures_in_exit(self):
        for name, src in [("gmail", self.GMAIL), ("calendar", self.CALENDAR),
                          ("gdrive", self.GDRIVE)]:
            exit_block = src.split("=== IMPORT COMPLETE ===")[1]
            self.assertIn("embed_failures", exit_block, name)

    def test_failed_insert_not_logged(self):
        # gmail/calendar: continue between insert_failures and the log write
        for name, src, logvar in [("gmail", self.GMAIL, "msgs_log["),
                                  ("calendar", self.CALENDAR, "events_log[")]:
            fail_idx = src.index('stats["insert_failures"] += 1')
            log_idx = src.index(logvar, fail_idx)
            self.assertIn("continue", src[fail_idx:log_idx], name)
        # gdrive: doc-atomic flag gates the log write
        self.assertIn("doc_failed = True", self.GDRIVE)
        self.assertIn("if doc_failed:", self.GDRIVE)

    def test_gmail_honors_no_embed(self):
        loop_idx = self.GMAIL.index("Secret scan (mandatory unless")
        window = self.GMAIL[loop_idx: loop_idx + 2000]
        self.assertIn("if not args.no_embed:", window)


if __name__ == "__main__":
    unittest.main()
