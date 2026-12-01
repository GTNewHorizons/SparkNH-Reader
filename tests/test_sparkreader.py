"""The spark reader subpackage stands alone: it is to move to a repo of its own."""

import ast
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from nh_workbench import APP_NAME, config, sparkreader
from nh_workbench.cli import app

PACKAGE = Path(sparkreader.__file__).parent
# Its base package: no Qt, so servers, agents and the terminal UI can use it.
BASE_ALLOWED = set(sys.stdlib_module_names) | {"typer", "rich", "platformdirs"}
QT_ALLOWED = BASE_ALLOWED | {"PySide6", "textual"}


def _imports(path: Path) -> list[tuple[int, str]]:
    """(line, absolute module) of each import in path; relative ones resolved against its package."""
    parts = ["nh_workbench", *path.relative_to(PACKAGE.parent).with_suffix("").parts]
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


def test_imports_nothing_of_nh_workbench_outside_itself():
    files = sorted(PACKAGE.rglob("*.py"))
    assert len(files) > 5
    wrong = []
    for path in files:
        is_qt = "qt" in path.relative_to(PACKAGE).parts[:-1]
        allowed = QT_ALLOWED if is_qt else BASE_ALLOWED
        for line, module in _imports(path):
            top = module.split(".")[0]
            own = module == "nh_workbench.sparkreader" or module.startswith("nh_workbench.sparkreader.")
            if top == "nh_workbench" and own:
                if not is_qt and ".qt" in module.removeprefix("nh_workbench.sparkreader"):
                    wrong.append(f"{path.relative_to(PACKAGE)}:{line} imports {module} (Qt) in the base package")
            elif top not in allowed:
                wrong.append(f"{path.relative_to(PACKAGE)}:{line} imports {module}")
    assert not wrong, "\n".join(wrong)


def test_the_boundary_check_catches_an_import(tmp_path, monkeypatch):
    fake = tmp_path / "sparkreader"
    (fake / "qt").mkdir(parents=True)
    (fake / "qt" / "window.py").write_text("from ... import config\nfrom .. import spark\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "PACKAGE", fake)
    found = [m for _, m in _imports(fake / "qt" / "window.py")]
    assert found == ["nh_workbench.config", "nh_workbench.sparkreader.spark"]


def test_nh_workbench_configures_it():
    assert sparkreader.app_name() == APP_NAME
    assert sparkreader.cache_dir() == config.cache_dir()


def test_configure_takes_a_folder_or_a_function(tmp_path, monkeypatch):
    monkeypatch.setattr(sparkreader, "_app_name", sparkreader._app_name)
    monkeypatch.setattr(sparkreader, "_cache_dir", sparkreader._cache_dir)
    sparkreader.configure("other-app", tmp_path)
    assert sparkreader.app_name() == "other-app" and sparkreader.cache_dir() == tmp_path
    sparkreader.configure("other-app", lambda: tmp_path / "later")
    assert sparkreader.cache_dir() == tmp_path / "later"


def test_nh_workbench_mounts_the_reports_at_tools_spark():
    res = CliRunner().invoke(app, ["tools", "spark", "--help"])
    assert res.exit_code == 0
    for command in ("summary", "tree", "callers", "compare"):
        assert command in res.output


def test_theme_hooks(monkeypatch):
    pytest.importorskip("PySide6", reason="the desktop UI is an optional extra: uv sync --extra desktop")
    from textual.color import Color

    from nh_workbench.sparkreader.qt import theme

    monkeypatch.setattr(theme, "THEMES", dict(theme.THEMES))
    monkeypatch.setattr(theme, "_registered", {})
    monkeypatch.setattr(theme, "_extensions", [])
    theme.register_theme("mine", "Mine", lambda: theme.colors("nord") | {"primary": Color.parse("#123456")})
    assert list(theme.THEMES)[-2:] == ["mine", theme.SYSTEM]  # the system colours stay last
    assert theme.theme_name("mine") == "mine" and theme.colors("mine")["primary"].hex6 == "#123456"
    theme.extend_colors(lambda name, c: c | {"git-dirty": c["warning"]})
    assert theme.colors("dracula")["git-dirty"] == theme.colors("dracula")["warning"]
    assert theme.colors(theme.SYSTEM) is None
