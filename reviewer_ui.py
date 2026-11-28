from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import Any

from anki.utils import version_with_build
from aqt import gui_hooks, mw
from aqt.qt import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QTimer,
    QWidget,
)
from aqt.utils import tooltip

from .engine import (
    check_snooze_eligibility,
    compute_card_hash,
    compute_history_hash,
    extract_bury_policy_from_deck_config,
    next_expiry_ms,
    reconcile_with_collection,
)
from .models import PresetPolicy
from .parking import QueueParking
from .storage import ActiveCycle, SnoozeStore, now_utc_ms

logger = logging.getLogger("deferred_retrieval_snooze")

SNOOZE_PYCMD = "deferred_retrieval_snooze:defer"
RESOLVE_NOW_PYCMD = "deferred_retrieval_snooze:resolve_now"
GLOBAL_POLICY_ID = 0


class SnoozeReturnBanner(QFrame):
    """Non-blocking banner shown on returning snoozed cards through answer reveal."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setVisible(False)
        self.setStyleSheet(
            "QFrame { background-color: rgba(120, 220, 232, 34); "
            "border: 1px solid rgba(120, 220, 232, 120); border-radius: 6px; padding: 3px 8px; }"
            "QLabel { border: none; background: transparent; font-size: 12px; }"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 3, 8, 3)
        self.label = QLabel("")
        layout.addWidget(self.label)
        layout.addStretch(1)

    def show_for_cycle(self, cycle: ActiveCycle, in_resolve_pass: bool = False) -> None:
        parts = [f"Snoozed earlier (×{cycle.snooze_count})"]
        if cycle.restrict_grades:
            parts.append("Again / Hard only")
        if in_resolve_pass:
            parts.append("Resolve Now pass")
        self.label.setText(" · ".join(parts))
        self.setVisible(True)


class SnoozeController:
    """Coordinates storage, queue filtering, front Snooze button, native Undo, Overview prompt, and Resolve Now."""

    def __init__(self, addon_config: dict[str, Any], addon_module_name: str = "") -> None:
        self.config = addon_config
        self.addon_module_name = addon_module_name
        self.store: SnoozeStore | None = None
        self.session_uuid: str | None = None

        # Per-presentation state
        self._presentation_uuid: str | None = None
        self._presentation_card_id: int | None = None
        self._presentation_action_locked: bool = False

        # Undo & Resolve Now state
        # cycle UUID, event UUID, card ID, selected deck ID, collection mod
        self._undo_target: tuple[str, str, int, int, int] | None = None
        self._undo_action_connected = False
        self._return_once_card_id: int | None = None
        self._resolve_card_ids: set[int] | None = None
        self._spotlight_card_ids: set[int] = set()

        # Expiry timer & banner
        self._expiry_qt_timer: QTimer | None = None
        self._return_banner: SnoozeReturnBanner | None = None

        self._syncing = False
        self._temporarily_closed = False
        self._closing = False
        self._recovery_failed = False
        self._queue_wrapper: tuple[Any, Any, Any] | None = None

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
        if hasattr(gui_hooks, "overview_did_refresh"):
            gui_hooks.overview_did_refresh.append(self.on_overview_did_refresh)
        self._install_undo_hook()
        gui_hooks.operation_did_execute.append(self._on_collection_operation)
        if hasattr(gui_hooks, "undo_state_did_change"):
            gui_hooks.undo_state_did_change.append(self._on_undo_state_change)
        if mw:
            mw.web.loadFinished.connect(self._on_overview_loaded)
            self._guard_boundary("_sync_collection_and_media")
            self._guard_boundary("unloadProfile")

    def _install_undo_hook(self) -> None:
        if not mw:
            return
        original_undo = getattr(mw, "undo", None)
        original_alias = getattr(mw, "onUndo", None)
        action = getattr(mw.form, "actionUndo", None)
        if original_undo is not None and action is not None:
            # Anki connects the original bound method before loading add-ons.
            # Remove only that connection, preserving unrelated add-on slots.
            for original in (original_undo, original_alias):
                if original is None:
                    continue
                try:
                    action.triggered.disconnect(original)
                except (TypeError, RuntimeError):
                    continue
                action.triggered.connect(self._wrap_undo(original))
                self._undo_action_connected = True
                break
            if not self._undo_action_connected:
                logger.warning("Could not identify the existing Undo action connection.")
        if original_undo is not None:
            mw.undo = self._wrap_undo(original_undo)
        if original_alias is not None:
            mw.onUndo = self._wrap_undo(original_alias)

    def _wrap_undo(self, original: Any) -> Any:
        def undo(*args: Any, **kwargs: Any) -> Any:
            if self._try_intercept_native_undo():
                return None
            return original(*args, **kwargs)
        return undo

    def _on_undo_state_change(self, _info: Any) -> None:
        if self._undo_action_connected and self._undo_target is not None and mw:
            mw.form.actionUndo.setEnabled(True)
            mw.form.actionUndo.setText("Undo Snooze")

    def _on_collection_operation(self, changes: Any, _initiator: Any) -> None:
        if self._undo_target is not None and mw and mw.col and mw.col.op_made_changes(changes):
            self._clear_undo_target()

    def _clear_undo_target(self) -> None:
        if self._undo_target is not None:
            self._undo_target = None
            if mw and mw.col:
                mw.update_undo_actions()

    def _try_intercept_native_undo(self) -> bool:
        if not self.store or self._undo_target is None or not mw or not mw.col:
            return False
        if self._syncing or self._closing or mw.state not in ("review", "overview", "deckBrowser"):
            return False
        if mw.state == "review" and mw.reviewer.state == "transition":
            return True
        try:
            current = (int(mw.col.decks.selected()), int(mw.col.mod))
        except Exception:
            logger.exception("Could not read Snooze Undo context.")
            tooltip("Could not verify Snooze Undo. Try again.")
            return True
        if current != self._undo_target[3:]:
            self._clear_undo_target()
            return False
        # A failed sidecar Undo must not fall through to native collection Undo.
        self.undo_latest_snooze()
        return True

    def _guard_boundary(self, name: str) -> None:
        original = getattr(mw, name, None)
        if original is None:
            return

        def guarded(*args: Any, **kwargs: Any) -> Any:
            if self.store and not self.unpark_all_snoozed_cards():
                tooltip("Could not restore Snooze queues. Resolve the parking error and try again.")
                return None
            return original(*args, **kwargs)

        setattr(mw, name, guarded)

    def on_profile_did_open(self) -> None:
        if not mw or not mw.pm or not mw.col:
            return
        self._closing = False
        self._syncing = False
        self._temporarily_closed = False
        self._recovery_failed = False
        profile_dir = Path(mw.pm.profileFolder())
        db_path = profile_dir / "snooze_log.sqlite"
        try:
            self.store = SnoozeStore(db_path=db_path, native_profile_id=str(profile_dir), app_build=version_with_build())
            self.store.recover_open_sessions()
            if not self.unpark_all_snoozed_cards():
                self._recovery_failed = True
                tooltip("Snooze recovery needs attention. Check the Anki log for card IDs.")
            else:
                self.reconcile(repark=False)
        except Exception:
            self._recovery_failed = True
            logger.exception("Could not initialize Snooze.")
            tooltip("Snooze could not open its local database.")
        self._install_reviewer_queue_guard()
        self._ensure_ui_widgets()
        if self._can_manage_queue():
            self.sync_local_queue_parking()
            self._arm_next_expiry_wakeup()

    def on_profile_will_close(self) -> None:
        self._closing = True
        self._stop_ui_activity()
        self.unpark_all_snoozed_cards()
        self._uninstall_reviewer_queue_guard()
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
        self.unpark_all_snoozed_cards()

    def on_sync_did_finish(self) -> None:
        self._syncing = False
        if not self._closing and self.store is not None:
            self.reconcile()

    def on_collection_will_close(self, col: Any) -> None:
        if mw and col is mw.col:
            self._temporarily_closed = True
            self._stop_ui_activity()
            self.unpark_all_snoozed_cards()

    def on_collection_reopened(self, col: Any) -> None:
        if mw and col is mw.col:
            self._temporarily_closed = False
            self.reconcile()

    def _stop_ui_activity(self) -> None:
        self._clear_undo_target()
        self._resolve_card_ids = None
        self._return_once_card_id = None
        self._presentation_uuid = None
        self._presentation_card_id = None
        self._clear_front_layout()
        if self._expiry_qt_timer is not None:
            self._expiry_qt_timer.stop()
        if self._return_banner is not None:
            self._return_banner.hide()

    def unpark_all_snoozed_cards(self) -> bool:
        if self.store is None:
            return True
        if not mw or not mw.col or mw.col.db is None:
            return False
        try:
            parking = QueueParking(self.store, mw.col.db)
            failed = parking.release_many(self.store.parking_records())
            self._spotlight_card_ids.clear()
            if failed:
                logger.error("Ambiguous native sibling-bury or Snooze park for cards %s", failed)
            return not failed
        except Exception:
            logger.exception("Could not restore Snooze queue parking.")
            return False

    def _release_spotlight(self) -> bool:
        if not self._spotlight_card_ids:
            return True
        if not self.store or not mw or not mw.col or mw.col.db is None:
            return False
        try:
            all_records = self.store.parking_records()
            subset = {cid: all_records[cid] for cid in self._spotlight_card_ids if cid in all_records}
            failed = QueueParking(self.store, mw.col.db).release_many(subset)
            self._spotlight_card_ids.difference_update(set(subset.keys()) - set(failed))
            if failed:
                logger.error("Could not release spotlight-parked cards %s", failed)
            return not failed
        except Exception:
            logger.exception("Could not release spotlight-parked cards.")
            return False

    def _selected_deck_tree(self) -> set[int]:
        if not mw or not mw.col:
            return set()
        try:
            did = int(mw.col.decks.selected())
        except Exception:
            return set()
        allowed = {did}
        try:
            for _name, child_did in mw.col.decks.children(did):
                allowed.add(int(child_did))
        except Exception:
            pass
        return allowed

    def _release_card(self, card_id: int) -> bool:
        record = self.store.parking_record(card_id)
        return record is None or QueueParking(self.store, mw.col.db).release(card_id, *record)

    def _can_manage_queue(self) -> bool:
        return bool(
            self.store and mw and mw.col
            and not (self._syncing or self._temporarily_closed or self._closing or self._recovery_failed)
        )

    def sync_local_queue_parking(self) -> bool:
        """Reconcile journal-owned parks with the current sidecar holds."""
        if not self._can_manage_queue():
            return False
        try:
            parking = QueueParking(self.store, mw.col.db)
            records = self.store.parking_records()
            now = now_utc_ms()
            desired = {
                c.card_id: c for c in self.store.list_active_cycles()
                if now < c.scheduled_resume_ts
                and c.card_id != self._return_once_card_id
                and (self._resolve_card_ids is None or c.card_id not in self._resolve_card_ids)
            }
            to_release = {
                cid: rec for cid, rec in records.items()
                if cid not in desired and cid not in self._spotlight_card_ids
            }
            if to_release:
                failed = parking.release_many(to_release)
                if failed:
                    raise RuntimeError(f"Could not restore parked cards {failed}")
            for cid, cycle in desired.items():
                if cid not in records:
                    parking.park(cid, cycle.card_queue_at_snooze, (
                        cycle.note_id, cycle.deck_id, cycle.original_deck_id,
                        cycle.card_type_at_snooze, cycle.reps_at_snooze, cycle.due_at_snooze,
                    ))
            return True
        except Exception:
            logger.exception("Could not update Snooze queue parking.")
            self._recovery_failed = not self.unpark_all_snoozed_cards()
            return False

    def reconcile(self, *, repark: bool = True) -> dict[str, int] | None:
        if not self.store or not mw or not mw.col:
            return None
        if self._syncing or self._temporarily_closed or self._closing:
            return None
        if mw.state == "review" and mw.reviewer.state == "transition":
            tooltip("Wait for the current answer to finish before reconciling.")
            return None
        if not self.unpark_all_snoozed_cards():
            self._recovery_failed = True
            tooltip("Could not restore Snooze queues for reconciliation.")
            return None
        try:
            results = reconcile_with_collection(self.store, mw.col, session_uuid=self.session_uuid)
        except Exception:
            self._recovery_failed = True
            logger.exception("Could not reconcile Snooze cycles.")
            return None
        self._recovery_failed = False
        if repark:
            self.sync_local_queue_parking()
        self._arm_next_expiry_wakeup()
        return results

    def _install_reviewer_queue_guard(self) -> None:
        reviewer = mw.reviewer
        original = getattr(reviewer, "_get_next_v3_card", None)
        if original is None:
            self._recovery_failed = True
            return

        def next_native_card(*args: Any, **kwargs: Any) -> Any:
            if self._queue_wrapper is None or self._queue_wrapper[2] is not next_native_card:
                return original(*args, **kwargs)
            if self._can_manage_queue():
                if not self._release_spotlight() or not self.sync_local_queue_parking():
                    tooltip("Snooze queue update failed. Review stopped.")
                    return None
            priority_mode, targets, allowed_dids = self._compute_priority_targets()
            result = original(*args, **kwargs)
            if targets and self._can_manage_queue():
                card = reviewer.card
                if card is None or int(card.id) not in targets:
                    result = self._spotlight_targets(
                        reviewer, original, args, kwargs, priority_mode, targets, allowed_dids,
                    )
            return result

        self._queue_wrapper = (reviewer, original, next_native_card)
        reviewer._get_next_v3_card = next_native_card

    def _uninstall_reviewer_queue_guard(self) -> None:
        if self._queue_wrapper is not None:
            reviewer, original, installed = self._queue_wrapper
            if reviewer._get_next_v3_card is installed:
                reviewer._get_next_v3_card = original
            self._queue_wrapper = None

    def _compute_priority_targets(self) -> tuple[str | None, set[int], set[int]]:
        """Determine if an undone, Resolve-Now, or timer-expired card must jump to queue[0]."""
        if not self._can_manage_queue():
            return None, set(), set()
        allowed_dids = self._selected_deck_tree()
        if self._return_once_card_id is not None:
            cid = self._return_once_card_id
            self._return_once_card_id = None
            return "undo", {cid}, allowed_dids
        if self._resolve_card_ids is not None:
            return "resolve", set(self._resolve_card_ids), allowed_dids
        if not allowed_dids:
            return None, set(), set()
        now = now_utc_ms()
        expired = {
            c.card_id for c in self.store.list_active_cycles()
            if c.deck_id in allowed_dids and c.scheduled_resume_ts <= now
        }
        if expired:
            return "expiry", expired, allowed_dids
        return None, set(), allowed_dids

    def _spotlight_targets(
        self,
        reviewer: Any,
        original: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        priority_mode: str | None,
        targets: set[int],
        allowed_dids: set[int],
    ) -> Any:
        """Temporarily park competing due cards in allowed_dids so a target rises to Rust V3 queue[0]."""
        sched = getattr(mw.col, "sched", None)
        today = getattr(sched, "today", None)
        cutoff = getattr(sched, "day_cutoff", None)
        if allowed_dids and isinstance(today, int) and isinstance(cutoff, int) and mw.col.db is not None:
            try:
                parking = QueueParking(self.store, mw.col.db)
                ph = ",".join("?" * len(targets))
                exclude_nids = {
                    int(r[0]) for r in mw.col.db.all(f"SELECT nid FROM cards WHERE id IN ({ph})", *targets)
                }
                parked = parking.park_spotlight(
                    list(allowed_dids),
                    keep_card_ids=targets,
                    exclude_note_ids=exclude_nids,
                    today=today,
                    cutoff=cutoff,
                )
                self._spotlight_card_ids.update(parked)
                result = original(*args, **kwargs)
                card = reviewer.card
                # If a sibling of a target sorted ahead of it, park just that sibling too.
                if card is not None and int(card.id) not in targets and int(getattr(card, "nid", -1)) in exclude_nids:
                    sib_id = int(card.id)
                    if parking.park(sib_id, int(card.queue)):
                        self._spotlight_card_ids.add(sib_id)
                        result = original(*args, **kwargs)
                        card = reviewer.card
                if card is not None and int(card.id) in targets:
                    return result
            except Exception:
                logger.exception("Spotlight parking failed for mode=%s", priority_mode)

        # Target could not be surfaced (e.g. daily limit reached or deck mismatch): clean up spotlight.
        self._release_spotlight()
        if priority_mode == "resolve":
            self._resolve_card_ids = None
            self.sync_local_queue_parking()
            reviewer.card = None
            reviewer._v3 = None
            tooltip("No snoozed card is eligible at the front of Anki's queue (check deck daily limits).")
            return None
        return original(*args, **kwargs)

    # --- UI Widgets Setup ---

    def _ensure_ui_widgets(self) -> None:
        if not mw or not hasattr(mw, "mainLayout"):
            return
        if self._return_banner is None:
            self._return_banner = SnoozeReturnBanner(mw)
            mw.mainLayout.insertWidget(0, self._return_banner)

        if self._expiry_qt_timer is None:
            self._expiry_qt_timer = QTimer(mw)
            self._expiry_qt_timer.setSingleShot(True)
            self._expiry_qt_timer.timeout.connect(self._on_snooze_expiry_wakeup)

    # --- Reviewer Lifecycle ---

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

    def on_show_question(self, card: Any) -> None:
        self._presentation_uuid = str(uuid.uuid4())
        self._presentation_card_id = int(card.id)
        self._presentation_action_locked = False

        if not self._can_manage_queue():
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
            if self._return_banner:
                self._return_banner.show_for_cycle(active_cycle, in_resolve_pass=self._resolve_card_ids is not None)
        elif self._return_banner:
            self._return_banner.setVisible(False)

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
            in_resolve_pass=self._resolve_card_ids is not None,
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
            // Anki rebuilds the bottom bar on question/answer transitions.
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
        if self._can_manage_queue() and mw.state == "review":
            card = getattr(mw.reviewer, "card", None)
            if card is not None and getattr(mw.reviewer, "state", "") == "question":
                policy, _ = self.get_global_policy()
                self._update_front_snooze_button(card, policy, self.store.get_active_cycle(int(card.id)))

    def on_will_init_answer_buttons(self, buttons: tuple[tuple[int, str], ...], reviewer: Any, card: Any) -> tuple[tuple[int, str], ...]:
        if not self.store:
            return buttons
        active_cycle = self.store.get_active_cycle(int(card.id))
        if active_cycle and active_cycle.restrict_grades:
            # Offer Again (1) and Hard (2) only; never silently remap Good/Easy
            return tuple((ease, label) for ease, label in buttons if ease in (1, 2))
        return buttons

    def on_will_answer_card(self, ease_tuple: tuple[bool, int], reviewer: Any, card: Any) -> tuple[bool, int]:
        allow, ease = ease_tuple
        if not allow or not self.store:
            return ease_tuple
        active_cycle = self.store.get_active_cycle(int(card.id))
        if active_cycle is None:
            return ease_tuple
        if active_cycle.restrict_grades and ease not in (1, 2):
            tooltip("Snoozed return is restricted to Again or Hard.")
            return (False, ease)
        # Write pending_grade marker before native answer executes
        try:
            self.store.create_pending_grade(
                cycle_uuid=active_cycle.cycle_uuid,
                baseline_revlog_id=active_cycle.baseline_revlog_id,
                expected_grade=ease,
            )
        except Exception:
            logger.exception("Could not record pending Snooze grade.")
            tooltip("Could not record Snooze diagnostics. Try the grade again.")
            return (False, ease)
        return ease_tuple

    def on_did_answer_card(self, reviewer: Any, card: Any, ease: int) -> None:
        if self._return_banner:
            self._return_banner.setVisible(False)
        if not self.store or not mw or not mw.col:
            return
        cid = int(card.id)
        self._clear_undo_target()
        if self._return_once_card_id == cid:
            self._return_once_card_id = None
        active_cycle = self.store.get_active_cycle(cid)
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
                # Native answer succeeded; preserve the marker for reconciliation.
                logger.exception("Could not finalize the Snooze grade receipt.")
        if self._resolve_card_ids is not None:
            self._resolve_card_ids.discard(cid)
            if not self._resolve_card_ids:
                self._resolve_card_ids = None
                tooltip("All snoozed cards in this pass resolved.")
        self._release_spotlight()

    def on_reviewer_will_end(self) -> None:
        if self._return_banner:
            self._return_banner.setVisible(False)
        if self._resolve_card_ids is not None:
            if self.store:
                self.store.log_lifecycle(
                    "resolve_pass_exited_early",
                    session_uuid=self.session_uuid,
                    reason=f"remaining={len(self._resolve_card_ids)}",
                )
            self._resolve_card_ids = None
        self._presentation_uuid = None
        self._presentation_card_id = None
        self._return_once_card_id = None
        self._clear_front_layout()
        self._release_spotlight()
        self.sync_local_queue_parking()
        try:
            self._end_current_session("normal")
        except Exception:
            self.session_uuid = None
            logger.exception("Could not finalize the Snooze session.")

    # --- Deck Overview ("Review Snoozed Cards Now") Prompt ---

    def _active_snoozed_count_for_deck(self, deck_id: int) -> int:
        if not self.store or not mw or not mw.col:
            return 0
        allowed_dids = {int(deck_id)}
        try:
            for _name, child_did in mw.col.decks.children(int(deck_id)):
                allowed_dids.add(int(child_did))
        except Exception:
            pass
        active = self.store.list_active_cycles()
        return sum(1 for c in active if int(c.deck_id) in allowed_dids)

    def _inject_overview_snooze_prompt(self) -> None:
        if not mw or not mw.col or not hasattr(mw, "overview") or not hasattr(mw.overview, "web"):
            return
        if mw.state != "overview" or self._syncing or self._closing:
            return
        deck_id = int(mw.col.decks.selected())
        count = self._active_snoozed_count_for_deck(deck_id)
        if count <= 0:
            mw.overview.web.eval(
                "(function(){ var el = document.getElementById('drs-overview-box'); if (el) el.remove(); })();"
            )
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

    def _arm_next_expiry_wakeup(self) -> None:
        if not self._can_manage_queue() or not self._expiry_qt_timer:
            return
        nxt = next_expiry_ms(self.store.list_active_cycles(), now_utc_ms())
        if nxt is None:
            self._expiry_qt_timer.stop()
            return
        delay_ms = max(250, min(60 * 60 * 1000, nxt - now_utc_ms() + 100))
        self._expiry_qt_timer.start(delay_ms)

    def _on_snooze_expiry_wakeup(self) -> None:
        if not self._can_manage_queue():
            return
        if mw.state == "review" and mw.reviewer.state in ("answer", "transition"):
            self._expiry_qt_timer.start(500)
            return
        if not self.sync_local_queue_parking():
            self._expiry_qt_timer.start(1000)
            return
        self._arm_next_expiry_wakeup()
        if mw.state == "overview":
            mw.overview.refresh()

    # --- Core Commands: Manual Snooze, Undo, Resolve Now ---

    def trigger_snooze(self, trigger_type: str = "manual") -> bool:
        if trigger_type != "manual":
            return False
        if self._presentation_action_locked:
            return False
        if not self._can_manage_queue():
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
                in_resolve_pass=self._resolve_card_ids is not None,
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
            card_hash = compute_card_hash(int(card.type), int(card.queue), int(card.did), int(card.odid), int(card.reps), int(card.due))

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

        try:
            parking = QueueParking(self.store, mw.col.db)
            if not parking.park(cid, int(card.queue), (
                int(card.nid), int(card.did), int(card.odid), int(card.type), int(card.reps), int(card.due),
            )):
                raise RuntimeError("The collection card changed before it could be parked.")
        except Exception:
            logger.exception("Could not park the snoozed card.")
            try:
                if self._release_card(cid):
                    self.store.undo_latest_snooze(cycle_uuid, expected_event_id=event_id)
                else:
                    self._recovery_failed = True
            except Exception:
                self._recovery_failed = True
                logger.exception("Could not roll back the unsuccessful Snooze.")
            self._presentation_action_locked = False
            tooltip("Could not park the card. Review stayed on this question.")
            return False

        self._return_once_card_id = None
        try:
            self._undo_target = (
                cycle_uuid, event_id, cid, int(mw.col.decks.selected()), int(mw.col.mod),
            )
        except Exception:
            self._undo_target = None
            logger.exception("Could not establish native Undo context for Snooze.")
        mw.update_undo_actions()

        mins = policy.deferral_delay_secs // 60
        label = f"{mins}m" if policy.deferral_delay_secs >= 60 else f"{policy.deferral_delay_secs}s"
        tooltip(f"Snoozed for {label}")

        self._arm_next_expiry_wakeup()
        mw.reviewer.nextCard()
        return True

    def undo_latest_snooze(self) -> bool:
        if not self._can_manage_queue() or self._undo_target is None:
            tooltip("No recent snooze to undo.")
            return False
        cycle_uuid, event_id, cid, deck_id, _ = self._undo_target
        if mw.state == "review" and mw.reviewer.state == "transition":
            return False
        try:
            if not self._release_card(cid):
                raise RuntimeError(f"Could not restore parked card {cid}")
            if not self.store.undo_latest_snooze(cycle_uuid, expected_event_id=event_id):
                self._clear_undo_target()
                self.sync_local_queue_parking()
                tooltip("The latest snooze has already changed.")
                return False
        except Exception:
            logger.exception("Could not undo Snooze.")
            tooltip("Could not undo Snooze. Try again.")
            return False
        self._clear_undo_target()
        self._return_once_card_id = cid
        self._arm_next_expiry_wakeup()
        if int(mw.col.decks.selected()) == deck_id:
            if mw.state == "review":
                mw.reviewer.nextCard()
            elif mw.state in ("overview", "deckBrowser"):
                mw.moveToState("review")
        card = mw.reviewer.card if mw.state == "review" else None
        if card is not None and int(card.id) == cid:
            tooltip("Snooze undone.")
        else:
            tooltip("Snooze undone. The card will return in Anki's queue order.")
        return True

    def cancel_snooze(self, cycle_uuid: str) -> bool:
        if not self._can_manage_queue():
            return False
        try:
            cycle = self.store.get_active_cycle_by_uuid(cycle_uuid)
            if cycle is None:
                return False
            if not self._release_card(cycle.card_id):
                raise RuntimeError(f"Could not restore parked card {cycle.card_id}")
            cancelled = self.store.cancel_cycle(cycle_uuid, session_uuid=self.session_uuid)
        except Exception:
            logger.exception("Could not cancel Snooze.")
            tooltip("Could not cancel Snooze. Try again.")
            return False
        if self._undo_target is not None and self._undo_target[0] == cycle_uuid:
            self._clear_undo_target()
        if self._resolve_card_ids is not None:
            self._resolve_card_ids.discard(cycle.card_id)
            if not self._resolve_card_ids:
                self._resolve_card_ids = None
        self._arm_next_expiry_wakeup()
        if mw.state == "overview":
            self._inject_overview_snooze_prompt()
        return cancelled

    def start_resolve_now_pass(self, deck_id: int | None = None) -> int:
        """Start a session-scoped Resolve Snoozed Cards Now pass for active snoozes in deck scope."""
        if not self._can_manage_queue() or mw.state not in ("overview", "review"):
            return 0
        if mw.state == "review" and mw.reviewer.state == "transition":
            return 0
        target_did = int(deck_id) if deck_id is not None else int(mw.col.decks.selected())
        allowed_dids = {target_did}
        try:
            for _name, child_did in mw.col.decks.children(target_did):
                allowed_dids.add(int(child_did))
        except Exception:
            pass

        active = self.store.list_active_cycles()
        scoped_ids = {c.card_id for c in active if c.deck_id in allowed_dids}
        if not scoped_ids:
            tooltip("No active snoozed cards in the selected deck.")
            return 0

        self._resolve_card_ids = scoped_ids
        if not self.sync_local_queue_parking():
            self._resolve_card_ids = None
            tooltip("Could not restore the snoozed cards for review.")
            return 0
        try:
            self.store.log_lifecycle(
                "resolve_pass_started",
                session_uuid=self.session_uuid,
                reason=f"deck={target_did},count={len(scoped_ids)}",
            )
            if target_did != int(mw.col.decks.selected()):
                mw.col.decks.select(target_did)
        except Exception:
            logger.exception("Could not start Resolve Now.")
            self._resolve_card_ids = None
            self.sync_local_queue_parking()
            tooltip("Could not start Resolve Now. Try again.")
            return 0
        self._clear_undo_target()
        if mw.state != "review":
            mw.moveToState("review")
        else:
            mw.reviewer.nextCard()
        return len(scoped_ids) if self._resolve_card_ids is not None else 0
