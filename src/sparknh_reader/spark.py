"""Read spark profiles (spark.lucko.me) and turn them into short text reports.

The upload is protobuf; the schema is spark-common/src/main/proto/spark/*.proto in lucko/spark. Only the
fields used here are read, by number, so profiles from newer spark versions still load.
"""

import csv
import gc
import gzip
import re
import struct
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from importlib import resources
from pathlib import Path

from . import app_name, cache_dir

DATA_URL = "https://spark-usercontent.lucko.me/{code}"
# Readable names for the func_ methods of Minecraft 1.7.10 (what GTNH development uses too).
_MCP = "https://maven.minecraftforge.net/de/oceanlabs/mcp/mcp_stable/{0}/mcp_stable-{0}.zip"
MCP_URL = _MCP.format("12-1.7.10")
# A func_ id keeps its number while the method stays the same, and later MCP versions named many that 1.7.10's
# left unnamed (func_147456_g: updateBlocks). The nearest version first: names drift further on.
MCP_LATER_URLS = [_MCP.format(v) for v in ("22-1.8.9", "29-1.10.2", "39-1.12")]
_CODE = re.compile(r"^[A-Za-z0-9]{6,16}$")
_URL = re.compile(r"spark\.lucko\.me/([A-Za-z0-9]{6,16})")


class ProfileError(Exception):
    pass


# --- protobuf wire format ------------------------------------------------------------------------


def _varint(buf: memoryview, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if i >= len(buf):
            raise ProfileError("truncated profile")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def _fields(buf: memoryview) -> Iterator[tuple[int, int, object]]:
    i, n = 0, len(buf)
    while i < n:
        key = buf[i]
        i += 1
        if key >= 0x80:  # one byte is the common case: no call for it
            key, i = _varint(buf, i - 1)
        number, wire = key >> 3, key & 7
        if wire == 2:
            if i >= n:
                raise ProfileError("truncated profile")
            size = buf[i]
            i += 1
            if size >= 0x80:
                size, i = _varint(buf, i - 1)
            value, i = buf[i : i + size], i + size
        elif wire == 0:
            value, i = _varint(buf, i)
        elif wire == 1:
            value, i = buf[i : i + 8], i + 8
        elif wire == 5:
            value, i = buf[i : i + 4], i + 4
        else:
            raise ProfileError(f"not a spark profile (wire type {wire})")
        yield number, wire, value


def _varints(values: Iterable[tuple[int, object]]) -> list[int]:
    out: list[int] = []
    for wire, value in values:
        if wire == 2:  # packed
            i = 0
            while i < len(value):
                v, i = _varint(value, i)
                out.append(v)
        else:
            out.append(value)
    return out


class _Msg:
    """One decoded message: field number -> raw values, read through typed getters."""

    def __init__(self, buf: bytes | memoryview) -> None:
        self.raw: dict[int, list[tuple[int, object]]] = defaultdict(list)
        for number, wire, value in _fields(memoryview(buf)):
            self.raw[number].append((wire, value))

    def int(self, n: int) -> int:
        values = self.raw.get(n)
        if not values:
            return 0
        value = values[-1][1]
        return value - (1 << 64) if value >= 1 << 63 else value

    def double(self, n: int) -> float:
        values = self.raw.get(n)
        return struct.unpack("<d", values[-1][1])[0] if values else 0.0

    def float(self, n: int) -> float:
        values = self.raw.get(n)
        return struct.unpack("<f", values[-1][1])[0] if values else 0.0

    def str(self, n: int) -> str:
        values = self.raw.get(n)
        return bytes(values[-1][1]).decode("utf-8", "replace") if values else ""

    def msg(self, n: int) -> "_Msg":
        values = self.raw.get(n)
        return _Msg(values[-1][1] if values else b"")

    def msgs(self, n: int) -> list["_Msg"]:
        return [_Msg(v) for _, v in self.raw.get(n, ())]

    def strs(self, n: int) -> list[str]:
        return [bytes(v).decode("utf-8", "replace") for _, v in self.raw.get(n, ())]

    def doubles(self, n: int) -> list[float]:
        out: list[float] = []
        for wire, value in self.raw.get(n, ()):
            if wire == 2:  # packed
                out += struct.unpack(f"<{len(value) // 8}d", value)
            else:
                out.append(struct.unpack("<d", value)[0])
        return out

    def sints(self, n: int) -> list[int]:
        """sint32/sint64 (zigzag)."""
        return [v >> 1 ^ -(v & 1) for v in _varints(self.raw.get(n, ()))]

    def floats(self, n: int) -> list[float]:
        out: list[float] = []
        for wire, value in self.raw.get(n, ()):
            if wire == 2:  # packed
                out += struct.unpack(f"<{len(value) // 4}f", value)
            else:
                out.append(struct.unpack("<f", value)[0])
        return out

    def ints(self, n: int) -> list[int]:
        """int32/int64 (and enums, bools): negative values come as 10-byte varints."""
        return [v - (1 << 64) if v >= 1 << 63 else v for v in _varints(self.raw.get(n, ()))]

    def str_map(self, n: int) -> dict[str, str]:
        return {e.str(1): e.str(2) for e in self.msgs(n)}

    def msg_map(self, n: int, int_keys: bool = False) -> dict:
        return {(e.int(1) if int_keys else e.str(1)): e.msg(2) for e in self.msgs(n)}


# --- profile model ---------------------------------------------------------------------------------


@dataclass(slots=True)  # hundreds of thousands in a big profile
class Frame:
    cls: str
    method: str
    line: int
    times: list[float]  # per time window
    children: list[int]
    source: str = ""  # the mod whose mixin merged this method into the class, when spark reports it
    key: str = field(init=False, repr=False, compare=False)  # Class.method: made once, it is asked for a lot

    def __post_init__(self) -> None:
        self.key = f"{self.cls}.{self.method}"


@dataclass
class Thread:
    name: str
    frames: list[Frame]
    roots: list[int]
    times: list[float]
    tick: int = -1  # a slow tick's call tree (see _tick_threads): when the tick started, ms since the profile started
    samples: int = 0  # how many samples a slow tick's tree has


@dataclass
class Window:
    """One minute of the recording, with what the server looked like then."""

    id: int
    start: int  # epoch ms
    duration: int  # ms
    ticks: int
    tps: float
    mspt_median: float
    mspt_max: float
    cpu_process: float
    players: int
    entities: int
    tile_entities: int
    chunks: int


@dataclass
class Gc:
    collections: int
    avg_ms: float
    every_ms: float


@dataclass
class ChunkEntities:
    world: str
    x: int  # chunk coordinates
    z: int
    total: int
    counts: dict[str, int]


@dataclass
class TileType:
    name: str  # a class name, or "gregtech:<machine>" for GregTech machines and pipes
    total: int
    ticking: int  # updated every tick (canUpdate())


@dataclass
class TileChunk:
    world: str
    x: int  # chunk coordinates
    z: int
    total: int
    ticking: int
    types: list[TileType]  # its biggest types, most ticking first; not always all of them


@dataclass
class TileEntities:
    """SparkNH's tile entity counts (data version 2): only the busiest types and chunks, so sums can fall short."""

    total: int = 0
    ticking: int = 0
    types: list[TileType] = field(default_factory=list)  # most ticking first
    worlds: dict[str, tuple[int, int]] = field(default_factory=dict)  # name -> (total, ticking)
    chunks: list[TileChunk] = field(default_factory=list)  # most ticking first, then a few full of non-ticking ones


@dataclass
class ForcedEntry:
    mod: str  # the mod the tickets were requested for
    world: str
    dimension: int
    tickets: int
    chunks: int
    player_tickets: int  # requested for a player
    entity_tickets: int  # attached to an entity
    coords: list[tuple[int, int]]  # chunk coordinates; SparkNH lists 1024 at most across all entries


@dataclass
class ForcedChunks:
    """SparkNH's forced chunks (data version 2): chunks kept loaded by Forge chunk loading tickets."""

    tickets: int = 0
    chunks: int = 0  # distinct, all worlds
    entries: list[ForcedEntry] = field(default_factory=list)  # by mod and world, most chunks first

    def by_chunk(self) -> dict[tuple[str, int, int], list[str]]:
        """(world, chunk x, chunk z) -> the mods forcing it, for the listed coordinates."""
        out: dict[tuple[str, int, int], list[str]] = {}
        for e in self.entries:
            for x, z in e.coords:
                out.setdefault((e.world, x, z), []).append(e.mod)
        return out


@dataclass
class ChurnChunk:
    world: str
    x: int  # chunk coordinates
    z: int
    loads: int
    unloads: int
    causes: list[tuple[str, int]]  # "class.method" that loaded it, sampled: not every load has one
    unload_causes: list[tuple[str, int]] = field(default_factory=list)  # what queued its unloads, sampled the same way


@dataclass
class ChunkLoads:
    """SparkNH's chunk load counts during a profile (data version 2): chunks loaded over and over."""

    loads: int = 0
    unloads: int = 0
    untracked: int = 0  # loads not counted per chunk (SparkNH's limit of chunks tracked at once)
    min_loads: int = 4  # a chunk loaded this often is churning
    churning: int = 0  # how many chunks were; the busiest are in chunks
    worlds: dict[str, tuple[int, int]] = field(default_factory=dict)  # name -> (loads, unloads)
    chunks: list[ChurnChunk] = field(default_factory=list)  # most loads first
    since: int = 0  # ms since the profile started where the counts begin: they start over every hour of a long profile


@dataclass
class SlowTick:
    start: int  # ms since the profile started
    duration: float  # ms
    gc: int  # ms of GC pauses during the tick (collectors that stop the game; ZGC/Shenandoah cycles not counted)
    # what the tick did, measured (data version 3, servers): its slowest worlds and their ms, the slowest first
    worlds: tuple[tuple[str, float], ...] = ()
    other_worlds: float = 0  # ms in the worlds not listed
    chunk_loads: int = 0
    load_world: str = ""  # the world that loaded the most of them
    save: bool = False  # Minecraft's world save ran in it
    measured: bool = False  # the fields above were sent

    @property
    def outside_worlds(self) -> float:
        """ms outside the worlds' own ticks: network, players, mods' server tick handlers, the world save."""
        return max(0.0, self.duration - sum(ms for _, ms in self.worlds) - self.other_worlds)


@dataclass
class SlowTicks:
    """SparkNH's slow ticks during a profile (data version 2): the slowest ticks over a threshold, with GC pauses."""

    threshold: float = 50  # ms
    ticks: int = 0  # all ticks
    slow: int = 0  # all ticks of threshold ms or more
    slow_time: float = 0  # ms
    slow_gc: float = 0  # ms of GC pauses in slow ticks
    buckets: list[tuple[float, int]] = field(default_factory=list)  # (from ms, slow ticks up to the next bound)
    listed: list[SlowTick] = field(default_factory=list)  # the slowest, in the order they ran
    since: int = 0  # ms since the profile started where the counts begin: the oldest minute a long profile keeps


@dataclass
class Series:
    """One of spark's metrics, recorded every 10 s for up to the hour before the upload; oldest first."""

    times: list[int]  # epoch ms
    values: list[float]


@dataclass
class Profile:
    platform: str = ""
    platform_version: str = ""
    minecraft: str = ""
    spark_version: str = ""  # "1.10.142", or "data format 2" from builds that only send that
    sparknh_data: int = 0  # PlatformMetadata.sparknh_data_version: 0 for upstream spark and older SparkNH builds
    pack: str = ""  # the GTNH pack version SparkNH puts in the brand: "2.8.0", "2.10.x (Daily 123) - 2026-11-20"
    start: int = 0  # epoch ms
    end: int = 0
    interval_us: int = 0
    mode: str = "execution"  # or "allocation" (bytes allocated) or "lock" (ms waited for locks)
    health: bool = False  # a health report (/spark health upload): statistics and metrics, no threads
    ticked: bool = False  # only ticks over a threshold were kept
    tick_threshold_ms: float = 0
    included_ticks: int = 0
    ticks: int = 0
    comment: str = ""
    tps: tuple[float, float, float] = (0, 0, 0)
    mspt: dict[str, float] = field(default_factory=dict)  # last 1m: mean, median, p95, max
    mspt_5m: dict[str, float] = field(default_factory=dict)  # the same over the last 5 minutes
    heap_used: int = 0
    heap_total: int = 0  # committed
    heap_max: int = 0
    old_gen_live: int = 0  # the old generation right after the last GC: roughly what memory is really needed
    non_heap: int = 0
    allocation_rate: float = 0  # bytes per second, over the last minute
    ping: float = 0  # the players' median ping over the last 15 minutes, ms
    gc: dict[str, Gc] = field(default_factory=dict)  # during the profile
    gc_since_start: dict[str, Gc] = field(default_factory=dict)
    uptime_ms: int = 0  # since the server finished starting
    jvm_uptime_ms: int = 0  # since Java started: loading included
    online_mode: str = ""  # "online" (accounts checked with Mojang) or "offline"
    client: bool = False
    engine: str = ""  # "async" (async-profiler) or "java" (spark's own sampler)
    players: int = 0
    entities: int = 0
    entity_counts: dict[str, int] = field(default_factory=dict)
    world_entities: dict[str, int] = field(default_factory=dict)
    chunks: list[ChunkEntities] = field(default_factory=list)
    chunk_loads: ChunkLoads | None = None  # None: not recorded (not a SparkNH 2 server profile)
    slow_ticks: SlowTicks | None = None  # None: not recorded (not a SparkNH 2 profile)
    tick_threads: list[Thread] = field(default_factory=list)  # the slowest ticks' call trees, see _tick_threads
    tiles: TileEntities | None = None  # None: not recorded (upstream spark, SparkNH before data version 2, a client)
    forced: ForcedChunks | None = None  # None: not recorded (not a SparkNH 2 server report)
    cpu_model: str = ""
    cpu_threads: int = 0
    cpu_process: tuple[float, float] = (0, 0)  # 1m, 15m, as a fraction of all cores
    cpu_system: tuple[float, float] = (0, 0)
    ram_used: int = 0
    ram_total: int = 0
    swap_used: int = 0
    swap_total: int = 0
    disk_used: int = 0
    disk_total: int = 0
    os: str = ""
    java: str = ""
    jvm: str = ""  # e.g. "OpenJDK 64-Bit Server VM"
    vm_args: str = ""
    mods: dict[str, str] = field(default_factory=dict)  # name -> version, when the platform reports them
    class_sources: dict[str, str] = field(default_factory=dict)  # class -> mod, when the platform reports them
    method_sources: dict[str, str] = field(default_factory=dict)  # "class;method;descriptor" -> mod (mixins)
    line_sources: dict[str, str] = field(default_factory=dict)  # "class;line" -> mod (mixins)
    threads: list[Thread] = field(default_factory=list)
    windows: list[Window] = field(default_factory=list)  # in the order the frame times use
    metrics: dict[str, Series] = field(default_factory=dict)  # name in _METRIC_FIELDS -> series, when spark sends them
    names: str = ""  # "mcp" when func_ names were made readable, "raw" when that was not possible
    views: dict = field(default_factory=dict, repr=False, compare=False)  # View.of's last few, to share their work

    @property
    def duration_ms(self) -> int:
        return max(0, self.end - self.start)

    @property
    def allocation(self) -> bool:
        return self.mode == "allocation"

    @property
    def lock(self) -> bool:
        return self.mode == "lock"


@dataclass
class HeapEntry:
    cls: str  # class name; arrays end in []
    instances: int
    size: int  # bytes


@dataclass
class WorldObjects:
    """SparkNH heap summaries: how many objects of each class the loaded worlds hold, per kind of object."""

    tile_entities: dict[str, int] = field(default_factory=dict)
    entities: dict[str, int] = field(default_factory=dict)
    chunks: dict[str, int] = field(default_factory=dict)
    worlds: dict[str, int] = field(default_factory=dict)

    def kinds(self) -> list[tuple[str, dict[str, int]]]:
        return [
            ("tile entity", self.tile_entities),
            ("entity", self.entities),
            ("chunk", self.chunks),
            ("world", self.worlds),
        ]


@dataclass
class Heap:
    """A heap summary (/spark heapsummary): what is in memory, per class."""

    platform: str = ""
    platform_version: str = ""
    minecraft: str = ""
    spark_version: str = ""
    sparknh_data: int = 0
    pack: str = ""
    heap_used: int = 0
    heap_total: int = 0
    heap_max: int = 0
    gc: dict[str, Gc] = field(default_factory=dict)
    players: int = 0
    generated: int = 0  # epoch ms, when it was taken
    uptime_ms: int = 0  # how long the game had been running then
    entries: list[HeapEntry] = field(default_factory=list)
    metrics: dict[str, Series] = field(default_factory=dict)
    world_objects: WorldObjects | None = None  # SparkNH 2, servers (and clients on a remote server)

    @property
    def size(self) -> int:
        return sum(e.size for e in self.entries)


_UNNAMED = re.compile(r"^unknown\[class (?:[\w$]+\.)*([\w$]+)\]$")


def _entity_counts(entries: list["_Msg"]) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for e in entries:
        name = e.str(1)
        m = _UNNAMED.match(name)
        if m:
            name = "Player" if m[1] in ("EntityPlayerMP", "EntityPlayer") else m[1]
        out[name] += e.int(2)
    return dict(out)


def _gcs(m: "_Msg", n: int) -> dict[str, Gc]:
    return {name: Gc(g.int(1), g.double(2), g.double(3)) for name, g in m.msg_map(n).items()}


def _old_gen_live(memory: "_Msg") -> int:
    for pool in memory.msgs(3):
        if any(word in pool.str(1) for word in ("Old Gen", "Tenured")):
            return pool.msg(3).int(1)
    return 0


_MODES = {1: "allocation", 2: "lock"}


def _series(m: "_Msg", read: Callable[[object], float], packed: bool) -> Series:
    times, t = [], m.int(1)
    for delta in m.ints(2):
        t += delta
        times.append(t)
    values = [read(v) for v in (m.doubles(3) if packed else m.msgs(3))]
    return Series(times[: len(values)], values[: len(times)])


_METRIC_FIELDS: list[tuple[str, int, Callable[[object], float] | None]] = [
    ("tps", 1, None),
    ("tick median", 2, lambda v: v.double(4)),  # ms, over 10 s
    ("tick max", 2, lambda v: v.double(2)),
    ("cpu game", 3, None),  # fraction of all cores
    ("cpu machine", 4, None),
    ("heap used", 5, lambda v: v.int(1)),
    ("non-heap used", 6, lambda v: v.int(1)),
    ("allocation", 7, None),  # bytes per second
    ("players", 8, lambda v: v.int(1)),
    ("entities", 8, lambda v: v.int(2)),
    ("tile entities", 8, lambda v: v.int(3)),
    ("chunks", 8, lambda v: v.int(4)),
    ("ping", 9, lambda v: v.double(4)),  # the players' median, ms
]


def _metrics(m: "_Msg") -> dict[str, Series]:
    out = {}
    for name, n, read in _METRIC_FIELDS:
        if n in m.raw:
            s = _series(m.msg(n), read or float, read is None)
            if s.values and any(v >= 0 for v in s.values):  # -1: not counted on this platform
                out[name] = s
    return out


CHURN_LOADS = 20  # a findings threshold: one chunk loaded this often in one profile
FORCED_CHUNKS = 1000  # a findings threshold: chunks kept loaded by chunk loading tickets
TICK_SPIKE_MS = 1000  # a findings threshold: a tick this long is a freeze players notice
SAVE_SPIKE_MS = 200  # slow ticks this long are checked for the world save's rhythm
SAVE_EVERY_MS = 45_000  # Minecraft saves every world every 900 ticks: 45 s at 20 TPS, longer when it lags
RHYTHM_SPIKE_MS = 100  # slow ticks this long are checked for a fixed interval between them
ME_OUTPUT_FLUSH = "gregtech.common.tileentities.machines.outputme.base.MTEHatchOutputMEBase.flushCachedStack"
TICKING_TILES_IN_A_CHUNK = 1000  # a findings threshold: pipe or cable networks packed into one chunk
SPARKNH_DATA = 3  # the newest PlatformMetadata.sparknh_data_version this reader understands


def spark_text(p: "Profile | Heap") -> str:
    """spark's version for headers, with SparkNH's data version when the report has one."""
    nh = f"SparkNH data {p.sparknh_data}" if p.sparknh_data else ""
    return ", ".join(t for t in (p.spark_version, nh) if t)


def newer_data_note(p: "Profile | Heap") -> list[str]:
    if p.sparknh_data <= SPARKNH_DATA:
        return []
    return [
        f"Note: this report has SparkNH data version {p.sparknh_data}, this reader knows up to {SPARKNH_DATA}: "
        "update sparknh-reader to see all of it"
    ]


_PACK = re.compile(r"\(GTNH (.+)\)$")


def _pack(platform: "_Msg") -> str:
    """The pack version from SparkNH's brand, "Forge (GTNH 2.8.0)"; "" without NH Coremod or from other builds."""
    m = _PACK.search(platform.str(8).strip())
    return m.group(1) if m else ""


def _tile_entities(world: "_Msg") -> TileEntities | None:
    if 1000 not in world.raw:
        return None
    te = world.msg(1000)

    def types(names: list[str], totals: list[int], ticking: list[int]) -> list[TileType]:
        return [TileType(*row) for row in zip(names, totals, ticking, strict=False)]

    names = te.strs(3)
    worlds = te.msgs(6)
    out = TileEntities(
        total=te.int(1),
        ticking=te.int(2),
        types=types(names, te.ints(4), te.ints(5)),
        worlds={w.str(1): (w.int(2), w.int(3)) for w in worlds},
    )
    for c in te.msgs(7):
        world = worlds[c.int(1)].str(1) if c.int(1) < len(worlds) else "?"
        chunk_names = [names[i] if i < len(names) else "?" for i in c.ints(6)]
        chunk_types = types(chunk_names, c.ints(7), c.ints(8))
        out.chunks.append(TileChunk(world, c.int(2), c.int(3), c.int(4), c.int(5), chunk_types))
    return out


def _forced_chunks(world: "_Msg") -> ForcedChunks | None:
    if 1001 not in world.raw:
        return None
    fc = world.msg(1001)
    out = ForcedChunks(tickets=fc.int(1), chunks=fc.int(2))
    for e in fc.msgs(3):
        coords = list(zip(e.sints(8), e.sints(9), strict=False))
        out.entries.append(ForcedEntry(e.str(1), e.str(2), e.int(3), e.int(4), e.int(5), e.int(6), e.int(7), coords))
    return out


def _chunk_loads(root: "_Msg") -> ChunkLoads | None:
    if 1000 not in root.raw:
        return None
    cl = root.msg(1000)
    causes = cl.strs(7)
    worlds = cl.msgs(6)
    out = ChunkLoads(
        loads=cl.int(1),
        unloads=cl.int(2),
        untracked=cl.int(3),
        min_loads=cl.int(4) or 4,
        churning=cl.int(5),
        worlds={w.str(1): (w.int(3), w.int(4)) for w in worlds},
        since=max(0, cl.int(9)),
    )
    for c in cl.msgs(8):
        world = worlds[c.int(1)].str(1) if c.int(1) < len(worlds) else "?"

        def named(ids: list[int], counts: list[int]) -> list[tuple[str, int]]:
            return [(causes[i] if i < len(causes) else "?", n) for i, n in zip(ids, counts, strict=False)]

        loaded, unloaded = named(c.ints(6), c.ints(7)), named(c.ints(8), c.ints(9))
        out.chunks.append(ChurnChunk(world, c.int(2), c.int(3), c.int(4), c.int(5), loaded, unloaded))
    return out


def _slow_ticks(root: "_Msg") -> SlowTicks | None:
    if 1001 not in root.raw:
        return None
    st = root.msg(1001)
    rows = zip((max(0, s) for s in st.ints(8)), st.floats(9), st.ints(10), strict=False)
    listed = [SlowTick(*row) for row in rows]
    if 13 in st.raw:  # data version 3: what each tick did
        names = st.strs(12)

        def name(i: int) -> str:
            return names[i] if 0 <= i < len(names) else "?"

        indexes, times = iter(st.ints(14)), iter(st.floats(15))
        details = zip(st.ints(13), st.floats(16), st.ints(17), st.ints(18), st.ints(19), strict=False)
        for t, (count, other, loads, load_world, save) in zip(listed, details, strict=False):
            t.worlds = tuple((name(next(indexes, -1)), next(times, 0.0)) for _ in range(count))
            t.other_worlds, t.chunk_loads, t.save, t.measured = other, loads, bool(save), count > 0
            t.load_world = name(load_world) if load_world >= 0 else ""
    return SlowTicks(
        threshold=st.double(1) or 50,
        ticks=st.int(2),
        slow=st.int(3),
        slow_time=st.double(4),
        slow_gc=st.double(5),
        buckets=list(zip(st.doubles(6), st.ints(7), strict=False)),
        listed=listed,
        since=max(0, st.int(11)),
    )


SLOW_TICKS_THREAD = "slow ticks"  # the slowest ticks' call trees merged (data version 3)
SMALLER_CALLS = "(smaller calls)"  # in a tick's tree: the callees under 1% of the tick, together


def _tick_threads(p: Profile, root: "_Msg") -> list[Thread]:
    """The call trees SparkNH sends for the slowest ticks (data version 3), as threads of their own: "slow ticks"
    merges them, then "slow tick 1 (1500 ms at 1m10s)", the slowest, and so on. A call's time is its share of the
    tick's samples times the time they cover (the tick's measured length, or its first part for a tick too long to
    keep all its samples), in the minute the tick fell in."""
    if 1001 not in root.raw:
        return []
    st = root.msg(1001)
    names, columns = st.strs(20), len(p.windows) or 1
    classes: dict[str, str] = {}

    def frame(i: int, times: list[float]) -> Frame:
        name = names[i] if 0 <= i < len(names) else "?.?"
        if name == SMALLER_CALLS:
            f = Frame("", name, 0, times, [])
            f.key = name
            return f
        cls, _, method = name.rpartition(".")
        if (shown := classes.get(cls)) is None:
            shown = classes[cls] = hidden_class(cls)
        return Frame(shown, method, 0, times, [])

    trees = [(t, t.float(2)) for t in st.msgs(21) if 4 in t.raw]
    starts = [w.start for w in p.windows]
    merged = Thread(SLOW_TICKS_THREAD, [], [], [0.0] * columns)
    merged_at: dict[tuple[int, str], int] = {}  # (merged parent or -1, Class.method) -> merged frame
    out = [merged]
    for n, (tree, duration) in enumerate(sorted(trees, key=lambda td: -td[1]), 1):
        start = tree.int(1)
        if wid := window_at(p, start):
            column = wid - 1  # window ids are 1, 2, 3...
        else:  # outside every window: the nearest
            column = min(range(len(starts)), key=lambda c: abs(starts[c] - p.start - start), default=0)
        covered = tree.float(7)
        covered = covered if 0 < covered < duration else duration
        part = f", first {ms_text(covered)} sampled" if covered < duration else ""
        per = covered / max(1, tree.int(3))
        thread = Thread(f"slow tick {n} ({ms_text(duration)} at {span_text(start)}{part})", [], [], [0.0] * columns)
        thread.tick, thread.samples = start, tree.int(3)
        thread.times[column] = covered
        merged.times[column] += covered
        mine: list[int] = []  # each frame's merged frame
        for k, (i, offset, count) in enumerate(zip(tree.ints(4), tree.ints(5), tree.ints(6), strict=False)):
            times = [0.0] * columns
            times[column] = count * per
            f = frame(i, times)
            thread.frames.append(f)
            parent = k - offset if 0 < offset <= k else -1
            (thread.frames[parent].children if parent >= 0 else thread.roots).append(k)
            up = mine[parent] if parent >= 0 else -1
            if (m := merged_at.get((up, f.key))) is None:
                m = merged_at[up, f.key] = len(merged.frames)
                merged.frames.append(Frame(f.cls, f.method, 0, [0.0] * columns, []))
                merged.frames[m].key = f.key
                (merged.frames[up].children if up >= 0 else merged.roots).append(m)
            merged.frames[m].times[column] += count * per
            mine.append(m)
        out.append(thread)
    return out if len(out) > 1 else []


def _mark_saves(p: Profile) -> None:
    """SparkNH misses the world save of a tick that also starts a ServerUtilities backup: the tick's tree shows it."""
    ticks = {t.start: t for t in p.slow_ticks.listed if t.measured} if p.slow_ticks else {}
    for thread in p.tick_threads[1:]:
        saving = sum(
            sum(f.times)
            for f in thread.frames
            if f.cls.endswith("MinecraftServer") and f.method in ("saveAllWorlds", "func_71267_a")
        )
        if thread.tick in ticks and saving >= 0.1 * sum(thread.times):
            ticks[thread.tick].save = True


def _version(platform: "_Msg") -> str:
    """spark's version; older builds only send the number of their data format."""
    version = platform.str(9)
    if version:
        return f"v{version}" if version[:1].isdigit() else version
    return f"data format {platform.int(7)}" if platform.int(7) else ""


def _statistics(p: Profile, platform: "_Msg", stats: "_Msg", system: "_Msg", sources: list["_Msg"]) -> None:
    """What every kind of upload says about the game and the machine (sampler and health metadata alike)."""
    mspt, mspt_5m = stats.msg(5).msg(1), stats.msg(5).msg(2)
    tps, world, memory = stats.msg(4), stats.msg(8), stats.msg(1)
    cpu, java, osm = system.msg(1), system.msg(6), system.msg(5)
    p.platform, p.platform_version, p.minecraft = platform.str(2), platform.str(3), platform.str(4)
    p.spark_version = _version(platform)
    p.sparknh_data = platform.int(1000)
    p.pack = _pack(platform)
    p.client = platform.int(1) == 1
    p.tps = (tps.double(1), tps.double(2), tps.double(3))
    p.mspt = {k: mspt.double(n) for k, n in (("mean", 1), ("max", 2), ("median", 4), ("p95", 5))}
    p.mspt_5m = {k: mspt_5m.double(n) for k, n in (("mean", 1), ("max", 2), ("median", 4), ("p95", 5))}
    p.heap_used, p.heap_total, p.heap_max = memory.msg(1).int(1), memory.msg(1).int(2), memory.msg(1).int(4)
    p.old_gen_live = _old_gen_live(memory)
    p.non_heap = memory.msg(2).int(1)
    p.allocation_rate = memory.msg(4).double(1)
    p.ping = stats.msg(6).msg(1).double(4)
    p.gc = _gcs(stats, 2)
    p.gc_since_start = _gcs(system, 3)
    p.uptime_ms = stats.int(3) or system.int(7)
    p.jvm_uptime_ms = system.int(7)
    p.online_mode = {1: "offline", 2: "online"}.get(stats.int(9), "")
    p.players = stats.int(7)
    p.entities = world.int(1)
    p.entity_counts = _entity_counts(world.msgs(2))
    p.world_entities = {w.str(1): w.int(2) for w in world.msgs(3)}
    p.tiles = _tile_entities(world)
    p.forced = _forced_chunks(world)
    p.chunks = [
        ChunkEntities(w.str(1), c.int(1), c.int(2), c.int(3), _entity_counts(c.msgs(4)))
        for w in world.msgs(3)
        for r in w.msgs(3)
        for c in r.msgs(2)
    ]
    p.cpu_model, p.cpu_threads = cpu.str(4), cpu.int(1)
    p.cpu_process = (cpu.msg(2).double(1), cpu.msg(2).double(2))
    p.cpu_system = (cpu.msg(3).double(1), cpu.msg(3).double(2))
    p.ram_used, p.ram_total = system.msg(2).msg(1).int(1), system.msg(2).msg(1).int(2)
    p.swap_used, p.swap_total = system.msg(2).msg(2).int(1), system.msg(2).msg(2).int(2)
    p.disk_used, p.disk_total = system.msg(4).int(1), system.msg(4).int(2)
    p.jvm = system.msg(9).str(1)
    name, version = osm.str(2), osm.str(3)  # FreeBSD's name has its version already
    p.os = " ".join(x for x in (name, "" if version in name else version, osm.str(1)) if x)
    p.java = " ".join(x for x in (java.str(1), java.str(2)) if x)
    p.vm_args = java.str(4)
    # Minecraft, Forge, FML and MCP come as mods too, marked built in.
    p.mods = {e.str(1): e.msg(2).str(2) for e in sources if not e.msg(2).int(5)}


def _window(wid: int, w: "_Msg") -> Window:
    return Window(
        wid, w.int(11), w.int(13), w.int(1), w.double(4), w.double(5), w.double(6), w.double(2),
        w.int(7), w.int(8), w.int(9), w.int(10),
    )  # fmt: skip


def _plain(name: str) -> str:
    return re.sub(r"[\W_]", "", name).lower()


def _name_sources(p: Profile, classes: dict[str, str], methods: dict[str, str], lines: dict[str, str]) -> None:
    """Keep who classes and mixins come from, by mod name: SparkNH sends mod ids (gregtech_nh), upstream spark names
    (GregTech). An id takes the name the shipped table gives most of its classes, else the name that reads like it."""
    votes: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for cls, mod in classes.items():
        votes[mod][_table_mod(cls)] += 1
    names = {mod: max(found, key=lambda name: found[name]) for mod, found in votes.items()}
    alike = {_plain(name): name for name in mod_packages().values()}

    def named(mod: str) -> str:
        return names.get(mod) or alike.get(_plain(mod)) or mod

    p.class_sources = {k: named(mod) for k, mod in classes.items()}
    p.method_sources = {k: named(mod) for k, mod in methods.items()}
    p.line_sources = {k: named(mod) for k, mod in lines.items()}
    for e in p.forced.entries if p.forced else []:
        e.mod = named(e.mod)


def parse(data: bytes) -> Profile:
    root = _Msg(data)
    if 1 not in root.raw or 2 not in root.raw:
        raise ProfileError("not a spark sampler profile")
    meta = root.msg(1)
    agg = meta.msg(5)
    p = Profile(
        start=meta.int(2),
        end=meta.int(11),
        interval_us=meta.int(3),
        mode=_MODES.get(meta.int(15), "execution"),
        ticked=agg.int(1) == 1,
        tick_threshold_ms=agg.int(3) / 1000,
        included_ticks=agg.int(4),
        ticks=meta.int(12),
        comment=meta.str(6),
        engine="async" if meta.int(16) == 1 else "java",
        metrics=_metrics(meta.msg(18)),
    )
    _statistics(p, meta.msg(7), meta.msg(8), meta.msg(9), meta.msgs(13))
    _name_sources(p, root.str_map(3), root.str_map(4), root.str_map(5))
    for t in root.msgs(2):
        p.threads.append(Thread(t.str(1), _frames(p, t), t.ints(5), t.doubles(4)))
    stats_by_id = root.msg_map(7, int_keys=True)
    # spark numbers the minutes since 1970; 1, 2, 3... read better and work the same with --window.
    p.windows = [_window(i, stats_by_id.get(wid) or _Msg(b"")) for i, wid in enumerate(root.ints(6), 1)]
    p.chunk_loads = _chunk_loads(root)
    p.slow_ticks = _slow_ticks(root)
    p.tick_threads = _tick_threads(p, root)
    _mark_saves(p)
    return p


def parse_health(data: bytes) -> Profile:
    """A health report (/spark health upload): a Profile without threads, `end` the time it was taken."""
    root = _Msg(data)
    meta = root.msg(1)
    taken = meta.int(5)
    windows = sorted(root.msg_map(2, int_keys=True).items())
    p = Profile(health=True, end=taken, metrics=_metrics(meta.msg(9)))
    _statistics(p, meta.msg(2), meta.msg(3), meta.msg(4), meta.msgs(7))
    _name_sources(p, {}, {}, {})
    p.windows = [_window(i, w) for i, (_, w) in enumerate(windows, 1)]
    p.start = min((w.start for w in p.windows if w.start), default=taken)
    return p


# What _frames reads of a StackTraceNode, as the _Msg getter that would read it (the schema test checks them).
FRAME_FIELDS = {3: "str", 4: "str", 6: "int", 7: "str", 8: "doubles", 9: "ints"}  # class, method, line, desc


def _frames(p: Profile, thread: "_Msg") -> list[Frame]:
    """A thread's frames (its field 3), read straight off the wire as FRAME_FIELDS says, rather than through _Msg:
    they are most of a profile (a big one has hundreds of thousands). The last of a repeated field wins, as with
    _Msg. The names repeat, so each is decoded once."""
    texts: dict[memoryview, str] = {}
    classes: dict[str, str] = {}
    method_sources, line_sources = p.method_sources, p.line_sources
    unpack = struct.unpack
    out: list[Frame] = []
    try:
        for _, buf in thread.raw.get(3, ()):
            n, i = len(buf), 0
            cls_b = method_b = desc_b = None
            line = 0
            times: list[float] = []
            children: list[int] = []
            while i < n:
                key = buf[i]
                i += 1
                if key >= 0x80:
                    key, i = _varint(buf, i - 1)
                number, wire = key >> 3, key & 7
                if wire == 2:
                    size = buf[i]
                    i += 1
                    if size >= 0x80:
                        size, i = _varint(buf, i - 1)
                    end = i + size
                    if end > n:
                        raise ProfileError("truncated profile")
                    if number == 3:
                        cls_b = buf[i:end]
                    elif number == 4:
                        method_b = buf[i:end]
                    elif number == 7:
                        desc_b = buf[i:end]
                    elif number == 8:
                        times += unpack(f"<{size // 8}d", buf[i:end])
                    elif number == 9:
                        while i < end:
                            v = buf[i]
                            i += 1
                            if v >= 0x80:  # child indices take 2 or 3 bytes in a big profile: inline
                                v &= 0x7F
                                shift = 7
                                while True:
                                    b = buf[i]
                                    i += 1
                                    v |= (b & 0x7F) << shift
                                    if b < 0x80:
                                        break
                                    shift += 7
                                v = v - (1 << 64) if v >= 1 << 63 else v
                            children.append(v)
                    i = end
                elif wire == 0:
                    v = buf[i]
                    i += 1
                    if v >= 0x80:
                        v, i = _varint(buf, i - 1)
                        v = v - (1 << 64) if v >= 1 << 63 else v
                    if number == 6:
                        line = v
                    elif number == 9:
                        children.append(v)
                elif wire == 1:
                    if number == 8:
                        times.append(unpack("<d", buf[i : i + 8])[0])
                    i += 8
                elif wire == 5:
                    i += 4
                else:
                    raise ProfileError(f"not a spark profile (wire type {wire})")
            names = []
            for raw in (cls_b, method_b, desc_b):
                if raw is None:
                    names.append("")
                elif (text := texts.get(raw)) is None:
                    text = texts[raw] = bytes(raw).decode("utf-8", "replace")
                    names.append(text)
                else:
                    names.append(text)
            cls, method, desc = names
            source = ""
            if desc and method_sources:
                source = method_sources.get(f"{cls};{method};{desc}", "")
            if not source and line and line_sources:
                source = line_sources.get(f"{cls};{line}", "")
            if (shown := classes.get(cls)) is None:
                shown = classes[cls] = hidden_class(cls)
            out.append(Frame(shown, method, line, times, children, source))
    except (IndexError, struct.error) as e:
        raise ProfileError("truncated profile") from e
    return out


# --- loading -----------------------------------------------------------------------------------------


def code_of(source: str) -> str | None:
    """The upload code in a spark.lucko.me link (or a bare code), None for anything else."""
    m = _URL.search(source)
    if m:
        return m[1]
    return source if _CODE.match(source) and not Path(source).exists() else None


def kind_of(data: bytes) -> str:
    """ "heap", "sampler" or "health", from the data itself (a downloaded file does not say)."""
    root = _Msg(data)
    entries = root.raw.get(2)
    if not entries:
        # A health report taken while no profiler ran has no minutes; its metadata starts with the platform.
        meta = root.raw.get(1)
        if meta and meta[0][0] == 2 and (platform := _Msg(meta[0][1]).raw.get(2)) and platform[0][0] == 2:
            return "health"
        raise ProfileError("not a spark profile, heap summary or health report")
    if entries[0][0] != 2:
        raise ProfileError("not a spark profile, heap summary or health report")
    first = _Msg(entries[0][1])
    # A heap entry starts with numbers (size is field 3); a profile's thread has its frames as field 3;
    # a health report's minute is a map entry: its id, then the minute's statistics as field 2.
    if 3 in first.raw:
        return "heap" if first.raw[3][0][0] == 0 else "sampler"
    if 2 in first.raw:
        return "health" if first.raw[2][0][0] == 2 else "heap"
    return "sampler"


def parse_heap(data: bytes) -> Heap:
    root = _Msg(data)
    meta = root.msg(1)
    platform, stats = meta.msg(2), meta.msg(3)
    return Heap(
        platform=platform.str(2),
        platform_version=platform.str(3),
        minecraft=platform.str(4),
        spark_version=_version(platform),
        sparknh_data=platform.int(1000),
        pack=_pack(platform),
        heap_used=stats.msg(1).msg(1).int(1),
        heap_total=stats.msg(1).msg(1).int(2),
        heap_max=stats.msg(1).msg(1).int(4),
        gc=_gcs(stats, 2),
        players=stats.int(7),
        generated=meta.int(5),
        uptime_ms=stats.int(3),
        entries=_merged_entries(root.msgs(2)),
        metrics=_metrics(meta.msg(9)),
        world_objects=_world_objects(root.msg(1000)) if 1000 in root.raw else None,
    )


def _world_objects(m: "_Msg") -> WorldObjects:
    def counts(n: int) -> dict[str, int]:
        return {c.str(1): c.int(2) for c in m.msgs(n)}

    return WorldObjects(counts(1), counts(2), counts(3), counts(4))


_PRIMITIVES = {
    "B": "byte",
    "C": "char",
    "D": "double",
    "F": "float",
    "I": "int",
    "J": "long",
    "S": "short",
    "Z": "boolean",
}


_HIDDEN = re.compile(r"/0x[0-9a-fA-F]+")  # a hidden class's address (Foo$$Lambda/0x...): different every run


def hidden_class(name: str) -> str:
    """Foo$$Lambda/0x0000000090afa758 -> Foo$$Lambda, so the same lambda matches across runs."""
    return _HIDDEN.sub("", name)


def _class_name(name: str) -> str:
    """Class names as spark sends them, with JVM descriptors ([B, [Lfoo.Bar;) made readable."""
    name = hidden_class(name)
    dims = len(name) - len(name.lstrip("["))
    if not dims:
        return name
    base = name[dims:]
    base = base[1:-1] if base.startswith("L") and base.endswith(";") else _PRIMITIVES.get(base, base)
    return base.replace("/", ".") + "[]" * dims


def _merged_entries(rows: list["_Msg"]) -> list[HeapEntry]:
    """One entry per class name: hidden classes of one lambda, told apart only by address, add up."""
    out: dict[str, HeapEntry] = {}
    for e in rows:
        cls = _class_name(e.str(4))
        if cls in out:
            out[cls].instances += e.int(2)
            out[cls].size += e.int(3)
        else:
            out[cls] = HeapEntry(cls, e.int(2), e.int(3))
    return list(out.values())


_GZIP = bytes((0x1F, 0x8B))  # how a gzip file starts


def unpack(data: bytes) -> bytes:
    """A saved upload as spark wrote it: saved ones are gzipped (as the server sends them), older ones are not."""
    if data[:2] != _GZIP:
        return data
    try:
        return gzip.decompress(data)
    except (OSError, EOFError) as e:
        raise ProfileError(f"the file is damaged (cut short?): {e}") from e


def parse_upload(data: bytes) -> "Profile | Heap":
    data = unpack(data)
    kind = kind_of(data)
    was_on = gc.isenabled()
    gc.disable()  # parsing makes a lot of small objects and no cycles: collecting while it runs costs a third more
    try:
        if kind == "heap":
            return parse_heap(data)
        return parse_health(data) if kind == "health" else readable(parse(data))
    finally:
        if was_on:
            gc.enable()


_EXTENSIONS = {"sampler": ".sparkprofile", "heap": ".sparkheap", "health": ".sparkhealth"}


@dataclass(frozen=True)
class Saved:
    """A downloaded profile or heap summary in the cache, for the lists of saved ones."""

    path: Path
    kind: str  # "profile", "heap summary" or "health report"
    recorded: int  # epoch ms; 0 when the file does not say
    length_ms: int  # how long the profile ran; 0 for a heap summary
    downloaded: float  # epoch s


@cache
def _saved(path: Path, mtime: float) -> Saved:
    kinds = {_EXTENSIONS["heap"]: "heap summary", _EXTENSIONS["health"]: "health report"}
    kind = kinds.get(path.suffix, "profile")
    recorded = length = 0
    try:
        meta = _Msg(unpack(path.read_bytes())).msg(1)  # only the top level is decoded: cheap even for big profiles
        if kind == "profile":
            recorded, length = meta.int(2), max(0, meta.int(11) - meta.int(2))
        else:
            recorded = meta.int(5)
    except (OSError, ProfileError, IndexError, ValueError):
        pass
    return Saved(path, kind, recorded, length, mtime)


def saved_info(path: Path) -> Saved:
    """What a saved file is and when it was recorded and downloaded (remembered until the file changes)."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return _saved(path, mtime)


# Reading the text reports back: which method or minute a line is about, for the UIs' drill-down.
_LEAD = re.compile(r"^\s*[\d.]+%\s+(?:\d+h\d\dm|\d+m\d\ds|[\d.]+s|[\d.]+ [KMG]iB|\d+ B)?\s*")  # span or bytes
_OWN = re.compile(r"\s+\(own [\d.]+%\)$")
_WINDOW_ROW = re.compile(r"^(\d+)\s+(?:\d+h\d\dm|\d+m\d\ds|[\d.]+s|\?)\s+\d+\s")
_SLOW_TICK_ROW = re.compile(r"^\s*\d+ ms  at \S+ \(minute (\d+)\)")
_METHOD = re.compile(r"^[\w$.<>/-]+$")
_TAG = re.compile(r"^\[[^\]]*\]\s*")  # [Mod] in front of a frame
RECENT_SAVED = 20  # saved profiles listed


def method_on_line(line: str) -> str | None:
    """The method (or package) a report line is about: the last frame of a call path, or the listed name."""
    if not _LEAD.match(line):
        return None
    rest = _OWN.sub("", _LEAD.sub("", line, count=1)).strip()
    last = _TAG.sub("", rest.rpartition(" > ")[2].strip().removeprefix("< "))
    return last if _METHOD.match(last) else None


def window_on_line(line: str) -> int | None:
    """The minute a report line is about: a row of the worst minutes, or a slow tick with its minute."""
    m = _WINDOW_ROW.match(line) or _SLOW_TICK_ROW.match(line)
    return int(m[1]) if m else None


def when_text(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s).strftime("%Y-%m-%d %H:%M")


def saved_profiles() -> list[Path]:
    try:
        folder = cache_dir() / "spark"
        files = [file for ext in _EXTENSIONS.values() for file in folder.glob(f"*{ext}")]
    except OSError:
        return []
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[:RECENT_SAVED]


def load(source: str, refresh: bool = False) -> "tuple[Profile | Heap, str]":
    """A profile or heap summary from a spark.lucko.me link, its code, or a downloaded file, and a short name."""
    code = code_of(source)
    if code is None:
        path = Path(source).expanduser()
        try:
            return parse_upload(path.read_bytes()), path.stem
        except OSError as e:
            raise ProfileError(f"cannot read {path}: {e.strerror or e}") from e
    folder = cache_dir() / "spark"
    if not refresh:
        for ext in _EXTENSIONS.values():
            if (folder / f"{code}{ext}").is_file():
                return parse_upload((folder / f"{code}{ext}").read_bytes()), code
    data = _download(code)
    upload = parse_upload(data)  # only keep what parses
    kind = "heap" if isinstance(upload, Heap) else "health" if upload.health else "sampler"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        packed = data if data[:2] == _GZIP else gzip.compress(data, 6)  # a tenth of the size
        (folder / f"{code}{_EXTENSIONS[kind]}").write_bytes(packed)
    except OSError:
        pass
    return upload, code


def load_profile(source: str, refresh: bool = False) -> tuple[Profile, str]:
    upload, name = load(source, refresh)
    if not isinstance(upload, Profile):
        raise ProfileError(f"{name} is a heap summary: it has no call tree (summary and compare read it)")
    if upload.health:
        raise ProfileError(f"{name} is a health report: it has no call tree (summary reads it)")
    return upload, name


def load_heap(source: str, refresh: bool = False) -> tuple[Heap, str]:
    upload, name = load(source, refresh)
    if not isinstance(upload, Heap):
        what = "a health report" if upload.health else "a CPU profile"
        raise ProfileError(f"{name} is {what}, not a heap summary (/spark heapsummary)")
    return upload, name


@cache
def mcp_names(minecraft: str) -> dict[str, str]:
    """func_ name -> readable name from the MCP mappings, downloaded once. Empty when not available.

    1.7.10's own names first; the ones it left unnamed from later versions, when those can be had.
    """
    return _mcp_merged() if minecraft == "1.7.10" else {}


def _mcp_merged() -> dict[str, str]:
    """A name from a later version keeps its func_ id (updateBlocks/func_147456_g): the 1.7.10 code a developer
    reads has the func_ name, so the readable one alone could not be found there."""
    names = _mcp_methods(MCP_URL)
    if names:
        for url in MCP_LATER_URLS:
            for srg, name in _mcp_methods(url).items():
                names.setdefault(srg, f"{name}/{srg}")
    return names


def _mcp_methods(url: str) -> dict[str, str]:
    """The methods.csv of one MCP mappings zip, downloaded into the cache folder once."""
    path = cache_dir() / "mcp" / url.rpartition("/")[2]
    if not path.is_file():
        req = urllib.request.Request(url, headers={"User-Agent": app_name()})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except (urllib.error.URLError, OSError):
            return {}
    try:
        with zipfile.ZipFile(path) as z:
            rows = csv.reader(z.read("methods.csv").decode("utf-8", "replace").splitlines())
            next(rows, None)  # searge,name,side,desc
            return {row[0]: row[1] for row in rows if len(row) > 1 and row[1]}
    except (OSError, KeyError, zipfile.BadZipFile):
        return {}


def readable(p: Profile) -> Profile:
    """Rename func_ methods to their MCP names, when the mappings can be had. A mixin's suffix stays:
    func_78471_a$surround (Angelica wraps the method) becomes renderWorld$surround. Chunk load causes too."""
    frames = [f for t in p.threads + p.tick_threads for f in t.frames if f.method.startswith("func_")]
    churn = p.chunk_loads.chunks if p.chunk_loads else []
    if not frames and not any("func_" in cause for c in churn for cause, _ in c.causes + c.unload_causes):
        return p
    names = mcp_names(p.minecraft)

    def rename(method: str) -> str:
        srg, dollar, rest = method.partition("$")
        return names[srg] + dollar + rest if srg in names else method

    for f in frames:
        f.method = rename(f.method)
        f.key = f"{f.cls}.{f.method}"
    for c in churn:
        c.causes = [(_renamed_cause(cause, rename), n) for cause, n in c.causes]
        c.unload_causes = [(_renamed_cause(cause, rename), n) for cause, n in c.unload_causes]
    if frames:
        p.names = "mcp" if names else "raw"
    p.views.clear()  # what they worked out has the old names
    return p


def _renamed_cause(cause: str, rename: Callable[[str], str]) -> str:
    cls, dot, method = cause.rpartition(".")
    return f"{cls}{dot}{rename(method)}" if dot and not cause.startswith("(") else cause


def _download(code: str) -> bytes:
    """The upload, gzipped when the server sends it so (it stores them so: a tenth of the size)."""
    headers = {"User-Agent": app_name(), "Accept-Encoding": "gzip"}
    req = urllib.request.Request(DATA_URL.format(code=code), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            kind = resp.headers.get("Content-Type", "")
            data = resp.read()
    except urllib.error.HTTPError as e:
        raise ProfileError(f"{code}: {'not found (expired?)' if e.code == 404 else f'HTTP {e.code}'}") from e
    except (urllib.error.URLError, OSError) as e:
        raise ProfileError(f"{code}: download failed: {e}") from e
    if not any(word in kind for word in _EXTENSIONS):
        raise ProfileError(f"{code} is not a profile, heap summary or health report ({kind or 'unknown type'})")
    return data


# --- analysis ------------------------------------------------------------------------------------------

# Frames that belong to the JVM, Minecraft or Forge rather than to a mod.
_BUILTIN = (
    ("java.", "java"),
    ("javax.", "java"),
    ("jdk.", "java"),
    ("sun.", "java"),
    ("com.sun.", "java"),
    ("net.minecraftforge.", "forge"),
    ("cpw.mods.fml.", "forge"),
    ("net.minecraft.", "minecraft"),
    ("io.netty.", "netty"),
    ("it.unimi.dsi.", "fastutil"),
    ("com.google.", "guava/gson"),
    ("org.lwjgl.", "lwjgl"),
    ("org.lwjglx.", "lwjgl"),
    ("org.objectweb.asm.", "asm"),
    ("org.apache.", "apache"),
    ("scala.", "scala"),
    ("akka.", "akka"),
    ("com.koloboke.", "koloboke"),
    ("gnu.trove.", "trove"),
    ("com.gtnewhorizons.retrofuturabootstrap.", "launcher"),  # RFB: starts the game, does no work of its own
    # Bukkit on Forge servers (Thermos, Crucible): part of the server, like Forge, not mods.
    ("thermos.", "thermos"),
    ("io.github.crucible.", "crucible"),
    ("org.bukkit.", "bukkit"),
    ("org.spigotmc.", "bukkit"),
    ("net.md_5.", "bukkit"),
    ("native", "native code"),
)
# Libraries: code that only does what its caller asked, so its time counts for that caller in the per-mod totals.
_CHARGED = {
    "java", "netty", "fastutil", "guava/gson", "lwjgl", "asm", "apache", "scala", "akka", "koloboke", "trove",
    "native code",
}  # fmt: skip
HYBRID = {"thermos", "crucible", "bukkit"}
NOT_MODS = _CHARGED | HYBRID | {"forge", "minecraft", "launcher", "waiting (headroom)"}
_TLDS = {"com", "net", "org", "io", "me", "de", "dev", "gg", "fr", "it", "ru", "cn", "xyz", "info", "club", "uk"}


@cache
def mod_packages() -> dict[str, str]:
    """Package prefix -> mod, generated from the pack's jars by scripts/gen_mod_packages.py."""
    text = resources.files(__package__).joinpath("mod_packages.toml").read_text(encoding="utf-8")
    return tomllib.loads(text)


def _table_mod(cls: str) -> str:
    """The mod the shipped table gives a class, "" when it has none."""
    parts, table = cls.split(".")[:-1] or [cls], mod_packages()
    return next((mod for end in range(len(parts), 0, -1) if (mod := table.get(".".join(parts[:end])))), "")


def is_native(cls: str) -> bool:
    """A frame of the JVM or the OS (async-profiler reports those), not a Java class."""
    return cls.startswith(("native", "/")) or ".so" in cls


def package_of(cls: str, sources: dict[str, str] | None = None) -> str:
    """Who a class belongs to: the mod spark reports, the pack's table, else "<package> (package)"."""
    if sources and cls in sources:
        return sources[cls]
    for prefix, name in _BUILTIN:
        if cls.startswith(prefix):
            return name
    if is_native(cls):
        return "native code"
    if mod := _table_mod(cls):
        return mod
    parts = cls.split(".")[:-1] or [cls]
    if parts[0] in _TLDS or (len(parts) > 1 and parts[1] == "mods"):
        guess = ".".join(parts[:3])
    else:
        guess = ".".join(parts[:2]) if parts[0] == "mods" else parts[0]
    return f"{guess} (package)"


class View:
    """One thread of a profile, weighted by all time windows or only some. What it works out is kept: get one with
    View.of to share that with the other reports on the same thread and minutes."""

    KEPT = 4  # views kept per profile: each holds a few lists as long as the thread's frames

    @classmethod
    def of(cls, profile: "Profile", thread: str | None = None, windows: Iterable[int] | None = None) -> "View":
        picked = pick_thread(profile, thread)
        key = (id(picked), tuple(windows) if windows is not None else None)  # threads can share a name
        view = profile.views.pop(key, None) or cls(profile, picked, windows)
        profile.views[key] = view  # the most recent last
        while len(profile.views) > cls.KEPT:
            profile.views.pop(next(iter(profile.views)))
        return view

    def __init__(self, profile: Profile, thread: Thread, windows: Iterable[int] | None = None) -> None:
        self.profile, self.thread = profile, thread
        index = None
        if windows is not None:
            wanted = set(windows)
            index = [i for i, w in enumerate(profile.windows) if w.id in wanted]

        def weight(times: list[float]) -> float:
            if index is None:
                return sum(times)
            return sum(times[i] for i in index if i < len(times))

        self.total = [weight(f.times) for f in thread.frames]
        roots = sum(self.total[i] for i in thread.roots)
        self.whole = weight(thread.times) if thread.times else roots
        self.whole = self.whole or roots or 1.0
        total = self.total
        self.parent = [-1] * len(thread.frames)
        self.owns = [0.0] * len(thread.frames)  # per frame, the time not in its children
        for i, f in enumerate(thread.frames):
            mine = total[i]
            for c in f.children:
                self.parent[c] = i
                mine -= total[c]
            self.owns[i] = mine if mine > 0 else 0.0
        self._kinds: list[str | None] | None = None
        self.memo: dict = {}  # what reports work out from the view, once (see _remembered)
        self._owners: list[str] | None = None
        self._waits: list[tuple[str, str]] | None = None
        self._labels: dict[str, str] | None = None
        self._merged = {f.key: f.source for f in thread.frames if f.source}

    def mod(self, key: str) -> str:
        """Who a Class.method belongs to: the mod whose mixin merged it, else the class's owner."""
        return self._merged.get(key) or package_of(key.rpartition(".")[0], self.profile.class_sources)

    def own(self, i: int) -> float:
        return self.owns[i]

    def kinds(self) -> list[str | None]:
        """Per frame, the kind of work (TICK_PARTS) it starts, if it starts one."""
        if self._kinds is None:
            by_key: dict[str, str | None] = {}  # what a frame starts depends on its Class.method only
            out: list[str | None] = []
            for f in self.thread.frames:
                if (kind := by_key.get(f.key, "")) == "":
                    kind = by_key[f.key] = next((name for name, wanted in TICK_PARTS if wanted(f)), None)
                out.append(kind)
            self._kinds = out
        return self._kinds

    def _remembered(self, name: str, work: Callable[[], dict]) -> dict:
        """work's dict, worked out once; a copy each time, so a caller can't change what the next one gets."""
        if name not in self.memo:
            self.memo[name] = work()
        found = self.memo[name]
        return defaultdict(found.default_factory, found) if isinstance(found, defaultdict) else dict(found)

    def own_by_method(self) -> dict[str, float]:
        """Own time per method; waiting and native frames under the labels own_label gives them."""
        return self._remembered("own_by_method", self._own_by_method)

    def _own_by_method(self) -> dict[str, float]:
        out: dict[str, float] = defaultdict(float)
        labels: dict[str, str] = {}
        waits = self.waits()
        for i, f in enumerate(self.thread.frames):
            own = self.own(i)
            if not own:
                continue
            label = self.own_label(i)
            out[label] += own
            if label != f.key:
                kind, who = waits[i]
                labels[label] = who if kind else self._java_above(i) or f.key
        self._labels = labels
        return out

    def owners(self) -> list[str]:
        """Per frame, who its time counts for. Native, JVM and library code does what it was asked: it counts for
        the nearest mod up the stack, else the nearest game code (a backup's disk writes go through Minecraft's
        region files, but the backup mod asked for them)."""
        if self._owners is None:
            frames, sources = self.thread.frames, self.profile.class_sources
            packages: dict[str, str] = {}  # class -> owner: classes repeat a lot
            out = [""] * len(frames)
            # (frame, nearest mod above, nearest game code above)
            stack: list[tuple[int, str | None, str | None]] = [(r, None, None) for r in self.thread.roots]
            while stack:
                i, mod_above, game_above = stack.pop()
                cls = frames[i].cls
                if (package := packages.get(cls)) is None:
                    package = packages[cls] = package_of(cls, sources)
                label = frames[i].source or package
                if label in _CHARGED or frames[i].key == SMALLER_CALLS:  # a tick tree's cut calls: the caller's
                    out[i] = mod_above or game_above or label
                else:
                    out[i] = label
                    if label in NOT_MODS:
                        game_above = label
                    else:
                        mod_above = label
                stack += [(c, mod_above, game_above) for c in frames[i].children]
            self._owners = out
        return self._owners

    def own_by_package(self) -> dict[str, float]:
        """Own time per mod; the main thread's wait for the next tick (or frame) is no one's work: a row of its own."""
        return self._remembered("own_by_package", self._own_by_package)

    def _own_by_package(self) -> dict[str, float]:
        out: dict[str, float] = defaultdict(float)
        waits = self.waits()
        for i, owner in enumerate(self.owners()):
            out[IDLE if waits[i][0] == "idle" else owner] += self.own(i)
        return out

    def waits(self) -> list[tuple[str, str]]:
        """Per frame, the wait it is part of: ("idle", the sleeping frame) for the main thread's wait for the next
        tick or frame (any thread's sleep when it is not the main one), ("wait", who waits) for blocking on another
        thread or a sleep inside work, ("", "") for none. Same rule as TICK_PARTS: a sleep inside work is that work."""
        if self._waits is None:
            frames, kinds = self.thread.frames, self.kinds()
            out = [("", "")] * len(frames)
            stack: list[tuple[int, str | None, tuple[str, str]]] = [(r, None, ("", "")) for r in self.thread.roots]
            while stack:
                i, label, wait = stack.pop()
                f = frames[i]
                found = kinds[i]
                if found and (found != IDLE or label is None):
                    label = found
                if not wait[0]:
                    if found == IDLE and label == IDLE:
                        wait = ("idle", f.key)
                    elif found == IDLE or f.key.startswith(_BLOCKING):
                        wait = ("wait", self._waiter(i))
                out[i] = wait
                stack += [(c, label, wait) for c in f.children]
            self._waits = out
        return self._waits

    def _waiter(self, i: int) -> str:
        """Who is waiting: the nearest caller that is not Java's own (or the OS's) code."""
        frames = self.thread.frames
        while i >= 0:
            cls = frames[i].cls
            if not is_native(cls) and not cls.startswith(_JDK):
                return frames[i].key
            i = self.parent[i]
        return ""

    def _java_above(self, i: int) -> str:
        frames = self.thread.frames
        while i >= 0 and is_native(frames[i].cls):
            i = self.parent[i]
        return frames[i].key if i >= 0 else ""

    def own_label(self, i: int) -> str:
        """What a frame's own time is listed as: its method, or what it waits for, or a native frame with the Java
        method it serves (async-profiler puts the time on the OS call at the bottom)."""
        kind, who = self.waits()[i]
        main = self.thread.name.lower() in ("server thread", "client thread")
        if kind == "idle":
            if not main:
                return SLEEPING
            return WAITING_FRAME if self.profile.client else WAITING_TICK
        if kind == "wait":
            sleeping = self.thread.frames[i].key.startswith("java.lang.Thread.sleep") or any(
                self.thread.frames[j].key.startswith("java.lang.Thread.sleep") for j in self._chain(i)
            )
            what = "sleeping in" if sleeping else "waiting for another thread in"
            return f"{what} {short_name(who)}" if who else what.rpartition(" in")[0]
        f = self.thread.frames[i]
        if f.key == SMALLER_CALLS:  # a tick tree's cut calls, by caller
            up = self.parent[i]
            return f"{SMALLER_CALLS} in {short_name(self.thread.frames[up].key)}" if up >= 0 else f.key
        if is_native(f.cls):
            java = self._java_above(i)
            return f"{short_name(f.key)} in {short_name(java)}" if java else f.key
        return f.key

    def _chain(self, i: int) -> list[int]:
        out = []
        while i >= 0:
            out.append(i)
            i = self.parent[i]
        return out

    def drill_key(self, label: str) -> str:
        """The method to look into for an own-time row: the row's own, or the one waiting, or the Java caller."""
        if self._labels is None:
            self.own_by_method()
        return self._labels.get(label, label)

    def total_by_method(self) -> dict[str, float]:
        """Time spent in each method including what it called; recursion is counted once."""
        return self._remembered("total_by_method", self._total_by_method)

    def _total_by_method(self) -> dict[str, float]:
        out: dict[str, float] = defaultdict(float)
        frames, total = self.thread.frames, self.total
        on_path: dict[str, int] = defaultdict(int)  # how many times each method is on the way down here
        stack = [~r for r in self.thread.roots]  # ~i: going into frame i; i: leaving it
        while stack:
            i = stack.pop()
            if i >= 0:
                on_path[frames[i].key] -= 1
                continue
            i = ~i
            key = frames[i].key
            if not on_path[key]:
                out[key] += total[i]
            on_path[key] += 1
            stack.append(i)
            stack += [~c for c in frames[i].children]
        return out

    def matches(self, needle: str) -> list[int]:
        """Outermost frames whose Class.method contains needle (any case)."""
        needle = needle.lower()
        found, frames = [], self.thread.frames
        stack = list(self.thread.roots)
        while stack:
            i = stack.pop()
            if needle in frames[i].key.lower():
                found.append(i)
            else:
                stack += frames[i].children
        return found


@dataclass(slots=True)  # a big profile makes hundreds of thousands
class Merged:
    """Call tree with identical frames under the same parent merged."""

    key: str
    total: float = 0.0
    children: dict[str, "Merged"] = field(default_factory=dict)
    recursion: int = 0  # how many calls deep this method called itself again, folded into it (fold_recursion)

    def child(self, key: str) -> "Merged":
        if key not in self.children:
            self.children[key] = Merged(key)
        return self.children[key]


FOLD_RECURSION = 11  # a method that calls itself this many calls deep somewhere is folded; shallower ones stay


def _recursive_keys(top: Merged) -> set[str]:
    """The methods that call themselves FOLD_RECURSION calls deep or more on some path."""
    found: set[str] = set()
    on_path: dict[str, int] = {}

    def walk(node: Merged) -> None:
        for c in node.children.values():
            n = on_path.get(c.key, 0)
            if n >= FOLD_RECURSION:
                found.add(c.key)
            on_path[c.key] = n + 1
            walk(c)
            on_path[c.key] = n

    walk(top)
    return found


def fold_recursion(top: Merged) -> Merged:
    """The tree with a deep recursion as one row instead of hundreds: a call back into a method above it (directly
    or through others) is folded into that method. Time stays counted once: what the inner call takes leaves the
    frames between and goes to the outer method, whose children are the inner's."""
    folded = _recursive_keys(top)
    if not folded:
        return top
    out = Merged(top.key, top.total)
    path: list[Merged] = [out]
    deep: list[int] = [0]  # per node on path: how many inner calls of it are folded on the way down here
    where: dict[str, int] = {}  # a folded method on the path -> its index there

    def walk(node: Merged) -> None:
        for c in node.children.values():
            j = where.get(c.key) if c.key in folded else None
            if j is None:
                f = path[-1].child(c.key)
                f.total += c.total
                if c.key in folded:
                    where[c.key] = len(path)
                path.append(f)
                deep.append(0)
                walk(c)
                if c.key in folded:
                    del where[c.key]
                path.pop()
                deep.pop()
                continue
            for between in path[j + 1 :]:
                between.total -= c.total
            cut, cut_deep = path[j + 1 :], deep[j + 1 :]
            del path[j + 1 :], deep[j + 1 :]
            for f in cut:
                where.pop(f.key, None)
            deep[j] += 1
            path[j].recursion = max(path[j].recursion, deep[j])
            walk(c)
            deep[j] -= 1
            for f in cut:
                if f.key in folded:
                    where[f.key] = len(path)
                path.append(f)
            deep.extend(cut_deep)

    walk(top)
    return out


def recursion_note(node: Merged) -> str:
    return f" (recursion folded: calls itself {node.recursion} deep)" if node.recursion else ""


def callees(view: View, starts: list[int], fold: bool = True) -> Merged:
    """What the frames at starts call, merged; kept on the view (don't change the tree)."""
    key = ("callees", tuple(starts), fold)
    if key not in view.memo:
        view.memo[key] = _callees(view, starts, fold)
    return view.memo[key]


def _callees(view: View, starts: list[int], fold: bool) -> Merged:
    frames = view.thread.frames
    top = Merged("")

    def add(node: Merged, i: int) -> None:
        node.total += view.total[i]
        for c in frames[i].children:
            if view.total[c] > 0:
                add(node.child(frames[c].key), c)

    for i in starts:
        add(top.child(frames[i].key), i)
    top.total = sum(n.total for n in top.children.values())
    return fold_recursion(top) if fold else top


def callers(view: View, starts: list[int], fold: bool = True) -> Merged:
    """Who calls the frames at starts, merged; kept on the view (don't change the tree)."""
    key = ("callers", tuple(starts), fold)
    if key not in view.memo:
        view.memo[key] = _callers(view, starts, fold)
    return view.memo[key]


def _callers(view: View, starts: list[int], fold: bool) -> Merged:
    frames = view.thread.frames
    top = Merged("")
    for i in starts:
        weight = view.total[i]
        node = top.child(frames[i].key)
        node.total += weight
        p = view.parent[i]
        while p >= 0:
            node = node.child(frames[p].key)
            node.total += weight
            p = view.parent[p]
    top.total = sum(n.total for n in top.children.values())
    return fold_recursion(top) if fold else top


# --- report --------------------------------------------------------------------------------------------


def _pct(part: float, whole: float) -> str:
    return f"{100 * part / whole:5.1f}%" if whole else "    -"


GIB = 2**30


def bytes_text(n: float) -> str:
    """Binary units, named as such: -Xmx20G is 20 GiB."""
    if abs(n) >= GIB:
        return f"{n / GIB:.1f} GiB"
    if abs(n) >= 2**20:
        return f"{n / 2**20:.0f} MiB"
    return f"{n / 2**10:.0f} KiB" if abs(n) >= 2**10 else f"{n:.0f} B"


def span_text(ms: float) -> str:
    s = int(ms / 1000)
    if s >= 3600:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{ms / 1000:.1f}s"


def ms_text(ms: float) -> str:
    return f"{ms / 1000:.1f} s" if ms >= 1000 else f"{ms:.0f} ms"


def _gc_text(gcs: dict[str, Gc]) -> str:
    return ", ".join(f"{n} {g.collections}x avg {ms_text(g.avg_ms)}" for n, g in gcs.items() if g.collections)


def amount(profile: Profile, value: float) -> str:
    return bytes_text(value) if profile.allocation else span_text(value)


def sampling_text(p: Profile) -> str:
    """ "every 4 ms with async-profiler" and the like."""
    what = {"allocation": "allocations", "lock": "lock waits"}.get(p.mode, f"every {p.interval_us / 1000:g} ms")
    return what + {"async": " with async-profiler", "java": " with spark's Java sampler"}.get(p.engine, "")


def short_name(key: str) -> str:
    """Class.method without the package, to keep trees narrow."""
    cls, _, method = key.rpartition(".")
    if is_native(cls):  # library path and symbol
        return key.rpartition("/")[2].removeprefix("native.")
    return f"{cls.rpartition('.')[2]}.{method}" if cls else key


def header(p: Profile, name: str) -> list[str]:
    when = datetime.fromtimestamp(p.start / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC") if p.start else "?"
    mc = f", Minecraft {p.minecraft}" if p.minecraft else ""
    hybrid = hybrid_server(p)
    on = f" with {hybrid} (Bukkit on Forge)" if hybrid else ""
    kind = "health report" if p.health else "profile"
    spark_version = f", spark {spark_text(p)}" if spark_text(p) else ""
    pack = f", GTNH {p.pack}" if p.pack else ""
    lines = [f"# spark {kind} {name}: {p.platform} {p.platform_version}{on}{pack}{mc}{spark_version}"]
    lines += newer_data_note(p)
    if p.health:
        taken = datetime.fromtimestamp(p.end / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC") if p.end else "?"
        lines.append(f"Taken {taken}: statistics and the last hour's metrics, no call tree")
    else:
        names = {
            "mcp": "; method names from MCP (name/func_...: a name from a later MCP version, func_... in 1.7.10 code)",
            "raw": "; func_ names left as is (MCP mappings unavailable)",
        }
        recorded = f"Recorded {when} for {span_text(p.duration_ms)}"
        lines.append(f"{recorded}, sampling {sampling_text(p)}{names.get(p.names, '')}")
    if p.lock:
        lines.append(
            "Mode: lock waits. Times are how long threads waited to get a lock (synchronized, ReentrantLock),"
            " not CPU time: the methods are where they waited"
        )
    if p.ticked:
        lines.append(
            f"Mode: only ticks over {p.tick_threshold_ms:g} ms were kept ({p.included_ticks} of {p.ticks} ticks)."
            " Percentages describe those slow ticks, not normal play."
        )
    elif p.ticks:
        lines.append(f"Mode: every tick kept ({p.ticks} ticks)")
    if p.comment:
        lines.append(f"Comment: {p.comment}")
    m = p.mspt
    if any(p.tps) or any(m.values()):
        side = "Client" if p.client else "Server"
        server = (
            f"{side}: TPS {p.tps[0]:.1f} / {p.tps[1]:.1f} / {p.tps[2]:.1f} (1, 5, 15 min);"
            f" tick ms median {m['median']:.1f}, p95 {m['p95']:.1f}, max {m['max']:.0f} (last min)"
        )
        five = p.mspt_5m
        if five.get("median"):
            server += f", {five['median']:.1f} / {five['p95']:.1f} / {five['max']:.0f} (last 5 min)"
        server += f"; players {p.players}"
        if p.ping:
            server += f", median ping {p.ping:.0f} ms"
        if p.entities:
            server += f"; entities {p.entities}"
        if p.uptime_ms:
            server += f"; up {span_text(p.uptime_ms)}"
            if p.jvm_uptime_ms > p.uptime_ms + 1000:
                server += f" (Java {span_text(p.jvm_uptime_ms)}, loading included)"
        if p.online_mode == "offline":
            server += "; offline mode"
        lines.append(server)
    memory = []
    if p.heap_total:
        heap = f"heap {bytes_text(p.heap_used)} used, {bytes_text(p.heap_total)} allocated"
        memory.append(heap + (f", {bytes_text(p.heap_max)} max" if p.heap_max else ""))
    if p.old_gen_live:
        memory.append(f"old gen after the last GC {bytes_text(p.old_gen_live)}")
    if p.non_heap:
        memory.append(f"non-heap {bytes_text(p.non_heap)}")
    if p.allocation_rate:
        memory.append(f"allocating {bytes_text(p.allocation_rate)}/s (last min)")
    if _gc_text(p.gc):
        memory.append(f"GC during the profile {_gc_text(p.gc)}")
    if _gc_text(p.gc_since_start):
        memory.append(f"GC since start {_gc_text(p.gc_since_start)}")
    if memory:
        lines.append(f"Memory: {'; '.join(memory)}")
    machine = []
    if p.cpu_threads:
        use = (
            f"CPU use {100 * p.cpu_process[0]:.0f}% by the game, {100 * p.cpu_system[0]:.0f}% overall"
            if cpu_reported(p)
            else "CPU use not reported"
        )
        machine.append(f"{p.cpu_model or 'CPU'} ({p.cpu_threads} threads), {use}")
    if p.ram_total:
        machine.append(f"RAM {bytes_text(p.ram_used)} of {bytes_text(p.ram_total)}")
    if p.swap_used:
        machine.append(f"swap {bytes_text(p.swap_used)} of {bytes_text(p.swap_total)} in use")
    if p.disk_total:
        machine.append(f"disk {bytes_text(p.disk_used)} of {bytes_text(p.disk_total)}")
    java = f"Java {p.java}" + (f" ({p.jvm})" if p.jvm else "") if p.java else ""
    machine += [x for x in (p.os, java) if x]
    if machine:
        lines.append(f"Machine: {'; '.join(machine)}")
    if p.vm_args:
        args = p.vm_args.split()
        kept = [a for a in args if not a.startswith(("--add-opens", "--add-exports"))]
        dropped = f" (+{len(args) - len(kept)} --add-opens/--add-exports)" if len(kept) < len(args) else ""
        lines.append(f"JVM args: {' '.join(kept)}{dropped}")
    if p.mods:
        key = key_mods(p)
        lines.append(f"Mods reported: {len(p.mods)}" + (f"; {', '.join(key)}" if key else ""))
    return lines


# Mods whose versions tell which GTNH build a profile comes from: mod id -> name shown.
KEY_MODS = {
    "dreamcraft": "NH Coremod",
    "gregtech": "GregTech",
    "gtnhlib": "GTNH Lib",
    "hodgepodge": "Hodgepodge",
    "angelica": "Angelica",
    "lwjgl3ify": "lwjgl3ify",
}


_HYBRIDS = (("thermos.", "Thermos"), ("io.github.crucible.", "Crucible"), ("org.bukkit.craftbukkit.", "Bukkit"))


def hybrid_server(p: Profile) -> str:
    """Thermos, Crucible or another Bukkit on Forge server, told by its classes; "" for plain Forge."""
    classes = {f.cls for t in p.threads for f in t.frames}
    return next((name for prefix, name in _HYBRIDS if any(c.startswith(prefix) for c in classes)), "")


def key_mods(p: Profile) -> list[str]:
    """ "GregTech 5.09.55.36" and the like, for the mods of KEY_MODS the profile reports."""
    by_id = {name.lower(): version for name, version in p.mods.items()}
    return [f"{shown} {by_id[mod]}" for mod, shown in KEY_MODS.items() if by_id.get(mod)]


def cpu_reported(p: Profile) -> bool:
    """Some systems (Android, containers) report no CPU use: zeros there mean unknown, not idle."""
    return any(p.cpu_process) or any(p.cpu_system)


def timeline(p: Profile, worst: int = 5) -> list[str]:
    windows = [w for w in p.windows if w.ticks]
    if len(windows) < 2:
        return []
    shown = sorted(windows, key=lambda w: -w.mspt_max)[:worst]
    lines = [f"\n## Worst minutes ({len(shown)} of {len(windows)}, by slowest tick; the id works with --window)"]
    columns = [("players", "players"), ("entities", "entities"), ("tile_entities", "tiles"), ("chunks", "chunks")]
    columns = [(attr, title) for attr, title in columns if any(getattr(w, attr) >= 0 for w in shown)]
    width = max(2, *(len(str(w.id)) for w in shown))
    head = f"{'id':<{width}}  {'at':>6}  {'ticks':>5}  {'TPS':>4}  {'median ms':>9}  {'max ms':>6}  {'CPU':>4}"
    lines.append(head + "".join(f"  {title:>8}" for _, title in columns))
    for w in shown:
        at = span_text(w.start - p.start) if w.start and p.start else "?"
        row = f"{w.id:<{width}}  {at:>6}  {w.ticks:5}  {w.tps:4.1f}  {w.mspt_median:9.1f}  {w.mspt_max:6.0f}"
        row += f"  {100 * w.cpu_process:3.0f}%"
        counts = (getattr(w, attr) for attr, _ in columns)
        lines.append(row + "".join(f"  {str(n) if n >= 0 else '?':>8}" for n in counts))
    return lines


def point_time(t: int, start: int, end: int, what: str) -> str:
    """When a metric point was taken: into the profile, or how long before it (or before the report)."""
    if start and t >= start:
        return f"at {span_text(t - start)}"
    return f"{span_text((start or end) - t)} before {what}"


def heap_growth(metrics: dict[str, Series]) -> tuple[float, float, int] | None:
    """The heap's low point (right after a GC) in the first and the last 10 minutes, and the minutes between."""
    heap = metrics.get("heap used")
    if not heap or heap.times[-1] - heap.times[0] < 25 * 60_000:
        return None
    first = [v for t, v in zip(heap.times, heap.values, strict=True) if t < heap.times[0] + 10 * 60_000]
    last = [v for t, v in zip(heap.times, heap.values, strict=True) if t > heap.times[-1] - 10 * 60_000]
    return min(first), min(last), (heap.times[-1] - heap.times[0]) // 60_000


def _peak(s: Series, lowest: bool = False) -> tuple[int, float]:
    return (min if lowest else max)(zip(s.times, s.values, strict=True), key=lambda tv: tv[1])


def last_hour(
    metrics: dict[str, Series], start: int, end: int, what: str, client: bool = False, heap_max: int = 0
) -> list[str]:
    """spark's metrics (every 10 s, up to an hour) in a few lines: what happened before and while it recorded."""
    if not metrics:
        return []
    first = min(s.times[0] for s in metrics.values())
    last = max(s.times[-1] for s in metrics.values())
    since = f", from {span_text(start - first)} before {what}" if start and first < start else ""
    title = "The last hour" if last - first >= 55 * 60_000 else "Since spark started recording"
    lines = [f"\n## {title} (spark's metrics every 10 s, over {span_text(last - first)}{since})"]

    def at(t: int) -> str:
        return point_time(t, start, end, what)

    def middle(s: Series) -> float:
        values = sorted(s.values)
        return values[len(values) // 2]

    def typical(s: Series, fmt: Callable[[float], str], peak: str = "peak") -> str:
        """ "typical X, peak Y <when>"; the peak only when it stands out."""
        t, top = _peak(s)
        text = f"typical {fmt(middle(s))}"
        return text + (f", {peak} {fmt(top)} {at(t)}" if top > 1.1 * middle(s) else "")

    def percent(v: float) -> str:
        return f"{100 * v:.0f}%"

    m = metrics
    if (tps := m.get("tps")) and not client:
        t, low = _peak(tps, lowest=True)
        if low >= 19.5:
            lines.append(f"TPS: full speed throughout (never under {low:.1f})")
        else:
            under = sum(1 for v in tps.values if v < 18)
            slow = f"; under 18 for about {span_text(under * 10_000)}" if under else ""
            lines.append(f"TPS: typical {middle(tps):.1f}, lowest {low:.1f} {at(t)}{slow}")
    if tick := m.get("tick median"):
        text = f"Tick time (10 s medians): {typical(tick, ms_text, 'worst')}"
        if slowest := m.get("tick max"):
            t, top = _peak(slowest)
            text += f"; slowest tick {ms_text(top)} {at(t)}"
        lines.append(text)
    if cpu := m.get("cpu game"):
        text = f"CPU: the game {typical(cpu, percent)}"
        if machine := m.get("cpu machine"):
            text += f"; the machine {typical(machine, percent)}"
        lines.append(text)
    if heap := m.get("heap used"):
        of = f" of {bytes_text(heap_max)} max" if heap_max else ""
        text = f"Heap used: {bytes_text(heap.values[0])} -> {bytes_text(heap.values[-1])}{of}"
        if growth := heap_growth(m):
            low_first, low_last, _ = growth
            text += f"; low point (after GCs) {bytes_text(low_first)} in the first 10 min"
            text += f", {bytes_text(low_last)} in the last"
        if non_heap := m.get("non-heap used"):
            text += f"; non-heap {bytes_text(non_heap.values[0])} -> {bytes_text(non_heap.values[-1])}"
        lines.append(text)
    if alloc := m.get("allocation"):
        lines.append(f"Allocation per second: {typical(alloc, bytes_text)}")
    counts = []
    for name in ("players", "entities", "tile entities", "chunks"):
        if s := m.get(name):
            a, b, most = int(s.values[0]), int(s.values[-1]), int(max(s.values))
            counts.append(f"{name} {b}" if a == b == most else f"{name} {a} -> {b} (most {most})")
    if counts:
        lines.append(f"World: {'; '.join(counts)}")
    if ping := m.get("ping"):
        lines.append(f"Ping (the players' median): {typical(ping, lambda v: f'{v:.0f} ms', 'worst')}")
    return lines


STARTUP_MS = 5 * 60_000


def minute_text(p: Profile, w: Window) -> str:
    """Where a minute is, for findings: "in minute 3 (at 2m00s)", or "during the profile" when it is the only one."""
    counted = [x for x in p.windows if x.ticks]
    if len(counted) <= 1:
        return "during the report's minute" if p.health else "during the profile"
    at = f" (at {span_text(w.start - p.start)})" if w.start and p.start else ""
    return f"in minute {w.id}{at}"


def _slow_ticks_known(p: Profile) -> bool:
    return bool(p.slow_ticks and p.slow_ticks.listed)


def freezes(p: Profile) -> list[tuple[Window, float]]:
    """The minutes with a tick of 1 s or more, and its ms. spark's slowest tick of a minute covers the 60 s before the
    minute's end, so a short minute can repeat the one before it, or tell of a tick from before the profile."""
    out, last = [], 0.0
    for w in p.windows:
        if not w.ticks:
            continue
        top = w.mspt_max
        if top >= TICK_SPIKE_MS and abs(top - last) >= 1 and not 0 < w.duration <= top:
            out.append((w, top))
        last = top
    return out


def longest_freeze(p: Profile) -> tuple[float, str] | None:
    """The profile's longest tick when it took 1 s or more: its ms and when it was."""
    if _slow_ticks_known(p):
        t = max(p.slow_ticks.listed, key=lambda t: t.duration)
        return (t.duration, slow_tick_when(p, t)) if t.duration >= TICK_SPIKE_MS else None
    w, ms = max(freezes(p), key=lambda f: f[1], default=(None, 0.0))
    return (ms, minute_text(p, w)) if w else None


def _frozen_near(p: Profile, w: Window) -> float:
    """ms of the ticks of 1 s or more in a minute and the ones next to it."""
    if _slow_ticks_known(p):
        long = [t for t in p.slow_ticks.listed if t.duration >= TICK_SPIKE_MS]
        return sum(t.duration for t in long if abs(window_at(p, t.start) - w.id) <= 1)
    return sum(ms for other, ms in freezes(p) if abs(other.id - w.id) <= 1)


def _startup_findings(p: Profile, windows: list[Window], warn: list[str], info: list[str]) -> None:
    """A profile taken right after the server started, and TPS over 20: the server making up for lost ticks."""
    # A long profile only keeps its last hour: what counts is how long the server had run when that began.
    began = max([p.start, *(w.start for w in p.windows[:1])])
    started = max(0, p.uptime_ms - (0 if p.health else p.end - began))
    if p.uptime_ms and started < STARTUP_MS:
        what = "Taken" if p.health else "Recorded"
        starting = STARTUP_MS - started
        if not p.health and starting < 0.25 * (p.end - began):
            info.append(
                f"The profile's first {span_text(starting)} are within 5 minutes of the server's start: slow ticks"
                " there can be the worlds loading"
            )
        else:
            freeze = ""
            if not _slow_ticks_known(p) and len(frozen := freezes(p)) == 1:
                freeze = f" (likely the {ms_text(frozen[0][1])} tick {minute_text(p, frozen[0][0])} too)"
            warn.insert(
                0,
                f"{what} {span_text(started)} after the server finished starting: loading worlds and catching"
                f" up on ticks can fill it{freeze}; record again once it has run for 5 minutes",
            )
    fastest = max([p.tps[0]] + [w.tps for w in windows])
    if fastest > 20.2:
        tps = p.metrics.get("tps")
        low = _peak(tps, lowest=True) if tps else None
        start = 0 if p.health else p.start
        what = "the report" if p.health else "the profile"
        fell = f" (it fell to {low[1]:.1f} {point_time(low[0], start, p.end, what)})" if low and low[1] < 18 else ""
        info.append(
            f"TPS {fastest:.1f} is over 20: the server runs extra ticks to make up for falling behind{fell}, so the"
            " average hides that it could not keep up"
        )


def _metric_findings(p: Profile, warn: list[str], info: list[str]) -> None:
    """Lag the profile itself did not catch, and memory that keeps filling, from the last hour's metrics."""
    m, what = p.metrics, "the report" if p.health else "the profile"
    start = 0 if p.health else p.start
    loading = p.end - p.uptime_ms + STARTUP_MS if p.uptime_ms else 0  # slow ticks then are the worlds loading

    def earlier(name: str) -> Series | None:
        s = m.get(name)
        if not s:
            return None
        kept = [(t, v) for t, v in zip(s.times, s.values, strict=True) if (not start or t < start) and t >= loading]
        return Series([t for t, _ in kept], [v for _, v in kept]) if kept else None

    windows = [w for w in p.windows if w.ticks]
    calm = p.health or (all(w.tps >= 18 for w in windows) and not freezes(p))
    tps, slowest = earlier("tps"), earlier("tick max")
    froze_at, longest = _peak(slowest) if slowest else (0, 0.0)
    fell = ""
    if tps and calm and not p.client:
        t, low = _peak(tps, lowest=True)
        if low < 18 and longest >= TICK_SPIKE_MS and abs(t - froze_at) <= 60_000:
            fell = f" (TPS {low:.1f} then)"
        elif low < 18:
            missed = "" if p.health else ", while the profile saw none of it: record while it lags"
            warn.append(f"TPS fell to {low:.1f} {point_time(t, start, p.end, what)}{missed}")
    if calm and longest >= TICK_SPIKE_MS:
        game = "client" if p.client else "server"
        when = point_time(froze_at, start, p.end, what)
        warn.append(f"A tick took {ms_text(longest)} {when}: the {game} froze{fell}")
    growth = heap_growth(m)
    if growth and growth[1] - growth[0] >= max(GIB, 0.15 * p.heap_max):
        low_first, low_last, minutes = growth
        info.append(
            f"The heap's low point (after GCs) rose from {bytes_text(low_first)} to {bytes_text(low_last)} in"
            f" {minutes} min: memory is filling up (more loaded, or a leak: compare two /spark heapsummary)"
        )


def _lock_findings(p: Profile, view: "View", warn: list[str], info: list[str]) -> None:
    thread, waited = view.thread.name.lower(), view.whole
    if not p.duration_ms or not waited:
        return
    share = waited / p.duration_ms
    mods = {m: v for m, v in view.own_by_package().items() if m not in NOT_MODS}
    where = f"; waiting in {top_mods_text(mods, waited)}" if top_mods_text(mods, waited) else ""
    text = f"The {thread} waited {span_text(waited)} for locks in {span_text(p.duration_ms)} ({100 * share:.0f}%)"
    if share >= 0.05 and thread in ("server thread", "client thread"):
        warn.append(f"{text}: ticks stall while it waits{where}")
    else:
        info.append(f"{text}{where}")


def counts_text(counts: dict[str, int], n: int) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])[:n])


def entities(p: Profile, busiest: int = 5) -> list[str]:
    """Entities by type, by world, and the chunks with the most (a mob farm, dropped items piling up)."""
    if not p.entities:
        return []
    lines = [f"\n## Entities: {p.entities}"]
    if p.entity_counts:
        lines.append(f"By type: {counts_text(p.entity_counts, 8)}")
    worlds = {w: n for w, n in p.world_entities.items() if n}
    if worlds:
        lines.append(f"By world: {counts_text(worlds, 8)}")
    chunks = sorted((c for c in p.chunks if c.total), key=lambda c: -c.total)[:busiest]
    if chunks:
        lines.append("Busiest chunks (block coordinates of the chunk centre):")
        width = max(len(c.world) for c in chunks)
        forced = forced_lookup(p)
        for c in chunks:
            where = f"x {c.x * 16 + 8} z {c.z * 16 + 8}"
            note = forced_note(forced, c.world, c.x, c.z)
            lines.append(f"{c.total:5}  {c.world:<{width}}  {where:<16}  {counts_text(c.counts, 4)}{note}")
    return lines


def tile_type_text(name: str, sources: dict[str, str] | None = None) -> str:
    """GregTech machines as SparkNH names them, other types by class and mod: "TileEntityChest (Minecraft)"."""
    if name.startswith("gregtech:"):
        return name
    simple = name.rpartition(".")[2]
    return f"{simple} ({package_of(name, sources).replace(' (package)', '?')})"


def tile_ratio_text(t: TileType | TileChunk) -> str:
    return f"{t.ticking}/{t.total}"


def busiest_tile_chunks(p: Profile, busiest: int = 5, fullest: int = 2) -> list[TileChunk]:
    """The chunks with the most ticking tile entities, then any with more in all than those (cables, storage)."""
    if p.tiles is None:
        return []
    by_ticking = sorted((c for c in p.tiles.chunks if c.ticking), key=lambda c: (-c.ticking, -c.total))[:busiest]
    most = max((c.total for c in by_ticking), default=0)
    rest = sorted((c for c in p.tiles.chunks if c not in by_ticking and c.total > most), key=lambda c: -c.total)
    return by_ticking + rest[:fullest]


def tile_entities(p: Profile, busiest: int = 5) -> list[str]:
    """SparkNH's tile entity counts: the types and chunks with the most ticking ones (pipes, machines, cables)."""
    t = p.tiles
    if t is None:
        if 0 < p.sparknh_data < 2:
            return ["\n## Tile entities by type: not recorded (SparkNH before data version 2)"]
        return []
    if not t.total:
        return []
    lines = [f"\n## Tile entities: {t.total} ({t.ticking} ticking every tick)"]
    if t.types:
        top = ", ".join(f"{tile_type_text(x.name, p.class_sources)} {tile_ratio_text(x)}" for x in t.types[:10])
        lines.append(f"Most ticking types (ticking/all): {top}")
    worlds = sorted(((w, n) for w, n in t.worlds.items() if n[0]), key=lambda kv: (-kv[1][1], -kv[1][0]))
    if worlds:
        lines.append("By world (ticking/all): " + ", ".join(f"{w} {n[1]}/{n[0]}" for w, n in worlds[:8]))
    chunks = busiest_tile_chunks(p, busiest)
    if chunks:
        lines.append("Busiest chunks (ticking/all, block coordinates of the chunk centre):")
        width = max(len(c.world) for c in chunks)
        forced = forced_lookup(p)
        for c in chunks:
            where = f"x {c.x * 16 + 8} z {c.z * 16 + 8}"
            most = ", ".join(f"{tile_type_text(x.name, p.class_sources)} {tile_ratio_text(x)}" for x in c.types[:3])
            note = forced_note(forced, c.world, c.x, c.z)
            lines.append(f"{tile_ratio_text(c):>11}  {c.world:<{width}}  {where:<16}  {most}{note}")
    return lines


def forced_note(lookup: dict[tuple[str, int, int], list[str]], world: str, x: int, z: int) -> str:
    """ " [kept loaded by gregtech]" for a chunk a chunk loading ticket forces, "" otherwise."""
    mods = lookup.get((world, x, z))
    return f" [kept loaded by {', '.join(dict.fromkeys(mods))}]" if mods else ""


def forced_lookup(p: Profile) -> dict[tuple[str, int, int], list[str]]:
    return p.forced.by_chunk() if p.forced else {}


def forced_chunks(p: Profile, top: int = 8) -> list[str]:
    """SparkNH's forced chunks: what chunk loading tickets keep loaded, by mod and world."""
    fc = p.forced
    if fc is None:
        if 0 < p.sparknh_data < 2 and not p.client:
            return ["\n## Forced chunks: not recorded (SparkNH before data version 2)"]
        return []
    if not fc.chunks:
        return ["\n## Forced chunks: none (no chunk loading ticket holds a chunk)"]
    lines = [
        f"\n## Forced chunks: {fc.chunks} chunks kept loaded by {fc.tickets} chunk loading tickets",
        "By mod and world (chunks, tickets):",
    ]
    shown = fc.entries[:top]
    width = max(len(e.mod) for e in shown)
    for e in shown:
        kinds = []
        if e.player_tickets:
            kinds.append(f"{e.player_tickets} for players")
        if e.entity_tickets:
            kinds.append(f"{e.entity_tickets} on entities")
        extra = f" ({', '.join(kinds)})" if kinds else ""
        lines.append(f"{e.chunks:6}  {e.tickets:5}  {e.mod:<{width}}  {e.world}{extra}")
    if len(fc.entries) > top:
        lines.append(f"... and {len(fc.entries) - top} more")
    return lines


_PLAYERS = "net.minecraft.server.management.PlayerManager"
# What Minecraft's own causes mean, by MCP name and by the func_ name a reader without the mappings sees.
_IN_VIEW = "block changes sent to players: it had unloaded while in a player's view"
KNOWN_CAUSES = {
    name: meaning
    for mcp, srg, meaning in (
        (f"{_PLAYERS}$PlayerInstance.onUpdate", f"{_PLAYERS}$PlayerInstance.func_73254_a", _IN_VIEW),
        (f"{_PLAYERS}.updateMountedMovingPlayer", f"{_PLAYERS}.func_72685_d", "a player moving"),
        (f"{_PLAYERS}$PlayerInstance.<init>", "", "a player coming near"),
        (
            f"{_PLAYERS}$PlayerInstance.removePlayer",
            f"{_PLAYERS}$PlayerInstance.func_73252_b",
            "the last player near it left",
        ),
        (
            "net.minecraft.world.WorldServer.saveAllChunks",
            "net.minecraft.world.WorldServer.func_73044_a",
            "world save: unloads every chunk no player is near",
        ),
        (
            f"{_PLAYERS}.updatePlayerInstances",
            f"{_PLAYERS}.func_72693_b",
            "no player in this world: unloads all of it, every tick",
        ),
    )
    for name in (mcp, srg)
    if name
}


def load_cause_text(cause: str, sources: dict[str, str] | None = None) -> str:
    """ "PartStorageBus.onNeighborChanged (appliedenergistics2)" for a "class.method" cause; Minecraft's own
    causes say what they mean."""
    if cause.startswith("("):
        return cause
    cls, _, method = cause.rpartition(".")
    owner = package_of(cls, sources).replace(" (package)", "?")
    meaning = f": {KNOWN_CAUSES[cause]}" if cause in KNOWN_CAUSES else ""
    return f"{cls.rpartition('.')[2]}.{method} ({owner}{meaning})"


def causes_text(c: ChurnChunk, sources: dict[str, str] | None, n: int = 3, unloads: bool = False) -> str:
    causes = c.unload_causes if unloads else c.causes
    return ", ".join(f"{load_cause_text(cause, sources)} {k}" for cause, k in causes[:n])


def chunk_load_worlds(cl: ChunkLoads, top: int = 8) -> str:
    """ "Overworld 145/138, Nether 12/10": loads and unloads per world, the busiest first; "" for one world or none."""
    worlds = sorted(((w, n) for w, n in cl.worlds.items() if n[0] or n[1]), key=lambda kv: (-kv[1][0], -kv[1][1]))
    return ", ".join(f"{w} {n[0]}/{n[1]}" for w, n in worlds[:top]) if len(worlds) > 1 else ""


def chunk_loads(p: Profile, busiest: int = 8) -> list[str]:
    """SparkNH's chunk load counts: chunks loaded over and over, and what loaded them."""
    cl = p.chunk_loads
    if cl is None:
        if 0 < p.sparknh_data < 2 and not p.health and not p.client:
            return ["\n## Chunk loads: not recorded (SparkNH before data version 2)"]
        return []
    lines = [f"\n## Chunk loads {kept_text(p, cl.since)}: {cl.loads} loads, {cl.unloads} unloads"]
    if worlds := chunk_load_worlds(cl):
        lines.append(f"By world (loads/unloads): {worlds}")
    if cl.untracked:
        lines.append(f"{cl.untracked} loads not counted per chunk (too many chunks at once: world generation?)")
    if not cl.churning:
        lines.append(f"No chunk was loaded {cl.min_loads} times or more.")
        return lines
    lines.append(
        f"{cl.churning} chunks loaded {cl.min_loads} times or more (something keeps loading them; players rarely do),"
        " block coordinates of the chunk centre, causes sampled (what loaded them, and what queued their unloads):"
    )
    width = max(len(c.world) for c in cl.chunks[:busiest])
    forced = forced_lookup(p)
    for c in cl.chunks[:busiest]:
        where = f"x {c.x * 16 + 8} z {c.z * 16 + 8}"
        causes = causes_text(c, p.class_sources) or "no cause sampled"
        lines.append(f"{c.loads:6}  {c.world:<{width}}  {where:<16}  {causes}{forced_note(forced, c.world, c.x, c.z)}")
        if c.unload_causes:
            lines.append(f"{'':{width + 28}}unloads queued by {causes_text(c, p.class_sources, unloads=True)}")
    return lines


def window_at(p: Profile, start_ms: int) -> int:
    """The id of the window (minute) a time in the profile falls in, 0 if none does."""
    t = p.start + start_ms
    for w in p.windows:
        if w.start <= t < w.start + (w.duration or 60_000):
            return w.id
    return 0


def slow_tick_when(p: Profile, t: SlowTick) -> str:
    wid = window_at(p, t.start)
    return f"at {span_text(t.start)}" + (f" (minute {wid})" if wid else "")


def kept_text(p: Profile, since: int) -> str:
    """ "during the profile", or "in the last 1h05m of the profile" for counts a long profile started over."""
    if since <= 0 or not p.end or not p.start:
        return "during the profile"
    return f"in the last {span_text(p.end - p.start - since)} of the profile"


def length_buckets(st: SlowTicks) -> list[str]:
    """ "50-100 ms: 147", ... "1000+ ms: 2": how many slow ticks of each length, the empty ones left out."""
    bounds = [b for b, _ in st.buckets[1:]] + [0]
    return [
        f"{lo:g}-{hi:g} ms: {n}" if hi else f"{lo:g}+ ms: {n}" for (lo, n), hi in zip(st.buckets, bounds, strict=False)
        if n
    ]  # fmt: skip


def measured_saves(st: SlowTicks) -> list[SlowTick]:
    """Long ticks the world save ran in, when the ticks were measured (data version 3): 2 or more, at least half of
    the long ones. Empty otherwise."""
    long = [t for t in st.listed if t.duration >= max(SAVE_SPIKE_MS, st.threshold)]
    saves = [t for t in long if t.save]
    return saves if len(saves) >= 2 and len(saves) * 2 >= len(long) else []


def save_rhythm(st: SlowTicks) -> list[int]:
    """The starts (ms) of long slow ticks that come one world save apart: 4 or more, at least half of the long ones.
    Empty when they don't keep that rhythm. Ticks within 5 s of each other count as one spike."""
    spikes: list[int] = []
    for t in sorted((t for t in st.listed if t.duration >= max(SAVE_SPIKE_MS, st.threshold)), key=lambda t: t.start):
        if not spikes or t.start - spikes[-1] > 5_000:
            spikes.append(t.start)
    best: list[int] = []
    for i, first in enumerate(spikes):
        chain = [first]
        for later in spikes[i + 1 :]:
            gap = later - chain[-1]
            if gap > SAVE_EVERY_MS * 1.5:  # lag stretches 900 ticks; catching up shortens them a little
                break
            if gap >= SAVE_EVERY_MS * 0.9:
                chain.append(later)
        if len(chain) > len(best):
            best = chain
    gaps = [b - a for a, b in zip(best, best[1:], strict=False)]
    steady = bool(gaps) and max(gaps) - min(gaps) <= 8_000
    return best if steady and len(best) >= 4 and len(best) * 2 >= len(spikes) else []


@dataclass
class Rhythm:
    every: float  # ms between the long ticks
    beats: int  # gaps of that length
    gaps: int  # all gaps between long ticks
    typical: float  # median length of the long ticks, ms


def tick_rhythm(st: SlowTicks) -> Rhythm | None:
    """Long slow ticks that keep coming a fixed interval apart: 6 gaps or more of one length (within 10%), at least
    half of all gaps. A tick that starts right after another (catching up) is part of it. Intervals close to the
    world save's are left to save_rhythm."""
    spikes: list[list[float]] = []  # [start, end]
    for t in sorted((t for t in st.listed if t.duration >= max(RHYTHM_SPIKE_MS, st.threshold)), key=lambda t: t.start):
        if spikes and t.start < spikes[-1][1] + 100:
            spikes[-1][1] = max(spikes[-1][1], t.start + t.duration)
        else:
            spikes.append([t.start, t.start + t.duration])
    gaps = sorted(b[0] - a[0] for a, b in zip(spikes, spikes[1:], strict=False))
    lo, hi, j = 0, 0, 0
    for i, gap in enumerate(gaps):  # the most gaps in one window from a gap to 10% (at least 100 ms) longer
        j = max(j, i)
        while j < len(gaps) and gaps[j] <= max(gap * 1.1, gap + 100):
            j += 1
        if j - i > hi - lo:
            lo, hi = i, j
    beats = gaps[lo:hi]
    if len(beats) < 6 or len(beats) * 2 < len(gaps):
        return None
    every = sum(beats) / len(beats)
    if every >= SAVE_EVERY_MS * 0.9:
        return None
    lengths = sorted(end - start for start, end in spikes)
    return Rhythm(every, len(beats), len(gaps), lengths[len(lengths) // 2])


def tick_details_text(t: SlowTick) -> str:
    """ "Personal World 180 640 ms, Nether 90 ms, 3 more 12 ms; outside the worlds 78 ms (world save); 34 chunk
    loads (Seth)": where a measured slow tick's time went. Empty for a tick that wasn't measured."""
    if not t.measured:
        return ""
    worlds = [f"{w} {ms_text(ms)}" for w, ms in t.worlds if ms >= 0.5]
    if t.other_worlds >= 1:
        worlds.append(f"the other worlds {ms_text(t.other_worlds)}")
    parts = [", ".join(worlds)] if worlds else []
    parts.append(f"outside the worlds {ms_text(t.outside_worlds)}" + (" (world save)" if t.save else ""))
    if t.chunk_loads:
        parts.append(
            f"{t.chunk_loads} chunk load{'s' if t.chunk_loads != 1 else ''}"
            + (f" ({t.load_world})" if t.load_world else "")
        )
    return "; ".join(parts)


OUTSIDE_WORLDS = "outside the worlds"


def slow_tick_shares(st: SlowTicks) -> list[tuple[str, float]]:
    """Where the measured listed ticks' time went: (world, or "outside the worlds", ms), the most first."""
    out: dict[str, float] = defaultdict(float)
    for t in st.listed:
        if not t.measured:
            continue
        for w, ms in t.worlds:
            out[w] += ms
        if t.other_worlds:
            out["the other worlds"] += t.other_worlds
        out[OUTSIDE_WORLDS] += t.outside_worlds
    return sorted(out.items(), key=lambda kv: -kv[1])


def slow_ticks(p: Profile, slowest: int = 10) -> list[str]:
    """SparkNH's slow ticks: the slowest ticks of the profile, with the GC pauses in each."""
    st = p.slow_ticks
    if st is None:
        if 0 < p.sparknh_data < 2 and not p.health:
            return ["\n## Slow ticks: not recorded (SparkNH before data version 2)"]
        return []
    over = f"{st.threshold:g} ms or more"
    if not st.slow:
        return [f"\n## Slow ticks {kept_text(p, st.since)}: none of {st.ticks} ticks took {over}"]
    lines = [
        f"\n## Slow ticks {kept_text(p, st.since)}: {st.slow} of {st.ticks} ticks took {over}"
        f" ({_pct(st.slow, st.ticks).strip()}),"
        f" {ms_text(st.slow_time)} in all"
    ]
    if st.slow_gc:
        lines.append(f"GC paused the game for {ms_text(st.slow_gc)} of that ({_pct(st.slow_gc, st.slow_time).strip()})")
    if sizes := length_buckets(st):
        lines.append("By length: " + ", ".join(sizes))
    if shares := slow_tick_shares(st):
        whole = sum(ms for _, ms in shares)
        top = ", ".join(f"{w} {_pct(ms, whole).strip()}" for w, ms in shares[:5])
        saves = sum(t.save for t in st.listed)
        loads = sum(t.chunk_loads for t in st.listed)
        extra = f"; the world save ran in {saves} of them" if saves else ""
        extra += f"; {loads} chunk loads in them" if loads else ""
        lines.append(f"Where the listed ticks' time went (measured): {top}{extra}")
        if any(w == OUTSIDE_WORLDS for w, _ in shares[:1]):
            lines.append(
                "(outside the worlds: network, players, mods' server tick handlers and the world save; the call"
                " tree says which)"
            )
    shown = sorted(st.listed, key=lambda t: -t.duration)[:slowest]
    trees = {t.tick: t.name.partition(" (")[0] for t in p.tick_threads[1:]}
    lines.append(f"The slowest {len(shown)} (the minute works with --window):")
    for t in shown:
        gc = f"  GC {t.gc} ms" if t.gc else ""
        tree = trees.get(t.start, "")
        tree = f'  --thread "{tree}"' if tree else ""
        lines.append(f"{t.duration:8.0f} ms  {slow_tick_when(p, t)}{gc}{tree}")
        if cause := tick_cause(p, t):
            lines.append(f"             mostly {cause}" if not cause.startswith("only") else f"             {cause}")
        if details := tick_details_text(t):
            lines.append(f"             {details}")
    if p.tick_threads:
        lines.append(
            f"Call trees of the {len(p.tick_threads) - 1} slowest ticks of 100 ms or more:"
            f' --thread "{SLOW_TICKS_THREAD}" merges them (calls under 1% of a tick left out),'
            ' --thread "slow tick 1" is the slowest'
        )
        if busier := busier_in_slow_ticks(p):
            listed = ", ".join(f"{short_name(k)} {100 * a:.0f}% (vs {100 * b:.1f}%)" for k, a, b in busier)
            lines.append(f"Busier in them than in the profile's ticks: {listed}")
    return lines


def tree_lines(view: View, top: Merged, min_pct: float, max_lines: int, up: bool = False) -> list[str]:
    """The merged tree, branches under min_pct of the thread left out.

    Going down, runs of frames that pass almost all their time to one child are folded onto one line. Going up
    (callers), that run is the answer, so each caller gets its own line, marked with <, at the same depth.
    """
    p = view.profile
    limit = view.whole * min_pct / 100
    lines: list[str] = []
    mods: dict[str, str] = {}

    def mod(key: str) -> str:
        if key not in mods:
            mods[key] = view.mod(key)
        return mods[key]

    def name(key: str, before: str) -> str:
        """Class.method, with [Mod] in front where a mod's code starts."""
        if key == SMALLER_CALLS:
            return key
        owner = mod(key)
        tag = f"[{owner.replace(' (package)', '?')}] " if owner not in NOT_MODS and owner != before else ""
        return tag + short_name(key)

    def fold(chain: list[Merged], before: str) -> str:
        """A run of frames on one line: the first, the last, and up to three where another mod takes over."""
        keys = [n.key for n in chain]
        keep = set(range(len(keys)))
        if len(keys) > 3:
            entries = [i for i in range(1, len(keys) - 1) if mod(keys[i]) not in NOT_MODS]
            entries = [i for i in entries if mod(keys[i]) != mod(keys[i - 1])]
            keep = {0, len(keys) - 1, *entries[:3]}
        parts, last, prev = [], -1, before
        for i in sorted(keep):
            if i - last > 1:
                parts.append(f"... {i - last - 1} frames ...")
            parts.append(name(keys[i], prev) + recursion_note(chain[i]))
            prev, last = mod(keys[i]), i
        return " > ".join(parts)

    def walk(node: Merged, depth: int, before: str) -> None:
        chain = [node]
        while True:  # fold a run of frames that each pass almost all their time to one child
            kids = [c for c in chain[-1].children.values() if c.total >= limit]
            # Going up, a single caller continues the list whatever time branches off below it.
            if len(kids) != 1 or (not up and kids[0].total < 0.97 * chain[-1].total):
                break
            chain.append(kids[0])
        if len(lines) >= max_lines:
            return
        last = chain[-1]
        indent = "  " * depth
        if up:
            prev = before
            for n, frame_node in enumerate(chain):
                mark = "< " if n else ""
                line = f"{_pct(frame_node.total, view.whole)} {amount(p, frame_node.total):>8}  {indent}{mark}"
                lines.append(line + name(frame_node.key, prev) + recursion_note(frame_node))
                prev = mod(frame_node.key)
        else:
            rest = last.total - sum(c.total for c in last.children.values())
            own_text = f"  (own {_pct(rest, view.whole).strip()})" if rest >= limit else ""
            amount_text = f"{_pct(last.total, view.whole)} {amount(p, last.total):>8}"
            lines.append(f"{amount_text}  {indent}{fold(chain, before)}{own_text}")
        for child in sorted(last.children.values(), key=lambda c: -c.total):
            if child.total >= limit:
                walk(child, depth + 1, mod(last.key))

    for child in sorted(top.children.values(), key=lambda c: -c.total):
        if child.total >= limit:
            walk(child, 0, "")
    if len(lines) >= max_lines:
        lines.append(f"... cut at {max_lines} lines; raise --lines or --min")
    return lines


def thread_report(view: View, top_n: int, min_pct: float, max_lines: int, fold: bool = True) -> list[str]:
    p, t = view.profile, view.thread
    unit = {"allocation": "allocated", "lock": "waited for locks"}.get(p.mode, "sampled")
    what = {"allocation": "allocation", "lock": "lock waiting"}.get(p.mode, "time")
    verb = {"allocation": "allocated", "lock": "waited"}.get(p.mode, "spent")
    lines = [f"\n## Thread {t.name}: {amount(p, view.whole)} {unit}, {len(t.frames)} frames"]
    if tick_paused(p, t):
        lines.append(f"Only {t.samples} samples for that time: {PAUSED}. The shares below say little.")
    lines.append(f"\n### Most own {what} ({verb} in the method itself, not in what it calls)")
    for key, value in sorted(view.own_by_method().items(), key=lambda kv: -kv[1])[:top_n]:
        lines.append(f"{_pct(value, view.whole)}  {key}")
    lines.append(f"\n### Most total {what} (including what it calls), mods only")
    shown = 0
    for key, value in sorted(view.total_by_method().items(), key=lambda kv: -kv[1]):
        if view.mod(key) in NOT_MODS:
            continue
        lines.append(f"{_pct(value, view.whole)}  {key}")
        shown += 1
        if shown >= top_n:
            break
    lines.append(f"\n### Own {what} by mod")
    lines.append(
        "(native, JVM and library code counts for the nearest mod up the stack, else Minecraft or Forge; mixins"
        " for the mod that wrote them" + ("" if p.class_sources else "; ? marks a mod guessed from the package") + ")"
    )
    for name, value in sorted(view.own_by_package().items(), key=lambda kv: -kv[1])[:top_n]:
        if value < view.whole * 0.002:
            break
        lines.append(f"{_pct(value, view.whole)}  {_mod_name(name)}")
    lines.append(f"\n### Hot call paths (at least {min_pct:g}% of the thread; [Mod] where its code starts)")
    lines += tree_lines(view, callees(view, list(t.roots), fold), min_pct, max_lines)
    return lines


def busiest_threads(p: Profile) -> list[Thread]:
    def weight(t: Thread) -> float:
        return sum(t.times) or sum(sum(t.frames[i].times) for i in t.roots)

    return sorted(p.threads, key=weight, reverse=True)


def pick_thread(p: Profile, name: str | None) -> Thread:
    threads = busiest_threads(p)
    if not threads:
        raise ProfileError("the profile has no threads")
    if not name:
        server = next((t for t in threads if t.name.lower() in ("server thread", "client thread")), None)
        return server or threads[0]
    wanted = name.lower().strip()
    found = [t for t in threads if wanted in t.name.lower()]
    if not found:  # the slowest ticks' trees: "slow tick 1" is that one, not slow tick 10
        ticks = p.tick_threads
        found = [t for t in ticks if t.name.lower() == wanted or t.name.lower().startswith(wanted + " (")]
        found = found or [t for t in ticks if wanted in t.name.lower()]
    if not found:
        known = [t.name for t in threads]
        if p.tick_threads:
            known.append(f"{SLOW_TICKS_THREAD}, slow tick 1 to {len(p.tick_threads) - 1}")
        raise ProfileError(f"no thread matching {name!r}; threads: {', '.join(known)}")
    return found[0]


def busier_in_slow_ticks(p: Profile, top: int = 5) -> list[tuple[str, float, float]]:
    """What the slowest ticks' trees spend more of their time in than the main thread does over the profile:
    (own_label, share in the slow ticks, share of the main thread's work), the biggest difference first. Waiting
    for the next tick is left out of the main thread's work, as the trees only cover the ticks."""
    if not p.tick_threads or not p.threads:
        return []
    slow, everyday = View.of(p, SLOW_TICKS_THREAD).own_by_method(), View.of(p).own_by_method()
    slow_all = sum(slow.values()) or 1.0
    work = sum(ms for label, ms in everyday.items() if label not in IDLE_LABELS) or 1.0
    rows = [
        (label, ms / slow_all, everyday.get(label, 0.0) / work)
        for label, ms in slow.items()
        if not label.startswith(SMALLER_CALLS)
    ]
    rows = [r for r in rows if r[1] >= 0.02 and r[1] > 2 * r[2]]
    return sorted(rows, key=lambda r: r[2] - r[1])[:top]


@dataclass
class Finding:
    level: str  # "warn" or "info"
    text: str


def _is_worldgen(f: Frame) -> bool:
    if f.key.endswith(("ChunkProviderServer.populate", "GameRegistry.generateWorld")):
        return True
    return f.method in ("provideChunk", "func_73154_d") and not f.cls.endswith(
        ("ChunkProviderServer", "ChunkProviderClient")
    )


# Where the main thread's time goes, by the kind of frame its time is under (MCP names, else the raw ones).
# A frame inside another kind counts for the inner one: world generation set off by a packet is world generation.
AUTOSAVE_TICKS = 900  # MinecraftServer saves every world this often (45 s at 20 TPS); Bukkit servers have their own
# Opis times these only during a profiling run of its own (else its hooks call a do-nothing profiler).
OPIS_TIMERS = {
    f"mcp.mobius.opis.data.profilers.{name}"
    for name in (
        "ProfilerEvent", "ProfilerEntityUpdate", "ProfilerTileEntityUpdate", "ProfilerDimBlockTick",
        "ProfilerNetworkTick", "ProfilerRenderTileEntity", "ProfilerRenderEntity", "ProfilerRenderBlock",
    )
}  # fmt: skip
_OPIS_HOOKS = "mcp.mobius.mobiuscore.profiler.ProfilerSection."
IDLE = "waiting (headroom)"  # for the next tick, or on a client for the next frame (frame limit or vsync)
WAITING_TICK = "waiting between ticks (headroom)"
WAITING_FRAME = "waiting for the next frame (headroom)"
SLEEPING = "sleeping"  # a thread other than the main one, with nothing to do
IDLE_LABELS = (WAITING_TICK, WAITING_FRAME, SLEEPING)
# Blocking on another thread: the time is real for the thread that waits, but it is the other thread's work.
_BLOCKING = (
    "java.util.concurrent.locks.LockSupport.park", "sun.misc.Unsafe.park", "jdk.internal.misc.Unsafe.park",
    "java.lang.Object.wait", "java.lang.Thread.join", "java.util.concurrent.FutureTask.get",
    "java.util.concurrent.CountDownLatch.await", "java.util.concurrent.CompletableFuture.get",
    "java.util.concurrent.CompletableFuture.join",
)  # fmt: skip
_JDK = ("java.", "javax.", "jdk.", "sun.", "com.sun.")
# Angelica's frame pacer (it sleeps before showing a frame, or before starting one), vanilla's frame limit
_FRAME_WAITS = ("FramePacer.beforePresent", "PacerSleeper.sleepUntil", "Display.sync")
GPU = "waiting for the GPU"
SWAP = "showing frames (GPU or vsync)"
_SWAPS = ("SDL_GL_SwapWindow", "glfwSwapBuffers", "nglfwSwapBuffers", "nSwapBuffers", "swapBuffers")
TICK_HANDLERS = "mod tick handlers"
_TICK_EVENTS = ("onPreServerTick", "onPostServerTick", "onPreWorldTick", "onPostWorldTick")


def _is_block_tick(f: Frame) -> bool:
    """Random block ticks and scheduled block updates; updateBlocks has no name in 1.7.10's own mappings."""
    method = f.method.partition("$")[0]
    named = method in ("updateBlocks", "tickUpdates") or method.endswith(("func_147456_g", "func_72955_a"))
    return named and f.cls.startswith("net.minecraft.world.WorldServer")


def _is_chunk_unload(f: Frame) -> bool:
    if f.method in ("onChunkUnload", "func_76623_d"):  # tile entities get theirs apart from the chunk's own
        return True
    return f.key.endswith(("ChunkProviderServer.unloadQueuedChunks", "ChunkProviderServer.func_73156_b"))


TICK_PARTS: list[tuple[str, Callable[[Frame], bool]]] = [
    ("entities", lambda f: f.method in ("updateEntityWithOptionalForce", "func_72866_a")),
    (
        "tile entities",
        lambda f: f.method in ("updateEntity", "func_145845_h") and not f.cls.startswith("net.minecraft.world.World"),
    ),
    ("world generation", _is_worldgen),
    ("chunk loading from disk", lambda f: f.key.endswith("AnvilChunkLoader.loadChunk")),
    (
        "lighting",
        lambda f: f.key.endswith(
            ("LightingEngine.processLightUpdates", "World.updateAllLightTypes", "World.updateLightByType")
        ),
    ),
    ("world saving", lambda f: f.key.endswith(("MinecraftServer.saveAllWorlds", "WorldServer.saveAllChunks"))),
    ("backups", lambda f: "backup" in f.cls.lower()),
    ("network", lambda f: f.key.endswith("NetworkSystem.networkTick")),
    (TICK_HANDLERS, lambda f: f.method in _TICK_EVENTS and f.cls.endswith("FMLCommonHandler")),
    ("mob spawning", lambda f: f.cls.endswith("world.SpawnerAnimals")),
    ("block ticks", _is_block_tick),
    ("chunk unloading", _is_chunk_unload),
    ("rendering", lambda f: f.key.endswith(("EntityRenderer.updateCameraAndRender", "EntityRenderer.func_78480_b"))),
    ("client ticking", lambda f: f.key.endswith(("Minecraft.runTick", "Minecraft.func_71407_l"))),
    (GPU, lambda f: f.method in ("glClientWaitSync", "nglClientWaitSync", "glFinish", "nglFinish")),
    (SWAP, lambda f: f.method in _SWAPS and f.cls.startswith("org.lwjgl")),
    (IDLE, lambda f: f.key.startswith("java.lang.Thread.sleep") or f.key.endswith(_FRAME_WAITS)),
]


def tick_parts(view: View) -> dict[str, tuple[float, dict[str, float]]]:
    """Per kind of work: its time, and that time per mod (mods only)."""
    return view._remembered("tick_parts", lambda: _tick_parts(view))


def _tick_parts(view: View) -> dict[str, tuple[float, dict[str, float]]]:
    frames, owners, kinds = view.thread.frames, view.owners(), view.kinds()
    out: dict[str, tuple[float, dict[str, float]]] = {}
    stack: list[tuple[int, str | None]] = [(r, None) for r in view.thread.roots]
    while stack:
        i, label = stack.pop()
        f = frames[i]
        found = kinds[i]
        if found and (found != IDLE or label is None):  # a sleep inside other work is part of that work
            label = found
        if label:
            total, by_mod = out.setdefault(label, (0.0, defaultdict(float)))
            own = view.own(i)
            out[label] = (total + own, by_mod)
            if owners[i] not in NOT_MODS:
                by_mod[owners[i]] += own
        stack += [(c, label) for c in f.children]
    return out


def parts_by_window(view: View) -> list[dict[str, float]]:
    """Per time window of the profile (as in profile.windows), each kind of work's time (TICK_PARTS) on the view's
    thread, whichever windows the view weighs; time in no kind under "". Only the frames where the kind changes are
    summed: a kind's time is what enters it there, less what leaves it for another kind below."""
    thread, kinds = view.thread, view.kinds()
    n = len(view.profile.windows)
    out: list[dict[str, float]] = [defaultdict(float) for _ in range(n)]

    def add(label: str, times: list[float], sign: float) -> None:
        for c, t in enumerate(times[:n]):
            if t:
                out[c][label] += sign * t

    stack: list[tuple[int, str]] = []
    for r in thread.roots:
        add("", thread.frames[r].times, 1)
        stack.append((r, ""))
    while stack:
        i, parent = stack.pop()
        found = kinds[i]
        label = found if found and (found != IDLE or not parent) else parent  # as _tick_parts does
        if label != parent:
            times = thread.frames[i].times
            add(label, times, 1)
            add(parent, times, -1)
        stack += [(c, label) for c in thread.frames[i].children]
    return [{k: v for k, v in d.items() if v > 0} for d in out]


def _mod_name(mod: str) -> str:
    return mod.replace(" (package)", "?")


def top_mods_text(by_mod: dict[str, float], whole: float, n: int = 3) -> str:
    top = [(m, v) for m, v in sorted(by_mod.items(), key=lambda kv: -kv[1])[:n] if v >= whole * 0.01]
    return ", ".join(f"{_mod_name(m)} {_pct(v, whole).strip()}" for m, v in top)


def lone_gc(g: Gc, during: bool) -> bool:
    """A single long collection since start, none in the profile: the full GC Minecraft asks for when a world loads
    (System.gc), not a sign of trouble."""
    return not during and g.collections == 1


def pauses_game(name: str) -> bool:
    """A collector whose average time is a pause of the whole game, not a concurrent cycle."""
    return not any(word in name for word in ("Concurrent", "Cycles"))


def _texture_delete_stall(view: View) -> tuple[float, dict[str, float]]:
    """Time Angelica before 2.2.36 stalls in by shrinking each deleted texture with an upload (Angelica #2286), and
    the mods that deleted them."""
    frames, owners = view.thread.frames, view.owners()
    total, by_mod = 0.0, defaultdict(float)
    for i, f in enumerate(frames):
        up = view.parent[i]
        if f.method != "texImage2D" or up < 0 or not frames[up].key.endswith("GLStateManager.deferDeleteTexture"):
            continue
        total += view.total[i]
        mine = owners[up]
        while up >= 0 and (owners[up] == mine or owners[up] in NOT_MODS):
            up = view.parent[up]
        if up >= 0:
            by_mod[owners[up]] += view.total[i]
    return total, by_mod


def _thread_findings(p: Profile, view: View, warn: list[str], info: list[str]) -> None:
    whole, thread = view.whole, view.thread.name.lower()
    of = "of the slow ticks" if p.ticked else f"of the {thread}'s time"
    parts = tick_parts(view)
    shown, known = [], 0.0
    for label, _ in TICK_PARTS:
        total, by_mod = parts.get(label, (0.0, {}))
        known += total
        # Small in total, but all of it in a tick or two; SparkNH's slow ticks tell their saves themselves
        saves = label == "world saving" and total < whole * 0.05 and not p.ticked and not _slow_ticks_known(p)
        if saves and total and thread == "server thread":
            top = max(by_mod, key=lambda m: by_mod[m], default="")
            mostly = top and by_mod[top] >= 0.5 * total
            _saving_findings(p, view, total, f", mostly {_mod_name(top)}" if mostly else "", warn)
        if label == IDLE or total < whole * 0.01:
            continue
        mods = top_mods_text(by_mod, whole) if label != SWAP else ""  # the driver's time, whoever swaps
        shown.append(f"{label} {_pct(total, whole).strip()}" + (f" ({mods})" if mods else ""))
        share = f"{100 * total / whole:.0f}% {of}"
        if label == "world generation" and total >= whole * 0.1:
            by = f" ({mods})" if mods else ""
            warn.append(f"World generation takes {share}{by}: pregenerate the world, or the dimension being explored")
        elif label == "tile entities" and total >= whole * 0.3:
            ticking = ""
            if p.tiles and p.tiles.types:
                top = ", ".join(f"{tile_type_text(x.name, p.class_sources)} {x.ticking}" for x in p.tiles.types[:3])
                ticking = f"; most ticking: {top}"
            warn.append(f"Tile entities (machines, pipes, cables) take {share}: {mods or '?'}{ticking}")
        elif label == "entities" and total >= whole * 0.3:
            most = f"; most: {counts_text(p.entity_counts, 3)}" if p.entity_counts else ""
            warn.append(f"Entities take {share} ({p.entities} entities{most})")
        elif label == "backups" and total >= whole * 0.05:
            warn.append(f"Backups take {share}")
        elif label == "world saving" and total >= whole * 0.05:
            warn.append(f"World saving takes {share}")
        elif label == "chunk loading from disk" and total >= whole * 0.1:
            warn.append(f"Loading chunks from disk takes {share}: a slow disk, or players flying fast")
        elif label == "lighting" and total >= whole * 0.15:
            warn.append(f"Light updates take {share}" + (f" ({mods})" if mods else ""))
        elif label == GPU and total >= whole * 0.15:
            info.append(f"The client waits for the graphics card {share}: the GPU limits the frame rate")
        elif label == SWAP and total >= whole * 0.15:
            info.append(f"Showing finished frames takes {share}: the GPU or vsync limits the frame rate, not a mod")
    totals = view.total_by_method()
    timing = sum(t for key, t in totals.items() if key.rpartition(".")[0] in OPIS_TIMERS)
    if timing >= whole * 0.005:  # a sample or two is a run starting or stopping, not one going on
        cost = sum(t for key, t in totals.items() if key.startswith(_OPIS_HOOKS))
        warn.append(
            f"An Opis profiling run was on while spark recorded: Opis's timers take {_pct(cost, whole).strip()}"
            f" {of} and slow what they time (tile entities, events); record again without one"
        )
    stall, deleting = _texture_delete_stall(view)
    if stall >= whole * 0.05:
        who = [_mod_name(m) for m, ms in sorted(deleting.items(), key=lambda kv: -kv[1]) if ms >= 0.1 * stall]
        by = f" (deleted by {', '.join(who)})" if who else ""
        warn.append(
            f"Angelica stalls the graphics driver when textures are deleted{by}: {_pct(stall, whole).strip()} {of}."
            " Fixed in Angelica 2.2.36: update it"
        )
    # Waiting on the graphics card is no work of the mod that waits (the frame limiter is out of own_by_package).
    waits = [parts.get(label, (0.0, {}))[1] for label in (GPU, SWAP)]
    busy = {mod: value - sum(w.get(mod, 0.0) for w in waits) for mod, value in view.own_by_package().items()}
    for mod, value in sorted(busy.items(), key=lambda kv: -kv[1]):
        if value < whole * 0.15:
            break
        named = any(f"{_mod_name(mod)} " in w for w in warn)  # already blamed above
        if mod not in NOT_MODS and not named:
            kinds = [(by_mod.get(mod, 0.0), label) for label, (_, by_mod) in parts.items() if label not in (IDLE, SWAP)]
            kinds.sort(reverse=True)
            most = ", ".join(f"{label} {_pct(ms, whole).strip()}" for ms, label in kinds[:2] if ms >= whole * 0.03)
            warn.append(
                f"{_mod_name(mod)} takes {_pct(value, whole).strip()} {of}, library calls it makes included"
                + (f": {most}" if most else "")
            )
    if thread not in ("server thread", "client thread"):
        return
    if shown and whole - known >= whole * 0.03:
        shown.append(f"other work {_pct(whole - known, whole).strip()}")
    if shown:
        info.append(f"Where the {thread} goes: {'; '.join(shown)}")
    if p.ticked:  # slow ticks have no time between ticks to measure
        return
    idle = parts.get(IDLE, (0.0, {}))[0]
    if p.client:  # a client always runs as fast as it may: no headroom is no problem
        if idle >= whole * 0.05:
            info.append(
                f"The client thread waits {_pct(idle, whole).strip()} of the time for the next frame (frame limit"
                " or vsync): the CPU is not what limits the frame rate"
            )
    elif idle < whole * 0.05:
        warn.append(f"The {thread} is busy {100 - 100 * idle / whole:.0f}% of the time: no headroom left")
    else:
        info.append(f"The {thread} waits {_pct(idle, whole).strip()} of the time between ticks (headroom)")


def _saving_findings(p: Profile, view: View, total: float, by: str, warn: list[str]) -> None:
    """Saves small in total but long at once. Plain Forge saves every 900 ticks; Bukkit servers have their own period,
    and one long save in a whole profile (/save-all, a backup) says nothing about each autosave."""
    minutes = [d.get("world saving", 0.0) for d in parts_by_window(view)] or [total]
    ticks = sum(w.ticks for w in p.windows) or p.ticks  # a long profile only keeps its last hour
    if not hybrid_server(p) and 2 * sum(ms > 0 for ms in minutes) >= len(minutes):
        each = sum(minutes) / (ticks / AUTOSAVE_TICKS) if ticks >= 2 * AUTOSAVE_TICKS else 0.0
        if each >= 250:
            warn.append(
                f"Each autosave (every 45 s) takes about {ms_text(each)} on the server thread{by}: a stutter each"
            )
        return
    worst = max(range(len(minutes)), key=lambda i: minutes[i])
    if minutes[worst] >= 1000:
        w = p.windows[worst] if worst < len(p.windows) else None
        when = minute_text(p, w) if w else "during the profile"
        said = f"{ms_text(minutes[worst])}"
        froze = next((f"A tick took {ms_text(ms)} {when}" for f, ms in freezes(p) if f is w), None)
        same = next((i for i, text in enumerate(warn) if froze and text.startswith(froze)), None)
        if same is not None and minutes[worst] >= 0.7 * w.mspt_max:  # the save is that freeze
            warn[same] += f", world saving {said} of that minute{by}"
        else:
            warn.append(f"World saving took {said} {when}{by}")


def tick_paused(p: Profile, thread: Thread) -> bool:
    """A long tick with far fewer samples than its length should give: the profiler did not run either."""
    length = sum(thread.times)
    return length >= 500 and 0 < thread.samples * p.interval_us / 1000 < 0.25 * length


PAUSED = "the whole process was most likely paused (machine suspended or snapshotted, a stalled disk, swapping)"


def tick_cause(p: Profile, tick: SlowTick) -> str:
    """What a slow tick with a call tree mostly did: "backups 82% (ServerUtilities), sleeping in ... 72%"."""
    thread = next((t for t in p.tick_threads[1:] if t.tick == tick.start), None)
    if thread is None or tick.gc >= 0.5 * tick.duration:
        return ""
    if tick_paused(p, thread):
        return f"only {thread.samples} samples, so {PAUSED}"
    view = View(p, thread)
    out = []

    def share(ms: float) -> str:
        return f"{100 * ms / view.whole:.0f}%"

    parts = {label: found for label, found in tick_parts(view).items() if label != IDLE}
    label, (ms, by_mod) = max(parts.items(), key=lambda kv: kv[1][0], default=("", (0.0, {})))
    mods = {m: v for m, v in view.own_by_package().items() if m not in NOT_MODS}
    if ms >= 0.3 * view.whole:
        main = max(by_mod, key=lambda m: by_mod[m], default="")
        by = f" (mostly {_mod_name(main)})" if main and by_mod[main] >= 0.5 * ms else ""
        out.append(f"{label} {share(ms)}{by}")
    elif mods and (top := max(mods, key=lambda m: mods[m])) and mods[top] >= 0.3 * view.whole:
        out.append(f"{_mod_name(top)} {share(mods[top])}")
    waits = {k: v for k, v in view.own_by_method().items() if k.startswith(("sleeping in", "waiting for another"))}
    wait = max(waits, key=lambda k: waits[k], default="")
    if wait and waits[wait] >= 0.2 * view.whole:
        out.append(f"{wait} {share(waits[wait])}")
    return ", ".join(out)


CHURN_SHARE = 0.02  # of the server thread: loading and unloading chunks below this is not worth a warning


def churn_share(p: Profile) -> float:
    """How much of the server thread loads and unloads chunks, new chunks' generation left out."""
    if not p.threads or p.mode != "execution":
        return 0.0
    view = View.of(p)
    loads = ("ChunkProviderServer.loadChunk", "ChunkProviderServer.func_73158_c")
    loading = sum(ms for key, ms in view.total_by_method().items() if key.endswith(loads))
    parts = tick_parts(view)
    loading -= parts.get("world generation", (0.0, {}))[0]
    return (max(0.0, loading) + parts.get("chunk unloading", (0.0, {}))[0]) / view.whole


def _save_reason(p: Profile, saves: list[SlowTick], costly_churn: bool) -> str:
    """What makes the world save's ticks long."""
    churn = p.chunk_loads.chunks if p.chunk_loads else []
    if costly_churn and any(
        KNOWN_CAUSES.get(cause, "").startswith("world save") for c in churn for cause, _ in c.unload_causes
    ):
        return (
            ' It unloads every chunk no player is near, and something loads them again (see Chunk loads: "unloads'
            ' queued by WorldServer.saveAllChunks"); chunk loaders on those chunks stop that churn'
        )
    starts = {t.start for t in saves}
    whole, saving, mods = 0.0, 0.0, defaultdict(float)
    for thread in p.tick_threads[1:]:
        if thread.tick not in starts or tick_paused(p, thread):
            continue
        view = View(p, thread)
        ms, by_mod = tick_parts(view).get("world saving", (0.0, {}))
        whole, saving = whole + view.whole, saving + ms
        for mod, v in by_mod.items():
            mods[mod] += v
    if saving >= 0.3 * whole > 0:
        by = f" (mostly {top})" if (top := top_mods_text(mods, whole)) else ""
        return (
            f" Writing the changed chunks is {100 * saving / whole:.0f}% of those with a call tree{by}: loaded machines"
            " change their chunks all the time, so fewer loaded chunks make it shorter"
        )
    return " Writing the changed chunks takes that long: a slow disk, many changed chunks, or a mod's save code"


def findings(p: Profile, view: View | None) -> list[Finding]:
    """What stands out for a GTNH server or client, by rules of thumb: problems first, then notes.

    view is None for a health report, which has no threads."""
    if view is None:
        return _findings(p, None)
    if "findings" not in view.memo:
        view.memo["findings"] = _findings(p, view)
    return list(view.memo["findings"])


RECORD_SLOW = "; to see what they do, record only the slow ones: /spark profiler start --only-ticks-over 500"


def _findings(p: Profile, view: View | None) -> list[Finding]:
    warn: list[str] = []
    info: list[str] = []
    game = "client" if p.client else "server"

    windows = [w for w in p.windows if w.ticks]
    if not p.client:
        _startup_findings(p, windows, warn, info)
    frozen = [] if _slow_ticks_known(p) else freezes(p)  # SparkNH's slow ticks name those ticks themselves
    starting = any(f"{ms_text(frozen[0][1])} tick" in text for text in warn) if frozen else False
    if len(frozen) >= 3:  # not a one-off: say how to see what those ticks do
        slowest, top = max(frozen, key=lambda f: f[1])
        warn.append(
            f"Ticks over 1 s in {len(frozen)} of {len(windows)} minutes (the worst {ms_text(top)},"
            f" {minute_text(p, slowest)}): they recur{'' if p.ticked else RECORD_SLOW}"
        )
    elif frozen and not starting:
        slowest, top = max(frozen, key=lambda f: f[1])
        warn.append(f"A tick took {ms_text(top)} {minute_text(p, slowest)}: the {game} froze")
    elif p.mspt.get("max", 0) >= 1000 and not any(w.mspt_max >= 1000 for w in windows):
        warn.append(f"A tick took {ms_text(p.mspt['max'])} in the last minute: the {game} froze")  # in no minute
    seconds = p.duration_ms / 1000
    if p.ticks and seconds >= 10 and p.ticks / seconds < 18:
        rate = p.ticks / seconds
        warn.append(f"Only {p.ticks} ticks in {span_text(p.duration_ms)}: about {rate:.1f} TPS during the profile")
    elif windows and not p.client:
        lowest = min(windows, key=lambda w: w.tps)
        lost = (1 - lowest.tps / 20) * 60_000
        if 0 < lowest.tps < 18 and _frozen_near(p, lowest) < 0.4 * lost:  # else a freeze that is told already
            warn.append(f"TPS fell to {lowest.tps:.1f} {minute_text(p, lowest)} (20 is full speed)")
    if p.mspt.get("median", 0) >= 50:
        warn.append(f"Median tick {p.mspt['median']:.0f} ms: over the 50 ms a tick may take, so TPS is below 20")
    elif p.mspt.get("p95", 0) >= 50:
        info.append(f"1 tick in 20 takes over 50 ms (p95 {p.mspt['p95']:.0f} ms): short stutters")
    _metric_findings(p, warn, info)

    during = any(g.collections for g in p.gc.values())
    for gc_name, g in (p.gc if during else p.gc_since_start).items():
        if not (g.collections and pauses_game(gc_name) and g.avg_ms >= 200):
            continue
        if lone_gc(g, during):
            info.append(
                f"GC {gc_name}: one collection since start, {ms_text(g.avg_ms)}; most likely while the world loaded"
                " (Minecraft asks for one then), harmless once"
            )
        else:
            warn.append(
                f"GC {gc_name}: {g.collections} collections {'during the profile' if during else 'since start'},"
                f" {ms_text(g.avg_ms)} each on average; the {game} stops for each one"
            )
    if p.heap_max and p.heap_max < 4 * GIB:
        warn.append(f"Max heap {bytes_text(p.heap_max)}: GTNH usually needs 6 GiB or more (-Xmx)")
    if p.heap_max and p.old_gen_live >= 0.8 * p.heap_max:
        warn.append(
            f"After the last GC {bytes_text(p.old_gen_live)} of {bytes_text(p.heap_max)} was still in use:"
            " memory is nearly full (raise -Xmx, or look for a leak with /spark heapsummary)"
        )
    if "32-Bit" in p.jvm:
        warn.append("32-bit Java: the heap can't grow past about 2-3 GiB; install a 64-bit Java")
    if 0 < p.cpu_threads <= 2:
        warn.append(f"Only {p.cpu_threads} CPU thread(s): the game shares them with GC, chunk saving and networking")
    if p.cpu_system[0] >= 0.9 and p.cpu_process[0] < 0.6 * p.cpu_system[0]:
        warn.append(
            f"The machine's CPU is {100 * p.cpu_system[0]:.0f}% busy but the game uses only"
            f" {100 * p.cpu_process[0]:.0f}%: something else is using it"
        )
    # Windows reports its page file in a way that reads as tens of GB in use on healthy machines: left out.
    # Linux moves idle pages to swap even with RAM to spare: it only tells of a shortage when RAM is full too.
    ram_full = p.ram_total and p.ram_used >= 0.9 * p.ram_total
    if p.swap_used >= 256 * 2**20 and ram_full and not p.os.startswith("Windows"):
        warn.append(f"{bytes_text(p.swap_used)} of swap in use: the machine may be short on RAM")
    if p.disk_total and p.disk_total - p.disk_used < 10e9:
        warn.append(f"Only {bytes_text(p.disk_total - p.disk_used)} free on the disk: saves and backups may fail")
    hybrid = hybrid_server(p)
    if hybrid and view:
        share = sum(v for mod, v in view.own_by_package().items() if mod in HYBRID) / view.whole
        info.append(f"{hybrid} (Bukkit on Forge): its code and Bukkit's take {100 * share:.1f}% of the server thread")
    elif any(word.startswith("1.8") for word in p.java.split()):  # a Bukkit on Forge server runs only on Java 8
        info.append("Java 8: GTNH runs better on Java 17 or newer")

    if view and p.lock:
        _lock_findings(p, view, warn, info)
    elif view and not p.allocation:
        _thread_findings(p, view, warn, info)

    busiest = max(p.chunks, key=lambda c: c.total, default=None)
    dropped = p.entity_counts.get("Item", 0)
    if busiest and dropped >= 500 and 50 <= busiest.total < 2 * busiest.counts.get("Item", 0):
        c = busiest
        warn.append(
            f"{dropped} dropped items on the ground, {c.counts['Item']} of them in one chunk, {c.world}"
            f" x {c.x * 16 + 8} z {c.z * 16 + 8}"
        )
        dropped = 0
    elif busiest and busiest.total >= 50:
        c = busiest
        warn.append(
            f"{c.total} entities in one chunk, {c.world} x {c.x * 16 + 8} z {c.z * 16 + 8}"
            f" ({counts_text(c.counts, 3)}): a mob farm or items piling up"
        )
    if dropped >= 500:
        warn.append(f"{dropped} dropped items on the ground")
    churn = p.chunk_loads.chunks[0] if p.chunk_loads and p.chunk_loads.chunks else None
    churned = churn_share(p) if churn else 0.0
    if churn and churn.loads >= CHURN_LOADS:
        where = f"{churn.world} x {churn.x * 16 + 8} z {churn.z * 16 + 8}"
        by = f" by {causes_text(churn, p.class_sources, 2)}" if churn.causes else ""
        unloads = (
            f", its unloads queued by {causes_text(churn, p.class_sources, 1, True)}" if churn.unload_causes else ""
        )
        more = p.chunk_loads.churning - 1
        others = f"; {more} more chunks loaded {p.chunk_loads.min_loads}+ times" if more else ""
        cost = f"; loading and unloading chunks takes {100 * churned:.1f}% of the server thread" if p.threads else ""
        text = f"A chunk was loaded {churn.loads} times, {where}{by}{unloads}{others}{cost}"
        (warn if churned >= CHURN_SHARE else info).append(text)
    st = p.slow_ticks
    worst = max(st.listed, key=lambda t: t.duration) if st and st.listed else None
    if worst and worst.duration >= TICK_SPIKE_MS:
        spikes = sum(n for lo, n in st.buckets if lo >= TICK_SPIKE_MS) or 1
        gc = f", GC {ms_text(worst.gc)} of it" if worst.gc else ""
        cause = f": {cause}" if (cause := tick_cause(p, worst)) else ""
        when = f"{slow_tick_when(p, worst)}{gc}"
        if spikes == 1:
            warn.append(f"A tick took {ms_text(worst.duration)} {when}{cause or f': the {game} froze'}")
        else:
            how = "" if p.ticked or p.tick_threads or spikes < 3 else RECORD_SLOW
            warn.append(f"{spikes} ticks of 1 s or more, the longest {ms_text(worst.duration)} {when}{cause}{how}")
    measured = bool(st and any(t.measured for t in st.listed))
    saved = measured_saves(st) if measured else []
    if saved:
        typical = sorted(t.duration for t in saved)[len(saved) // 2]
        period = "" if hybrid else "; it runs every 900 ticks"
        warn.append(
            f"{len(saved)} of the long ticks ran Minecraft's world save (measured{period}), typically"
            f" {ms_text(typical)}.{_save_reason(p, saved, churned >= CHURN_SHARE)}"
        )
    elif not measured and st and not p.client and (saves := save_rhythm(st)):
        every = (saves[-1] - saves[0]) / (len(saves) - 1)
        warn.append(
            f"The long ticks come every {span_text(round(every))} ({len(saves)} times, from {span_text(saves[0])}):"
            f" Minecraft's world save, every 900 ticks.{_save_reason(p, [], churned >= CHURN_SHARE)}"
        )
    if st and not p.client and (r := tick_rhythm(st)):
        ticks = round(r.every / 50)
        cause = (
            " Mods run timers like that per machine, counted from when its chunk loaded, so machines loaded together"
            " (chunk loaders at server start) all fire in the same tick"
        )
        flush = view.total_by_method().get(ME_OUTPUT_FLUSH, 0.0) if view else 0.0
        if view and flush >= 0.01 * view.whole and ticks >= 38:
            of = f"of the {view.thread.name.lower()}'s time"
            if p.ticked or view.thread in p.tick_threads:
                of = "of the slow ticks" if view.thread.tick < 0 else "of that tick"
            cause = (
                " GregTech's ME output buses and hatches (MTEHatchOutputMEBase.flushCachedStack,"
                f" {_pct(flush, view.whole).strip()} {of}) push their contents into AE2 every"
                " refresh interval + 1 tick (41 by default), counted from when their chunk loaded: those loaded"
                " together (chunk loaders at server start) push in the same tick. A longer interval in the hatch GUI"
                " makes the stutter rarer"
            )
        warn.append(
            f"A long tick every {r.every / 1000:.3g} s, about {ticks} ticks at 20 TPS ({r.beats} of the {r.gaps} gaps"
            f" between ticks of {RHYTHM_SPIKE_MS} ms or more; typically"
            f" {ms_text(r.typical)}): something runs on a fixed interval.{cause}"
        )
    if st and st.slow_gc >= 1000 and st.slow_gc >= 0.5 * st.slow_time:
        warn.append(
            f"GC pauses are {_pct(st.slow_gc, st.slow_time).strip()} of the time in slow ticks ({ms_text(st.slow_gc)}):"
            " the heap may be too small, or the collector a poor fit"
        )
    dense = max(p.tiles.chunks if p.tiles else [], key=lambda c: c.ticking, default=None)
    if dense and dense.ticking >= TICKING_TILES_IN_A_CHUNK:
        c = dense
        most = ", ".join(f"{tile_type_text(x.name, p.class_sources)} {x.ticking}" for x in c.types[:3])
        where = f"{c.world} x {c.x * 16 + 8} z {c.z * 16 + 8}"
        note = forced_note(forced_lookup(p), c.world, c.x, c.z)
        info.append(f"{c.ticking} ticking tile entities in one chunk, {where} ({most}){note}")
    fc = p.forced
    if fc and fc.chunks >= FORCED_CHUNKS and fc.entries:
        e = fc.entries[0]  # expected on a GTNH server: a note, not a problem
        info.append(f"{fc.chunks} chunks kept loaded by chunk loaders, most by {e.mod} ({e.chunks} in {e.world})")
    return [Finding("warn", t) for t in warn] + [Finding("info", t) for t in info]


def findings_lines(found: list[Finding]) -> list[str]:
    if not found:
        return []
    lines = ["\n## Findings (rules of thumb: check them against the numbers below)"]
    return lines + [f"[{f.level}] {f.text}" for f in found]


def summary(
    p: Profile, name: str, thread: str | None = None, windows: list[int] | None = None, top_n: int = 15,
    min_pct: float = 1.0, max_lines: int = 60, fold: bool = True,
) -> str:  # fmt: skip
    if p.health:
        hour = last_hour(p.metrics, 0, p.end, "the report", p.client, p.heap_max)
        found = findings_lines(findings(p, None))
        lines = header(p, name) + found + hour + timeline(p) + entities(p) + tile_entities(p) + forced_chunks(p)
        return "\n".join(lines + chunk_loads(p))
    hour = last_hour(p.metrics, p.start, p.end, "the profile", p.client, p.heap_max)
    view = View.of(p, thread, windows)
    lines = header(p, name) + findings_lines(findings(p, view)) + timeline(p) + slow_ticks(p) + hour + entities(p)
    lines += tile_entities(p) + forced_chunks(p) + chunk_loads(p)
    threads = busiest_threads(p)
    if len(threads) > 1:
        weights = [(t, sum(t.times)) for t in threads]
        all_time = sum(w for _, w in weights) or 1
        listed = ", ".join(f"{t.name} {_pct(w, all_time).strip()}" for t, w in weights[:8])
        lines.append(f"\nThreads: {listed}")
    if windows:
        lines.append(f"\nOnly window(s) {', '.join(map(str, windows))} below.")
    lines += thread_report(view, top_n, min_pct, max_lines, fold)
    lines.append(
        "\nNext: `tree SRC METHOD` for what a method calls, `callers SRC METHOD` for who calls it,"
        " --window ID for one minute, --thread NAME for another thread."
    )
    return "\n".join(lines)


def focus_report(
    p: Profile, name: str, method: str, up: bool, thread: str | None = None, windows: list[int] | None = None,
    min_pct: float = 0.5, max_lines: int = 80, fold: bool = True,
) -> str:  # fmt: skip
    view = View.of(p, thread, windows)
    starts = view.matches(method)
    if not starts:
        raise ProfileError(f"no frame matching {method!r} in thread {view.thread.name}")
    keys = sorted({view.thread.frames[i].key for i in starts})
    tree = (callers if up else callees)(view, starts, fold)
    what = "Who calls" if up else "What is called by"
    lines = [f"# {what} {method!r} in {name}, thread {view.thread.name}"]
    lines.append(f"Matched {len(keys)} method(s): {', '.join(keys[:6])}{' ...' if len(keys) > 6 else ''}")
    lines.append(f"Their total: {_pct(tree.total, view.whole).strip()} of the thread, {amount(p, tree.total)}")
    if up:
        lines.append("Read downwards: the method, then < its caller, < that caller's caller, and so on")
    lines.append("")
    lines += tree_lines(view, tree, min_pct, max_lines, up=up)
    return "\n".join(lines)


# --- heap summaries ------------------------------------------------------------------------------------------


def heap_owner(cls: str) -> str:
    """Who a class in memory belongs to; arrays count for their element type, primitive arrays for java."""
    base = cls.split("[", 1)[0]
    return "java" if "." not in base else package_of(base)


def heap_header(h: Heap, name: str, what: str = "heap summary") -> list[str]:
    mc = f", Minecraft {h.minecraft}" if h.minecraft else ""
    spark_version = f", spark {spark_text(h)}" if spark_text(h) else ""
    pack = f", GTNH {h.pack}" if h.pack else ""
    lines = [f"# spark {what} {name}: {h.platform} {h.platform_version}{pack}{mc}{spark_version}"]
    lines += newer_data_note(h)
    memory = []
    if h.heap_total:
        heap = f"heap {bytes_text(h.heap_used)} used, {bytes_text(h.heap_total)} allocated"
        memory.append(heap + (f", {bytes_text(h.heap_max)} max" if h.heap_max else ""))
    if _gc_text(h.gc):
        memory.append(f"GC {_gc_text(h.gc)}")
    if memory:
        lines.append(f"Memory: {'; '.join(memory)}; players {h.players}")
    return lines


def heap_by_owner(entries: Iterable[HeapEntry]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for e in entries:
        totals = out[heap_owner(e.cls)]
        totals[0] += e.size
        totals[1] += e.instances
    return out


@dataclass
class KeptAlive:
    """A class of tile entities, entities, chunks or worlds with more objects in memory than the loaded worlds hold."""

    kind: str  # "tile entity", "entity", "chunk" or "world"
    cls: str
    in_memory: int
    in_worlds: int
    size: int  # bytes of the extra objects themselves, an estimate from the class's average

    @property
    def extra(self) -> int:
        return self.in_memory - self.in_worlds


KEPT_ALIVE_MIN = 100  # extra objects of one class before it counts; one extra world is enough


def kept_alive(h: Heap) -> list[KeptAlive]:
    """The classes kept alive outside the loaded worlds (after their chunk or world unloaded), biggest first.

    A class counts when memory holds at least twice what the worlds hold and 100 more, or any extra world.
    """
    if h.world_objects is None:
        return []
    in_memory = {e.cls: e for e in h.entries}
    out = []
    for kind, counts in h.world_objects.kinds():
        for cls, in_worlds in counts.items():
            e = in_memory.get(cls)
            if e is None or not e.instances:
                continue
            extra = e.instances - in_worlds
            if extra >= 1 if kind == "world" else extra >= max(KEPT_ALIVE_MIN, in_worlds):
                out.append(KeptAlive(kind, cls, e.instances, in_worlds, e.size * extra // e.instances))
    return sorted(out, key=lambda k: -k.size)


def world_held_text(wo: WorldObjects) -> str:
    """ "126,828 tile entities, 118 entities, 3,132 chunks, 56 worlds": what the loaded worlds hold."""
    held = [
        ("tile entities", wo.tile_entities),
        ("entities", wo.entities),
        ("chunks", wo.chunks),
        ("worlds", wo.worlds),
    ]
    return ", ".join(f"{sum(c.values()):,} {what}" for what, c in held)


def kept_alive_section(h: Heap, top_n: int = 25) -> list[str]:
    wo = h.world_objects
    if wo is None:
        if 0 < h.sparknh_data < 2:
            return ["\n## Kept alive outside the worlds: not recorded (SparkNH before data version 2)"]
        if h.sparknh_data >= 2:
            return [f"\n## Kept alive outside the worlds: {NOT_COUNTED}"]
        return []
    lines = [
        "\n## Kept alive outside the worlds (SparkNH counts what the loaded worlds hold, by class)",
        f"The loaded worlds hold {world_held_text(wo)}.",
    ]
    rows = kept_alive(h)
    if not rows:
        lines.append("Memory holds no more of them than that (small differences aside): no sign of a leak.")
        return lines
    lines.append(f"{'extra':>9}  {'in memory':>10}  {'in worlds':>9}  {'size':>8}  class  [mod]")
    for k in rows[:top_n]:
        lines.append(
            f"{k.extra:>9,}  {k.in_memory:>10,}  {k.in_worlds:>9,}  {bytes_text(k.size):>8}  {k.cls} ({k.kind})"
            + _heap_tag(k.cls)
        )
    lines.append(
        "These most likely belong to chunks or worlds that unloaded but are still referenced, so they can't be freed:"
        " a leak. Size counts the objects alone; what they hold (a tile entity's network, a chunk's blocks, a whole"
        " world) comes on top. To see what holds them, open a heap dump (/spark heapdump) in Eclipse MAT: Path to GC"
        " roots on one of them."
    )
    return lines


# SparkNH 2 counts world objects on servers and on clients connected to one; in single player the heap holds the
# integrated server's worlds too, which the client can't count.
NOT_COUNTED = "not counted (single player, or no world loaded)"


def _heap_tag(cls: str) -> str:
    """ "  [Applied Energistics 2]" after a class from a mod, "" for Java, Minecraft and Forge."""
    owner = heap_owner(cls)
    return f"  [{_mod_name(owner)}]" if owner not in NOT_MODS else ""


def heap_report(h: Heap, name: str, top_n: int = 25) -> str:
    total = h.size or 1
    lines = heap_header(h, name)
    objects = sum(e.instances for e in h.entries)
    lines.append(f"Live objects: {objects:,} in {len(h.entries):,} classes, {bytes_text(h.size)}")
    lines += last_hour(h.metrics, 0, h.generated, "the summary", heap_max=h.heap_max)
    lines += kept_alive_section(h, top_n)
    lines.append(f"\n## Biggest classes (of {len(h.entries):,})")
    lines.append(f"{'size':>8}  {'share':>6}  {'objects':>11}  class  [mod]")
    for e in sorted(h.entries, key=lambda e: -e.size)[:top_n]:
        lines.append(f"{bytes_text(e.size):>8}  {_pct(e.size, total)}  {e.instances:>11,}  {e.cls}{_heap_tag(e.cls)}")
    lines.append("\n## By mod (arrays count for their element type)")
    for owner, (size, count) in sorted(heap_by_owner(h.entries).items(), key=lambda kv: -kv[1][0])[:top_n]:
        lines.append(f"{bytes_text(size):>8}  {_pct(size, total)}  {count:>11,}  {_mod_name(owner)}")
    lines.append(
        "\nbyte[], int[], Object[] and String are shared by everything, so they rarely point at a culprit; a"
        " class from a mod with far more objects than expected does. A leak shows as growth: take a second"
        " summary later and compare them."
    )
    return "\n".join(lines)


def heap_compare(a: Heap, a_name: str, b: Heap, b_name: str, top_n: int = 25) -> str:
    """What grew in memory from summary a to summary b (taken later)."""
    deltas = heap_deltas(a, b)
    lines = heap_header(b, f"{a_name} -> {b_name}", "heap growth")
    if a.generated and b.generated:
        lines.append(f"Taken {span_text(b.generated - a.generated)} apart")
    if heap_restarted(a, b):
        lines.append(RESTARTED.format(up=span_text(b.uptime_ms)))
    hint = "" if heap_restarted(a, b) else " Growth between two summaries points at leaks; one moment can be noise."
    lines.append(
        f"Live objects: {bytes_text(a.size)} -> {bytes_text(b.size)} ({'+' if b.size >= a.size else '-'}"
        f"{bytes_text(abs(b.size - a.size))}).{hint}"
    )
    lines.append("\n## Grew the most")
    lines.append(f"{'+size':>9}  {'+objects':>11}  {'now':>8}  class  [mod]")
    for cls, size, count, new in sorted(deltas, key=lambda d: -d[1])[:top_n]:
        if size <= 0:
            break
        now = bytes_text(new.size) if new else "gone"
        lines.append(f"{'+' + bytes_text(size):>9}  {count:>+11,}  {now:>8}  {cls}{_heap_tag(cls)}")
    lines.append("\n## By mod")
    changes = heap_owner_deltas(a, b)
    for owner, (size, _) in sorted(changes.items(), key=lambda kv: -abs(kv[1][0]))[:15]:
        if size:
            lines.append(f"{'+' if size > 0 else '-'}{bytes_text(abs(size)):>8}  {_mod_name(owner)}")
    return "\n".join(lines)


def heap_deltas(a: Heap, b: Heap) -> list[tuple[str, int, int, HeapEntry | None]]:
    """Per class, from a to b: (class, size change, object count change, its entry in b or None when gone)."""
    before = {e.cls: e for e in a.entries}
    after = {e.cls: e for e in b.entries}
    out = []
    for cls in before.keys() | after.keys():
        old, new = before.get(cls), after.get(cls)
        size = (new.size if new else 0) - (old.size if old else 0)
        count = (new.instances if new else 0) - (old.instances if old else 0)
        out.append((cls, size, count, new))
    return out


def heap_owner_deltas(a: Heap, b: Heap) -> dict[str, tuple[int, int]]:
    """Per mod, from a to b: (size change, object count change)."""
    old, new = heap_by_owner(a.entries), heap_by_owner(b.entries)
    return {
        o: (new.get(o, [0, 0])[0] - old.get(o, [0, 0])[0], new.get(o, [0, 0])[1] - old.get(o, [0, 0])[1])
        for o in old.keys() | new.keys()
    }


RESTARTED = (
    "The game restarted in between (up {up} when the later one was taken): these are two separate starts, so the"
    " differences are not growth. For a leak, compare two summaries of the same run."
)


def heap_restarted(a: Heap, b: Heap) -> bool:
    """b (the later one) was taken by a game started after a was taken."""
    return bool(a.generated and b.generated and b.uptime_ms and b.uptime_ms < b.generated - a.generated)


def heap_in_order(a: tuple[Heap, str], b: tuple[Heap, str]) -> tuple[tuple[Heap, str], tuple[Heap, str]]:
    """The earlier summary first, by when each was taken (as given when one does not say)."""
    return (b, a) if a[0].generated and b[0].generated and b[0].generated < a[0].generated else (a, b)
