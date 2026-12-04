import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

import sparknh_reader
from sparknh_reader import update
from sparknh_reader.cli import app

NEW = update.Release(
    "9.0.0", "https://example.invalid/notes", "https://example.invalid/sparknh_reader-9.0.0.whl", False
)
REAL_LATEST_RELEASE = update.latest_release  # taken before conftest keeps the tests off the network


def test_versions_sort_as_pep_440_says():
    order = ["1.0.dev1", "1.0a1", "1.0b2", "1.0rc1", "1.0", "1.0.post1", "1.0.1", "1.1.0.dev0", "1.10"]
    keys = [update.version_key(v) for v in order]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)
    assert update.version_key("1.0") == update.version_key("1.0.0")
    assert update.is_newer("1.2.0", "v1.1.9") and not update.is_newer("1.2.0", "1.2.0")
    assert not update.is_newer("nonsense", "1.0") and update.version_key("1.0-snapshot") is None


def _github(tag: str, version: str, prerelease: bool = False, draft: bool = False) -> dict:
    return {
        "tag_name": tag,
        "prerelease": prerelease,
        "draft": draft,
        "html_url": f"https://github.com/x/releases/tag/{tag}",
        "assets": [
            {"name": f"sparknh_reader-{version}.tar.gz", "browser_download_url": f"https://x/{version}.tar.gz"},
            {"name": f"sparknh_reader-{version}-py3-none-any.whl", "browser_download_url": f"https://x/{version}.whl"},
        ],
    }


def test_latest_release_from_pypi_else_github(monkeypatch):
    import urllib.error

    pages = {
        update.PYPI_JSON: urllib.error.HTTPError(update.PYPI_JSON, 404, "Not Found", {}, None),
        update.GITHUB_RELEASES: [  # newest first, as GitHub lists them; one draft, never offered
            _github("1.2.0-pre", "1.2.0rc0", prerelease=True),
            _github("1.3.0", "1.3.0", draft=True),
            _github("1.1.0", "1.1.0"),
            _github("1.1.0-pre", "1.1.0rc0", prerelease=True),
        ],
    }

    def get(url):
        page = pages[url]
        if isinstance(page, Exception):
            raise page
        return page

    monkeypatch.setattr(update, "_get_json", get)
    # A stable copy is offered stable releases; a prerelease copy also prereleases, with the normalised version
    assert REAL_LATEST_RELEASE(prereleases=False) == update.Release(
        "1.1.0", "https://github.com/x/releases/tag/1.1.0", "https://x/1.1.0.whl", False
    )
    assert REAL_LATEST_RELEASE(prereleases=True).version == "1.2.0rc0"
    monkeypatch.setattr(update, "current_version", lambda: "1.1.0rc0")
    assert REAL_LATEST_RELEASE().version == "1.2.0rc0"  # it follows what runs
    pages[update.GITHUB_RELEASES] = [_github("1.0.0-pre", "1.0.0rc0", prerelease=True)]
    assert REAL_LATEST_RELEASE(prereleases=False) is None  # only prereleases out: nothing for a stable copy

    pages[update.PYPI_JSON] = {
        "releases": {
            "1.2.0": [{"packagetype": "sdist", "url": "s"}, {"packagetype": "bdist_wheel", "url": "w"}],
            "1.3.0": [{"packagetype": "bdist_wheel", "url": "yanked", "yanked": True}],
            "1.4.0rc1": [{"packagetype": "bdist_wheel", "url": "pre"}],
        },
    }
    assert REAL_LATEST_RELEASE(prereleases=False) == update.Release("1.2.0", f"{update.REPO}/releases", "w", True)
    assert REAL_LATEST_RELEASE(prereleases=True).wheel_url == "pre"
    pages[update.PYPI_JSON] = pages[update.GITHUB_RELEASES] = urllib.error.URLError("offline")
    assert REAL_LATEST_RELEASE() is None


def test_prereleases_are_told_apart():
    assert all(update.is_prerelease(v) for v in ("1.0rc0", "1.0a1", "1.0b2", "1.0.dev3", "1.0rc1.dev1"))
    assert not any(update.is_prerelease(v) for v in ("1.0", "1.0.0", "1.0.post1", "nonsense"))


def test_checks_once_a_day_and_skips(monkeypatch):
    asked = []
    monkeypatch.setattr(update, "latest_release", lambda: asked.append(1) or NEW)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.0")
    assert update.check(now=1000) == NEW and len(asked) == 1
    assert update.check(now=1000 + 3600) == NEW and len(asked) == 1  # remembered
    update.skip(NEW)
    assert update.check(now=1000 + 7200) is None
    assert update.check_now(now=1000 + 7200) == (NEW, True) and len(asked) == 2  # asked for: offered anyway
    assert update.check(now=1000 + update.CHECK_EVERY + 7200) is None and len(asked) == 3  # a day on: still skipped
    monkeypatch.setattr(update, "current_version", lambda: "9.0.0")
    assert update.check_now() == (None, True)
    monkeypatch.setattr(update, "latest_release", lambda: None)
    assert update.check_now() == (None, False)


def _receipt(tmp_path: Path, requirement: str) -> Path:
    (tmp_path / "uv-receipt.toml").write_text(
        f"[tool]\nrequirements = [{requirement}]\nentrypoints = [\n"
        '    { name = "sparknh-reader", install-path = "/bin/sparknh-reader" },\n'
        '    { name = "sparknh-reader-desktop", install-path = "/bin/sparknh-reader-desktop" },\n'
        "]\n",
        encoding="utf-8",
    )
    return tmp_path


def test_install_info_reads_the_uv_receipt(tmp_path):
    assert update.install_info(tmp_path) is None  # a venv, pip, uvx: no receipt
    url = _receipt(tmp_path, '{ name = "sparknh-reader", extras = ["desktop"], url = "https://x/a.whl" }')
    assert update.install_info(url) == update.Install("url", ("desktop",), Path("/bin/sparknh-reader-desktop"))
    _receipt(tmp_path, '{ name = "sparknh-reader", extras = ["desktop"] }')
    assert update.install_info(tmp_path).source == "pypi"
    _receipt(tmp_path, '{ name = "sparknh-reader", editable = "C:/src/SparkNH-Reader" }')
    assert update.install_info(tmp_path).source == "checkout"
    _receipt(tmp_path, '{ name = "something-else" }')
    assert update.install_info(tmp_path) is None


def test_the_install_command_follows_how_it_was_installed():
    from_url = update.Install("url", ("desktop",), None)
    assert update.install_command(update.Install("pypi", ("desktop",), None), NEW) == [
        "uv", "tool", "upgrade", "sparknh-reader"
    ]  # fmt: skip
    assert update.install_command(from_url, NEW) == [
        "uv", "tool", "install", "--force", f"sparknh-reader[desktop] @ {NEW.wheel_url}"
    ]  # fmt: skip
    on_pypi = update.Release("9.0.0", "n", "w", True)
    assert update.install_command(from_url, on_pypi)[-1] == "sparknh-reader[desktop]"  # moves to PyPI once
    assert update.install_command(update.Install("checkout", (), None), NEW) is None
    assert update.install_command(from_url, update.Release("9.0.0", "n", "", False)) is None
    assert "-e ." in update.manual_steps(NEW, update.Install("checkout", (), None))
    assert NEW.wheel_url in update.manual_steps(NEW, None)


def test_the_helper_waits_runs_and_reports(tmp_path, monkeypatch):
    import threading

    waited = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"])
    # Reaped as soon as it exits, as the app is by its parent: on macOS an unreaped child still looks alive
    threading.Thread(target=waited.wait, daemon=True).start()
    marker = tmp_path / "ran.txt"
    command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ok'); print('installing')"]
    started = time.monotonic()
    log = update.start_helper(command, None, waited.pid)
    result = sparknh_reader.cache_dir() / "update-result.json"
    while not result.exists():
        assert time.monotonic() - started < 30, "the helper never finished"
        time.sleep(0.1)
    assert waited.poll() is not None and time.monotonic() - started >= 1.4  # it waited for the process
    assert marker.read_text() == "ok" and "installing" in log.read_text()
    assert json.loads(result.read_text())["code"] == 0
    worked, text = update.last_result()
    assert worked and "installing" in text and update.last_result() is None  # told once


def test_cli_update(monkeypatch):
    runner = CliRunner()
    monkeypatch.setattr(update, "from_source", lambda: True)
    res = runner.invoke(app, ["update", "--check"])
    assert res.exit_code == 0 and "running from source" in res.output
    monkeypatch.setattr(update, "from_source", lambda: False)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.0")
    res = runner.invoke(app, ["update"])
    assert res.exit_code == 1 and "Found no release" in res.output
    monkeypatch.setattr(update, "latest_release", lambda: NEW)
    res = runner.invoke(app, ["update", "--check"])
    assert res.exit_code == 0 and "9.0.0 is out (this is 1.0.0)" in res.output
    monkeypatch.setattr(update, "install_info", lambda: None)
    res = runner.invoke(app, ["update"])
    assert res.exit_code == 1 and "uv tool install --force" in res.output
    started = []
    monkeypatch.setattr(update, "install_info", lambda: update.Install("url", ("desktop",), None))
    monkeypatch.setattr(update, "find_uv", lambda: "uv")
    monkeypatch.setattr(update, "start_helper", lambda *a: started.append(a) or Path("update.log"))
    res = runner.invoke(app, ["update"])
    assert res.exit_code == 0 and "Updating once this command exits" in res.output
    assert started[0][0][:4] == ["uv", "tool", "install", "--force"] and started[0][1] is None


@pytest.fixture
def window(monkeypatch, tmp_path):
    pytest.importorskip("PySide6", reason="the desktop UI is an optional extra: uv sync --extra desktop")
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from sparknh_reader.qt import app as desktop

    monkeypatch.setattr(update, "current_version", lambda: "1.0.0")
    monkeypatch.setattr(update, "latest_release", lambda: NEW)
    monkeypatch.setattr(update, "from_source", lambda: False)  # the tests run from the checkout
    host, win = desktop.start(["sparknh-reader-desktop"], tmp_path / "config.toml")
    yield host, win
    win.close()
    host.loop.stop()


def _wait(condition, timeout: float = 5.0) -> None:
    from PySide6.QtWidgets import QApplication

    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        QApplication.processEvents()
        time.sleep(0.01)


def test_the_window_offers_a_newer_version_and_skips_it(window):
    host, win = window
    _wait(lambda: getattr(win, "banner", None) is not None)
    assert "9.0.0 is out (this is 1.0.0)" in win.banner.label.text()
    win.banner.skip_button.click()
    assert win.banner is None and update._load_state()["skipped"] == "9.0.0"


def test_update_closes_the_app_and_hands_over_to_the_helper(window, monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox

    from sparknh_reader.qt import app as desktop

    host, win = window
    _wait(lambda: getattr(win, "banner", None) is not None)
    shown = []
    monkeypatch.setattr(desktop, "_show_text", lambda parent, title, intro, text: shown.append((intro, text)))
    monkeypatch.setattr(update, "install_info", lambda: None)  # a checkout's venv: no receipt
    win.banner.update_button.click()
    assert "can't update itself" in shown[0][0] and "uv tool install" in shown[0][1]

    exe = Path(sys.executable)
    monkeypatch.setattr(update, "install_info", lambda: update.Install("url", ("desktop",), exe))
    monkeypatch.setattr(update, "find_uv", lambda: "uv")
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    started, quit_ = [], []
    monkeypatch.setattr(update, "start_helper", lambda *a: started.append(a))
    monkeypatch.setattr(QApplication.instance(), "quit", lambda: quit_.append(1))
    win.banner.update_button.click()
    command, restart, pid, restart_env = started[0]
    assert command[-1] == f"sparknh-reader[desktop] @ {NEW.wheel_url}" and quit_
    if sys.platform == "win32":  # started again with no console window, not through the launcher exe
        assert Path(restart[0]).name == "pythonw.exe" and restart[1:] == ["-m", "sparknh_reader.qt.app"]
        assert restart_env == {"__PYVENV_LAUNCHER__": str(Path(sys.prefix) / "Scripts" / "pythonw.exe")}
    else:
        assert restart == [str(exe)] and restart_env == {}


def test_a_failed_update_is_told_at_the_next_start(monkeypatch, tmp_path):
    pytest.importorskip("PySide6", reason="the desktop UI is an optional extra: uv sync --extra desktop")
    from sparknh_reader.qt import app as desktop

    log = sparknh_reader.cache_dir() / "update.log"
    log.write_text("error: the file is in use", encoding="utf-8")
    (sparknh_reader.cache_dir() / "update-result.json").write_text(json.dumps({"code": 2, "log": str(log)}))
    shown = []
    monkeypatch.setattr(desktop, "_show_text", lambda parent, title, intro, text: shown.append((intro, text)))
    host, win = desktop.start(["sparknh-reader-desktop"], tmp_path / "config.toml")
    try:
        assert shown == [("The update failed: this is still the version from before.", "error: the file is in use")]
    finally:
        win.close()
        host.loop.stop()


def test_a_checkout_knows_it_runs_from_source(monkeypatch):
    class Dist:
        def __init__(self, text):
            self.text = text

        def read_text(self, name):
            assert name == "direct_url.json"
            return self.text

    def installed(text):
        monkeypatch.setattr(update.metadata, "distribution", lambda name: Dist(text))
        return update.from_source()

    assert installed('{"url": "file:///C:/repo", "dir_info": {"editable": true}}')  # uv sync, uv tool install -e
    assert not installed('{"url": "file:///C:/repo", "dir_info": {}}')  # a folder, installed as a copy
    assert not installed(None)  # from PyPI: no direct_url.json
    assert not installed("not json")

    def missing(name):
        raise update.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(update.metadata, "distribution", missing)
    assert update.from_source()  # src on the path, not installed


def test_a_checkout_shows_no_update_bar_at_start(monkeypatch, tmp_path):
    pytest.importorskip("PySide6", reason="the desktop UI is an optional extra: uv sync --extra desktop")
    from sparknh_reader.qt import app as desktop

    checked = []
    monkeypatch.setattr(update, "from_source", lambda: True)
    monkeypatch.setattr(desktop.StandaloneHost, "check_updates", lambda self, window, forced=False: checked.append(1))
    host, win = desktop.start(["sparknh-reader-desktop"], tmp_path / "config.toml")
    try:
        assert checked == []
    finally:
        win.close()
        host.loop.stop()
