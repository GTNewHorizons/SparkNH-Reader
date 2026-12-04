# SparkNH Reader

Reads [spark](https://spark.lucko.me) profiles of GT New Horizons servers and clients, in a desktop app or on the
command line: a spark link, its code, or a `.sparkprofile`, `.sparkheap` or `.sparkhealth` file. It shows an
overview with findings, call trees and tables, and writes a short text report that people and LLMs can both read.
It also reads the extra data [SparkNH](https://github.com/GTNewHorizons/sparkNH) records, which the spark web viewer
doesn't show.

How to read what it shows: [docs/Spark-Profiles.md](docs/Spark-Profiles.md).

## Install

It needs [uv](https://docs.astral.sh/uv/) (`winget install astral-sh.uv` on Windows, `brew install uv` on macOS),
which also fetches Python.

The desktop app (downloads Qt, about 150 MB, the first time):

```
uv tool install "sparknh-reader[desktop]"
sparknh-reader-desktop
```

At its first start it offers to add itself to the Start menu (Windows) or the app menu (Linux).
`sparknh-reader-desktop LINK_OR_FILE` opens that profile straight away. On Linux, Qt needs `libxcb-cursor0`.

Without uv, `pipx install "sparknh-reader[desktop]"` works too, with Python 3.12 or newer (the app's updates then
show the command to run instead of updating themselves).

The command line only, nothing to install:

```
uvx sparknh-reader summary https://spark.lucko.me/XXXXXXXXXX
```

## Commands

| Command | What it does |
|---|---|
| `summary SOURCE` | The report: setup, findings, worst minutes, entities, where the time goes; for a heap summary, what fills memory and what leaked |
| `tree SOURCE METHOD` | What a method calls, all its call sites merged |
| `callers SOURCE METHOD` | Who calls a method |
| `compare EARLIER LATER` | What grew between two heap summaries |
| `install-skill` | The `spark-profile` skill for Claude Code, Codex and OpenCode |
| `install-shortcut [--remove]` | The Start menu or app menu entry |
| `update [--check]` | Install the newest version, or only say whether there is one |

`--help` after any command lists its options.

## Settings and updates

The ⚙ button next to Load sets the theme, the text size and the keys, adds or removes the menu entry, and installs
the skill for coding agents. Changes apply at once and are kept in `config.toml` in the user's config folder (`%LOCALAPPDATA%\sparknh-reader` on
Windows, `~/.config/sparknh-reader` on Linux, `~/Library/Application Support/sparknh-reader` on macOS):

```toml
theme = "nord"        # a Textual theme name (textual-dark, nord, dracula, gruvbox, ...), or "system"
font_size = 12        # points
check_updates = false # don't look for a newer version at start
fold_recursion = false # show each call of a deep recursion on its own row (folded into one by default)
[keys]
spark_callers = "k"   # an action id from src/sparknh_reader/keys.py -> its letter
```

At start, at most once a day, the app looks for a newer version (on PyPI, else in the GitHub releases) and offers it in a bar: What's new, Update, or Skip this version. A copy running from a checkout (an editable install, as `uv sync` makes) doesn't look at start: pull to update it; the ⚙ dialog can still check.

- **Update** works for a `uv tool install`: the app closes, installs the new version the same way, and starts
  again. If that fails, the next start shows uv's log.
- **Any other install** (a checkout, pip, uvx) shows the command to run instead.

## Development

```
uv sync --extra desktop
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

- **PyCharm:** run configurations in `.run/`: Desktop UI, Summary (asks for a link or file) and Tests.
- **`scripts/gen_mod_packages.py`:** regenerates the package → mod table from a pack's jars.
- **`scripts/gen_icon.py`:** regenerates `icons/icon.ico`, the Windows shortcut's icon, from `icons/icon.svg`.

## Releasing

CI (`.github/workflows/build-and-test.yml`) lints and tests every push and pull request on Windows, Linux and
macOS.

To release, push a tag named as the version, as GTNH mods do: `1.0.0`, or `1.1.0-pre` / `1.1.0rc1` for a
prerelease. The tag must be a [PEP 440](https://peps.python.org/pep-0440/) version, so `-snapshot` doesn't work.

- **What happens:** `release-tags.yml` builds the wheel with that version and attaches it to a GitHub release.
- **Release notes:** from `.changelogs/<tag>.md` when it exists, else GitHub generates them.
- **`pyproject.toml`:** its version only matters for builds between releases.

Each release is also published to [PyPI](https://pypi.org/project/sparknh-reader/), through trusted publishing (no
token stored): its `publish-pypi` job waits for a reviewer to approve the `pypi` environment. The repo variable
`PUBLISH_PYPI` switches that job on. It uploads PEP 740 attestations with the files, so PyPI shows their provenance:
built by `release-tags.yml` from the tagged commit.

## License

LGPL-3.0-only.
