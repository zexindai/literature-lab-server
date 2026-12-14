"""P0 offline local foundation tests (zero LLM/OAuth/Ollama calls)."""
import time

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import config, db, llm, main, openai_client, retrieval, worker


def _make_pdf(page1: str, page2: str, page3: str | None = None) -> bytes:
    doc = pymupdf.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), page1)
    p2 = doc.new_page()
    p2.insert_text((72, 72), page2)
    if page3 is not None:
        p3 = doc.new_page()
        p3.insert_text((72, 72), page3, fontname="china-s")
    return doc.tobytes()


@pytest.fixture()
def local_env(tmp_path, monkeypatch):
    data_root = tmp_path / "data"
    monkeypatch.setenv("LITERATURE_LAB_DATA_DIR", str(data_root))
    monkeypatch.setenv("LITERATURE_LAB_CROSSREF_ENABLED", "false")
    monkeypatch.setenv("LITERATURE_LAB_AUTO_INGEST", "false")
    monkeypatch.setenv("LITERATURE_LAB_ALLOW_LLM_METADATA", "false")
    monkeypatch.setenv("LITERATURE_LAB_LLM_PROVIDER", "openai")
    monkeypatch.setenv("LITERATURE_LAB_EMBED_MODEL", "")
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("OPENAI_MODEL", "")

    config.reload_config()
    openai_client.reset_state()
    db.reset_conn()
    retrieval.reset_embed_check()
    main._suggest_cache.clear()
    main.LINT_JOBS.clear()

    def forbid_http(*_args, **_kwargs):
        raise AssertionError("Outbound HTTP call attempted during offline P0 workflow")

    monkeypatch.setattr(httpx, "get", forbid_http)
    monkeypatch.setattr(httpx, "post", forbid_http)
    monkeypatch.setattr(httpx, "stream", forbid_http)

    with TestClient(main.app) as client:
        yield client, data_root
        assert worker.wait_idle(timeout=10.0)
        db.reset_conn()


def test_p0_local_workflows_with_zero_llm_calls(local_env, monkeypatch):
    client, data_root = local_env
    llm_calls: list[str] = []

    def forbid_llm(name):
        def _inner(*_args, **_kwargs):
            llm_calls.append(name)
            raise AssertionError(f"LLM method {name} was called unexpectedly")
        return _inner

    monkeypatch.setattr(llm, "chat", forbid_llm("chat"))
    monkeypatch.setattr(llm, "chat_json", forbid_llm("chat_json"))
    monkeypatch.setattr(llm, "chat_page", forbid_llm("chat_page"))

    # 1. Health check and separated offline status
    r_health = client.get("/healthz")
    assert r_health.status_code == 200
    assert r_health.json() == {"ok": True}

    r_status = client.get("/api/status")
    assert r_status.status_code == 200
    st = r_status.json()
    assert st["provider"] == "openai"
    assert st["generation_ready"] is False
    assert st["openai"]["configured"] is False
    assert st["openai"]["base_url"] == ""
    assert st["embedding"]["mode"] == "keyword_only"
    assert st["embedding"]["configured"] is False
    assert st["auto_ingest"] is False

    # 2. Project CRUD
    r_create = client.post("/api/projects", json={"name": "P0 Corpus", "description": "Local study"})
    assert r_create.status_code == 200
    proj = r_create.json()
    pid = proj["id"]

    r_list = client.get("/api/projects")
    assert r_list.status_code == 200
    assert len(r_list.json()) == 1

    r_patch = client.patch(f"/api/projects/{pid}", json={"name": "P0 Corpus Renamed", "description": "Updated desc"})
    assert r_patch.status_code == 200
    assert r_patch.json()["name"] == "P0 Corpus Renamed"

    # Throwaway project delete moves folder to trash
    r_tmp = client.post("/api/projects", json={"name": "Disposable"})
    assert r_tmp.status_code == 200
    tmp_pid = r_tmp.json()["id"]
    assert client.delete(f"/api/projects/{tmp_pid}").status_code == 200
    assert (data_root / "trash").exists()

    # 3. Upload 3-page synthetic PDF without DOI + second PDF for filter testing
    pdf_main = _make_pdf(
        "Sample Paper Without DOI\nIntroductory framing for empirical governance research.",
        "The empirical dataset covers 2010 to 2019 in European firms across twelve sectors.",
        "样本期为2010年至2019年，采用双重差分模型识别政策净效应。",
    )
    pdf_other = _make_pdf(
        "Second Local Paper\nTheoretical overview without empirical sample.",
        "Another study focusing exclusively on Japanese manufacturing cooperatives.",
        None,
    )

    r_up = client.post(
        f"/api/projects/{pid}/upload",
        files=[
            ("files", ("paper-one.pdf", pdf_main, "application/pdf")),
            ("files", ("paper-two.pdf", pdf_other, "application/pdf")),
            ("files", ("not-a-pdf.txt", b"plain text", "text/plain")),
        ],
    )
    assert r_up.status_code == 200
    up_data = r_up.json()
    assert len(up_data["added"]) == 2
    assert len(up_data["skipped"]) == 1
    assert up_data["skipped"][0]["reason"] == "not a PDF"
    paper_one_id, paper_two_id = up_data["added"]

    # Duplicate upload is skipped cleanly
    r_dup = client.post(
        f"/api/projects/{pid}/upload",
        files=[("files", ("paper-one-copy.pdf", pdf_main, "application/pdf"))],
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["added"] == []
    assert len(r_dup.json()["skipped"]) == 1

    assert worker.wait_idle(timeout=10.0)

    # 4. Verify local metadata fallback, auto_ingest=False, and indexing completion
    papers = client.get(f"/api/projects/{pid}/papers").json()
    by_id = {p["id"]: p for p in papers}
    p1 = by_id[paper_one_id]
    assert p1["meta_status"] == "done"
    assert "manual check" in p1["meta_source"].lower()
    assert p1["wiki_status"] == "none"
    assert p1["index_status"] == "done"
    assert by_id[paper_two_id]["index_status"] == "done"
    assert llm_calls == []

    # 5. Local page-level search (English, CJK, and paper_ids filtering)
    r_en = client.get(f"/api/projects/{pid}/search", params={"q": "European firms"})
    assert r_en.status_code == 200
    en_data = r_en.json()
    assert en_data["mode"] == "keyword"
    assert len(en_data["results"]) >= 1
    assert en_data["results"][0]["paper_id"] == paper_one_id
    assert en_data["results"][0]["page"] == 2
    assert "embedding" not in en_data["results"][0]

    r_zh = client.get(f"/api/projects/{pid}/search", params={"q": "样本期"})
    assert r_zh.status_code == 200
    zh_hits = r_zh.json()["results"]
    assert len(zh_hits) >= 1
    assert zh_hits[0]["paper_id"] == paper_one_id
    assert zh_hits[0]["page"] == 3

    r_filtered = client.get(
        f"/api/projects/{pid}/search",
        params={"q": "European firms", "paper_ids": str(paper_two_id)},
    )
    assert r_filtered.status_code == 200
    assert r_filtered.json()["results"] == []

    # 6. Manual reindex works offline without LLM calls
    r_reindex = client.post(f"/api/papers/{paper_one_id}/reindex")
    assert r_reindex.status_code == 200
    assert worker.wait_idle(timeout=10.0)
    r_after_reindex = client.get(f"/api/projects/{pid}/search", params={"q": "样本期"})
    assert r_after_reindex.status_code == 200
    assert r_after_reindex.json()["results"][0]["page"] == 3
    assert llm_calls == []

    # 7. Opening project tabs & GET /suggestions make zero LLM calls
    assert client.get(f"/api/projects/{pid}/wiki").status_code == 200
    assert client.get(f"/api/projects/{pid}/chats").status_code == 200
    assert client.get(f"/api/projects/{pid}/notes").status_code == 200
    assert client.get(f"/api/projects/{pid}/podcasts").status_code == 200
    r_sugg = client.get(f"/api/projects/{pid}/suggestions")
    assert r_sugg.status_code == 200
    assert r_sugg.json() == []
    assert llm_calls == []

    # 8. Metadata edit, PDF retrieval, citations export, notes, wiki editing, structural lint
    r_edit = client.patch(
        f"/api/papers/{paper_one_id}",
        json={
            "title": "Empirical Governance in Europe",
            "authors": ["Smith, Alice"],
            "year": 2022,
            "journal": "Journal of Tests",
            "tags": ["empirical", "europe"],
        },
    )
    assert r_edit.status_code == 200
    assert r_edit.json()["meta_source"] == "Edited by you"

    r_pdf = client.get(f"/api/papers/{paper_one_id}/pdf")
    assert r_pdf.status_code == 200
    assert r_pdf.content.startswith(b"%PDF")

    for fmt in ("bibtex", "apa", "csv"):
        r_exp = client.get(f"/api/projects/{pid}/export", params={"fmt": fmt})
        assert r_exp.status_code == 200
        assert "Empirical Governance in Europe" in r_exp.text

    r_note = client.post(
        f"/api/projects/{pid}/notes",
        json={"title": "Research Note", "body": "Sample period is 2010-2019.", "use_as_source": True},
    )
    assert r_note.status_code == 200
    note_id = r_note.json()["id"]
    assert client.post(f"/api/notes/{note_id}/to-wiki").status_code == 200

    r_wcreate = client.post(
        f"/api/projects/{pid}/wiki/create",
        json={"title": "Governance Concept", "kind": "concepts", "generate": False},
    )
    assert r_wcreate.status_code == 200
    page_path = r_wcreate.json()["path"]

    r_wsave = client.put(
        f"/api/projects/{pid}/wiki/page",
        json={"path": page_path, "raw": "# Governance Concept\n\nManually authored summary.\n"},
    )
    assert r_wsave.status_code == 200
    assert client.post(f"/api/projects/{pid}/wiki/lock", json={"path": page_path, "locked": True}).status_code == 200

    r_lint = client.post(f"/api/projects/{pid}/lint", params={"use_llm": "false"})
    assert r_lint.status_code == 200
    for _ in range(50):
        job = client.get(f"/api/projects/{pid}/lint").json()
        if job.get("stage") in ("done", "failed"):
            break
        time.sleep(0.05)
    assert job["stage"] == "done"
    assert llm_calls == []


def test_p0_restart_recovery_and_offline_llm_errors(local_env):
    client, data_root = local_env

    proj = client.post("/api/projects", json={"name": "Recovery Project"}).json()
    pid = proj["id"]
    pdf_bytes = _make_pdf(
        "Paper Three\nRecovery verification introductory page.",
        "Page two empirical content for indexing and offline question verification.",
    )
    up = client.post(
        f"/api/projects/{pid}/upload",
        files=[("files", ("paper-three.pdf", pdf_bytes, "application/pdf"))],
    ).json()
    paper_id = up["added"][0]
    assert worker.wait_idle(timeout=10.0)

    # Simulate interrupted in-flight wiki task before restart
    db.update("papers", paper_id, {"wiki_status": "running", "wiki_error": ""})
    worker.recover_on_startup()
    recovered = db.get_paper(paper_id)
    assert recovered["wiki_status"] == "unknown"
    assert "interrupted" in recovered["wiki_error"].lower()
    assert worker.wiki_q.empty()

    # Explicit AI requests return 503 cleanly without creating llm-problems.log
    r_ask = client.post(
        f"/api/projects/{pid}/ask",
        json={"question": "What empirical content is indexed?", "mode": "papers", "paper_ids": [paper_id]},
    )
    assert r_ask.status_code == 503
    assert "not configured" in r_ask.text.lower() or "unavailable" in r_ask.text.lower()

    r_sugg = client.post(f"/api/projects/{pid}/suggestions")
    assert r_sugg.status_code == 503

    assert not (data_root / "logs" / "llm-problems.log").exists()
