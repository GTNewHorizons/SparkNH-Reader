"""Keeps every test away from the user's real folders and from the network.

The redirects hold for the whole session, not one test: the desktop app starts background work (refreshing the
installed skills and the Start menu shortcut, checking for updates) that can finish after a test has ended, and it
must still only find temporary folders then. Tests that patch one of these again get the session's value back.
"""

import pytest


@pytest.fixture(scope="session", autouse=True)
def isolated(tmp_path_factory):
    import sparknh_reader
    from sparknh_reader import shortcut, skill_install, update

    patch = pytest.MonkeyPatch()
    cache = tmp_path_factory.mktemp("cache")
    menu = tmp_path_factory.mktemp("menu")
    data = tmp_path_factory.mktemp("data") / "sparknh-reader"  # missing, as before the first menu entry is made
    home = tmp_path_factory.mktemp("home")
    patch.setattr(sparknh_reader, "_cache_dir", lambda: cache)  # saved profiles, update state
    patch.setattr(update, "latest_release", lambda: None)  # never PyPI or GitHub
    real_path = shortcut.path
    patch.setattr(shortcut, "path", lambda base=None: real_path(base or menu))  # never the real Start/app menu
    patch.setattr(shortcut, "_data_dir", lambda: data)
    patch.setattr(skill_install, "_home", lambda: home)  # never the real ~/.claude, ~/.agents, ~/.config/opencode
    for name in ("CLAUDE_CONFIG_DIR", "OPENCODE_CONFIG_DIR", "CODEX_HOME"):
        patch.delenv(name, raising=False)
    yield
    _close_qt()
    patch.undo()


def _close_qt() -> None:
    """Delete the windows and dialogs tests left open while Qt still runs. Left for the interpreter's exit, they
    are destroyed after the QApplication, which crashes the process after all tests passed (a segfault on Linux,
    a stray exit code on Windows)."""
    import sys

    widgets = sys.modules.get("PySide6.QtWidgets")
    app = widgets.QApplication.instance() if widgets else None
    if app is None:
        return
    from PySide6.QtCore import QCoreApplication, QEvent

    for widget in widgets.QApplication.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


@pytest.fixture(autouse=True)
def no_mcp_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never fetch the MCP mappings in tests: spark profiles keep their func_ names."""
    from sparknh_reader import spark

    monkeypatch.setattr(spark, "mcp_names", lambda minecraft: {})


@pytest.fixture(autouse=True)
def fresh_folders(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Each test starts empty: no cache, menu entry or skills (all still temporary, see `isolated`)."""
    import sparknh_reader
    from sparknh_reader import shortcut, skill_install

    cache, menu, home = tmp_path / "cache", tmp_path / "menu", tmp_path / "home"
    for folder in (cache, menu, home):
        folder.mkdir()
    data = tmp_path / "data" / "sparknh-reader"  # missing, as before the first menu entry is made
    monkeypatch.setattr(sparknh_reader, "_cache_dir", lambda: cache)
    real_path = shortcut.path
    monkeypatch.setattr(shortcut, "path", lambda base=None: real_path(base or menu))
    monkeypatch.setattr(shortcut, "_data_dir", lambda: data)
    monkeypatch.setattr(skill_install, "_home", lambda: home)
