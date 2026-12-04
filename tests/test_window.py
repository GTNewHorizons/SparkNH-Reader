"""The spark window, opened by the standalone app's host."""

import asyncio
import os
import time

import pytest

pytest.importorskip("PySide6", reason="the desktop UI is an optional extra: uv sync --extra desktop")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sparknh_reader.qt import app as desktop  # noqa: E402
from sparknh_reader.qt.asyncloop import AsyncLoop  # noqa: E402
from sparknh_reader.qt.window import SparkWindow  # noqa: E402


@pytest.fixture
def open_window():
    opened = []

    def open_() -> SparkWindow:
        QApplication.instance() or QApplication([])
        host = desktop.StandaloneHost(desktop.Settings())
        window = SparkWindow(host)
        window.show()
        opened.append((host, window))
        return window

    yield open_
    for host, window in opened:
        window.close()
        host.loop.stop()


def wait_for(check, timeout: float = 20) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def test_spark_window(open_window, monkeypatch):
    from test_spark import profile_bytes

    from sparknh_reader import spark

    asked = []
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: (spark.parse(profile_bytes()), "abc"))
    monkeypatch.setattr(spark, "summary", lambda p, name, thread, windows, *a, **k: "summary\n  12.5%  1.2s  a.B.tick")
    monkeypatch.setattr(
        spark, "focus_report", lambda p, name, method, up, *a, **k: asked.append((method, up)) or f"report of {method}"
    )
    sw = open_window()
    try:
        sw.source.setEditText("abc")
        sw.load()
        wait_for(lambda: sw.text.startswith("summary"))
        sw.show_tab("report")
        assert QApplication.focusWidget() in (sw.report, None)  # None: the offscreen window is not active
        assert not sw.back_button.isEnabled()
        sw.back()
        QTest.keyClick(sw.report, Qt.Key.Key_Escape)
        assert sw.isVisible()  # nothing to go back to: the window stays
        sw.report.show_text(sw.text, 1)  # the cursor on the method line
        sw.report.setFocus()
        QTest.keyClick(sw.report, Qt.Key.Key_Return)  # what it calls
        wait_for(lambda: sw.text == "report of a.B.tick")
        assert asked == [("a.B.tick", False)] and "calls of a.B.tick" in sw.status.text()
        sw.back()
        wait_for(lambda: sw.text.startswith("summary"))
        sw.report.show_text(sw.text, 1)
        QTest.keyClick(sw.report, Qt.Key.Key_C)  # who calls it
        wait_for(lambda: len(asked) == 2)
        assert asked[1] == ("a.B.tick", True)
    finally:
        sw.close()


def test_spark_keys_come_from_settings(open_window, monkeypatch):
    from test_spark import profile_bytes

    from sparknh_reader import spark

    asked = []
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: (spark.parse(profile_bytes()), "abc"))
    monkeypatch.setattr(spark, "summary", lambda p, name, thread, windows, *a, **k: "summary\n  12.5%  1.2s  a.B.tick")
    monkeypatch.setattr(spark, "focus_report", lambda p, name, method, up, *a, **k: asked.append(up) or "report")
    sw = open_window()
    sw.host.settings.keys["spark_callers"] = "K"
    try:
        sw.source.setEditText("abc")
        sw.load()
        wait_for(lambda: sw.text.startswith("summary"))
        sw.show_tab("report")
        assert "K: who calls it" in sw.hint.text()
        sw.report.show_text(sw.text, 1)
        QTest.keyClick(sw.report, Qt.Key.Key_C)  # no longer a key
        QTest.keyClick(sw.report, Qt.Key.Key_K)  # lower case k is not K either
        QApplication.processEvents()
        assert asked == []
        QTest.keyClicks(sw.report, "K")  # typed as K, as Shift+k is
        wait_for(lambda: asked == [True])
        sw.host.settings.keys["spark_copy"] = "Y"
        sw._show_keys()  # what a host does when its key settings change
        assert "Y: copy for an LLM" in sw.hint.text() and sw.copy_button.text().endswith("(Y)")
    finally:
        sw.close()


def test_spark_overview_and_tabs(open_window, monkeypatch):
    from test_spark import profile_bytes

    from sparknh_reader import spark

    monkeypatch.setattr(spark, "mod_packages", lambda: {"a": "Mod A"})
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: (spark.parse(profile_bytes()), "abc"))
    sw = open_window()
    try:
        sw.source.setEditText("abc")
        sw.load()
        wait_for(lambda: sw.digest is not None)
        assert sw.tabs.currentIndex() == sw.tab_keys.index("overview")
        assert sw.cards["tps"].value.text() == "14.7" and "far behind" in sw.cards["tps"].title.text()
        assert sw.cards["gc"].value.text() == "2.9 s" and "MarkSweepCompact" in sw.cards["gc"].detail.text()
        assert "32-bit Java" in sw.findings.text()
        heap_tab = sw.tab_keys.index("heap")
        assert not sw.tabs.isTabVisible(heap_tab) and sw.tabs.isTabVisible(sw.tab_keys.index("entities"))
        rows = range(sw.methods.proxy.rowCount())
        methods = {sw.methods.proxy.index(r, 0).data(Qt.ItemDataRole.UserRole) for r in rows}
        assert {"a.Mod.tick", "a.Mod.helper", "x.Main.run"} <= methods
        assert sw.mods.proxy.index(0, 0).data() == "Mod A"
        tree = sw.tree.model()
        assert tree.data(tree.index(0, 0)).startswith("[x?] Main.run") and tree.data(tree.index(0, 1)) == "100.0%"
        sw._method_action("helper", True)  # who calls it, in the call tree tab
        assert sw.tabs.currentIndex() == sw.tab_keys.index("calls") and sw.focus == ("helper", True)
        assert sw.tree_title.text().startswith("Who calls Mod.helper")
        sw.timeline.picked.emit(2)  # a click on the second minute: every tab shows only it
        wait_for(lambda: sw.digest.view.whole == 10)
        assert sw.windows == [2] and sw.all_minutes.isVisible() and "minute 2" in sw.minute.text()
        sw.all_minutes.click()
        wait_for(lambda: sw.digest.view.whole == 20)
        assert sw.windows is None
        chunk = sw.chunks.proxy.index(0, 0).data(Qt.ItemDataRole.UserRole)
        sw._copy_tp(chunk)
        assert QApplication.clipboard().text() == "/tp -120 ~ 104"
    finally:
        sw.close()


def test_spark_metrics_and_health_report(open_window, monkeypatch):
    from PySide6.QtCore import QEvent, QPoint
    from PySide6.QtGui import QHelpEvent
    from test_spark import START, gtnh_profile, health_bytes, metrics_bytes

    from sparknh_reader import spark
    from sparknh_reader.qt.widgets import HEAT_ROLE, MOD_ROLE, MUTED_ROLE

    profile = spark.parse(gtnh_profile(metrics=metrics_bytes(START - 30 * 60_000, 193, low_tps_at=12)))
    loaded = [(profile, "abc"), (spark.parse_upload(health_bytes()), "hhh")]
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: loaded.pop(0))
    sw = open_window()
    try:
        sw.source.setEditText("abc")
        sw.load()
        wait_for(lambda: sw.digest is not None)
        tps = sw.cards["tps"]
        assert tps.spark.isVisibleTo(sw) and tps.spark.shaded == (START, START + 120_000) and tps.spark.guide == 20
        assert "lowest 12.0 28m00s before the profile" in tps.detail.text()
        assert sw.cards["tick"].spark.log and sw.cards["tick"].spark.second is not None
        assert "players 2" in sw.cards["world"].spark.tip(START)
        assert sw.ink() is sw.ink()  # made once: tables ask for it for every cell
        line = sw.cards["cpu"].spark  # its own tooltip, not the card's (the CPU model)
        assert line.event(QHelpEvent(QEvent.Type.ToolTip, QPoint(60, 10), QPoint(60, 10)))
        assert sw.tabs.isTabVisible(sw.tab_keys.index("calls")) and sw.timeline.isVisibleTo(sw)
        sw.grab()  # paints without errors
        model = sw.tree.model()
        hot = model.index(0, 1)  # the whole thread: 100%, past every threshold
        assert model.data(hot, HEAT_ROLE) == 1.0
        assert not model.data(model.index(0, 0), MUTED_ROLE)  # x.Main: a mod (a guess), so not greyed
        rows = range(sw.mods.proxy.rowCount())
        slots = {sw.mods.proxy.index(r, 0).data(): sw.mods.proxy.index(r, 0).data(MOD_ROLE) for r in rows}
        assert slots.get("a?") == 0
        sw.digest = None
        sw.load()
        wait_for(lambda: sw.digest is not None)
        assert sw.digest.view is None and "TPS fell to 12.0" in sw.findings.text()
        assert not sw.tabs.isTabVisible(sw.tab_keys.index("calls")) and not sw.threads.isVisibleTo(sw)
        assert sw.cards["tps"].spark.shaded is None and not sw.parts.isVisibleTo(sw)
        assert sw.text.startswith("# spark health report hhh")
    finally:
        sw.close()


def test_spark_tile_entities_tab(open_window, monkeypatch):
    from test_spark import gtnh_profile, tile_stats

    from sparknh_reader import spark

    loaded = [
        (spark.parse(gtnh_profile(sparknh_data=2, tiles=tile_stats())), "abc"),
        (spark.parse(gtnh_profile()), "old"),
    ]
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: loaded.pop(0))
    sw = open_window()
    try:
        sw.source.setEditText("abc")
        sw.load()
        wait_for(lambda: sw.digest is not None)
        tab = sw.tab_keys.index("tiles")
        assert sw.tabs.isTabVisible(tab)
        assert sw.tile_types.proxy.index(0, 0).data() == "gregtech:pipe.fluid.steel"
        assert sw.tile_types.proxy.index(0, 1).data() == "1200"
        assert sw.tile_worlds.proxy.rowCount() == 2 and sw.tile_chunks.proxy.rowCount() == 2
        sw.tile_page._pick(1, sw.tile_worlds.proxy.index(1, 0))  # the world with fewer: only its chunk
        assert sw.tile_chunks.proxy.rowCount() == 1
        sw.tile_page.clear()
        assert sw.tile_chunks.proxy.rowCount() == 2 and not sw.tile_page.show_all.isVisibleTo(sw.tile_page)
        sw._copy_tp(sw.tile_chunks.proxy.index(0, 0).data(Qt.ItemDataRole.UserRole))
        assert QApplication.clipboard().text() == "/tp 56 ~ -24"
        sw.show_tab("tiles")
        sw.grab()
        sw.digest = None
        sw.load()
        wait_for(lambda: sw.digest is not None)
        assert not sw.tabs.isTabVisible(tab) and sw.tile_types.proxy.rowCount() == 0
        assert not sw.tabs.isTabVisible(sw.tab_keys.index("loads"))
    finally:
        sw.close()


def test_spark_chunk_loads_tab(open_window, monkeypatch):
    from test_spark import chunk_load_stats, gtnh_profile

    from sparknh_reader import spark

    loaded = [(spark.parse(gtnh_profile(sparknh_data=2, chunk_loads=chunk_load_stats())), "abc")]
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: loaded.pop(0))
    sw = open_window()
    try:
        sw.source.setEditText("abc")
        sw.load()
        wait_for(lambda: sw.digest is not None)
        assert sw.tabs.isTabVisible(sw.tab_keys.index("loads"))
        assert "3 chunks were loaded 4 times or more" in sw.load_summary.text()
        assert sw.load_chunks.proxy.rowCount() == 2 and sw.load_chunks.proxy.index(0, 0).data() == "120"
        assert "PartStorageBus.onNeighborChanged" in sw.load_chunks.proxy.index(0, 5).data()
        assert sw.load_chunks.proxy.index(0, 6).data() == ""  # no unload cause sampled
        assert sw.load_chunks.isColumnHidden(7)  # nothing forced
        assert sw.load_worlds.proxy.rowCount() == 2  # the Nether too: a chunk there, though its totals are 0
        causes, page = sw.load_causes, sw.load_page
        assert causes.proxy.rowCount() == 2 and "PartStorageBus" in causes.proxy.index(0, 0).data()
        assert causes.proxy.index(0, 1).data() == "90"
        page._pick(1, causes.proxy.index(0, 0))  # only the chunks it loaded
        assert sw.load_chunks.proxy.rowCount() == 1 and "(1 of 2)" in page.heading.text()
        page.clear()
        assert sw.load_chunks.proxy.rowCount() == 2
        sw._copy_tp(sw.load_chunks.proxy.index(0, 0).data(Qt.ItemDataRole.UserRole))
        assert QApplication.clipboard().text() == "/tp 56 ~ -24"
        sw.show_tab("loads")
        sw.grab()
    finally:
        sw.close()


def test_spark_forced_chunks_tab(open_window, monkeypatch):
    from test_spark import forced_stats, gtnh_profile, tile_stats

    from sparknh_reader import spark

    loaded = [
        (spark.parse(gtnh_profile(sparknh_data=2, forced=forced_stats(), tiles=tile_stats())), "abc"),
        (spark.parse(gtnh_profile(sparknh_data=2, tiles=tile_stats())), "free"),
    ]
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: loaded.pop(0))
    sw = open_window()
    try:
        sw.source.setEditText("abc")
        sw.load()
        wait_for(lambda: sw.digest is not None)
        assert sw.tabs.isTabVisible(sw.tab_keys.index("forced"))
        assert sw.tile_chunks.proxy.index(0, 6).data() == "gregtech" and not sw.tile_chunks.isColumnHidden(6)
        assert "1200 chunks kept loaded by 3 chunk loading tickets" in sw.forced_summary.text()
        assert "3 of them are listed" in sw.forced_summary.text() and sw.forced_list.proxy.rowCount() == 3
        assert sw.forced_mods.proxy.rowCount() == 2 and sw.forced_mods.proxy.index(0, 0).data() == "gregtech"
        assert sw.forced_list.proxy.rowCount() == 3
        assert sw.forced_mods.isColumnHidden(5) and not sw.forced_mods.isColumnHidden(4)  # no ticket on an entity
        page, row = sw.forced_page, sw.forced_mods.proxy.index(0, 0)
        page._pick(0, row)  # gregtech in the Overworld: only its chunks
        assert sw.forced_list.proxy.rowCount() == 2 and "gregtech" in page.heading.text()
        assert page.show_all.isVisibleTo(page)
        page._pick(0, row)  # again: all
        assert sw.forced_list.proxy.rowCount() == 3 and page.heading.text() == "Chunks"
        sw.show_tab("forced")
        sw.grab()
        sw.digest = None
        sw.load()
        wait_for(lambda: sw.digest is not None)
        assert sw.tile_chunks.isColumnHidden(6)  # nothing forced: no column for it
    finally:
        sw.close()


def test_spark_slow_ticks_tab(open_window, monkeypatch):
    from test_spark import gtnh_profile, slow_tick_stats

    from sparknh_reader import spark

    loaded = [(spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=slow_tick_stats())), "abc")]
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: loaded.pop(0))
    sw = open_window()
    try:
        sw.source.setEditText("abc")
        sw.load()
        wait_for(lambda: sw.digest is not None)
        assert sw.tabs.isTabVisible(sw.tab_keys.index("ticks"))
        assert "40 of 2400 ticks took 50 ms or more" in sw.tick_summary.text()
        assert sw.slow_ticks.proxy.rowCount() == 2 and sw.slow_ticks.proxy.index(0, 0).data() == "1500"
        assert sw.slow_ticks.proxy.index(0, 3).data() == "900"
        assert "By length:" in sw.tick_summary.text()
        assert sw.tick_minutes.proxy.rowCount() == len([w for w in sw.profile.windows if w.ticks])
        top = sw.tick_minutes.proxy.index(0, 0)  # most time in slow ticks first
        assert top.data() == "2" and sw.tick_minutes.proxy.index(0, 3).data() == "1"
        assert len(sw.tick_chart.ticks) == 2 and sw.tick_chart.bands
        sw.show_tab("ticks")
        sw.grab()
        for table in (sw.slow_ticks, sw.tick_minutes):  # the columns share out the width: no gap at the right
            width = table.horizontalHeader().length()
            assert width >= table.viewport().width() and width >= sum(table._spread.values())
        sw._tick_picked(sw.slow_ticks.proxy.index(0, 0).data(Qt.ItemDataRole.UserRole))  # no call tree: its minute
        wait_for(lambda: sw.windows == [2] and sw.tick_chart.selected == {2})
        sw.tick_chart.picked.emit(None)
        wait_for(lambda: not sw.windows)
    finally:
        sw.close()


def test_spark_slow_ticks_tab_measured(open_window, monkeypatch):
    from test_spark import gtnh_profile, measured_ticks, tick_trees

    from sparknh_reader import spark

    loaded = [(spark.parse(gtnh_profile(sparknh_data=3, slow_ticks=measured_ticks() + tick_trees())), "abc")]
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: loaded.pop(0))
    sw = open_window()
    try:
        sw.source.setEditText("abc")
        sw.load()
        wait_for(lambda: sw.digest is not None)
        model = sw.slow_ticks.model_
        headers = [model.headerData(c, Qt.Orientation.Horizontal) for c in range(model.columnCount())]
        assert headers[4:] == ["Slowest worlds (ms)", "Outside worlds ms", "Chunk loads", "Save", "Call tree"]
        first = [sw.slow_ticks.proxy.index(0, c).data() for c in range(4, 8)]  # the slowest: the save
        assert first == ["Personal World 180 300", "1200", "", "save"]
        second = [sw.slow_ticks.proxy.index(1, c).data() for c in range(4, 8)]
        assert second == ["Personal World 180 80, Nether 20", "15", "34 (Nether)", ""]
        assert [sw.slow_ticks.proxy.index(r, 8).data() for r in (0, 1)] == ["slow tick 1", "slow tick 2"]
        names = [sw.threads.itemData(i) for i in range(sw.threads.count())]
        texts = [sw.threads.itemText(i) for i in range(sw.threads.count())]
        assert names[:2] == [None, "Server thread"] and texts[0] == "Threads" and sw.threads.currentIndex() == 1
        ticks = names.index("slow ticks")
        assert names[ticks - 1] is None and texts[ticks - 1] == "Slowest ticks"  # a heading, not a thread
        assert texts[ticks].startswith("All ") and texts[ticks + 1].startswith("Tick #1: ")
        assert not sw.default_thread.isVisibleTo(sw)
        sw.threads.setCurrentIndex(ticks)
        wait_for(lambda: "Thread slow ticks:" in sw.text)
        assert sw.default_thread.isVisibleTo(sw) and sw.default_thread.text() == "Back to Server thread"
        sw._tick_picked(sw.slow_ticks.proxy.index(0, 0).data(Qt.ItemDataRole.UserRole))  # its call tree
        wait_for(lambda: "Thread slow tick 1 (" in sw.text)
        assert sw.threads.currentData() == names[ticks + 1] and sw.tab_keys[sw.tabs.currentIndex()] == "calls"
        sw._tick_picked(sw.slow_ticks.proxy.index(0, 0).data(Qt.ItemDataRole.UserRole))  # again: back
        wait_for(lambda: "Thread Server thread:" in sw.text)
        assert sw.threads.currentIndex() == 1 and not sw.default_thread.isVisibleTo(sw)
    finally:
        sw.close()


def test_spark_lists_profiles_saved_since_it_was_opened(open_window, monkeypatch):
    from pathlib import Path

    from sparknh_reader.qt import window as gui_spark

    monkeypatch.setattr(gui_spark, "saved_profiles", lambda: [])
    sw = open_window()
    try:
        assert sw.source.count() == 0
        monkeypatch.setattr(gui_spark, "saved_profiles", lambda: [Path("cache/spark/new.sparkprofile")])
        sw.hide()
        sw.show()
        assert sw.source.findText("new") == 0
    finally:
        sw.close()


def test_spark_compares_heap_summaries(open_window, monkeypatch, tmp_path):
    from test_spark import HEAP_A, HEAP_B, START, heap_bytes

    from sparknh_reader import spark

    later = tmp_path / "After12345.sparkheap"
    later.write_bytes(heap_bytes(HEAP_B, taken=START + 3_600_000))
    earlier = spark.parse_heap(heap_bytes(HEAP_A, taken=START))
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: (earlier, "Before1234"))
    sw = open_window()
    try:
        sw.source.setEditText("Before1234")
        sw.load()
        wait_for(lambda: sw.heap is not None)
        assert not sw.threads.isVisible() and not sw.stop_compare.isVisible()
        after = spark.parse_heap(later.read_bytes())
        monkeypatch.setattr(spark, "load", lambda source, refresh=False: (after, "After12345"))
        sw.compare_source.setEditText(str(later))
        sw.compare()
        wait_for(lambda: sw.text.startswith("# spark heap growth Before1234 -> After12345"))
        headers = [sw.heap_classes.model_.headerData(c, Qt.Orientation.Horizontal) for c in range(6)]
        assert headers == ["Class", "Mod", "Objects", "Objects +", "Size", "Size +"]
        assert sw.heap_classes.proxy.index(0, 0).data() == "byte[]"  # grew the most
        assert "over 1h00m" in sw.heap_summary.text() and sw.stop_compare.isVisible()
        sw.stop_compare.click()
        wait_for(lambda: sw.text.startswith("# spark heap summary"))
        assert sw.heap_classes.model_.columnCount() == 4
    finally:
        sw.close()


def test_spark_deletes_a_saved_profile(open_window, monkeypatch, tmp_path):
    from test_spark import profile_bytes

    from sparknh_reader.qt import window as gui_spark

    for name in ("aaa", "bbb"):
        (tmp_path / f"{name}.sparkprofile").write_bytes(profile_bytes())
    monkeypatch.setattr(gui_spark, "saved_profiles", lambda: sorted(tmp_path.glob("*.sparkprofile")))
    asked = []
    sw = open_window()
    monkeypatch.setattr(sw, "_confirm_delete", lambda name, kind: asked.append((name, kind)) or len(asked) > 1)
    try:
        assert [sw.saved.item(r, 0).text() for r in range(sw.saved.rowCount())] == ["aaa", "bbb"]
        for times in (1, 2):  # declined, then confirmed
            sw.source.showPopup()
            popup = sw.source.view()
            cross = popup.visualRect(sw.saved.index(0, gui_spark.DELETE_COLUMN)).center()
            QTest.mouseClick(popup.viewport(), Qt.MouseButton.LeftButton, pos=cross)
            wait_for(lambda n=times: len(asked) == n)
        assert asked == [("aaa", "profile"), ("aaa", "profile")]
        wait_for(lambda: sw.saved.rowCount() == 1)
        assert not (tmp_path / "aaa.sparkprofile").exists() and sw.saved.item(0, 0).text() == "bbb"
        assert sw.source.currentText() == ""  # the click on the cross did not pick the row
    finally:
        sw.close()


def test_closing_cancels_what_runs_and_stops_the_loop():
    loop = AsyncLoop()
    started = loop.submit(asyncio.sleep(60))
    time.sleep(0.1)
    begun = time.monotonic()
    loop.stop()
    assert not loop.thread.is_alive() and time.monotonic() - begun < 2.5
    assert started.cancelled() and not loop.tasks


def test_spark_warns_about_objects_kept_alive_outside_the_worlds(open_window, monkeypatch):
    from test_spark import LEAKY_HEAP, LEAKY_WORLD, heap_bytes

    from sparknh_reader import spark

    leaky = spark.parse_heap(heap_bytes(LEAKY_HEAP, sparknh_data=2, world_objects=LEAKY_WORLD))
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: (leaky, "Leaky1234"))
    sw = open_window()
    try:
        sw.source.setEditText("Leaky1234")
        sw.load()
        wait_for(lambda: sw.heap is not None)
        assert "299,931 tile entities, entities, chunks or worlds" in sw.heap_summary.text()
        assert "likely a leak, listed below" in sw.heap_summary.text()
        assert "## Kept alive outside the worlds" in sw.text
        assert sw.kept_box.isVisibleTo(sw) and sw.kept.proxy.rowCount() == 3
        top = [sw.kept.proxy.index(0, c).data() for c in (0, 1, 3)]
        assert top == ["appeng.tile.networking.TileCableBus", "tile entity", "299,800"]
    finally:
        sw.close()


def test_spark_heap_tab_says_when_nothing_is_kept_alive(open_window, monkeypatch):
    from test_spark import LEAKY_HEAP, heap_bytes, world_objects_bytes

    from sparknh_reader import spark

    healthy = world_objects_bytes({"appeng.tile.networking.TileCableBus": 300_000})
    heap = spark.parse_heap(heap_bytes(LEAKY_HEAP, sparknh_data=2, world_objects=healthy))
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: (heap, "Clean1234"))
    sw = open_window()
    try:
        sw.source.setEditText("Clean1234")
        sw.load()
        wait_for(lambda: sw.heap is not None)
        text = sw.heap_summary.text()
        assert "The loaded worlds hold 300,000 tile entities, 0 entities, 0 chunks, 0 worlds" in text
        assert "no sign of a leak" in text and not sw.kept_box.isVisibleTo(sw)
    finally:
        sw.close()


def test_spark_heap_tab_says_when_world_objects_were_not_counted(open_window, monkeypatch):
    from test_spark import LEAKY_HEAP, heap_bytes, profile_bytes

    from sparknh_reader import spark

    loaded = [(spark.parse(profile_bytes()), "abc"), (spark.parse_heap(heap_bytes(LEAKY_HEAP, sparknh_data=2)), "sp")]
    monkeypatch.setattr(spark, "load", lambda source, refresh=False: loaded.pop(0))
    sw = open_window()
    try:
        sw.source.setEditText("abc")
        sw.load()
        wait_for(lambda: sw.digest is not None)
        sw.load()
        wait_for(lambda: sw.heap is not None)
        assert sw.digest is None  # the profile's tabs are gone: a theme change redraws the heap summary
        assert "not counted (single player, or no world loaded)" in sw.heap_summary.text()
        sw.restyle()
        assert "not counted" in sw.heap_summary.text()
    finally:
        sw.close()


def test_spark_drops_stale_results(open_window):
    from sparknh_reader import spark

    sw = open_window()
    got = []
    try:
        sw._call(lambda: time.sleep(0.3) or "older", got.append, kinds=("report",))
        sw._call(lambda: "newer", got.append, kinds=("report",))
        wait_for(lambda: got == ["newer"])
        sw._call(lambda: time.sleep(0.3) or "other upload", got.append)
        sw.heap = spark.Heap()  # loaded meanwhile
        sw._call(lambda: "this upload", got.append)
        wait_for(lambda: got[-1] == "this upload")
        time.sleep(0.4)
        QApplication.processEvents()
        assert got == ["newer", "this upload"]
    finally:
        sw.close()
