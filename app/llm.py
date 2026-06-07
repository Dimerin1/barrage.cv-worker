"""Central LLM endpoint config (standalone edition).

Every LLM call in this project is OpenAI-compatible (chat/completions), so the
worker can talk to ANY OpenAI-compatible endpoint — OpenRouter, OpenAI, a local
gateway, etc. Configure it with four environment variables (put them in .env):

    LLM_BASE_URL    root URL WITHOUT the /v1 suffix
                    e.g. https://openrouter.ai/api   |   https://api.openai.com
    LLM_API_KEY     your key for that endpoint
    LLM_MODEL       model id for text reasoning / form Q&A / relevance scoring
    LLM_VISION_MODEL (optional) model id for screenshot/vision form-filling;
                    defaults to LLM_MODEL

For backward-compat with the original code, CLIPROXY_URL / CLIPROXY_API_KEY are
still honoured if the LLM_* vars are not set.

See the README "Connecting an LLM" section for concrete provider recipes.
"""

import os

try:  # make .env values visible via os.environ even if the entrypoint forgot
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass


def base_url() -> str:
    """Root endpoint, no trailing slash, no /v1."""
    return (os.environ.get("LLM_BASE_URL")
            or os.environ.get("CLIPROXY_URL")
            or "http://localhost:8317").rstrip("/")


def api_key() -> str:
    return os.environ.get("LLM_API_KEY") or os.environ.get("CLIPROXY_API_KEY") or ""


def model() -> str:
    return os.environ.get("LLM_MODEL") or "claude-sonnet-4-20250514"


def vision_model() -> str:
    return os.environ.get("LLM_VISION_MODEL") or model()


def openai_base() -> str:
    """For openai.AsyncOpenAI(base_url=...)."""
    return base_url() + "/v1"


def chat_completions_url() -> str:
    """For direct httpx POSTs."""
    return base_url() + "/v1/chat/completions"
