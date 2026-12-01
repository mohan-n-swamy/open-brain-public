#!/usr/bin/env python3
"""
import-obsidian.py — Import an Obsidian vault into Open Brain as searchable thoughts.

Parses markdown files with frontmatter, chunks long notes into atomic thoughts,
generates embeddings, and inserts into the thoughts table.

--- FORK vs upstream 7595a88 ---
Upstream wrote to Supabase REST with OpenRouter embeddings.
This fork writes directly to self-hosted Postgres (psycopg2) with local
Ollama embeddings (bge-m3, 1024 dim) + chat (llama3.2:3b). See UPSTREAM.md
for the diff summary and README.md for deployment / tunnel instructions.
--- END FORK ---

Usage:
  python import-obsidian.py /path/to/vault --vault <name> --dry-run
  python import-obsidian.py /path/to/vault --vault engineering-hub --limit 20 --verbose
  python import-obsidian.py /path/to/vault --vault knowledge_garden

Parsing logic adapted from the OpenBrainBeta MCP server (vaultprime_build.py),
battle-tested on 4,600+ Obsidian notes.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import frontmatter
except ImportError:
    print("Missing dependency: python-frontmatter")
    print("Run: pip install -r requirements.txt")
    sys.exit(1)

try:
    import requests
except ImportError:
    print("Missing dependency: requests")
    print("Run: pip install -r requirements.txt")
    sys.exit(1)

# --- FORK vs upstream 7595a88 ---
# Added psycopg2 for direct Postgres inserts (replaces Supabase REST).
try:
    import psycopg2
    from psycopg2 import errors as pg_errors
    from psycopg2.extras import Json as PgJson
except ImportError:
    print("Missing dependency: psycopg2-binary")
    print("Run: pip install -r requirements.txt")
    sys.exit(1)
# --- END FORK ---


# ── Config ───────────────────────────────────────────────────────────────────

# --- FORK vs upstream 7595a88 ---
# .env loading hoisted to module level (was inside main()) so the constants
# below can pick up values from .env, not just shell env. setdefault means
# shell env still wins if already set.
def _load_env():
    env_file = Path(__file__).parent / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, _, value = line.partition('=')
                value = value.strip().strip('"').strip("'")
                os.environ.setdefault(key.strip(), value)
_load_env()
# --- END FORK ---

# Folders always skipped (Obsidian internals)
ALWAYS_SKIP = {".obsidian", ".trash", ".git", "node_modules"}

# Default minimum word count to include a note
DEFAULT_MIN_WORDS = 50

# Chunking thresholds
WHOLE_NOTE_THRESHOLD = 500      # notes under this word count → 1 thought
LLM_CHUNK_THRESHOLD = 1000     # sections over this → LLM distillation

# --- FORK vs upstream 7595a88 ---
# Embed + chat routed at local Ollama by default (bge-m3 / llama3.2:3b) so
# KnowledgeGarden vault PII never transits a cloud provider. All knobs env-overridable.
# When running from Mac against the VPS, set via SSH-tunneled ports:
#   export EMBEDDING_API_BASE=http://localhost:11435/v1
#   export CHAT_API_BASE=http://localhost:11435/v1
EMBEDDING_API_BASE = os.environ.get("EMBEDDING_API_BASE", "http://localhost:11435/v1")
EMBEDDING_API_KEY = os.environ.get("EMBEDDING_API_KEY", "not-needed")
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "bge-m3")
EMBEDDING_DIMS = 1024  # was 1536 for text-embedding-3-small

CHAT_API_BASE = os.environ.get("CHAT_API_BASE", EMBEDDING_API_BASE)
CHAT_API_KEY = os.environ.get("CHAT_API_KEY", EMBEDDING_API_KEY)
LLM_MODEL = os.environ.get("CHAT_MODEL", "llama3.2:3b")  # was openai/gpt-4o-mini
# --- END FORK ---

# API retry settings
MAX_RETRIES = 3
RETRY_BACKOFF = 2  # seconds, doubles each retry

# Secret detection patterns — (label, compiled regex, replacement)
SECRET_PATTERNS = [
    # --- FORK spec 001 T-103: modern token formats the upstream list misses.
    # Anthropic keys contain hyphens (sk-ant-api03-...) so the OpenAI pattern
    # below can never match them — char class has no '-', match dies at 'sk-ant'.
    ("Anthropic API key", re.compile(r'sk-ant-[a-zA-Z0-9_-]{20,}'), "[REDACTED SECRET]"),
    ("Google API key", re.compile(r'AIza[0-9A-Za-z_-]{30,}'), "[REDACTED SECRET]"),
    ("Slack token", re.compile(r'xox[abprs]-[0-9A-Za-z-]{10,}'), "[REDACTED SECRET]"),
    ("GitHub fine-grained PAT", re.compile(r'github_pat_[0-9A-Za-z_]{20,}'), "[REDACTED SECRET]"),
    # --- END FORK ---
    ("OpenAI/OpenRouter API key", re.compile(r'sk-(?:or-v1-|proj-|live-)?[a-zA-Z0-9]{20,}'), "[REDACTED SECRET]"),
    ("JWT token", re.compile(r'eyJ[a-zA-Z0-9_-]{20,}\.[a-zA-Z0-9_-]{20,}'), "[REDACTED SECRET]"),
    ("GitHub token", re.compile(r'gh[ps]_[a-zA-Z0-9]{36,}'), "[REDACTED SECRET]"),
    ("GitHub OAuth token", re.compile(r'gho_[a-zA-Z0-9]{36,}'), "[REDACTED SECRET]"),
    ("AWS access key", re.compile(r'AKIA[0-9A-Z]{16}'), "[REDACTED SECRET]"),
    ("Supabase key", re.compile(r'sbp_[a-zA-Z0-9]{20,}'), "[REDACTED SECRET]"),
    ("Private key block", re.compile(
        r'-----BEGIN [A-Z ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z ]+ PRIVATE KEY-----'
    ), "[REDACTED PRIVATE KEY]"),
    ("Generic secret assignment", re.compile(
        r'((?:password|secret|token|api_key|apikey|api_secret|access_token|auth_token)'
        r'\s*[=:]\s*)["\']?[a-zA-Z0-9_\-/.]{16,}["\']?',
        re.IGNORECASE,
    ), r'\1[REDACTED]'),
    ("Connection string with credentials", re.compile(
        r'((?:postgres|mysql|mongodb|redis)://)[^:\s]+:[^@\s]+@',
        re.IGNORECASE,
    ), r'\1[REDACTED]@'),
]


def scan_for_secrets(text: str) -> str | None:
    """Return the label of the first secret pattern found, or None if clean."""
    for label, pattern, _replacement in SECRET_PATTERNS:
        if pattern.search(text):
            return label
    return None


def redact_secrets(text: str) -> tuple[str, list[str]]:
    """Replace all detected secret values and return redaction labels."""
    labels = []
    redacted = text
    for label, pattern, replacement in SECRET_PATTERNS:
        redacted, count = pattern.subn(replacement, redacted)
        if count:
            labels.append(label)
    return redacted, labels

# Summarization prompt for long sections
SUMMARIZATION_PROMPT = """You are extracting atomic thoughts from an Obsidian note section.

Given the following section from a note titled "{title}", distill it into 1-3 standalone thoughts.
Each thought must make sense to someone with ZERO prior context — not compressed notes, but full
standalone statements.

Rules:
- Each thought should capture ONE distinct idea, fact, or insight
- Include relevant context (who, what, when) so the thought stands alone
- Keep each thought under 300 words
- Return valid JSON: {{"thoughts": ["thought 1 text", "thought 2 text"]}}

Section content:
{content}"""


# ── Obsidian Parsing (from vaultprime_build.py) ─────────────────────────────

WIKILINK_RE = re.compile(r'\[\[([^\]|#]+?)(?:\|[^\]]+)?\]\]')
INLINE_TAG_RE = re.compile(r'(?<!\w)#([A-Za-z0-9_/-]+)')

# Patterns to strip before inline tag extraction (avoid false positives)
_CODE_FENCE_RE = re.compile(r'```[\s\S]*?```')
_INLINE_CODE_RE = re.compile(r'`[^`]+`')
_HTML_COMMENT_RE = re.compile(r'<!--[\s\S]*?-->')
_HTML_TAG_RE = re.compile(r'<[^>]+>')


def _strip_non_tag_regions(text: str) -> str:
    """Remove code blocks, inline code, HTML comments, and HTML tags."""
    text = _CODE_FENCE_RE.sub('', text)
    text = _INLINE_CODE_RE.sub('', text)
    text = _HTML_COMMENT_RE.sub('', text)
    text = _HTML_TAG_RE.sub('', text)
    return text


def iter_notes(vault_root: Path, skip_folders: set, path_prefix: str = ""):
    """Yield (full_path, relative_path, folder, title) for every .md file.

    path_prefix is prepended to relative_path (and folder). It namespaces a
    second root imported under an existing --vault label so its paths cannot
    collide with that vault's own note paths in source_key or the sync log."""
    all_skip = ALWAYS_SKIP | skip_folders
    for root, dirs, files in os.walk(vault_root):
        dirs[:] = [d for d in dirs if d not in all_skip and not d.startswith('.')]
        for fname in sorted(files):
            if not fname.endswith('.md'):
                continue
            full = Path(root) / fname
            rel = full.relative_to(vault_root)
            if path_prefix:
                rel = Path(path_prefix) / rel
            folder = str(rel.parent) if str(rel.parent) != '.' else ''
            title = fname[:-3]
            yield full, str(rel), folder, title


def parse_note(path: Path):
    """Return (metadata_dict, body_text, wikilinks, inline_tags)."""
    try:
        post = frontmatter.load(str(path))
        meta = dict(post.metadata)
        body = post.content
    except Exception:
        meta = {}
        try:
            body = path.read_text(errors='replace')
        except Exception:
            body = ''

    # Extract wikilinks from body + frontmatter values
    wikilinks = WIKILINK_RE.findall(body)
    for v in meta.values():
        if isinstance(v, str):
            wikilinks += WIKILINK_RE.findall(v)
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, str):
                    wikilinks += WIKILINK_RE.findall(item)
    wikilinks = list(dict.fromkeys(w.strip() for w in wikilinks))

    # Extract inline tags with false-positive stripping
    clean_body = _strip_non_tag_regions(body)
    inline_tags = list(dict.fromkeys(INLINE_TAG_RE.findall(clean_body)))

    return meta, body, wikilinks, inline_tags


def extract_date(meta: dict, path: Path) -> str:
    """Extract date from frontmatter or file mtime. Returns ISO date string."""
    for key in ('date', 'created', 'created_at', 'date_created'):
        val = meta.get(key)
        if val:
            if isinstance(val, datetime):
                return val.strftime('%Y-%m-%d')
            s = str(val).strip()[:10]
            # Basic validation: looks like YYYY-MM-DD
            if re.match(r'^\d{4}-\d{2}-\d{2}$', s):
                return s
    # Fallback to file modification time
    try:
        mtime = path.stat().st_mtime
        return datetime.fromtimestamp(mtime, tz=timezone.utc).strftime('%Y-%m-%d')
    except Exception:
        return datetime.now(tz=timezone.utc).strftime('%Y-%m-%d')


def word_count(text: str) -> int:
    return len(text.split())


# ── Chunking ─────────────────────────────────────────────────────────────────

def chunk_by_headings(body: str, title: str) -> list[dict]:
    """Split note body on ## headings. Returns list of {section, content}."""
    # Find all headings
    parts = re.split(r'^(#{1,6}\s+.+)$', body, flags=re.MULTILINE)

    chunks = []
    current_section = title  # content before first heading
    current_content = []

    for part in parts:
        heading_match = re.match(r'^#{1,6}\s+(.+)$', part.strip())
        if heading_match:
            # Save previous section if it has content
            text = '\n'.join(current_content).strip()
            if text and word_count(text) > 10:
                chunks.append({'section': current_section, 'content': text})
            current_section = heading_match.group(1).strip()
            current_content = []
        else:
            current_content.append(part)

    # Save last section
    text = '\n'.join(current_content).strip()
    if text and word_count(text) > 10:
        chunks.append({'section': current_section, 'content': text})

    return chunks


def chunk_note(note: dict, use_llm: bool, openrouter_key: str,
               verbose: bool = False) -> list[dict]:
    """Chunk a parsed note into atomic thoughts.

    Returns list of dicts: {content, section, was_llm_chunked}
    """
    body = note['body']
    title = note['title']
    wc = word_count(body)

    # Short note → one thought
    if wc <= WHOLE_NOTE_THRESHOLD:
        return [{'content': body.strip(), 'section': None, 'was_llm_chunked': False}]

    # Has headings → split on them
    chunks = chunk_by_headings(body, title)

    # Headingless long note (P1): no ## structure to split on, but the body is
    # long enough that a single whole-note chunk embeds as a muddy multi-topic
    # blob. Feed the whole body through the LLM splitter under a synthetic
    # section so it still atomizes (transcript-style meeting exports hit this).
    if len(chunks) <= 1:
        if use_llm and openrouter_key:
            return _split_section(title, body.strip(), None, api_key=openrouter_key,
                                  verbose=verbose)
        return [{'content': body.strip(), 'section': None, 'was_llm_chunked': False}]

    # Process each chunk — LLM fallback for long sections
    results = []
    for chunk in chunks:
        if word_count(chunk['content']) > LLM_CHUNK_THRESHOLD and use_llm and openrouter_key:
            results.extend(_split_section(title, chunk['content'], chunk['section'],
                                          api_key=openrouter_key, verbose=verbose))
        else:
            results.append({
                'content': chunk['content'],
                'section': chunk['section'],
                'was_llm_chunked': False,
            })

    return results


# Bound recursion so a pathological section (or an LLM that keeps returning one
# over-threshold atom) can't loop forever. 3 levels handles a ~1-3x-per-call
# fan-out down from the largest sections observed (~6k words) to <THRESHOLD.
_MAX_SPLIT_DEPTH = 3


# llm_distill truncates a single call's input to this many chars. A section
# longer than one window would lose its tail, so _split_section windows first.
_DISTILL_WINDOW = 8000


def _distill_windows(content: str):
    """Yield ≤_DISTILL_WINDOW-char windows of content, split on a newline
    boundary where possible so a thought isn't cut mid-sentence. llm_distill
    truncates a single call to _DISTILL_WINDOW chars, so anything longer must be
    windowed here or its tail is silently dropped."""
    if len(content) <= _DISTILL_WINDOW:
        yield content
        return
    rest = content
    while rest:
        if len(rest) <= _DISTILL_WINDOW:
            yield rest
            return
        cut = rest.rfind("\n", 0, _DISTILL_WINDOW)
        cut = cut if cut > _DISTILL_WINDOW // 2 else _DISTILL_WINDOW
        yield rest[:cut]
        rest = rest[cut:]


def _split_section(title: str, content: str, section: str | None, api_key: str,
                   verbose: bool = False, depth: int = 0) -> list[dict]:
    """LLM-split one section into atoms (P1/P2 fixes).

    Two orthogonal axes:
    - WINDOWING covers the whole section past the 8k distill limit (no tail loss).
    - DEPTH-bounded RE-SPLIT breaks any atom still over LLM_CHUNK_THRESHOLD so a
      huge section doesn't stop at llm_distill's 1-3-atom cap.
    Windowing does NOT consume the re-split depth budget — the two are separate."""
    results = []
    for window in _distill_windows(content):
        window = window.strip()
        if not window:
            continue
        if verbose:
            print(f"    LLM chunking section: {section} "
                  f"({word_count(window)} words, depth {depth})")
        for atom in llm_distill(title, window, api_key):
            if (word_count(atom) > LLM_CHUNK_THRESHOLD and depth < _MAX_SPLIT_DEPTH
                    and atom.strip() != window):
                # Still fat and not bottomed-out / stalled → re-split (deeper).
                results.extend(_split_section(title, atom, section, api_key=api_key,
                                              verbose=verbose, depth=depth + 1))
            else:
                results.append({'content': atom, 'section': section,
                                'was_llm_chunked': True})
    return results


def llm_distill(title: str, content: str, api_key: str) -> list[str]:
    """Use LLM to distill a long section into 1-3 atomic thoughts."""
    # Truncate content to avoid token limits
    if len(content) > 8000:
        content = content[:8000] + "\n[... truncated]"

    prompt = SUMMARIZATION_PROMPT.format(title=title, content=content)

    for attempt in range(MAX_RETRIES):
        try:
            # --- FORK vs upstream 7595a88: use CHAT_API_BASE (defaults to local Ollama). ---
            resp = requests.post(
                f"{CHAT_API_BASE}/chat/completions",
                headers={
                    "Authorization": f"Bearer {CHAT_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": LLM_MODEL,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.3,
                    "response_format": {"type": "json_object"},
                },
                timeout=60,  # local Ollama is slower than OpenRouter on CPU
            )
            # --- END FORK ---
            resp.raise_for_status()
            data = resp.json()
            text = data["choices"][0]["message"]["content"]
            parsed = json.loads(text)
            thoughts = parsed.get("thoughts", [])
            if thoughts and isinstance(thoughts, list):
                return [t for t in thoughts if isinstance(t, str) and t.strip()]
        except (requests.RequestException, json.JSONDecodeError, KeyError) as e:
            if attempt < MAX_RETRIES - 1:
                wait = RETRY_BACKOFF * (2 ** attempt)
                print(f"    LLM retry in {wait}s: {e}")
                time.sleep(wait)
            else:
                print(f"    LLM failed after {MAX_RETRIES} attempts, using raw content")

    # Fallback: return content as-is
    return [content.strip()]


# ── Embeddings ───────────────────────────────────────────────────────────────

def generate_embedding(text: str, api_key: str) -> list[float] | None:
    """Generate embedding via the configured OpenAI-compatible endpoint.

    --- FORK vs upstream 7595a88 ---
    Points at EMBEDDING_API_BASE (defaults to local Ollama at
    http://localhost:11435/v1). Upstream hard-coded openrouter.ai.
    api_key arg kept for signature compat but ignored in favour of the
    module-level EMBEDDING_API_KEY. Local Ollama doesn't need auth but
    OpenAI-compatible clients send a Bearer anyway.
    --- END FORK ---
    """
    # Char-slicing is only a proxy for tokens: emoji/table-heavy notes observed
    # near 1 token/char (vs the usual ~4 chars/token), so 8000 chars can exceed
    # the embedder's context and Ollama answers 400 "input length exceeds the
    # context length". A 400 is deterministic — shrink the slice and resend
    # instead of backoff-retrying the identical payload.
    limits = [8000, 4000, 2000, 1000]
    attempt = 0
    while attempt < MAX_RETRIES:
        try:
            resp = requests.post(
                f"{EMBEDDING_API_BASE}/embeddings",
                headers={
                    "Authorization": f"Bearer {EMBEDDING_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": EMBEDDING_MODEL,
                    "input": text[:limits[0]],
                },
                timeout=60,  # local Ollama on CPU is slower than OpenRouter
            )
            resp.raise_for_status()
            data = resp.json()
            return data["data"][0]["embedding"]
        except (requests.RequestException, KeyError, IndexError) as e:
            status = getattr(getattr(e, 'response', None), 'status_code', None)
            if status == 400 and len(limits) > 1:
                limits.pop(0)
                continue
            elif status == 400:
                # At floor size — 400 is deterministic, no retry will help
                print(f"  Embedding failed: input too long at minimum slice ({limits[0]} chars)")
                return None
            attempt += 1
            if attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF * (2 ** (attempt - 1))
                if status == 429:
                    retry_after = getattr(e, 'response', None)
                    retry_after = int(retry_after.headers.get('Retry-After', wait)) if retry_after else wait
                    print(f"  Rate limited by OpenRouter. Retrying in {retry_after}s "
                          f"(attempt {attempt}/{MAX_RETRIES})")
                    time.sleep(retry_after)
                else:
                    time.sleep(wait)
            else:
                if status == 429:
                    print(f"  Embedding failed: rate limit exceeded after {MAX_RETRIES} retries. "
                          f"Try again later or use --limit to reduce batch size.")
                else:
                    print(f"  Embedding failed: {e}")
                return None
    return None


# ── Postgres (self-hosted OB) ────────────────────────────────────────────────
# --- FORK vs upstream 7595a88: Supabase REST replaced with psycopg2 direct insert.
# Signature changed: accepts a live psycopg2 connection instead of URL + key.
# All call sites updated. The UNIQUE index on (metadata->>'content_fingerprint')
# gives us DB-level dedup; psycopg2 raises UniqueViolation which we catch.
# ---

# --- FORK vs upstream 7595a88: fingerprint pre-check helper. ---
# Upstream runs embed -> insert -> catch UniqueViolation -> rollback.
# Cost: every duplicate wastes one bge-m3 embed (2-4s on CPU Ollama).
# On a resume after SIGTERM, the first N chunks are all dupes => N × ~3s wasted.
# This helper lets the main loop short-circuit to "duplicate" on a fast
# index lookup (the UNIQUE partial index on metadata->>'content_fingerprint'
# makes this an index scan, not a seq scan).
def fingerprint_exists(conn, fingerprint: str) -> bool:
    if not fingerprint:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM thoughts "
                "WHERE metadata->>'content_fingerprint' = %s LIMIT 1",
                (fingerprint,),
            )
            return cur.fetchone() is not None
    except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
        conn.rollback()
        print(f"  fingerprint check failed (will fall through to insert): {e}",
              flush=True)
        return False
    except Exception as e:
        conn.rollback()
        print(f"  fingerprint check failed (will fall through to insert): {e}",
              flush=True)
        return False
# --- END FORK ---


def insert_thought(content: str, embedding: list[float] | None, metadata: dict,
                   conn,
                   created_at: str | None = None,
                   fingerprint: str | None = None) -> str:
    """Insert a thought into the self-hosted thoughts table via psycopg2.

    Returns 'inserted', 'duplicate', or 'failed'.
    """
    # Fingerprint goes inside metadata because our schema's UNIQUE index is on
    # (metadata->>'content_fingerprint'), not a separate column.
    if fingerprint and 'content_fingerprint' not in metadata:
        metadata = {**metadata, 'content_fingerprint': fingerprint}

    # pgvector's text format: [1.0,2.0,...]
    emb_str = '[' + ','.join(repr(float(x)) for x in embedding) + ']' if embedding else None

    for attempt in range(MAX_RETRIES):
        try:
            with conn.cursor() as cur:
                if emb_str is not None and created_at:
                    cur.execute(
                        "INSERT INTO thoughts (content, embedding, metadata, created_at) "
                        "VALUES (%s, %s::vector, %s, %s)",
                        (content, emb_str, PgJson(metadata), created_at),
                    )
                elif emb_str is not None:
                    cur.execute(
                        "INSERT INTO thoughts (content, embedding, metadata) "
                        "VALUES (%s, %s::vector, %s)",
                        (content, emb_str, PgJson(metadata)),
                    )
                elif created_at:
                    cur.execute(
                        "INSERT INTO thoughts (content, metadata, created_at) "
                        "VALUES (%s, %s, %s)",
                        (content, PgJson(metadata), created_at),
                    )
                else:
                    cur.execute(
                        "INSERT INTO thoughts (content, metadata) VALUES (%s, %s)",
                        (content, PgJson(metadata)),
                    )
            conn.commit()
            return "inserted"
        except pg_errors.UniqueViolation:
            conn.rollback()
            return "duplicate"
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            # Connection-level problem; retry with backoff
            conn.rollback()
            if attempt < MAX_RETRIES - 1:
                wait = RETRY_BACKOFF * (2 ** attempt)
                print(f"  DB connection error, retrying in {wait}s: {e}", flush=True)
                time.sleep(wait)
                continue
            print(f"  Insert failed after {MAX_RETRIES} retries: {e}", flush=True)
            return "failed"
        except Exception as e:
            conn.rollback()
            print(f"  Insert failed: {e}", flush=True)
            return "failed"
    return "failed"


# ── Sync Log ─────────────────────────────────────────────────────────────────

SYNC_LOG_FILE = "obsidian-sync-log.json"


def load_sync_log(recipe_dir: Path) -> dict:
    log_path = recipe_dir / SYNC_LOG_FILE
    if log_path.exists():
        try:
            return json.loads(log_path.read_text())
        except Exception:
            pass
    return {"vault_path": "", "last_run": "", "notes": {}}


def save_sync_log(recipe_dir: Path, log: dict):
    log_path = recipe_dir / SYNC_LOG_FILE
    log_path.write_text(json.dumps(log, indent=2))


def content_hash(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def content_fingerprint(text: str) -> str:
    """SHA-256 fingerprint of normalized content for DB-level dedup."""
    normalized = re.sub(r'\s+', ' ', text.strip().lower())
    return hashlib.sha256(normalized.encode()).hexdigest()


# --- FORK vs upstream 7595a88: stable source identity + revision supersession. ---
def source_key(vault: str, note_path: str, section: str | None, chunk_index: int) -> str:
    """Stable identity for one source-note chunk position across revisions."""
    raw = "\x1f".join([vault, note_path, section or "", str(chunk_index)])
    return hashlib.sha256(raw.encode()).hexdigest()


def refresh_chunk_metadata(conn, fingerprint: str, metadata: dict) -> bool:
    """Attach current source metadata to an existing fingerprint and reactivate it.

    topic_compacted rows are EXEMPT from reactivation (specs/003 C7): that stale
    is a deliberate downstream compaction decision, not revision/move churn —
    re-import must not silently undo it (the Sunday full-window walk would
    otherwise clear ALL compaction weekly).
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE thoughts "
                "SET metadata = (metadata - 'stale' - 'stale_reason') || %s::jsonb "
                "WHERE metadata->>'content_fingerprint' = %s "
                "  AND COALESCE(metadata->>'stale_reason', '') != 'topic_compacted'",
                (PgJson(metadata), fingerprint),
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        print(f"  Metadata refresh failed for duplicate chunk: {e}", flush=True)
        return False


# --- FORK spec 001 T-102: repair vector-less rows left by the pre-T-101 bug. ---
def repair_missing_embeddings(conn, api_key: str, dry_run: bool = False) -> dict:
    """Re-embed rows where embedding IS NULL (any source — gmail/calendar/drive
    rows hit the same pre-fix fall-through). Idempotent; safe to re-run."""
    stats = {"found": 0, "repaired": 0, "failed": 0}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, content FROM thoughts WHERE embedding IS NULL ORDER BY id"
            )
            rows = cur.fetchall()
    except Exception as e:
        conn.rollback()
        print(f"  Repair scan failed: {e}", file=sys.stderr)
        stats["failed"] += 1
        return stats

    stats["found"] = len(rows)
    print(f"  Vector-less rows found: {stats['found']}", flush=True)
    if dry_run or not rows:
        return stats

    for row_id, content in rows:
        embedding = generate_embedding(content, api_key)
        if not embedding:
            stats["failed"] += 1
            print(f"  Re-embed failed for chunk {row_id}", flush=True)
            continue
        emb_str = '[' + ','.join(repr(float(x)) for x in embedding) + ']'
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE thoughts SET embedding = %s::vector WHERE id = %s",
                    (emb_str, row_id),
                )
            conn.commit()
            stats["repaired"] += 1
        except Exception as e:
            conn.rollback()
            stats["failed"] += 1
            print(f"  Repair update failed for chunk {row_id}: {e}", flush=True)
        time.sleep(0.15)

    return stats
# --- END FORK ---


def sanitize_existing_secret_rows(conn, vault: str, api_key: str) -> dict:
    """Scrub secret-bearing Obsidian rows and regenerate sanitized embeddings."""
    stats = {"scanned": 0, "sanitized": 0, "deduplicated": 0, "failed": 0}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, content, metadata FROM thoughts "
                "WHERE metadata->>'source' = 'obsidian' "
                "  AND metadata->>'vault' = %s "
                "ORDER BY id",
                (vault,),
            )
            rows = cur.fetchall()
    except Exception as e:
        conn.rollback()
        print(f"  Existing-row secret scan failed: {e}", flush=True)
        stats["failed"] += 1
        return stats

    for row_id, content, metadata in rows:
        stats["scanned"] += 1
        redacted, labels = redact_secrets(content)
        if not labels:
            continue

        embedding = generate_embedding(redacted, api_key)
        if not embedding:
            stats["failed"] += 1
            continue

        fingerprint = content_fingerprint(redacted)
        emb_str = '[' + ','.join(repr(float(x)) for x in embedding) + ']'
        sanitized_meta = {
            **(metadata or {}),
            "content_fingerprint": fingerprint,
            "secrets_redacted": labels,
            "sanitized_at": datetime.now(tz=timezone.utc).isoformat(),
        }

        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM thoughts "
                    "WHERE metadata->>'content_fingerprint' = %s AND id <> %s "
                    "LIMIT 1",
                    (fingerprint, row_id),
                )
                duplicate = cur.fetchone()
                if duplicate:
                    cur.execute(
                        "UPDATE thoughts "
                        "SET content = %s, embedding = %s::vector, metadata = %s "
                        "WHERE id = %s",
                        (redacted, emb_str, PgJson(sanitized_meta), duplicate[0]),
                    )
                    cur.execute("DELETE FROM thoughts WHERE id = %s", (row_id,))
                    stats["deduplicated"] += 1
                else:
                    cur.execute(
                        "UPDATE thoughts "
                        "SET content = %s, embedding = %s::vector, metadata = %s "
                        "WHERE id = %s",
                        (redacted, emb_str, PgJson(sanitized_meta), row_id),
                    )
                    stats["sanitized"] += 1
            conn.commit()
        except Exception as e:
            conn.rollback()
            stats["failed"] += 1
            print(f"  Existing-row sanitization failed for chunk {row_id}: {e}", flush=True)

    return stats


def mark_orphaned_legacy_chunks_stale(
    conn,
    vault: str,
    current_note_identities: set[tuple[str, str]],
) -> int | None:
    """Mark active legacy chunks stale when their source note no longer exists."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, COALESCE(metadata->>'folder', ''), metadata->>'title' "
                "FROM thoughts "
                "WHERE metadata->>'source' = 'obsidian' "
                "  AND metadata->>'vault' = %s "
                "  AND metadata->>'source_key' IS NULL "
                "  AND (metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')",
                (vault,),
            )
            orphan_ids = [
                row_id for row_id, folder, title in cur.fetchall()
                if (folder, title) not in current_note_identities
            ]
            if not orphan_ids:
                return 0
            cur.execute(
                "UPDATE thoughts "
                "SET metadata = (metadata - 'canonical') || "
                "  '{\"stale\":\"true\",\"stale_reason\":\"orphaned_source_note\"}'::jsonb "
                "WHERE id = ANY(%s)",
                (orphan_ids,),
            )
            updated = cur.rowcount
        conn.commit()
        return updated
    except Exception as e:
        conn.rollback()
        print(f"  Orphaned legacy cleanup failed: {e}", flush=True)
        return None


def mark_obsolete_note_chunks_stale(
    conn,
    vault: str,
    note_path: str,
    title: str,
    folder: str,
    current_fingerprints: set[str],
) -> int | None:
    """Mark prior active chunks stale after a complete current note revision exists.

    Legacy rows lack note_path, so the fallback identity uses title + folder.
    History remains queryable with include_stale=true.
    """
    if not current_fingerprints:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE thoughts "
                "SET metadata = (metadata - 'canonical') || "
                "  '{\"stale\":\"true\",\"stale_reason\":\"superseded_source_revision\"}'::jsonb "
                "WHERE metadata->>'source' = 'obsidian' "
                "  AND metadata->>'vault' = %s "
                "  AND ("
                "    metadata->>'note_path' = %s "
                "    OR (metadata->>'note_path' IS NULL "
                "        AND metadata->>'title' = %s "
                "        AND COALESCE(metadata->>'folder', '') = %s)"
                "  ) "
                "  AND COALESCE(metadata->>'content_fingerprint', '') <> ALL(%s) "
                "  AND (metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')",
                (vault, note_path, title, folder, list(current_fingerprints)),
            )
            updated = cur.rowcount
        conn.commit()
        return updated
    except Exception as e:
        conn.rollback()
        print(f"  Revision supersession failed for {note_path}: {e}", flush=True)
        return None


# FORK spec 001 T-106: full orphan sweep (modern source_key rows + legacy).
def orphan_sweep_guard(conn, vault: str, walked_count: int) -> str | None:
    """Vault-presence fail-fast: staling is only trustworthy when the current
    walk is. Baseline is the DB's distinct active note_path count for this
    vault — NOT the sync log, which is shared across vaults (vault_path flips
    per import and the notes dict mixes both vaults' relative paths)."""
    if walked_count == 0:
        return ("vault walk found 0 notes — vault missing or unmounted; "
                "refusing to stale")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(DISTINCT metadata->>'note_path') FROM thoughts "
                "WHERE metadata->>'source' = 'obsidian' "
                "  AND metadata->>'vault' = %s "
                "  AND metadata->>'note_path' IS NOT NULL "
                "  AND (metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')",
                (vault,),
            )
            baseline = cur.fetchone()[0] or 0
    except Exception as e:
        conn.rollback()
        return f"baseline query failed: {e}"
    if baseline and walked_count < 0.5 * baseline:
        return (f"walked only {walked_count} notes but the DB holds {baseline} "
                "active note paths for this vault — vault looks unmounted or "
                "partially materialized; refusing to stale")
    return None


def orphan_breaker(candidate_count: int, active_total: int, max_pct: float) -> str | None:
    """--max-stale-pct circuit breaker: abort when the sweep would stale an
    implausibly large share of the vault's active chunks."""
    if not candidate_count or not active_total:
        return None
    pct = 100.0 * candidate_count / active_total
    if pct > max_pct:
        return (f"{pct:.1f}% of {active_total} active chunks would be staled "
                f"(limit {max_pct:g}%)")
    return None


def find_orphaned_chunks(conn, vault, current_note_identities, current_note_paths):
    """Active chunks whose source note is absent from the current walk.

    Modern rows (note_path in metadata) match on note_path; legacy rows fall
    back to (folder, title). Returns ([(id, note_path, folder, title)],
    active_total) or (None, 0) on scan failure."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, metadata->>'note_path', "
                "       COALESCE(metadata->>'folder', ''), metadata->>'title' "
                "FROM thoughts "
                "WHERE metadata->>'source' = 'obsidian' "
                "  AND metadata->>'vault' = %s "
                "  AND (metadata->>'stale' IS NULL OR metadata->>'stale' != 'true')",
                (vault,),
            )
            rows = cur.fetchall()
    except Exception as e:
        conn.rollback()
        print(f"  Orphan scan failed: {e}", flush=True)
        return None, 0
    orphans = []
    for row_id, note_path, folder, title in rows:
        if note_path:
            absent = note_path not in current_note_paths
        else:
            absent = (folder, title) not in current_note_identities
        if absent:
            orphans.append((row_id, note_path, folder, title))
    return orphans, len(rows)


def stale_orphaned_chunks(conn, chunk_ids) -> int | None:
    """Flag-only staling for the sweep — never deletes; history stays
    queryable via include_stale=true and a re-presented note un-stales
    itself through the fingerprint refresh path."""
    if not chunk_ids:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE thoughts "
                "SET metadata = (metadata - 'canonical') || "
                "  '{\"stale\":\"true\",\"stale_reason\":\"orphaned_source_note\"}'::jsonb "
                "WHERE id = ANY(%s)",
                (list(chunk_ids),),
            )
            updated = cur.rowcount
        conn.commit()
        return updated
    except Exception as e:
        conn.rollback()
        print(f"  Orphan staling failed: {e}", flush=True)
        return None


def purge_sync_log_paths(sync_log: dict, note_paths) -> int:
    """Self-correction half of the sweep: drop staled paths from the sync log
    so a re-presented note isn't skipped as an unchanged duplicate — its
    re-import hits the fingerprint refresh, which strips the stale flag."""
    notes_log = sync_log.get("notes") or {}
    removed = 0
    for path in note_paths:
        if path and path in notes_log:
            del notes_log[path]
            removed += 1
    return removed
# --- END FORK ---


# ── Main Pipeline ────────────────────────────────────────────────────────────

def main():
    # Force unbuffered stdout so progress is visible in background/piped runs
    sys.stdout.reconfigure(line_buffering=True)

    parser = argparse.ArgumentParser(
        description="Import an Obsidian vault into Open Brain as searchable thoughts."
    )
    parser.add_argument("vault_path", help="Path to the Obsidian vault root directory")
    # --- FORK vs upstream 7595a88 ---
    parser.add_argument("--vault", type=str, default="",
                        help="Vault name tag for the metadata.vault field "
                             "(e.g. engineering-hub, knowledge_garden). Required for live imports.")
    # --- END FORK ---
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview what would be imported without inserting")
    parser.add_argument("--limit", type=int, default=0,
                        help="Process only the first N notes (0 = all)")
    parser.add_argument("--min-words", type=int, default=DEFAULT_MIN_WORDS,
                        help=f"Skip notes with fewer than N words (default: {DEFAULT_MIN_WORDS})")
    parser.add_argument("--skip-folders", type=str, default="",
                        help="Comma-separated additional folder names to skip")
    parser.add_argument("--force", action="store_true",
                        help="Reprocess notes even when sync-log content hash matches; "
                             "use for revision reconciliation")
    parser.add_argument("--metadata-only", action="store_true",
                        help="Refresh metadata for existing fingerprints only; "
                             "never embed or insert content")
    parser.add_argument("--sanitize-existing-secrets", action="store_true",
                        help="Scrub secret-bearing existing Obsidian rows and "
                             "regenerate their embeddings before import")
    parser.add_argument("--stale-orphaned-legacy", action="store_true",
                        help="Mark active legacy chunks stale when their source "
                             "note is absent from the complete vault scan "
                             "(subsumed by --stale-orphaned, kept for compat)")
    # FORK spec 001 T-106
    parser.add_argument("--stale-orphaned", action="store_true",
                        help="Full orphan sweep: list active chunks (modern + "
                             "legacy) whose source note is absent from the vault "
                             "scan. List-only by default; --commit applies.")
    parser.add_argument("--commit", action="store_true",
                        help="Apply --stale-orphaned staling (default: list-only)")
    parser.add_argument("--max-stale-pct", type=float, default=20.0,
                        help="Abort the orphan sweep when more than this %% of "
                             "active chunks would be staled (circuit breaker, "
                             "default: 20)")
    parser.add_argument("--only-path", action="append", default=[],
                        help="Only process this vault-relative note path; repeatable")
    parser.add_argument("--path-prefix", type=str, default="",
                        help="Prefix every note path with this (e.g. agents-specs) so a "
                             "second root can share a --vault label without path collisions")
    parser.add_argument("--after", type=str, default="",
                        help="Only import notes modified after this date (YYYY-MM-DD)")
    parser.add_argument("--no-llm", action="store_true",
                        help="Disable LLM chunking (heading splits only, no API cost)")
    parser.add_argument("--no-embed", action="store_true",
                        help="Skip embedding generation (insert thoughts without vectors)")
    parser.add_argument("--no-secret-scan", action="store_true",
                        help="Disable secret detection (not recommended)")
    parser.add_argument("--verbose", action="store_true",
                        help="Show detailed progress")
    parser.add_argument("--report", action="store_true",
                        help="Generate a markdown summary report")
    # FORK spec 001 T-102
    parser.add_argument("--repair-missing-embeddings", action="store_true",
                        help="Standalone mode: re-embed rows WHERE embedding IS NULL, "
                             "then exit. Honors --dry-run (count only). Must run against "
                             "the same embedder as inserts (bge-m3 1024d — preflight enforces).")
    args = parser.parse_args()
    if args.metadata_only:
        args.force = True
    # FORK spec 001 T-106 flag hygiene
    if args.commit and not args.stale_orphaned:
        print("Error: --commit only applies to --stale-orphaned.", file=sys.stderr)
        sys.exit(1)
    if args.commit and args.dry_run:
        print("Error: --commit conflicts with --dry-run.", file=sys.stderr)
        sys.exit(1)
    if args.stale_orphaned and args.after:
        # Moves don't change mtime: under --after the date filter would block
        # the re-import that un-stales a moved note — self-correction breaks.
        print("Error: --stale-orphaned requires a full-window run; "
              "it cannot be combined with --after.", file=sys.stderr)
        sys.exit(1)

    vault_root = Path(args.vault_path).expanduser().resolve()
    if not vault_root.is_dir():
        print(f"Error: vault not found at {vault_root}", file=sys.stderr)
        sys.exit(1)
    if not (vault_root / ".obsidian").is_dir():
        print(f"Warning: {vault_root} doesn't have a .obsidian/ folder — "
              "are you sure this is an Obsidian vault?", file=sys.stderr)

    # --- FORK vs upstream 7595a88 ---
    # .env loading is now hoisted to module-level. Supabase + OpenRouter env
    # reads replaced with Postgres + local Ollama. openrouter_key kept as a
    # variable for compat with existing call sites (chunk_note takes it
    # positionally) but the value is now immaterial -- generate_embedding
    # and llm_distill read EMBEDDING_API_KEY / CHAT_API_KEY from module-level.
    openrouter_key = os.environ.get("EMBEDDING_API_KEY", "not-needed")

    db_host = os.environ.get("DB_HOST", "localhost")
    db_port = int(os.environ.get("DB_PORT", "5433"))
    db_name = os.environ.get("DB_NAME", "openbrain")
    db_user = os.environ.get("DB_USER", "postgres")
    db_password = os.environ.get("DB_PASSWORD", "")

    # FORK spec 001 T-106: the orphan sweep is vault-scoped and reads the DB
    # even when the surrounding import is a dry run.
    if not args.dry_run or args.stale_orphaned:
        if not args.vault:
            print("Error: --vault <name> is required for live imports "
                  "(e.g. --vault engineering-hub, --vault knowledge_garden)", file=sys.stderr)
            sys.exit(1)
        if not db_password:
            print("Error: DB_PASSWORD not set. Put it in .env or shell env.",
                  file=sys.stderr)
            sys.exit(1)

    # LLM chunking always attempted unless --no-llm (local Ollama has no
    # per-request cost). Heading-splits are the fallback if llm_distill fails.
    use_llm = not args.no_llm

    # Db connection opened once, reused across inserts. Closed at end.
    db_conn = None
    # FORK spec 001 T-102/T-106: repair + orphan-sweep modes need the DB even
    # under --dry-run.
    if not args.dry_run or args.repair_missing_embeddings or args.stale_orphaned:
        try:
            db_conn = psycopg2.connect(
                host=db_host,
                port=db_port,
                dbname=db_name,
                user=db_user,
                password=db_password,
                connect_timeout=10,
            )
        except psycopg2.Error as e:
            print(f"Error: could not connect to Postgres at {db_host}:{db_port}/{db_name}: {e}",
                  file=sys.stderr)
            print("  Check DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD and the SSH tunnel.",
                  file=sys.stderr)
            sys.exit(1)

    # ── Preflight: validate connections before any real work ──────────────────

    if not args.dry_run or args.repair_missing_embeddings or args.stale_orphaned:
        print("Preflight check...", flush=True)

        # Postgres: verify the thoughts table exists
        try:
            with db_conn.cursor() as cur:
                cur.execute("SELECT 1 FROM thoughts LIMIT 1")
                cur.fetchone()  # empty table is fine; just verify no error
        except psycopg2.Error as e:
            db_conn.rollback()
            print(f"Error: 'thoughts' table not reachable: {e}", file=sys.stderr)
            print("  Did init.sql run? Is DB_NAME correct?", file=sys.stderr)
            sys.exit(1)

        # Embedding endpoint: verify the configured base is reachable
        if not args.no_embed:
            test_embedding = generate_embedding("preflight check", openrouter_key)
            if not test_embedding:
                print("Error: embedding preflight failed.", file=sys.stderr)
                print(f"  EMBEDDING_API_BASE={EMBEDDING_API_BASE}", file=sys.stderr)
                print(f"  EMBEDDING_MODEL={EMBEDDING_MODEL}", file=sys.stderr)
                print("  If using Ollama locally: is the model pulled? "
                      "`ollama list` on the VPS should show bge-m3.", file=sys.stderr)
                sys.exit(1)
            # FORK spec 001 T-101: dim assertion belongs HERE (every embed run).
            # It was misnested inside the sanitize block below — never ran on
            # normal imports, NameError'd under --no-embed --sanitize-existing-secrets.
            if len(test_embedding) != EMBEDDING_DIMS:
                print(f"Error: embedding returned {len(test_embedding)} dims, "
                      f"expected {EMBEDDING_DIMS}.", file=sys.stderr)
                print("  Model/schema mismatch. init.sql locks vector(1024) for bge-m3.",
                      file=sys.stderr)
                sys.exit(1)
        if args.sanitize_existing_secrets:
            print("Sanitizing existing secret-bearing Obsidian rows...", flush=True)
            sanitize_stats = sanitize_existing_secret_rows(
                db_conn,
                args.vault,
                openrouter_key,
            )
            print(
                "  Existing rows: "
                f"scanned={sanitize_stats['scanned']} "
                f"sanitized={sanitize_stats['sanitized']} "
                f"deduplicated={sanitize_stats['deduplicated']} "
                f"failed={sanitize_stats['failed']}",
                flush=True,
            )
            if sanitize_stats["failed"]:
                print("Error: existing-row secret sanitization was incomplete.",
                      file=sys.stderr)
                sys.exit(1)

        print(f"  Postgres + embedding ({EMBEDDING_API_BASE}, {EMBEDDING_MODEL}, "
              f"{EMBEDDING_DIMS}d) verified.", flush=True)
        print()
    # --- END FORK ---

    # --- FORK spec 001 T-102: standalone repair mode (after preflight, then exit).
    if args.repair_missing_embeddings:
        if args.no_embed:
            print("Error: --repair-missing-embeddings requires embedding "
                  "(drop --no-embed).", file=sys.stderr)
            sys.exit(1)
        print("Repairing vector-less rows..."
              + (" (dry-run: count only)" if args.dry_run else ""), flush=True)
        repair_stats = repair_missing_embeddings(
            db_conn, openrouter_key, dry_run=args.dry_run)
        print(f"  found={repair_stats['found']} "
              f"repaired={repair_stats['repaired']} "
              f"failed={repair_stats['failed']}", flush=True)
        sys.exit(1 if repair_stats["failed"] else 0)
    # --- END FORK ---

    # Parse skip folders
    skip_folders = set()
    if args.skip_folders:
        skip_folders = {f.strip() for f in args.skip_folders.split(",") if f.strip()}

    # Parse --after date
    after_ts = 0.0
    if args.after:
        try:
            after_ts = datetime.strptime(args.after, "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            ).timestamp()
        except ValueError:
            print(f"Error: invalid date format '{args.after}', use YYYY-MM-DD",
                  file=sys.stderr)
            sys.exit(1)

    # Load sync log
    recipe_dir = Path(__file__).parent
    sync_log = load_sync_log(recipe_dir)

    print(f"Vault:    {vault_root}")
    print(f"Mode:     {'DRY RUN' if args.dry_run else 'LIVE IMPORT'}")
    if use_llm:
        print(f"Chunking: hybrid (headings + LLM fallback)")
    else:
        print(f"Chunking: headings only (--no-llm)")
    print()

    # ── Stage 1+2: Walk + Parse ──────────────────────────────────────────────

    print("Scanning vault...")
    notes = []
    parse_errors = 0

    for full_path, rel_path, folder, title in iter_notes(vault_root, skip_folders, args.path_prefix.strip('/')):
        try:
            meta, body, wikilinks, inline_tags = parse_note(full_path)
        except Exception as e:
            parse_errors += 1
            if parse_errors <= 5:
                print(f"  Parse error: {rel_path}: {e}")
            continue

        # Normalize tags from frontmatter
        raw_tags = meta.get('tags', [])
        if isinstance(raw_tags, str):
            raw_tags = [raw_tags]
        tags = [str(t) for t in (raw_tags or [])]

        # Combine frontmatter + inline tags
        all_tags = list(dict.fromkeys(tags + inline_tags))

        try:
            mtime = full_path.stat().st_mtime
        except Exception:
            mtime = 0.0

        notes.append({
            'title': title,
            'path': rel_path,
            'folder': folder,
            'body': body,
            'tags': all_tags,
            'wikilinks': wikilinks,
            'meta': meta,
            'mtime': mtime,
            'full_path': full_path,
        })

    print(f"  Found {len(notes)} notes ({parse_errors} parse errors)")
    if args.stale_orphaned_legacy and not args.dry_run:
        current_note_identities = {
            (note["folder"], note["title"]) for note in notes
        }
        orphaned = mark_orphaned_legacy_chunks_stale(
            db_conn,
            args.vault,
            current_note_identities,
        )
        if orphaned is None:
            print("Error: orphaned legacy cleanup was incomplete.", file=sys.stderr)
            sys.exit(1)
        print(f"  Orphaned legacy chunks staled: {orphaned}")

    # FORK spec 001 T-106: full orphan sweep (modern source_key rows + legacy).
    if args.stale_orphaned:
        guard_err = orphan_sweep_guard(db_conn, args.vault, len(notes))
        if guard_err:
            print(f"Error: orphan sweep refused: {guard_err}", file=sys.stderr)
            sys.exit(1)
        sweep_paths = {note["path"] for note in notes}
        sweep_identities = {(note["folder"], note["title"]) for note in notes}
        orphans, active_total = find_orphaned_chunks(
            db_conn, args.vault, sweep_identities, sweep_paths)
        if orphans is None:
            print("Error: orphan sweep scan failed.", file=sys.stderr)
            sys.exit(1)
        print(f"  Orphan sweep: {len(orphans)} candidate(s) of "
              f"{active_total} active chunks")
        for row_id, note_path, folder, title in orphans[:200]:
            print(f"    [{row_id}] {note_path or f'{folder}/{title} (legacy)'}")
        if len(orphans) > 200:
            print(f"    ... and {len(orphans) - 200} more")
        breaker_err = orphan_breaker(len(orphans), active_total, args.max_stale_pct)
        if breaker_err:
            print(f"Error: orphan sweep aborted — {breaker_err}. Review the "
                  "list; raise --max-stale-pct only if it is genuinely correct.",
                  file=sys.stderr)
            sys.exit(1)
        if not args.commit:
            print("  Orphan sweep: list-only (no rows staled) — "
                  "pass --commit to apply")
        elif orphans:
            staled = stale_orphaned_chunks(db_conn, [o[0] for o in orphans])
            if staled is None:
                print("Error: orphan staling was incomplete.", file=sys.stderr)
                sys.exit(1)
            removed = purge_sync_log_paths(
                sync_log, [o[1] for o in orphans if o[1]])
            if removed:
                save_sync_log(recipe_dir, sync_log)
            print(f"  Orphan sweep: staled {staled} chunk(s); "
                  f"sync-log entries dropped: {removed}")

    # ── Stage 3: Filter ──────────────────────────────────────────────────────

    filtered = []
    skip_reasons = {
        "path_filter": 0,
        "short": 0,
        "duplicate": 0,
        "date_filter": 0,
        "template": 0,
    }
    only_paths = set(args.only_path)

    for note in notes:
        if only_paths and note['path'] not in only_paths:
            skip_reasons["path_filter"] += 1
            continue

        # Skip short notes
        if word_count(note['body']) < args.min_words:
            skip_reasons["short"] += 1
            continue

        # Skip if already imported with same content
        c_hash = content_hash(note['body'])
        existing = sync_log.get("notes", {}).get(note['path'])
        if not args.force and existing and existing.get("content_hash") == c_hash:
            skip_reasons["duplicate"] += 1
            continue

        # Skip by date
        if after_ts and note['mtime'] < after_ts:
            skip_reasons["date_filter"] += 1
            continue

        # Skip template files (heuristic: in Templates/ folder or has templater syntax)
        if "templates" in note['folder'].lower():
            skip_reasons["template"] += 1
            continue

        note['_hash'] = c_hash
        filtered.append(note)

    if args.limit and args.limit > 0:
        filtered = filtered[:args.limit]

    print(f"  After filtering: {len(filtered)} notes to import")
    if args.dry_run and args.verbose:
        for n in filtered:
            print(f"    would index: {n['path']}")
    for reason, count in skip_reasons.items():
        if count:
            print(f"    Skipped ({reason}): {count}")
    print()

    if not filtered:
        print("Nothing to import.")
        return

    # ── Stage 4: Chunk ───────────────────────────────────────────────────────

    print("Chunking notes into thoughts...")
    all_thoughts = []

    for i, note in enumerate(filtered):
        chunks = chunk_note(note, use_llm, openrouter_key, verbose=args.verbose)
        note_date = extract_date(note['meta'], note['full_path'])

        for chunk_index, chunk in enumerate(chunks):
            # Format content with context prefix
            section_part = f" > {chunk['section']}" if chunk['section'] else ""
            content = f"[Obsidian: {note['title']} | {note['folder']}{section_part}] {chunk['content']}"
            redaction_labels = []
            if not args.no_secret_scan:
                content, redaction_labels = redact_secrets(content)
            fingerprint = content_fingerprint(content)

            thought = {
                'content': content,
                'fingerprint': fingerprint,
                'metadata': {
                    'source': 'obsidian',
                    # --- FORK vs upstream 7595a88: vault tag for source-scoped retrieval. ---
                    'vault': args.vault,
                    # --- END FORK ---
                    'title': note['title'],
                    'folder': note['folder'],
                    'tags': note['tags'],
                    'date': note_date,
                    'wikilinks': note['wikilinks'],
                    # --- FORK vs upstream 7595a88: current-revision identity. ---
                    'note_path': note['path'],
                    'note_hash': note['_hash'],
                    'source_key': source_key(args.vault, note['path'], chunk['section'], chunk_index),
                    'chunk_index': chunk_index,
                    'type': note['meta'].get('type'),
                    'aliases': note['meta'].get('aliases', []),
                    # --- END FORK ---
                },
                'note_path': note['path'],
                'note_hash': note['_hash'],
                'created_at': f"{note_date}T00:00:00Z",
            }
            if redaction_labels:
                thought['metadata']['secrets_redacted'] = redaction_labels
            if chunk['section']:
                thought['metadata']['section'] = chunk['section']

            all_thoughts.append(thought)

        if args.verbose and (i + 1) % 10 == 0:
            print(f"  Chunked {i + 1}/{len(filtered)} notes "
                  f"({len(all_thoughts)} thoughts so far)")

    print(f"  Generated {len(all_thoughts)} thoughts from {len(filtered)} notes")
    print(f"  Avg {len(all_thoughts) / max(len(filtered), 1):.1f} thoughts per note")
    print()

    # ── Dry run summary ──────────────────────────────────────────────────────

    if args.dry_run:
        dry_redacted = sum(
            1 for thought in all_thoughts
            if thought["metadata"].get("secrets_redacted")
        )

        print()
        print("=== DRY RUN COMPLETE ===")
        print(f"Would import {len(all_thoughts)} thoughts from {len(filtered)} notes")
        if dry_redacted:
            print(f"Would redact {dry_redacted} thoughts containing potential secrets")
        if args.verbose:
            print("\nSample thoughts:")
            for t in all_thoughts[:5]:
                preview = t['content'][:120] + "..." if len(t['content']) > 120 else t['content']
                print(f"  [{t['metadata']['folder']}] {preview}")
        if args.report:
            _write_report(all_thoughts, filtered, vault_root, args, skip_reasons, dry_run=True)
        return

    # ── Stage 5: Embed + Insert ──────────────────────────────────────────────

    if args.no_embed:
        print("Inserting thoughts (no embeddings)...")
    else:
        print("Embedding and inserting thoughts...")
    inserted = 0
    duplicates = 0
    embed_failures = 0
    insert_failures = 0
    consecutive_failures = 0
    secrets_skipped = 0
    represented_fingerprints = {}  # note_path → fingerprints present in DB
    failed_paths = set()

    for i, thought in enumerate(all_thoughts):
        note_path = thought['note_path']
        thought_fp = thought.get('fingerprint')

        # Metadata-only reconciliation is safe for broad legacy migrations: it
        # refreshes rows already present in Open Brain but never embeds or
        # inserts content that is not represented yet.
        if args.metadata_only:
            if thought_fp and fingerprint_exists(db_conn, thought_fp):
                duplicates += 1
                consecutive_failures = 0
                if refresh_chunk_metadata(db_conn, thought_fp, thought['metadata']):
                    represented_fingerprints.setdefault(note_path, set()).add(thought_fp)
                else:
                    failed_paths.add(note_path)
            else:
                failed_paths.add(note_path)
            if (i + 1) % 10 == 0 or i == len(all_thoughts) - 1:
                print(
                    f"  Progress: {i + 1}/{len(all_thoughts)} "
                    f"(metadata refreshed: {duplicates})",
                    flush=True,
                )
            continue

        # Scan for secrets before embedding or inserting
        if not args.no_secret_scan:
            secret_match = scan_for_secrets(thought['content'])
            if secret_match:
                secrets_skipped += 1
                failed_paths.add(note_path)
                title = thought['metadata'].get('title', '?')
                section = thought['metadata'].get('section', '')
                location = f"{title} > {section}" if section else title
                print(f"  SKIPPED (secret detected): {location} — {secret_match}", flush=True)
                continue

        # --- FORK vs upstream 7595a88: fingerprint pre-check BEFORE embed. ---
        # Cheap index lookup; skips the 2-4s bge-m3 call for chunks already in DB.
        # Biggest win: resuming after SIGTERM no longer wastes minutes re-embedding
        # the chunks that were already inserted on the prior run.
        if thought_fp and fingerprint_exists(db_conn, thought_fp):
            duplicates += 1
            consecutive_failures = 0
            if refresh_chunk_metadata(db_conn, thought_fp, thought['metadata']):
                represented_fingerprints.setdefault(note_path, set()).add(thought_fp)
            else:
                failed_paths.add(note_path)
            if (i + 1) % 10 == 0 or i == len(all_thoughts) - 1:
                parts = [f"inserted: {inserted}"]
                if duplicates:
                    parts.append(f"skipped: {duplicates}")
                if insert_failures:
                    parts.append(f"failed: {insert_failures}")
                print(f"  Progress: {i + 1}/{len(all_thoughts)} ({', '.join(parts)})",
                      flush=True)
            continue
        # --- END FORK ---

        # Generate embedding (skip if --no-embed)
        embedding = None
        if not args.no_embed:
            embedding = generate_embedding(thought['content'], openrouter_key)
            if not embedding:
                # --- FORK spec 001 T-101: never insert a vector-less row. ---
                # Pre-fix, fall-through inserted embedding=None; that row's
                # fingerprint then existed in DB, so every later run classified
                # it "duplicate" and the embedding was never regenerated — a
                # permanent semantic-search hole. failed_paths already keeps
                # this note out of the sync log, so the next run retries it.
                embed_failures += 1
                failed_paths.add(note_path)
                continue
                # --- END FORK ---
            else:
                time.sleep(0.15)  # rate-limit between embedding calls

        # --- FORK vs upstream 7595a88: Postgres insert via shared connection. ---
        # (was Supabase REST with url+key args)
        result = insert_thought(
            content=thought['content'],
            embedding=embedding,
            metadata=thought['metadata'],
            conn=db_conn,
            created_at=thought.get('created_at'),
            fingerprint=thought.get('fingerprint'),
        )
        # --- END FORK ---

        if result == "inserted":
            inserted += 1
            consecutive_failures = 0
            if thought_fp:
                represented_fingerprints.setdefault(note_path, set()).add(thought_fp)
        elif result == "duplicate":
            duplicates += 1
            consecutive_failures = 0
            if thought_fp and refresh_chunk_metadata(db_conn, thought_fp, thought['metadata']):
                represented_fingerprints.setdefault(note_path, set()).add(thought_fp)
            else:
                failed_paths.add(note_path)
        else:
            insert_failures += 1
            consecutive_failures += 1
            failed_paths.add(note_path)
            if consecutive_failures >= 10:
                print(f"\n  Aborting: {consecutive_failures} consecutive insert failures.",
                      file=sys.stderr, flush=True)
                # --- FORK: was "Supabase connection"
                print("  Check the Postgres connection + SSH tunnel.", file=sys.stderr)
                # --- END FORK ---
                break

        # Progress
        if (i + 1) % 10 == 0 or i == len(all_thoughts) - 1:
            parts = [f"inserted: {inserted}"]
            if duplicates:
                parts.append(f"skipped: {duplicates}")
            if insert_failures:
                parts.append(f"failed: {insert_failures}")
            print(f"  Progress: {i + 1}/{len(all_thoughts)} ({', '.join(parts)})",
                  flush=True)

        # Rate limit courtesy
        if (i + 1) % 50 == 0:
            time.sleep(1)

    print()
    print(f"=== IMPORT COMPLETE ===")
    print(f"  Thoughts inserted:  {inserted}")
    if duplicates:
        print(f"  Duplicates skipped: {duplicates}")
    if secrets_skipped:
        print(f"  Secrets skipped:    {secrets_skipped}")
    if embed_failures:
        print(f"  Embed failures:     {embed_failures}")
    if insert_failures:
        print(f"  Insert failures:    {insert_failures}")

    # --- FORK vs upstream 7595a88: note-atomic revision supersession. ---
    # Only stale the prior revision after every current chunk is represented.
    # A failed embed/insert/secret scan leaves the previous revision active and
    # the note absent from the sync log, so the next run retries it.
    completed_paths = {}
    superseded_chunks = 0
    for note in filtered:
        note_path = note['path']
        note_thoughts = [t for t in all_thoughts if t['note_path'] == note_path]
        expected = {t['fingerprint'] for t in note_thoughts if t.get('fingerprint')}
        represented = represented_fingerprints.get(note_path, set())
        if note_path in failed_paths or not expected or represented != expected:
            continue
        stale_count = mark_obsolete_note_chunks_stale(
            db_conn,
            args.vault,
            note_path,
            note['title'],
            note['folder'],
            expected,
        )
        if stale_count is None:
            continue
        superseded_chunks += stale_count
        completed_paths[note_path] = datetime.now(tz=timezone.utc).isoformat()
    if superseded_chunks:
        print(f"  Prior chunks staled: {superseded_chunks}")
    # --- END FORK ---

    # ── Update sync log ──────────────────────────────────────────────────────

    sync_log["vault_path"] = str(vault_root)
    sync_log["last_run"] = datetime.now(tz=timezone.utc).isoformat()

    # Only log notes that had at least one successful insert
    notes_log = sync_log.setdefault("notes", {})
    for note in filtered:
        if note['path'] not in completed_paths:
            continue
        note_thoughts = [t for t in all_thoughts if t['note_path'] == note['path']]
        notes_log[note['path']] = {
            "content_hash": note['_hash'],
            "thoughts_created": len(note_thoughts),
            "imported_at": completed_paths[note['path']],
        }

    save_sync_log(recipe_dir, sync_log)
    print(f"  Sync log saved ({len(notes_log)} notes tracked)")

    # --- FORK vs upstream 7595a88: close the Postgres connection. ---
    if db_conn is not None:
        db_conn.close()
    # --- END FORK ---

    if args.report:
        _write_report(all_thoughts, filtered, vault_root, args, skip_reasons,
                      dry_run=False, inserted=inserted, failures=insert_failures)


def _write_report(thoughts, notes, vault_root, args, skip_reasons,
                  dry_run=True, inserted=0, failures=0):
    """Write a markdown summary report."""
    report_path = Path(__file__).parent / "import-report.md"
    lines = [
        f"# Obsidian Import Report",
        f"",
        f"- **Vault**: `{vault_root}`",
        f"- **Date**: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        f"- **Mode**: {'Dry run' if dry_run else 'Live import'}",
        f"",
        f"## Summary",
        f"",
        f"| Metric | Count |",
        f"|--------|-------|",
        f"| Notes scanned | {len(notes) + sum(skip_reasons.values())} |",
        f"| Notes filtered out | {sum(skip_reasons.values())} |",
        f"| Notes imported | {len(notes)} |",
        f"| Thoughts generated | {len(thoughts)} |",
    ]
    if not dry_run:
        lines.append(f"| Thoughts inserted | {inserted} |")
        lines.append(f"| Insert failures | {failures} |")

    lines += [
        f"",
        f"## Filter Breakdown",
        f"",
    ]
    for reason, count in skip_reasons.items():
        if count:
            lines.append(f"- **{reason}**: {count}")

    lines += [
        f"",
        f"## Top Folders",
        f"",
    ]
    folder_counts = {}
    for t in thoughts:
        f = t['metadata']['folder'] or '(root)'
        folder_counts[f] = folder_counts.get(f, 0) + 1
    for folder, count in sorted(folder_counts.items(), key=lambda x: -x[1])[:10]:
        lines.append(f"- `{folder}`: {count} thoughts")

    report_path.write_text('\n'.join(lines) + '\n')
    print(f"  Report saved to {report_path}")


if __name__ == '__main__':
    main()
