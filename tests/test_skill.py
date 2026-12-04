import os
import subprocess
import sys
from pathlib import Path

from typer.testing import CliRunner

from sparknh_reader import skill_install as skill
from sparknh_reader.cli import app

REPO = Path(__file__).resolve().parents[1]


def launcher(folder: Path, *args: str, path: str | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "PATH": path} if path is not None else None
    script = folder / "spark.py"
    return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, env=env)


def test_install_points_the_skill_at_this_checkout(tmp_path):
    res = CliRunner().invoke(app, ["install-skill", "--dest", str(tmp_path)])
    assert res.exit_code == 0, res.output
    folder = tmp_path / "spark-profile"
    assert (folder / "SKILL.md").read_text(encoding="utf-8").startswith("---\nname: spark-profile\n")
    assert (folder / "checkout.txt").read_text(encoding="utf-8") == str(REPO)
    assert f"runs this checkout: {REPO}" in res.output.replace("\n", "")

    which = launcher(folder, "--which").stdout.split()
    assert which[:3] == ["uv", "run", "--quiet"] and which[-2:] == [str(REPO), "sparknh-reader"]


def test_launcher_without_a_checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(skill, "own_checkout", lambda: None)
    folder, checkout = skill.install(tmp_path)
    assert checkout is None and not (folder / "checkout.txt").exists()

    res = launcher(folder, "--which", path="")  # nothing on PATH: the published version
    assert res.stdout.split() == ["uvx", "--quiet", skill_published(folder)]  # from PyPI
    assert "no local checkout set" in res.stderr

    bad = launcher(folder, "--set-checkout", str(tmp_path))
    assert bad.returncode == 2 and "not a SparkNH Reader checkout" in bad.stderr
    good = launcher(folder, "--set-checkout", str(REPO))
    assert good.returncode == 0 and (folder / "checkout.txt").read_text(encoding="utf-8") == str(REPO)

    skill.install(tmp_path)  # reinstalling from a non-checkout keeps the choice
    assert (folder / "checkout.txt").read_text(encoding="utf-8") == str(REPO)


def skill_published(folder: Path) -> str:
    text = (folder / "spark.py").read_text(encoding="utf-8")
    return text.split('PUBLISHED = "', 1)[1].split('"', 1)[0]


def test_install_for_codex_and_claude(tmp_path, monkeypatch):
    monkeypatch.setattr(skill, "_home", lambda: tmp_path)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    assert skill.detected() == ["claude"]  # nothing found: Claude Code
    (tmp_path / ".codex").mkdir()
    assert skill.detected() == ["codex"]
    (tmp_path / ".claude").mkdir()
    assert skill.detected() == ["claude", "codex"]

    runner = CliRunner()
    base = ["install-skill"]
    res = runner.invoke(app, [*base, "--for", "codex"])
    assert res.exit_code == 0, res.output
    assert (tmp_path / ".agents" / "skills" / "spark-profile" / "SKILL.md").is_file()
    assert not skill.installed("claude") and skill.installed("codex")
    res = runner.invoke(app, base)  # both are found
    assert res.exit_code == 0 and skill.installed("claude") and "for Codex" in res.output
    assert (tmp_path / ".claude" / "commands" / "spark.md").is_file()  # /spark
    assert not (tmp_path / ".agents" / "commands").exists()  # Codex has no commands folder of its own
    assert runner.invoke(app, [*base, "--for", "gemini"]).exit_code == 2


def test_install_for_opencode(tmp_path, monkeypatch):
    monkeypatch.setattr(skill, "_home", lambda: tmp_path)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    (tmp_path / ".config" / "opencode").mkdir(parents=True)
    assert skill.detected() == ["opencode"]
    res = CliRunner().invoke(app, ["install-skill", "--for", "opencode"])
    assert res.exit_code == 0, res.output
    assert (tmp_path / ".config" / "opencode" / "skills" / "spark-profile" / "SKILL.md").is_file()
    command = tmp_path / ".config" / "opencode" / "commands" / "spark.md"  # /spark: OpenCode may not pick the skill up
    text = command.read_text(encoding="utf-8")
    assert "spark-profile" in text and "$ARGUMENTS" in text
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(tmp_path / "oc"))
    assert skill.skills_dir("opencode") == tmp_path / "oc" / "skills"


def test_launcher_accepts_a_checkout_from_before_the_rename(tmp_path):
    folder, _ = skill.install(tmp_path / "skills")
    old = tmp_path / "old"
    old.mkdir()
    (old / "pyproject.toml").write_text('[project]\nname = "gtnh-devenv-tools"\n', encoding="utf-8")
    assert launcher(folder, "--set-checkout", str(old)).returncode == 0
    assert launcher(folder, "--which").stdout.split()[-4:] == [str(old), "gtnh-dev", "tools", "spark"]


def test_refresh_updates_installed_skills_and_keeps_their_checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(skill, "_home", lambda: tmp_path)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    folder = tmp_path / ".claude" / "skills" / "spark-profile"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("old", encoding="utf-8")
    (folder / "checkout.txt").write_text("C:/elsewhere", encoding="utf-8")

    assert skill.refresh_outdated() == ["claude"]
    assert "SparkNH Reader" in (folder / "SKILL.md").read_text(encoding="utf-8") and (folder / "spark.py").is_file()
    assert (folder / "checkout.txt").read_text(encoding="utf-8") == "C:/elsewhere"
    assert not (tmp_path / ".agents").exists()  # not installed for Codex: left alone


def test_a_spark_command_of_the_users_own_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(skill, "_home", lambda: tmp_path)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    mine = tmp_path / ".claude" / "commands" / "spark.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("Light the campfire", encoding="utf-8")  # another /spark, not about this skill
    skill.install(agent="claude")
    assert mine.read_text(encoding="utf-8") == "Light the campfire"


def test_uninstall_keeps_a_spark_command_of_the_users_own():
    folder, _ = skill.install(agent="claude")
    command = skill.commands_dir("claude") / skill.COMMAND
    assert skill.installed("claude") and command.is_file()
    assert skill.uninstall("claude") and not folder.exists() and not command.exists()
    assert not skill.uninstall("claude")  # nothing left to remove
    skill.install(agent="opencode")
    mine = skill.commands_dir("opencode") / skill.COMMAND
    mine.write_text("Light the campfire", encoding="utf-8")  # replaced by the user with their own /spark
    assert skill.uninstall("opencode") and mine.read_text(encoding="utf-8") == "Light the campfire"


def test_found_is_per_agent():
    home = skill._home()
    assert not any(skill.found(a) for a in skill.AGENTS) and skill.detected() == ["claude"]
    (home / ".config" / "opencode").mkdir(parents=True)
    assert skill.found("opencode") and skill.detected() == ["opencode"]


def test_skills_are_refreshed_when_their_files_differ(monkeypatch):
    monkeypatch.setattr(skill, "_version", lambda: "1.1.0")
    folder, _ = skill.install(agent="claude")
    (folder / "checkout.txt").write_text("C:/mine", encoding="utf-8")
    assert skill.state("claude") == "current" and skill.refresh_outdated() == []
    (folder / "SKILL.md").write_text("old", encoding="utf-8")  # same version: a checkout's edit
    assert skill.state("claude") == "outdated" and skill.refresh_outdated() == ["claude"]
    assert (folder / "SKILL.md").read_text(encoding="utf-8") != "old" and skill.state("claude") == "current"
    assert (folder / "checkout.txt").read_text(encoding="utf-8") == "C:/mine"
    command = skill.commands_dir("claude") / skill.COMMAND
    command.write_text(f"old /spark for {skill.SKILL}", encoding="utf-8")
    assert skill.refresh_outdated() == ["claude"] and command.read_text(encoding="utf-8") != "old"
    (folder / "SKILL.md").write_text("from later", encoding="utf-8")
    (folder / skill.VERSION_FILE).write_text("1.2.0", encoding="utf-8")  # a newer reader's: left alone
    assert skill.state("claude") == "newer" and skill.refresh_outdated() == []
    assert skill.state("codex") == "missing"


def test_settings_install_and_remove_the_skill(tmp_path):
    import os

    import pytest

    pytest.importorskip("PySide6", reason="the desktop UI is an optional extra: uv sync --extra desktop")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from sparknh_reader.qt.settings import Settings, SettingsDialog

    QApplication.instance() or QApplication([])
    (skill._home() / ".codex").mkdir()
    dialog = SettingsDialog(Settings(), tmp_path / "config.toml", tmp_path / "cache")
    assert dialog.agent_states["codex"].text() == "Not installed"
    assert "not found on this computer" in dialog.agent_states["claude"].text()
    dialog.agent_buttons["codex"].click()
    assert skill.installed("codex") and dialog.agent_states["codex"].text() == "Installed"
    assert dialog.agent_buttons["codex"].text() == "Remove"
    dialog.agent_buttons["codex"].click()
    assert not skill.installed("codex") and dialog.agent_buttons["codex"].text() == "Install"
