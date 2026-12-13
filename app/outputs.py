"""Research outputs generated from selected papers (the 'studio'): saved as notes."""
from . import db, library, llm, wiki
from .config import CFG

KINDS = {
    "comparison": {"title": "Comparison table", "desc": "Research question, theory, method, sample and findings side by side"},
    "review": {"title": "Literature review draft", "desc": "A structured narrative review of the selected papers"},
    "gaps": {"title": "Research gaps", "desc": "Gaps, tensions and promising future research questions"},
    "briefing": {"title": "Field summary", "desc": "Two pages on the main themes, findings and open debates"},
    "faq": {"title": "Reading questions", "desc": "Questions and answers to test your understanding"},
    "custom": {"title": "Custom output", "desc": "Your own instruction applied to the selected papers"},
}

ROW_SCHEMA = {
    "type": "object",
    "properties": {k: {"type": "string"} for k in
                   ("research_question", "theory", "method", "sample_context", "key_findings", "contribution")},
    "required": ["research_question", "theory", "method", "sample_context", "key_findings", "contribution"],
}


def _paper_context(project: dict, p: dict, max_chars: int) -> str:
    src = library.wiki_dir(project) / "sources" / f"{p['citekey']}.md"
    if p["citekey"] and src.exists():
        _, body = wiki.split_frontmatter(src.read_text(encoding="utf-8"))
        return body[:max_chars]
    parts = [f"Abstract: {p['abstract']}"] if p.get("abstract") else []
    for c in db.query("SELECT page, text FROM chunks WHERE paper_id = ? ORDER BY idx LIMIT 4", (p["id"],)):
        parts.append(f"(p. {c['page']}) {c['text']}")
    return "\n".join(parts)[:max_chars]


def _cell(s) -> str:
    if isinstance(s, list):
        s = "; ".join(map(str, s))
    s = str(s) if s is not None else ""
    return (s or "").replace("|", "/").replace("\n", " ").strip() or "–"


def generate(project: dict, kind: str, paper_ids: list[int] | None, instruction: str = "", progress=lambda s: None) -> dict:
    if kind not in KINDS:
        raise ValueError("Unknown output type")
    q = "SELECT * FROM papers WHERE project_id = ?"
    papers = db.query(q + " ORDER BY year, title", (project["id"],))
    if paper_ids is not None:
        papers = [p for p in papers if p["id"] in set(paper_ids)]
    if not papers:
        raise ValueError("Select at least one paper.")
    label = {p["id"]: wiki.author_label(p) for p in papers}
    lang = wiki.language_instruction(project)

    if kind == "comparison":
        rows = []
        for i, p in enumerate(papers, 1):
            progress(f"Reading paper {i} of {len(papers)}")
            r = llm.chat_json([
                {"role": "system", "content": "Extract a comparison row for one academic paper from the material "
                 "below. Be faithful; one or two short sentences per field; write 'not reported' when absent." + lang},
                {"role": "user", "content": f"{p['title']} ({label[p['id']]})\n\n{_paper_context(project, p, 6000)}"},
            ], ROW_SCHEMA)
            rows.append((p, r))
        head = "| Paper | Research question | Theory | Method | Sample / context | Key findings | Contribution |\n|---|---|---|---|---|---|---|"
        body = head + "\n" + "\n".join(
            f"| **{label[p['id']]}** {_cell(p['title'])} | " + " | ".join(_cell(r.get(k)) for k in ROW_SCHEMA["required"]) + " |"
            for p, r in rows)
        title = f"Comparison table ({len(papers)} papers)"
    else:
        budget = max(8000, CFG["num_ctx"] * 3 - 10000)
        per = max(800, budget // len(papers))
        ctx = "\n\n".join(f"=== {label[p['id']]}: {p['title']} ===\n{_paper_context(project, p, per)}" for p in papers)
        tasks = {
            "review": "Write a literature review draft of these papers for an academic manuscript. "
                      "Organise it by themes, not paper by paper; compare and contrast findings; end with "
                      "the gap the literature leaves open. Use headings.",
            "gaps": "Identify research gaps across these papers: unresolved tensions, untested boundary conditions, "
                    "methodological blind spots and under-studied contexts. For each gap, propose one concrete research "
                    "question and a suitable design.",
            "briefing": "Write a briefing document (about two pages): the key themes, the most important findings, "
                        "points of agreement and disagreement, and what a researcher entering this field must know.",
            "faq": "Write 8 to 12 questions that test deep understanding of these papers (theory, mechanisms, methods, "
                   "findings, comparisons), each followed by a concise model answer.",
            "custom": instruction or "Summarise the papers.",
        }
        progress("Writing with the local model")
        body = llm.chat([
            {"role": "system", "content": "You help an academic researcher work with the literature of a research "
             "project. Use ONLY the material provided. Cite papers in the text as (Author, Year) using the labels "
             "given in the headers, e.g. (Dushnitsky & Lenox, 2005). Never invent findings or references." + lang
             + (" Research focus of the project: " + project["description"] if project.get("description") else "")},
            {"role": "user", "content": f"=== MATERIAL ===\n{ctx}\n\n=== TASK ===\n{tasks[kind]}"},
        ], temperature=0.4)
        title = KINDS[kind]["title"] if kind != "custom" else (instruction[:70] or "Custom output")
    body += "\n\n---\n_Based on: " + "; ".join(f"{label[p['id']]} {p['title']}" for p in papers) + "_"
    nid = db.execute("INSERT INTO notes (project_id, title, body, kind, citations, created_at, updated_at) "
                     "VALUES (?,?,?,?,?,?,?)",
                     (project["id"], title, body, kind, "[]", db.now(), db.now()))
    wiki.append_log(project, "output", f"{title}")
    return db.one("SELECT * FROM notes WHERE id = ?", (nid,))
