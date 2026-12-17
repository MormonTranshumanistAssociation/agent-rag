# Sovereign Community Reference Desk (OPS-10 Baseline)

The Sovereign Community Reference Desk provides an offline, zero-cloud, zero-GPU retrieval and exact-quotation verification layer built on Python's standard-library `sqlite3` (`FTS5` with `unicode61`) and curated Markdown subject packs.

It implements the baseline requirement of the **Sovereign Community AI Starter Kit v0.1**:

- **Community control:** A community steward curates plain Markdown documents, records provenance, rights, edition, and superseded status, and rebuilds or withdraws material without external vendor accounts.
- **Atomic, read-only snapshots:** Indexing builds in a temporary staging file in `DELETE` journal mode, replaces `<output_dir>/sovereign/<subject_id>.sqlite` atomically, retains `<subject_id>.previous.sqlite` for rollback, and opens snapshots strictly read-only (`?mode=ro`) at query time.
- **Zero-hallucination citation gate:** Quotations are matched only against contiguous spans in SHA-256-verified source documents. Normalized whitespace, smart quotes, and dashes help locate candidates, while the verifier always returns the **exact verbatim slice** `doc_text[char_start:char_end]` and paragraph locator (`¶N`). Non-contiguous spliced `...` excerpts, superseded documents, and tampered SQLite rows are rejected.

## Quickstart (Disconnected / Zero Vendor Accounts)

### 1. Scaffold a blank community subject pack

```bash
agent-rag init-subject subjects/provo-assembly \
  --id provo-assembly \
  --name "Provo Community Assembly"
```

This creates `profile.yaml`, `aliases.yaml`, `sources.yaml`, `notes.md`, and `clean/primary/sample-resolution.md`.

### 2. Validate provenance and build the atomic SQLite FTS5 index

```bash
agent-rag validate subjects/provo-assembly
agent-rag index subjects/provo-assembly
```

Outputs under `subjects/provo-assembly/exports/sovereign/`:

- `provo-assembly.sqlite` — self-contained SQLite FTS5 snapshot storing source records, normalized document text, per-document SHA-256 digests, and numbered paragraph offsets (`¶1..¶N`).
- `manifest.json` — snapshot SHA-256 checksum, deterministic `corpus_sha256`, document/paragraph counts, and rights inventory.

Optional preflight flags on `agent-rag index`:

- `--allowed-rights <token>` (repeatable): fail closed if any document carries unapproved rights metadata.
- `--require-locator`: require non-empty `locator` metadata on every document or source.

### 3. Search offline in read-only mode

```bash
agent-rag search \
  subjects/provo-assembly/exports/sovereign/provo-assembly.sqlite \
  "What did our assembly adopt about accessibility?" \
  --top-k 5 \
  --json
```

Natural-language questions and arbitrary punctuation (`?`, `"`, `D&C 93:33`, unbalanced parentheses, or FTS keywords such as `AND`/`NEAR`) are sanitized into safe literal/prefix FTS5 tokens so reader input can never trigger SQLite syntax errors. Documents marked `superseded_by: <newer_document_id>` in YAML front matter are excluded by default unless `--include-superseded` is passed.

### 4. Verify an exact quotation span

```bash
agent-rag verify-quote \
  subjects/provo-assembly/exports/sovereign/provo-assembly.sqlite \
  --quote "The assembly adopted step-free access for all public sessions" \
  --manifest subjects/provo-assembly/exports/sovereign/manifest.json \
  --json
```

Pass `--expected-sha256 <corpus_sha256>` or `--manifest <path/to/manifest.json>` on `search` or `verify-quote` to pin a trusted external digest so even full-database hash recomputation inside the `.sqlite` file is detected and rejected.

Exit codes for `agent-rag verify-quote`:

- `0` — Quotation verified against an active, untampered document; prints exact verbatim slice, `document_id`, `paragraph_locator` (`¶N`), and `[char_start, char_end)`.
- `1` — Quotation rejected (`no_exact_span_match`, `spliced_ellipsis_rejected`, `superseded_document`, `unknown_document_id`, `unknown_source_id`, or `quote_empty`).
- `2` — Cryptographic integrity failure (`SovereignIntegrityError`: stored `documents.sha256` does not match stored document text).

## Optional Document Front-Matter Fields

In addition to the standard `agent-rag` front-matter fields (`document_id`, `source_id`, `work_title`, `document_title`, `author`, `composed_year`, `source_type`), the sovereign indexer recognizes:

- `rights`: overrides `source.rights` for document-level rights gating.
- `edition`: records the specific approved edition string (e.g. `2026-approved` or `1855 Liverpool ed.`).
- `locator`: stable human citation prefix combined with paragraph numbers (e.g. `resolution-4` -> `resolution-4 ¶1`).
- `superseded_by`: ID of the newer document or resolution that replaced this text; hides the superseded text from default search and fails default quotation verification with `reason="superseded_document"`.
