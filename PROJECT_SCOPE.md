# Semantic Clipboard Time Machine

## Project goal

Help someone recover text they copied days ago by describing what it was about, remembering a fragment, or narrowing down when they copied it. The first release targets developers on Ubuntu GNOME with X11 and performs capture, indexing, and search on the same machine.

**Core workflow** — Copy text as usual → open search with a keyboard shortcut → type a description or fragment → preview a result → press `Enter` to restore it → paste into the original app.

## MVP scope

| Area | First release |
| --- | --- |
| Capture | Explicit clipboard copies containing plain text. Covers URLs, code, error messages, quotes, and notes. Each saved clip retains its original text and last copied time. |
| Search | Local semantic and literal search, with date filters for phrases such as `today`, `yesterday`, and `last week`. Show recent clips when the search box is empty. |
| Results | Keyboard navigation, readable previews for multiline snippets, and copy timestamps. `Enter` restores the original text and closes the search window. |
| Controls | Visible recording status, pause and resume, delete one clip, clear history, and automatic expiration. Capture starts after the user enables it. |
| Delivery | A local install with a short setup guide, a configurable shortcut, and verification on Ubuntu GNOME/X11. |

**Deferred** — Wayland, macOS, Windows, images, files, rich-text formatting, automatic paste into the previous app, browser page titles and other source metadata, and cross-device sync.

## Delivery plan

### Phase 1 · Validate search on sample data

**1.1 Build a representative dataset**

- Create sample clips with believable copy times. Mix descriptive and opaque URLs, similar code snippets, errors with punctuation, quotes, and notes.
- Write 30 recall queries before tuning. Include 10 paraphrases, 10 exact fragments, 5 date-constrained queries, and 5 clips with too little information to identify confidently.
- Record the expected clip and date range where applicable.

**1.2 Compare retrieval approaches**

- Establish a keyword and literal-matching baseline.
- Add a lightweight local embedding model and compare hybrid ranking against the baseline on the same queries.
- Record top-three accuracy by query type and note where the copied text provides too little context.

**Exit criterion** — Hybrid search beats the baseline on paraphrases, finds at least 8 of 10 in the top three, and returns at least 9 of 10 exact-fragment queries in the top three. If it falls short, tune the retrieval or revise the supported examples before building the desktop workflow.

### Phase 2 · Build the watcher and history store

**2.1 Capture clipboard changes**

- Subscribe to X11 clipboard events and read supported text without polling continuously.
- Preserve whitespace, line breaks, and Unicode. Skip empty clips, unsupported formats, and text over a proposed 64 KiB limit.
- When the user copies identical text again, update its last-copied time. Suppress events caused by the app restoring a clip so recall leaves copy dates accurate.

**2.2 Store clips and add recording controls**

- Keep original text and copy times in a user-only local SQLite database. Track pending indexing work so it can resume after a restart.
- Add pause and resume, deletion, clear history, and a proposed 30-day expiration based on last copy time. Make deletion and expiration remove searchable data as well as the visible entry.
- Skip entries carrying supported sensitivity hints before persistence or indexing. Document that apps can place unmarked secrets on the clipboard.

**Exit criterion** — Sample clips survive an app restart, saved text matches the original, and tests cover repeat copies, restore events, pausing, marked-sensitive entries, deletion, and expiration.

### Phase 3 · Connect search to live history

**3.1 Index captured clips**

- Make new clips available to literal search as soon as they are saved. Generate embeddings in the background so capture can continue.
- Index a suitable portion of each clip for semantic search while keeping the complete saved text available for literal search and restore.
- Catch up on pending embeddings after restart. Keep literal search usable if the local model is unavailable.

**3.2 Rank and filter results**

- Give strong literal matches priority for error codes, identifiers, and text with punctuation. Use semantic similarity for descriptions and recency to break close matches.
- Apply explicit dates to the last-copied timestamp before ranking. Interpret `last week` as the previous Monday through Sunday in the local timezone.
- Handle blank searches and queries with no matches.

**Exit criterion** — Newly copied samples are searchable, all five date cases return the expected clip within the requested range, and removed clips disappear from both search modes.

### Phase 4 · Build the keyboard workflow

**4.1 Build the search window**

- Open the window with a configurable global shortcut and focus the search field.
- Show result previews and dates. Support arrow-key navigation, `Enter` to select, and `Esc` to dismiss.
- Surface recording status and make pause, delete, and clear history accessible from the window.

**4.2 Restore an item**

- Write the selected clip back to the system clipboard as plain text and close the search window.
- Verify focus returns to the previous app and test complete multiline and Unicode pastes in a browser field, a terminal, and a text editor using each app's normal paste shortcut.

**Exit criterion** — A user can open search, locate a clip, restore it, and paste it into the previous app using only the keyboard.

### Phase 5 · Verify and package the MVP

**5.1 Run release checks**

- Repeat the search benchmark against the packaged build. Measure warm query latency against 5,000 seeded clips, with a proposed target of 300 ms or less at the 95th percentile.
- Test rapid successive copies, restart with pending indexing work, and repeated use of the restore flow.
- After model setup, run the core workflow offline and verify that capture, search, and restores work without network access.

**5.2 Prepare the pilot**

- Write setup, shortcut, pause, retention, and clear-history instructions. Include how to stop recording and remove the local history.
- Run a short pilot on the target desktop using sample data first. Track missed captures, slow queries, wrong matches, and restore failures. Fix issues that block the core workflow before handoff.

**Exit criterion** — The target user can install the app from the guide and complete the offline copy, search, restore, and paste flow. The release includes benchmark results and any known limitations.

## Dependencies and planning assumptions

- Phase 1 establishes retrieval quality. Phase 2 can proceed using sample data while Phase 1 is underway. Phase 3 requires both. Phase 4 builds on working search and restore. Phase 5 verifies the integrated build.
- A desktop session is needed to verify clipboard events, the global shortcut, and focus restoration. XFixes, `xclip`, and SQLite FTS5 are available on the target machine.
- Search thresholds, retention, and the clip size limit are proposed starting points. The model and final ranking settings are decisions for Phase 1. Model setup may require an initial download.
