"""Regression tests: non-Latin (Chinese) names, download headers, podcast recovery and small API fixes."""
import json
from urllib.parse import unquote

import pymupdf

from app import db, library, metadata, podcast, retrieval, wiki, worker


def _pdf(text="hello") -> bytes:
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), text)
    return doc.tobytes()


# ---------------------------------------------------------------- names and matching

def test_slugify_keeps_non_latin_scripts_and_ascii_is_unchanged():
    assert library.slugify("组织学习") == "组织学习"
    assert library.slugify("组织学习") != library.slugify("吸收能力")
    assert library.slugify("Absorptive Capacity (ACAP)") == "absorptive-capacity-acap"
    assert library.slugify("Café au lait") == "cafe-au-lait"
    assert library.slugify("组织学习", ascii_only=True) == "untitled"


def test_similar_does_not_treat_empty_comparisons_as_identical():
    assert metadata.similar("", "") == 0.0
    assert metadata.similar("组织学习", "吸收能力") < 0.5
    assert metadata.similar("组织学习", "组织学习") == 1.0


def test_citekey_stays_ascii_for_chinese_metadata(env):
    _, project = env
    pid = db.execute("INSERT INTO papers (project_id, filename, title, authors, year) VALUES (?,?,?,?,?)",
                     (project["id"], "论文.pdf", "组织学习研究", json.dumps(["张, 三"]), 2020))
    key = library.make_citekey(db.get_paper(pid))
    assert key.isascii() and key


def test_section_keys_are_unique_for_non_latin_titles(env):
    _, project = env
    st = wiki.load_settings(project)
    st["source_sections"] = [{"title": "研究问题"}, {"title": "研究方法"}, {"title": "Findings"}]
    wiki.save_settings(project, st)
    keys = [s["key"] for s in wiki.load_settings(project)["source_sections"]]
    assert keys == ["section", "section_2", "findings"]
    assert len(wiki.paper_schema(wiki.load_settings(project))["properties"]) == 1 + 3 + 1  # + one page type


def test_chinese_note_and_saved_answers_do_not_overwrite_each_other(env):
    client, project = env
    paths = set()
    for title in ("组织学习笔记", "吸收能力笔记"):
        note = client.post(f"/api/projects/{project['id']}/notes", json={"title": title, "body": title}).json()
        paths.add(client.post(f"/api/notes/{note['id']}/to-wiki").json()["path"])
    assert len(paths) == 2 and "notes/untitled" not in paths


def test_keyword_hits_match_chinese_questions(env):
    _, project = env
    w = library.wiki_dir(project)
    wiki.write_page(w / "concepts" / "组织学习.md", {"title": "组织学习"}, "# 组织学习\n\n组织学习是企业获取知识的过程。")
    wiki.write_page(w / "concepts" / "other.md", {"title": "Other"}, "# Other\n\nNothing related.")
    assert wiki._keyword_hits(project, "什么是组织学习？") == ["concepts/组织学习"]


# ---------------------------------------------------------------- download headers

def test_pdf_and_export_with_chinese_names_do_not_fail(env):
    client, _ = env
    project = client.post("/api/projects", json={"name": "组织学习"}).json()
    r = client.post(f"/api/projects/{project['id']}/upload",
                    files=[("files", ("组织学习研究.pdf", _pdf(), "application/pdf"))])
    paper_id = r.json()["added"][0]
    assert worker.wait_idle(timeout=10.0)

    r = client.get(f"/api/papers/{paper_id}/pdf")
    assert r.status_code == 200
    cd = r.headers["content-disposition"]
    assert cd.startswith("inline;") and cd.isascii()
    assert unquote(cd.split("filename*=UTF-8''")[1]) == "组织学习研究.pdf"

    for fmt in ("bibtex", "apa", "csv"):
        r = client.get(f"/api/projects/{project['id']}/export", params={"fmt": fmt})
        assert r.status_code == 200 and "组织学习" in unquote(r.headers["content-disposition"])


# ---------------------------------------------------------------- podcasts

def test_interrupted_podcasts_are_marked_failed_on_startup(env):
    _, project = env
    d = podcast._dir(project)
    for pod_id, status, script in (("a", "recording", True), ("b", "writing", False), ("c", "done", True)):
        (d / pod_id).mkdir(parents=True)
        podcast._write(d / pod_id, "meta.json", {"id": pod_id, "status": status})
        if script:
            podcast._write(d / pod_id, "script.json", {"lines": [{"speaker": "F", "text": "hi"}]})
    assert podcast.recover_interrupted() == 2
    status = {p: podcast._read(d / p, "meta.json", {})["status"] for p in "abc"}
    assert status == {"a": "failed", "b": "failed", "c": "done"}
    podcast.delete(project, "b")  # no longer blocked


def test_podcasts_created_in_the_same_second_get_distinct_folders(env, monkeypatch):
    client, project = env
    client.post(f"/api/projects/{project['id']}/upload", files=[("files", ("p.pdf", _pdf(), "application/pdf"))])
    assert worker.wait_idle(timeout=10.0)
    monkeypatch.setattr(podcast, "_run", lambda *a, **k: None)

    class FrozenNow:
        @staticmethod
        def now():
            from datetime import datetime
            return datetime(2026, 1, 1, 12, 0, 0)

    monkeypatch.setattr(podcast, "datetime", FrozenNow)
    ids = {podcast.create(project, None)["id"] for _ in range(3)}
    assert ids == {"20260101-120000", "20260101-120000-2", "20260101-120000-3"}


# ---------------------------------------------------------------- small API fixes

def test_delete_missing_note_returns_404(env):
    client, _ = env
    assert client.delete("/api/notes/999999").status_code == 404


def test_reindex_resets_stale_vector_status(env):
    client, project = env
    r = client.post(f"/api/projects/{project['id']}/upload", files=[("files", ("p.pdf", _pdf("one"), "application/pdf"))])
    paper_id = r.json()["added"][0]
    assert worker.wait_idle(timeout=10.0)
    db.update("papers", paper_id, {"vector_status": "done"})
    # Make the stored chunks differ from what the PDF yields, so index_paper really replaces them.
    db.execute("INSERT INTO chunks (project_id, paper_id, page, idx, text) VALUES (?,?,?,?,?)",
               (project["id"], paper_id, 1, 99, "stale passage"))
    retrieval.index_paper(paper_id)
    assert db.get_paper(paper_id)["vector_status"] == "none"


# ---------------------------------------------------------------- TTS model integrity

class _FakeStream:
    def __init__(self, data: bytes):
        self.data, self.headers = data, {"content-length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def raise_for_status(self):
        pass

    def iter_bytes(self, _n):
        yield self.data


def test_tts_download_rejects_hash_mismatch(tmp_path, monkeypatch):
    import hashlib

    import pytest
    monkeypatch.setattr(podcast.httpx, "stream", lambda *a, **k: _FakeStream(b"tampered"))
    dest = tmp_path / "model.onnx"
    with pytest.raises(RuntimeError, match="integrity"):
        podcast._download("https://example.invalid/m", dest, "voice model", lambda s: None, "0" * 64)
    assert not dest.exists() and not dest.with_suffix(".onnx.part").exists()

    good = hashlib.sha256(b"model").hexdigest()
    monkeypatch.setattr(podcast.httpx, "stream", lambda *a, **k: _FakeStream(b"model"))
    podcast._download("https://example.invalid/m", dest, "voice model", lambda s: None, good)
    assert dest.read_bytes() == b"model"


def test_tts_expected_hash_follows_url_override(monkeypatch):
    assert podcast._expected_sha256("model") == podcast.MODEL_FILES["model"][2]
    monkeypatch.setitem(podcast.CFG, "tts_model_url", "https://mirror.example/m.onnx")
    assert podcast._expected_sha256("model") == ""  # pinned hash belongs to the default URL only
    monkeypatch.setitem(podcast.CFG, "tts_model_sha256", "AB" * 32)
    assert podcast._expected_sha256("model") == "ab" * 32


# ---------------------------------------------------------------- health / metadata

def test_safe_fixes_never_send_paper_content_to_the_model():
    from app import health
    assert "retry_paper" not in health.SAFE


def test_crossref_doi_is_encoded_as_one_path_segment(monkeypatch):
    seen = []

    class R:
        status_code = 404

    monkeypatch.setitem(metadata.CFG, "crossref_enabled", True)
    monkeypatch.setattr(metadata.httpx, "get", lambda url, **k: seen.append(url) or R())
    metadata.crossref_by_doi("10.1/../../x?a=1#f")
    assert seen == ["https://api.crossref.org/works/10.1%2F..%2F..%2Fx%3Fa%3D1%23f"]
