from __future__ import annotations

import csv
import hashlib
import json
import os
import secrets
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import BuryPolicySnapshot, PresetPolicy, SCHEMA_VERSION


ACTIVE_STATUS = "active"
VALID_CYCLE_STATUSES = (
    "active",
    "answered",
    "undone",
    "cancelled",
    "invalidated_external_review",
    "invalidated_state_change",
    "ambiguous_commit",
)


def now_utc_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class ActiveCycle:
    cycle_uuid: str
    lineage_uuid: str
    epoch: int
    card_id: int
    note_id: int
    card_type_at_snooze: int
    card_queue_at_snooze: int
    deck_id: int
    original_deck_id: int
    preset_id: int
    baseline_revlog_id: int | None
    history_hash: str
    baseline_card_hash: str
    mod_at_snooze: int
    reps_at_snooze: int
    due_at_snooze: int
    initial_snooze_ts: int
    scheduled_resume_ts: int
    resumption_ts: int | None
    has_manual_snooze: bool
    has_auto_snooze: bool
    snooze_count: int
    auto_count: int
    restrict_grades: bool
    bury_policy: BuryPolicySnapshot


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS collection_identity (
    lineage_uuid TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    native_profile_id TEXT NOT NULL,
    epoch INTEGER NOT NULL DEFAULT 1,
    created_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS preset_policy (
    lineage_uuid TEXT NOT NULL,
    preset_id INTEGER NOT NULL,
    policy_version INTEGER NOT NULL DEFAULT 1,
    policy_json TEXT NOT NULL,
    updated_ts INTEGER NOT NULL,
    PRIMARY KEY (lineage_uuid, preset_id),
    FOREIGN KEY (lineage_uuid) REFERENCES collection_identity(lineage_uuid) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS reviewer_session (
    reviewer_session_uuid TEXT PRIMARY KEY,
    lineage_uuid TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    study_deck_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    app_build TEXT NOT NULL,
    started_ts INTEGER NOT NULL,
    ended_ts INTEGER,
    outcome TEXT,
    policy_version INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (lineage_uuid) REFERENCES collection_identity(lineage_uuid) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS snooze_cycle (
    cycle_uuid TEXT PRIMARY KEY,
    lineage_uuid TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    initial_session_uuid TEXT NOT NULL,
    card_id INTEGER NOT NULL,
    note_id INTEGER NOT NULL,
    card_type_at_snooze INTEGER NOT NULL,
    card_queue_at_snooze INTEGER NOT NULL,
    deck_id INTEGER NOT NULL,
    original_deck_id INTEGER NOT NULL,
    preset_id INTEGER NOT NULL,
    baseline_revlog_id INTEGER,
    history_hash TEXT NOT NULL,
    baseline_card_hash TEXT NOT NULL,
    mod_at_snooze INTEGER NOT NULL,
    reps_at_snooze INTEGER NOT NULL,
    due_at_snooze INTEGER NOT NULL,
    initial_snooze_ts INTEGER NOT NULL,
    scheduled_resume_ts INTEGER NOT NULL,
    resumption_ts INTEGER,
    closed_ts INTEGER,
    has_manual_snooze INTEGER NOT NULL DEFAULT 0,
    has_auto_snooze INTEGER NOT NULL DEFAULT 0,
    snooze_count INTEGER NOT NULL DEFAULT 0,
    auto_count INTEGER NOT NULL DEFAULT 0,
    restrict_grades INTEGER NOT NULL DEFAULT 0,
    final_grade INTEGER CHECK (final_grade IS NULL OR (final_grade >= 1 AND final_grade <= 4)),
    revlog_id INTEGER,
    status TEXT NOT NULL CHECK (status IN (
        'active', 'answered', 'undone', 'cancelled',
        'invalidated_external_review', 'invalidated_state_change', 'ambiguous_commit'
    )),
    close_reason TEXT,
    bury_policy_snapshot TEXT NOT NULL,
    FOREIGN KEY (lineage_uuid) REFERENCES collection_identity(lineage_uuid) ON DELETE CASCADE,
    FOREIGN KEY (initial_session_uuid) REFERENCES reviewer_session(reviewer_session_uuid)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_snooze_cycle_one_active
    ON snooze_cycle (lineage_uuid, epoch, card_id)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS idx_snooze_cycle_status_resume
    ON snooze_cycle (status, scheduled_resume_ts);

CREATE INDEX IF NOT EXISTS idx_snooze_cycle_lineage_card
    ON snooze_cycle (lineage_uuid, card_id);

CREATE TABLE IF NOT EXISTS snooze_event (
    event_id TEXT PRIMARY KEY,
    cycle_uuid TEXT NOT NULL,
    reviewer_session_uuid TEXT NOT NULL,
    presentation_uuid TEXT NOT NULL UNIQUE,
    sequence_num INTEGER NOT NULL,
    trigger_type TEXT NOT NULL CHECK (trigger_type IN ('manual', 'auto')),
    snoozed_at_ts INTEGER NOT NULL,
    scheduled_resume_ts INTEGER NOT NULL CHECK (scheduled_resume_ts >= snoozed_at_ts),
    front_elapsed_ms INTEGER NOT NULL CHECK (front_elapsed_ms >= 0),
    timeout_ms_if_auto INTEGER CHECK (
        (trigger_type = 'auto' AND timeout_ms_if_auto IS NOT NULL AND timeout_ms_if_auto > 0)
        OR (trigger_type = 'manual')
    ),
    policy_version INTEGER NOT NULL DEFAULT 1,
    restrict_grades_snapshot INTEGER NOT NULL DEFAULT 0,
    pause_totals_json TEXT,
    undone INTEGER NOT NULL DEFAULT 0,
    UNIQUE (cycle_uuid, sequence_num),
    FOREIGN KEY (cycle_uuid) REFERENCES snooze_cycle(cycle_uuid) ON DELETE CASCADE,
    FOREIGN KEY (reviewer_session_uuid) REFERENCES reviewer_session(reviewer_session_uuid)
);

CREATE TABLE IF NOT EXISTS pending_grade (
    cycle_uuid TEXT PRIMARY KEY,
    operation_uuid TEXT NOT NULL UNIQUE,
    baseline_revlog_id INTEGER,
    expected_grade INTEGER NOT NULL CHECK (expected_grade >= 1 AND expected_grade <= 4),
    created_ts INTEGER NOT NULL,
    FOREIGN KEY (cycle_uuid) REFERENCES snooze_cycle(cycle_uuid) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS lifecycle_event (
    event_id TEXT PRIMARY KEY,
    reviewer_session_uuid TEXT,
    cycle_uuid TEXT,
    timestamp INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    related_snooze_event_id TEXT,
    native_revlog_id INTEGER,
    reason TEXT,
    FOREIGN KEY (reviewer_session_uuid) REFERENCES reviewer_session(reviewer_session_uuid),
    FOREIGN KEY (cycle_uuid) REFERENCES snooze_cycle(cycle_uuid) ON DELETE CASCADE
);
"""

# Independent of cycle status so cancellation, Undo and reconciliation cannot
# remove the only record needed to restore a parked collection row.
PARKING_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS queue_parking (
    lineage_uuid TEXT NOT NULL,
    card_id INTEGER NOT NULL,
    original_queue INTEGER NOT NULL CHECK (original_queue BETWEEN 0 AND 3),
    fingerprint_json TEXT NOT NULL,
    PRIMARY KEY (lineage_uuid, card_id)
);
"""


NATIVE_BURY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS native_snooze_bury (
    event_id TEXT PRIMARY KEY REFERENCES snooze_event(event_id) ON DELETE CASCADE,
    scheduler_day INTEGER NOT NULL,
    card_fingerprint_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lifecycle_cycle ON lifecycle_event(cycle_uuid);
"""

_CURRENT_NATIVE_BURIES = (
    " FROM native_snooze_bury nb JOIN snooze_event se USING (event_id) "
    "JOIN snooze_cycle sc USING (cycle_uuid) "
    "WHERE sc.lineage_uuid = ? AND sc.epoch = ? AND sc.status = 'active' "
    "AND se.undone = 0 AND se.sequence_num = ("
    "SELECT MAX(e.sequence_num) FROM snooze_event e WHERE e.cycle_uuid = sc.cycle_uuid AND e.undone = 0)"
)


@dataclass(frozen=True)
class NativeSnoozeBury:
    cycle_uuid: str
    event_id: str
    card_id: int
    note_id: int
    deck_id: int
    original_queue: int
    snoozed_at_ts: int
    resume_ts: int
    scheduler_day: int
    fingerprint: tuple[int, ...]


class SnoozeStore:
    """Thread-safe local SQLite sidecar (`snooze_log.sqlite`)."""

    def __init__(self, db_path: Path, native_profile_id: str, app_build: str = "desktop") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.app_build = app_build
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=0.5,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._init_db()
            self.lineage_uuid, self.device_id, self.epoch = self._ensure_identity(native_profile_id)
        except Exception:
            self._conn.close()
            raise

    def _init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA journal_mode = WAL;")
            # A parking intent must be durable before writing to the collection.
            self._conn.execute("PRAGMA synchronous = FULL;")
            version = self._conn.execute("PRAGMA user_version;").fetchone()[0]
            if version not in (0, 1, 2, SCHEMA_VERSION):
                raise ValueError(f"Unsupported snooze database version: {version}")
            if version < SCHEMA_VERSION:
                self._conn.executescript(
                    f"BEGIN IMMEDIATE;\n{SCHEMA_SQL}\n{PARKING_SCHEMA_SQL}\n{NATIVE_BURY_SCHEMA_SQL}\n"
                    f"PRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;"
                )

    def record_native_bury(self, event_id: str, scheduler_day: int, fingerprint: tuple[int, ...]) -> None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                "DELETE FROM native_snooze_bury WHERE event_id IN ("
                "SELECT event_id FROM snooze_event "
                "WHERE cycle_uuid = (SELECT cycle_uuid FROM snooze_event WHERE event_id = ?))",
                (event_id,),
            )
            self._conn.execute(
                "INSERT INTO native_snooze_bury VALUES (?, ?, ?)",
                (event_id, scheduler_day, json.dumps(fingerprint)),
            )

    def list_native_buries(self, *, due_by: int | None = None) -> list[NativeSnoozeBury]:
        sql = (
            "SELECT sc.cycle_uuid, se.event_id, sc.card_id, sc.note_id, sc.deck_id, sc.card_queue_at_snooze, "
            "se.snoozed_at_ts, se.scheduled_resume_ts, nb.scheduler_day, nb.card_fingerprint_json" + _CURRENT_NATIVE_BURIES
        )
        args = (self.lineage_uuid, self.epoch)
        if due_by is not None:
            sql += " AND se.scheduled_resume_ts <= ?"
            args += (due_by,)
        with self._lock:
            return [
                NativeSnoozeBury(*row[:9], tuple(json.loads(row[9])))
                for row in self._conn.execute(sql, args)
            ]

    def next_native_expiry(self, *, after: int | None = None) -> int | None:
        sql = "SELECT MIN(se.scheduled_resume_ts)" + _CURRENT_NATIVE_BURIES
        args = (self.lineage_uuid, self.epoch)
        if after is not None:
            sql += " AND se.scheduled_resume_ts > ?"
            args += (after,)
        with self._lock:
            return self._conn.execute(
                sql, args,
            ).fetchone()[0]

    def forget_native_buries(self, event_ids: list[str]) -> None:
        if event_ids:
            with self._lock, self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.executemany(
                    "DELETE FROM native_snooze_bury WHERE event_id = ?", ((event_id,) for event_id in event_ids),
                )

    def parking_records(self) -> dict[int, tuple[int, tuple[int, ...]]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT card_id, original_queue, fingerprint_json FROM queue_parking WHERE lineage_uuid = ?",
                (self.lineage_uuid,),
            )
            return {row[0]: (row[1], tuple(json.loads(row[2]))) for row in rows}

    def forget_parking(self, card_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM queue_parking WHERE lineage_uuid = ? AND card_id = ?",
                (self.lineage_uuid, card_id),
            )

    def _ensure_identity(self, native_profile_id: str) -> tuple[str, str, int]:
        # Opaque profile hash so no username/path leaks into the DB
        opaque_profile = hashlib.sha256(native_profile_id.encode("utf-8")).hexdigest()[:24]
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                row = self._conn.execute(
                    "SELECT lineage_uuid, device_id, epoch FROM collection_identity "
                    "WHERE native_profile_id = ? ORDER BY created_ts DESC LIMIT 1",
                    (opaque_profile,),
                ).fetchone()
                if row:
                    identity = (str(row["lineage_uuid"]), str(row["device_id"]), int(row["epoch"]))
                else:
                    identity = (str(uuid.uuid4()), str(uuid.uuid4()), 1)
                    self._conn.execute(
                        "INSERT INTO collection_identity (lineage_uuid, device_id, native_profile_id, epoch, created_ts) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (identity[0], identity[1], opaque_profile, identity[2], now_utc_ms()),
                    )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
            return identity

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def advance_epoch(self, reason: str) -> int:
        ts = now_utc_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                old_epoch = self.epoch
                new_epoch = old_epoch + 1
                self._conn.execute(
                    "UPDATE snooze_cycle SET status = 'invalidated_state_change', "
                    "close_reason = ?, closed_ts = ? "
                    "WHERE lineage_uuid = ? AND epoch = ? AND status = 'active'",
                    (reason, ts, self.lineage_uuid, old_epoch),
                )
                self._conn.execute(
                    "UPDATE collection_identity SET epoch = ? WHERE lineage_uuid = ?",
                    (new_epoch, self.lineage_uuid),
                )
                self._conn.execute(
                    "INSERT INTO lifecycle_event (event_id, timestamp, event_type, reason) "
                    "VALUES (?, ?, 'epoch_advanced', ?)",
                    (str(uuid.uuid4()), ts, reason),
                )
                self._conn.execute("COMMIT;")
                self.epoch = new_epoch
                return new_epoch
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    # --- Preset policies ---

    def get_preset_policy(self, preset_id: int) -> tuple[PresetPolicy, int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT policy_json, policy_version FROM preset_policy "
                "WHERE lineage_uuid = ? AND preset_id = ?",
                (self.lineage_uuid, int(preset_id)),
            ).fetchone()
            if not row:
                return PresetPolicy(), 1
            return PresetPolicy.from_dict(json.loads(row["policy_json"])), int(row["policy_version"])

    def save_preset_policy(self, preset_id: int, policy: PresetPolicy) -> int:
        validated = policy.validated()
        ts = now_utc_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                row = self._conn.execute(
                    "SELECT policy_version FROM preset_policy WHERE lineage_uuid = ? AND preset_id = ?",
                    (self.lineage_uuid, int(preset_id)),
                ).fetchone()
                new_version = (int(row["policy_version"]) + 1) if row else 1
                self._conn.execute(
                    "INSERT INTO preset_policy (lineage_uuid, preset_id, policy_version, policy_json, updated_ts) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(lineage_uuid, preset_id) DO UPDATE SET "
                    "policy_version = excluded.policy_version, "
                    "policy_json = excluded.policy_json, "
                    "updated_ts = excluded.updated_ts",
                    (self.lineage_uuid, int(preset_id), new_version, json.dumps(validated.to_dict()), ts),
                )
                self._conn.execute("COMMIT;")
                return new_version
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    # --- Sessions ---

    def start_session(self, study_deck_id: int, policy_version: int = 1, platform: str = "desktop") -> str:
        session_uuid = str(uuid.uuid4())
        ts = now_utc_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    "INSERT INTO reviewer_session "
                    "(reviewer_session_uuid, lineage_uuid, epoch, device_id, study_deck_id, platform, app_build, started_ts, policy_version) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        session_uuid,
                        self.lineage_uuid,
                        self.epoch,
                        self.device_id,
                        int(study_deck_id),
                        platform,
                        self.app_build,
                        ts,
                        int(policy_version),
                    ),
                )
                self._conn.execute("COMMIT;")
                return session_uuid
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def end_session(self, session_uuid: str, outcome: str = "normal") -> None:
        ts = now_utc_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    "UPDATE reviewer_session SET ended_ts = ?, outcome = ? "
                    "WHERE reviewer_session_uuid = ? AND ended_ts IS NULL",
                    (ts, outcome, session_uuid),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def recover_open_sessions(self) -> int:
        ts = now_utc_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = self._conn.execute(
                    "UPDATE reviewer_session SET ended_ts = ?, outcome = 'recovered_interruption' "
                    "WHERE lineage_uuid = ? AND ended_ts IS NULL",
                    (ts, self.lineage_uuid),
                )
                self._conn.execute("COMMIT;")
                return cur.rowcount
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    # --- Cycles and events ---

    def _row_to_active_cycle(self, row: sqlite3.Row) -> ActiveCycle:
        return ActiveCycle(
            cycle_uuid=str(row["cycle_uuid"]),
            lineage_uuid=str(row["lineage_uuid"]),
            epoch=int(row["epoch"]),
            card_id=int(row["card_id"]),
            note_id=int(row["note_id"]),
            card_type_at_snooze=int(row["card_type_at_snooze"]),
            card_queue_at_snooze=int(row["card_queue_at_snooze"]),
            deck_id=int(row["deck_id"]),
            original_deck_id=int(row["original_deck_id"]),
            preset_id=int(row["preset_id"]),
            baseline_revlog_id=int(row["baseline_revlog_id"]) if row["baseline_revlog_id"] is not None else None,
            history_hash=str(row["history_hash"]),
            baseline_card_hash=str(row["baseline_card_hash"]),
            mod_at_snooze=int(row["mod_at_snooze"]),
            reps_at_snooze=int(row["reps_at_snooze"]),
            due_at_snooze=int(row["due_at_snooze"]),
            initial_snooze_ts=int(row["initial_snooze_ts"]),
            scheduled_resume_ts=int(row["scheduled_resume_ts"]),
            resumption_ts=int(row["resumption_ts"]) if row["resumption_ts"] is not None else None,
            has_manual_snooze=bool(row["has_manual_snooze"]),
            has_auto_snooze=bool(row["has_auto_snooze"]),
            snooze_count=int(row["snooze_count"]),
            auto_count=int(row["auto_count"]),
            restrict_grades=bool(row["restrict_grades"]),
            bury_policy=BuryPolicySnapshot.from_dict(json.loads(row["bury_policy_snapshot"])),
        )

    def get_active_cycle(self, card_id: int) -> ActiveCycle | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM snooze_cycle WHERE lineage_uuid = ? AND epoch = ? AND card_id = ? AND status = 'active'",
                (self.lineage_uuid, self.epoch, int(card_id)),
            ).fetchone()
            return self._row_to_active_cycle(row) if row else None

    def get_active_cycle_by_uuid(self, cycle_uuid: str) -> ActiveCycle | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM snooze_cycle WHERE cycle_uuid = ? AND lineage_uuid = ? "
                "AND epoch = ? AND status = 'active'",
                (cycle_uuid, self.lineage_uuid, self.epoch),
            ).fetchone()
            return self._row_to_active_cycle(row) if row else None

    def list_active_cycles(self) -> list[ActiveCycle]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM snooze_cycle WHERE lineage_uuid = ? AND epoch = ? AND status = 'active' "
                "ORDER BY initial_snooze_ts ASC, cycle_uuid ASC",
                (self.lineage_uuid, self.epoch),
            ).fetchall()
            return [self._row_to_active_cycle(r) for r in rows]

    def record_snooze(
        self,
        *,
        session_uuid: str,
        presentation_uuid: str,
        card_id: int,
        note_id: int,
        card_type: int,
        card_queue: int,
        deck_id: int,
        original_deck_id: int,
        preset_id: int,
        baseline_revlog_id: int | None,
        history_hash: str,
        baseline_card_hash: str,
        mod_at_snooze: int,
        reps_at_snooze: int,
        due_at_snooze: int,
        trigger_type: str,
        snoozed_at_ts: int,
        scheduled_resume_ts: int,
        front_elapsed_ms: int,
        timeout_ms_if_auto: int | None,
        policy_version: int,
        restrict_grades_for_event: bool,
        bury_policy: BuryPolicySnapshot,
        pause_totals: dict[str, int] | None = None,
    ) -> tuple[str, str]:
        """Transactionally create/update active cycle and append snooze_event. Returns (cycle_uuid, event_id)."""
        event_id = str(uuid.uuid4())
        pause_json = json.dumps(pause_totals) if pause_totals else None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM snooze_cycle WHERE lineage_uuid = ? AND epoch = ? AND card_id = ? AND status = 'active'",
                    (self.lineage_uuid, self.epoch, int(card_id)),
                ).fetchone()
                if existing:
                    cycle_uuid = str(existing["cycle_uuid"])
                    seq_row = self._conn.execute(
                        "SELECT COALESCE(MAX(sequence_num), 0) FROM snooze_event WHERE cycle_uuid = ?",
                        (cycle_uuid,),
                    ).fetchone()
                    seq_num = int(seq_row[0]) + 1
                    has_manual = int(bool(existing["has_manual_snooze"]) or trigger_type == "manual")
                    has_auto = int(bool(existing["has_auto_snooze"]) or trigger_type == "auto")
                    snooze_count = int(existing["snooze_count"]) + 1
                    auto_count = int(existing["auto_count"]) + (1 if trigger_type == "auto" else 0)
                    restrict = int(bool(existing["restrict_grades"]) or restrict_grades_for_event)
                    self._conn.execute(
                        "UPDATE snooze_cycle SET scheduled_resume_ts = ?, has_manual_snooze = ?, "
                        "has_auto_snooze = ?, snooze_count = ?, auto_count = ?, restrict_grades = ? "
                        "WHERE cycle_uuid = ?",
                        (scheduled_resume_ts, has_manual, has_auto, snooze_count, auto_count, restrict, cycle_uuid),
                    )
                else:
                    cycle_uuid = str(uuid.uuid4())
                    seq_num = 1
                    self._conn.execute(
                        "INSERT INTO snooze_cycle ("
                        "cycle_uuid, lineage_uuid, epoch, device_id, initial_session_uuid, "
                        "card_id, note_id, card_type_at_snooze, card_queue_at_snooze, "
                        "deck_id, original_deck_id, preset_id, baseline_revlog_id, "
                        "history_hash, baseline_card_hash, mod_at_snooze, reps_at_snooze, due_at_snooze, "
                        "initial_snooze_ts, scheduled_resume_ts, has_manual_snooze, has_auto_snooze, "
                        "snooze_count, auto_count, restrict_grades, status, bury_policy_snapshot"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                        (
                            cycle_uuid,
                            self.lineage_uuid,
                            self.epoch,
                            self.device_id,
                            session_uuid,
                            int(card_id),
                            int(note_id),
                            int(card_type),
                            int(card_queue),
                            int(deck_id),
                            int(original_deck_id),
                            int(preset_id),
                            baseline_revlog_id,
                            history_hash,
                            baseline_card_hash,
                            int(mod_at_snooze),
                            int(reps_at_snooze),
                            int(due_at_snooze),
                            int(snoozed_at_ts),
                            int(scheduled_resume_ts),
                            1 if trigger_type == "manual" else 0,
                            1 if trigger_type == "auto" else 0,
                            1,
                            1 if trigger_type == "auto" else 0,
                            1 if restrict_grades_for_event else 0,
                            json.dumps(bury_policy.to_dict()),
                        ),
                    )

                self._conn.execute(
                    "INSERT INTO snooze_event ("
                    "event_id, cycle_uuid, reviewer_session_uuid, presentation_uuid, sequence_num, "
                    "trigger_type, snoozed_at_ts, scheduled_resume_ts, front_elapsed_ms, "
                    "timeout_ms_if_auto, policy_version, restrict_grades_snapshot, pause_totals_json"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        event_id,
                        cycle_uuid,
                        session_uuid,
                        presentation_uuid,
                        seq_num,
                        trigger_type,
                        int(snoozed_at_ts),
                        int(scheduled_resume_ts),
                        max(0, int(front_elapsed_ms)),
                        int(timeout_ms_if_auto) if timeout_ms_if_auto is not None else None,
                        int(policy_version),
                        1 if restrict_grades_for_event else 0,
                        pause_json,
                    ),
                )
                self._conn.execute("COMMIT;")
                return cycle_uuid, event_id
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def undo_latest_snooze(
        self,
        cycle_uuid: str,
        session_uuid: str | None = None,
        reason: str = "user_undo",
        *,
        expected_event_id: str | None = None,
    ) -> bool:
        """Hard-delete the latest snooze event for cycle_uuid; remove the cycle completely if none remain."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                latest = self._conn.execute(
                    "SELECT se.event_id FROM snooze_event se JOIN snooze_cycle sc USING (cycle_uuid) "
                    "WHERE se.cycle_uuid = ? AND se.undone = 0 "
                    "AND sc.lineage_uuid = ? AND sc.epoch = ? AND sc.status = 'active' "
                    "AND NOT EXISTS (SELECT 1 FROM pending_grade pg WHERE pg.cycle_uuid = sc.cycle_uuid) "
                    "ORDER BY se.sequence_num DESC LIMIT 1",
                    (cycle_uuid, self.lineage_uuid, self.epoch),
                ).fetchone()
                if latest is None or (expected_event_id is not None and latest["event_id"] != expected_event_id):
                    self._conn.execute("ROLLBACK;")
                    return False
                ev_id = str(latest["event_id"])
                self._conn.execute("DELETE FROM snooze_event WHERE event_id = ?", (ev_id,))
                remaining = self._conn.execute(
                    "SELECT trigger_type, scheduled_resume_ts, restrict_grades_snapshot "
                    "FROM snooze_event WHERE cycle_uuid = ? AND undone = 0 ORDER BY sequence_num ASC",
                    (cycle_uuid,),
                ).fetchall()
                if not remaining:
                    self._conn.execute("DELETE FROM pending_grade WHERE cycle_uuid = ?", (cycle_uuid,))
                    self._conn.execute("DELETE FROM lifecycle_event WHERE cycle_uuid = ?", (cycle_uuid,))
                    self._conn.execute("DELETE FROM snooze_cycle WHERE cycle_uuid = ?", (cycle_uuid,))
                else:
                    has_manual = int(any(r["trigger_type"] == "manual" for r in remaining))
                    has_auto = int(any(r["trigger_type"] == "auto" for r in remaining))
                    auto_count = sum(1 for r in remaining if r["trigger_type"] == "auto")
                    restrict = int(any(bool(r["restrict_grades_snapshot"]) for r in remaining))
                    last_resume = int(remaining[-1]["scheduled_resume_ts"])
                    self._conn.execute(
                        "UPDATE snooze_cycle SET scheduled_resume_ts = ?, has_manual_snooze = ?, "
                        "has_auto_snooze = ?, snooze_count = ?, auto_count = ?, restrict_grades = ? "
                        "WHERE cycle_uuid = ?",
                        (last_resume, has_manual, has_auto, len(remaining), auto_count, restrict, cycle_uuid),
                    )
                self._conn.execute("COMMIT;")
                return True
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def cancel_cycle(self, cycle_uuid: str, session_uuid: str | None = None, reason: str = "user_cancel") -> bool:
        return bool(self.cancel_cycles([cycle_uuid], session_uuid=session_uuid, reason=reason))

    def cancel_cycles(
        self, cycle_uuids: list[str], session_uuid: str | None = None, reason: str = "user_cancel",
    ) -> int:
        if not cycle_uuids:
            return 0
        ts = now_utc_ms()
        cancelled = 0
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            for cycle_uuid in cycle_uuids:
                result = self._conn.execute(
                    "UPDATE snooze_cycle SET status = 'cancelled', close_reason = ?, closed_ts = ? "
                    "WHERE cycle_uuid = ? AND lineage_uuid = ? AND epoch = ? AND status = 'active'",
                    (reason, ts, cycle_uuid, self.lineage_uuid, self.epoch),
                )
                if result.rowcount == 0:
                    continue
                self._conn.execute("DELETE FROM pending_grade WHERE cycle_uuid = ?", (cycle_uuid,))
                self._conn.execute(
                    "DELETE FROM native_snooze_bury WHERE event_id IN "
                    "(SELECT event_id FROM snooze_event WHERE cycle_uuid = ?)",
                    (cycle_uuid,),
                )
                self._conn.execute(
                    "INSERT INTO lifecycle_event (event_id, reviewer_session_uuid, cycle_uuid, timestamp, "
                    "event_type, reason) VALUES (?, ?, ?, ?, 'cycle_cancelled', ?)",
                    (str(uuid.uuid4()), session_uuid, cycle_uuid, ts, reason),
                )
                cancelled += 1
        return cancelled

    def mark_resumption(self, cycle_uuid: str, ts_ms: int | None = None) -> None:
        ts = ts_ms if ts_ms is not None else now_utc_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    "UPDATE snooze_cycle SET resumption_ts = COALESCE(resumption_ts, ?) "
                    "WHERE cycle_uuid = ? AND status = 'active'",
                    (ts, cycle_uuid),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def invalidate_cycle(self, cycle_uuid: str, status: str, reason: str, session_uuid: str | None = None) -> None:
        assert status in ("invalidated_external_review", "invalidated_state_change", "ambiguous_commit")
        ts = now_utc_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    "UPDATE snooze_cycle SET status = ?, close_reason = ?, closed_ts = ? "
                    "WHERE cycle_uuid = ? AND status = 'active'",
                    (status, reason, ts, cycle_uuid),
                )
                self._conn.execute("DELETE FROM pending_grade WHERE cycle_uuid = ?", (cycle_uuid,))
                self._conn.execute(
                    "INSERT INTO lifecycle_event (event_id, reviewer_session_uuid, cycle_uuid, timestamp, "
                    "event_type, reason) VALUES (?, ?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), session_uuid, cycle_uuid, ts, status, reason),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def log_lifecycle(
        self,
        event_type: str,
        *,
        session_uuid: str | None = None,
        cycle_uuid: str | None = None,
        native_revlog_id: int | None = None,
        reason: str | None = None,
    ) -> None:
        ts = now_utc_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    "INSERT INTO lifecycle_event (event_id, reviewer_session_uuid, cycle_uuid, timestamp, "
                    "event_type, native_revlog_id, reason) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), session_uuid, cycle_uuid, ts, event_type, native_revlog_id, reason),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    # --- Pending grade markers and receipts ---

    def create_pending_grade(self, cycle_uuid: str, baseline_revlog_id: int | None, expected_grade: int) -> str:
        op_uuid = str(uuid.uuid4())
        ts = now_utc_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO pending_grade "
                    "(cycle_uuid, operation_uuid, baseline_revlog_id, expected_grade, created_ts) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (cycle_uuid, op_uuid, baseline_revlog_id, int(expected_grade), ts),
                )
                self._conn.execute("COMMIT;")
                return op_uuid
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def complete_pending_grade(
        self,
        cycle_uuid: str,
        final_grade: int,
        revlog_id: int | None,
        session_uuid: str | None = None,
    ) -> None:
        ts = now_utc_ms()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                result = self._conn.execute(
                    "UPDATE snooze_cycle SET status = 'answered', final_grade = ?, revlog_id = ?, "
                    "closed_ts = ?, close_reason = 'answered' "
                    "WHERE cycle_uuid = ? AND status = 'active'",
                    (int(final_grade), revlog_id, ts, cycle_uuid),
                )
                if result.rowcount == 0:
                    self._conn.execute("ROLLBACK;")
                    return
                self._conn.execute("DELETE FROM pending_grade WHERE cycle_uuid = ?", (cycle_uuid,))
                self._conn.execute(
                    "INSERT INTO lifecycle_event (event_id, reviewer_session_uuid, cycle_uuid, timestamp, "
                    "event_type, native_revlog_id, reason) VALUES (?, ?, ?, ?, 'final_grade_committed', ?, 'answered')",
                    (str(uuid.uuid4()), session_uuid, cycle_uuid, ts, revlog_id),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def reopen_answered_cycle(self, cycle_uuid: str, revlog_id: int) -> bool:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            result = self._conn.execute(
                "UPDATE snooze_cycle AS sc SET status = 'active', final_grade = NULL, revlog_id = NULL, "
                "closed_ts = NULL, close_reason = NULL "
                "WHERE sc.cycle_uuid = ? AND sc.lineage_uuid = ? AND sc.epoch = ? "
                "AND sc.status = 'answered' AND sc.revlog_id = ? AND NOT EXISTS ("
                "SELECT 1 FROM snooze_cycle other WHERE other.lineage_uuid = sc.lineage_uuid "
                "AND other.epoch = sc.epoch AND other.card_id = sc.card_id AND other.status = 'active')",
                (cycle_uuid, self.lineage_uuid, self.epoch, revlog_id),
            )
            if result.rowcount == 0:
                return False
            self._conn.execute(
                "DELETE FROM lifecycle_event WHERE cycle_uuid = ? AND native_revlog_id = ? "
                "AND event_type = 'final_grade_committed'",
                (cycle_uuid, revlog_id),
            )
            return True

    def clear_pending_grade(self, cycle_uuid: str) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute("DELETE FROM pending_grade WHERE cycle_uuid = ?", (cycle_uuid,))
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    def list_pending_grades(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT pg.*, sc.card_id, sc.reps_at_snooze, sc.due_at_snooze "
                "FROM pending_grade pg JOIN snooze_cycle sc ON pg.cycle_uuid = sc.cycle_uuid "
                "WHERE sc.lineage_uuid = ? AND sc.epoch = ? AND sc.status = 'active'",
                (self.lineage_uuid, self.epoch),
            ).fetchall()
            return [dict(r) for r in rows]

    def summary_stats(self) -> dict[str, int]:
        with self._lock:
            active = self._conn.execute(
                "SELECT COUNT(*) FROM snooze_cycle WHERE lineage_uuid = ? AND epoch = ? AND status = 'active'",
                (self.lineage_uuid, self.epoch),
            ).fetchone()[0]
            answered = self._conn.execute(
                "SELECT COUNT(*) FROM snooze_cycle WHERE lineage_uuid = ? AND status = 'answered'",
                (self.lineage_uuid,),
            ).fetchone()[0]
            total_events = self._conn.execute(
                "SELECT COUNT(*) FROM snooze_event se JOIN snooze_cycle sc ON se.cycle_uuid = sc.cycle_uuid "
                "WHERE sc.lineage_uuid = ? AND se.undone = 0",
                (self.lineage_uuid,),
            ).fetchone()[0]
            return {
                "active_cycles": int(active),
                "answered_cycles": int(answered),
                "total_snooze_events": int(total_events),
            }

    # --- Exports (consistent SQLite backup, CSV, JSONL) ---

    @contextmanager
    def _export_target(self, dest: Path, *, exclusive: bool = False):
        destination = dest.resolve()
        for database in (self.db_path, self.db_path.parent / "collection.anki2"):
            for suffix in ("", "-wal", "-shm", "-journal"):
                protected = Path(f"{database}{suffix}").resolve()
                if destination == protected or (
                    dest.exists() and protected.exists() and dest.samefile(protected)
                ):
                    raise ValueError("Choose a destination outside the live database files.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=dest.parent, prefix=".snooze-export-")
        os.close(fd)
        temporary = Path(name)
        try:
            yield temporary
            if exclusive and os.name == "nt":
                os.rename(temporary, dest)
            elif exclusive:
                os.link(temporary, dest)
            else:
                os.replace(temporary, dest)
        finally:
            temporary.unlink(missing_ok=True)

    def export_sqlite_snapshot(self, dest_path: Path) -> Path:
        dest = Path(dest_path)
        if dest.exists() or any(Path(f"{dest}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
            raise FileExistsError("Choose a new file for the SQLite snapshot.")
        with self._lock, self._export_target(dest, exclusive=True) as temporary:
            dst_conn = sqlite3.connect(str(temporary))
            try:
                deadline = time.monotonic() + 3
                best_remaining: int | None = None

                def check_progress(status: int, remaining: int, _total: int) -> None:
                    nonlocal best_remaining, deadline
                    now = time.monotonic()
                    if status in (sqlite3.SQLITE_OK, sqlite3.SQLITE_DONE) and (
                        best_remaining is None or remaining < best_remaining
                    ):
                        best_remaining = remaining
                        deadline = now + 3
                    if status != sqlite3.SQLITE_DONE and now >= deadline:
                        raise TimeoutError("The SQLite snapshot stopped making progress.")

                self._conn.backup(dst_conn, pages=128, progress=check_progress, sleep=0.05)
                dst_conn.execute("PRAGMA journal_mode = DELETE")
            finally:
                dst_conn.close()
        return dest

    @staticmethod
    def _pseudonymize_row(rec: dict[str, Any], salt: str) -> None:
        fields = {
            "card_id": "card", "note_id": "note", "device_id": "device",
            "deck_id": "deck", "original_deck_id": "deck", "study_deck_id": "deck",
            "preset_id": "preset", "lineage_uuid": "lineage", "cycle_uuid": "cycle",
            "reviewer_session_uuid": "session", "initial_session_uuid": "session",
            "revlog_id": "revlog", "baseline_revlog_id": "revlog", "native_revlog_id": "revlog",
            "presentation_uuid": "presentation", "operation_uuid": "operation",
            "event_id": "event", "related_snooze_event_id": "event",
        }
        for key, namespace in fields.items():
            if rec.get(key) is not None:
                value = f"{salt}:{namespace}:{rec[key]}".encode("utf-8")
                rec[key] = hashlib.sha256(value).hexdigest()[:24]
        for key in ("native_profile_id", "history_hash", "baseline_card_hash", "close_reason", "reason"):
            if key in rec:
                rec[key] = None

    def export_jsonl(self, dest_path: Path, pseudonymous: bool = False) -> Path:
        dest = Path(dest_path)
        salt = secrets.token_hex(32)
        tables = (
            "collection_identity",
            "preset_policy",
            "reviewer_session",
            "snooze_cycle",
            "snooze_event",
            "pending_grade",
            "lifecycle_event",
        )
        with self._lock, self._export_target(dest) as temporary:
            # One read transaction keeps all tables on the same WAL snapshot,
            # including when a different connection writes during export.
            self._conn.execute("BEGIN")
            try:
                self._write_jsonl(temporary, tables, pseudonymous, salt)
            finally:
                self._conn.execute("ROLLBACK")
        return dest

    def _write_jsonl(self, dest: Path, tables: tuple[str, ...], pseudonymous: bool, salt: str) -> None:
        with dest.open("w", encoding="utf-8", newline="\n") as fh:
            header = {
                "_type": "metadata",
                "schema_version": SCHEMA_VERSION,
                "app_build": self.app_build,
                "exported_ts_utc_ms": now_utc_ms(),
                "time_units": "utc_epoch_ms_and_elapsed_ms",
                "pseudonymous": pseudonymous,
            }
            fh.write(json.dumps(header) + "\n")
            for tbl in tables:
                for row in self._conn.execute(f"SELECT * FROM {tbl}"):
                    rec = dict(row)
                    if pseudonymous:
                        self._pseudonymize_row(rec, salt)
                    rec["_table"] = tbl
                    fh.write(json.dumps(rec) + "\n")

    def export_csv(self, dest_path: Path, pseudonymous: bool = False) -> Path:
        dest = Path(dest_path)
        salt = secrets.token_hex(32)
        query = (
            "SELECT sc.cycle_uuid, sc.card_id, sc.note_id, sc.deck_id, sc.preset_id, "
            "sc.card_type_at_snooze, sc.card_queue_at_snooze, sc.initial_snooze_ts, "
            "sc.scheduled_resume_ts, sc.resumption_ts, sc.closed_ts, sc.status, "
            "sc.close_reason, sc.has_manual_snooze, sc.has_auto_snooze, sc.snooze_count, "
            "sc.auto_count, sc.restrict_grades, sc.final_grade, sc.revlog_id, "
            "se.event_id, se.sequence_num, se.trigger_type, se.snoozed_at_ts, "
            "se.scheduled_resume_ts AS event_scheduled_resume_ts, se.policy_version, "
            "se.front_elapsed_ms, se.timeout_ms_if_auto, se.undone "
            "FROM snooze_cycle sc LEFT JOIN snooze_event se ON sc.cycle_uuid = se.cycle_uuid "
            "ORDER BY sc.initial_snooze_ts ASC, se.sequence_num ASC"
        )
        with self._lock, self._export_target(dest) as temporary:
            rows = self._conn.execute(query)
            fieldnames = [d[0] for d in rows.description]
            with temporary.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=fieldnames)
                writer.writeheader()
                for row in rows:
                    rec = dict(row)
                    if pseudonymous:
                        self._pseudonymize_row(rec, salt)
                    writer.writerow(rec)
        return dest
