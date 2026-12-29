"""Chat API stays behind the local token and owns per-user conversation state."""

from __future__ import annotations

import importlib.util
import os
import pwd
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

_COMMON = Path(__file__).resolve().parents[1]
_FILE_API_DIR = Path(__file__).resolve().parents[2] / "file_api"
_FILE_API_MAIN = _FILE_API_DIR / "main.py"
_NET = Path(__file__).resolve().parents[3] / "desktop" / "gnome" / "net.py"
if str(_COMMON) not in sys.path:
    sys.path.insert(0, str(_COMMON))

os.environ.setdefault("MARVINOS_ENFORCE_USER_ACCESS", "true")
os.environ.setdefault("INDEXER_DATA_DIR", "/tmp/marvinos-test-indexer")
os.environ.setdefault("INDEXER_CONFIG_DIR", "/tmp/marvinos-test-indexer/config")
os.environ.setdefault("INDEXER_LOGS_DIR", "/tmp/marvinos-test-indexer/logs")
os.environ.setdefault("PROMPTS_DIR", "/tmp/marvinos-test-indexer/prompts")
os.environ.setdefault("FSI_DB_PATH", "/tmp/marvinos-test-indexer/fsi.db")
Path(os.environ["INDEXER_CONFIG_DIR"]).mkdir(parents=True, exist_ok=True)
Path(os.environ["INDEXER_LOGS_DIR"]).mkdir(parents=True, exist_ok=True)
Path(os.environ["PROMPTS_DIR"]).mkdir(parents=True, exist_ok=True)

TOKEN = "chat-api-test-token"


def _load_file_api():
    inserted = False
    if str(_FILE_API_DIR) not in sys.path:
        sys.path.insert(0, str(_FILE_API_DIR))
        inserted = True
    try:
        spec = importlib.util.spec_from_file_location("marvinos_file_api_main_chat", _FILE_API_MAIN)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules["marvinos_file_api_main_chat"] = module
        spec.loader.exec_module(module)
        return module
    finally:
        if inserted:
            try:
                sys.path.remove(str(_FILE_API_DIR))
            except ValueError:
                pass


@pytest.fixture
def api(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    sessions = tmp_path / "chat-sessions"
    sessions.mkdir()
    monkeypatch.setenv("MARVINOS_CHAT_SESSIONS_DIR", str(sessions))
    file_api = sys.modules.get("marvinos_file_api_main_chat") or _load_file_api()
    monkeypatch.setattr(file_api, "_LOCAL_API_TOKEN", TOKEN)
    import chat_api

    chat_api.reset_chat_sessions_for_tests()
    monkeypatch.setattr(chat_api, "_chat_model_text", lambda *args, **kwargs: "")
    yield TestClient(file_api.app), file_api
    chat_api.reset_chat_sessions_for_tests()


def _user_headers(uid: int | None = None, name: str | None = None) -> dict[str, str]:
    me = pwd.getpwuid(os.getuid())
    return {
        "x-marvinos-token": TOKEN,
        "x-marvinos-uid": str(uid if uid is not None else me.pw_uid),
        "x-marvinos-user": name or me.pw_name,
    }


def test_chat_health_requires_token(api):
    client, _file_api = api
    assert client.get("/chat/health").status_code == 401


def test_chat_health_with_identity(api):
    client, _file_api = api
    resp = client.get("/chat/health", headers=_user_headers())
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_chat_session_round_trip(api):
    client, _file_api = api
    created = client.post("/chat/sessions", headers=_user_headers(), json={"mode": "both"})
    assert created.status_code == 200
    session_id = created.json()["id"]
    got = client.get(f"/chat/sessions/{session_id}", headers=_user_headers())
    assert got.status_code == 200
    assert got.json()["id"] == session_id
    cleared = client.post(f"/chat/sessions/{session_id}/clear", headers=_user_headers())
    assert cleared.status_code == 200
    deleted = client.delete(f"/chat/sessions/{session_id}", headers=_user_headers())
    assert deleted.status_code == 200
    missing = client.get(f"/chat/sessions/{session_id}", headers=_user_headers())
    assert missing.status_code == 404


def test_chat_session_is_private_to_user(api):
    client, _file_api = api
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    session_id = created.json()["id"]
    other = client.get(
        f"/chat/sessions/{session_id}",
        headers=_user_headers(uid=os.getuid() + 99991, name="nobody-chat-test"),
    )
    assert other.status_code in {401, 404}


@contextmanager
def _noop_hold():
    yield


def test_chat_prepare_and_ask_update_session(api, monkeypatch):
    client, file_api = api
    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    session_id = created.json()["id"]

    monkeypatch.setattr(
        file_api,
        "_prepare_ask",
        lambda req: SimpleNamespace(
            model_dump=lambda: {
                "action": "search",
                "question": req.question,
                "acknowledgment": "I'll look through your files.",
                "clarify_question": "",
                "retrieval_plan": {"query": req.question},
            }
        ),
    )
    monkeypatch.setattr(
        file_api,
        "_run_ask",
        lambda req: SimpleNamespace(
            model_dump=lambda: {
                "question": req.question,
                "mode": req.mode,
                "answer": "Acme invoices are in invoices.pdf.",
                "selected_paths": ["/tmp/invoices.pdf"],
                "results": [
                    {
                        "path": "/tmp/invoices.pdf",
                        "filename": "invoices.pdf",
                        "selected": True,
                    }
                ],
                "assembled_context": "invoice text",
                "local_intent": None,
            }
        ),
    )
    prep = client.post(
        f"/chat/sessions/{session_id}/prepare",
        headers=_user_headers(),
        json={"question": "Where are the Acme invoices?"},
    )
    assert prep.status_code == 200
    assert prep.json()["action"] == "search"
    asked = client.post(
        f"/chat/sessions/{session_id}/ask",
        headers=_user_headers(),
        json={"question": "Where are the Acme invoices?"},
    )
    assert asked.status_code == 200
    body = asked.json()
    assert "invoices.pdf" in body["answer"]
    assert body["session"]["history"][-1]["role"] == "assistant"
    assert body["sources"]
    stored = client.get(f"/chat/sessions/{session_id}", headers=_user_headers())
    assert stored.json()["reuse_paths"] == ["/tmp/invoices.pdf"]
    assert stored.json()["history"][-1]["sources"][0]["path"] == "/tmp/invoices.pdf"


def test_chat_sources_drop_irrelevant_peptide_pdf(api, monkeypatch):
    client, file_api = api
    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    session_id = created.json()["id"]
    pdf = "/tmp/ACSJonCBonus.pdf"
    harvard = "https://www.harvardhealth.org/medications-and-treatments/peptides"
    webmd = "https://www.webmd.com/a-to-z-guides/what-are-peptides"
    answer = (
        "### References:\n"
        "1. ACSJonCBonus.pdf\n"
        "   (This document does not contain specific information about peptides "
        "but mentions a person named Jon Cevera working on projects related to CRM, "
        "which is unrelated.)\n\n"
        "2. Peptides: What they are, potential benefits, and safety concerns - Harvard Health\n"
        "3. Peptides: Types, Uses, and Benefits – WebMD\n\n"
        "These sources collectively provide a basic understanding of peptides but "
        "do not offer detailed personal information about any specific individual related to the topic."
    )
    monkeypatch.setattr(
        file_api,
        "_run_ask",
        lambda req: SimpleNamespace(
            model_dump=lambda: {
                "question": req.question,
                "mode": "rag-web",
                "answer": answer,
                "selected_paths": [pdf, harvard, webmd],
                "results": [
                    {"path": pdf, "filename": "ACSJonCBonus.pdf", "selected": True},
                    {
                        "path": harvard,
                        "host_path": harvard,
                        "filename": "Peptides: What they are, potential benefits, and safety concerns - Harvard Health",
                        "selected": True,
                    },
                    {
                        "path": webmd,
                        "host_path": webmd,
                        "filename": "Peptides: Types, Uses, and Benefits - WebMD",
                        "selected": True,
                    },
                ],
                "assembled_context": (
                    "### Source: ACSJonCBonus.pdf\nPath: /tmp/ACSJonCBonus.pdf\nunrelated crm notes\n\n"
                    "Web source: Peptides: What they are, potential benefits, and safety concerns - Harvard Health\n"
                    f"URL: {harvard}\npeptides are short chains\n\n"
                    "Web source: Peptides: Types, Uses, and Benefits - WebMD\n"
                    f"URL: {webmd}\npeptides have uses\n"
                ),
                "local_intent": None,
            }
        ),
    )
    asked = client.post(
        f"/chat/sessions/{session_id}/ask",
        headers=_user_headers(),
        json={"question": "about peptides"},
    )
    assert asked.status_code == 200
    body = asked.json()
    paths = [row["path"] for row in body["sources"]]
    assert pdf not in paths
    assert harvard in paths
    assert webmd in paths
    stored = client.get(f"/chat/sessions/{session_id}", headers=_user_headers()).json()
    assert pdf not in stored["reuse_paths"]
    assert "ACSJonCBonus.pdf" not in stored["reuse_context"]
    assert "Harvard Health" in stored["reuse_context"]
    assert [row["path"] for row in stored["history"][-1]["sources"]] == paths
    follow = client.post(
        f"/chat/sessions/{session_id}/ask",
        headers=_user_headers(),
        json={"question": "and what are they made of?"},
    )
    assert follow.status_code == 200


def test_chat_ask_stream_updates_session(api, monkeypatch):
    client, file_api = api
    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    session_id = created.json()["id"]

    def _events(req):
        yield {"type": "status", "step": "answer", "label": "Composing"}
        yield {
            "type": "result",
            "data": {
                "question": req.question,
                "mode": "both",
                "answer": "Found it.",
                "selected_paths": [],
                "results": [],
                "assembled_context": "",
                "local_intent": "chat",
            },
        }

    monkeypatch.setattr(file_api, "_ask_events", _events)
    resp = client.post(
        f"/chat/sessions/{session_id}/ask/stream",
        headers=_user_headers(),
        json={"question": "Hi"},
    )
    assert resp.status_code == 200
    assert '"type": "result"' in resp.text
    stored = client.get(f"/chat/sessions/{session_id}", headers=_user_headers())
    assert stored.json()["history"][-1]["content"] == "Found it."


def test_chat_ask_works_without_gtk(api, monkeypatch):
    client, file_api = api
    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)
    monkeypatch.setattr(
        file_api,
        "_run_ask",
        lambda req: SimpleNamespace(
            model_dump=lambda: {
                "question": req.question,
                "mode": "both",
                "answer": "Hello.",
                "selected_paths": [],
                "results": [],
                "assembled_context": "",
                "local_intent": "chat",
            }
        ),
    )
    resp = client.post("/chat/ask", headers=_user_headers(), json={"question": "Hi"})
    assert resp.status_code == 200
    assert resp.json()["answer"] == "Hello."


def test_chat_launch_uses_desktop_agent(api, monkeypatch):
    client, file_api = api

    class _Resp:
        status_code = 200

        def json(self):
            return {"status": "launched", "command": "marvinos-chat"}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, json=None, headers=None):
            assert url.endswith("/launch-chat")
            assert json["uid"] == os.getuid()
            return _Resp()

    monkeypatch.setattr(file_api.httpx, "Client", _Client)
    resp = client.post(
        "/chat/launch",
        headers=_user_headers(),
        json={"question": "What failed?", "diagnose_unit": "marvinos-web.service"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "launched"


def test_desktop_client_chat_helpers(monkeypatch):
    spec = importlib.util.spec_from_file_location("marvinos_net_chat", _NET)
    assert spec and spec.loader
    net = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(net)
    client = net.Client(file_api_url="unix:///run/marvinos/file-api.sock")
    origin, path = client._origin_for("/file-api/chat/ask")
    assert path == "/chat/ask"
    assert hasattr(client, "chat_session_create")
    assert hasattr(client, "chat_session_list")
    assert hasattr(client, "chat_session_get")
    assert hasattr(client, "chat_session_delete")
    assert hasattr(client, "chat_launch")

    calls: list[tuple[str, str, object]] = []

    def _fake_request(self, method, path, json_body=None, **kwargs):
        calls.append((method, path, json_body))
        if path.endswith("/chat/sessions"):
            return {"id": "sess-1", "history": []}
        return {"ok": True}

    monkeypatch.setattr(net.Client, "request", _fake_request)
    created = client.chat_session_create(mode="auto", assistant_name="Marvin")
    assert created["id"] == "sess-1"
    assert calls[-1][0] == "POST"
    assert calls[-1][1] == "/file-api/chat/sessions"
    assert calls[-1][2]["mode"] == "auto"
    client.chat_search("Acme invoices", session_id="sess-1")
    assert calls[-1][1] == "/file-api/chat/search"
    assert calls[-1][2]["query"] == "Acme invoices"
    client.llm_chat([{"role": "user", "content": "hi"}])
    assert calls[-1][1] == "/file-api/llm/chat"
    assert calls[-1][2]["messages"][0]["content"] == "hi"
    client.chat_session_list()
    assert calls[-1][0] == "GET"
    assert calls[-1][1] == "/file-api/chat/sessions"
    client.chat_session_get("sess-1")
    assert calls[-1][1] == "/file-api/chat/sessions/sess-1"
    client.chat_session_delete("sess-1")
    assert calls[-1][0] == "DELETE"
    assert calls[-1][1] == "/file-api/chat/sessions/sess-1"
    client.chat_session_utterance("sess-1", "That's all, thanks.")
    assert calls[-1][0] == "POST"
    assert calls[-1][1] == "/file-api/chat/sessions/sess-1/utterance"
    assert calls[-1][2]["content"] == "That's all, thanks."


def test_chat_search_asks_to_narrow_enormous_hits(api, monkeypatch):
    client, file_api = api
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    session_id = created.json()["id"]

    def _search(**kwargs):
        return {
            "query": kwargs.get("q"),
            "mode": kwargs.get("mode") or "both",
            "results": [{"path": f"/tmp/hit-{i}.pdf", "filename": f"hit-{i}.pdf"} for i in range(12)],
            "selected_paths": [],
            "context": None,
            "candidate_count": 80,
            "match_count": 80,
        }

    monkeypatch.setattr(file_api, "search", _search)
    import chat_api
    import search_narrow

    monkeypatch.setattr(
        search_narrow,
        "narrow_search_question",
        lambda *args, **kwargs: "That's a lot of files. Which year or folder should I use?",
    )
    resp = client.post(
        "/chat/search",
        headers=_user_headers(),
        json={"query": "invoices", "session_id": session_id, "mode": "both"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["needs_narrowing"] is True
    assert body["results"] == []
    assert "Which year or folder" in body["narrow_question"]
    stored = client.get(f"/chat/sessions/{session_id}", headers=_user_headers())
    assert stored.json()["history"][-1]["content"].startswith("That's a lot of files")


def test_chat_session_list_and_persist(api, monkeypatch):
    client, file_api = api
    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    assert created.status_code == 200
    session_id = created.json()["id"]
    assert created.json()["title"] == "New conversation"

    monkeypatch.setattr(
        file_api,
        "_run_ask",
        lambda req: SimpleNamespace(
            model_dump=lambda: {
                "question": req.question,
                "mode": req.mode,
                "answer": "Acme invoices are in invoices.pdf.",
                "selected_paths": ["/tmp/invoices.pdf"],
                "results": [{"path": "/tmp/invoices.pdf", "filename": "invoices.pdf", "selected": True}],
                "assembled_context": "invoice text",
                "local_intent": None,
            }
        ),
    )
    asked = client.post(
        f"/chat/sessions/{session_id}/ask",
        headers=_user_headers(),
        json={"question": "Where are the Acme invoices?"},
    )
    assert asked.status_code == 200
    assert asked.json()["session"]["title"] == "Where are the Acme invoices?"
    assert len(asked.json()["session"]["history"]) == 2

    listed = client.get("/chat/sessions", headers=_user_headers())
    assert listed.status_code == 200
    rows = listed.json()["sessions"]
    assert rows[0]["id"] == session_id
    assert rows[0]["title"] == "Where are the Acme invoices?"

    other = client.get(
        "/chat/sessions",
        headers=_user_headers(uid=os.getuid() + 99991, name="nobody-chat-test"),
    )
    assert other.status_code in {200, 401, 404}
    if other.status_code == 200:
        assert other.json()["sessions"] == []

    import chat_api

    chat_api.reset_chat_sessions_for_tests()
    restored = client.get(f"/chat/sessions/{session_id}", headers=_user_headers())
    assert restored.status_code == 200
    assert restored.json()["history"][-1]["content"] == "Acme invoices are in invoices.pdf."
    listed_again = client.get("/chat/sessions", headers=_user_headers())
    assert listed_again.json()["sessions"][0]["id"] == session_id


def test_chat_session_keeps_full_transcript(api, monkeypatch):
    client, file_api = api
    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    session_id = created.json()["id"]
    seen_history: list[int] = []

    def _run(req):
        seen_history.append(len(req.history or []))
        return SimpleNamespace(
            model_dump=lambda: {
                "question": req.question,
                "mode": "both",
                "answer": f"Answer {req.question}",
                "selected_paths": [],
                "results": [],
                "assembled_context": "",
                "local_intent": "chat",
            }
        )

    monkeypatch.setattr(file_api, "_run_ask", _run)
    for i in range(10):
        resp = client.post(
            f"/chat/sessions/{session_id}/ask",
            headers=_user_headers(),
            json={"question": f"Question {i}"},
        )
        assert resp.status_code == 200
    stored = client.get(f"/chat/sessions/{session_id}", headers=_user_headers())
    assert len(stored.json()["history"]) == 20
    assert max(seen_history) <= 16
    assert seen_history[-1] == 16
    closer = client.post(
        f"/chat/sessions/{session_id}/utterance",
        headers=_user_headers(),
        json={"content": "That's all, thanks."},
    )
    assert closer.status_code == 200
    history = closer.json()["history"]
    assert history[-1] == {"role": "user", "content": "That's all, thanks."}
    again = client.get(f"/chat/sessions/{session_id}", headers=_user_headers())
    assert again.json()["history"][-1]["content"] == "That's all, thanks."


def test_parse_session_title_and_resume_replies():
    import chat_api

    assert chat_api.parse_session_title_reply('{"title": "Acme invoices"}') == "Acme invoices"
    assert chat_api.parse_session_title_reply({"title": "Drive health notes"}) == "Drive health notes"
    assert chat_api.parse_resume_reply('{"fresh": false, "session_id": "abc"}') == {
        "fresh": False,
        "session_id": "abc",
    }
    assert chat_api.parse_resume_reply('{"fresh": true, "session_id": "abc"}')["fresh"] is True
    assert chat_api.parse_resume_reply("")["fresh"] is True


def test_chat_session_title_uses_model_name(api, monkeypatch):
    client, file_api = api
    import chat_api

    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)
    monkeypatch.setattr(
        chat_api,
        "_chat_model_text",
        lambda *args, **kwargs: '{"title": "Acme invoice lookup"}',
    )
    monkeypatch.setattr(
        file_api,
        "_run_ask",
        lambda req: SimpleNamespace(
            model_dump=lambda: {
                "question": req.question,
                "mode": "both",
                "answer": "They are in invoices.pdf.",
                "selected_paths": [],
                "results": [],
                "assembled_context": "",
                "local_intent": "chat",
            }
        ),
    )
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    session_id = created.json()["id"]
    asked = client.post(
        f"/chat/sessions/{session_id}/ask",
        headers=_user_headers(),
        json={"question": "Where are the Acme invoices?"},
    )
    assert asked.status_code == 200
    assert asked.json()["session"]["title"] == "Acme invoice lookup"


def test_chat_resumes_matching_prior_session(api, monkeypatch):
    client, file_api = api
    import json
    import chat_api

    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)
    monkeypatch.setattr(
        file_api,
        "_run_ask",
        lambda req: SimpleNamespace(
            model_dump=lambda: {
                "question": req.question,
                "mode": "both",
                "answer": f"Answer for {req.question}",
                "selected_paths": [],
                "results": [],
                "assembled_context": "",
                "local_intent": "chat",
            }
        ),
    )
    first = client.post("/chat/sessions", headers=_user_headers(), json={})
    first_id = first.json()["id"]
    asked = client.post(
        f"/chat/sessions/{first_id}/ask",
        headers=_user_headers(),
        json={"question": "Where are the Acme invoices?"},
    )
    assert asked.status_code == 200

    def _model(messages, **kwargs):
        user = str((messages or [{}])[-1].get("content") or "")
        if "past_conversations" in user:
            catalog = json.loads(user)
            match = catalog["past_conversations"][0]["id"]
            return json.dumps({"fresh": False, "session_id": match})
        return '{"title": "Acme invoices"}'

    monkeypatch.setattr(chat_api, "_chat_model_text", _model)
    second = client.post("/chat/sessions", headers=_user_headers(), json={})
    second_id = second.json()["id"]
    resumed = client.post(
        f"/chat/sessions/{second_id}/ask",
        headers=_user_headers(),
        json={"question": "Did we already find those Acme invoices?"},
    )
    assert resumed.status_code == 200
    assert resumed.json()["session_id"] == first_id
    assert resumed.json()["session"]["history"][0]["content"] == "Where are the Acme invoices?"
    missing = client.get(f"/chat/sessions/{second_id}", headers=_user_headers())
    assert missing.status_code == 404


def test_chat_resume_can_start_fresh(api, monkeypatch):
    client, file_api = api
    import chat_api

    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)
    monkeypatch.setattr(
        file_api,
        "_run_ask",
        lambda req: SimpleNamespace(
            model_dump=lambda: {
                "question": req.question,
                "mode": "both",
                "answer": f"Answer for {req.question}",
                "selected_paths": [],
                "results": [],
                "assembled_context": "",
                "local_intent": "chat",
            }
        ),
    )
    first = client.post("/chat/sessions", headers=_user_headers(), json={})
    first_id = first.json()["id"]
    client.post(
        f"/chat/sessions/{first_id}/ask",
        headers=_user_headers(),
        json={"question": "Where are the Acme invoices?"},
    )
    monkeypatch.setattr(
        chat_api,
        "_chat_model_text",
        lambda *args, **kwargs: '{"fresh": true, "session_id": null}',
    )
    second = client.post("/chat/sessions", headers=_user_headers(), json={})
    second_id = second.json()["id"]
    asked = client.post(
        f"/chat/sessions/{second_id}/ask",
        headers=_user_headers(),
        json={"question": "Start a new conversation about the weather."},
    )
    assert asked.status_code == 200
    assert asked.json()["session_id"] == second_id
    stored = client.get(f"/chat/sessions/{first_id}", headers=_user_headers())
    assert stored.json()["history"][0]["content"] == "Where are the Acme invoices?"


def test_results_intent_detects_all_files_and_results_folder():
    import chat_api

    assert chat_api.results_intent("Show me all the files from that search") == "show_all"
    assert chat_api.results_intent("see all the results") == "show_all"
    assert chat_api.results_intent("override the ranker") == "show_all"
    assert chat_api.results_intent("open the results folder") == "show_results"
    assert chat_api.results_intent("Where are the Acme invoices?") is None
    tree_folder = (
        "Can you open up a folder that has all the pictures of trees "
        "that are on my file system?"
    )
    assert chat_api.results_intent(tree_folder) == "show_all"
    assert chat_api.results_intent("all the files that contain pictures of trees.") == "show_all"
    assert chat_api.results_intent("Can you show me pictures of trees?") == "show_results"
    assert chat_api.leftover_results_query("show me all the files") == ""
    assert chat_api.leftover_results_query(tree_folder) == "pictures trees"
    assert chat_api.leftover_results_query(
        "Hey, can you show me pictures of trees from the file system here that's local?"
    ) == "pictures trees"
    assert chat_api.leftover_results_query(
        "all the files that contain pictures of trees."
    ) == "pictures trees"


def test_chat_search_show_all_skips_narrowing_and_ranker(api, monkeypatch):
    client, file_api = api
    seen: dict[str, object] = {}

    def _search(**kwargs):
        seen.update(kwargs)
        return {
            "query": kwargs.get("q"),
            "mode": kwargs.get("mode") or "both",
            "results": [{"path": f"/tmp/hit-{i}.pdf", "filename": f"hit-{i}.pdf"} for i in range(12)],
            "selected_paths": [],
            "context": None,
            "candidate_count": 80,
            "match_count": 80,
        }

    monkeypatch.setattr(file_api, "search", _search)
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    session_id = created.json()["id"]
    resp = client.post(
        "/chat/search",
        headers=_user_headers(),
        json={
            "query": "invoices",
            "session_id": session_id,
            "mode": "both",
            "show_all": True,
            "limit": 25,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("needs_narrowing") is not True
    assert len(body["results"]) == 12
    assert seen["rank"] is False
    assert int(seen["limit"]) >= 80
    stored = client.get(f"/chat/sessions/{session_id}", headers=_user_headers())
    assert stored.json()["last_search"]["query"] == "invoices"


def test_chat_ask_show_all_returns_every_hit(api, monkeypatch):
    client, file_api = api
    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)

    ranks: list[bool] = []

    def _search(**kwargs):
        ranks.append(bool(kwargs.get("rank")))
        return {
            "query": kwargs.get("q"),
            "mode": "both",
            "results": [
                {"path": "/tmp/a.pdf", "filename": "a.pdf"},
                {"path": "/tmp/b.pdf", "filename": "b.pdf"},
            ],
            "selected_paths": ["/tmp/a.pdf"],
            "candidate_count": 2,
            "match_count": 2,
        }

    monkeypatch.setattr(file_api, "search", _search)
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    session_id = created.json()["id"]
    client.post(
        "/chat/search",
        headers=_user_headers(),
        json={"query": "Acme invoices", "session_id": session_id, "mode": "both", "narrow": False},
    )
    asked = client.post(
        f"/chat/sessions/{session_id}/ask",
        headers=_user_headers(),
        json={"question": "Show me all the files"},
    )
    assert asked.status_code == 200
    body = asked.json()
    assert body["local_intent"] == "show_all"
    assert body["retrieval_query"] == "Acme invoices"
    assert [row["path"] for row in body["results"]] == ["/tmp/a.pdf", "/tmp/b.pdf"]
    assert body["sources"] == []
    assert ranks[-1] is False


def test_chat_ask_opens_folder_of_all_tree_pictures(api, monkeypatch):
    client, file_api = api
    monkeypatch.setattr(file_api, "_interactive_gpu_hold", _noop_hold)
    seen: dict[str, object] = {}

    def _search(**kwargs):
        seen.update(kwargs)
        return {
            "query": kwargs.get("q"),
            "mode": "both",
            "results": [
                {"path": "/tmp/tree-a.jpg", "filename": "tree-a.jpg"},
                {"path": "/tmp/tree-b.jpg", "filename": "tree-b.jpg"},
            ],
            "selected_paths": [],
            "candidate_count": 2,
            "match_count": 2,
        }

    monkeypatch.setattr(file_api, "search", _search)
    created = client.post("/chat/sessions", headers=_user_headers(), json={})
    session_id = created.json()["id"]
    asked = client.post(
        f"/chat/sessions/{session_id}/ask",
        headers=_user_headers(),
        json={
            "question": (
                "Can you open up a folder that has all the pictures of trees "
                "that are on my file system?"
            )
        },
    )
    assert asked.status_code == 200
    body = asked.json()
    assert body["local_intent"] == "show_all"
    assert body["retrieval_query"] == "pictures trees"
    assert [row["path"] for row in body["results"]] == ["/tmp/tree-a.jpg", "/tmp/tree-b.jpg"]
    assert seen["q"] == "pictures trees"
    assert seen["rank"] is False
