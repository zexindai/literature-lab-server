"""Regression tests: soft length/count limits on model output are applied after the call, not by failing it."""
from app import llm, pdftools, retrieval, steps, wiki


def test_overlong_evidence_notes_are_trimmed_not_rejected(monkeypatch):
    parts = [f"[PDF page {i}]\nsegment {i}" for i in range(1, 5)]
    monkeypatch.setattr(pdftools, "analysis_parts", lambda path, limit: (parts, 4, []))
    calls = []

    def generate(_pid, step, messages, schema):
        calls.append(step)
        llm.validate_result({"notes": "x" * 9000}, schema)  # what the old 8000-char cap rejected
        return {"notes": ("word " * 3000).strip()}  # 14,999 characters

    monkeypatch.setattr(steps, "generate", generate)
    text, coverage = wiki._paper_evidence({"id": 1}, "unused.pdf", lambda s: None)
    assert calls == ["evidence:0:1", "evidence:0:2", "evidence:0:3", "evidence:0:4"]
    assert text.startswith("EVIDENCE NOTES FROM ALL SEGMENTS") and text.count("[notes trimmed]") == 4
    assert len(text) <= 60000 and "4 segment(s)" in coverage


def test_evidence_reduction_converges_with_a_small_budget(monkeypatch):
    monkeypatch.setitem(wiki.CFG, "max_paper_chars", 3000)
    parts = [f"part {i}" for i in range(20)]
    monkeypatch.setattr(pdftools, "analysis_parts", lambda path, limit: (parts, 20, []))
    monkeypatch.setattr(steps, "generate", lambda _pid, step, m, s: {"notes": "n" * 5000})
    text, _ = wiki._paper_evidence({"id": 1}, "unused.pdf", lambda s: None)
    assert len(text) <= 3000 + len("EVIDENCE NOTES FROM ALL SEGMENTS\n")


def test_group_notes_respects_the_limit():
    groups = wiki._group_notes(["a" * 40, "b" * 40, "c" * 40, "d" * 10], 100)
    assert groups == ["a" * 40 + "\n\n" + "b" * 40, "c" * 40 + "\n\n" + "d" * 10]


def test_expanded_query_keeps_six_clean_terms(monkeypatch):
    terms = ["data centers", "Data Centers", "", "  wholesale   prices ", "x" * 81, "PJM", "电价", "load growth",
             "capacity", "rents"]
    monkeypatch.setitem(retrieval.CFG, "llm_provider", "openai")
    monkeypatch.setattr(llm, "chat_json", lambda *a, **k: {"terms": terms})
    expanded = retrieval._expanded_query("q")
    assert expanded == "data centers wholesale prices PJM 电价 load growth capacity q"


def test_expanded_query_with_no_usable_terms_falls_back_to_the_query(monkeypatch):
    monkeypatch.setitem(retrieval.CFG, "llm_provider", "openai")
    monkeypatch.setattr(llm, "chat_json", lambda *a, **k: {"terms": []})
    assert retrieval._expanded_query("原始问题") == "原始问题"


def test_assisted_ranking_trims_duplicates_and_extra_ids(monkeypatch):
    hits = [{"id": i, "text": f"passage {i}"} for i in range(16)]
    monkeypatch.setitem(retrieval.CFG, "llm_provider", "openai")
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: hits)
    replies = iter([{"terms": ["t"]}, {"ranked": [3, 3, *range(1, 17)]}])
    monkeypatch.setattr(llm, "chat_json", lambda *a, **k: next(replies))
    ranked = retrieval.assisted_search(1, "q", None)
    assert [h["id"] for h in ranked] == [2, 0, 1, 3, 4, 5, 6, 7, 8, 9, 10, 11]


def test_assisted_ranking_rejects_invented_ids(monkeypatch):
    import pytest
    hits = [{"id": i, "text": f"passage {i}"} for i in range(3)]
    monkeypatch.setitem(retrieval.CFG, "llm_provider", "openai")
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: hits)
    replies = iter([{"terms": ["t"]}, {"ranked": [1, 4]}])
    monkeypatch.setattr(llm, "chat_json", lambda *a, **k: next(replies))
    with pytest.raises(llm.LLMError):
        retrieval.assisted_search(1, "q", None)
