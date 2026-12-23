"""Regression tests: list_pages cache invalidation, index rewrite skipping, and Ask-stream cancellation."""
import asyncio
import json
import threading
import time

from app import library, main, wiki


# ---------------------------------------------------------------- list_pages cache

def _titles(project):
    return {p["path"]: p["title"] for p in wiki.list_pages(project)}


def test_list_pages_sees_writes_edits_and_deletes(env):
    _, project = env
    w = library.wiki_dir(project)
    assert "concepts/a" not in _titles(project)

    wiki.write_page(w / "concepts" / "a.md", {"title": "Alpha"}, "# Alpha\n")
    assert _titles(project)["concepts/a"] == "Alpha"

    # External in-place edit (e.g. Obsidian), same inode.
    (w / "concepts" / "a.md").write_text('---\ntitle: "Alpha two"\n---\n# x\n', encoding="utf-8")
    assert _titles(project)["concepts/a"] == "Alpha two"

    wiki.write_page(w / "concepts" / "a.md", {"title": "Beta"}, "# Beta\n")  # same size as "Alpha", new inode
    assert _titles(project)["concepts/a"] == "Beta"

    (w / "concepts" / "a.md").unlink()
    assert "concepts/a" not in _titles(project)


def test_list_pages_result_mutation_does_not_leak_into_cache(env):
    _, project = env
    w = library.wiki_dir(project)
    wiki.write_page(w / "concepts" / "a.md", {"title": "Alpha", "sources": ["s1"]}, "# Alpha\n")
    pages = wiki.list_pages(project)
    page = next(p for p in pages if p["path"] == "concepts/a")
    page["title"] = "mutated"
    page["sources"].append("s2")
    pages.clear()
    again = next(p for p in wiki.list_pages(project) if p["path"] == "concepts/a")
    assert again["title"] == "Alpha" and again["sources"] == ["s1"]


def test_rebuild_index_skips_unchanged_write(env):
    client, project = env
    index = library.wiki_dir(project) / "index.md"
    client.get(f"/api/projects/{project['id']}/wiki")
    before = index.stat()
    client.get(f"/api/projects/{project['id']}/wiki")
    after = index.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

    wiki.write_page(library.wiki_dir(project) / "concepts" / "new.md", {"title": "New", "summary": "s"}, "# New\n")
    client.get(f"/api/projects/{project['id']}/wiki")
    assert "concepts/new" in index.read_text(encoding="utf-8")


def test_render_context_is_reused_across_chats(env, monkeypatch):
    client, project = env
    for i in range(5):
        main.db.execute("INSERT INTO chats (project_id, question, answer, citations, created_at) VALUES (?,?,?,?,?)",
                        (project["id"], f"q{i}", f"answer {i} [[overview]]", "[]", main.db.now()))
    calls = []
    real = wiki.render_context
    monkeypatch.setattr(wiki, "render_context", lambda p: calls.append(1) or real(p))
    rows = client.get(f"/api/projects/{project['id']}/chats").json()
    assert len(rows) == 5 and all('data-page="overview"' in r["html"] for r in rows)
    assert len(calls) == 1


# ---------------------------------------------------------------- Ask stream cancellation

def test_ask_stream_stops_generation_when_client_disconnects(env, monkeypatch):
    _, project = env
    state = {"deltas": 0, "finished": False, "cancelled": False}
    stopped = threading.Event()

    def fake_ask(_project, _question, *, on_status=None, on_delta=None, **_kw):
        try:
            on_status("searching", "Searching…")
            for _ in range(500):  # ~5 s if never cancelled
                on_delta("x")
                state["deltas"] += 1
                time.sleep(0.01)
            state["finished"] = True  # the real ask() would save the chat here
            return {"id": 1, "answer": "x", "citations": []}
        except main._AskCancelled:
            state["cancelled"] = True
            raise
        finally:
            stopped.set()

    monkeypatch.setattr(main.wiki, "ask", fake_ask)

    async def drive():
        first_chunk = asyncio.Event()
        sent = {"request": False}

        async def receive():
            if not sent["request"]:
                sent["request"] = True
                return {"type": "http.request", "body": json.dumps({"question": "q"}).encode(), "more_body": False}
            await first_chunk.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                first_chunk.set()

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": f"/api/projects/{project['id']}/ask/stream",
            "raw_path": b"", "query_string": b"", "root_path": "",
            "headers": [(b"host", b"testserver"), (b"content-type", b"application/json")],
            "client": ("127.0.0.1", 1), "server": ("testserver", 80),
        }
        await asyncio.wait_for(main.app(scope, receive, send), timeout=5)

    asyncio.run(drive())
    assert stopped.wait(timeout=3), "generation thread kept running after disconnect"
    assert state["cancelled"] and not state["finished"]
    assert state["deltas"] < 100
