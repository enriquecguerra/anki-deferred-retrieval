from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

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
    filter_candidate_cards,
    get_effective_preset_id,
    next_expiry_ms,
    reconcile_with_collection,
)
from .models import PresetPolicy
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
        self._presentation_side: str = ""
        self._presentation_action_locked: bool = False

        # Undo & Resolve Now state
        self._last_snoozed_cycle_uuid: str | None = None
        self._last_snoozed_card_id: int | None = None
        self._last_snoozed_col_mod: int | None = None
        self._orig_on_undo: Any = None
        self._resolve_card_ids: set[int] | None = None
        self._resolve_scope_deck_id: int | None = None

        # Expiry timer & banner
        self._expiry_qt_timer: QTimer | None = None
        self._return_banner: SnoozeReturnBanner | None = None

        # Scheduler patch originals
        self._patched_sched_class: Any = None
        self._orig_get_queued_cards: Any = None
        self._orig_get_queued_cards_without_states: Any = None

    # --- Lifecycle & Hooks ---

    def register_hooks(self) -> None:
        gui_hooks.profile_did_open.append(self.on_profile_did_open)
        gui_hooks.profile_will_close.append(self.on_profile_will_close)
        if hasattr(gui_hooks, "sync_will_start"):
            gui_hooks.sync_will_start.append(self.on_sync_will_start)
        gui_hooks.sync_did_finish.append(self.on_sync_did_finish)
        gui_hooks.reviewer_did_show_question.append(self.on_show_question)
        gui_hooks.reviewer_did_show_answer.append(self.on_show_answer)
        gui_hooks.reviewer_will_init_answer_buttons.append(self.on_will_init_answer_buttons)
        gui_hooks.reviewer_will_answer_card.append(self.on_will_answer_card)
        gui_hooks.reviewer_did_answer_card.append(self.on_did_answer_card)
        gui_hooks.reviewer_will_end.append(self.on_reviewer_will_end)
        gui_hooks.webview_will_set_content.append(self.on_webview_will_set_content)
        gui_hooks.webview_did_receive_js_message.append(self.on_js_message)
        gui_hooks.state_shortcuts_will_change.append(self.on_shortcuts_will_change)
        if hasattr(gui_hooks, "overview_did_refresh"):
            gui_hooks.overview_did_refresh.append(self.on_overview_did_refresh)
        self._install_undo_hook()

    def _install_undo_hook(self) -> None:
        if mw is None or self._orig_on_undo is not None or not hasattr(mw, "onUndo"):
            return
        self._orig_on_undo = mw.onUndo
        controller = self

        def _wrapped_on_undo(*args: Any, **kwargs: Any) -> Any:
            if controller._try_intercept_native_undo():
                return None
            return controller._orig_on_undo(*args, **kwargs)

        mw.onUndo = _wrapped_on_undo  # type: ignore[method-assign]

    def _try_intercept_native_undo(self) -> bool:
        """If the most recent action was a Snooze (no newer Anki collection change), undo the Snooze cleanly."""
        if not self.store or not self._last_snoozed_cycle_uuid or not mw or not mw.col:
            return False
        if mw.state not in ("review", "overview", "deckBrowser"):
            return False
        try:
            current_mod = int(mw.col.mod)
        except Exception:
            current_mod = None
        # Only intercept if no native Anki review/edit mutated col.mod after the snooze
        if self._last_snoozed_col_mod is not None and current_mod is not None and current_mod != self._last_snoozed_col_mod:
            self._last_snoozed_cycle_uuid = None
            self._last_snoozed_col_mod = None
            return False
        return self.undo_latest_snooze()

    def on_profile_did_open(self) -> None:
        if not mw or not mw.pm or not mw.col:
            return
        profile_dir = Path(mw.pm.profileFolder())
        db_path = profile_dir / "snooze_log.sqlite"
        app_build = str(getattr(mw, "app_version", "desktop-26.09.4"))
        self.store = SnoozeStore(db_path=db_path, native_profile_id=str(profile_dir), app_build=app_build)
        self.store.recover_open_sessions()
        reconcile_with_collection(self.store, mw.col)
        self.sync_local_queue_parking()
        self._install_scheduler_overlay()
        self._ensure_ui_widgets()

    def on_profile_will_close(self) -> None:
        self.unpark_all_snoozed_cards()
        self._end_current_session("profile_close")
        self._uninstall_scheduler_overlay()
        if self.store is not None:
            self.store.close()
            self.store = None

    def on_sync_will_start(self) -> None:
        self.unpark_all_snoozed_cards()

    def on_sync_did_finish(self) -> None:
        if self.store and mw and mw.col:
            reconcile_with_collection(self.store, mw.col, session_uuid=self.session_uuid)
            self.sync_local_queue_parking()

    # --- Local Non-Syncing Queue Parking (keeps Rust V3 top-of-queue consistent without mutating usn/mod/due/revlog) ---

    def _park_card_in_db(self, card_id: int) -> bool:
        if not mw or not mw.col:
            return False
        try:
            row = mw.col.db.first("SELECT queue FROM cards WHERE id = ?", int(card_id))
            if not row or int(row[0]) < 0:
                return False
            mw.col.db.execute("UPDATE cards SET queue = -2 WHERE id = ? AND queue >= 0", int(card_id))
            return True
        except Exception:
            return False

    def _unpark_card_in_db(self, card_id: int, orig_queue: int) -> bool:
        if not mw or not mw.col:
            return False
        try:
            row = mw.col.db.first("SELECT queue FROM cards WHERE id = ?", int(card_id))
            if not row or int(row[0]) != -2:
                return False
            mw.col.db.execute("UPDATE cards SET queue = ? WHERE id = ? AND queue = -2", int(orig_queue), int(card_id))
            return True
        except Exception:
            return False

    def unpark_all_snoozed_cards(self) -> int:
        """Restore any locally parked (-2) snoozed cards to their exact original queue (e.g. before sync/close)."""
        if not self.store or not mw or not mw.col:
            return 0
        restored = 0
        for c in self.store.list_active_cycles():
            if self._unpark_card_in_db(c.card_id, c.card_queue_at_snooze):
                restored += 1
        return restored

    def sync_local_queue_parking(self) -> bool:
        """Park active unexpired snoozed cards (not in Resolve Now pass) and unpark expired/resolved ones."""
        if not self.store or not mw or not mw.col:
            return False
        now_ms = now_utc_ms()
        changed = False
        for c in self.store.list_active_cycles():
            in_resolve = self._resolve_card_ids is not None and c.card_id in self._resolve_card_ids
            if in_resolve or now_ms >= c.scheduled_resume_ts:
                if self._unpark_card_in_db(c.card_id, c.card_queue_at_snooze):
                    changed = True
            else:
                if self._park_card_in_db(c.card_id):
                    changed = True
        return changed

    # --- Scheduler Queue Overlay ---

    def _install_scheduler_overlay(self) -> None:
        if not mw or not mw.col or not hasattr(mw.col, "sched"):
            return
        sched_cls = type(mw.col.sched)
        if self._patched_sched_class is sched_cls:
            return
        if not hasattr(sched_cls, "get_queued_cards"):
            logger.warning("Scheduler %s lacks get_queued_cards; overlay disabled.", sched_cls)
            return

        controller = self
        self._patched_sched_class = sched_cls
        self._orig_get_queued_cards = sched_cls.get_queued_cards
        self._orig_get_queued_cards_without_states = getattr(sched_cls, "get_queued_cards_without_states", None)

        def wrapped_get_queued_cards(sched_self: Any, fetch_limit: int = 1, intraday_learning_only: bool = False) -> Any:
            return controller._filtered_queue_call(
                controller._orig_get_queued_cards, sched_self, fetch_limit, intraday_learning_only
            )

        sched_cls.get_queued_cards = wrapped_get_queued_cards

        if self._orig_get_queued_cards_without_states is not None:
            def wrapped_without_states(sched_self: Any, fetch_limit: int = 1, intraday_learning_only: bool = False) -> Any:
                return controller._filtered_queue_call(
                    controller._orig_get_queued_cards_without_states, sched_self, fetch_limit, intraday_learning_only
                )

            sched_cls.get_queued_cards_without_states = wrapped_without_states

    def _uninstall_scheduler_overlay(self) -> None:
        if self._patched_sched_class is not None:
            if self._orig_get_queued_cards is not None:
                self._patched_sched_class.get_queued_cards = self._orig_get_queued_cards
            if self._orig_get_queued_cards_without_states is not None:
                self._patched_sched_class.get_queued_cards_without_states = self._orig_get_queued_cards_without_states
        self._patched_sched_class = None
        self._orig_get_queued_cards = None
        self._orig_get_queued_cards_without_states = None

    def _filtered_queue_call(
        self,
        orig_fn: Any,
        sched_self: Any,
        fetch_limit: int,
        intraday_learning_only: bool,
    ) -> Any:
        if not self.store:
            return orig_fn(sched_self, fetch_limit=fetch_limit, intraday_learning_only=intraday_learning_only)
        active = self.store.list_active_cycles()
        if not active and self._resolve_card_ids is None:
            return orig_fn(sched_self, fetch_limit=fetch_limit, intraday_learning_only=intraday_learning_only)

        # Ensure Rust's own SQLite queue reflects active vs expired/resolved snoozes
        # so the top card returned by Rust matches what the reviewer answers.
        self.sync_local_queue_parking()

        if self._resolve_card_ids is None:
            return orig_fn(sched_self, fetch_limit=fetch_limit, intraday_learning_only=intraday_learning_only)

        max_fetch = int(self.config.get("max_fetch_limit", 500))
        expanded = min(max_fetch, max(fetch_limit, len(active) + 60))
        output = orig_fn(sched_self, fetch_limit=expanded, intraday_learning_only=intraday_learning_only)
        if not getattr(output, "cards", None):
            return output

        now_ms = now_utc_ms()
        filtered = filter_candidate_cards(
            list(output.cards),
            active_cycles=active,
            now_ms=now_ms,
            get_card_fields=lambda qc: (int(qc.card.id), int(qc.card.note_id), int(qc.card.ctype), int(qc.card.queue)),
            resolve_card_ids=self._resolve_card_ids,
        )
        # Mutate protobuf repeated field in place while preserving remaining output fields
        del output.cards[:]
        output.cards.extend(filtered[: max(1, fetch_limit)])
        return output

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

    def update_snooze_shortcut(self, key_seq: str) -> None:
        self.config["shortcut_manual_snooze"] = key_seq
        if mw and self.addon_module_name:
            try:
                mw.addonManager.writeConfig(self.addon_module_name, dict(self.config))
            except Exception:
                pass
        if mw and mw.state == "review" and hasattr(mw, "setStateShortcuts"):
            try:
                mw.setStateShortcuts(mw.reviewer._shortcutKeys())
            except Exception:
                pass

    def _current_policy_for_card(self, card: Any) -> tuple[PresetPolicy, int, int]:
        policy, ver = self.get_global_policy()
        preset_id = get_effective_preset_id(mw.col, card) if (mw and mw.col) else GLOBAL_POLICY_ID
        return policy, ver, preset_id

    def on_show_question(self, card: Any) -> None:
        self._presentation_uuid = str(uuid.uuid4())
        self._presentation_card_id = int(card.id)
        self._presentation_side = "question"
        self._presentation_action_locked = False

        if not self.store or not mw or not mw.col:
            return
        self._ensure_session()

        active_cycle = self.store.get_active_cycle(int(card.id))
        if active_cycle is not None:
            self.store.mark_resumption(active_cycle.cycle_uuid)
            if self._return_banner:
                self._return_banner.show_for_cycle(active_cycle, in_resolve_pass=self._resolve_card_ids is not None)
        elif self._return_banner:
            self._return_banner.setVisible(False)

        policy, _ver, _preset_id = self._current_policy_for_card(card)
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
        if not elig.allowed:
            mw.reviewer.bottom.web.eval(
                "(function(){ var b = document.getElementById('drs-snooze-btn'); if (b) b.remove(); "
                "var ans = document.getElementById('ansbut'); if (ans) { ans.style.minWidth = ''; "
                "var st = ans.querySelector('.stattxt'); if (st) st.style.left = '50%'; "
                "if (ans.parentElement) ans.parentElement.style.transform = ''; } })();"
            )
            return

        shortcut = str(self.config.get("shortcut_manual_snooze", "w")).replace("'", "\\'")
        js = f"""
        (function() {{
            function injectSnoozeBtn() {{
                var ans = document.getElementById('ansbut');
                if (!ans || !ans.parentNode) return;
                var old = document.getElementById('drs-snooze-btn');
                if (old) old.remove();

                ans.style.minWidth = '';
                ans.style.width = '';
                var w = Math.max(Math.ceil(ans.getBoundingClientRect().width), 112);
                ans.style.minWidth = w + 'px';
                ans.style.boxSizing = 'border-box';

                var btn = document.createElement('button');
                btn.id = 'drs-snooze-btn';
                btn.type = 'button';
                btn.textContent = 'Snooze';
                btn.title = 'Defer card without revealing ({shortcut})';
                btn.style.minWidth = w + 'px';
                btn.style.boxSizing = 'border-box';
                btn.style.marginRight = '10px';
                btn.onclick = function() {{ pycmd('{SNOOZE_PYCMD}'); }};
                ans.parentNode.insertBefore(btn, ans);

                // Center the [Snooze] [Show Answer] pair at 50% of viewport width
                var container = ans.parentElement;
                if (container) {{
                    container.style.transform = '';
                    var sr = btn.getBoundingClientRect();
                    var ar = ans.getBoundingClientRect();
                    var pairMid = (sr.left + ar.right) / 2.0;
                    var dx = Math.round((window.innerWidth / 2.0) - pairMid);
                    if (dx !== 0) {{
                        container.style.transform = 'translateX(' + dx + 'px)';
                    }}
                    // Center remaining counts (.stattxt inside #ansbut) over the pair midpoint
                    var stat = ans.querySelector('.stattxt');
                    if (stat) {{
                        var sr2 = btn.getBoundingClientRect();
                        var ar2 = ans.getBoundingClientRect();
                        var pm2 = (sr2.left + ar2.right) / 2.0;
                        var am2 = (ar2.left + ar2.right) / 2.0;
                        stat.style.left = 'calc(50% + ' + Math.round(pm2 - am2) + 'px)';
                    }}
                }}
            }}
            injectSnoozeBtn();
            requestAnimationFrame(injectSnoozeBtn);
            setTimeout(injectSnoozeBtn, 40);
        }})();
        """
        mw.reviewer.bottom.web.eval(js)

    def refresh_current_front(self) -> None:
        """Re-evaluate front button immediately after policy changes in the Tools dialog."""
        if mw and mw.state == "review" and hasattr(mw, "reviewer"):
            card = getattr(mw.reviewer, "card", None)
            if card is not None and getattr(mw.reviewer, "state", "") == "question":
                self.on_show_question(card)

    def on_show_answer(self, card: Any) -> None:
        self._presentation_side = "answer"
        # Keep return banner visible through answer reveal until graded/cancelled/exit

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
        self.store.create_pending_grade(
            cycle_uuid=active_cycle.cycle_uuid,
            baseline_revlog_id=active_cycle.baseline_revlog_id,
            expected_grade=ease,
        )
        return ease_tuple

    def on_did_answer_card(self, reviewer: Any, card: Any, ease: int) -> None:
        if self._return_banner:
            self._return_banner.setVisible(False)
        if not self.store or not mw or not mw.col:
            return
        cid = int(card.id)
        active_cycle = self.store.get_active_cycle(cid)
        if active_cycle is not None:
            baseline_rid = active_cycle.baseline_revlog_id or 0
            row = mw.col.db.first(
                "SELECT id FROM revlog WHERE cid = ? AND id > ? AND type IN (0, 1, 2, 3) ORDER BY id DESC LIMIT 1",
                cid,
                baseline_rid,
            )
            revlog_id = int(row[0]) if row else None
            self.store.complete_pending_grade(
                cycle_uuid=active_cycle.cycle_uuid,
                final_grade=int(ease),
                revlog_id=revlog_id,
                session_uuid=self.session_uuid,
            )
        if self._resolve_card_ids is not None:
            self._resolve_card_ids.discard(cid)
            if not self._resolve_card_ids:
                self._resolve_card_ids = None
                self._resolve_scope_deck_id = None
                tooltip("All snoozed cards in this pass resolved.")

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
            self._resolve_scope_deck_id = None
        self._end_current_session("normal")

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
            setTimeout(renderSnoozePrompt, 40);
        }})();
        """
        mw.overview.web.eval(js)

    def on_overview_did_refresh(self, overview: Any) -> None:
        self._inject_overview_snooze_prompt()

    def on_webview_will_set_content(self, web_content: Any, context: Any) -> None:
        if mw and hasattr(mw, "overview") and context is mw.overview:
            QTimer.singleShot(50, self._inject_overview_snooze_prompt)

    def on_js_message(self, handled: tuple[bool, Any], message: str, context: Any) -> tuple[bool, Any]:
        if message == SNOOZE_PYCMD:
            self.trigger_snooze("manual")
            return (True, None)
        if message == RESOLVE_NOW_PYCMD:
            self.start_resolve_now_pass()
            return (True, None)
        return handled

    # --- Shortcuts ---

    def on_shortcuts_will_change(self, state: Any, state_shortcuts: list[tuple[str, Any]]) -> None:
        if str(state) != "review":
            return
        key = str(self.config.get("shortcut_manual_snooze", "w")).strip()
        if key:
            state_shortcuts.append((key, lambda: self.trigger_snooze("manual")))

    def _arm_next_expiry_wakeup(self) -> None:
        if not self.store or not self._expiry_qt_timer:
            return
        nxt = next_expiry_ms(self.store.list_active_cycles(), now_utc_ms())
        if nxt is None:
            self._expiry_qt_timer.stop()
            return
        delay_ms = max(250, min(60 * 60 * 1000, nxt - now_utc_ms() + 100))
        self._expiry_qt_timer.start(delay_ms)

    def _on_snooze_expiry_wakeup(self) -> None:
        self.sync_local_queue_parking()
        self._arm_next_expiry_wakeup()
        # Only auto-refresh if user is currently on the congrats/empty screen inside review
        if mw and mw.state == "overview" and self.store:
            mw.overview.refresh()

    # --- Core Commands: Manual Snooze, Undo, Resolve Now ---

    def trigger_snooze(self, trigger_type: str = "manual") -> bool:
        if trigger_type != "manual":
            return False
        if self._presentation_action_locked:
            return False
        if not self.store or not mw or not mw.col or not hasattr(mw, "reviewer"):
            return False
        if mw.state != "review" or getattr(mw.reviewer, "state", "") != "question":
            return False
        card = getattr(mw.reviewer, "card", None)
        if card is None or int(card.id) != self._presentation_card_id:
            return False

        policy, policy_ver, preset_id = self._current_policy_for_card(card)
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

        self._presentation_action_locked = True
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

        eff_did = int(card.odid) if int(getattr(card, "odid", 0)) != 0 else int(card.did)
        deck_cfg = mw.col.decks.config_dict_for_deck_id(eff_did)
        bury_policy = extract_bury_policy_from_deck_config(deck_cfg)

        try:
            cycle_uuid, _event_id = self.store.record_snooze(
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

        self._last_snoozed_cycle_uuid = cycle_uuid
        self._last_snoozed_card_id = cid
        try:
            self._last_snoozed_col_mod = int(mw.col.mod)
        except Exception:
            self._last_snoozed_col_mod = None
        if self._resolve_card_ids is not None:
            self._resolve_card_ids.discard(cid)

        # Locally park card in SQLite (without touching usn/mod/due/revlog) so Rust V3 advances cleanly
        self._park_card_in_db(cid)

        mins = policy.deferral_delay_secs // 60
        label = f"{mins}m" if policy.deferral_delay_secs >= 60 else f"{policy.deferral_delay_secs}s"
        tooltip(f"Snoozed for {label}")

        self._arm_next_expiry_wakeup()
        mw.reviewer.nextCard()
        return True

    def undo_latest_snooze(self) -> bool:
        if not self.store or not self._last_snoozed_cycle_uuid:
            tooltip("No recent snooze to undo.")
            return False
        cycle_uuid = self._last_snoozed_cycle_uuid
        cid = self._last_snoozed_card_id
        active = self.store.get_active_cycle(cid) if cid is not None else None
        orig_queue = active.card_queue_at_snooze if active is not None else None
        ok = self.store.undo_latest_snooze(cycle_uuid, session_uuid=self.session_uuid)
        if not ok:
            tooltip("Snooze already undone or closed.")
            return False
        if cid is not None and orig_queue is not None and self.store.get_active_cycle(cid) is None:
            self._unpark_card_in_db(cid, orig_queue)
        self._last_snoozed_cycle_uuid = None
        self._last_snoozed_col_mod = None
        tooltip("Snooze undone.")
        if mw and mw.state == "review":
            mw.reviewer.nextCard()
        elif mw and mw.state == "overview":
            mw.overview.refresh()
        return True

    def start_resolve_now_pass(self, deck_id: int | None = None) -> int:
        """Start a session-scoped Resolve Snoozed Cards Now pass for active snoozes in deck scope."""
        if not self.store or not mw or not mw.col:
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
        self._resolve_scope_deck_id = target_did
        self.sync_local_queue_parking()
        self.store.log_lifecycle(
            "resolve_pass_started",
            session_uuid=self.session_uuid,
            reason=f"deck={target_did},count={len(scoped_ids)}",
        )
        mw.col.decks.select(target_did)
        if mw.state != "review":
            mw.moveToState("review")
        else:
            mw.reviewer.nextCard()
        return len(scoped_ids)
