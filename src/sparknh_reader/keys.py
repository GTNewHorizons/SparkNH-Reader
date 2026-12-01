"""The spark tool's rebindable keys. A host lists them with its own: NH Workbench in its Keys settings."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class KeyAction:
    id: str  # also the terminal UI's binding id and the desktop UI's toolbar action
    label: str
    letter: str
    shortcut: str = ""  # "": none in the desktop UI
    shown_as: str = ""  # the action action_shown() knows it by, when not its id; "-": shown on every tab
    screen: str = ""  # "": the main window's tabs; "spark": the spark tool, whose keys clash only among themselves

    @property
    def shown(self) -> str:
        return self.shown_as or self.id


SCREEN = "spark"
# The desktop window's text report and call tree use the first four, NH Workbench's terminal UI all.
ACTIONS = [
    KeyAction("spark_calls", "spark: what the method calls", "t", screen=SCREEN),
    KeyAction("spark_callers", "spark: who calls the method", "c", screen=SCREEN),
    KeyAction("spark_summary", "spark: back to the summary", "s", screen=SCREEN),
    KeyAction("spark_copy", "spark: copy the report for an LLM", "y", screen=SCREEN),
    KeyAction("spark_window", "spark: pick a minute (terminal UI)", "w", screen=SCREEN),
    KeyAction("spark_thread", "spark: pick a thread (terminal UI)", "h", screen=SCREEN),
    KeyAction("spark_save", "spark: save the report (terminal UI)", "e", screen=SCREEN),
    KeyAction("spark_open", "spark: open another profile (terminal UI)", "o", screen=SCREEN),
    KeyAction("spark_reload", "spark: download again (terminal UI)", "r", screen=SCREEN),
    KeyAction("spark_compare", "spark: compare heap summaries (terminal UI)", "m", screen=SCREEN),
    KeyAction("spark_leave", "spark: close (terminal UI)", "q", screen=SCREEN),
]


def letter_error(letter: str) -> str | None:
    if len(letter) != 1 or not letter.isprintable() or letter.isspace():
        return f"Not a single key: {letter!r}"
    return None


def letters(overrides: Mapping[str, str], actions: Iterable[KeyAction] = ACTIONS) -> dict[str, str]:
    """Each action's letter, the valid overrides on top of the defaults."""
    return {a.id: k if (k := overrides.get(a.id)) and not letter_error(k) else a.letter for a in actions}
