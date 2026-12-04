"""spark.py reads upload fields by number: check every read against the schemas it has to understand.

data/spark_proto/upstream: lucko/spark spark-common/src/main/proto/spark (8eef91a), what any spark build sends.
data/spark_proto/sparknh: GTNewHorizons/sparkNH src/main/proto/spark (algent/next),
whose extra fields are 1000 and up.
Copy them again when either changes its schema; the test then names each read that no longer fits.
"""

import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from test_spark import (
    LEAKY_HEAP,
    LEAKY_WORLD,
    START,
    chunk_load_stats,
    forced_stats,
    gtnh_profile,
    health_bytes,
    heap_bytes,
    measured_ticks,
    metrics_bytes,
    profile_bytes,
    str_map,
    tick_trees,
    tile_stats,
)

from sparknh_reader import spark

PROTO = Path(__file__).parent / "data" / "spark_proto"
FIRST_EXTENSION = 1000
INTS = {"int32", "int64", "uint32", "uint64", "bool"}  # what _Msg.int decodes: plain varints, no zigzag
SCALARS = INTS | {"double", "float", "string", "bytes", "sint32", "sint64"}
SCALARS |= {"fixed32", "fixed64", "sfixed32", "sfixed64"}
GETTERS = {  # _Msg getter -> (repeated field, kind of field)
    "int": (False, "int"),
    "double": (False, "double"),
    "float": (False, "float"),
    "str": (False, "string"),
    "msg": (False, "message"),
    "msgs": (True, "message"),
    "doubles": (True, "double"),
    "floats": (True, "float"),
    "sints": (True, "sint32"),
    "ints": (True, "int"),
    "strs": (True, "string"),
}
_TOKEN = re.compile(r'//[^\n]*|"[^"]*"|[A-Za-z_][\w.]*|\d+|[{}<>;=,\[\]]')


@dataclass(frozen=True)
class Field:
    type: str  # a scalar, or an enum or message by its full name (Outer.Inner)
    repeated: bool


@dataclass
class Schema:
    messages: dict[str, dict[int, Field]] = field(default_factory=dict)
    enums: set[str] = field(default_factory=set)

    def kind(self, type_: str) -> str:
        if type_ in INTS or type_ in self.enums:
            return "int"
        return "message" if type_ in self.messages else type_

    def misfit(self, msg: str, n: int, getter: str) -> str | None:
        f = self.messages.get(msg, {}).get(n)
        if f is None:
            return "is not in it"
        repeated, kind = GETTERS[getter]
        if (f.repeated, self.kind(f.type)) != (repeated, kind):
            return f"is {'repeated ' if f.repeated else ''}{f.type} there"
        return None


@cache
def schema(name: str) -> Schema:
    out = Schema()
    pending: list[tuple[str, int, str, str, bool]] = []  # message, number, scope, type as written, repeated
    for path in sorted((PROTO / name).glob("*.proto")):
        tokens = [t for t in _TOKEN.findall(path.read_text()) if not t.startswith("//")]
        scope: list[str] = []
        i = 0
        while i < len(tokens):
            t = tokens[i]
            if t in ("syntax", "package", "import", "option", "reserved"):
                i = tokens.index(";", i) + 1
            elif t == "message":
                scope.append(tokens[i + 1])
                out.messages[".".join(scope)] = {}
                i += 3
            elif t == "enum":
                out.enums.add(".".join([*scope, tokens[i + 1]]))
                i = tokens.index("}", i) + 1
            elif t == "}":
                scope.pop()
                i += 1
            elif t == "map":  # map < K , V > name = N ;
                msg, key, value, name_, n = ".".join(scope), tokens[i + 2], tokens[i + 4], tokens[i + 6], tokens[i + 8]
                entry = f"{msg}.<{name_} entry>"
                out.messages[entry] = {}
                pending += [(entry, 1, msg, key, False), (entry, 2, msg, value, False)]
                out.messages[msg][int(n)] = Field(entry, True)
                i = tokens.index(";", i) + 1
            else:  # [repeated|optional] type name = N [options] ;
                repeated = t == "repeated"
                if t in ("repeated", "optional"):
                    i += 1
                type_, eq, n = tokens[i], tokens[i + 2], tokens[i + 3]
                assert eq == "=" and n.isdigit(), f"{path.name}: can't read the field at {tokens[i : i + 5]}"
                pending.append((".".join(scope), int(n), ".".join(scope), type_, repeated))
                i = tokens.index(";", i) + 1
    for msg, n, scope, type_, repeated in pending:
        out.messages[msg][n] = Field(_resolve(out, scope, type_.removeprefix("spark.")), repeated)
    return out


def _resolve(s: Schema, scope: str, type_: str) -> str:
    if type_ in SCALARS:
        return type_
    parts = scope.split(".")
    for depth in range(len(parts), -1, -1):
        full = ".".join([*parts[:depth], type_])
        if full in s.messages or full in s.enums:
            return full
    raise AssertionError(f"unknown type {type_} in {scope}")


def reads(monkeypatch, uploads: list[tuple[str, object, bytes]]) -> set[tuple[str, int, str]]:
    """Every (message, field, getter) the reader uses on these uploads, typed by walking SparkNH's schema."""
    known = schema("sparknh")
    typed: dict[int, tuple[spark._Msg, str]] = {}  # keeps each message alive, so its id stays its own
    seen: set[tuple[str, int, str]] = set()
    root: list[tuple[bytes, str]] = []
    init = spark._Msg.__init__

    def traced_init(msg, buf):
        init(msg, buf)
        if root and buf is root[0][0]:
            typed[id(msg)] = (msg, root[0][1])

    def tracer(getter: str):
        orig = getattr(spark._Msg, getter)

        def traced(msg, n):
            entry = typed.get(id(msg))
            if not entry or entry[0] is not msg:
                return orig(msg, n)
            seen.add((entry[1], n, getter))
            if (why := known.misfit(entry[1], n, getter)) and n in msg.raw:  # it would decode garbage or crash
                raise AssertionError(f"{entry[1]} field {n}, read with _Msg.{getter}: {why} (SparkNH schema)")
            out = orig(msg, n)
            f = known.messages.get(entry[1], {}).get(n)
            if f and f.type in known.messages and getter in ("msg", "msgs"):
                for child in out if getter == "msgs" else [out]:
                    typed[id(child)] = (child, f.type)
            return out

        return traced

    monkeypatch.setattr(spark._Msg, "__init__", traced_init)
    for getter in GETTERS:
        monkeypatch.setattr(spark._Msg, getter, tracer(getter))
    for root_type, parse, data in uploads:
        root[:] = [(data, root_type)]
        parse(data)
    return seen


def problems(seen: set[tuple[str, int, str]]) -> list[str]:
    upstream, sparknh = schema("upstream"), schema("sparknh")
    out = []
    for msg, n, getter in sorted(seen):
        own = n >= FIRST_EXTENSION or msg.split(".<")[0] not in upstream.messages  # SparkNH's own messages
        checks = [("SparkNH", sparknh)] if own else [("upstream", upstream), ("SparkNH", sparknh)]
        for name, s in checks:
            if why := s.misfit(msg, n, getter):
                out.append(f"{msg} field {n}, read with _Msg.{getter}: {why} ({name} schema)")
    return out


def test_frames_read_as_msg_would():
    sources = str_map(4, {"a.Mod;tick;()V": "amod"}) + str_map(5, {"a.Mod;3": "amod"})
    for data in (profile_bytes(sources=sources), gtnh_profile()):
        p = spark.parse(data)
        threads = spark._Msg(data).msgs(2)
        assert threads and len(threads) == len(p.threads)
        for msg, thread in zip(threads, p.threads, strict=True):
            fast = [(f.cls, f.method, f.line, f.times, f.children, f.source) for f in thread.frames]
            slow = []
            for f in msg.msgs(3):
                cls, method, line, desc = f.str(3), f.str(4), f.int(6), f.str(7)
                source = p.method_sources.get(f"{cls};{method};{desc}", "") if desc else ""
                source = source or (p.line_sources.get(f"{cls};{line}", "") if line else "")
                slow.append((spark.hidden_class(cls), method, line, f.doubles(8), f.ints(9), source))
            assert fast == slow


def test_every_field_the_reader_uses_fits_both_schemas(monkeypatch):
    sources = str_map(3, {"a.Mod": "amod"}) + str_map(4, {"a.Mod;tick;()V": "amod"}) + str_map(5, {"a.Mod;3": "amod"})
    seen = reads(
        monkeypatch,
        [
            ("SamplerData", spark.parse, profile_bytes(sources=sources)),
            (
                "SamplerData",
                spark.parse,
                gtnh_profile(
                    metrics=metrics_bytes(START, 3),
                    sparknh_data=2,
                    tiles=tile_stats(),
                    chunk_loads=chunk_load_stats(),
                    slow_ticks=measured_ticks() + tick_trees(),
                    forced=forced_stats(),
                ),
            ),
            ("HealthData", spark.parse_health, health_bytes()),
            ("HeapData", spark.parse_heap, heap_bytes([("[B", 3, 300)])),
            ("HeapData", spark.parse_heap, heap_bytes(LEAKY_HEAP, sparknh_data=2, world_objects=LEAKY_WORLD)),
        ],
    )
    # Frames are read off the wire, not through _Msg (test_frames_read_as_msg_would): their fields as declared.
    seen |= {("ThreadNode", 3, "msgs")} | {("StackTraceNode", n, g) for n, g in spark.FRAME_FIELDS.items()}
    reached = {msg for msg, _, _ in seen}
    for msg in (
        "WindowStatistics",
        "WorldStatistics.Chunk",
        "HeapEntry",
        "HealthMetadata",
        "TileEntityStatistics.Chunk",
        "ChunkLoadStatistics.Chunk",
        "SlowTickStatistics",
        "SlowTickTree",
        "ForcedChunkStatistics.Entry",
        "WorldObjects.ClassCount",
    ):
        assert msg in reached, f"the test uploads no longer reach {msg}"
    assert any(msg.startswith("Metrics.") or msg.endswith("MetricSeries") for msg in reached)
    assert problems(seen) == []


def test_mismatches_are_reported():
    assert problems({("PlatformMetadata", 2, "str"), ("PlatformMetadata", 9, "str")}) == []
    assert problems({("PlatformMetadata", 2, "int")}) == [
        "PlatformMetadata field 2, read with _Msg.int: is string there (upstream schema)",
        "PlatformMetadata field 2, read with _Msg.int: is string there (SparkNH schema)",
    ]
    assert problems({("PlatformMetadata", 1000, "int")}) == []
    assert problems({("PlatformMetadata", 1000, "str")}) == [
        "PlatformMetadata field 1000, read with _Msg.str: is int32 there (SparkNH schema)"
    ]
    assert problems({("PlatformMetadata", 1001, "int")}) == [
        "PlatformMetadata field 1001, read with _Msg.int: is not in it (SparkNH schema)"
    ]


def test_sparknh_adds_only_fields_from_1000_up():
    upstream, sparknh = schema("upstream"), schema("sparknh")
    for msg, fields in sparknh.messages.items():
        if msg not in upstream.messages:
            continue  # a message of SparkNH's own, only reachable through its extra fields
        for n, f in fields.items():
            if base := upstream.messages[msg].get(n):
                assert base == f, f"{msg} field {n} changed type"
            else:
                assert n >= FIRST_EXTENSION, f"{msg} field {n} is SparkNH's own but below {FIRST_EXTENSION}"
