# SparkNH Reader

Reads [spark](https://spark.lucko.me) profiles of GT New Horizons servers and clients: a spark link, its code, or a
`.sparkprofile`, `.sparkheap` or `.sparkhealth` file, as a short text report that people and LLMs can both read. It
understands the extra data [SparkNH](https://github.com/GTNewHorizons/sparkNH) records, which the spark web viewer
doesn't show.

NH Workbench bundles it as its spark tool. This repo is the reader on its own: a desktop UI, and the reports on the
command line.

## Use it

It needs [uv](https://docs.astral.sh/uv/) (`winget install astral-sh.uv` on Windows), which also fetches Python.

The desktop UI (downloads Qt, about 150 MB, the first time):

```
uv tool install "sparknh-reader[desktop] @ git+https://github.com/GTNewHorizons/SparkNH-Reader"
sparknh-reader-desktop
```

`sparknh-reader-desktop LINK_OR_FILE` opens that profile straight away. On Linux, Qt needs `libxcb-cursor0`.

At its first start the app offers to add itself to the Start menu (Windows) or the app menu (Linux); Settings ⚙
can add or remove it later, and so can `sparknh-reader install-shortcut [--remove]`.

The command line only, no install:

```
uvx --from git+https://github.com/GTNewHorizons/SparkNH-Reader sparknh-reader summary https://spark.lucko.me/XXXXXXXXXX
```

The commands: `summary`, `tree`, `callers`, `compare`, `install-skill` for coding agents, `update` and
`install-shortcut`. `--help` after any of
them lists the options. More in [docs/Spark-Profiles.md](docs/Spark-Profiles.md).

### Desktop settings

The ⚙ button next to Load sets the theme, the text size and the keys, and opens the settings and saved profiles
folders. Changes apply at once. They're kept in `config.toml` in the user's config folder
(`%LOCALAPPDATA%\sparknh-reader` on Windows, `~/.config/sparknh-reader` on Linux,
`~/Library/Application Support/sparknh-reader` on macOS), which can also be edited by hand:

```toml
theme = "nord"        # a Textual theme name (textual-dark, nord, dracula, gruvbox, ...), or "system"
font_size = 12        # points
check_updates = false # don't look for a newer version at start
[keys]
spark_callers = "k"   # an action id from src/sparknh_reader/keys.py -> its letter
```

Downloaded profiles are kept in the cache folder next to it, and the app lists them.

### Updates

At start, at most once a day, the app asks PyPI (once it's published there) or else the GitHub releases for a newer
version, and offers it in a bar: What's new, Update, or Skip this version. Settings has "Check now".

Update works when the reader was installed with `uv tool install`: the app closes, a small helper installs the new
version the same way (keeping the desktop extra), and starts the app again. If that fails, the next start says so
and shows uv's log. Any other install (a checkout, pip, uvx) shows the command to run instead. On the command line,
`sparknh-reader update` does the same, and `sparknh-reader update --check` only says whether one is out.

## Development

```
uv sync --extra desktop
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

PyCharm run configurations are in `.run/`: Desktop UI, Summary (asks for a link or file) and Tests.

`scripts/gen_mod_packages.py` regenerates the package → mod table from a pack's jars.
`scripts/gen_icon.py` regenerates `icons/icon.ico` (the Windows shortcut's icon) from `icons/icon.svg`.

## Releasing

CI (`.github/workflows/build-and-test.yml`) lints and tests every push and pull request on Windows, Linux and
macOS.

To release, push a tag named as the version, as GTNH mods do: `1.0.0`, or `1.1.0-pre` / `1.1.0rc1` for a
prerelease. The tag must be a [PEP 440](https://peps.python.org/pep-0440/) version, so `-snapshot` doesn't work.
`release-tags.yml` then builds the wheel with that version and attaches it to a GitHub release. The release notes
come from `.changelogs/<tag>.md` when it exists, else GitHub generates them. The version in `pyproject.toml` only
matters for builds between releases.

Publishing to PyPI is ready but switched off until the repo variable `PUBLISH_PYPI` is `true`. That needs PyPI's
trusted publishing set up first, for this repo, `release-tags.yml` and a `pypi` environment.

## License

LGPL-3.0-only.
