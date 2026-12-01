import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sparknh_reader import shortcut, update
from sparknh_reader.cli import app

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Start menu shortcuts are Windows'")


def test_the_icons_ship_with_the_package():
    from importlib import resources

    icons = resources.files("sparknh_reader").joinpath("icons")
    ico = icons.joinpath("icon.ico").read_bytes()
    assert ico[:4] == b"\x00\x00\x01\x00" and int.from_bytes(ico[4:6], "little") >= 5  # an icon with several sizes
    assert icons.joinpath("icon.svg").read_text(encoding="utf-8").startswith("<svg")


def test_desktop_entry_quotes_the_launcher(tmp_path):
    from pathlib import PurePosixPath

    text = shortcut.desktop_entry(PurePosixPath('/home/a b/my "bin"/sparknh-reader-desktop'), tmp_path / "icon.svg")
    assert 'Exec="/home/a b/my \\"bin\\"/sparknh-reader-desktop" %f' in text
    assert "Name=SparkNH Reader" in text and f"Icon={tmp_path / 'icon.svg'}" in text and "Terminal=false" in text


def test_the_launcher_comes_from_the_uv_receipt_first(tmp_path, monkeypatch):
    exe = tmp_path / "sparknh-reader-desktop.exe"
    exe.write_text("")
    monkeypatch.setattr(update, "install_info", lambda: update.Install("pypi", ("desktop",), exe))
    assert shortcut.desktop_exe() == exe
    monkeypatch.setattr(update, "install_info", lambda: None)
    assert shortcut.desktop_exe() != exe  # this venv's own, or none


def test_no_launcher_no_entry(monkeypatch):
    monkeypatch.setattr(shortcut, "desktop_exe", lambda: None)
    if shortcut.supported():
        with pytest.raises(OSError, match="not installed"):
            shortcut.install()
    assert not shortcut.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="app menu entries are Linux'")
def test_linux_app_menu_entry(tmp_path):
    exe = tmp_path / "sparknh-reader-desktop"
    exe.write_text("")
    where = shortcut.install(exe=exe)
    assert where.name == "sparknh-reader.desktop" and f'Exec="{exe}"' in where.read_text()
    assert shortcut.exists() and shortcut.remove() and not shortcut.exists()


@windows_only
def test_windows_start_menu_shortcut(tmp_path):
    exe = Path(sys.prefix) / "Scripts" / "sparknh-reader-desktop.exe"
    where = shortcut.install(exe=exe)
    assert where.name == "SparkNH Reader.lnk" and shortcut.exists()
    read = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK); $s.TargetPath; $s.IconLocation"],
        env={**__import__("os").environ, "LNK": str(where)}, capture_output=True, text=True, check=True,
    )  # fmt: skip
    target, icon = read.stdout.splitlines()
    assert Path(target) == exe and icon.endswith("icon.ico,0") and Path(icon[:-2]).is_file()
    assert shortcut.remove() and not shortcut.exists() and not shortcut.remove()


def test_cli_install_shortcut(monkeypatch):
    runner = CliRunner()
    made = []
    monkeypatch.setattr(shortcut, "install", lambda: made.append(1) or Path("SparkNH Reader.lnk"))
    res = runner.invoke(app, ["install-shortcut"])
    assert res.exit_code == 0 and made and "Added SparkNH Reader to the" in res.output

    def fails():
        raise OSError("sparknh-reader-desktop is not installed")

    monkeypatch.setattr(shortcut, "install", fails)
    res = runner.invoke(app, ["install-shortcut"])
    assert res.exit_code == 1 and "not installed" in res.output
    monkeypatch.setattr(shortcut, "remove", lambda: False)
    assert "no entry to remove" in runner.invoke(app, ["install-shortcut", "--remove"]).output


@pytest.fixture
def qt():
    pytest.importorskip("PySide6", reason="the desktop UI is an optional extra: uv sync --extra desktop")
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.mark.skipif(not shortcut.supported(), reason="no menu entries on this system")
def test_first_start_offers_it_once_to_tool_installs(qt, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from sparknh_reader.qt import app as desktop

    asked, made = [], []
    monkeypatch.setattr(QMessageBox, "question", lambda *a: asked.append(a[2]) or QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(shortcut, "install", lambda: made.append(1))
    for install in (None, update.Install("url", ("desktop",), None), update.Install("url", ("desktop",), None)):
        monkeypatch.setattr(update, "install_info", lambda install=install: install)
        host, window = desktop.start(["sparknh-reader-desktop"], tmp_path / "config.toml")
        window.close()
        host.loop.stop()
    assert len(asked) == 1 and "to open it like any other app" in asked[0] and made == [1]  # not for a checkout


@pytest.mark.skipif(not shortcut.supported(), reason="no menu entries on this system")
def test_settings_button_adds_and_removes_it(qt, tmp_path, monkeypatch):
    from sparknh_reader.qt.settings import Settings, SettingsDialog

    entry = shortcut.path()
    monkeypatch.setattr(shortcut, "install", lambda: entry.write_text("") or entry)
    dialog = SettingsDialog(Settings(), tmp_path / "config.toml", tmp_path / "cache")
    assert dialog.shortcut_button.text().startswith("Add to the")
    dialog.shortcut_button.click()
    assert shortcut.exists() and dialog.shortcut_button.text().startswith("Remove from the")
    dialog.shortcut_button.click()
    assert not shortcut.exists() and dialog.shortcut_button.text().startswith("Add to the")
