"""Fixed Discord cue messages for Engine A."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable


def _one_line(value: Any) -> str:
    """Keep plan-provided text on the single line promised by the v1 formats."""
    return " ".join(str(value).splitlines()).strip()


def _local_time(value: datetime) -> str:
    return value.strftime("%H:%M")


def task(cue: dict[str, Any]) -> str:
    return (
        "\U0001f4cb Task due in ~1h ({0}). Decide now, not at 0."
    ).format(_one_line(cue["detail"]))


def routine(cue: dict[str, Any]) -> str:
    return (
        "\U0001f319 Routine at {0}. Checklist: {1}. "
        "Reply `done` to log it."
    ).format(_local_time(cue["at_dt"]), _one_line(cue["checklist"]))


def appointment(cue: dict[str, Any]) -> str:
    return (
        "\U0001f4c5 Appointment in 3h ({0}). On the board so it "
        "doesn't ambush you at T-0."
    ).format(_one_line(cue["location"]))


def session(cue: dict[str, Any]) -> str:
    return "\U0001f4da {0} starts in 15. Reply `start` when you sit down.".format(
        _one_line(cue["topic"])
    )


FORMATTERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "task": task,
    "routine": routine,
    "appointment": appointment,
    "session": session,
}


def format_cue(cue: dict[str, Any]) -> str:
    """Render one validated cue; validation guarantees a known moment."""
    return FORMATTERS[cue["moment"]](cue)
