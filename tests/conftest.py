"""Never use a developer's real API keys or gateway settings in the offline test suite."""
import os

import httpx
import pytest

for key in (
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "OPENAI_EMBEDDING_BASE_URL",
    "OPENAI_EMBEDDING_API_KEY",
    "OPENAI_EMBEDDING_MODEL",
    "OPENAI_EMBEDDING_DIMENSIONS",
    "GCP_LLM_BRIDGE_BASE_URL",
    "GCP_LLM_BRIDGE_API_KEY",
    "GCP_LLM_BRIDGE_EMBEDDING_MODEL",
    "GCP_LLM_BRIDGE_EMBEDDING_DIMENSIONS",
    # config.py also reads these from the developer's .env; an empty process value blanks them out.
    "LITERATURE_LAB_LLM_PROVIDER",
    "LITERATURE_LAB_OLLAMA_URL",
    "LITERATURE_LAB_OLLAMA_MODEL",
    "LITERATURE_LAB_EMBED_MODEL",
    "LITERATURE_LAB_NUM_CTX",
    "LITERATURE_LAB_THINK",
    "LITERATURE_LAB_AUTO_INGEST",
    "LITERATURE_LAB_CROSSREF_ENABLED",
    "LITERATURE_LAB_ALLOW_LLM_METADATA",
    "LITERATURE_LAB_AUTO_PULL_EMBED_MODEL",
    "LITERATURE_LAB_AUTO_RESUME_MINUTES",
    "LITERATURE_LAB_REASONING_EFFORT",
):
    os.environ[key] = ""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """An offline app with one empty project: yields (TestClient, project). Any outbound HTTP call fails."""
    from fastapi.testclient import TestClient

    from app import config, db, main, openai_client, retrieval, worker

    monkeypatch.setenv("LITERATURE_LAB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("LITERATURE_LAB_CROSSREF_ENABLED", "false")
    monkeypatch.setenv("LITERATURE_LAB_AUTO_INGEST", "false")
    monkeypatch.setenv("LITERATURE_LAB_EMBED_MODEL", "")
    config.reload_config()
    openai_client.reset_state()
    db.reset_conn()
    retrieval.reset_embed_check()

    def forbid_http(*_args, **_kwargs):
        raise AssertionError("Outbound HTTP call attempted")

    monkeypatch.setattr(httpx, "get", forbid_http)
    monkeypatch.setattr(httpx, "post", forbid_http)
    monkeypatch.setattr(httpx, "stream", forbid_http)

    with TestClient(main.app) as client:
        project = client.post("/api/projects", json={"name": "Sec"}).json()
        yield client, project
        assert worker.wait_idle(timeout=10.0)
        db.reset_conn()


