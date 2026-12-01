import pytest


@pytest.fixture(autouse=True)
def no_mcp_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never fetch the MCP mappings in tests: spark profiles keep their func_ names."""
    from sparknh_reader import spark

    monkeypatch.setattr(spark, "mcp_names", lambda minecraft: {})
