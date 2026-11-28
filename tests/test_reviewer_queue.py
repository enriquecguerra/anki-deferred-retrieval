from __future__ import annotations

from types import ModuleType, SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from test_core import _load_sub


# Stub the application imports so the reviewer adapter can be exercised without
# a GUI. The native backend checks belong in the separate integration matrix.
anki_utils = ModuleType("anki.utils")
anki_utils.version_with_build = lambda: "test"
aqt = ModuleType("aqt")
aqt.gui_hooks = SimpleNamespace()
aqt.mw = None
aqt_qt = ModuleType("aqt.qt")
for name in ("QFrame", "QHBoxLayout", "QLabel", "QTimer", "QWidget"):
    setattr(aqt_qt, name, object)
aqt_utils = ModuleType("aqt.utils")
aqt_utils.tooltip = Mock()
with patch.dict("sys.modules", {
    "anki.utils": anki_utils, "aqt": aqt, "aqt.qt": aqt_qt, "aqt.utils": aqt_utils,
}):
    reviewer_ui = _load_sub("reviewer_ui")


class TestReviewerResolveQueue(TestCase):
    def setUp(self) -> None:
        self.reviewer = SimpleNamespace(card=None, _v3=None)
        self.controller = reviewer_ui.SnoozeController({})
        self.controller.store = object()
        self.controller.sync_local_queue_parking = Mock(return_value=True)
        window = patch.object(
            reviewer_ui, "mw", SimpleNamespace(col=object(), reviewer=self.reviewer)
        )
        window.start()
        self.addCleanup(window.stop)

    def install_native_fetch(self, card_id: int) -> None:
        def native_fetch() -> None:
            self.reviewer.card = SimpleNamespace(id=card_id)
            self.reviewer._v3 = object()

        self.reviewer._get_next_v3_card = Mock(side_effect=native_fetch)
        self.controller._resolve_card_ids = {2}
        self.controller._install_reviewer_queue_guard()

    def test_resolve_stops_at_a_non_snoozed_head(self) -> None:
        self.install_native_fetch(1)
        self.reviewer._get_next_v3_card()
        self.assertIsNone(self.reviewer.card)
        self.assertIsNone(self.reviewer._v3)
        self.assertIsNone(self.controller._resolve_card_ids)
        self.assertEqual(self.controller.sync_local_queue_parking.call_count, 2)

    def test_resolve_preserves_native_card_and_states_at_head(self) -> None:
        self.install_native_fetch(2)
        self.reviewer._get_next_v3_card()
        self.assertEqual(self.reviewer.card.id, 2)
        self.assertIsNotNone(self.reviewer._v3)
        self.assertEqual(self.controller._resolve_card_ids, {2})
        self.controller.sync_local_queue_parking.assert_called_once()
