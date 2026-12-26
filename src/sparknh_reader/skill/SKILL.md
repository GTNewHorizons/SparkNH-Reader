---
name: spark-profile
description: Read a spark report of a Minecraft 1.7.10 / GT New Horizons server or client (a spark.lucko.me link, its code, or a .sparkprofile, .sparkheap or .sparkhealth file) as text: CPU profiles to find what causes lag, heap summaries to find what fills memory, health reports. Use it whenever such a link or file shows up, instead of fetching the web page, which is a JavaScript viewer without the data.
---

# Reading spark profiles

Run everything through the launcher in this skill's folder (it finds SparkNH Reader on its own):

```
uv run --no-project "<this skill's folder>/spark.py" summary https://spark.lucko.me/XXXXXXXXXX
```

The arguments are those of `sparknh-reader`; `--help` after any command lists the options.

## First use

If the launcher prints a note that no local checkout is set, it is running the published version, which works.
Ask the user once whether they have a SparkNH Reader checkout to use instead (it may have newer changes); if they
give a path, save it, and do not ask again in later conversations:

```
uv run --no-project "<this skill's folder>/spark.py" --set-checkout "<path to the checkout>"
```

## How to read a profile

1. `summary LINK` first. Read the **Mode** line before anything else: when only ticks over N ms were kept, all
   percentages describe those slow ticks, not normal play.
2. **Worst minutes** shows when it was bad (slowest tick, TPS, entities, chunks). To look at one minute only,
   add `--window ID` with the id from that table.
3. **Own time by mod** says whose code ran (native, JVM and library time counts for the mod that asked for it).
   **Most total time** and **Hot call paths** say what led there; `[Mod]` marks where a mod's code starts.
4. Drill into a method with `tree LINK METHOD` (what it calls, all call sites merged) and `callers LINK METHOD`
   (who calls it: read downwards, each `<` is the caller of the line above). METHOD is any part of
   `Class.method`, case does not matter, for example `makeCrater` or `ChunkProviderSpaceCraters`.
5. `--thread NAME` looks at another thread (the summary lists them); the server thread is the default.
6. **Entities** lists them by type, by world, and the busiest chunks with block coordinates: a mob farm or
   dropped items piling up shows there. **Tile entities** (SparkNH reports) does the same for ticking tile
   entities: GregTech machines and pipes by machine (`gregtech:<name>`), others by class and mod. "ticking/all"
   counts; only ticking ones cost time every tick. **Chunk loads** (SparkNH profiles) lists chunks loaded 4 times
   or more during the profile with the method that loaded them (sampled): a storage bus, barrel upgrade or cable
   reaching into unloaded chunks shows there, at hundreds of loads; players alone load a chunk a few times at most.
   Newer SparkNH also says what queued the unloads ("unloads queued by"): a world save unloads every chunk no player
   is near, so a machine that touches such a chunk reloads it after each save. Minecraft's own causes come with
   what they mean in parentheses.
   **Forced chunks** (SparkNH server reports) counts chunks kept loaded by chunk loaders, by mod and world; a busy
   chunk marked "kept loaded by <mod>" ticks all the time, players nearby or not.
7. **The last hour** (when present) is spark's metrics every 10 s, also from before the profile: lag the
   profile missed, or memory that keeps growing, shows there. **Slow ticks** (SparkNH profiles) lists the slowest
   ticks with the minute they fell in (use it with `--window`) and the GC pause inside each: a long tick that is
   mostly GC points at memory settings, not at a mod. Newer SparkNH also measures what each slow tick did: the time its
   slowest worlds took, the time outside the worlds (network, players, mods' server tick handlers, the world save),
   its chunk loads and whether the world save ran in it. A tick mostly in one world points at that dimension (or a
   mod's world tick handler: ServerUtilities' backups run in the Overworld's time); one
   mostly outside the worlds, at the call tree's `onPostServerTick` handlers or the network. Long ticks every 45 s
   are the world save (every 900 ticks); with chunk churn whose unloads a world save queued, machines at the base's edge reload chunks after each save.
   Long ticks at another fixed interval (a finding gives it in ticks) come from a timer, often per machine: machines
   whose chunks loaded together (chunk loaders at server start) fire in the same tick. Every 41 ticks with
   `MTEHatchOutputMEBase.flushCachedStack` in the profile is GregTech's ME output buses and hatches.
   Newest SparkNH also sends a call tree of each of the 20 slowest ticks of 100 ms or more: `--thread "slow ticks"`
   merges them, `--thread "slow tick 1"` is the slowest (the list marks each tick that has one); `summary`, `tree`
   and `callers` all work on them. The profile's own trees are per minute and drown one long tick in normal ones;
   these show what that tick ran. "Busier in them" lists what takes a far bigger share there than in normal ticks.
   `(smaller calls)` holds a call's callees under 1% of the tick, so a loop over many machines shows there, not as
   the loop's own time. The list says what each of these ticks mostly did; "only N samples" means the whole process was
   paused (machine suspended, stalled disk, swapping), so don't blame the methods in that tree. A tick too long to keep all its samples says "first N s sampled": its tree covers only that.
8. A **lock profile** (Mode: lock waits) measures time spent waiting for locks, not CPU time.

A **health report** (`/spark health upload`) has the statistics and the last hour but no threads: only `summary`
reads it.

## Heap summaries (/spark heapsummary)

`summary LINK` on a heap summary lists the biggest classes in memory and the total per mod. One summary rarely
proves a leak (byte[], int[], Object[] and String are everyone's); ask for a second one taken later and run
`compare EARLIER LATER`: the classes and mods that grew are the suspects.

SparkNH heap summaries also count what the loaded worlds hold, by class: **Kept alive outside the worlds** lists
tile entities, entities, chunks and worlds with far more objects in memory than the worlds hold. Those were
unloaded but are still referenced, which points at a leak from one summary; what they hold (an AE2 grid, a chunk's
blocks, a whole world) comes on top of their own size. What holds them takes a heap dump (`/spark heapdump`)
opened in Eclipse MAT (Path to GC roots), or reading the mod's code. Single-player summaries don't have this count.

## Reporting back

- Name the mod and the method, with the percentage and what it means (share of slow ticks, or of all ticks),
  and the call path that explains why it runs (a player teleporting, chunk generation, a backup, an event
  handler run for every entity).
- Keep the user's reply short: findings and evidence, not the whole report.
- Be careful with: `ASMEventHandler.invoke` own time (event handler bodies inlined by the JIT: look at its
  callees), `Thread.sleep` (the server waiting, not work), and mods tagged with `?` (a guess from the package).
- The reports leave out who recorded the profile; keep it that way.
