"""Smoke-test the MCP wiring over the configured transport (stdio by default).

    python -m scripts.smoke_mcp
"""

from __future__ import annotations

import asyncio
import json
import logging

import config
from common import alarm_store
from common.mcp_client import call_tool, get_tools, reset_hub


async def _main() -> None:
    tools = await get_tools()
    print(f"transport={config.MCP_TRANSPORT}  tools={sorted(tools)}")

    alarms = alarm_store.get_alarms(limit=1_000_000)
    if not alarms:
        print("alarms.db is empty - run: python -m scripts.generate_data --seed 42 --scenarios 5")
        return
    since, until = alarms[0].ts, alarms[-1].ts
    res = await call_tool("get_alarms", {"since": since, "until": until})
    print(f"\nget_alarms({since} .. {until}) -> count={res['count']}")
    for a in res["alarms"][:3]:
        print(f"  {a['ts']}  {a['node_id']:<12} {a['alarm_type']:<14} {a['severity']:<8} {a['raw_text'][:60]}")

    cell = next((a["node_id"] for a in res["alarms"] if a["node_id"].startswith("CELL-")), "CELL-0-0-0")
    up = await call_tool("get_upstream_nodes", {"node_id": cell})
    print(f"\nget_upstream_nodes({cell}) -> {json.dumps(up)}")

    acc = "ACC-" + "-".join(cell.split("-")[1:3])
    subs = await call_tool("get_subscribers_on_node", {"node_id": acc})
    print(f"\nget_subscribers_on_node({acc}) -> {json.dumps(subs)}")


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(_main())
    finally:
        reset_hub()


if __name__ == "__main__":
    main()
