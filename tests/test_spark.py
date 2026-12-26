import struct

import pytest
from typer.testing import CliRunner

from sparknh_reader import spark
from sparknh_reader.cli import app

# --- a tiny protobuf writer for synthetic profiles ---


def varint(n: int) -> bytes:
    n &= (1 << 64) - 1
    out = b""
    while True:
        b, n = n & 0x7F, n >> 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def num(field: int, value: int) -> bytes:
    return varint(field << 3) + varint(value)


def dbl(field: int, value: float) -> bytes:
    return varint(field << 3 | 1) + struct.pack("<d", value)


def flt(field: int, value: float) -> bytes:
    return varint(field << 3 | 5) + struct.pack("<f", value)


def blob(field: int, data: bytes | str) -> bytes:
    data = data.encode() if isinstance(data, str) else data
    return varint(field << 3 | 2) + varint(len(data)) + data


def doubles(field: int, values: list[float]) -> bytes:
    return blob(field, struct.pack(f"<{len(values)}d", *values))


def sints(field: int, values: list[int]) -> bytes:
    return blob(field, b"".join(varint((v << 1) ^ (v >> 63)) for v in values))


def floats(field: int, values: list[float]) -> bytes:
    return blob(field, struct.pack(f"<{len(values)}f", *values))


def ints(field: int, values: list[int]) -> bytes:
    return blob(field, b"".join(varint(v) for v in values))


def frame(cls: str, method: str, times: list[float], children: list[int], desc: str = "", line: int = 0) -> bytes:
    out = blob(3, cls) + blob(4, method) + doubles(8, times) + ints(9, children)
    return out + (num(6, line) if line else b"") + (blob(7, desc) if desc else b"")


def str_map(field: int, pairs: dict[str, str]) -> bytes:
    return b"".join(blob(field, blob(1, k) + blob(2, v)) for k, v in pairs.items())


def window(wid: int, start: int, mspt_max: float) -> bytes:
    stats = num(1, 1200) + dbl(4, 19.5) + dbl(5, 30.0) + dbl(6, mspt_max) + num(7, 2) + num(9, -1)
    stats += num(10, 500) + num(11, start) + num(13, 60_000)
    return blob(7, num(1, wid) + blob(2, stats))


def counts(field: int, pairs: dict[str, int]) -> bytes:
    return b"".join(blob(field, blob(1, k) + num(2, v)) for k, v in pairs.items())


def world_stats() -> bytes:
    player = "unknown[class net.minecraft.entity.player.EntityPlayerMP]"
    farm = num(1, -8) + num(2, 6) + num(3, 15) + counts(4, {"Cow": 12, "Item": 3})
    quiet = num(1, 2) + num(2, -3) + num(3, 2) + counts(4, {player: 2})
    overworld = blob(1, "Overworld") + num(2, 17) + blob(3, num(1, 17) + blob(2, farm) + blob(2, quiet))
    nether = blob(1, "Nether") + num(2, 0)
    return num(1, 17) + counts(2, {"Cow": 12, "Item": 3, player: 2}) + blob(3, overworld) + blob(3, nether)


def heap_bytes(
    entries: list[tuple[str, int, int]],
    taken: int = 0,
    up: int = 0,
    sparknh_data: int = 0,
    brand: str = "Forge",
    world_objects: bytes = b"",
) -> bytes:
    platform = num(1, 0) + blob(2, "Forge") + blob(3, "10.13.4.1614") + blob(4, "1.7.10") + num(7, 2) + blob(8, brand)
    platform += num(1000, sparknh_data) if sparknh_data else b""
    stats = blob(1, blob(1, num(1, 2_000_000_000) + num(2, 4_000_000_000))) + num(7, 3) + (num(3, up) if up else b"")
    meta = blob(1, num(1, 1) + blob(2, "SomePlayer")) + blob(2, platform) + blob(3, stats)
    meta += num(5, taken) if taken else b""
    rows = b"".join(
        blob(2, num(1, order) + num(2, count) + num(3, size) + blob(4, cls))
        for order, (cls, count, size) in enumerate(entries)
    )
    return blob(1, meta) + rows + (blob(1000, world_objects) if world_objects else b"")


def world_objects_bytes(*kinds: dict[str, int]) -> bytes:
    """HeapData.world_objects as SparkNH 2 sends it: tile entities, entities, chunks, worlds, each class -> count."""
    return b"".join(
        blob(n, blob(1, cls) + (num(2, count) if count else b""))
        for n, counts in enumerate(kinds, 1)
        for cls, count in counts.items()
    )


# A leaking AE2 cable bus (with a level emitter on it) next to a healthy chest; one world too many.
LEAKY_HEAP = [
    ("appeng.tile.networking.TileCableBus", 300_574, 24_045_920),
    ("appeng.parts.automation.PartLevelEmitter", 294_112, 35_293_440),
    ("net.minecraft.tileentity.TileEntityChest", 2_000, 160_000),
    ("net.minecraft.entity.item.EntityItem", 150, 30_000),
    ("net.minecraft.world.chunk.Chunk", 1_163, 148_864),
    ("net.minecraft.world.WorldServerMulti", 3, 1_200),
    ("net.minecraft.world.WorldServer", 1, 400),
]
LEAKY_WORLD = world_objects_bytes(
    {"appeng.tile.networking.TileCableBus": 774, "net.minecraft.tileentity.TileEntityChest": 1_990, "a.Unused": 0},
    {"net.minecraft.entity.item.EntityItem": 20},
    {"net.minecraft.world.chunk.Chunk": 1_158},
    {"net.minecraft.world.WorldServer": 1, "net.minecraft.world.WorldServerMulti": 2},
)


START = 1_795_000_000_000


def profile_bytes(frames: list[bytes] | None = None, sources: bytes = b"") -> bytes:
    # Main.run -> Mod.tick -> Mod.helper -> Mod.tick (recursion), and Main.run -> World.tick -> Mod.tick
    frames = frames or [
        frame("x.Main", "run", [10, 10], [1, 2]),
        frame("a.Mod", "tick", [6, 2], [3]),
        frame("net.minecraft.World", "tick", [3, 7], [4]),
        frame("a.Mod", "helper", [5, 1], [5]),
        frame("a.Mod", "tick", [2, 6], []),
        frame("a.Mod", "tick", [1, 0], []),
    ]
    thread = blob(1, "Server thread") + b"".join(blob(3, f) for f in frames) + doubles(4, [10, 10]) + ints(5, [0])
    platform = num(1, 0) + blob(2, "Forge") + blob(3, "10.13.4.1614") + blob(4, "1.7.10") + num(7, 2)
    stats = blob(4, dbl(1, 14.7) + dbl(2, 18.7) + dbl(3, 19.5))
    stats += blob(5, blob(1, dbl(1, 20) + dbl(2, 900) + dbl(4, 16.5) + dbl(5, 35.2)))
    old_gen = blob(1, "G1 Old Gen") + blob(3, num(1, 3_000_000_000))
    heap = num(1, 1_600_000_000) + num(2, 3_000_000_000) + num(4, 3_500_000_000)
    stats += blob(1, blob(1, heap) + blob(3, old_gen)) + num(7, 2) + num(3, 1_800_000)
    stats += blob(8, world_stats())
    java = blob(1, "Adoptium") + blob(2, "25") + blob(4, "-Xmx8G --add-opens=java.base/java.io=ALL-UNNAMED")
    full_gc = blob(3, blob(1, "MarkSweepCompact") + blob(2, num(1, 7) + dbl(2, 2858.0)))
    system = blob(1, num(1, 2)) + full_gc + blob(6, java) + blob(9, blob(1, "OpenJDK 32-Bit Server VM"))
    creator = num(1, 1) + blob(2, "SomePlayer") + blob(3, "d96247b3-0000")
    aggregator = num(1, 1) + num(3, 200_000) + num(4, 34)
    meta = blob(1, creator) + num(2, START) + num(3, 4000) + blob(5, aggregator) + blob(7, platform)
    meta += blob(8, stats) + blob(9, system) + num(11, START + 120_000) + num(12, 2400)
    windows = window(100, START, 900.0) + window(101, START + 60_000, 120.0)
    return blob(1, meta) + blob(2, thread) + sources + ints(6, [100, 101]) + windows


@pytest.fixture
def profile() -> spark.Profile:
    return spark.parse(profile_bytes())


def test_parse_reads_metadata_and_frames(profile):
    p = profile
    assert (p.platform, p.minecraft, p.spark_version) == ("Forge", "1.7.10", "data format 2")
    assert p.ticked and p.tick_threshold_ms == 200 and p.included_ticks == 34 and p.ticks == 2400
    assert p.tps == (14.7, 18.7, 19.5) and p.mspt["p95"] == 35.2 and p.mspt["max"] == 900
    assert p.heap_total == 3_000_000_000 and p.duration_ms == 120_000 and p.interval_us == 4000
    assert [w.id for w in p.windows] == [1, 2] and p.windows[0].tile_entities == -1
    t = p.threads[0]
    assert t.name == "Server thread" and t.roots == [0] and len(t.frames) == 6
    assert t.frames[3].key == "a.Mod.helper" and t.frames[0].children == [1, 2]


def test_own_and_total_time(profile):
    view = spark.View(profile, profile.threads[0])
    assert view.whole == 20
    own = view.own_by_method()
    assert own["a.Mod.tick"] == 11 and own["a.Mod.helper"] == 5 and own["x.Main.run"] == 2
    total = view.total_by_method()
    assert total["a.Mod.tick"] == 16  # the recursive call inside is not counted twice
    assert total["a.Mod.helper"] == 6 and total["x.Main.run"] == 20
    assert view.own_by_package() == {"x (package)": 2, "a (package)": 16, "minecraft": 2}


def test_one_window_only(profile):
    view = spark.View(profile, profile.threads[0], windows=[2])
    assert view.whole == 10 and view.own_by_method()["a.Mod.tick"] == 7


def test_callers_and_callees_merge_call_sites(profile):
    view = spark.View(profile, profile.threads[0])
    starts = view.matches("mod.TICK")
    assert sorted(starts) == [1, 4]  # outermost only: the recursive one sits inside 1
    down = spark.callees(view, starts)
    tick = down.children["a.Mod.tick"]
    assert tick.total == 16 and tick.children["a.Mod.helper"].children["a.Mod.tick"].total == 1
    up = spark.callers(view, view.matches("helper"))
    helper = up.children["a.Mod.helper"]
    assert helper.total == 6 and helper.children["a.Mod.tick"].children["x.Main.run"].total == 6


def test_deep_recursion_folds_into_one_row():
    def chain(keys: list[str], own: float) -> spark.Merged:
        """keys calling each other in turn, each taking `own` itself, and the last one calling leaf for 1."""
        node = spark.Merged(keys[-1], own + 1, {"leaf": spark.Merged("leaf", 1)})
        for key in reversed(keys[:-1]):
            node = spark.Merged(key, node.total + own, {node.key: node})
        return node

    run = chain(["run", *"ab" * 12], 1)  # a and b call each other 11 deep
    top = spark.fold_recursion(spark.Merged("", run.total, {"run": run}))
    a = top.children["run"].children["a"]
    assert a.recursion == 11 and a.total == 25 and set(a.children) == {"b"}
    b = a.children["b"]
    assert b.total == 13 and b.children["leaf"].total == 1  # its own 12 and the leaf; the inner a went up to a
    assert top.total == run.total

    shallow = chain(["run", *"a" * 11], 1)  # 10 deep: left as it is
    assert spark.fold_recursion(spark.Merged("", 13, {"run": shallow})).children["run"] is shallow


def test_summary_report(profile):
    text = spark.summary(profile, "abc")
    assert "Mode: only ticks over 200 ms were kept (34 of 2400 ticks)" in text
    assert "SomePlayer" not in text and "d96247b3" not in text  # who recorded it stays out
    assert "JVM args: -Xmx8G (+1 --add-opens/--add-exports)" in text
    assert "## Worst minutes" in text and text.index("1     0.0s") < text.index("2    1m00s")
    assert " 55.0%  a.Mod.tick" in text  # own time, 11 of 20 ms
    assert " 80.0%  a.Mod.tick" in text  # total time, 16 of 20
    by_mod = text.split("### Own time by mod")[1].split("###")[0]
    assert "; ? marks a mod guessed from the package)" in by_mod and "  a?" in by_mod and "(package)" not in text
    focus = spark.focus_report(profile, "abc", "helper", up=True)
    assert (
        "Matched 1 method(s): a.Mod.helper" in focus
        and "Mod.helper\n" in focus
        and "< Mod.tick\n" in focus
        and "< [x?] Main.run" in focus
    )
    with pytest.raises(spark.ProfileError, match="no frame matching"):
        spark.focus_report(profile, "abc", "nothing", up=False)


def test_mod_of_a_class(monkeypatch):
    table = {"galaxyspace": "GalaxySpace", "micdoodle8.mods.galacticraft.core": "Galacticraft", "gregtech": "GT"}
    monkeypatch.setattr(spark, "mod_packages", lambda: table)
    assert spark.package_of("galaxyspace.core.dimension.ChunkProviderSpaceCraters") == "GalaxySpace"
    assert spark.package_of("micdoodle8.mods.galacticraft.core.util.WorldUtil") == "Galacticraft"
    assert spark.package_of("micdoodle8.mods.galacticraft.planets.X") == "micdoodle8.mods.galacticraft (package)"
    assert spark.package_of("com.gtnewhorizon.gtnhlib.util.data.Lazy") == "com.gtnewhorizon.gtnhlib (package)"
    assert spark.package_of("mods.railcraft.common.Thing") == "mods.railcraft (package)"
    assert spark.package_of("cpw.mods.fml.common.eventhandler.EventBus") == "forge"
    assert spark.package_of("net.minecraft.world.World") == "minecraft"  # never taken from the table
    assert spark.package_of("libc.so.6") == "native code"
    assert spark.package_of("a.CommonProxy$$Lambda/0x10adfab0") == "a (package)"  # a lambda, not native code
    assert spark.package_of("a.B", {"a.B": "SomeMod"}) == "SomeMod"


def test_shipped_mod_table():
    table = spark.mod_packages()
    assert table["gregtech"] == "GregTech" and table["galaxyspace"] == "GalaxySpace"
    assert not any(k.startswith(("net.minecraft", "cpw.mods.fml", "java.")) for k in table)


def test_sources(tmp_path, monkeypatch):
    assert spark.code_of("https://spark.lucko.me/pWtoY8WVPg?hl=10") == "pWtoY8WVPg"
    assert spark.code_of("dXUoiL8JBW") == "dXUoiL8JBW"
    assert spark.code_of(str(tmp_path / "x.sparkprofile")) is None

    downloads = []

    def fake_download(code):
        downloads.append(code)
        return profile_bytes()

    monkeypatch.setattr(spark, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(spark, "_download", fake_download)
    p, name = spark.load("https://spark.lucko.me/AbCdEf1234")
    assert name == "AbCdEf1234" and p.platform == "Forge"
    spark.load("AbCdEf1234")  # saved copy
    saved = tmp_path / "cache" / "spark" / "AbCdEf1234.sparkprofile"
    assert downloads == ["AbCdEf1234"] and saved.read_bytes()[:2] == spark._GZIP  # kept gzipped
    assert spark.saved_info(saved).recorded == spark.load(str(saved))[0].start
    saved.write_bytes(profile_bytes())  # saved before they were gzipped
    assert spark.load("AbCdEf1234")[0].platform == "Forge"

    with pytest.raises(spark.ProfileError, match="not a spark sampler"):
        spark.parse(blob(1, b""))


def test_cli_needs_no_checkouts(tmp_path):
    file = tmp_path / "lag.sparkprofile"
    file.write_bytes(profile_bytes())
    runner = CliRunner()
    base: list[str] = []
    res = runner.invoke(app, [*base, "summary", str(file)])
    assert res.exit_code == 0, res.output
    assert res.output.startswith("# spark profile lag")
    res = runner.invoke(app, [*base, "callers", str(file), "helper", "--window", "1"])
    assert res.exit_code == 0 and "Only" not in res.output and "Mod.helper" in res.output
    res = runner.invoke(app, [*base, "tree", str(file), "tick", "--no-fold"])
    assert res.exit_code == 0 and "Mod.tick" in res.output
    res = runner.invoke(app, [*base, "tree", str(file), "nope"])
    assert res.exit_code == 1


def test_native_and_library_time_counts_for_the_mod_that_asked():
    # mod tick -> minecraft region file -> java -> native: the mod asked for it
    frames = [
        spark.Frame("a.Mod", "tick", 0, [10], [1]),
        spark.Frame("net.minecraft.RegionFile", "write", 0, [8], [2]),
        spark.Frame("java.io.FileDescriptor", "sync", 0, [6], [3]),
        spark.Frame("libc.so.6", "fsync", 0, [5], []),
        spark.Frame("java.lang.Thread", "sleep", 0, [4], []),  # nobody but the JVM above it
    ]
    p = spark.Profile(threads=[spark.Thread("Server thread", frames, [0, 4], [14])])
    view = spark.View(p, p.threads[0])
    assert view.owners() == ["a (package)", "minecraft", "a (package)", "a (package)", "java"]
    # the main thread's sleep with nothing above it: waiting for the next tick, no one's work
    assert view.own_by_package() == {"a (package)": 2 + 1 + 5, "minecraft": 2, spark.IDLE: 4}
    own = view.own_by_method()
    assert own["libc.so.6.fsync in FileDescriptor.sync"] == 5 and own[spark.WAITING_TICK] == 4
    assert view.drill_key("libc.so.6.fsync in FileDescriptor.sync") == "java.io.FileDescriptor.sync"
    assert view.drill_key(spark.WAITING_TICK) == "java.lang.Thread.sleep"


def test_readable_method_names(monkeypatch):
    monkeypatch.setattr(spark, "mcp_names", lambda minecraft: {"func_73154_d": "provideChunk"})
    p = spark.readable(spark.parse(profile_bytes()))
    assert p.names == "" and p.threads[0].frames[0].method == "run"  # no func_ names: nothing to do
    p.threads[0].frames[0].method = "func_73154_d"
    p.threads[0].frames[1].method = "func_99999_x"  # not in the mappings: kept
    spark.readable(p)
    assert p.names == "mcp" and [f.method for f in p.threads[0].frames[:2]] == ["provideChunk", "func_99999_x"]
    assert "method names from MCP" in spark.summary(p, "abc")
    monkeypatch.setattr(spark, "mcp_names", lambda minecraft: {})
    p.threads[0].frames[0].method = "func_73154_d"
    assert spark.readable(p).names == "raw" and "func_ names left as is" in spark.summary(p, "abc")


def test_unnamed_methods_take_later_names_and_keep_mixin_suffixes(monkeypatch):
    mappings = {
        spark.MCP_URL: {"func_78471_a": "renderWorld"},
        spark.MCP_LATER_URLS[0]: {"func_147456_g": "updateBlocks", "func_78471_a": "renamedLater"},
        spark.MCP_LATER_URLS[2]: {"func_147456_g": "tickBlocks", "func_72375_a": "preparePlayer"},
    }
    monkeypatch.setattr(spark, "_mcp_methods", lambda url: dict(mappings.get(url, {})))
    names = spark._mcp_merged()
    assert names["func_78471_a"] == "renderWorld"  # 1.7.10's own name wins
    assert names["func_147456_g"] == "updateBlocks/func_147456_g"  # nearest first, its id kept for the 1.7.10 code
    assert names["func_72375_a"] == "preparePlayer/func_72375_a"
    monkeypatch.setattr(spark, "mcp_names", lambda minecraft: names)
    p = spark.parse(profile_bytes())
    p.threads[0].frames[0].method = "func_78471_a$surround$1"  # Angelica wraps it
    p.threads[0].frames[1].method = "func_147456_g"
    spark.readable(p)
    assert [f.method for f in p.threads[0].frames[:2]] == ["renderWorld$surround$1", "updateBlocks/func_147456_g"]
    line = " 3.5%  1.1s  WorldServer.updateBlocks/func_147456_g  (own 3.5%)"
    assert spark.method_on_line(line) == "WorldServer.updateBlocks/func_147456_g"  # Enter, t and c still work


def test_report_lines_name_their_method_or_minute():
    for amount in ("1m05s", "12.5s", "12 MiB", "1.2 GiB", "512 KiB", "12 B"):  # times, or bytes when allocating
        assert spark.method_on_line(f" 12.3% {amount:>8}  [GregTech] Foo.bar  (own 1.0%)") == "Foo.bar"
    assert spark.method_on_line(" 55.0%  a.Mod.tick") == "a.Mod.tick"
    assert spark.window_on_line("3   2m00s   1200  20.0        3.1     980   45%") == 3
    assert spark.window_on_line("    1500 ms  at 1m10s (minute 2)  GC 900 ms") == 2  # a slow tick
    assert spark.window_on_line("    1500 ms  at 1m10s") is None  # outside every minute


def test_methods_merged_by_mixins_count_for_the_mixins_mod(monkeypatch):
    monkeypatch.setattr(spark, "mod_packages", lambda: {})
    ci = "(Lorg/spongepowered/asm/mixin/injection/callback/CallbackInfo;)V"
    frames = [
        frame("net.minecraft.World", "tick", [20, 20], [1, 2, 4]),
        frame("net.minecraft.World", "handler$zza000$onTick", [8, 8], [], desc=ci),  # async-profiler: descriptor
        frame("net.minecraft.Entity", "handler$zzb000$move", [6, 6], [3], line=42),  # java sampler: line only
        frame("net.minecraft.Entity", "moveEntity", [2, 2], [], line=40),  # same class, not merged
        frame("a.Mod", "tick", [4, 4], [], desc="()V"),
    ]
    sources = str_map(3, {"a.Mod": "modA"})
    sources += str_map(4, {f"net.minecraft.World;handler$zza000$onTick;{ci}": "angelica"})
    sources += str_map(5, {"net.minecraft.Entity;42": "hodgepodge"})
    p = spark.parse(profile_bytes(frames, sources))
    assert [f.source for f in p.threads[0].frames] == ["", "angelica", "hodgepodge", "", ""]
    view = spark.View(p, p.threads[0])
    assert view.owners() == ["minecraft", "angelica", "hodgepodge", "minecraft", "modA"]
    assert view.mod("net.minecraft.World.handler$zza000$onTick") == "angelica"
    assert view.mod("net.minecraft.World.tick") == "minecraft"
    text = spark.summary(p, "abc", min_pct=1)
    assert "[angelica] World.handler$zza000$onTick" in text and "[hodgepodge] Entity.handler$zzb000$move" in text
    assert "[modA] Mod.tick" in text

    old = spark.parse(profile_bytes(frames, str_map(3, {"a.Mod": "modA"})))  # spark builds without the maps
    assert spark.View(old, old.threads[0]).owners() == ["minecraft"] * 4 + ["modA"]


def test_call_paths_name_the_mods(monkeypatch):
    monkeypatch.setattr(spark, "mod_packages", lambda: {"a": "Mod A"})
    p = spark.parse(profile_bytes())
    text = spark.summary(p, "abc", min_pct=1)
    assert "[Mod A] Mod.tick" in text and "[x?] Main.run" in text
    assert "[Mod A] Mod.helper" not in text  # same mod as its caller: no new tag


def test_entities_by_world_and_chunk(profile):
    assert profile.world_entities == {"Overworld": 17, "Nether": 0}
    assert profile.entity_counts["Player"] == 2  # spark's unknown[class ...EntityPlayerMP]
    farm = max(profile.chunks, key=lambda c: c.total)
    assert (farm.world, farm.x, farm.z, farm.total) == ("Overworld", -8, 6, 15)
    text = spark.summary(profile, "abc")
    assert "## Entities: 17" in text and "By world: Overworld 17" in text and "Nether" not in text
    assert "   15  Overworld  x -120 z 104      Cow 12, Item 3" in text


def test_saved_info(tmp_path):
    saved = tmp_path / "abc.sparkprofile"
    saved.write_bytes(profile_bytes())
    heap = tmp_path / "def.sparkheap"
    heap.write_bytes(heap_bytes(HEAP_A))
    info = spark.saved_info(saved)
    assert (info.kind, info.recorded, info.length_ms) == ("profile", START, 120_000) and info.downloaded > 0
    assert spark.saved_info(heap).kind == "heap summary"
    broken = tmp_path / "bad.sparkprofile"
    broken.write_bytes(b"\xff\xff")
    assert spark.saved_info(broken).recorded == 0  # listed anyway, without a date


def test_memory_and_machine_details(profile):
    assert (profile.heap_max, profile.old_gen_live, profile.uptime_ms) == (3_500_000_000, 3_000_000_000, 1_800_000)
    assert profile.gc_since_start["MarkSweepCompact"].collections == 7 and profile.engine == "java"
    text = spark.summary(profile, "abc")
    assert "heap 1.5 GiB used, 2.8 GiB allocated, 3.3 GiB max; old gen after the last GC 2.8 GiB" in text
    assert "GC since start MarkSweepCompact 7x avg 2.9 s" in text and "up 30m00s" in text
    assert "Java Adoptium 25 (OpenJDK 32-Bit Server VM)" in text


def test_findings(profile):
    text = spark.summary(profile, "abc")
    findings = text[text.index("## Findings") : text.index("## Worst minutes")]
    for expected in (
        "[warn] GC MarkSweepCompact: 7 collections since start, 2.9 s each on average",
        "[warn] Max heap 3.3 GiB: GTNH usually needs 6 GiB or more",
        "[warn] After the last GC 2.8 GiB of 3.3 GiB was still in use",
        "[warn] 32-bit Java",
        "[warn] Only 2 CPU thread(s)",
    ):
        assert expected in findings
    assert "froze" not in findings  # the slowest tick took 900 ms


def test_where_the_tick_goes(monkeypatch):
    monkeypatch.setattr(spark, "mod_packages", lambda: {"galaxyspace": "GalaxySpace", "serverutils": "ServerUtilities"})
    frames = [
        spark.Frame("net.minecraft.server.MinecraftServer", "run", 0, [20], [1, 3, 5]),
        spark.Frame("net.minecraft.network.NetworkSystem", "networkTick", 0, [8], [2]),
        spark.Frame("galaxyspace.Gen", "provideChunk", 0, [6], []),  # set off by a packet: world generation
        spark.Frame("java.lang.Thread", "sleep", 0, [2], []),  # between ticks
        spark.Frame("java.lang.Thread", "sleep", 0, [3], []),  # waiting for the backup's chunk writes
        spark.Frame("serverutils.task.backup.BackupTask", "execute", 0, [4], [4]),
    ]
    p = spark.Profile(threads=[spark.Thread("Server thread", frames, [0], [20])])
    view = spark.View(p, p.threads[0])
    parts = {label: total for label, (total, _) in spark.tick_parts(view).items()}
    assert parts == {"network": 2, "world generation": 6, spark.IDLE: 2, "backups": 4}
    found = [f"[{f.level}] {f.text}" for f in spark.findings(p, view)]
    assert "[warn] World generation takes 30% of the server thread's time (GalaxySpace 30.0%)" in found[0]
    assert "[warn] Backups take 20% of the server thread's time" in found
    assert not any(f.startswith("[warn] GalaxySpace") for f in found)  # already named for world generation
    assert "[info] The server thread waits 10.0% of the time between ticks (headroom)" in found


def test_where_the_tick_goes_by_minute():
    frames = [
        spark.Frame("net.minecraft.server.MinecraftServer", "run", 0, [20, 10], [1, 3, 5]),
        spark.Frame("net.minecraft.network.NetworkSystem", "networkTick", 0, [8, 1], [2]),
        spark.Frame("galaxyspace.Gen", "provideChunk", 0, [6, 0], []),
        spark.Frame("java.lang.Thread", "sleep", 0, [2, 5], []),
        spark.Frame("java.lang.Thread", "sleep", 0, [3, 0], []),  # inside the backup: its time, not headroom
        spark.Frame("serverutils.task.backup.BackupTask", "execute", 0, [4, 0], [4]),
    ]
    windows = [spark.Window(i, 0, 60_000, 1200, 20, 1, 1, 0, 0, 0, 0, 0) for i in (1, 2)]
    p = spark.Profile(windows=windows, threads=[spark.Thread("Server thread", frames, [0], [20, 10])])
    view = spark.View(p, p.threads[0], [2])  # whichever minutes the view weighs: every minute
    assert spark.parts_by_window(view) == [
        {"": 6, "network": 2, "world generation": 6, spark.IDLE: 2, "backups": 4},
        {"": 4, "network": 1, spark.IDLE: 5},
    ]


def test_client_frame_limit_is_headroom(monkeypatch):
    monkeypatch.setattr(spark, "mod_packages", lambda: {"com.gtnewhorizons.angelica": "Angelica"})
    frames = [
        spark.Frame("net.minecraft.client.Minecraft", "runGameLoop", 0, [20], [1, 3]),
        spark.Frame("com.gtnewhorizons.angelica.rendering.FramePacer", "beforePresent", 0, [12], [2]),
        spark.Frame("org.lwjgl.system.JNI", "invokeJV", 0, [12], []),  # the frame limiter's sleep, in LWJGL
        spark.Frame("net.minecraft.client.renderer.EntityRenderer", "updateCameraAndRender", 0, [8], [4]),
        spark.Frame("com.gtnewhorizons.angelica.Render", "draw", 0, [2], []),
    ]
    p = spark.Profile(client=True, threads=[spark.Thread("Client thread", frames, [0], [20])])
    view = spark.View(p, p.threads[0])
    # the frame limiter's sleep is headroom, not Angelica's work; LWJGL's time otherwise counts for its caller
    assert view.own_by_package()["Angelica"] == 2 and view.own_by_package()[spark.IDLE] == 12
    assert view.own_by_method()[spark.WAITING_FRAME] == 12
    parts = {label: total for label, (total, _) in spark.tick_parts(view).items()}
    assert parts == {spark.IDLE: 12, "rendering": 8}
    found = [f"[{f.level}] {f.text}" for f in spark.findings(p, view)]
    assert not any(f.startswith("[warn]") for f in found)  # Angelica works 10%: its sleep is not counted
    assert any("waits 60.0% of the time for the next frame" in f for f in found)


def test_client_waits_by_pacer_and_buffer_swap():
    frames = [
        spark.Frame("net.minecraft.client.Minecraft", "runGameLoop", 0, [100], [1, 3]),
        spark.Frame("com.gtnewhorizons.angelica.rendering.PacerCore", "beginFrame", 0, [40], [2]),
        spark.Frame("com.gtnewhorizons.angelica.rendering.PacerSleeper", "sleepUntil", 0, [40], []),
        spark.Frame("org.lwjglx.opengl.Display", "swapBuffers", 0, [50], [4]),
        spark.Frame("org.lwjgl.sdl.SDLVideo", "SDL_GL_SwapWindow", 0, [50], []),
    ]
    p = spark.Profile(client=True, threads=[spark.Thread("Client thread", frames, [0], [100])])
    parts = {label: total for label, (total, _) in spark.tick_parts(spark.View(p, p.threads[0])).items()}
    assert parts == {spark.IDLE: 40, spark.SWAP: 50}
    found = spark.findings(p, spark.View(p, p.threads[0]))
    assert not [f.text for f in found if f.level == "warn"]  # no mod's work
    assert any(f.text.startswith("Showing finished frames takes 50% of the client thread's time") for f in found)


def test_angelica_texture_delete_stall():
    def profile(upload_ms: float, deleting: bool = True) -> spark.Profile:
        gl = "com.gtnewhorizons.angelica.glsm.GLStateManager"
        frames = [
            spark.Frame("net.minecraft.client.Minecraft", "runTick", 0, [100], [1]),
            spark.Frame("betterquesting.api2.client.gui.CanvasQuestLine", "release", 0, [upload_ms], [2]),
            spark.Frame("net.minecraft.client.renderer.texture.TextureUtil", "deleteTexture", 0, [upload_ms], [3]),
            spark.Frame(gl, "deferDeleteTexture" if deleting else "glTexImage2D", 0, [upload_ms], [4]),
            spark.Frame("com.gtnewhorizons.angelica.lwjgl3.Lwjgl3GLRenderBackend", "texImage2D", 0, [upload_ms], [5]),
            spark.Frame("org.lwjgl.opengl.GL11C", "nglTexImage2D", 0, [upload_ms], []),
        ]
        return spark.Profile(client=True, threads=[spark.Thread("Client thread", frames, [0], [100])])

    told = (
        "Angelica stalls the graphics driver when textures are deleted (deleted by BetterQuesting): 90.0% of the"
        " client thread's time. Fixed in Angelica 2.2.36: update it"
    )
    found = found_in(profile(90))
    assert told in found and not any(f.startswith("Angelica takes") for f in found)  # one warning
    assert not any("textures are deleted" in f for f in found_in(profile(2)))
    ordinary = found_in(profile(90, deleting=False))  # an upload that is no delete
    assert not any("textures are deleted" in f for f in ordinary)


def test_other_kinds_of_tick_work():
    kinds = {
        ("cpw.mods.fml.common.FMLCommonHandler", "onPostServerTick"): spark.TICK_HANDLERS,
        ("net.minecraft.world.SpawnerAnimals", "findChunksForSpawning"): "mob spawning",
        ("net.minecraft.world.WorldServer", "func_147456_g"): "block ticks",
        ("net.minecraft.world.WorldServer", "tickUpdates"): "block ticks",
        ("net.minecraft.world.gen.ChunkProviderServer", "unloadQueuedChunks"): "chunk unloading",
        ("a.TileWireless", "onChunkUnload"): "chunk unloading",
    }
    n = len(kinds)
    frames = [spark.Frame("net.minecraft.server.MinecraftServer", "tick", 0, [100], list(range(1, n + 1)))]
    frames += [spark.Frame(cls, method, 0, [10], []) for cls, method in kinds]
    p = spark.Profile(threads=[spark.Thread("Server thread", frames, [0], [100])])
    parts = {label: total for label, (total, _) in spark.tick_parts(spark.View(p, p.threads[0])).items()}
    assert parts == {spark.TICK_HANDLERS: 10, "mob spawning": 10, "block ticks": 20, "chunk unloading": 20}
    assert any(f.endswith("other work 40.0%") for f in found_in(p))


def one_slow_tick(ms: float, samples: int, save: int = 0) -> spark.Profile:
    """A slow tick (data version 3, sampled every 10 ms) in a backup's wait for the chunk writes, after a save."""
    refs = [
        "net.minecraft.server.MinecraftServer.tick", "net.minecraft.server.MinecraftServer.saveAllWorlds",
        "serverutils.task.backup.BackupRoutine.flushChunkSaves",
        "net.minecraft.world.storage.ThreadedFileIOBase.waitForFinish", "java.lang.Thread.sleep",
    ]  # fmt: skip
    listed = ints(8, [70_500]) + floats(9, [ms]) + ints(10, [0]) + blob(12, "Overworld") + ints(13, [1])
    listed += ints(14, [0]) + floats(15, [50]) + floats(16, [0]) + ints(17, [0]) + ints(18, [-1]) + ints(19, [save])
    part = samples // 5
    tree = num(1, 70_500) + flt(2, ms) + num(3, samples) + ints(4, [0, 1, 2, 3, 4]) + ints(5, [1, 1, 2, 1, 1])
    tree += ints(6, [samples, part, 4 * part, 4 * part, 4 * part])
    stats = dbl(1, 50) + num(2, 2400) + num(3, 1) + listed + b"".join(blob(20, r) for r in refs) + blob(21, tree)
    # num(3) of the metadata is the interval in microseconds: 10 there, 10 ms here
    p = spark.parse(gtnh_profile(sparknh_data=3, slow_ticks=stats))
    p.interval_us = 10_000
    return p


def test_a_freeze_says_what_it_did():
    p = one_slow_tick(2_000, 200)
    tick = p.slow_ticks.listed[0]
    cause = spark.tick_cause(p, tick)
    assert cause.startswith("backups 80% (mostly ServerUtilities), ") and cause.endswith("waitForFinish 80%")
    text = spark.summary(p, "a")
    assert f"[warn] A tick took 2.0 s at 1m10s (minute 2): {cause}\n" in text and f"mostly {cause}\n" in text
    assert tick.save  # sent as no save: the backup turned saving off before SparkNH looked, its tree shows one


def test_a_long_tick_without_samples_was_a_pause():
    p = one_slow_tick(42_000, 10)
    cause = spark.tick_cause(p, p.slow_ticks.listed[0])
    assert cause.startswith("only 10 samples, so the whole process was most likely paused")
    assert f"A tick took 42.0 s at 1m10s (minute 2): {cause}" in spark.summary(p, "a")
    assert "Only 10 samples for that time" in spark.summary(p, "a", thread="slow tick 1")
    assert not spark.tick_paused(p, one_slow_tick(2_000, 200).tick_threads[1])


def test_mod_ids_read_as_names(monkeypatch):
    table = {"gregtech": "GregTech", "gtPlusPlus": "GregTech", "chicken.chunkloaders": "ChickenChunks"}
    monkeypatch.setattr(spark, "mod_packages", lambda: table)
    p = spark.Profile(
        forced=spark.ForcedChunks(1, 1, [spark.ForcedEntry("chickenchunks", "Nether", -1, 1, 1, 0, 0, [])])
    )
    classes = {"gregtech.A": "gregtech_nh", "gregtech.B": "gregtech_nh", "gtPlusPlus.C": "miscutils", "z.D": "zmod"}
    spark._name_sources(p, classes, {"net.minecraft.X;tick;()V": "miscutils"}, {})
    assert list(p.class_sources.values()) == ["GregTech", "GregTech", "GregTech", "zmod"]  # unknown: its id
    assert list(p.method_sources.values()) == ["GregTech"] and p.forced.entries[0].mod == "ChickenChunks"


def test_findings_on_ticks_machine_and_mods():
    p = spark.Profile(
        start=START, end=START + 21_000, ticks=26, mspt={"mean": 21, "max": 18_660, "median": 4, "p95": 6},
        os="Windows 11 10.0 amd64",
        swap_used=14_000_000_000, disk_used=95_000_000_000, disk_total=100_000_000_000, cpu_threads=8,
        mods={"gregtech": "5.09.55.36", "dreamcraft": "2.10.16", "Waystones": "1.0"},
        gc_since_start={"G1 Old Generation": spark.Gc(1, 287.0, 0.0)},
        threads=[spark.Thread("Server thread", [spark.Frame("x.A", "run", 0, [1], [])], [0], [1])],
    )  # fmt: skip
    found = [f.text for f in spark.findings(p, spark.View(p, p.threads[0]))]
    assert "A tick took 18.7 s in the last minute: the server froze" in found  # in no minute of the profile
    assert "Only 26 ticks in 21.0s: about 1.2 TPS during the profile" in found
    lone = [f for f in spark.findings(p, spark.View(p, p.threads[0])) if f.text.startswith("GC G1 Old")]
    assert [f.level for f in lone] == ["info"] and "while the world loaded" in lone[0].text  # one, at load
    assert "Only 4.7 GiB free on the disk: saves and backups may fail" in found
    assert not any("swap" in f for f in found)  # Windows' page file figures read as tens of GB in use
    text = "\n".join(spark.header(p, "abc"))
    assert "CPU (8 threads), CPU use not reported" in text
    assert "Mods reported: 3; NH Coremod 2.10.16, GregTech 5.09.55.36" in text


HEAP_A = [("[B", 1000, 50_000_000), ("a.Machine", 10, 1_000), ("java.lang.String", 500, 20_000_000)]
HEAP_B = [("[B", 1200, 60_000_000), ("a.Machine", 90_000, 9_000_000), ("[[La.Machine;", 5, 400)]


def test_heap_summary(monkeypatch, tmp_path):
    monkeypatch.setattr(spark, "mod_packages", lambda: {"a": "Mod A"})
    assert spark.kind_of(heap_bytes(HEAP_A)) == "heap" and spark.kind_of(profile_bytes()) == "sampler"
    assert spark._class_name("[B") == "byte[]" and spark._class_name("[[La/Machine;") == "a.Machine[][]"
    file = tmp_path / "before.sparkheap"
    file.write_bytes(heap_bytes(HEAP_A))
    heap, name = spark.load(str(file))
    assert isinstance(heap, spark.Heap) and name == "before" and heap.players == 3
    assert [e.cls for e in heap.entries] == ["byte[]", "a.Machine", "java.lang.String"]
    with pytest.raises(spark.ProfileError, match="heap summary"):
        spark.load_profile(str(file))

    text = spark.heap_report(heap, name)
    assert "SomePlayer" not in text and "Live objects: 1,510 in 3 classes, 67 MiB" in text
    assert text.index("byte[]") < text.index("java.lang.String") < text.index("a.Machine")
    assert "a.Machine  [Mod A]" in text

    later = spark.parse_heap(heap_bytes(HEAP_B))
    growth = spark.heap_compare(heap, "before", later, "after")
    rows = growth.split("## Grew the most")[1].split("## By mod")[0].splitlines()[2:]
    assert "byte[]" in rows[0] and "+10 MiB" in rows[0]
    assert "+89,990" in rows[1] and "[Mod A]" in rows[1] and "+400 B" in rows[2]
    by_mod = growth.split("## By mod")[1]
    assert "-  10 MiB  java" in by_mod and "+   9 MiB  Mod A" in by_mod


def test_heap_summary_finds_objects_kept_alive_outside_the_worlds(monkeypatch):
    monkeypatch.setattr(spark, "mod_packages", lambda: {"appeng": "Applied Energistics 2"})
    heap = spark.parse_heap(heap_bytes(LEAKY_HEAP, sparknh_data=2, world_objects=LEAKY_WORLD))
    assert heap.world_objects is not None and heap.world_objects.tile_entities["a.Unused"] == 0
    kept = spark.kept_alive(heap)
    # the cable bus (299,800 extra) and the entities (130 extra, over twice the 20 loaded) leak, and one world;
    # 10 extra chests and 5 extra chunks are noise
    assert [(k.kind, k.cls.rsplit(".", 1)[1], k.extra) for k in kept] == [
        ("tile entity", "TileCableBus", 299_800),
        ("entity", "EntityItem", 130),
        ("world", "WorldServerMulti", 1),
    ]
    assert kept[0].size == 24_045_920 * 299_800 // 300_574
    text = spark.heap_report(heap, "leaky")
    section = text.split("## Kept alive outside the worlds")[1].split("## Biggest classes")[0]
    assert "The loaded worlds hold 2,764 tile entities, 20 entities, 1,158 chunks, 3 worlds." in section
    assert "  299,800     300,574        774" in section
    assert "appeng.tile.networking.TileCableBus (tile entity)  [Applied Energistics 2]" in section
    assert "WorldServerMulti (world)" in section and "TileEntityChest" not in section


def test_heap_summary_without_leaks_or_world_counts():
    healthy = world_objects_bytes({"appeng.tile.networking.TileCableBus": 300_000})
    text = spark.heap_report(spark.parse_heap(heap_bytes(LEAKY_HEAP, sparknh_data=2, world_objects=healthy)), "ok")
    assert "Memory holds no more of them than that (small differences aside): no sign of a leak." in text
    assert "Kept alive" not in spark.heap_report(spark.parse_heap(heap_bytes(LEAKY_HEAP)), "upstream")
    single = spark.heap_report(spark.parse_heap(heap_bytes(LEAKY_HEAP, sparknh_data=2)), "sp")
    assert "## Kept alive outside the worlds: not counted (single player, or no world loaded)" in single
    text = spark.heap_report(spark.parse_heap(heap_bytes(LEAKY_HEAP, sparknh_data=1)), "old")
    assert "## Kept alive outside the worlds: not recorded (SparkNH before data version 2)" in text


def test_cli_heap_summary_and_compare(tmp_path):
    before, after = tmp_path / "before.sparkheap", tmp_path / "after.sparkheap"
    before.write_bytes(heap_bytes(HEAP_A))
    after.write_bytes(heap_bytes(HEAP_B))
    profile = tmp_path / "lag.sparkprofile"
    profile.write_bytes(profile_bytes())
    runner = CliRunner()
    base: list[str] = []
    res = runner.invoke(app, [*base, "summary", str(before)])
    assert res.exit_code == 0 and res.output.startswith("# spark heap summary before")
    res = runner.invoke(app, [*base, "compare", str(before), str(after)])
    assert res.exit_code == 0 and "## Grew the most" in res.output
    res = runner.invoke(app, [*base, "compare", str(before), str(profile)])
    assert res.exit_code == 1 and "not a heap summary" in res.output
    res = runner.invoke(app, [*base, "tree", str(before), "Machine"])
    assert res.exit_code == 1 and "no call tree" in res.output


def test_heap_compare_starts_from_the_earlier_one():
    earlier = (spark.parse_heap(heap_bytes(HEAP_A, taken=START)), "Before")
    later = (spark.parse_heap(heap_bytes(HEAP_B, taken=START + 5_400_000)), "After")
    assert earlier[0].generated == START
    assert spark.heap_in_order(later, earlier) == (earlier, later)  # whichever was loaded first
    text = spark.heap_compare(*earlier, *later)
    assert "Taken 1h30m apart" in text and "+9 MiB" in text and "restarted" not in text
    growth = {cls: (size, count) for cls, size, count, _ in spark.heap_deltas(earlier[0], later[0])}
    assert growth["a.Machine"] == (8_999_000, 89_990) and growth["java.lang.String"] == (-20_000_000, -500)


def test_lambdas_match_across_runs_and_restarts_are_told():
    lam = "gregtech.Base$$Lambda/0x"
    run1 = [(f"{lam}0000000090afa758", 10, 160), (f"{lam}0000000090afa2f8", 5, 80)]
    run2 = [(f"{lam}00000000aa000001", 15, 240), (f"[L{lam}00000000aa000002;", 1, 16)]
    a = spark.parse_heap(heap_bytes(run1, taken=START, up=600_000))
    b = spark.parse_heap(heap_bytes(run2, taken=START + 120_000, up=60_000))  # up 1 minute, 2 minutes later
    assert [(e.cls, e.instances, e.size) for e in a.entries] == [("gregtech.Base$$Lambda", 15, 240)]
    assert {e.cls for e in b.entries} == {"gregtech.Base$$Lambda", "gregtech.Base$$Lambda[]"}
    growth = {cls: size for cls, size, _, _ in spark.heap_deltas(a, b)}
    assert growth["gregtech.Base$$Lambda"] == 0  # the same lambda, at another address
    assert spark.heap_restarted(a, b)
    assert "The game restarted in between (up 1m00s" in spark.heap_compare(a, "A", b, "B")
    assert spark.hidden_class("java.lang.invoke.LambdaForm$MH/0x000000008e425400") == "java.lang.invoke.LambdaForm$MH"


def test_libraries_are_not_mods():
    libraries = {"org.objectweb.asm.ClassWriter": "asm", "scala.Option": "scala", "akka.actor.Actor": "akka"}
    for cls, owner in libraries.items():
        assert spark.package_of(cls) == owner and owner in spark.NOT_MODS


def test_thermos_recurring_freezes_and_autosaves():
    frames = [
        spark.Frame("net.minecraft.server.MinecraftServer", "run", 0, [100_000], [1, 2]),
        spark.Frame("net.minecraft.world.WorldServer", "saveAllChunks", 0, [4_000], []),  # 4% of the thread
        spark.Frame("thermos.wrapper.ChunkBlockHashMap", "get", 0, [3_000], []),
    ]
    slow = [(60_000, 1200, 19.0, 40, 1500 + 10 * i, 0.1, 3, 200, -1, 900) for i in range(4)]  # a 1.5 s tick each
    minutes = [spark.Window(i + 1, START + i * 60_000, *slow[i]) for i in range(4)]
    p = spark.Profile(
        start=START, end=START + 450_000, ticks=9_000, java="Temurin 1.8.0_512", windows=minutes,
        swap_used=800 * 2**20, ram_used=90 * spark.GIB, ram_total=120 * spark.GIB, os="Debian GNU/Linux 12",
        threads=[spark.Thread("Server thread", frames, [0], [100_000])],
    )  # fmt: skip
    found = [f.text for f in spark.findings(p, spark.View(p, p.threads[0]))]
    assert any(f.startswith("Ticks over 1 s in 4 of 4 minutes") and "--only-ticks-over 500" in f for f in found)
    assert not any("autosave" in f for f in found)  # Bukkit's autosave has its own period: 4 s in all, no rhythm known
    assert "Thermos (Bukkit on Forge): its code and Bukkit's take 3.0% of the server thread" in found
    assert not any("Java 8" in f for f in found)  # Thermos runs only on Java 8
    assert not any("swap" in f for f in found)  # RAM is not full: Linux swaps idle pages anyway
    assert "with Thermos (Bukkit on Forge)" in spark.header(p, "abc")[0]


def saving_profile(per_minute: list[float], cls: str = "a.Mod") -> spark.Profile:
    n = len(per_minute)
    frames = [
        spark.Frame("net.minecraft.server.MinecraftServer", "run", 0, [60_000.0] * n, [1, 2]),
        spark.Frame("net.minecraft.world.WorldServer", "saveAllChunks", 0, per_minute, []),
        spark.Frame(cls, "work", 0, [30.0] * n, []),
    ]
    windows = [
        spark.Window(i + 1, START + i * 60_000, 60_000, 1200, 20.0, 20, 90, 0.1, 3, 200, -1, 900) for i in range(n)
    ]
    return spark.Profile(
        start=START, end=START + n * 60_000, ticks=1200 * n, windows=windows,
        threads=[spark.Thread("Server thread", frames, [0], [60_000.0] * n)],
    )  # fmt: skip


def found_in(p: spark.Profile) -> list[str]:
    return [f.text for f in spark.findings(p, spark.View(p, p.threads[0]))]


def test_autosaves_are_not_assumed_from_one_big_save():
    steady = found_in(saving_profile([500.0] * 6))
    assert any(f.startswith("Each autosave (every 45 s) takes about 375 ms") for f in steady)
    once = [0.0, 0.0, 3_000.0, 0.0, 0.0, 0.0]  # /save-all, or a server with its own period
    assert "World saving took 3.0 s in minute 3 (at 2m00s)" in found_in(saving_profile(once))
    thermos = found_in(saving_profile([500.0] * 6, "thermos.wrapper.ChunkBlockHashMap"))
    assert not any("autosave" in f for f in thermos)
    p = saving_profile(once)
    p.windows[2].mspt_max = 3_200  # the save is the freeze: one warning
    said = [f for f in found_in(p) if "3.2 s" in f or "World saving took" in f]
    assert said == ["A tick took 3.2 s in minute 3 (at 2m00s): the server froze, world saving 3.0 s of that minute"]


def test_one_freeze_shows_in_two_minutes():
    p = saving_profile([0.0] * 4)
    for w, top in zip(p.windows, (9_000, 4_000, 4_000, 90), strict=True):
        w.mspt_max = top
    p.windows[0].duration = 8_000  # shorter than its slowest tick: that one began before the profile
    assert [(w.id, ms) for w, ms in spark.freezes(p)] == [(2, 4_000)]
    assert spark.longest_freeze(p) == (4_000, "in minute 2 (at 1m00s)")
    assert "A tick took 4.0 s in minute 2 (at 1m00s): the server froze" in found_in(p)
    p.windows[1].tps = 17.0  # 9 s of ticks lost, much of it that freeze's
    assert not any("TPS fell" in f for f in found_in(p))
    p.windows[1].tps = 10.0
    assert any(f.startswith("TPS fell to 10.0 in minute 2") for f in found_in(p))


def test_an_opis_run_during_the_profile_is_told():
    def profile(timer_ms: float) -> spark.Profile:
        frames = [
            spark.Frame("net.minecraft.server.MinecraftServer", "run", 0, [1_000], [1]),
            spark.Frame("mcp.mobius.mobiuscore.profiler.ProfilerSection", "stop", 0, [timer_ms + 5], [2]),
            spark.Frame("mcp.mobius.opis.data.profilers.ProfilerTileEntityUpdate", "stop", 0, [timer_ms], []),
        ]
        return spark.Profile(threads=[spark.Thread("Server thread", frames, [0], [1_000])])

    on = profile(40)  # Opis timing every tile entity: 4% of the thread
    found = [f.text for f in spark.findings(on, spark.View(on, on.threads[0]))]
    told = "An Opis profiling run was on while spark recorded: Opis's timers take 4.5%"
    assert any(f.startswith(told) for f in found)
    starting = profile(1)  # a sample as a run starts: no run going on
    assert not any("Opis" in f.text for f in spark.findings(starting, spark.View(starting, starting.threads[0])))


# --- what the GTNH spark build adds: version, ping, allocation rate, built-in mods, lock mode, metrics, health ---


def rolling(median: float, top: float) -> bytes:
    return dbl(1, median) + dbl(2, top) + dbl(4, median) + dbl(5, top)


def series(start: int, values: list, step: int = 10_000) -> bytes:
    deltas = ints(2, [0] + [step] * (len(values) - 1))
    if values and isinstance(values[0], float):
        return num(1, start) + deltas + doubles(3, values)
    return num(1, start) + deltas + b"".join(blob(3, v) for v in values)


def metrics_bytes(start: int, n: int, low_tps_at: int = -1, heap_to: int = 2 * 2**30) -> bytes:
    heap_from = 2 * 2**30
    tps = [12.0 if i == low_tps_at else 20.0 for i in range(n)]
    ticks = [rolling(25.0, 1500.0 if i == low_tps_at else 60.0) for i in range(n)]
    heap = [num(1, heap_from + (heap_to - heap_from) * i // max(1, n - 1)) + num(4, 8 * 2**30) for i in range(n)]
    world = [num(1, 2) + num(2, 1000 + i) + num(3, 5000) + num(4, 400) for i in range(n)]
    out = blob(1, series(start, tps)) + blob(2, series(start, ticks)) + blob(3, series(start, [0.3] * n))
    out += blob(5, series(start, heap)) + blob(7, series(start, [5e8] * n)) + blob(8, series(start, world))
    return out + blob(9, series(start, [rolling(45.0, 80.0)] * n))


def gtnh_meta(sparknh_data: int = 1, tiles: bytes = b"", forced: bytes = b"") -> tuple[bytes, bytes, bytes]:
    """Platform, statistics and system as the GTNH build sends them: its version, ping and allocation rate."""
    platform = num(1, 0) + blob(2, "Forge") + blob(3, "10.13.4.1614") + blob(4, "1.7.10") + num(7, 2)
    platform += blob(8, "Forge (GTNH 2.8.0)") + blob(9, "1.0.3") + num(1000, sparknh_data)
    memory = blob(1, num(1, 3 * 2**30) + num(2, 6 * 2**30) + num(4, 8 * 2**30)) + blob(4, dbl(1, 400 * 2**20))
    stats = blob(1, memory) + blob(4, dbl(1, 19.9)) + blob(6, blob(1, rolling(52.0, 300.0))) + num(7, 2)
    world = (blob(1000, tiles) if tiles else b"") + (blob(1001, forced) if forced else b"")
    stats += blob(8, world) if world else b""
    return platform, stats, blob(1, num(1, 8))


def mods(field: int) -> bytes:
    out = blob(field, blob(1, "gregtech") + blob(2, blob(1, "GregTech") + blob(2, "5.09.55.36")))
    return out + blob(field, blob(1, "minecraft") + blob(2, blob(1, "Minecraft") + blob(2, "1.7.10") + num(5, 1)))


def gtnh_profile(
    mode: int = 0, metrics: bytes = b"", sparknh_data: int = 1, tiles: bytes = b"", chunk_loads: bytes = b"",
    slow_ticks: bytes = b"", forced: bytes = b"", frames: list[bytes] | None = None,
) -> bytes:  # fmt: skip
    platform, stats, system = gtnh_meta(sparknh_data, tiles, forced)
    frames = frames or [frame("x.Main", "run", [6_000, 6_000], [1]), frame("a.Lock", "take", [6_000, 6_000], [])]
    thread = blob(1, "Server thread") + b"".join(blob(3, f) for f in frames) + doubles(4, [6_000] * 2) + ints(5, [0])
    meta = num(2, START) + num(3, 10) + blob(7, platform) + blob(8, stats) + blob(9, system)
    meta += num(11, START + 120_000) + mods(13) + num(15, mode) + num(16, 1)
    meta += blob(18, metrics) if metrics else b""
    windows = window(100, START, 60.0) + window(101, START + 60_000, 70.0)
    extras = blob(1000, chunk_loads) if chunk_loads else b""
    extras += blob(1001, slow_ticks) if slow_ticks else b""
    return blob(1, meta) + blob(2, thread) + ints(6, [100, 101]) + windows + extras


def test_what_the_gtnh_build_adds():
    p = spark.parse(gtnh_profile())
    assert p.spark_version == "v1.0.3" and p.mods == {"gregtech": "5.09.55.36"}  # Minecraft is built in
    assert p.ping == 52 and p.allocation_rate == 400 * 2**20 and p.mode == "execution" and not p.metrics
    text = "\n".join(spark.header(p, "abc"))
    assert p.pack == "2.8.0" and "10.13.4.1614, GTNH 2.8.0, Minecraft 1.7.10" in text
    assert "spark v1.0.3, SparkNH data 1" in text and "median ping 52 ms" in text and "allocating 400 MiB/s" in text
    assert "Mods reported: 1; GregTech 5.09.55.36" in text and "update sparknh-reader" not in text


def test_pack_version_from_the_brand():
    daily = "2.10.x (Daily 123) - 2026-11-20"
    heap = spark.parse_heap(heap_bytes([("[B", 3, 300)], brand=f"Forge (GTNH {daily})"))
    assert heap.pack == daily and f"10.13.4.1614, GTNH {daily}, Minecraft" in spark.heap_header(heap, "abc")[0]
    assert spark.parse_heap(heap_bytes([("[B", 3, 300)])).pack == ""  # no NH Coremod, or upstream spark
    assert spark.parse_heap(heap_bytes([("[B", 3, 300)], brand="Forge (GTNH )")).pack == ""


def tile_stats(pipes_ticking: int = 1200) -> bytes:
    """TileEntityStatistics as SparkNH 2 sends it: two types, two worlds, two chunks."""
    types = blob(3, "gregtech:pipe.fluid.steel") + blob(3, "net.minecraft.tileentity.TileEntityChest")
    out = num(1, pipes_ticking + 50) + num(2, pipes_ticking) + types
    out += ints(4, [pipes_ticking, 50]) + ints(5, [pipes_ticking, 0])
    out += blob(6, blob(1, "Overworld") + num(2, pipes_ticking + 40) + num(3, pipes_ticking) + num(4, 2))
    out += blob(6, blob(1, "Nether") + num(2, 10) + num(4, 1))
    pipes = num(2, 3) + num(3, -2) + num(4, pipes_ticking) + num(5, pipes_ticking)
    out += blob(7, num(1, 0) + pipes + ints(6, [0]) + ints(7, [pipes_ticking]) + ints(8, [pipes_ticking]))
    chests = num(1, 1) + num(2, 7) + num(3, 7) + num(4, 10) + ints(6, [1]) + ints(7, [10]) + ints(8, [0])
    return out + blob(7, chests)


def test_tile_entities():
    p = spark.parse(gtnh_profile(sparknh_data=2, tiles=tile_stats()))
    t = p.tiles
    assert (t.total, t.ticking) == (1250, 1200)
    assert t.types[0] == spark.TileType("gregtech:pipe.fluid.steel", 1200, 1200)
    assert t.worlds == {"Overworld": (1240, 1200), "Nether": (10, 0)}
    assert [(c.world, c.x, c.z, c.ticking) for c in t.chunks] == [("Overworld", 3, -2, 1200), ("Nether", 7, 7, 0)]
    assert t.chunks[1].types == [spark.TileType("net.minecraft.tileentity.TileEntityChest", 10, 0)]

    text = spark.summary(p, "abc", None, None)
    assert "## Tile entities: 1250 (1200 ticking every tick)" in text
    assert "gregtech:pipe.fluid.steel 1200/1200, TileEntityChest (minecraft) 0/50" in text
    assert "By world (ticking/all): Overworld 1200/1240, Nether 0/10" in text
    assert "1200/1200  Overworld  x 56 z -24" in text and "0/10  Nether" not in text  # fewer than the busiest
    assert spark.busiest_tile_chunks(p, busiest=0, fullest=1) == [t.chunks[0]]  # then the fullest, here by total alone
    note = "[info] 1200 ticking tile entities in one chunk, Overworld x 56 z -24 (gregtech:pipe.fluid.steel 1200)"
    assert note in text  # many, but nothing says they cost much
    calm = spark.summary(spark.parse(gtnh_profile(sparknh_data=2, tiles=tile_stats(30))), "abc", None, None)
    assert "ticking tile entities in one chunk" not in calm


def chunk_load_stats(loads: int = 120) -> bytes:
    """ChunkLoadStatistics as SparkNH 2 sends it: one chunk loaded over and over, by an AE2 storage bus mostly."""
    out = num(1, loads + 30) + num(2, loads + 20) + num(4, 4) + num(5, 3)
    out += blob(6, blob(1, "Overworld") + num(3, loads + 25) + num(4, loads + 18))
    out += blob(6, blob(1, "Nether") + num(2, -1))
    out += blob(7, "appeng.parts.misc.PartStorageBus.onNeighborChanged") + blob(7, "(unknown)")
    chunk = num(1, 0) + num(2, 3) + num(3, -2) + num(4, loads) + num(5, loads - 1) + ints(6, [0, 1]) + ints(7, [90, 9])
    return out + blob(8, chunk) + blob(8, num(1, 1) + num(2, 7) + num(3, 7) + num(4, 5) + num(5, 5))


def test_chunk_loads(monkeypatch):
    p = spark.parse(gtnh_profile(sparknh_data=2, chunk_loads=chunk_load_stats()))
    cl = p.chunk_loads
    assert (cl.loads, cl.unloads, cl.churning, cl.min_loads) == (150, 140, 3, 4)
    assert cl.worlds == {"Overworld": (145, 138), "Nether": (0, 0)}
    first = cl.chunks[0]
    assert (first.world, first.x, first.z, first.loads) == ("Overworld", 3, -2, 120)
    assert first.causes == [("appeng.parts.misc.PartStorageBus.onNeighborChanged", 90), ("(unknown)", 9)]
    assert cl.chunks[1].world == "Nether" and cl.chunks[1].causes == []

    text = spark.summary(p, "abc", None, None)
    assert "## Chunk loads during the profile: 150 loads, 140 unloads" in text
    rotated = spark.parse(gtnh_profile(sparknh_data=2, chunk_loads=chunk_load_stats() + num(9, 30_000)))
    assert "## Chunk loads in the last 1m30s of the profile: 150 loads" in spark.summary(rotated, "abc")
    assert "3 chunks loaded 4 times or more" in text
    assert "   120  Overworld  x 56 z -24        PartStorageBus.onNeighborChanged (Applied Energistics 2) 90" in text
    churn = "A chunk was loaded 120 times, Overworld x 56 z -24 by PartStorageBus.onNeighborChanged"
    assert f"[info] {churn}" in text and "takes 0.0% of the server thread" in text  # it costs nothing
    monkeypatch.setattr(spark, "churn_share", lambda p: 0.05)
    costly = spark.parse(gtnh_profile(sparknh_data=2, chunk_loads=chunk_load_stats()))
    assert f"[warn] {churn}" in spark.summary(costly, "abc")
    assert "; 2 more chunks loaded 4+ times" in text and "x 120 z 120       no cause sampled" in text
    calm = spark.summary(spark.parse(gtnh_profile(sparknh_data=2, chunk_loads=chunk_load_stats(10))), "abc", None, None)
    assert "A chunk was loaded" not in calm
    assert "By world (loads/unloads)" not in text  # loads in one world only: the heading says it
    nether = chunk_load_stats() + blob(6, blob(1, "The End") + num(3, 5) + num(4, 2))
    two = spark.summary(spark.parse(gtnh_profile(sparknh_data=2, chunk_loads=nether)), "abc")
    assert "By world (loads/unloads): Overworld 145/138, The End 5/2" in two
    quiet = spark.parse(gtnh_profile(sparknh_data=2, chunk_loads=num(1, 50) + num(2, 40) + num(4, 4)))
    assert "No chunk was loaded 4 times or more." in spark.summary(quiet, "abc", None, None)


PLAYERS = "net.minecraft.server.management.PlayerManager"


def churn_with_unloads() -> bytes:
    """A chunk Minecraft reloads for players, its unloads queued by world saves: raw func_ names, as uploaded."""
    out = num(1, 80) + num(2, 90) + num(4, 4) + num(5, 1) + blob(6, blob(1, "Personal World 180") + num(2, 180))
    out += blob(7, f"{PLAYERS}$PlayerInstance.func_73254_a") + blob(7, "net.minecraft.world.WorldServer.func_73044_a")
    chunk = num(1, 0) + num(2, -13) + num(3, 3) + num(4, 76) + num(5, 76) + ints(6, [0]) + ints(7, [72])
    return out + blob(8, chunk + ints(8, [1]) + ints(9, [70]))


def test_chunk_loads_say_what_queued_the_unloads(monkeypatch):
    p = spark.parse(gtnh_profile(sparknh_data=2, chunk_loads=churn_with_unloads()))
    chunk = p.chunk_loads.chunks[0]
    assert chunk.unload_causes == [("net.minecraft.world.WorldServer.func_73044_a", 70)]
    raw = spark.summary(p, "abc")
    assert "PlayerInstance.func_73254_a (minecraft: block changes sent to players" in raw  # labelled without MCP too
    monkeypatch.setattr(
        spark, "mcp_names", lambda minecraft: {"func_73254_a": "onUpdate", "func_73044_a": "saveAllChunks"}
    )
    spark.readable(p)
    assert chunk.causes == [(f"{PLAYERS}$PlayerInstance.onUpdate", 72)]
    assert p.names == ""  # no call tree frame was renamed: the header says nothing about names
    text = spark.summary(p, "abc")
    assert (
        "    76  Personal World 180  x -200 z 56       PlayerManager$PlayerInstance.onUpdate (minecraft: block changes"
        " sent to players: it had unloaded while in a player's view) 72"
    ) in text
    assert (
        f"{'':46}unloads queued by WorldServer.saveAllChunks (minecraft: world save: unloads every chunk no player is"
        " near) 70"
    ) in text
    assert ", its unloads queued by WorldServer.saveAllChunks" in text  # the finding


def forced_stats(chunks: int = 1200) -> bytes:
    """ForcedChunkStatistics as SparkNH 2 sends it: a GregTech loader on the pipe chunk, a player's in the Nether."""
    gt = (
        blob(1, "gregtech")
        + blob(2, "Overworld")
        + num(4, 2)
        + num(5, chunks - 1)
        + sints(8, [3, 0])
        + sints(9, [-2, 0])
    )
    nether = blob(1, "ChickenChunks") + blob(2, "Nether") + num(3, -1) + num(4, 1) + num(5, 1) + num(6, 1)
    return num(1, 3) + num(2, chunks) + blob(3, gt) + blob(3, nether + sints(8, [-5]) + sints(9, [7]))


def test_forced_chunks():
    p = spark.parse(gtnh_profile(sparknh_data=2, tiles=tile_stats(), forced=forced_stats()))
    fc = p.forced
    assert (fc.tickets, fc.chunks, len(fc.entries)) == (3, 1200, 2)
    assert fc.entries[0].coords == [(3, -2), (0, 0)] and fc.entries[1].coords == [(-5, 7)]
    assert (fc.entries[1].dimension, fc.entries[1].player_tickets) == (-1, 1)

    text = spark.summary(p, "abc", None, None)
    assert "## Forced chunks: 1200 chunks kept loaded by 3 chunk loading tickets" in text
    assert "  1199      2  GregTech       Overworld" in text
    assert "     1      1  ChickenChunks  Nether (1 for players)" in text
    assert "[info] 1200 chunks kept loaded by chunk loaders, most by GregTech (1199 in Overworld)\n" in text
    assert (
        "ticking tile entities in one chunk, Overworld x 56 z -24 (gregtech:pipe.fluid.steel 1200) [kept loaded" in text
    )
    assert text.count("[kept loaded by GregTech]") == 2  # the finding and the busiest tile chunk
    small = spark.summary(spark.parse(gtnh_profile(sparknh_data=2, forced=forced_stats(10))), "abc")
    assert "chunks kept loaded by chunk loaders" not in small and "## Forced chunks: 10 chunks" in small
    none = spark.summary(spark.parse(gtnh_profile(sparknh_data=2, forced=num(1, 0))), "abc")
    assert "## Forced chunks: none" in none


def slow_tick_stats(longest: float = 1500, gc: int = 900, slow_gc: float = 900) -> bytes:
    """SlowTickStatistics as SparkNH 2 sends it: 40 slow ticks, the two slowest listed."""
    out = dbl(1, 50) + num(2, 2400) + num(3, 40) + dbl(4, 4000) + dbl(5, slow_gc)
    out += doubles(6, [50, 100, 200, 500, 1000, 5000]) + ints(7, [30, 6, 2, 1, 1, 0])
    return out + ints(8, [10_000, 70_500]) + floats(9, [120, longest]) + ints(10, [0, gc])


def test_world_save_rhythm(monkeypatch):
    def stats(starts: list[int], ms: list[float]) -> spark.SlowTicks:
        return spark.SlowTicks(listed=[spark.SlowTick(t, d, 0) for t, d in zip(starts, ms, strict=True)])

    # the test server's profile: saves 45 s apart, a short tick after two of them, one unrelated spike
    starts = [39_600, 84_000, 84_400, 129_000, 174_000, 174_300, 219_000, 264_000, 296_000, 60_000]
    ms = [402, 622, 239, 536, 607, 207, 540, 674, 380, 80]
    assert spark.save_rhythm(stats(starts, ms)) == [39_600, 84_000, 129_000, 174_000, 219_000, 264_000]
    lagging = [0, 52_000, 103_000, 155_000]  # 900 ticks take longer when the server lags
    assert spark.save_rhythm(stats(lagging, [300] * 4)) == lagging
    assert spark.save_rhythm(stats([0, 45_000, 90_000], [300] * 3)) == []  # 3 could be chance
    assert spark.save_rhythm(stats([0, 45_000, 90_000, 135_000], [300, 300, 120, 300])) == []  # under 200 ms
    assert spark.save_rhythm(stats([0, 45_000, 100_000, 135_000, 200_000], [300] * 5)) == []  # not steady
    noisy = list(range(0, 300_000, 20_000))  # spikes all the time: no rhythm to point at
    assert spark.save_rhythm(stats(noisy, [300] * len(noisy))) == []

    listed = ints(8, starts) + floats(9, ms) + ints(10, [0] * len(ms))
    p = spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=dbl(1, 50) + num(2, 6000) + num(3, 42) + listed))
    text = spark.summary(p, "abc")
    assert "The long ticks come every 44.9s (6 times, from 39.6s): Minecraft's world save, every 900 ticks." in text
    assert "Writing the changed chunks takes that long" in text and "see Chunk loads" not in text
    both = gtnh_profile(sparknh_data=2, slow_ticks=dbl(1, 50) + listed, chunk_loads=churn_with_unloads())
    assert "see Chunk loads" not in spark.summary(spark.parse(both), "a")  # those loads cost nothing
    monkeypatch.setattr(spark, "churn_share", lambda p: 0.05)
    churned = spark.summary(spark.parse(both), "a")
    assert '(see Chunk loads: "unloads queued by WorldServer.saveAllChunks")' in churned
    assert "chunk loaders on those chunks stop that churn" in churned and "Writing the changed" not in churned


def test_fixed_interval_rhythm():
    def stats(starts: list[float], ms: list[float]) -> spark.SlowTicks:
        return spark.SlowTicks(listed=[spark.SlowTick(int(t), d, 0) for t, d in zip(starts, ms, strict=True)])

    # gRReK2fmEo: GT's ME output hatches every 41 ticks, the start wandering with each tick's length and catch-up
    beat = [i * 2050 + (i * 37 % 90) for i in range(30)]
    lengths = [250 + i * 53 % 250 for i in range(30)]
    noise = [11_400, 34_000]  # two unrelated spikes
    r = spark.tick_rhythm(stats(beat + noise, lengths + [150, 400]))
    assert r and 1950 <= r.every <= 2150 and r.beats >= 25 and r.gaps == 31
    caught_up = stats([0, 300, 2050, 4100, 4380, 6150, 8200, 10250, 12300, 14350], [250, 60, 300] + [300] * 7)
    assert spark.tick_rhythm(caught_up).gaps == 7  # a short tick right after a long one is part of it
    assert spark.tick_rhythm(stats(beat[:6], lengths[:6])) is None  # 5 gaps could be chance
    assert spark.tick_rhythm(stats(beat, [80] * 30)) is None  # under 100 ms
    rand = [0, 700, 3100, 3500, 8000, 9100, 9900, 14000, 15300, 21000, 21800, 26000, 30500, 31000, 36000]
    assert spark.tick_rhythm(stats(rand, [300] * len(rand))) is None  # no interval to point at
    saves = [i * 45_000 for i in range(8)]
    assert spark.tick_rhythm(stats(saves, [300] * 8)) is None  # the world save has its own finding

    listed = ints(8, beat) + floats(9, lengths) + ints(10, [0] * 30)
    p = spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=dbl(1, 50) + listed))
    text = spark.summary(p, "abc")
    assert "A long tick every 2.05 s, about 41 ticks at 20 TPS (29 of the 29 gaps" in text
    assert "something runs on a fixed interval. Mods run timers like that per machine" in text
    hatch = "gregtech.common.tileentities.machines.outputme.base.MTEHatchOutputMEBase"
    frames = [
        frame("x.Main", "run", [6_000, 6_000], [1, 2]),
        frame("a.Lock", "take", [5_000, 5_000], []),
        frame(hatch, "flushCachedStack", [1_000, 1_000], []),
    ]
    gt = spark.summary(spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=dbl(1, 50) + listed, frames=frames)), "a")
    assert "GregTech's ME output buses and hatches (MTEHatchOutputMEBase.flushCachedStack, 16.7% of the server" in gt


def measured_ticks() -> bytes:
    """slow_tick_stats with what each tick did (data version 3): the first in two worlds, the second a world save."""
    out = blob(12, "Personal World 180") + blob(12, "Nether")
    out += ints(13, [2, 1]) + ints(14, [0, 1, 0]) + floats(15, [80, 20, 300])
    out += floats(16, [5, 0]) + ints(17, [34, 0]) + ints(18, [1, -1]) + ints(19, [0, 1])
    return slow_tick_stats() + out


def test_measured_slow_ticks():
    p = spark.parse(gtnh_profile(sparknh_data=3, slow_ticks=measured_ticks()))
    first, second = p.slow_ticks.listed
    assert first.worlds == (("Personal World 180", 80), ("Nether", 20)) and first.other_worlds == 5
    assert (first.chunk_loads, first.load_world, first.save, first.measured) == (34, "Nether", False, True)
    assert first.outside_worlds == 15
    assert second.worlds == (("Personal World 180", 300),) and second.save and second.load_world == ""
    assert spark.tick_details_text(first) == (
        "Personal World 180 80 ms, Nether 20 ms, the other worlds 5 ms; outside the worlds 15 ms; 34 chunk loads"
        " (Nether)"
    )
    assert spark.tick_details_text(second) == "Personal World 180 300 ms; outside the worlds 1.2 s (world save)"
    assert spark.tick_details_text(spark.SlowTick(0, 120, 0)) == ""

    text = spark.summary(p, "abc")
    assert (
        "Where the listed ticks' time went (measured): outside the worlds 75.0%, Personal World 180 23.5%, Nether 1.2%,"
        " the other worlds 0.3%; the world save ran in 1 of them; 34 chunk loads in them"
    ) in text
    assert "(outside the worlds: network, players, mods' server tick handlers and the world save" in text
    assert "    1500 ms  at 1m10s (minute 2)  GC 900 ms\n             Personal World 180 300 ms;" in text
    older = spark.summary(spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=slow_tick_stats())), "a")
    assert "Where the listed ticks' time went" not in older and "outside the worlds" not in older


def tick_trees() -> bytes:
    """The call trees SparkNH 3 sends for slow_tick_stats' two ticks: the 1500 ms one in a hatch and a lock."""
    out = blob(20, "x.Main.run") + blob(20, "gregtech.Hatch.flush") + blob(20, "a.Lock.take")
    slowest = num(1, 70_500) + flt(2, 1500) + num(3, 300) + ints(4, [0, 1, 2]) + ints(5, [1, 1, 2])
    other = num(1, 10_000) + flt(2, 120) + num(3, 30) + ints(4, [0, 2]) + ints(5, [1, 1]) + ints(6, [30, 30])
    return out + blob(21, other) + blob(21, slowest + ints(6, [300, 200, 50]))


def test_slow_tick_trees():
    p = spark.parse(gtnh_profile(sparknh_data=3, slow_ticks=measured_ticks() + tick_trees()))
    merged, first, second = p.tick_threads
    assert merged.name == "slow ticks" and first.name.startswith("slow tick 1 (") and first.tick == 70_500
    assert second.name.startswith("slow tick 2 (") and second.tick == 10_000
    assert [(f.key, f.times) for f in first.frames] == [
        ("x.Main.run", [0, 1500]),
        ("gregtech.Hatch.flush", [0, 1000]),
        ("a.Lock.take", [0, 250]),
    ]  # the minute it fell in; ms from the tick's share of samples
    assert first.roots == [0] and first.frames[0].children == [1, 2] and first.times == [0, 1500]
    assert [(f.key, f.times) for f in merged.frames] == [
        ("x.Main.run", [120, 1500]),
        ("gregtech.Hatch.flush", [0, 1000]),
        ("a.Lock.take", [120, 250]),
    ]
    assert spark.pick_thread(p, "slow tick 1") is first and spark.pick_thread(p, "Slow ticks") is merged
    assert spark.pick_thread(p, "slow tick 2") is second and spark.pick_thread(p, None).name == "Server thread"
    with pytest.raises(spark.ProfileError, match="slow ticks, slow tick 1 to 2"):
        spark.pick_thread(p, "nope")
    tree = spark.focus_report(p, "a", "Hatch", False, thread="slow tick 1")
    assert "thread slow tick 1 (" in tree and "Hatch.flush" in tree

    text = spark.summary(p, "a")
    assert '    1500 ms  at 1m10s (minute 2)  GC 900 ms  --thread "slow tick 1"' in text
    assert 'Call trees of the 2 slowest ticks of 100 ms or more: --thread "slow ticks" merges them' in text
    assert "Busier in them than in the profile's ticks: Hatch.flush 62% (vs 0.0%), Main.run 15% (vs 0.0%)" in text
    older = spark.summary(spark.parse(gtnh_profile(sparknh_data=3, slow_ticks=measured_ticks())), "a")
    assert "Call trees" not in older and '--thread "slow' not in older


def test_slow_tick_trees_cut_and_capped():
    out = blob(20, "x.Main.run") + blob(20, "(smaller calls)") + blob(20, "x.Loop.tick")
    # a 30 s tick whose samples cover its first 10 s, at 500 s: after both minutes
    capped = num(1, 500_000) + flt(2, 30_000) + num(3, 100) + flt(7, 10_000)
    capped += ints(4, [0, 2, 1]) + ints(5, [1, 1, 1]) + ints(6, [100, 100, 60])
    p = spark.parse(gtnh_profile(sparknh_data=3, slow_ticks=measured_ticks() + out + blob(21, capped)))
    tick = p.tick_threads[1]
    assert tick.name == "slow tick 1 (30.0 s at 8m20s, first 10.0 s sampled)"
    assert tick.times == [0, 10_000]  # the nearest minute; ms over what the samples cover
    assert [(f.key, f.times[1]) for f in tick.frames] == [
        ("x.Main.run", 10_000),
        ("x.Loop.tick", 10_000),
        ("(smaller calls)", 6_000),
    ]
    view = spark.View(p, tick)
    assert view.own_by_method().get("x.Loop.tick", 0) == 4_000  # the cut calls aren't its own time
    assert view.own_by_method()["(smaller calls) in Loop.tick"] == 6_000  # listed by caller
    assert not [k for k, _, _ in spark.busier_in_slow_ticks(p) if k.startswith("(smaller calls)")]
    assert view.own_by_package() == {"x (package)": 10_000}  # the cut calls count for their caller's mod
    tree = spark.focus_report(p, "a", "Loop", False, thread="slow tick 1")
    assert "\n 60.0%     6.0s    (smaller calls)  (own 60.0%)" in tree


def test_slow_tick_without_details():
    listed = ints(8, [1_000]) + floats(9, [400]) + ints(10, [0])
    listed += ints(13, [0]) + floats(16, [0]) + ints(17, [0]) + ints(18, [-1]) + ints(19, [0])
    p = spark.parse(gtnh_profile(sparknh_data=3, slow_ticks=dbl(1, 50) + listed))
    assert not p.slow_ticks.listed[0].measured  # sent empty: its measuring failed


def test_measured_world_saves():
    def stats(ticks: list[spark.SlowTick]) -> spark.SlowTicks:
        return spark.SlowTicks(listed=ticks)

    save = spark.SlowTick(0, 400, 0, save=True, measured=True)
    other = spark.SlowTick(0, 400, 0, measured=True)
    assert len(spark.measured_saves(stats([save, save, other]))) == 2
    assert spark.measured_saves(stats([save, other, other, other])) == []  # not what makes the long ticks
    assert spark.measured_saves(stats([save])) == []
    # saves not 45 s apart (a lagging server) still show, since they are measured
    starts, ms = [1_000, 70_000, 200_000], [400, 380, 500]
    listed = ints(8, starts) + floats(9, ms) + ints(10, [0] * 3)
    listed += blob(12, "Overworld") + ints(13, [1] * 3) + ints(14, [0] * 3) + floats(15, [50] * 3)
    listed += floats(16, [0] * 3) + ints(17, [0] * 3) + ints(18, [-1] * 3) + ints(19, [1] * 3)
    text = spark.summary(spark.parse(gtnh_profile(sparknh_data=3, slow_ticks=dbl(1, 50) + listed)), "a")
    assert (
        "3 of the long ticks ran Minecraft's world save (measured; it runs every 900 ticks), typically 400 ms." in text
    )


def test_slow_ticks():
    p = spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=slow_tick_stats()))
    st = p.slow_ticks
    assert (st.threshold, st.ticks, st.slow, st.slow_time, st.slow_gc) == (50, 2400, 40, 4000, 900)
    assert st.buckets[0] == (50, 30) and st.buckets[-1] == (5000, 0)
    assert st.listed == [spark.SlowTick(10_000, 120, 0), spark.SlowTick(70_500, 1500, 900)]

    text = spark.summary(p, "abc", None, None)
    assert "## Slow ticks during the profile: 40 of 2400 ticks took 50 ms or more (1.7%), 4.0 s in all" in text
    assert "GC paused the game for 900 ms of that (22.5%)" in text
    assert "By length: 50-100 ms: 30, 100-200 ms: 6, 200-500 ms: 2, 500-1000 ms: 1, 1000-5000 ms: 1" in text
    assert "    1500 ms  at 1m10s (minute 2)  GC 900 ms" in text and "     120 ms  at 10.0s (minute 1)" in text
    assert "A tick took 1.5 s at 1m10s (minute 2), GC 900 ms of it: the server froze" in text
    assert "## Slow ticks during the profile:" in text
    assert "GC pauses are" not in text
    gc_bound = spark.summary(spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=slow_tick_stats(slow_gc=2500))), "a")
    assert "GC pauses are 62.5% of the time in slow ticks (2.5 s)" in gc_bound
    calm = spark.summary(spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=slow_tick_stats(800, 0))), "a")
    assert "A tick took" not in calm and "     800 ms  at 1m10s (minute 2)" in calm
    later = spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=slow_tick_stats() + num(11, 60_000)))
    assert later.slow_ticks.since == 60_000
    assert "## Slow ticks in the last 1m00s of the profile: 40 of 2400" in spark.summary(later, "a")
    negative = spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=ints(8, [-30]) + floats(9, [120]) + ints(10, [0])))
    assert negative.slow_ticks.listed == [spark.SlowTick(0, 120, 0)]
    none = spark.parse(gtnh_profile(sparknh_data=2, slow_ticks=dbl(1, 50) + num(2, 2400)))
    assert "## Slow ticks during the profile: none of 2400 ticks took 50 ms or more" in spark.summary(none, "abc")


def test_one_frozen_tick_one_warning():
    frozen = gtnh_profile(sparknh_data=2, slow_ticks=slow_tick_stats())
    frozen = frozen.replace(window(101, START + 60_000, 70.0), window(101, START + 60_000, 1500.0))
    text = spark.summary(spark.parse(frozen), "abc")
    assert text.count("A tick took") == 1
    without = gtnh_profile().replace(window(101, START + 60_000, 70.0), window(101, START + 60_000, 1500.0))
    assert "A tick took 1.5 s" in spark.summary(spark.parse(without), "abc")


def test_tile_entities_not_recorded():
    old = spark.summary(spark.parse(gtnh_profile(sparknh_data=1)), "abc", None, None)
    assert "Tile entities by type: not recorded" in old and "Chunk loads: not recorded" in old
    assert "Slow ticks: not recorded" in old and "Forced chunks: not recorded" in old
    upstream = spark.summary(spark.parse(profile_bytes()), "abc", None, None)
    assert "Tile entities" not in upstream and "Chunk loads" not in upstream and "Slow ticks" not in upstream
    assert "Forced chunks" not in upstream


def test_newer_sparknh_data_asks_for_an_update():
    newer = spark.SPARKNH_DATA + 1
    p = spark.parse(gtnh_profile(sparknh_data=newer))
    assert p.sparknh_data == newer
    note = f"Note: this report has SparkNH data version {newer}, this reader knows up to {spark.SPARKNH_DATA}"
    assert spark.header(p, "abc")[1].startswith(note)
    heap = spark.parse_heap(heap_bytes([("[B", 3, 300)], sparknh_data=newer))
    assert heap.sparknh_data == newer and spark.heap_header(heap, "abc")[1].startswith(note)
    assert spark.parse_heap(heap_bytes([("[B", 3, 300)])).sparknh_data == 0  # upstream spark


def test_lock_profile():
    p = spark.parse(gtnh_profile(mode=2))
    assert p.lock and not p.allocation
    text = spark.summary(p, "abc")
    assert "sampling lock waits with async-profiler" in text and "Mode: lock waits" in text
    assert "Server thread: 12.0s waited for locks" in text
    assert "### Most own lock waiting (waited in the method itself" in text and "### Own lock waiting by mod" in text
    allocation = spark.summary(spark.parse(gtnh_profile(mode=1)), "abc")
    assert "### Most total allocation (including what it calls)" in allocation and "own time" not in allocation
    found = [f.text for f in spark.findings(p, spark.View(p, p.threads[0]))]
    assert any(f.startswith("The server thread waited 12.0s for locks in 2m00s (10%): ticks stall") for f in found)
    assert not any("headroom" in f for f in found)


def test_metrics_of_the_last_hour():
    begin = START - 30 * 60_000  # half an hour before the profile, to its end
    n = 32 * 6 + 1
    p = spark.parse(gtnh_profile(metrics=metrics_bytes(begin, n, low_tps_at=12, heap_to=5 * 2**30)))
    assert set(p.metrics) >= {"tps", "tick median", "tick max", "cpu game", "heap used", "entities", "ping"}
    assert "players" in p.metrics and "cpu machine" not in p.metrics
    tps = p.metrics["tps"]
    assert tps.times[0] == begin and tps.times[-1] == begin + (n - 1) * 10_000 and tps.values[12] == 12.0
    text = spark.summary(p, "abc")
    hour = text.split("## Since spark started recording")[1].split("\n## ")[0]
    assert "from 30m00s before the profile" in hour
    assert "TPS: typical 20.0, lowest 12.0 28m00s before the profile; under 18 for about 10.0s" in hour
    assert "slowest tick 1.5 s 28m00s before the profile" in hour
    assert "Heap used: 2.0 GiB -> 5.0 GiB of 8.0 GiB max" in hour and "World: players 2; entities 1000 -> 1192" in hour
    assert "Ping (the players' median): typical 45 ms" in hour
    found = [f.text for f in spark.findings(p, spark.View(p, p.threads[0]))]
    assert "A tick took 1.5 s 28m00s before the profile: the server froze (TPS 12.0 then)" in found  # one event
    assert not any("TPS fell" in f for f in found)
    assert any(f.startswith("The heap's low point (after GCs) rose from 2.0 GiB to") for f in found)
    calm = spark.parse(gtnh_profile(metrics=metrics_bytes(begin, n)))
    assert not any("TPS fell" in f.text or "heap's low" in f.text for f in spark.findings(calm, None))
    p.uptime_ms = 33 * 60_000  # up since just before the slow tick: the worlds were loading
    assert not any("TPS fell" in f.text or "froze" in f.text for f in spark.findings(p, None))


TAKEN = START + 3_600_000


def health_bytes(windows: bool = True) -> bytes:
    platform, stats, system = gtnh_meta()
    meta = blob(2, platform) + blob(3, stats) + blob(4, system) + num(5, TAKEN) + mods(7)
    meta += blob(9, metrics_bytes(TAKEN - 3_000_000, 300, low_tps_at=100))
    minutes = b""
    if windows:
        for wid, tps, ago in ((7, 19.5, 120_000), (8, 19.9, 60_000)):
            stats = num(1, 1200) + dbl(4, tps) + dbl(5, 30.0) + dbl(6, 80.0) + num(11, TAKEN - ago) + num(13, 60_000)
            minutes += blob(2, num(1, wid) + blob(2, stats))
    return blob(1, meta) + minutes


def test_health_report(tmp_path):
    for data in (health_bytes(), health_bytes(windows=False)):
        assert spark.kind_of(data) == "health"
    p = spark.parse_upload(health_bytes())
    assert isinstance(p, spark.Profile) and p.health and not p.threads and [w.id for w in p.windows] == [1, 2]
    text = spark.summary(p, "abc")
    assert text.startswith("# spark health report abc: Forge 10.13.4.1614, GTNH 2.8.0, Minecraft 1.7.10, spark v1.0.3")
    assert "statistics and the last hour's metrics, no call tree" in text and "## Worst minutes" in text
    assert (
        "33m20s before the report: the server froze (TPS 12.0 then)" in text
        and "lowest 12.0 33m20s before the report" in text
    )
    file = tmp_path / "abc.sparkhealth"
    file.write_bytes(health_bytes())
    with pytest.raises(spark.ProfileError, match="health report"):
        spark.load_profile(str(file))
    with pytest.raises(spark.ProfileError, match="health report"):
        spark.load_heap(str(file))
    assert spark.saved_info(file).kind == "health report" and spark.saved_info(file).recorded == TAKEN
    bare = spark.parse_upload(health_bytes(windows=False))
    assert not bare.windows and "## Worst minutes" not in spark.summary(bare, "abc")


def test_heap_summary_with_metrics():
    platform, stats, _ = gtnh_meta()
    meta = blob(2, platform) + blob(3, stats) + num(5, START) + blob(9, metrics_bytes(START - 600_000, 61))
    rows = b"".join(
        blob(2, num(1, i) + num(2, n) + num(3, size) + blob(4, cls)) for i, (cls, n, size) in enumerate(HEAP_A)
    )
    heap = spark.parse_heap(blob(1, meta) + rows)
    assert heap.spark_version == "v1.0.3" and "heap used" in heap.metrics
    assert "## Since spark started recording (spark's metrics every 10 s, over 10m00s)" in spark.heap_report(
        heap, "abc"
    )


def test_right_after_startup_and_catching_up():
    begin = START - 60_000
    p = spark.parse(gtnh_profile(metrics=metrics_bytes(begin, 19, low_tps_at=2)))
    p.uptime_ms, p.jvm_uptime_ms, p.tps = 160_000, 240_000, (21.0, 18.7, 19.5)
    p.windows = p.windows[:1]
    p.windows[0].mspt_max = 1500
    found = [f.text for f in spark.findings(p, spark.View(p, p.threads[0]))]
    assert found[0].startswith("Recorded 40.0s after the server finished starting")
    assert "(likely the 1.5 s tick during the profile too)" in found[0]
    assert not any(f.startswith("A tick took 1.5 s during") for f in found)  # one freeze, one warning
    catching = next(f for f in found if f.startswith("TPS 21.0 is over 20"))
    assert "(it fell to 12.0 40.0s before the profile)" in catching
    header = "\n".join(spark.header(p, "abc"))
    assert "up 2m40s (Java 4m00s, loading included)" in header
    p.end = p.start + 3_600_000  # an hour's profile: its start is a small part of it
    p.uptime_ms = 3_640_000
    found = spark.findings(p, None)
    assert not any("finished starting" in f.text for f in found)
    assert any(f.text.startswith("The profile's first 4m20s are within 5 minutes") and f.level == "info" for f in found)
    p.end = p.start + 120_000
    p.uptime_ms = 30 * 60_000
    assert not any("finished starting" in f.text for f in spark.findings(p, None))


def test_waiting_for_another_thread_and_sleeping_in_work():
    frames = [
        spark.Frame("net.minecraft.server.MinecraftServer", "tick", 0, [10], [1, 4]),
        spark.Frame("betterquesting.SaveLoadHandler", "saveDatabases", 0, [6], [2]),
        spark.Frame("java.util.concurrent.FutureTask", "get", 0, [6], [3]),
        spark.Frame("libc.so.6", "pthread_cond_wait", 0, [6], []),
        spark.Frame("net.minecraft.world.WorldServer", "saveAllChunks", 0, [4], [5]),  # world saving
        spark.Frame("java.lang.Thread", "sleep", 0, [4], []),  # a sleep inside work stalls the tick
    ]
    p = spark.Profile(threads=[spark.Thread("Server thread", frames, [0], [10])])
    view = spark.View(p, p.threads[0])
    own = view.own_by_method()
    assert own == {
        "waiting for another thread in SaveLoadHandler.saveDatabases": 6,
        "sleeping in WorldServer.saveAllChunks": 4,
    }
    assert (
        view.drill_key("waiting for another thread in SaveLoadHandler.saveDatabases")
        == "betterquesting.SaveLoadHandler.saveDatabases"
    )
    assert spark.IDLE not in view.own_by_package()  # real stalls: they stay with who waits
    worker = spark.Profile(
        threads=[spark.Thread("Worker", [spark.Frame("java.lang.Thread", "sleep", 0, [3], [])], [0], [3])]
    )
    assert spark.View(worker, worker.threads[0]).own_by_method() == {spark.SLEEPING: 3}
