"""Install the spark-profile skill for coding agents (user level, so it works in every project).

Claude Code, Codex and OpenCode read the same skill format: a folder with SKILL.md (name, description) and its files.
Claude Code and OpenCode also get a /spark command that loads the skill: an agent does not always pick a skill up on
its own (OpenCode, for one).
"""

import os
from importlib import resources
from pathlib import Path

from . import app_name

SKILL = "spark-profile"
FILES = ("SKILL.md", "spark.py")
AGENTS = {"claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode"}
COMMAND = "spark.md"  # /spark, for the agents with a commands folder (Codex has none for its users)
COMMAND_SOURCE = "command.md"  # its text, in this package
VERSION_FILE = "version.txt"  # in an installed skill: the version of the reader that wrote it


def _home() -> Path:
    return Path.home()


def skills_dir(agent: str = "claude") -> Path:
    """Where an agent looks for the user's own skills."""
    if agent == "codex":
        return _home() / ".agents" / "skills"
    if agent == "opencode":
        base = os.environ.get("OPENCODE_CONFIG_DIR")
        return (Path(base).expanduser() if base else _home() / ".config" / "opencode") / "skills"
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else _home() / ".claude") / "skills"


def commands_dir(agent: str) -> Path | None:
    """Where an agent looks for the user's own slash commands; None when it has no such folder."""
    return None if agent == "codex" else skills_dir(agent).parent / "commands"


def _install_command(agent: str) -> Path | None:
    """Write /spark, unless a spark.md of the user's own (not about this skill) is already there."""
    folder = commands_dir(agent)
    if folder is None:
        return None
    path = folder / COMMAND
    try:
        if path.is_file() and SKILL not in path.read_text(encoding="utf-8", errors="replace"):
            return None
        folder.mkdir(parents=True, exist_ok=True)
        path.write_text(_bundled(COMMAND_SOURCE), encoding="utf-8", newline="\n")
    except OSError:
        return None
    return path


def found(agent: str) -> bool:
    """Whether the agent looks installed for this user: its folder exists."""
    if agent == "claude":
        return bool(os.environ.get("CLAUDE_CONFIG_DIR")) or (_home() / ".claude").is_dir()
    if agent == "codex":
        return (_home() / ".codex").is_dir() or (_home() / ".agents").is_dir()
    return bool(os.environ.get("OPENCODE_CONFIG_DIR")) or (_home() / ".config" / "opencode").is_dir()


def detected() -> list[str]:
    """The agents that look installed for this user; Claude Code when none does."""
    return [agent for agent in AGENTS if found(agent)] or ["claude"]


def agent_home(agent: str) -> Path:
    """An agent's own user folder, with its settings and global instructions."""
    if agent == "codex":
        base = os.environ.get("CODEX_HOME")
        return Path(base).expanduser() if base else _home() / ".codex"
    return skills_dir(agent).parent


def installed(agent: str) -> bool:
    return (skills_dir(agent) / SKILL / "SKILL.md").is_file()


def own_checkout() -> Path | None:
    """The checkout this copy of the tool runs from, when it is one (not an installed wheel)."""
    root = next((p for p in Path(__file__).resolve().parents if (p / "pyproject.toml").is_file()), None)
    try:
        text = (root / "pyproject.toml").read_text(encoding="utf-8") if root else ""
    except OSError:
        return None
    return root if f'name = "{app_name()}"' in text else None


def _bundled(*path: str) -> str:
    return resources.files(__package__).joinpath("skill", *path).read_text(encoding="utf-8")


def _version() -> str:
    from .update import current_version

    return current_version()


def _copy_files(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        (folder / name).write_text(_bundled(name), encoding="utf-8", newline="\n")
    (folder / VERSION_FILE).write_text(_version(), encoding="utf-8")


def state(agent: str) -> str:
    """ "missing"; "current"; "outdated": its files differ from this reader's, written by the same or an older version
    (a checkout's edits keep the version); "newer": a newer reader wrote them, left as they are."""
    if not installed(agent):
        return "missing"
    folder = skills_dir(agent) / SKILL
    try:
        same = all((folder / name).read_text(encoding="utf-8") == _bundled(name) for name in FILES)
        command = commands_dir(agent)
        path = command / COMMAND if command else None
        if same and path and path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            same = SKILL not in text or text == _bundled(COMMAND_SOURCE)  # a spark.md of the user's own is theirs
        mark = folder / VERSION_FILE
        written = mark.read_text(encoding="utf-8").strip() if mark.is_file() else ""
    except OSError:
        return "outdated"
    if same:
        return "current"
    from .update import is_newer

    return "newer" if written and is_newer(written, _version()) else "outdated"


def update_skill(agent: str) -> None:
    """Rewrite an installed skill's files and its /spark command with this reader's, keeping the checkout it uses."""
    _copy_files(skills_dir(agent) / SKILL)
    _install_command(agent)


def refresh_outdated() -> list[str]:
    """Update the skill wherever it is installed and outdated (see state). Returns those agents."""
    done = []
    for agent in AGENTS:
        try:
            if state(agent) == "outdated":
                update_skill(agent)
                done.append(agent)
        except OSError:
            pass
    return done


def uninstall(agent: str) -> bool:
    """Remove the skill from an agent, and its /spark command (not a spark.md of the user's own). False when it
    wasn't installed."""
    import shutil

    if not installed(agent):
        return False
    shutil.rmtree(skills_dir(agent) / SKILL)
    folder = commands_dir(agent)
    command = folder / COMMAND if folder else None
    try:
        if command and command.is_file() and SKILL in command.read_text(encoding="utf-8", errors="replace"):
            command.unlink()
    except OSError:
        pass
    return True


def install(dest: Path | None = None, agent: str = "claude") -> tuple[Path, Path | None]:
    """Copy the skill into dest (default: the agent's skills folder). Returns its folder and the checkout it was
    pointed at, if any; an earlier choice is kept when this copy is not a checkout."""
    folder = (dest or skills_dir(agent)) / SKILL
    _copy_files(folder)
    if dest is None:  # into the agent's own folders: its /spark command too
        _install_command(agent)
    checkout = own_checkout()
    if checkout:
        (folder / "checkout.txt").write_text(str(checkout), encoding="utf-8")
    return folder, checkout
