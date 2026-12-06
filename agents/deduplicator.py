"""Alarm Deduplicator agent (CLAUDE.md section 9.1). Pure Python, no LLM."""

from __future__ import annotations

import logging
from typing import Iterable, Optional

from common.models import INFO_TYPES, Alarm, DedupAlarm

log = logging.getLogger(__name__)

_SEVERITY_RANK = {"critical": 0, "major": 1, "minor": 2, "warning": 3}
FLAP_THRESHOLD = 3


def deduplicate(alarms: Iterable[Alarm]) -> tuple[list[DedupAlarm], list[Alarm]]:
    """Collapse repeats by ``(node_id, alarm_type, peer_node)``.

    Returns ``(dedup_alarms, info_alarms)``: SERVICE/LOCAL alarms deduplicated (ordered by
    first occurrence) and INFO alarms kept aside (they never feed root-cause inference).
    """
    groups: dict[tuple[str, str, Optional[str]], list[Alarm]] = {}
    info: list[Alarm] = []
    for a in sorted(alarms, key=lambda x: (x.ts, x.alarm_id)):
        if a.alarm_type in INFO_TYPES:
            info.append(a)
            continue
        groups.setdefault((a.node_id, a.alarm_type, a.peer_node), []).append(a)

    out = []
    for (node, atype, peer), items in groups.items():
        out.append(
            DedupAlarm(
                node_id=node,
                alarm_type=atype,
                peer_node=peer,
                severity=min((i.severity for i in items), key=lambda s: _SEVERITY_RANK.get(s, 9)),
                first_ts=items[0].ts,
                last_ts=items[-1].ts,
                count=len(items),
                flapping=len(items) >= FLAP_THRESHOLD,
                alarm_ids=[i.alarm_id for i in items],
            )
        )
    out.sort(key=lambda d: (d.first_ts, d.node_id, d.alarm_type))
    log.debug("dedup: %d raw -> %d keys (+%d info)", sum(d.count for d in out) + len(info), len(out), len(info))
    return out, info


def compression(alarms: list[Alarm]) -> tuple[int, int]:
    """(raw count, deduped count incl. info alarms) - handy for logs and the UI."""
    dedup, info = deduplicate(alarms)
    return len(alarms), len(dedup) + len(info)
