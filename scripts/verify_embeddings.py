"""Opt-in live gateway smoke test. Run from the repository with python -m scripts.verify_embeddings."""
import os
import tempfile
from pathlib import Path

import pymupdf
from fastapi.testclient import TestClient


def verify(tmp):
    os.environ.update(LITERATURE_LAB_DATA_DIR=tmp, LITERATURE_LAB_CROSSREF_ENABLED="false",
                      LITERATURE_LAB_AUTO_INGEST="false", LITERATURE_LAB_ALLOW_LLM_METADATA="false",
                      LITERATURE_LAB_EMBED_MODEL="", CHATGPT_OAUTH_APP_SOCKET=str(Path(tmp) / "missing.sock"))
    from app import db, embeddings, main, worker

    if not embeddings.enabled():
        raise SystemExit("Set the bridge variables in .env or the process environment.")
    with pymupdf.open() as pdf:
        for text in ("Astronomers measured the orbital period of a distant planet.",
                     "Tighter bank lending standards reduced corporate research and development spending.",
                     "The local museum announced its annual painting exhibition."):
            pdf.new_page().insert_text((48, 72), text, fontsize=9)
        content = pdf.tobytes()

    with TestClient(main.app) as client:
        project = client.post("/api/projects", json={"name": "Synthetic verification"}).raise_for_status().json()
        root = f"/api/projects/{project['id']}"
        client.post(root + "/upload?semantic=true",
                    files={"files": ("synthetic.pdf", content, "application/pdf")}).raise_for_status()
        if not worker.wait_idle(timeout=100):
            raise SystemExit("Semantic indexing timed out")
        paper = client.get(root + "/papers").json()[0]
        if paper["embedded"] != 3:
            raise SystemExit(paper["vector_error"] or "Index incomplete")
        query = "银行收紧信贷会如何影响企业研发支出？"
        local = client.get(root + "/search", params={"q": query}).json()
        result = client.post(root + "/search/hybrid", json={"q": query}).raise_for_status().json()
        pages = [hit["page"] for hit in result["results"]]
        print(embeddings.status()["model"], embeddings.dimensions(), "dimensions,",
              paper["embedded"], "indexed, keyword hits", len(local["results"]), "hybrid pages", pages)
        if local["results"] or result["mode"] != "hybrid" or pages[:1] != [2]:
            raise SystemExit(result.get("warning", "Expected page 2 first"))
        if client.post(root + "/vectors").json()["queued"]:
            raise SystemExit("Unexpected duplicate indexing")
    db.reset_conn()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        verify(folder)
