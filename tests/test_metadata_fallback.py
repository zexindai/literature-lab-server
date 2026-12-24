"""Regression tests: junk embedded PDF metadata, first-page title/year fallback, citekey rebuild on edit."""
import pymupdf

from app import db, metadata, pdftools, worker


def _pdf(tmp_path, *, meta=None, cover=True):
    doc = pymupdf.open()
    page = doc.new_page()
    if cover:
        page.insert_text((72, 90), "CSEM WP 135R", fontsize=18)
    page.insert_text((72, 160), "Does Competition Reduce Costs?", fontsize=18)
    page.insert_text((72, 182), "Assessing the Impact of Regulatory Restructuring", fontsize=18)
    page.insert_text((72, 230), "Kira M. Fabrizio, Nancy L. Rose, Catherine Wolfram", fontsize=14)
    page.insert_text((72, 270), "December 2004", fontsize=16)
    body = ("This paper studies how the restructuring of electricity markets changed the operating efficiency of "
            "investor-owned generating plants. We compare plants in states that restructured with plants in states "
            "that did not, using annual plant-level data on labour, fuel and maintenance inputs.")
    for i in range(0, len(body), 80):
        page.insert_text((72, 320 + i // 80 * 14), body[i:i + 80], fontsize=11)
    if meta:
        doc.set_metadata(meta)
    path = tmp_path / "paper.pdf"
    doc.save(path)
    return path


def test_junk_titles_and_login_names_are_not_usable():
    for junk in ("Microsoft Word - CSEM WP 135R.doc", "untitled", "Slide 1", "final draft v3.docx", "Paper"):
        assert not metadata.usable_title(junk), junk
    assert metadata.usable_title("Does Competition Reduce Costs? Assessing Restructuring")
    assert not metadata.usable_author("jacque")
    assert metadata.usable_author("Kira M. Fabrizio") and metadata.usable_author("Rose, Nancy L.")


def test_first_page_title_skips_series_label_and_finds_year(tmp_path):
    path = _pdf(tmp_path)
    assert pdftools.first_page_title(path) == "Does Competition Reduce Costs? Assessing the Impact of Regulatory Restructuring"
    assert pdftools.first_page_year(path) == 2004


def test_extract_ignores_junk_embedded_metadata(tmp_path, monkeypatch):
    monkeypatch.setitem(metadata.CFG, "crossref_enabled", False)
    path = _pdf(tmp_path, meta={"title": "Microsoft Word - CSEM WP 135R.doc", "author": "jacque"})
    m = metadata.extract(path)
    assert m["title"].startswith("Does Competition Reduce Costs?")
    assert m["authors"] == [] and m["year"] == 2004
    assert m["meta_source"] == "PDF first page (manual check needed)"


def test_extract_keeps_embedded_metadata_confirmed_by_the_text(tmp_path, monkeypatch):
    monkeypatch.setitem(metadata.CFG, "crossref_enabled", False)
    path = _pdf(tmp_path, meta={"title": "Does Competition Reduce Costs? Assessing the Impact",
                                "author": "Kira M. Fabrizio; Jane Template"})
    m = metadata.extract(path)
    assert m["title"] == "Does Competition Reduce Costs? Assessing the Impact"
    assert m["authors"] == ["Fabrizio, Kira M."]  # "Jane Template" is not printed in the paper
    assert m["meta_source"] == "PDF properties (manual check needed)"


def test_plausible_but_wrong_embedded_title_is_not_trusted(tmp_path, monkeypatch):
    monkeypatch.setitem(metadata.CFG, "crossref_enabled", False)
    path = _pdf(tmp_path, meta={"title": "Restructuring and Generator Efficiency in US Power (draft v2)"})
    m = metadata.extract(path)
    assert m["title"].startswith("Does Competition Reduce Costs?")
    assert m["meta_source"] == "PDF first page (manual check needed)"


def test_crossref_match_for_a_different_paper_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setitem(metadata.CFG, "crossref_enabled", True)
    other = {"title": "Does Competition Reduce Prices? Evidence from Airlines", "authors": ["Doe, Jane"], "year": 2010}
    monkeypatch.setattr(metadata, "crossref_search", lambda title, author="": other)
    m = metadata.extract(_pdf(tmp_path))
    assert m["title"].startswith("Does Competition Reduce Costs?") and m["authors"] == []

    same = {"title": "Does Competition Reduce Costs? Assessing the Impact of Regulatory Restructuring",
            "authors": ["Fabrizio, Kira M."], "year": 2007}
    monkeypatch.setattr(metadata, "crossref_search", lambda title, author="": same)
    m = metadata.extract(_pdf(tmp_path))
    assert m["year"] == 2007 and m["meta_source"].startswith("CrossRef")


def test_editing_metadata_rebuilds_citekey_only_before_ingest(env, tmp_path):
    client, project = env
    path = _pdf(tmp_path, meta={"title": "Microsoft Word - x.doc", "author": "jacque"})
    pid = client.post(f"/api/projects/{project['id']}/upload",
                      files=[("files", ("x.pdf", path.read_bytes(), "application/pdf"))]).json()["added"][0]
    assert worker.wait_idle(timeout=10.0)
    assert "jacque" not in db.get_paper(pid)["citekey"]

    r = client.patch(f"/api/papers/{pid}", json={"authors": ["Fabrizio, Kira M."], "year": 2007})
    assert r.json()["citekey"].startswith("fabrizio2007")

    db.update("papers", pid, {"wiki_status": "done"})
    r = client.patch(f"/api/papers/{pid}", json={"authors": ["Rose, Nancy L."]})
    assert r.json()["citekey"].startswith("fabrizio2007")  # a wiki page now uses it: keep it stable


def test_no_title_guess_when_page_has_a_single_font_size(tmp_path):
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "plain body text without any distinct title line here", fontsize=11)
    path = tmp_path / "plain.pdf"
    doc.save(path)
    assert pdftools.first_page_title(path) == ""
