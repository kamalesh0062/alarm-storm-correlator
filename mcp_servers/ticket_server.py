"""ticket-mcp: idempotent trouble-ticket creation and lookup (CLAUDE.md section 8).

Run: ``python -m mcp_servers.ticket_server`` (stdio).
"""

from __future__ import annotations

import logging
import sys
from typing import Optional

from mcp.server.fastmcp import FastMCP

from common import ticket_store
from common.models import TICKET_STATUSES, TicketRequest

log = logging.getLogger("ticket-mcp")
mcp = FastMCP("ticket-mcp", log_level="WARNING")


@mcp.tool()
def create_ticket(
    idempotency_key: str,
    title: str,
    root_node: str,
    incident_type: str,
    priority: str,
    affected_subscribers: int,
    confidence: float,
    dispatch_team: str,
    dispatch_status: str,
    alarm_ids: list[str],
    summary: str,
    approved_by: Optional[str] = None,
) -> dict:
    """Create a ticket once per idempotency_key. A repeated key returns the existing
    ticket_id with created=false and changes nothing. Returns {ticket_id, created}."""
    req = TicketRequest(
        idempotency_key=idempotency_key, title=title, root_node=root_node, incident_type=incident_type,
        priority=priority, affected_subscribers=affected_subscribers, confidence=confidence,
        dispatch_team=dispatch_team, dispatch_status=dispatch_status, alarm_ids=alarm_ids, summary=summary,
        approved_by=approved_by,
    )
    ticket_id, created = ticket_store.create_ticket(req)
    log.info("create_ticket key=%s -> %s created=%s", idempotency_key, ticket_id, created)
    return {"ticket_id": ticket_id, "created": created}


@mcp.tool()
def get_ticket(ticket_id: str) -> dict:
    """Return {found, ticket}."""
    t = ticket_store.get_ticket(ticket_id)
    return {"found": t is not None, "ticket": t}


@mcp.tool()
def list_tickets(status: Optional[str] = None) -> dict:
    """Tickets newest first, optionally filtered by status. Returns {tickets, count}."""
    tickets = ticket_store.list_tickets(status)
    return {"tickets": tickets, "count": len(tickets)}


@mcp.tool()
def update_ticket_status(ticket_id: str, status: str, approved_by: Optional[str] = None) -> dict:
    """Move a ticket to awaiting_bulk_approval / dispatched / rejected / resolved.
    ``approved_by`` (optional) records who approved, e.g. a bulk approval."""
    if status not in TICKET_STATUSES:
        raise ValueError(f"invalid status {status!r}; expected one of {TICKET_STATUSES}")
    t = ticket_store.update_status(ticket_id, status, approved_by=approved_by)
    return {"ticket_id": ticket_id, "updated": t is not None, "status": t["status"] if t else None, "ticket": t}


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    mcp.run()


if __name__ == "__main__":
    main()
