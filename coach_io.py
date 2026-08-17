"""Validated UTF-8 plans, crash-safe ledgers, and locked shared logs."""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator

try:
    import msvcrt
except ImportError:  # pragma: no cover - Windows is the production platform.
    msvcrt = None
    import fcntl


MOMENT_FIELDS = {
    "task": "detail",
    "appointment": "location",
    "routine": "checklist",
    "session": "topic",
}
BASE_FIELDS = {"id", "moment", "at", "cue_at", "source"}
LEDGER_STATES = {"claimed", "sent", "miss", "ambiguous"}
OFFSET_RE = re.compile(r"[+-]\d{2}:\d{2}$")


class DataError(RuntimeError):
    """Input or durable state is unsafe to use; callers must fail closed."""


def _aware_datetime(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not OFFSET_RE.search(value):
        raise DataError(f"{field} must be an ISO datetime with a numeric UTC offset")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise DataError(f"invalid {field}: {exc}") from exc
    if parsed.utcoffset() is None:
        raise DataError(f"{field} must be offset-aware")
    return parsed


def _read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8", errors="strict") as handle:
            return json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DataError(f"cannot read valid UTF-8 JSON from {path}: {exc}") from exc


def load_plan(path: Path | str) -> dict[str, Any]:
    """Load and fully validate a day plan before allowing any cue to fire."""
    plan_path = Path(path)
    raw = _read_json(plan_path)
    if not isinstance(raw, dict) or "date" not in raw or "cues" not in raw:
        raise DataError("plan requires date and cues")
    try:
        plan_date = date.fromisoformat(raw["date"])
    except (TypeError, ValueError) as exc:
        raise DataError("plan date must be YYYY-MM-DD") from exc
    if not isinstance(raw["cues"], list):
        raise DataError("plan cues must be a list")

    validated: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, original in enumerate(raw["cues"]):
        if not isinstance(original, dict):
            raise DataError(f"cue {index} must be an object")
        missing = BASE_FIELDS - original.keys()
        if missing:
            raise DataError(f"cue {index} missing fields: {', '.join(sorted(missing))}")
        cue_id = original["id"]
        if not isinstance(cue_id, str) or not cue_id.strip():
            raise DataError(f"cue {index} id must be a non-empty string")
        if cue_id in seen:
            raise DataError(f"duplicate cue id: {cue_id}")
        seen.add(cue_id)

        moment = original["moment"]
        if moment not in MOMENT_FIELDS:
            raise DataError(f"cue {cue_id} has unknown moment: {moment}")
        value_field = MOMENT_FIELDS[moment]
        if value_field not in original:
            raise DataError(f"cue {cue_id} missing field: {value_field}")
        for field in ("source", value_field):
            if not isinstance(original[field], str) or not original[field].strip():
                raise DataError(f"cue {cue_id} field {field} must be a non-empty string")

        at_dt = _aware_datetime(original["at"], f"cue {cue_id} at")
        cue_at_dt = _aware_datetime(original["cue_at"], f"cue {cue_id} cue_at")
        if cue_at_dt.date() != plan_date:
            raise DataError(f"cue {cue_id} cue_at date does not match plan date")
        if at_dt <= cue_at_dt:
            raise DataError(f"cue {cue_id} at must be after cue_at")

        cue = dict(original)  # Preserve unknown extension fields without interpreting them.
        cue["at_dt"] = at_dt
        cue["cue_at_dt"] = cue_at_dt
        validated.append(cue)

    return {"date": plan_date, "cues": validated, "path": plan_path}


@contextmanager
def locked_file(path: Path | str) -> Iterator[None]:
    """Hold a one-byte inter-process lock; msvcrt is the Windows protocol."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
            os.fsync(handle.fileno())
        handle.seek(0)
        if msvcrt is not None:
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:  # pragma: no cover
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if msvcrt is not None:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def atomic_write_json(path: Path | str, value: Any) -> None:
    """Commit UTF-8 JSON by fsyncing a same-directory temp then replacing."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def ledger_path(data_dir: Path | str, plan_date: date | str) -> Path:
    day = plan_date.isoformat() if isinstance(plan_date, date) else plan_date
    return Path(data_dir) / "state" / f"sent-{day}.json"


def log_path(data_dir: Path | str, plan_date: date | str) -> Path:
    day = plan_date.isoformat() if isinstance(plan_date, date) else plan_date
    return Path(data_dir) / "logs" / f"coach-log-{day}.log"


def _load_ledger(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "cues": {}}
    ledger = _read_json(path)
    if not isinstance(ledger, dict) or ledger.get("version") != 1:
        raise DataError(f"invalid ledger header: {path}")
    cues = ledger.get("cues")
    if not isinstance(cues, dict):
        raise DataError(f"invalid ledger cues: {path}")
    for cue_id, entry in cues.items():
        if not isinstance(cue_id, str) or not isinstance(entry, dict):
            raise DataError(f"invalid ledger entry: {path}")
        if entry.get("state") not in LEDGER_STATES:
            raise DataError(f"invalid ledger state for {cue_id}")
    return ledger


def read_ledger(path: Path | str) -> dict[str, Any]:
    """Read ledger for inspection; malformed state is never auto-repaired."""
    return _load_ledger(Path(path))


def claim(path: Path | str, cue_id: str, when: datetime) -> bool:
    """Atomically create the pre-POST claim. Existing ids always win."""
    target = Path(path)
    with locked_file(target.with_suffix(target.suffix + ".lock")):
        ledger = _load_ledger(target)
        if cue_id in ledger["cues"]:
            return False
        ledger["cues"][cue_id] = {
            "state": "claimed",
            "claimed_at": when.isoformat(),
        }
        atomic_write_json(target, ledger)
        return True


def record_miss(path: Path | str, cue_id: str, when: datetime, note: str) -> bool:
    """Record an unclaimed expired cue without ever posting it."""
    target = Path(path)
    with locked_file(target.with_suffix(target.suffix + ".lock")):
        ledger = _load_ledger(target)
        if cue_id in ledger["cues"]:
            return False
        ledger["cues"][cue_id] = {
            "state": "miss",
            "miss_at": when.isoformat(),
            "note": sanitize(note),
        }
        atomic_write_json(target, ledger)
        return True


def finish_claim(
    path: Path | str,
    cue_id: str,
    state: str,
    when: datetime,
    note: str = "",
    message_id: str | None = None,
) -> bool:
    """Convert a claim to exactly one terminal outcome under the same lock."""
    if state not in {"sent", "miss", "ambiguous"}:
        raise ValueError(f"invalid terminal state: {state}")
    target = Path(path)
    with locked_file(target.with_suffix(target.suffix + ".lock")):
        ledger = _load_ledger(target)
        entry = ledger["cues"].get(cue_id)
        if not entry or entry.get("state") != "claimed":
            return False
        entry["state"] = state
        entry[f"{state}_at"] = when.isoformat()
        if note:
            entry["note"] = sanitize(note)
        if message_id:
            entry["message_id"] = str(message_id)
        atomic_write_json(target, ledger)
        return True


def sanitize(value: Any) -> str:
    """Remove line and column delimiters from untrusted log fields."""
    return str(value).replace("\r", " ").replace("\n", " ").replace("|", " ").strip()


def append_log(
    path: Path | str,
    when: datetime,
    cue_id: str,
    moment: str,
    state: str,
    note: str = "",
) -> None:
    """Append one UTF-8 event while holding the shared per-day lock."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = "|".join(
        sanitize(field)
        for field in (when.isoformat(), "engine-a", cue_id, moment, state, note)
    ) + "\n"
    lock = target.with_suffix(target.suffix + ".lock")
    with locked_file(lock):
        with target.open("ab") as handle:
            handle.write(line.encode("utf-8", errors="strict"))
            handle.flush()
            os.fsync(handle.fileno())
