"""alarm-mcp: read access to the alarm queue (CLAUDE.md section 8).

Run: ``python -m mcp_servers.alarm_server`` (stdio).
"""

from __future__ import annotations

import logging
import sys
from typing import Optional

from mcp.server.fastmcp import FastMCP

from common import alarm_store

log = logging.getLogger("alarm-mcp")
mcp = FastMCP("alarm-mcp", log_level="WARNING")


@mcp.tool()
def get_alarms(since: str, until: str, state: Optional[str] = None, limit: int = 5000) -> dict:
    """Raw alarms with since <= ts <= until (ISO-8601 UTC), optionally filtered by state
    (new / queued / processed). Returns {alarms: [Alarm...], count}."""
    if state is not None and state not in {"new", "queued", "processed"}:
        raise ValueError(f"invalid state {state!r}")
    alarms = alarm_store.get_alarms(since=since, until=until, state=state, limit=max(1, min(int(limit), 50000)))
    return {"alarms": [a.model_dump() for a in alarms], "count": len(alarms)}


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    mcp.run()


if __name__ == "__main__":
    main()
