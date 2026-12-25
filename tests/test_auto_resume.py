"""Regression tests: automatic resume of wiki jobs paused by a usage or rate limit."""
from datetime import datetime, timedelta

from app import config, db, worker


def _paused(project_id, reason, minutes_ago):
    ts = (datetime.now() - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")
    return db.execute("INSERT INTO papers (project_id, filename, title, wiki_status, wiki_pause, updated_at) "
                      "VALUES (?,?,?,?,?,?)", (project_id, "p.pdf", "P", "paused", reason, ts))


def _ready(monkeypatch, calls):
    monkeypatch.setattr(worker.llm, "status", lambda: {"generation_ready": True})
    monkeypatch.setattr(worker.openai_client, "resume_usage", lambda: calls.append("usage"))
    monkeypatch.setattr(worker, "resume_paused", lambda: calls.append("resume") or 1)


def test_off_by_default(env, monkeypatch):
    _, project = env
    calls = []
    _ready(monkeypatch, calls)
    _paused(project["id"], "manage_usage", 600)
    assert worker.auto_resume_minutes() == 0
    assert worker.auto_resume_tick() == 0 and calls == []


def test_resumes_limit_pauses_after_the_configured_time(env, monkeypatch):
    _, project = env
    calls = []
    _ready(monkeypatch, calls)
    monkeypatch.setitem(config.CFG, "auto_resume_minutes", 30)
    _paused(project["id"], "manage_usage", 10)
    _paused(project["id"], "retry_later", 20)
    assert worker.auto_resume_tick() == 0 and calls == []  # last pause only 10 minutes ago
    assert worker.auto_resume_tick(now=datetime.now() + timedelta(minutes=25)) == 1
    assert calls == ["usage", "resume"]


def test_pauses_that_need_the_user_are_never_auto_resumed(env, monkeypatch):
    _, project = env
    calls = []
    _ready(monkeypatch, calls)
    monkeypatch.setitem(config.CFG, "auto_resume_minutes", 30)
    _paused(project["id"], "manage_usage", 120)
    _paused(project["id"], "authorize", 120)
    assert worker.auto_resume_tick() == 0 and calls == []


def test_not_resumed_when_generation_is_not_ready(env, monkeypatch):
    _, project = env
    calls = []
    _ready(monkeypatch, calls)
    monkeypatch.setattr(worker.llm, "status", lambda: {"generation_ready": False})
    monkeypatch.setitem(config.CFG, "auto_resume_minutes", 30)
    _paused(project["id"], "manage_usage", 120)
    assert worker.auto_resume_tick() == 0 and "resume" not in calls


def test_minimum_interval_and_env_setting(tmp_path, monkeypatch):
    monkeypatch.setitem(config.CFG, "auto_resume_minutes", 1)
    assert worker.auto_resume_minutes() == worker.MIN_AUTO_RESUME_MINUTES
    (tmp_path / ".env").write_text("LITERATURE_LAB_AUTO_RESUME_MINUTES=45\n", encoding="utf-8")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("LITERATURE_LAB_AUTO_RESUME_MINUTES", raising=False)
    assert config.load()["auto_resume_minutes"] == 45


# ---------------------------------------------------------------- backfill jobs

def _limited(action):
    from app.errors import make_subscription_error
    def run(project, progress):
        exc = make_subscription_error("subscription_sharing_usage_limit_exceeded")
        exc.action = action
        raise exc
    return run


def test_backfill_pause_is_persisted_and_auto_resumed(env, monkeypatch):
    _, project = env
    pid = project["id"]
    monkeypatch.setattr(worker.wiki, "backfill_links", _limited("manage_usage"))
    worker.BACKFILL[pid] = {"stage": "queued", "step": "", "report": None, "error": ""}
    worker._run_backfill(pid)
    assert db.get_setting(worker.BACKFILL_PAUSE_KEY + str(pid))

    worker.BACKFILL.clear()  # as after a restart
    assert worker.backfill_status(pid)["stage"] == "paused"

    calls, queued = [], []
    _ready(monkeypatch, calls)
    monkeypatch.setattr(worker, "enqueue_backfill", lambda p: queued.append(p) or True)
    monkeypatch.setitem(config.CFG, "auto_resume_minutes", 30)
    assert worker.auto_resume_tick() == 0 and queued == []  # not yet due
    assert worker.auto_resume_tick(now=datetime.now() + timedelta(minutes=31)) == 1
    assert queued == [pid] and calls == ["usage"]  # no paper was paused, so resume_paused is not called
    assert not db.get_setting(worker.BACKFILL_PAUSE_KEY + str(pid))


def test_backfill_pause_that_needs_the_user_is_not_persisted(env, monkeypatch):
    _, project = env
    pid = project["id"]
    monkeypatch.setattr(worker.wiki, "backfill_links", _limited("authorize"))
    worker.BACKFILL[pid] = {"stage": "queued", "step": "", "report": None, "error": ""}
    worker._run_backfill(pid)
    assert worker.backfill_status(pid)["stage"] == "paused"
    assert not db.get_setting(worker.BACKFILL_PAUSE_KEY + str(pid))
