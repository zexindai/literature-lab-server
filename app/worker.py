"""Background queues: local metadata & page indexing plus explicit-start wiki ingest."""
import json
import queue
import threading
import time
import traceback
from datetime import datetime, timedelta

from . import db, embeddings, library, llm, metadata, openai_client, retrieval, wiki
from .config import CFG

meta_q: "queue.Queue[tuple[int, str]]" = queue.Queue()
wiki_q: "queue.Queue[int]" = queue.Queue()
index_q: "queue.Queue[int]" = queue.Queue()
vector_q: "queue.Queue[int]" = queue.Queue()
state = {
    "meta": None,
    "wiki": None,
    "wiki_step": "",
    "index": None,
    "index_step": "",
    "vector": None,
    "vector_step": "",
    "backfill": None,
    "embed": "keyword-only",
}

_started_lock = threading.Lock()
_started = False
_busy_cond = threading.Condition()


def enqueue_index(paper_id: int):
    with _busy_cond:
        db.update("papers", paper_id, {"index_status": "queued"})
        index_q.put(paper_id)
        _busy_cond.notify_all()


def _index_loop():
    while True:
        pid = index_q.get()
        try:
            with _busy_cond:
                state["index"] = pid
            if db.get_paper(pid):
                db.update("papers", pid, {"index_status": "running"})
                try:
                    retrieval.index_paper(pid, lambda s: state.__setitem__("index_step", s))
                    if (db.get_paper(pid) or {}).get("vector_status") == "pending":
                        enqueue_vectors(pid)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
                    if db.get_paper(pid):
                        db.update("papers", pid, {"index_status": "failed"})
        finally:
            index_q.task_done()
            with _busy_cond:
                state["index"] = None
                state["index_step"] = ""
                _busy_cond.notify_all()


def enqueue_vectors(pid):
    with _busy_cond:
        paper = db.get_paper(pid)
        if not paper or paper["index_status"] != "done" or paper["vector_status"] in ("queued", "running"):
            return False
        db.update("papers", pid, {"vector_status": "queued", "vector_error": ""})
        vector_q.put(pid)
        _busy_cond.notify_all()
        return True


def _vector_loop():
    while True:
        pid = vector_q.get()
        try:
            with _busy_cond:
                state["vector"] = pid
            if not db.get_paper(pid):
                continue
            db.update("papers", pid, {"vector_status": "running"})
            embeddings.build(pid, lambda s: state.__setitem__("vector_step", s))
            db.update("papers", pid, {"vector_status": "done", "vector_error": ""})
        except Exception as exc:
            if not isinstance(exc, embeddings.BridgeError):
                traceback.print_exc()
            error = str(exc) if isinstance(exc, embeddings.BridgeError) else "Semantic indexing failed."
            db.update("papers", pid, {"vector_status": "failed", "vector_error": error})
        finally:
            vector_q.task_done()
            with _busy_cond:
                state["vector"] = None
                state["vector_step"] = ""
                _busy_cond.notify_all()


def _embed_setup():
    if embeddings.enabled():
        state["embed"] = "openai"
        return
    want = (CFG.get("embed_model") or "").strip()
    if not want:
        state["embed"] = "keyword-only"
        return
    state["embed"] = llm.ensure_embed_model()
    retrieval.reset_embed_check()
    if state["embed"] == "ready":
        # Vectors from a different model are not comparable (and may differ in size): drop and rebuild them.
        # An install without a recorded model adopts the current one rather than re-embedding everything.
        previous = db.get_setting("local_embed_model")
        if previous and previous != want:
            print(f"[embed] Local embedding model changed ({previous} -> {want}); rebuilding passage vectors")
            db.execute("UPDATE chunks SET embedding = NULL WHERE embedding IS NOT NULL")
        if previous != want:
            db.set_setting("local_embed_model", want)
        for row in db.query("SELECT DISTINCT paper_id FROM chunks WHERE embedding IS NULL AND paper_id IS NOT NULL"):
            enqueue_index(row["paper_id"])


def enqueue_metadata(paper_id: int, doi_override: str = ""):
    with _busy_cond:
        db.update("papers", paper_id, {"meta_status": "pending"})
        meta_q.put((paper_id, doi_override))
        _busy_cond.notify_all()


_queue_lock = threading.RLock()


def enqueue_ingest(paper_id: int, *, related=True, overview=True, retry_unknown=False):
    with _queue_lock:
        paper = db.get_paper(paper_id)
        if not paper or paper["wiki_status"] in ("running", "queued"):
            return False
        if paper["wiki_status"] == "unknown" and not retry_unknown:
            raise ValueError("Confirm retry of the unknown result first. It may use quota again.")
        if paper["wiki_status"] == "done":
            db.execute("DELETE FROM wiki_steps WHERE paper_id=?", (paper_id,))
        db.update("papers", paper_id, {"wiki_status": "queued", "wiki_error": "", "wiki_pause": "",
                                       "wiki_related": int(related), "wiki_overview": int(overview)})
        wiki_q.put(paper_id)
        return True


def resume_paused():
    with _queue_lock:
        rows = db.query("SELECT id FROM papers WHERE wiki_status='paused' ORDER BY id")
        for row in rows:
            db.update("papers", row["id"], {"wiki_status": "queued", "wiki_error": "", "wiki_pause": ""})
            wiki_q.put(row["id"])
        return len(rows)


# Pauses that clear by themselves (a usage window or a rate limit). Others (sign-in, model choice, connection)
# need the user and are never resumed automatically.
AUTO_RESUMABLE = {"manage_usage", "retry_later"}
MIN_AUTO_RESUME_MINUTES = 5


def auto_resume_minutes() -> int:
    try:
        n = int(CFG.get("auto_resume_minutes") or 0)
    except (TypeError, ValueError):
        return 0
    return max(n, MIN_AUTO_RESUME_MINUTES) if n > 0 else 0


def auto_resume_tick(now: datetime | None = None) -> int:
    """Resume limit-paused wiki jobs once the configured time has passed since the last pause.

    While the limit still applies, the first request is rejected before any generation (no quota used) and the
    queue pauses again, so retrying on a timer is cheap. Returns the number of papers put back in the queue."""
    minutes = auto_resume_minutes()
    if not minutes:
        return 0
    now = now or datetime.now()
    due = timedelta(minutes=minutes)
    rows = db.query("SELECT wiki_pause, updated_at FROM papers WHERE wiki_status='paused'")
    papers_due = bool(rows) and all(r["wiki_pause"] in AUTO_RESUMABLE for r in rows) and (
        now - max(datetime.fromisoformat(r["updated_at"]) for r in rows if r["updated_at"]) >= due)
    backfills_due = []
    for r in db.query("SELECT key, value FROM app_settings WHERE key LIKE ?", (BACKFILL_PAUSE_KEY + "%",)):
        info = json.loads(r["value"] or "{}")
        if info.get("action") in AUTO_RESUMABLE and now - datetime.fromisoformat(info["at"]) >= due:
            backfills_due.append(int(r["key"][len(BACKFILL_PAUSE_KEY):]))
    if not papers_due and not backfills_due:
        return 0
    if CFG.get("llm_provider", "openai") == "openai":
        openai_client.resume_usage()
    if not llm.status().get("generation_ready"):
        return 0
    n = resume_paused() if papers_due else 0
    for project_id in backfills_due:
        db.delete_setting(BACKFILL_PAUSE_KEY + str(project_id))
        if db.get_project(project_id) and enqueue_backfill(project_id):
            n += 1
    print(f"[wiki] auto-resumed {n} job(s) paused by a usage or rate limit ({minutes} min after the pause)")
    return n


def _auto_resume_loop():
    while True:
        time.sleep(60)
        try:
            auto_resume_tick()
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def _pause_queue(pid, reason, message):
    # The DB is authoritative. Stale queue entries are harmless and drained without inference.
    with _queue_lock:
        db.execute("""UPDATE papers SET wiki_status='paused', wiki_pause=?, wiki_error=?, updated_at=?
                      WHERE id=? OR wiki_status='queued'""", (reason, message, db.now(), pid))


def _meta_loop():
    while True:
        pid, doi = meta_q.get()
        try:
            with _busy_cond:
                state["meta"] = pid
            paper = db.get_paper(pid)
            if paper is not None:
                try:
                    project = db.get_project(paper["project_id"])
                    m = metadata.extract(library.papers_dir(project) / paper["filename"], doi_override=doi)
                    fields = {
                        k: v
                        for k, v in m.items()
                        if k
                        in {
                            "title",
                            "authors",
                            "journal",
                            "year",
                            "volume",
                            "issue",
                            "pages",
                            "doi",
                            "url",
                            "abstract",
                            "meta_source",
                        }
                        and v not in (None, "")
                    }
                    fields["meta_status"] = "done"
                    db.update("papers", pid, fields)
                    if db.get_paper(pid)["index_status"] in (None, "none", "failed"):
                        enqueue_index(pid)
                    paper = db.get_paper(pid)
                    if paper["wiki_status"] in ("none", "failed") or not paper["citekey"]:
                        db.update("papers", pid, {"citekey": library.make_citekey(paper)})
                    if paper["doi"]:
                        dup = db.one(
                            "SELECT id, title FROM papers WHERE project_id = ? AND id != ? AND lower(doi) = lower(?)",
                            (paper["project_id"], pid, paper["doi"]),
                        )
                        if dup:
                            db.update(
                                "papers",
                                pid,
                                {
                                    "notes": (paper["notes"] + "\n" if paper["notes"] else "")
                                    + f"Possible duplicate of: {dup['title']}"
                                },
                            )
                    if CFG.get("auto_ingest", False) and db.get_paper(pid)["wiki_status"] == "none":
                        enqueue_ingest(pid)
                except Exception as e:  # noqa: BLE001
                    traceback.print_exc()
                    db.update("papers", pid, {"meta_status": "failed", "meta_source": f"Error: {e}"})
        finally:
            meta_q.task_done()
            with _busy_cond:
                state["meta"] = None
                _busy_cond.notify_all()


def _run_wiki(pid):
    with _queue_lock:
        paper = db.get_paper(pid)
        if not paper or paper["wiki_status"] != "queued":
            return
        state["wiki"] = pid
        db.update("papers", pid, {"wiki_status": "running"})

    def progress(step):
        state["wiki_step"] = step

    try:
        wiki.ingest_paper(pid, progress)
    except llm.SubscriptionError as exc:
        uncertain = exc.action == "check_result" or exc.partial_received or exc.code in (
            "result_unknown", "invalid_response_stream", "response_incomplete")
        if exc.action == "manage_usage" or (not uncertain and exc.action in (
                "authorize", "reauthorize", "retry_later", "start_oauth_service", "select_model",
                "check_account", "check_permissions")):
            _pause_queue(pid, exc.action, str(exc))
            return
        db.update("papers", pid, {"wiki_status": "unknown" if uncertain else "failed", "wiki_error": str(exc)})
    except llm.LLMError as exc:
        db.update("papers", pid, {"wiki_status": "failed", "wiki_error": str(exc)})
    else:
        db.update("papers", pid, {"wiki_status": "done", "wiki_error": "", "wiki_pause": ""})
        db.execute("DELETE FROM wiki_steps WHERE paper_id=?", (pid,))


# Backfill jobs (link earlier papers to newer pages) share the wiki queue, so they never run alongside an ingest
# that writes the same pages. Job state is kept in memory: a restart simply forgets a finished report.
BACKFILL: dict[int, dict] = {}
# A backfill paused by a usage or rate limit is also recorded in app_settings, so auto-resume survives a restart.
BACKFILL_PAUSE_KEY = "backfill_paused:"


def backfill_status(project_id: int) -> dict:
    job = BACKFILL.get(project_id)
    out = dict(job) if job else {"stage": "none"}
    if out["stage"] == "none" and db.get_setting(BACKFILL_PAUSE_KEY + str(project_id)):
        out = {"stage": "paused", "error": "Paused by a usage or rate limit before the last restart."}
    out["auto_resume_minutes"] = auto_resume_minutes()
    return out


def enqueue_backfill(project_id: int) -> bool:
    with _queue_lock:
        job = BACKFILL.get(project_id)
        if job and job["stage"] in ("queued", "running"):
            return False
        BACKFILL[project_id] = {"stage": "queued", "step": "", "report": None, "error": "",
                                "queued_at": time.time(), "finished_at": None}
        wiki_q.put(("backfill", project_id))
        return True


def _run_backfill(project_id: int):
    job = BACKFILL[project_id]
    project = db.get_project(project_id)
    if project is None:
        job.update(stage="failed", error="Project not found.")
        return
    job["stage"] = "running"
    state["backfill"] = project_id
    key = BACKFILL_PAUSE_KEY + str(project_id)
    try:
        job["report"] = wiki.backfill_links(project, lambda s: job.__setitem__("step", s))
        job["stage"] = "done"
        db.delete_setting(key)
    except llm.SubscriptionError as exc:
        job.update(stage="paused", error=str(exc))
        if exc.action in AUTO_RESUMABLE:
            db.set_setting(key, json.dumps({"at": db.now(), "action": exc.action}))
        else:
            db.delete_setting(key)
    except llm.LLMError as exc:
        job.update(stage="failed", error=str(exc))
        db.delete_setting(key)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        job.update(stage="failed", error="Linking failed. Check the server log.")
        db.delete_setting(key)
    finally:
        job.update(step="", finished_at=time.time())
        state["backfill"] = None


def _wiki_loop():
    while True:
        item = wiki_q.get()
        if isinstance(item, tuple) and item[0] == "backfill":
            try:
                _run_backfill(item[1])
            finally:
                wiki_q.task_done()
            continue
        pid = item
        try:
            _run_wiki(pid)
        except Exception as exc:
            traceback.print_exc()
            llm.audit_event(task_type="wiki", status="failed", error_code=type(exc).__name__)
            db.update("papers", pid, {"wiki_status": "failed", "wiki_error": "Wiki build failed. Review the paper and settings."})
        finally:
            state["wiki"] = None
            state["wiki_step"] = ""
            wiki_q.task_done()


def recover_on_startup() -> None:
    """Recover local queues on startup and mark interrupted LLM tasks as unknown (never auto-replayed)."""
    db.execute("""UPDATE papers SET vector_status='paused', vector_error='Interrupted. Resume missing passages.'
                  WHERE vector_status IN ('pending','queued','running')""")
    for row in db.query("SELECT id FROM papers WHERE wiki_status = 'running' ORDER BY id"):
        db.update(
            "papers",
            row["id"],
            {
                "wiki_status": "unknown",
                "wiki_error": "Previous analysis was interrupted; review before retrying.",
            },
        )
    for row in db.query("SELECT id FROM papers WHERE meta_status = 'pending' ORDER BY id"):
        meta_q.put((row["id"], ""))
    for row in db.query(
        "SELECT id FROM papers WHERE index_status IN ('none', 'queued', 'running') OR index_status IS NULL ORDER BY id"
    ):
        enqueue_index(row["id"])
    queued = db.query("SELECT id FROM papers WHERE wiki_status='queued' ORDER BY id")
    if queued:
        if llm.status().get("generation_ready"):
            for row in queued:
                wiki_q.put(row["id"])
        else:
            _pause_queue(queued[0]["id"], "check_connection", "Check the provider and resume the queue.")
    with _busy_cond:
        _busy_cond.notify_all()


def wait_idle(timeout: float = 10.0) -> bool:
    """Wait until local metadata and indexing queues are empty and idle."""
    deadline = time.monotonic() + timeout
    with _busy_cond:
        while (
            meta_q.unfinished_tasks
            or index_q.unfinished_tasks
            or vector_q.unfinished_tasks
            or state["meta"] is not None
            or state["index"] is not None
        ):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _busy_cond.wait(timeout=min(remaining, 0.05))
        return True


def start():
    global _started
    with _started_lock:
        if _started:
            return
        _started = True
        recover_on_startup()
        threading.Thread(target=_meta_loop, daemon=True, name="metadata").start()
        threading.Thread(target=_wiki_loop, daemon=True, name="wiki").start()
        threading.Thread(target=_index_loop, daemon=True, name="index").start()
        threading.Thread(target=_vector_loop, daemon=True, name="vectors").start()
        threading.Thread(target=_embed_setup, daemon=True, name="embed-setup").start()
        threading.Thread(target=_auto_resume_loop, daemon=True, name="auto-resume").start()


def snapshot() -> dict:
    cur = db.get_paper(state["wiki"]) if state["wiki"] else None
    return {
        "metadata_queue": meta_q.qsize() + (1 if state["meta"] else 0),
        "wiki_paused": db.one("SELECT count(*) AS n FROM papers WHERE wiki_status='paused'")["n"],
        "wiki_queue": wiki_q.qsize() + (1 if state["wiki"] else 0),
        "index_queue": index_q.qsize() + (1 if state["index"] else 0),
        "index_step": state["index_step"],
        "embed_model": state["embed"],
        "vector_queue": vector_q.unfinished_tasks,
        "auto_resume_minutes": auto_resume_minutes(),
        "backfill_running": state["backfill"],
        "vector_step": state["vector_step"],
        "wiki_current": (
            {
                "id": cur["id"],
                "title": cur["title"] or cur["filename"],
                "project_id": cur["project_id"],
                "step": state["wiki_step"],
            }
            if cur
            else None
        ),
    }
