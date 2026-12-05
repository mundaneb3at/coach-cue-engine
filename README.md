# Coach Cue Engine

When a worker retries a scheduled reminder, users get spammed with duplicates—this cue engine claims each reminder by stable ID so the first fires and any repeat is skipped.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/cue-dark.svg">
  <img width="480" src="docs/diagrams/cue-light.svg" alt="A scheduled cue is claimed by ID. A first claim is delivered and a repeat claim is skipped in the example.">
</picture>

- **What:** An idempotent Python 3 (stdlib) reminder claim gate that prevents duplicate deliveries on retries (`mundaneb3at/coach-cue-engine`).
- **How:** Requires a worker to claim a stable cue ID before sending; the first claim delivers and writes a receipt, while any repeat claim for the same ID is skipped.
- **Run:** `python3 -m unittest discover -s tests` (expects exit `0`, 3 tests: first claim delivers, repeat skips, distinct ID delivers).

Interactive 3D view: [mundaneb3at.github.io/showroom](https://mundaneb3at.github.io/showroom/)

## Pilot Architecture

- **Scope & boundary:** In-memory pilot claim engine over synthetic cues; deterministic cue-ID deduplication enforces at-most-once delivery within the claim boundary.
- **Verification contract:** Receipt-checked delivery assertions (restarts and transport failures explicitly tracked outside smoke scope); see [Pilot Architecture](docs/PILOT-ARCHITECTURE.md).

## Deep Docs

- [Architecture & Flow](docs/ARCHITECTURE.md#coach-cue-engine)
- [Usage & Quick-Check Matrix](docs/USAGE.md#coach-cue-engine)
- [Verification & Provenance](docs/VERIFICATION.md#coach-cue-engine)
