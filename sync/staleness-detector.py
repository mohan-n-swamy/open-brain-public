#!/usr/bin/env python3
"""
staleness-detector.py — flag wiki pages whose "Last updated" claim is older
than any of the source files they reference.

F1 mitigation (handover research; see docs/HANDOVER.md gotchas) §"Known failure
modes to engineer against" — the Karpathy Wiki vs OpenBrain research flagged
"editorial drift / staleness-as-active-misinformation" as a wiki-layer trap
that OpenBrain inherits by indexing the quiet wrongness.

How it works
------------
For each wiki page under `$VAULT/wiki/*.md`:

1. Parse "Last updated: YYYY-MM-DD" from the page body.
2. Parse the "Sources:" line, extract `.md` file references.
3. For each resolvable source file, grab its mtime.
4. If the newest source's mtime is more than N days newer than the page's
   "Last updated" date, flag it. Default N=14 — shorter drifts are expected
   during active editing; 14 days means the page hasn't been touched even
   though the underlying truth has moved.

Pages with no "Last updated" frontmatter are flagged separately (can't tell
if they drifted — just missing the field).

Usage
-----
  python staleness-detector.py                         # human-readable report
  python staleness-detector.py --threshold-days 7      # tighter threshold
  python staleness-detector.py --format slack          # Markdown table for Slack
  python staleness-detector.py --vault /path/to/vault  # override default
  python staleness-detector.py --json                  # machine-readable output

Exit code: 0 if nothing stale, 1 if any page is stale/missing (so cron can
easily decide whether to post to Slack).
"""

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# Default vault = engineering hub (where this repo lives).
# To add KnowledgeGarden, pass --vault <path> on the CLI.
DEFAULT_VAULT = Path("/Users/developer/engineering hub")

# Pages under these subpaths of the vault are considered "wiki pages".
WIKI_SUBPATHS = ["wiki"]

# Page filenames that are indexes or logs, not content — skipped.
IGNORE_BASENAMES = {"index.md", "log.md", ".ingest-agent-prompt.md"}

# Parse YYYY-MM-DD from "**Last updated**: 2026-04-21" (tolerant of optional
# parenthetical suffix, bullet prefix, trailing text).
LAST_UPDATED_RE = re.compile(
    r"^\s*[-*]?\s*\*\*Last updated\*\*\s*[:\-]\s*(\d{4}-\d{2}-\d{2})",
    re.MULTILINE,
)

# Parse the Sources line. Captures everything after "**Sources**:" on that
# line OR continuation lines up to the next blank line or **bold** header.
SOURCES_BLOCK_RE = re.compile(
    r"^\s*\*\*Sources\*\*\s*[:\-]\s*(.+?)(?:\n\n|\n\s*\*\*|\Z)",
    re.MULTILINE | re.DOTALL,
)

# Extract .md file references inside a Sources block. Accept backticked
# paths, and bare tokens that must contain a `/` (so prose like
# "no CLAUDE.md exists" doesn't match — this bit us on v1).
MD_PATH_RE = re.compile(
    r"`([^`]+?\.md)`"                                          # backticked form
    r"|"
    r"(?<![/\w])([A-Za-z0-9_./\- ]*?/[A-Za-z0-9_./\- ]+?\.md)\b"  # bare path with slash
)


@dataclass
class Finding:
    page: Path
    last_updated: datetime | None = None
    newest_source: Path | None = None
    newest_source_mtime: datetime | None = None
    drift_days: int = 0
    resolved_sources: list[tuple[str, Path | None, datetime | None]] = field(default_factory=list)
    issue: str = ""  # set when something unusual (missing frontmatter, no sources)

    def to_dict(self) -> dict:
        return {
            "page": str(self.page),
            "last_updated": self.last_updated.date().isoformat() if self.last_updated else None,
            "newest_source": str(self.newest_source) if self.newest_source else None,
            "newest_source_mtime": (
                self.newest_source_mtime.date().isoformat()
                if self.newest_source_mtime else None
            ),
            "drift_days": self.drift_days,
            "issue": self.issue or None,
        }


def parse_last_updated(body: str) -> datetime | None:
    m = LAST_UPDATED_RE.search(body)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_source_paths(body: str) -> list[str]:
    m = SOURCES_BLOCK_RE.search(body)
    if not m:
        return []
    block = m.group(1)
    # Drop code-fence blocks if any accidentally caught
    if "```" in block:
        block = re.sub(r"```[\s\S]*?```", "", block)
    paths = []
    for match in MD_PATH_RE.finditer(block):
        p = (match.group(1) or match.group(2) or "").strip()
        if not p:
            continue
        # Skip URLs
        if p.startswith(("http://", "https://")):
            continue
        # Skip wiki-style references that aren't file paths (e.g. "[[foo]]")
        if "[[" in p or "]]" in p:
            continue
        # Accept both relative and common prefixed paths
        paths.append(p)
    # De-dup, preserve order
    seen = set()
    deduped = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    return deduped


def resolve_source(source: str, vault: Path) -> Path | None:
    """Try a few common path forms to locate the actual file.

    Wiki "Sources" lines use shorthand like `agent-copilot/CLAUDE.md` or
    `CAPA wizard/CLAUDE.md` — vault-relative from the `claude projects/
    <Org>/` subtree. We try the obvious prefixes.
    """
    source = source.strip()
    if not source:
        return None
    # Absolute path
    p = Path(source)
    if p.is_absolute() and p.is_file():
        return p
    # Try these in priority order (fast path — no globbing).
    for candidate in [
        vault / source,
        vault / "claude projects" / source,
        vault / "claude projects" / "NorthstarOps" / source,
        vault / "claude projects" / "Personal" / source,
    ]:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            pass
    # Last resort: suffix match under the known roots.
    # Python's Path.rglob doesn't take multi-segment patterns cleanly;
    # we reduce to a basename search then filter by suffix.
    basename = Path(source).name
    if not basename.endswith(".md"):
        return None
    for root in [vault / "claude projects", vault / "research", vault / "wiki"]:
        if root.is_dir():
            for hit in root.rglob(basename):
                if hit.is_file() and str(hit).endswith(source):
                    return hit
    return None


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


def check_page(page: Path, vault: Path, threshold_days: int) -> Finding | None:
    try:
        body = page.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return Finding(page=page, issue=f"unreadable: {e}")

    last_updated = parse_last_updated(body)
    if last_updated is None:
        return Finding(page=page, issue="missing **Last updated** frontmatter")

    source_strs = parse_source_paths(body)
    if not source_strs:
        # No sources listed -> nothing to compare; not necessarily stale.
        return None

    resolved = []
    newest_path = None
    newest_mtime: datetime | None = None

    for s in source_strs:
        src_path = resolve_source(s, vault)
        if src_path is None:
            resolved.append((s, None, None))
            continue
        try:
            mtime = datetime.fromtimestamp(src_path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            resolved.append((s, src_path, None))
            continue
        resolved.append((s, src_path, mtime))
        if newest_mtime is None or mtime > newest_mtime:
            newest_path = src_path
            newest_mtime = mtime

    if newest_mtime is None:
        # Sources listed but none resolve to actual files. Usually means
        # the Sources line is prose (e.g. "Project scan — no CLAUDE.md")
        # rather than a path list. Silent skip — not drift; don't alarm.
        return None

    drift_days = (newest_mtime - last_updated).days
    if drift_days <= threshold_days:
        return None  # fresh enough

    return Finding(
        page=page,
        last_updated=last_updated,
        newest_source=newest_path,
        newest_source_mtime=newest_mtime,
        drift_days=drift_days,
        resolved_sources=resolved,
    )


def format_human(findings: list[Finding], vault: Path) -> str:
    if not findings:
        return f"OK: no stale wiki pages under {vault}/wiki/"
    lines = [f"Found {len(findings)} issue(s) under {vault}/wiki/:\n"]
    for f in sorted(findings, key=lambda x: (-x.drift_days, str(x.page))):
        rel = f.page.relative_to(vault) if vault in f.page.parents else f.page
        if f.issue:
            lines.append(f"  [{f.issue}] {rel}")
        else:
            lines.append(
                f"  [{f.drift_days:3d}d drift] {rel}\n"
                f"    last updated:  {f.last_updated.date().isoformat()}\n"
                f"    newest source: {f.newest_source_mtime.date().isoformat()} "
                f"({f.newest_source.relative_to(vault) if vault in f.newest_source.parents else f.newest_source})"
            )
    return "\n".join(lines)


def format_slack(findings: list[Finding], vault: Path) -> str:
    if not findings:
        return f":white_check_mark: No stale wiki pages under `{vault.name}`."

    # Separate drift vs "issue" (missing frontmatter etc.)
    drifts = [f for f in findings if not f.issue]
    issues = [f for f in findings if f.issue]

    lines = [
        f":warning: Wiki staleness report — `{vault.name}`",
        "",
    ]
    if drifts:
        lines += [
            f"*{len(drifts)} pages* drifted >{0}d behind their sources:",
            "",
            "| Page | Last updated | Newest source | Drift |",
            "|------|--------------|---------------|-------|",
        ]
        for f in sorted(drifts, key=lambda x: -x.drift_days):
            rel = f.page.relative_to(vault) if vault in f.page.parents else f.page
            src_rel = (
                f.newest_source.relative_to(vault)
                if vault in f.newest_source.parents else f.newest_source
            )
            lines.append(
                f"| `{rel}` | {f.last_updated.date().isoformat()} "
                f"| `{src_rel}` @ {f.newest_source_mtime.date().isoformat()} "
                f"| {f.drift_days}d |"
            )
    if issues:
        lines += ["", f"*{len(issues)} pages* with schema issues:", ""]
        for f in issues:
            rel = f.page.relative_to(vault) if vault in f.page.parents else f.page
            lines.append(f"- `{rel}` — {f.issue}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument(
        "--vault", type=Path, action="append", default=None,
        help="Vault root (can be passed multiple times). Default: engineering hub.",
    )
    parser.add_argument(
        "--threshold-days", type=int, default=14,
        help="Flag pages whose sources are >N days newer than Last updated (default 14).",
    )
    parser.add_argument(
        "--format", choices=["human", "slack"], default="human",
        help="Output format.",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Emit findings as JSON to stdout (overrides --format).",
    )
    args = parser.parse_args()

    vaults: list[Path] = args.vault if args.vault else [DEFAULT_VAULT]

    all_findings_by_vault: list[tuple[Path, list[Finding]]] = []

    for vault in vaults:
        vault = vault.expanduser().resolve()
        if not vault.is_dir():
            print(f"Skipping (not a directory): {vault}", file=sys.stderr)
            continue
        pages = find_wiki_pages(vault)
        findings: list[Finding] = []
        for p in pages:
            f = check_page(p, vault, args.threshold_days)
            if f:
                findings.append(f)
        all_findings_by_vault.append((vault, findings))

    if args.json:
        out = {
            "threshold_days": args.threshold_days,
            "vaults": [
                {
                    "path": str(vault),
                    "findings": [f.to_dict() for f in findings],
                }
                for vault, findings in all_findings_by_vault
            ],
        }
        print(json.dumps(out, indent=2))
    elif args.format == "slack":
        for vault, findings in all_findings_by_vault:
            print(format_slack(findings, vault))
            print()
    else:
        for vault, findings in all_findings_by_vault:
            print(format_human(findings, vault))
            print()

    any_issues = any(findings for _, findings in all_findings_by_vault)
    sys.exit(1 if any_issues else 0)


if __name__ == "__main__":
    main()
