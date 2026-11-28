from __future__ import annotations

from pathlib import Path

from aqt import mw
from aqt.qt import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QKeySequence,
    QKeySequenceEdit,
    QLabel,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from aqt.utils import showInfo, showWarning, tooltip

from .models import (
    EligibilityMask,
    MAX_DELAY_SECS,
    MAX_SNOOZE_CAP,
    MIN_DELAY_SECS,
    PresetPolicy,
)
from .reviewer_ui import SnoozeController
from .storage import now_utc_ms


def _format_remaining(resume_ts_ms: int, now_ms: int) -> str:
    diff_s = (resume_ts_ms - now_ms + 999) // 1000
    if diff_s <= 0:
        return "Ready (waiting for normal eligibility)"
    mins, secs = divmod(diff_s, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"in {hrs}h {mins}m"
    if mins > 0:
        return f"in {mins}m {secs:02d}s"
    return f"in {secs}s"


class DeferredRetrievalDialog(QDialog):
    def __init__(self, controller: SnoozeController, parent: QWidget | None = None) -> None:
        super().__init__(parent or mw)
        self.controller = controller
        self.setWindowTitle("Deferred Retrieval (Snooze)")
        self.resize(680, 480)

        root = QVBoxLayout(self)
        self.tabs = QTabWidget(self)
        root.addWidget(self.tabs)

        self._build_settings_tab()
        self._build_active_tab()
        self._build_export_tab()

        footer = QHBoxLayout()
        footer.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        self._load_global_settings()
        self._refresh_active_table()
        self._refresh_stats()

    # --- Tab 1: Settings (global) ---

    def _build_settings_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        # Snooze Timing
        trig_group = QGroupBox("Snooze Timing")
        form = QFormLayout(trig_group)

        delay_row = QHBoxLayout()
        self.spin_delay = QDoubleSpinBox()
        self._delay_multiplier = 1
        self.spin_delay.setDecimals(0)
        self.spin_delay.setRange(MIN_DELAY_SECS, MAX_DELAY_SECS)
        self.spin_delay.setMinimumWidth(110)
        self.combo_delay_unit = QComboBox()
        self.combo_delay_unit.setMinimumWidth(110)
        self.combo_delay_unit.addItem("seconds", 1)
        self.combo_delay_unit.addItem("minutes", 60)
        self.combo_delay_unit.addItem("hours", 3600)
        self.combo_delay_unit.currentIndexChanged.connect(self._on_delay_unit_changed)
        delay_row.addWidget(self.spin_delay, 1)
        delay_row.addWidget(self.combo_delay_unit, 1)
        form.addRow("Deferral duration (default 30 min):", delay_row)

        self.spin_overall_cap = QSpinBox()
        self.spin_overall_cap.setRange(0, MAX_SNOOZE_CAP)
        self.spin_overall_cap.setMinimumWidth(110)
        form.addRow("Snooze cap per cycle:", self.spin_overall_cap)
        cap_note = QLabel("A cap of 0 means unlimited.")
        cap_note.setWordWrap(True)
        form.addRow("", cap_note)

        layout.addWidget(trig_group)

        # Card Stage Eligibility
        elig_group = QGroupBox("Card Stage Eligibility")
        elig_layout = QFormLayout(elig_group)

        m_row = QHBoxLayout()
        self.m_new = QCheckBox("New")
        self.m_learn = QCheckBox("Learning")
        self.m_rev = QCheckBox("Review")
        self.m_relearn = QCheckBox("Relearning")
        for cb in (self.m_new, self.m_learn, self.m_rev, self.m_relearn):
            m_row.addWidget(cb)
        m_row.addStretch(1)
        elig_layout.addRow("Allow Snooze on:", m_row)

        layout.addWidget(elig_group)

        # Return Grading
        opt_group = QGroupBox("Return Grading")
        opt_layout = QVBoxLayout(opt_group)
        self.chk_restrict_manual = QCheckBox("Restrict snoozed returns to Again / Hard only")
        opt_layout.addWidget(self.chk_restrict_manual)
        layout.addWidget(opt_group)

        # Keybinds
        kb_group = QGroupBox("Keybinds")
        kb_form = QFormLayout(kb_group)
        self.key_snooze = QKeySequenceEdit()
        self.key_snooze.setMaximumSequenceLength(1)
        kb_form.addRow("Snooze current card (default W):", self.key_snooze)
        undo_note = QLabel(
            "Undo Snooze uses your configured Anki Undo shortcut (vanilla Anki: Ctrl+Z) and removes the snooze from history."
        )
        undo_note.setWordWrap(True)
        kb_form.addRow(undo_note)
        layout.addWidget(kb_group)

        # Limitations / behavior notice
        notice = QLabel(
            "Note: Snooze uses Anki's native bury system. Clicking Anki's Unbury button or crossing day rollover "
            "will also unbury snoozed cards. Cards snoozed on this computer and synced to another device will "
            "remain buried on that device until unburied or day rollover."
        )
        notice.setWordWrap(True)
        notice.setStyleSheet("opacity: 0.78; font-size: 11px;")
        layout.addWidget(notice)

        # Save button
        save_row = QHBoxLayout()
        save_row.addStretch(1)
        self.save_btn = QPushButton("Save Settings")
        self.save_btn.clicked.connect(self._save_global_settings)
        save_row.addWidget(self.save_btn)
        layout.addLayout(save_row)

        self.tabs.addTab(tab, "Settings")

    def _on_delay_unit_changed(self, _index: int = 0) -> None:
        seconds = self._get_delay_seconds()
        self._delay_multiplier = int(self.combo_delay_unit.currentData())
        mult = self._delay_multiplier
        # Four decimal places in hours preserve integer seconds on conversion back.
        self.spin_delay.setDecimals(0 if mult == 1 else 4)
        self.spin_delay.setRange(MIN_DELAY_SECS / mult, MAX_DELAY_SECS / mult)
        self.spin_delay.setValue(seconds / mult)

    def _set_delay_seconds(self, secs: int) -> None:
        if secs >= 3600 and secs % 3600 == 0:
            unit_idx = 2
        elif secs >= 60 and secs % 60 == 0:
            unit_idx = 1
        else:
            unit_idx = 0
        self.combo_delay_unit.setCurrentIndex(unit_idx)
        self.spin_delay.setValue(secs / self._delay_multiplier)

    def _get_delay_seconds(self) -> int:
        seconds = round(self.spin_delay.value() * self._delay_multiplier)
        return max(MIN_DELAY_SECS, min(MAX_DELAY_SECS, seconds))

    def _load_global_settings(self) -> None:
        if self.controller.store:
            policy, _ver = self.controller.get_global_policy()
            self._set_delay_seconds(policy.deferral_delay_secs)
            self.spin_overall_cap.setValue(policy.overall_cap)
            self.m_new.setChecked(policy.manual_eligibility.new)
            self.m_learn.setChecked(policy.manual_eligibility.learning)
            self.m_rev.setChecked(policy.manual_eligibility.review)
            self.m_relearn.setChecked(policy.manual_eligibility.relearning)
            self.chk_restrict_manual.setChecked(policy.restrict_grades_manual)
        shortcut = str(self.controller.config.get("shortcut_manual_snooze", "w"))
        self.key_snooze.setKeySequence(QKeySequence.fromString(shortcut, QKeySequence.SequenceFormat.PortableText))

    def _save_global_settings(self) -> None:
        if not self.controller.store:
            return
        policy = PresetPolicy(
            manual_enabled=True,
            auto_enabled=False,
            deferral_delay_secs=self._get_delay_seconds(),
            overall_cap=self.spin_overall_cap.value(),
            manual_eligibility=EligibilityMask(
                new=self.m_new.isChecked(),
                learning=self.m_learn.isChecked(),
                review=self.m_rev.isChecked(),
                relearning=self.m_relearn.isChecked(),
            ),
            restrict_grades_manual=self.chk_restrict_manual.isChecked(),
        )
        ver = self.controller.save_global_policy(policy)
        seq = self.key_snooze.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
        if not self.controller.update_snooze_shortcut(seq):
            showWarning("Snooze policy was saved. The keyboard shortcut could not be updated.")
            return
        self.controller.refresh_current_front()
        tooltip(f"Saved global Snooze settings (v{ver})")

    # --- Tab 2: Active Snoozes ---

    def _build_active_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Card ID", "Deck", "Trigger", "Count", "Status / Return", "Grades"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        btn_resolve = QPushButton("Resolve Snoozed Cards Now")
        btn_resolve.clicked.connect(self._on_resolve_now)
        btn_undo = QPushButton("Undo Latest Snooze")
        btn_undo.clicked.connect(self._on_undo_latest)
        btn_cancel_sel = QPushButton("Cancel Selected")
        btn_cancel_sel.clicked.connect(self._on_cancel_selected)
        btn_cancel_all = QPushButton("Cancel All")
        btn_cancel_all.clicked.connect(self._on_cancel_all)
        btn_reconcile = QPushButton("Reconcile and Refresh")
        btn_reconcile.clicked.connect(self._on_reconcile)

        for b in (btn_resolve, btn_undo, btn_cancel_sel, btn_cancel_all, btn_reconcile):
            btn_row.addWidget(b)
        layout.addLayout(btn_row)

        self.tabs.addTab(tab, "Active Snoozes")

    def _refresh_active_table(self) -> None:
        self.table.setRowCount(0)
        if not self.controller.store:
            return
        cycles = self.controller.store.list_active_cycles()
        owned_event_cycles = {
            claim.cycle_uuid for claim in self.controller.store.list_native_buries()
        }
        now_ms = now_utc_ms()
        self.table.setRowCount(len(cycles))
        for row_idx, c in enumerate(cycles):
            deck_name = str(c.deck_id)
            if mw and mw.col:
                try:
                    deck_name = mw.col.decks.name(c.deck_id)
                except Exception:
                    pass
            if c.has_manual_snooze and c.has_auto_snooze:
                trig = "Manual + Auto"
            elif c.has_auto_snooze:
                trig = "Auto"
            else:
                trig = "Manual"

            cid_item = QTableWidgetItem(str(c.card_id))
            cid_item.setData(1000, c.cycle_uuid)
            self.table.setItem(row_idx, 0, cid_item)
            self.table.setItem(row_idx, 1, QTableWidgetItem(deck_name))
            self.table.setItem(row_idx, 2, QTableWidgetItem(trig))
            self.table.setItem(row_idx, 3, QTableWidgetItem(str(c.snooze_count)))
            status = (
                _format_remaining(c.scheduled_resume_ts, now_ms)
                if c.cycle_uuid in owned_event_cycles else "Released or managed by Anki"
            )
            self.table.setItem(row_idx, 4, QTableWidgetItem(status))
            self.table.setItem(row_idx, 5, QTableWidgetItem("Again / Hard" if c.restrict_grades else "All"))

    def _on_resolve_now(self) -> None:
        count = self.controller.start_resolve_now_pass()
        if count > 0:
            self.accept()

    def _on_undo_latest(self) -> None:
        if self.controller.undo_latest_snooze():
            self.accept()

    def _on_cancel_selected(self) -> None:
        if not self.controller.store:
            return
        rows = self.table.selectionModel().selectedRows(0)
        requested = [index.data(1000) for index in rows if index.data(1000)]
        cancelled = self.controller.cancel_snoozes(requested)
        if cancelled:
            tooltip(f"Cancelled {cancelled} snooze(s).")
        self._refresh_active_table()
        self._refresh_stats()

    def _on_cancel_all(self) -> None:
        if not self.controller.store:
            return
        cycles = self.controller.store.list_active_cycles()
        count = self.controller.cancel_snoozes([c.cycle_uuid for c in cycles])
        tooltip(f"Cancelled {count} active snooze(s).")
        self._refresh_active_table()
        self._refresh_stats()

    def _on_reconcile(self) -> None:
        res = self.controller.reconcile()
        if res is not None:
            tooltip(f"Reconciled: {res}")
        self._refresh_active_table()
        self._refresh_stats()

    # --- Tab 3: Export & Diagnostics ---

    def _build_export_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        self.db_path_label = QLabel("")
        self.db_path_label.setWordWrap(True)
        self.stats_label = QLabel("")
        layout.addWidget(self.db_path_label)
        layout.addWidget(self.stats_label)

        self.chk_pseudo = QCheckBox("Pseudonymize identifiers in CSV and JSONL")
        self.chk_pseudo.setChecked(True)
        layout.addWidget(self.chk_pseudo)

        btn_row = QHBoxLayout()
        btn_sqlite = QPushButton("Export SQLite Snapshot (.sqlite)")
        btn_sqlite.clicked.connect(self._export_sqlite)
        btn_csv = QPushButton("Export CSV (.csv)")
        btn_csv.clicked.connect(self._export_csv)
        btn_jsonl = QPushButton("Export JSONL (.jsonl)")
        btn_jsonl.clicked.connect(self._export_jsonl)
        for b in (btn_sqlite, btn_csv, btn_jsonl):
            btn_row.addWidget(b)
        layout.addLayout(btn_row)

        note = QLabel(
            "SQLite snapshots contain raw data. CSV and JSONL pseudonymization uses fresh identifiers per export "
            "and retains timestamps and review details. Snooze history is local to this Anki profile."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch(1)

        self.tabs.addTab(tab, "Export Diagnostics")

    def _refresh_stats(self) -> None:
        if not self.controller.store:
            self.db_path_label.setText("No active profile database.")
            self.stats_label.setText("")
            return
        self.db_path_label.setText(f"Local file: {self.controller.store.db_path}")
        s = self.controller.store.summary_stats()
        self.stats_label.setText(
            f"Active snoozes: {s['active_cycles']}  |  Answered cycles: {s['answered_cycles']}  |  "
            f"Total snoozes: {s['total_snooze_events']}"
        )

    def _export_sqlite(self) -> None:
        if not self.controller.store:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export SQLite Snapshot", "snooze_log_snapshot.sqlite", "SQLite (*.sqlite *.db)")
        if not path:
            return
        try:
            self.controller.store.export_sqlite_snapshot(Path(path))
            showInfo(f"Exported consistent SQLite snapshot to:\n{path}")
        except Exception as exc:
            showWarning(f"Export failed: {exc}")

    def _export_csv(self) -> None:
        if not self.controller.store:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export Snooze Log CSV", "snooze_log.csv", "CSV (*.csv)")
        if not path:
            return
        try:
            self.controller.store.export_csv(Path(path), pseudonymous=self.chk_pseudo.isChecked())
            showInfo(f"Exported CSV to:\n{path}")
        except Exception as exc:
            showWarning(f"Export failed: {exc}")

    def _export_jsonl(self) -> None:
        if not self.controller.store:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export Snooze Log JSONL", "snooze_log.jsonl", "JSONL (*.jsonl)")
        if not path:
            return
        try:
            self.controller.store.export_jsonl(Path(path), pseudonymous=self.chk_pseudo.isChecked())
            showInfo(f"Exported JSONL to:\n{path}")
        except Exception as exc:
            showWarning(f"Export failed: {exc}")
