"""The spark reader's commands. `app` is `sparknh-reader`: the reports plus the standalone-only commands.

The reports (summary, tree, callers, compare) are also one Typer app, `reports`, that a host mounts as it is, so
the arguments stay the same everywhere.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from . import spark

err = Console(stderr=True)
out = Console()

reports = typer.Typer(
    help="Read spark profiles (spark.lucko.me links) as short text reports, for people and LLMs.",
    no_args_is_help=True,
)

Source = Annotated[
    str, typer.Argument(help="spark.lucko.me link, its code, or a .sparkprofile, .sparkheap or .sparkhealth file.")
]
Method = Annotated[str, typer.Argument(help="Part of Class.method, any case, e.g. makeCrater.")]
ThreadOpt = Annotated[
    str | None, typer.Option("--thread", help="Thread name (part of it); default: the server thread.")
]
WindowOpt = Annotated[
    list[int] | None, typer.Option("--window", help="Only this minute (id from the summary); repeatable.")
]
RefreshOpt = Annotated[bool, typer.Option("--refresh", help="Download again instead of using the saved copy.")]
FoldOpt = Annotated[
    bool, typer.Option("--fold/--no-fold", help="Fold a method calling itself more than 10 calls deep into one line.")
]


def _profile(source: str, refresh: bool, loader: Callable = spark.load_profile) -> tuple:
    try:
        return loader(source, refresh)
    except spark.ProfileError as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(1) from e


def _emit(make: Callable[[], str]) -> None:
    try:
        typer.echo(make())
    except spark.ProfileError as e:
        err.print(f"[bold red]{e}")
        raise typer.Exit(1) from e


@reports.command("summary")
def spark_summary(
    source: Source,
    thread: ThreadOpt = None,
    window: WindowOpt = None,
    top: Annotated[int, typer.Option("--top", help="Entries per list.")] = 15,
    min_pct: Annotated[float, typer.Option("--min", help="Hide call paths under this % of the thread.")] = 1.0,
    lines: Annotated[int, typer.Option("--lines", help="Most call path lines.")] = 60,
    refresh: RefreshOpt = False,
    fold: FoldOpt = True,
) -> None:
    """Server stats, the worst minutes, entities, and where the time goes; for a heap summary, what fills memory."""
    upload, name = _profile(source, refresh, spark.load)
    if isinstance(upload, spark.Heap):
        _emit(lambda: spark.heap_report(upload, name, max(top, 25)))
    else:
        _emit(lambda: spark.summary(upload, name, thread, window, top, min_pct, lines, fold))


@reports.command("tree")
def spark_tree(
    source: Source,
    method: Method,
    thread: ThreadOpt = None,
    window: WindowOpt = None,
    min_pct: Annotated[float, typer.Option("--min", help="Hide branches under this % of the thread.")] = 0.5,
    lines: Annotated[int, typer.Option("--lines", help="Most lines.")] = 80,
    refresh: RefreshOpt = False,
    fold: FoldOpt = True,
) -> None:
    """What a method calls and where its time goes, all its call sites merged."""
    profile, name = _profile(source, refresh)
    _emit(lambda: spark.focus_report(profile, name, method, False, thread, window, min_pct, lines, fold))


@reports.command("callers")
def spark_callers(
    source: Source,
    method: Method,
    thread: ThreadOpt = None,
    window: WindowOpt = None,
    min_pct: Annotated[float, typer.Option("--min", help="Hide branches under this % of the thread.")] = 0.5,
    lines: Annotated[int, typer.Option("--lines", help="Most lines.")] = 80,
    refresh: RefreshOpt = False,
    fold: FoldOpt = True,
) -> None:
    """Who calls a method, weighted by the time spent in it."""
    profile, name = _profile(source, refresh)
    _emit(lambda: spark.focus_report(profile, name, method, True, thread, window, min_pct, lines, fold))


@reports.command("compare")
def spark_compare(
    before: Annotated[str, typer.Argument(help="The earlier heap summary: link, code or file.")],
    after: Annotated[str, typer.Argument(help="The later one.")],
    top: Annotated[int, typer.Option("--top", help="Classes listed.")] = 25,
    refresh: RefreshOpt = False,
) -> None:
    """What grew in memory between two heap summaries (/spark heapsummary): the leak suspects."""
    a, a_name = _profile(before, refresh, spark.load_heap)
    b, b_name = _profile(after, refresh, spark.load_heap)
    _emit(lambda: spark.heap_compare(a, a_name, b, b_name, top))


app = typer.Typer(
    help="Read spark profiles (spark.lucko.me links) as short text reports, for people and LLMs.",
    no_args_is_help=True,
)
app.registered_commands += reports.registered_commands  # the reports at the top level: sparknh-reader summary ...


@app.callback()
def _before_any_command() -> None:
    # The agents run this through the skill: keep its instructions in step with this version (see skill_install.state)
    from . import skill_install

    try:
        skill_install.refresh_outdated()
    except Exception:  # noqa: BLE001 - never in the way of a report
        pass


@app.command("install-skill")
def install_skill(
    agent: Annotated[
        str | None,
        typer.Option("--for", help="claude, codex, opencode or all; default: the agents found in your home folder."),
    ] = None,
    dest: Annotated[
        Path | None, typer.Option("--dest", help="Skills folder to install into instead of the agent's own.")
    ] = None,
) -> None:
    """Install the spark-profile skill for Claude Code, Codex and/or OpenCode, to read spark links with this tool."""
    from . import skill_install as skill

    if agent not in (None, "all", *skill.AGENTS):
        err.print(f"[bold red]--for takes claude, codex, opencode or all, not {agent!r}")
        raise typer.Exit(2)
    agents = list(skill.AGENTS) if agent == "all" else [agent] if agent else skill.detected()
    for name in agents[:1] if dest else agents:
        try:
            folder, checkout = skill.install(dest, name)
        except OSError as e:
            err.print(f"[bold red]Could not install the skill for {skill.AGENTS[name]}: {e}")
            raise typer.Exit(1) from e
        out.print(f"Installed the {skill.SKILL} skill for {skill.AGENTS[name]} in {folder}")
        if not dest and skill.commands_dir(name) and (skill.commands_dir(name) / skill.COMMAND).is_file():
            out.print("  and /spark, to call it on a link or file: /spark https://spark.lucko.me/...")
    if checkout:
        out.print(f"It runs this checkout: {checkout}")
    elif (folder / "checkout.txt").is_file():
        out.print("It keeps running the checkout chosen earlier.")
    else:
        out.print("It runs the published version until a checkout is set (the agent asks on first use).")
    out.print("New sessions pick it up.")


@app.command("update")
def update_command(
    check: Annotated[bool, typer.Option("--check", help="Only say whether a newer version is out.")] = False,
) -> None:
    """Install the newest version, the way this copy was installed (uv tool install); it runs once this exits."""
    import os

    from . import update

    if update.from_source():  # its version is the last sync's, not what the checkout holds
        out.print("sparknh-reader is running from source (a checkout): pull to update it.")
        raise typer.Exit(0 if check else 1)
    release, reached = update.check_now()
    if not reached:
        err.print(f"[bold red]{update.NOT_FOUND}")
        raise typer.Exit(1)
    if release is None:
        out.print(f"sparknh-reader {update.current_version()} is the newest version.")
        return
    out.print(f"sparknh-reader {release.version} is out (this is {update.current_version()}): {release.notes_url}")
    if check:
        return
    install, uv = update.install_info(), update.find_uv()
    command = update.install_command(install, release, uv) if install and uv else None
    if command is None:
        out.print(update.manual_steps(release, install), soft_wrap=True)
        raise typer.Exit(1)
    log = update.start_helper(command, None, os.getpid())
    out.print(f"Updating once this command exits; the log goes to {log}", soft_wrap=True)


@app.command("install-shortcut")
def install_shortcut(
    remove: Annotated[bool, typer.Option("--remove", help="Remove the entry instead.")] = False,
) -> None:
    """Add the desktop app to the Start menu (Windows) or the app menu (Linux)."""
    from . import shortcut

    if remove:
        removed = shortcut.remove()
        out.print(f"Removed it from the {shortcut.menu_name()}." if removed else "There was no entry to remove.")
        return
    try:
        where = shortcut.install()
    except OSError as e:
        err.print(f"[bold red]Could not add it to the {shortcut.menu_name()}: {e}")
        raise typer.Exit(1) from e
    out.print(f"Added {shortcut.TITLE} to the {shortcut.menu_name()}: {where}", soft_wrap=True)
