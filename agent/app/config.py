"""Settings, read once from the environment."""
import os
from dataclasses import dataclass

# Every supported provider speaks the OpenAI chat-completions protocol.
PROVIDER_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "ollama": "http://host.docker.internal:11434/v1",
}

# Client-side throttles so we slow down before the provider says 429.
# Free-tier limits change; override with LLM_RPM / LLM_TPM.
DEFAULT_RPM = {"groq": 30, "gemini": 10, "openrouter": 20, "openai": 0, "ollama": 0}
DEFAULT_TPM = {"groq": 6000, "gemini": 250000, "openrouter": 0, "openai": 0, "ollama": 0}


def _int(name: str, default: int) -> int:
    v = os.getenv(name, "").strip()
    return int(v) if v else default


@dataclass(frozen=True)
class Settings:
    provider: str
    model: str
    api_key: str
    base_url: str
    fallback_model: str
    reasoning_effort: str
    rpm: int
    tpm: int
    max_concurrency: int
    mock_tools_url: str
    budget_s: float
    store_path: str


def load() -> Settings:
    provider = os.getenv("LLM_PROVIDER", "openai").strip().lower()
    default_effort = "low" if provider == "openai" else ""
    return Settings(
        provider=provider,
        model=os.getenv("LLM_MODEL", "gpt-6-luna").strip(),
        api_key=os.getenv("LLM_API_KEY", "").strip(),
        base_url=(os.getenv("LLM_BASE_URL") or PROVIDER_BASE_URLS.get(provider, PROVIDER_BASE_URLS["openai"])).rstrip("/"),
        fallback_model=os.getenv("LLM_FALLBACK_MODEL", "").strip(),
        reasoning_effort=os.getenv("LLM_REASONING_EFFORT", default_effort).strip(),
        rpm=_int("LLM_RPM", DEFAULT_RPM.get(provider, 0)),
        tpm=_int("LLM_TPM", DEFAULT_TPM.get(provider, 0)),
        max_concurrency=_int("LLM_MAX_CONCURRENCY", 4),
        mock_tools_url=os.getenv("MOCK_TOOLS_URL", "http://localhost:8081").rstrip("/"),
        budget_s=float(os.getenv("THREAD_BUDGET_S", "100")),
        store_path=os.getenv("TICKET_STORE", "/tmp/trackaroo_tickets.jsonl"),
    )
