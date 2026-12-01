"""The spark reader: spark.lucko.me profiles as text reports and a desktop window, GTNH-aware.

It imports nothing of the app around it: a host passes its name and cache folder with configure().
"""

from collections.abc import Callable
from pathlib import Path

_app_name = "sparknh-reader"
_cache_dir: Callable[[], Path] | None = None


def configure(app_name: str, cache_dir: Path | Callable[[], Path]) -> None:
    """The name sent as User-Agent, and the folder for downloads and saved profiles (a path, or a function asked
    each time)."""
    global _app_name, _cache_dir
    _app_name = app_name
    _cache_dir = cache_dir if callable(cache_dir) else lambda: cache_dir


def app_name() -> str:
    return _app_name


def cache_dir() -> Path:
    if _cache_dir is not None:
        return _cache_dir()
    from platformdirs import user_cache_dir

    return Path(user_cache_dir(_app_name, appauthor=False))
