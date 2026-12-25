"""Regression tests: optional reasoning effort for the OpenAI-compatible endpoint."""
from app import config, openai_client, steps


def _load(tmp_path, monkeypatch, value):
    (tmp_path / ".env").write_text(f"LITERATURE_LAB_REASONING_EFFORT={value}\n", encoding="utf-8")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setenv("LITERATURE_LAB_CONFIG", str(tmp_path / "missing.json"))
    monkeypatch.delenv("LITERATURE_LAB_REASONING_EFFORT", raising=False)
    return config.load()["reasoning_effort"]


def test_setting_is_read_and_validated(tmp_path, monkeypatch):
    assert _load(tmp_path, monkeypatch, "High") == "high"
    assert _load(tmp_path, monkeypatch, "") == ""
    assert _load(tmp_path, monkeypatch, "maximum") == ""  # unknown value: endpoint default


def test_not_sent_when_unset(env, monkeypatch):
    monkeypatch.setitem(openai_client.CFG, "reasoning_effort", "")
    r = openai_client._build_responses_body(None, [{"role": "user", "content": "q"}], model="m")
    c = openai_client._build_chat_completions_body(None, [{"role": "user", "content": "q"}], model="m",
                                                   temperature=None, include_usage=False)
    assert "reasoning" not in r and "reasoning_effort" not in c


def test_sent_on_both_protocols(env, monkeypatch):
    monkeypatch.setitem(openai_client.CFG, "reasoning_effort", "medium")
    r = openai_client._build_responses_body(None, [{"role": "user", "content": "q"}], model="m")
    c = openai_client._build_chat_completions_body(None, [{"role": "user", "content": "q"}], model="m",
                                                   temperature=None, include_usage=False)
    assert r["reasoning"] == {"effort": "medium"} and c["reasoning_effort"] == "medium"
    assert openai_client.get_status()["reasoning_effort"] == "medium"


def test_effort_is_part_of_the_step_cache_key(env, monkeypatch):
    from app import db
    _, project = env
    pid = db.execute("INSERT INTO papers (project_id, filename, title) VALUES (?,?,?)", (project["id"], "x.pdf", "X"))
    calls = []
    monkeypatch.setattr(steps, "selected_model", lambda: "m")
    monkeypatch.setattr(steps.llm, "chat_json", lambda *a, **k: calls.append(1) or {"notes": "n"})
    schema = {"type": "object", "properties": {"notes": {"type": "string"}}, "required": ["notes"]}
    msgs = [{"role": "user", "content": "q"}]
    monkeypatch.setitem(steps.CFG, "reasoning_effort", "")
    steps.generate(pid, "s", msgs, schema)
    steps.generate(pid, "s", msgs, schema)
    assert len(calls) == 1  # cached
    monkeypatch.setitem(steps.CFG, "reasoning_effort", "high")
    steps.generate(pid, "s", msgs, schema)
    assert len(calls) == 2  # a different effort does not reuse the cached result


def test_dialog_choice_overrides_env_default(env, monkeypatch):
    client, _ = env
    monkeypatch.setitem(openai_client.CFG, "reasoning_effort", "medium")
    monkeypatch.setitem(openai_client.CFG, "openai_base_url", "http://bridge.invalid/v1")
    monkeypatch.setitem(openai_client.CFG, "openai_api_key", "k")
    assert openai_client.get_reasoning_effort() == "medium"  # env default
    assert client.put("/api/llm/reasoning", json={"effort": "high"}).json()["reasoning_effort"] == "high"
    assert openai_client._build_responses_body(None, [{"role": "user", "content": "q"}], model="m")["reasoning"] == {"effort": "high"}
    r = client.put("/api/llm/reasoning", json={"effort": "default"}).json()
    assert r["reasoning_effort"] == "" and "reasoning" not in openai_client._build_responses_body(None, [], model="m")
    assert client.put("/api/llm/reasoning", json={"effort": "extreme"}).status_code == 400
