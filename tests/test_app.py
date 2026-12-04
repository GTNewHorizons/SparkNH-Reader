import os
import time

import pytest

pytest.importorskip("PySide6", reason="the desktop UI is an optional extra: uv sync --extra desktop")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402
from test_spark import profile_bytes  # noqa: E402

from sparknh_reader import spark  # noqa: E402
from sparknh_reader.qt import app as desktop  # noqa: E402
from sparknh_reader.qt import theme  # noqa: E402


def wait_for(condition, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        QApplication.processEvents()
        time.sleep(0.01)


def test_settings_default_when_missing(tmp_path):
    settings, problems = desktop.load_settings(tmp_path / "none.toml")
    assert settings == desktop.Settings() and problems == []


def test_settings_keep_what_is_valid(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        'theme = "nord"\nfont_size = 13\n[keys]\nspark_callers = "K"\nspark_copy = "too long"\nnope = "x"\n',
        encoding="utf-8",
    )
    settings, problems = desktop.load_settings(path)
    assert settings.theme == "nord" and settings.font_size == 13 and settings.keys == {"spark_callers": "K"}
    assert [p.split(":")[0] for p in problems] == ["keys.spark_copy", "keys.nope"]

    path.write_text('theme = "neon"\nfont_size = "big"\n', encoding="utf-8")
    settings, problems = desktop.load_settings(path)
    assert settings.theme == theme.DEFAULT and settings.font_size == 0 and len(problems) == 2

    path.write_text("theme = ", encoding="utf-8")
    settings, problems = desktop.load_settings(path)
    assert settings == desktop.Settings() and "could not be read" in problems[0]


def test_the_icon_loads():
    QApplication.instance() or QApplication([])
    assert not desktop.icon().isNull()


def test_the_window_opens_the_profile_given(tmp_path, monkeypatch):
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: (spark.parse(profile_bytes()), source))
    path = tmp_path / "config.toml"
    path.write_text('theme = "nord"\n[keys]\nspark_callers = "K"\n', encoding="utf-8")
    host, window = desktop.start(["sparknh-reader-desktop", "lag.sparkprofile"], path)
    try:
        assert window.windowTitle() == "spark profiles - SparkNH Reader"
        assert host.theme_name == "nord" and host.owns_updates
        assert host.key_letters()["spark_callers"] == "K"
        wait_for(lambda: window.text.startswith("# spark profile lag.sparkprofile"))
    finally:
        window.close()
        host.loop.stop()


def test_bad_settings_are_told(tmp_path, monkeypatch):
    told = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: told.append(text))
    path = tmp_path / "config.toml"
    path.write_text('theme = "neon"\n', encoding="utf-8")
    host, window = desktop.start(["sparknh-reader-desktop"], path)
    try:
        assert len(told) == 1 and "theme: 'neon'" in told[0] and host.theme_name == theme.DEFAULT
    finally:
        window.close()
        host.loop.stop()


def test_settings_save_and_load_back(tmp_path):
    from sparknh_reader.qt import settings as config

    path = tmp_path / "sub" / "config.toml"
    wanted = config.Settings(
        theme="dracula", font_size=14, keys={"spark_callers": "k", "spark_copy": '"'}, fold_recursion=False
    )
    config.save_settings(path, wanted)
    assert config.load_settings(path) == (wanted, [])
    config.save_settings(path, config.Settings())
    assert path.read_text(encoding="utf-8") == f'theme = "{theme.DEFAULT}"\n'


def test_settings_dialog(tmp_path):
    from PySide6.QtWidgets import QDialogButtonBox

    from sparknh_reader.qt import settings as config

    QApplication.instance() or QApplication([])
    start = config.Settings(keys={"spark_leave": "x", "spark_copy": "p"})  # spark_leave: the terminal UI's
    dialog = config.SettingsDialog(start, tmp_path / "config.toml", tmp_path / "cache")
    save = dialog.buttons.button(QDialogButtonBox.StandardButton.Save)
    assert dialog.letters["spark_copy"].text() == "p" and "spark_leave" not in dialog.letters
    dialog.theme.setCurrentIndex(dialog.theme.findData("nord"))
    dialog.font_size.setValue(13)
    dialog.letters["spark_calls"].setText("c")  # the default of spark_callers
    assert not save.isEnabled() and "'c'" in dialog.problem.text()
    dialog.letters["spark_callers"].setText("k")
    assert save.isEnabled() and dialog.problem.isHidden()
    dialog.letters["spark_copy"].setText("")  # back to its default: no longer stored
    assert dialog.chosen() == config.Settings(
        "nord", 13, {"spark_leave": "x", "spark_calls": "c", "spark_callers": "k"}
    )


def test_check_now_is_off_when_running_from_source(tmp_path, monkeypatch):
    from sparknh_reader import update
    from sparknh_reader.qt import settings as config

    QApplication.instance() or QApplication([])
    for source in (True, False):
        monkeypatch.setattr(update, "from_source", lambda source=source: source)
        dialog = config.SettingsDialog(
            config.Settings(), tmp_path / "c.toml", tmp_path / "cache", check_now=lambda: None
        )
        assert dialog.check_now.isEnabled() is not source


def test_the_cog_applies_and_saves_the_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: (spark.parse(profile_bytes()), source))
    path = tmp_path / "config.toml"
    host, window = desktop.start(["sparknh-reader-desktop", "lag.sparkprofile"], path)
    try:
        assert window.settings_button is not None and window.settings_button.isVisible()
        wait_for(lambda: window.digest is not None)
        opened = []

        def exec_(dialog):
            opened.append(dialog)
            dialog.theme.setCurrentIndex(dialog.theme.findData("gruvbox"))
            dialog.letters["spark_copy"].setText("p")
            dialog.fold_recursion.setChecked(False)
            return desktop.QDialog.DialogCode.Accepted

        monkeypatch.setattr(desktop.SettingsDialog, "exec", exec_)
        refolded = []
        monkeypatch.setattr(window, "refold", lambda: refolded.append(window.fold()))
        window.settings_button.click()
        assert refolded == [False]  # the call trees again, recursion unfolded
        assert len(opened) == 1 and host.theme_name == "gruvbox" and host.key_letters()["spark_copy"] == "p"
        assert window.ink().fg == QApplication.palette().text().color()  # painted with the new palette
        assert "(p)" in window.copy_button.text()
        assert 'theme = "gruvbox"' in path.read_text(encoding="utf-8")
        assert "fold_recursion = false" in path.read_text(encoding="utf-8")
    finally:
        window.close()
        host.loop.stop()
        theme.apply(QApplication.instance(), theme.DEFAULT)  # the app's palette, for the tests after this one


def test_hosts_without_settings_get_no_cog():
    from sparknh_reader.qt.window import SparkWindow

    class Bare(desktop.StandaloneHost):
        open_settings = None

    QApplication.instance() or QApplication([])
    host = Bare(desktop.Settings())
    window = SparkWindow(host)
    try:
        assert window.settings_button is None
    finally:
        window.close()
        host.loop.stop()
