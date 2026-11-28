from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import Any

from anki.utils import version_with_build
from aqt import gui_hooks, mw
from aqt.operations import on_op_finished
from aqt.qt import QTimer
from aqt.utils import tooltip

from .engine import (
    check_snooze_eligibility,
    compute_card_hash,
    compute_history_hash,
    extract_bury_policy_from_deck_config,
    reconcile_with_collection,
)
from .models import BuryPolicySnapshot, PresetPolicy
from .parking import QueueParking
from .storage import ActiveCycle, NativeSnoozeBury, SnoozeStore, now_utc_ms

logger = logging.getLogger("deferred_retrieval_snooze")

SNOOZE_PYCMD = "deferred_retrieval_snooze:defer"
RESOLVE_NOW_PYCMD = "deferred_retrieval_snooze:resolve_now"
GLOBAL_POLICY_ID = 0
MANUALLY_BURIED_QUEUE = -3
# usn can change when a known bury is uploaded. The scheduler day bounds ownership
# independently of mod, which Anki records with second-level precision.
_BURY_FIELDS = "queue, nid, did, odid, type, mod, reps, due, ivl"


class SnoozeController:
    """Specialized native-bury Snooze controller: buries on Snooze, selectively unburies on timer/Resolve Now."""

    def __init__(self, addon_config: dict[str, Any], addon_module_name: str = "") -> None:
        self.config = addon_config
        self.addon_module_name = addon_module_name
        self.store: SnoozeStore | None = None
        self.session_uuid: str | None = None

        # Per-presentation state
        self._presentation_uuid: str | None = None
        self._presentation_card_id: int | None = None
        self._presentation_action_locked: bool = False

        # Native undo counters are scoped to one open collection.
        # (cycle, event, native label, card ID)
        self._snooze_undo_steps: dict[int, tuple[str, str, str, int]] = {}
        self._pending_history_undos: dict[str, str] = {}
        # (cycle, revlog, grade, native undo label), indexed by native undo counter.
        self._grade_undo_steps: dict[int, tuple[str, int, int, str]] = {}
        self._undone_grades: dict[int, tuple[str, int, int, str]] = {}

        # Timer & lifecycle state
        self._expiry_qt_timer: QTimer | None = None
        self._pending_expiry_unbury: bool = False
        self._retry_due_at = 0
        self._syncing: bool = False
        self._temporarily_closed: bool = False
        self._closing: bool = False

    # --- Lifecycle & Hooks ---

    def register_hooks(self) -> None:
        gui_hooks.profile_did_open.append(self.on_profile_did_open)
        gui_hooks.profile_will_close.append(self.on_profile_will_close)
        if hasattr(gui_hooks, "sync_will_start"):
            gui_hooks.sync_will_start.append(self.on_sync_will_start)
        gui_hooks.sync_did_finish.append(self.on_sync_did_finish)
        if hasattr(gui_hooks, "collection_will_temporarily_close"):
            gui_hooks.collection_will_temporarily_close.append(self.on_collection_will_close)
            gui_hooks.collection_did_temporarily_close.append(self.on_collection_reopened)
        gui_hooks.reviewer_did_show_question.append(self.on_show_question)
        gui_hooks.reviewer_did_show_answer.append(self.on_show_answer)
        gui_hooks.reviewer_will_init_answer_buttons.append(self.on_will_init_answer_buttons)
        gui_hooks.reviewer_will_answer_card.append(self.on_will_answer_card)
        gui_hooks.reviewer_did_answer_card.append(self.on_did_answer_card)
        gui_hooks.reviewer_will_end.append(self.on_reviewer_will_end)
        gui_hooks.webview_did_receive_js_message.append(self.on_js_message)
        gui_hooks.state_shortcuts_will_change.append(self.on_shortcuts_will_change)
        gui_hooks.state_did_undo.append(self._on_native_undo)
        gui_hooks.operation_did_execute.append(self._on_operation_did_execute)
        if hasattr(gui_hooks, "day_did_change"):
            gui_hooks.day_did_change.append(self._on_day_changed)
        if hasattr(gui_hooks, "overview_did_refresh"):
            gui_hooks.overview_did_refresh.append(self.on_overview_did_refresh)
        if mw:
            mw.web.loadFinished.connect(self._on_overview_loaded)

    def _can_access_col(self) -> bool:
        return bool(
            self.store and mw and mw.col and mw.col.db is not None
            and not (self._syncing or self._temporarily_closed or self._closing)
        )

    def _selected_deck_tree(self, deck_id: int | None = None) -> set[int]:
        if not mw or not mw.col:
            return set()
        try:
            did = int(deck_id) if deck_id is not None else int(mw.col.decks.selected())
        except Exception:
            return set()
        allowed = {did}
        try:
            for _name, child_did in mw.col.decks.children(did):
                allowed.add(int(child_did))
        except Exception:
            pass
        return allowed

    def on_profile_did_open(self) -> None:
        if not mw or not mw.pm or not mw.col:
            return
        self._closing = False
        self._syncing = False
        self._temporarily_closed = False
        self._snooze_undo_steps.clear()
        self._grade_undo_steps.clear()
        self._undone_grades.clear()
        self._pending_history_undos.clear()
        self._pending_expiry_unbury = False
        self._retry_due_at = 0
        profile_dir = Path(mw.pm.profileFolder())
        db_path = profile_dir / "snooze_log.sqlite"
        try:
            self.store = SnoozeStore(db_path=db_path, native_profile_id=str(profile_dir), app_build=version_with_build())
            self.store.recover_open_sessions()
            # One-time safe cleanup if upgrading from an older parking-journal build.
            legacy_parks = self.store.parking_records()
            if legacy_parks:
                unresolved = QueueParking(self.store, mw.col.db).release_many(legacy_parks)
                if unresolved:
                    logger.warning("Ambiguous legacy Snooze parks left untouched: %s", unresolved)
            self.reconcile()
        except Exception:
            logger.exception("Could not initialize Snooze.")
            tooltip("Snooze could not open its local database.")
        self._ensure_ui_widgets()
        self._arm_next_expiry_wakeup()

    def on_profile_will_close(self) -> None:
        self._closing = True
        self._stop_ui_activity()
        if self.store is not None:
            try:
                self._flush_history_undos()
                self._end_current_session("profile_close")
            except Exception:
                logger.exception("Could not close the Snooze session.")
            finally:
                self.store.close()
                self.store = None
                self.session_uuid = None

    def on_sync_will_start(self) -> None:
        self._syncing = True
        self._stop_ui_activity()

    def on_sync_did_finish(self) -> None:
        self._syncing = False
        if not self._closing and self.store is not None:
            self.reconcile()

    def on_collection_will_close(self, col: Any) -> None:
        if mw and col is mw.col:
            self._temporarily_closed = True
            self._snooze_undo_steps.clear()
            self._grade_undo_steps.clear()
            self._undone_grades.clear()
            self._stop_ui_activity()

    def on_collection_reopened(self, col: Any) -> None:
        if mw and col is mw.col:
            self._temporarily_closed = False
            self.reconcile()

    def _stop_ui_activity(self) -> None:
        self._pending_expiry_unbury = False
        self._retry_due_at = 0
        self._presentation_uuid = None
        self._presentation_card_id = None
        self._clear_front_layout()
        if self._expiry_qt_timer is not None:
            self._expiry_qt_timer.stop()

    def _ensure_ui_widgets(self) -> None:
        if not mw:
            return
        if self._expiry_qt_timer is None:
            self._expiry_qt_timer = QTimer(mw)
            self._expiry_qt_timer.setSingleShot(True)
            self._expiry_qt_timer.timeout.connect(self._on_snooze_expiry_wakeup)

    # --- Native Undo Synchronization ---

    def _on_native_undo(self, outcome: Any) -> None:
        if not self._can_access_col():
            return
        grade = self._grade_undo_steps.get(outcome.counter)
        if grade is not None and grade[3] == outcome.operation:
            cycle_uuid, revlog_id, _, _ = grade
            try:
                if not mw.col.db.first("SELECT id FROM revlog WHERE id = ?", revlog_id):
                    if self.store.reopen_answered_cycle(cycle_uuid, revlog_id):
                        self._undone_grades[revlog_id] = grade
                self._grade_undo_steps.pop(outcome.counter)
            except Exception:
                logger.exception("Could not restore Snooze grade state after native Undo.")
            return
        tracked = self._snooze_undo_steps.get(outcome.counter)
        if tracked is None:
            return
        cycle_uuid, event_id, label, cid = tracked
        if outcome.operation != label:
            return
        self._snooze_undo_steps.pop(outcome.counter)
        try:
            restored = mw.col.db.first("SELECT queue FROM cards WHERE id = ?", cid)
            if restored is None or restored[0] < 0:
                logger.warning("Native Snooze Undo did not restore card %s.", cid)
                return
        except Exception:
            logger.exception("Could not verify the card after native Snooze Undo.")
            return
        self._pending_history_undos[event_id] = cycle_uuid
        self._flush_history_undos()
        self._arm_next_expiry_wakeup()

    def _flush_history_undos(self) -> None:
        for event_id, cycle_uuid in list(self._pending_history_undos.items()):
            try:
                removed = self.store.undo_latest_snooze(cycle_uuid, expected_event_id=event_id)
            except Exception:
                logger.exception("Could not synchronize native Undo with Snooze history. Will retry.")
                return
            del self._pending_history_undos[event_id]
            if removed and not self._closing:
                tooltip("Snooze undone.")

    def _on_operation_did_execute(self, changes: Any, initiator: Any) -> None:
        if not self._can_access_col() or initiator is self:
            return
        if not (changes.card or changes.study_queues or changes.deck_config):
            return
        try:
            if self._undone_grades:
                native = mw.col.undo_status()
                for rid, grade in list(self._undone_grades.items()):
                    if mw.col.db.first("SELECT id FROM revlog WHERE id = ?", rid):
                        cycle_uuid, _, ease, _ = grade
                        self.store.complete_pending_grade(cycle_uuid, ease, rid, session_uuid=self.session_uuid)
                        self._grade_undo_steps[native.last_step] = grade
                        del self._undone_grades[rid]
                if not native.redo:
                    self._undone_grades.clear()
            # Catch native Unbury, re-suspension or a move while the original
            # state is observable. A later manual bury must not inherit ownership.
            self._owned_buries(self.store.list_native_buries())
        except Exception:
            logger.exception("Could not refresh native Snooze burial ownership.")
        self._retry_due_at = 0
        self._arm_next_expiry_wakeup()

    def _on_day_changed(self) -> None:
        if not self._can_access_col():
            return
        try:
            self._owned_buries(self.store.list_native_buries())
        except Exception:
            logger.exception("Could not refresh Snooze ownership at day rollover.")
        self._retry_due_at = 0
        self._arm_next_expiry_wakeup()

    # --- Reconciliation & Selective Unbury ---

    def reconcile(self) -> dict[str, int] | None:
        if not self._can_access_col():
            return None
        if mw.state == "review" and mw.reviewer.state == "transition":
            tooltip("Wait for the current answer to finish before reconciling.")
            return None
        try:
            self._flush_history_undos()
            self._owned_buries(self.store.list_native_buries())
            results = reconcile_with_collection(self.store, mw.col, session_uuid=self.session_uuid)
        except Exception:
            logger.exception("Could not reconcile Snooze cycles.")
            return None
        self._retry_due_at = 0
        self._arm_next_expiry_wakeup()
        return results

    def _sibling_reviewed_today(
        self, bury: NativeSnoozeBury, day_cutoff: int, deck_policies: dict[int, BuryPolicySnapshot],
    ) -> bool:
        """Approximate native sibling burial from genuine ratings and their home deck."""
        if bury.original_queue not in (0, 2, 3):
            return False
        # Match Anki's rated:1 cutoff arithmetic. Revlog does not store the
        # sibling's pre-answer queue or deck settings at the moment of rating.
        rows = mw.col.db.all(
            "SELECT DISTINCT CASE WHEN c.odid != 0 THEN c.odid ELSE c.did END "
            "FROM cards c JOIN revlog r ON r.cid = c.id "
            "WHERE c.nid = ? AND c.id != ? AND r.id >= ? AND r.id < ? "
            "AND r.ease BETWEEN 1 AND 4 AND r.type IN (0, 1, 2, 3) "
            "AND (? != 3 OR r.type != 1)",
            bury.note_id, bury.card_id, max(bury.snoozed_at_ts, (day_cutoff - 86400) * 1000),
            day_cutoff * 1000, bury.original_queue,
        )
        for (deck_id,) in rows:
            if deck_id not in deck_policies:
                config = mw.col.decks.config_dict_for_deck_id(deck_id)
                deck_policies[deck_id] = extract_bury_policy_from_deck_config(config)
            policy = deck_policies[deck_id]
            if {0: policy.bury_new, 2: policy.bury_reviews, 3: policy.bury_interday_learning}[bury.original_queue]:
                return True
        return False

    def _owned_buries(self, claims: list[NativeSnoozeBury]) -> list[NativeSnoozeBury]:
        if not claims:
            return []
        today = mw.col.sched.today
        current: dict[int, tuple[int, ...]] = {}
        card_ids = [claim.card_id for claim in claims if claim.scheduler_day == today]
        for i in range(0, len(card_ids), 400):
            chunk = card_ids[i : i + 400]
            ph = ",".join("?" * len(chunk))
            for row in mw.col.db.all(
                f"SELECT id, {_BURY_FIELDS} FROM cards WHERE id IN ({ph}) AND queue = ? AND odid = 0",
                *chunk, MANUALLY_BURIED_QUEUE,
            ):
                current[row[0]] = tuple(row[1:])
        owned = []
        stale = []
        for claim in claims:
            if current.get(claim.card_id) == claim.fingerprint:
                owned.append(claim)
            else:
                stale.append(claim.event_id)
        self.store.forget_native_buries(stale)
        return owned

    def _unbury(self, claims: list[NativeSnoozeBury]) -> tuple[int, Any]:
        if not claims:
            return 0, None
        result = mw.col.sched.unbury_cards([claim.card_id for claim in claims])
        # A native Unbury undo may re-bury these cards. It relinquishes
        # automatic-release ownership, so expiry will not fight that Undo.
        try:
            self.store.forget_native_buries([claim.event_id for claim in claims])
        except Exception:
            logger.exception("Could not finalize native Snooze release.")
        return len(claims), result

    def _unbury_due_snoozes(self) -> tuple[int, Any]:
        claims = self._owned_buries(self.store.list_native_buries(due_by=now_utc_ms()))
        self._retry_due_at = 0
        if not claims:
            return 0, None
        # Native unbury is undoable, and any new operation would clear Redo.
        # Defer background releases until the outstanding Redo is resolved.
        if mw.col.undo_status().redo:
            self._retry_due_at = now_utc_ms() + 60_000
            return 0, None
        cutoff = mw.col.sched.day_cutoff
        deck_policies: dict[int, BuryPolicySnapshot] = {}
        eligible = [
            claim for claim in claims if not self._sibling_reviewed_today(claim, cutoff, deck_policies)
        ]
        if len(eligible) < len(claims):
            self._retry_due_at = cutoff * 1000
        return self._unbury(eligible)

    # --- Session & Policy Helpers ---

    def _ensure_session(self) -> str | None:
        if not self.store or not mw or not mw.col:
            return None
        if self.session_uuid is None:
            deck_id = int(mw.col.decks.selected())
            self.session_uuid = self.store.start_session(study_deck_id=deck_id)
        return self.session_uuid

    def _end_current_session(self, outcome: str = "normal") -> None:
        if self.store and self.session_uuid:
            self.store.end_session(self.session_uuid, outcome=outcome)
            self.session_uuid = None

    def get_global_policy(self) -> tuple[PresetPolicy, int]:
        if not self.store:
            return PresetPolicy(), 1
        return self.store.get_preset_policy(GLOBAL_POLICY_ID)

    def save_global_policy(self, policy: PresetPolicy) -> int:
        if not self.store:
            return 1
        return self.store.save_preset_policy(GLOBAL_POLICY_ID, policy)

    def update_snooze_shortcut(self, key_seq: str) -> bool:
        if key_seq == self.config.get("shortcut_manual_snooze", "w"):
            return True
        updated = dict(self.config, shortcut_manual_snooze=key_seq)
        try:
            mw.addonManager.writeConfig(self.addon_module_name, updated)
        except Exception:
            logger.exception("Could not save the Snooze shortcut.")
            return False
        self.config = updated
        if mw.state == "review":
            try:
                shortcuts = list(mw.reviewer._shortcutKeys())
                mw.clearStateShortcuts()
                mw.setStateShortcuts(shortcuts)
            except Exception:
                logger.exception("Could not rebuild the reviewer shortcuts.")
                return False
        return True

    # --- Reviewer Lifecycle ---

    def on_show_question(self, card: Any) -> None:
        self._presentation_uuid = str(uuid.uuid4())
        self._presentation_card_id = int(card.id)
        self._presentation_action_locked = False

        if not self._can_access_col():
            self._clear_front_layout()
            return
        try:
            self._ensure_session()
            active_cycle = self.store.get_active_cycle(int(card.id))
            if active_cycle is not None and active_cycle.resumption_ts is None:
                self.store.mark_resumption(active_cycle.cycle_uuid)
        except Exception:
            self._clear_front_layout()
            logger.exception("Could not initialize the Snooze presentation.")
            return
        if active_cycle is not None:
            tooltip(f"Snoozed earlier ×{active_cycle.snooze_count}")

        self._update_front_snooze_button(card, self.get_global_policy()[0], active_cycle)

    def _update_front_snooze_button(self, card: Any, policy: PresetPolicy, active_cycle: ActiveCycle | None) -> None:
        """Inject or remove the front-side Snooze button left of Show Answer, equal width, centered as a pair."""
        if not mw or not hasattr(mw, "reviewer") or not hasattr(mw.reviewer, "bottom"):
            return
        elig = check_snooze_eligibility(
            policy=policy,
            active_cycle=active_cycle,
            card_type=int(card.type),
            card_queue=int(card.queue),
            is_filtered=int(getattr(card, "odid", 0)) != 0,
            trigger_type="manual",
        )
        command = json.dumps(f"{SNOOZE_PYCMD}:{self._presentation_uuid}")
        title = json.dumps(f'Defer card ({self.config.get("shortcut_manual_snooze", "w")})')
        enabled = json.dumps(elig.allowed)
        js = f"""
        (() => {{
            const previous = window.drsFrontLayout;
            if (previous) previous();
            if (!{enabled}) return;

            let answer, button, group, counts, saved;
            function restore() {{
                if (!answer) return;
                Object.assign(answer.style, saved.answer);
                if (counts) counts.style.left = saved.left;
                if (group.contains(answer) && group.parentElement) group.replaceWith(answer);
                group.remove();
                answer = undefined;
            }}
            function render() {{
                const current = document.getElementById('ansbut');
                if (current !== answer) {{
                    restore();
                    if (!current || !current.parentElement) return;
                    answer = current;
                    counts = answer.querySelector('.stattxt');
                    saved = {{
                        answer: {{
                            width: answer.style.width,
                            minWidth: answer.style.minWidth,
                            boxSizing: answer.style.boxSizing,
                        }},
                        left: counts && counts.style.left,
                    }};
                    button = document.createElement('button');
                    button.id = 'drs-snooze-btn';
                    button.type = 'button';
                    button.textContent = 'Snooze';
                    button.title = {title};
                    button.onclick = () => pycmd({command});
                    button.style.boxSizing = 'border-box';
                    group = document.createElement('span');
                    group.style.cssText = 'display:inline-flex;gap:10px;position:relative;white-space:nowrap';
                    answer.before(group);
                    group.append(button, answer);
                }}
                if (!answer) return;
                answer.style.width = saved.answer.width;
                answer.style.minWidth = saved.answer.minWidth;
                const width = Math.max(112, Math.ceil(answer.getBoundingClientRect().width));
                answer.style.boxSizing = 'border-box';
                answer.style.width = button.style.width = width + 'px';
                group.style.left = '0';
                const rect = group.getBoundingClientRect();
                group.style.left = (window.innerWidth / 2 - (rect.left + rect.right) / 2) + 'px';
                if (counts) {{
                    const a = answer.getBoundingClientRect();
                    const b = button.getBoundingClientRect();
                    counts.style.left = (50 + 50 * (b.left - a.left) / (a.width || 1)) + '%';
                }}
            }}
            const observer = new MutationObserver(render);
            observer.observe(document.body, {{childList: true, subtree: true}});
            window.addEventListener('resize', render);
            window.drsFrontLayout = () => {{
                observer.disconnect();
                window.removeEventListener('resize', render);
                restore();
                delete window.drsFrontLayout;
            }};
            render();
        }})();
        """
        mw.reviewer.bottom.web.eval(js)

    def _clear_front_layout(self) -> None:
        if mw and hasattr(mw, "reviewer"):
            mw.reviewer.bottom.web.eval("if (window.drsFrontLayout) window.drsFrontLayout();")

    def on_show_answer(self, _card: Any) -> None:
        self._clear_front_layout()

    def refresh_current_front(self) -> None:
        """Re-evaluate front button immediately after policy changes in the Tools dialog."""
        if not self._can_access_col() or mw.state != "review" or mw.reviewer.state != "question":
            return
        card = getattr(mw.reviewer, "card", None)
        if card is None:
            return
        policy, _ver = self.get_global_policy()
        active_cycle = self.store.get_active_cycle(int(card.id))
        self._update_front_snooze_button(card, policy, active_cycle)

    def on_will_init_answer_buttons(
        self, buttons_tuple: tuple[tuple[int, str], ...], reviewer: Any, card: Any,
    ) -> tuple[tuple[int, str], ...]:
        if not self.store or not card:
            return buttons_tuple
        try:
            active_cycle = self.store.get_active_cycle(int(card.id))
        except Exception:
            logger.exception("Could not read Snooze grade restriction.")
            return buttons_tuple
        if active_cycle is None or not active_cycle.restrict_grades:
            return buttons_tuple
        filtered = tuple((ease, label) for ease, label in buttons_tuple if ease in (1, 2))
        return filtered if filtered else buttons_tuple

    def on_will_answer_card(
        self, ease_tuple: tuple[bool, int], reviewer: Any, card: Any,
    ) -> tuple[bool, int]:
        proceed, ease = ease_tuple
        if not proceed or not self.store or not card:
            return ease_tuple
        try:
            active_cycle = self.store.get_active_cycle(int(card.id))
        except Exception:
            logger.exception("Could not check Snooze grade rules.")
            return ease_tuple
        if active_cycle is None:
            return ease_tuple
        if active_cycle.restrict_grades and ease not in (1, 2):
            tooltip("Snoozed card: only Again (1) or Hard (2) allowed.")
            return (False, ease)
        try:
            self.store.create_pending_grade(
                active_cycle.cycle_uuid, active_cycle.baseline_revlog_id, int(ease),
            )
        except Exception:
            logger.exception("Could not record pending Snooze grade.")
        return ease_tuple

    def on_did_answer_card(self, reviewer: Any, card: Any, ease: int) -> None:
        if not self._can_access_col() or not card:
            return
        cid = int(card.id)
        try:
            active_cycle = self.store.get_active_cycle(cid)
        except Exception:
            logger.exception("Could not finalize Snooze grade.")
            active_cycle = None
        if active_cycle is not None:
            try:
                row = mw.col.db.first(
                    "SELECT id FROM revlog WHERE cid = ? AND id > ? AND type IN (0, 1, 2, 3) ORDER BY id DESC LIMIT 1",
                    cid, active_cycle.baseline_revlog_id or 0,
                )
                revlog_id = int(row[0]) if row else None
                self.store.complete_pending_grade(
                    cycle_uuid=active_cycle.cycle_uuid,
                    final_grade=int(ease),
                    revlog_id=revlog_id,
                    session_uuid=self.session_uuid,
                )
                if revlog_id is not None:
                    native = mw.col.undo_status()
                    if native.undo:
                        self._grade_undo_steps[native.last_step] = (
                            active_cycle.cycle_uuid, revlog_id, int(ease), native.undo,
                        )
                        while len(self._grade_undo_steps) > 128:
                            del self._grade_undo_steps[next(iter(self._grade_undo_steps))]
            except Exception:
                logger.exception("Could not finalize the Snooze grade receipt.")
        # Unbury any snoozes whose timer expired while this card was on screen.
        if self._pending_expiry_unbury:
            self._process_expiry(initiator=reviewer)

    def on_reviewer_will_end(self) -> None:
        self._presentation_uuid = None
        self._presentation_card_id = None
        self._clear_front_layout()
        if self._pending_expiry_unbury:
            self._process_expiry(initiator=mw.reviewer)
        try:
            self._end_current_session("normal")
        except Exception:
            self.session_uuid = None
            logger.exception("Could not finalize the Snooze session.")

    # --- Deck Overview ("Review Snoozed Cards Now") Prompt ---

    def _buried_snoozes_for_deck(self, deck_id: int) -> list[NativeSnoozeBury]:
        if not self._can_access_col():
            return []
        scope = self._selected_deck_tree(deck_id)
        return self._owned_buries([claim for claim in self.store.list_native_buries() if claim.deck_id in scope])

    def _inject_overview_snooze_prompt(self) -> None:
        if not mw or not mw.col or not hasattr(mw, "overview") or not hasattr(mw.overview, "web"):
            return
        if mw.state != "overview":
            return
        try:
            did = int(mw.col.decks.selected())
            count = len(self._buried_snoozes_for_deck(did))
        except Exception:
            return
        if count <= 0:
            mw.overview.web.eval("var el = document.getElementById('drs-overview-box'); if (el) el.remove();")
            return
        noun = "card" if count == 1 else "cards"
        js = f"""
        (function() {{
            function renderSnoozePrompt() {{
                var old = document.getElementById('drs-overview-box');
                if (old) old.remove();
                var box = document.createElement('div');
                box.id = 'drs-overview-box';
                box.style.margin = '18px auto 6px auto';
                box.style.textAlign = 'center';
                box.style.display = 'flex';
                box.style.flexDirection = 'column';
                box.style.alignItems = 'center';
                box.style.gap = '8px';

                var msg = document.createElement('div');
                msg.textContent = 'You have {count} snoozed {noun} in this deck.';
                msg.style.opacity = '0.82';
                msg.style.fontSize = '0.92em';

                var btn = document.createElement('button');
                btn.id = 'drs-overview-resolve-btn';
                btn.type = 'button';
                btn.textContent = 'Review Snoozed Cards Now ({count})';
                btn.onclick = function() {{ pycmd('{RESOLVE_NOW_PYCMD}'); }};

                box.appendChild(msg);
                box.appendChild(btn);
                document.body.appendChild(box);
            }}
            renderSnoozePrompt();
        }})();
        """
        mw.overview.web.eval(js)

    def on_overview_did_refresh(self, overview: Any) -> None:
        self._inject_overview_snooze_prompt()

    def _on_overview_loaded(self, ok: bool) -> None:
        if ok:
            self._inject_overview_snooze_prompt()

    def on_js_message(self, handled: tuple[bool, Any], message: str, context: Any) -> tuple[bool, Any]:
        if handled[0]:
            return handled
        if message.startswith(f"{SNOOZE_PYCMD}:"):
            if (getattr(context, "reviewer", None) is mw.reviewer
                    and message == f"{SNOOZE_PYCMD}:{self._presentation_uuid}"):
                self.trigger_snooze()
            return (True, None)
        if message == RESOLVE_NOW_PYCMD:
            if mw.state == "overview" and context is mw.overview:
                self.start_resolve_now_pass()
            return (True, None)
        return handled

    # --- Shortcuts ---

    def on_shortcuts_will_change(self, state: Any, state_shortcuts: list[tuple[str, Any]]) -> None:
        if str(state) != "review":
            return
        key = str(self.config.get("shortcut_manual_snooze", "w")).strip()
        if key:
            state_shortcuts.append((key, self.trigger_snooze))

    # --- Expiry Wakeup Timer ---

    def _arm_next_expiry_wakeup(self) -> None:
        if not self._can_access_col() or self._expiry_qt_timer is None:
            return
        now = now_utc_ms()
        try:
            next_expiry = self.store.next_native_expiry()
            if next_expiry is None and not self._pending_history_undos:
                self._expiry_qt_timer.stop()
                return
            if next_expiry is None:
                wake_at = now + 1000
            elif next_expiry <= now and self._retry_due_at > now:
                future = self.store.next_native_expiry(after=now)
                wake_at = min(future, self._retry_due_at) if future is not None else self._retry_due_at
            else:
                wake_at = next_expiry
            if self._pending_history_undos:
                wake_at = min(wake_at, now + 1000)
            self._expiry_qt_timer.start(max(100, min(3_600_000, wake_at - now)))
        except Exception:
            logger.exception("Could not arm the Snooze expiry timer.")
            self._expiry_qt_timer.start(1000)

    def _process_expiry(self, initiator: Any = None) -> None:
        if not self._can_access_col():
            return
        if getattr(mw, "_background_op_count", 0):
            self._expiry_qt_timer.start(500)
            return
        self._pending_expiry_unbury = False
        try:
            _, changes = self._unbury_due_snoozes()
            if changes is not None:
                on_op_finished(mw, changes, initiator or self)
        except Exception:
            self._retry_due_at = now_utc_ms() + 1000
            logger.exception("Could not release due snoozes. Will retry.")
        self._arm_next_expiry_wakeup()

    def _on_snooze_expiry_wakeup(self) -> None:
        if not self._can_access_col():
            return
        self._flush_history_undos()
        if getattr(mw, "_background_op_count", 0):
            self._expiry_qt_timer.start(500)
            return
        if mw.state == "review":
            # Release between cards. Re-arm at the next answer or reviewer exit.
            self._pending_expiry_unbury = True
            if self._pending_history_undos:
                self._expiry_qt_timer.start(1000)
            return
        self._process_expiry()

    # --- Core Commands: Snooze, Cancel, Review Snoozed Cards Now ---

    def trigger_snooze(self, trigger_type: str = "manual") -> bool:
        if trigger_type != "manual":
            return False
        if self._presentation_action_locked or getattr(mw, "_background_op_count", 0):
            return False
        if not self._can_access_col():
            return False
        if mw.state != "review" or getattr(mw.reviewer, "state", "") != "question":
            return False
        card = getattr(mw.reviewer, "card", None)
        if card is None or int(card.id) != self._presentation_card_id:
            return False

        self._flush_history_undos()
        if self._pending_history_undos:
            tooltip("Wait for Snooze Undo to finish updating its local history.")
            return False
        if self._pending_expiry_unbury:
            self._process_expiry(initiator=mw.reviewer)
        try:
            policy, policy_ver = self.get_global_policy()
            active_cycle = self.store.get_active_cycle(int(card.id))
            elig = check_snooze_eligibility(
                policy=policy,
                active_cycle=active_cycle,
                card_type=int(card.type),
                card_queue=int(card.queue),
                is_filtered=int(getattr(card, "odid", 0)) != 0,
                trigger_type="manual",
            )
            if not elig.allowed:
                tooltip(f"Cannot snooze: {elig.reason}")
                return False

            now_ms = now_utc_ms()
            resume_ms = now_ms + (policy.deferral_delay_secs * 1000)
            session_uuid = self._ensure_session() or ""

            cid = int(card.id)
            recent = mw.col.db.all(
                "SELECT id, ease, ivl FROM revlog WHERE cid = ? AND type IN (0, 1, 2, 3) ORDER BY id DESC LIMIT 10",
                cid,
            )
            baseline_rid = int(recent[0][0]) if recent else None
            history_hash = compute_history_hash([(int(r[0]), int(r[1]), int(r[2])) for r in recent])
            card_hash = compute_card_hash(
                int(card.type), int(card.queue), int(card.did), int(card.odid), int(card.reps), int(card.due),
            )

            deck_cfg = mw.col.decks.config_dict_for_deck_id(int(card.did))
            preset_id = int(deck_cfg.get("id", 1)) if isinstance(deck_cfg, dict) else 1
            bury_policy = extract_bury_policy_from_deck_config(deck_cfg)

            current = mw.col.db.first(f"SELECT {_BURY_FIELDS} FROM cards WHERE id = ?", cid)
            if current is None or tuple(current[:5]) != (
                int(card.queue), int(card.nid), int(card.did), 0, int(card.type),
            ) or tuple(current[5:]) != (int(card.mod), int(card.reps), int(card.due), int(card.ivl)):
                tooltip("The card changed. Refresh the question before snoozing.")
                return False
            day = mw.col.sched.today
            self._presentation_action_locked = True
            cycle_uuid, event_id = self.store.record_snooze(
                session_uuid=session_uuid,
                presentation_uuid=self._presentation_uuid or str(uuid.uuid4()),
                card_id=cid,
                note_id=int(card.nid),
                card_type=int(card.type),
                card_queue=int(card.queue),
                deck_id=int(card.did),
                original_deck_id=int(card.odid),
                preset_id=preset_id,
                baseline_revlog_id=baseline_rid,
                history_hash=history_hash,
                baseline_card_hash=card_hash,
                mod_at_snooze=int(card.mod),
                reps_at_snooze=int(card.reps),
                due_at_snooze=int(card.due),
                trigger_type="manual",
                snoozed_at_ts=now_ms,
                scheduled_resume_ts=resume_ms,
                front_elapsed_ms=0,
                timeout_ms_if_auto=None,
                policy_version=policy_ver,
                restrict_grades_for_event=policy.restrict_grades_manual,
                bury_policy=bury_policy,
                pause_totals=None,
            )
        except Exception as exc:
            self._presentation_action_locked = False
            logger.exception("Failed to record snooze: %s", exc)
            tooltip(f"Snooze failed (card kept on screen): {exc}")
            return False

        try:
            result = mw.col.sched.bury_cards([cid], manual=True)
            if result.count != 1:
                raise RuntimeError("Native bury did not change the card.")
        except Exception:
            logger.exception("Could not bury the snoozed card.")
            try:
                self.store.undo_latest_snooze(cycle_uuid, expected_event_id=event_id)
            except Exception:
                logger.exception("Could not roll back the unsuccessful Snooze.")
            self._presentation_action_locked = False
            tooltip("Could not bury the card. Review stayed on this question.")
            return False

        try:
            native = mw.col.undo_status()
            if native.undo:
                self._snooze_undo_steps[native.last_step] = (cycle_uuid, event_id, native.undo, cid)
                # Anki bounds its native undo stack. Keep enough matches for older entries.
                while len(self._snooze_undo_steps) > 128:
                    del self._snooze_undo_steps[next(iter(self._snooze_undo_steps))]
            buried = mw.col.db.first(f"SELECT {_BURY_FIELDS} FROM cards WHERE id = ?", cid)
            if buried is not None and buried[0] == MANUALLY_BURIED_QUEUE:
                self.store.record_native_bury(event_id, day, tuple(buried))
        except Exception:
            logger.exception("Could not record native Snooze ownership for timer release.")
        try:
            on_op_finished(mw, result, mw.reviewer)
        except Exception:
            logger.exception("Could not notify Anki of the native Snooze change.")

        secs = policy.deferral_delay_secs
        if secs >= 3600 and secs % 3600 == 0:
            label = f"{secs // 3600}h"
        elif secs >= 3600:
            label = f"{secs // 3600}h {(secs % 3600) // 60}m"
        elif secs >= 60 and secs % 60 == 0:
            label = f"{secs // 60}m"
        elif secs >= 60:
            label = f"{secs // 60}m {secs % 60}s"
        else:
            label = f"{secs}s"
        tooltip(f"Snoozed for {label}")

        self._arm_next_expiry_wakeup()
        mw.reviewer.nextCard()
        return True

    def undo_latest_snooze(self) -> bool:
        if not self._can_access_col() or getattr(mw, "_background_op_count", 0):
            return False
        if mw.state == "review" and mw.reviewer.state == "transition":
            return False
        try:
            status = mw.col.undo_status()
            tracked = self._snooze_undo_steps.get(status.last_step)
            if tracked is None or tracked[2] != status.undo:
                tooltip("Snooze is not the next confirmed native Undo. Use Edit → Undo for Anki's latest action.")
                return False
            if self.store.get_active_cycle_by_uuid(tracked[0]) is None:
                tooltip("No active snooze to undo.")
                return False
            # Let Anki run the background operation, publish the exact Undo
            # receipt and refresh the UI (including the fork's Undo handling).
            mw.undo()
            return True
        except Exception:
            logger.exception("Could not request native Snooze Undo.")
            tooltip("Could not undo Snooze.")
            return False

    def cancel_snoozes(self, cycle_uuids: list[str]) -> int:
        if not self._can_access_col() or getattr(mw, "_background_op_count", 0):
            return 0
        if mw.state == "review" and mw.reviewer.state == "transition":
            return 0
        selected = set(cycle_uuids)
        try:
            claims = self._owned_buries([
                claim for claim in self.store.list_native_buries() if claim.cycle_uuid in selected
            ])
            _, changes = self._unbury(claims)
        except Exception:
            logger.exception("Could not release selected snoozes.")
            tooltip("Could not release the snoozed cards. Try again.")
            return 0
        count = 0
        try:
            count = self.store.cancel_cycles(cycle_uuids, session_uuid=self.session_uuid)
        except Exception:
            logger.exception("Could not cancel selected snoozes.")
            tooltip("The cards were released. Try again to close their Snooze records.")
        if changes is not None:
            on_op_finished(mw, changes, self)
        self._arm_next_expiry_wakeup()
        return count

    def start_resolve_now_pass(self, deck_id: int | None = None) -> int:
        """Selectively unbury only snoozed cards in deck scope and enter review."""
        if not self._can_access_col() or getattr(mw, "_background_op_count", 0):
            return 0
        if mw.state not in ("deckBrowser", "overview", "review"):
            return 0
        if mw.state == "review" and mw.reviewer.state == "transition":
            return 0
        target_did = int(deck_id) if deck_id is not None else int(mw.col.decks.selected())
        try:
            claims = self._owned_buries(self.store.list_native_buries())
            scope = self._selected_deck_tree(target_did)
            scoped = [claim for claim in claims if claim.deck_id in scope]
            if not scoped and claims and deck_id is None and mw.state == "deckBrowser":
                target_did = claims[0].deck_id
                scope = self._selected_deck_tree(target_did)
                scoped = [claim for claim in claims if claim.deck_id in scope]
            if not scoped:
                tooltip("No buried snoozed cards in the selected deck.")
                return 0
            unburied, changes = self._unbury(scoped)
            if target_did != int(mw.col.decks.selected()):
                mw.col.decks.select(target_did)
        except Exception:
            logger.exception("Could not start Review Snoozed Cards Now.")
            tooltip("Could not release the snoozed cards. Try again.")
            return 0
        try:
            self.store.log_lifecycle(
                "resolve_pass_started",
                session_uuid=self.session_uuid,
                reason=f"deck={target_did},count={unburied}",
            )
        except Exception:
            logger.exception("Could not record the Snooze release diagnostics.")
        on_op_finished(mw, changes, mw.reviewer)
        self._arm_next_expiry_wakeup()
        if mw.state != "review":
            mw.moveToState("review")
        else:
            mw.reviewer.nextCard()
        return unburied
