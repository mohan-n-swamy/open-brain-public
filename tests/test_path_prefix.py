"""--path-prefix namespaces a second root under a shared --vault label."""
import tempfile
import unittest
from pathlib import Path

from helpers import load_module, REPO

importer = load_module(
    "import_obsidian_pathprefix",
    REPO / "vendor" / "obsidian-vault-import" / "import-obsidian.py",
)


class PathPrefixTests(unittest.TestCase):
    def _root(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        (Path(d.name) / "lean-rig").mkdir()
        (Path(d.name) / "lean-rig" / "DECISIONS.md").write_text("# d\n")
        (Path(d.name) / "top.md").write_text("# t\n")
        return Path(d.name)

    def test_default_paths_unchanged(self):
        got = {r for _, r, _, _ in importer.iter_notes(self._root(), set())}
        self.assertEqual(got, {"top.md", "lean-rig/DECISIONS.md"})

    def test_prefix_applies_to_path_and_folder(self):
        rows = {r: f for _, r, f, _ in importer.iter_notes(
            self._root(), set(), "agents-specs")}
        self.assertEqual(rows["agents-specs/lean-rig/DECISIONS.md"],
                         "agents-specs/lean-rig")
        self.assertEqual(rows["agents-specs/top.md"], "agents-specs")


if __name__ == "__main__":
    unittest.main()
