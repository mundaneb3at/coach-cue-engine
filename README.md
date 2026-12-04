# Coach Cue Engine

<!-- mobile-diagram -->
<p align="center"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagram-mobile-dark.svg">
  <img src="docs/diagram-mobile-light.svg" width="360" alt="Mock cue delivery">
</picture></p>

A short-lived Windows poller that sends scheduled reminders ("cues") to a
Discord webhook, with a delivery contract designed so a duplicate send or a
silently dropped reminder is structurally impossible to mistake for the
other. There is no daemon, no bot, no database, and no late catch-up
behavior — it runs on a five-minute Task Scheduler trigger, does one pass,
and exits.

## What it does

This is the actual product. Everything else in the repo exists to uphold it.

- **At-most-once delivery.** A cue is sent zero or one times, never twice
  (one assumption about 5xx replies is listed under [Limits](#limits)).
- **Claim-is-durable.** Before any network call, the engine atomically
  claims the cue in a crash-safe, file-locked ledger. Once claimed, no other
  process (and no restarted instance of this one) can claim it again — so a
  crash or a restart mid-run can *miss* a cue, but it can never *duplicate*
  one.
- **Timeout becomes permanently ambiguous, not retried.** If the HTTP
  request times out, the engine cannot know whether Discord received it
  before the connection dropped. That outcome is recorded as `ambiguous`
  and is terminal — it is never blindly retried, because a retry could
  double-send a message that already went out.
- **Freshness is a closed window, not a queue.** A cue is only sendable from
  `cue_at` through `cue_at + 9 minutes`, inclusive. Outside that window it
  is either not yet due or a silent `miss` — nothing is queued for later,
  and nothing catches up after a sleeping machine wakes up.
- **DST-safe scheduling.** Every timestamp is timezone-aware with a numeric
  UTC offset (never a bare local time), so a fallback transition that
  repeats a wall-clock hour still produces two distinct, individually
  claimable instants instead of a collision.

## Diagram

One poll, from the trigger to the recorded outcome:

```mermaid
flowchart TD
    task["Task Scheduler, every 5 minutes<br/>register-task.ps1"] --> run["run_once<br/>cue_engine.py"]
    plan[("plans/day-plan-DATE.json")] --> load["load_plan<br/>coach_io.py"]
    run --> load
    load -->|invalid| stop["exit 2, nothing sent"]
    load -->|valid| window{"evaluate_window<br/>cue_engine.py"}
    window -->|early| wait["left for a later poll"]
    window -->|expired| miss["record_miss<br/>coach_io.py"]
    window -->|fresh| claim{"claim<br/>coach_io.py"}
    claim -->|already in ledger| skip["skipped"]
    claim -->|new claim| text["format_cue<br/>templates.py"]
    text --> post["post_webhook<br/>discord_webhook.py"]
    post -->|sent, miss or ambiguous| finish["finish_claim<br/>coach_io.py"]
    finish --> ledger[("state/sent-DATE.json")]
    miss --> ledger
    claim -.->|written before any network call| ledger
```

What the ledger can say about one cue:

```mermaid
stateDiagram-v2
    [*] --> claimed: fresh, claimed before the POST
    [*] --> miss: window expired with no claim
    claimed --> sent: Discord accepted
    claimed --> miss: permanent error, retries used up, or no webhook set
    claimed --> ambiguous: timeout or unexpected exception
    sent --> [*]
    miss --> [*]
    ambiguous --> [*]
```

A crash after the claim leaves the cue at `claimed`. It is not sent again.

## How to run it

### Requirements and setup

- Windows 11 with Python 3.10 or newer; standard library only.
- A production Discord webhook and a separate test webhook.
- A writable data directory outside this repository.
- Any way of putting a secret into a persistent (User/Machine scope)
  environment variable without it ever touching a file, log, or terminal
  history — e.g. `setx` from an elevated prompt, or a clipboard-reading
  helper of your own.

```powershell
[Environment]::SetEnvironmentVariable("COACH_WEBHOOK_URL", (Get-Clipboard), "User")
[Environment]::SetEnvironmentVariable("COACH_TEST_WEBHOOK_URL", (Get-Clipboard), "User")
```

Never paste a webhook URL into a plan, command, source file, test, log,
screenshot, or commit. The engine reads the value only from the
environment variable named by `--webhook-env`.

### Day-plan schema

Production plans live at `<data-dir>\plans\day-plan-YYYY-MM-DD.json`. The
date is the local date of `cue_at`, not necessarily the later event time.
Every datetime must include a numeric UTC offset.

```json
{
  "date": "2026-07-13",
  "cues": [
    {
      "id": "task-20260713-lunch-v1",
      "moment": "task",
      "at": "2026-07-13T13:00:00-07:00",
      "cue_at": "2026-07-13T12:00:00-07:00",
      "source": "planner",
      "detail": "reply to the open ticket"
    }
  ]
}
```

All cues require `id`, `moment`, `at`, `cue_at`, and `source`. The `moment`
value selects one extra required field: `task` needs `detail`,
`appointment` needs `location`, `routine` needs `checklist`, and `session`
needs `topic`. IDs are immutable and unique within the plan; duplicates fail
the entire plan closed. Unknown extra fields are retained but ignored so
later phases can extend the schema safely.

Runtime files are per cue-date:

- `state\sent-YYYY-MM-DD.json`: atomic ledger with `claimed`, `sent`,
  `miss`, or `ambiguous` and timestamps.
- `logs\coach-log-YYYY-MM-DD.log`: UTF-8 shared log guarded by a Windows
  file lock. CR, LF, and `|` are stripped from untrusted fields.

### Commands

One production-style poll from the project directory:

```powershell
python .\cue_engine.py --data-dir D:\CoachData
```

Registration is a separate, manual script — do not register the live task
until the simulation gate below has passed twice:

```powershell
.\register-task.ps1 -Action Register -DataPath D:\CoachData
.\register-task.ps1 -Action Inspect
.\register-task.ps1 -Action Unregister
```

It resolves a real `pythonw.exe`, creates `CoachCueEngine` with a PT5M
repetition, `StartWhenAvailable=false`, `IgnoreNew`, and a two-minute
execution limit, then verifies those properties against the registered
task. This script must not be run as part of an automated build or test.

## How it is checked

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
```

`tests/test_engine.py` is the suite. CI (`.github/workflows/ci.yml`) runs that command on
`windows-latest` for every push and pull request. The suite does not show that a scheduled task
is running; the simulation gate and `register-task.ps1 -Action Inspect` cover that.

### Simulation gate

Run this against the test webhook before ever registering the live task:

1. Create a dedicated test Discord webhook and store it as
   `COACH_TEST_WEBHOOK_URL`; confirm the secret appears in no file or
   output.
2. Generate a compressed-time run with
   `python .\sim\make-sim-plan.py --run-id A`; inspect the JSON and confirm
   four unique IDs and aware timestamps at approximately now+1, +4, +7, and
   +10 minutes.
3. Start
   `python .\cue_engine.py --plan .\sim\sim-plan-A.json --data-dir .\sim\data-A --webhook-env COACH_TEST_WEBHOOK_URL --poll-seconds 15 --fresh-minutes 2`;
   confirm every cue arrives once, in order, inside freshness.
4. Restart the engine mid-run with the same command; confirm sent cues do
   not repeat.
5. Disable the network for one cue, restore it inside freshness, and
   confirm exactly one recovery send.
6. Keep the network down past another cue; confirm a silent `miss` and no
   message after reconnect.
7. Inspect the UTF-8 JSON and logs: one terminal outcome per ID, intact
   lines, and no webhook URL anywhere.
8. Repeat with a second `--run-id`, an isolated data directory, and no
   intervening code or configuration changes.
9. Only after two clean runs should you manually register the live task.
   Verify `PT5M`, `IgnoreNew`, two minutes, and `StartWhenAvailable=false`.
   Retain both simulation logs.

If a run ID already exists, the generator refuses to overwrite it — choose
a new run ID and isolated data directory rather than deleting evidence.

## Limits

- Windows is the supported platform: scheduling uses Task Scheduler, and CI runs on Windows only.
  The ledger lock uses `msvcrt`. `coach_io.py` has an `fcntl` fallback for other systems, which
  CI does not cover.
- Python 3.10 or newer. Standard library only, so there are no dependencies to install.
- At-most-once assumes that a 5xx reply means Discord did not post the message. Those replies and
  non-timeout network failures are retried (see below), so a message that was posted despite such
  a failure could appear twice.
- A cue can be missed. A crash after the claim, or a machine asleep past the window, is not made
  up later.

### Recovery and interpretation

- Malformed UTF-8, invalid JSON, duplicate IDs, a wrong plan date, or
  unreadable state fails closed. Correct the source file; the engine never
  auto-repairs it.
- A crash before claim lets the next poll try again. A crash after claim
  can miss the cue but cannot duplicate it. Do not delete a stranded claim
  to force a resend.
- `ambiguous` means a POST may have reached Discord before a timeout. It is
  terminal and must not be resent.
- 429 retries occur only when `retry_after` fits inside the freshness
  window. Selected 5xx and non-timeout network failures get at most two
  retries after 1 and 3 seconds. Other 4xx responses are permanent misses.
- A wake inside the freshness window may send; a wake afterward records
  `miss`. Nothing is queued for later.
- Task Scheduler result `0x800710E0` after a missed/asleep invocation is
  expected-normal — the task instance did not start, and freshness is still
  enforced in Python. Inspect the next scheduled run and the ledger; do not
  weaken freshness or enable `StartWhenAvailable`.

## For coding agents

See [AGENTS.md](AGENTS.md).

## License

MIT. See [LICENSE](LICENSE).
