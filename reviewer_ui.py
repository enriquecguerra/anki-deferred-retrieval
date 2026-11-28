from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import Any

from anki.utils import version_with_build
from aqt import gui_hooks, mw
from aqt.qt import QTimer
from aqt.utils import tooltip

from .engine import (
    check_snooze_eligibility,
    compute_card_hash,
    compute_history_hash,
    extract_bury_policy_from_deck_config,
    next_expiry_ms,
    reconcile_with_collection,
)
from .models import BuryPolicySnapshot, PresetPolicy
from .parking import QueueParking
from .storage import ActiveCycle, SnoozeStore, now_utc_ms

logger = logging.getLogger("deferred_retrieval_snooze")

SNOOZE_PYCMD = "deferred_retrieval_snooze:defer"
RESOLVE_NOW_PYCMD = "deferred_retrieval_snooze:resolve_now"
GLOBAL_POLICY_ID = 0
MANUALLY_BURIED_QUEUE = -3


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

        # Native Undo tracking: (cycle_uuid, event_id, card_id, baseline_revlog_id)
        self._last_snooze_undo: tuple[str, str, int, int | None] | None = None
        self._ignoring_own_op: bool = False

        # Timer & lifecycle state
        self._expiry_qt_timer: QTimer | None = None
        self._pending_expiry_unbury: bool = False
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
        gui_hooks.operation_did_execute.append(self._on_operation_did_execute)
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
        self._last_snooze_undo = None
        self._pending_expiry_unbury = False
        profile_dir = Path(mw.pm.profileFolder())
        db_path = profile_dir / "snooze_log.sqlite"
        try:
            self.store = SnoozeStore(db_path=db_path, native_profile_id=str(profile_dir), app_build=version_with_build())
            self.store.recover_open_sessions()
            # One-time safe cleanup if upgrading from an older parking-journal build.
            legacy_parks = self.store.parking_records()
            if legacy_parks:
                QueueParking(self.store, mw.col.db).release_many(legacy_parks)
            self.reconcile()
            self._unbury_due_snoozes()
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
            self._unbury_due_snoozes()
            self._arm_next_expiry_wakeup()

    def on_collection_will_close(self, col: Any) -> None:
        if mw and col is mw.col:
            self._temporarily_closed = True
            self._stop_ui_activity()

    def on_collection_reopened(self, col: Any) -> None:
        if mw and col is mw.col:
            self._temporarily_closed = False
            self.reconcile()
            self._unbury_due_snoozes()
            self._arm_next_expiry_wakeup()

    def _stop_ui_activity(self) -> None:
        self._last_snooze_undo = None
        self._pending_expiry_unbury = False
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

    def _on_operation_did_execute(self, changes: Any, _initiator: Any) -> None:
        if self._ignoring_own_op or self._last_snooze_undo is None or not self._can_access_col():
            return
        if not mw.col.op_made_changes(changes):
            return
        cycle_uuid, event_id, cid, baseline_rid = self._last_snooze_undo
        self._last_snooze_undo = None
        try:
            undo_status = mw.col.undo_status()
            if not getattr(undo_status, "redo", ""):
                return
            row = mw.col.db.first("SELECT queue FROM cards WHERE id = ?", cid)
            if row is None or int(row[0]) == MANUALLY_BURIED_QUEUE:
                return
            # Ensure the card wasn't graded; if it's unburied via Undo, erase the snooze from local history.
            base = baseline_rid or 0
            newer = mw.col.db.first(
                "SELECT id FROM revlog WHERE cid = ? AND id > ? AND type IN (0, 1, 2, 3) LIMIT 1",
                cid,
                base,
            )
            if newer is not None:
                return
            if self.store.undo_latest_snooze(cycle_uuid, expected_event_id=event_id):
                self._arm_next_expiry_wakeup()
                tooltip("Snooze undone.")
        except Exception:
            logger.exception("Could not synchronize native Undo with Snooze history.")

    # --- Reconciliation & Selective Unbury ---

    def reconcile(self) -> dict[str, int] | None:
        if not self._can_access_col():
            return None
        if mw.state == "review" and mw.reviewer.state == "transition":
            tooltip("Wait for the current answer to finish before reconciling.")
            return None
        try:
            results = reconcile_with_collection(self.store, mw.col, session_uuid=self.session_uuid)
        except Exception:
            logger.exception("Could not reconcile Snooze cycles.")
            return None
        self._arm_next_expiry_wakeup()
        return results

    def _sibling_reviewed_today(
        self, note_id: int, card_id: int, card_type: int, bury_policy: BuryPolicySnapshot,
    ) -> bool:
        """Respect Anki's native bury-siblings rule if a sibling was reviewed today."""
        should_bury = (
            (card_type == 0 and bury_policy.bury_new)
            or (card_type == 2 and bury_policy.bury_reviews)
            or (card_type == 3 and bury_policy.bury_interday_learning)
        )
        if not should_bury:
            return False
        try:
            day_start_ms = (int(mw.col.sched.day_cutoff) - 86400) * 1000
            row = mw.col.db.first(
                "SELECT 1 FROM revlog r JOIN cards c ON c.id = r.cid "
                "WHERE c.nid = ? AND c.id != ? AND r.id >= ? AND r.type IN (0, 1, 2, 3) LIMIT 1",
                note_id,
                card_id,
                day_start_ms,
            )
            return row is not None
        except Exception:
            return False

    def _buried_card_ids(self, card_ids: list[int]) -> set[int]:
        if not card_ids or not self._can_access_col():
            return set()
        buried: set[int] = set()
        for i in range(0, len(card_ids), 400):
            chunk = card_ids[i : i + 400]
            ph = ",".join("?" * len(chunk))
            for row in mw.col.db.all(
                f"SELECT id FROM cards WHERE id IN ({ph}) AND queue = ? AND odid = 0",
                *chunk,
                MANUALLY_BURIED_QUEUE,
            ):
                buried.add(int(row[0]))
        return buried

    def _unbury_cards_safely(self, card_ids: list[int]) -> int:
        if not card_ids or not self._can_access_col():
            return 0
        target_ids = sorted(self._buried_card_ids(card_ids))
        if not target_ids:
            return 0
        self._ignoring_own_op = True
        try:
            mw.col.sched.unbury_cards(target_ids)
            return len(target_ids)
        except Exception:
            logger.exception("Could not unbury snoozed cards %s", target_ids)
            return 0
        finally:
            self._ignoring_own_op = False

    def _unbury_due_snoozes(self) -> int:
        """Selectively unbury active snoozed cards whose deferral timer has elapsed."""
        if not self._can_access_col():
            return 0
        self._pending_expiry_unbury = False
        now = now_utc_ms()
        active = self.store.list_active_cycles()
        expired = [c for c in active if c.scheduled_resume_ts <= now]
        if not expired:
            return 0
        buried = self._buried_card_ids([c.card_id for c in expired])
        to_unbury = [
            c.card_id for c in expired
            if c.card_id in buried
            and not self._sibling_reviewed_today(
                c.note_id, c.card_id, c.card_type_at_snooze, c.bury_policy,
            )
        ]
        return self._unbury_cards_safely(to_unbury)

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

        policy, _ver = self.get_global_policy()
        self._arm_next_expiry_wakeup()
        self._update_front_snooze_button(card, policy, active_cycle)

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
            in_resolve_pass=False,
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
            baseline_rid = active_cycle.baseline_revlog_id or 0
            row = mw.col.db.first(
                "SELECT id FROM revlog WHERE cid = ? AND id > ? AND type IN (0, 1, 2, 3) ORDER BY id DESC LIMIT 1",
                cid,
                baseline_rid,
            )
            revlog_id = int(row[0]) if row else None
            try:
                self.store.complete_pending_grade(
                    cycle_uuid=active_cycle.cycle_uuid,
                    final_grade=int(ease),
                    revlog_id=revlog_id,
                    session_uuid=self.session_uuid,
                )
            except Exception:
                logger.exception("Could not finalize the Snooze grade receipt.")
        # Unbury any snoozes whose timer expired while this card was on screen.
        if self._pending_expiry_unbury:
            self._unbury_due_snoozes()
            self._arm_next_expiry_wakeup()

    def on_reviewer_will_end(self) -> None:
        self._presentation_uuid = None
        self._presentation_card_id = None
        self._clear_front_layout()
        if self._pending_expiry_unbury:
            self._unbury_due_snoozes()
            self._arm_next_expiry_wakeup()
        try:
            self._end_current_session("normal")
        except Exception:
            self.session_uuid = None
            logger.exception("Could not finalize the Snooze session.")

    # --- Deck Overview ("Review Snoozed Cards Now") Prompt ---

    def _buried_snoozed_ids_for_deck(self, deck_id: int) -> list[int]:
        if not self._can_access_col():
            return []
        allowed_dids = self._selected_deck_tree(deck_id)
        active = self.store.list_active_cycles()
        scoped = [c.card_id for c in active if int(c.deck_id) in allowed_dids]
        if not scoped:
            return []
        return sorted(self._buried_card_ids(scoped))

    def _inject_overview_snooze_prompt(self) -> None:
        if not mw or not mw.col or not hasattr(mw, "overview") or not hasattr(mw.overview, "web"):
            return
        if mw.state != "overview":
            return
        try:
            did = int(mw.col.decks.selected())
            count = len(self._buried_snoozed_ids_for_deck(did))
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
        if self._unbury_due_snoozes() > 0:
            self._arm_next_expiry_wakeup()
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
        if not self._can_access_col() or not self._expiry_qt_timer:
            return
        active = self.store.list_active_cycles()
        buried = self._buried_card_ids([c.card_id for c in active])
        buried_cycles = [c for c in active if c.card_id in buried]
        nxt = next_expiry_ms(buried_cycles, now_utc_ms())
        if nxt is None:
            self._expiry_qt_timer.stop()
            return
        delay_ms = max(250, min(60 * 60 * 1000, nxt - now_utc_ms() + 100))
        self._expiry_qt_timer.start(delay_ms)

    def _on_snooze_expiry_wakeup(self) -> None:
        if not self._can_access_col():
            return
        if mw.state == "review":
            # Defer unburying until current card finishes so we never interrupt the card on screen.
            self._pending_expiry_unbury = True
            return
        unburied = self._unbury_due_snoozes()
        self._arm_next_expiry_wakeup()
        if unburied > 0:
            if mw.state == "overview":
                mw.overview.refresh()
            elif mw.state == "deckBrowser":
                mw.deckBrowser.refresh()

    # --- Core Commands: Snooze, Cancel, Review Snoozed Cards Now ---

    def trigger_snooze(self, trigger_type: str = "manual") -> bool:
        if trigger_type != "manual":
            return False
        if self._presentation_action_locked:
            return False
        if not self._can_access_col():
            return False
        if mw.state != "review" or getattr(mw.reviewer, "state", "") != "question":
            return False
        card = getattr(mw.reviewer, "card", None)
        if card is None or int(card.id) != self._presentation_card_id:
            return False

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
                in_resolve_pass=False,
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

        self._ignoring_own_op = True
        try:
            mw.col.sched.bury_cards([cid], manual=True)
        except Exception:
            logger.exception("Could not bury the snoozed card.")
            try:
                self.store.undo_latest_snooze(cycle_uuid, expected_event_id=event_id)
            except Exception:
                logger.exception("Could not roll back the unsuccessful Snooze.")
            self._presentation_action_locked = False
            tooltip("Could not bury the card. Review stayed on this question.")
            return False
        finally:
            self._ignoring_own_op = False

        self._last_snooze_undo = (cycle_uuid, event_id, cid, baseline_rid)
        mw.update_undo_actions()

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
        if not self._can_access_col() or self._last_snooze_undo is None:
            tooltip("No recent snooze to undo.")
            return False
        if mw.state == "review" and mw.reviewer.state == "transition":
            return False
        cycle_uuid, event_id, cid, _base = self._last_snooze_undo
        self._ignoring_own_op = True
        try:
            mw.col.undo()
            self.store.undo_latest_snooze(cycle_uuid, expected_event_id=event_id)
            self._last_snooze_undo = None
            self._arm_next_expiry_wakeup()
            mw.update_undo_actions()
            mw.reset()
            tooltip("Snooze undone.")
            return True
        except Exception:
            logger.exception("Could not undo latest snooze.")
            tooltip("Could not undo Snooze.")
            return False
        finally:
            self._ignoring_own_op = False

    def cancel_snooze(self, cycle_uuid: str) -> bool:
        if not self._can_access_col():
            return False
        try:
            cycle = self.store.get_active_cycle_by_uuid(cycle_uuid)
            if cycle is None:
                return False
            self._unbury_cards_safely([cycle.card_id])
            cancelled = self.store.cancel_cycle(cycle_uuid, session_uuid=self.session_uuid)
        except Exception:
            logger.exception("Could not cancel Snooze.")
            tooltip("Could not cancel Snooze. Try again.")
            return False
        if self._last_snooze_undo is not None and self._last_snooze_undo[0] == cycle_uuid:
            self._last_snooze_undo = None
        self._arm_next_expiry_wakeup()
        if mw.state == "overview":
            mw.overview.refresh()
        return cancelled

    def start_resolve_now_pass(self, deck_id: int | None = None) -> int:
        """Selectively unbury only snoozed cards in deck scope and enter review."""
        if not self._can_access_col() or mw.state not in ("deckBrowser", "overview", "review"):
            return 0
        if mw.state == "review" and mw.reviewer.state == "transition":
            return 0
        target_did = int(deck_id) if deck_id is not None else int(mw.col.decks.selected())
        buried_ids = self._buried_snoozed_ids_for_deck(target_did)
        if not buried_ids and deck_id is None and mw.state == "deckBrowser":
            # If launched from Deck Browser while another deck is selected, pick the first deck with buried snoozes.
            for c in self.store.list_active_cycles():
                cand = self._buried_snoozed_ids_for_deck(int(c.deck_id))
                if cand:
                    target_did = int(c.deck_id)
                    buried_ids = cand
                    break
        if not buried_ids:
            tooltip("No buried snoozed cards in the selected deck.")
            return 0

        unburied = self._unbury_cards_safely(buried_ids)
        if unburied <= 0:
            tooltip("Could not unbury snoozed cards.")
            return 0
        self._last_snooze_undo = None
        try:
            self.store.log_lifecycle(
                "resolve_pass_started",
                session_uuid=self.session_uuid,
                reason=f"deck={target_did},count={unburied}",
            )
            if target_did != int(mw.col.decks.selected()):
                mw.col.decks.select(target_did)
        except Exception:
            logger.exception("Could not start Review Snoozed Cards Now.")
            return 0
        self._arm_next_expiry_wakeup()
        if mw.state != "review":
            mw.moveToState("review")
        else:
            mw.reviewer.nextCard()
        return unburied
