"""Short-lived Engine A poller: validate, evaluate freshness, claim, send, exit."""

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, time as midnight_time, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from coach_io import (
    DataError,
    append_log,
    claim,
    finish_claim,
    ledger_path,
    load_plan,
    log_path,
    record_miss,
)
from discord_webhook import DeliveryResult, DeliveryState, post_webhook
from templates import format_cue


class Window(str, Enum):
    EARLY = "early"
    FRESH = "fresh"
    EXPIRED = "expired"


class DispatchResult(str, Enum):
    PENDING = "pending"
    SKIPPED = "skipped"
    CLAIMED = "claimed"
    SENT = "sent"
    MISS = "miss"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class EngineConfig:
    data_dir: Path
    webhook_env: str = "COACH_WEBHOOK_URL"
    fresh_minutes: float = 9.0


def evaluate_window(cue_at: datetime, now: datetime, fresh_minutes: float = 9.0) -> Window:
    """Freshness is inclusive from cue_at through cue_at + N minutes."""
    if cue_at.utcoffset() is None or now.utcoffset() is None:
        raise ValueError("cue_at and now must have numeric UTC offsets")
    if now < cue_at:
        return Window.EARLY
    if now <= cue_at + timedelta(minutes=fresh_minutes):
        return Window.FRESH
    return Window.EXPIRED


def _terminalize(
    cue: dict[str, Any],
    config: EngineConfig,
    state: str,
    when: datetime,
    note: str,
    message_id: str | None = None,
) -> DispatchResult:
    day = cue["cue_at_dt"].date()
    state_path = ledger_path(config.data_dir, day)
    finish_claim(state_path, cue["id"], state, when, note, message_id)
    append_log(
        log_path(config.data_dir, day),
        when,
        cue["id"],
        cue["moment"],
        state,
        note,
    )
    return DispatchResult(state)


def claim_and_dispatch(
    cue: dict[str, Any],
    now: datetime,
    config: EngineConfig,
    *,
    deliver: Callable[..., DeliveryResult] = post_webhook,
    environ: Mapping[str, str] = os.environ,
    clock: Callable[[], datetime] | None = None,
) -> DispatchResult:
    """Cross the claim/POST boundary once and leave one durable outcome."""
    if clock is None:
        clock = lambda: datetime.now().astimezone()
    cue_at = cue["cue_at_dt"]
    window = evaluate_window(cue_at, now, config.fresh_minutes)
    day = cue_at.date()
    state_path = ledger_path(config.data_dir, day)

    if window is Window.EARLY:
        return DispatchResult.PENDING
    if window is Window.EXPIRED:
        if record_miss(state_path, cue["id"], now, "freshness-expired"):
            append_log(
                log_path(config.data_dir, day),
                now,
                cue["id"],
                cue["moment"],
                "miss",
                "freshness-expired",
            )
            return DispatchResult.MISS
        return DispatchResult.SKIPPED

    if not claim(state_path, cue["id"], now):
        return DispatchResult.SKIPPED

    webhook_url = environ.get(config.webhook_env, "")
    if not webhook_url:
        return _terminalize(
            cue, config, "miss", clock(), "webhook-environment-variable-missing"
        )

    deadline = cue_at + timedelta(minutes=config.fresh_minutes)
    try:
        delivery = deliver(webhook_url, format_cue(cue), deadline)
    except Exception:
        # A transport exception could happen after bytes left this process.
        return _terminalize(
            cue, config, "ambiguous", clock(), "unexpected-post-exception-no-resend"
        )

    finished = clock()
    if delivery.state is DeliveryState.SENT:
        return _terminalize(
            cue,
            config,
            "sent",
            finished,
            delivery.note,
            delivery.message_id,
        )
    if delivery.state is DeliveryState.AMBIGUOUS:
        return _terminalize(cue, config, "ambiguous", finished, delivery.note)
    return _terminalize(cue, config, "miss", finished, delivery.note)


def process_plan(
    plan: dict[str, Any],
    now: datetime,
    config: EngineConfig,
    **dispatch_kwargs: Any,
) -> list[DispatchResult]:
    return [
        claim_and_dispatch(cue, now, config, **dispatch_kwargs)
        for cue in plan["cues"]
    ]


def default_plan_paths(data_dir: Path, now: datetime, fresh_minutes: float) -> list[Path]:
    """At midnight, include yesterday only while a boundary cue can be fresh."""
    plan_dir = data_dir / "plans"
    paths = [plan_dir / f"day-plan-{now.date().isoformat()}.json"]
    local_midnight = datetime.combine(now.date(), midnight_time.min, tzinfo=now.tzinfo)
    if now <= local_midnight + timedelta(minutes=fresh_minutes):
        yesterday = now.date() - timedelta(days=1)
        paths.insert(0, plan_dir / f"day-plan-{yesterday.isoformat()}.json")
    return paths


def run_once(
    config: EngineConfig,
    explicit_plan: Path | None = None,
    *,
    now: datetime | None = None,
    **dispatch_kwargs: Any,
) -> tuple[int, list[DispatchResult]]:
    if now is None:
        now = datetime.now().astimezone()
    paths = (
        [explicit_plan]
        if explicit_plan is not None
        else default_plan_paths(config.data_dir, now, config.fresh_minutes)
    )
    existing = [path for path in paths if path.exists()]
    if not existing:
        return 0, []

    try:
        # Validate every selected plan first: an invalid plan sends nothing in this run.
        plans = [load_plan(path) for path in existing]
    except DataError as exc:
        print(f"coach-engine: plan/state validation failed: {exc}", file=sys.stderr)
        return 2, []

    outcomes: list[DispatchResult] = []
    try:
        for plan in plans:
            outcomes.extend(process_plan(plan, now, config, **dispatch_kwargs))
    except DataError as exc:
        print(f"coach-engine: durable state failure: {exc}", file=sys.stderr)
        return 3, outcomes
    return 0, outcomes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fresh, at-most-once coach cue poller")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--plan", type=Path, help="explicit plan (used by simulation)")
    parser.add_argument("--webhook-env", default="COACH_WEBHOOK_URL")
    parser.add_argument("--fresh-minutes", type=float, default=9.0)
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=0.0,
        help="repeat interval for the manual simulation loop; production leaves this zero",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.fresh_minutes <= 0 or args.poll_seconds < 0:
        print("coach-engine: freshness must be positive and poll interval non-negative", file=sys.stderr)
        return 2
    config = EngineConfig(args.data_dir, args.webhook_env, args.fresh_minutes)
    while True:
        code, _ = run_once(config, args.plan)
        if code or not args.poll_seconds:
            return code
        try:
            time.sleep(args.poll_seconds)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())