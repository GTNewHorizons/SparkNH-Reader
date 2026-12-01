"""A Start menu entry (Windows) or an app menu entry (Linux) for the desktop app, so it opens like any other app.

`uv tool install` puts sparknh-reader-desktop on the PATH but adds no menu entry. This makes one that starts that
launcher, with the app's icon copied to its data folder (it outlives updates, which replace the environment).
macOS has no such menu folder: there it isn't offered.
"""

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


def _icon(name: str) -> Path:
    """The icon file, copied out of the package to the data folder."""
    target = _data_dir() / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(resources.files(__package__).joinpath("icons", name).read_bytes())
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


def install(base: Path | None = None, exe: Path | None = None) -> Path:
    """Make the menu entry and return where it is. Raises OSError when it can't (no launcher, no desktop extra)."""
    if not supported():
        raise OSError(f"no {menu_name()} entry on this system")
    exe = exe or desktop_exe()
    if exe is None:
        raise OSError(f"{EXE} is not installed: install sparknh-reader with the desktop extra")
    if find_spec("PySide6") is None:
        raise OSError("the desktop extra is not installed: install sparknh-reader[desktop]")
    target = path(base)
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        # Values go through the environment: nothing to quote inside the script
        script = (
            "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:SNR_LINK); "
            "$s.TargetPath = $env:SNR_TARGET; $s.IconLocation = $env:SNR_ICON; "
            "$s.Description = $env:SNR_COMMENT; $s.WorkingDirectory = $env:USERPROFILE; $s.Save()"
        )
        env = {"SNR_LINK": str(target), "SNR_TARGET": str(exe), "SNR_ICON": str(_icon("icon.ico"))}
        _powershell(script, env | {"SNR_COMMENT": COMMENT})
    else:
        target.write_text(desktop_entry(exe, _icon("icon.svg")), encoding="utf-8")
        target.chmod(0o755)
    return target


def remove(base: Path | None = None) -> bool:
    """Remove the menu entry; False when there was none."""
    try:
        path(base).unlink()
    except FileNotFoundError:
        return False
    return True
