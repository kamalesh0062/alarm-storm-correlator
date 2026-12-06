"""Diagnose the LLM setup: is the API key found, and does a real call work?

    python -m scripts.check_llm            # check config + one tiny live call
    python -m scripts.check_llm --offline  # config only, no API call
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import config
from common import llm


def _mask(key: str) -> str:
    return f"{key[:4]}…{key[-2:]} ({len(key)} chars)" if len(key) > 8 else "(too short)"


def _looks_like_placeholder(key: str) -> bool:
    k = key.lower()
    return k.startswith("<") or any(w in k for w in ("your-key", "your_key", "paste", "key-here", "key_here", "xxxx"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="skip the live API call")
    args = ap.parse_args()

    print(f"Provider        : {llm.PROVIDER}")
    print(f"Model / fallback: {config.MODEL} / {config.LLM_FALLBACK_MODEL or '-'}")
    print(f"USE_LLM         : {config.USE_LLM}")
    print(f"Project folder  : {config.ROOT}")
    info = config.DOTENV_INFO
    if info["loaded_from"]:
        print(f".env file       : {info['loaded_from']}  (encoding {info['encoding']}, keys: {', '.join(info['keys']) or 'none'})")
    else:
        print(".env file       : NOT FOUND. Looked for:")
        for p in info["searched"]:
            print(f"                  {p}")
    key = config.GOOGLE_API_KEY
    print(f"{llm.API_KEY_ENV:<16}: {_mask(key) if key else 'NOT SET'}")

    problems = []
    if not config.USE_LLM:
        problems.append("USE_LLM is false - remove USE_LLM from your environment/.env to enable the LLM.")
    if not key:
        if info["loaded_from"] and llm.API_KEY_ENV in info.get("empty_keys", []):
            problems.append(f"{llm.API_KEY_ENV}= is in {info['loaded_from']} but has no value after '='. "
                            f"Put your key right after the '=' (no spaces).")
        elif info["loaded_from"] and info.get("lines", 0) == 0:
            problems.append(f"{info['loaded_from']} is empty. Add one line:  {llm.API_KEY_ENV}=your-key")
        elif info["loaded_from"] and llm.API_KEY_ENV not in info["keys"]:
            problems.append(f"{info['loaded_from']} exists but has no line starting with {llm.API_KEY_ENV}=")
        elif not info["loaded_from"]:
            problems.append(f"Create a file named .env in {config.ROOT} containing one line:  "
                            f"{llm.API_KEY_ENV}=your-key")
    elif _looks_like_placeholder(key):
        problems.append(f"{llm.API_KEY_ENV} still holds placeholder text ({key!r}) - replace it with your real key "
                        "from Google AI Studio (https://aistudio.google.com/apikey).")
    if problems:
        print("\nPROBLEM:")
        for p in problems:
            print(f"  - {p}")
        return 1
    if args.offline:
        print("\nOK: key found (no API call made).")
        return 0

    print("\nLive test call…", flush=True)
    t = time.time()
    try:
        reply = llm.get_llm().invoke("Reply with exactly: OK")
        text = reply.text if isinstance(getattr(reply, "text", None), str) else str(reply.content)
        print(f"OK: {config.MODEL} answered {text.strip()[:40]!r} in {time.time() - t:.1f}s")
        return 0
    except Exception as exc:  # show the provider's own message
        print(f"FAILED after {time.time() - t:.1f}s: {type(exc).__name__}: {str(exc)[:400]}")
        quota = "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc)
        busy = any(m in str(exc) for m in ("503", "UNAVAILABLE", "504", "DEADLINE_EXCEEDED", "timed out"))
        if quota or busy:
            print("  " + ("Free-tier quota for this model is used up (resets within a minute for per-minute limits,"
                          " at midnight Pacific for the daily limit)." if quota else
                          "The model is overloaded or timed out right now (usually temporary).") +
                  f" The app keeps working: it falls back to {config.LLM_FALLBACK_MODEL}, then to template summaries.")
            if config.LLM_FALLBACK_MODEL and config.LLM_FALLBACK_MODEL != config.MODEL:
                print(f"\nTrying the fallback model {config.LLM_FALLBACK_MODEL}…", flush=True)
                t2 = time.time()
                try:
                    reply = llm.get_llm(config.LLM_FALLBACK_MODEL).invoke("Reply with exactly: OK")
                    text = reply.text if isinstance(getattr(reply, "text", None), str) else str(reply.content)
                    print(f"OK: {config.LLM_FALLBACK_MODEL} answered {text.strip()[:40]!r} in {time.time() - t2:.1f}s"
                          " - reviews will use it until the main model recovers.")
                    print(f"  Tip: add  ACS_MODEL={config.LLM_FALLBACK_MODEL}  to .env to make it the main model.")
                    return 0
                except Exception as exc2:  # noqa: BLE001
                    print(f"FAILED: {type(exc2).__name__}: {str(exc2)[:200]}")
                    print("  Both models are rate-limited; the app will use template summaries until the quota resets,"
                          " or set USE_LLM=false.")
        elif "API key" in str(exc) or "401" in str(exc) or "403" in str(exc):
            print("  The key was rejected - check it in Google AI Studio.")
        return 2


if __name__ == "__main__":
    sys.exit(main())
