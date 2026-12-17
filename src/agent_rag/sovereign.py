from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Sequence, Set, Tuple
from urllib.parse import quote

import yaml

from .models import VALID_SOURCE_TYPES
from .subject_pack import load_subject_pack, validate_subject_pack


SOVEREIGN_SCHEMA_VERSION = "2"
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SHA256_HEX_PATTERN = re.compile(r"[0-9a-fA-F]{64}")
ELLIPSIS_SPLICE_PATTERN = re.compile(r"(?:\.\s*\.\s*\.|\u2026|\[\s*(?:\.\.\.|\u2026)\s*\])")
PARAGRAPH_BREAK_PATTERN = re.compile(r"\n(?:[ \t]*\n)+")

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


IntegrityError = SovereignIntegrityError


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


def _validate_sha256_hex(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not SHA256_HEX_PATTERN.fullmatch(value):
        raise SovereignIntegrityError(
            f"Invalid {field_name} {value!r}: expected 64-character hexadecimal SHA-256 digest"
        )
    return value.lower()


def _atomic_write_text(target_path: Path, content: str) -> None:
    tmp_fd, tmp_raw = tempfile.mkstemp(
        dir=str(target_path.parent),
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_raw)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _atomic_copy_file(src_path: Path, dst_path: Path) -> None:
    tmp_fd, tmp_raw = tempfile.mkstemp(
        dir=str(dst_path.parent),
        prefix=f".{dst_path.name}.",
        suffix=".tmp",
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_raw)
    try:
        shutil.copy2(src_path, tmp_path)
        with tmp_path.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(tmp_path, dst_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def split_paragraphs(document_id: str, text: str, base_locator: str = "") -> List[ParagraphSpan]:
    """Split document text across blank lines (including horizontal-whitespace blank lines) with exact slices."""
    raw_ranges: List[Tuple[int, int]] = []
    cursor = 0
    for match in PARAGRAPH_BREAK_PATTERN.finditer(text):
        break_start, break_end = match.span()
        raw_ranges.append((cursor, break_start))
        cursor = break_end
    raw_ranges.append((cursor, len(text)))

    spans: List[ParagraphSpan] = []
    paragraph_number = 0
    for start, end in raw_ranges:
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


def _compute_corpus_sha256(
    source_entries: Sequence[Dict[str, Any]],
    document_entries: Sequence[Dict[str, Any]],
) -> str:
    lines: List[str] = []
    for entry in source_entries:
        lines.append(json.dumps(entry, sort_keys=True, ensure_ascii=False))
    for entry in document_entries:
        lines.append(json.dumps(entry, sort_keys=True, ensure_ascii=False))
    return _sha256_text("\n".join(lines))


def _canonical_source_entry(
    *,
    source_id: str,
    title: str,
    author: str,
    publication_year: int | None,
    source_type: str,
    genre: str,
    url: str,
    rights: str,
    edition: str,
    locator: str,
) -> Dict[str, Any]:
    return {
        "record_kind": "source",
        "id": source_id,
        "title": title,
        "author": author,
        "publication_year": publication_year,
        "source_type": source_type,
        "genre": genre,
        "url": url,
        "rights": rights,
        "edition": edition,
        "locator": locator,
    }


def _canonical_document_entry(
    *,
    document_id: str,
    source_id: str,
    work_title: str,
    document_title: str,
    author: str,
    composed_year: int | None,
    publication_year: int | None,
    source_type: str,
    rights: str,
    url: str,
    edition: str,
    locator: str,
    superseded_by: str,
    relative_path: str,
    sha256: str,
    paragraphs: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "record_kind": "document",
        "document_id": document_id,
        "source_id": source_id,
        "work_title": work_title,
        "document_title": document_title,
        "author": author,
        "composed_year": composed_year,
        "publication_year": publication_year,
        "source_type": source_type,
        "rights": rights,
        "url": url,
        "edition": edition,
        "locator": locator,
        "superseded_by": superseded_by,
        "relative_path": relative_path,
        "sha256": sha256,
        "paragraphs": list(paragraphs),
    }


def _compute_fts_shadow_sha256(conn: sqlite3.Connection) -> str:
    """Compute a SHA-256 digest over FTS5 shadow tables inside the current transaction."""
    digest = hashlib.sha256()
    try:
        for row in conn.execute("SELECT k, v FROM paragraphs_fts_config ORDER BY k ASC"):
            digest.update(b"cfg:")
            digest.update(repr((row[0], row[1])).encode("utf-8"))
            digest.update(b"\n")
        for row in conn.execute("SELECT id, block FROM paragraphs_fts_data ORDER BY id ASC"):
            digest.update(b"dat:")
            digest.update(str(int(row[0])).encode("ascii"))
            digest.update(b":")
            block = bytes(row[1]) if row[1] is not None else b""
            digest.update(str(len(block)).encode("ascii"))
            digest.update(b":")
            digest.update(block)
            digest.update(b"\n")
        for row in conn.execute("SELECT id, sz FROM paragraphs_fts_docsize ORDER BY id ASC"):
            digest.update(b"sz:")
            digest.update(str(int(row[0])).encode("ascii"))
            digest.update(b":")
            sz = bytes(row[1]) if row[1] is not None else b""
            digest.update(str(len(sz)).encode("ascii"))
            digest.update(b":")
            digest.update(sz)
            digest.update(b"\n")
        for row in conn.execute("SELECT segid, term, pgno FROM paragraphs_fts_idx ORDER BY segid ASC, term ASC"):
            digest.update(b"idx:")
            digest.update(repr((row[0], bytes(row[1]) if isinstance(row[1], (bytes, bytearray, memoryview)) else row[1], row[2])).encode("utf-8"))
            digest.update(b"\n")
    except sqlite3.Error as exc:
        raise SovereignIntegrityError(f"Failed reading FTS5 shadow tables for integrity check: {exc}") from exc
    return digest.hexdigest()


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


def _connect_readonly(resolved_db_path: Path) -> sqlite3.Connection:
    posix_path = resolved_db_path.resolve().as_posix()
    if not posix_path.startswith("/"):
        posix_path = "/" + posix_path
    encoded_path = quote(posix_path, safe="/:")
    conn = sqlite3.connect(
        f"file:{encoded_path}?mode=ro",
        uri=True,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    return conn


@contextlib.contextmanager
def _readonly_snapshot_transaction(index_path: Path | str) -> Iterator[Tuple[sqlite3.Connection, Path]]:
    """Pin a single consistent read-only SQLite transaction across integrity verification and querying."""
    resolved_db = _resolve_sqlite_path(index_path).resolve()
    conn = _connect_readonly(resolved_db)
    try:
        conn.execute("BEGIN")
        yield conn, resolved_db
    finally:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        conn.close()


def _check_no_sqlite_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            raise SovereignIntegrityError(
                f"Unexpected SQLite sidecar '{sidecar.name}' next to immutable snapshot {db_path.name}"
            )


def _verify_manifest_for_db(
    conn: sqlite3.Connection,
    *,
    db_path: Path,
    manifest_path: Path | str,
    stored_corpus_sha: str,
    data_version_before: int,
    expected_corpus_sha256: str | None,
) -> str:
    """Verify manifest digests AFTER the SQLite read transaction has already pinned its snapshot."""
    _check_no_sqlite_sidecars(db_path)

    m_path = Path(manifest_path)
    if not m_path.is_file():
        raise SovereignIntegrityError(f"Trusted manifest file not found: {m_path}")
    try:
        manifest_data = json.loads(m_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SovereignIntegrityError(f"Could not parse trusted manifest {m_path}: {exc}") from exc

    if not isinstance(manifest_data, dict):
        raise SovereignIntegrityError(f"Trusted manifest {m_path} must contain a JSON object")

    manifest_corpus_sha = _validate_sha256_hex(
        manifest_data.get("corpus_sha256"),
        "manifest.corpus_sha256",
    )
    if expected_corpus_sha256 is not None and expected_corpus_sha256 != manifest_corpus_sha:
        raise SovereignIntegrityError(
            f"Expected corpus SHA-256 ({expected_corpus_sha256}) conflicts with manifest ({manifest_corpus_sha})"
        )
    if manifest_corpus_sha != stored_corpus_sha:
        raise SovereignIntegrityError(
            f"Snapshot meta.corpus_sha256 ({stored_corpus_sha}) mismatches manifest ({manifest_corpus_sha})"
        )

    has_index_sha = "index_sha256" in manifest_data
    has_sqlite_sha = "sqlite_sha256" in manifest_data
    if not has_index_sha and not has_sqlite_sha:
        raise SovereignIntegrityError(
            "Trusted manifest is missing required 'sqlite_sha256' / 'index_sha256' digest"
        )
    expected_sqlite_shas: List[Tuple[str, str]] = []
    if has_sqlite_sha:
        expected_sqlite_shas.append(
            ("manifest.sqlite_sha256", _validate_sha256_hex(manifest_data.get("sqlite_sha256"), "manifest.sqlite_sha256"))
        )
    if has_index_sha:
        expected_sqlite_shas.append(
            ("manifest.index_sha256", _validate_sha256_hex(manifest_data.get("index_sha256"), "manifest.index_sha256"))
        )
    if len({digest for _, digest in expected_sqlite_shas}) > 1:
        raise SovereignIntegrityError("Trusted manifest has conflicting 'sqlite_sha256' and 'index_sha256' digests")
    manifest_sqlite_sha = expected_sqlite_shas[0][1]

    actual_sqlite_sha = _sha256_file(db_path).lower()
    _check_no_sqlite_sidecars(db_path)
    if actual_sqlite_sha != manifest_sqlite_sha:
        raise SovereignIntegrityError(
            f"SQLite file SHA-256 mismatch against trusted manifest "
            f"(expected {manifest_sqlite_sha}, got {actual_sqlite_sha})"
        )

    dv_after_row = conn.execute("PRAGMA data_version").fetchone()
    data_version_after = int(dv_after_row[0]) if dv_after_row is not None else 0
    if data_version_after != data_version_before:
        raise SovereignIntegrityError(
            f"SQLite PRAGMA data_version changed during manifest verification "
            f"({data_version_before} -> {data_version_after})"
        )

    return manifest_corpus_sha


def _verify_corpus_and_documents(
    conn: sqlite3.Connection,
    *,
    db_path: Path | None = None,
    expected_corpus_sha256: str | None = None,
    manifest_path: Path | str | None = None,
) -> Dict[str, Any]:
    validated_expected: str | None = None
    if expected_corpus_sha256 is not None:
        validated_expected = _validate_sha256_hex(expected_corpus_sha256, "expected_corpus_sha256")

    if db_path is not None:
        _check_no_sqlite_sidecars(db_path)

    # 1. Execute a real table SELECT FIRST so SQLite acquires the shared read lock and pins the snapshot
    #    before sampling PRAGMA data_version or hashing db_path on disk.
    try:
        meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
        dv_before_row = conn.execute("PRAGMA data_version").fetchone()
    except sqlite3.Error as exc:
        if db_path is not None:
            _check_no_sqlite_sidecars(db_path)
        raise SovereignIntegrityError(f"Failed to pin read-only SQLite snapshot: {exc}") from exc
    data_version_before = int(dv_before_row[0]) if dv_before_row is not None else 0

    meta = {str(row["key"]): str(row["value"]) for row in meta_rows}
    if "corpus_sha256" not in meta:
        raise SovereignIntegrityError("Missing corpus_sha256 in snapshot metadata")
    stored_corpus_sha = _validate_sha256_hex(meta["corpus_sha256"], "meta.corpus_sha256")

    # 2. If an external manifest was supplied, verify file hash & absence of WAL/journal sidecars
    #    while the pinned read transaction is active.
    if manifest_path is not None:
        if db_path is None:
            raise SovereignIntegrityError("db_path is required when verifying against manifest_path")
        validated_expected = _verify_manifest_for_db(
            conn,
            db_path=db_path,
            manifest_path=manifest_path,
            stored_corpus_sha=stored_corpus_sha,
            data_version_before=data_version_before,
            expected_corpus_sha256=validated_expected,
        )

    if validated_expected is not None and stored_corpus_sha != validated_expected:
        raise SovereignIntegrityError(
            f"Snapshot corpus_sha256 ({stored_corpus_sha}) does not match trusted expected digest "
            f"({validated_expected})"
        )

    # 3. Verify FTS5 shadow-table digest stored in meta (catches FTS shadow mutations even without manifest).
    if "fts_sha256" not in meta:
        raise SovereignIntegrityError("Missing fts_sha256 in snapshot metadata")
    stored_fts_sha = _validate_sha256_hex(meta["fts_sha256"], "meta.fts_sha256")
    actual_fts_sha = _compute_fts_shadow_sha256(conn)
    if actual_fts_sha != stored_fts_sha:
        raise SovereignIntegrityError(
            f"FTS5 shadow-table SHA-256 mismatch (expected {stored_fts_sha}, got {actual_fts_sha})"
        )

    source_rows = conn.execute(
        """
        SELECT
            source_id, title, author, publication_year, source_type,
            genre, url, rights, edition, locator
        FROM sources
        ORDER BY source_id ASC
        """
    ).fetchall()

    known_sources: Set[str] = set()
    source_entries: List[Dict[str, Any]] = []
    for s_row in source_rows:
        s_id = str(s_row["source_id"])
        known_sources.add(s_id)
        source_entries.append(
            _canonical_source_entry(
                source_id=s_id,
                title=str(s_row["title"]),
                author=str(s_row["author"]),
                publication_year=int(s_row["publication_year"]) if s_row["publication_year"] is not None else None,
                source_type=str(s_row["source_type"]),
                genre=str(s_row["genre"]),
                url=str(s_row["url"]),
                rights=str(s_row["rights"]),
                edition=str(s_row["edition"]),
                locator=str(s_row["locator"]),
            )
        )

    doc_rows = conn.execute(
        """
        SELECT
            document_id, source_id, work_title, document_title, author,
            composed_year, publication_year, source_type, rights, url,
            edition, locator, superseded_by, relative_path, sha256,
            char_length, paragraph_count, text
        FROM documents
        ORDER BY document_id ASC
        """
    ).fetchall()

    para_rows = conn.execute(
        """
        SELECT
            paragraph_id, document_id, paragraph_number, locator,
            char_start, char_end, text
        FROM paragraphs
        ORDER BY document_id ASC, paragraph_number ASC
        """
    ).fetchall()

    paragraphs_by_doc: Dict[str, List[sqlite3.Row]] = {}
    for p_row in para_rows:
        p_doc_id = str(p_row["document_id"])
        paragraphs_by_doc.setdefault(p_doc_id, []).append(p_row)

    known_doc_ids = {str(row["document_id"]) for row in doc_rows}
    orphan_doc_ids = set(paragraphs_by_doc.keys()) - known_doc_ids
    if orphan_doc_ids:
        raise SovereignIntegrityError(
            f"Orphan paragraph rows found for unknown document(s): {', '.join(sorted(orphan_doc_ids))}"
        )

    document_entries: List[Dict[str, Any]] = []
    total_verified_paragraphs = 0

    for row in doc_rows:
        doc_id = str(row["document_id"])
        src_id = str(row["source_id"])
        if src_id not in known_sources:
            raise SovereignIntegrityError(f"Document '{doc_id}' references missing source '{src_id}'")

        rel_path = str(row["relative_path"])
        if not rel_path.strip():
            raise SovereignIntegrityError(f"Document '{doc_id}' has empty relative_path")

        doc_text = str(row["text"])
        expected_doc_sha = str(row["sha256"])
        actual_doc_sha = _sha256_text(doc_text)
        if actual_doc_sha != expected_doc_sha:
            raise SovereignIntegrityError(
                f"Document '{doc_id}' failed SHA-256 integrity check "
                f"(expected {expected_doc_sha}, got {actual_doc_sha})"
            )

        if int(row["char_length"]) != len(doc_text):
            raise SovereignIntegrityError(
                f"Document '{doc_id}' char_length mismatch "
                f"(stored {row['char_length']}, actual {len(doc_text)})"
            )

        doc_locator = str(row["locator"])
        doc_paras = paragraphs_by_doc.get(doc_id, [])
        if not doc_paras:
            raise SovereignIntegrityError(f"Document '{doc_id}' has zero paragraphs in paragraph table")

        stored_para_count = int(row["paragraph_count"])
        if len(doc_paras) != stored_para_count:
            raise SovereignIntegrityError(
                f"Document '{doc_id}' paragraph_count mismatch "
                f"(stored {stored_para_count}, actual {len(doc_paras)})"
            )

        prev_end = 0
        canonical_paras: List[Dict[str, Any]] = []
        for expected_num, p_row in enumerate(doc_paras, start=1):
            p_num = int(p_row["paragraph_number"])
            if p_num != expected_num:
                raise SovereignIntegrityError(
                    f"Document '{doc_id}' has non-contiguous paragraph_number {p_num} (expected {expected_num})"
                )

            expected_pid = f"{doc_id}:p{expected_num}"
            if str(p_row["paragraph_id"]) != expected_pid:
                raise SovereignIntegrityError(
                    f"Document '{doc_id}' has invalid paragraph_id '{p_row['paragraph_id']}' "
                    f"(expected '{expected_pid}')"
                )

            expected_plocator = f"{doc_locator} ¶{expected_num}".strip() if doc_locator else f"¶{expected_num}"
            p_locator = str(p_row["locator"])
            if p_locator != expected_plocator:
                raise SovereignIntegrityError(
                    f"Paragraph '{expected_pid}' locator mismatch "
                    f"(stored '{p_locator}', expected '{expected_plocator}')"
                )

            c_start = int(p_row["char_start"])
            c_end = int(p_row["char_end"])
            if c_start < 0 or c_end <= c_start or c_end > len(doc_text):
                raise SovereignIntegrityError(
                    f"Paragraph '{expected_pid}' has invalid span [{c_start}:{c_end}) for length {len(doc_text)}"
                )
            if expected_num == 1:
                if doc_text[:c_start] and not doc_text[:c_start].isspace():
                    raise SovereignIntegrityError(
                        f"Document '{doc_id}' has unindexed leading text before paragraph 1"
                    )
            else:
                if c_start <= prev_end:
                    raise SovereignIntegrityError(
                        f"Paragraph '{expected_pid}' overlaps or touches preceding paragraph "
                        f"({prev_end} vs {c_start})"
                    )
                gap = doc_text[prev_end:c_start]
                if not gap.isspace():
                    raise SovereignIntegrityError(
                        f"Document '{doc_id}' has unindexed text between paragraphs {expected_num - 1} and {expected_num}"
                    )

            p_text = str(p_row["text"])
            if doc_text[c_start:c_end] != p_text:
                raise SovereignIntegrityError(
                    f"Paragraph '{expected_pid}' does not match verified document slice at [{c_start}:{c_end})"
                )

            prev_end = c_end
            total_verified_paragraphs += 1
            canonical_paras.append(
                {
                    "paragraph_number": p_num,
                    "locator": p_locator,
                    "char_start": c_start,
                    "char_end": c_end,
                }
            )

        if doc_text[prev_end:] and not doc_text[prev_end:].isspace():
            raise SovereignIntegrityError(
                f"Document '{doc_id}' has unindexed trailing text after final paragraph"
            )

        document_entries.append(
            _canonical_document_entry(
                document_id=doc_id,
                source_id=src_id,
                work_title=str(row["work_title"]),
                document_title=str(row["document_title"]),
                author=str(row["author"]),
                composed_year=int(row["composed_year"]) if row["composed_year"] is not None else None,
                publication_year=int(row["publication_year"]) if row["publication_year"] is not None else None,
                source_type=str(row["source_type"]),
                rights=str(row["rights"]),
                url=str(row["url"]),
                edition=str(row["edition"]),
                locator=doc_locator,
                superseded_by=str(row["superseded_by"]),
                relative_path=rel_path,
                sha256=expected_doc_sha,
                paragraphs=canonical_paras,
            )
        )

    if "document_count" in meta and int(meta["document_count"]) != len(doc_rows):
        raise SovereignIntegrityError(
            f"Meta document_count ({meta['document_count']}) mismatches documents table ({len(doc_rows)})"
        )
    if "paragraph_count" in meta and int(meta["paragraph_count"]) != total_verified_paragraphs:
        raise SovereignIntegrityError(
            f"Meta paragraph_count ({meta['paragraph_count']}) mismatches paragraphs table ({total_verified_paragraphs})"
        )

    computed_corpus_sha = _compute_corpus_sha256(source_entries, document_entries)
    if computed_corpus_sha != stored_corpus_sha:
        raise SovereignIntegrityError(
            f"Corpus SHA-256 mismatch (expected {stored_corpus_sha}, got {computed_corpus_sha})"
        )
    if validated_expected is not None and computed_corpus_sha != validated_expected:
        raise SovereignIntegrityError(
            f"Corpus SHA-256 mismatch against trusted expected digest "
            f"(expected {validated_expected}, got {computed_corpus_sha})"
        )

    return {
        "subject_id": meta.get("subject_id", ""),
        "document_count": len(doc_rows),
        "paragraph_count": total_verified_paragraphs,
        "corpus_sha256": computed_corpus_sha,
    }


def verify_index_integrity(
    index_path: Path | str,
    *,
    expected_corpus_sha256: str | None = None,
    manifest_path: Path | str | None = None,
) -> Dict[str, Any]:
    """Verify every source, document, paragraph partition, FTS shadow table, and manifest inside one read snapshot."""
    if expected_corpus_sha256 is not None:
        _validate_sha256_hex(expected_corpus_sha256, "expected_corpus_sha256")
    with _readonly_snapshot_transaction(index_path) as (conn, resolved_db):
        return _verify_corpus_and_documents(
            conn,
            db_path=resolved_db,
            expected_corpus_sha256=expected_corpus_sha256,
            manifest_path=manifest_path,
        )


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
            tokenize='unicode61 remove_diacritics 2'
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

    source_hash_entries: List[Dict[str, Any]] = []
    for source in sorted_sources:
        source_edition = str(source.extra.get("edition") or "").strip()
        source_locator = str(source.extra.get("locator") or "").strip()
        source_hash_entries.append(
            _canonical_source_entry(
                source_id=source.id,
                title=source.title,
                author=source.author,
                publication_year=source.publication_year,
                source_type=source.source_type,
                genre=source.genre,
                url=source.url,
                rights=source.rights,
                edition=source_edition,
                locator=source_locator,
            )
        )

    rights_inventory: Dict[str, int] = {}
    prepared_docs: List[Tuple[Any, Any, str, str, str, str, str, str, List[ParagraphSpan]]] = []
    document_hash_entries: List[Dict[str, Any]] = []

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

        rel_path = document.path.relative_to(subject_path).as_posix()
        doc_sha256 = _sha256_text(document.text)
        paragraphs = split_paragraphs(document.document_id, document.text, base_locator=locator)
        if not paragraphs:
            raise ValueError(f"Document '{document.document_id}' produced zero indexable paragraphs")

        rights_inventory[rights] = rights_inventory.get(rights, 0) + 1
        prepared_docs.append(
            (document, source, rights, edition, locator, superseded_by, rel_path, doc_sha256, paragraphs)
        )
        document_hash_entries.append(
            _canonical_document_entry(
                document_id=document.document_id,
                source_id=document.source_id,
                work_title=document.work_title,
                document_title=document.document_title,
                author=document.author,
                composed_year=document.composed_year,
                publication_year=source.publication_year,
                source_type=document.source_type,
                rights=rights,
                url=source.url,
                edition=edition,
                locator=locator,
                superseded_by=superseded_by,
                relative_path=rel_path,
                sha256=doc_sha256,
                paragraphs=[
                    {
                        "paragraph_number": span.paragraph_number,
                        "locator": span.locator,
                        "char_start": span.char_start,
                        "char_end": span.char_end,
                    }
                    for span in paragraphs
                ],
            )
        )

    corpus_sha256 = _compute_corpus_sha256(source_hash_entries, document_hash_entries)
    total_paragraphs = sum(len(item[8]) for item in prepared_docs)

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
                    rel_path,
                    doc_sha256,
                    paragraphs,
                ) in prepared_docs:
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

                conn.execute("INSERT INTO paragraphs_fts(paragraphs_fts) VALUES('optimize')")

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

            # Compute FTS5 shadow digest AFTER transaction commit so FTS5 xCommit has flushed all segments.
            fts_sha256 = _compute_fts_shadow_sha256(conn)
            with conn:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('fts_sha256', ?)",
                    (fts_sha256,),
                )
            conn.execute("VACUUM")
        finally:
            conn.close()

        with tmp_db_path.open("rb") as db_handle:
            os.fsync(db_handle.fileno())

        if target_db_path.exists():
            _atomic_copy_file(target_db_path, previous_db_path)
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
        "sqlite_sha256": index_sha256,
        "corpus_sha256": corpus_sha256,
        "source_count": len(sorted_sources),
        "document_count": len(prepared_docs),
        "paragraph_count": total_paragraphs,
        "rights_inventory": dict(sorted(rights_inventory.items())),
        "previous_snapshot_retained": previous_db_path.exists(),
    }
    _atomic_write_text(
        manifest_path,
        json.dumps(manifest_payload, indent=2, ensure_ascii=False) + "\n",
    )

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


def _fold_latin_diacritics(text: str) -> str:
    """Fold non-spacing diacritics ONLY on Latin base characters; keep Hangul, Greek, Cyrillic, etc. intact in NFC."""
    nfd = unicodedata.normalize("NFD", text)
    out: List[str] = []
    current_base_is_latin = False
    for ch in nfd:
        cat = unicodedata.category(ch)
        if cat.startswith("M"):
            if current_base_is_latin and cat == "Mn":
                continue
            out.append(ch)
        else:
            current_base_is_latin = "LATIN" in unicodedata.name(ch, "")
            out.append(ch)
    return unicodedata.normalize("NFC", "".join(out)).lower()


def _extract_unicode_words(text: str) -> List[str]:
    """Extract NFC word tokens keeping Unicode combining marks (Mn/Mc/Me) attached to their base letters."""
    nfc_lower = unicodedata.normalize("NFC", text).lower()
    words: List[str] = []
    buf: List[str] = []
    for ch in nfc_lower:
        cat = unicodedata.category(ch)
        if ch.isalnum() or ch == "_":
            buf.append(ch)
        elif cat.startswith("M") and buf:
            buf.append(ch)
        else:
            if buf:
                tok = "".join(buf).strip("_")
                if tok and any(c.isalnum() for c in tok):
                    words.append(tok)
                buf = []
    if buf:
        tok = "".join(buf).strip("_")
        if tok and any(c.isalnum() for c in tok):
            words.append(tok)
    return words


def _extract_nfc_and_latin_folded_words(text: str) -> Tuple[Set[str], Set[str]]:
    nfc_words = set(_extract_unicode_words(text))
    latin_folded_words = {_fold_latin_diacritics(word) for word in nfc_words}
    return nfc_words, latin_folded_words


def _stem_prefix(token: str) -> str | None:
    """Derive a conservative ASCII English prefix root so inflections ('adopted'/'accessibility') match cleanly."""
    if len(token) < 5 or not token.isascii() or not token.isalpha():
        return None
    for suffix in (
        "ibility",
        "ability",
        "ations",
        "ation",
        "ments",
        "ment",
        "ingly",
        "edly",
        "ness",
        "ings",
        "ing",
        "ities",
        "ity",
        "ions",
        "ion",
        "ed",
        "es",
        "s",
    ):
        if token.endswith(suffix) and len(token) - len(suffix) >= 4:
            return token[: -len(suffix)]
    return None


def tokenize_search_query(query: str) -> List[str]:
    """Extract safe NFC word tokens from arbitrary natural-language input without decomposing non-Latin scripts."""
    cleaned = _extract_unicode_words(query)
    if not cleaned:
        return []

    content_tokens = [
        tok for tok in cleaned if _fold_latin_diacritics(tok) not in QUESTION_STOPWORDS
    ]
    selected = content_tokens if content_tokens else cleaned

    deduped: List[str] = []
    seen: Set[str] = set()
    for tok in selected:
        if tok not in seen:
            seen.add(tok)
            deduped.append(tok)
    return deduped


def _is_alpha_with_optional_marks(token: str) -> bool:
    return bool(token) and any(ch.isalpha() for ch in token) and all(
        ch.isalpha() or unicodedata.category(ch).startswith("M") for ch in token
    )


def _build_fts5_or_expression(tokens: Sequence[str]) -> str:
    clauses: List[str] = []
    for token in tokens:
        words = _extract_unicode_words(token)
        if not words:
            continue
        safe = "".join(words)
        stem = _stem_prefix(safe)
        if stem and stem != safe:
            clauses.append(f'("{safe}" OR "{stem}"*)')
        elif len(safe) >= 4 and _is_alpha_with_optional_marks(safe):
            clauses.append(f'"{safe}"*')
        else:
            clauses.append(f'"{safe}"')
    return " OR ".join(clauses)


def _score_token_against_words(
    query_token_nfc: str,
    nfc_words: Set[str],
    latin_folded_words: Set[str],
) -> Tuple[int, int, int]:
    """Return (verbatim_word_hit, latin_folded_word_hit, prefix_word_hit) without matching mid-word substrings."""
    q_nfc = unicodedata.normalize("NFC", query_token_nfc).lower()
    if not q_nfc:
        return (0, 0, 0)

    verbatim_hit = 1 if q_nfc in nfc_words else 0
    q_folded = _fold_latin_diacritics(q_nfc)
    if q_folded in latin_folded_words:
        return (verbatim_hit, 1, 1)

    stem = _stem_prefix(q_folded)
    for word in latin_folded_words:
        if stem is not None and word.startswith(stem):
            return (0, 0, 1)
        if len(q_folded) >= 4 and q_folded.isalpha() and word.startswith(q_folded):
            return (0, 0, 1)
    return (0, 0, 0)


def search_sovereign_index(
    index_path: Path | str,
    query: str,
    *,
    top_k: int = 5,
    source_type: str | None = None,
    include_superseded: bool = False,
    prefer_primary: bool = True,
    verify_integrity: bool = True,
    expected_corpus_sha256: str | None = None,
    manifest_path: Path | str | None = None,
) -> List[SearchHit]:
    """Run offline read-only FTS5 retrieval inside a single consistent snapshot transaction."""
    if top_k <= 0:
        raise ValueError("top_k must be positive")
    if source_type is not None and source_type not in VALID_SOURCE_TYPES:
        raise ValueError(
            f"Invalid source_type '{source_type}'. Expected one of: {', '.join(sorted(VALID_SOURCE_TYPES))}"
        )

    if expected_corpus_sha256 is not None:
        _validate_sha256_hex(expected_corpus_sha256, "expected_corpus_sha256")

    should_verify = (
        verify_integrity
        or (expected_corpus_sha256 is not None)
        or (manifest_path is not None)
    )

    tokens = tokenize_search_query(query)
    if not tokens:
        if should_verify:
            with _readonly_snapshot_transaction(index_path) as (conn, resolved_db):
                _verify_corpus_and_documents(
                    conn,
                    db_path=resolved_db,
                    expected_corpus_sha256=expected_corpus_sha256,
                    manifest_path=manifest_path,
                )
        return []

    fts_expression = _build_fts5_or_expression(tokens)
    if not fts_expression:
        return []

    with _readonly_snapshot_transaction(index_path) as (conn, resolved_db):
        if should_verify:
            _verify_corpus_and_documents(
                conn,
                db_path=resolved_db,
                expected_corpus_sha256=expected_corpus_sha256,
                manifest_path=manifest_path,
            )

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

        scored_hits: List[Tuple[Tuple[int, int, int, int, float, str, int], SearchHit]] = []
        for row in rows:
            char_start = int(row["char_start"])
            char_end = int(row["char_end"])
            para_text = str(row["text"])
            doc_text = str(row["doc_text"])
            if should_verify and doc_text[char_start:char_end] != para_text:
                raise SovereignIntegrityError(
                    f"Paragraph '{row['paragraph_id']}' does not match verified document slice "
                    f"at [{char_start}:{char_end})"
                )

            raw_bm25 = float(row["raw_bm25"])
            relevance = -raw_bm25
            nfc_words, latin_folded_words = _extract_nfc_and_latin_folded_words(
                " ".join(
                    [
                        para_text,
                        str(row["work_title"]),
                        str(row["document_title"]),
                        str(row["author"]),
                    ]
                )
            )
            verbatim_matches = 0
            folded_matches = 0
            prefix_matches = 0
            for tok in tokens:
                v_hit, f_hit, p_hit = _score_token_against_words(tok, nfc_words, latin_folded_words)
                verbatim_matches += v_hit
                folded_matches += f_hit
                prefix_matches += p_hit

            primary_priority = 1 if (prefer_primary and str(row["source_type"]) == "primary") else 0
            combined_score = round(
                relevance
                + (folded_matches * 2.0)
                + (verbatim_matches * 0.25)
                + ((prefix_matches - folded_matches) * 1.25)
                + (0.35 * primary_priority),
                6,
            )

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
                char_start=char_start,
                char_end=char_end,
                rights=str(row["rights"]),
                url=str(row["url"]),
                superseded_by=str(row["superseded_by"]),
                score=combined_score,
                text=para_text,
            )
            sort_key = (
                -prefix_matches,
                -folded_matches,
                -verbatim_matches,
                -primary_priority,
                raw_bm25,
                hit.document_id,
                hit.paragraph_number,
            )
            scored_hits.append((sort_key, hit))

        scored_hits.sort(key=lambda item: item[0])
        return [item[1] for item in scored_hits[:top_k]]


def _is_combining_mark(ch: str) -> bool:
    return unicodedata.category(ch).startswith("M")


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_" or _is_combining_mark(ch)


def _is_effective_word_pos(text: str, idx: int) -> bool:
    """Treat letters/digits/combining marks AND word-internal contraction apostrophes as inside a word."""
    ch = text[idx]
    if _is_word_char(ch):
        return True
    if ch == "'" and 0 < idx < len(text) - 1:
        return _is_word_char(text[idx - 1]) and _is_word_char(text[idx + 1])
    return False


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
    hay_len = len(hay_norm)
    start_at = 0
    while True:
        pos = hay_norm.find(needle_norm, start_at)
        if pos == -1:
            break
        end_pos = pos + needle_len

        starts_mid_word = pos > 0 and (
            _is_combining_mark(hay_norm[pos])
            or (_is_effective_word_pos(hay_norm, pos) and _is_effective_word_pos(hay_norm, pos - 1))
        )
        ends_mid_word = end_pos < hay_len and (
            _is_combining_mark(hay_norm[end_pos])
            or (_is_effective_word_pos(hay_norm, end_pos - 1) and _is_effective_word_pos(hay_norm, end_pos))
        )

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
    if not para_rows:
        raise SovereignIntegrityError(f"Document '{document_id}' has no verified paragraph rows")

    start_para: int | None = None
    end_para: int | None = None
    for row in para_rows:
        p_num = int(row["paragraph_number"])
        p_start = int(row["char_start"])
        p_end = int(row["char_end"])
        if start_para is None and p_end > char_start:
            start_para = p_num
            end_para = p_num
        if start_para is not None and p_start < char_end:
            end_para = p_num

    if start_para is None or end_para is None:
        raise SovereignIntegrityError(
            f"Span [{char_start}:{char_end}) in document '{document_id}' did not map to a verified paragraph"
        )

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
    expected_corpus_sha256: str | None = None,
    manifest_path: Path | str | None = None,
) -> QuoteVerificationResult:
    """Verify that a quotation resolves to a contiguous verbatim span inside a single verified snapshot transaction."""
    if expected_corpus_sha256 is not None:
        _validate_sha256_hex(expected_corpus_sha256, "expected_corpus_sha256")

    needle_norm, _, _ = _normalize_with_offsets(quote_text)
    if not needle_norm:
        with _readonly_snapshot_transaction(index_path) as (conn, resolved_db):
            _verify_corpus_and_documents(
                conn,
                db_path=resolved_db,
                expected_corpus_sha256=expected_corpus_sha256,
                manifest_path=manifest_path,
            )
        return QuoteVerificationResult(
            verified=False,
            reason="quote_empty",
            requested_quote=quote_text,
        )

    has_splice_ellipsis = bool(ELLIPSIS_SPLICE_PATTERN.search(quote_text))

    with _readonly_snapshot_transaction(index_path) as (conn, resolved_db):
        _verify_corpus_and_documents(
            conn,
            db_path=resolved_db,
            expected_corpus_sha256=expected_corpus_sha256,
            manifest_path=manifest_path,
        )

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
