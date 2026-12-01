"""Pure capture-closure primitives.

This module deliberately knows nothing about PostgreSQL, MCP, or live vault
configuration.  Callers must supply an exact vault root and note path.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
from typing import Any, Iterable, Mapping, Sequence


ROUTER_VERSION = "capture-closure-v1"
SECTION_HEADING = "## Captured updates"
SECTION_BEGIN = "<!-- capture-closure:section-begin -->"
SECTION_END = "<!-- capture-closure:section-end -->"
ITEM_BEGIN = "<!-- capture-closure:item-begin"
ITEM_END = "<!-- capture-closure:item-end"
MARKER_NAMESPACE = "<!-- capture-closure:"

_CAPTURE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ITEM_RE = re.compile(
    r"<!-- capture-closure:item-begin capture_id=(?P<id>[A-Za-z0-9][A-Za-z0-9._:-]{0,127}) "
    r"fingerprint=(?P<fingerprint>[0-9a-f]{64}) -->\n"
    r"(?P<payload>\{[^\n]*\})\n"
    r"<!-- capture-closure:item-end capture_id=(?P=id) -->",
)

_UNSAFE_CONTENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email address", re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.I)),
    ("phone number", re.compile(r"(?<!\d)(?:\+?91[ -]?)?[6-9](?:[ -]?\d){9}(?!\d)")),
    ("Aadhaar number", re.compile(r"(?<!\d)\d{4}[ -]?\d{4}[ -]?\d{4}(?!\d)")),
    ("PAN number", re.compile(r"(?<![A-Z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Z0-9])", re.I)),
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("Slack token", re.compile(r"\bxox[a-z]-[A-Za-z0-9-]{10,}\b", re.I)),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("OpenAI key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("bearer token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b", re.I)),
    (
        "patient identifier",
        re.compile(
            r"\b(?:mrn|medical\s+record\s+(?:number|no)|patient\s+id)"
            r"\s*[:#=-]?\s*[A-Z0-9][A-Z0-9-]{3,}\b",
            re.I,
        ),
    ),
    (
        "physical address",
        re.compile(
            r"\b\d{1,5}[A-Z]?\s*(?:[,/-]\s*)?[A-Z][A-Z0-9 .'-]{1,50}\s+"
            r"(?:street|st|road|rd|avenue|ave|lane|ln|drive|dr|cross|main|colony|layout)\b",
            re.I,
        ),
    ),
    (
        "assigned secret",
        re.compile(
            r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|secret)\b"
            r"\s*[:=]\s*['\"]?[A-Za-z0-9._~+/=-]{12,}",
            re.I,
        ),
    ),
)


class ClosureError(RuntimeError):
    """Base error for rejected closure operations."""


class UnsafeCaptureError(ClosureError):
    """Capture contains content that must not be written automatically."""


class UnsafeTargetError(ClosureError):
    """Target is not an exact safe file inside the approved vault root."""


class MarkerError(ClosureError):
    """Machine-owned marker structure is malformed or conflicts."""


class ReceiptConflictError(ClosureError):
    """An immutable receipt already exists with different facts."""


class ConcurrentWriteError(ClosureError):
    """The target changed after it was inspected."""


@dataclass(frozen=True)
class Capture:
    id: str
    content: str
    source_metadata: Mapping[str, Any] = field(default_factory=dict)
    created_at: str | None = None

    def __post_init__(self) -> None:
        capture_id = str(self.id)
        if not _CAPTURE_ID_RE.fullmatch(capture_id):
            raise ValueError("capture id must be 1-128 marker-safe characters")
        if not isinstance(self.content, str) or not self.content:
            raise ValueError("capture content must be a non-empty string")
        object.__setattr__(self, "id", capture_id)

    @property
    def fingerprint(self) -> str:
        return fingerprint_content(self.content)


@dataclass(frozen=True)
class ClosureReceipt:
    capture_id: str
    disposition: str
    target_vault: str | None
    target_note_path: str | None
    target_fingerprint: str
    closed_at: str
    router_version: str = ROUTER_VERSION

    def __post_init__(self) -> None:
        if not _CAPTURE_ID_RE.fullmatch(str(self.capture_id)):
            raise ValueError("receipt capture_id is invalid")
        if self.disposition not in {"landed", "ephemeral"}:
            raise ValueError("receipt disposition must be landed or ephemeral")
        if not re.fullmatch(r"[0-9a-f]{64}", self.target_fingerprint):
            raise ValueError("receipt target_fingerprint must be sha256 hex")
        if self.disposition == "landed" and not (self.target_vault and self.target_note_path):
            raise ValueError("landed receipt requires target vault and note path")
        if self.disposition == "ephemeral" and (self.target_vault or self.target_note_path):
            raise ValueError("ephemeral receipt cannot name a target")
        try:
            parsed_closed_at = datetime.fromisoformat(self.closed_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("receipt closed_at must be ISO-8601") from exc
        if parsed_closed_at.tzinfo is None:
            raise ValueError("receipt closed_at must include a timezone")

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ClosureReceipt":
        expected = {
            "capture_id",
            "disposition",
            "target_vault",
            "target_note_path",
            "target_fingerprint",
            "closed_at",
            "router_version",
        }
        if set(value) != expected:
            raise ValueError("receipt fields do not match schema")
        return cls(**value)


@dataclass(frozen=True)
class LandingIntent:
    capture_id: str
    target_vault: str
    target_note_path: str
    target_fingerprint: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "LandingIntent":
        expected = {
            "capture_id",
            "target_vault",
            "target_note_path",
            "target_fingerprint",
        }
        if set(value) != expected:
            raise ValueError("landing intent fields do not match schema")
        intent = cls(**value)
        if not _CAPTURE_ID_RE.fullmatch(str(intent.capture_id)):
            raise ValueError("landing intent capture_id is invalid")
        if not intent.target_vault or not intent.target_note_path:
            raise ValueError("landing intent requires an exact target")
        if not re.fullmatch(r"[0-9a-f]{64}", intent.target_fingerprint):
            raise ValueError("landing intent fingerprint must be sha256 hex")
        return intent


def fingerprint_content(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _json_line(value: Mapping[str, Any]) -> str:
    # Escaping '<' prevents payload text from manufacturing HTML markers.
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).replace(
        "<", "\\u003c"
    )


def reject_unsafe_capture(capture: Capture, *, contradiction: bool = False) -> None:
    if contradiction or bool(capture.source_metadata.get("contradiction")):
        raise UnsafeCaptureError("capture is flagged as a contradiction")
    if MARKER_NAMESPACE in capture.content:
        raise UnsafeCaptureError("capture contains reserved landing marker text")
    try:
        scan_text = capture.content + "\n" + _json_line(dict(capture.source_metadata))
    except (TypeError, ValueError) as exc:
        raise UnsafeCaptureError("capture metadata is not JSON serializable") from exc
    for label, pattern in _UNSAFE_CONTENT_PATTERNS:
        if pattern.search(scan_text):
            raise UnsafeCaptureError(f"capture contains possible {label}")


def _validated_relative_note_path(note_path: str) -> Path:
    if not isinstance(note_path, str) or not note_path.strip():
        raise UnsafeTargetError("exact note path is required")
    relative = Path(note_path)
    if relative.is_absolute() or note_path != relative.as_posix():
        raise UnsafeTargetError("note path must be a normalized relative path")
    if ".." in relative.parts or relative.suffix.lower() != ".md":
        raise UnsafeTargetError("note path must be a traversal-free markdown path")
    return relative


_DIRECTORY_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)


@dataclass
class AnchoredVaultTarget:
    """Target held through trusted root/parent FDs, immune to path rebinding."""

    root_fd: int
    parent_fd: int
    file_fd: int
    parent_parts: tuple[str, ...]
    name: str
    path: Path

    def read_bytes(self) -> bytes:
        try:
            fd = os.open(self.name, _FILE_OPEN_FLAGS, dir_fd=self.parent_fd)
        except OSError as exc:
            raise ConcurrentWriteError("target cannot be opened through anchored parent") from exc
        try:
            mode = os.fstat(fd).st_mode
            if not stat.S_ISREG(mode):
                raise ConcurrentWriteError("target is no longer a regular file")
            chunks = []
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
        finally:
            os.close(fd)

    def read_text(self, *, encoding: str = "utf-8") -> str:
        return self.read_bytes().decode(encoding)

    def parent_binding_matches(self) -> bool:
        """Check that the configured root-relative parent still names this inode."""

        current_fd = os.dup(self.root_fd)
        try:
            for part in self.parent_parts:
                next_fd = os.open(part, _DIRECTORY_OPEN_FLAGS, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = next_fd
            current = os.fstat(current_fd)
            anchored = os.fstat(self.parent_fd)
            return (current.st_dev, current.st_ino) == (anchored.st_dev, anchored.st_ino)
        except OSError:
            return False
        finally:
            os.close(current_fd)


@contextmanager
def open_vault_target(vault_root: str | os.PathLike[str], note_path: str):
    """Open an existing target root-relative with no-follow on every component."""

    relative = _validated_relative_note_path(note_path)
    root = Path(vault_root)
    try:
        root_fd = os.open(root, _DIRECTORY_OPEN_FLAGS)
    except OSError as exc:
        raise UnsafeTargetError("vault root does not exist or is unsafe") from exc
    parent_fd = os.dup(root_fd)
    file_fd = -1
    try:
        for part in relative.parts[:-1]:
            try:
                next_fd = os.open(part, _DIRECTORY_OPEN_FLAGS, dir_fd=parent_fd)
            except OSError as exc:
                raise UnsafeTargetError("target parent is missing, unsafe, or a symlink") from exc
            os.close(parent_fd)
            parent_fd = next_fd
        try:
            file_fd = os.open(relative.name, _FILE_OPEN_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            raise UnsafeTargetError("target is missing, unsafe, or a symlink") from exc
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            raise UnsafeTargetError("target must be a regular file")
        yield AnchoredVaultTarget(
            root_fd=root_fd,
            parent_fd=parent_fd,
            file_fd=file_fd,
            parent_parts=tuple(relative.parts[:-1]),
            name=relative.name,
            path=root.absolute() / relative,
        )
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        os.close(parent_fd)
        os.close(root_fd)


def validate_vault_target(vault_root: str | os.PathLike[str], note_path: str) -> Path:
    """Return a compatible Path after descriptor-anchored validation."""

    with open_vault_target(vault_root, note_path) as target:
        return target.path


def _render_item(capture: Capture) -> str:
    payload = _json_line(
        {
            "capture_id": capture.id,
            "content": capture.content,
            "created_at": capture.created_at,
            "source": "mcp",
            "source_metadata": dict(capture.source_metadata),
        }
    )
    return (
        f"{ITEM_BEGIN} capture_id={capture.id} fingerprint={capture.fingerprint} -->\n"
        f"{payload}\n"
        f"{ITEM_END} capture_id={capture.id} -->"
    )


def _parse_section(page_text: str) -> tuple[int, int, dict[str, tuple[str, Mapping[str, Any]]]] | None:
    begin_count = page_text.count(SECTION_BEGIN)
    end_count = page_text.count(SECTION_END)
    namespace_count = page_text.count(MARKER_NAMESPACE)
    if begin_count == end_count == 0:
        if namespace_count or SECTION_HEADING in page_text:
            raise MarkerError("capture marker or heading exists without a complete section")
        return None
    if begin_count != 1 or end_count != 1:
        raise MarkerError("capture section must have exactly one begin and end marker")
    begin = page_text.index(SECTION_BEGIN)
    end = page_text.index(SECTION_END, begin)
    if end <= begin:
        raise MarkerError("capture section markers are reversed")
    if page_text.count(SECTION_HEADING) != 1 or not page_text[:begin].endswith(
        SECTION_HEADING + "\n\n"
    ):
        raise MarkerError("capture section heading is missing, duplicated, or detached")
    body_start = begin + len(SECTION_BEGIN)
    body = page_text[body_start:end]
    entries: dict[str, tuple[str, Mapping[str, Any]]] = {}
    cursor = 0
    for match in _ITEM_RE.finditer(body):
        if body[cursor : match.start()].strip():
            raise MarkerError("unexpected content inside machine-owned capture section")
        capture_id = match.group("id")
        if capture_id in entries:
            raise MarkerError("duplicate capture marker")
        try:
            payload = json.loads(match.group("payload"))
        except json.JSONDecodeError as exc:
            raise MarkerError("capture marker payload is invalid JSON") from exc
        if not isinstance(payload, dict) or payload.get("capture_id") != capture_id:
            raise MarkerError("capture marker payload identity mismatch")
        if fingerprint_content(str(payload.get("content", ""))) != match.group("fingerprint"):
            raise MarkerError("capture marker fingerprint mismatch")
        entries[capture_id] = (match.group("fingerprint"), payload)
        cursor = match.end()
    if body[cursor:].strip():
        raise MarkerError("malformed item marker in capture section")
    expected_markers = 2 + (2 * len(entries))
    if namespace_count != expected_markers:
        raise MarkerError("unknown or malformed capture marker")
    return body_start, end, entries


def render_landing(page_text: str, capture: Capture) -> tuple[str, bool]:
    """Render one capture into a page; bool is False for an exact retry."""

    parsed = _parse_section(page_text)
    item = _render_item(capture)
    if parsed is None:
        separator = "" if not page_text else ("\n" if page_text.endswith("\n") else "\n\n")
        return (
            page_text
            + separator
            + f"{SECTION_HEADING}\n\n{SECTION_BEGIN}\n{item}\n{SECTION_END}\n",
            True,
        )
    body_start, end, entries = parsed
    existing = entries.get(capture.id)
    if existing:
        fingerprint, payload = existing
        if fingerprint != capture.fingerprint or payload != json.loads(
            _json_line(
                {
                    "capture_id": capture.id,
                    "content": capture.content,
                    "created_at": capture.created_at,
                    "source": "mcp",
                    "source_metadata": dict(capture.source_metadata),
                }
            )
        ):
            raise MarkerError("capture id already landed with different content or metadata")
        return page_text, False
    insertion = page_text[body_start:end]
    if insertion and not insertion.endswith("\n"):
        insertion += "\n"
    new_body = insertion + item + "\n"
    return page_text[:body_start] + new_body + page_text[end:], True


def verify_landing(page_text: str, capture: Capture) -> None:
    parsed = _parse_section(page_text)
    if parsed is None or capture.id not in parsed[2]:
        raise MarkerError("landing readback is missing capture marker")
    rendered, changed = render_landing(page_text, capture)
    if changed or rendered != page_text:
        raise MarkerError("landing readback does not exactly match capture")


def _atomic_replace(path: Path, data: bytes, *, mode: int) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, mode & 0o777)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _atomic_replace_at(target: AnchoredVaultTarget, data: bytes, *, mode: int) -> None:
    temp_name = f".{target.name}.{secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp_name, flags, 0o600, dir_fd=target.parent_fd)
    try:
        os.fchmod(fd, mode & 0o777)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write while replacing target")
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(
            temp_name,
            target.name,
            src_dir_fd=target.parent_fd,
            dst_dir_fd=target.parent_fd,
        )
        os.fsync(target.parent_fd)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(temp_name, dir_fd=target.parent_fd)
        except FileNotFoundError:
            pass


def _acquire_lock(lock: Path) -> int:
    """Acquire a PID-owned lock, reclaiming one left by a dead process."""

    if lock.is_symlink():
        raise ConcurrentWriteError("unsafe lock symlink")
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                owner_text = lock.read_text(encoding="ascii").strip()
                owner_pid = int(owner_text)
            except (OSError, UnicodeError, ValueError) as exc:
                raise ConcurrentWriteError("existing lock has no valid owner") from exc
            try:
                os.kill(owner_pid, 0)
            except ProcessLookupError:
                try:
                    lock.unlink()
                except FileNotFoundError:
                    pass
                continue
            except PermissionError:
                pass
            raise ConcurrentWriteError("another writer holds the lock")
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.fsync(fd)
        return fd
    raise ConcurrentWriteError("could not reclaim stale lock")


def _read_lock_owner_at(parent_fd: int, lock_name: str) -> int:
    try:
        fd = os.open(lock_name, _FILE_OPEN_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        raise ConcurrentWriteError("existing lock cannot be safely opened") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ConcurrentWriteError("existing lock is not a regular file")
        owner_text = os.read(fd, 64).decode("ascii").strip()
        return int(owner_text)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ConcurrentWriteError("existing lock has no valid owner") from exc
    finally:
        os.close(fd)


def _acquire_lock_at(parent_fd: int, lock_name: str) -> int:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    for _ in range(2):
        try:
            fd = os.open(lock_name, flags, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            owner_pid = _read_lock_owner_at(parent_fd, lock_name)
            try:
                os.kill(owner_pid, 0)
            except ProcessLookupError:
                try:
                    os.unlink(lock_name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
                continue
            except PermissionError:
                pass
            raise ConcurrentWriteError("another writer holds the lock")
        except OSError as exc:
            raise ConcurrentWriteError("page lock cannot be safely created") from exc
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.fsync(fd)
        return fd
    raise ConcurrentWriteError("could not reclaim stale lock")


def atomic_compare_and_swap(
    path: Path | AnchoredVaultTarget, expected: bytes, replacement: bytes
) -> None:
    """Serialize writers, compare exact bytes, then atomically replace."""

    if isinstance(path, AnchoredVaultTarget):
        if not path.parent_binding_matches():
            raise ConcurrentWriteError("target parent changed before compare-and-swap")
        lock_name = f".{path.name}.capture-closure.lock"
        lock_fd = _acquire_lock_at(path.parent_fd, lock_name)
        try:
            os.close(lock_fd)
            current = path.read_bytes()
            if current != expected:
                raise ConcurrentWriteError("target changed after inspection")
            if replacement != expected:
                mode = os.stat(
                    path.name, dir_fd=path.parent_fd, follow_symlinks=False
                ).st_mode
                if not stat.S_ISREG(mode):
                    raise ConcurrentWriteError("target is no longer a regular file")
                _atomic_replace_at(path, replacement, mode=mode)
        finally:
            try:
                os.unlink(lock_name, dir_fd=path.parent_fd)
            except FileNotFoundError:
                pass
        return

    lock = path.with_name(f".{path.name}.capture-closure.lock")
    lock_fd = _acquire_lock(lock)
    try:
        os.close(lock_fd)
        try:
            current = path.read_bytes()
        except OSError as exc:
            raise ConcurrentWriteError("target cannot be re-read") from exc
        if current != expected:
            raise ConcurrentWriteError("target changed after inspection")
        if replacement != expected:
            _atomic_replace(path, replacement, mode=path.stat().st_mode)
    finally:
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


class ReceiptStore:
    """Immutable capture-id ledger stored as canonical JSONL."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)

    @property
    def _lock_path(self) -> Path:
        return self.path.with_name(f".{self.path.name}.lock")

    @property
    def _intent_dir(self) -> Path:
        return self.path.with_name(f".{self.path.name}.intents")

    def _intent_path(self, capture_id: str) -> Path:
        key = hashlib.sha256(str(capture_id).encode("utf-8")).hexdigest()
        return self._intent_dir / f"{key}.json"

    @contextmanager
    def capture_transaction(self, capture_id: str):
        """Serialize one capture's receipt decision through durable commit.

        The JSONL ledger is one shared file, so its lock is also the transaction
        lock.  Holding it before any wiki mutation prevents two dispositions or
        targets from both observing a missing receipt and changing state.
        """

        if not _CAPTURE_ID_RE.fullmatch(str(capture_id)):
            raise ValueError("transaction capture_id is invalid")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.parent.is_symlink():
            raise ClosureError("receipt ledger parent cannot be a symlink")
        lock_fd = _acquire_lock(self._lock_path)
        try:
            os.close(lock_fd)
            yield
        finally:
            try:
                self._lock_path.unlink()
            except FileNotFoundError:
                pass

    def all(self) -> tuple[ClosureReceipt, ...]:
        if not self.path.exists():
            return ()
        if self.path.is_symlink() or not self.path.is_file():
            raise ClosureError("receipt ledger must be a regular non-symlink file")
        receipts: list[ClosureReceipt] = []
        seen: set[str] = set()
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ClosureError("receipt ledger cannot be read") from exc
        for line_number, line in enumerate(lines, 1):
            if not line.strip():
                raise ClosureError(f"blank receipt ledger line {line_number}")
            try:
                raw = json.loads(line)
                receipt = ClosureReceipt.from_dict(raw)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ClosureError(f"invalid receipt ledger line {line_number}") from exc
            if receipt.capture_id in seen:
                raise ClosureError(f"duplicate receipt for capture {receipt.capture_id}")
            seen.add(receipt.capture_id)
            receipts.append(receipt)
        return tuple(receipts)

    def get(self, capture_id: str) -> ClosureReceipt | None:
        return next((item for item in self.all() if item.capture_id == str(capture_id)), None)

    def _get_intent_locked(self, capture_id: str) -> LandingIntent | None:
        path = self._intent_path(capture_id)
        if not path.exists():
            return None
        if path.is_symlink() or not path.is_file():
            raise ClosureError("landing intent must be a regular non-symlink file")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            intent = LandingIntent.from_dict(raw)
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ClosureError("landing intent cannot be read or is invalid") from exc
        if intent.capture_id != str(capture_id):
            raise ClosureError("landing intent capture identity mismatch")
        return intent

    def _write_intent_locked(self, intent: LandingIntent) -> None:
        created_directory = not self._intent_dir.exists()
        self._intent_dir.mkdir(mode=0o700, parents=False, exist_ok=True)
        if self._intent_dir.is_symlink() or not self._intent_dir.is_dir():
            raise ClosureError("landing intent directory must be a non-symlink directory")
        os.chmod(self._intent_dir, 0o700)
        if created_directory:
            parent_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        path = self._intent_path(intent.capture_id)
        existing = self._get_intent_locked(intent.capture_id)
        if existing:
            if existing != intent:
                raise ReceiptConflictError("capture already has a different landing intent")
            return
        _atomic_replace(path, (_json_line(asdict(intent)) + "\n").encode("utf-8"), mode=0o600)

    def _remove_intent_locked(self, capture_id: str) -> None:
        path = self._intent_path(capture_id)
        try:
            path.unlink()
        except FileNotFoundError:
            return
        directory_fd = os.open(self._intent_dir, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _record_locked(self, receipt: ClosureReceipt) -> ClosureReceipt:
        """Record while ``capture_transaction`` owns the ledger lock."""

        receipts = list(self.all())
        existing = next((item for item in receipts if item.capture_id == receipt.capture_id), None)
        if existing:
            if existing != receipt:
                # Closed-at may differ on an otherwise identical retry.
                comparable_existing = asdict(existing) | {"closed_at": receipt.closed_at}
                if comparable_existing != asdict(receipt):
                    raise ReceiptConflictError("capture already has a different receipt")
            return existing
        receipts.append(receipt)
        receipts.sort(key=lambda item: item.capture_id)
        encoded = "".join(_json_line(asdict(item)) + "\n" for item in receipts).encode("utf-8")
        if self.path.exists():
            mode = self.path.stat().st_mode
        else:
            mode = 0o600
        _atomic_replace(self.path, encoded, mode=mode)
        return receipt

    def record(self, receipt: ClosureReceipt) -> ClosureReceipt:
        with self.capture_transaction(receipt.capture_id):
            return self._record_locked(receipt)


def _landed_receipt(capture: Capture, vault_name: str, note_path: str) -> ClosureReceipt:
    return ClosureReceipt(
        capture_id=capture.id,
        disposition="landed",
        target_vault=vault_name,
        target_note_path=Path(note_path).as_posix(),
        target_fingerprint=capture.fingerprint,
        closed_at=_utc_now(),
    )


def land_capture(
    capture: Capture,
    *,
    vault_name: str,
    vault_root: str | os.PathLike[str],
    note_path: str,
    receipts: ReceiptStore,
    contradiction: bool = False,
    dry_run: bool = False,
) -> ClosureReceipt:
    """Land one capture, verify readback, then record its receipt."""

    if not vault_name or not vault_name.strip():
        raise UnsafeTargetError("exact vault name is required")
    reject_unsafe_capture(capture, contradiction=contradiction)
    receipt = _landed_receipt(capture, vault_name, note_path)
    intent = LandingIntent(
        capture_id=capture.id,
        target_vault=receipt.target_vault or "",
        target_note_path=receipt.target_note_path or "",
        target_fingerprint=receipt.target_fingerprint,
    )
    with open_vault_target(vault_root, note_path) as target:
        transaction = nullcontext() if dry_run else receipts.capture_transaction(capture.id)
        with transaction:
            # Atomic intent files are safe to inspect without taking the mutating
            # transaction lock. Dry-run must predict the same conflict as apply.
            existing_intent = receipts._get_intent_locked(capture.id)
            if existing_intent and existing_intent != intent:
                raise ReceiptConflictError(
                    "capture already has a different durable landing intent"
                )
            existing_receipt = receipts.get(capture.id)
            if existing_receipt:
                if (
                    existing_receipt.disposition != "landed"
                    or existing_receipt.target_vault != receipt.target_vault
                    or existing_receipt.target_note_path != receipt.target_note_path
                    or existing_receipt.target_fingerprint != receipt.target_fingerprint
                ):
                    raise ReceiptConflictError(
                        "capture already closed with a different disposition or target"
                    )
                verify_landing(target.read_text(encoding="utf-8"), capture)
                if not target.parent_binding_matches():
                    raise ConcurrentWriteError("target parent changed during landing verification")
                if existing_intent and not dry_run:
                    receipts._remove_intent_locked(capture.id)
                return existing_receipt

            original = target.read_bytes()
            try:
                original_text = original.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise UnsafeTargetError("target is not UTF-8 markdown") from exc
            rendered, changed = render_landing(original_text, capture)
            if dry_run:
                return receipt
            if existing_intent is None:
                receipts._write_intent_locked(intent)
            replacement = rendered.encode("utf-8") if changed else original
            atomic_compare_and_swap(target, original, replacement)
            verify_landing(target.read_text(encoding="utf-8"), capture)
            if not target.parent_binding_matches():
                raise ConcurrentWriteError("target parent changed during landing")
            stored_receipt = receipts._record_locked(receipt)
            receipts._remove_intent_locked(capture.id)
            return stored_receipt


def close_ephemeral(
    capture: Capture, receipts: ReceiptStore, *, dry_run: bool = False
) -> ClosureReceipt:
    receipt = ClosureReceipt(
        capture_id=capture.id,
        disposition="ephemeral",
        target_vault=None,
        target_note_path=None,
        target_fingerprint=capture.fingerprint,
        closed_at=_utc_now(),
    )
    transaction = nullcontext() if dry_run else receipts.capture_transaction(capture.id)
    with transaction:
        # Keep dry-run predictive while remaining read-only.
        existing_intent = receipts._get_intent_locked(capture.id)
        if existing_intent:
            raise ReceiptConflictError(
                "capture has a durable landing intent and cannot close as ephemeral"
            )
        existing = receipts.get(capture.id)
        if existing:
            if (
                existing.disposition != receipt.disposition
                or existing.target_fingerprint != receipt.target_fingerprint
            ):
                raise ReceiptConflictError("capture already closed with a different disposition or content")
            return existing
        if dry_run:
            return receipt
        return receipts._record_locked(receipt)


def subtract_closed(capture_ids: Iterable[str], receipts: Iterable[ClosureReceipt]) -> list[str]:
    closed = {receipt.capture_id for receipt in receipts}
    return [str(capture_id) for capture_id in capture_ids if str(capture_id) not in closed]


def pending_captures(
    captures: Sequence[Capture], receipts: Iterable[ClosureReceipt]
) -> list[Capture]:
    pending_ids = set(subtract_closed((capture.id for capture in captures), receipts))
    return [capture for capture in captures if capture.id in pending_ids]
