"""Regression tests: source-page links use the real citekey; JSON formatting slips are repaired, not fatal."""
import pymupdf
import pytest

from app import db, library, llm, wiki, worker


# ---------------------------------------------------------------- JSON repair

@pytest.mark.parametrize("raw, expected", [
    (r'{"a": "\pi and \\alpha"}', {"a": "\\pi and \\alpha"}),
    (r'{"a": "\beta, \frac{1}{2}, line\nbreak"}', {"a": "\\beta, \\frac{1}{2}, line\nbreak"}),
    ('```json\n{"a": 1}\n```', {"a": 1}),
    (r'{"a": "\usepackage \u00e9"}', {"a": "\\usepackage é"}),
])
def test_parse_json_repairs_formatting_slips(raw, expected):
    assert llm.parse_json(raw) == expected


@pytest.mark.parametrize("raw", ['{"a": "truncated', '{"a": 1, "a": 2}', '{"a": NaN}', 'Here is the JSON: {"a": 1}'])
def test_parse_json_still_rejects_real_problems(raw):
    with pytest.raises(ValueError):
        llm.parse_json(raw)


def test_invalid_json_failure_records_the_reason(monkeypatch):
    events = []
    monkeypatch.setitem(llm.CFG, "llm_provider", "openai")
    monkeypatch.setattr(llm, "chat", lambda *a, **k: '{"summary": "x", "body_markdown": ')
    monkeypatch.setattr(llm, "audit_event", lambda **kw: events.append(kw))
    with pytest.raises(llm.LLMError):
        llm.chat_json([{"role": "user", "content": "q"}], wiki.PAGE_SCHEMA, task_type="wiki:test")
    assert events[-1]["status"] == "invalid_json"
    assert events[-1]["error_code"].startswith("attempt_1: Expecting value at char")


# ---------------------------------------------------------------- source-page links

def test_source_page_links_use_the_real_citekey(env, monkeypatch):
    client, project = env
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Rent dissipation in queues for grid access. " * 3)
    pid = client.post(f"/api/projects/{project['id']}/upload",
                      files=[("files", ("p.pdf", doc.tobytes(), "application/pdf"))]).json()["added"][0]
    assert worker.wait_idle(timeout=10.0)
    key = db.get_paper(pid)["citekey"]
    prompts = {}

    def generate(_pid, step, messages, schema):
        prompts[step] = messages[-1]["content"]
        if step == "analysis":
            out = {}
            for name, spec in schema["properties"].items():
                if spec["type"] == "array":
                    out[name] = ([{"name": "Rent dissipation", "role_in_paper": "core"}] if name == "pages_concepts"
                                 else ["Point citing [[sources/inventedkey2026]] (PDF p. 1)."])
                else:
                    out[name] = f"Text citing [[sources/inventedkey2026]] and [[sources/{key}]] (PDF p. 1)."
            return out
        return {"summary": "Summary.", "body_markdown": f"Body citing [[sources/{key}]]."}

    monkeypatch.setattr(wiki.steps, "generate", generate)
    wiki.ingest_paper(pid)
    assert f"Source page: [[sources/{key}]]" in prompts["analysis"]
    page = (library.wiki_dir(project) / "sources" / f"{key}.md").read_text(encoding="utf-8")
    assert "[[sources/inventedkey2026" not in page and "inventedkey2026" in page  # kept as plain text
    assert f"[[sources/{key}]]" in page
    index = (library.wiki_dir(project) / "index.md").read_text(encoding="utf-8")
    assert "[[sources/inventedkey2026" not in index


# ---------------------------------------------------------------- duplicate sources lists

@pytest.mark.parametrize("heading", ["**Sources in this wiki**", "### Sources in this wiki",
                                     "**本页文献（Sources in this wiki）**", "## Sources in this wiki"])
def test_model_written_sources_list_is_removed(heading):
    body = f"# Page\n\nText.\n\n{heading}\n\n- [[sources/a|A]]\n- [[sources/b]] — B\n"
    assert wiki._drop_model_sources(body) == "# Page\n\nText.\n"


def test_canonical_sources_list_is_kept_when_requested():
    body = ("# Page\n\nText.\n\n**Sources in this wiki**\n\n- [[sources/a|A]]\n\n"
            "## Sources in this wiki\n- [[sources/a|A]]\n")
    assert wiki._drop_model_sources(body, keep_canonical=True) == "# Page\n\nText.\n\n## Sources in this wiki\n- [[sources/a|A]]\n"


def test_text_after_a_sources_heading_is_kept():
    body = "Text.\n\n### Sources in this wiki\n- [[sources/a]]\n\n## Related concepts\n- [[concepts/x]]\n"
    assert wiki._drop_model_sources(body) == "Text.\n\n## Related concepts\n- [[concepts/x]]\n"
