import pytest


@pytest.fixture(autouse=True)
def no_mcp_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never fetch the MCP mappings in tests: spark profiles keep their func_ names."""
    from sparknh_reader import spark

    monkeypatch.setattr(spark, "mcp_names", lambda minecraft: {})


@pytest.fixture(autouse=True)
def own_cache_and_no_update_check(monkeypatch: pytest.MonkeyPatch, tmp_path_factory) -> None:
    """Keep tests out of the real cache folder (saved profiles, update state), and off PyPI and GitHub."""
    import sparknh_reader
    from sparknh_reader import update

    cache = tmp_path_factory.mktemp("cache")
    monkeypatch.setattr(sparknh_reader, "_cache_dir", lambda: cache)
    monkeypatch.setattr(update, "latest_release", lambda: None)


@pytest.fixture(autouse=True)
def own_menu_folder(monkeypatch: pytest.MonkeyPatch, tmp_path_factory) -> None:
    """Menu entries go to a temporary folder, never the real Start menu or app menu."""
    from sparknh_reader import shortcut

    menu = tmp_path_factory.mktemp("menu")
    data = tmp_path_factory.mktemp("data") / "sparknh-reader"  # missing, as before the first entry is made
    real_path = shortcut.path
    monkeypatch.setattr(shortcut, "path", lambda base=None: real_path(base or menu))
    monkeypatch.setattr(shortcut, "_data_dir", lambda: data)
