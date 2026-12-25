"""Regression tests: linking earlier papers to typed pages created by later papers."""
import pymupdf
import pytest

from app import db, library, wiki, worker
from app.errors import make_subscription_error


def _paper(client, project, text):
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), (text + " ") * 3)
    pid = client.post(f"/api/projects/{project['id']}/upload",
                      files=[("files", (f"{text[:8]}.pdf", doc.tobytes(), "application/pdf"))]).json()["added"][0]
    assert worker.wait_idle(timeout=10.0)
    return pid


def _fake_ingest(concept):
    def generate(_pid, step, messages, schema):
        if step == "analysis":
            out = {k: ([] if v["type"] == "array" else "Text.") for k, v in schema["properties"].items()}
            out["pages_concepts"] = [{"name": concept, "role_in_paper": "central"}]
            return out
        return {"summary": f"{concept} summary.", "body_markdown": f"About {concept}."}
    return generate


@pytest.fixture()
def two_papers(env, monkeypatch):
    """Paper A ingested first (creates 'Rent Dissipation'); paper B later creates 'Interconnection Queue'."""
    client, project = env
    a = _paper(client, project, "queue rationing paper alpha")
    b = _paper(client, project, "interconnection queue paper beta")
    monkeypatch.setattr(wiki.steps, "generate", _fake_ingest("Rent Dissipation"))
    wiki.ingest_paper(a)
    monkeypatch.setattr(wiki.steps, "generate", _fake_ingest("Interconnection Queue"))
    wiki.ingest_paper(b)
    for pid in (a, b):
        db.update("papers", pid, {"wiki_status": "done"})
    return client, project, db.get_paper(a), db.get_paper(b)


def _sources(project, rel):
    fm, _ = wiki.read_page(library.wiki_dir(project) / f"{rel}.md")
    return fm.get("sources")


def test_earlier_paper_is_linked_to_a_later_page(two_papers, monkeypatch):
    _, project, a, b = two_papers
    calls = []

    def generate(pid, step, messages, schema):
        calls.append((pid, step))
        if step == "backfill:select":
            if pid == a["id"]:
                return {"links": [{"page": "concepts/interconnection-queue", "role_in_paper": "queue position"},
                                  {"page": "concepts/invented-page", "role_in_paper": "x"}]}
            return {"links": []}
        return {"summary": "Queue summary.", "body_markdown": f"Queues, citing [[sources/{a['citekey']}]]."}

    monkeypatch.setattr(wiki.steps, "generate", generate)
    report = wiki.backfill_links(project)
    assert report["checked"] == 2 and [x["page"] for x in report["linked"]] == ["concepts/interconnection-queue"]
    assert _sources(project, "concepts/interconnection-queue") == [b["citekey"], a["citekey"]]
    fm, body = wiki.read_page(library.wiki_dir(project) / "sources" / f"{a['citekey']}.md")
    assert "interconnection-queue" in fm["pages"]["concepts"]
    assert "[[concepts/interconnection-queue|Interconnection Queue]]: queue position" in body
    assert (a["id"], "backfill:concepts/interconnection-queue") in calls
    # candidates never include pages already linked to the paper
    select_prompt_b = [c for c in calls if c == (b["id"], "backfill:select")]
    assert select_prompt_b


def test_locked_page_only_records_the_source(two_papers, monkeypatch):
    _, project, a, b = two_papers
    path = library.wiki_dir(project) / "concepts/interconnection-queue.md"
    fm, body = wiki.read_page(path)
    wiki.write_page(path, {**fm, "locked": True}, body, snapshot=False)
    monkeypatch.setattr(wiki.steps, "generate", lambda pid, step, m, s: (
        {"links": [{"page": "concepts/interconnection-queue", "role_in_paper": "r"}]} if step == "backfill:select" and pid == a["id"]
        else {"links": []} if step == "backfill:select" else pytest.fail("locked page must not be rewritten")))
    wiki.backfill_links(project)
    fm2, body2 = wiki.read_page(path)
    assert fm2["sources"] == [b["citekey"], a["citekey"]] and body2 == body


def test_page_edited_during_the_run_is_skipped(two_papers, monkeypatch):
    _, project, a, _ = two_papers
    path = library.wiki_dir(project) / "concepts/interconnection-queue.md"

    def generate(pid, step, messages, schema):
        if step == "backfill:select":
            return {"links": [{"page": "concepts/interconnection-queue", "role_in_paper": "r"}]} if pid == a["id"] else {"links": []}
        fm, body = wiki.read_page(path)
        wiki.write_page(path, fm, body + "\nResearcher edit.", snapshot=False)  # concurrent edit
        return {"summary": "s", "body_markdown": "model text"}

    monkeypatch.setattr(wiki.steps, "generate", generate)
    report = wiki.backfill_links(project)
    assert report["linked"] == [] and report["skipped"][0]["page"] == "concepts/interconnection-queue"
    assert "Researcher edit." in path.read_text(encoding="utf-8")


def test_caps_per_type_and_per_paper(two_papers, monkeypatch):
    _, project, a, _ = two_papers
    w = library.wiki_dir(project)
    for name in ("Alpha One", "Beta Two", "Gamma Three"):
        wiki.write_page(w / "concepts" / f"{library.slugify(name)}.md", {"title": name, "sources": []}, f"# {name}\n")
    monkeypatch.setattr(wiki.steps, "generate", lambda pid, step, m, s: (
        {"links": [{"page": p, "role_in_paper": "r"} for p in ("concepts/alpha-one", "concepts/beta-two", "concepts/gamma-three")]}
        if step == "backfill:select" and pid == a["id"] else {"links": []} if step == "backfill:select"
        else {"summary": "s", "body_markdown": "b"}))
    report = wiki.backfill_links(project, per_type=2)
    assert len([x for x in report["linked"] if x["paper"] == a["citekey"]]) == 2


def test_usage_limit_pauses_the_job(env, monkeypatch):
    _, project = env
    db.execute("INSERT INTO papers (project_id, filename, title, citekey, wiki_status) VALUES (?,?,?,?,?)",
               (project["id"], "x.pdf", "X", "x2020", "done"))

    def limited(project, progress):
        raise make_subscription_error("subscription_sharing_usage_limit_exceeded")
    monkeypatch.setattr(worker.wiki, "backfill_links", limited)
    worker.BACKFILL[project["id"]] = {"stage": "queued", "step": "", "report": None, "error": ""}
    worker._run_backfill(project["id"])
    assert worker.backfill_status(project["id"])["stage"] == "paused"


def test_api_queues_once_and_reports(env, monkeypatch):
    client, project = env
    url = f"/api/projects/{project['id']}/backfill-links"
    assert client.post(url).status_code == 409  # no papers in the wiki yet
    db.execute("INSERT INTO papers (project_id, filename, title, citekey, wiki_status) VALUES (?,?,?,?,?)",
               (project["id"], "x.pdf", "X", "x2020", "done"))
    monkeypatch.setattr(worker.llm, "status", lambda: {"generation_ready": True})
    gate = __import__("threading").Event()
    monkeypatch.setattr(worker.wiki, "backfill_links", lambda project, progress: gate.wait(5) and {"linked": [], "checked": 1})
    first = client.post(url).json()
    second = client.post(url).json()
    assert first["queued"] is True and second["queued"] is False
    gate.set()
    worker.wiki_q.join()
    assert client.get(url).json()["stage"] == "done"
