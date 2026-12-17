# agent-rag

Tools and pipelines for building **provenance-aware RAG corpora** from the historical writings of specific individuals.

This repository starts with **Parley P. Pratt** as the first subject pack, but it is designed to support many future figures without mixing primary texts, secondary scholarship, and generated notes.

## Why this exists

Most historical RAG datasets fail in one of three ways:

1. they lose track of **where text came from**,
2. they mix **authorial voice** with later commentary, or
3. they optimize for embeddings before they establish a trustworthy corpus.

`agent-rag` takes the opposite approach:

- **provenance first**
- **local-first curation**
- **clear separation of primary vs. secondary material**
- **simple JSONL exports for downstream tools**

## Current status

Bootstrap v0.1 includes:

- a documented repository layout
- a minimal Python package + CLI
- validation for subject packs
- canonical corpus + chunk export generation for local clean texts
- target-ready export packages for **ElevenLabs** and **Amazon Bedrock**
- a first curated subject pack for **Parley P. Pratt**
- whole public-domain Gutenberg texts for three core Parley works, segmented by preface/chapter
- pytest coverage and a GitHub Actions CI workflow

## Repository layout

```text
agent-rag/
  docs/
  src/agent_rag/
  subjects/
    parley-p-pratt/
      profile.yaml
      aliases.yaml
      sources.yaml
      notes.md
      prompts/
      clean/
      exports/
  tests/
```

## Quickstart

Recommended local clone location:

```bash
mkdir -p ~/Source/MormonTranshumanistAssociation
cd ~/Source/MormonTranshumanistAssociation
git clone https://github.com/MormonTranshumanistAssociation/agent-rag.git
cd agent-rag
```

Create a virtual environment and install dependencies:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
```

Run tests:

```bash
PYTHONPATH=src python -m pytest -q
```

Validate the Parley subject pack:

```bash
PYTHONPATH=src python -m agent_rag.cli validate subjects/parley-p-pratt
```

Build retrieval exports:

```bash
PYTHONPATH=src python -m agent_rag.cli build \
  subjects/parley-p-pratt \
  --output-dir subjects/parley-p-pratt/exports \
  --chunk-size 700 \
  --chunk-overlap 120
```

## CLI

### Validate a subject pack

```bash
agent-rag validate subjects/parley-p-pratt
```

Checks:

- required manifest files exist
- profile fields are present
- source IDs are unique
- clean documents include required front matter
- document `source_id` values resolve to known sources

### Build a subject pack

```bash
agent-rag build \
  subjects/parley-p-pratt \
  --output-dir subjects/parley-p-pratt/exports \
  --chunk-size 700 \
  --chunk-overlap 120
```

Outputs:

- `manifest.json` — summary counts and build settings for the canonical corpus
- `corpus.jsonl` — one record per clean document
- `chunks.jsonl` — retrieval-ready text chunks with metadata
- `prompts/system.md` — recommended system prompt describing source-handling values
- `targets/elevenlabs/` — document-oriented package for ElevenLabs native narration/RAG
- `targets/bedrock/` — chunk-oriented package for Bedrock or similar cloud-native retrieval backends

### Offline Sovereign Reference Desk (SQLite FTS5 + Exact Quote Verification)

For self-hosted or disconnected communities requiring zero cloud accounts and zero GPU hardware, `agent-rag` includes an atomic SQLite FTS5 snapshot builder, read-only natural-language search, and an exact-span quotation verifier:

```bash
# Scaffold a blank, ready-to-validate community pack
agent-rag init-subject subjects/sample-community \
  --id sample-community \
  --name "Sample Community Assembly"

# Build an atomic SQLite FTS5 index under exports/sovereign/
agent-rag index subjects/parley-p-pratt

# Search offline in read-only mode (returns numbered ¶N paragraph locators)
agent-rag search \
  subjects/parley-p-pratt/exports/sovereign/parley-p-pratt.sqlite \
  "What did Parley teach about truth?" \
  --source-type primary

# Verify that a candidate quote resolves to a contiguous verbatim span
agent-rag verify-quote \
  subjects/parley-p-pratt/exports/sovereign/parley-p-pratt.sqlite \
  --quote "My father was a hard working man, and generally occupied in agricultural pursuits" \
  --json
```

See [`docs/sovereign-reference-desk.md`](docs/sovereign-reference-desk.md) for architecture, rights gating, `superseded_by` handling, and SHA-256 tamper verification.

## Subject-pack model

Each subject lives in `subjects/<slug>/`.

Core files:

- `profile.yaml` — subject identity and summary
- `aliases.yaml` — known variant names
- `sources.yaml` — curated source registry
- `notes.md` — human research notes, priorities, and caveats
- `prompts/` — optional human-authored prompt files for downstream agents
- `clean/` — local clean texts used to build exports
- `exports/` — generated JSON/JSONL output

## Source acquisition policy

When a public-domain **Project Gutenberg** edition exists, prefer Gutenberg as the upstream textual source unless there is a documented reason not to.

However, `agent-rag` still treats downloaded files as **acquisition inputs**, not as final corpus text.

Working rules:

- prefer Project Gutenberg over tertiary mirrors or fresh OCR when a trustworthy Gutenberg text exists
- prefer Gutenberg **HTML / HTML zip** for poetry, lineated texts, rich section structure, or any work where markup preserves meaning
- prefer Gutenberg **plain text** for straightforward prose when HTML adds little structural value
- keep a second Gutenberg format as a verification aid when useful, such as HTML as the primary source and plain text as a cross-check
- convert the chosen source into clean canonical Markdown under `clean/` before building exports; do not feed raw Gutenberg HTML, EPUB, or plain text directly into retrieval outputs
- for automation or discovery at scale, prefer Gutenberg OPDS/catalog feeds over scraping author/index HTML pages

## Integration target strategy

`agent-rag` now treats the export pipeline as a two-layer system:

1. **Canonical corpus outputs** (`manifest.json`, `corpus.jsonl`, `chunks.jsonl`) remain the source of truth.
2. **Target packages** under `exports/targets/<target>/` reshape that canonical corpus for downstream systems.

Current target priority:

- **Primary target:** ElevenLabs native narration + native RAG/knowledge workflows
- **Secondary target:** AWS/Bedrock-style cloud-native retrieval infrastructure
- **Later optional targets:** specialized vector databases only if they provide an essential missing capability

Use `--target` to limit a build to specific targets:

```bash
agent-rag build subjects/parley-p-pratt --target elevenlabs
```

## Prompt values

The recommended system prompt generated into `exports/prompts/system.md` should encode the same corpus values as the data pipeline itself:

- prefer primary texts when presenting the subject's voice or beliefs
- distinguish primary, secondary, and context materials explicitly
- cite provenance whenever possible
- preserve chronology and edition boundaries
- surface uncertainty instead of smoothing over conflicts
- never invent quotations or citations

If a subject pack includes `subjects/<slug>/prompts/system.md`, that authored prompt is copied through verbatim; otherwise a default prompt is generated from subject metadata. See `docs/prompting.md` for the prompt convention.

## Design principles

- **Primary texts stay distinct from secondary analysis.**
- **Generated notes are not treated as corpus text.**
- **Every exported chunk carries source metadata.**
- **Human-editable manifests are preferred over opaque ingestion.**
- **The pipeline should remain easy to inspect and repair.**
- **Canonical exports should outlive any single retrieval vendor.**

## Near-term roadmap

- add raw-source acquisition conventions and OCR workflow
- add stronger corpus normalization utilities
- add more Parley texts and richer source coverage
- add retrieval evaluation fixtures
- add additional historical subjects

## Seed Parley sources currently registered

Primary works already cataloged include:

- *A Voice of Warning* (1837)
- *Mormonism Unveiled* (1838)
- *The Millennium and Other Poems* (1840)
- *Late Persecutions of the Church of Jesus Christ of Latter-day Saints* (1840)
- *A Dialogue between Joseph Smith and the Devil* (1844)
- *Key to the Science of Theology* (1855)
- *The Autobiography of Parley Parker Pratt* (1888 ed.)

See `subjects/parley-p-pratt/notes.md` and `subjects/parley-p-pratt/sources.yaml` for details.
