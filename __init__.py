from aqt import gui_hooks, mw
from aqt.qt import QAction

from .lib.config import ADDON_PACKAGE
from .lib.progress import (
    add_progress_to_deck_browser,
    invalidate_progress,
    mark_collection_changed,
    refresh_progress,
)
from .lib.settings import open_settings


def setup_menu() -> None:
    configure_action = QAction("Shinchoku: Configure", mw)
    configure_action.triggered.connect(open_settings)
    mw.form.menuTools.addAction(configure_action)

    refresh_action = QAction("Shinchoku: Sync now", mw)
    refresh_action.triggered.connect(lambda: refresh_progress(force=True))
    mw.form.menuTools.addAction(refresh_action)


gui_hooks.deck_browser_will_render_content.append(add_progress_to_deck_browser)
gui_hooks.profile_did_open.append(invalidate_progress)
gui_hooks.profile_will_close.append(invalidate_progress)
gui_hooks.operation_did_execute.append(mark_collection_changed)
setup_menu()
mw.addonManager.setConfigAction(ADDON_PACKAGE, open_settings)
