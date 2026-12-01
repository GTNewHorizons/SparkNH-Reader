"""The standalone desktop app: `sparknh-reader-desktop [LINK|FILE]`, the spark window without NH Workbench.

Its settings (theme, text size, keys) are a TOML file in the user's config folder, set with the ⚙ button: see
qt.settings.
"""

import concurrent.futures
import logging
import logging.handlers
import sys
from collections.abc import Callable, Coroutine
from importlib import resources
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from .. import app_name, cache_dir
from .. import keys as spark_keys
from . import theme as themes
from .asyncloop import AsyncLoop
from .settings import Settings, SettingsDialog, load_settings, save_settings
from .window import SparkWindow

log = logging.getLogger(__name__)
TITLE = "SparkNH Reader"
APP_ID = "GTNewHorizons.SparkNHReader"  # Windows groups its taskbar entry and icon by this, not as Python's


def config_path() -> Path:
    from platformdirs import user_config_dir

    return Path(user_config_dir(app_name(), appauthor=False)) / "config.toml"


class _Bridge(QObject):
    """Runs functions on the Qt thread when asked from any thread."""

    call = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.call.connect(lambda fn: fn())


def icon() -> QIcon:
    return QIcon(str(resources.files(__package__).joinpath("icon.svg")))


class StandaloneHost:
    """What the spark window needs (qt.host.Host), without an app around it: its own asyncio loop and settings."""

    title_suffix = f" - {TITLE}"
    owns_updates = True

    def __init__(self, settings: Settings, settings_path: Path | None = None) -> None:
        self.settings = settings
        self.settings_path = settings_path or config_path()
        self.theme_name = themes.theme_name(settings.theme)
        self.loop = AsyncLoop()
        self.bridge = _Bridge()
        self._icon = icon()

    def submit(self, coro: Coroutine) -> concurrent.futures.Future:
        return self.loop.submit(coro)

    def post(self, fn: Callable[[], None]) -> None:
        try:
            self.bridge.call.emit(fn)
        except RuntimeError:  # the app is closing: nothing left to show it in
            pass

    def key_letters(self) -> dict[str, str]:
        return spark_keys.letters(self.settings.keys)

    def icon(self) -> QIcon:
        return self._icon

    def open_settings(self, window: SparkWindow) -> None:
        dialog = SettingsDialog(self.settings, self.settings_path, cache_dir(), window)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.apply(dialog.chosen(), window)

    def apply(self, settings: Settings, window: SparkWindow) -> None:
        """Use the settings from now on, in the open window too, and save them."""
        self.settings = settings
        self.theme_name = themes.theme_name(settings.theme)
        themes.apply(QApplication.instance(), self.theme_name, settings.font_size)
        window.restyle()
        try:
            save_settings(self.settings_path, settings)
        except OSError as e:
            QMessageBox.warning(window, TITLE, f"The settings apply until the app closes, but could not be saved: {e}")


def setup_logging() -> Path:
    """Log warnings and errors to gui.log in the cache folder: started from a shortcut, the app has no console."""
    folder = cache_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "gui.log"
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    handler.setLevel(logging.WARNING)
    logging.getLogger().addHandler(handler)

    def unhandled(kind, error, trace) -> None:
        log.critical("unhandled error", exc_info=(kind, error, trace))
        sys.__excepthook__(kind, error, trace)

    sys.excepthook = unhandled
    return path


def start(argv: list[str], settings_path: Path | None = None) -> tuple[StandaloneHost, SparkWindow]:
    """Set the app up and open the window, loading the link or file given on the command line, if any."""
    app = QApplication.instance() or QApplication(argv)
    app.setApplicationName(TITLE)
    app.setStyle("Fusion")  # looks the same on Windows, Linux and macOS
    app.setWindowIcon(icon())
    path = settings_path or config_path()
    settings, problems = load_settings(path)
    themes.apply(app, themes.theme_name(settings.theme), settings.font_size)
    if problems:
        QMessageBox.warning(None, TITLE, "Some settings were left at their default:\n\n" + "\n".join(problems))
    host = StandaloneHost(settings, path)
    window = SparkWindow(host)
    window.show()
    if len(argv) > 1:
        window.source.setEditText(argv[1])
        window.load()
    return host, window


def run(argv: list[str]) -> int:
    setup_logging()
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    host, _window = start(argv)
    try:
        return QApplication.instance().exec()
    finally:
        host.loop.stop()


def main() -> None:
    """Entry point of sparknh-reader-desktop."""
    raise SystemExit(run(sys.argv))


if __name__ == "__main__":  # python -m sparknh_reader.qt.app, as the PyCharm run configuration starts it
    main()
