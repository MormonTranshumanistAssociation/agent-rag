from __future__ import annotations

import json
import sqlite3
import stat
from pathlib import Path

import pytest

from agent_rag.cli import main
from agent_rag.sovereign import (
    SovereignIntegrityError,
    build_sovereign_index,
    init_community_subject,
    search_sovereign_index,
    split_paragraphs,
    verify_index_integrity,
    verify_quotation,
)
from agent_rag.subject_pack import validate_subject_pack


REPO_ROOT = Path(__file__).resolve().parents[1]
PARLEY_SUBJECT_DIR = REPO_ROOT / "subjects" / "parley-p-pratt"


def test_split_paragraphs_preserves_exact_char_slices() -> None:
    text = (
        "First paragraph line one\nand line two.\n\n"
        "Second paragraph with “smart quotes” and--double dashes.\n\n"
        "Third paragraph."
    )
    spans = split_paragraphs("doc-1", text, base_locator="res-4")

    assert len(spans) == 3
    assert [span.paragraph_number for span in spans] == [1, 2, 3]
    assert spans[0].locator == "res-4 ¶1"
    for span in spans:
        assert text[span.char_start : span.char_end] == span.text


def test_init_community_subject_validates_indexes_searches_and_verifies_offline(tmp_path: Path) -> None:
    # Include spaces in directory name to verify file: URI encoding in read-only SQLite connections.
    subject_dir = tmp_path / "space in path" / "provo-assembly"
    init_community_subject(
        subject_dir,
        subject_id="provo-assembly",
        display_name="Provo Community Assembly",
    )

    assert validate_subject_pack(subject_dir) == []

    build_result = build_sovereign_index(
        subject_dir,
        allowed_rights=["community_steward_approved"],
        require_locator=True,
    )
    assert build_result.index_path.exists()
    assert build_result.manifest_path.exists()
    assert build_result.document_count == 1
    assert build_result.paragraph_count == 2

    manifest = json.loads(build_result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["subject_id"] == "provo-assembly"
    assert manifest["index_sha256"] == build_result.index_sha256
    assert manifest["corpus_sha256"] == build_result.corpus_sha256
    assert manifest["rights_inventory"] == {"community_steward_approved": 1}

    integrity = verify_index_integrity(build_result.index_path)
    assert integrity["corpus_sha256"] == build_result.corpus_sha256

    # Make the SQLite file strictly read-only on disk to prove reader never writes or creates sidecars.
    build_result.index_path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    try:
        hits = search_sovereign_index(
            build_result.index_path,
            "What did our assembly adopt about accessibility?",
            top_k=5,
        )
        assert len(hits) >= 1
        assert hits[0].document_id == "sample-resolution-accessibility"
        assert hits[0].paragraph_number == 1
        assert hits[0].paragraph_label == "¶1"
        assert "step-free access" in hits[0].text

        quote_check = verify_quotation(
            build_result.index_path,
            "The assembly adopted step-free access for all public sessions",
        )
        assert quote_check.verified is True
        assert quote_check.reason == "verified"
        assert quote_check.verbatim_quote == "The assembly adopted step-free access for all public sessions"
        assert quote_check.paragraph_number == 1
        assert quote_check.paragraph_locator == "¶1"
        assert quote_check.locator == "resolution-4 ¶1"
    finally:
        build_result.index_path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_init_community_subject_refuses_overwrite_by_default(tmp_path: Path) -> None:
    subject_dir = tmp_path / "demo-pack"
    init_community_subject(subject_dir, subject_id="demo-pack", display_name="Demo Pack")

    with pytest.raises(FileExistsError):
        init_community_subject(subject_dir, subject_id="demo-pack", display_name="Demo Pack")

    with pytest.raises(ValueError, match="Invalid subject_id"):
        init_community_subject(tmp_path / "bad", subject_id="Bad_Slug!", display_name="Bad")


def test_atomic_rebuild_retains_previous_snapshot_and_deterministic_corpus_hash(tmp_path: Path) -> None:
    subject_dir = tmp_path / "community"
    init_community_subject(subject_dir, subject_id="community", display_name="Community")

    first = build_sovereign_index(subject_dir)
    second = build_sovereign_index(subject_dir)

    assert first.corpus_sha256 == second.corpus_sha256
    assert (first.output_dir / "community.previous.sqlite").exists()
    assert list(first.output_dir.glob("*.tmp")) == []

    manifest = json.loads(second.manifest_path.read_text(encoding="utf-8"))
    assert manifest["previous_snapshot_retained"] is True


def test_natural_language_and_adversarial_fts5_punctuation_never_raises(tmp_path: Path) -> None:
    subject_dir = tmp_path / "punct-pack"
    init_community_subject(subject_dir, subject_id="punct-pack", display_name="Punctuation Pack")
    (subject_dir / "clean" / "primary" / "scripture-note.md").write_text(
        """---
document_id: dc-93-note
source_id: punct-pack-adopted-resolutions
work_title: Punctuation Pack Adopted Resolutions
document_title: Embodiment Note (D&C 93:33)
author: Punctuation Pack
composed_year: 2026
source_type: primary
---
In D&C 93:33 we read that spirit and element, inseparably connected, receive a fulness of joy.
""",
        encoding="utf-8",
    )
    result = build_sovereign_index(subject_dir)

    tricky_queries = [
        'What does "D&C 93:33" teach about spirit & element?',
        'unbalanced "quote (NEAR/3) AND OR NOT * ^ : [test] spirit?',
        "??? !!! --- () \" '",
        "",
    ]
    hits_dc = search_sovereign_index(result.index_path, tricky_queries[0])
    assert any(hit.document_id == "dc-93-note" for hit in hits_dc)

    hits_ops = search_sovereign_index(result.index_path, tricky_queries[1])
    assert any(hit.document_id == "dc-93-note" for hit in hits_ops)

    assert search_sovereign_index(result.index_path, tricky_queries[2]) == []
    assert search_sovereign_index(result.index_path, tricky_queries[3]) == []


def test_quote_verifier_rejects_fabricated_spliced_midword_and_superseded_quotes(tmp_path: Path) -> None:
    subject_dir = tmp_path / "policy-pack"
    init_community_subject(subject_dir, subject_id="policy-pack", display_name="Policy Pack")

    # Add an older superseded draft and a current resolution with smart quotes & double dashes.
    (subject_dir / "clean" / "primary" / "old-draft.md").write_text(
        """---
document_id: resolution-3-draft-2024
source_id: policy-pack-adopted-resolutions
work_title: Policy Pack Adopted Resolutions
document_title: 2024 Committee Proposal (Superseded)
author: Policy Pack
composed_year: 2024
source_type: primary
superseded_by: sample-resolution-accessibility
---
The committee tentatively proposed temporary ramp rental only on holiday weekends.
""",
        encoding="utf-8",
    )
    (subject_dir / "clean" / "primary" / "current-charter.md").write_text(
        """---
document_id: charter-2026
source_id: policy-pack-adopted-resolutions
work_title: Policy Pack Adopted Resolutions
document_title: 2026 Community Charter
author: Policy Pack
composed_year: 2026
source_type: primary
locator: charter-2026
---
First paragraph: We welcome neighbors’ questions--even hard ones--with patience and good faith.

Second paragraph: No automated model speaks on behalf of the congregation or board.
""",
        encoding="utf-8",
    )

    index_res = build_sovereign_index(subject_dir)

    # 1. Superseded document is excluded from default search, visible only with include_superseded=True.
    default_hits = search_sovereign_index(index_res.index_path, "temporary ramp rental holiday weekends")
    assert all(hit.document_id != "resolution-3-draft-2024" for hit in default_hits)

    inc_hits = search_sovereign_index(
        index_res.index_path,
        "temporary ramp rental holiday weekends",
        include_superseded=True,
    )
    assert any(hit.document_id == "resolution-3-draft-2024" for hit in inc_hits)

    # 2. Superseded quote is rejected by default with reason='superseded_document'.
    sup_quote = verify_quotation(
        index_res.index_path,
        "The committee tentatively proposed temporary ramp rental only on holiday weekends.",
    )
    assert sup_quote.verified is False
    assert sup_quote.reason == "superseded_document"
    assert sup_quote.superseded_by == "sample-resolution-accessibility"

    allowed_sup = verify_quotation(
        index_res.index_path,
        "The committee tentatively proposed temporary ramp rental only on holiday weekends.",
        allow_superseded=True,
    )
    assert allowed_sup.verified is True

    # 3. Straight apostrophe + em-dash in query locates curly apostrophe + '--' in source,
    #    while returning the EXACT verbatim slice from the stored document!
    normalized_match = verify_quotation(
        index_res.index_path,
        "We welcome neighbors' questions—even hard ones—with patience and good faith.",
    )
    assert normalized_match.verified is True
    assert (
        normalized_match.verbatim_quote
        == "We welcome neighbors’ questions--even hard ones--with patience and good faith."
    )
    assert normalized_match.paragraph_locator == "¶1"
    assert normalized_match.locator == "charter-2026 ¶1"

    # 4. Contiguous multi-paragraph quote spans ¶1-¶2 accurately.
    multi_para = verify_quotation(
        index_res.index_path,
        "patience and good faith. Second paragraph: No automated model speaks",
    )
    assert multi_para.verified is True
    assert multi_para.paragraph_number == 1
    assert multi_para.end_paragraph_number == 2
    assert multi_para.paragraph_locator == "¶1-¶2"

    # 5. Non-contiguous spliced quote with '...' or '…' is strictly rejected.
    spliced = verify_quotation(
        index_res.index_path,
        "We welcome neighbors’ questions ... No automated model speaks on behalf of the congregation",
    )
    assert spliced.verified is False
    assert spliced.reason == "spliced_ellipsis_rejected"

    spliced_unicode = verify_quotation(
        index_res.index_path,
        "We welcome neighbors’ questions … No automated model speaks",
    )
    assert spliced_unicode.verified is False
    assert spliced_unicode.reason == "spliced_ellipsis_rejected"

    # 6. Completely fabricated quote is rejected.
    fabricated = verify_quotation(
        index_res.index_path,
        " Installation of the elevator was completed in November 2025.",
    )
    assert fabricated.verified is False
    assert fabricated.reason == "no_exact_span_match"

    # 7. Partial mid-word substring ('atienc' inside 'patience') must not verify as a word quote.
    midword = verify_quotation(index_res.index_path, "atienc")
    assert midword.verified is False
    assert midword.reason == "no_exact_span_match"


def test_rights_gate_and_tampered_sqlite_hash_detection(tmp_path: Path) -> None:
    subject_dir = tmp_path / "tamper-pack"
    init_community_subject(subject_dir, subject_id="tamper-pack", display_name="Tamper Pack")

    with pytest.raises(ValueError, match="unapproved rights"):
        build_sovereign_index(subject_dir, allowed_rights=["public_domain"])

    result = build_sovereign_index(subject_dir)

    # Tamper directly with documents.text in SQLite without updating sha256.
    conn = sqlite3.connect(str(result.index_path))
    try:
        with conn:
            conn.execute(
                "UPDATE documents SET text = replace(text, 'step-free access', 'paid VIP access')"
            )
    finally:
        conn.close()

    with pytest.raises(SovereignIntegrityError, match="SHA-256 integrity check"):
        verify_quotation(result.index_path, "paid VIP access")

    with pytest.raises(SovereignIntegrityError, match="SHA-256 integrity check"):
        search_sovereign_index(result.index_path, "access")

    with pytest.raises(SovereignIntegrityError, match="SHA-256 integrity check"):
        verify_index_integrity(result.index_path)

    # Even if an attacker recomputes the single document's sha256, meta.corpus_sha256 catches it.
    fresh = build_sovereign_index(subject_dir)
    conn = sqlite3.connect(str(fresh.index_path))
    try:
        import hashlib

        forged = "Forged resolution text."
        forged_sha = hashlib.sha256(forged.encode("utf-8")).hexdigest()
        with conn:
            conn.execute("UPDATE documents SET text = ?, sha256 = ?", (forged, forged_sha))
    finally:
        conn.close()

    with pytest.raises(SovereignIntegrityError, match="Corpus SHA-256 mismatch"):
        verify_quotation(fresh.index_path, "Forged resolution text.")

    # And tampering with paragraphs.text out of sync with documents.text is caught during search.
    para_db = build_sovereign_index(subject_dir)
    conn = sqlite3.connect(str(para_db.index_path))
    try:
        with conn:
            conn.execute("UPDATE paragraphs SET text = 'Tampered paragraph only' WHERE paragraph_number = 1")
    finally:
        conn.close()

    with pytest.raises(SovereignIntegrityError, match="does not match verified document slice"):
        search_sovereign_index(para_db.index_path, "accessibility")


def test_real_parley_p_pratt_corpus_end_to_end(tmp_path: Path) -> None:
    output_dir = tmp_path / "parley-out"
    result = build_sovereign_index(PARLEY_SUBJECT_DIR, output_dir=output_dir)

    assert result.subject_id == "parley-p-pratt"
    assert result.document_count >= 120
    assert result.paragraph_count > 1000
    assert "public_domain" in result.rights_inventory

    hits = search_sovereign_index(
        result.index_path,
        "What did Parley teach about truth?",
        top_k=5,
        source_type="primary",
    )
    assert len(hits) == 5
    assert all(hit.source_type == "primary" for hit in hits)
    assert all(hit.paragraph_number >= 1 for hit in hits)

    # Verify an authentic contiguous sentence from Autobiography Chapter 1 (including newline wrap normalization).
    verified = verify_quotation(
        result.index_path,
        "My father was a hard working man, and generally occupied in agricultural pursuits; "
        "and, although limited in education, he sometimes taught school, and even vocal music.",
        document_id="autobiography-chapter-01",
    )
    assert verified.verified is True
    assert verified.document_id == "autobiography-chapter-01"
    assert verified.source_id == "autobiography-1888"
    assert verified.paragraph_number == 3
    assert verified.paragraph_locator == "¶3"
    assert verified.verbatim_quote is not None
    assert "agricultural pursuits" in verified.verbatim_quote

    # Verify a fabricated Parley quote fails cleanly.
    fake = verify_quotation(
        result.index_path,
        "Artificial neural networks require forty-five gigabytes of unified memory.",
    )
    assert fake.verified is False
    assert fake.reason == "no_exact_span_match"


def test_cli_round_trip_init_validate_index_search_and_verify_quote(tmp_path: Path, capsys) -> None:
    subject_dir = tmp_path / "uvu-club-archive"
    out_dir = tmp_path / "exports"

    assert (
        main(
            [
                "init-subject",
                str(subject_dir),
                "--id",
                "uvu-club-archive",
                "--name",
                "UVU Club Archive",
                "--summary",
                "Local reference pack for club resolutions.",
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert main(["validate", str(subject_dir)]) == 0
    capsys.readouterr()

    assert main(["index", str(subject_dir), "--output-dir", str(out_dir)]) == 0
    index_stdout = capsys.readouterr().out
    assert "Indexed subject pack uvu-club-archive" in index_stdout

    sqlite_path = out_dir / "sovereign" / "uvu-club-archive.sqlite"
    assert sqlite_path.exists()

    assert (
        main(
            [
                "search",
                str(sqlite_path),
                "What did our assembly adopt about accessibility?",
                "--top-k",
                "3",
                "--source-type",
                "primary",
                "--json",
            ]
        )
        == 0
    )
    search_payload = json.loads(capsys.readouterr().out)
    assert search_payload["count"] >= 1
    assert search_payload["results"][0]["document_id"] == "sample-resolution-accessibility"
    assert search_payload["results"][0]["paragraph_label"] == "¶1"

    assert (
        main(
            [
                "verify-quote",
                str(sqlite_path),
                "--quote",
                "The assembly adopted step-free access for all public sessions",
                "--json",
            ]
        )
        == 0
    )
    verify_ok = json.loads(capsys.readouterr().out)
    assert verify_ok["verified"] is True
    assert verify_ok["paragraph_locator"] == "¶1"

    assert (
        main(
            [
                "verify-quote",
                str(sqlite_path),
                "--quote",
                "This sentence never appeared in any community resolution.",
                "--json",
            ]
        )
        == 1
    )
    verify_fail = json.loads(capsys.readouterr().out)
    assert verify_fail["verified"] is False
    assert verify_fail["reason"] == "no_exact_span_match"

    # Tamper with DB and confirm CLI returns exit code 2 with structured integrity_error JSON.
    conn = sqlite3.connect(str(sqlite_path))
    try:
        with conn:
            conn.execute("UPDATE documents SET text = 'tampered'")
    finally:
        conn.close()

    assert (
        main(
            [
                "verify-quote",
                str(sqlite_path),
                "--quote",
                "tampered",
                "--json",
            ]
        )
        == 2
    )
    tamper_payload = json.loads(capsys.readouterr().out)
    assert tamper_payload["verified"] is False
    assert tamper_payload["reason"] == "integrity_error"
