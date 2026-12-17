from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Set, Tuple
from urllib.parse import quote

import yaml

from .models import VALID_SOURCE_TYPES
from .subject_pack import load_subject_pack, validate_subject_pack


SOVEREIGN_SCHEMA_VERSION = "1"
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
ELLIPSIS_SPLICE_PATTERN = re.compile(r"(?:\.\s*\.\s*\.|\u2026|\[\s*(?:\.\.\.|\u2026)\s*\])")

QUESTION_STOPWORDS: Set[str] = {
    "a",
    "about",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "can",
    "could",
    "did",
    "do",
    "does",
    "for",
    "from",
    "had",
    "has",
    "have",
    "how",
    "i",
    "in",
    "into",
    "is",
    "it",
    "its",
    "of",
    "on",
    "or",
    "our",
    "s",
    "say",
    "said",
    "should",
    "teach",
    "taught",
    "tell",
    "that",
    "the",
    "their",
    "them",
    "they",
    "this",
    "to",
    "was",
    "we",
    "were",
    "what",
    "when",
    "where",
    "which",
    "who",
    "whom",
    "why",
    "will",
    "with",
    "would",
}

SINGLE_QUOTE_EQUIVALENTS = {"\u2018", "\u2019", "\u201b", "\u02bc", "`"}
DOUBLE_QUOTE_EQUIVALENTS = {"\u201c", "\u201d", "\u201f", "\u00ab", "\u00bb"}
DASH_EQUIVALENTS = {"\u2013", "\u2014", "\u2012", "\u2015"}


class SovereignIntegrityError(RuntimeError):
    """Raised when a stored SQLite snapshot fails cryptographic or structural integrity checks."""


@dataclass(frozen=True)
class ParagraphSpan:
    paragraph_id: str
    document_id: str
    paragraph_number: int
    locator: str
    char_start: int
    char_end: int
    text: str


@dataclass(frozen=True)
class SovereignBuildResult:
    subject_id: str
    subject_name: str
    output_dir: Path
    index_path: Path
    manifest_path: Path
    document_count: int
    paragraph_count: int
    corpus_sha256: str
    index_sha256: str
    rights_inventory: Dict[str, int]


@dataclass(frozen=True)
class SearchHit:
    paragraph_id: str
    document_id: str
    source_id: str
    work_title: str
    document_title: str
    author: str
    source_type: str
    publication_year: int | None
    composed_year: int | None
    edition: str
    locator: str
    paragraph_number: int
    paragraph_label: str
    char_start: int
    char_end: int
    rights: str
    url: str
    superseded_by: str
    score: float
    text: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "paragraph_id": self.paragraph_id,
            "document_id": self.document_id,
            "source_id": self.source_id,
            "work_title": self.work_title,
            "document_title": self.document_title,
            "author": self.author,
            "source_type": self.source_type,
            "publication_year": self.publication_year,
            "composed_year": self.composed_year,
            "edition": self.edition,
            "locator": self.locator,
            "paragraph_number": self.paragraph_number,
            "paragraph_label": self.paragraph_label,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "rights": self.rights,
            "url": self.url,
            "superseded_by": self.superseded_by,
            "score": self.score,
            "text": self.text,
        }


@dataclass(frozen=True)
class QuoteVerificationResult:
    verified: bool
    reason: str
    requested_quote: str
    verbatim_quote: str | None = None
    document_id: str | None = None
    source_id: str | None = None
    work_title: str | None = None
    document_title: str | None = None
    author: str | None = None
    source_type: str | None = None
    edition: str | None = None
    locator: str | None = None
    rights: str | None = None
    url: str | None = None
    paragraph_number: int | None = None
    end_paragraph_number: int | None = None
    paragraph_locator: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    document_sha256: str | None = None
    superseded_by: str | None = None
    match_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verified": self.verified,
            "reason": self.reason,
            "requested_quote": self.requested_quote,
            "verbatim_quote": self.verbatim_quote,
            "document_id": self.document_id,
            "source_id": self.source_id,
            "work_title": self.work_title,
            "document_title": self.document_title,
            "author": self.author,
            "source_type": self.source_type,
            "edition": self.edition,
            "locator": self.locator,
            "rights": self.rights,
            "url": self.url,
            "paragraph_number": self.paragraph_number,
            "end_paragraph_number": self.end_paragraph_number,
            "paragraph_locator": self.paragraph_locator,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "document_sha256": self.document_sha256,
            "superseded_by": self.superseded_by,
            "match_count": self.match_count,
        }


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def split_paragraphs(document_id: str, text: str, base_locator: str = "") -> List[ParagraphSpan]:
    """Split normalized document text into numbered paragraphs preserving exact slice offsets."""
    spans: List[ParagraphSpan] = []
    paragraph_number = 0

    for match in re.finditer(r"(?:[^\n]|\n(?!\n))+", text):
        start, end = match.span()
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if start >= end:
            continue

        paragraph_number += 1
        paragraph_label = f"¶{paragraph_number}"
        locator = f"{base_locator} {paragraph_label}".strip() if base_locator else paragraph_label
        spans.append(
            ParagraphSpan(
                paragraph_id=f"{document_id}:p{paragraph_number}",
                document_id=document_id,
                paragraph_number=paragraph_number,
                locator=locator,
                char_start=start,
                char_end=end,
                text=text[start:end],
            )
        )

    return spans


def _resolve_sqlite_path(index_path: Path | str) -> Path:
    candidate = Path(index_path)
    if candidate.is_file():
        return candidate

    if candidate.is_dir():
        for search_dir in (candidate, candidate / "sovereign"):
            if not search_dir.is_dir():
                continue
            sqlite_files = sorted(
                path
                for path in search_dir.glob("*.sqlite")
                if not path.name.endswith(".previous.sqlite")
            )
            if len(sqlite_files) == 1:
                return sqlite_files[0]
            if len(sqlite_files) > 1:
                names = ", ".join(path.name for path in sqlite_files)
                raise ValueError(f"Multiple SQLite snapshots found in {search_dir}: {names}; pass an explicit file path")

    raise FileNotFoundError(f"Sovereign SQLite index not found at {candidate}")


def _connect_readonly(index_path: Path | str) -> sqlite3.Connection:
    resolved = _resolve_sqlite_path(index_path).resolve()
    posix_path = resolved.as_posix()
    if not posix_path.startswith("/"):
        posix_path = "/" + posix_path
    encoded_path = quote(posix_path, safe="/:")
    conn = sqlite3.connect(f"file:{encoded_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _verify_corpus_and_documents(conn: sqlite3.Connection) -> Dict[str, Any]:
    meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
    meta = {str(row["key"]): str(row["value"]) for row in meta_rows}
    expected_corpus_sha = meta.get("corpus_sha256", "")
    if not expected_corpus_sha:
        raise SovereignIntegrityError("Missing corpus_sha256 in snapshot metadata")

    doc_rows = conn.execute(
        "SELECT document_id, source_id, source_type, rights, edition, superseded_by, sha256, text "
        "FROM documents ORDER BY document_id ASC"
    ).fetchall()

    manifest_lines: List[str] = []
    for row in doc_rows:
        expected = str(row["sha256"])
        actual = _sha256_text(str(row["text"]))
        if actual != expected:
            raise SovereignIntegrityError(
                f"Document '{row['document_id']}' failed SHA-256 integrity check "
                f"(expected {expected}, got {actual})"
            )
        manifest_lines.append(
            json.dumps(
                {
                    "document_id": str(row["document_id"]),
                    "source_id": str(row["source_id"]),
                    "source_type": str(row["source_type"]),
                    "rights": str(row["rights"]),
                    "edition": str(row["edition"]),
                    "superseded_by": str(row["superseded_by"]),
                    "sha256": expected,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
        )

    computed_corpus_sha = _sha256_text("\n".join(manifest_lines))
    if computed_corpus_sha != expected_corpus_sha:
        raise SovereignIntegrityError(
            f"Corpus SHA-256 mismatch (expected {expected_corpus_sha}, got {computed_corpus_sha})"
        )

    return {
        "subject_id": meta.get("subject_id", ""),
        "document_count": len(doc_rows),
        "corpus_sha256": computed_corpus_sha,
    }


def verify_index_integrity(index_path: Path | str) -> Dict[str, Any]:
    """Verify every document's SHA-256 digest and overall corpus digest in read-only mode."""
    conn = _connect_readonly(index_path)
    try:
        return _verify_corpus_and_documents(conn)
    finally:
        conn.close()


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = DELETE;
        PRAGMA synchronous = FULL;
        PRAGMA foreign_keys = ON;

        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE sources (
            source_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            author TEXT NOT NULL,
            publication_year INTEGER,
            source_type TEXT NOT NULL,
            genre TEXT NOT NULL,
            url TEXT NOT NULL,
            rights TEXT NOT NULL,
            edition TEXT NOT NULL,
            locator TEXT NOT NULL
        );

        CREATE TABLE documents (
            document_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL REFERENCES sources(source_id),
            work_title TEXT NOT NULL,
            document_title TEXT NOT NULL,
            author TEXT NOT NULL,
            composed_year INTEGER,
            publication_year INTEGER,
            source_type TEXT NOT NULL,
            rights TEXT NOT NULL,
            url TEXT NOT NULL,
            edition TEXT NOT NULL,
            locator TEXT NOT NULL,
            superseded_by TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            char_length INTEGER NOT NULL,
            paragraph_count INTEGER NOT NULL,
            text TEXT NOT NULL
        );

        CREATE TABLE paragraphs (
            paragraph_pk INTEGER PRIMARY KEY AUTOINCREMENT,
            paragraph_id TEXT NOT NULL UNIQUE,
            document_id TEXT NOT NULL REFERENCES documents(document_id),
            paragraph_number INTEGER NOT NULL,
            locator TEXT NOT NULL,
            char_start INTEGER NOT NULL,
            char_end INTEGER NOT NULL,
            text TEXT NOT NULL
        );

        CREATE INDEX idx_documents_source_id ON documents(source_id);
        CREATE INDEX idx_documents_source_type ON documents(source_type);
        CREATE INDEX idx_paragraphs_document_id ON paragraphs(document_id, paragraph_number);

        CREATE VIRTUAL TABLE paragraphs_fts USING fts5(
            text,
            work_title,
            document_title,
            author,
            content='paragraphs',
            content_rowid='paragraph_pk',
            tokenize='unicode61'
        );
        """
    )


def build_sovereign_index(
    subject_dir: Path | str,
    output_dir: Path | str | None = None,
    *,
    allowed_rights: Iterable[str] | None = None,
    require_locator: bool = False,
) -> SovereignBuildResult:
    """Validate a subject pack and atomically build a self-contained SQLite FTS5 reference snapshot."""
    errors = validate_subject_pack(subject_dir)
    if errors:
        raise ValueError("Subject pack validation failed: " + "; ".join(errors))

    subject_path = Path(subject_dir)
    pack = load_subject_pack(subject_path)

    allowed_rights_set: Set[str] | None = None
    if allowed_rights is not None:
        allowed_rights_set = {str(item).strip() for item in allowed_rights if str(item).strip()}
        if not allowed_rights_set:
            raise ValueError("allowed_rights cannot be empty when specified")

    base_output_dir = Path(output_dir) if output_dir is not None else subject_path / "exports"
    clean_dir_resolved = (subject_path / "clean").resolve()
    sovereign_dir = base_output_dir / "sovereign"
    sovereign_resolved = sovereign_dir.resolve()
    if sovereign_resolved == clean_dir_resolved or clean_dir_resolved in sovereign_resolved.parents:
        raise ValueError("Sovereign index output directory cannot overlap clean/ source documents")

    sorted_sources = [pack.sources[source_id] for source_id in sorted(pack.sources)]
    sorted_documents = sorted(pack.documents, key=lambda doc: doc.document_id)
    known_doc_ids = {doc.document_id for doc in sorted_documents}

    rights_inventory: Dict[str, int] = {}
    prepared_docs: List[Tuple[Any, Any, str, str, str, str, str, List[ParagraphSpan]]] = []
    corpus_hash_entries: List[str] = []

    for document in sorted_documents:
        source = pack.sources[document.source_id]
        raw_rights = document.metadata.get("rights")
        rights = str(raw_rights if raw_rights not in (None, "") else source.rights).strip()
        if not rights:
            raise ValueError(f"Document '{document.document_id}' has empty rights metadata")
        if allowed_rights_set is not None and rights not in allowed_rights_set:
            raise ValueError(
                f"Document '{document.document_id}' has unapproved rights '{rights}' "
                f"(allowed: {', '.join(sorted(allowed_rights_set))})"
            )

        edition = str(document.metadata.get("edition") or source.extra.get("edition") or "").strip()
        locator = str(document.metadata.get("locator") or source.extra.get("locator") or "").strip()
        if require_locator and not locator:
            raise ValueError(f"Document '{document.document_id}' is missing required locator metadata")

        superseded_by = str(
            document.metadata.get("superseded_by") or source.extra.get("superseded_by") or ""
        ).strip()
        if superseded_by and superseded_by == document.document_id:
            raise ValueError(f"Document '{document.document_id}' cannot supersede itself")
        if superseded_by and superseded_by not in known_doc_ids and superseded_by not in pack.sources:
            # Allow external/future resolution identifiers, or valid internal IDs; reject whitespace-only strings.
            pass

        doc_sha256 = _sha256_text(document.text)
        paragraphs = split_paragraphs(document.document_id, document.text, base_locator=locator)
        if not paragraphs:
            raise ValueError(f"Document '{document.document_id}' produced zero indexable paragraphs")

        rights_inventory[rights] = rights_inventory.get(rights, 0) + 1
        prepared_docs.append(
            (document, source, rights, edition, locator, superseded_by, doc_sha256, paragraphs)
        )
        corpus_hash_entries.append(
            json.dumps(
                {
                    "document_id": document.document_id,
                    "source_id": document.source_id,
                    "source_type": document.source_type,
                    "rights": rights,
                    "edition": edition,
                    "superseded_by": superseded_by,
                    "sha256": doc_sha256,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
        )

    corpus_sha256 = _sha256_text("\n".join(corpus_hash_entries))
    total_paragraphs = sum(len(item[7]) for item in prepared_docs)

    sovereign_dir.mkdir(parents=True, exist_ok=True)
    target_db_path = sovereign_dir / f"{pack.profile.id}.sqlite"
    previous_db_path = sovereign_dir / f"{pack.profile.id}.previous.sqlite"
    manifest_path = sovereign_dir / "manifest.json"

    tmp_fd, tmp_db_raw = tempfile.mkstemp(
        dir=str(sovereign_dir),
        prefix=f".{pack.profile.id}.",
        suffix=".sqlite.tmp",
    )
    os.close(tmp_fd)
    tmp_db_path = Path(tmp_db_raw)

    try:
        conn = sqlite3.connect(str(tmp_db_path))
        try:
            _create_schema(conn)
            with conn:
                for source in sorted_sources:
                    source_edition = str(source.extra.get("edition") or "").strip()
                    source_locator = str(source.extra.get("locator") or "").strip()
                    conn.execute(
                        """
                        INSERT INTO sources (
                            source_id, title, author, publication_year, source_type,
                            genre, url, rights, edition, locator
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            source.id,
                            source.title,
                            source.author,
                            source.publication_year,
                            source.source_type,
                            source.genre,
                            source.url,
                            source.rights,
                            source_edition,
                            source_locator,
                        ),
                    )

                for (
                    document,
                    source,
                    rights,
                    edition,
                    locator,
                    superseded_by,
                    doc_sha256,
                    paragraphs,
                ) in prepared_docs:
                    rel_path = document.path.relative_to(subject_path).as_posix()
                    conn.execute(
                        """
                        INSERT INTO documents (
                            document_id, source_id, work_title, document_title, author,
                            composed_year, publication_year, source_type, rights, url,
                            edition, locator, superseded_by, relative_path, sha256,
                            char_length, paragraph_count, text
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            document.document_id,
                            document.source_id,
                            document.work_title,
                            document.document_title,
                            document.author,
                            document.composed_year,
                            source.publication_year,
                            document.source_type,
                            rights,
                            source.url,
                            edition,
                            locator,
                            superseded_by,
                            rel_path,
                            doc_sha256,
                            len(document.text),
                            len(paragraphs),
                            document.text,
                        ),
                    )

                    for paragraph in paragraphs:
                        cursor = conn.execute(
                            """
                            INSERT INTO paragraphs (
                                paragraph_id, document_id, paragraph_number, locator,
                                char_start, char_end, text
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                paragraph.paragraph_id,
                                paragraph.document_id,
                                paragraph.paragraph_number,
                                paragraph.locator,
                                paragraph.char_start,
                                paragraph.char_end,
                                paragraph.text,
                            ),
                        )
                        rowid = cursor.lastrowid
                        conn.execute(
                            """
                            INSERT INTO paragraphs_fts (
                                rowid, text, work_title, document_title, author
                            ) VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                rowid,
                                paragraph.text,
                                document.work_title,
                                document.document_title,
                                document.author,
                            ),
                        )

                meta_entries = {
                    "schema_version": SOVEREIGN_SCHEMA_VERSION,
                    "subject_id": pack.profile.id,
                    "subject_name": pack.profile.display_name,
                    "corpus_sha256": corpus_sha256,
                    "document_count": str(len(prepared_docs)),
                    "paragraph_count": str(total_paragraphs),
                }
                for key, value in sorted(meta_entries.items()):
                    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (key, value))

                conn.execute("INSERT INTO paragraphs_fts(paragraphs_fts) VALUES('optimize')")
            conn.execute("VACUUM")
        finally:
            conn.close()

        if target_db_path.exists():
            shutil.copy2(target_db_path, previous_db_path)
        os.replace(tmp_db_path, target_db_path)
    finally:
        if tmp_db_path.exists():
            tmp_db_path.unlink()

    index_sha256 = _sha256_file(target_db_path)
    manifest_payload = {
        "schema_version": SOVEREIGN_SCHEMA_VERSION,
        "subject_id": pack.profile.id,
        "subject_name": pack.profile.display_name,
        "index_filename": target_db_path.name,
        "index_sha256": index_sha256,
        "corpus_sha256": corpus_sha256,
        "source_count": len(sorted_sources),
        "document_count": len(prepared_docs),
        "paragraph_count": total_paragraphs,
        "rights_inventory": dict(sorted(rights_inventory.items())),
        "previous_snapshot_retained": previous_db_path.exists(),
    }

    tmp_manifest_fd, tmp_manifest_raw = tempfile.mkstemp(
        dir=str(sovereign_dir),
        prefix=".manifest.",
        suffix=".json.tmp",
    )
    os.close(tmp_manifest_fd)
    tmp_manifest_path = Path(tmp_manifest_raw)
    try:
        tmp_manifest_path.write_text(
            json.dumps(manifest_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_manifest_path, manifest_path)
    finally:
        if tmp_manifest_path.exists():
            tmp_manifest_path.unlink()

    return SovereignBuildResult(
        subject_id=pack.profile.id,
        subject_name=pack.profile.display_name,
        output_dir=sovereign_dir,
        index_path=target_db_path,
        manifest_path=manifest_path,
        document_count=len(prepared_docs),
        paragraph_count=total_paragraphs,
        corpus_sha256=corpus_sha256,
        index_sha256=index_sha256,
        rights_inventory=dict(sorted(rights_inventory.items())),
    )


def _stem_prefix(token: str) -> str | None:
    """Derive a conservative prefix root so inflections ('adopted'/'accessibility') match cleanly."""
    if len(token) < 5 or not token.isalpha():
        return None
    for suffix in ("ibility", "ability", "ations", "ation", "ments", "ment", "ingly", "edly", "ness", "ings", "ing", "ities", "ity", "ions", "ion", "ed", "es", "s"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 4:
            return token[: -len(suffix)]
    return None


def tokenize_search_query(query: str) -> List[str]:
    """Extract safe alphanumeric/Unicode word tokens from arbitrary natural-language input."""
    raw_tokens = [tok.strip("_").lower() for tok in re.findall(r"[\w]+", query, flags=re.UNICODE)]
    cleaned = [tok for tok in raw_tokens if tok]
    if not cleaned:
        return []

    content_tokens = [tok for tok in cleaned if tok not in QUESTION_STOPWORDS]
    selected = content_tokens if content_tokens else cleaned

    deduped: List[str] = []
    seen: Set[str] = set()
    for tok in selected:
        if tok not in seen:
            seen.add(tok)
            deduped.append(tok)
    return deduped


def _build_fts5_or_expression(tokens: Sequence[str]) -> str:
    clauses: List[str] = []
    for token in tokens:
        safe = re.sub(r"[^\w]", "", token, flags=re.UNICODE)
        if not safe:
            continue
        stem = _stem_prefix(safe)
        if stem and stem != safe:
            clauses.append(f'("{safe}" OR "{stem}"*)')
        elif len(safe) >= 4 and safe.isalpha():
            clauses.append(f'"{safe}"*')
        else:
            clauses.append(f'"{safe}"')
    return " OR ".join(clauses)


def _token_matches_haystack(token: str, lowered_haystack: str) -> bool:
    if token in lowered_haystack:
        return True
    stem = _stem_prefix(token)
    if stem and stem in lowered_haystack:
        return True
    return False


def search_sovereign_index(
    index_path: Path | str,
    query: str,
    *,
    top_k: int = 5,
    source_type: str | None = None,
    include_superseded: bool = False,
    prefer_primary: bool = True,
    verify_integrity: bool = True,
) -> List[SearchHit]:
    """Run offline read-only FTS5 retrieval with safe natural-language tokenization."""
    if top_k <= 0:
        raise ValueError("top_k must be positive")
    if source_type is not None and source_type not in VALID_SOURCE_TYPES:
        raise ValueError(
            f"Invalid source_type '{source_type}'. Expected one of: {', '.join(sorted(VALID_SOURCE_TYPES))}"
        )

    tokens = tokenize_search_query(query)
    if not tokens:
        return []

    fts_expression = _build_fts5_or_expression(tokens)
    if not fts_expression:
        return []

    conn = _connect_readonly(index_path)
    try:
        if verify_integrity:
            _verify_corpus_and_documents(conn)

        where_clauses = ["paragraphs_fts MATCH ?"]
        params: List[Any] = [fts_expression]

        if source_type is not None:
            where_clauses.append("d.source_type = ?")
            params.append(source_type)

        if not include_superseded:
            where_clauses.append("d.superseded_by = ''")

        candidate_limit = max(top_k * 12, 60)
        params.append(candidate_limit)

        sql = f"""
            SELECT
                p.paragraph_id,
                p.document_id,
                p.paragraph_number,
                p.locator AS paragraph_locator,
                p.char_start,
                p.char_end,
                p.text,
                d.text AS doc_text,
                d.source_id,
                d.work_title,
                d.document_title,
                d.author,
                d.source_type,
                d.publication_year,
                d.composed_year,
                d.edition,
                d.rights,
                d.url,
                d.superseded_by,
                bm25(paragraphs_fts, 10.0, 3.0, 3.0, 1.0) AS raw_bm25
            FROM paragraphs_fts
            JOIN paragraphs AS p ON p.paragraph_pk = paragraphs_fts.rowid
            JOIN documents AS d ON d.document_id = p.document_id
            WHERE {' AND '.join(where_clauses)}
            ORDER BY raw_bm25 ASC, p.document_id ASC, p.paragraph_number ASC
            LIMIT ?
        """
        rows = conn.execute(sql, params).fetchall()

        scored_hits: List[Tuple[Tuple[int, int, float, str, int], SearchHit]] = []
        for row in rows:
            char_start = int(row["char_start"])
            char_end = int(row["char_end"])
            para_text = str(row["text"])
            doc_text = str(row["doc_text"])
            if verify_integrity and doc_text[char_start:char_end] != para_text:
                raise SovereignIntegrityError(
                    f"Paragraph '{row['paragraph_id']}' does not match verified document slice "
                    f"at [{char_start}:{char_end})"
                )

            raw_bm25 = float(row["raw_bm25"])
            relevance = -raw_bm25
            searchable_blob = " ".join(
                [
                    str(row["text"]),
                    str(row["work_title"]),
                    str(row["document_title"]),
                    str(row["author"]),
                ]
            ).lower()
            matched_tokens = sum(1 for tok in tokens if _token_matches_haystack(tok, searchable_blob))
            primary_priority = 1 if (prefer_primary and str(row["source_type"]) == "primary") else 0
            combined_score = round(relevance + (matched_tokens * 2.0) + (0.35 * primary_priority), 6)

            para_num = int(row["paragraph_number"])
            hit = SearchHit(
                paragraph_id=str(row["paragraph_id"]),
                document_id=str(row["document_id"]),
                source_id=str(row["source_id"]),
                work_title=str(row["work_title"]),
                document_title=str(row["document_title"]),
                author=str(row["author"]),
                source_type=str(row["source_type"]),
                publication_year=int(row["publication_year"]) if row["publication_year"] is not None else None,
                composed_year=int(row["composed_year"]) if row["composed_year"] is not None else None,
                edition=str(row["edition"]),
                locator=str(row["paragraph_locator"]),
                paragraph_number=para_num,
                paragraph_label=f"¶{para_num}",
                char_start=int(row["char_start"]),
                char_end=int(row["char_end"]),
                rights=str(row["rights"]),
                url=str(row["url"]),
                superseded_by=str(row["superseded_by"]),
                score=combined_score,
                text=str(row["text"]),
            )
            sort_key = (
                -matched_tokens,
                -primary_priority,
                raw_bm25,
                hit.document_id,
                hit.paragraph_number,
            )
            scored_hits.append((sort_key, hit))

        scored_hits.sort(key=lambda item: item[0])
        return [item[1] for item in scored_hits[:top_k]]
    finally:
        conn.close()


def _normalize_with_offsets(raw: str) -> Tuple[str, List[int], List[int]]:
    """Normalize whitespace, smart quotes, and dashes while preserving exact character span bounds."""
    norm_chars: List[str] = []
    orig_starts: List[int] = []
    orig_ends: List[int] = []

    idx = 0
    length = len(raw)
    while idx < length:
        ch = raw[idx]
        if ch.isspace():
            if not norm_chars:
                idx += 1
                continue
            if norm_chars[-1] == " ":
                orig_ends[-1] = idx + 1
            else:
                norm_chars.append(" ")
                orig_starts.append(idx)
                orig_ends.append(idx + 1)
            idx += 1
            continue

        if raw[idx : idx + 2] == "--":
            norm_chars.append("-")
            orig_starts.append(idx)
            orig_ends.append(idx + 2)
            idx += 2
            continue

        if ch in DASH_EQUIVALENTS:
            norm_chars.append("-")
            orig_starts.append(idx)
            orig_ends.append(idx + 1)
            idx += 1
            continue

        if ch in SINGLE_QUOTE_EQUIVALENTS:
            norm_chars.append("'")
            orig_starts.append(idx)
            orig_ends.append(idx + 1)
            idx += 1
            continue

        if ch in DOUBLE_QUOTE_EQUIVALENTS:
            norm_chars.append('"')
            orig_starts.append(idx)
            orig_ends.append(idx + 1)
            idx += 1
            continue

        norm_chars.append(ch)
        orig_starts.append(idx)
        orig_ends.append(idx + 1)
        idx += 1

    if norm_chars and norm_chars[-1] == " ":
        norm_chars.pop()
        orig_starts.pop()
        orig_ends.pop()

    return "".join(norm_chars), orig_starts, orig_ends


def _find_contiguous_spans(doc_text: str, needle_norm: str) -> List[Tuple[int, int]]:
    hay_norm, hay_starts, hay_ends = _normalize_with_offsets(doc_text)
    if not hay_norm or not needle_norm:
        return []

    matches: List[Tuple[int, int]] = []
    needle_len = len(needle_norm)
    start_at = 0
    while True:
        pos = hay_norm.find(needle_norm, start_at)
        if pos == -1:
            break
        end_pos = pos + needle_len

        starts_mid_word = pos > 0 and hay_norm[pos].isalnum() and hay_norm[pos - 1].isalnum()
        ends_mid_word = end_pos < len(hay_norm) and hay_norm[end_pos - 1].isalnum() and hay_norm[end_pos].isalnum()
        if not starts_mid_word and not ends_mid_word:
            orig_start = hay_starts[pos]
            orig_end = hay_ends[end_pos - 1]
            matches.append((orig_start, orig_end))

        start_at = pos + 1

    return matches


def _source_type_rank(source_type: str) -> int:
    if source_type == "primary":
        return 0
    if source_type == "secondary":
        return 1
    return 2


def _resolve_paragraph_bounds(
    conn: sqlite3.Connection,
    document_id: str,
    char_start: int,
    char_end: int,
) -> Tuple[int, int, str]:
    para_rows = conn.execute(
        """
        SELECT paragraph_number, char_start, char_end
        FROM paragraphs
        WHERE document_id = ?
        ORDER BY paragraph_number ASC
        """,
        (document_id,),
    ).fetchall()

    start_para = 1
    end_para = 1
    found_start = False
    for row in para_rows:
        p_num = int(row["paragraph_number"])
        p_start = int(row["char_start"])
        p_end = int(row["char_end"])
        if not found_start and p_end > char_start:
            start_para = p_num
            end_para = p_num
            found_start = True
        if found_start and p_start < char_end:
            end_para = p_num

    locator = f"¶{start_para}" if start_para == end_para else f"¶{start_para}-¶{end_para}"
    return start_para, end_para, locator


def verify_quotation(
    index_path: Path | str,
    quote_text: str,
    *,
    document_id: str | None = None,
    source_id: str | None = None,
    allow_superseded: bool = False,
    require_unique: bool = False,
) -> QuoteVerificationResult:
    """Verify that a quotation resolves to a contiguous verbatim span inside an untampered snapshot."""
    needle_norm, _, _ = _normalize_with_offsets(quote_text)
    if not needle_norm:
        return QuoteVerificationResult(
            verified=False,
            reason="quote_empty",
            requested_quote=quote_text,
        )

    has_splice_ellipsis = bool(ELLIPSIS_SPLICE_PATTERN.search(quote_text))

    conn = _connect_readonly(index_path)
    try:
        _verify_corpus_and_documents(conn)

        if source_id is not None:
            src_exists = conn.execute(
                "SELECT 1 FROM sources WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            if src_exists is None:
                return QuoteVerificationResult(
                    verified=False,
                    reason="unknown_source_id",
                    requested_quote=quote_text,
                    source_id=source_id,
                )

        where_clauses: List[str] = []
        params: List[Any] = []
        if document_id is not None:
            where_clauses.append("document_id = ?")
            params.append(document_id)
        if source_id is not None:
            where_clauses.append("source_id = ?")
            params.append(source_id)

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        doc_rows = conn.execute(
            f"""
            SELECT
                document_id, source_id, work_title, document_title, author,
                source_type, edition, locator, rights, url, superseded_by,
                sha256, text
            FROM documents
            {where_sql}
            ORDER BY document_id ASC
            """,
            params,
        ).fetchall()

        if document_id is not None and not doc_rows:
            return QuoteVerificationResult(
                verified=False,
                reason="unknown_document_id",
                requested_quote=quote_text,
                document_id=document_id,
            )

        active_matches: List[Tuple[Tuple[int, str, int], sqlite3.Row, int, int]] = []
        superseded_matches: List[Tuple[sqlite3.Row, int, int]] = []

        for row in doc_rows:
            doc_text = str(row["text"])
            spans = _find_contiguous_spans(doc_text, needle_norm)
            if not spans:
                continue

            superseded_by = str(row["superseded_by"])
            for char_start, char_end in spans:
                if superseded_by and not allow_superseded:
                    superseded_matches.append((row, char_start, char_end))
                else:
                    order_key = (
                        _source_type_rank(str(row["source_type"])),
                        str(row["document_id"]),
                        char_start,
                    )
                    active_matches.append((order_key, row, char_start, char_end))

        if active_matches:
            if require_unique and len(active_matches) > 1:
                return QuoteVerificationResult(
                    verified=False,
                    reason="ambiguous_multiple_matches",
                    requested_quote=quote_text,
                    document_id=document_id,
                    source_id=source_id,
                    match_count=len(active_matches),
                )

            active_matches.sort(key=lambda item: item[0])
            _, best_row, char_start, char_end = active_matches[0]
            doc_id = str(best_row["document_id"])
            doc_text = str(best_row["text"])
            start_para, end_para, para_locator = _resolve_paragraph_bounds(
                conn,
                doc_id,
                char_start,
                char_end,
            )
            doc_locator = str(best_row["locator"])
            combined_locator = f"{doc_locator} {para_locator}".strip() if doc_locator else para_locator

            return QuoteVerificationResult(
                verified=True,
                reason="verified",
                requested_quote=quote_text,
                verbatim_quote=doc_text[char_start:char_end],
                document_id=doc_id,
                source_id=str(best_row["source_id"]),
                work_title=str(best_row["work_title"]),
                document_title=str(best_row["document_title"]),
                author=str(best_row["author"]),
                source_type=str(best_row["source_type"]),
                edition=str(best_row["edition"]),
                locator=combined_locator,
                rights=str(best_row["rights"]),
                url=str(best_row["url"]),
                paragraph_number=start_para,
                end_paragraph_number=end_para,
                paragraph_locator=para_locator,
                char_start=char_start,
                char_end=char_end,
                document_sha256=str(best_row["sha256"]),
                superseded_by=str(best_row["superseded_by"]) or None,
                match_count=len(active_matches),
            )

        if superseded_matches:
            sup_row, _, _ = superseded_matches[0]
            return QuoteVerificationResult(
                verified=False,
                reason="superseded_document",
                requested_quote=quote_text,
                document_id=str(sup_row["document_id"]),
                source_id=str(sup_row["source_id"]),
                work_title=str(sup_row["work_title"]),
                document_title=str(sup_row["document_title"]),
                author=str(sup_row["author"]),
                source_type=str(sup_row["source_type"]),
                superseded_by=str(sup_row["superseded_by"]),
            )

        failure_reason = "spliced_ellipsis_rejected" if has_splice_ellipsis else "no_exact_span_match"
        return QuoteVerificationResult(
            verified=False,
            reason=failure_reason,
            requested_quote=quote_text,
            document_id=document_id,
            source_id=source_id,
        )
    finally:
        conn.close()


def init_community_subject(
    subject_dir: Path | str,
    *,
    subject_id: str,
    display_name: str,
    summary: str | None = None,
    canonical_name: str | None = None,
    overwrite: bool = False,
) -> Path:
    """Scaffold a ready-to-validate, vendor-free community reference subject pack."""
    normalized_id = str(subject_id).strip()
    if not SLUG_PATTERN.match(normalized_id):
        raise ValueError(
            f"Invalid subject_id '{subject_id}': expected lowercase kebab-case letters/digits (e.g. 'provo-community')"
        )

    normalized_name = str(display_name).strip()
    if not normalized_name:
        raise ValueError("display_name cannot be empty")

    resolved_canonical = str(canonical_name).strip() if canonical_name else normalized_name
    resolved_summary = (
        str(summary).strip()
        if summary and str(summary).strip()
        else (
            f"Locally governed community reference collection for {normalized_name}, "
            "keeping adopted primary texts separate from commentary and drafts."
        )
    )

    destination = Path(subject_dir)
    profile_path = destination / "profile.yaml"
    sources_path = destination / "sources.yaml"
    if not overwrite and (profile_path.exists() or sources_path.exists()):
        raise FileExistsError(
            f"Refusing to overwrite existing subject pack files in {destination}; pass overwrite=True to replace"
        )

    clean_primary_dir = destination / "clean" / "primary"
    clean_primary_dir.mkdir(parents=True, exist_ok=True)

    profile_payload = {
        "id": normalized_id,
        "display_name": normalized_name,
        "canonical_name": resolved_canonical,
        "summary": resolved_summary,
    }
    aliases_list = [normalized_name]
    if resolved_canonical not in aliases_list:
        aliases_list.append(resolved_canonical)
    aliases_payload = {"aliases": aliases_list}

    source_id = f"{normalized_id}-adopted-resolutions"
    sources_payload = {
        "sources": [
            {
                "id": source_id,
                "title": f"{normalized_name} Adopted Resolutions",
                "author": normalized_name,
                "publication_year": 2026,
                "source_type": "primary",
                "genre": "governance_resolution",
                "url": f"https://local.invalid/{normalized_id}/resolutions",
                "rights": "community_steward_approved",
                "edition": "2026-approved",
                "locator": "resolutions-2026",
            }
        ]
    }

    profile_path.write_text(
        yaml.safe_dump(profile_payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    (destination / "aliases.yaml").write_text(
        yaml.safe_dump(aliases_payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    sources_path.write_text(
        yaml.safe_dump(sources_payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    (destination / "notes.md").write_text(
        f"# {normalized_name} — Steward Notes\n\n"
        "- Only include rights-cleared texts approved by the community steward.\n"
        "- Exclude member directories, private pastoral records, minors' data, and donor records.\n"
        "- Mark replaced policies with `superseded_by: <newer_document_id>` in front matter.\n",
        encoding="utf-8",
    )

    sample_front_matter = yaml.safe_dump(
        {
            "document_id": "sample-resolution-accessibility",
            "source_id": source_id,
            "work_title": f"{normalized_name} Adopted Resolutions",
            "document_title": "Resolution 4: Accessible Public Sessions",
            "author": normalized_name,
            "composed_year": 2026,
            "source_type": "primary",
            "edition": "2026-approved",
            "locator": "resolution-4",
        },
        sort_keys=False,
        allow_unicode=True,
    ).strip()

    sample_body = (
        "The assembly adopted step-free access for all public sessions and required "
        "that meeting notices list physical accessibility features forty-eight hours in advance.\n\n"
        "The community steward maintains the approved edition of every adopted resolution "
        "in plain Markdown so any volunteer can verify quotations and restore the local "
        "reference desk without external vendor accounts.\n"
    )

    (clean_primary_dir / "sample-resolution.md").write_text(
        f"---\n{sample_front_matter}\n---\n{sample_body}",
        encoding="utf-8",
    )

    return destination
