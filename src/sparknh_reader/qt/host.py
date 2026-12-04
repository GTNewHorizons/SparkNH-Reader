"""What the spark window needs of the app it runs in: the standalone app, or an app that bundles the reader.

Optional: `open_settings(window)`. A host that has it gets a ⚙ button next to Load that calls it; after changing
the theme or text size it calls `window.restyle()`. A host with settings of its own leaves it out.

Optional: `fold_recursion() -> bool`, read each time a call tree or report is made: False shows each call of a deep
recursion on its own row; left out, they are folded. After changing it, the host calls `window.refold()`.
"""

import concurrent.futures
from collections.abc import Callable, Coroutine
from typing import Protocol

from PySide6.QtGui import QIcon


class Host(Protocol):
    theme_name: str  # a theme name from qt.theme
    title_suffix: str  # " - SparkNH Reader" standalone, or the host app's name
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
