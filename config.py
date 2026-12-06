"""Central configuration for the Alarm Storm Root-Cause Correlator (CLAUDE.md section 4).

Settings are module-level names. Always read them as ``config.NAME`` at call time
(never ``from config import NAME``) so that :func:`configure` can repoint the whole
system at another data directory (used by tests and the evaluation runner).

Environment variables:
    USE_LLM              "false"/"0" disables LLM calls (template explanations).
    TOPOLOGY_GAP_RATE    fraction of non-core nodes removed from the inventory view.
    ACS_DATA_DIR         override the data directory (default: ./data).
    ACS_MODEL            override the Gemini model id (ACS_FALLBACK_MODEL for the fallback).
    MCP_TRANSPORT        "stdio" (default, one subprocess per server) or
                         "memory" (same MCP protocol, servers in-process; used by tests).
    GOOGLE_API_KEY       Gemini API key (read by common/llm.py); can live in ./.env.
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT: Path = Path(__file__).resolve().parent


DOTENV_INFO: dict = {"loaded_from": None, "encoding": None, "keys": [], "empty_keys": [], "lines": 0, "searched": []}


def _decode(data: bytes) -> tuple[str, str]:
    """Decode a .env file whatever editor wrote it (UTF-8, UTF-8 with BOM, UTF-16 from PowerShell)."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16"), "utf-16"
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig"), "utf-8-sig"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("latin-1"), "latin-1"


def _load_dotenv(root: Path) -> None:
    """Minimal .env loader (no extra dependency).

    Looks for ``.env`` and, because Windows Notepad often saves it that way, ``.env.txt``.
    Real environment variables win, unless they are set but empty.
    """
    for path in (root / ".env", root / ".env.txt"):
        DOTENV_INFO["searched"].append(str(path))
        if not path.is_file():
            continue
        text, encoding = _decode(path.read_bytes())
        DOTENV_INFO.update(loaded_from=str(path), encoding=encoding)
        for raw in text.splitlines():
            line = raw.strip().lstrip("\ufeff")
            if line.lower().startswith("export "):
                line = line[7:].strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            DOTENV_INFO["lines"] += 1
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip().strip('"').strip("'").strip()
            if key and not value:
                DOTENV_INFO["empty_keys"].append(key)
            if key and value:
                DOTENV_INFO["keys"].append(key)
                if not os.environ.get(key):
                    os.environ[key] = value
        return


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


if os.getenv("ACS_NO_DOTENV", "").strip().lower() not in {"1", "true", "yes"}:  # tests set ACS_NO_DOTENV=1
    _load_dotenv(ROOT)

# --- Section 4 settings -------------------------------------------------------
MODEL: str = os.getenv("ACS_MODEL", "gemini-3.5-flash")
USE_LLM: bool = _env_bool("USE_LLM", True)
BATCH_WINDOW_SECONDS: int = 60
PURITY_MIN: float = 0.8
PURITY_FLOOR: float = 0.6     # relaxed purity for big explanations (tolerates lost alarms)
RELAXED_MIN_HITS: int = 3     # ...only when the candidate explains at least this many alarmed devices
RELAXED_DOMINANCE: float = 2.0  # ...and at least this many times the hits of the best strict candidate
CONFIDENCE_THRESHOLD: float = 0.6
TOPOLOGY_GAP_RATE: float = float(os.getenv("TOPOLOGY_GAP_RATE", "0.0") or 0.0)
TICKET_BUCKET_SECONDS: int = 900

# --- Runtime plumbing -------------------------------------------------------------
MCP_TRANSPORT: str = os.getenv("MCP_TRANSPORT", "stdio").strip().lower()
LLM_TIMEOUT_SECONDS: float = 30.0
LLM_MAX_RETRIES: int = 2
LLM_FALLBACK_MODEL: str = os.getenv("ACS_FALLBACK_MODEL", "gemini-3.5-flash-lite")  # "" disables
LLM_MAX_CONCURRENCY: int = 2  # free-tier friendly
GOOGLE_API_KEY: str = os.getenv("GOOGLE_API_KEY", "")  # from env or ./.env; never hard-code
DEFAULT_SEED: int = 42

# --- Authentication & audit (section 15) ------------------------------------------
SESSION_IDLE_MINUTES: int = int(os.getenv("ACS_SESSION_IDLE_MINUTES", "60"))
LOGIN_MAX_ATTEMPTS: int = 5          # failed logins before a temporary lockout
LOGIN_LOCK_MINUTES: int = 5
PASSWORD_MIN_LENGTH: int = 8
LIVE_FEED_INTERVAL_SECONDS: int = 45  # live mode: one new storm per interval
DECISION_SLA_MINUTES: int = 15        # pending incidents older than this are shown as overdue
SESSION_MAX_HOURS: int = 12           # a remembered sign-in expires after this, even if active
SESSION_COOKIE: str = "stormlens_session"

# --- Paths (derived from DATA_DIR) -------------------------------------------------
DATA_DIR: Path
TOPOLOGY_TRUE_FILE: Path
TOPOLOGY_FILE: Path
SCENARIO_DIR: Path
ALARMS_DB: Path
TICKETS_DB: Path
CHECKPOINT_DB: Path
EVAL_DIR: Path
GRAPHS_DIR: Path
USERS_FILE: Path
SESSIONS_FILE: Path
AUDIT_FILE: Path
LIVE_PID_FILE: Path


def _derive_paths(data_dir: Path) -> None:
    global DATA_DIR, TOPOLOGY_TRUE_FILE, TOPOLOGY_FILE, SCENARIO_DIR
    global ALARMS_DB, TICKETS_DB, CHECKPOINT_DB, EVAL_DIR, GRAPHS_DIR, USERS_FILE, AUDIT_FILE, LIVE_PID_FILE
    global SESSIONS_FILE
    DATA_DIR = Path(data_dir).resolve()
    TOPOLOGY_TRUE_FILE = DATA_DIR / "topology_true.json"
    TOPOLOGY_FILE = DATA_DIR / "topology.json"
    SCENARIO_DIR = DATA_DIR / "scenarios"
    ALARMS_DB = DATA_DIR / "alarms.db"
    TICKETS_DB = DATA_DIR / "tickets.db"
    CHECKPOINT_DB = DATA_DIR / "checkpoints.db"
    EVAL_DIR = DATA_DIR / "eval"
    GRAPHS_DIR = DATA_DIR / "graphs"
    USERS_FILE = DATA_DIR / "users.json"      # accounts (hashed passwords) - not a database
    AUDIT_FILE = DATA_DIR / "audit.jsonl"     # append-only audit trail
    SESSIONS_FILE = DATA_DIR / "sessions.json"  # remembered sign-ins (token hashes only)
    LIVE_PID_FILE = DATA_DIR / "live_feed.pid"
    for d in (DATA_DIR, SCENARIO_DIR, EVAL_DIR, GRAPHS_DIR):
        d.mkdir(parents=True, exist_ok=True)


_derive_paths(Path(os.getenv("ACS_DATA_DIR", str(ROOT / "data"))))


def configure(
    *,
    data_dir: str | Path | None = None,
    gap_rate: float | None = None,
    use_llm: bool | None = None,
    mcp_transport: str | None = None,
) -> None:
    """Repoint the running process (and any MCP subprocess started later).

    Values are mirrored into ``os.environ`` so stdio MCP servers spawned after this
    call see the same configuration.
    """
    global TOPOLOGY_GAP_RATE, USE_LLM, MCP_TRANSPORT, GOOGLE_API_KEY
    if data_dir is not None:
        _derive_paths(Path(data_dir))
        os.environ["ACS_DATA_DIR"] = str(DATA_DIR)
    if gap_rate is not None:
        TOPOLOGY_GAP_RATE = float(gap_rate)
        os.environ["TOPOLOGY_GAP_RATE"] = str(TOPOLOGY_GAP_RATE)
    if use_llm is not None:
        USE_LLM = bool(use_llm)
        os.environ["USE_LLM"] = "true" if USE_LLM else "false"
    GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", GOOGLE_API_KEY)
    if mcp_transport is not None:
        MCP_TRANSPORT = mcp_transport.strip().lower()
        os.environ["MCP_TRANSPORT"] = MCP_TRANSPORT


def fingerprint() -> tuple:
    """Identity of the current configuration; MCP sessions restart when it changes."""
    return (str(DATA_DIR), TOPOLOGY_GAP_RATE, MCP_TRANSPORT)
