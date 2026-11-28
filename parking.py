from __future__ import annotations

from typing import Any

from .storage import SnoozeStore


PARKED_QUEUE = -2
# Track the row as written, including native mod/usn, so restoration cannot
# knowingly overwrite a subsequent suspend, bury, reschedule or deck move.
_FIELDS = "nid, did, odid, type, mod, usn, reps, due, ivl"
_MATCH = " AND ".join(f"{column.strip()} = ?" for column in _FIELDS.split(","))


class QueueParking:
    def __init__(self, store: SnoozeStore, db: Any) -> None:
        self.store = store
        self.db = db

    def park(
        self, card_id: int, expected_queue: int, baseline: tuple[int, ...] | None = None,
    ) -> bool:
        row = self.db.first(f"SELECT queue, {_FIELDS} FROM cards WHERE id = ?", card_id)
        if row is None or expected_queue not in (0, 1, 2, 3):
            return False
        queue, nid, did, odid, card_type, mod, usn, reps, due, ivl = row
        if queue != expected_queue or odid != 0:
            return False
        if baseline is not None and (nid, did, odid, card_type, reps, due) != baseline:
            return False
        fingerprint = (nid, did, odid, card_type, mod, usn, reps, due, ivl)
        self.store.record_parking_intent(card_id, expected_queue, fingerprint)
        # On an exception keep the intent. The caller cannot know whether the write committed.
        changed = self.db.first(
            f"UPDATE cards SET queue = -2 WHERE id = ? AND queue = ? AND {_MATCH} RETURNING id",
            card_id, expected_queue, *fingerprint,
        )
        if changed is None:
            self.store.forget_parking(card_id)
        return changed is not None

    def release(self, card_id: int, original_queue: int, fingerprint: tuple[int, ...]) -> bool:
        row = self.db.first(f"SELECT queue, {_FIELDS} FROM cards WHERE id = ?", card_id)
        if row is not None and row[0] == PARKED_QUEUE:
            if tuple(row[1:]) != fingerprint:
                # Both the add-on and native sibling bury use -2. This row is ambiguous.
                return False
            changed = self.db.first(
                f"UPDATE cards SET queue = ? WHERE id = ? AND queue = -2 AND {_MATCH} RETURNING id",
                original_queue, card_id, *fingerprint,
            )
            if changed is None:
                return False
        self.store.forget_parking(card_id)
        return True
