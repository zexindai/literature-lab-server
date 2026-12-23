"""Regression tests: provider settings from .env (documented switch to Ollama) and local embedding model changes."""
import numpy as np

from app import config, db, retrieval, worker


def _load_with(tmp_path, monkeypatch, dotenv: str, **environ):
    (tmp_path / ".env").write_text(dotenv, encoding="utf-8")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setenv("LITERATURE_LAB_CONFIG", str(tmp_path / "missing.json"))
    for key in ("LITERATURE_LAB_LLM_PROVIDER", "LITERATURE_LAB_OLLAMA_URL", "LITERATURE_LAB_OLLAMA_MODEL",
                "LITERATURE_LAB_NUM_CTX", "LITERATURE_LAB_THINK", "LITERATURE_LAB_EMBED_MODEL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in environ.items():
        monkeypatch.setenv(key, value)
    return config.load()


def test_dotenv_switches_to_ollama(tmp_path, monkeypatch):
    cfg = _load_with(tmp_path, monkeypatch, "\n".join([
        "LITERATURE_LAB_LLM_PROVIDER=ollama",
        "LITERATURE_LAB_OLLAMA_URL=http://host.docker.internal:11434",
        "LITERATURE_LAB_OLLAMA_MODEL=qwen3:8b",
        "LITERATURE_LAB_NUM_CTX=16384",
        "LITERATURE_LAB_THINK=true",
        "LITERATURE_LAB_EMBED_MODEL=bge-m3",
    ]))
    assert cfg["llm_provider"] == "ollama"
    assert cfg["ollama_url"] == "http://host.docker.internal:11434"
    assert cfg["ollama_model"] == "qwen3:8b"
    assert cfg["num_ctx"] == 16384 and cfg["think"] is True
    assert cfg["embed_model"] == "bge-m3"


def test_process_environment_overrides_dotenv(tmp_path, monkeypatch):
    cfg = _load_with(tmp_path, monkeypatch, "LITERATURE_LAB_LLM_PROVIDER=ollama\nLITERATURE_LAB_EMBED_MODEL=bge-m3\n",
                     LITERATURE_LAB_LLM_PROVIDER="openai", LITERATURE_LAB_EMBED_MODEL="")
    assert cfg["llm_provider"] == "openai"
    assert cfg["embed_model"] == ""  # explicit empty value disables


def test_invalid_values_keep_defaults(tmp_path, monkeypatch):
    cfg = _load_with(tmp_path, monkeypatch, "LITERATURE_LAB_LLM_PROVIDER=bogus\nLITERATURE_LAB_NUM_CTX=lots\n")
    assert cfg["llm_provider"] == "openai" and cfg["num_ctx"] == config.DEFAULTS["num_ctx"]


# ---------------------------------------------------------------- local embedding model change

def _paper_with_chunks(project_id, vectors):
    pid = db.execute("INSERT INTO papers (project_id, filename, title, index_status) VALUES (?,?,?,?)",
                     (project_id, "p.pdf", "Paper", "done"))
    for i, v in enumerate(vectors):
        db.execute("INSERT INTO chunks (project_id, paper_id, page, idx, text, embedding) VALUES (?,?,?,?,?,?)",
                   (project_id, pid, 1, i, f"passage {i} about absorptive capacity",
                    None if v is None else np.asarray(v, dtype=np.float32).tobytes()))
    return pid


def test_search_skips_vectors_of_another_size(env, monkeypatch):
    _, project = env
    _paper_with_chunks(project["id"], [[1, 0, 0, 0], [0, 1]])  # second one is from an older 2-d model
    monkeypatch.setattr(retrieval, "embed", lambda texts: [np.asarray([1, 0, 0, 0], dtype=np.float32)])
    hits = retrieval.search(project["id"], "absorptive capacity", None, k=5)
    assert len(hits) == 2  # no crash; keyword hits still returned


def test_changed_local_embedding_model_drops_and_rebuilds_vectors(env, monkeypatch):
    _, project = env
    pid = _paper_with_chunks(project["id"], [[1, 0], [0, 1]])
    queued = []
    monkeypatch.setattr(worker, "enqueue_index", queued.append)
    monkeypatch.setattr(worker.llm, "ensure_embed_model", lambda: "ready")
    monkeypatch.setattr(worker.embeddings, "enabled", lambda: False)

    monkeypatch.setitem(worker.CFG, "embed_model", "old-model")
    worker._embed_setup()  # first run adopts the current model without re-embedding
    assert db.one("SELECT count(*) AS n FROM chunks WHERE embedding IS NOT NULL")["n"] == 2
    assert queued == []

    monkeypatch.setitem(worker.CFG, "embed_model", "new-model")
    worker._embed_setup()
    assert db.one("SELECT count(*) AS n FROM chunks WHERE embedding IS NOT NULL")["n"] == 0
    assert queued == [pid]
    assert db.get_setting("local_embed_model") == "new-model"
