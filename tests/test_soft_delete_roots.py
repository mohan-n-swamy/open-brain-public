"""soft-delete-sweep: vault roots per platform, and extra roots whose titles must never read as orphans."""
import sys

import pytest

from helpers import REPO, load_module

SWEEP = REPO / "sync" / "soft-delete-sweep.py"


def load(monkeypatch, tmp_path, platform, env=None):
    monkeypatch.setenv("HOME", str(tmp_path))
    for k in ("KNOWLEDGE_VAULT", "engineering_hub", "AGENTS_SPECS"):
        monkeypatch.delenv(k, raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sys, "platform", platform)
    return load_module("soft_delete_sweep_under_test", SWEEP)


def test_linux_defaults_are_the_vault_sync_folders(monkeypatch, tmp_path):
    m = load(monkeypatch, tmp_path, "linux")
    assert m.VAULTS["knowledge_garden"] == tmp_path / "vaults" / "KnowledgeGarden"
    assert m.VAULTS["engineering-hub"] == tmp_path / "vaults" / "engineering-hub"
    assert m.EXTRA_ROOTS["engineering-hub"] == [tmp_path / ".agents" / "specs"]


def test_macos_defaults_unchanged(monkeypatch, tmp_path):
    m = load(monkeypatch, tmp_path, "darwin")
    assert str(m.VAULTS["knowledge_garden"]).startswith("/Users/developer/Library/Mobile Documents/")
    assert str(m.VAULTS["engineering-hub"]) == "/Users/developer/engineering hub"


def test_env_wins(monkeypatch, tmp_path):
    m = load(monkeypatch, tmp_path, "linux", {"KNOWLEDGE_VAULT": "/k", "engineering_hub": "/c", "AGENTS_SPECS": "/s"})
    assert (str(m.VAULTS["knowledge_garden"]), str(m.VAULTS["engineering-hub"])) == ("/k", "/c")
    assert [str(p) for p in m.EXTRA_ROOTS["engineering-hub"]] == ["/s"]


def write(root, rel):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("x")


def test_specs_titles_are_not_orphans(monkeypatch, tmp_path):
    # openbrain-sync indexes ~/.agents/specs as engineering-hub; a mirror-only walk would delete those chunks
    m = load(monkeypatch, tmp_path, "linux")
    write(tmp_path / "vaults" / "engineering-hub", "wiki/page.md")
    write(tmp_path / ".agents" / "specs", "lean-rig/DECISIONS.md")
    in_db = {"page", "DECISIONS", "gone"}
    assert sorted(in_db - m.on_disk_titles("engineering-hub")) == ["gone"]


def test_missing_extra_root_only_skips(monkeypatch, tmp_path):
    m = load(monkeypatch, tmp_path, "linux")
    write(tmp_path / "vaults" / "engineering-hub", "wiki/page.md")
    assert m.on_disk_titles("engineering-hub") == {"page"}
    write(tmp_path / "vaults" / "KnowledgeGarden", "a/note.md")
    assert m.on_disk_titles("knowledge_garden") == {"note"}
