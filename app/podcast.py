"""Audio overviews: AI writes a two-host conversation about the selected papers and a local
text-to-speech model (Kokoro, run on the CPU) reads it with one female and one male voice.

Each podcast lives in <project>/podcasts/<id>/ as meta.json, script.json and podcast.mp3 (or .wav).
"""
import hashlib
import io
import json
import re
import threading
import time
import traceback
import wave
from datetime import datetime
from pathlib import Path

import httpx
import numpy as np

from . import db, library, llm, outputs, wiki
from .config import CFG, data_dir

WORDS_PER_MINUTE = 150
LENGTHS = [5, 10, 15, 20, 30]
STYLES = {
    "accessible": "Explain for a smart listener who is new to the field: define terms, use concrete examples, "
                  "keep it lively.",
    "expert": "Talk as two researchers in the field: precise about theory, constructs, methods, samples and "
              "identification, and critical about limitations.",
    "teaching": "Talk as a professor and a curious student: the student asks the questions a master's student "
                "would ask, the professor explains and checks understanding.",
}
ACCENTS = {"american": {"F": "af_heart", "M": "am_michael"},
           "british": {"F": "bf_emma", "M": "bm_george"}}
# (file name, default URL, SHA-256 of that URL's file). Downloaded model files are loaded into the process, so
# they are verified: a replaced release asset or a corrupted download is rejected instead of loaded.
MODEL_FILES = {
    "model": ("kokoro-v1.0.int8.onnx",
              "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.int8.onnx",
              "6e742170d309016e5891a994e1ce1559c702a2ccd0075e67ef7157974f6406cb"),
    "voices": ("voices-v1.0.bin",
               "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin",
               "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"),
}

_job_lock = threading.Lock()   # one podcast at a time: the model and the CPU are shared
_tts = None
_tts_lock = threading.Lock()


# ---------------------------------------------------------------- storage


def _dir(project: dict) -> Path:
    return library.project_dir(project) / "podcasts"


def _pdir(project: dict, pod_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-z-]+", pod_id or ""):
        raise ValueError("Unknown podcast")
    p = _dir(project) / pod_id
    if not p.exists():
        raise ValueError("Unknown podcast")
    return p


def _read(p: Path, name: str, default):
    f = p / name
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else default
    except Exception:  # noqa: BLE001
        return default


def _write(p: Path, name: str, data):
    tmp = p / (name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p / name)


def _set(p: Path, **fields):
    meta = _read(p, "meta.json", {})
    meta.update(fields)
    _write(p, "meta.json", meta)
    return meta


def list_podcasts(project: dict) -> list[dict]:
    d = _dir(project)
    if not d.exists():
        return []
    out = [_read(p, "meta.json", {}) for p in d.iterdir() if p.is_dir()]
    return sorted([m for m in out if m.get("id")], key=lambda m: m.get("created_at", ""), reverse=True)


def get(project: dict, pod_id: str) -> dict:
    p = _pdir(project, pod_id)
    return {**_read(p, "meta.json", {}), "script": _read(p, "script.json", {"lines": []})}


def audio_path(project: dict, pod_id: str) -> Path | None:
    p = _pdir(project, pod_id)
    meta = _read(p, "meta.json", {})
    f = p / meta.get("audio", "")
    return f if meta.get("audio") and f.exists() else None


def delete(project: dict, pod_id: str):
    import shutil
    p = _pdir(project, pod_id)
    if _read(p, "meta.json", {}).get("status") in ("writing", "recording"):
        raise ValueError("Wait until this podcast is finished before deleting it.")
    shutil.rmtree(p, ignore_errors=True)


def save_script(project: dict, pod_id: str, title: str, lines: list[dict]):
    p = _pdir(project, pod_id)
    clean = [{"speaker": "M" if str(x.get("speaker", "")).upper().startswith("M") else "F",
              "text": str(x.get("text", "")).strip()} for x in lines if str(x.get("text", "")).strip()]
    if not clean:
        raise ValueError("The script is empty.")
    _write(p, "script.json", {"lines": clean})
    _set(p, title=title.strip() or "Podcast", script_edited=True)


def transcript(project: dict, pod_id: str) -> str:
    pod = get(project, pod_id)
    names = {"F": pod.get("host_f", "Host 1"), "M": pod.get("host_m", "Host 2")}
    out = [pod.get("title", "Podcast"), "", "Based on: " + "; ".join(pod.get("papers", [])), ""]
    out += [f"{names[x['speaker']]}: {x['text']}" for x in pod["script"]["lines"]]
    return "\n".join(out) + "\n"


def recover_interrupted() -> int:
    """Podcast jobs run in daemon threads, so a restart kills them mid-way and their meta.json stays
    'queued'/'writing'/'recording' forever (which also blocks delete and record). Mark them failed instead."""
    n = 0
    for project in db.query("SELECT * FROM projects"):
        d = _dir(project)
        if not d.is_dir():
            continue
        for p in d.iterdir():
            meta = _read(p, "meta.json", None) if p.is_dir() else None
            if isinstance(meta, dict) and meta.get("status") in ("queued", "writing", "recording"):
                has_script = bool(_read(p, "script.json", {}).get("lines"))
                _set(p, status="failed", step="", error="Interrupted by an app restart. "
                     + ("Record it again, or delete it." if has_script else "Delete it and create it again."))
                n += 1
    return n


# ---------------------------------------------------------------- create


def create(project: dict, paper_ids: list[int] | None, minutes: int = 10, focus: str = "",
           style: str = "accessible", accent: str = "american", host_f: str = "Sarah", host_m: str = "Tom",
           review_first: bool = False) -> dict:
    papers = db.query("SELECT * FROM papers WHERE project_id = ? ORDER BY year, title", (project["id"],))
    if paper_ids is not None:
        papers = [p for p in papers if p["id"] in set(paper_ids)]
    if not papers:
        raise ValueError("Tick at least one paper.")
    minutes = int(minutes) if int(minutes or 0) in LENGTHS else 10
    style = style if style in STYLES else "accessible"
    accent = accent if accent in ACCENTS else "american"
    base = datetime.now().strftime("%Y%m%d-%H%M%S")
    _dir(project).mkdir(parents=True, exist_ok=True)
    pod_id, i = base, 2
    while True:  # two podcasts created in the same second must not share (and overwrite) one folder
        p = _dir(project) / pod_id
        try:
            p.mkdir()
            break
        except FileExistsError:
            pod_id, i = f"{base}-{i}", i + 1
    meta = {"id": pod_id, "title": "New podcast", "status": "queued", "step": "Waiting for another podcast to finish",
            "created_at": db.now(), "minutes": minutes, "focus": focus.strip(), "style": style, "accent": accent,
            "host_f": host_f.strip() or "Sarah", "host_m": host_m.strip() or "Tom", "review_first": bool(review_first),
            "paper_ids": [x["id"] for x in papers],
            "papers": [f"{wiki.author_label(x)} {x['title']}" for x in papers], "audio": "", "duration": 0, "error": ""}
    _write(p, "meta.json", meta)
    threading.Thread(target=_run, args=(project["id"], pod_id, True, not review_first), daemon=True).start()
    return meta


def record(project: dict, pod_id: str) -> dict:
    p = _pdir(project, pod_id)
    meta = _read(p, "meta.json", {})
    if meta.get("status") in ("writing", "recording", "queued"):
        raise ValueError("This podcast is already being made.")
    if not _read(p, "script.json", {}).get("lines"):
        raise ValueError("There is no script to record yet.")
    meta = _set(p, status="queued", step="Waiting for another podcast to finish", error="")
    threading.Thread(target=_run, args=(project["id"], pod_id, False, True), daemon=True).start()
    return meta


def _run(project_id: int, pod_id: str, write: bool, speak: bool):
    project = db.get_project(project_id)
    p = _dir(project) / pod_id
    with _job_lock:
        try:
            if write:
                _set(p, status="writing", step="Reading the papers")
                _write_script(project, p)
            if speak:
                _set(p, status="recording", step="Preparing the voices")
                _speak(project, p)
                _set(p, status="done", step="")
            else:
                _set(p, status="script_ready", step="")
            meta = _read(p, "meta.json", {})
            wiki.append_log(project, "podcast", f"{meta.get('title')} ({meta.get('status')})")
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            _set(p, status="failed", step="", error=str(e)[:500])


# ---------------------------------------------------------------- script (AI)

OUTLINE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "segments": {"type": "array", "items": {"type": "object", "properties": {
            "topic": {"type": "string"}, "points": {"type": "array", "items": {"type": "string"}}},
            "required": ["topic", "points"]}},
    },
    "required": ["title", "segments"],
}
LINES_SCHEMA = {
    "type": "object",
    "properties": {"lines": {"type": "array", "items": {"type": "object", "properties": {
        "speaker": {"type": "string", "enum": ["F", "M"]}, "text": {"type": "string"}},
        "required": ["speaker", "text"]}}},
    "required": ["lines"],
}


def _hosts(meta: dict) -> str:
    return (f"The show has two hosts: {meta['host_f']} (a woman, speaker F) and {meta['host_m']} (a man, speaker M). "
            f"{meta['host_f']} usually opens and closes the show. ")


def _write_script(project: dict, p: Path):
    meta = _read(p, "meta.json", {})
    papers = [x for x in db.query("SELECT * FROM papers WHERE project_id = ?", (project["id"],))
              if x["id"] in set(meta["paper_ids"])]
    budget = max(8000, CFG["num_ctx"] * 3 - 14000)
    per = max(800, budget // max(1, len(papers)))
    material = "\n\n".join(f"=== {wiki.author_label(x)}: {x['title']} ===\n{outputs._paper_context(project, x, per)}"
                           for x in papers)
    n_parts = max(1, round(meta["minutes"] / 5))
    words_per_part = int(meta["minutes"] * WORDS_PER_MINUTE / n_parts)
    focus = (f"The listener asked for this focus: {meta['focus']}. Build the episode around it. "
             if meta.get("focus") else "")
    lang = wiki.language_instruction(project)
    rq = f" Research focus of the project: {project['description']}." if project.get("description") else ""
    base = ("You write scripts for an audio podcast that discusses academic papers. " + _hosts(meta)
            + STYLES[meta["style"]] + " Use ONLY the material provided; never invent findings, numbers, authors or "
            "papers. When a host refers to a paper, say it the way people speak, e.g. 'Kerr and colleagues, in "
            "their 2014 study' rather than '(Kerr et al., 2014)'. No markdown, no bullet points, no stage "
            "directions, no sound effects, no URLs: only the words the hosts say." + rq + lang)

    _set(p, step="Planning the episode")
    o = llm.chat_json([
        {"role": "system", "content": base},
        {"role": "user", "content": f"=== MATERIAL ===\n{material}\n\n=== TASK ===\n{focus}Plan a "
                                    f"{meta['minutes']}-minute episode about these {len(papers)} paper(s) in exactly "
                                    f"{n_parts} segment(s). Give the episode a short catchy title. For each segment, "
                                    "give its topic and 3 to 6 concrete points from the material (findings, "
                                    "arguments, methods, contrasts between papers, open questions)."},
    ], OUTLINE_SCHEMA, temperature=0.5)
    segments = (o.get("segments") or [])[:n_parts] or [{"topic": "The papers", "points": []}]
    title = (o.get("title") or "Podcast").strip()
    _set(p, title=title)

    lines: list[dict] = []
    for i, seg in enumerate(segments, 1):
        _set(p, step=f"Writing the conversation, part {i} of {len(segments)}")
        role = ("This is the START of the episode: open with a short welcome, introduce yourselves by first "
                "name and say what today's episode is about. " if i == 1 else
                "Continue the conversation naturally from where it stopped; do not greet again. ")
        if i == len(segments):
            role += ("This is the END of the episode: wrap up with the three key takeaways and what remains open, "
                     "then say goodbye. ")
        recent = "\n".join(f"{x['speaker']}: {x['text']}" for x in lines[-6:]) or "(nothing yet)"
        plan = "\n".join(f"{j}. {s.get('topic')}: " + "; ".join(s.get("points") or []) for j, s in enumerate(segments, 1))
        r = llm.chat_json([
            {"role": "system", "content": base},
            {"role": "user", "content":
             f"=== MATERIAL ===\n{material}\n\n=== EPISODE PLAN ===\nTitle: {title}\n{plan}\n\n"
             f"=== LAST LINES SO FAR ===\n{recent}\n\n=== TASK ===\n{focus}{role}Write segment {i}: "
             f"'{seg.get('topic')}', covering: {'; '.join(seg.get('points') or [])}. About {words_per_part} words in "
             "total. Alternate between the hosts in short turns (one to four sentences), as a real conversation: "
             "they react to each other, ask follow-up questions, sometimes disagree, and use natural spoken "
             "language. Both hosts contribute substance."},
        ], LINES_SCHEMA, temperature=0.7)
        for x in r.get("lines") or []:
            t = _clean_text(x.get("text", ""))
            if t:
                lines.append({"speaker": "M" if str(x.get("speaker", "")).upper().startswith("M") else "F", "text": t})
    if not lines:
        raise RuntimeError("AI did not return a script. Try again, or tick fewer papers.")
    _write(p, "script.json", {"lines": lines})
    words = sum(len(x["text"].split()) for x in lines)
    _set(p, words=words, est_minutes=round(words / WORDS_PER_MINUTE, 1))


def _clean_text(t: str) -> str:
    t = re.sub(r"\[\[[^\]|]*\|([^\]]+)\]\]", r"\1", str(t))
    t = re.sub(r"\[\[([^\]]+)\]\]", lambda m: m.group(1).split("/")[-1].replace("-", " "), t)
    t = re.sub(r"\[[0-9, ]+\]", "", t)
    t = re.sub(r"[*_#`>]+", "", t)
    t = re.sub(r"^\s*(F|M|Speaker [FM12])\s*:\s*", "", t)
    return re.sub(r"\s+", " ", t).strip()


# ---------------------------------------------------------------- speech (Kokoro)


def _model_dir() -> Path:
    d = data_dir() / "tts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _expected_sha256(key: str) -> str:
    """Pinned hash for the default URL; with a custom tts_<key>_url only an explicit tts_<key>_sha256 applies."""
    _, url, digest = MODEL_FILES[key]
    custom = (CFG.get(f"tts_{key}_sha256") or "").strip().lower()
    if custom:
        return custom
    return digest if (CFG.get(f"tts_{key}_url") or url) == url else ""


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _download(url: str, dest: Path, label: str, on_step, sha256: str = ""):
    tmp = dest.with_suffix(dest.suffix + ".part")
    h = hashlib.sha256()
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=120) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length") or 0)
            done, last = 0, 0.0
            with tmp.open("wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if time.time() - last > 1:
                        last = time.time()
                        on_step(f"Downloading the {label} (one time): {done >> 20} of {total >> 20 or '?'} MB")
        if sha256 and h.hexdigest() != sha256:
            raise RuntimeError(f"The downloaded {label} failed its integrity check (SHA-256 mismatch); not used.")
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def tts_status() -> dict:
    try:
        import kokoro_onnx  # noqa: F401
        installed = True
    except Exception:  # noqa: BLE001
        installed = False
    d = data_dir() / "tts"
    downloaded = all((d / name).exists() for name, _, _ in MODEL_FILES.values())
    return {"installed": installed, "downloaded": downloaded}


def _get_tts(on_step):
    global _tts
    with _tts_lock:
        if _tts is not None:
            return _tts
        try:
            from kokoro_onnx import Kokoro
        except Exception as e:  # noqa: BLE001
            raise RuntimeError("The voice engine is not installed. Install it with "
                               "'pip install -r requirements-podcast.txt' and restart the app "
                               "(the default Docker image does not include it).") from e
        d = _model_dir()
        paths = {}
        for key, (name, url, _) in MODEL_FILES.items():
            dest = d / name
            label = "voice model" if key == "model" else "voices"
            expected = _expected_sha256(key)
            if not dest.exists():
                _download(CFG.get(f"tts_{key}_url") or url, dest, label, on_step, expected)
            elif expected:
                on_step(f"Checking the {label}")
                if _file_sha256(dest) != expected:
                    raise RuntimeError(f"The {label} file {dest} failed its integrity check (SHA-256 mismatch). "
                                       "Delete it so the app downloads a fresh copy.")
            paths[key] = dest
        on_step("Loading the voices")
        _tts = Kokoro(str(paths["model"]), str(paths["voices"]))
        return _tts


def _sentences(text: str, max_len: int = 280) -> list[str]:
    parts = re.split(r"(?<=[.!?;:])\s+", text.strip())
    out, cur = [], ""
    for s in parts:
        if len(cur) + len(s) + 1 <= max_len:
            cur = f"{cur} {s}".strip()
        else:
            if cur:
                out.append(cur)
            while len(s) > max_len:  # very long sentence: cut at a comma or space
                cut = max(s.rfind(", ", 0, max_len), s.rfind(" ", 0, max_len))
                cut = cut if cut > 40 else max_len
                out.append(s[:cut + 1].strip())
                s = s[cut + 1:].strip()
            cur = s
    if cur:
        out.append(cur)
    return [x for x in out if x]


def _speak(project: dict, p: Path):
    meta = _read(p, "meta.json", {})
    lines = _read(p, "script.json", {}).get("lines") or []
    step = lambda s: _set(p, step=s)  # noqa: E731
    tts = _get_tts(step)
    voices = ACCENTS.get(meta.get("accent"), ACCENTS["american"])
    lang = "en-gb" if meta.get("accent") == "british" else "en-us"
    sr = 24000
    audio: list[np.ndarray] = []
    t0 = time.time()
    for i, line in enumerate(lines, 1):
        eta = ""
        if i > 3:
            left = (time.time() - t0) / (i - 1) * (len(lines) - i + 1)
            eta = f", about {max(1, round(left / 60))} min left"
        step(f"Recording line {i} of {len(lines)}{eta}")
        for j, chunk in enumerate(_sentences(line["text"])):
            samples, sr = tts.create(chunk, voice=voices.get(line["speaker"], voices["F"]), speed=1.0, lang=lang)
            if j:
                audio.append(np.zeros(int(sr * 0.12), dtype=np.float32))
            audio.append(np.asarray(samples, dtype=np.float32))
        audio.append(np.zeros(int(sr * 0.35), dtype=np.float32))
    if not audio:
        raise RuntimeError("Nothing to record.")
    step("Saving the audio file")
    pcm = np.clip(np.concatenate(audio), -1, 1)
    pcm16 = (pcm * 32767).astype(np.int16)
    for old in ("podcast.mp3", "podcast.wav"):
        (p / old).unlink(missing_ok=True)
    try:
        import lameenc
        enc = lameenc.Encoder()
        enc.set_bit_rate(64)
        enc.set_in_sample_rate(sr)
        enc.set_channels(1)
        enc.set_quality(2)
        (p / "podcast.mp3").write_bytes(enc.encode(pcm16.tobytes()) + enc.flush())
        name = "podcast.mp3"
    except ImportError:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm16.tobytes())
        (p / "podcast.wav").write_bytes(buf.getvalue())
        name = "podcast.wav"
    _set(p, audio=name, duration=round(len(pcm) / sr), recorded_at=db.now(), script_edited=False)
