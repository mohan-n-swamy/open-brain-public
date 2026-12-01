"""G-guard for the fat-section atomization fix (P1 headingless + P2 oversized).

chunk_note previously (a) bailed to a whole-note thought for long HEADINGLESS
notes — the LLM splitter never fired — and (b) stopped at llm_distill's 1-3-atom
cap + 8k-char truncation, leaving a still-fat atom for huge sections. These tests
pin both fixes with a mocked llm_distill so a future refactor can't silently
re-introduce the blob. Mocking (not the live LLM) per feedback_mock_not_system:
the load-bearing invariant is "no atom stays over threshold + full content is
covered", which is deterministic and testable without a model call.
"""
import unittest

from helpers import load_module, REPO


importer = load_module(
    "import_obsidian",
    REPO / "vendor" / "obsidian-vault-import" / "import-obsidian.py",
)


def _words(n, tag="w"):
    return " ".join(f"{tag}{i}" for i in range(n))


class FatSectionAtomizeTests(unittest.TestCase):
    def setUp(self):
        self._orig = importer.llm_distill

    def tearDown(self):
        importer.llm_distill = self._orig

    def test_headingless_long_note_is_llm_split(self):
        """P1: a long note with no ## headings must still go through the LLM
        splitter, not fall back to one whole-note thought."""
        calls = []

        def fake_distill(title, content, api_key):
            calls.append(content)
            # split into 3 roughly-equal, each under threshold
            return [_words(200), _words(200), _words(200)]

        importer.llm_distill = fake_distill
        body = _words(2000)  # long, zero headings
        note = {"body": body, "title": "Transcript Export"}
        out = importer.chunk_note(note, use_llm=True, openrouter_key="k")

        self.assertGreater(len(out), 1, "headingless long note must atomize, not stay whole")
        self.assertTrue(all(c["was_llm_chunked"] for c in out))
        self.assertTrue(calls, "llm_distill must have been invoked")

    def test_no_headings_no_llm_falls_back_to_whole(self):
        """Guard: with use_llm off, headingless note still returns one thought
        (preserves the --no-llm fast path — no behavior change there)."""
        note = {"body": _words(2000), "title": "T"}
        out = importer.chunk_note(note, use_llm=False, openrouter_key="")
        self.assertEqual(len(out), 1)
        self.assertFalse(out[0]["was_llm_chunked"])

    def test_oversized_atom_is_recursively_resplit(self):
        """P2: if llm_distill returns an atom still over LLM_CHUNK_THRESHOLD, it
        is re-split until under threshold (bounded by _MAX_SPLIT_DEPTH).

        Content-based (not call-count) mock so it's deterministic under
        windowing: a fat input halves each call; once under threshold it stays."""
        def fake_distill(title, content, api_key):
            n = importer.word_count(content)
            if n > importer.LLM_CHUNK_THRESHOLD:
                half = n // 2
                return [_words(half), _words(n - half)]
            return [content]

        importer.llm_distill = fake_distill
        # small enough to avoid windowing; isolate the re-split axis
        section = _words(importer.LLM_CHUNK_THRESHOLD + 400)
        atoms = importer._split_section("T", section, "Open questions", api_key="k")
        fat = [a for a in atoms if importer.word_count(a["content"]) > importer.LLM_CHUNK_THRESHOLD]
        self.assertEqual(fat, [], "no atom may remain over threshold after re-split")

    def test_recursion_is_depth_bounded(self):
        """A stubborn LLM that always returns one fat atom must not infinite-loop;
        recursion stops at _MAX_SPLIT_DEPTH and keeps the last atom."""
        def always_fat(title, content, api_key):
            return [_words(importer.LLM_CHUNK_THRESHOLD + 500)]

        importer.llm_distill = always_fat
        atoms = importer._split_section("T", _words(1500), None, api_key="k")
        self.assertTrue(atoms, "must still return something, not loop/empty")

    def test_windowing_covers_content_beyond_8k(self):
        """Content longer than the 8k distill window is fully covered: each
        window is distilled, so total input seen across calls exceeds one window."""
        seen = []

        def fake_distill(title, content, api_key):
            seen.append(len(content))
            return [content[:50]]  # tiny atom, under threshold

        importer.llm_distill = fake_distill
        big = "x " * 9000  # ~18k chars, > _DISTILL_WINDOW
        importer._split_section("T", big, "S", api_key="k")
        self.assertGreater(len(seen), 1, "content over 8k must be windowed into >1 distill call")
        self.assertGreaterEqual(sum(seen), len(big) * 0.8, "most of the content must be distilled, not truncated")


if __name__ == "__main__":
    unittest.main()
