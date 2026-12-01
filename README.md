# Deferred Retrieval (Snooze)

**Stop staring at cards you're blanking on. Defer the retrieval attempt, keep your momentum, and come back with a fresh mind.**

A lightweight, native-bury **Snooze** add-on for Anki Desktop (Anki 25.x & 26.x, including FSRS and the V3 scheduler).

---

## How It Works

Blank on a card? Press **W** or click **Snooze** before revealing the answer. Keep reviewing, then try to recall it again when it returns. The default delay is **30 minutes**, and you can change it in settings.

---

## Screenshots

![Snooze beside Show Answer in the Anki reviewer](docs/screenshots/snooze-reviewer.png)

![Deferral duration, card eligibility, and shortcuts](docs/screenshots/snooze-settings.png)

## Features
- **One-key Snooze (`W` or front-side `Snooze` button):** Sits cleanly to the left of `Show Answer` on the question side.
- **Native Bury & Selective Timer Unbury**
  - Snooze uses Anki's native manual bury and supports native Undo. Snoozing records no review grade and leaves the card's due date and interval unchanged.
  - Set the delay in seconds, minutes, or hours. The timer releases eligible snoozed cards and waits if a Redo is pending. Regular manual buries and sibling burials stay in place.
- **Review Snoozed Cards Now:** Available on the Deck Overview, end-of-deck Congrats screen, and **Tools → Deferred Retrieval (Snooze) → Active Snoozes** to selectively unbury and review snoozed cards early.
- **Return Cue & Optional Grade Restriction**
  - Returning snoozed cards show the `Snoozed earlier ×N` tooltip. You can limit returning cards to **Again** and **Hard**. Choose **Again** if you couldn't recall the answer and **Hard** if you recalled it with difficulty.
- **Native Undo & Local Diagnostics**
  - When Snooze is the current Undo action, `Ctrl+Z` / `Edit → Undo` reverses it and removes the corresponding event from local history (`snooze_log.sqlite`).
  - Export consistent SQLite snapshots, CSV, or pseudonymized JSONL diagnostics from **Tools → Deferred Retrieval (Snooze) → Export Diagnostics** if you want to analyze your own deferral patterns.

## Behavior Notes
- Snooze uses Anki's native bury system.
- Clicking Anki's built-in **Unbury** button or crossing **day rollover** will also unbury snoozed cards.
- Cards snoozed on desktop and synced to another device will remain buried on that device until unburied or day rollover.
- Unburied cards return in Anki's normal queue order.
- Filtered decks and Custom Study sessions are excluded from Snooze.

## Roadmap

- **Week of November 30, 2026.** Polish session-wide Auto-Snooze, verify the 10-second timer and session reset, and publish the update on GitHub and AnkiWeb.

## Installation

In Anki Desktop, open **Tools → Add-ons → Get Add-ons** and enter `1509932418`. You can also download `Deferred_Retrieval_Snooze.ankiaddon` from GitHub and use **Install from file**. [AnkiWeb listing](https://ankiweb.net/shared/info/1509932418) · [GitHub releases](https://github.com/enriquecguerra/Anki-Deferred-Retrieval/releases)

## License

GNU Affero General Public License v3.0. [License text](LICENSE)

> This project was created by Enrique C. Guerra with the assistance of agentic AI.
