# AGENTS.md

Notes for coding agents working in this repository. People should start with `README.md`.

## Checks

- Tests: `python -m unittest discover -s tests`
- Patch whitespace: `git diff --check`

## Files

- `cue_engine.py` - decides which cue is due and prevents duplicate sends.
- `coach_io.py` - plan and state files.
- `templates.py` - cue text.
- `discord_webhook.py` - delivery. Replace it with a test double in tests.
- `sim/make-sim-plan.py` - writes an invented plan for a dry run.
- `register-task.ps1` - registers a Windows scheduled task.

## Rules

- Do not run `register-task.ps1` or send to a real webhook to verify a change.
- Use invented plans and fake webhook URLs in tests, never a real schedule or credential.
- A passing test suite does not show that the scheduled task is running. Say which one you checked.
