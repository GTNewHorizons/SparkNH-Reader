"""The package's boundaries: what each part may import, configure(), the command line and the theme hooks."""

import ast
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

import sparknh_reader
from sparknh_reader.cli import app

PACKAGE = Path(sparknh_reader.__file__).parent
# Its base package: no Qt, so servers, agents and NH Workbench's terminal UI can use it.
BASE_ALLOWED = set(sys.stdlib_module_names) | {"typer", "rich", "platformdirs"}
QT_ALLOWED = BASE_ALLOWED | {"PySide6", "textual"}


def _imports(path: Path) -> list[tuple[int, str]]:
    """(line, absolute module) of each import in path; relative ones resolved against its package."""
    parts = path.relative_to(PACKAGE.parent).with_suffix("").parts
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if not node.level:
                found.append((node.lineno, node.module or ""))
                continue
            base = ".".join(parts[: len(parts) - node.level])
            if node.module:
                found.append((node.lineno, f"{base}.{node.module}"))
            else:  # from .. import spark: each name may be a module
                found += [(node.lineno, f"{base}.{alias.name}") for alias in node.names]
    return found


def test_the_base_package_needs_no_qt():
    files = sorted(PACKAGE.rglob("*.py"))
    assert len(files) > 5
    wrong = []
    for path in files:
        if path.parent.name == "skill":
            continue  # the agent skill's launcher runs on its own, outside the package
        is_qt = "qt" in path.relative_to(PACKAGE).parts[:-1]
        allowed = QT_ALLOWED if is_qt else BASE_ALLOWED
        for line, module in _imports(path):
            top = module.split(".")[0]
            if top == PACKAGE.name:
                if not is_qt and module.startswith(f"{PACKAGE.name}.qt"):
                    wrong.append(f"{path.relative_to(PACKAGE)}:{line} imports {module} (Qt) in the base package")
            elif top not in allowed:
                wrong.append(f"{path.relative_to(PACKAGE)}:{line} imports {module}")
    assert not wrong, "\n".join(wrong)


def test_the_boundary_check_resolves_relative_imports():
    found = [m for _, m in _imports(PACKAGE / "qt" / "window.py")]
    assert f"{PACKAGE.name}.spark" in found and f"{PACKAGE.name}.qt.host" in found


def test_configure_takes_a_folder_or_a_function(tmp_path, monkeypatch):
    monkeypatch.setattr(sparknh_reader, "_app_name", sparknh_reader._app_name)
    monkeypatch.setattr(sparknh_reader, "_cache_dir", None)  # as before any configure()
    assert sparknh_reader.app_name() == "sparknh-reader"
    assert "sparknh-reader" in sparknh_reader.cache_dir().parts  # unconfigured: its own platformdirs folder
    sparknh_reader.configure("other-app", tmp_path)
    assert sparknh_reader.app_name() == "other-app" and sparknh_reader.cache_dir() == tmp_path
    sparknh_reader.configure("other-app", lambda: tmp_path / "later")
    assert sparknh_reader.cache_dir() == tmp_path / "later"


def test_the_reports_are_top_level_commands():
    res = CliRunner().invoke(app, ["--help"])
    assert res.exit_code == 0
    for command in ("summary", "tree", "callers", "compare", "install-skill"):
        assert command in res.output


def test_theme_hooks(monkeypatch):
    pytest.importorskip("PySide6", reason="the desktop UI is an optional extra: uv sync --extra desktop")
    from textual.color import Color

    from sparknh_reader.qt import theme

    monkeypatch.setattr(theme, "THEMES", dict(theme.THEMES))
    monkeypatch.setattr(theme, "_registered", {})
    monkeypatch.setattr(theme, "_extensions", [])
    theme.register_theme("mine", "Mine", lambda: theme.colors("nord") | {"primary": Color.parse("#123456")})
    assert list(theme.THEMES)[-2:] == ["mine", theme.SYSTEM]  # the system colours stay last
    assert theme.theme_name("mine") == "mine" and theme.colors("mine")["primary"].hex6 == "#123456"
    theme.extend_colors(lambda name, c: c | {"git-dirty": c["warning"]})
    assert theme.colors("dracula")["git-dirty"] == theme.colors("dracula")["warning"]
    assert theme.colors(theme.SYSTEM) is None
