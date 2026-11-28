from __future__ import annotations

import tempfile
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
aqt_qt = ModuleType("aqt.qt")
aqt_qt.QTimer = object
aqt_utils = ModuleType("aqt.utils")
aqt_utils.tooltip = Mock()
with patch.dict("sys.modules", {
    "anki.utils": anki_utils, "aqt": aqt, "aqt.qt": aqt_qt, "aqt.utils": aqt_utils,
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

        self.unburied_batches: list[list[int]] = []

        def fake_unbury(cids: list[int]) -> None:
            self.unburied_batches.append(list(cids))
            for cid in cids:
                self.db.execute("UPDATE cards SET queue = type WHERE id = ? AND queue = -3", cid)

        self.sched = SimpleNamespace(
            day_cutoff=200_000,
            unbury_cards=Mock(side_effect=fake_unbury),
        )
        self.decks = SimpleNamespace(
            selected=Mock(return_value=1),
            children=Mock(return_value=[]),
            select=Mock(),
        )
        self.undo_redo = ""
        self.col = SimpleNamespace(
            db=self.db,
            sched=self.sched,
            decks=self.decks,
            op_made_changes=Mock(return_value=True),
            undo_status=Mock(side_effect=lambda: SimpleNamespace(redo=self.undo_redo)),
        )
        self.mw_stub = SimpleNamespace(
            col=self.col,
            state="overview",
            reviewer=SimpleNamespace(state="question", nextCard=Mock()),
            moveToState=Mock(),
            overview=SimpleNamespace(refresh=Mock()),
        )
        self.controller = reviewer_ui.SnoozeController({})
        self.controller.store = self.store
        self.controller.session_uuid = self.session_id
        patcher = patch.object(reviewer_ui, "mw", self.mw_stub)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _record(
        self, cid: int, nid: int, resume_ts: int, bury_new: bool = False,
    ) -> tuple[str, str]:
        return self.store.record_snooze(
            session_uuid=self.session_id,
            presentation_uuid=f"p-{cid}",
            card_id=cid,
            note_id=nid,
            card_type=0,
            card_queue=0,
            deck_id=1,
            original_deck_id=0,
            preset_id=1,
            baseline_revlog_id=None,
            history_hash="h",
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
            restrict_grades_for_event=True,
            bury_policy=models.BuryPolicySnapshot(bury_new=bury_new),
        )

    def test_resolve_now_selectively_unburies_only_snoozed_cards(self) -> None:
        # Card 101: snoozed & buried (-3); Card 102: regular manual bury (-3)
        self.db.conn.execute("INSERT INTO cards VALUES (101, 10, 1, 0, 0, -3, 100, 0, 1)")
        self.db.conn.execute("INSERT INTO cards VALUES (102, 20, 1, 0, 0, -3, 100, 0, 2)")
        self._record(101, 10, resume_ts=storage.now_utc_ms() + 60_000)

        count = self.controller.start_resolve_now_pass(deck_id=1)
        self.assertEqual(count, 1)
        self.assertEqual(self.unburied_batches, [[101]])
        self.assertEqual(self.db.first("SELECT queue FROM cards WHERE id = 101")[0], 0)
        self.assertEqual(self.db.first("SELECT queue FROM cards WHERE id = 102")[0], -3)

    def test_timer_expiry_respects_sibling_burial(self) -> None:
        # Card 201 (note 20): snoozed & expired, sibling 202 was reviewed today with bury_new=True -> stay buried
        # Card 301 (note 30): snoozed & expired, no sibling reviewed today -> unbury!
        self.db.conn.execute("INSERT INTO cards VALUES (201, 20, 1, 0, 0, -3, 100, 0, 1)")
        self.db.conn.execute("INSERT INTO cards VALUES (202, 20, 1, 0, 1, 1, 100, 1, 1)")
        self.db.conn.execute("INSERT INTO revlog VALUES (150000000, 202, 3, 1, 0)")
        self.db.conn.execute("INSERT INTO cards VALUES (301, 30, 1, 0, 0, -3, 100, 0, 2)")
        past = storage.now_utc_ms() - 5_000
        self._record(201, 20, resume_ts=past, bury_new=True)
        self._record(301, 30, resume_ts=past, bury_new=True)

        count = self.controller._unbury_due_snoozes()
        self.assertEqual(count, 1)
        self.assertEqual(self.unburied_batches, [[301]])
        self.assertEqual(self.db.first("SELECT queue FROM cards WHERE id = 201")[0], -3)
        self.assertEqual(self.db.first("SELECT queue FROM cards WHERE id = 301")[0], 0)

    def test_native_undo_erases_snooze_from_history(self) -> None:
        self.db.conn.execute("INSERT INTO cards VALUES (401, 40, 1, 0, 0, 0, 100, 0, 1)")
        cycle_uuid, event_id = self._record(401, 40, resume_ts=storage.now_utc_ms() + 60_000)
        self.controller._last_snooze_undo = (cycle_uuid, event_id, 401, None)
        self.undo_redo = "Bury"

        self.controller._on_operation_did_execute(object(), None)
        self.assertIsNone(self.store.get_active_cycle(401))
        self.assertEqual(self.store.summary_stats()["total_snooze_events"], 0)
