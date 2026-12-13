"""Never use a developer's real embedding gateway in the offline test suite."""
import os

for field in ("BASE_URL", "API_KEY", "EMBEDDING_MODEL", "EMBEDDING_DIMENSIONS"):
    os.environ["GCP_LLM_BRIDGE_" + field] = ""
