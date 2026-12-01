"""The spark reader's commands: the reports (summary, tree, callers, compare) as one Typer app, `reports`.

A host mounts it as it is, so the arguments stay the same everywhere: NH Workbench as `nh-workbench tools spark`.
"""

from collections.abc import Callable
from typing import Annotated

import typer
from rich.console import Console

from . import spark

err = Console(stderr=True)

reports = typer.Typer(
    help="Read spark profiles (spark.lucko.me links) as short text reports, for people and LLMs.",
    no_args_is_help=True,
)

Source = Annotated[str, typer.Argument(help="spark.lucko.me link, its code, or a .sparkprofile file.")]
Method = Annotated[str, typer.Argument(help="Part of Class.method, any case, e.g. makeCrater.")]
ThreadOpt = Annotated[
    str | None, typer.Option("--thread", help="Thread name (part of it); default: the server thread.")
]
WindowOpt = Annotated[
    list[int] | None, typer.Option("--window", help="Only this minute (id from the summary); repeatable.")
]
RefreshOpt = Annotated[bool, typer.Option("--refresh", help="Download again instead of using the saved copy.")]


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
) -> None:
    """Server stats, the worst minutes, entities, and where the time goes; for a heap summary, what fills memory."""
    upload, name = _profile(source, refresh, spark.load)
    if isinstance(upload, spark.Heap):
        _emit(lambda: spark.heap_report(upload, name, max(top, 25)))
    else:
        _emit(lambda: spark.summary(upload, name, thread, window, top, min_pct, lines))


@reports.command("tree")
def spark_tree(
    source: Source,
    method: Method,
    thread: ThreadOpt = None,
    window: WindowOpt = None,
    min_pct: Annotated[float, typer.Option("--min", help="Hide branches under this % of the thread.")] = 0.5,
    lines: Annotated[int, typer.Option("--lines", help="Most lines.")] = 80,
    refresh: RefreshOpt = False,
) -> None:
    """What a method calls and where its time goes, all its call sites merged."""
    profile, name = _profile(source, refresh)
    _emit(lambda: spark.focus_report(profile, name, method, False, thread, window, min_pct, lines))


@reports.command("callers")
def spark_callers(
    source: Source,
    method: Method,
    thread: ThreadOpt = None,
    window: WindowOpt = None,
    min_pct: Annotated[float, typer.Option("--min", help="Hide branches under this % of the thread.")] = 0.5,
    lines: Annotated[int, typer.Option("--lines", help="Most lines.")] = 80,
    refresh: RefreshOpt = False,
) -> None:
    """Who calls a method, weighted by the time spent in it."""
    profile, name = _profile(source, refresh)
    _emit(lambda: spark.focus_report(profile, name, method, True, thread, window, min_pct, lines))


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
