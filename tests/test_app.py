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
