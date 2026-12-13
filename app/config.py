"""Settings. Edit config.json or environment variables to override defaults."""
import json
import os
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    # Where projects, PDFs and wikis are stored (relative paths are relative to the app folder)
    "data_dir": "data",
    # Bind loopback-only by default; expose externally only behind an authenticated HTTPS reverse proxy
    "host": "127.0.0.1",
    "port": 8765,
    # Generation provider: 'subscription' (via chatgpt-oauth socket) or 'ollama' (explicit local opt-in)
    "llm_provider": "subscription",
    "oauth_socket": "/run/chatgpt-oauth/app.sock",
    "oauth_max_body_bytes": 786432,
    "oauth_max_text_chars": 200000,
    # Selected model slug for subscription mode
    "model": "",
    # Local Ollama server and model (used only when llm_provider == 'ollama' or embed_model is configured)
    "ollama_url": "http://127.0.0.1:11434",
    "ollama_model": "gemma4:26b",
    # Optional local embedding model; empty disables embedding probes and uses local keyword search only
    "embed_model": "",
    "auto_pull_embed_model": False,
    # Context window for optional local Ollama mode
    "num_ctx": 32768,
    "think": False,
    # How much of a paper's text is sent to the model during ingest (characters)
    "max_paper_chars": 60000,
    # How many concept/theory pages one paper may create or update during ingest
    "max_concepts_per_paper": 6,
    # Require explicit user action before sending paper content for wiki generation
    "auto_ingest": False,
    # Look up metadata on CrossRef (only the DOI or title is sent)
    "crossref_enabled": True,
    # Never auto-send first pages to an LLM when DOI lookup fails unless explicitly enabled
    "allow_llm_metadata_extract": False,
}

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def _parse_bool(raw: str, default: bool) -> bool:
    val = raw.strip().lower()
    if val in _TRUTHY:
        return True
    if val in _FALSY:
        return False
    return default


def _config_path() -> Path:
    override = os.environ.get("LITERATURE_LAB_CONFIG", "").strip()
    return Path(override) if override else ROOT / "config.json"


def load() -> dict:
    cfg = dict(DEFAULTS)
    path = _config_path()
    if path.exists():
        try:
            cfg.update(json.loads(path.read_text(encoding="utf-8")))
        except Exception as e:  # noqa: BLE001
            print(f"[config] Could not read {path.name} ({e}); using defaults")

    for env_key, cfg_key in (
        ("LITERATURE_LAB_DATA_DIR", "data_dir"),
        ("LITERATURE_LAB_HOST", "host"),
        ("LITERATURE_LAB_LLM_PROVIDER", "llm_provider"),
        ("CHATGPT_OAUTH_APP_SOCKET", "oauth_socket"),
        ("LITERATURE_LAB_OLLAMA_URL", "ollama_url"),
        ("LITERATURE_LAB_OLLAMA_MODEL", "ollama_model"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            cfg[cfg_key] = val

    for env_key, cfg_key in (
        ("LITERATURE_LAB_MODEL", "model"),
        ("LITERATURE_LAB_EMBED_MODEL", "embed_model"),
    ):
        if env_key in os.environ:
            cfg[cfg_key] = os.environ[env_key].strip()

    for env_key, cfg_key in (
        ("LITERATURE_LAB_PORT", "port"),
        ("LITERATURE_LAB_OAUTH_MAX_BODY_BYTES", "oauth_max_body_bytes"),
        ("LITERATURE_LAB_OAUTH_MAX_TEXT_CHARS", "oauth_max_text_chars"),
    ):
        raw_int = os.environ.get(env_key, "").strip()
        if raw_int:
            try:
                cfg[cfg_key] = int(raw_int)
            except ValueError:
                print(f"[config] Invalid {env_key}={raw_int!r}; keeping {cfg[cfg_key]}")

    for env_key, cfg_key in (
        ("LITERATURE_LAB_AUTO_INGEST", "auto_ingest"),
        ("LITERATURE_LAB_CROSSREF_ENABLED", "crossref_enabled"),
        ("LITERATURE_LAB_ALLOW_LLM_METADATA", "allow_llm_metadata_extract"),
        ("LITERATURE_LAB_AUTO_PULL_EMBED_MODEL", "auto_pull_embed_model"),
    ):
        if env_key in os.environ and os.environ[env_key].strip():
            cfg[cfg_key] = _parse_bool(os.environ[env_key], bool(cfg[cfg_key]))

    # Compose supplies the same fields as the local .env. An explicit empty
    # environment value disables a field even when a developer has a real key.
    env_file = dotenv_values(ROOT / ".env", interpolate=False)
    for field in ("base_url", "api_key", "embedding_model", "embedding_dimensions"):
        key = "GCP_LLM_BRIDGE_" + field.upper()
        cfg["bridge_" + field] = (os.environ.get(key, env_file.get(key)) or "").strip()
    if cfg.get("llm_provider") not in ("subscription", "ollama"):
        cfg["llm_provider"] = "subscription"
    return cfg


CFG = load()


def reload_config() -> dict:
    """Reload settings in-place so all modules referencing CFG see updated values."""
    fresh = load()
    CFG.clear()
    CFG.update(fresh)
    return CFG


def data_dir() -> Path:
    p = Path(CFG["data_dir"])
    if not p.is_absolute():
        p = ROOT / p
    p.mkdir(parents=True, exist_ok=True)
    return p
