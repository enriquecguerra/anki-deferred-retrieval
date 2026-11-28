from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Load modules under a synthetic package name without triggering aqt imports in __init__.py
PKG_NAME = "drs_test_pkg"
if PKG_NAME not in sys.modules:
    pkg = types.ModuleType(PKG_NAME)
    pkg.__path__ = [str(ROOT)]
    sys.modules[PKG_NAME] = pkg


def _load_sub(name: str):
    full = f"{PKG_NAME}.{name}"
    if full in sys.modules:
        return sys.modules[full]
    spec = importlib.util.spec_from_file_location(full, ROOT / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full] = mod
    spec.loader.exec_module(mod)
    return mod


models = _load_sub("models")
storage = _load_sub("storage")
engine = _load_sub("engine")
parking = _load_sub("parking")
timer_mod = _load_sub("timer")


class _MockDB:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(
            """
            CREATE TABLE cards (id INTEGER PRIMARY KEY, nid INTEGER, did INTEGER, odid INTEGER, type INTEGER, queue INTEGER, mod INTEGER, reps INTEGER, due INTEGER);
            CREATE TABLE revlog (id INTEGER PRIMARY KEY, cid INTEGER, ease INTEGER, ivl INTEGER, type INTEGER);
            """
        )

    def all(self, sql: str, *args):
        return self.conn.execute(sql, args).fetchall()

    def first(self, sql: str, *args):
        return self.conn.execute(sql, args).fetchone()

    def execute(self, sql: str, *args):
        self.conn.execute(sql, args)


class _MockCol:
    def __init__(self) -> None:
        self.db = _MockDB()


class TestDeferredRetrievalCore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = storage.SnoozeStore(self.tmp_dir / "snooze_log.sqlite", native_profile_id="test_profile")
        self.session_id = self.store.start_session(study_deck_id=1)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_policy_validation_and_persistence(self) -> None:
        p = models.PresetPolicy(
            manual_enabled=True,
            auto_enabled=True,
            deferral_delay_secs=9999999,
            auto_timeout_secs=0,
            overall_cap=-5,
            auto_cap=2,
        )
        ver = self.store.save_preset_policy(42, p)
        self.assertEqual(ver, 1)
        loaded, ver2 = self.store.get_preset_policy(42)
        self.assertEqual(ver2, 1)
        self.assertEqual(loaded.deferral_delay_secs, models.MAX_DELAY_SECS)
        self.assertEqual(loaded.auto_timeout_secs, models.MIN_TIMEOUT_SECS)
        self.assertEqual(loaded.overall_cap, 0)
        self.assertEqual(loaded.auto_cap, 2)

    def test_snooze_repeat_mixed_restriction_and_undo(self) -> None:
        # First snooze: manual, no restriction
        c1, _ = self.store.record_snooze(
            session_uuid=self.session_id,
            presentation_uuid="pres-1",
            card_id=101,
            note_id=10,
            card_type=2,
            card_queue=2,
            deck_id=1,
            original_deck_id=0,
            preset_id=1,
            baseline_revlog_id=500,
            history_hash="h1",
            baseline_card_hash="c1",
            mod_at_snooze=100,
            reps_at_snooze=5,
            due_at_snooze=50,
            trigger_type="manual",
            snoozed_at_ts=1000,
            scheduled_resume_ts=2000,
            front_elapsed_ms=3500,
            timeout_ms_if_auto=None,
            policy_version=1,
            restrict_grades_for_event=False,
            bury_policy=models.BuryPolicySnapshot(bury_reviews=True),
        )
        # Second snooze: auto, with grade restriction
        c2, _ = self.store.record_snooze(
            session_uuid=self.session_id,
            presentation_uuid="pres-2",
            card_id=101,
            note_id=10,
            card_type=2,
            card_queue=2,
            deck_id=1,
            original_deck_id=0,
            preset_id=1,
            baseline_revlog_id=500,
            history_hash="h1",
            baseline_card_hash="c1",
            mod_at_snooze=100,
            reps_at_snooze=5,
            due_at_snooze=50,
            trigger_type="auto",
            snoozed_at_ts=2500,
            scheduled_resume_ts=4500,
            front_elapsed_ms=10000,
            timeout_ms_if_auto=10000,
            policy_version=1,
            restrict_grades_for_event=True,
            bury_policy=models.BuryPolicySnapshot(bury_reviews=True),
        )
        self.assertEqual(c1, c2)
        active = self.store.get_active_cycle(101)
        assert active is not None
        self.assertEqual(active.snooze_count, 2)
        self.assertEqual(active.auto_count, 1)
        self.assertTrue(active.has_manual_snooze and active.has_auto_snooze)
        self.assertTrue(active.restrict_grades)

        # Undo second (auto) snooze -> restores manual-only state and removes restriction
        self.assertTrue(self.store.undo_latest_snooze(c1, session_uuid=self.session_id))
        active = self.store.get_active_cycle(101)
        assert active is not None
        self.assertEqual(active.snooze_count, 1)
        self.assertEqual(active.auto_count, 0)
        self.assertFalse(active.restrict_grades)
        self.assertEqual(active.scheduled_resume_ts, 2000)

        # Undo first snooze hard-deletes the remaining event and cycle
        self.assertTrue(self.store.undo_latest_snooze(c1, session_uuid=self.session_id))
        self.assertIsNone(self.store.get_active_cycle(101))
        with closing(sqlite3.connect(self.store.db_path)) as check:
            self.assertEqual(check.execute("SELECT COUNT(*) FROM snooze_event").fetchone(), (0,))
            self.assertEqual(check.execute("SELECT COUNT(*) FROM snooze_cycle").fetchone(), (0,))
            self.assertEqual(check.execute("PRAGMA foreign_key_check").fetchall(), [])

    def _legacy_parking_intent(self, db: _MockDB, cid: int, *, parked: bool = True) -> None:
        row = db.first("SELECT queue, nid, did, odid, type, mod, usn, reps, due, ivl FROM cards WHERE id = ?", cid)
        with closing(sqlite3.connect(self.store.db_path)) as legacy, legacy:
            legacy.execute(
                "INSERT INTO queue_parking VALUES (?, ?, ?, ?)",
                (self.store.lineage_uuid, cid, row[0], json.dumps(row[1:])),
            )
        if parked:
            db.execute("UPDATE cards SET queue = -2 WHERE id = ?", cid)

    def test_parking_recovery_after_sidecar_reopen(self) -> None:
        db = _MockDB()
        self.addCleanup(db.conn.close)
        db.conn.executescript(
            "ALTER TABLE cards ADD COLUMN usn INTEGER DEFAULT -1;"
            "ALTER TABLE cards ADD COLUMN ivl INTEGER DEFAULT 10;"
            "INSERT INTO cards VALUES (101, 10, 1, 0, 2, 2, 100, 5, 50, -1, 10);"
            "INSERT INTO cards VALUES (102, 10, 1, 0, 2, -2, 100, 5, 50, -1, 10);"
        )
        before = db.first("SELECT * FROM cards WHERE id=101")
        self._legacy_parking_intent(db, 101)
        path = self.store.db_path
        self.store.close()
        self.store = storage.SnoozeStore(path, native_profile_id="test_profile")
        p = parking.QueueParking(self.store, db)
        original = self.store.parking_records()
        self.assertEqual(list(original), [101])
        self.assertTrue(p.release(101, *original[101]))
        self.assertEqual(self.store.parking_records(), {})
        self.assertEqual(db.first("SELECT * FROM cards WHERE id=101"), before)
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id=102"), (-2,))

    def test_parking_intent_without_collection_write_is_recoverable(self) -> None:
        db = _MockDB()
        self.addCleanup(db.conn.close)
        db.conn.executescript(
            "ALTER TABLE cards ADD COLUMN usn INTEGER DEFAULT -1;"
            "ALTER TABLE cards ADD COLUMN ivl INTEGER DEFAULT 10;"
            "INSERT INTO cards VALUES (101, 10, 1, 0, 2, 2, 100, 5, 50, -1, 10);"
        )
        self._legacy_parking_intent(db, 101, parked=False)
        p = parking.QueueParking(self.store, db)
        self.assertTrue(p.release(101, *self.store.parking_records()[101]))
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id=101"), (2,))
        self.assertNotIn(101, self.store.parking_records())

    def test_parking_does_not_overwrite_a_changed_buried_row(self) -> None:
        db = _MockDB()
        self.addCleanup(db.conn.close)
        db.conn.executescript(
            "ALTER TABLE cards ADD COLUMN usn INTEGER DEFAULT -1;"
            "ALTER TABLE cards ADD COLUMN ivl INTEGER DEFAULT 10;"
            "INSERT INTO cards VALUES (101, 10, 1, 0, 2, 2, 100, 5, 50, -1, 10);"
        )
        p = parking.QueueParking(self.store, db)
        self._legacy_parking_intent(db, 101)
        db.conn.execute("UPDATE cards SET mod=101 WHERE id=101")
        self.assertFalse(p.release(101, *self.store.parking_records()[101]))
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id=101"), (-2,))
        self.assertIn(101, self.store.parking_records())

    def test_migrate_v1_sidecar(self) -> None:
        path = self.tmp_dir / "legacy.sqlite"
        with closing(sqlite3.connect(path)) as legacy, legacy:
            legacy.executescript(storage.SCHEMA_SQL + "PRAGMA user_version = 1;")
            legacy.execute(
                "INSERT INTO collection_identity VALUES ('v1-lineage', 'v1-device', ?, 1, 0)",
                (hashlib.sha256(b"legacy").hexdigest()[:24],),
            )
        migrated = storage.SnoozeStore(path, native_profile_id="legacy")
        try:
            self.assertEqual(migrated.lineage_uuid, "v1-lineage")
            self.assertEqual(migrated.parking_records(), {})
        finally:
            migrated.close()

    def test_migrate_v2_preserves_journal_without_claiming_native_buries(self) -> None:
        db = _MockDB()
        self.addCleanup(db.conn.close)
        db.conn.executescript(
            "ALTER TABLE cards ADD COLUMN usn INTEGER DEFAULT 0;"
            "ALTER TABLE cards ADD COLUMN ivl INTEGER DEFAULT 10;"
            "INSERT INTO cards VALUES (501, 50, 1, 0, 2, 2, 100, 1, 5, 0, 10);"
        )
        self._legacy_parking_intent(db, 501)
        path = self.store.db_path
        self.store.close()
        with closing(sqlite3.connect(path)) as legacy:
            legacy.executescript("DROP TABLE native_snooze_bury; PRAGMA user_version = 2;")
        self.store = storage.SnoozeStore(path, native_profile_id="test_profile")
        self.assertIn(501, self.store.parking_records())
        self.assertEqual(self.store.list_native_buries(), [])

    def test_spotlight_legacy_recovery(self) -> None:
        db = _MockDB()
        self.addCleanup(db.conn.close)
        # 501: target card (note 50); 502: sibling of target (note 50);
        # 503: competing new card; 504: competing review card due today;
        # 505: future review card (due=99 > today=10); 506: genuine sibling burial (-2)
        db.conn.executescript(
            "ALTER TABLE cards ADD COLUMN usn INTEGER DEFAULT 0;"
            "ALTER TABLE cards ADD COLUMN ivl INTEGER DEFAULT 10;"
            "INSERT INTO cards VALUES (501, 50, 1, 0, 2, 2, 100, 1, 5, 0, 10);"
            "INSERT INTO cards VALUES (502, 50, 1, 0, 0, 0, 100, 0, 1, 0, 0);"
            "INSERT INTO cards VALUES (503, 51, 1, 0, 0, 0, 100, 0, 2, 0, 0);"
            "INSERT INTO cards VALUES (504, 52, 1, 0, 2, 2, 100, 3, 8, 0, 10);"
            "INSERT INTO cards VALUES (505, 53, 1, 0, 2, 2, 100, 3, 99, 0, 10);"
            "INSERT INTO cards VALUES (506, 54, 1, 0, 2, -2, 100, 3, 4, 0, 10);"
        )

        # Seed two legacy Spotlight rows without invoking the retired writer.
        self._legacy_parking_intent(db, 503)
        self._legacy_parking_intent(db, 504)
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id = 501")[0], 2)
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id = 502")[0], 0)
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id = 503")[0], -2)
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id = 504")[0], -2)
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id = 505")[0], 2)
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id = 506")[0], -2)

        # Simulate crash & reopen: release_many restores 503 and 504, leaves 506 untouched
        path = self.store.db_path
        self.store.close()
        self.store = storage.SnoozeStore(path, native_profile_id="test_profile")
        failed = parking.QueueParking(self.store, db).release_many(self.store.parking_records())
        self.assertEqual(failed, [])
        self.assertEqual(self.store.parking_records(), {})
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id = 503")[0], 0)
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id = 504")[0], 2)
        self.assertEqual(db.first("SELECT queue FROM cards WHERE id = 506")[0], -2)

    def test_queue_overlay_and_synthetic_sibling_holds(self) -> None:
        # Card 101 (note 10) snoozed until t=5000 with bury_reviews=True
        self.store.record_snooze(
            session_uuid=self.session_id,
            presentation_uuid="p-101",
            card_id=101,
            note_id=10,
            card_type=2,
            card_queue=2,
            deck_id=1,
            original_deck_id=0,
            preset_id=1,
            baseline_revlog_id=None,
            history_hash="h",
            baseline_card_hash="c",
            mod_at_snooze=1,
            reps_at_snooze=1,
            due_at_snooze=1,
            trigger_type="manual",
            snoozed_at_ts=1000,
            scheduled_resume_ts=5000,
            front_elapsed_ms=2000,
            timeout_ms_if_auto=None,
            policy_version=1,
            restrict_grades_for_event=False,
            bury_policy=models.BuryPolicySnapshot(bury_reviews=True, bury_new=False),
        )
        active = self.store.list_active_cycles()
        # Candidates: 101 (owner, review), 102 (sibling review), 103 (sibling new), 104 (sibling intraday learn), 201 (other note)
        cands = [
            (101, 10, 2, 2),
            (102, 10, 2, 2),
            (103, 10, 0, 0),
            (104, 10, 1, 1),
            (201, 20, 2, 2),
        ]
        # Before expiry (t=3000): 101 held, 102 held by sibling bury_reviews, 103 & 104 & 201 allowed
        res = engine.filter_candidate_cards(cands, active_cycles=active, now_ms=3000, get_card_fields=lambda x: x)
        self.assertEqual([x[0] for x in res], [103, 104, 201])

        # After expiry (t=6000): 101 returns (exempt from own hold), 102 STILL held until 101 is answered/cancelled
        res2 = engine.filter_candidate_cards(cands, active_cycles=active, now_ms=6000, get_card_fields=lambda x: x)
        self.assertEqual([x[0] for x in res2], [101, 103, 104, 201])

        # Resolve Now override at t=3000 for {101}: returns only 101
        res3 = engine.filter_candidate_cards(
            cands, active_cycles=active, now_ms=3000, get_card_fields=lambda x: x, resolve_card_ids={101}
        )
        self.assertEqual([x[0] for x in res3], [101])

    def test_reconciliation_external_review_and_pending_grade(self) -> None:
        col = _MockCol()
        self.addCleanup(col.db.conn.close)
        col.db.conn.execute("INSERT INTO cards VALUES (301, 30, 1, 0, 2, 2, 100, 5, 50)")
        col.db.conn.execute("INSERT INTO cards VALUES (302, 31, 1, 0, 2, 2, 100, 5, 50)")
        col.db.conn.execute("INSERT INTO revlog VALUES (500, 301, 3, 10, 1)")
        col.db.conn.execute("INSERT INTO revlog VALUES (501, 302, 3, 10, 1)")

        h301 = engine.compute_history_hash([(500, 3, 10)])
        h302 = engine.compute_history_hash([(501, 3, 10)])

        c301, _ = self.store.record_snooze(
            session_uuid=self.session_id,
            presentation_uuid="p-301",
            card_id=301,
            note_id=30,
            card_type=2,
            card_queue=2,
            deck_id=1,
            original_deck_id=0,
            preset_id=1,
            baseline_revlog_id=500,
            history_hash=h301,
            baseline_card_hash="x",
            mod_at_snooze=100,
            reps_at_snooze=5,
            due_at_snooze=50,
            trigger_type="manual",
            snoozed_at_ts=1000,
            scheduled_resume_ts=5000,
            front_elapsed_ms=1000,
            timeout_ms_if_auto=None,
            policy_version=1,
            restrict_grades_for_event=False,
            bury_policy=models.BuryPolicySnapshot(),
        )
        c302, _ = self.store.record_snooze(
            session_uuid=self.session_id,
            presentation_uuid="p-302",
            card_id=302,
            note_id=31,
            card_type=2,
            card_queue=2,
            deck_id=1,
            original_deck_id=0,
            preset_id=1,
            baseline_revlog_id=501,
            history_hash=h302,
            baseline_card_hash="y",
            mod_at_snooze=100,
            reps_at_snooze=5,
            due_at_snooze=50,
            trigger_type="manual",
            snoozed_at_ts=1000,
            scheduled_resume_ts=5000,
            front_elapsed_ms=1000,
            timeout_ms_if_auto=None,
            policy_version=1,
            restrict_grades_for_event=False,
            bury_policy=models.BuryPolicySnapshot(),
        )

        # Pure mod churn on 302 should NOT invalidate
        col.db.conn.execute("UPDATE cards SET mod = 999 WHERE id = 302")
        # External review arrives on 301
        col.db.conn.execute("INSERT INTO revlog VALUES (600, 301, 3, 20, 1)")
        col.db.conn.execute("UPDATE cards SET reps = 6 WHERE id = 301")

        res = engine.reconcile_with_collection(self.store, col)
        self.assertEqual(res["invalidated_external_review"], 1)
        self.assertIsNone(self.store.get_active_cycle(301))
        self.assertIsNotNone(self.store.get_active_cycle(302))

        # Pending grade recovery on 302
        self.store.create_pending_grade(c302, baseline_revlog_id=501, expected_grade=2)
        col.db.conn.execute("INSERT INTO revlog VALUES (700, 302, 2, 12, 1)")
        res2 = engine.reconcile_with_collection(self.store, col)
        self.assertEqual(res2["pending_completed"], 1)
        self.assertIsNone(self.store.get_active_cycle(302))

    def test_pausable_timer_with_overlapping_blockers(self) -> None:
        now = [100.0]
        t = timer_mod.PausableFrontTimer("pres-t", timeout_ms=10_000, clock=lambda: now[0])
        t.start()
        now[0] += 4.0  # 4s active
        self.assertEqual(t.elapsed_active_ms(), 4000)
        self.assertEqual(t.remaining_ms(), 6000)

        t.add_blocker("audio:1")
        now[0] += 3.0  # paused
        t.add_blocker("window_inactive")
        now[0] += 2.0  # still paused
        t.remove_blocker("audio:1")
        now[0] += 5.0  # still paused because window_inactive remains!
        self.assertEqual(t.elapsed_active_ms(), 4000)
        self.assertFalse(t.check_expired())

        t.remove_blocker("window_inactive")
        now[0] += 6.0  # 4 + 6 = 10s active -> expired!
        self.assertTrue(t.check_expired())
        totals = t.pause_totals()
        self.assertEqual(totals["audio"], 5000)
        self.assertEqual(totals["window_inactive"], 7000)

    def test_sqlite_snapshot_does_not_replace_concurrent_destination(self) -> None:
        destination = self.tmp_dir / "race.sqlite"
        with self.assertRaises(FileExistsError):
            with self.store._export_target(destination, exclusive=True) as temporary:
                temporary.write_bytes(b"snapshot")
                destination.write_bytes(b"other writer")
        self.assertEqual(destination.read_bytes(), b"other writer")
        self.assertEqual(list(self.tmp_dir.glob(".snooze-export-*")), [])

    def test_exports_sqlite_csv_jsonl(self) -> None:
        self.store.record_snooze(
            session_uuid=self.session_id,
            presentation_uuid="p-exp",
            card_id=999,
            note_id=99,
            card_type=2,
            card_queue=2,
            deck_id=1,
            original_deck_id=0,
            preset_id=1,
            baseline_revlog_id=None,
            history_hash="h",
            baseline_card_hash="c",
            mod_at_snooze=1,
            reps_at_snooze=1,
            due_at_snooze=1,
            trigger_type="auto",
            snoozed_at_ts=1000,
            scheduled_resume_ts=2000,
            front_elapsed_ms=10000,
            timeout_ms_if_auto=10000,
            policy_version=1,
            restrict_grades_for_event=False,
            bury_policy=models.BuryPolicySnapshot(),
        )
        snap = self.store.export_sqlite_snapshot(self.tmp_dir / "snap.sqlite")
        csv_p = self.store.export_csv(self.tmp_dir / "out.csv", pseudonymous=True)
        jsonl_p = self.store.export_jsonl(self.tmp_dir / "out.jsonl", pseudonymous=True)
        self.assertTrue(snap.exists() and snap.stat().st_size > 0)
        with csv_p.open(encoding="utf-8", newline="") as csv_file:
            exported = next(csv.DictReader(csv_file))
        self.assertNotEqual(exported["card_id"], "999")
        self.assertEqual(exported["event_scheduled_resume_ts"], "2000")
        with closing(sqlite3.connect(snap)) as snapshot:
            self.assertEqual(snapshot.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(snapshot.execute("SELECT card_id FROM snooze_cycle").fetchone(), (999,))
        with self.assertRaises(ValueError):
            self.store.export_csv(self.store.db_path)
        with self.assertRaises(ValueError):
            self.store.export_jsonl(Path(f"{self.store.db_path}-wal"))
        with self.assertRaises(FileExistsError):
            self.store.export_sqlite_snapshot(self.store.db_path)
        lines = jsonl_p.read_text(encoding="utf-8").strip().splitlines()
        meta = json.loads(lines[0])
        self.assertEqual(meta["_type"], "metadata")
        self.assertEqual(meta["schema_version"], models.SCHEMA_VERSION)
        records = {r["_table"]: r for r in map(json.loads, lines[1:])}
        self.assertEqual(records["snooze_event"]["cycle_uuid"], records["snooze_cycle"]["cycle_uuid"])
        self.assertEqual(records["reviewer_session"]["study_deck_id"], records["snooze_cycle"]["deck_id"])
        self.assertIsNone(records["collection_identity"]["native_profile_id"])
        self.assertNotEqual(records["snooze_cycle"]["card_id"], 999)


if __name__ == "__main__":
    unittest.main()
