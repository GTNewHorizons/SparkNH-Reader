# SparkNH Reader

Reads [spark](https://spark.lucko.me) profiles of GT New Horizons servers and clients: a spark link, its code, or a
`.sparkprofile`, `.sparkheap` or `.sparkhealth` file, as a short text report that people and LLMs can both read. It
understands the extra data [SparkNH](https://github.com/GTNewHorizons/sparkNH) records, which the spark web viewer
doesn't show.

NH Workbench bundles it as its spark tool. This repo is the reader on its own: the reports on the command line, and
a desktop UI to come.

## Use it

It needs [uv](https://docs.astral.sh/uv/) (`winget install astral-sh.uv` on Windows), which also fetches Python.

```
uvx --from git+https://github.com/GTNewHorizons/SparkNH-Reader sparknh-reader summary https://spark.lucko.me/XXXXXXXXXX
```

The commands: `summary`, `tree`, `callers`, `compare`, and `install-skill` for coding agents. `--help` after any of
them lists the options. More in [docs/Spark-Profiles.md](docs/Spark-Profiles.md).

## Development

```
uv sync --extra desktop
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

`scripts/gen_mod_packages.py` regenerates the package → mod table from a pack's jars.

## License

LGPL-3.0-only.
