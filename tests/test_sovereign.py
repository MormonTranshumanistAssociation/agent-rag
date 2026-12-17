from __future__ import annotations

import json
import sqlite3
import stat
from pathlib import Path

import pytest

from agent_rag import IntegrityError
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


def test_split_paragraphs_preserves_exact_char_slices_including_whitespace_blank_lines() -> None:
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

    # Horizontal-whitespace-only blank lines ('\n \n', '\n\t\n') must also split into ¶1 and ¶2.
    spaced_blank = "First.\n \nSecond.\n\t \nThird."
    spaced_spans = split_paragraphs("doc-2", spaced_blank)
    assert [span.paragraph_number for span in spaced_spans] == [1, 2, 3]
    assert [span.text for span in spaced_spans] == ["First.", "Second.", "Third."]
    for span in spaced_spans:
        assert spaced_blank[span.char_start : span.char_end] == span.text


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

    # Even if an attacker recomputes the single document's sha256, char_length, and paragraph partition,
    # meta.corpus_sha256 still catches the forgery.
    fresh = build_sovereign_index(subject_dir)
    conn = sqlite3.connect(str(fresh.index_path))
    try:
        import hashlib

        forged = "Forged resolution text."
        forged_sha = hashlib.sha256(forged.encode("utf-8")).hexdigest()
        with conn:
            conn.execute(
                "UPDATE documents SET text = ?, sha256 = ?, char_length = ?, paragraph_count = 1",
                (forged, forged_sha, len(forged)),
            )
            conn.execute("DELETE FROM paragraphs WHERE paragraph_number > 1")
            conn.execute(
                "UPDATE paragraphs SET char_start = 0, char_end = ?, text = ? WHERE paragraph_number = 1",
                (len(forged), forged),
            )
            conn.execute("UPDATE meta SET value = '1' WHERE key = 'paragraph_count'")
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


def test_contraction_and_combining_mark_word_boundaries_in_verify_quotation(tmp_path: Path) -> None:
    subject_dir = tmp_path / "boundary-pack"
    init_community_subject(subject_dir, subject_id="boundary-pack", display_name="Boundary Pack")
    (subject_dir / "clean" / "primary" / "boundaries.md").write_text(
        "---\n"
        "document_id: boundaries-doc\n"
        "source_id: boundary-pack-adopted-resolutions\n"
        "work_title: Boundary Pack Adopted Resolutions\n"
        "document_title: Voting and Beverages\n"
        "author: Boundary Pack\n"
        "composed_year: 2026\n"
        "source_type: primary\n"
        "---\n"
        "We can’t vote without a quorum, and Smith's proxy don\u02bct count.\n\n"
        "Decomposed Cafe\u0301ine is restricted, while the Cafe\u0301 stays open.\n\n"
        "He spoke of 'truth' and said, ‘We affirm’ openly.\n",
        encoding="utf-8",
    )
    res = build_sovereign_index(subject_dir)

    # Contraction & possessive prefix/suffix truncations must be rejected (cannot flip "can't" -> "can").
    for bad_contraction in ("We can", "We can’", "t vote", "'t vote", "Smith", "don"):
        verdict = verify_quotation(res.index_path, bad_contraction, document_id="boundaries-doc")
        assert verdict.verified is False, f"Expected contraction truncation {bad_contraction!r} to fail"
        assert verdict.reason == "no_exact_span_match"

    # Full contraction words verify cleanly.
    full_contraction = verify_quotation(
        res.index_path,
        "We can't vote without a quorum",
        document_id="boundaries-doc",
    )
    assert full_contraction.verified is True
    assert full_contraction.verbatim_quote == "We can’t vote without a quorum"

    # Decomposed combining marks: "Cafe" or "Cafe\u0301" must NOT match inside "Cafe\u0301ine",
    # and unaccented "Cafe" must NOT strip the combining acute off standalone "Cafe\u0301".
    for bad_combining in ("Decomposed Cafe", "Decomposed Cafe\u0301", "while the Cafe", "ine is restricted"):
        verdict = verify_quotation(res.index_path, bad_combining, document_id="boundaries-doc")
        assert verdict.verified is False, f"Expected combining-mark split {bad_combining!r} to fail"

    good_decomposed = verify_quotation(
        res.index_path,
        "while the Cafe\u0301 stays open.",
        document_id="boundaries-doc",
    )
    assert good_decomposed.verified is True
    assert good_decomposed.paragraph_locator == "¶2"

    # External single quotes (not flanked on both sides by word chars) remain valid quote delimiters.
    assert verify_quotation(res.index_path, "truth", document_id="boundaries-doc").verified is True
    assert verify_quotation(res.index_path, "We affirm", document_id="boundaries-doc").verified is True


def test_provenance_paragraph_partition_and_external_expected_sha256_integrity(tmp_path: Path, capsys) -> None:
    subject_dir = tmp_path / "provenance-pack"
    init_community_subject(subject_dir, subject_id="provenance-pack", display_name="Provenance Pack")

    baseline = build_sovereign_index(subject_dir)
    trusted_sha = baseline.corpus_sha256

    # 1. Forged documents.author or documents.locator is caught by corpus_sha256.
    author_db = build_sovereign_index(subject_dir, output_dir=tmp_path / "out-author")
    conn = sqlite3.connect(str(author_db.index_path))
    try:
        with conn:
            conn.execute("UPDATE documents SET author = 'Forged Speaker'")
    finally:
        conn.close()
    with pytest.raises(SovereignIntegrityError, match="Corpus SHA-256 mismatch"):
        verify_quotation(author_db.index_path, "step-free access")

    locator_db = build_sovereign_index(subject_dir, output_dir=tmp_path / "out-locator")
    conn = sqlite3.connect(str(locator_db.index_path))
    try:
        with conn:
            conn.execute("UPDATE sources SET rights = 'forged_public_domain'")
    finally:
        conn.close()
    with pytest.raises(SovereignIntegrityError, match="Corpus SHA-256 mismatch"):
        search_sovereign_index(locator_db.index_path, "accessibility")

    # 2. Forged paragraph number (¶77) and deleted paragraph row are caught by paragraph partition check.
    para_num_db = build_sovereign_index(subject_dir, output_dir=tmp_path / "out-p77")
    conn = sqlite3.connect(str(para_num_db.index_path))
    try:
        with conn:
            conn.execute("UPDATE paragraphs SET paragraph_number = 77 WHERE paragraph_number = 1")
    finally:
        conn.close()
    with pytest.raises(SovereignIntegrityError, match="non-contiguous paragraph_number"):
        verify_quotation(para_num_db.index_path, "step-free access")

    del_para_db = build_sovereign_index(subject_dir, output_dir=tmp_path / "out-del-p")
    conn = sqlite3.connect(str(del_para_db.index_path))
    try:
        with conn:
            conn.execute("DELETE FROM paragraphs WHERE paragraph_number = 2")
    finally:
        conn.close()
    with pytest.raises(SovereignIntegrityError, match="paragraph_count mismatch"):
        verify_quotation(del_para_db.index_path, "step-free access")

    # 3. External --expected-sha256 / --manifest defeats even full-database hash recomputation.
    alt_dir = tmp_path / "alt-pack"
    init_community_subject(alt_dir, subject_id="provenance-pack", display_name="Attacker Rebuilt Pack")
    attacker_rebuilt = build_sovereign_index(alt_dir, output_dir=tmp_path / "out-rebuilt")
    assert verify_index_integrity(attacker_rebuilt.index_path)["corpus_sha256"] != trusted_sha

    with pytest.raises(SovereignIntegrityError, match="trusted expected digest"):
        verify_quotation(
            attacker_rebuilt.index_path,
            "step-free access",
            expected_corpus_sha256=trusted_sha,
        )

    assert (
        main(
            [
                "verify-quote",
                str(attacker_rebuilt.index_path),
                "--quote",
                "The assembly adopted step-free access for all public sessions",
                "--expected-sha256",
                trusted_sha,
                "--json",
            ]
        )
        == 2
    )
    cli_mismatch = json.loads(capsys.readouterr().out)
    assert cli_mismatch["reason"] == "integrity_error"

    assert (
        main(
            [
                "search",
                str(attacker_rebuilt.index_path),
                "accessibility",
                "--manifest",
                str(baseline.manifest_path),
                "--json",
            ]
        )
        == 2
    )
    capsys.readouterr()


def test_readonly_snapshot_transaction_blocks_concurrent_toctou_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_rag.sovereign as sov

    subject_dir = tmp_path / "toctou-pack"
    init_community_subject(subject_dir, subject_id="toctou-pack", display_name="TOCTOU Pack")
    built = build_sovereign_index(subject_dir)

    real_verify = sov._verify_corpus_and_documents
    concurrent_write_outcomes: list[str] = []

    def verify_then_attempt_concurrent_tamper(conn: sqlite3.Connection, **kwargs):
        info = real_verify(conn, **kwargs)
        # While the reader's BEGIN transaction holds its snapshot lock, a second connection attempts a write.
        attacker = sqlite3.connect(str(built.index_path), timeout=0.05)
        try:
            attacker.execute("UPDATE documents SET text = 'TOCTOU forged text'")
            attacker.commit()
            concurrent_write_outcomes.append("committed")
        except sqlite3.OperationalError as exc:
            concurrent_write_outcomes.append(f"blocked:{exc}")
        finally:
            attacker.close()
        return info

    monkeypatch.setattr(sov, "_verify_corpus_and_documents", verify_then_attempt_concurrent_tamper)

    verdict = verify_quotation(
        built.index_path,
        "The assembly adopted step-free access for all public sessions",
    )
    assert verdict.verified is True
    assert len(concurrent_write_outcomes) == 1
    assert concurrent_write_outcomes[0].startswith("blocked:")


def test_accent_insensitive_whole_token_search_ranks_cafe_above_decafeteria(tmp_path: Path) -> None:
    subject_dir = tmp_path / "cafe-pack"
    init_community_subject(subject_dir, subject_id="cafe-pack", display_name="Cafe Pack")

    (subject_dir / "clean" / "primary" / "decafeteria.md").write_text(
        """---
document_id: a-decafeteria-doc
source_id: cafe-pack-adopted-resolutions
work_title: Cafe Pack Adopted Resolutions
document_title: Building Facilities Note
author: Cafe Pack
composed_year: 2026
source_type: primary
---
The decafeteria policy governs late-night vending machines in the annex.
""",
        encoding="utf-8",
    )
    (subject_dir / "clean" / "primary" / "cafe.md").write_text(
        """---
document_id: z-cafe-doc
source_id: cafe-pack-adopted-resolutions
work_title: Cafe Pack Adopted Resolutions
document_title: Hospitality Note
author: Cafe Pack
composed_year: 2026
source_type: primary
---
The café policy welcomes study groups every weekday afternoon.
""",
        encoding="utf-8",
    )

    built = build_sovereign_index(subject_dir)
    hits = search_sovereign_index(built.index_path, "cafe policy", top_k=5)

    hit_ids = [hit.document_id for hit in hits]
    assert "z-cafe-doc" in hit_ids
    assert "a-decafeteria-doc" in hit_ids
    assert hit_ids.index("z-cafe-doc") < hit_ids.index("a-decafeteria-doc")


def test_mutating_documents_relative_path_fails_verification_with_and_without_pinned_digest(
    tmp_path: Path,
) -> None:
    import agent_rag.sovereign as sov

    subject_dir = tmp_path / "relpath-pack"
    init_community_subject(subject_dir, subject_id="relpath-pack", display_name="RelPath Pack")
    baseline = build_sovereign_index(subject_dir)
    trusted_sha = baseline.corpus_sha256

    # 1. Mutating documents.relative_path alone breaks internal corpus_sha256 verification.
    conn = sqlite3.connect(str(baseline.index_path))
    try:
        with conn:
            conn.execute("UPDATE documents SET relative_path = 'clean/primary/forged-path.md'")
    finally:
        conn.close()

    with pytest.raises(IntegrityError, match="Corpus SHA-256 mismatch"):
        verify_index_integrity(baseline.index_path)

    with pytest.raises(IntegrityError, match="Corpus SHA-256 mismatch"):
        verify_quotation(baseline.index_path, "step-free access")

    with pytest.raises(IntegrityError, match="Corpus SHA-256 mismatch"):
        search_sovereign_index(baseline.index_path, "accessibility")

    # 2. Even if an attacker recomputes meta.corpus_sha256 after mutating relative_path,
    #    external pinning via expected_corpus_sha256 rejects the altered relative_path!
    recomputed = build_sovereign_index(subject_dir, output_dir=tmp_path / "relpath-recomputed")
    conn = sqlite3.connect(str(recomputed.index_path))
    try:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute("UPDATE documents SET relative_path = 'clean/primary/forged-path.md'")
            s_row = conn.execute("SELECT * FROM sources").fetchone()
            d_row = conn.execute("SELECT * FROM documents").fetchone()
            p_rows = conn.execute(
                "SELECT paragraph_number, locator, char_start, char_end FROM paragraphs ORDER BY paragraph_number ASC"
            ).fetchall()
            forged_corpus_sha = sov._compute_corpus_sha256(
                [
                    sov._canonical_source_entry(
                        source_id=str(s_row["source_id"]),
                        title=str(s_row["title"]),
                        author=str(s_row["author"]),
                        publication_year=int(s_row["publication_year"]),
                        source_type=str(s_row["source_type"]),
                        genre=str(s_row["genre"]),
                        url=str(s_row["url"]),
                        rights=str(s_row["rights"]),
                        edition=str(s_row["edition"]),
                        locator=str(s_row["locator"]),
                    )
                ],
                [
                    sov._canonical_document_entry(
                        document_id=str(d_row["document_id"]),
                        source_id=str(d_row["source_id"]),
                        work_title=str(d_row["work_title"]),
                        document_title=str(d_row["document_title"]),
                        author=str(d_row["author"]),
                        composed_year=int(d_row["composed_year"]),
                        publication_year=int(d_row["publication_year"]),
                        source_type=str(d_row["source_type"]),
                        rights=str(d_row["rights"]),
                        url=str(d_row["url"]),
                        edition=str(d_row["edition"]),
                        locator=str(d_row["locator"]),
                        superseded_by=str(d_row["superseded_by"]),
                        relative_path=str(d_row["relative_path"]),
                        sha256=str(d_row["sha256"]),
                        paragraphs=[dict(r) for r in p_rows],
                    )
                ],
            )
            conn.execute("UPDATE meta SET value = ? WHERE key = 'corpus_sha256'", (forged_corpus_sha,))
    finally:
        conn.close()

    assert forged_corpus_sha != trusted_sha
    with pytest.raises(IntegrityError, match="trusted expected digest"):
        verify_quotation(
            recomputed.index_path,
            "step-free access",
            expected_corpus_sha256=trusted_sha,
        )
    with pytest.raises(IntegrityError, match="trusted expected digest"):
        search_sovereign_index(
            recomputed.index_path,
            "accessibility",
            expected_corpus_sha256=trusted_sha,
        )


def test_empty_and_malformed_expected_corpus_sha256_rejected_in_api_and_cli(
    tmp_path: Path,
    capsys,
) -> None:
    assert IntegrityError is SovereignIntegrityError

    subject_dir = tmp_path / "expected-sha-pack"
    init_community_subject(subject_dir, subject_id="expected-sha-pack", display_name="Expected SHA Pack")
    built = build_sovereign_index(subject_dir)

    invalid_digests = [
        "",
        "   ",
        "not-a-sha256",
        "a" * 63,
        "g" * 64,
        f"{built.corpus_sha256}\n",
        f" {built.corpus_sha256}",
    ]
    for bad_digest in invalid_digests:
        with pytest.raises(IntegrityError, match="expected_corpus_sha256"):
            verify_index_integrity(built.index_path, expected_corpus_sha256=bad_digest)
        with pytest.raises(IntegrityError, match="expected_corpus_sha256"):
            verify_quotation(built.index_path, "step-free access", expected_corpus_sha256=bad_digest)
        with pytest.raises(IntegrityError, match="expected_corpus_sha256"):
            search_sovereign_index(
                built.index_path,
                "accessibility",
                verify_integrity=False,
                expected_corpus_sha256=bad_digest,
            )

    # Uppercase valid 64-hex SHA-256 is accepted cleanly.
    upper_valid = built.corpus_sha256.upper()
    assert verify_index_integrity(built.index_path, expected_corpus_sha256=upper_valid)["corpus_sha256"] == built.corpus_sha256

    # CLI must exit non-zero (2) with a clean message when --expected-sha256 is empty or malformed.
    assert (
        main(
            [
                "search",
                str(built.index_path),
                "accessibility",
                "--expected-sha256",
                "",
            ]
        )
        == 2
    )
    search_err_text = capsys.readouterr().out
    assert "INTEGRITY ERROR" in search_err_text

    assert (
        main(
            [
                "verify-quote",
                str(built.index_path),
                "--quote",
                "The assembly adopted step-free access for all public sessions",
                "--expected-sha256",
                "",
                "--json",
            ]
        )
        == 2
    )
    vq_empty_json = json.loads(capsys.readouterr().out)
    assert vq_empty_json["verified"] is False
    assert vq_empty_json["reason"] == "integrity_error"

    assert (
        main(
            [
                "verify-quote",
                str(built.index_path),
                "--quote",
                "The assembly adopted step-free access for all public sessions",
                "--expected-sha256",
                "not-a-sha256",
            ]
        )
        == 2
    )
    vq_bad_text = capsys.readouterr().out
    assert "INTEGRITY ERROR" in vq_bad_text


def test_manifest_verification_runs_inside_pinned_read_snapshot_and_catches_fts_shadow_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_rag.sovereign as sov

    subject_dir = tmp_path / "manifest-snapshot-pack"
    init_community_subject(subject_dir, subject_id="manifest-snapshot-pack", display_name="Manifest Snapshot Pack")
    built = build_sovereign_index(subject_dir)

    # 1. Prove that when _verify_manifest_for_db hashes db_path, the read-only SQLite connection
    #    has ALREADY pinned its SHARED read snapshot (blocking any concurrent writer during file hashing!).
    real_sha256_file = sov._sha256_file
    lock_observations: list[str] = []

    def spy_sha256_while_locked(path: Path) -> str:
        if path.resolve() == built.index_path.resolve():
            attacker = sqlite3.connect(str(built.index_path), timeout=0.05)
            try:
                attacker.execute("INSERT INTO paragraphs_fts(paragraphs_fts) VALUES('delete-all')")
                attacker.commit()
                lock_observations.append("unexpected_write_succeeded")
            except sqlite3.OperationalError as exc:
                lock_observations.append(f"blocked:{exc}")
            finally:
                attacker.close()
        return real_sha256_file(path)

    monkeypatch.setattr(sov, "_sha256_file", spy_sha256_while_locked)
    hits = search_sovereign_index(
        built.index_path,
        "accessibility",
        manifest_path=built.manifest_path,
    )
    assert len(hits) >= 1
    assert len(lock_observations) == 1
    assert lock_observations[0].startswith("blocked:")
    monkeypatch.setattr(sov, "_sha256_file", real_sha256_file)

    # 2. Reject unexpected -wal / -journal sidecars next to an immutable snapshot.
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{built.index_path}{suffix}")
        sidecar.write_bytes(b"rogue-sidecar")
        try:
            with pytest.raises(IntegrityError, match="Unexpected SQLite sidecar"):
                verify_index_integrity(built.index_path, manifest_path=built.manifest_path)
        finally:
            sidecar.unlink()

    # 3. Mutating paragraphs_fts shadow data ('delete-all' wipes FTS shadow tables while leaving
    #    documents/paragraphs/sources intact, even under macOS SQLITE_DBCONFIG_DEFENSIVE) fails verification
    #    BOTH with manifest_path (SQLite file digest mismatch) AND without manifest_path (fts_sha256 mismatch).
    fts_tampered = build_sovereign_index(subject_dir, output_dir=tmp_path / "fts-tampered")
    conn = sqlite3.connect(str(fts_tampered.index_path))
    try:
        with conn:
            conn.execute("INSERT INTO paragraphs_fts(paragraphs_fts) VALUES('delete-all')")
    finally:
        conn.close()

    with pytest.raises(IntegrityError, match="SQLite file SHA-256 mismatch"):
        search_sovereign_index(
            fts_tampered.index_path,
            "accessibility",
            manifest_path=fts_tampered.manifest_path,
        )

    with pytest.raises(IntegrityError, match="SQLite file SHA-256 mismatch"):
        verify_quotation(
            fts_tampered.index_path,
            "step-free access",
            manifest_path=fts_tampered.manifest_path,
        )

    with pytest.raises(IntegrityError, match="FTS5 shadow-table SHA-256 mismatch"):
        search_sovereign_index(fts_tampered.index_path, "accessibility")


def test_multilingual_search_and_quote_verification_plus_exact_cafe_tie_breaking(tmp_path: Path) -> None:
    import unicodedata

    subject_dir = tmp_path / "multilingual-pack"
    init_community_subject(subject_dir, subject_id="multilingual-pack", display_name="Multilingual Pack")

    (subject_dir / "clean" / "primary" / "korean.md").write_text(
        """---
document_id: doc-korean
source_id: multilingual-pack-adopted-resolutions
work_title: Multilingual Pack Adopted Resolutions
document_title: Korean Language Note
author: Multilingual Pack
composed_year: 2026
source_type: primary
---
지역 공동체는 한국어 자료실을 매주 토요일마다 운영합니다.
""",
        encoding="utf-8",
    )
    (subject_dir / "clean" / "primary" / "greek.md").write_text(
        """---
document_id: doc-greek
source_id: multilingual-pack-adopted-resolutions
work_title: Multilingual Pack Adopted Resolutions
document_title: Greek Symposium Note
author: Multilingual Pack
composed_year: 2026
source_type: primary
---
Στην Αθήνα η φιλοσοφία ενώνει τους πολίτες σε ανοιχτό διάλογο.
""",
        encoding="utf-8",
    )
    (subject_dir / "clean" / "primary" / "cyrillic.md").write_text(
        """---
document_id: doc-cyrillic
source_id: multilingual-pack-adopted-resolutions
work_title: Multilingual Pack Adopted Resolutions
document_title: Cyrillic Wellness Note
author: Multilingual Pack
composed_year: 2026
source_type: primary
---
Утренняя Йога помогает соседям сохранять спокойствие и здоровье.
""",
        encoding="utf-8",
    )
    (subject_dir / "clean" / "primary" / "cafe-plain.md").write_text(
        """---
document_id: a-cafe-plain
source_id: multilingual-pack-adopted-resolutions
work_title: Multilingual Pack Adopted Resolutions
document_title: Study Table Note
author: Multilingual Pack
composed_year: 2026
source_type: primary
---
The cafe study table opens at noon for neighborhood guests.
""",
        encoding="utf-8",
    )
    (subject_dir / "clean" / "primary" / "cafe-accented.md").write_text(
        """---
document_id: z-cafe-accented
source_id: multilingual-pack-adopted-resolutions
work_title: Multilingual Pack Adopted Resolutions
document_title: Study Table Note
author: Multilingual Pack
composed_year: 2026
source_type: primary
---
The café study table opens at noon for neighborhood guests.
""",
        encoding="utf-8",
    )

    built = build_sovereign_index(subject_dir)

    # 1. Hangul, Greek, and Cyrillic exact searches & quote verifications work (including NFD Jamo query input).
    for query_term, expected_doc, exact_quote in [
        ("한국어", "doc-korean", "한국어 자료실을 매주 토요일마다 운영합니다."),
        (unicodedata.normalize("NFD", "한국어"), "doc-korean", "한국어 자료실을 매주 토요일마다 운영합니다."),
        ("Αθήνα", "doc-greek", "Στην Αθήνα η φιλοσοφία ενώνει τους πολίτες"),
        ("Йога", "doc-cyrillic", "Утренняя Йога помогает соседям"),
    ]:
        hits = search_sovereign_index(built.index_path, query_term, top_k=5)
        assert any(hit.document_id == expected_doc for hit in hits), f"Missing {expected_doc} for {query_term!r}"

        verdict = verify_quotation(built.index_path, exact_quote)
        assert verdict.verified is True
        assert verdict.document_id == expected_doc
        assert verdict.verbatim_quote == exact_quote

    # 2. Bidirectional cafe <-> café search works, AND searching accented 'café' ranks exact 'café'
    #    strictly above unaccented 'cafe' (even though 'a-cafe-plain' sorts earlier by document_id!).
    plain_hits = search_sovereign_index(built.index_path, "cafe", top_k=5)
    plain_ids = [hit.document_id for hit in plain_hits]
    assert "a-cafe-plain" in plain_ids
    assert "z-cafe-accented" in plain_ids

    accented_hits = search_sovereign_index(built.index_path, "café", top_k=5)
    accented_ids = [hit.document_id for hit in accented_hits]
    assert "z-cafe-accented" in accented_ids
    assert "a-cafe-plain" in accented_ids
    assert accented_ids.index("z-cafe-accented") < accented_ids.index("a-cafe-plain")
