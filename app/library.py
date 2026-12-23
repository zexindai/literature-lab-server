"""Project folders, citekeys and citation export."""
import re
import shutil
from datetime import datetime
from pathlib import Path

from . import db
from .config import data_dir
from .metadata import ascii_norm, norm

AGENTS_TEMPLATE = """# Wiki schema for project: {name}

This file tells the local model how to maintain this project's wiki. You can edit it;
the model reads it before every ingest, question and lint run.

## Research focus
{description}

## Layers
- `papers/` holds the raw PDFs. They are never changed.
- `wiki/` is written and maintained by the model. You read it (in the app or in Obsidian).
- This file (AGENTS.md) is the schema: the rules below.

## Page types
- `wiki/sources/<citekey>.md`: one page per paper: research question, theory, method,
  findings, contributions, limitations and the concepts it speaks to.
- `wiki/concepts/<slug>.md`: one page per concept, construct, theory or mechanism
  (e.g. "absorptive capacity", "transaction cost economics"). It synthesises what all
  papers in this project say about it, including where they agree and disagree.
- Further page types (e.g. `wiki/methods/`, `wiki/findings/`) can be added, renamed or switched
  off by the researcher in Wiki settings. The app passes the current structure to the model
  with every request; that structure takes precedence over this list.
- `wiki/notes/<slug>.md`: free pages written by the researcher.
- `wiki/queries/<slug>.md`: answers to questions that were worth keeping.
- `wiki/overview.md`: the evolving synthesis of the whole literature in this project.
- `wiki/index.md`: catalogue of every page with a one-line summary (maintained by the app).
- `wiki/log.md`: append-only record of ingests, queries and lint runs.

## Writing rules
- Write for an academic researcher: precise, concise, no hype.
- Every claim about the literature cites its source page as a wikilink, e.g.
  [[sources/smith2020absorptive]]. Link concepts as [[concepts/absorptive-capacity]].
- Never invent papers, authors, findings or numbers. If the sources do not say it, do not write it.
- Distinguish what a paper found empirically from what it argues theoretically.
- When papers disagree, say so explicitly under a "Tensions and contradictions" heading.
- Prefer updating an existing page over creating a near-duplicate.
"""


def slugify(s: str, maxlen: int = 60, *, ascii_only: bool = False) -> str:
    """File/folder-safe slug. Keeps non-Latin scripts (a Chinese title gets a Chinese slug instead of
    'untitled'); pass ascii_only for identifiers that must be ASCII."""
    s = (ascii_norm(s) if ascii_only else norm(s)).replace(" ", "-")
    return (s[:maxlen].strip("-")) or "untitled"


def project_dir(project: dict) -> Path:
    return data_dir() / "projects" / project["slug"]


def papers_dir(project: dict) -> Path:
    return project_dir(project) / "papers"


def wiki_dir(project: dict) -> Path:
    return project_dir(project) / "wiki"


def create_project(name: str, description: str = "") -> dict:
    base = slugify(name, 40)
    slug, i = base, 2
    while db.one("SELECT id FROM projects WHERE slug = ?", (slug,)) or (data_dir() / "projects" / slug).exists():
        slug, i = f"{base}-{i}", i + 1
    pid = db.execute(
        "INSERT INTO projects (name, slug, description, created_at) VALUES (?, ?, ?, ?)",
        (name, slug, description, db.now()),
    )
    project = db.get_project(pid)
    init_project_folder(project)
    return project


def init_project_folder(project: dict):
    root = project_dir(project)
    for sub in ("papers", "wiki/sources", "wiki/concepts", "wiki/queries"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    agents = root / "AGENTS.md"
    if not agents.exists():
        agents.write_text(AGENTS_TEMPLATE.format(
            name=project["name"],
            description=project.get("description") or "(Describe the research question of this project here.)",
        ), encoding="utf-8")
    w = wiki_dir(project)
    if not (w / "overview.md").exists():
        (w / "overview.md").write_text(
            f"# Overview: {project['name']}\n\nNo papers have been ingested yet.\n", encoding="utf-8")
    if not (w / "log.md").exists():
        (w / "log.md").write_text(f"# Log\n\n## [{datetime.now():%Y-%m-%d}] create | Project created\n",
                                  encoding="utf-8")


def delete_project(project: dict):
    """Moves the project folder to data/trash instead of deleting it."""
    src = project_dir(project)
    if src.exists():
        trash = data_dir() / "trash"
        trash.mkdir(exist_ok=True)
        shutil.move(str(src), str(trash / f"{project['slug']}-{datetime.now():%Y%m%d-%H%M%S}"))
    db.execute("DELETE FROM projects WHERE id = ?", (project["id"],))


STOPWORDS = {"the", "a", "an", "of", "on", "in", "and", "for", "to", "how", "why", "what", "when", "with", "from", "do", "does", "is", "are"}


def make_citekey(paper: dict) -> str:
    authors = paper.get("authors") or []
    # Citekeys stay ASCII: they are BibTeX keys.
    last = ascii_norm(authors[0].split(",")[0]).replace(" ", "") if authors else ""
    year = str(paper.get("year") or "")
    words = [w for w in ascii_norm(paper.get("title") or "").split() if w not in STOPWORDS]
    word = words[0] if words else ""
    key = f"{last}{year}{word}" or slugify(Path(paper["filename"]).stem, ascii_only=True).replace("-", "")
    key = key[:40]
    others = {r["citekey"] for r in db.query(
        "SELECT citekey FROM papers WHERE project_id = ? AND id != ?", (paper["project_id"], paper["id"]))}
    cand, i = key, 0
    while cand in others:
        i += 1
        cand = key + "abcdefghijklmnopqrstuvwxyz"[(i - 1) % 26] + ("" if i <= 26 else str(i))
    return cand


# ---------- citation export ----------

def _initials(given: str) -> str:
    return " ".join(f"{p[0]}." for p in re.split(r"[\s\-]+", given) if p)


def apa(p: dict) -> str:
    names = []
    for a in p.get("authors") or []:
        fam, _, giv = a.partition(",")
        names.append(f"{fam.strip()}, {_initials(giv.strip())}".strip().rstrip(","))
    if len(names) > 1:
        auth = ", ".join(names[:-1]) + ", & " + names[-1]
    else:
        auth = names[0] if names else ""
    s = f"{auth} ({p.get('year') or 'n.d.'}). {p.get('title', '').rstrip('.')}."
    if p.get("journal"):
        s += f" *{p['journal']}*"
        if p.get("volume"):
            s += f", *{p['volume']}*"
            if p.get("issue"):
                s += f"({p['issue']})"
        if p.get("pages"):
            s += f", {p['pages']}"
        s += "."
    if p.get("doi"):
        s += f" https://doi.org/{p['doi']}"
    return s


def bibtex(p: dict) -> str:
    fields = {
        "author": " and ".join(p.get("authors") or []),
        "title": "{" + (p.get("title") or "") + "}",
        "journal": p.get("journal"),
        "year": p.get("year"),
        "volume": p.get("volume"),
        "number": p.get("issue"),
        "pages": (p.get("pages") or "").replace("-", "--"),
        "doi": p.get("doi"),
    }
    body = ",\n".join(f"  {k} = {{{v}}}" for k, v in fields.items() if v)
    return f"@article{{{p.get('citekey') or 'paper' + str(p['id'])},\n{body}\n}}"
