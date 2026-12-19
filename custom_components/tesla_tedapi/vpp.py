"""Tesla's VPP programs answer (#62): whether a VPP event is running, and the
current or next one. Tesla doesn't document the answer; its shape is the one
an enrolled site sent before, during and after an event (2026-12-17/18)."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from homeassistant.util import dt as dt_util


def vpp_time(value: Any) -> datetime | None:
    """A time as Tesla sends it ({"seconds": n, "nanos": n}), seconds, or an
    ISO string with a zone."""
    if isinstance(value, dict):
        value = value.get("seconds")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
        return dt_util.as_utc(parsed) if parsed is not None and parsed.tzinfo is not None else None
    return None


def vpp_status(answer: Any, now: datetime) -> dict[str, Any] | None:
    """The site's VPP state, None when it has no program. event_active is
    Tesla's event_dispatch_state, not the event's window: Tesla holds the
    battery from the dispatch time on and may end an event early (both #62
    events stopped after 35-50 minutes of 2 hours). event is the current or
    next event that hasn't ended: start, end, hold_start (the earliest
    dispatch time) and opted_in."""
    programs = answer.get("programs") if isinstance(answer, dict) else None
    programs = [program for program in programs or [] if isinstance(program, dict)]
    if not programs:
        return None
    states = [program.get("event_dispatch_state") for program in programs]
    event: dict[str, Any] | None = None
    for program in programs:
        for item in program.get("events") or []:
            if not isinstance(item, dict):
                continue
            start, end = vpp_time(item.get("start")), vpp_time(item.get("end"))
            if start is None or end is None or end <= now or (event is not None and start >= event["start"]):
                continue
            holds = [vpp_time(dispatch.get("dispatch_time")) for dispatch in item.get("dispatches") or []
                     if isinstance(dispatch, dict)]
            event = {"start": start, "end": end, "hold_start": min((t for t in holds if t), default=None),
                     "opted_in": item.get("opted_in")}
    first = programs[0]
    return {
        "event_active": "active" in states,
        "dispatch_state": next((state for state in states if isinstance(state, str)), None),
        "participation_state": first.get("participation_state"),
        "program_type": first.get("program_type"),
        "priority": first.get("event_dispatch_priority"),
        "event": event,
    }


def vpp_event_soon(status: dict[str, Any] | None, now: datetime, lead_seconds: float) -> bool:
    """A VPP event is running, or one starts within lead_seconds and hasn't
    ended: the programs answer is then read more often."""
    if not status:
        return False
    if status.get("event_active"):
        return True
    event: dict[str, Any] | None = status.get("event")
    return event is not None and (event["start"] - now).total_seconds() <= lead_seconds and now < event["end"]
