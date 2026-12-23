"""Regression tests: HTML sanitising of rendered pages, CSRF rejection and the Content-Security-Policy."""
import re
from html.parser import HTMLParser

import pytest

from app import db, library, main, wiki, worker


# ---------------------------------------------------------------- rendering

class _Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.found = []  # (tag, {attr: value})
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.found.append((tag, dict(attrs)))


def assert_inert(html: str):
    """No scripting tags, no event-handler attributes and no script URLs, judged by a real HTML parser."""
    for tag, attrs in _Elements(html).found:
        assert tag not in {"script", "iframe", "svg", "object", "embed", "style"}, (tag, html)
        for name, value in attrs.items():
            assert not name.startswith("on"), (tag, name, html)
            if name in ("href", "src"):
                assert not (value or "").strip().lower().startswith(("javascript:", "data:", "vbscript:")), html

@pytest.mark.parametrize("payload", [
    "# <img src=x onerror=alert(1)>",
    "hello <script>alert(1)</script>",
    '<a href="javascript:alert(1)">x</a>',
    "[click](javascript:alert(1))",
    '<div onmouseover="alert(1)">x</div>',
    '<iframe src="https://evil.example"></iframe>',
    '<svg onload="alert(1)"></svg>',
])
def test_render_strips_active_content(env, payload):
    _, project = env
    assert_inert(wiki.render(project, payload))


def test_render_wikilink_cannot_break_out_of_attribute(env):
    _, project = env
    out = wiki.render(project, '[[sources/a" onmouseover="alert(1)|<b onclick=x>label</b>]]')
    assert_inert(out)
    assert [t for t, _ in _Elements(out).found] == ["p", "a"]
    assert 'class="wikilink broken"' in out
    assert 'data-page="sources/a&quot; onmouseover=&quot;alert(1)"' in out


def test_render_keeps_normal_markdown(env):
    _, project = env
    out = wiki.render(project, "# Title\n\nSee [[overview]] and [doi](https://doi.org/10.1/x).\n\n"
                               "| a | b |\n|:--|--:|\n| 1 | 2 |\n\n```python\nx = 1\n```\n")
    assert "<h1>Title</h1>" in out
    assert 'class="wikilink" data-page="overview"' in out
    assert 'href="https://doi.org/10.1/x"' in out
    assert "<table>" in out and 'align="right"' in out
    assert '<code class="language-python">' in out


def test_chat_citations_survive_sanitising(env):
    _, project = env
    chat = {"id": 7, "answer": 'Claim [1]. Unknown [3]. <a href="https://x.example/[1]">l</a>',
            "citations": [{"n": 1}]}
    html = main.chat_view(project, chat)["html"]
    assert html.count('<button class="cite" data-chat="7" data-n="1">1</button>') == 1
    assert "[3]" in html
    # A marker inside an attribute must not inject markup into it.
    assert_inert(html)
    assert [a.get("href") for t, a in _Elements(html).found if t == "a"] == ["https://x.example/[1]"]


def test_malicious_paper_title_is_not_rendered_as_html(env):
    client, project = env
    import pymupdf
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "body text")
    r = client.post(f"/api/projects/{project['id']}/upload",
                    files=[("files", ("paper.pdf", doc.tobytes(), "application/pdf"))])
    assert r.status_code == 200 and r.json()["added"]
    assert worker.wait_idle(timeout=10.0)
    # Titles also come from PDF metadata, Crossref and user edits; none of them is trusted markup.
    pid = r.json()["added"][0]
    client.patch(f"/api/papers/{pid}", json={"title": "<img src=x onerror=alert(1)>"})
    paper = db.get_paper(pid)
    # Simulate the source page an ingest would write from this title.
    path = library.wiki_dir(project) / "sources" / "evil.md"
    wiki.write_page(path, {"type": "source", "title": paper["title"]}, f"# {paper['title']}\n\nbody")
    page = client.get(f"/api/projects/{project['id']}/wiki/page", params={"path": "sources/evil"}).json()
    assert_inert(page["html"])


# ---------------------------------------------------------------- CSRF

def test_cross_site_writes_are_rejected(env):
    client, project = env
    url = f"/api/projects/{project['id']}/ingest-pending"
    assert client.post(url, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post(url, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert client.post(url, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post(url, headers={"Origin": "null"}).status_code == 403
    assert client.delete(f"/api/projects/{project['id']}",
                         headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get(f"/api/projects/{project['id']}")  # project still exists


def test_same_origin_and_non_browser_writes_are_allowed(env):
    client, project = env
    url = f"/api/projects/{project['id']}/ingest-pending"
    assert client.post(url).status_code == 200
    assert client.post(url, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert client.post(url, headers={"Origin": "http://testserver"}).status_code == 200
    # Behind nginx: Host lacks the port, X-Forwarded-Host carries it.
    assert client.post(url, headers={"Host": "lit.example", "X-Forwarded-Host": "lit.example:8443",
                                     "Origin": "https://lit.example:8443"}).status_code == 200


def test_cross_site_reads_are_unaffected(env):
    client, _ = env
    assert client.get("/api/projects", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200


# ---------------------------------------------------------------- CSP

def test_index_sends_csp_and_has_no_inline_script(env):
    client, _ = env
    r = client.get("/")
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
    assert "object-src 'none'" in csp
    html = r.text
    assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html) is None, "inline <script> would be blocked by CSP"
    assert re.search(r"\son[a-z]+\s*=", html) is None, "inline event handler would be blocked by CSP"
    for name in ("boot.js", "app.js", "style.css"):
        assert re.search(rf"/static/{re.escape(name)}\?v=\d+", html), name
