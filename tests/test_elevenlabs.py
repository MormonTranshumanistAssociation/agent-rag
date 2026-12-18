from __future__ import annotations

import json
from pathlib import Path

from agent_rag.elevenlabs import (
    DEFAULT_ELEVENLABS_VOICE_ID,
    build_knowledge_document_text,
    build_parley_agent_payload,
    build_parley_agent_prompt,
    document_content_hash,
    evaluate_elevenlabs_agent,
    plan_sync_operations,
    render_widget_html,
    sync_elevenlabs_target,
    write_json,
)


SAMPLE_RECORD = {
    "id": "voice-of-warning-preface",
    "title": "Preface excerpt",
    "text": "When the following work was first published in America, in 1837, it was but little known.",
    "metadata": {
        "subject_id": "parley-p-pratt",
        "subject_name": "Parley P. Pratt",
        "document_id": "voice-of-warning-preface",
        "document_title": "Preface excerpt",
        "work_title": "A Voice of Warning",
        "author": "Parley P. Pratt",
        "source_id": "voice-of-warning-1837",
        "source_title": "A Voice of Warning",
        "source_type": "primary",
        "publication_year": 1837,
        "source_url": "https://www.gutenberg.org/ebooks/35554",
        "rights": "public_domain",
    },
}


class FakeElevenLabsClient:
    last_instance: "FakeElevenLabsClient | None" = None
    remote_documents: list[dict] = []
    live_agent: dict = {}

    def __init__(self, api_key: str, **_: object) -> None:
        self.api_key = api_key
        self.created_documents: list[dict] = []
        self.deleted_documents: list[str] = []
        self.rag_index_calls: list[list[str]] = []
        self.created_agents: list[dict] = []
        self.patched_agents: list[tuple[str, dict]] = []
        self.simulated: list[dict] = []
        FakeElevenLabsClient.last_instance = self

    def list_knowledge_base_documents(self):
        return [dict(doc) for doc in self.remote_documents]

    def create_text_document(self, *, name: str, text: str) -> dict:
        doc_id = f"doc-{len(self.created_documents) + 1}"
        payload = {"id": doc_id, "name": name, "text": text}
        self.created_documents.append(payload)
        return payload

    def delete_knowledge_base_document(self, documentation_id: str) -> None:
        self.deleted_documents.append(documentation_id)

    def create_rag_indexes(self, document_ids, *, model="e5_mistral_7b_instruct"):
        self.rag_index_calls.append(list(document_ids))
        return {"items": list(document_ids), "model": model}

    def find_agent_by_name(self, name: str):
        return None

    def create_agent(self, payload: dict) -> dict:
        self.created_agents.append(payload)
        return {"agent_id": "agent-test-1"}

    def patch_agent(self, agent_id: str, payload: dict) -> dict:
        self.patched_agents.append((agent_id, payload))
        return {"agent_id": agent_id}

    def get_agent(self, agent_id: str) -> dict:
        if self.live_agent:
            return dict(self.live_agent)
        return {"agent_id": agent_id}

    def simulate_conversation(self, *, agent_id: str, simulated_user_prompt: str, criteria, new_turns_limit: int = 6) -> dict:
        payload = {
            "agent_id": agent_id,
            "prompt": simulated_user_prompt,
            "criteria": list(criteria),
            "new_turns_limit": new_turns_limit,
        }
        self.simulated.append(payload)
        return {
            "simulated_conversation": [
                {"role": "user", "message": "Question"},
                {"role": "agent", "message": "Answer"},
            ],
            "analysis": {
                "evaluation_criteria_results": {
                    criteria[0]["id"]: {"result": "success", "criteria_id": criteria[0]["id"]}
                }
            },
        }


def make_target_dir(tmp_path: Path) -> Path:
    output_dir = tmp_path / "exports"
    target_dir = output_dir / "targets" / "elevenlabs"
    target_dir.mkdir(parents=True)
    (output_dir / "prompts").mkdir(parents=True)
    (output_dir / "manifest.json").write_text(json.dumps({"subject_id": "parley-p-pratt"}), encoding="utf-8")
    (output_dir / "prompts" / "system.md").write_text("System prompt\n", encoding="utf-8")
    (target_dir / "documents.jsonl").write_text(json.dumps(SAMPLE_RECORD) + "\n", encoding="utf-8")
    return target_dir


def test_build_knowledge_document_text_uses_human_readable_provenance_without_ids() -> None:
    text = build_knowledge_document_text(SAMPLE_RECORD)

    assert "Provenance" in text
    assert "Work title: A Voice of Warning" in text
    assert "Source title: A Voice of Warning" in text
    assert "Source URL: https://www.gutenberg.org/ebooks/35554" in text
    assert "Document ID:" not in text
    assert "Source ID:" not in text
    assert SAMPLE_RECORD["text"] in text


def test_build_parley_agent_prompt_instructs_voice_agent_not_to_read_ids_aloud() -> None:
    prompt = build_parley_agent_prompt("Base prompt")

    assert "Do not read document ids, source ids, or hash-like codes aloud" in prompt
    assert "use work titles and source names instead" in prompt


def test_build_parley_agent_prompt_allows_grounded_first_person_voice() -> None:
    prompt = build_parley_agent_prompt("Base prompt").lower()

    assert "prefer speaking in the first person as parley" in prompt
    assert "when retrieved primary passages support that voice" in prompt
    assert "if the user addresses you directly as parley" in prompt
    assert "include at least one short quotation" in prompt
    assert "shift into third person only when the evidence is secondary" in prompt
    assert "use bracketed expressive cues sparingly" in prompt


def test_build_parley_agent_prompt_includes_resume_context_variable_guidance() -> None:
    prompt = build_parley_agent_prompt("Base prompt")

    assert "resume_conversation_history" in prompt
    assert "Do not greet again" in prompt
    assert "Continue naturally from that context" in prompt


def test_plan_sync_operations_detects_create_recreate_keep_and_delete() -> None:
    previous_state = {
        "documents": {
            "voice-of-warning-preface": {"remote_id": "doc-1", "content_hash": document_content_hash(SAMPLE_RECORD)},
            "stale-doc": {"remote_id": "doc-old", "content_hash": "old"},
        }
    }
    changed_record = dict(SAMPLE_RECORD)
    changed_record["text"] = SAMPLE_RECORD["text"] + " Changed."

    operations = plan_sync_operations([changed_record, {**SAMPLE_RECORD, "id": "new-doc"}], previous_state)

    assert operations["create"] == ["new-doc"]
    assert operations["recreate"] == ["voice-of-warning-preface"]
    assert operations["keep"] == []
    assert operations["delete"] == ["stale-doc"]


def test_build_parley_agent_payload_configures_rag_voice_and_widget() -> None:
    payload = build_parley_agent_payload(
        agent_name="Parley's Ghost",
        prompt_text="Prompt body",
        knowledge_base=[{"id": "doc-1", "name": "parley/doc-1", "type": "text", "usage_mode": "auto"}],
    )

    assert payload["conversation_config"]["tts"]["voice_id"] == DEFAULT_ELEVENLABS_VOICE_ID
    assert payload["conversation_config"]["agent"]["prompt"]["rag"]["enabled"] is True
    assert payload["conversation_config"]["agent"]["prompt"]["knowledge_base"][0]["id"] == "doc-1"
    assert "from my own writings where i can" in payload["conversation_config"]["agent"]["first_message"].lower()
    assert payload["platform_settings"]["widget"]["conversation_mode_toggle_enabled"] is True
    assert payload["platform_settings"]["auth"]["enable_auth"] is False


def test_sync_elevenlabs_target_writes_state_widget_and_agent(monkeypatch, tmp_path: Path) -> None:
    target_dir = make_target_dir(tmp_path)
    FakeElevenLabsClient.remote_documents = []
    monkeypatch.setattr("agent_rag.elevenlabs.ElevenLabsClient", FakeElevenLabsClient)

    result = sync_elevenlabs_target(target_dir, api_key="test-key")

    state = json.loads((target_dir / "sync-state.json").read_text(encoding="utf-8"))
    widget = (target_dir / "widget.html").read_text(encoding="utf-8")
    fake = FakeElevenLabsClient.last_instance

    assert result.agent_id == "agent-test-1"
    assert state["agent"]["agent_id"] == "agent-test-1"
    assert "voice-of-warning-preface" in state["documents"]
    assert "<elevenlabs-convai agent-id=\"agent-test-1\"" in widget
    assert fake is not None
    assert len(fake.created_documents) == 1
    assert len(fake.created_agents) == 1
    assert fake.rag_index_calls == [["doc-1"]]


def test_evaluate_elevenlabs_agent_uses_state_agent_and_writes_results(monkeypatch, tmp_path: Path) -> None:
    target_dir = make_target_dir(tmp_path)
    write_json(
        target_dir / "sync-state.json",
        {
            "documents": {},
            "agent": {"agent_id": "agent-test-1", "agent_name": "Parley's Ghost"},
        },
    )
    FakeElevenLabsClient.remote_documents = []
    monkeypatch.setattr("agent_rag.elevenlabs.ElevenLabsClient", FakeElevenLabsClient)

    results = evaluate_elevenlabs_agent(target_dir=target_dir, api_key="test-key")

    fake = FakeElevenLabsClient.last_instance
    saved = json.loads((target_dir / "eval-results.json").read_text(encoding="utf-8"))

    assert len(results) == 3
    assert results[0].scenario_id == "grounded-doctrine-recall"
    assert fake is not None
    assert len(fake.simulated) == 3
    assert saved[0]["scenario"]["id"] == "grounded-doctrine-recall"


def test_sync_elevenlabs_target_recreates_changed_doc_without_reusing_deleted_remote(monkeypatch, tmp_path: Path) -> None:
    target_dir = make_target_dir(tmp_path)
    changed_record = dict(SAMPLE_RECORD)
    changed_record["text"] = SAMPLE_RECORD["text"] + " Updated."
    (target_dir / "documents.jsonl").write_text(json.dumps(changed_record) + "\n", encoding="utf-8")
    write_json(
        target_dir / "sync-state.json",
        {
            "documents": {
                "voice-of-warning-preface": {
                    "remote_id": "remote-old",
                    "name": "parley-p-pratt/voice-of-warning-preface",
                    "type": "text",
                    "usage_mode": "auto",
                    "content_hash": document_content_hash(SAMPLE_RECORD),
                    "title": SAMPLE_RECORD["title"],
                }
            },
            "agent": {},
        },
    )
    FakeElevenLabsClient.remote_documents = [
        {"id": "remote-old", "name": "parley-p-pratt/voice-of-warning-preface", "type": "text"}
    ]
    monkeypatch.setattr("agent_rag.elevenlabs.ElevenLabsClient", FakeElevenLabsClient)

    result = sync_elevenlabs_target(target_dir, api_key="***")

    fake = FakeElevenLabsClient.last_instance
    state = json.loads((target_dir / "sync-state.json").read_text(encoding="utf-8"))
    assert result.recreated_documents == 1
    assert fake is not None
    assert fake.deleted_documents == ["remote-old"]
    assert len(fake.created_documents) == 1
    assert state["documents"]["voice-of-warning-preface"]["remote_id"] == "doc-1"


def test_sync_elevenlabs_target_preserves_live_voice_when_not_explicitly_overridden(monkeypatch, tmp_path: Path) -> None:
    target_dir = make_target_dir(tmp_path)
    write_json(
        target_dir / "sync-state.json",
        {
            "documents": {},
            "agent": {
                "agent_id": "agent-live-1",
                "agent_name": "Parley's Ghost",
                "voice_id": "old-state-voice",
                "voice_name": "Old state voice",
            },
        },
    )
    FakeElevenLabsClient.remote_documents = []
    FakeElevenLabsClient.live_agent = {
        "agent_id": "agent-live-1",
        "conversation_config": {
            "tts": {
                "voice_id": "live-voice-123",
            }
        },
    }
    monkeypatch.setattr("agent_rag.elevenlabs.ElevenLabsClient", FakeElevenLabsClient)

    result = sync_elevenlabs_target(target_dir, api_key="***", voice_id=None, voice_name=None)

    fake = FakeElevenLabsClient.last_instance
    state = json.loads((target_dir / "sync-state.json").read_text(encoding="utf-8"))
    assert fake is not None
    assert fake.patched_agents[0][1]["conversation_config"]["tts"]["voice_id"] == "live-voice-123"
    assert state["agent"]["voice_id"] == "live-voice-123"
    assert result.voice_id == "live-voice-123"


def test_render_widget_html_includes_agent_id() -> None:
    html_text = render_widget_html(agent_id="agent-123")

    assert "agent-123" in html_text
    assert "@elevenlabs/convai-widget-embed" in html_text


# --- OPS-19: cursor pagination, path quoting, sync-state preservation, --rebuild ---------------------


def _paged_client(monkeypatch, pages: dict, calls: list):
    """Build an ElevenLabsClient whose HTTP transport is replaced by ``pages`` keyed by cursor."""
    from agent_rag.elevenlabs import ElevenLabsClient

    client = ElevenLabsClient("test-key")

    def fake_request(method, path, *, query=None, json_body=None):
        calls.append((method, path, dict(query or {})))
        return pages[(query or {}).get("cursor")]

    monkeypatch.setattr(client, "_request", fake_request)
    return client


def test_list_knowledge_base_documents_follows_next_cursor_across_pages(monkeypatch) -> None:
    calls: list = []
    pages = {
        None: {"documents": [{"id": f"d{i}"} for i in range(0, 100)], "has_more": True, "next_cursor": "c1"},
        "c1": {"documents": [{"id": f"d{i}"} for i in range(100, 122)], "has_more": False, "next_cursor": None},
    }
    client = _paged_client(monkeypatch, pages, calls)

    documents = client.list_knowledge_base_documents()

    assert [d["id"] for d in documents] == [f"d{i}" for i in range(122)]
    assert [c[2].get("cursor") for c in calls] == [None, "c1"]
    assert all(c[1] == "/v1/convai/knowledge-base" and c[2]["page_size"] == 100 for c in calls)


def test_list_agents_follows_next_cursor_across_pages(monkeypatch) -> None:
    calls: list = []
    pages = {
        None: {"agents": [{"agent_id": "a1", "name": "One"}], "has_more": True, "next_cursor": "c1"},
        "c1": {"agents": [{"agent_id": "a2", "name": "Parley's Ghost"}], "has_more": False},
    }
    client = _paged_client(monkeypatch, pages, calls)

    assert [a["agent_id"] for a in client.list_agents()] == ["a1", "a2"]
    assert client.find_agent_by_name("parley's ghost")["agent_id"] == "a2"


def test_pagination_rejects_repeated_cursor_and_missing_cursor(monkeypatch) -> None:
    import pytest

    from agent_rag.elevenlabs import ElevenLabsError

    looping = _paged_client(
        monkeypatch,
        {
            None: {"documents": [{"id": "a"}], "has_more": True, "next_cursor": "c1"},
            "c1": {"documents": [{"id": "b"}], "has_more": True, "next_cursor": "c1"},
        },
        [],
    )
    with pytest.raises(ElevenLabsError, match="repeated pagination cursor"):
        looping.list_knowledge_base_documents()

    missing = _paged_client(monkeypatch, {None: {"agents": [{"agent_id": "a"}], "has_more": True}}, [])
    with pytest.raises(ElevenLabsError, match="no next_cursor"):
        missing.list_agents()


def test_client_url_quotes_path_parameters(monkeypatch) -> None:
    from agent_rag.elevenlabs import ElevenLabsClient

    client = ElevenLabsClient("test-key")
    paths: list[str] = []
    monkeypatch.setattr(client, "_request", lambda method, path, **kw: paths.append(path) or {})

    client.delete_knowledge_base_document("doc/../x?y=1")
    client.patch_agent("agent id/1", {})
    client.get_agent("agent#1")
    client.simulate_conversation(agent_id="a/b", simulated_user_prompt="hi", criteria=[])

    assert paths == [
        "/v1/convai/knowledge-base/doc%2F..%2Fx%3Fy%3D1",
        "/v1/convai/agents/agent%20id%2F1",
        "/v1/convai/agents/agent%231",
        "/v1/convai/agents/a%2Fb/simulate-conversation",
    ]


def _write_records(target_dir: Path, records: list[dict]) -> None:
    (target_dir / "documents.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def test_sync_without_state_replaces_same_named_remote_doc_instead_of_masking_edits(monkeypatch, tmp_path: Path) -> None:
    """Regression: lost sync state + existing remote doc used to record the new hash without uploading."""
    target_dir = make_target_dir(tmp_path)
    FakeElevenLabsClient.remote_documents = [
        {"id": "remote-stale", "name": "parley-p-pratt/voice-of-warning-preface", "type": "text"}
    ]
    monkeypatch.setattr("agent_rag.elevenlabs.ElevenLabsClient", FakeElevenLabsClient)

    sync_elevenlabs_target(target_dir, api_key="test-key")

    fake = FakeElevenLabsClient.last_instance
    state = json.loads((target_dir / "sync-state.json").read_text(encoding="utf-8"))
    assert fake.deleted_documents == ["remote-stale"]
    assert len(fake.created_documents) == 1
    assert state["documents"]["voice-of-warning-preface"]["remote_id"] == "doc-1"


def test_incremental_sync_reuploads_edited_doc_and_deletes_removed_doc(monkeypatch, tmp_path: Path) -> None:
    target_dir = make_target_dir(tmp_path)
    second = {**SAMPLE_RECORD, "id": "second-doc", "title": "Second"}
    _write_records(target_dir, [SAMPLE_RECORD, second])
    FakeElevenLabsClient.remote_documents = []
    monkeypatch.setattr("agent_rag.elevenlabs.ElevenLabsClient", FakeElevenLabsClient)
    sync_elevenlabs_target(target_dir, api_key="test-key")
    state = json.loads((target_dir / "sync-state.json").read_text(encoding="utf-8"))
    FakeElevenLabsClient.remote_documents = [
        {"id": doc["remote_id"], "name": doc["name"], "type": "text"} for doc in state["documents"].values()
    ]

    edited = {**SAMPLE_RECORD, "text": SAMPLE_RECORD["text"] + " Edited."}
    _write_records(target_dir, [edited])
    result = sync_elevenlabs_target(target_dir, api_key="test-key")

    fake = FakeElevenLabsClient.last_instance
    assert result.recreated_documents == 1
    assert result.deleted_documents == 1
    assert sorted(fake.deleted_documents) == sorted(d["remote_id"] for d in state["documents"].values())
    assert len(fake.created_documents) == 1
    assert "Edited." in fake.created_documents[0]["text"]


def test_sync_elevenlabs_subject_rebuild_preserves_state_and_forces_remote_replacement(monkeypatch, tmp_path: Path) -> None:
    import agent_rag.elevenlabs as elevenlabs
    subject_dir = tmp_path / "subjects" / "parley-p-pratt"
    clean_dir = subject_dir / "clean" / "primary"
    clean_dir.mkdir(parents=True)
    (subject_dir / "profile.yaml").write_text(
        "id: parley-p-pratt\ndisplay_name: Parley P. Pratt\ncanonical_name: Parley Parker Pratt\nsummary: Apostle.\n",
        encoding="utf-8",
    )
    (subject_dir / "sources.yaml").write_text(
        "sources:\n"
        "  - id: voice-of-warning-1837\n    title: A Voice of Warning\n    author: Parley P. Pratt\n"
        "    source_type: primary\n    genre: treatise\n    url: https://example.org/vow\n    rights: public_domain\n",
        encoding="utf-8",
    )
    valid_document = (
        "---\ndocument_id: voice-of-warning-preface\nsource_id: voice-of-warning-1837\n"
        "work_title: A Voice of Warning\ndocument_title: Preface excerpt\nauthor: Parley P. Pratt\n"
        "source_type: primary\n---\nThe author has hundreds of people bearing witness to this work.\n"
    )
    doc_path = clean_dir / "voice-of-warning-preface.md"
    doc_path.write_text(valid_document, encoding="utf-8")
    monkeypatch.setattr("agent_rag.elevenlabs.ElevenLabsClient", FakeElevenLabsClient)

    # First sync populates state + widget.
    FakeElevenLabsClient.remote_documents = []
    first = elevenlabs.sync_elevenlabs_subject(subject_dir, api_key="test-key")
    state_path = first.state_path
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["agent"]["agent_id"] == "agent-test-1"
    kept_doc_id = state["documents"]["voice-of-warning-preface"]["remote_id"]

    # Corpus is edited; remote also holds a duplicate and a removed corpus doc, plus an unrelated doc.
    doc_path.write_text(valid_document.replace("hundreds of people", "thousands of people"), encoding="utf-8")
    FakeElevenLabsClient.remote_documents = [
        {"id": kept_doc_id, "name": "parley-p-pratt/voice-of-warning-preface", "type": "text"},
        {"id": "dup-1", "name": "parley-p-pratt/voice-of-warning-preface", "type": "text"},
        {"id": "gone-1", "name": "parley-p-pratt/removed-doc", "type": "text"},
        {"id": "other-1", "name": "someone-else/doc", "type": "text"},
    ]
    result = elevenlabs.sync_elevenlabs_subject(subject_dir, rebuild=True, api_key="test-key")

    fake = FakeElevenLabsClient.last_instance
    new_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert sorted(fake.deleted_documents) == sorted([kept_doc_id, "dup-1", "gone-1"])
    assert "other-1" not in fake.deleted_documents
    assert len(fake.created_documents) == 1
    assert "thousands of people" in fake.created_documents[0]["text"]
    assert result.created_documents == 1
    assert result.deleted_documents == 3
    # State (and thus the agent) survived the rebuild: the agent is patched, not duplicated.
    assert new_state["agent"]["agent_id"] == "agent-test-1"
    assert fake.created_agents == []
    assert fake.patched_agents and fake.patched_agents[0][0] == "agent-test-1"
    assert (state_path.parent / "widget.html").exists()


def _write_saved_state(target_dir: Path, documents: dict) -> None:
    (target_dir / "sync-state.json").write_text(json.dumps({"documents": documents}), encoding="utf-8")


def test_sync_missing_saved_remote_id_with_matching_hash_replaces_stale_same_named_doc(monkeypatch, tmp_path: Path) -> None:
    """A saved remote_id absent remotely must never adopt a same-named remote doc of unknown text."""
    target_dir = make_target_dir(tmp_path)
    _write_saved_state(
        target_dir,
        {
            "voice-of-warning-preface": {
                "remote_id": "gone-remote-id",
                "name": "parley-p-pratt/voice-of-warning-preface",
                "type": "text",
                "content_hash": document_content_hash(SAMPLE_RECORD),
            }
        },
    )
    FakeElevenLabsClient.remote_documents = [
        {"id": "remote-stale", "name": "parley-p-pratt/voice-of-warning-preface", "type": "text"}
    ]
    monkeypatch.setattr("agent_rag.elevenlabs.ElevenLabsClient", FakeElevenLabsClient)

    result = sync_elevenlabs_target(target_dir, api_key="test-key")

    fake = FakeElevenLabsClient.last_instance
    state = json.loads((target_dir / "sync-state.json").read_text(encoding="utf-8"))
    assert fake.deleted_documents == ["remote-stale"]
    assert len(fake.created_documents) == 1
    assert fake.created_documents[0]["text"] == build_knowledge_document_text(SAMPLE_RECORD)
    assert state["documents"]["voice-of-warning-preface"]["remote_id"] == "doc-1"
    assert result.created_documents == 1
    assert result.reused_documents == 0
    assert result.deleted_documents == 1


def test_sync_deletes_all_same_named_duplicates_and_counts_them(monkeypatch, tmp_path: Path) -> None:
    target_dir = make_target_dir(tmp_path)
    name = "parley-p-pratt/voice-of-warning-preface"
    FakeElevenLabsClient.remote_documents = [
        {"id": "dup-1", "name": name, "type": "text"},
        {"id": "dup-2", "name": name, "type": "text"},
        {"id": "dup-3", "name": name, "type": "text"},
        {"id": "other-1", "name": "someone-else/doc", "type": "text"},
    ]
    monkeypatch.setattr("agent_rag.elevenlabs.ElevenLabsClient", FakeElevenLabsClient)

    result = sync_elevenlabs_target(target_dir, api_key="test-key")

    fake = FakeElevenLabsClient.last_instance
    assert sorted(fake.deleted_documents) == ["dup-1", "dup-2", "dup-3"]
    assert len(fake.created_documents) == 1
    assert result.created_documents == 1
    assert result.deleted_documents == 3


def test_sync_dedupes_extra_same_named_docs_for_keep_and_recreate_without_rebuild(monkeypatch, tmp_path: Path) -> None:
    target_dir = make_target_dir(tmp_path)
    second = {**SAMPLE_RECORD, "id": "second-doc", "title": "Second"}
    _write_records(target_dir, [SAMPLE_RECORD, second])
    name_a = "parley-p-pratt/voice-of-warning-preface"
    name_b = "parley-p-pratt/second-doc"
    _write_saved_state(
        target_dir,
        {
            "voice-of-warning-preface": {
                "remote_id": "keep-a",
                "name": name_a,
                "type": "text",
                "content_hash": document_content_hash(SAMPLE_RECORD),
            },
            "second-doc": {
                "remote_id": "old-b",
                "name": name_b,
                "type": "text",
                "content_hash": "stale-hash",
            },
        },
    )
    FakeElevenLabsClient.remote_documents = [
        {"id": "dup-a1", "name": name_a, "type": "text"},
        {"id": "keep-a", "name": name_a, "type": "text"},
        {"id": "dup-a2", "name": name_a, "type": "text"},
        {"id": "old-b", "name": name_b, "type": "text"},
        {"id": "dup-b1", "name": name_b, "type": "text"},
    ]
    monkeypatch.setattr("agent_rag.elevenlabs.ElevenLabsClient", FakeElevenLabsClient)

    result = sync_elevenlabs_target(target_dir, api_key="test-key")

    fake = FakeElevenLabsClient.last_instance
    state = json.loads((target_dir / "sync-state.json").read_text(encoding="utf-8"))
    assert sorted(fake.deleted_documents) == ["dup-a1", "dup-a2", "dup-b1", "old-b"]
    assert "keep-a" not in fake.deleted_documents
    assert state["documents"]["voice-of-warning-preface"]["remote_id"] == "keep-a"
    assert result.reused_documents == 1
    assert result.recreated_documents == 1
    # Duplicates (3) are counted; the recreated document's own superseded remote copy is not.
    assert result.deleted_documents == 3
