"""Append-only audit trail (CLAUDE.md section 15).

One JSON object per line in ``config.AUDIT_FILE``: who did what, to which object, when.
Records are only ever appended; the UI reads and exports them but cannot edit them.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Optional

import config
from common.timeutil import utcnow_iso

log = logging.getLogger(__name__)
_lock = threading.Lock()

# action -> human label (also the list of known actions)
ACTIONS: dict[str, str] = {
    "login": "Signed in",
    "login_failed": "Failed sign-in",
    "logout": "Signed out",
    "session_expired": "Session expired",
    "setup_admin": "Created first administrator",
    "approve": "Approved incident",
    "reject": "Rejected incident",
    "edit": "Edited & approved incident",
    "bulk_approve": "Bulk-approved tickets",
    "ticket_status": "Changed ticket status",
    "generate_storm": "Generated storm",
    "process_queue": "Processed alarm queue",
    "reset_demo": "Reset demo data",
    "run_eval": "Ran evaluation",
    "live_start": "Started live feed",
    "live_stop": "Stopped live feed",
    "user_create": "Created user",
    "user_update": "Updated user",
    "user_delete": "Deleted user",
    "password_change": "Changed own password",
    "password_reset": "Reset a user's password",
    "export": "Exported data",
    "llm_test": "Tested the LLM connection",
}


def log_event(actor: Optional[str], action: str, target: str = "", details: Optional[dict[str, Any]] = None,
              outcome: str = "success", path: Optional[Path] = None) -> dict:
    """Append one audit record. Never raises (auditing must not break the operation)."""
    rec = {"ts": utcnow_iso(), "actor": actor or "anonymous", "action": action, "target": target,
           "outcome": outcome, "details": details or {}}
    p = Path(path) if path else config.AUDIT_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with _lock, open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
    except OSError as exc:  # pragma: no cover - disk full etc.
        log.error("audit write failed: %s", exc)
    return rec


def read_events(limit: Optional[int] = None, path: Optional[Path] = None) -> list[dict]:
    """Newest first. Corrupt lines are skipped, not fatal."""
    p = Path(path) if path else config.AUDIT_FILE
    if not p.exists():
        return []
    out = []
    with _lock:
        lines = p.read_text(encoding="utf-8").splitlines()
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
        if limit and len(out) >= limit:
            break
    return out


def events_for_target(target: str, path: Optional[Path] = None) -> list[dict]:
    return [e for e in read_events(path=path) if e.get("target") == target]
