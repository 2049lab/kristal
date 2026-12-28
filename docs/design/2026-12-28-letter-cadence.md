# Letter cadence

Status: accepted. Author: Kristal maintainers. Folded into [concepts §8.8](../concepts.md#88-画像的第二层解读) and
[internals/profile.md §7](../internals/profile.md#7-画像的第二层解读), which are the basis for implementation.

## Problem

Every profile update could rewrite the letter. A new user's first letter could rest on about an hour of material, and
active users triggered several model calls a day.

## Scope and interfaces

- `InterpretationPiece.hold(last, first_seen, as_of, now)` returns why a piece should not be written now; empty means go.
  It runs before material is gathered and uses only data the task has already loaded.
- `KRISTAL_LETTER_FIRST_MIN_HOURS`: hours since the user was first seen before the first letter. Default 0.
- `KRISTAL_LETTER_MIN_INTERVAL_HOURS`: hours since the last written letter. Default 0. When set, one profile day gets at
  most one letter.
- A held letter is skipped, not rescheduled. The next profile update tries again.
- The unused `growth` and `parallel` items are removed together with their stages, prompts and materials.

## Alternatives

- Counting profile days: a recording that crosses midnight counts as two days with little material.
- A fixed local time of day: needs a reliable user time zone and long delayed messages.

## Data and protocol

No schema change. `interpretation` stops returning `growth` and `parallel`; existing rows stay readable.

## Tests and risks

Tests cover the boundaries, the task path and settings wiring. A user who stops recording gets no further letter, by design.
