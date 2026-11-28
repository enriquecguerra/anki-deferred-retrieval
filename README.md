# Deferred Retrieval (Snooze)

A lightweight, native-bury **Snooze** add-on for Anki Desktop (Anki 25.x & 26.x, including FSRS and V3 scheduler).

Temporarily defer a card you're blanking on or not ready to grade yet, keep reviewing the rest of your deck, and have it automatically unbury after a custom timer (default `30 minutes`)—without touching `revlog`, `due`, `ivl`, `reps`, or your deck's scheduling options.

## Features
- **One-key Snooze (`W` or front-side `Snooze` button):** Sits cleanly to the left of `Show Answer` on the question side.
- **Native Bury & Selective Timer Unbury:**
  - Snoozing uses Anki's native manual bury (`bury_cards`), preserving 100% of Anki's native Undo/Redo stack.
  - When the timer passes (configurable in `seconds`, `minutes`, or `hours`), only your snoozed card is selectively unburied—leaving regular manual buries and sibling burials intact.
- **Review Snoozed Cards Now:** Available on the Deck Overview and end-of-deck Congrats screens (as well as **Tools → Deferred Retrieval (Snooze) → Active Snoozes**) to selectively unbury and review snoozed cards early.
- **Return Cue & Optional Grade Restriction:** Returning snoozed cards show Anki's native bottom-left tooltip (`Snoozed earlier ×N`) and optionally restrict grading to **Again / Hard** only.
- **Exact Native Undo & Local Diagnostics:**
  - `Ctrl+Z` / `Edit → Undo` undoes the Snooze and removes only that latest snooze event from local history (`snooze_log.sqlite`).
  - Export consistent SQLite snapshots, CSV, or pseudonymized JSONL diagnostics from **Tools → Deferred Retrieval (Snooze) → Export Diagnostics**.

## Behavior Notes
- Snooze uses Anki's native bury system.
- Clicking Anki's built-in **Unbury** button or crossing **day rollover** will also unbury snoozed cards.
- Cards snoozed on desktop and synced to another device will remain buried on the other device until unburied or day rollover.
- Snoozed cards return in Anki's normal queue order once unburied.
- Filtered decks and Custom Study sessions are excluded from Snooze.
