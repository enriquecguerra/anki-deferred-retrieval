from __future__ import annotations

from typing import Any

from .storage import SnoozeStore


PARKED_QUEUE = -2
# Track the row as written, including native mod/usn, so restoration cannot
# knowingly overwrite a subsequent suspend, bury, reschedule or deck move.
_FIELDS = "nid, did, odid, type, mod, usn, reps, due, ivl"
_MATCH = " AND ".join(f"{column.strip()} = ?" for column in _FIELDS.split(","))


class QueueParking:
    """Legacy raw-queue journal recovery. Runtime Snooze uses native bury."""

    def __init__(self, store: SnoozeStore, db: Any) -> None:
        self.store = store
        self.db = db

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

    def release_many(self, records: dict[int, tuple[int, tuple[int, ...]]]) -> list[int]:
        """Batch-restore journal-owned parked cards. Returns IDs that could not be safely restored."""
        failed = []
        for cid, (original_queue, fingerprint) in records.items():
            if not self.release(cid, original_queue, fingerprint):
                failed.append(cid)
        return failed
