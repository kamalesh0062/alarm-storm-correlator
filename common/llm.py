"""The ONE place where the chat model is created. Swap the LLM provider here.

Current provider: Google Gemini (free tier) via ``langchain-google-genai``.
Key: ``GOOGLE_API_KEY`` (environment or ./.env, loaded by ``config``).

To switch provider, change :func:`get_llm` (and ``API_KEY_ENV``) only; callers use
:func:`get_llm`, :func:`get_structured_llm` and :func:`llm_available` and never import a
provider package themselves.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel

import config

log = logging.getLogger(__name__)

PROVIDER = "Google Gemini"
API_KEY_ENV = "GOOGLE_API_KEY"


def api_key() -> Optional[str]:
    return config.GOOGLE_API_KEY or None


def llm_available() -> bool:
    """True when LLM calls are enabled and a key is configured."""
    return bool(config.USE_LLM and api_key())


def get_llm(model: Optional[str] = None) -> BaseChatModel:
    """Create the chat model (provider-specific code lives only here)."""
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(
        model=model or config.MODEL,
        google_api_key=api_key(),
        # no temperature: Gemini 3 models use fixed sampling defaults and warn if it is set
        max_output_tokens=2048,
        timeout=config.LLM_TIMEOUT_SECONDS,
        max_retries=config.LLM_MAX_RETRIES,
    )


# --- failover ----------------------------------------------------------------------
# Free-tier models are often overloaded (HTTP 503) or rate-limited (429). Each failed call
# costs several seconds of retries, so after one such failure the primary model is skipped
# for PRIMARY_COOLDOWN_SECONDS and calls go straight to the fallback model.
PRIMARY_COOLDOWN_SECONDS = 300
_OVERLOAD_MARKERS = ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "overloaded", "high demand",
                     "504", "DEADLINE_EXCEEDED", "DeadlineExceeded", "timed out", "Timeout")
_lock = threading.Lock()
_primary_down_until = 0.0
_last_model_used: Optional[str] = None


def _is_overload(exc: BaseException) -> bool:
    text = f"{type(exc).__name__} {exc}"
    return any(m.lower() in text.lower() for m in _OVERLOAD_MARKERS)


def primary_cooling_down() -> bool:
    return time.time() < _primary_down_until


def mark_primary_down(seconds: float = PRIMARY_COOLDOWN_SECONDS) -> None:
    global _primary_down_until
    with _lock:
        _primary_down_until = time.time() + seconds


def reset_failover() -> None:
    global _primary_down_until, _last_model_used
    with _lock:
        _primary_down_until = 0.0
        _last_model_used = None


def _note_used(model: str) -> None:
    global _last_model_used
    _last_model_used = model


def get_structured_llm(schema: type[BaseModel]) -> Runnable:
    """``get_llm()`` constrained to a pydantic schema (JSON-schema structured output).

    Falls back to ``config.LLM_FALLBACK_MODEL`` when the primary fails, and keeps using the
    fallback for a cooldown after an overload/rate-limit error (see above).
    """
    primary = get_llm().with_structured_output(schema, method="json_schema")
    fallback_model = config.LLM_FALLBACK_MODEL
    if not fallback_model or fallback_model == config.MODEL:
        return primary
    fallback = get_llm(fallback_model).with_structured_output(schema, method="json_schema")

    def run(inp: Any) -> Any:
        if primary_cooling_down():
            out = fallback.invoke(inp)
            _note_used(fallback_model)
            return out
        try:
            out = primary.invoke(inp)
            _note_used(config.MODEL)
            return out
        except Exception as exc:  # noqa: BLE001 - any primary failure tries the fallback once
            if _is_overload(exc):
                mark_primary_down()
                log.warning("%s is overloaded/rate-limited; using %s for %ds", config.MODEL, fallback_model,
                            PRIMARY_COOLDOWN_SECONDS)
            else:
                log.warning("%s failed (%s); trying %s", config.MODEL, type(exc).__name__, fallback_model)
            out = fallback.invoke(inp)
            _note_used(fallback_model)
            return out

    return RunnableLambda(run)


def describe() -> str:
    """Short label for logs and the dashboard, e.g. 'Gemini gemini-3.5-flash'."""
    if primary_cooling_down() and config.LLM_FALLBACK_MODEL:
        return f"Gemini {config.LLM_FALLBACK_MODEL} (fallback)"
    return f"Gemini {config.MODEL}"
