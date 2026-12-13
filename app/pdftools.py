"""Reading text and DOIs out of PDFs."""
import re
from pathlib import Path

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24
except ImportError:  # older PyMuPDF
    import fitz

DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>\[\]{}]+)", re.I)


def page_texts(path: Path, max_pages: int | None = None) -> list[str]:
    with fitz.open(path) as doc:
        n = len(doc) if max_pages is None else min(max_pages, len(doc))
        return [doc[i].get_text("text") for i in range(n)]


def full_text(path: Path) -> str:
    return "\n".join(page_texts(path))


def first_pages(path: Path, n: int = 2) -> str:
    return "\n".join(page_texts(path, n))


def pdf_info(path: Path) -> dict:
    with fitz.open(path) as doc:
        return {"pages": len(doc), **{k: v for k, v in (doc.metadata or {}).items() if v}}


def clean_doi(doi: str) -> str:
    doi = doi.strip().rstrip(".,;:)]}'\"")
    # unbalanced closing parenthesis left at the end
    if doi.count("(") < doi.count(")"):
        doi = doi[: doi.rfind(")")]
    return doi


def find_dois(text: str) -> list[str]:
    seen, out = set(), []
    # PDFs often break DOIs over a line ending with "-" or after "/"
    joined = re.sub(r"(10\.\d{4,9}/\S*?)-\n(\S)", r"\1-\2", text)
    for m in DOI_RE.finditer(joined):
        d = clean_doi(m.group(1))
        if d.lower() not in seen and len(d) > 7:
            seen.add(d.lower())
            out.append(d)
    return out


def analysis_parts(path: Path, limit: int):
    """Split all extractable text on page boundaries, preserving PDF page numbers."""
    if limit < 128:
        raise ValueError("Analysis budget must be at least 128 characters.")
    pages = page_texts(path)
    parts, empty, current = [], [], ""
    for number, page in enumerate(pages, 1):
        text = re.sub(r"[ \t]+", " ", page).strip()
        if not text:
            empty.append(number)
            continue
        header = f"[PDF page {number}]\n"
        while text:
            if current and len(current) + len(header) + len(text) + 1 > limit:
                parts.append(current)
                current = ""
            budget = limit - len(header)
            current += ("\n" if current else "") + header + text[:budget]
            text = text[budget:]
    if current:
        parts.append(current)
    return parts, len(pages), empty
