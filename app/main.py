"""FastAPI app: REST API + static front end."""
import asyncio
import csv
import difflib
import hashlib
import io
import json
import re
import threading
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db, embeddings, health, library, llm, openai_client, outputs, podcast, retrieval, wiki, worker
from .config import CFG, data_dir

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_app):
    db.conn()
    for p in db.query("SELECT * FROM projects"):
        library.init_project_folder(p)
    worker.start()
    if (n := podcast.recover_interrupted()):
        print(f"[podcast] marked {n} interrupted podcast job(s) as failed")
    print(f"\n  Literature Lab running at http://{CFG.get('host', '127.0.0.1')}:{CFG['port']}")
    print(
        f"  Data folder: {data_dir()}\n"
        f"  Provider: {CFG.get('llm_provider', 'openai')} | "
        f"auto_ingest={CFG.get('auto_ingest', False)} | "
        f"embed_model={CFG['bridge_embedding_model'] or CFG.get('embed_model') or 'keyword-only'}\n"
    )
    yield


app = FastAPI(title="Literature Lab", lifespan=lifespan)


def project_or_404(pid: int) -> dict:
    p = db.get_project(pid)
    if not p:
        raise HTTPException(404, "Project not found")
    return p


def paper_or_404(pid: int) -> dict:
    p = db.get_paper(pid)
    if not p:
        raise HTTPException(404, "Paper not found")
    return p


# ------------------------------------------------------------ status

@app.get("/healthz")
def healthz():
    try:
        return db.check_storage()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "storage_unavailable"}, status_code=503)


@app.get("/api/status")
def status():
    st = llm.status()
    if isinstance(st.get("openai"), dict):
        st["openai"]["usage_totals"] = db.subscription_usage_summary(limit=1)["totals"]
    return {
        **st,
        **worker.snapshot(),
        "data_dir": str(data_dir()),
        "auto_ingest": bool(CFG.get("auto_ingest", False)),
    }


# ------------------------------------------------------------ llm


class LLMModelIn(BaseModel):
    model: str


class LLMTestIn(BaseModel):
    prompt: str = "Reply with the single word hello."
    instructions: str | None = None
    model: str | None = None


def _require_openai_provider():
    if CFG.get("llm_provider", "openai") != "openai":
        raise HTTPException(409, "Model endpoint is only active when provider is set to 'openai'.")
    return openai_client


def _sse_stream_response(session):
    def _sse():
        try:
            for kind, payload in session.iter_events():
                yield f"event: {kind}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
        except llm.SubscriptionError as exc:
            err_payload = exc.to_dict()
            yield f"event: error\ndata: {json.dumps(err_payload, separators=(',', ':'))}\n\n"
        finally:
            session.close()

    return StreamingResponse(
        _sse(),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def _build_test_messages(body: LLMTestIn) -> list[dict[str, str]]:
    prompt = body.prompt.strip()
    if not prompt:
        raise HTTPException(400, "Prompt is required")
    if len(prompt) > 4000:
        raise HTTPException(400, "Synthetic test prompt must be 4000 characters or fewer")
    messages: list[dict[str, str]] = []
    if body.instructions and body.instructions.strip():
        messages.append({"role": "system", "content": body.instructions.strip()})
    messages.append({"role": "user", "content": prompt})
    return messages


@app.get("/api/llm/models")
def llm_models():
    return _require_openai_provider().fetch_models()


@app.put("/api/llm/model")
def llm_select_model(body: LLMModelIn):
    return _require_openai_provider().select_model(body.model)


class ReasoningIn(BaseModel):
    effort: str


@app.put("/api/llm/reasoning")
def llm_select_reasoning(body: ReasoningIn):
    return _require_openai_provider().select_reasoning_effort(body.effort)


@app.post("/api/llm/resume")
def llm_resume():
    if CFG.get("llm_provider", "openai") == "openai":
        openai_client.resume_usage()
    if not llm.status().get("generation_ready"):
        raise HTTPException(409, "Check the model and provider connection before resuming.")
    resumed = worker.resume_paused()
    return {**status(), "resumed": resumed}


@app.get("/api/llm/usage")
def llm_usage(limit: int = 20):
    return db.subscription_usage_summary(limit=limit)


@app.post("/api/llm/test-stream")
def llm_test_stream(body: LLMTestIn):
    messages = _build_test_messages(body)
    session = _require_openai_provider().open_stream_session(
        messages,
        model=body.model,
        task_type="test_stream",
    )
    return _sse_stream_response(session)


# ------------------------------------------------------------ projects

class ProjectIn(BaseModel):
    name: str
    description: str = ""


@app.get("/api/projects")
def projects():
    rows = db.query("""SELECT p.*, COUNT(x.id) AS n_papers FROM projects p
                       LEFT JOIN papers x ON x.project_id = p.id GROUP BY p.id ORDER BY p.created_at DESC""")
    for r in rows:
        r["folder"] = str(library.project_dir(r))
    return rows


@app.post("/api/projects")
def create_project(body: ProjectIn):
    if not body.name.strip():
        raise HTTPException(400, "Name is required")
    return library.create_project(body.name.strip(), body.description.strip())


@app.patch("/api/projects/{pid}")
def edit_project(pid: int, body: ProjectIn):
    project_or_404(pid)
    db.update("projects", pid, {"name": body.name.strip(), "description": body.description.strip()})
    return db.get_project(pid)


@app.delete("/api/projects/{pid}")
def delete_project(pid: int):
    library.delete_project(project_or_404(pid))
    return {"ok": True}


@app.get("/api/projects/{pid}/schema")
def get_schema(pid: int):
    return {"text": wiki.agents_md(project_or_404(pid))}


class SchemaIn(BaseModel):
    text: str


@app.put("/api/projects/{pid}/schema")
def put_schema(pid: int, body: SchemaIn):
    p = project_or_404(pid)
    (library.project_dir(p) / "AGENTS.md").write_text(body.text, encoding="utf-8")
    return {"ok": True}


# ------------------------------------------------------------ papers

@app.get("/api/projects/{pid}/papers")
def list_papers(pid: int):
    project_or_404(pid)
    if embeddings.enabled():
        return embeddings.papers(pid)
    return db.query("SELECT * FROM papers WHERE project_id = ? ORDER BY added_at DESC, id DESC", (pid,))


def require_bridge():
    if not embeddings.enabled():
        raise HTTPException(409, "Configure an embedding model before building a semantic index.")


@app.post("/api/projects/{pid}/vectors")
def index_vectors(pid: int, paper_id: int | None = None):
    project_or_404(pid)
    require_bridge()
    if paper_id is not None and paper_or_404(paper_id)["project_id"] != pid:
        raise HTTPException(404, "Paper not found in this project")
    queued = sum(worker.enqueue_vectors(p["id"]) for p in embeddings.papers(pid)
                 if (paper_id is None or p["id"] == paper_id) and p["passages"] > p["embedded"])
    return {"queued": queued}


@app.get("/api/projects/{pid}/search")
def search_passages(
    pid: int,
    q: str = "",
    paper_ids: str | None = None,
    k: int = 12,
    per_paper: int = 4,
):
    project_or_404(pid)
    query = q.strip()
    if not query:
        raise HTTPException(400, "Query q is required")
    parsed_ids: list[int] | None = None
    if paper_ids is not None and paper_ids.strip():
        try:
            parsed_ids = [int(x.strip()) for x in paper_ids.split(",") if x.strip()]
        except ValueError:
            raise HTTPException(400, "paper_ids must be comma-separated integers") from None
    clamped_k = max(1, min(k, 50))
    clamped_per_paper = max(1, min(per_paper, 10))
    hits = retrieval.search(pid, query, parsed_ids, k=clamped_k, per_paper=clamped_per_paper)
    return {"query": query, "mode": retrieval.search_mode(), "results": hits}


class AssistedSearchIn(BaseModel):
    q: str
    paper_ids: list[int] | None = None
    semantic: bool = False


@app.post("/api/projects/{pid}/search/hybrid")
def hybrid_search(pid: int, body: AssistedSearchIn):
    project_or_404(pid)
    query = body.q.strip()
    if not query or len(query) > 2000:
        raise HTTPException(400, "Enter a search query of up to 2,000 characters.")
    info = {}
    hits = retrieval.search(pid, query, body.paper_ids, k=12, per_paper=4, semantic_query=query, info=info)
    return {"query": query, "mode": "hybrid" if info.get("hybrid") else "keyword", "results": hits, **info}


@app.post("/api/projects/{pid}/search/assisted")
def assisted_search(pid: int, body: AssistedSearchIn):
    project_or_404(pid)
    query = body.q.strip()
    if not query or len(query) > 2000:
        raise HTTPException(400, "Enter a search query of up to 2,000 characters.")
    available = {r["id"] for r in db.query("SELECT id FROM papers WHERE project_id=?", (pid,))}
    scope = available if body.paper_ids is None else available.intersection(body.paper_ids)
    info = {}
    try:
        hits = retrieval.assisted_search(pid, query, sorted(scope), semantic=body.semantic, info=info) if scope else []
    except llm.SubscriptionError:
        raise
    except llm.LLMError as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"query": query, "mode": "ChatGPT-assisted hybrid" if info.get("hybrid") else "ChatGPT-assisted",
            "results": hits, **info}


def content_disposition(kind: str, filename: str) -> str:
    """RFC 6266/5987 header value. Headers are latin-1, so a non-ASCII name (e.g. a Chinese PDF title)
    goes in filename* and an ASCII fallback in filename; a raw non-ASCII name made the response fail."""
    fallback = re.sub(r'[^A-Za-z0-9._ ()-]+', "_", filename).strip() or "download"
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


def safe_filename(name: str) -> str:
    name = Path(name).name
    stem = re.sub(r"[^\w\-. ]+", "_", Path(name).stem).strip(" .") or "paper"
    return stem[:120] + ".pdf"


@app.post("/api/projects/{pid}/upload")
def upload(pid: int, files: list[UploadFile] = File(...), semantic: bool = False):
    # A plain def runs in the thread pool: hashing, file writes and SQLite calls must not block the event loop.
    project = project_or_404(pid)
    if semantic:
        require_bridge()
    folder = library.papers_dir(project)
    folder.mkdir(parents=True, exist_ok=True)
    added, skipped = [], []
    for f in files:
        data = f.file.read()
        if not data.startswith(b"%PDF"):
            skipped.append({"file": f.filename, "reason": "not a PDF"})
            continue
        sha = hashlib.sha256(data).hexdigest()
        dup = db.one("SELECT title, filename FROM papers WHERE project_id = ? AND sha256 = ?", (pid, sha))
        if dup:
            skipped.append({"file": f.filename, "reason": f"already in project ({dup['title'] or dup['filename']})"})
            continue
        name = safe_filename(f.filename or "paper.pdf")
        target, i = folder / name, 2
        while target.exists():
            target = folder / f"{Path(name).stem} ({i}).pdf"
            i += 1
        target.write_bytes(data)
        paper_id = db.execute(
            "INSERT INTO papers (project_id, filename, sha256, title, added_at, updated_at) VALUES (?,?,?,?,?,?)",
            (pid, target.name, sha, Path(f.filename or name).stem, db.now(), db.now()))
        if semantic:
            db.update("papers", paper_id, {"vector_status": "pending"})
        worker.enqueue_metadata(paper_id)
        added.append(paper_id)
    return {"added": added, "skipped": skipped}


class PaperPatch(BaseModel):
    title: str | None = None
    authors: list[str] | None = None
    journal: str | None = None
    year: int | None = None
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    doi: str | None = None
    abstract: str | None = None
    status: str | None = None
    tags: list[str] | None = None
    notes: str | None = None


@app.get("/api/papers/{pid}")
def get_paper(pid: int):
    return paper_or_404(pid)


@app.patch("/api/papers/{pid}")
def patch_paper(pid: int, body: PaperPatch):
    paper_or_404(pid)
    fields = body.model_dump(exclude_unset=True)
    if "year" in fields or any(k in fields for k in ("title", "authors", "journal", "doi")):
        fields.setdefault("meta_source", "Edited by you")
    db.update("papers", pid, fields)
    paper = db.get_paper(pid)
    # The citekey is built from author, year and title. Rebuild it after a correction, but only while no wiki page
    # uses it yet: after ingest it names the source page and every link to it.
    if any(k in fields for k in ("title", "authors", "year")) and paper["wiki_status"] in ("none", "failed"):
        db.update("papers", pid, {"citekey": library.make_citekey(paper)})
        paper = db.get_paper(pid)
    return paper


@app.delete("/api/papers/{pid}")
def delete_paper(pid: int):
    paper = paper_or_404(pid)
    project = db.get_project(paper["project_id"])
    pdf = library.papers_dir(project) / paper["filename"]
    trash = data_dir() / "trash" / project["slug"]
    trash.mkdir(parents=True, exist_ok=True)
    if pdf.exists():
        pdf.replace(trash / pdf.name)
    if paper["citekey"]:
        src = library.wiki_dir(project) / "sources" / f"{paper['citekey']}.md"
        if src.exists():
            src.replace(trash / src.name)
    db.execute("DELETE FROM papers WHERE id = ?", (pid,))
    wiki.rebuild_index(project)
    wiki.append_log(project, "remove", paper["title"] or paper["filename"])
    return {"ok": True}


class RefreshIn(BaseModel):
    doi: str = ""


@app.post("/api/papers/{pid}/refresh-metadata")
def refresh_metadata(pid: int, body: RefreshIn):
    paper_or_404(pid)
    worker.enqueue_metadata(pid, body.doi.strip())
    return {"ok": True}


@app.post("/api/papers/{pid}/ingest")
def ingest(pid: int, related: bool = True, overview: bool = True, retry_unknown: bool = False):
    paper_or_404(pid)
    try:
        queued = worker.enqueue_ingest(pid, related=related, overview=overview, retry_unknown=retry_unknown)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "queued": queued}


@app.post("/api/projects/{pid}/ingest-pending")
def ingest_pending(pid: int, all: bool = False, related: bool = True, overview: bool = True):
    project_or_404(pid)
    states = "('none', 'failed', 'done')" if all else "('none', 'failed')"
    rows = db.query("SELECT id FROM papers WHERE project_id = ? AND meta_status = 'done' "
                    f"AND wiki_status IN {states}", (pid,))
    queued = sum(worker.enqueue_ingest(r["id"], related=related, overview=overview) for r in rows)
    return {"queued": queued}


@app.get("/api/papers/{pid}/pdf")
def pdf(pid: int):
    paper = paper_or_404(pid)
    path = library.papers_dir(db.get_project(paper["project_id"])) / paper["filename"]
    if not path.exists():
        raise HTTPException(404, "PDF missing")
    return FileResponse(path, media_type="application/pdf",
                        headers={"Content-Disposition": content_disposition("inline", paper["filename"])})


@app.get("/api/projects/{pid}/export")
def export(pid: int, fmt: str = "bibtex"):
    project = project_or_404(pid)
    papers = db.query("SELECT * FROM papers WHERE project_id = ? ORDER BY year, title", (pid,))
    fname = project["slug"]
    if fmt == "bibtex":
        return Response("\n\n".join(library.bibtex(p) for p in papers), media_type="text/plain",
                        headers={"Content-Disposition": content_disposition("attachment", f"{fname}.bib")})
    if fmt == "apa":
        text = "\n\n".join(sorted(library.apa(p).replace("*", "") for p in papers))
        return Response(text, media_type="text/plain",
                        headers={"Content-Disposition": content_disposition("attachment", f"{fname}-references.txt")})
    if fmt == "csv":
        buf = io.StringIO()
        cols = ["citekey", "title", "authors", "year", "journal", "volume", "issue", "pages", "doi", "status",
                "tags", "notes", "filename"]
        w = csv.writer(buf)
        w.writerow(cols)
        for p in papers:
            w.writerow(["; ".join(p[c]) if isinstance(p[c], list) else p[c] for c in cols])
        return Response(buf.getvalue().encode("utf-8-sig"), media_type="text/csv",
                        headers={"Content-Disposition": content_disposition("attachment", f"{fname}.csv")})
    raise HTTPException(400, "fmt must be bibtex, apa or csv")


# ------------------------------------------------------------ wiki

@app.get("/api/projects/{pid}/wiki")
def wiki_pages(pid: int):
    project = project_or_404(pid)
    wiki.rebuild_index(project)
    st = wiki.load_settings(project)
    pages = wiki.list_pages(project)
    return {"pages": pages, "folder": str(library.wiki_dir(project)),
            "page_types": [{"key": t["key"], "title": t["title"], "singular": t["singular"], "enabled": t["enabled"]}
                           for t in st["page_types"]],
            "groups": [{"folder": f, "title": label} for f, label in wiki.folder_labels(st, pages)]}


@app.get("/api/projects/{pid}/wiki/page")
def wiki_page(pid: int, path: str):
    project = project_or_404(pid)
    try:
        p = wiki.resolve_page(project, path)
    except ValueError:
        raise HTTPException(400, "Invalid path")
    if not p.exists():
        raise HTTPException(404, "Page not found")
    text = p.read_text(encoding="utf-8")
    fm, body = wiki.split_frontmatter(text)
    return {"path": path, "meta": fm, "html": wiki.render(project, text), "raw": text}


class AskIn(BaseModel):
    question: str
    semantic: bool = False
    assisted: bool = False
    include_notes: bool = False
    web_search: bool = False
    mode: str = "papers"            # papers | wiki | both
    paper_ids: list[int] | None = None


CITE_RE = re.compile(r"\[(\d{1,2})\]")
# Sanitised HTML always double-quotes attribute values, so this matches whole tags reliably.
TAG_RE = re.compile(r'(<(?:[^>"]|"[^"]*")*>)')


def chat_view(project: dict, chat: dict, ctx: dict | None = None) -> dict:
    cits = {c["n"]: c for c in chat.get("citations") or []}

    def repl(m):
        n = int(m.group(1))
        if n not in cits:
            return m.group(0)
        return f'<button class="cite" data-chat="{int(chat["id"])}" data-n="{n}">{n}</button>'
    # Replace markers in text only: never inside a tag, where "[1]" may be part of an attribute value.
    parts = TAG_RE.split(wiki.render(project, chat["answer"], ctx))
    chat["html"] = "".join(part if i % 2 else CITE_RE.sub(repl, part) for i, part in enumerate(parts))
    return chat


@app.post("/api/projects/{pid}/ask")
def ask(pid: int, body: AskIn):
    project = project_or_404(pid)
    if not body.question.strip():
        raise HTTPException(400, "Empty question")
    if body.mode not in ("papers", "wiki", "both"):
        raise HTTPException(400, "mode must be papers, wiki or both")
    try:
        chat = wiki.ask(project, body.question.strip(), mode=body.mode, paper_ids=body.paper_ids,
                        assisted=body.assisted, include_notes=body.include_notes,
                        semantic=body.semantic, web_search=body.web_search)
    except llm.SubscriptionError:
        raise
    except llm.LLMError as e:
        raise HTTPException(503, str(e))
    return chat_view(project, chat)


class _AskCancelled(Exception):
    """The client went away: stop generating so no quota is spent on an answer nobody will see."""


@app.post("/api/projects/{pid}/ask/stream")
def ask_stream(pid: int, body: AskIn):
    project = project_or_404(pid)
    question = body.question.strip()
    if not question:
        raise HTTPException(400, "Empty question")
    if body.mode not in ("papers", "wiki", "both"):
        raise HTTPException(400, "mode must be papers, wiki or both")

    async def _sse():
        # An async generator, so a client disconnect cancels it at the await below and `finally` runs right away.
        # The generation thread then aborts at its next status/delta event; nothing is saved to the chat history.
        loop = asyncio.get_running_loop()
        events: asyncio.Queue = asyncio.Queue()
        disconnected = threading.Event()

        def put(item) -> None:
            try:
                loop.call_soon_threadsafe(events.put_nowait, item)
            except RuntimeError:  # event loop already closed (shutdown)
                disconnected.set()

        def progress(kind: str, payload: dict) -> None:
            if disconnected.is_set():
                raise _AskCancelled()
            put((kind, payload))

        def _run() -> None:
            try:
                chat = wiki.ask(
                    project,
                    question,
                    mode=body.mode,
                    paper_ids=body.paper_ids,
                    assisted=body.assisted,
                    include_notes=body.include_notes,
                    semantic=body.semantic,
                    web_search=body.web_search,
                    on_status=lambda stage, message: progress("status", {"stage": stage, "message": message}),
                    on_delta=lambda text: progress("delta", {"text": text}),
                )
                put(("done", chat_view(project, chat)))
            except _AskCancelled:
                print(f"[ask] project {pid}: client disconnected; generation stopped, answer not saved")
            except llm.SubscriptionError as exc:
                put(("error", exc.to_dict()))
            except llm.LLMError as exc:
                put(("error", {"code": "ask_error", "detail": str(exc)}))
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                put(("error", {"code": "internal_error", "detail": "Request failed."}))
            finally:
                put(None)

        threading.Thread(target=_run, daemon=True, name=f"ask-stream-{pid}").start()
        try:
            while (item := await events.get()) is not None:
                kind, payload = item
                yield f"event: {kind}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
        finally:
            disconnected.set()

    return StreamingResponse(
        _sse(),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/api/projects/{pid}/chats")
def chats(pid: int):
    project = project_or_404(pid)
    ctx = wiki.render_context(project)
    return [chat_view(project, r, ctx) for r in db.query("SELECT * FROM chats WHERE project_id = ? ORDER BY id", (pid,))]


@app.delete("/api/projects/{pid}/chats")
def clear_chats(pid: int):
    project_or_404(pid)
    db.execute("DELETE FROM chats WHERE project_id = ?", (pid,))
    return {"ok": True}


@app.post("/api/chats/{cid}/save")
def save_chat(cid: int):
    chat = db.one("SELECT * FROM chats WHERE id = ?", (cid,))
    if not chat:
        raise HTTPException(404, "Not found")
    return {"path": wiki.save_answer(db.get_project(chat["project_id"]), chat)}


@app.post("/api/chats/{cid}/to-note")
def chat_to_note(cid: int):
    chat = db.one("SELECT * FROM chats WHERE id = ?", (cid,))
    if not chat:
        raise HTTPException(404, "Not found")
    project = db.get_project(chat["project_id"])
    body = wiki.citations_to_links(project, chat["answer"], chat.get("citations") or [])
    nid = db.execute("INSERT INTO notes (project_id, title, body, kind, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                     (project["id"], chat["question"][:120], body, "answer", db.now(), db.now()))
    return note_view(project, db.one("SELECT * FROM notes WHERE id = ?", (nid,)))


_suggest_cache: dict = {}


@app.get("/api/projects/{pid}/suggestions")
def suggestions(pid: int):
    project_or_404(pid)
    n = db.one("SELECT COUNT(*) AS n FROM papers WHERE project_id = ?", (pid,))["n"]
    cached = _suggest_cache.get(pid)
    if cached and cached[0] == n:
        return cached[1]
    return []


@app.post("/api/projects/{pid}/suggestions")
def generate_suggestions(pid: int):
    project = project_or_404(pid)
    n = db.one("SELECT COUNT(*) AS n FROM papers WHERE project_id = ?", (pid,))["n"]
    try:
        qs = retrieval.suggest_questions(project)
    except llm.SubscriptionError:
        raise
    except llm.LLMError as e:
        raise HTTPException(503, str(e))
    _suggest_cache[pid] = (n, qs)
    return qs


# ------------------------------------------------------------ notes and outputs

def note_view(project: dict, n: dict, ctx: dict | None = None) -> dict:
    n["html"] = wiki.render(project, n["body"], ctx)
    return n


class NoteIn(BaseModel):
    title: str | None = None
    body: str | None = None
    use_as_source: bool | None = None


@app.get("/api/projects/{pid}/notes")
def notes(pid: int):
    project = project_or_404(pid)
    ctx = wiki.render_context(project)
    return [note_view(project, n, ctx) for n in
            db.query("SELECT * FROM notes WHERE project_id = ? ORDER BY updated_at DESC, id DESC", (pid,))]


@app.post("/api/projects/{pid}/notes")
def create_note(pid: int, body: NoteIn):
    project = project_or_404(pid)
    nid = db.execute("INSERT INTO notes (project_id, title, body, kind, use_as_source, created_at, updated_at) "
                     "VALUES (?,?,?,?,?,?,?)", (pid, body.title or "New note", body.body or "", "note",
                                                int(bool(body.use_as_source)), db.now(), db.now()))
    return note_view(project, db.one("SELECT * FROM notes WHERE id = ?", (nid,)))


@app.patch("/api/notes/{nid}")
def patch_note(nid: int, body: NoteIn):
    n = db.one("SELECT * FROM notes WHERE id = ?", (nid,))
    if not n:
        raise HTTPException(404, "Not found")
    fields = body.model_dump(exclude_unset=True)
    if "use_as_source" in fields:
        fields["use_as_source"] = int(bool(fields["use_as_source"]))
    db.update("notes", nid, fields)
    return note_view(db.get_project(n["project_id"]), db.one("SELECT * FROM notes WHERE id = ?", (nid,)))


@app.delete("/api/notes/{nid}")
def delete_note(nid: int):
    if not db.one("SELECT id FROM notes WHERE id = ?", (nid,)):
        raise HTTPException(404, "Not found")
    db.execute("DELETE FROM notes WHERE id = ?", (nid,))
    return {"ok": True}


@app.post("/api/notes/{nid}/to-wiki")
def note_to_wiki(nid: int):
    n = db.one("SELECT * FROM notes WHERE id = ?", (nid,))
    if not n:
        raise HTTPException(404, "Not found")
    project = db.get_project(n["project_id"])
    rel = f"notes/{library.slugify(n['title'], 50)}"
    path = wiki.resolve_page(project, rel)
    wiki.write_page(path, {"type": "note", "title": n["title"], "summary": n["title"],
                           "updated": db.now()[:10], "edited_by_you": True}, f"# {n['title']}\n\n{n['body']}")
    wiki.rebuild_index(project)
    wiki.append_log(project, "file-note", f"[[{rel}]]")
    return {"path": rel}


@app.get("/api/output-kinds")
def output_kinds():
    return outputs.KINDS


class OutputIn(BaseModel):
    kind: str
    paper_ids: list[int] | None = None
    instruction: str = ""


@app.post("/api/projects/{pid}/outputs")
def make_output(pid: int, body: OutputIn):
    project = project_or_404(pid)
    try:
        n = outputs.generate(project, body.kind, body.paper_ids, body.instruction)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except llm.SubscriptionError:
        raise
    except llm.LLMError as e:
        raise HTTPException(503, str(e))
    return note_view(project, n)


# ------------------------------------------------------------ wiki editing

class PageIn(BaseModel):
    path: str
    raw: str = ""
    locked: bool = False
    instruction: str = ""
    title: str = ""
    vid: str = ""


def _wiki_call(fn):
    try:
        return fn()
    except ValueError as e:
        raise HTTPException(400, str(e))
    except FileNotFoundError:
        raise HTTPException(404, "Page not found")
    except llm.SubscriptionError:
        raise
    except llm.LLMError as e:
        raise HTTPException(503, str(e))


@app.put("/api/projects/{pid}/wiki/page")
def wiki_save(pid: int, body: PageIn):
    project = project_or_404(pid)
    return {"path": _wiki_call(lambda: wiki.save_raw(project, body.path, body.raw))}


@app.post("/api/projects/{pid}/wiki/lock")
def wiki_lock(pid: int, body: PageIn):
    project = project_or_404(pid)
    _wiki_call(lambda: wiki.set_locked(project, body.path, body.locked))
    return {"ok": True}


@app.post("/api/projects/{pid}/wiki/revise")
def wiki_revise(pid: int, body: PageIn):
    project = project_or_404(pid)
    if not body.instruction.strip():
        raise HTTPException(400, "Tell AI what to change")
    r = _wiki_call(lambda: wiki.revise(project, body.path, body.instruction.strip()))
    diff = difflib.HtmlDiff(wrapcolumn=70).make_table(r["old"].splitlines(), r["new"].splitlines(),
                                                       "Current", "Proposed", context=True, numlines=2)
    return {**r, "diff": diff, "html": wiki.render(project, r["raw"])}


@app.get("/api/projects/{pid}/wiki/history")
def wiki_history(pid: int, path: str):
    project = project_or_404(pid)
    return _wiki_call(lambda: wiki.history(project, path))


@app.get("/api/projects/{pid}/wiki/version")
def wiki_version(pid: int, path: str, vid: str):
    project = project_or_404(pid)
    raw = _wiki_call(lambda: wiki.read_version(project, path, vid))
    return {"raw": raw, "html": wiki.render(project, raw)}


@app.post("/api/projects/{pid}/wiki/restore")
def wiki_restore(pid: int, body: PageIn):
    project = project_or_404(pid)
    _wiki_call(lambda: wiki.restore_version(project, body.path, body.vid))
    return {"ok": True}


@app.post("/api/projects/{pid}/wiki/rename")
def wiki_rename(pid: int, body: PageIn):
    project = project_or_404(pid)
    return {"path": _wiki_call(lambda: wiki.rename_page(project, body.path, body.title.strip()))}


class MergeIn(BaseModel):
    src: str
    dst: str


@app.post("/api/projects/{pid}/wiki/merge")
def wiki_merge(pid: int, body: MergeIn):
    project = project_or_404(pid)
    return {"path": _wiki_call(lambda: wiki.merge_pages(project, body.src, body.dst))}


@app.post("/api/projects/{pid}/wiki/delete")
def wiki_delete(pid: int, body: PageIn):
    project = project_or_404(pid)
    _wiki_call(lambda: wiki.delete_page(project, body.path))
    return {"ok": True}


class CreateIn(BaseModel):
    title: str
    kind: str = "concepts"
    generate: bool = True


@app.post("/api/projects/{pid}/wiki/create")
def wiki_create(pid: int, body: CreateIn):
    project = project_or_404(pid)
    if not body.title.strip():
        raise HTTPException(400, "Give the page a title")
    return {"path": _wiki_call(lambda: wiki.create_page(project, body.title.strip(), body.kind, body.generate))}


@app.get("/api/projects/{pid}/wiki/settings")
def wiki_settings(pid: int):
    return {**wiki.load_settings(project_or_404(pid)), "templates": wiki.PAGE_TYPE_TEMPLATES}


@app.put("/api/projects/{pid}/wiki/settings")
def put_wiki_settings(pid: int, body: dict):
    project = project_or_404(pid)
    try:
        wiki.save_settings(project, body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    wiki.rebuild_index(project)
    return wiki.load_settings(project)


@app.post("/api/papers/{pid}/reindex")
def reindex(pid: int):
    paper_or_404(pid)
    worker.enqueue_index(pid)
    return {"ok": True}


# Health checks run in a background thread so the page can show live progress (AI can take minutes).
LINT_JOBS: dict[int, dict] = {}
LINT_LOCK = threading.Lock()


def _lint_job_view(project: dict, job: dict) -> dict:
    job = job.copy()  # the worker thread keeps updating the original
    j = {k: v for k, v in job.items() if k not in ("report", "partial")}
    j["elapsed"] = round((job.get("finished") or time.time()) - job["started"])
    text = job.get("report") or job.get("partial")
    j["html"] = wiki.render(project, text) if text else ""
    return j


def _lint_thread(project: dict, job: dict):
    def on_step(stage, **info):
        job["stage"] = stage
        if stage == "structure_done":
            job["partial"] = info.pop("report")
            job["counts"] = info
        elif stage == "model_reading":
            job.update(pages=info["pages"], total_pages=info["total_pages"], model_started=time.time())
            if worker.state.get("wiki"):
                job["note"] = "AI is also busy adding a paper to the wiki, so this check waits its turn."
        elif stage == "model_writing":
            job["chars"] = info["chars"]
            job.pop("note", None)
        elif stage == "saving":
            job["issues"] = info.get("issues", 0)

    try:
        job["report"] = wiki.lint(project, use_llm=job["use_llm"], on_step=on_step)
        job["stage"] = "done"
    except llm.LLMError as e:
        job.update(stage="failed", error=str(e))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        job.update(stage="failed", error=f"Unexpected error: {e}")
    job["finished"] = time.time()
    print(f"[lint] {project['name']}: {job['stage']} after {round(job['finished'] - job['started'])} s")


@app.post("/api/projects/{pid}/lint")
def run_lint(pid: int, use_llm: bool = True):
    project = project_or_404(pid)
    with LINT_LOCK:
        job = LINT_JOBS.get(pid)
        if not job or job["stage"] in ("done", "failed"):
            job = {"stage": "starting", "use_llm": use_llm, "started": time.time(), "finished": None}
            LINT_JOBS[pid] = job
            threading.Thread(target=_lint_thread, args=(project, job), daemon=True).start()
    return _lint_job_view(project, job)


@app.get("/api/projects/{pid}/lint")
def lint_status(pid: int):
    """The running or last health check of this session, or else the last saved report."""
    project = project_or_404(pid)
    job = LINT_JOBS.get(pid)
    if job:
        return _lint_job_view(project, job)
    f = library.wiki_dir(project) / "lint-report.md"
    if f.exists():
        return {"stage": "saved", "html": wiki.render(project, f.read_text(encoding="utf-8")),
                "saved_at": f.stat().st_mtime}
    return {"stage": "none", "html": ""}


class HealthIn(BaseModel):
    action: str = ""
    page: str = ""
    raw: str = ""
    title: str = ""
    kind: str = ""
    status: str = ""
    ids: list[str] = []


def _health_call(fn):
    try:
        return fn()
    except KeyError as e:
        raise HTTPException(404, str(e).strip("'\""))
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(400, str(e) or "Page not found")
    except llm.SubscriptionError:
        raise
    except llm.LLMError as e:
        raise HTTPException(503, str(e))


@app.get("/api/projects/{pid}/health")
def health_view(pid: int):
    return health.view(project_or_404(pid))


@app.post("/api/projects/{pid}/health/fix-safe")
def health_fix_safe(pid: int, body: HealthIn):
    project = project_or_404(pid)
    r = health.apply_safe(project, body.ids)
    return {**r, **health.view(project)}


@app.post("/api/projects/{pid}/health/{fid}/preview")
def health_preview(pid: int, fid: str, body: HealthIn):
    project = project_or_404(pid)
    r = _health_call(lambda: health.preview(project, fid, body.action, body.page))
    if r["kind"] == "page":
        r["diff"] = difflib.HtmlDiff(wrapcolumn=70).make_table(r["old"].splitlines(), r["new"].splitlines(),
                                                                "Current", "Proposed", context=True, numlines=2)
        r["html"] = wiki.render(project, r["raw"])
    return r


@app.post("/api/projects/{pid}/health/{fid}/apply")
def health_apply(pid: int, fid: str, body: HealthIn):
    project = project_or_404(pid)
    r = _health_call(lambda: health.apply(project, fid, body.action, body.raw, body.page, body.title, body.kind))
    return {**r, **health.view(project)}


@app.post("/api/projects/{pid}/health/{fid}/status")
def health_status(pid: int, fid: str, body: HealthIn):
    project = project_or_404(pid)
    if body.status not in ("open", "dismissed"):
        raise HTTPException(400, "Unknown status")
    _health_call(lambda: health.set_status(project, fid, body.status))
    return health.view(project)


@app.post("/api/projects/{pid}/backfill-links")
def backfill_links(pid: int):
    project_or_404(pid)
    if not db.one("SELECT 1 FROM papers WHERE project_id = ? AND wiki_status = 'done'", (pid,)):
        raise HTTPException(409, "No papers are in the wiki yet.")
    if not llm.status().get("generation_ready"):
        raise HTTPException(409, "Check the model and provider connection first.")
    return {"queued": worker.enqueue_backfill(pid), **worker.backfill_status(pid)}


@app.get("/api/projects/{pid}/backfill-links")
def backfill_links_status(pid: int):
    project_or_404(pid)
    return worker.backfill_status(pid)


@app.post("/api/projects/{pid}/rebuild-overview")
def rebuild_overview(pid: int):
    project = project_or_404(pid)
    try:
        wiki.update_overview(project)
    except llm.SubscriptionError:
        raise
    except llm.LLMError as e:
        raise HTTPException(503, str(e))
    wiki.rebuild_index(project)
    return {"ok": True}


# ---------------------------------------------------------------- podcasts


class PodcastIn(BaseModel):
    paper_ids: list[int] | None = None
    minutes: int = 10
    focus: str = ""
    style: str = "accessible"
    accent: str = "american"
    host_f: str = "Sarah"
    host_m: str = "Tom"
    review_first: bool = False


class ScriptIn(BaseModel):
    title: str = ""
    lines: list[dict]


def _pod(fn):
    try:
        return fn()
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/podcast-options")
def podcast_options():
    return {"lengths": podcast.LENGTHS, "styles": list(podcast.STYLES), "accents": list(podcast.ACCENTS),
            **podcast.tts_status()}


@app.get("/api/projects/{pid}/podcasts")
def podcasts(pid: int):
    return podcast.list_podcasts(project_or_404(pid))


@app.post("/api/projects/{pid}/podcasts")
def new_podcast(pid: int, body: PodcastIn):
    project = project_or_404(pid)
    return _pod(lambda: podcast.create(project, body.paper_ids, body.minutes, body.focus, body.style, body.accent,
                                       body.host_f, body.host_m, body.review_first))


@app.get("/api/projects/{pid}/podcasts/{pod}")
def get_podcast(pid: int, pod: str):
    return _pod(lambda: podcast.get(project_or_404(pid), pod))


@app.put("/api/projects/{pid}/podcasts/{pod}/script")
def put_podcast_script(pid: int, pod: str, body: ScriptIn):
    project = project_or_404(pid)
    _pod(lambda: podcast.save_script(project, pod, body.title, body.lines))
    return {"ok": True}


@app.post("/api/projects/{pid}/podcasts/{pod}/record")
def record_podcast(pid: int, pod: str):
    project = project_or_404(pid)
    return _pod(lambda: podcast.record(project, pod))


@app.delete("/api/projects/{pid}/podcasts/{pod}")
def delete_podcast(pid: int, pod: str):
    project = project_or_404(pid)
    _pod(lambda: podcast.delete(project, pod))
    return {"ok": True}


@app.get("/api/projects/{pid}/podcasts/{pod}/audio")
def podcast_audio(pid: int, pod: str, download: bool = False):
    project = project_or_404(pid)
    f = _pod(lambda: podcast.audio_path(project, pod))
    if not f:
        raise HTTPException(404, "No audio yet")
    meta = podcast.get(project, pod)
    name = re.sub(r"[^A-Za-z0-9 _-]+", "", meta.get("title", "podcast")).strip()[:60] or "podcast"
    return FileResponse(f, media_type="audio/mpeg" if f.suffix == ".mp3" else "audio/wav",
                        filename=f"{name}{f.suffix}" if download else None)


@app.get("/api/projects/{pid}/podcasts/{pod}/transcript")
def podcast_transcript(pid: int, pod: str):
    project = project_or_404(pid)
    txt = _pod(lambda: podcast.transcript(project, pod))
    return PlainTextResponse(txt, headers={"Content-Disposition": content_disposition("attachment", f"transcript-{pod}.txt")})


NO_CACHE = {"Cache-Control": "no-cache, must-revalidate"}
# Defence in depth against injected markup: no inline or third-party scripts, no plugins, no external images.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "media-src 'self'; frame-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
       "form-action 'self'; frame-ancestors 'self'")
STATIC_VERSIONED = ("boot.js", "app.js", "style.css")


@app.get("/", include_in_schema=False)
def index():
    # Version the script and stylesheet by their modification time, so the browser never keeps using
    # an old copy after the app is updated.
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for name in STATIC_VERSIONED:
        v = int((STATIC / name).stat().st_mtime)
        html = re.sub(rf'/static/{re.escape(name)}(\?v=[^"]*)?"', f'/static/{name}?v={v}"', html)
    return Response(html, media_type="text/html", headers={**NO_CACHE, "Content-Security-Policy": CSP})


UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _cross_site(request) -> bool:
    """True for a browser request sent from another site.

    Browsers attach cached Basic Auth credentials to cross-site form posts, and form posts (query-string
    or multipart endpoints such as upload and ingest) bypass FastAPI's JSON content-type check. Non-browser
    clients (curl, scripts, tests) send neither header and are unaffected.
    """
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin is None:
        return False
    if origin == "null":
        return True
    hosts = {h.strip().lower() for h in (request.headers.get("host", ""),
                                          request.headers.get("x-forwarded-host", "")) if h.strip()}
    return urlsplit(origin).netloc.lower() not in hosts


@app.middleware("http")
async def reject_cross_site_writes(request, call_next):
    if request.method in UNSAFE_METHODS and _cross_site(request):
        return JSONResponse({"detail": "Cross-site request rejected."}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def no_stale_static(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers.update(NO_CACHE)
    return response


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.exception_handler(llm.LLMError)
async def llm_error(_req, exc):
    if isinstance(exc, llm.SubscriptionError):
        return JSONResponse(exc.to_dict(), status_code=exc.http_status)
    return PlainTextResponse(str(exc), status_code=503)
