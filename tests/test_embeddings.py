"""Synthetic documents and gateway responses only. No account or network required."""
from unittest.mock import patch

import httpx
import pytest

from app import config, db, embeddings, llm, worker
from test_p0_local import _make_pdf, local_env  # noqa: F401


@pytest.fixture()
def bridge(local_env, monkeypatch):
    client, _ = local_env
    for name, value in dict(bridge_base_url="http://bridge.invalid/v1/", bridge_api_key="test-key",
                            bridge_embedding_model="google/gemini-embedding-2",
                            bridge_embedding_dimensions="3").items():
        monkeypatch.setitem(config.CFG, name, value)
    monkeypatch.setattr(embeddings, "_health", {})
    calls = []

    def post(url, *, headers, json, **opts):
        assert url == "http://bridge.invalid/v1/embeddings"
        assert headers == {"Authorization": "Bearer test-key"}
        assert opts["trust_env"] is opts["follow_redirects"] is False
        assert json["dimensions"] == 3 and json["encoding_format"] == "float"
        inputs = json["input"]
        calls.append(inputs)
        rows = []
        for i, t in enumerate(inputs):
            if t.startswith("task: search result | query:") or "lending" in t:
                vector = [2, 0, 0]
            else:
                vector = [0, 1, 0]
            rows.append({"index": i, "embedding": vector})
        return httpx.Response(200, json={"data": rows[::-1], "model": json["model"]})

    monkeypatch.setattr(httpx, "post", post)
    pid = client.post("/api/projects", json={"name": "Selection"}).json()["id"]
    return client, f"/api/projects/{pid}", calls


def upload(client, root, name="example", semantic=False):
    pdf = _make_pdf(f"{name} project catalogues nineteenth century paintings.",
                    "Tighter lending standards reduced corporate research spending.")
    r = client.post(root + "/upload", params={"semantic": semantic},
                    files=[("files", (name + ".pdf", pdf, "application/pdf"))])
    assert worker.wait_idle()
    return r.json()["added"][0]


def test_cross_language_index_search_and_ask(bridge):
    client, root, calls = bridge
    first = upload(client, root, semantic=True)
    assert db.get_paper(first)["vector_status"] == "done"
    assert len(calls) == 1 and len(calls[0]) == 2
    assert all(t.startswith("title: example | text: ") for t in calls[0])
    second = upload(client, root, "other")
    assert client.get(root + "/search", params={"q": "信贷"}).json()["results"] == []
    r = client.post(root + "/search/hybrid", json={"q": "信贷", "paper_ids": [second]}).json()
    assert r["mode"] == "keyword" and r["warning"] and len(calls) == 1
    r = client.post(root + "/search/hybrid", json={"q": "信贷", "paper_ids": [first]}).json()
    assert calls[-1] == ["task: search result | query: 信贷"]
    assert r["mode"] == "hybrid" and r["results"][0]["page"] == 2
    assert {h["paper_id"] for h in r["results"]} == {first}
    assert "test-key" not in client.get("/api/status").text
    with patch.object(llm, "chat", side_effect=['{"terms":["bank"]}', '{"ranked":[1]}']):
        result = client.post(root + "/search/assisted", json={"q": "贷款", "semantic": True}).json()
        assert result["hybrid"] and result["results"][0]["page"] == 2
        assert calls[-1] == ["task: search result | query: 贷款"]
    with patch.object(llm, "chat", return_value="减少 [1]"):
        chat = client.post(root + "/ask", json={"question": "信贷", "paper_ids": [first], "semantic": True}).json()
        assert chat["retrieval"]["hybrid"] and chat["citations"][0]["page"] == 2
    assert client.delete(f"/api/papers/{first}").is_success
    assert not db.query("SELECT chunk_id FROM passage_vectors")


def test_manual_index_resumes_without_reembedding_or_leaking_errors(bridge, monkeypatch):
    client, root, calls = bridge
    pid = upload(client, root)
    assert not calls
    monkeypatch.setattr(embeddings, "BATCH_SIZE", 1)
    original = httpx.post

    def fail_second(*args, **kwargs):
        if calls:
            return httpx.Response(401, text="test-key private document text")
        return original(*args, **kwargs)

    with patch.object(httpx, "post", fail_second):
        assert client.post(root + "/vectors").json()["queued"] == 1
        assert worker.wait_idle()
        assert db.get_paper(pid)["vector_status"] == "failed"
        assert client.get(root + "/papers").json()[0]["embedded"] == 1
        assert "test-key" not in client.get(root + "/papers").text
        r = client.post(root + "/search/hybrid", json={"q": "lending"}).json()
        assert "401" in r["warning"] and r["mode"] == "keyword"
        assert r["results"][0]["page"] == 2
    assert client.post(f"/api/papers/{pid}/reindex").is_success
    assert worker.wait_idle()
    assert client.post(root + "/vectors", params={"paper_id": pid}).json()["queued"] == 1
    assert worker.wait_idle()
    assert len(calls) == 2 and "lending" in calls[-1][0]
    assert client.post(root + "/vectors").json()["queued"] == 0
    assert client.get(root + "/papers").json()[0]["embedded"] == 2
    other = client.post("/api/projects", json={"name": "Other project"}).json()["id"]
    assert client.post(f"/api/projects/{other}/vectors?paper_id={pid}").status_code == 404
    assert not client.post(f"/api/projects/{other}/search/hybrid", json={"q": "信贷"}).json()["results"]
    for field, value in (("bridge_embedding_model", "google/gemini-embedding-001"),
                         ("bridge_embedding_dimensions", "2")):
        with patch.dict(config.CFG, {field: value}):
            assert client.get(root + "/papers").json()[0]["embedded"] == 0
            assert client.post(root + "/search/hybrid", json={"q": "信贷"}).json()["mode"] == "keyword"
    client.patch(f"/api/papers/{pid}", json={"title": "Changed"})
    assert client.get(root + "/papers").json()[0]["embedded"] == 0
    assert len(calls) == 2


@pytest.mark.parametrize("data", [
    [], [{"index": 0, "embedding": [1, 2]}], [{"index": 0, "embedding": [0, 0, 0]}],
    [{"index": 0, "embedding": [1, 0, float("nan")]}], [{"index": 1, "embedding": [1, 2, 3]}],
    [{"index": 0, "embedding": [1, 2, 3]}]*2,
])
def test_reject_invalid_vectors(monkeypatch, data):
    monkeypatch.setitem(config.CFG, "bridge_embedding_model", "google/gemini-embedding-2")
    monkeypatch.setitem(config.CFG, "bridge_embedding_dimensions", "3")
    with pytest.raises(ValueError):
        embeddings._parse({"model": "google/gemini-embedding-2", "data": data}, max(1, len(data)))


def test_any_embedding_model_works_with_explicit_dimensions(monkeypatch):
    for name, value in dict(bridge_base_url="http://local.invalid/v1", bridge_api_key="",
                            bridge_embedding_model="nomic-embed-text", bridge_embedding_dimensions="").items():
        monkeypatch.setitem(config.CFG, name, value)
    assert not embeddings.enabled()  # unknown model without its size: off, not guessed

    monkeypatch.setitem(config.CFG, "bridge_embedding_dimensions", "3")
    assert embeddings.enabled()
    seen = {}

    class Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"data": [{"index": 0, "embedding": [3, 0, 4]}]}  # no "model" field

    def post(url, *, headers, json, **_opts):
        seen.update(headers=headers, body=json)
        return Resp()

    monkeypatch.setattr(embeddings.httpx, "post", post)
    vec = embeddings.embed(["x"])[0]
    assert seen["headers"] == {}  # no key, no Authorization header
    assert "dimensions" not in seen["body"]  # not sent to servers that may reject it
    assert vec.tolist() == pytest.approx([0.6, 0.0, 0.8])


def test_known_model_size_limits_still_apply(monkeypatch):
    monkeypatch.setitem(config.CFG, "bridge_embedding_model", "text-embedding-3-small")
    monkeypatch.setitem(config.CFG, "bridge_embedding_dimensions", "")
    assert embeddings.dimensions() == 1536
    monkeypatch.setitem(config.CFG, "bridge_embedding_dimensions", "4096")
    assert embeddings.dimensions() == 0


def test_substituted_model_is_rejected(monkeypatch):
    monkeypatch.setitem(config.CFG, "bridge_embedding_model", "model-a")
    monkeypatch.setitem(config.CFG, "bridge_embedding_dimensions", "2")
    with pytest.raises(ValueError):
        embeddings._parse({"model": "model-b", "data": [{"index": 0, "embedding": [1, 0]}]}, 1)
