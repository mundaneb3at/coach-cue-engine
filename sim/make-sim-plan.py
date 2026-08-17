"""Generate an isolated four-cue compressed-time simulation day plan."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Sequence


RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
MOMENTS = (
    ("task", 1, 60, "detail", "reply to the open ticket"),
    ("appointment", 4, 180, "location", "conference room B"),
    ("routine", 7, 120, "checklist", "lights low; prep tomorrow; phone away"),
    ("session", 10, 15, "topic", "one focused work block"),
)


def make_plan(run_id: str, now: datetime | None = None) -> dict:
    if not RUN_ID_RE.fullmatch(run_id):
        raise ValueError("run-id may contain only letters, digits, dot, underscore, and dash")
    base = (now or datetime.now().astimezone()).replace(microsecond=0)
    cues = []
    for moment, delay, lead, value_field, value in MOMENTS:
        cue_at = base + timedelta(minutes=delay)
        at = cue_at + timedelta(minutes=lead)
        cues.append(
            {
                "id": f"sim-{run_id}-{moment}-{cue_at.strftime('%Y%m%dT%H%M%S%z')}",
                "moment": moment,
                "at": at.isoformat(),
                "cue_at": cue_at.isoformat(),
                "source": f"simulation-{run_id}",
                value_field: value,
            }
        )
    cue_dates = {cue["cue_at"][:10] for cue in cues}
    if len(cue_dates) != 1:
        raise ValueError("simulation crosses local midnight; rerun after midnight")
    return {"date": next(iter(cue_dates)), "cues": cues}


def write_new(path: Path, value: dict) -> None:
    if path.exists():
        raise FileExistsError(f"refusing to overwrite existing simulation plan: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    output = args.output or Path(__file__).parent / f"sim-plan-{args.run_id}.json"
    try:
        plan = make_plan(args.run_id)
        write_new(output, plan)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(f"wrote {output} with {len(plan['cues'])} unique cues")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
