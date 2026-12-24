"""Metadata extraction: PDF properties and optional CrossRef; LLM extraction disabled by default."""
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote

import httpx

from . import llm, pdftools
from .config import CFG

CROSSREF = "https://api.crossref.org/works"
HEADERS = {"User-Agent": "LiteratureLab/0.1 (local self-hosted app)"}


def norm(s: str) -> str:
    """Lower-case words separated by single spaces. Accents are folded (é -> e); other scripts (e.g. CJK) are
    kept. ASCII input gives the same result as the former ASCII-only version, so existing slugs stay stable."""
    s = "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))
    return re.sub(r"[\W_]+", " ", s.lower()).strip()


def ascii_norm(s: str) -> str:
    """norm() restricted to a-z0-9, for identifiers that must stay ASCII (BibTeX citekeys, schema fields)."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def similar(a: str, b: str) -> float:
    # Two titles with no comparable characters are not "identical" (SequenceMatcher rates "" vs "" as 1.0).
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


def strip_tags(s: str) -> str:
    s = re.sub(r"<jats:title>.*?</jats:title>", "", s or "", flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_crossref(m: dict) -> dict:
    authors = []
    for a in m.get("author", []) or []:
        if a.get("family"):
            authors.append(f"{a['family']}, {a.get('given', '')}".strip().rstrip(","))
        elif a.get("name"):
            authors.append(a["name"])
    year = None
    for key in ("published-print", "issued", "published-online", "created"):
        parts = (m.get(key) or {}).get("date-parts") or [[None]]
        if parts and parts[0] and parts[0][0]:
            year = int(parts[0][0])
            break
    return {
        "title": strip_tags((m.get("title") or [""])[0]),
        "authors": authors,
        "journal": (m.get("container-title") or [""])[0],
        "year": year,
        "volume": m.get("volume", "") or "",
        "issue": m.get("issue", "") or "",
        "pages": m.get("page", "") or "",
        "doi": m.get("DOI", "") or "",
        "url": m.get("URL", "") or "",
        "abstract": strip_tags(m.get("abstract", "")),
    }


def crossref_by_doi(doi: str) -> dict | None:
    if not CFG.get("crossref_enabled", True):
        return None
    try:
        # DOIs come from PDF text or user input and may contain "?", "#" or "..": encode them as one path segment.
        r = httpx.get(f"{CROSSREF}/{quote(doi.strip(), safe='')}", headers=HEADERS, timeout=15)
        if r.status_code == 200:
            return parse_crossref(r.json()["message"])
    except Exception as e:  # noqa: BLE001
        print(f"[crossref] {doi}: {e}")
    return None


def crossref_search(title: str, first_author: str = "") -> dict | None:
    if not CFG.get("crossref_enabled", True) or not title:
        return None
    try:
        q = f"{title} {first_author}".strip()
        r = httpx.get(CROSSREF, params={"query.bibliographic": q, "rows": 3}, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return None
        for item in r.json()["message"].get("items", []):
            cand = parse_crossref(item)
            if similar(cand["title"], title) >= 0.9:
                return cand
    except Exception as e:  # noqa: BLE001
        print(f"[crossref search] {e}")
    return None


def author_in_text(author: str, text: str) -> bool:
    family = norm(author.split(",")[0])
    return bool(family) and f" {family} " in f" {norm(text)} "


def title_in_text(title: str, text: str) -> bool:
    words = norm(title).split()[:6]
    return bool(words) and " ".join(words) in norm(text)


LLM_META_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "authors": {"type": "array", "items": {"type": "string"}},
        "journal": {"type": "string"},
        "year": {"type": ["integer", "null"]},
        "doi": {"type": "string"},
    },
    "required": ["title", "authors", "journal", "year", "doi"],
}


# Embedded PDF properties are often left over from the authoring tool ("Microsoft Word - draft.doc", author
# "jdoe"). Such values must not become titles, authors or citekeys.
_JUNK_TITLE = re.compile(
    r"^(microsoft (word|powerpoint|excel)\b|untitled\b|document\d*$|title$|slide \d)"
    r"|\.(docx?|rtf|odt|tex|dvi|ps|pdf|indd|pptx?|xlsx?)\s*$", re.I)


def usable_title(title: str) -> bool:
    title = (title or "").strip()
    return len(title.split()) >= 4 and not _JUNK_TITLE.search(title)


def usable_author(name: str) -> bool:
    """A personal name has at least two parts ('Jane Doe' or 'Doe, Jane'); a lone token is usually a login name."""
    name = (name or "").strip()
    return bool(re.search(r"[,\s]", name)) and not re.search(r"[@\\/]", name)


def to_family_given(name: str) -> str:
    name = re.sub(r"\s+", " ", name).strip()
    if "," in name or " " not in name:
        return name
    parts = name.split(" ")
    return f"{parts[-1]}, {' '.join(parts[:-1])}"


def llm_extract(first_text: str) -> dict:
    msgs = [
        {
            "role": "system",
            "content": (
                "You extract bibliographic metadata from the first pages of academic papers. "
                "Only report what is printed in the text. Use an empty string or null when a field is not present."
            ),
        },
        {"role": "user", "content": "First pages of the paper:\n\n" + first_text[:8000]},
    ]
    d = llm.chat_json(msgs, LLM_META_SCHEMA)
    return {
        "title": (d.get("title") or "").strip(),
        "authors": [to_family_given(a) for a in d.get("authors") or [] if a.strip()],
        "journal": (d.get("journal") or "").strip(),
        "year": d.get("year") if isinstance(d.get("year"), int) else None,
        "doi": (pdftools.find_dois(d.get("doi") or "") or [""])[0],
    }


def extract(path: Path, doi_override: str = "") -> dict:
    """Return metadata fields plus 'meta_source' without sending PDF pages to an LLM by default."""
    first = pdftools.first_pages(path, 2)
    info = pdftools.pdf_info(path)

    if doi_override:
        cr = crossref_by_doi(doi_override)
        if cr:
            return {**cr, "meta_source": "CrossRef (DOI entered by you)"}

    # 1. DOI printed on the first pages or embedded metadata, verified against text when possible
    dois = pdftools.find_dois(first)
    for key in ("subject", "keywords"):
        dois += [d for d in pdftools.find_dois(info.get(key, "")) if d not in dois]
    fallback = None
    for doi in dois[:4]:
        cr = crossref_by_doi(doi)
        if not cr:
            continue
        if title_in_text(cr["title"], first):
            return {**cr, "meta_source": "CrossRef (DOI found in PDF)"}
        fallback = fallback or cr

    # 2. Optional opt-in LLM extraction (disabled by default to avoid sending first pages unprompted)
    if CFG.get("allow_llm_metadata_extract", False):
        try:
            guess = llm_extract(first)
        except Exception as e:  # noqa: BLE001
            print(f"[metadata] LLM extraction failed: {e}")
            guess = None

        if guess:
            if guess["doi"]:
                cr = crossref_by_doi(guess["doi"])
                if cr and similar(cr["title"], guess["title"]) >= 0.8:
                    return {**cr, "meta_source": "CrossRef (DOI read by model)"}
            first_author = guess["authors"][0].split(",")[0] if guess["authors"] else ""
            cr = crossref_search(guess["title"], first_author)
            if cr:
                return {**cr, "meta_source": "CrossRef (title match)"}
            if fallback and similar(fallback["title"], guess["title"]) >= 0.8:
                return {**fallback, "meta_source": "CrossRef (DOI found in PDF)"}
            if guess["title"]:
                return {**guess, "meta_source": "Model (read from PDF, manual check needed)"}

    if fallback:
        return {**fallback, "meta_source": "CrossRef (DOI in PDF, please check)"}

    # 3. Title search via CrossRef. Embedded properties are trusted only when the printed text confirms them:
    # a plausible but wrong embedded title (old draft, template, journal name) falls back to the first-page layout.
    embedded_title = (info.get("title") or "").strip()
    embedded_ok = usable_title(embedded_title) and title_in_text(embedded_title, first)
    title = embedded_title if embedded_ok else pdftools.first_page_title(path)
    authors = [to_family_given(a) for a in re.split(r";| and ", info.get("author", "")) if usable_author(a)]
    authors = [a for a in authors if author_in_text(a, first)]
    if CFG.get("crossref_enabled", True) and usable_title(title):
        first_author = authors[0].split(",")[0] if authors else ""
        cr = crossref_search(title, first_author)
        # A similar title on CrossRef can belong to a different paper: accept it only if this PDF prints it.
        if cr and title_in_text(cr["title"], first):
            return {**cr, "meta_source": "CrossRef (PDF title match, please check)"}

    # 4. Local fallback: usable embedded properties or the first-page layout
    return {
        "title": title or path.stem,
        "authors": authors,
        "year": pdftools.first_page_year(path),
        "doi": dois[0] if dois else "",
        "meta_source": "PDF properties (manual check needed)" if embedded_ok
                       else "PDF first page (manual check needed)",
    }
