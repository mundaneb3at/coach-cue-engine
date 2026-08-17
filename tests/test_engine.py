"""Regression tests for Engine A correctness boundaries."""

from __future__ import annotations

import contextlib
import io
import json
import socket
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST_TEMP = ROOT / "tests" / "_runtime"
TEST_TEMP.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT))


def fresh_test_root(case: unittest.TestCase) -> Path:
    """Use a stable case directory (pre-created by the managed Windows sandbox)."""
    root = TEST_TEMP / f"{type(case).__name__}-{case._testMethodName}"
    root.mkdir(parents=True, exist_ok=True)
    (root / "state").mkdir(exist_ok=True)
    (root / "logs").mkdir(exist_ok=True)
    for item in root.rglob("*"):
        if item.is_file():
            item.unlink()
    return root

from coach_io import (  # noqa: E402
    DataError,
    append_log,
    claim,
    finish_claim,
    ledger_path,
    load_plan,
    read_ledger,
    record_miss,
)
from cue_engine import (  # noqa: E402
    DispatchResult,
    EngineConfig,
    Window,
    claim_and_dispatch,
    default_plan_paths,
    evaluate_window,
    run_once,
)
from discord_webhook import (  # noqa: E402
    DeliveryResult,
    DeliveryState,
    classify_http_status,
    post_webhook,
)
from templates import format_cue  # noqa: E402


PACIFIC = timezone(timedelta(hours=-7))


def cue_dict(
    cue_id: str = "task-1",
    moment: str = "task",
    cue_at: datetime | None = None,
) -> dict:
    cue_at = cue_at or datetime(2026, 7, 13, 12, 0, tzinfo=PACIFIC)
    leads = {"task": 60, "appointment": 180, "routine": 120, "session": 15}
    values = {
        "task": ("detail", "rice bowl"),
        "appointment": ("location", "strength"),
        "routine": ("checklist", "lights low; phone away"),
        "session": ("topic", "Statics C5"),
    }
    key, value = values[moment]
    return {
        "id": cue_id,
        "moment": moment,
        "at": (cue_at + timedelta(minutes=leads[moment])).isoformat(),
        "cue_at": cue_at.isoformat(),
        "source": "unit-test",
        key: value,
    }


def write_plan(path: Path, cues: list[dict], plan_date: str | None = None) -> None:
    date_value = plan_date or cues[0]["cue_at"][:10]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"date": date_value, "cues": cues}, indent=2),
        encoding="utf-8",
    )


class FakeResponse:
    def __init__(self, status: int = 200, payload: bytes = b'{"id":"msg-1"}'):
        self.status = status
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def getcode(self):
        return self.status

    def read(self):
        return self.payload


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.cue_at = datetime(2026, 7, 13, 9, 0, tzinfo=PACIFIC)

    def test_before_window_is_early(self):
        self.assertEqual(
            evaluate_window(self.cue_at, self.cue_at - timedelta(microseconds=1)),
            Window.EARLY,
        )

    def test_window_start_is_fresh(self):
        self.assertEqual(evaluate_window(self.cue_at, self.cue_at), Window.FRESH)

    def test_nine_minute_boundary_is_fresh(self):
        self.assertEqual(
            evaluate_window(self.cue_at, self.cue_at + timedelta(minutes=9)),
            Window.FRESH,
        )

    def test_after_nine_minutes_is_expired(self):
        self.assertEqual(
            evaluate_window(
                self.cue_at,
                self.cue_at + timedelta(minutes=9, microseconds=1),
            ),
            Window.EXPIRED,
        )


class PlanValidationTests(unittest.TestCase):
    def setUp(self):
        self.root = fresh_test_root(self)
        self.path = self.root / "plan.json"

    def tearDown(self):
        pass

    def test_duplicate_ids_fail_closed(self):
        first = cue_dict("duplicate")
        second = cue_dict("duplicate", "session")
        write_plan(self.path, [first, second])
        with self.assertRaisesRegex(DataError, "duplicate cue id"):
            load_plan(self.path)

    def test_unknown_extra_fields_are_ignored(self):
        cue = cue_dict()
        cue["kind"] = "future"
        cue["touches"] = ["calendar"]
        cue["riders"] = {"not_before": "later"}
        write_plan(self.path, [cue])
        loaded = load_plan(self.path)["cues"][0]
        self.assertEqual(loaded["kind"], "future")
        self.assertEqual(loaded["moment"], "task")

    def test_bare_datetime_is_rejected(self):
        cue = cue_dict()
        cue["cue_at"] = "2026-07-13T12:00:00"
        write_plan(self.path, [cue])
        with self.assertRaisesRegex(DataError, "numeric UTC offset"):
            load_plan(self.path)

    def test_wrong_plan_date_is_rejected(self):
        write_plan(self.path, [cue_dict()], "2026-07-12")
        with self.assertRaisesRegex(DataError, "does not match"):
            load_plan(self.path)

    def test_duplicate_plan_causes_run_to_send_nothing(self):
        cue = cue_dict("same")
        write_plan(self.path, [cue, dict(cue)])
        calls = []
        config = EngineConfig(self.root)
        with contextlib.redirect_stderr(io.StringIO()):
            code, outcomes = run_once(
                config,
                self.path,
                now=datetime.fromisoformat(cue["cue_at"]),
                deliver=lambda *args: calls.append(args),
            )
        self.assertEqual(code, 2)
        self.assertEqual(outcomes, [])
        self.assertEqual(calls, [])


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.root = fresh_test_root(self)
        self.now = datetime(2026, 7, 13, 12, 0, tzinfo=PACIFIC)
        self.path = ledger_path(self.root, self.now.date())

    def tearDown(self):
        pass

    def state(self, cue_id: str) -> dict:
        return read_ledger(self.path)["cues"][cue_id]

    def test_claim_is_durable_and_second_claim_loses(self):
        self.assertTrue(claim(self.path, "a", self.now))
        self.assertEqual(self.state("a")["state"], "claimed")
        self.assertFalse(claim(self.path, "a", self.now))

    def test_claim_can_finish_sent(self):
        claim(self.path, "a", self.now)
        self.assertTrue(
            finish_claim(self.path, "a", "sent", self.now, "accepted", "42")
        )
        self.assertEqual(self.state("a")["state"], "sent")
        self.assertEqual(self.state("a")["message_id"], "42")

    def test_expired_unclaimed_cue_becomes_miss(self):
        self.assertTrue(record_miss(self.path, "b", self.now, "expired"))
        self.assertEqual(self.state("b")["state"], "miss")

    def test_claim_can_finish_ambiguous(self):
        claim(self.path, "c", self.now)
        finish_claim(self.path, "c", "ambiguous", self.now, "timeout")
        self.assertEqual(self.state("c")["state"], "ambiguous")

    def test_log_fields_cannot_inject_rows_or_columns(self):
        path = self.root / "logs" / "coach.log"
        append_log(path, self.now, "id", "task|fake\nrow", "miss", "x|y\r\nz")
        text = path.read_text(encoding="utf-8")
        self.assertEqual(len(text.splitlines()), 1)
        self.assertEqual(text.count("|"), 5)
        self.assertIn("task fake row", text)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.data = fresh_test_root(self)
        self.config = EngineConfig(self.data)
        self.raw = cue_dict()
        self.plan_path = self.data / "plan.json"
        write_plan(self.plan_path, [self.raw])
        self.cue = load_plan(self.plan_path)["cues"][0]
        self.now = self.cue["cue_at_dt"]

    def tearDown(self):
        pass

    def state(self):
        path = ledger_path(self.data, self.now.date())
        return read_ledger(path)["cues"][self.cue["id"]]["state"]

    def test_success_sends_once_and_restart_skips(self):
        calls = []

        def deliver(*args):
            calls.append(args)
            return DeliveryResult(DeliveryState.SENT, "ok", "m1")

        kwargs = {
            "deliver": deliver,
            "environ": {"COACH_WEBHOOK_URL": "secret"},
            "clock": lambda: self.now,
        }
        self.assertEqual(
            claim_and_dispatch(self.cue, self.now, self.config, **kwargs),
            DispatchResult.SENT,
        )
        self.assertEqual(
            claim_and_dispatch(self.cue, self.now, self.config, **kwargs),
            DispatchResult.SKIPPED,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.state(), "sent")

    def test_expired_is_silent_miss_without_post(self):
        calls = []
        result = claim_and_dispatch(
            self.cue,
            self.now + timedelta(minutes=10),
            self.config,
            deliver=lambda *args: calls.append(args),
        )
        self.assertEqual(result, DispatchResult.MISS)
        self.assertEqual(calls, [])
        self.assertEqual(self.state(), "miss")

    def test_timeout_result_becomes_ambiguous(self):
        result = claim_and_dispatch(
            self.cue,
            self.now,
            self.config,
            deliver=lambda *args: DeliveryResult(
                DeliveryState.AMBIGUOUS, "timeout-after-post-no-resend"
            ),
            environ={"COACH_WEBHOOK_URL": "secret"},
            clock=lambda: self.now,
        )
        self.assertEqual(result, DispatchResult.AMBIGUOUS)
        self.assertEqual(self.state(), "ambiguous")

    def test_missing_environment_becomes_miss_without_exposing_value(self):
        result = claim_and_dispatch(
            self.cue,
            self.now,
            self.config,
            environ={},
            clock=lambda: self.now,
        )
        self.assertEqual(result, DispatchResult.MISS)
        self.assertEqual(self.state(), "miss")


class RetryTests(unittest.TestCase):
    def test_status_classification(self):
        self.assertEqual(classify_http_status(204), "success")
        self.assertEqual(classify_http_status(429), "rate-limit")
        self.assertEqual(classify_http_status(503), "transient")
        self.assertEqual(classify_http_status(401), "permanent")

    def test_two_5xx_retries_use_one_and_three_seconds(self):
        now = datetime(2026, 7, 13, 12, 0, tzinfo=timezone.utc)
        events = [
            urllib.error.HTTPError("x", 500, "", None, None),
            urllib.error.HTTPError("x", 503, "", None, None),
            FakeResponse(),
        ]
        sleeps = []

        def opener(*args, **kwargs):
            item = events.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        result = post_webhook(
            "https://example.invalid/hook",
            "hello",
            now + timedelta(minutes=1),
            opener=opener,
            now_fn=lambda: now,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(result.state, DeliveryState.SENT)
        self.assertEqual(sleeps, [1.0, 3.0])

    def test_429_retries_when_delay_fits(self):
        now = datetime(2026, 7, 13, 12, 0, tzinfo=timezone.utc)
        error = urllib.error.HTTPError(
            "x", 429, "", None, io.BytesIO(b'{"retry_after":2.0}')
        )
        events = [error, FakeResponse()]
        sleeps = []

        def opener(*args, **kwargs):
            item = events.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        result = post_webhook(
            "https://example.invalid/hook",
            "hello",
            now + timedelta(seconds=3),
            opener=opener,
            now_fn=lambda: now,
            sleep_fn=sleeps.append,
            jitter_fn=lambda: 0.1,
        )
        self.assertEqual(result.state, DeliveryState.SENT)
        self.assertEqual(sleeps, [2.1])

    def test_429_does_not_retry_past_freshness(self):
        now = datetime(2026, 7, 13, 12, 0, tzinfo=timezone.utc)
        error = urllib.error.HTTPError(
            "x", 429, "", None, io.BytesIO(b'{"retry_after":10}')
        )
        calls = []

        def opener(*args, **kwargs):
            calls.append(1)
            raise error

        result = post_webhook(
            "https://example.invalid/hook",
            "hello",
            now + timedelta(seconds=5),
            opener=opener,
            now_fn=lambda: now,
            sleep_fn=lambda delay: self.fail("must not sleep"),
            jitter_fn=lambda: 0.0,
        )
        self.assertEqual(result.state, DeliveryState.MISS)
        self.assertEqual(len(calls), 1)

    def test_timeout_is_ambiguous_and_never_retried(self):
        now = datetime(2026, 7, 13, 12, 0, tzinfo=timezone.utc)
        calls = []

        def opener(*args, **kwargs):
            calls.append(1)
            raise urllib.error.URLError(socket.timeout("timed out"))

        result = post_webhook(
            "https://example.invalid/hook",
            "hello",
            now + timedelta(minutes=1),
            opener=opener,
            now_fn=lambda: now,
        )
        self.assertEqual(result.state, DeliveryState.AMBIGUOUS)
        self.assertEqual(len(calls), 1)

    def test_other_4xx_is_permanent_miss(self):
        now = datetime(2026, 7, 13, 12, 0, tzinfo=timezone.utc)

        def opener(*args, **kwargs):
            raise urllib.error.HTTPError("x", 401, "", None, None)

        result = post_webhook(
            "https://example.invalid/hook",
            "hello",
            now + timedelta(minutes=1),
            opener=opener,
            now_fn=lambda: now,
        )
        self.assertEqual(result.state, DeliveryState.MISS)


class ClockIdentityTests(unittest.TestCase):
    def test_midnight_rollover_inspects_yesterday_only_inside_freshness(self):
        root = Path("data")
        early = datetime(2026, 7, 14, 0, 8, tzinfo=PACIFIC)
        paths = default_plan_paths(root, early, 9)
        self.assertEqual(
            [path.name for path in paths],
            ["day-plan-2026-07-13.json", "day-plan-2026-07-14.json"],
        )
        late = datetime(2026, 7, 14, 0, 10, tzinfo=PACIFIC)
        self.assertEqual(
            [path.name for path in default_plan_paths(root, late, 9)],
            ["day-plan-2026-07-14.json"],
        )

    def test_dst_fallback_offsets_are_distinct_instants_and_ids(self):
        first = datetime.fromisoformat("2026-11-01T01:30:00-07:00")
        second = datetime.fromisoformat("2026-11-01T01:30:00-08:00")
        self.assertNotEqual(first.timestamp(), second.timestamp())
        root = fresh_test_root(self)
        path = ledger_path(root, first.date())
        self.assertTrue(claim(path, "session-0130-minus07", first))
        self.assertTrue(claim(path, "session-0130-minus08", second))
        entries = read_ledger(path)["cues"]
        self.assertEqual(len(entries), 2)
        self.assertNotEqual(
            entries["session-0130-minus07"]["claimed_at"],
            entries["session-0130-minus08"]["claimed_at"],
        )


class TemplateTests(unittest.TestCase):
    def test_four_v1_one_liners_are_exact(self):
        base = datetime(2026, 7, 13, 12, 0, tzinfo=PACIFIC)
        expected = {
            "task": "\U0001f4cb Task due in ~1h (rice bowl). Decide now, not at 0.",
            "appointment": "\U0001f4c5 Appointment in 3h (strength). On the board so it doesn't ambush you at T-0.",
            "routine": "\U0001f319 Routine at 14:00. Checklist: lights low; phone away. Reply `done` to log it.",
            "session": "\U0001f4da Statics C5 starts in 15. Reply `start` when you sit down.",
        }
        for moment, text in expected.items():
            raw = cue_dict(moment=moment, cue_at=base)
            path = Path(self._testMethodName + ".json")
            cue = dict(raw)
            cue["at_dt"] = datetime.fromisoformat(raw["at"])
            self.assertEqual(format_cue(cue), text)
            self.assertNotIn("\n", format_cue(cue))


if __name__ == "__main__":
    unittest.main()
