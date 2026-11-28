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

    def park_spotlight(
        self,
        deck_ids: list[int],
        keep_card_ids: set[int],
        exclude_note_ids: set[int],
        today: int,
        cutoff: int,
    ) -> list[int]:
        """Temporarily park other due cards in deck_ids so keep_card_ids rise to Rust V3 queue[0]."""
        if not deck_ids:
            return []
        existing = self.store.parking_records()
        candidates: list[tuple[int, int, tuple[int, ...]]] = []
        for i in range(0, len(deck_ids), 400):
            dchunk = deck_ids[i : i + 400]
            ph = ",".join("?" * len(dchunk))
            rows = self.db.all(
                f"SELECT id, queue, {_FIELDS} FROM cards "
                f"WHERE did IN ({ph}) AND odid = 0 "
                "AND (queue = 0 OR (queue = 1 AND due <= ?) OR (queue IN (2, 3) AND due <= ?))",
                *dchunk, cutoff, today,
            )
            for row in rows:
                cid = int(row[0])
                q = int(row[1])
                nid = int(row[2])
                if cid in keep_card_ids or cid in existing or nid in exclude_note_ids:
                    continue
                if q not in (0, 1, 2, 3):
                    continue
                fp = tuple(int(x) for x in row[2:])
                candidates.append((cid, q, fp))
        if not candidates:
            return []
        # Durable journal write BEFORE touching the collection.
        self.store.record_parking_intents(candidates)
        parked_ids = [cid for cid, _, _ in candidates]
        for i in range(0, len(parked_ids), 400):
            chunk = parked_ids[i : i + 400]
            ph = ",".join("?" * len(chunk))
            self.db.execute(
                f"UPDATE cards SET queue = -2 WHERE id IN ({ph}) AND queue IN (0, 1, 2, 3) AND odid = 0",
                *chunk,
            )
        return parked_ids

    def release_many(self, records: dict[int, tuple[int, tuple[int, ...]]]) -> list[int]:
        """Batch-restore journal-owned parked cards. Returns IDs that could not be safely restored."""
        if not records:
            return []
        cids = list(records.keys())
        current_rows: dict[int, tuple[int, ...]] = {}
        for i in range(0, len(cids), 400):
            chunk = cids[i : i + 400]
            ph = ",".join("?" * len(chunk))
            for row in self.db.all(f"SELECT id, queue, {_FIELDS} FROM cards WHERE id IN ({ph})", *chunk):
                current_rows[int(row[0])] = tuple(int(x) for x in row[1:])

        by_queue: dict[int, list[int]] = {}
        to_forget: list[int] = []
        failed: list[int] = []

        for cid, (orig_q, fp) in records.items():
            cur = current_rows.get(cid)
            if cur is None or cur[0] != PARKED_QUEUE:
                # Card was deleted or already moved out of -2.
                to_forget.append(cid)
                continue
            if cur[1:] != fp:
                # Ambiguous row (e.g. genuine sibling bury or external reschedule): leave untouched.
                failed.append(cid)
                continue
            by_queue.setdefault(orig_q, []).append(cid)
            to_forget.append(cid)

        for orig_q, q_cids in by_queue.items():
            for i in range(0, len(q_cids), 400):
                chunk = q_cids[i : i + 400]
                ph = ",".join("?" * len(chunk))
                self.db.execute(
                    f"UPDATE cards SET queue = ? WHERE id IN ({ph}) AND queue = -2",
                    orig_q, *chunk,
                )

        if to_forget:
            self.store.forget_parkings(to_forget)
        return failed
