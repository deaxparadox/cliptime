# Semantic Clipboard Time Machine

The X11 watcher records plain-text copies in SQLite after you enable recording. The local search benchmark uses a separate in-memory database with synthetic clips. Live semantic indexing and the keyboard search window are planned for Phases 3 and 4.

## Set up the project

From the project directory on Ubuntu GNOME, use the system Python 3.12 so the virtual environment can see Ubuntu’s PyGObject package.

```bash
uv venv --python /usr/bin/python3 --system-site-packages .venv
uv pip install --python .venv/bin/python --only-binary :all: --require-hashes -r requirements.lock
uv pip install --python .venv/bin/python --no-deps -e .
.venv/bin/cliptime init-db
.venv/bin/cliptime model-install
.venv/bin/cliptime benchmark
.venv/bin/python -m pytest -q
```

`init-db` creates or checks `$XDG_DATA_HOME/cliptime/history.sqlite3`, which defaults to `~/.local/share/cliptime/history.sqlite3`. The database starts with recording disabled. Use `init-db --database /path/to/private/history.sqlite3` to initialize a separate database.

`model-install` downloads and verifies the pinned AVX2 model and tokenizer into `$XDG_CACHE_HOME/cliptime/models`, which defaults to `~/.cache/cliptime/models`. The benchmark uses the installed files offline. Run `.venv/bin/cliptime benchmark --lexical-only` to evaluate the baseline without model files. [MiniLM model and license](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2)

## Use the X11 watcher

Start the watcher in one terminal. It stays in the foreground and uses your desktop session's D-Bus for commands from other terminals.

```bash
.venv/bin/cliptime start
```

In a second terminal, enable recording and check its status. Copy some text, then list the saved clip IDs.

```bash
.venv/bin/cliptime resume
.venv/bin/cliptime status
.venv/bin/cliptime history
```

| Command | Effect |
| --- | --- |
| `cliptime pause` | Pause new recording. Existing clips can still be restored. |
| `cliptime restore ID` | Put that clip back on the clipboard. Paste with the destination app’s normal shortcut. |
| `cliptime delete ID` | Remove one clip and its associated search data. |
| `cliptime clear-history --yes` | Remove all recorded clips and pending indexing jobs. |
| `cliptime stop` | Stop the watcher and retain its recording preference for the next start. Pause first if you want to restart with recording off. |

The watcher captures UTF-8 text up to 64 KiB from `CLIPBOARD` and expires clips 30 days after their last copy. `history` shows IDs, dates, and sizes. The watcher ignores its own restores and skips copies with supported password-manager or file-manager markers. An app can still place an unmarked secret on the clipboard, so pause recording before copying one. An X11 owner must remain available long enough to serve the copy.

Phase 2 stores clips and queues embedding jobs. The watcher uses the existing SQLite schema and performs X11 event processing and short database operations in its GLib loop. The dedicated indexing worker comes in Phase 3. The automated test suite starts its own Xvfb and D-Bus session to exercise recording, restore, deletion, and restart without using the active desktop clipboard.

## Phase 1 results

The benchmark covers 38 synthetic clips and 30 labeled queries. A hit means the expected clip appeared in the top three. Date queries also require the correct local time range.

| Query type | Keyword and literal | Hybrid |
| --- | ---: | ---: |
| Paraphrases | 0/10 | 10/10 |
| Literal fragments | 10/10 | 10/10 |
| Date-filtered queries | 4/5 | 5/5 |
| Opaque clips | 0/5 | 0/5 |

The hybrid mode passed the Phase 1 thresholds on this fixture. The opaque examples show the limit of searching copied text alone. A shortened URL with no meaningful path provides little evidence about the linked page. The fixture is a benchmark for this prototype. Search quality on real histories and the 5,000-clip latency target will be evaluated later.

[Project scope](PROJECT_SCOPE.md) · [Technical plan](TECHNICAL_PLAN.md)
