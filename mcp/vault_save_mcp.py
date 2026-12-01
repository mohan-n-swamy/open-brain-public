#!/usr/bin/env python3
"""knowledge_garden-save MCP server — single tool to push content from Claude Desktop
into the KnowledgeGarden vault.

Architecture (per Mohan's framing 2026-04-26):
    Vault = STORAGE (raw + wiki)
    OB    = MAP (vector index over the vault)
    AI    = pulls via OB extraction; consults wiki for curated context

This server is the PUSH path: Claude Desktop → MCP tool → vault file →
OB sync (every 30 min) → searchable map.

Usage from Claude Desktop:
    "Save this to my KnowledgeGarden vault as 'capture pipeline architecture'"
    Claude Desktop calls save_to_vault(content=<...>, title="capture pipeline architecture")
    File appears at:
      KnowledgeGarden/raw/claude-sessions/2026-04-26-capture-pipeline-architecture.md

Defaults to raw/claude-sessions/. Override via category + subcategory params for
project-specific destinations (raw/projects/<name>, wiki/<category>/, etc.).

Run: invoked by Claude Desktop via MCP stdio transport. Config in
     ~/Library/Application Support/Claude/claude_desktop_config.json.
"""
from __future__ import annotations

import re
import os
from datetime import datetime
from pathlib import Path

from mcp.server.fastmcp import FastMCP

# Vault root — the canonical KnowledgeGarden path
VAULT = Path(os.environ.get("KNOWLEDGE_VAULT", os.path.expanduser("~/Obsidian/KnowledgeGarden")))
# Allowed top-level categories (matches PARA-style vault structure)
CATEGORY_PATHS = {
    "raw": "raw",                       # immutable source dumps (default)
    "wiki": "wiki",                     # distilled knowledge
    "research": "raw/research",         # research notes
    "capture": "0.capture",             # inbox-first triage
    "field": "1.field",                 # active project / people / meeting work
    "garden": "wiki/garden",            # evergreen distilled (3.garden retired 2026-06-01 → wiki/garden)
    "reference": "4.reference",         # external source material
}

mcp = FastMCP("knowledge_garden-save")


def _slugify(s: str) -> str:
    """Title → kebab-case filename slug (safe for macOS + iCloud sync)."""
    s = re.sub(r"\s+", " ", s).strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")[:80] or "untitled"


def _build_frontmatter(title: str, category: str, subcategory: str,
                       tags: list[str]) -> str:
    """Canonical KnowledgeGarden frontmatter for a Claude Desktop push."""
    canonical_type = "source" if category in ("raw", "capture") else "note"
    today = datetime.now().strftime("%Y-%m-%d")
    tag_list = ["source/claude-desktop"] + (tags or [])
    if canonical_type == "source":
        tag_list.append("clip")
    yaml_tags = ", ".join(tag_list)
    fm_lines = [
        "---",
        f"type: {canonical_type}",
        f"date: {today}",
        f"tags: [{yaml_tags}]",
        f'title: "{title}"',
        "source_type: claude-desktop",
        f"ingested_at: {datetime.now().isoformat(timespec='seconds')}",
    ]
    if category in ("research", "field", "garden", "wiki"):
        fm_lines.append("status: active")
    fm_lines.append("---")
    return "\n".join(fm_lines)


@mcp.tool()
def save_to_vault(
    content: str,
    title: str,
    category: str = "raw",
    subcategory: str = "claude-sessions",
    tags: list[str] | None = None,
) -> str:
    """Save content from Claude Desktop into the KnowledgeGarden vault.

    Args:
        content: The markdown content to save (the actual conversation, document,
            artifact body, etc.). Should not include frontmatter — this tool adds it.
        title: Human-readable title; will be slugified for filename.
        category: One of: raw, wiki, research, capture, field, garden, reference.
            Default: raw. Most pushes from Claude Desktop should land in raw and be
            promoted to wiki manually after curation.
        subcategory: Folder within the category. Default: claude-sessions.
            Examples: 'projects/<project-name>', 'artifacts', 'meetings', 'books'.
        tags: Optional extra tags to add to frontmatter (without leading #).
            Example: ['role/h', 'topic/architecture'].

    Returns:
        The relative vault path of the saved file (e.g.
        'raw/claude-sessions/2026-04-26-capture-pipeline.md').

    Convention:
      - Default destination raw/claude-sessions/ matches Mohan's "raw is storage,
        wiki is distilled" architecture (see [[capture-mantra]]).
      - All pushes get tag 'source/claude-desktop' for cross-cutting Dataview
        queries and OB filtering.
      - If file at the computed path already exists, appends -2, -3, ... to slug.
    """
    if category not in CATEGORY_PATHS:
        return (f"ERROR: unknown category {category!r}. "
                f"Allowed: {sorted(CATEGORY_PATHS.keys())}.")

    # Compute path
    today = datetime.now().strftime("%Y-%m-%d")
    slug = _slugify(title)
    base_dir = VAULT / CATEGORY_PATHS[category] / subcategory
    base_dir.mkdir(parents=True, exist_ok=True)
    candidate = base_dir / f"{today}-{slug}.md"

    # Avoid overwrite: append -2, -3, ...
    counter = 2
    while candidate.exists():
        candidate = base_dir / f"{today}-{slug}-{counter}.md"
        counter += 1
        if counter > 99:
            return "ERROR: too many duplicates with same title; rename and retry."

    # Build file
    fm = _build_frontmatter(title, category, subcategory, tags or [])
    body = content.strip()
    full = f"{fm}\n\n# {title}\n\n{body}\n"

    candidate.write_text(full, encoding="utf-8")
    rel = candidate.relative_to(VAULT)
    return str(rel)


@mcp.tool()
def list_vault_categories() -> str:
    """List the allowed top-level categories for save_to_vault and where each
    maps in the vault. Use this if unsure which category to pick."""
    lines = ["Vault category map (knowledge_garden-save):"]
    for cat, path in CATEGORY_PATHS.items():
        lines.append(f"  {cat:12s} → {path}/")
    lines.append("")
    lines.append("Default: raw → raw/claude-sessions/")
    lines.append("Promotion: raw → wiki happens via Mohan's manual curation.")
    return "\n".join(lines)


if __name__ == "__main__":
    mcp.run()
