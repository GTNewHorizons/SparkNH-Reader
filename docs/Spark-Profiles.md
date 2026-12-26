# Reading spark profiles

SparkNH Reader turns a [spark](https://spark.lucko.me) link, the one players paste when reporting lag, into
something you can read at a glance: an overview with the numbers that matter, browsable call trees and tables, and
a short text report that people and LLMs can both read (a few thousand tokens, no screenshots).

It reads CPU profiles (`/spark profiler`), heap summaries (`/spark heapsummary`) and health reports
(`/spark health upload`), from upstream spark and from [SparkNH](https://github.com/GTNewHorizons/sparkNH), whose
extra data the spark web viewer doesn't show. A link, its code, or a downloaded `.sparkprofile`, `.sparkheap` or
`.sparkhealth` file all work. Downloads are kept, and listed for opening again. The name and UUID of whoever
recorded a profile are left out of everything it shows.

Installing it is in the [README](../README.md).

## Desktop UI

Paste a link or a code and press Enter (or Load), or pick a saved profile from the list.

![The overview of a SparkNH profile: a busy server, over half its time in tile entities](images/spark-overview.png)

| Tab | What it shows |
|---|---|
| Overview | Cards for TPS, tick time, CPU, memory, GC pauses and the world, each with its main numbers, a coloured stripe when one looks wrong, and a sparkline of the last hour when spark sends its metrics (the profile's span shaded; hover for the values then). TPS over 20 shows as catching up: the server making up for ticks it lost. Then the findings, a bar of where the main thread's time goes (hover a part for its mods), a chart of each minute (when the profile has more than one), the machine and Java. Click a minute in the chart to show only that minute in every tab. |
| Call tree | What the thread does, as a tree with a share bar per row. Bold and `[Mod]` mark where a mod's code starts; shares of 5% and more are orange, 10% and more red; the busiest mods have a colour each (the same in every tab); Minecraft, Forge and Java frames are greyed. Type a method and press Enter, or right click a row, for what it calls or who calls it. |
| Methods, Mods | Sortable, filterable tables of own and total time. Double click a mod to list its methods. |
| Entities | By type, by world, and every chunk with entities. Double click a chunk to copy a `/tp` to it. |
| Tile entities | SparkNH reports only: the types and chunks with the most ticking tile entities (updated every tick), GregTech machines and pipes by machine. A chunk a chunk loader forces names the mod (Kept loaded by), here and in the Entities and Chunk loads tabs. Double click a chunk to copy a `/tp` to it. |
| Forced chunks | SparkNH server reports only: chunks kept loaded by chunk loaders (Forge chunk loading tickets), by mod and world, with how many tickets are for players or on entities, and the chunks themselves (up to 1024). Double click a chunk to copy a `/tp` to it. |
| Chunk loads | SparkNH profiles only: chunks loaded 4 times or more while the profile ran, with what loaded them and what queued their unloads (sampled: the first method outside Minecraft's and Forge's chunk code; Minecraft's own causes say what they mean), and the loads per world. Double click a chunk to copy a `/tp` to it. |
| Slow ticks | SparkNH profiles only: the slowest ticks of 50 ms or more (up to 500) on the profile's time line, over bands for its minutes, then each minute's count and the slowest ticks with how long GC paused the game in each. spark keeps call trees per minute, not per tick: click a minute in the chart, or double click a row, to show only that minute in every tab. |
| Memory by class | For a heap summary: every class and the total per mod, and above them the classes kept alive outside the loaded worlds (SparkNH). **Compare with** another summary to add how much each grew. |
| Text report | The report itself, which you can walk through with the keys below. |

- **Copy report for an LLM** is always at the top. It copies what the Text report tab shows.
- The thread picker switches every tab to another thread.
- The saved profiles list shows when each was recorded and downloaded. The cross deletes one (it asks first).

![The call tree of the same profile: GregTech machines, and an output bus pushing items into AE2](images/spark-call-tree.png)

### Keys

The letters are the defaults; Settings (⚙) changes them.

| Key | Action |
|---|---|
| `Enter`, double click, `t` | On a method: what it calls. On one of the worst minutes or a slow tick: only that minute |
| `c` | Who calls the method on the cursor line |
| `s` | Straight back to the summary |
| `y` | Copy the report for an LLM |
| `Esc`, `Backspace` | Step back (in the call tree: back to the whole thread) |

### Settings and updates

The ⚙ button next to Load sets the theme, the text size and the keys, adds the app to the Start menu (Windows) or
the app menu (Linux), installs or removes the skill for each coding agent, and opens the settings and saved
profiles folders. The app also looks for a newer version
at start, at most once a day, and offers it in a bar at the top; the README has the details.

## Command line

```
sparknh-reader summary https://spark.lucko.me/XXXXXXXXXX
sparknh-reader tree XXXXXXXXXX makeCrater                 # what a method calls, all call sites merged
sparknh-reader callers XXXXXXXXXX ASMEventHandler.invoke  # who calls it
sparknh-reader compare EARLIER LATER                      # two heap summaries: what grew
```

A method is any part of `Class.method`, in any case. `--help` after any command lists its options; the main ones:

| Option | Effect |
|---|---|
| `--thread NAME` | Another thread than the server (or client) thread |
| `--window ID` | Only that minute, as listed under "Worst minutes". Repeatable |
| `--min`, `--lines` | How much of the call tree to show |
| `--refresh` | Download again instead of using the saved copy |

## Reading a report

In order, a summary has:

1. **The setup:** platform and pack versions, how it was recorded (every tick, or only ticks over N ms, which
   changes what the percentages mean), TPS and tick times, memory and GC, the machine, Java and JVM arguments.
2. **Findings:** what stands out (below).
3. **Worst minutes**, numbered from 1, with the number that works with `--window`.
   **Slow ticks** (SparkNH 2 profiles): how many ticks took 50 ms or more, by length, and the slowest with their
   minute and GC pauses.
4. **The last hour**, when spark sends its metrics (SparkNH does): TPS, tick time, CPU, heap, allocation,
   players, entities, tile entities, chunks and ping, every 10 s for up to an hour, also from before the profile
   started.
5. **Entities** by type, by world, and the busiest chunks with their block coordinates.
6. **Tile entities** (SparkNH 2 and later): the types with the most ticking ones, by world, and the busiest chunks.
   SparkNH keeps only the busiest types and chunks, so these lists don't add up to the totals.
   **Forced chunks** (SparkNH 2): what chunk loaders keep loaded, by mod and world; busy chunks a loader keeps
   loaded are marked "kept loaded by" in the lists above.
   **Chunk loads** (SparkNH 2 profiles): chunks loaded over and over while the profile ran, what loaded them, and
   (newer SparkNH) what queued their unloads.
7. **The main thread:** methods with the most own and total time, own time per mod, and the hot call paths.

A lock profile (`/spark profiler start --lock`) says so in its Mode line: its times are how long threads waited
to get a lock, not CPU time.

### Findings

Rules of thumb for GTNH: `[warn]` for problems, `[info]` for notes.

- **Startup:** a profile recorded in the first 5 minutes after the server finished starting, when loading and
  catching up can fill it. TPS over 20: the server making up for ticks it lost, which hides that it fell behind.
- **Ticks:** frozen ticks; when they recur, the command that records only those. Low TPS, also worked out from
  the ticks the profile counted, unless a freeze already explains it. Long world saves, per autosave only where the
  rhythm is known (Bukkit servers have their own). Low TPS or a frozen tick in the hour before the profile that the
  profile itself did not catch (the first 5 minutes after the start are left out).
  With SparkNH's call trees a frozen tick says what it did, for example "backups 82% (mostly ServerUtilities)". Far
  fewer samples than its length should give means the whole process was paused, so no mod is to blame.
- **Locks:** in a lock profile, how long the main thread waited for locks, and in which mods.
- **Where the time goes:** entities, tile entities, world generation, chunk loading, lighting, saving, backups and
  network, mods' server and world tick handlers, mob spawning, block ticks and chunk unloading, with the mods behind
  each, and what is left as other work. On a client also rendering, client ticks, waiting for the GPU and showing the
  finished frame (GPU or vsync, not the work of the mod that swaps the buffers). Work set
  off inside other work counts for the inner kind: world generation set off by a packet is world generation.
- **Headroom:** how long the main thread waits, between ticks on a server, for the next frame on a client.
- **Memory:** long GC pauses (a single one at world load is only a note), a small heap, a nearly full one, a
  heap whose low point after GCs keeps rising over the last hour.
- **Machine:** 32-bit Java, few CPU threads, swap in use while RAM is full, little disk space left.
- **Chunks:** a chunk loaded over and over is a problem only when loading and unloading chunks takes 2% of the
  server thread or more, else a note. Many ticking tile entities in one chunk are a note.
- **Mods and setup:** a mod taking a large share by itself, Angelica before 2.2.36 stalling on deleted textures, an
  entity pile-up in one chunk, Thermos (or another Bukkit on Forge server) and its share, and an Opis profiling run
  going on while spark recorded.

### Health reports

`/spark health upload` gives a health report: the same statistics, the last hour's metrics and, when a profiler
ran, its minutes, but no threads. `summary` reads it; the call tree commands and tabs don't apply.

### Heap summaries

`/spark heapsummary` reads the same way: the biggest classes in memory and the total per mod. Comparing two shows
what grew, which is how a leak shows.

- SparkNH (data version 2) also counts what the loaded worlds hold, by class: tile entities, entities, chunks and
  worlds. **Kept alive outside the worlds** lists the classes with at least twice as many objects in memory as the
  worlds hold (and 100 more), and any extra world: objects of chunks or worlds that unloaded but are still
  referenced. That is most likely a leak, visible in a single summary, and the Memory by class tab lists them too. Server
  summaries only, and clients on a remote server (in single player the heap holds the integrated server too).

- The earlier of the two is always the start, whichever you load first.
- If the game restarted between the two, the comparison says so: the differences are then two separate starts,
  not growth.
- Lambdas (`Foo$$Lambda/0x...`) get a new address every run. They are counted under one name, so the same lambda
  matches across runs.

### How names and mods are worked out

- **Method names:** Minecraft's `func_` names become their MCP names (stable 12, what 1.7.10 development uses),
  from mappings downloaded once from Forge's Maven. Offline, they stay as they are.
  - A method stable 12 left unnamed takes the name from the nearest later version (1.8.9, 1.10.2, then 1.12),
    with its id kept: `updateBlocks/func_147456_g`. The 1.7.10 code still calls it `func_147456_g`.
  - A mixin's suffix stays: `renderWorld$surround`.
- **Mods:** SparkNH profiles say which mod a class comes from, and which mod's mixin merged a method into another
  class: its `handler$...` frames in Minecraft's classes count for that mod. Upstream spark's don't, so the reader
  ships a table of package prefixes per mod, which also names the mod ids SparkNH sends (`gregtech_nh` is GregTech).
  A package it doesn't know shows as `<package>?`.
- **Own time per mod:** time in libraries (Java, netty, fastutil, guava, LWJGL…) and native code counts for the
  nearest mod up the call stack, else Minecraft or Forge. A backup's disk writes count for the backup mod.
- **Waiting:** the main thread's sleep until the next tick (or, on a client, the next frame) is listed as
  "waiting between ticks (headroom)", not as work: with async-profiler that time otherwise lands on a native frame
  like `libc.so.6`. Blocking on another thread (a lock, `FutureTask.get`…) or sleeping inside work is a real
  stall: it shows as "waiting for another thread in …" / "sleeping in …" with the method that waits, and counts
  for that method's mod. Other native frames are named after the Java method they serve:
  `libc.so.6.fsync in FileDescriptor.sync`.
- **Pack versions:** recent spark versions list the mods, so the header names GregTech, the NH Coremod, GTNH Lib,
  Hodgepodge, Angelica and lwjgl3ify with their versions.
- **Units:** binary, and written so: `-Xmx20G` reads 20 GiB.

## Skill for Claude Code, Codex and OpenCode

A `spark-profile` skill lets coding agents read a spark link pasted in any project with the commands above,
instead of opening the web viewer (a JavaScript page without the data).

```
sparknh-reader install-skill    # for the agents found in your home folder; --for claude|codex|opencode|all
```

Or in the desktop app: Settings (⚙), Coding agents. The app refreshes installed skills after each update, so
their instructions match the version that runs them.

It goes in `~/.claude/skills` (Claude Code), `~/.agents/skills` (Codex) or `~/.config/opencode/skills`
(OpenCode). An agent does not always pick a skill up by itself, so Claude Code and OpenCode also get a `/spark`
command (`commands/spark.md` next to the skills folder) that loads it: `/spark https://spark.lucko.me/...`. A
`spark.md` of your own, about something else, is left alone. In Codex, which has no such commands, ask for the
`spark-profile` skill by name.

The skill runs through a small launcher that needs only uv, and uses, in this order:

1. the checkout it was installed from (when installed from one)
2. `sparknh-reader` on PATH (a `uv tool install`)
3. the published version, through `uvx`. The agent then offers once to point it at a checkout.
