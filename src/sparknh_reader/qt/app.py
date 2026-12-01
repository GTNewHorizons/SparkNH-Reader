"""The standalone desktop app: `sparknh-reader-desktop [LINK|FILE]`, the spark window without NH Workbench.

Its settings are a small TOML file in the user's config folder (`config_path()`), all optional:

    theme = "nord"        # a Textual theme name, or "system" for Qt's own colours
    font_size = 12        # points
    [keys]
    spark_calls = "t"     # an action id from sparknh_reader.keys -> its letter
"""

import concurrent.futures
import logging
import logging.handlers
import sys
import tomllib
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from .. import app_name, cache_dir
from .. import keys as spark_keys
from . import theme as themes
from .asyncloop import AsyncLoop
from .window import SparkWindow

log = logging.getLogger(__name__)
TITLE = "SparkNH Reader"
APP_ID = "GTNewHorizons.SparkNHReader"  # Windows groups its taskbar entry and icon by this, not as Python's


@dataclass
class Settings:
    theme: str = themes.DEFAULT
    font_size: int = 0  # 0: the theme module's default
    keys: dict[str, str] = field(default_factory=dict)


def config_path() -> Path:
    from platformdirs import user_config_dir

    return Path(user_config_dir(app_name(), appauthor=False)) / "config.toml"


def load_settings(path: Path) -> tuple[Settings, list[str]]:
    """The settings in path (the defaults when it is missing), and what was wrong in it, for the user."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Settings(), []
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return Settings(), [f"{path} could not be read, the defaults are used: {e}"]
    problems = []
    settings = Settings()
    theme = data.get("theme", settings.theme)
    if isinstance(theme, str) and theme in themes.THEMES:
        settings.theme = theme
    else:
        problems.append(f"theme: {theme!r} is not one of {', '.join(themes.THEMES)}")
    size = data.get("font_size", 0)
    if isinstance(size, int) and not isinstance(size, bool) and 0 <= size <= 40:
        settings.font_size = size
    else:
        problems.append(f"font_size: {size!r} is not a number of points")
    keys = data.get("keys", {})
    known = {a.id for a in spark_keys.ACTIONS}
    for action, letter in keys.items() if isinstance(keys, dict) else ():
        if action not in known:
            problems.append(f"keys.{action}: no such action ({', '.join(sorted(known))})")
        elif not isinstance(letter, str) or (error := spark_keys.letter_error(letter)):
            problems.append(f"keys.{action}: {error if isinstance(letter, str) else 'not a letter'}")
        else:
            settings.keys[action] = letter
    return settings, problems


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

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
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
    settings, problems = load_settings(settings_path or config_path())
    themes.apply(app, themes.theme_name(settings.theme), settings.font_size)
    if problems:
        QMessageBox.warning(None, TITLE, "Some settings were left at their default:\n\n" + "\n".join(problems))
    host = StandaloneHost(settings)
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
