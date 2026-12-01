"""A Start menu entry (Windows) or an app menu entry (Linux) for the desktop app, so it opens like any other app.

`uv tool install` puts sparknh-reader-desktop on the PATH but adds no menu entry. This makes one, with the app's icon
copied to its data folder (it outlives updates, which replace the environment). macOS has no such menu folder: there
it isn't offered.

Windows: uv makes an environment's pythonw.exe a copy of its python.exe, a console program, and the
sparknh-reader-desktop.exe launcher starts that one: a console window would open behind the app. So the shortcut
runs the base Python's own pythonw.exe on launch.pyw, which starts the app with that same windowless Python, told
which environment it runs in (`windowless()`).
"""

import json
import os
import shutil
import subprocess
import sys
from importlib import resources
from importlib.util import find_spec
from pathlib import Path

from . import app_name

TITLE = "SparkNH Reader"
COMMENT = "Read spark profiles of GT New Horizons servers and clients"
EXE = "sparknh-reader-desktop"
LAUNCHER = "__PYVENV_LAUNCHER__"  # how a venv's launcher tells the base Python which environment it runs in

_LAUNCH_PYW = '''"""Starts SparkNH Reader without a console window.

Its Start menu shortcut runs this with a windowless Python. Written by `sparknh-reader install-shortcut`, for the
environment below.
"""

import os
import subprocess
import sys
from pathlib import Path

ENV = Path({env!r})


def main() -> None:
    env, home = dict(os.environ), None
    try:
        for line in (ENV / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "home":
                home = Path(value.strip())
    except OSError:
        pass
    if home is None:  # not a virtual environment: its own pythonw
        python = ENV / "pythonw.exe"
    else:  # read at every start: an update may have moved the environment to another Python
        python = home / "pythonw.exe"
        env["{launcher}"] = str(ENV / "Scripts" / "pythonw.exe")
    subprocess.Popen([str(python), "-m", "sparknh_reader.qt.app", *sys.argv[1:]], env=env, close_fds=True)


main()
'''


def supported() -> bool:
    return sys.platform == "win32" or sys.platform.startswith("linux")


def menu_name() -> str:
    """What the menu is called where this runs, for buttons and messages."""
    return "Start menu" if sys.platform == "win32" else "app menu"


def _data_dir() -> Path:
    from platformdirs import user_data_dir

    return Path(user_data_dir(app_name(), appauthor=False))


def path(base: Path | None = None) -> Path:
    """Where the entry goes; `base` replaces the menu folder (tests)."""
    if sys.platform == "win32":
        roaming = Path(os.environ.get("APPDATA", Path.home()))
        folder = base or roaming / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        return folder / f"{TITLE}.lnk"
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return (base or data / "applications") / f"{app_name()}.desktop"


def exists(base: Path | None = None) -> bool:
    return path(base).is_file()


def desktop_exe() -> Path | None:
    """The desktop app's launcher: the uv tool's (from its receipt), this environment's, or one on the PATH."""
    from . import update

    install = update.install_info()
    if install is not None and install.desktop_exe is not None and install.desktop_exe.is_file():
        return install.desktop_exe
    folder = Path(sys.prefix) / ("Scripts" if sys.platform == "win32" else "bin")
    for name in (f"{EXE}.exe", EXE):
        if (folder / name).is_file():
            return folder / name
    found = shutil.which(EXE)
    return Path(found) if found else None


def _base_home(prefix: Path) -> Path | None:
    """The base Python's folder of the virtual environment at prefix, None when it isn't one."""
    try:
        for line in (prefix / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "home":
                return Path(value.strip())
    except OSError:
        pass
    return None


def windowless(prefix: Path | None = None) -> tuple[list[str], dict[str, str]] | None:
    """Windows: the command and extra environment that start the desktop app with no console window, in the
    environment at prefix (this one by default); None when there is no windowless Python for it."""
    prefix = Path(prefix or sys.prefix)
    home = _base_home(prefix)
    python = (home or prefix) / "pythonw.exe"
    if not python.is_file():
        return None
    extra = {LAUNCHER: str(prefix / "Scripts" / "pythonw.exe")} if home else {}
    return [str(python), "-m", "sparknh_reader.qt.app"], extra


def _icon(name: str) -> Path:
    """The icon file, copied out of the package to the data folder, named after its contents (icon-1a2b3c4d.ico).

    Windows caches icons by path: a new icon under the old name would keep showing the old one. Copies of an
    earlier icon are removed."""
    stem, _, suffix = name.rpartition(".")
    target = _data_dir() / _icon_name(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file():
        target.write_bytes(resources.files(__package__).joinpath("icons", name).read_bytes())
    for old in target.parent.glob(f"{stem}*.{suffix}"):
        if old != target:
            try:
                old.unlink()
            except OSError:
                pass
    return target


def desktop_entry(exe: Path, icon: Path) -> str:
    """A freedesktop.org .desktop file starting exe."""
    command = str(exe).replace("\\", "\\\\").replace('"', '\\"')
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={TITLE}\n"
        f"Comment={COMMENT}\n"
        f'Exec="{command}" %f\n'
        f"Icon={icon}\n"
        "Terminal=false\n"
        "Categories=Development;Utility;\n"
    )


def _powershell(script: str, env: dict[str, str]) -> None:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        creationflags=flags,
        timeout=60,
    )
    if result.returncode:
        raise OSError(result.stderr.strip() or f"powershell exited with {result.returncode}")


def _windows_shortcut(target: Path) -> None:
    started = windowless()
    if started is None:
        raise OSError(f"no windowless Python (pythonw.exe) for {sys.prefix}")
    python = started[0][0]
    script = _data_dir() / "launch.pyw"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(_LAUNCH_PYW.format(env=sys.prefix, launcher=LAUNCHER), encoding="utf-8")
    icon = _icon("icon.ico")
    # Values go through the environment: nothing to quote inside the PowerShell script
    _powershell(
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:SNR_LINK); "
        "$s.TargetPath = $env:SNR_TARGET; $s.Arguments = '\"' + $env:SNR_SCRIPT + '\"'; "
        "$s.IconLocation = $env:SNR_ICON; $s.Description = $env:SNR_COMMENT; "
        "$s.WorkingDirectory = $env:USERPROFILE; $s.Save()",
        {
            "SNR_LINK": str(target),
            "SNR_TARGET": python,
            "SNR_SCRIPT": str(script),
            "SNR_ICON": str(icon),
            "SNR_COMMENT": COMMENT,
        },
    )
    (_data_dir() / "shortcut.json").write_text(json.dumps({"python": python, "icon": str(icon)}), encoding="utf-8")


def install(base: Path | None = None, exe: Path | None = None) -> Path:
    """Make the menu entry and return where it is. Raises OSError when it can't (no launcher, no desktop extra)."""
    if not supported():
        raise OSError(f"no {menu_name()} entry on this system")
    if find_spec("PySide6") is None:
        raise OSError("the desktop extra is not installed: install sparknh-reader[desktop]")
    target = path(base)
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        _windows_shortcut(target)
    else:
        exe = exe or desktop_exe()
        if exe is None:
            raise OSError(f"{EXE} is not installed: install sparknh-reader with the desktop extra")
        target.write_text(desktop_entry(exe, _icon("icon.svg")), encoding="utf-8")
        target.chmod(0o755)
    return target


def _icon_name(name: str) -> str:
    """What _icon() names the copy of the package's current icon."""
    import hashlib

    data = resources.files(__package__).joinpath("icons", name).read_bytes()
    stem, _, suffix = name.rpartition(".")
    return f"{stem}-{hashlib.sha1(data).hexdigest()[:8]}.{suffix}"


def refresh(base: Path | None = None) -> bool:
    """Windows: make the shortcut again when the Python it starts or the icon has changed (an update moved the
    environment to another Python, or brought a new icon); True when it did. The desktop app runs this at start."""
    if sys.platform != "win32" or not exists(base):
        return False
    started = windowless()
    try:
        recorded = json.loads((_data_dir() / "shortcut.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        recorded = {}
    if started is None:
        return False
    same_python = recorded.get("python") == started[0][0]
    same_icon = Path(recorded.get("icon") or "").name == _icon_name("icon.ico")
    if same_python and same_icon:
        return False
    install(base)
    return True


def remove(base: Path | None = None) -> bool:
    """Remove the menu entry; False when there was none."""
    try:
        path(base).unlink()
    except FileNotFoundError:
        return False
    return True
