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
    # Generation provider: 'openai' (OpenAI API /v1/responses + /v1/chat/completions)
    # or 'ollama' (explicit local opt-in)
    "llm_provider": "openai",
    # OpenAI API settings (used when llm_provider == 'openai')
    "openai_base_url": "",
    "openai_api_key": "",
    "openai_model": "",
    # Local Ollama server and model (used only when llm_provider == 'ollama' or embed_model is configured)
    "ollama_url": "http://127.0.0.1:11434",
    "ollama_model": "gemma4:26b",
    # Optional local embedding model; empty disables embedding probes and uses local keyword search only
    "embed_model": "",
    "auto_pull_embed_model": False,
    # Reasoning effort sent to the OpenAI-compatible endpoint (e.g. low, medium, high); empty = endpoint default
    "reasoning_effort": "",
    # Minutes after which wiki jobs paused by a usage or rate limit are resumed automatically; 0 = resume manually
    "auto_resume_minutes": 0,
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

REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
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


def _env_first(env_file: dict, *keys: str, default: str = "") -> str:
    for key in keys:
        if key in os.environ:
            val = os.environ[key].strip()
        else:
            val = (env_file.get(key) or "").strip()
        if val:
            return val
    return default


def _env_value(env_file: dict, key: str) -> str | None:
    """Process environment first, then the local .env file. None when the key is set in neither.
    An explicit empty value in the process environment wins, so it can blank out a .env entry."""
    if key in os.environ:
        return os.environ[key].strip()
    if key in env_file:
        return (env_file[key] or "").strip()
    return None


def load() -> dict:
    cfg = dict(DEFAULTS)
    path = _config_path()
    if path.exists():
        try:
            cfg.update(json.loads(path.read_text(encoding="utf-8")))
        except Exception as e:  # noqa: BLE001
            print(f"[config] Could not read {path.name} ({e}); using defaults")

    # Every setting below can come from the environment or the local .env (Docker Compose passes the same names).
    env_file = dotenv_values(ROOT / ".env", interpolate=False)

    for env_key, cfg_key in (
        ("LITERATURE_LAB_DATA_DIR", "data_dir"),
        ("LITERATURE_LAB_HOST", "host"),
        ("LITERATURE_LAB_LLM_PROVIDER", "llm_provider"),
        ("LITERATURE_LAB_OLLAMA_URL", "ollama_url"),
        ("LITERATURE_LAB_OLLAMA_MODEL", "ollama_model"),
        ("LITERATURE_LAB_REASONING_EFFORT", "reasoning_effort"),
    ):
        val = _env_value(env_file, env_key)
        if val:
            cfg[cfg_key] = val

    embed = _env_value(env_file, "LITERATURE_LAB_EMBED_MODEL")
    if embed is not None:  # an explicit empty value disables the local embedding model
        cfg["embed_model"] = embed

    for env_key, cfg_key in (("LITERATURE_LAB_PORT", "port"), ("LITERATURE_LAB_NUM_CTX", "num_ctx"),
                             ("LITERATURE_LAB_AUTO_RESUME_MINUTES", "auto_resume_minutes")):
        raw = _env_value(env_file, env_key)
        if raw:
            try:
                cfg[cfg_key] = int(raw)
            except ValueError:
                print(f"[config] Invalid {env_key}={raw!r}; keeping {cfg[cfg_key]}")

    for env_key, cfg_key in (
        ("LITERATURE_LAB_AUTO_INGEST", "auto_ingest"),
        ("LITERATURE_LAB_CROSSREF_ENABLED", "crossref_enabled"),
        ("LITERATURE_LAB_ALLOW_LLM_METADATA", "allow_llm_metadata_extract"),
        ("LITERATURE_LAB_AUTO_PULL_EMBED_MODEL", "auto_pull_embed_model"),
        ("LITERATURE_LAB_THINK", "think"),
    ):
        raw = _env_value(env_file, env_key)
        if raw:
            cfg[cfg_key] = _parse_bool(raw, bool(cfg[cfg_key]))

    # An explicit empty environment value disables that key even when a developer has a real key in .env.
    cfg["openai_base_url"] = _env_first(
        env_file, "OPENAI_BASE_URL", "GCP_LLM_BRIDGE_BASE_URL", default=str(cfg.get("openai_base_url") or "").strip()
    )
    cfg["openai_api_key"] = _env_first(env_file, "OPENAI_API_KEY", "GCP_LLM_BRIDGE_API_KEY")
    cfg["openai_model"] = _env_first(env_file, "OPENAI_MODEL", default=str(cfg.get("openai_model") or "").strip())

    cfg["bridge_embedding_model"] = _env_first(env_file, "OPENAI_EMBEDDING_MODEL", "GCP_LLM_BRIDGE_EMBEDDING_MODEL")
    cfg["bridge_embedding_dimensions"] = _env_first(
        env_file, "OPENAI_EMBEDDING_DIMENSIONS", "GCP_LLM_BRIDGE_EMBEDDING_DIMENSIONS"
    )
    cfg["bridge_base_url"] = _env_first(
        env_file, "OPENAI_EMBEDDING_BASE_URL", "GCP_LLM_BRIDGE_BASE_URL", "OPENAI_BASE_URL"
    )
    cfg["bridge_api_key"] = _env_first(
        env_file, "OPENAI_EMBEDDING_API_KEY", "GCP_LLM_BRIDGE_API_KEY", "OPENAI_API_KEY"
    )

    effort = str(cfg.get("reasoning_effort") or "").strip().lower()
    if effort and effort not in REASONING_EFFORTS:
        print(f"[config] Unknown LITERATURE_LAB_REASONING_EFFORT={effort!r}; using the endpoint default")
        effort = ""
    cfg["reasoning_effort"] = effort
    if cfg.get("llm_provider") not in ("openai", "ollama"):
        cfg["llm_provider"] = "openai"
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
