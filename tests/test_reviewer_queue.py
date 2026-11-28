from __future__ import annotations

import sqlite3
import tempfile
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from test_core import _MockDB, _load_sub, models, storage


# Stub the application imports so the reviewer controller can be exercised without a GUI.
anki_utils = ModuleType("anki.utils")
anki_utils.version_with_build = lambda: "test"
aqt = ModuleType("aqt")
aqt.gui_hooks = SimpleNamespace()
aqt.mw = None
operations = ModuleType("aqt.operations")
operations.on_op_finished = Mock()
aqt_qt = ModuleType("aqt.qt")
aqt_qt.QTimer = object
aqt_utils = ModuleType("aqt.utils")
aqt_utils.tooltip = Mock()
with patch.dict("sys.modules", {
    "anki.utils": anki_utils, "aqt": aqt, "aqt.qt": aqt_qt, "aqt.utils": aqt_utils, "aqt.operations": operations,
}):
    reviewer_ui = _load_sub("reviewer_ui")


class TestNativeBurySnoozeController(TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = storage.SnoozeStore(Path(self._tmp.name) / "snooze_log.sqlite", native_profile_id="test")
        self.addCleanup(self.store.close)
        self.session_id = self.store.start_session(study_deck_id=1)

        self.db = _MockDB()
        self.addCleanup(self.db.conn.close)
        self.db.execute("ALTER TABLE cards ADD COLUMN ivl INTEGER DEFAULT 0")

        self.unburied_batches: list[list[int]] = []

        def fake_unbury(cids: list[int]):
            self.unburied_batches.append(list(cids))
            for cid in cids:
                self.db.execute("UPDATE cards SET queue = type WHERE id = ? AND queue = -3", cid)
            return SimpleNamespace(card=True, study_queues=True, deck_config=False)

        self.sched = SimpleNamespace(
            today=10,
            day_cutoff=200_000,
            unbury_cards=Mock(side_effect=fake_unbury),
        )
        self.decks = SimpleNamespace(
            selected=Mock(return_value=1),
            children=Mock(return_value=[]),
            select=Mock(),
            config_dict_for_deck_id=Mock(return_value={"new": {"bury": True}, "buryInterdayLearning": True}),
        )
        self.undo_redo = ""
        self.undo_counter = 42
        self.undo_label = "Bury"
        self.col = SimpleNamespace(
            db=self.db,
            sched=self.sched,
            decks=self.decks,
            op_made_changes=Mock(return_value=True),
            undo_status=Mock(side_effect=lambda: SimpleNamespace(
                redo=self.undo_redo, last_step=self.undo_counter, undo=self.undo_label,
            )),
        )
        self.mw_stub = SimpleNamespace(
            col=self.col,
            state="overview",
            reviewer=SimpleNamespace(state="question", nextCard=Mock()),
            moveToState=Mock(),
            undo=Mock(),
            overview=SimpleNamespace(refresh=Mock()),
        )
        self.controller = reviewer_ui.SnoozeController({})
        self.controller.store = self.store
        self.controller.session_uuid = self.session_id
        self.controller._expiry_qt_timer = Mock()
        patcher = patch.object(reviewer_ui, "mw", self.mw_stub)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _record(
        self, cid: int, nid: int, resume_ts: int, bury_new: bool = False,
        *, own: bool = True, queue: int = 0, card_type: int = 0, deck: int = 1,
    ) -> tuple[str, str]:
        cycle, event = self.store.record_snooze(
            session_uuid=self.session_id,
            presentation_uuid=str(uuid.uuid4()),
            card_id=cid,
            note_id=nid,
            card_type=card_type,
            card_queue=queue,
            deck_id=deck,
            original_deck_id=0,
            preset_id=1,
            baseline_revlog_id=None,
            history_hash=reviewer_ui.compute_history_hash([]),
            baseline_card_hash="c",
            mod_at_snooze=1,
            reps_at_snooze=0,
            due_at_snooze=1,
            trigger_type="manual",
            snoozed_at_ts=1000,
            scheduled_resume_ts=resume_ts,
            front_elapsed_ms=0,
            timeout_ms_if_auto=None,
            policy_version=1,
            restrict_grades_for_event=bury_new,
            bury_policy=models.BuryPolicySnapshot(bury_new=bury_new),
        )
        if own:
            fingerprint = self.db.first(f"SELECT {reviewer_ui._BURY_FIELDS} FROM cards WHERE id = ?", cid)
            self.store.record_native_bury(event, self.sched.today, fingerprint)
        return cycle, event

    def _insert_card(self, cid: int, nid: int, queue: int, *, card_type: int = 0, deck: int = 1) -> None:
        self.db.execute(
            "INSERT INTO cards (id,nid,did,odid,type,queue,mod,reps,due) VALUES (?,?,?,0,?,?,100,0,1)",
            cid, nid, deck, card_type, queue,
        )

    def _native_change(self) -> None:
        self.controller._on_operation_did_execute(
            SimpleNamespace(card=True, study_queues=True, deck_config=False), None,
        )

    def _undo(self, counter: int, label: str) -> None:
        self.controller._on_native_undo(SimpleNamespace(counter=counter, operation=label))

    def test_resolve_now_selectively_unburies_only_snoozed_cards(self) -> None:
        # Card 101: snoozed & buried (-3); Card 102: regular manual bury (-3)
        self.db.conn.execute("INSERT INTO cards VALUES (101, 10, 1, 0, 0, -3, 100, 0, 1, 0)")
        self.db.conn.execute("INSERT INTO cards VALUES (102, 20, 1, 0, 0, -3, 100, 0, 2, 0)")
        self._record(101, 10, resume_ts=storage.now_utc_ms() + 60_000)

        count = self.controller.start_resolve_now_pass(deck_id=1)
        self.assertEqual(count, 1)
        self.assertEqual(self.unburied_batches, [[101]])
        self.assertEqual(self.db.first("SELECT queue FROM cards WHERE id = 101")[0], 0)
        self.assertEqual(self.db.first("SELECT queue FROM cards WHERE id = 102")[0], -3)

    def test_timer_expiry_respects_sibling_burial(self) -> None:
        # Card 201 (note 20): snoozed & expired, sibling 202 was reviewed today with bury_new=True -> stay buried
        # Card 301 (note 30): snoozed & expired, no sibling reviewed today -> unbury!
        self.db.conn.execute("INSERT INTO cards VALUES (201, 20, 1, 0, 0, -3, 100, 0, 1, 0)")
        self.db.conn.execute("INSERT INTO cards VALUES (202, 20, 1, 0, 1, 1, 100, 1, 1, 0)")
        self.db.conn.execute("INSERT INTO revlog VALUES (150000000, 202, 3, 1, 0)")
        self.db.conn.execute("INSERT INTO cards VALUES (301, 30, 1, 0, 0, -3, 100, 0, 2, 0)")
        past = storage.now_utc_ms() - 5_000
        self._record(201, 20, resume_ts=past, bury_new=True)
        self._record(301, 30, resume_ts=past, bury_new=True)

        count, _ = self.controller._unbury_due_snoozes()
        self.assertEqual(count, 1)
        self.assertEqual(self.unburied_batches, [[301]])
        self.assertEqual(self.db.first("SELECT queue FROM cards WHERE id = 201")[0], -3)
        self.assertEqual(self.db.first("SELECT queue FROM cards WHERE id = 301")[0], 0)

    def test_native_undo_erases_only_the_matching_snooze_event(self) -> None:
        self._insert_card(401, 40, 0)
        future = storage.now_utc_ms() + 60_000
        cycle, first = self._record(401, 40, future, True, own=False)
        _, latest = self._record(401, 40, future + 1000, own=False)
        self.controller._snooze_undo_steps[42] = (cycle, latest, "Bury", 401)
        self.undo_redo = "Unbury"
        self._native_change()
        self._undo(43, "Unbury")
        self._undo(42, "Answer Card")
        self.assertEqual(self.store.summary_stats()["total_snooze_events"], 2)
        self._undo(42, "Bury")
        active = self.store.get_active_cycle(401)
        self.assertEqual(active.snooze_count, 1)
        self.assertEqual(active.scheduled_resume_ts, future)
        self.assertTrue(active.restrict_grades)
        self.assertEqual(self.store.summary_stats()["total_snooze_events"], 1)
        self.controller._snooze_undo_steps[41] = (cycle, first, "Bury", 401)
        self._undo(41, "Bury")
        self.assertIsNone(self.store.get_active_cycle(401))
        self.assertEqual(self.store.summary_stats()["total_snooze_events"], 0)

    def test_dialog_undo_refuses_a_newer_operation_and_delegates_confirmed_top(self) -> None:
        self._insert_card(100, 10, -3)
        cycle, event = self._record(100, 10, storage.now_utc_ms())
        self.controller._snooze_undo_steps[42] = (cycle, event, "Bury", 100)
        self.undo_counter = 43
        self.assertFalse(self.controller.undo_latest_snooze())
        self.mw_stub.undo.assert_not_called()
        self.undo_counter = 42
        self.assertTrue(self.controller.undo_latest_snooze())
        self.mw_stub.undo.assert_called_once()
        self.assertIsNotNone(self.store.get_active_cycle(100))

    def test_native_unbury_and_rebury_does_not_restore_expiry_ownership(self) -> None:
        self._insert_card(100, 10, -3)
        self._record(100, 10, storage.now_utc_ms())
        self.db.execute("UPDATE cards SET queue = 0 WHERE id = 100")
        self._native_change()
        # Native manual re-bury can happen in the same second with the same mod.
        self.db.execute("UPDATE cards SET queue = -3 WHERE id = 100")
        self.assertEqual(self.controller._unbury_due_snoozes(), (0, None))
        self.assertIsNotNone(self.store.get_active_cycle(100))
        self.assertEqual(self.db.first("SELECT queue FROM cards WHERE id=100"), (-3,))

    def test_timer_retries_failed_unbury_and_preserves_redo(self) -> None:
        self._insert_card(100, 10, -3)
        self._record(100, 10, storage.now_utc_ms())
        self.undo_redo = "Answer Card"
        self.assertEqual(self.controller._unbury_due_snoozes(), (0, None))
        self.sched.unbury_cards.assert_not_called()
        self.undo_redo = ""
        unbury = self.sched.unbury_cards.side_effect
        self.sched.unbury_cards.side_effect = sqlite3.OperationalError("busy")
        with self.assertLogs(reviewer_ui.logger, level="ERROR"):
            self.controller._on_snooze_expiry_wakeup()
        self.controller._expiry_qt_timer.start.assert_called()
        self.assertEqual(len(self.store.list_native_buries()), 1)
        self.sched.unbury_cards.side_effect = unbury
        self.controller._on_snooze_expiry_wakeup()
        self.assertEqual(self.unburied_batches, [[100]])
        self.assertEqual(self.store.list_native_buries(), [])
        # Undoing the expiry should leave the card buried.
        self.db.execute("UPDATE cards SET queue = -3 WHERE id = 100")
        self.controller._on_snooze_expiry_wakeup()
        self.assertEqual(self.unburied_batches, [[100]])

    def test_cancel_keeps_active_cycle_when_native_release_fails(self) -> None:
        self._insert_card(100, 10, -3)
        cycle, _ = self._record(100, 10, storage.now_utc_ms())
        self.sched.unbury_cards.side_effect = sqlite3.OperationalError("busy")
        with self.assertLogs(reviewer_ui.logger, level="ERROR"):
            self.assertEqual(self.controller.cancel_snoozes([cycle]), 0)
        self.assertIsNotNone(self.store.get_active_cycle(100))

    def test_interday_learning_uses_original_queue_not_card_type(self) -> None:
        self._insert_card(201, 20, -3, card_type=1)
        self._insert_card(202, 20, 1, card_type=1)
        self._insert_card(301, 30, -3, card_type=3)
        self._insert_card(302, 30, 1, card_type=1)
        for sibling in (202, 302):
            self.db.execute("INSERT INTO revlog VALUES (?, ?, 3, 1, 0)", 150000000 + sibling, sibling)
        due = storage.now_utc_ms() - 1000
        self._record(201, 20, due, queue=3, card_type=1)
        self._record(301, 30, due, queue=1, card_type=3)
        count, _ = self.controller._unbury_due_snoozes()
        self.assertEqual(count, 1)
        self.assertEqual(self.unburied_batches, [[301]])

    def test_native_undo_retries_sidecar_lock_without_repeating_native_undo(self) -> None:
        self._insert_card(100, 10, 0)
        cycle, event = self._record(100, 10, storage.now_utc_ms(), own=False)
        self.controller._snooze_undo_steps[42] = (cycle, event, "Bury", 100)
        with patch.object(self.store, "undo_latest_snooze", side_effect=sqlite3.OperationalError("busy")):
            with self.assertLogs(reviewer_ui.logger, level="ERROR"):
                self._undo(42, "Bury")
        self.assertIsNotNone(self.store.get_active_cycle(100))
        self.controller._on_snooze_expiry_wakeup()
        self.assertIsNone(self.store.get_active_cycle(100))
        self.mw_stub.undo.assert_not_called()

    def test_parent_resolve_releases_claimed_subdeck_and_preserves_other_buries(self) -> None:
        now = storage.now_utc_ms()
        for cid, deck, queue in ((100, 2, -3), (101, 3, -3), (102, 2, -2), (103, 2, -3)):
            self._insert_card(cid, cid, queue, deck=deck)
        self._record(100, 100, now, deck=2)
        self._record(101, 101, now, deck=3)
        self._record(102, 102, now, deck=2, own=False)
        self.decks.children.return_value = [("Parent::Child", 2)]
        self.assertEqual(self.controller.start_resolve_now_pass(deck_id=1), 1)
        self.assertEqual(self.unburied_batches, [[100]])

    def test_day_rollover_releases_ownership_but_preserves_history_for_answer(self) -> None:
        self._insert_card(100, 10, -3)
        cycle, _ = self._record(100, 10, storage.now_utc_ms())
        self.sched.today += 1
        self.db.execute("UPDATE cards SET queue = 0 WHERE id = 100")
        self._native_change()
        self.assertEqual(self.store.list_native_buries(), [])
        self.assertEqual(self.store.get_active_cycle(100).cycle_uuid, cycle)
        self.db.execute("INSERT INTO revlog VALUES (900, 100, 2, 1, 0)")
        self.undo_label = "Answer Card"
        self.controller.on_did_answer_card(self.mw_stub.reviewer, SimpleNamespace(id=100), 2)
        self.assertIsNone(self.store.get_active_cycle(100))
        self.db.execute("DELETE FROM revlog WHERE id=900")
        self.undo_redo = "Answer Card"
        self._undo(42, "Answer Card")
        self._native_change()
        self.assertEqual(self.store.get_active_cycle(100).cycle_uuid, cycle)
        self.db.execute("INSERT INTO revlog VALUES (900, 100, 2, 1, 0)")
        self.undo_counter = 45
        self.undo_redo = ""
        self._native_change()
        self.assertIsNone(self.store.get_active_cycle(100))
        self.assertEqual(self.store.summary_stats()["total_snooze_events"], 1)
