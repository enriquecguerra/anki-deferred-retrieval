from __future__ import annotations

from aqt import mw
from aqt.qt import QAction

from .dialog import DeferredRetrievalDialog
from .reviewer_ui import SnoozeController

_controller: SnoozeController | None = None
_tools_action: QAction | None = None


def _open_dialog() -> None:
    if _controller is None:
        return
    dlg = DeferredRetrievalDialog(_controller, parent=mw)
    try:
        dlg.exec()
    finally:
        dlg.deleteLater()


def _insert_tools_action_in_addons_section(action: QAction) -> None:
    """Insert action alphabetically inside the bottom add-ons section of Tools (after Preferences)."""
    if mw is None or not hasattr(mw, "form") or not hasattr(mw.form, "menuTools"):
        return
    menu = mw.form.menuTools
    if action in menu.actions():
        menu.removeAction(action)
    actions = menu.actions()

    # Locate the built-in Preferences item, then the separator that begins the add-ons section
    pref_idx = -1
    for i, act in enumerate(actions):
        if act is getattr(mw.form, "actionPreferences", None) or act.text().replace("&", "").strip().lower() == "preferences":
            pref_idx = i
            break

    section_start = len(actions)
    if pref_idx >= 0:
        # Look for an existing separator right after Preferences
        if pref_idx + 1 < len(actions) and actions[pref_idx + 1].isSeparator():
            section_start = pref_idx + 2
        else:
            sep = menu.addSeparator()
            if pref_idx + 1 < len(actions):
                menu.removeAction(sep)
                menu.insertAction(actions[pref_idx + 1], sep)
            actions = menu.actions()
            section_start = actions.index(sep) + 1

    target_key = action.text().replace("&", "").strip().lower()
    for existing in actions[section_start:]:
        if existing.isSeparator():
            continue
        existing_key = existing.text().replace("&", "").strip().lower()
        if existing_key and target_key < existing_key:
            menu.insertAction(existing, action)
            return
    menu.addAction(action)


def _init_addon() -> None:
    global _controller, _tools_action
    if mw is None or _controller is not None:
        return
    cfg = mw.addonManager.getConfig(__name__) or {}
    _controller = SnoozeController(addon_config=cfg, addon_module_name=__name__)
    _controller.register_hooks()

    label = str(cfg.get("tools_menu_label", "Deferred Retrieval (Snooze)"))
    _tools_action = QAction(label, mw)
    _tools_action.triggered.connect(_open_dialog)
    _insert_tools_action_in_addons_section(_tools_action)
    # Reposition after other add-ons have registered their actions.
    mw.form.menuTools.aboutToShow.connect(lambda: _insert_tools_action_in_addons_section(_tools_action))


_init_addon()
