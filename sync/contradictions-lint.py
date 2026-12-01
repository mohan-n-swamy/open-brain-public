#!/usr/bin/env python3
"""
contradictions-lint.py — flag wiki pages missing a "## Contradictions" section.

F2 mitigation (handover research; see docs/HANDOVER.md gotchas) §"Known failure
modes to engineer against" — the Karpathy Wiki vs OpenBrain research flagged
"contradiction smoothing" as a wiki-layer trap: wikis homogenise competing
signals, and OpenBrain then serves the homogenised "consensus" as if it
were truth. The cheapest mitigation is a required canonical field that
forces authors to surface the disagreements explicitly.

Today only research-type pages carry the section (convention from the
`/research` skill). Project and concept pages inherited the schema without
it. This lint closes the gap: every wiki page must have a
`## Contradictions` heading. If there are none for a given topic, say so
under the heading (e.g. "None surfaced yet.") — explicit beats absent.

Usage
-----
  python contradictions-lint.py                     # human report
  python contradictions-lint.py --format slack      # Markdown table for Slack
  python contradictions-lint.py --json              # machine-readable
  python contradictions-lint.py --vault <path>      # override default

Exit code: 0 if all pages have the section, 1 otherwise.
"""

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_VAULT = Path("/Users/developer/engineering hub")

WIKI_SUBPATHS = ["wiki"]

IGNORE_BASENAMES = {"index.md", "log.md", ".ingest-agent-prompt.md"}

# Match "## Contradictions" or "### Contradictions", tolerant of trailing text
# like "## Contradictions (resolved)".
CONTRADICTIONS_HEADING_RE = re.compile(
    r"^\s{0,3}#{2,3}\s+Contradictions\b",
    re.MULTILINE | re.IGNORECASE,
)


@dataclass
class Finding:
    page: Path
    reason: str  # "missing" or "empty"

    def to_dict(self) -> dict:
        return {"page": str(self.page), "reason": self.reason}


def find_wiki_pages(vault: Path) -> list[Path]:
    pages = []
    for sub in WIKI_SUBPATHS:
        root = vault / sub
        if not root.is_dir():
            continue
        for p in root.rglob("*.md"):
            if p.name in IGNORE_BASENAMES:
                continue
            if any(part.startswith(".") for part in p.parts):
                continue
            if "templates" in [part.lower() for part in p.parts]:
                continue
            pages.append(p)
    return pages


def section_is_empty(body: str) -> bool:
    """Heuristic: the Contradictions heading is there, but nothing
    meaningful follows it before the next heading / end-of-file.

    Ignores blank lines and horizontal rules between the heading and the
    next content line.
    """
    m = CONTRADICTIONS_HEADING_RE.search(body)
    if not m:
        return False
    after = body[m.end():]
    # Trim to the next heading of same-or-higher level.
    next_heading = re.search(r"^\s{0,3}#{1,3}\s+\w", after, re.MULTILINE)
    section_body = after[: next_heading.start()] if next_heading else after
    # Strip blank lines, horizontal rules, and trivial "N/A"-like fillers.
    cleaned = re.sub(r"^\s*(-{3,}|={3,})\s*$", "", section_body, flags=re.MULTILINE)
    cleaned = cleaned.strip()
    if not cleaned:
        return True
    # Single-word fillers that indicate no real content
    return cleaned.lower().strip(".- ") in {
        "", "none", "n/a", "none.", "tbd", "tbd.", "todo",
    }


def check_page(page: Path) -> Finding | None:
    try:
        body = page.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if not CONTRADICTIONS_HEADING_RE.search(body):
        return Finding(page=page, reason="missing")
    if section_is_empty(body):
        return Finding(page=page, reason="empty")
    return None


def format_human(findings: list[Finding], vault: Path) -> str:
    if not findings:
        return f"OK: all wiki pages under {vault}/wiki/ have a non-empty Contradictions section."
    missing = [f for f in findings if f.reason == "missing"]
    empty = [f for f in findings if f.reason == "empty"]
    lines = [
        f"{len(findings)} wiki pages need attention under {vault}/wiki/:",
        "",
    ]
    if missing:
        lines.append(f"missing '## Contradictions' heading ({len(missing)}):")
        for f in sorted(missing, key=lambda x: str(x.page)):
            rel = f.page.relative_to(vault) if vault in f.page.parents else f.page
            lines.append(f"  - {rel}")
        lines.append("")
    if empty:
        lines.append(f"empty Contradictions section ({len(empty)}):")
        for f in sorted(empty, key=lambda x: str(x.page)):
            rel = f.page.relative_to(vault) if vault in f.page.parents else f.page
            lines.append(f"  - {rel}")
    return "\n".join(lines)


def format_slack(findings: list[Finding], vault: Path) -> str:
    if not findings:
        return f":white_check_mark: All wiki pages under `{vault.name}` have a Contradictions section."
    missing = [f for f in findings if f.reason == "missing"]
    empty = [f for f in findings if f.reason == "empty"]
    lines = [f":warning: Contradictions-field lint — `{vault.name}`"]
    if missing:
        lines += [
            "",
            f"*{len(missing)} pages* missing `## Contradictions`:",
        ]
        for f in sorted(missing, key=lambda x: str(x.page))[:20]:
            rel = f.page.relative_to(vault) if vault in f.page.parents else f.page
            lines.append(f"- `{rel}`")
        if len(missing) > 20:
            lines.append(f"- … and {len(missing) - 20} more")
    if empty:
        lines += [
            "",
            f"*{len(empty)} pages* have an empty Contradictions section:",
        ]
        for f in sorted(empty, key=lambda x: str(x.page))[:20]:
            rel = f.page.relative_to(vault) if vault in f.page.parents else f.page
            lines.append(f"- `{rel}`")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--vault", type=Path, action="append", default=None)
    parser.add_argument("--format", choices=["human", "slack"], default="human")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    vaults: list[Path] = args.vault if args.vault else [DEFAULT_VAULT]
    results_by_vault: list[tuple[Path, list[Finding]]] = []

    for vault in vaults:
        vault = vault.expanduser().resolve()
        if not vault.is_dir():
            print(f"Skipping (not a directory): {vault}", file=sys.stderr)
            continue
        pages = find_wiki_pages(vault)
        findings = []
        for p in pages:
            f = check_page(p)
            if f:
                findings.append(f)
        results_by_vault.append((vault, findings))

    if args.json:
        out = {
            "vaults": [
                {"path": str(v), "findings": [f.to_dict() for f in fs]}
                for v, fs in results_by_vault
            ]
        }
        print(json.dumps(out, indent=2))
    elif args.format == "slack":
        for v, fs in results_by_vault:
            print(format_slack(fs, v))
            print()
    else:
        for v, fs in results_by_vault:
            print(format_human(fs, v))
            print()

    any_issues = any(fs for _, fs in results_by_vault)
    sys.exit(1 if any_issues else 0)


if __name__ == "__main__":
    main()
