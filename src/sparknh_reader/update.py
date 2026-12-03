"""Updates for the reader when it runs on its own (an app that bundles it updates it with itself).

The newest release comes from PyPI, else from the GitHub releases (for copies of releases from before PyPI). A
check runs at most once a day unless asked for, and remembers a version the user chose to skip.

Applying an update only works for a `uv tool install`: uv writes `uv-receipt.toml` into the tool's environment,
which says where the reader came from (PyPI, a wheel URL, a checkout) and with which extras, so it can be installed
the same way at the newer version. The running app holds its environment's files on Windows, so the install runs in
a detached helper (update_helper.py, copied out of the environment first) that waits for the app to exit.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from importlib import metadata, resources
from pathlib import Path

from . import app_name, cache_dir

NAME = "sparknh-reader"
REPO = "https://github.com/GTNewHorizons/SparkNH-Reader"
# The list, not releases/latest: that one leaves prereleases out, so a prerelease copy would never see the next one
GITHUB_RELEASES = "https://api.github.com/repos/GTNewHorizons/SparkNH-Reader/releases?per_page=30"
PYPI_JSON = f"https://pypi.org/pypi/{NAME}/json"
CHECK_EVERY = 24 * 3600  # seconds
NOT_FOUND = "Found no release on PyPI or GitHub: offline, or none published yet for this kind of version."
_WHEEL = re.compile(r"^sparknh_reader-([^-]+)-py3-none-any\.whl$")
_VERSION = re.compile(r"^v?(\d+(?:\.\d+)*)(?:(a|b|rc)(\d+))?(?:\.post(\d+))?(?:\.dev(\d+))?$")
_PRE = {"a": 0, "b": 1, "rc": 2}


@dataclass(frozen=True)
class Release:
    version: str
    notes_url: str
    wheel_url: str  # "" when the release has no wheel
    on_pypi: bool


@dataclass(frozen=True)
class Install:
    """How this copy was installed, from its uv tool receipt."""

    source: str  # "pypi", "url" (a wheel URL, a file or git) or "checkout" (a folder, maybe editable)
    extras: tuple[str, ...]
    desktop_exe: Path | None  # what starts the desktop app again after the update


def current_version() -> str:
    try:
        return metadata.version(NAME)
    except metadata.PackageNotFoundError:
        return "0"


def from_source() -> bool:
    """Running from a checkout (an editable install, or not installed at all): its version is whatever the checkout
    says, so a release isn't news, and pulling is how it updates."""
    try:
        direct = json.loads(metadata.distribution(NAME).read_text("direct_url.json") or "{}")
    except metadata.PackageNotFoundError:
        return True
    except ValueError:
        return False
    return bool(direct.get("dir_info", {}).get("editable"))


def version_key(version: str) -> tuple | None:
    """A sort key for the PEP 440 versions this project uses (1.2.0, 1.2.0rc1, 1.2.0.post1, 1.2.0.dev3)."""
    m = _VERSION.match(version.strip().lower())
    if not m:
        return None
    release, pre, pre_n, post, dev = m.groups()
    numbers = tuple(int(n) for n in release.split("."))
    numbers += (0,) * (6 - len(numbers))
    pre_rank = _PRE[pre] if pre else (-1 if dev and not post else 3)  # 1.0.dev1 comes before 1.0a1
    return (
        numbers,
        pre_rank,
        int(pre_n or 0),
        int(post) if post else -1,
        (0, int(dev)) if dev else (1, 0),
    )


def is_newer(version: str, than: str) -> bool:
    a, b = version_key(version), version_key(than)
    return a is not None and b is not None and a > b


def is_prerelease(version: str) -> bool:
    key = version_key(version)
    return key is not None and (key[1] != 3 or key[4][0] == 0)  # a, b, rc or dev


def _wanted(version: str, prereleases: bool) -> bool:
    return version_key(version) is not None and (prereleases or not is_prerelease(version))


def _get_json(url: str) -> dict | list:
    request = urllib.request.Request(url, headers={"User-Agent": app_name(), "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def _from_pypi(prereleases: bool) -> Release | None:
    data = _get_json(PYPI_JSON)
    files = {
        version: [f for f in found if not f.get("yanked")]
        for version, found in data.get("releases", {}).items()
        if _wanted(version, prereleases)
    }
    versions = [v for v, found in files.items() if found]
    if not versions:
        return None
    version = max(versions, key=version_key)
    wheel = next((f["url"] for f in files[version] if f.get("packagetype") == "bdist_wheel"), "")
    return Release(version, f"{REPO}/releases", wheel, True)


def _from_github(prereleases: bool) -> Release | None:
    found = []
    for release in _get_json(GITHUB_RELEASES):
        if release.get("draft") or (release.get("prerelease") and not prereleases):
            continue
        version, wheel = release["tag_name"].removeprefix("v"), ""
        for asset in release.get("assets", []):
            if m := _WHEEL.match(asset.get("name", "")):
                version, wheel = m[1], asset["browser_download_url"]  # the wheel's version is the normalised one
        if _wanted(version, prereleases):
            found.append(Release(version, release.get("html_url") or f"{REPO}/releases", wheel, False))
    return max(found, key=lambda r: version_key(r.version)) if found else None


def latest_release(prereleases: bool | None = None) -> Release | None:
    """The newest release on PyPI, else on GitHub; None when neither can be reached or has one.

    As pip does, prereleases count only for a copy that is one itself (unless `prereleases` says otherwise): a
    stable copy is offered stable releases, a prerelease copy the newest of either."""
    if prereleases is None:
        prereleases = is_prerelease(current_version())
    for fetch in (_from_pypi, _from_github):
        try:
            if (release := fetch(prereleases)) is not None:
                return release
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


# --- checking, at most once a day ----------------------------------------------------------------


def _state_path() -> Path:
    return cache_dir() / "update.json"


def _load_state() -> dict:
    try:
        state = json.loads(_state_path().read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        _state_path().parent.mkdir(parents=True, exist_ok=True)
        _state_path().write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass


def _fetch(state: dict, now: float) -> Release | None:
    release = latest_release()
    if release is not None:
        state.update(checked=now, latest=asdict(release))
        _save_state(state)
    return release


def check(now: float | None = None) -> Release | None:
    """A release newer than this copy that the user hasn't skipped, asking the network at most once a day."""
    now = time.time() if now is None else now
    state = _load_state()
    last = state.get("checked")
    if not isinstance(last, int | float) or not 0 <= now - last < CHECK_EVERY:  # never, a day ago, or the clock moved
        release = _fetch(state, now)
    else:
        try:
            release = Release(**state["latest"])
        except (KeyError, TypeError):
            release = None
    if release is None or not is_newer(release.version, current_version()):
        return None
    return None if state.get("skipped") == release.version else release


def check_now(now: float | None = None) -> tuple[Release | None, bool]:
    """Ask the network now: (a newer release, skipped or not, or None; whether PyPI or GitHub answered)."""
    release = _fetch(_load_state(), time.time() if now is None else now)
    if release is None:
        return None, False
    return (release if is_newer(release.version, current_version()) else None), True


def skip(release: Release) -> None:
    """Don't offer this version again (a newer one is offered)."""
    state = _load_state()
    state["skipped"] = release.version
    _save_state(state)


# --- applying -------------------------------------------------------------------------------------


def install_info(prefix: Path | None = None) -> Install | None:
    """How this copy was installed, None when it isn't a uv tool install (a checkout's venv, pip, uvx...)."""
    try:
        receipt = tomllib.loads((Path(prefix or sys.prefix) / "uv-receipt.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tool = receipt.get("tool", {})
    ours = next((r for r in tool.get("requirements", []) if r.get("name") == NAME), None)
    if ours is None:
        return None
    if "directory" in ours or ours.get("editable"):
        source = "checkout"
    elif any(key in ours for key in ("url", "path", "git")):
        source = "url"
    else:
        source = "pypi"
    exe = next((e.get("install-path") for e in tool.get("entrypoints", []) if e.get("name") == f"{NAME}-desktop"), None)
    return Install(source, tuple(ours.get("extras", ())), Path(exe) if exe else None)


def _spec(extras: tuple[str, ...]) -> str:
    return f"{NAME}[{','.join(extras)}]" if extras else NAME


def install_command(install: Install, release: Release, uv: str = "uv") -> list[str] | None:
    """The uv command that installs `release` the way this copy was installed, None when it can't be done here."""
    if install.source == "pypi":
        return [uv, "tool", "upgrade", NAME]
    if install.source == "url":
        if release.on_pypi:  # from a release URL to PyPI, once: plain upgrades from then on
            return [uv, "tool", "install", "--force", _spec(install.extras)]
        if release.wheel_url:
            return [uv, "tool", "install", "--force", f"{_spec(install.extras)} @ {release.wheel_url}"]
    return None


def manual_steps(release: Release, install: Install | None) -> str:
    """What to do by hand when this copy can't update itself."""
    if install is not None and install.source == "checkout":
        return "This copy runs from a checkout: pull it and run `uv tool install --force -e .` there again."
    target = f"{_spec(('desktop',))} @ {release.wheel_url}" if release.wheel_url and not release.on_pypi else None
    command = f'uv tool install --force "{target or _spec(("desktop",))}"'
    return f"Install it with uv (https://docs.astral.sh/uv/):\n\n{command}\n\nthen start sparknh-reader-desktop."


def find_uv() -> str | None:
    return shutil.which("uv")


def restart_command() -> tuple[list[str], dict[str, str]] | None:
    """What starts the desktop app again after an update, with the extra environment it needs."""
    from . import shortcut

    if sys.platform == "win32" and (started := shortcut.windowless()) is not None:
        return started  # not the sparknh-reader-desktop launcher: it opens a console window behind the app
    exe = shortcut.desktop_exe()
    return ([str(exe)], {}) if exe else None


def start_helper(
    command: list[str], restart: list[str] | None, wait_for: int, restart_env: dict[str, str] | None = None
) -> Path:
    """Run the update once process `wait_for` (this one) has exited, then start `restart` (with `restart_env` added
    to its environment). Returns the log path.

    The helper is copied to the cache folder and run by the base Python, outside the environment it replaces."""
    folder = cache_dir()
    folder.mkdir(parents=True, exist_ok=True)
    script, job, log = folder / "update_helper.py", folder / "update-job.json", folder / "update.log"
    script.write_text(resources.files(__package__).joinpath("update_helper.py").read_text(encoding="utf-8"))
    job.write_text(
        json.dumps({"pid": wait_for, "command": command, "restart": restart, "restart_env": restart_env or {},
                    "log": str(log), "result": str(folder / "update-result.json")}),
        encoding="utf-8",
    )  # fmt: skip
    python = Path(getattr(sys, "_base_executable", sys.executable))
    if sys.platform == "win32" and (windowless := python.with_name("pythonw.exe")).is_file():
        python = windowless
    options: dict = {"close_fds": True, "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL}
    options["stderr"] = subprocess.DEVNULL
    # Started windowless from a shortcut, this app runs with the base Python told it is in the environment; the
    # helper must not be, or it would run inside what it replaces.
    options["env"] = {k: v for k, v in os.environ.items() if k != "__PYVENV_LAUNCHER__"}
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        options["creationflags"] = flags
    else:
        options["start_new_session"] = True
    subprocess.Popen([str(python), "-I", str(script), str(job)], **options)
    return log


def last_result() -> tuple[bool, str] | None:
    """How the last update went, once: (worked, its log), None when none ran since."""
    path = cache_dir() / "update-result.json"
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        path.unlink()
    except (OSError, ValueError):
        return None
    try:
        log = Path(result.get("log", "")).read_text(encoding="utf-8", errors="replace")
    except OSError:
        log = ""
    return result.get("code") == 0, log
