# /// script
# requires-python = ">=3.12"
# ///
"""Run the spark reader's commands wherever it lives. Used by the spark-profile skill for coding agents.

Order: the checkout saved next to this file (--set-checkout PATH: SparkNH Reader, or NH Workbench which bundles it),
else sparknh-reader or nh-workbench on PATH, else the published version through uvx. Standard library only, so
`uv run --no-project spark.py` needs nothing else.
"""

import shutil
import subprocess
import sys
from pathlib import Path

SAVED = Path(__file__).resolve().parent / "checkout.txt"
PUBLISHED = "git+https://github.com/GTNewHorizons/SparkNH-Reader"  # TODO: the release wheel's URL from v1.0.0 on
# Project name in pyproject.toml -> the command that runs the reports. gtnh-devenv-tools is NH Workbench's old name.
COMMANDS = {
    "sparknh-reader": ["sparknh-reader"],
    "nh-workbench": ["nh-workbench", "tools", "spark"],
    "gtnh-devenv-tools": ["gtnh-dev", "tools", "spark"],
}


def checkout_command(path: Path) -> list[str] | None:
    """The command of the SparkNH Reader or NH Workbench checkout at path, None when it is not one."""
    try:
        text = (path / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return None
    return next((cmd for name, cmd in COMMANDS.items() if f'name = "{name}"' in text), None)


def command() -> list[str]:
    if SAVED.is_file():
        checkout = Path(SAVED.read_text(encoding="utf-8").strip())
        if cmd := checkout_command(checkout):
            return ["uv", "run", "--quiet", "--project", str(checkout), *cmd]
        print(f"note: the saved checkout {checkout} is gone; set another with --set-checkout PATH", file=sys.stderr)
    for cmd in COMMANDS.values():
        if shutil.which(cmd[0]):
            return cmd
    print(
        "note: no local checkout set, using the published version of SparkNH Reader"
        " (use a checkout with --set-checkout PATH)",
        file=sys.stderr,
    )
    return ["uvx", "--quiet", "--from", PUBLISHED, "sparknh-reader"]


def main() -> int:
    args = sys.argv[1:]
    if args[:1] == ["--set-checkout"]:
        if len(args) != 2:
            print("usage: spark.py --set-checkout PATH", file=sys.stderr)
            return 2
        path = Path(args[1]).expanduser().resolve()
        if not checkout_command(path):
            print(
                f"{path} is not a SparkNH Reader or NH Workbench checkout (no matching pyproject.toml)", file=sys.stderr
            )
            return 2
        SAVED.write_text(str(path), encoding="utf-8")
        print(f"saved: {path}")
        return 0
    if args[:1] == ["--which"]:
        print(" ".join(command()))
        return 0
    try:
        return subprocess.call([*command(), *args])
    except FileNotFoundError as e:
        print(f"cannot run {e.filename}: install uv (https://docs.astral.sh/uv/)", file=sys.stderr)
        return 127


if __name__ == "__main__":
    sys.exit(main())
