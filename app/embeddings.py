"""Remote text embeddings via Standard OpenAI /v1/embeddings."""
import heapq
import math

import httpx
import numpy as np

from . import db
from .config import CFG

BATCH_SIZE = 8
_health = {}
_MODELS = {"google/gemini-embedding-2": 3072, "google/gemini-embedding-001": 3072,
           "google/text-multilingual-embedding-002": 768, "google/text-embedding-005": 768,
           "text-embedding-3-small": 1536, "text-embedding-3-large": 3072}


class BridgeError(Exception):
    """Only raise fixed, public messages. Never include request headers or provider response text."""


MAX_DIMENSIONS = 16384


def _known_size() -> int:
    """Native size for models known to accept a `dimensions` request parameter; 0 for any other model."""
    return _MODELS.get(CFG["bridge_embedding_model"], 0)


def dimensions():
    """Known models: requested size (default: native, may be reduced). Any other model: the configured size,
    which must match its output; without it the semantic index stays off."""
    known = _known_size()
    try:
        n = int(CFG["bridge_embedding_dimensions"] or known)
    except ValueError:
        return 0
    return n if 0 < n <= (known or MAX_DIMENSIONS) else 0


def enabled():
    # The API key is optional (local embedding servers often need none).
    return bool(CFG["bridge_base_url"] and CFG["bridge_embedding_model"] and dimensions())


def profile():
    return f'bridge:v1:{CFG["bridge_embedding_model"]}:{dimensions()}'


def status():
    configured = enabled()
    error = _health.get(profile()) if configured else "Incomplete gateway settings."
    ready = configured and error == ""
    return {"provider": "openai", "configured": configured,
            "model": CFG["bridge_embedding_model"], "dimensions": dimensions(),
            "ready": ready, "mode": "hybrid" if ready else "keyword_fallback" if error else "unverified",
            "error": error or ""}


def _parse(payload, size):
    rows = payload["data"]
    # A different model name means a substituted model (incomparable vectors); some servers omit the field.
    if payload.get("model", CFG["bridge_embedding_model"]) != CFG["bridge_embedding_model"] \
            or not isinstance(rows, list) or len(rows) != size:
        raise ValueError
    vectors = [None] * size
    for row in rows:
        index, raw = row["index"], row["embedding"]
        if type(index) is not int or not 0 <= index < size or vectors[index] is not None:
            raise ValueError
        if not isinstance(raw, list) or len(raw) != dimensions() or any(type(x) not in (int, float) for x in raw):
            raise ValueError
        vector = np.asarray(raw, dtype=np.float64)
        norm = np.linalg.norm(vector)
        if not math.isfinite(norm) or not norm:
            raise ValueError
        vectors[index] = (vector / norm).astype("<f4")
    return vectors


def embed(texts):
    if not enabled():
        raise BridgeError("Check the embedding gateway configuration.")
    body = {"input": texts, "model": CFG["bridge_embedding_model"], "encoding_format": "float"}
    if _known_size():  # other servers often reject the parameter; their output size is validated instead
        body["dimensions"] = dimensions()
    headers = {"Authorization": "Bearer " + CFG["bridge_api_key"]} if CFG["bridge_api_key"] else {}
    error = "Invalid embedding response. Check the model and dimensions."
    try:
        response = httpx.post(CFG["bridge_base_url"].rstrip("/") + "/embeddings",
                              headers=headers,
                              json=body, timeout=httpx.Timeout(60, connect=5), trust_env=False,
                              follow_redirects=False)
        if response.status_code == 200:
            result = _parse(response.json(), len(texts))
            _health[profile()] = ""
            return result
        error = f"Embedding gateway returned HTTP {response.status_code}."
    except (httpx.HTTPError, httpx.InvalidURL):
        error = "Embedding gateway unreachable or timed out."
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        pass
    _health[profile()] = error
    raise BridgeError(error)


def _document(title, text):
    if CFG["bridge_embedding_model"] == "google/gemini-embedding-2":
        return f"title: {title or 'none'} | text: {text}"
    return f"{title}\n{text}".strip()


def build(paper_id, progress):
    paper = db.get_paper(paper_id)
    title = paper["title"] or ""
    rows = db.query("""SELECT c.id, c.text FROM chunks c
        LEFT JOIN passage_vectors v ON v.chunk_id=c.id AND v.profile=? AND v.title=?
        WHERE c.paper_id=? AND v.chunk_id IS NULL ORDER BY c.idx""", (profile(), title, paper_id))
    if not rows and not db.one("SELECT 1 FROM chunks WHERE paper_id=?", (paper_id,)):
        raise BridgeError("No searchable text. Run OCR and reindex the PDF.")
    for start in range(0, len(rows), BATCH_SIZE):
        batch = rows[start:start+BATCH_SIZE]
        progress(f"Embedding passages {start+1}–{start+len(batch)} of {len(rows)}")
        current = db.get_paper(paper_id)
        if not current or (current["title"] or "") != title:
            raise BridgeError("Paper changed during indexing. Retry the semantic index.")
        vectors = embed([_document(title, row["text"]) for row in batch])
        # Each completed batch survives a later failure. Never wait for HTTP inside a transaction.
        with db._lock, db.conn() as conn:
            conn.executemany("""INSERT OR REPLACE INTO passage_vectors(chunk_id,profile,title,vector)
                                VALUES(?,?,?,?)""",
                             [(row["id"], profile(), title, vector.tobytes())
                              for row, vector in zip(batch, vectors)])


def papers(project_id):
    return db.query("""SELECT p.*, count(c.id) AS passages, count(v.chunk_id) AS embedded
        FROM papers p LEFT JOIN chunks c ON c.paper_id=p.id
        LEFT JOIN passage_vectors v ON v.chunk_id=c.id AND v.profile=? AND v.title=coalesce(p.title,'')
        WHERE p.project_id=? GROUP BY p.id ORDER BY p.added_at DESC, p.id DESC""", (profile(), project_id))


def nearest(where, args, query, info):
    """Scan only eligible chunks in bounded blocks. Never send a query without indexed sources."""
    sql = f"""FROM chunks c JOIN papers p ON p.id=c.paper_id
        JOIN passage_vectors v ON v.chunk_id=c.id AND v.title=coalesce(p.title,'')
        WHERE {where} AND v.profile=? AND length(v.vector)=?"""
    params = [*args, profile(), dimensions()*4]
    if not enabled() or not db.one("SELECT 1 " + sql + " LIMIT 1", params):
        info["warning"] = "No matching semantic index. Using keywords only."
        return []
    if CFG["bridge_embedding_model"] == "google/gemini-embedding-2":
        query = "task: search result | query: " + query
    try:
        q = embed([query])[0]
    except BridgeError as exc:
        info["warning"] = str(exc) + " Using keywords only."
        return []
    best, last_id = [], 0
    while rows := db.query("SELECT c.id, v.vector " + sql + " AND c.id>? ORDER BY c.id LIMIT 512",
                           [*params, last_id]):
        last_id = rows[-1]["id"]
        matrix = np.frombuffer(b"".join(row["vector"] for row in rows), dtype="<f4").reshape(len(rows), -1)
        scores = np.einsum("ij,j->i", matrix, q)
        best = heapq.nlargest(40, best + [(float(score), row["id"]) for row, score in zip(rows, scores)
                                         if np.isfinite(score)])
    info["hybrid"] = bool(best)
    return [cid for _, cid in best]
