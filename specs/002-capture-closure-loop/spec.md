# Feature: Capture Closure Loop

**Status**: canary verified 2026-07-14
**Created**: 2026-07-14
**Input**: Close the loop from an Open Brain-native capture into durable wiki state without blindly polluting canonical pages.

> WHAT and WHY only. Implementation lives in `plan.md`.

## End-State

Every active Open Brain-native capture has one explicit, durable disposition:

- **landed** — full durable content exists at one exact wiki page, a read-back receipt links capture ID to target and content fingerprint, and retrying cannot duplicate the landing;
- **ephemeral** — the capture is explicitly closed without changing a wiki page; or
- **pending** — full content remains reviewable and no canonical page was changed.

The original MCP row keeps its provenance. `note_path` is never repurposed as a closure flag. Wiki writes occur only through bounded machine-owned markers. Ambiguous routing, PII, contradiction risk, malformed markers, path escape, concurrency, or abnormal backlog volume fail closed. Initial release is explicit/manual plus a five-item canary; automatic routing requires a separate precision gate.

## Success Criteria

- **SC-001 — truthful closure:** closure reports pending captures by missing receipt, not by `note_path IS NULL`; a landed or ephemeral receipt removes exactly that capture from pending.
- **SC-002 — durable landing:** `land <capture-id> <vault> <exact-page>` writes the full capture payload into the target's machine-owned capture marker, reads it back, then records a receipt containing capture ID, disposition, target vault/path, content fingerprint, timestamp, and router version.
- **SC-003 — idempotency:** retry after success or after file-write-before-receipt produces one landing and one receipt.
- **SC-004 — provenance preserved:** the original `source=mcp` row keeps `note_path` unchanged; landing metadata uses separate receipt fields.
- **SC-005 — explicit ephemeral:** `close <capture-id> --ephemeral` records a receipt and changes no wiki file.
- **SC-006 — fail closed:** ambiguous/missing target, path traversal, symlink escape, malformed/multiple marker, PII/secret match, contradiction flag, or concurrent page change produces no receipt and no wiki mutation.
- **SC-007 — review completeness:** every pending item exposes full content locally for review; previews may be redacted, but no 80-character truncation is treated as durable closure.
- **SC-008 — blast protection:** default run processes no more than five requested captures; the standing backlog never auto-writes pages.
- **SC-009 — reconstruction:** receipts plus wiki marker content reconstruct every landed capture without Open Brain availability.
- **SC-010 — operational visibility:** queue/receipt write failure is non-zero and visible in health status; empty/anomalous DB results cannot erase the last good review surface.
- **SC-011 — compatibility:** existing search, importer supersession, `trace_page`, and one-way vault-to-index sync tests remain green.
- **SC-012 — auto-route gate:** no automatic page selection ships until a held-out routing corpus records zero wrong-vault and zero wrong-page writes across three consecutive runs.

## User Scenarios

### P1 — Land one durable capture

- **Given** a pending capture and an exact wiki target, **when** the operator lands it, **then** the page contains one bounded full-content entry and a verified receipt closes the capture.

### P1 — Close one ephemeral capture

- **Given** a test ping or transient reminder, **when** the operator marks it ephemeral, **then** pending count falls without any wiki edit.

### P1 — Refuse unsafe routing

- **Given** an ambiguous target, PII, contradiction risk, or malformed target marker, **when** landing is attempted, **then** the command fails without changing page or receipt state.

### P2 — Recover interrupted landing

- **Given** a crash after page write but before receipt, **when** the same landing retries, **then** readback recognizes the stable capture marker and records one receipt without duplicating content.

## Requirements

- **FR-001:** System MUST model closure separately from importer provenance.
- **FR-002:** System MUST record immutable receipt identity by capture ID and content fingerprint.
- **FR-003:** System MUST preserve original MCP `note_path`.
- **FR-004:** System MUST write only inside approved vault roots and reject symlink/path escape.
- **FR-005:** System MUST use stable per-capture markers and compare-and-swap page writes.
- **FR-006:** System MUST verify file content before recording a landed receipt.
- **FR-007:** System MUST retain full pending content locally until disposition.
- **FR-008:** System MUST make automatic routing opt-in behind SC-012.
- **FR-009:** System MUST expose dry-run behavior for all state changes.
- **FR-010:** System MUST emit machine-readable counts for pending, landed, ephemeral, rejected, and failed.

## Key Entities

- **Capture:** `id`, immutable source content, source metadata, created timestamp, content fingerprint.
- **Closure receipt:** `capture_id`, `disposition`, `target_vault`, `target_note_path`, `target_fingerprint`, `closed_at`, `router_version`.
- **Landing marker:** bounded wiki block keyed by `capture_id`, containing full escaped durable payload and source identity.
- **Review item:** pending capture plus full local content and optional routing suggestions; never canonical state.
