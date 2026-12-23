"""Health check findings the researcher can act on.

Every check turns its results into findings (health.json in the project folder). Each finding has a short text,
the pages it is about and the actions that fit it. Simple actions (repoint or unlink a broken link, link an orphan
page where other pages mention it, retry a paper, look up metadata again) are applied directly after a preview;
actions that need AI (create a missing page, strengthen a thin page, fix a contradiction or weak claim) return a
proposal first, and nothing is saved until the researcher accepts it. A finding stays in the list as "fixed" or
"dismissed" until the next check.
"""
import difflib
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from . import db, library, llm, wiki

LOCK = wiki.WRITE_LOCK

# Actions that change little, are easy to undo (page history) and need no judgement: "Fix the safe ones" uses them.
# Never include actions that send paper content to the model (e.g. retry_paper): those stay an explicit click.
SAFE = {"relink", "link_mentions", "refresh_meta"}

GROUPS = {"links": "Links and pages", "papers": "Papers", "content": "AI review: content",
          "ideas": "AI review: gaps and questions"}


def _path(project: dict) -> Path:
    return library.project_dir(project) / "health.json"


def load(project: dict) -> dict:
    p = _path(project)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {"findings": [], "checked_at": None, "reviewed_at": None}


def _save(project: dict, data: dict):
    with LOCK:
        _path(project).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _fid(*parts) -> str:
    return hashlib.sha1("|".join(str(x) for x in parts).encode()).hexdigest()[:12]


def _act(key: str, label: str, **extra) -> dict:
    return {"key": key, "label": label, "safe": key in SAFE, **extra}


# ------------------------------------------------------------------ building findings


def _title_from_slug(t: str) -> str:
    t = t.split("/")[-1].replace("-", " ").strip()
    return t[:1].upper() + t[1:]


def best_match(target: str, known: set[str], titles: dict[str, str]) -> str | None:
    """The existing page a broken link most likely meant (same folder preferred), or None."""
    folder = target.split("/")[0] if "/" in target else ""
    cands = [k for k in known if k not in wiki.SPECIAL and (not folder or k.startswith(folder + "/"))] or list(known)
    best, score = None, 0.0
    for k in cands:
        a, b = target.split("/")[-1], k.split("/")[-1]
        r = difflib.SequenceMatcher(None, a, b).ratio()
        if len(a) >= 12 and (b.startswith(a) or a.startswith(b)):
            r = max(r, 0.95)
        r = max(r, difflib.SequenceMatcher(None, a.replace("-", " "), titles.get(k, "").lower()).ratio())
        if r > score:
            best, score = k, r
    return best if score >= 0.8 else None


def _mentions(project: dict, rel: str, title: str) -> list[str]:
    """Pages that mention an orphan page's title in plain text (not already as a link)."""
    if len(title) < 4:
        return []
    w = library.wiki_dir(project)
    pat = re.compile(r"(?<![\w\[|])" + re.escape(title) + r"(?![\w\]])", re.I)
    hits = []
    for p in wiki.list_pages(project):
        if p["path"] in ("index", "log", "lint-report") or p["path"] == rel:
            continue
        _, body = wiki.read_page(w / f"{p['path']}.md")
        if pat.search(wiki.LINK_RE.sub("", body)):
            hits.append(p["path"])
    return hits[:5]


def structural_findings(project, pages, broken, orphans, thin, not_ingested, missing_meta) -> list[dict]:
    known = {p["path"] for p in pages}
    titles = {p["path"]: p["title"] for p in pages}
    out = []
    for page, target in broken:
        m = best_match(target, known, titles)
        acts = []
        if m:
            acts.append(_act("relink", f"Point to “{titles.get(m, m)}”", target=m))
        acts.append(_act("unlink", "Make it plain text"))
        acts.append(_act("create", "Create this page with AI", title=_title_from_slug(target),
                         kind=target.split("/")[0] if "/" in target else "concepts"))
        out.append({"id": _fid("broken", page, target), "group": "links", "kind": "broken_link",
                    "text": f"A link to a page that does not exist: “{_title_from_slug(target)}”",
                    "detail": ("It probably meant an existing page." if m else
                               "No existing page looks like it. Create the page, or keep the words without the link."),
                    "pages": [page], "data": {"page": page, "target": target}, "actions": acts})
    for o in orphans:
        mentions = _mentions(project, o, titles.get(o, ""))
        acts = []
        if mentions:
            acts.append(_act("link_mentions", f"Link it where {len(mentions)} page{'s mention' if len(mentions) > 1 else ' mentions'} it",
                             pages=mentions))
        acts += [_act("open", "Open page"), _act("delete", "Delete page")]
        out.append({"id": _fid("orphan", o), "group": "links", "kind": "orphan",
                    "text": f"No other page links to “{titles.get(o, o)}”",
                    "detail": (f"It is mentioned on {len(mentions)} page(s) without a link." if mentions else
                               "Nothing mentions it either. Link it from a related page, or delete it if it is not useful."),
                    "pages": [o], "data": {"page": o}, "actions": acts})
    for t in thin:
        n = len(t["sources"] or [])
        out.append({"id": _fid("thin", t["path"]), "group": "links", "kind": "thin",
                    "text": f"“{t['title']}” rests on {'only one paper' if n == 1 else 'no paper'}",
                    "detail": "AI can search your other papers for passages on this topic and propose additions.",
                    "pages": [t["path"]], "data": {"page": t["path"]},
                    "actions": [_act("strengthen", "Find support in my other papers"), _act("open", "Open page")]})
    for p in not_ingested:
        name = p["title"] or p["filename"]
        status = p["wiki_status"] or "none"
        acts = [] if status in ("queued", "running") else [_act("retry_paper", "Try again" if status == "failed" else "Add to wiki")]
        acts.append(_act("open_paper", "Open paper"))
        out.append({"id": _fid("paper", p["id"]), "group": "papers", "kind": "not_ingested",
                    "text": f"Not in the wiki yet: {name}",
                    "detail": {"failed": "Adding it to the wiki failed" + (f": {p['wiki_error'][:200]}" if p.get("wiki_error") else "."),
                               "queued": "Waiting in the queue.", "running": "Being added right now."}.get(status, "Not added yet."),
                    "pages": [], "data": {"paper_id": p["id"]}, "actions": acts})
    for p in missing_meta:
        miss = " and ".join(x for x, v in (("DOI", p["doi"]), ("year", p["year"])) if not v)
        out.append({"id": _fid("meta", p["id"]), "group": "papers", "kind": "missing_meta",
                    "text": f"Missing {miss}: {p['title'] or p['filename']}", "detail": "",
                    "pages": [], "data": {"paper_id": p["id"]},
                    "actions": [_act("refresh_meta", "Look it up again"), _act("open_paper", "Edit details")]})
    return out


def _quoted_term(text: str) -> str:
    m = re.search(r"[‘'“\"]([^’'”\"]{3,60})[’'”\"]", text)
    return m.group(1).strip() if m else ""


def model_findings(issues: list[dict], questions: list[str], known: set[str]) -> list[dict]:
    out = []
    for i in issues:
        kind, desc = i.get("kind", "suggestion"), (i.get("description") or "").strip()
        if not desc:
            continue
        pages = [p for p in (x.strip("[]").removesuffix(".md") for x in i.get("pages") or []) if p in known]
        fid = _fid("model", kind, desc)
        if kind == "missing_concept":
            acts = [_act("create", "Create this page with AI", title=_quoted_term(desc), kind="concepts")]
        elif kind in ("contradiction", "stale_or_weak_claim", "missing_link", "suggestion"):
            acts = [_act("revise", "Fix with AI")] if pages else []
        else:  # gap
            acts = [_act("ask", "Ask my papers"), _act("note", "Save as note")]
        label = {"contradiction": "Contradiction", "stale_or_weak_claim": "Weak or unsupported claim",
                 "missing_concept": "Missing page", "missing_link": "Missing cross-link",
                 "gap": "Gap in the literature", "suggestion": "Suggestion"}.get(kind, "Suggestion")
        out.append({"id": fid, "group": "ideas" if kind == "gap" else "content", "kind": kind, "label": label,
                    "text": desc, "detail": "", "pages": pages, "data": {}, "actions": acts, "model": True})
    for q in questions:
        if q.strip():
            out.append({"id": _fid("question", q), "group": "ideas", "kind": "question", "label": "Question to investigate",
                        "text": q.strip(), "detail": "", "pages": [], "data": {}, "model": True,
                        "actions": [_act("ask", "Ask my papers"), _act("note", "Save as note")]})
    return out


def record(project: dict, findings: list[dict], full: bool):
    """Saves a check's findings. Keeps what the researcher dismissed; a quick check keeps AI's last review."""
    old = load(project)
    prev = {f["id"]: f for f in old["findings"]}
    new_ids = {f["id"] for f in findings}
    for f in findings:
        p = prev.get(f["id"])
        f["status"] = "dismissed" if p and p.get("status") == "dismissed" else "open"
    kept = []
    for f in old["findings"]:
        if f["id"] in new_ids:
            continue
        if f.get("model") and not full:
            kept.append(f)  # AI did not look again; keep its earlier findings as they were
        elif f.get("status") == "fixed" and not full:
            kept.append(f)  # fixed and confirmed by this quick check: keep showing it as done until the next full check
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    _save(project, {"findings": findings + kept, "checked_at": now,
                    "reviewed_at": now if full else old.get("reviewed_at")})


def view(project: dict) -> dict:
    data = load(project)
    titles = {p["path"]: p["title"] for p in wiki.list_pages(project)}
    for f in data["findings"]:
        f["page_titles"] = {p: titles.get(p, p.split("/")[-1]) for p in f.get("pages", [])}
    data["groups"] = GROUPS
    data["safe"] = [f["id"] for f in data["findings"] if f.get("status") == "open" and _safe_action(f)]
    return data


def _safe_action(f: dict) -> dict | None:
    return next((a for a in f.get("actions", []) if a.get("safe")), None)


def _find(project: dict, fid: str) -> tuple[dict, dict]:
    data = load(project)
    f = next((x for x in data["findings"] if x["id"] == fid), None)
    if not f:
        raise KeyError("This finding is no longer in the list. Run the check again.")
    return data, f


def set_status(project: dict, fid: str, status: str, note: str = ""):
    data, f = _find(project, fid)
    f["status"] = status
    if note:
        f["result"] = note
    _save(project, data)


# ------------------------------------------------------------------ actions


def _replace_link(project: dict, page: str, target: str, new: str | None) -> tuple[str, str]:
    """Returns (old_body, new_body) of one page with [[target]] repointed to new, or made plain text."""
    path = wiki.resolve_page(project, page)
    fm, body = wiki.read_page(path)
    pat = re.compile(r"\[\[" + re.escape(target) + r"(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]")
    if new:
        label = wiki.page_title(*wiki.read_page(wiki.resolve_page(project, new)), new)
        nb = pat.sub(lambda m: f"[[{new}|{m.group(1) or label}]]", body)
    else:
        nb = pat.sub(lambda m: m.group(1) or _title_from_slug(target), body)
    return body, nb


def _link_mentions(project: dict, orphan: str, page: str) -> tuple[str, str]:
    """Turns the first plain mention of the orphan's title on page into a link."""
    title = wiki.page_title(*wiki.read_page(wiki.resolve_page(project, orphan)), orphan)
    fm, body = wiki.read_page(wiki.resolve_page(project, page))
    pat = re.compile(r"(?<![\w\[|])(" + re.escape(title) + r")(?![\w\]])", re.I)
    # skip headings and existing links: only replace in lines that are not headings, outside [[...]]
    lines, done = body.split("\n"), False
    for i, line in enumerate(lines):
        if done or line.lstrip().startswith("#"):
            continue
        parts = re.split(r"(\[\[[^\]]*\]\])", line)
        for j in range(0, len(parts), 2):
            if pat.search(parts[j]):
                parts[j] = pat.sub(lambda m: f"[[{orphan}|{m.group(1)}]]", parts[j], count=1)
                done = True
                break
        lines[i] = "".join(parts)
    return body, "\n".join(lines)


def _snippets(old: str, new: str) -> list[dict]:
    """Changed lines, short, for a before/after preview."""
    out = []
    for a, b in zip(old.split("\n"), new.split("\n")):
        if a != b:
            out.append({"before": a.strip()[:400], "after": b.strip()[:400]})
    return out[:5]


def _write_body(project: dict, page: str, new_body: str, reason: str):
    path = wiki.resolve_page(project, page)
    fm, _ = wiki.read_page(path)
    with LOCK:
        wiki.write_page(path, {**fm, "updated": datetime.now().strftime("%Y-%m-%d")}, new_body, reason)


def _strengthen(project: dict, page: str) -> dict:
    """Proposes additions to a thin page from passages in papers it does not cite yet."""
    from . import retrieval
    path = wiki.resolve_page(project, page)
    fm, body = wiki.read_page(path)
    title = wiki.page_title(fm, body, page)
    papers = {p["id"]: p for p in db.query("SELECT * FROM papers WHERE project_id = ?", (project["id"],))}
    have = set(fm.get("sources") or [])
    hits = [h for h in retrieval.search(project["id"], f"{title} {fm.get('summary', '')}", None, k=10)
            if papers.get(h["paper_id"]) and papers[h["paper_id"]]["citekey"] not in have]
    if not hits:
        raise ValueError("None of your other papers seems to discuss this topic. Adding papers on it is the way to go.")
    ctx = "\n\n".join(f"Source [[sources/{papers[h['paper_id']]['citekey']}]] page {h['page']}:\n{h['text']}" for h in hits)
    known = {p["path"] for p in wiki.list_pages(project)}
    r = llm.chat_json([
        wiki._system(project, "This wiki page rests on too few sources. Using ONLY the passages below, add what other papers "
                     "say about the topic: support, nuance, contrast. Keep everything that is already on the page, cite every "
                     "addition as [[sources/<citekey>]], and if a passage turns out to be unrelated, ignore it. Return the "
                     "complete revised page body (without front matter) and a one-sentence summary of the page."),
        {"role": "user", "content": f"=== CURRENT PAGE ===\n{body}\n\n=== PASSAGES FROM OTHER PAPERS ===\n{ctx}"},
    ], wiki.PAGE_SCHEMA, temperature=0.2)
    new_body = wiki._clean_links(r.get("body_markdown", "").strip(), known)
    if not new_body.lstrip().startswith("#"):
        new_body = f"# {title}\n\n{new_body}"
    if wiki._norm_body(new_body) == wiki._norm_body(body):
        return {"page": page, "old": body, "new": body, "raw": "", "unchanged": True,
                "reason": "AI found nothing in your other papers to add to this page."}
    cited = {m.group(1).split("/")[-1] for m in wiki.LINK_RE.finditer(new_body) if m.group(1).startswith("sources/")}
    new_fm = {**fm, "summary": r.get("summary") or fm.get("summary", ""),
              "sources": sorted(have | (cited & {p["citekey"] for p in papers.values()}))}
    lines = ["---"] + [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in new_fm.items()] + ["---", ""]
    return {"page": page, "old": body, "new": new_body, "raw": "\n".join(lines) + new_body.strip() + "\n"}


def _revise_instruction(f: dict) -> str:
    what = {"contradiction": "Resolve or make explicit this contradiction between pages",
            "stale_or_weak_claim": "Fix this weak or unsupported claim (qualify it, or tie it to a cited source)",
            "missing_link": "Add the missing cross-links", "suggestion": "Apply this suggestion"}.get(f["kind"], "Apply this")
    return f"{what}: {f['text']}"


def preview(project: dict, fid: str, action: str, page: str = "") -> dict:
    """What an action would change. Simple actions return before/after lines; AI actions a full proposal."""
    _, f = _find(project, fid)
    d = f.get("data", {})
    if action in ("relink", "unlink"):
        a = next((x for x in f["actions"] if x["key"] == action), {})
        old, new = _replace_link(project, d["page"], d["target"], a.get("target") if action == "relink" else None)
        return {"kind": "lines", "changes": [{"page": d["page"], "lines": _snippets(old, new)}]}
    if action == "link_mentions":
        a = next(x for x in f["actions"] if x["key"] == action)
        ch = []
        for p in a["pages"]:
            old, new = _link_mentions(project, d["page"], p)
            if old != new:
                ch.append({"page": p, "lines": _snippets(old, new)})
        return {"kind": "lines", "changes": ch}
    if action == "strengthen":
        return {"kind": "page", **_strengthen(project, d["page"])}
    if action == "revise":
        target = page or f["pages"][0]
        instruction = _revise_instruction(f)
        others = [p for p in f["pages"] if p != target][:2]
        for o in others:  # e.g. the other side of a contradiction, so AI can reconcile the two
            try:
                _, ob = wiki.read_page(wiki.resolve_page(project, o))
                instruction += f"\n\nFor context only (do not copy it wholesale), the related page [[{o}]]:\n{ob[:5000]}"
            except FileNotFoundError:
                pass
        r = wiki.revise(project, target, instruction)
        return {"kind": "page", "page": target, **r}
    raise ValueError("This action has no preview.")


def apply(project: dict, fid: str, action: str, raw: str = "", page: str = "", title: str = "", kind: str = "") -> dict:
    from . import worker
    _, f = _find(project, fid)
    d = f.get("data", {})
    note = ""
    if action in ("relink", "unlink"):
        a = next((x for x in f["actions"] if x["key"] == action), {})
        _, new = _replace_link(project, d["page"], d["target"], a.get("target") if action == "relink" else None)
        _write_body(project, d["page"], new, "health check: link fixed")
        note = "Link repointed" if action == "relink" else "Link removed, words kept"
    elif action == "link_mentions":
        a = next(x for x in f["actions"] if x["key"] == action)
        n = 0
        for p in a["pages"]:
            old, new = _link_mentions(project, d["page"], p)
            if old != new:
                _write_body(project, p, new, "health check: link added")
                n += 1
        note = f"Linked from {n} page{'s' if n != 1 else ''}"
    elif action in ("strengthen", "revise"):
        if not raw or not page:
            raise ValueError("Preview the change first.")
        wiki.save_raw(project, page, raw, "health check: AI's proposal")
        note = "Change accepted"
    elif action == "create":
        if not title.strip():
            raise ValueError("Give the page a title.")
        rel = wiki.create_page(project, title.strip(), kind or "concepts", generate=True)
        if d.get("target") and d["target"] != rel:
            _, new = _replace_link(project, d["page"], d["target"], rel)
            _write_body(project, d["page"], new, "health check: link to new page")
        linked = 0
        for p in f.get("pages", []):  # pages AI said mention it get a link, so the new page is not an orphan
            try:
                old, new = _link_mentions(project, rel, p)
            except (FileNotFoundError, ValueError):
                continue
            if old != new:
                _write_body(project, p, new, "health check: link to new page")
                linked += 1
        note = f"Created [[{rel}]]" + (f", linked from {linked} page{'s' if linked != 1 else ''}" if linked else "")
        f["data"]["created"] = rel
    elif action == "delete":
        wiki.delete_page(project, d["page"])
        note = "Page deleted (a copy is kept in the history folder)"
    elif action == "retry_paper":
        worker.enqueue_ingest(d["paper_id"])
        note = "Queued: AI is adding it to the wiki (see the Papers tab)"
    elif action == "refresh_meta":
        worker.enqueue_metadata(d["paper_id"])
        note = "Looking it up again"
    elif action == "note":
        db.execute("INSERT INTO notes (project_id, title, body, kind, use_as_source, created_at, updated_at) "
                   "VALUES (?,?,?,?,?,?,?)", (project["id"], f.get("label", "Health check"), f["text"], "note", 0,
                                              db.now(), db.now()))
        note = "Saved to your notes on the Writing desk"
    else:
        raise ValueError("Unknown action")
    wiki.rebuild_index(project)
    wiki.append_log(project, "health fix", f"{action}: {f['text'][:120]}")
    set_status(project, fid, "fixed", note)
    return {"note": note, "created": f["data"].get("created")}


def apply_safe(project: dict, ids: list[str]) -> dict:
    done, failed = [], []
    for fid in ids:
        try:
            _, f = _find(project, fid)
            a = _safe_action(f)
            if f.get("status") != "open" or not a:
                continue
            apply(project, fid, a["key"])
            done.append(fid)
        except Exception as e:  # noqa: BLE001
            failed.append({"id": fid, "error": str(e)})
    return {"done": done, "failed": failed}
