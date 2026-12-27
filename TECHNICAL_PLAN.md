# Semantic Clipboard Time Machine · Technical plan

This plan implements the [project scope](PROJECT_SCOPE.md) as a local desktop application for Ubuntu GNOME on X11. The user copies plain text, opens search from a global shortcut, selects a result, and pastes the original text into the previous app.

## 1. Technology stack

| Area | Choice | Why |
| --- | --- | --- |
| Runtime | Ubuntu system CPython 3.12 with a project `.venv` | Uses Ubuntu’s existing PyGObject build. Python packages install into the project environment with `uv`. |
| Desktop UI | GTK 3, PyGObject, GLib, and `Gtk.Application` | Native keyboard navigation, a resident application, and single-instance activation through the session D-Bus. [GApplication](https://docs.gtk.org/gio/class.Application.html) |
| Global shortcut | GNOME custom shortcut calling `cliptime show` | GNOME owns the shortcut and the app receives an activation command. [GNOME keyboard shortcuts](https://help.gnome.org/gnome-help/keyboard-shortcuts-set) |
| Clipboard | `python-xlib` with XFixes and ICCCM selection handling | Event-driven capture and direct ownership of restored clips. [XFixes selection example](https://sources.debian.org/src/python-xlib/0.33-3/examples/xfixes-selection-notify.py) · [X11 selection protocol](https://xorg.freedesktop.org/archive/current/doc/xorg-docs/icccm/icccm.html) |
| Storage | Standard-library `sqlite3` with FTS5 `unicode61` and case-sensitive `trigram` indexes | One database for the original text, timestamps, lexical indexes, job state, and vectors. [SQLite FTS5](https://www.sqlite.org/fts5.html) |
| Embeddings | `onnxruntime` CPU, `tokenizers`, and NumPy, starting with quantized `all-MiniLM-L6-v2` | The upstream AVX2 ONNX artifact is about 23 MB. The model produces 384-dimensional vectors. Confirm ranking quality in Phase 1. [ONNX Runtime CPU](https://onnxruntime.ai/docs/install/) · [MiniLM model card](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2) · [Upstream ONNX files](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/tree/main/onnx) |
| Build and test | `pyproject.toml`, a locked dependency set, `uv`, and `pytest` | Run unit tests against synthetic data and integration tests in a disposable X11 session. |

## 2. Application architecture

```mermaid
flowchart LR
    Apps[Desktop apps] <-->|X11 CLIPBOARD| X11[X11 adapter]
    Shortcut[GNOME shortcut] --> CLI[cliptime show]
    CLI -->|Session D-Bus| App[Resident GTK application]
    App <-->|Capture and restore commands| X11
    App <-->|Search and history requests| Store[Storage worker]
    Store <--> DB[(SQLite and FTS5)]
    App <-->|Query vectors and indexing jobs| Embed[Inference worker]
    Embed --> Model[Local tokenizer and ONNX model]
```

Run one resident application per user on the active X11 desktop. The GTK main thread coordinates requests and updates widgets. An X11 worker owns its display connection and selection windows. A storage worker owns the SQLite connection and serializes database operations. An inference worker runs bounded CPU work outside database transactions. Interactive search takes priority between background indexing jobs. Use GLib callbacks to return results to the GTK thread.

`Gtk.Application` forwards commands to the primary instance through the session D-Bus. The CLI and the UI share the same service functions. The process serves no HTTP endpoints. Use an opt-in XDG autostart entry after validating capture and window activation in the desktop session. [GApplication](https://docs.gtk.org/gio/class.Application.html) · [Desktop autostart specification](https://specifications.freedesktop.org/autostart/latest/)

### Clipboard capture and restore

1. Subscribe to XFixes ownership changes for `CLIPBOARD`. Skip `PRIMARY`, empty owners, and events from the app’s own restore window. First launch starts with recording off. Enabling or resuming capture starts with the next copy.
2. For an eligible event, request `TARGETS` before retrieving the payload. Skip supported sensitivity hints such as `x-kde-passwordManagerHint` and accept UTF-8 plain text. Use a per-request window and the event timestamp to correlate responses. Discard incomplete or stale transfers when the owner changes or a transfer times out. Enforce the 64 KiB UTF-8 limit as data arrives, including during `INCR` transfers. Reject malformed UTF-8 and embedded NULs. [X11 transfer protocol](https://xorg.freedesktop.org/archive/current/doc/xorg-docs/icccm/icccm.html) · [Sensitivity hint behavior](https://copyq.readthedocs.io/en/latest/faq.html)
3. Persist accepted text exactly as read, including whitespace and line breaks. Deduplicate identical UTF-8 text by SHA-256 and check text equality before updating its last-copy time. Save the clip, update the indexes, and enqueue any needed embedding job in one transaction.
4. On restore, fetch the live clip by ID and claim `CLIPBOARD` with the app-owned X11 window. Verify ownership, serve requests for the saved text, and hide the search window after the claim succeeds. Implement the selection metadata and transfer targets required by the tested clients, including `TARGETS`, `TIMESTAMP`, `MULTIPLE`, and UTF-8 text. Verify that GNOME returns focus to the previous window. The user pastes with the destination app’s own shortcut, including `Ctrl+Shift+V` where appropriate. [ICCCM selection ownership and targets](https://xorg.freedesktop.org/archive/current/doc/xorg-docs/icccm/icccm.html)

The capture path checks an epoch before saving. Pause and clear-history advance that epoch so a late response cannot add an entry from an older capture session. Serialize restore, deletion, clear-history, and expiration operations through the application coordinator. The app holds a restored payload in memory while it owns the selection. Deleting that clip, clearing history, or expiring the active clip releases the app-owned selection and drops the payload. Pausing affects recording while search and restore remain available.

### Search and indexing

1. **Parse dates.** Recognize `today`, `yesterday`, and `last week` as standalone qualifiers. Convert local calendar boundaries to a half-open UTC range. `Last week` means the prior Monday at midnight through the following Monday at midnight. Use a timezone-aware clock so daylight saving transitions work correctly.
2. **Retrieve literal and keyword candidates.** Build quoted FTS expressions from user text and bind SQL parameters. Use `unicode61` with BM25 for word-based matches. Use the case-sensitive trigram index for literal fragments of at least three characters. For shorter strings or a fragment the tokenizer cannot match, use `instr()` against live rows in the selected date range. Confirm direct literal matches against the original body. [SQLite query syntax and tokenizers](https://www.sqlite.org/fts5.html)
3. **Retrieve semantic candidates.** Encode the query locally. For each clip, embed the full input when it fits or use up to two windows from the beginning and end. Keep the model’s 256-token limit, use attention-masked mean pooling, and L2-normalize the result. Store little-endian `float32` rows. Read vectors for the active model and date range, score by NumPy dot product, and take the highest-scoring window per clip. At 5,000 clips, 5,000–10,000 raw vectors use roughly 7.3–14.7 MiB before database overhead. Benchmark a direct scan first. [MiniLM model details](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2) · [Sentence Transformers ONNX guidance](https://sbert.net/docs/sentence_transformer/usage/efficiency.html)
4. **Rank and present.** Prioritize strong literal matches for code-like fragments. For descriptive queries, start with reciprocal rank fusion of keyword and semantic candidates, using recency to break ties. Set weights and a low-confidence cutoff from the benchmark. A blank or date-only query returns recent eligible clips. When model files are absent or initializing, respond with lexical results and show indexing status.

Debounce typing and tag each request with a sequence number. Ignore results for superseded queries. Hydrate result previews from currently live rows before returning them. Keep at most 20 results by default. Start with bounded background batches and two ONNX intra-op threads. Tune those choices on the laptop once the latency benchmark runs.

## 3. Database schema

Store the database at `$XDG_DATA_HOME/cliptime/history.sqlite3`, defaulting to `~/.local/share/cliptime/history.sqlite3`. Keep pinned model assets in `$XDG_CACHE_HOME/cliptime/models`. Use application versioned migrations with `PRAGMA user_version`. On the DB connection enable foreign keys and SQLite secure deletion. Use rollback journaling for the first release since one worker already serializes access. Enable FTS5 secure deletion for both indexes. [FTS5 secure deletion](https://www.sqlite.org/fts5.html#the_secure_delete_configuration_option)

```sql
PRAGMA foreign_keys = ON;
PRAGMA secure_delete = ON;

CREATE TABLE embedding_models (
    model_key TEXT PRIMARY KEY,
    artifact_revision TEXT NOT NULL,
    input_version INTEGER NOT NULL CHECK (input_version >= 1),
    dimensions INTEGER NOT NULL CHECK (dimensions = 384)
) STRICT;

CREATE TABLE settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    capture_enabled INTEGER NOT NULL DEFAULT 0 CHECK (capture_enabled IN (0, 1)),
    capture_epoch INTEGER NOT NULL DEFAULT 0 CHECK (capture_epoch >= 0),
    retention_days INTEGER NOT NULL DEFAULT 30 CHECK (retention_days > 0),
    active_model_key TEXT REFERENCES embedding_models(model_key)
) STRICT;

INSERT INTO settings (id) VALUES (1);

CREATE TABLE clips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    body TEXT NOT NULL CHECK (instr(body, char(0)) = 0),
    body_sha256 BLOB NOT NULL UNIQUE CHECK (length(body_sha256) = 32),
    byte_size INTEGER NOT NULL CHECK (byte_size BETWEEN 1 AND 65536),
    first_copied_ms INTEGER NOT NULL,
    last_copied_ms INTEGER NOT NULL CHECK (last_copied_ms >= first_copied_ms),
    CHECK (length(CAST(body AS BLOB)) = byte_size)
) STRICT;

CREATE INDEX clips_by_last_copy ON clips (last_copied_ms DESC, id DESC);

CREATE VIRTUAL TABLE clip_words USING fts5(
    body, content = 'clips', content_rowid = 'id', tokenize = 'unicode61'
);

CREATE VIRTUAL TABLE clip_literals USING fts5(
    body, content = 'clips', content_rowid = 'id', tokenize = 'trigram case_sensitive 1'
);

INSERT INTO clip_words(clip_words, rank) VALUES ('secure-delete', 1);
INSERT INTO clip_literals(clip_literals, rank) VALUES ('secure-delete', 1);

CREATE TRIGGER clips_index_insert AFTER INSERT ON clips BEGIN
    INSERT INTO clip_words(rowid, body) VALUES (new.id, new.body);
    INSERT INTO clip_literals(rowid, body) VALUES (new.id, new.body);
END;

CREATE TRIGGER clips_index_delete AFTER DELETE ON clips BEGIN
    INSERT INTO clip_words(clip_words, rowid, body) VALUES ('delete', old.id, old.body);
    INSERT INTO clip_literals(clip_literals, rowid, body) VALUES ('delete', old.id, old.body);
END;

CREATE TRIGGER clips_body_immutable BEFORE UPDATE OF body, body_sha256, byte_size ON clips
BEGIN
    SELECT RAISE(ABORT, 'clip content is immutable');
END;

CREATE TABLE embedding_jobs (
    clip_id INTEGER NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
    model_key TEXT NOT NULL REFERENCES embedding_models(model_key) ON DELETE CASCADE,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_ms INTEGER NOT NULL,
    claim_token TEXT,
    PRIMARY KEY (clip_id, model_key),
    CHECK ((state = 'running') = (claim_token IS NOT NULL))
) STRICT;

CREATE INDEX embedding_jobs_ready ON embedding_jobs (model_key, state, next_attempt_ms);

CREATE TABLE clip_embeddings (
    clip_id INTEGER NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
    model_key TEXT NOT NULL REFERENCES embedding_models(model_key) ON DELETE CASCADE,
    chunk_no INTEGER NOT NULL CHECK (chunk_no IN (0, 1)),
    vector BLOB NOT NULL CHECK (length(vector) = 1536),
    PRIMARY KEY (clip_id, model_key, chunk_no)
) STRICT;

CREATE INDEX clip_embeddings_by_model ON clip_embeddings (model_key, clip_id);
PRAGMA user_version = 1;
```

- **Recopy.** Update `last_copied_ms` to the higher of its current value and the observed timestamp. Immutable bodies keep both FTS indexes and existing embeddings valid. Use an explicit update for duplicates to preserve jobs and vectors.
- **Indexing.** A worker claims one ready job in a short transaction and calculates vectors outside that transaction. Finish only if the live job still has the same claim token and model key and the clip is still live. Insert all vectors and remove the job in one transaction. Reset interrupted claims at startup. Use bounded retries with backoff for transient failures. A missing model suspends indexing and leaves jobs available for later.
- **Model versioning.** Include the upstream artifact revision and preprocessing version in `model_key`. Provision the tokenizer, the chosen ONNX file, and an artifact manifest with the upstream license. Generate jobs for live clips when switching the active model and retire obsolete vectors after the switch. If a later model changes the vector dimensionality, migrate the fixed-size schema.
- **Delete and expire.** Clip deletion removes both keyword indexes, embeddings, and jobs in the same transaction. A retention sweep runs at startup and periodically. Search and restore check the retention cutoff before returning a clip, so delayed sweeps do not expose expired entries.
- **Local data.** Create the data directory with owner-only access and the database with mode `0600`. Exclude clip bodies, previews, queries, and embeddings from logs and telemetry. Treat supported sensitive hints as a capture exclusion. Untagged text can contain secrets, and local storage is readable by software running with the user’s permissions. Deletion covers application-managed data. Backups and filesystem snapshots have their own retention.

## 4. Required APIs and contracts

### Desktop commands

| Command | Result |
| --- | --- |
| `cliptime start` | Start or reuse the resident instance. Restore the saved recording preference, initially off. |
| `cliptime show` | Open or focus search. Start the resident instance if needed. GNOME binds its shortcut to this command using an absolute launcher path. |
| `cliptime status` | Report whether the app is running, recording state, model availability, and pending indexing count. |
| `cliptime pause` and `cliptime resume` | Set recording state idempotently. Pause cancels outstanding capture requests. |
| `cliptime stop` | Stop the watcher and worker threads and close the resident app. Starting again uses the saved recording preference. |

Route these commands through the standard `GApplication` interface. Provide local model provisioning as an explicit setup command that downloads only the selected artifacts. Runtime opens local files and requires no external APIs. [GApplication command forwarding](https://docs.gtk.org/gio/class.Application.html)

### In-process service interfaces

| Function | Inputs and behavior |
| --- | --- |
| `capture(event)` | Takes validated UTF-8 text, observed UTC milliseconds, and capture epoch. Returns a saved clip ID or a skip reason such as `paused` or `stale`. |
| `search(query, limit=20)` | Returns `SearchResponse` with ordered `ClipSummary` items, the applied UTC date range, and `semantic_state`. Cap `limit` at 100. Empty text defaults to recent clips. |
| `get_clip(id)` | Returns the original text and copy times for an existing, unexpired clip. Used for full preview and restore. |
| `restore(id)` | Resolves a live clip and requests X11 ownership. Returns success after the clipboard adapter confirms ownership, or `not_found` / `clipboard_unavailable`. |
| `set_recording(enabled)` | Saves the preference and invalidates stale captures. Returns current status. |
| `delete_clip(id)` and `clear_history()` | Delete history and dependent data transactionally. `clear_history()` advances the capture epoch. Return the number of deleted clips. The UI confirms clear history before invoking it. |
| `get_status()` | Returns recording state, active model status, pending job count, and a safe error code if a subsystem is degraded. |

`ClipSummary` contains `id`, `preview`, `last_copied_ms`, and `match_kind`. Use a bounded preview and render it as plain text. Use distinct errors for invalid input, missing clips, unavailable clipboard, and database failures. UI callbacks are asynchronous even when a request only touches SQLite.

## 5. Laptop compatibility and setup

**Compatible with the proposed MVP.** The audit confirmed the desktop interfaces and resolved compatible Python wheels. Model installation, inference latency, and the end-to-end capture and focus workflow are pending implementation.

| Component | Audit result | Action |
| --- | --- | --- |
| OS and desktop | Ubuntu 24.04.2 LTS, GNOME on X11. XFixes is active. GTK 3.24.41 initialized an X11 display and the session bus connected. | Ready. Use an X11 session for development and pilot testing. |
| CPU | AMD Ryzen 5 5500U, x86-64, 6 cores and 12 logical CPUs, AVX2 available. | Suitable for the proposed CPU ONNX build. |
| Memory and disk | `free -h` showed 14 GiB total and 6.2 GiB available at the time of the check. Workspace filesystem had 80 GiB free. | Sufficient for the model and 5,000-clip benchmark. Available memory varies with workload. |
| Python | `/usr/bin/python3` is 3.12.3 and imports Ubuntu’s PyGObject. The default `python3` is pyenv 3.13.11 and cannot import `gi`. | Create the project env from `/usr/bin/python3` with system site packages. |
| System packages | `python3-gi`, `gir1.2-gtk-3.0`, `python3.12-venv`, and `libgomp1` installed. `uv`, Git, `xclip`, and `xdpyinfo` are available. | Required OS packages for the proposed stack are already in place. |
| Desktop test tools | `Xvfb`, `xvfb-run`, and `dbus-run-session` are installed. GTK and D-Bus initialized successfully together in an isolated session. | Ready for automated clipboard integration tests. GNOME focus tests use the real desktop. |
| SQLite | Python’s SQLite is 3.45.1. Both FTS5 tokenizers were exercised, including a literal query with punctuation. The standalone `sqlite3` shell is absent. | Use Python’s standard-library binding. |
| Python project packages | `python-xlib`, `numpy`, `onnxruntime`, `tokenizers`, and `pytest` are absent from Python 3.12. A wheel-only `uv` dry run resolved all of them and their dependencies. | Install them into `.venv` when implementation begins. |
| Model files | Verified the upstream AVX2 artifact is published. No model installation was performed during this audit. | During Phase 1, pin the model revision, fetch the ONNX artifact and tokenizer, and run an offline embedding smoke test. |

Development bootstrap when implementation starts. Use these commands from the project directory. Generate a dependency lock once the Phase 1 stack is chosen. [uv command reference](https://docs.astral.sh/uv/reference/cli/)

```bash
uv venv --python /usr/bin/python3 --system-site-packages .venv
uv pip install --python .venv/bin/python --only-binary :all: \
  python-xlib numpy onnxruntime tokenizers pytest
.venv/bin/python -c 'import gi, Xlib, numpy, onnxruntime, tokenizers; print("Imports OK")'
```

Dependency resolution ran as a dry run in a disposable environment. The documented schema ran in memory on the laptop’s SQLite. Those checks covered original Unicode text, recopy, both FTS indexes, short-fragment search, and cascading deletion. The app uses CPU inference and Python’s SQLite binding.

## 6. Implementation and verification order

Use one Python package under `src/cliptime/`. Keep desktop commands and GTK views in `app.py` and `ui.py`, X11 transport in `clipboard_x11.py`, use-case coordination in `service.py`, persistence and migrations in `storage.py` and `migrations/`, and ranking and inference in `search.py` and `embeddings.py`. Keep the labeled benchmark fixtures and temporary-database tests under `tests/`.

| Scope phase | Build | Verify |
| --- | --- | --- |
| 1 · Validate search | Add synthetic clips, query labels, model provisioning, a lexical baseline, and an offline embedding runner. | Hybrid search beats the lexical baseline on paraphrases, with at least 8/10 paraphrases and 9/10 literal queries in the top three. Record opaque clips separately. |
| 2 · Capture and storage | Implement the initial migration, X11 adapter, deduplication, recording controls, and retention. | Test Unicode, multiline content, repeated copies, unsupported formats, sensitivity hints, oversized selections, rapid copies, restarts, and in-flight pause/clear races. |
| 3 · Live indexing and search | Connect persistent jobs, vector ranking, exact search, and date filters. | Test job recovery, missing-model fallback, all five date cases, and deletes during indexing. Use temporary SQLite databases and a fixed clock. |
| 4 · Keyboard workflow | Build the GTK chooser, CLI activation, restore handling, and keyboard controls. | Use a disposable X11 session for protocol fixtures. On the target GNOME session, verify the global shortcut, focus return, and exact paste in a browser, editor, and terminal. |
| 5 · Package and pilot | Ship the launcher, locked dependencies, model setup, and opt-in autostart. | Run offline after setup, verify the flow from a clean install, and measure warm p95 result latency after submitting a query on 5,000 clips. Target 300 ms or less, excluding the typing debounce. |

The main acceptance risks are retrieval on clips with little textual context and X11 handling during rapid ownership changes. A shortened URL may need a title to answer a topic query. On X11, a prior owner can disappear before it serves the text. The benchmark and capture tests measure these cases before pilot sign-off.
