"""Deep thinking swaps Ollama for Magnitude per conversation and always restores."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_COMMON = Path(__file__).resolve().parents[1]
_FILE_API = Path(__file__).resolve().parents[2] / "file_api"
for _p in (_COMMON, _FILE_API):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pydantic import BaseModel, PrivateAttr  # noqa: E402

import chat_api  # noqa: E402
import chat_models  # noqa: E402
import deep_fleet  # noqa: E402
import deep_models  # noqa: E402
import deep_thinking as dt  # noqa: E402
from marvinos_common import gpu_park, gpu_session  # noqa: E402

MODEL = {"id": "hf:unsloth/Qwen3.5-9B-GGUF/Qwen3.5-9B-UD-Q8_K_XL.gguf", "name": "qwen3.5-9b",
         "label": "Qwen3.5 9B", "size": 13_000_000_000, "efforts": ["none", "high"], "fits": True}


class _Ask(BaseModel):
    question: str
    mode: str = "auto"
    diagnose_unit: str | None = None
    limit: int = 12
    reuse_paths: list = []
    reuse_context: str = ""
    history: list = []
    search_again: bool = False
    assistant_name: str | None = None
    speaker_name: str | None = None
    scope: str = "local"
    restrict_path: str | None = None
    retrieval_plan: dict | None = None
    _defer_answer: bool = PrivateAttr(default=False)
    _answer_model: str = PrivateAttr(default="")


class _FakeMagnitude:
    def __init__(self, fail: bool = False):
        self.calls: list[str] = []
        self.fail = fail
        self.home = Path("/tmp")

    def gpu_uuids(self):
        return set()

    def ensure(self):
        self.calls.append("ensure")

    def rows(self):
        return [{"modelId": MODEL["id"], "servingState": {"capabilities": {"reasoning": {"efforts": ["none", "high"]}}}}]

    def load(self, model_id):
        self.calls.append("load")

    def residency(self, model_id):
        return {"_tag": "Ready"}

    def query(self, model_id, messages, effort):
        self.calls.append(f"query:{effort}")
        if self.fail:
            raise RuntimeError("boom")
        return "deep answer"

    def serving(self):
        return True

    def stop(self):
        self.calls.append("stop")


class DeepThinkingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = mock.patch.dict(os.environ, {
            "MARVINOS_CHAT_SESSIONS_DIR": f"{self.tmp.name}/sessions",
            "MARVINOS_GPU_SESSION_PATH": f"{self.tmp.name}/gpu.json",
            "MARVINOS_DEEP_THINKING_FLEET": "0",
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        chat_api.reset_chat_sessions_for_tests()
        self.addCleanup(chat_api.reset_chat_sessions_for_tests)
        self.mag = _FakeMagnitude()
        self.resident = {"http://127.0.0.1:11434": ["qwen2.5:7b", "qwen2.5:1.5b", "qwen3-vl:4b"]}
        self.log: list[str] = []

        def unload(url, model):
            self.log.append(f"unload {model}")
            self.assertTrue(gpu_session.blocks_current_request() or gpu_park.parked_for(url) is not None)
            self.resident[url].remove(model)

        def reload(url, model):
            self.log.append(f"reload {model}")
            self.resident[url].append(model)

        patches = [
            mock.patch.object(dt, "available_models", lambda uid=None: [dict(MODEL)]),
            mock.patch.object(dt, "preflight", lambda model, uid: (self.mag, dt.resolve_model(model, [dict(MODEL)]))),
            mock.patch.object(dt, "local_ollama_urls", lambda gpus: list(self.resident)),
            mock.patch.object(dt, "resident_models", lambda url: list(self.resident[url])),
            mock.patch.object(dt, "installed_models", lambda url: None),
            mock.patch.object(dt, "unload_model", unload),
            mock.patch.object(dt, "reload_model", reload),
            mock.patch.object(dt, "usual_models", lambda urls: {u: ["qwen3-vl:4b", "qwen2.5:1.5b", "qwen2.5:7b"] for u in urls}),
            mock.patch.object(dt, "settle_vram", lambda gpus, timeout=0: None),
            mock.patch.object(dt, "_cache_models", lambda mag, rows: None),
            mock.patch.object(dt, "ACTIVE_PATH", Path(self.tmp.name) / "active"),
            mock.patch.object(deep_models, "LIST_PATH", Path(self.tmp.name) / "list.json"),
            mock.patch.object(deep_models, "vram_bytes", lambda: 24 * deep_models.GIB),
            mock.patch.object(deep_models, "supported", lambda: False),
            mock.patch.object(chat_api, "_chat_model_text", lambda *a, **k: ""),
            mock.patch.object(chat_api, "_require_user", lambda: SimpleNamespace(uid=1000)),
            mock.patch.object(chat_models, "chat_models", lambda: (
                [{"name": "qwen2.5:7b"}, {"name": "llama3.1:8b"}], "qwen2.5:7b")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.asked: list[_Ask] = []

        def ask_events(req):
            self.asked.append(req)
            yield {"type": "status", "step": "search", "label": "Searching files…"}
            yield {"type": "result", "data": {
                "question": req.question, "mode": "both",
                "answer": "" if req._defer_answer else "small answer",
                "selected_paths": ["/a.txt"], "results": [{"path": "/a.txt", "filename": "a.txt"}],
                "assembled_context": "### Source: a.txt\nfacts",
            }}

        def run_ask(req):
            return list(ask_events(req))[-1]["data"]

        app = FastAPI()
        chat_api.register_chat_routes(
            app, AskRequest=_Ask,
            prepare_ask=lambda req: {"action": "search", "question": req.question, "acknowledgment": "ok"},
            run_ask=run_ask, ask_events=ask_events, interactive_hold=nullcontext,
            search_files=lambda **k: {}, launch_chat=lambda p: {},
        )
        self.client = TestClient(app)
        self.sid = self.client.post("/chat/sessions", json={}).json()["id"]

    def _enable(self):
        resp = self.client.post(f"/chat/sessions/{self.sid}/tools", json={"deep_thinking": True})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _stream(self, question):
        resp = self.client.post(f"/chat/sessions/{self.sid}/ask/stream", json={"question": question, "resume_prior": False})
        return [json.loads(line) for line in resp.text.splitlines() if line.strip()]

    def test_tool_is_per_conversation(self):
        self.assertEqual(self.client.get(f"/chat/tools?session_id={self.sid}").json()["tools"], [])
        resp = self.client.post(f"/chat/sessions/{self.sid}/deep-thinking", json={"prompt": "hi there"})
        self.assertEqual(resp.status_code, 400)
        on = self._enable()
        self.assertEqual(on["notifications"][0]["method"], "notifications/tools/list_changed")
        listed = self.client.post(f"/chat/mcp?session_id={self.sid}", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()
        self.assertEqual(listed["result"]["tools"][0]["name"], "deep_thinking")
        cleared = self.client.post(f"/chat/sessions/{self.sid}/clear").json()
        self.assertFalse(cleared["deep_thinking"])

    def test_mcp_call_runs_handoff_and_restores(self):
        self._enable()
        body = self.client.post("/chat/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "deep_thinking", "arguments": {"prompt": "Why?", "session_id": self.sid, "reasoning_effort": "medium"}}}).json()
        result = body["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["answer"], "deep answer")
        self.assertEqual(self.mag.calls, ["ensure", "load", "query:high", "stop"])
        self.assertEqual(sorted(self.resident["http://127.0.0.1:11434"]), ["qwen2.5:1.5b", "qwen2.5:7b", "qwen3-vl:4b"])
        self.assertFalse(gpu_session.active())
        bad = self.client.post("/chat/mcp", json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "x"}}).json()
        self.assertEqual(bad["error"]["code"], -32602)

    def test_failure_restores_and_reports(self):
        self._enable()
        self.mag.fail = True
        resp = self.client.post(f"/chat/sessions/{self.sid}/deep-thinking", json={"prompt": "Why is this?"})
        self.assertEqual(resp.status_code, 502)
        self.assertIn("stop", self.mag.calls)
        self.assertEqual(len(self.resident["http://127.0.0.1:11434"]), 3)
        self.assertFalse(gpu_session.active())

    def test_borrowed_lease_is_kept(self):
        held = gpu_session.acquire(owner="chat", uid=1000)
        out = dt.run_handoff([{"role": "user", "content": "x"}], uid=1000, lease=held["lease_id"])
        self.assertTrue(out["restored"])
        current = gpu_session.read_session()
        self.assertEqual(current["lease_id"], held["lease_id"])
        self.assertFalse(current.get("exclusive"))
        with self.assertRaises(dt.DeepThinkingError) as ctx:
            dt.run_handoff([{"role": "user", "content": "x"}], uid=1000, lease="")
        self.assertEqual(ctx.exception.status, 429)

    def test_enabled_turn_uses_context(self):
        self._enable()
        prep = self.client.post(f"/chat/sessions/{self.sid}/prepare", json={"question": "Explain the tax rules in my notes"}).json()
        self.assertTrue(prep["deep_thinking"])
        self.assertEqual(prep["acknowledgment"], dt.STATUS_START)
        events = self._stream("Explain the tax rules in my notes")
        self.assertEqual(events[0]["type"], "tool_call")
        labels = [e.get("label") for e in events if e.get("tool")]
        self.assertEqual(labels, [dt.STATUS_START, dt.STATUS_UNLOAD, dt.STATUS_LOAD, dt.STATUS_THINK, dt.STATUS_RESTORE])
        data = events[-1]["data"]
        self.assertEqual(data["answer"], "deep answer")
        self.assertTrue(self.asked[-1]._defer_answer)
        self.assertEqual(data["session"]["history"][-1]["engine"], "magnitude")

    def test_explicit_request_asks_for_confirmation(self):
        q = "Use deep thinking to explain why the sky is blue"
        prep = self.client.post(f"/chat/sessions/{self.sid}/prepare", json={"question": q, "resume_prior": False}).json()
        self.assertEqual(prep["action"], "clarify")
        self.assertTrue(prep["tool_call"]["confirm"])
        self.assertEqual(self.mag.calls, [])
        prep = self.client.post(f"/chat/sessions/{self.sid}/prepare", json={"question": "yes"}).json()
        self.assertTrue(prep["deep_thinking"])
        data = self._stream("yes")[-1]["data"]
        self.assertEqual(data["answer"], "deep answer")
        self.assertEqual([t["content"] for t in data["session"]["history"]], ["explain why the sky is blue", "deep answer"])

    def test_declined_confirmation_uses_resident_model(self):
        q = "Use deep thinking to explain why the sky is blue"
        self.client.post(f"/chat/sessions/{self.sid}/prepare", json={"question": q, "resume_prior": False})
        self.client.post(f"/chat/sessions/{self.sid}/prepare", json={"question": "no"})
        data = self._stream("no")[-1]["data"]
        self.assertEqual(data["answer"], "small answer")
        self.assertEqual(self.asked[-1].question, "explain why the sky is blue")
        self.assertFalse(data["session"]["deep_thinking"])

    def test_ordinary_turn_is_untouched(self):
        data = self._stream("Where is my resume?")[-1]["data"]
        self.assertEqual(data["answer"], "small answer")
        self.assertEqual(self.mag.calls, [])

    def test_chosen_chat_model_answers(self):
        tools = self.client.get(f"/chat/tools?session_id={self.sid}").json()
        self.assertEqual(tools["chat_model"], "qwen2.5:7b")
        url = f"/chat/sessions/{self.sid}/model"
        self.assertEqual(self.client.post(url, json={"model": "qwen3-vl:4b"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"model": "llama3.1:8b"}).json()["chat_model"], "llama3.1:8b")
        data = self._stream("Where is my resume?")[-1]["data"]
        self.assertEqual(self.asked[-1]._answer_model, "llama3.1:8b")
        self.assertEqual(data["session"]["chat_model"], "llama3.1:8b")
        self._enable()
        self._stream("And where did I work?")
        self.assertTrue(self.asked[-1]._defer_answer)
        self.assertEqual(self.asked[-1].reuse_context, "")
        self.assertEqual(self.asked[-1].reuse_paths, [])
        self._stream("Explain the career history in my resume")
        self.assertTrue(self.asked[-1].reuse_context)
        self.client.post(f"/chat/sessions/{self.sid}/tools", json={"deep_thinking": False})
        self._stream("Anything more?")
        self.assertEqual(self.asked[-1].reuse_context, "")
        self.assertEqual(self.asked[-1]._answer_model, "llama3.1:8b")

    def test_chat_models_skip_rag_and_vision(self):
        roles = {"chat": "qwen2.5:7b", "summary": "qwen2.5:1.5b", "ranking": "qwen2.5:1.5b",
                 "rag": "qwen3-embedding:0.6b", "vision": "gemma3:4b"}
        for name in ("qwen2.5:1.5b", "qwen3-embedding:0.6b", "gemma3:4b", "all-minilm:22m",
                     "qwen3-vl:4b", "llava:7b", "nomic-embed-text", "bge-m3"):
            self.assertFalse(chat_models.is_chat_model(name, roles=roles), name)
        self.assertFalse(chat_models.is_chat_model("custom:1b", roles=roles, capabilities=["embedding"]))
        for name in ("qwen2.5:7b", "llama3.1:8b", "deepseek-coder:6.7b", "mistral:7b"):
            self.assertTrue(chat_models.is_chat_model(name, roles=roles, capabilities=["completion"]), name)

    def test_deep_context_is_wider_and_can_shrink(self):
        messages = dt.build_messages("Why?", context="x" * 100_000)
        self.assertGreater(len(messages[-1]["content"]), 70_000)
        seen = []

        def query(_id, msgs, _effort):
            seen.append(len(msgs[-1]["content"]))
            if len(seen) == 1:
                raise RuntimeError("Magnitude HTTP 400: prompt exceeds context length")
            return "ok"

        self.assertEqual(dt.query_fitting(SimpleNamespace(query=query), "m", messages, None), "ok")
        self.assertLess(seen[1], seen[0])

    def _peer(self, **over):
        peer = {"base": "https://peer:8443", "url": "https://peer:8443/peer/ollama", "name": "peer",
                "load": 0.1, "models": ["qwen2.5:7b", "qwen2.5:1.5b", "emb:1b"], "busy": False,
                "parked": False, "text_free": True, "vram_mib": 12000, "deep_models": [],
                "deep_busy": False, "deep_warm": ""}
        peer.update(over)
        return peer

    def _fleet(self, rows):
        roles = {"chat": "qwen2.5:7b", "ranking": "qwen2.5:1.5b", "rag": "emb:1b"}
        for p in (mock.patch.object(deep_fleet, "peers", lambda fresh=False: rows),
                  mock.patch("marvinos_common.model_roles.current_role_models", lambda *a: roles)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(dt._release_hold)

    def test_peer_offload_keeps_large_model_loaded(self):
        self._fleet([self._peer()])
        msgs = [{"role": "user", "content": "x"}]
        first = dt.run_fleet(msgs, uid=1000)
        self.assertTrue(first["held"])
        state = gpu_park.parked_for("http://127.0.0.1:11434")
        self.assertEqual(gpu_park.offload_targets(state, "qwen2.5:7b"), ["https://peer:8443/peer/ollama"])
        self.assertFalse(gpu_session.active())
        second = dt.run_fleet(msgs, uid=1000)
        self.assertTrue(second["held"])
        self.assertEqual(self.mag.calls.count("load"), 1)
        self.assertNotIn("stop", self.mag.calls)
        gpu_park.request_release("test")
        self.assertTrue(gpu_park.wait_cleared("http://127.0.0.1:11434", 5))
        self.assertIn("stop", self.mag.calls)
        self.assertEqual(len(self.resident["http://127.0.0.1:11434"]), 3)

    def test_busy_peer_keeps_local_swap(self):
        self._fleet([self._peer(load=0.9)])
        out = dt.run_fleet([{"role": "user", "content": "x"}], uid=1000)
        self.assertNotIn("held", out)
        self.assertIn("stop", self.mag.calls)
        self.assertIsNone(gpu_park.read())

    def test_warm_peer_runs_deep_thinking(self):
        self._fleet([self._peer(deep_models=[dict(MODEL)], deep_warm=MODEL["id"])])
        with mock.patch.object(deep_fleet, "run_remote", lambda p, m, e, s: {"answer": "far", "host": p["name"]}):
            out = dt.run_fleet([{"role": "user", "content": "x"}], uid=1000)
        self.assertEqual(out["host"], "peer")
        self.assertEqual(self.mag.calls, [])

    def _rec(self, model_id, gib, residency="Streamed"):
        return {"rungs": [model_id], "model": {
            "modelId": model_id, "storageBytes": int(gib * deep_models.GIB),
            "presentation": {"displayName": model_id, "variantLabel": "Q4"},
            "servingState": {"_tag": "Assessed", "assessment": {"_tag": "Fits", "residency": {
                "_tag": residency, "performance": {"samples": [{"estimatedTokensPerSecond": 20}]}}}}}}

    def test_deep_catalog_lists_only_models_larger_than_the_gpu(self):
        vram = 24 * deep_models.GIB
        self.assertIsNone(deep_models.candidate(self._rec("small", 8, "Resident"), vram))
        big = deep_models.candidate(self._rec("big", 60), vram)
        self.assertEqual(big["label"], "big Q4")
        self.assertEqual(big["tokens_per_second"], 20)
        self.assertIsNone(deep_models.candidate(self._rec("edge", 23, "Resident"), vram))
        self.assertIsNotNone(deep_models.candidate(self._rec("edge", 23, "Streamed"), vram))

    def test_deep_install_downloads_and_saves_list(self):
        have: dict[str, dict] = {}
        pulled: list[str] = []
        recs = [self._rec("hf:a/b/big.gguf", 60), self._rec("hf:a/b/huge.gguf", 90), self._rec("hf:a/b/s.gguf", 4, "Resident")]

        def pull(mag, model_id, item):
            pulled.append(model_id)
            have[model_id] = {"id": model_id, "name": model_id, "label": model_id, "size": 60 * deep_models.GIB,
                              "fits": True, "residency": "Streamed"}

        mag = SimpleNamespace(root=Path(self.tmp.name))
        with mock.patch.object(deep_models, "supported", lambda: True), \
                mock.patch.object(deep_models, "engine_installed", lambda: True), \
                mock.patch.object(deep_models, "_magnitude", lambda uid=None: mag), \
                mock.patch.object(deep_models, "_installed", lambda m: dict(have)), \
                mock.patch.object(deep_models, "_recommendations", lambda m: recs), \
                mock.patch.object(deep_models, "_catalog", (0.0, [])), \
                mock.patch.object(deep_models, "_pull", pull), \
                mock.patch.object(deep_models.shutil, "disk_usage", lambda p: SimpleNamespace(free=0)):
            self.assertTrue(self.client.get("/chat/tools").json()["deep_setup"]["needed"])
            data = self.client.get("/chat/deep-thinking/catalog").json()
            self.assertEqual([r["name"] for r in data["models"]], ["hf:a/b/big.gguf", "hf:a/b/huge.gguf"])
            self.assertEqual(self.client.post("/ops/deep-thinking/models", json={"models": ["hf:a/b/s.gguf"]}).status_code, 400)
            resp = self.client.post("/ops/deep-thinking/models", json={"models": ["hf:a/b/huge.gguf", "hf:a/b/big.gguf"]})
            self.assertEqual(resp.status_code, 200, resp.text)
            for _ in range(100):
                job = self.client.get("/chat/deep-thinking/install").json()
                if job["state"] != "running":
                    break
                time.sleep(0.02)
            self.assertEqual(job["state"], "done")
            self.assertEqual(pulled, ["hf:a/b/huge.gguf", "hf:a/b/big.gguf"])
            self.assertEqual(dt.default_model([have[n] for n in deep_models.chosen()]), "hf:a/b/huge.gguf")
            self.assertFalse(self.client.get("/chat/tools").json()["deep_setup"]["needed"])

    def test_model_settings_split_standard_and_deepthink(self):
        import models_api

        gib = deep_models.GIB
        deep = [{"id": "hf:a/b/big.gguf", "name": "big", "label": "Big", "size": 60 * gib},
                {"id": "hf:a/b/huge.gguf", "name": "huge", "label": "Huge", "size": 90 * gib}]
        app = FastAPI()
        models_api.register_model_routes(app, repo=None)
        client = TestClient(app)
        with mock.patch.object(models_api, "_catalog", lambda: [{"name": "qwen2.5:7b", "size": 4 * gib},
                                                                 {"name": "llama:70b", "size": 40 * gib}]), \
                mock.patch.object(models_api, "_fleet_members", lambda: []), \
                mock.patch.object(models_api, "public_roles", lambda: []), \
                mock.patch.object(deep_models, "supported", lambda: True), \
                mock.patch.object(deep_models, "engine_installed", lambda: True), \
                mock.patch.object(dt, "fleet_models", lambda uid=None: deep):
            data = client.get("/ops/models").json()
            self.assertNotIn("too_large", data["models"][0])
            self.assertTrue(data["models"][1]["too_large"])
            self.assertEqual([m["id"] for m in data["deepthink"]["models"]], [d["id"] for d in deep])
            self.assertEqual(client.post("/ops/models/deepthink-default", json={"model": "nope"}).status_code, 400)
            saved = client.post("/ops/models/deepthink-default", json={"model": "hf:a/b/huge.gguf"}).json()
            self.assertEqual(saved["default"], "hf:a/b/huge.gguf")
            self.assertFalse(deep_models.configured())
            deep_models._save([d["id"] for d in deep])
            self.assertEqual(dt.default_model(deep), "huge")
            deep_models._save(["hf:a/b/big.gguf"])
            self.assertEqual(deep_models.default(), "")
            self.assertNotIn("deepthink", client.get("/ops/models/receive-status").json())
            resp = client.post("/ops/models/library/install", json={"model": "x", "engine": "magnitude"})
            self.assertEqual(resp.status_code, 400)

    def test_parked_endpoint_redirects_to_peer(self):
        from marvinos_common.ollama_client import OllamaClient

        gpu_park.write({"endpoints": ["http://127.0.0.1:11434"],
                        "peers": [{"url": "https://peer:8443/peer/ollama", "models": ["m:1"], "load": 0}]})
        self.addCleanup(gpu_park.clear)
        seen = []
        real = OllamaClient._request

        def fake(client, method, path, **kw):
            if "peer" in client.base_url:
                seen.append(client.base_url)
                return SimpleNamespace(status_code=200)
            return real(client, method, path, **kw)

        local = OllamaClient("http://127.0.0.1:11434", priority="interactive")
        with mock.patch.object(OllamaClient, "_request", fake):
            self.assertEqual(local._request("post", "/api/generate", json={"model": "m:1"}).status_code, 200)
        self.assertEqual(seen, ["https://peer:8443/peer/ollama"])


if __name__ == "__main__":
    unittest.main()
