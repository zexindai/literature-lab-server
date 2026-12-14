"""Never use a developer's real API keys or gateway settings in the offline test suite."""
import os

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
):
    os.environ[key] = ""
