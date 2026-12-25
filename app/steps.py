"""Resumable Wiki model calls. Only validated outputs are checkpointed."""
from contextlib import contextmanager
import hashlib
import json
import threading
import time
import uuid

from . import db, llm, openai_client
from .config import CFG


class PriorityGate:
    """Let an interactive question take the next turn between background steps."""

    def __init__(self):
        self.condition = threading.Condition()
        self.waiting = 0
        self.active = False

    @contextmanager
    def turn(self, *, interactive=False):
        with self.condition:
            self.waiting += int(interactive)
            try:
                self.condition.wait_for(lambda: not self.active and (interactive or not self.waiting))
                self.active = True
            finally:
                self.waiting -= int(interactive)
        try:
            yield
        finally:
            with self.condition:
                self.active = False
                self.condition.notify_all()


gate = PriorityGate()


def selected_model():
    if CFG["llm_provider"] == "ollama":
        return CFG["ollama_model"]
    return openai_client.get_selected_model()


def generate(paper_id, step, messages, schema):
    """Reuse a completed step only for the same provider, model, input and schema."""
    model = selected_model()
    material = [CFG["llm_provider"], model, messages, schema]
    effort = openai_client.get_reasoning_effort() if CFG["llm_provider"] == "openai" else ""
    if effort:  # added only when set, so caches made without it stay valid
        material.append({"reasoning_effort": effort})
    digest = hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    saved = db.one("SELECT * FROM wiki_steps WHERE paper_id=? AND step=?", (paper_id, step))
    if saved and saved["digest"] == digest and saved["result"] is not None:
        return llm.validate_result(json.loads(saved["result"]), schema)

    # A busy rejection before generation is safe to retry. Release the gate during backoff.
    delays = (0, 0.5, 1.5)
    for attempt, delay in enumerate(delays, 1):
        if delay:
            time.sleep(delay)
        with gate.turn():
            request_id = str(uuid.uuid4())
            db.execute("""INSERT OR REPLACE INTO wiki_steps(paper_id,step,digest,request_id)
                          VALUES(?,?,?,?)""", (paper_id, step, digest, request_id))
            try:
                result = llm.chat_json(
                    messages,
                    schema,
                    request_id=request_id,
                    model=model,
                    task_type=f"wiki:{step}",
                )
            except llm.SubscriptionError as exc:
                if (exc.code != "busy" or exc.partial_received
                        or exc.action != "retry_later" or attempt == len(delays)):
                    raise
                continue
            db.execute("UPDATE wiki_steps SET result=? WHERE paper_id=? AND step=? AND request_id=?",
                       (json.dumps(result, ensure_ascii=False), paper_id, step, request_id))
            return result
