"""Offline acceptance checks for subscription-assisted analysis and batch jobs.

All papers, sessions, and upstream responses are synthetic. The P1 fixture
points the real application at an isolated Unix socket and temporary SQLite DB.
"""
import json
import threading
import time
from unittest.mock import patch

import pytest

from app import config, db, library, llm, pdftools, steps, wiki, worker
from test_p0_local import _make_pdf
from test_p1_adapter import p1_env  # noqa: F401


@pytest.fixture()
def corpus(p1_env):
    client, upstream, _, _ = p1_env
    project = client.post("/api/projects", json={"name": "Acceptance"}).json()
    root = f"/api/projects/{project['id']}"
    files = []
    for label in ("Orchard", "Harbor"):
        pdf = _make_pdf(
            "Introduction to the synthetic research paper.",
            f"{label} panel data cover 2010 to 2019 in Europe.",
            "样本期为2010年至2019年，采用双重差分模型识别政策净效应。",
        )
        files.append(("files", (f"{label}.pdf", pdf, "application/pdf")))
    first, second = client.post(root + "/upload", files=files).json()["added"]
    _wait_for(lambda: all(db.get_paper(i)["index_status"] == "done" for i in (first, second)))
    assert client.put("/api/subscription/model", json={"model": "gpt-5-mini"}).status_code == 200
    assert not upstream.generate_calls
    yield client, upstream, project, root, first, second
    _wait_for(lambda: not worker.wiki_q.unfinished_tasks)


def _wait_for(condition):
    deadline = time.monotonic() + 8
    while not condition():
        if time.monotonic() >= deadline:
            pytest.fail("Background job did not settle within 8 seconds")
        time.sleep(0.02)


def _ask(client, root, paper, question):
    return client.post(root + "/ask", json={"mode": "papers", "paper_ids": [paper], "question": question})


def test_valid_source_maps_to_pdf_page(corpus):
    client, _, _, root, first, _ = corpus
    with patch.object(llm, "chat", return_value="2010–2019 [1]"):
        result = _ask(client, root, first, "Orchard")
    assert result.status_code == 200
    used = [c for c in result.json()["citations"] if c["used"]]
    assert [(c["n"], c["paper_id"], c["page"]) for c in used] == [(1, first, 2)]


def test_out_of_range_citation_is_not_saved(corpus):
    client, _, _, root, first, _ = corpus
    with patch.object(llm, "chat", return_value="Unsupported claim [99]") as chat:
        _ask(client, root, first, "Orchard")
    assert chat.called
    assert not db.query("SELECT id FROM chats WHERE answer LIKE '%[99]%'")


def test_switching_paper_excludes_previous_answer(corpus):
    client, _, _, root, first, second = corpus
    with patch.object(llm, "chat", return_value="ORCHARD_PREVIOUS [1]") as chat:
        assert _ask(client, root, first, "Orchard").status_code == 200
        chat.return_value = "Harbor [1]"
        assert _ask(client, root, second, "Harbor").status_code == 200
    assert chat.call_count == 2
    assert "ORCHARD_PREVIOUS" not in chat.call_args.args[0][-1]["content"]


@pytest.mark.parametrize("reply", ["{}", '{"one_line_summary":"cut'], ids=["missing-fields", "truncated"])
def test_invalid_analysis_preserves_existing_source(corpus, reply):
    client, _, project, _, first, _ = corpus
    key = db.get_paper(first)["citekey"]
    page = library.wiki_dir(project) / "sources" / f"{key}.md"
    page.parent.mkdir(exist_ok=True)
    original = "---\nlocked: false\n---\n\nReviewed original\n"
    page.write_text(original, encoding="utf-8")
    with patch.object(llm, "chat", side_effect=[reply, "Overview\nSUMMARY: synthetic"]) as chat:
        assert client.post(f"/api/papers/{first}/ingest").status_code == 200
        _wait_for(lambda: db.get_paper(first)["wiki_status"] not in ("queued", "running"))
    assert chat.called
    assert page.read_text(encoding="utf-8") == original
    assert db.get_paper(first)["wiki_status"] != "done"


def test_usage_limit_keeps_unstarted_work(corpus):
    client, upstream, _, root, first, second = corpus
    upstream.generate_mode = "usage_limit_mid"
    assert client.post(root + "/ingest-pending").json()["queued"] == 2
    _wait_for(lambda: client.get("/api/status").json()["subscription"]["usage_paused"])
    _wait_for(lambda: not worker.state["wiki"])
    assert len(upstream.generate_calls) == 1
    statuses = [db.get_paper(i)["wiki_status"] for i in (first, second)]
    assert any(s in ("queued", "paused") for s in statuses), statuses


def test_midstream_drop_is_unknown_not_retryable_failure(corpus):
    client, upstream, _, _, first, _ = corpus
    upstream.generate_mode = "drop_midstream"
    assert client.post(f"/api/papers/{first}/ingest").status_code == 200
    _wait_for(lambda: db.get_paper(first)["wiki_status"] not in ("queued", "running"))
    assert len(upstream.generate_calls) == 1
    assert db.get_paper(first)["wiki_status"] == "unknown"


def test_assisted_search_translates_and_limits_ranking_to_selected_paper(corpus):
    client, upstream, _, root, first, second = corpus
    q = "果园研究"
    assert not client.get(root + "/search", params={"q": q}).json()["results"]
    assert not upstream.generate_calls
    upstream.replies = ['{"terms":["Orchard","panel"]}', '{"ranked":[1]}']
    response = client.post(root + "/search/assisted", json={"q": q, "paper_ids": [first]})
    assert response.status_code == 200
    hits = response.json()["results"]
    assert [(h["paper_id"], h["page"]) for h in hits] == [(first, 2)]
    assert "Orchard panel" in hits[0]["text"]
    expansion, ranking = upstream.generate_calls
    assert expansion["input"] == [{"role": "user", "content": q}]
    candidates = json.loads(ranking["input"][0]["content"])["passages"]
    assert candidates == [{"id": 1, "text": hits[0]["text"]}]
    assert all(c["model"] == "gpt-5-mini" for c in (expansion, ranking))
    assert not client.post(root + "/search/assisted", json={"q": q, "paper_ids": []}).json()["results"]
    assert len(upstream.generate_calls) == 2


def test_reject_invented_rank_and_no_silent_replay(corpus):
    client, upstream, _, root, first, _ = corpus
    upstream.replies = ['{"terms":["Orchard"]}', '{"ranked":[99]}']
    r = client.post(root + "/search/assisted", json={"q": "果园", "paper_ids": [first]})
    assert r.status_code == 503
    assert len(upstream.generate_calls) == 2
    upstream.replies = ['{"terms":["unfindable"]}']
    assert not client.post(root + "/search/assisted", json={"q": "xyzxyz"}).json()["results"]
    assert len(upstream.generate_calls) == 3


def test_assisted_ask_and_ordinary_cjk_search(corpus):
    client, upstream, _, root, first, _ = corpus
    hits = client.get(root + "/search", params={"q": "样本期是哪几年？"}).json()["results"]
    assert hits and all(h["page"] == 3 for h in hits)
    assert not upstream.generate_calls
    upstream.replies = ['{"terms":["Orchard"]}', "2010–2019 年 [1]"]
    r = client.post(root + "/ask", json={"question": "果园研究", "paper_ids": [first], "assisted": True})
    assert r.status_code == 200
    assert r.json()["citations"][0]["page"] == 2
    assert len(upstream.generate_calls) == 2


def _analysis(project, concept=False):
    schema = wiki.paper_schema(wiki.load_settings(project))
    data = {k: [] if v["type"] == "array" else "Sample result" for k, v in schema["properties"].items()}
    if concept:
        data["pages_concepts"] = [{"name": "Orchard", "role_in_paper": "A study site"}]
    return json.dumps(data)


PAGE = '{"body_markdown":"A reviewed result.", "summary":"An overview."}'


def _source(project, pid):
    return library.wiki_dir(project) / "sources" / f"{db.get_paper(pid)['citekey']}.md"


def _drain():
    _wait_for(lambda: not worker.wiki_q.unfinished_tasks)


def test_late_failure_keeps_every_page_and_retry_reuses_valid_steps(corpus):
    client, upstream, project, _, first, _ = corpus
    source = _source(project, first)
    source.parent.mkdir(exist_ok=True)
    source.write_text("Reviewed original")
    concept = library.wiki_dir(project) / "concepts" / "orchard.md"
    upstream.replies = [_analysis(project, concept=True), PAGE, '{"summary":"incomplete"}']
    assert client.post(f"/api/papers/{first}/ingest").json()["queued"]
    _drain()
    assert db.get_paper(first)["wiki_status"] == "failed"
    assert source.read_text() == "Reviewed original"
    assert not concept.exists()
    assert len(upstream.generate_calls) == 3
    upstream.replies = [PAGE]
    assert client.post(f"/api/papers/{first}/ingest").json()["queued"]
    _drain()
    assert db.get_paper(first)["wiki_status"] == "done"
    assert "Sample result" in source.read_text()
    assert "A reviewed result." in concept.read_text()
    assert "A reviewed result." in (library.wiki_dir(project) / "overview.md").read_text()
    assert len(upstream.generate_calls) == 4


def test_pause_restart_resume_keeps_checkpoints(corpus):
    client, upstream, project, _, first, _ = corpus
    upstream.replies = [_analysis(project)]
    upstream.generate_mode = "usage_limit_pre"
    assert client.post(f"/api/papers/{first}/ingest").json()["queued"]
    _drain()
    assert db.get_paper(first)["wiki_status"] == "paused"
    assert not _source(project, first).exists()
    assert len(upstream.generate_calls) == 2
    db.reset_conn()
    worker.recover_on_startup()
    assert client.get("/api/status").json()["wiki_paused"] == 1
    upstream.replies = [PAGE]
    assert client.post("/api/subscription/resume").json()["resumed"] == 1
    _drain()
    assert db.get_paper(first)["wiki_status"] == "done"
    assert len(upstream.generate_calls) == 3
    assert upstream.generate_calls[1]["input"] == upstream.generate_calls[2]["input"]
    assert not db.query("SELECT * FROM wiki_steps")


def test_unknown_requires_confirmation_and_source_only(corpus):
    client, upstream, project, root, first, second = corpus
    upstream.generate_mode = "drop_midstream"
    route = f"/api/papers/{first}/ingest"
    assert client.post(route).json()["queued"]
    _drain()
    assert client.post(route).status_code == 409
    assert client.post("/api/subscription/resume").json()["resumed"] == 0
    assert len(upstream.generate_calls) == 1
    upstream.replies = [_analysis(project, concept=True)] * 2
    assert client.post(root + "/ingest-pending?all=true&related=false&overview=false").json()["queued"] == 1
    _drain()
    assert db.get_paper(first)["wiki_status"] == "unknown"
    assert db.get_paper(second)["wiki_status"] == "done"
    assert client.post(route + "?retry_unknown=true&related=false&overview=false").json()["queued"]
    _drain()
    assert db.get_paper(first)["wiki_status"] == "done"
    assert "[[concepts/" not in _source(project, first).read_text()
    assert len(upstream.generate_calls) == 3


def test_segment_coverage(corpus, monkeypatch):
    client, upstream, project, _, first, _ = corpus
    monkeypatch.setitem(config.CFG, "max_paper_chars", 128)
    path = library.papers_dir(project) / db.get_paper(first)["filename"]
    parts, total, empty = pdftools.analysis_parts(path, 128)
    assert total == 3 and not empty and len(parts) > 1
    assert all(len(p) <= 128 for p in parts)
    upstream.replies = [json.dumps({"notes": f"Part {i}"}) for i in range(len(parts))] + [_analysis(project)]
    assert client.post(f"/api/papers/{first}/ingest?overview=false").json()["queued"]
    _drain()
    sent = [call["input"][0]["content"] for call in upstream.generate_calls]
    assert sent[:-1] == parts
    assert all(f"[PDF page {i}]" in "".join(parts) for i in range(1, 4))
    assert all(f"Part {i}" in sent[-1] for i in range(len(parts)))
    assert "3/3 PDF pages" in _source(project, first).read_text()


def test_interactive_has_next_turn():
    gate = steps.PriorityGate()
    order = []

    def run(interactive):
        with gate.turn(interactive=interactive):
            order.append(interactive)

    jobs = [threading.Thread(target=run, args=(value,)) for value in (False, True)]
    with gate.turn():
        for job in jobs:
            job.start()
        _wait_for(lambda: gate.waiting == 1)
    for job in jobs:
        job.join(2)
    assert order == [True, False]


def test_busy_is_bounded_and_does_not_duplicate_completed_work(corpus):
    client, upstream, project, _, first, _ = corpus
    upstream.replies = [_analysis(project)]
    upstream.generate_mode = "busy"
    assert client.post(f"/api/papers/{first}/ingest").json()["queued"]
    _drain()
    assert db.get_paper(first)["wiki_status"] == "paused"
    assert len(upstream.generate_calls) == 4
    overview = upstream.generate_calls[1:]
    assert all(call["input"] == overview[0]["input"] for call in overview)
    assert len({call["request_id"] for call in overview}) == 3


def test_notes_require_both_permissions_and_history_is_isolated(corpus):
    client, upstream, _, root, first, _ = corpus
    for allowed, text in [(True, "Orchard memo"), (False, "Orchard private")]:
        assert client.post(root + "/notes", json={"body": text, "use_as_source": allowed}).is_success
    upstream.replies = ["MEMO_CONTEXT [2]", "Orchard [1]"]
    body = {"question": "Orchard", "paper_ids": [first], "include_notes": True}
    assert client.post(root + "/ask", json=body).is_success
    prompt = upstream.generate_calls[-1]["input"][0]["content"]
    assert "Orchard memo" in prompt and "Orchard private" not in prompt
    assert _ask(client, root, first, "Orchard").is_success
    prompt = upstream.generate_calls[-1]["input"][0]["content"]
    assert "Orchard memo" not in prompt and "MEMO_CONTEXT" not in prompt


def test_assisted_search_can_reorder_but_cannot_copy_other_projects(corpus):
    client, upstream, _, root, first, second = corpus
    other = client.post("/api/projects", json={"name": "Separate"}).json()
    route = f"/api/projects/{other['id']}/search/assisted"
    assert not client.post(route, json={"q": "panel", "paper_ids": [first, second]}).json()["results"]
    assert not upstream.generate_calls
    upstream.replies = ['{"terms":["panel"]}', '{"ranked":[2,1]}']
    hits = client.post(root + "/search/assisted", json={"q": "panel"}).json()["results"]
    options = json.loads(upstream.generate_calls[-1]["input"][0]["content"])["passages"]
    assert len(hits) == 2
    assert [h["text"] for h in hits] == [p["text"] for p in reversed(options)]


def test_reject_duplicate_keys_and_invalid_assisted_ranking(corpus):
    client, upstream, _, root, _, _ = corpus
    upstream.replies = ['{"terms":["Orchard"],"terms":["Harbor"]}']
    assert client.post(root + "/search/assisted", json={"q": "panel"}).status_code == 503
    assert len(upstream.generate_calls) == 1
