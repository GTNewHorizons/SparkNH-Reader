"""The standalone app's settings: the TOML file, and the dialog its ⚙ button opens.

The file is in the user's config folder, all of it optional:

    theme = "nord"        # a Textual theme name, or "system" for Qt's own colours
    font_size = 12        # points; 0 or left out: the default
    check_updates = false # don't look for a newer version at start (it does, at most once a day)
    fold_recursion = false # show each call of a deep recursion on its own row
    [keys]
    spark_calls = "t"     # an action id from sparknh_reader.keys -> its letter

Saving from the dialog writes the file anew: comments in it are not kept.
"""

import json
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .. import keys as spark_keys
from .. import shortcut, skill_install, update
from . import theme as themes

# The keys the desktop window uses; the rest are for a terminal UI.
DESKTOP_KEYS = [a for a in spark_keys.ACTIONS if "(terminal UI)" not in a.label]
REPO = "https://github.com/GTNewHorizons/SparkNH-Reader"


@dataclass
class Settings:
    theme: str = themes.DEFAULT
    font_size: int = 0  # 0: the theme module's default
    keys: dict[str, str] = field(default_factory=dict)
    check_updates: bool = True  # at start, at most once a day
    fold_recursion: bool = True  # a method calling itself more than 10 calls deep is one row in call trees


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
    for name in ("check_updates", "fold_recursion"):
        value = data.get(name, True)
        if isinstance(value, bool):
            setattr(settings, name, value)
        else:
            problems.append(f"{name}: {value!r} is not true or false")
    keys = data.get("keys", {})
    known = {a.id for a in spark_keys.ACTIONS}
    for action, letter in keys.items() if isinstance(keys, dict) else ():
        if action not in known:
            problems.append(f"keys.{action}: no such action ({', '.join(sorted(known))})")
        elif not isinstance(letter, str):
            problems.append(f"keys.{action}: not a letter")
        elif error := spark_keys.letter_error(letter):
            problems.append(f"keys.{action}: {error}")
        else:
            settings.keys[action] = letter
    return settings, problems


def save_settings(path: Path, settings: Settings) -> None:
    """Write the settings that differ from the defaults (raises OSError)."""
    lines = [f"theme = {json.dumps(settings.theme)}"]  # a JSON string is a valid TOML basic string
    if settings.font_size:
        lines.append(f"font_size = {settings.font_size}")
    if not settings.check_updates:
        lines.append("check_updates = false")
    if not settings.fold_recursion:
        lines.append("fold_recursion = false")
    if settings.keys:
        lines += ["", "[keys]", *(f"{action} = {json.dumps(k)}" for action, k in sorted(settings.keys.items()))]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def version() -> str:
    # A checkout's installed metadata keeps the version of its last sync
    return "(running from source)" if update.from_source() else update.current_version()


def open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


class SettingsDialog(QDialog):
    """Theme, text size, keys and updates, plus the folders the app keeps its files in. `chosen()` once accepted.

    `check_now`, when given, is what the "Check now" button runs (the host's update check)."""

    def __init__(
        self,
        settings: Settings,
        config_file: Path,
        cache: Path,
        parent: QWidget | None = None,
        check_now: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings - SparkNH Reader")
        self.settings = settings

        self.theme = QComboBox()
        for name, label in themes.THEMES.items():
            self.theme.addItem(label, name)
        self.theme.setCurrentIndex(max(0, self.theme.findData(themes.theme_name(settings.theme))))
        self.font_size = QSpinBox()
        self.font_size.setRange(0, 40)
        self.font_size.setSuffix(" pt")
        self.font_size.setSpecialValueText(f"Default ({themes.FONT_SIZE} pt)")
        self.font_size.setValue(settings.font_size)
        look = QGroupBox("Appearance")
        form = QFormLayout(look)
        form.addRow("Theme", self.theme)
        form.addRow("Text size", self.font_size)
        self.fold_recursion = QCheckBox("Fold a method that calls itself more than 10 calls deep into one row")
        self.fold_recursion.setToolTip("In call trees and reports; off, each call of a recursion gets its own row")
        self.fold_recursion.setChecked(settings.fold_recursion)
        form.addRow("Call trees", self.fold_recursion)

        self.letters: dict[str, QLineEdit] = {}
        keys = QGroupBox("Keys")
        form = QFormLayout(keys)
        for action in DESKTOP_KEYS:
            edit = QLineEdit(settings.keys.get(action.id, ""))
            edit.setMaxLength(1)
            edit.setPlaceholderText(action.letter)
            edit.setFixedWidth(edit.fontMetrics().horizontalAdvance("MM") + 16)
            edit.textChanged.connect(self._check)
            self.letters[action.id] = edit
            label = action.label.removeprefix("spark: ")
            form.addRow(label[:1].upper() + label[1:], edit)  # not capitalize(): it would make LLM "llm"
        self.problem = QLabel()
        self.problem.setStyleSheet(f"color: {themes.WARNING};")
        self.problem.hide()
        form.addRow(self.problem)

        folders = QGroupBox("Files")
        row = QHBoxLayout(folders)
        settings_folder = QPushButton("Open the settings folder")
        settings_folder.setToolTip(str(config_file.parent))
        settings_folder.clicked.connect(lambda: open_folder(config_file.parent))
        cache_folder = QPushButton("Open the saved profiles folder")
        cache_folder.setToolTip(str(cache / "spark"))
        cache_folder.clicked.connect(lambda: open_folder(cache / "spark"))
        row.addWidget(settings_folder)
        row.addWidget(cache_folder)
        row.addStretch(1)
        self.shortcut_button: QPushButton | None = None
        if shortcut.supported():
            self.shortcut_button = QPushButton()
            self.shortcut_button.clicked.connect(self._toggle_shortcut)
            self._show_shortcut()
            row.addWidget(self.shortcut_button)

        updates = QGroupBox("Updates")
        row = QHBoxLayout(updates)
        self.check_updates = QCheckBox("Look for a newer version at start (once a day at most)")
        self.check_updates.setChecked(settings.check_updates)
        row.addWidget(self.check_updates, 1)
        self.check_now: QPushButton | None = None
        if check_now is not None:
            self.check_now = QPushButton("Check now")
            self.check_now.clicked.connect(check_now)
            if update.from_source():
                self.check_now.setEnabled(False)
                self.check_now.setToolTip("Running from source: pull to update")
            row.addWidget(self.check_now)

        agents = QGroupBox("Coding agents")
        column = QVBoxLayout(agents)
        intro = QLabel(
            f"The {skill_install.SKILL} skill lets these agents read a spark link pasted in any project, with this "
            "app's reports instead of the web page. Claude Code and OpenCode also get a /spark command."
        )
        intro.setWordWrap(True)  # above the form, not a row of it: a wrapped label spanning a row gets cut off
        column.addWidget(intro)
        form = QFormLayout()
        column.addLayout(form)
        self.agent_states: dict[str, QLabel] = {}
        self.agent_buttons: dict[str, QPushButton] = {}
        self.update_buttons: dict[str, QPushButton] = {}
        for agent, title in skill_install.AGENTS.items():
            state, button, renew = QLabel(), QPushButton(), QPushButton("Update")
            button.clicked.connect(lambda _=False, agent=agent: self._toggle_skill(agent))
            renew.clicked.connect(lambda _=False, agent=agent: self._update_skill(agent))
            self.agent_states[agent], self.agent_buttons[agent], self.update_buttons[agent] = state, button, renew
            line = QHBoxLayout()
            line.addWidget(state, 1)
            line.addWidget(renew)
            line.addWidget(button)
            form.addRow(title, line)
            self._show_skill(agent)

        about = QLabel(f'SparkNH Reader {version()} · <a href="{REPO}">{REPO.removeprefix("https://")}</a>')
        about.setOpenExternalLinks(True)
        about.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        for widget in (look, keys, updates, agents, folders, about, self.buttons):
            layout.addWidget(widget)

    def _show_skill(self, agent: str) -> None:
        found = skill_install.state(agent)
        self.update_buttons[agent].setVisible(found == "outdated")
        if found == "outdated":
            state, action = "Installed, older than this app's", "Remove"
        elif found == "newer":
            state, action = "Installed by a newer SparkNH Reader", "Remove"
        elif found == "current":
            state, action = "Installed", "Remove"
        else:
            state = "Not installed" if skill_install.found(agent) else "Not installed (not found on this computer)"
            action = "Install"
        self.agent_states[agent].setText(state)
        self.agent_buttons[agent].setText(action)
        self.agent_buttons[agent].setToolTip(str(skill_install.skills_dir(agent) / skill_install.SKILL))

    def _toggle_skill(self, agent: str) -> None:
        """Install or remove the skill at once: like the menu entry, not a setting that Save or Cancel applies to."""
        try:
            if skill_install.installed(agent):
                skill_install.uninstall(agent)
            else:
                skill_install.install(agent=agent)
        except OSError as e:
            QMessageBox.warning(
                self, self.windowTitle(), f"Could not change the skill for {skill_install.AGENTS[agent]}: {e}"
            )
        self._show_skill(agent)

    def _update_skill(self, agent: str) -> None:
        try:
            skill_install.update_skill(agent)
        except OSError as e:
            QMessageBox.warning(
                self, self.windowTitle(), f"Could not update the skill for {skill_install.AGENTS[agent]}: {e}"
            )
        self._show_skill(agent)

    def _show_shortcut(self) -> None:
        there = shortcut.exists()
        self.shortcut_button.setText(f"{'Remove from' if there else 'Add to'} the {shortcut.menu_name()}")
        self.shortcut_button.setToolTip(str(shortcut.path()))

    def _toggle_shortcut(self) -> None:
        """Add or remove the menu entry at once: it isn't a setting that Save or Cancel applies to."""
        if shortcut.exists():
            shortcut.remove()
        else:
            try:
                shortcut.install()
            except OSError as e:
                QMessageBox.warning(self, self.windowTitle(), f"Could not add it to the {shortcut.menu_name()}: {e}")
        self._show_shortcut()

    def _letters(self) -> dict[str, str]:
        """Each desktop action's letter as typed, its default when left empty."""
        return {a.id: self.letters[a.id].text() or a.letter for a in DESKTOP_KEYS}

    def _check(self) -> None:
        """Two actions on one key can't both work: say so, and keep Save off until it is fixed."""
        by_letter: dict[str, list[str]] = {}
        for action, letter in self._letters().items():
            by_letter.setdefault(letter, []).append(action)
        clashes = [letter for letter, actions in by_letter.items() if len(actions) > 1]
        if clashes:
            self.problem.setText(f"More than one action on {', '.join(repr(k) for k in clashes)}")
        self.problem.setVisible(bool(clashes))
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(not clashes)

    def chosen(self) -> Settings:
        """The settings as picked: keys only where they differ from the defaults, others kept as they were."""
        keys = {k: v for k, v in self.settings.keys.items() if k not in self.letters}  # the terminal UI's
        defaults = {a.id: a.letter for a in DESKTOP_KEYS}
        keys |= {action: letter for action, letter in self._letters().items() if letter != defaults[action]}
        return replace(
            self.settings,
            theme=self.theme.currentData(),
            font_size=self.font_size.value(),
            keys=keys,
            check_updates=self.check_updates.isChecked(),
            fold_recursion=self.fold_recursion.isChecked(),
        )
