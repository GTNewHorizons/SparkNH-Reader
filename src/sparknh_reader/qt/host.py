"""What the spark window needs of the app it runs in: NH Workbench's main window, or the standalone app.

Optional: `open_settings(window)`. A host that has it gets a ⚙ button next to Load that calls it; after changing
the theme or text size it calls `window.restyle()`. NH Workbench leaves it out: it has its own Settings.
"""

import concurrent.futures
from collections.abc import Callable, Coroutine
from typing import Protocol

from PySide6.QtGui import QIcon


class Host(Protocol):
    theme_name: str  # a theme name from qt.theme
    title_suffix: str  # " - NH Workbench", or "" standalone
    owns_updates: bool  # False: the host updates the package, so the window shows no update UI

    def submit(self, coro: Coroutine) -> concurrent.futures.Future:
        """Run coro on the asyncio thread."""
        ...

    def post(self, fn: Callable[[], None]) -> None:
        """Run fn on the Qt thread, from any thread."""
        ...

    def key_letters(self) -> dict[str, str]:
        """Spark action id -> its letter (keys.ACTIONS), read each time: a change applies at once."""
        ...

    def icon(self) -> QIcon: ...
