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
DEFAULT_TPM = {"groq": 8000, "gemini": 250000, "openrouter": 0, "openai": 0, "ollama": 0}
# Reasoning models answer faster and cheaper at low effort; providers that reject the
# parameter get it dropped automatically (see llm.py).
DEFAULT_EFFORT = {"openai": "low", "groq": "low"}


def _int(name: str, default: int) -> int:
    v = os.getenv(name, "").strip()
    return int(v) if v else default


@dataclass(frozen=True)
class Endpoint:
    """One model at one provider. The client tries the chain's endpoints in order."""
    provider: str
    model: str
    api_key: str
    base_url: str
    reasoning_effort: str
    rpm: int
    tpm: int

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"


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
    chain: tuple = ()


def _endpoint(provider: str, model: str, legacy_provider: str) -> Endpoint:
    """Provider settings come from <PROVIDER>_API_KEY / _BASE_URL / _RPM / _TPM; the LLM_* names
    still work for the provider named in LLM_PROVIDER."""
    P = provider.upper()
    legacy = provider == legacy_provider
    key = os.getenv(f"{P}_API_KEY", "").strip() or (os.getenv("LLM_API_KEY", "").strip() if legacy else "")
    base = os.getenv(f"{P}_BASE_URL") or (os.getenv("LLM_BASE_URL") if legacy else None) \
        or PROVIDER_BASE_URLS.get(provider, PROVIDER_BASE_URLS["openai"])
    effort = os.getenv("LLM_REASONING_EFFORT")
    effort = (effort if effort is not None else DEFAULT_EFFORT.get(provider, "")).strip()

    def lim(kind, table):
        v = os.getenv(f"{P}_{kind}", "").strip() or (os.getenv(f"LLM_{kind}", "").strip() if legacy else "")
        return int(v) if v else table.get(provider, 0)
    return Endpoint(provider, model, key, base.rstrip("/"), effort, lim("RPM", DEFAULT_RPM), lim("TPM", DEFAULT_TPM))


# Free-tier models only, best measured first (see DECISIONS.md). Entries without an API key are skipped.
FREE_CHAIN = "groq:openai/gpt-oss-120b,groq:qwen/qwen3.8-27b,groq:openai/gpt-oss-20b,gemini:gemini-3.8-flash"


def _chain(provider: str, model: str, fallback_model: str) -> tuple:
    """LLM_CHAIN="groq:openai/gpt-oss-120b,groq:qwen/qwen3.8-27b" tries each in order. Without it:
    LLM_PROVIDER/LLM_MODEL (then LLM_FALLBACK_MODEL on the same provider) if those are set, else FREE_CHAIN."""
    spec = os.getenv("LLM_CHAIN", "").strip()
    if not spec and not os.getenv("LLM_PROVIDER") and not os.getenv("LLM_MODEL"):
        spec = FREE_CHAIN
    if not spec:
        eps = [_endpoint(provider, model, provider)]
        if fallback_model:
            eps.append(_endpoint(provider, fallback_model, provider))
        return tuple(eps)
    eps = []
    for item in (x.strip() for x in spec.split(",")):
        if ":" not in item:
            continue
        prov, mod = item.split(":", 1)
        ep = _endpoint(prov.strip().lower(), mod.strip(), provider)
        if ep.api_key or ep.provider == "ollama":   # an endpoint without a key cannot answer: skip it
            eps.append(ep)
    return tuple(eps) or (_endpoint(provider, model, provider),)


def load() -> Settings:
    provider = os.getenv("LLM_PROVIDER", "groq").strip().lower()
    default_effort = DEFAULT_EFFORT.get(provider, "")
    model = os.getenv("LLM_MODEL", "openai/gpt-oss-120b").strip()
    fallback_model = os.getenv("LLM_FALLBACK_MODEL", "").strip()
    chain = _chain(provider, model, fallback_model)
    return Settings(
        provider=provider,
        model=os.getenv("LLM_MODEL", "openai/gpt-oss-120b").strip(),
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
        chain=chain,
    )
