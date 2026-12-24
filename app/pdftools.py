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


# Lines in the largest font that are not the title: series labels, institutions, links, notices.
_NOT_TITLE = re.compile(
    r"working paper|discussion paper|\bwp\b|series|university|school of|department|cent(er|re) for|institute|"
    r"http|www\.|©|copyright|preliminary|draft|this version|abstract|journal of|vol\.|no\.", re.I)
_DATE_LINE = re.compile(
    r"^(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+)?(?:\d{1,2},?\s+)?((?:19|20)\d{2})$", re.I)


def _lines(page) -> list[tuple[float, float, str]]:
    out = []
    for block in page.get_text("dict").get("blocks", []):
        for line in block.get("lines", []):
            spans = [s for s in line.get("spans", []) if s.get("text", "").strip()]
            if spans:
                text = re.sub(r"\s+", " ", " ".join(s["text"] for s in spans)).strip()
                out.append((max(s["size"] for s in spans), line["bbox"][1], text))
    return out


def first_page_title(path: Path, max_pages: int = 2) -> str:
    """Best guess of the title from the layout: the largest-font block of consecutive lines on the first pages.
    Used when the PDF has no usable embedded title (e.g. 'Microsoft Word - draft.doc')."""
    with fitz.open(path) as doc:
        for pno in range(min(max_pages, len(doc))):
            all_lines = _lines(doc[pno])
            lines = [ln for ln in all_lines if not _NOT_TITLE.search(ln[2])
                     and len(re.findall(r"[^\W\d_]{2,}", ln[2])) >= 1]
            if not lines:
                continue
            top = max(size for size, _, _ in lines)
            chars: dict[float, int] = {}
            for size, _, text in all_lines:
                chars[round(size, 1)] = chars.get(round(size, 1), 0) + len(text)
            body = max(chars, key=chars.get)  # body text is the font size with the most characters
            if top < 1.15 * body:  # no title set in a larger font: do not mistake body text for a title
                continue
            big = sorted((ln for ln in lines if ln[0] >= top - 0.5), key=lambda ln: ln[1])
            groups, current = [], [big[0]]
            for prev, ln in zip(big, big[1:]):
                if ln[1] - prev[1] <= 1.8 * top:
                    current.append(ln)
                else:
                    groups.append(current)
                    current = [ln]
            groups.append(current)
            title = max((" ".join(t for _, _, t in g) for g in groups), key=lambda t: len(t.split()))
            if len(title.split()) >= 4 and len(title) <= 300:
                return title
    return ""


def first_page_year(path: Path, max_pages: int = 2) -> int | None:
    """A year printed on its own line on the first pages (e.g. 'December 2004'), else None."""
    with fitz.open(path) as doc:
        for pno in range(min(max_pages, len(doc))):
            for _, _, text in _lines(doc[pno]):
                m = _DATE_LINE.match(text)
                if m:
                    return int(m.group(1))
    return None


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
