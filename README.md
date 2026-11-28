# Deferred Retrieval (Snooze)

**Stop staring at cards you're blanking on. Defer the retrieval attempt, keep your momentum, and come back with a fresh mind.**

A lightweight, native-bury **Snooze** add-on for Anki Desktop (Anki 25.x & 26.x, including FSRS and the V3 scheduler).

---

## Why Deferred Retrieval Works (The Neurocognitive Rationale)

When you hit a **tip-of-the-tongue** stall or momentarily blank on a card, standard Anki forces a bad binary choice:
1. **Stare at the prompt for 30–60 seconds**, burning working memory while **retrieval-induced blocking and proactive interference** keep the wrong competing memory active.
2. **Flip the card and hit Again immediately**, trading a genuine retrieval attempt for passive re-exposure and short-term recognition.

**Deferred Retrieval (Snooze)** gives you a third, cognitively grounded option:
- **Release from interference & incubation:** Deferring a card *before* revealing the answer lets competing neural activation decay over ~20–30 minutes while you stay in flow on other cards.
- **Preserves the testing effect:** When the card returns in a fresh mental context, you get a clean, effortful active-recall attempt—producing stronger long-term consolidation than an immediate flip.
- **Protects FSRS calibration:** A card you needed to defer has lower true memory stability than an instant recall. The optional **Again / Hard only** return restriction prevents inflated **Good / Easy** grades from distorting FSRS stability estimates—while keeping `revlog`, `due`, `ivl`, `reps`, and synced deck options completely untouched until you actually grade it.
- **Sustains review momentum:** Press `W`, move on without friction, and let the timer bring the card back automatically.

---

## Features
- **One-key Snooze (`W` or front-side `Snooze` button):** Sits cleanly to the left of `Show Answer` on the question side.
- **Native Bury & Selective Timer Unbury:**
  - Uses Anki's native manual bury (`bury_cards`), preserving 100% of Anki's native Undo/Redo stack.
  - When the timer elapses (configurable in `seconds`, `minutes`, or `hours`; default `30 minutes`), only your snoozed card is selectively unburied—leaving regular manual buries and sibling burials intact.
- **Review Snoozed Cards Now:** Available on the Deck Overview, end-of-deck Congrats screen, and **Tools → Deferred Retrieval (Snooze) → Active Snoozes** to selectively unbury and review snoozed cards early.
- **Return Cue & Optional Grade Restriction:** Returning snoozed cards show Anki's native bottom-left tooltip (`Snoozed earlier ×N`) and optionally restrict grading to **Again / Hard** only.
- **Exact Native Undo & Local Diagnostics:**
  - `Ctrl+Z` / `Edit → Undo` undoes the Snooze and removes only that latest snooze event from local history (`snooze_log.sqlite`), keeping earlier snoozes in the same cycle and prior native card-grade Undo intact.
  - Export consistent SQLite snapshots, CSV, or pseudonymized JSONL diagnostics from **Tools → Deferred Retrieval (Snooze) → Export Diagnostics** if you want to analyze your own deferral patterns.

## Behavior Notes
- Snooze uses Anki's native bury system.
- Clicking Anki's built-in **Unbury** button or crossing **day rollover** will also unbury snoozed cards.
- Cards snoozed on desktop and synced to another device will remain buried on that device until unburied or day rollover.
- Unburied cards return in Anki's normal queue order.
- Filtered decks and Custom Study sessions are excluded from Snooze.
