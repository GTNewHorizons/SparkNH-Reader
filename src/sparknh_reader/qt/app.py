"""The standalone desktop app: `sparknh-reader-desktop [LINK|FILE]`, the spark window as an app of its own.

Its settings (theme, text size, keys, updates) are a TOML file in the user's config folder, set with the ⚙ button:
see qt.settings. It looks for a newer version at start, at most once a day, and offers it in a bar (see update).
"""

import asyncio
import concurrent.futures
import logging
import logging.handlers
import os
import sys
from collections.abc import Callable, Coroutine
from importlib import resources
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton

from .. import app_name, cache_dir, shortcut, skill_install, update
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
    return QIcon(str(resources.files("sparknh_reader").joinpath("icons", "icon.svg")))


class UpdateBar(QFrame):
    """The offer of a newer version, above the window's contents."""

    def __init__(self, release: update.Release, on_update: Callable[[], None], on_skip: Callable[[], None]) -> None:
        super().__init__()
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.label = QLabel(f"SparkNH Reader {release.version} is out (this is {update.current_version()}).")
        notes = QPushButton("What's new")
        notes.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(release.notes_url)))
        self.update_button = QPushButton("Update")
        self.update_button.setDefault(True)
        self.update_button.clicked.connect(on_update)
        self.skip_button = QPushButton("Skip this version")
        self.skip_button.clicked.connect(on_skip)
        close = QPushButton("✕")
        close.setFlat(True)
        close.setToolTip("Not now: asked again at the next start")
        close.clicked.connect(self.hide)
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 4, 4, 4)
        row.addWidget(self.label, 1)
        for button in (notes, self.update_button, self.skip_button, close):
            row.addWidget(button)


def _show_text(parent, title: str, intro: str, text: str) -> None:
    """A message whose details can be selected and copied (a command, a log)."""
    box = QMessageBox(QMessageBox.Icon.Information, title, intro, QMessageBox.StandardButton.Ok, parent)
    box.setInformativeText(text)
    box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    box.exec()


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

    def fold_recursion(self) -> bool:
        return self.settings.fold_recursion

    def icon(self) -> QIcon:
        return self._icon

    def open_settings(self, window: SparkWindow) -> None:
        check = (lambda: self.check_updates(window, forced=True)) if self.owns_updates else None
        dialog = SettingsDialog(self.settings, self.settings_path, cache_dir(), window, check)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.apply(dialog.chosen(), window)

    # --- updates

    def check_updates(self, window: SparkWindow, forced: bool = False) -> None:
        """Look for a newer version in the background; offer it in a bar. Forced, also say when there is none."""

        def done(future: concurrent.futures.Future) -> None:
            if future.cancelled():
                return
            if error := future.exception():
                log.warning("update check failed: %s", error)
                if forced:
                    self.post(lambda: QMessageBox.warning(window, TITLE, f"Could not check for updates: {error}"))
                return
            release, reached = future.result() if forced else (future.result(), True)
            self.post(lambda: self._checked(window, release, reached, forced))

        work = update.check_now if forced else update.check
        self.submit(asyncio.to_thread(work)).add_done_callback(done)

    def _checked(self, window: SparkWindow, release: update.Release | None, reached: bool, forced: bool) -> None:
        if release is not None:
            window.show_banner(
                UpdateBar(release, lambda: self.update_to(release, window), lambda: self._skip(release, window))
            )
        elif forced and not reached:
            QMessageBox.warning(window, TITLE, update.NOT_FOUND)
        elif forced:
            QMessageBox.information(window, TITLE, f"SparkNH Reader {update.current_version()} is the newest version.")

    def _skip(self, release: update.Release, window: SparkWindow) -> None:
        update.skip(release)
        window.show_banner(None)

    def update_to(self, release: update.Release, window: SparkWindow) -> None:
        """Install the release the way this copy was installed: the app closes, updates and starts again."""
        install, uv = update.install_info(), update.find_uv()
        command = update.install_command(install, release, uv) if install and uv else None
        if command is None:
            intro = "This copy can't update itself." if uv or install is None else "uv is not on the PATH."
            _show_text(window, TITLE, intro, update.manual_steps(release, install))
            return
        answer = QMessageBox.question(
            window, TITLE, f"Update to {release.version}? The app closes, updates, and starts again in a moment."
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        restart, restart_env = update.restart_command() or (None, {})
        update.start_helper(command, restart, os.getpid(), restart_env)
        QApplication.instance().quit()

    def apply(self, settings: Settings, window: SparkWindow) -> None:
        """Use the settings from now on, in the open window too, and save them."""
        refold = settings.fold_recursion != self.settings.fold_recursion
        self.settings = settings
        self.theme_name = themes.theme_name(settings.theme)
        themes.apply(QApplication.instance(), self.theme_name, settings.font_size)
        window.restyle()
        if refold:
            window.refold()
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


def offer_shortcut(window: SparkWindow) -> None:
    """Once, for a uv tool install without one: offer the menu entry (a checkout's venv is never asked)."""
    marker = cache_dir() / "shortcut-offered"
    if not shortcut.supported() or marker.exists() or shortcut.exists() or update.install_info() is None:
        return
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        return  # it would be asked at every start
    menu = shortcut.menu_name()
    answer = QMessageBox.question(
        window, TITLE, f"Add {TITLE} to the {menu}, to open it like any other app?\n\n(Settings ⚙ can do it later.)"
    )
    if answer == QMessageBox.StandardButton.Yes:
        try:
            shortcut.install()
            window._say(f"Added {TITLE} to the {menu}.")
        except OSError as e:
            QMessageBox.warning(window, TITLE, f"Could not add it to the {menu}: {e}")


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
    if (result := update.last_result()) is not None:
        worked, log_text = result
        if worked:
            window._say(f"Updated to SparkNH Reader {update.current_version()}.")
        else:
            _show_text(window, TITLE, "The update failed: this is still the version from before.", log_text[-3000:])
    offer_shortcut(window)
    if len(argv) > 1:
        window.source.setEditText(argv[1])
        window.load()
    if settings.check_updates and not update.from_source():  # a checkout updates by pulling: no bar at each start
        host.check_updates(window)
    # After an update: the Windows shortcut may start a Python that moved, installed skills may have older instructions
    for name, work in (
        ("shortcut", shortcut.refresh),
        ("skills", lambda: skill_install.refresh_if_updated(update.current_version(), cache_dir() / "skills-version")),
    ):
        future = host.submit(asyncio.to_thread(work))
        future.add_done_callback(
            lambda f, name=name: f.cancelled() or not f.exception() or log.warning("%s: %s", name, f.exception())
        )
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
