# Photocatalog — Requirements

Status: **draft v0.2** (2026-11-27); the *Today* column was last checked on 2026-12-29. Priority: **M**ust / **S**hould / **C**ould.
*Today* column: ✅ exists · 🟡 partial · ❌ missing · ❓ to verify in the code.

## 1. Purpose and users

Photocatalog catalogs and makes searchable the photos **already on disk**, without importing or moving them: AI-generated tags, EXIF metadata, dominant color, search and time-based browsing.

**Target user:** a photographer or photo editor (amateur or professional), **not technical**, with a library from a few thousand to ~100,000 photos, often on a NAS or external drives. Used from a desktop/laptop (macOS, Windows, Linux) through a viewer in the local browser. Mobile access is out of scope.

## 2. Invariants (non-negotiable)

| ID | Invariant | Today |
|---|---|---|
| INV-1 | **Local by default.** Nothing leaves the user's machine unless the user has explicitly set up a remote inference provider, after reading what is sent (FR-20 to FR-26). There is never telemetry. Even with a remote provider, only the downscaled image and the prompt are sent: never paths, EXIF or GPS. | 🟡 (the request carries only a resized, re-encoded JPEG: no EXIF, GPS or path; a remote provider is refused until the user consented to that endpoint) |
| INV-2 | **Originals are read-only, except for what the user asks, one photo at a time.** The software never modifies, moves, renames or deletes the user's files on its own: a scan, a tagging run, `prune`, `dates` and every other command leave them alone. The viewer may move one photo's file to the system Trash, or rewrite one JPEG's capture date and keywords, only when the user has switched that on in the settings file (`[files] allow_changes`, off by default), asked for it on that photo, and confirmed after seeing what changes (FR-33, FR-34, D-18). Opening files or revealing them in the file manager is always allowed. | ✅ (`filemods.py`; the batch commands still never write a file) |
| INV-3 | **Backup before bulk writes.** Any operation that rewrites or deletes catalog data in bulk first makes a safety copy. | ✅ (`tags`, `dates`, `prune`, `compact` (also from the viewer), removing photos from the grid, `bursts detect --apply` and `clear`; the automatic refresh of bursts rewrites only a derived column and makes no copy) |
| INV-4 | **Derived data never poses as real data.** Estimated values (guessed dates) are always labeled, filterable, and never overwrite the original. | ✅ |
| INV-5 | **Loopback only.** The viewer listens only on 127.0.0.1 and refuses other addresses; this is why it needs no authentication. | ✅ (`serve` refuses non-loopback hosts) |
| INV-6 | **Identity = content hash** (SHA-256), not path. | ✅ |

The invariants apply to the **core**. Extensions and external commands run with the user's permissions and are outside these guarantees (D-14); the core never hands them API keys.

## 3. Non-goals (v1)

Image editing · import/copy into a managed library · sync or cloud storage · multi-user accounts · access from other devices (a proxy on the same computer, `serve --allow-host`, can expose the viewer for browsing: without a login, and with nothing that acts on the computer) · public API · **file management in the core** (move/rename/delete: deferred, see section 7; users can already do it with external tools, FR-27 to FR-29).

## 4. Functional requirements

### Cataloging
| ID | Requirement | P | Today |
|---|---|---|---|
| FR-1 | Recursive folder scan of JPEG, PNG, TIFF, HEIC and RAW. RAW support is whatever LibRaw (via rawpy) can read and that carries an embedded preview; files that cannot be read get a clear status instead of silently disappearing. The set is the same on every OS. | M | 🟡 |
| FR-2 | Incremental scan: unchanged files skipped; moves and copies recognized by content; remounted drives with different paths without re-hashing. | M | ✅ |
| FR-3 | Scan can be interrupted and resumed; a failure on one file never stops the others. | M | ✅ |
| FR-4 | Start and monitor a scan **from the viewer**, with folder picker and progress; no terminal. | M | ✅ |
| FR-5 | **Offline volumes:** photos on an unplugged drive stay in the catalog, marked unavailable, and are not removed by `prune`. | S | ❌ |
| FR-33 | **Remove a photo** from the viewer, two ways: from the catalog only (the file stays, scans skip it afterwards, `photocatalog removed` lists and releases them), or the file to the system Trash and the catalog entry together (never a permanent delete; with no Trash nothing happens). The file action needs `[files] allow_changes` and a confirmation page. | S | ✅ |
| FR-34 | **Edit a photo's capture date and tags**, written into the JPEG (EXIF date, XMP keywords) and the catalog together, so a later scan does not undo or contradict either. Review page showing before and after, then confirmation; pixels are never re-encoded; RAW, HEIC and other formats are refused; a file with unusual metadata (or hard links, or several pictures in one file) is refused rather than rewritten; the new file is checked and swapped in with one rename. Needs `[files] allow_changes`. No undo (editing the values again is the way back); Finder tags are not carried over. | S | ✅ |
| FR-35 | **Bursts:** recognise bursts (two or more shots of one camera at most a few seconds apart) from the camera model, the EXIF time and the file name alone, reading no image, so it works with the disk offline; a RAW+JPEG pair is one shot. Stored as derived data (`images.burst_id`, INV-4), refreshed at every scan, clearable (`bursts clear`); `bursts detect` is a dry run unless `--apply` (backup first, INV-3). The viewer lists the bursts with each shot's EXIF settings (a slow-shutter hint) and filters the grid by them (in any burst, in one burst, or **in none**: the grid's negative filter, which with the positive ones gives "the rest"), so the shots can be selected (FR-28). **No frame is chosen automatically**. | S | ✅ |
| FR-36 | **Saved selections ("edits"):** a named, ordered list of photos kept in the catalog (`selections`, `selection_images`, migration 5; unique name, optional note). Photos are added from the grid's Select mode (ticked, or all results of the current filters and sort) or from a photo's page, reordered, taken out, **sorted** by date taken, name, size, catalog date or order of arrival (one undoable step), and exported: the "Export…" window **copies the files** into a folder chosen with the system's own folder dialog (a box to type the path is the fallback where there is none) (numbered by position, read-only on the originals, never overwriting: INV-2; a disk or share that is not connected, for the destination or for all the originals, is an error that names it and writes nothing), with the CSV list one link away. Deleting a selection keeps the photos; a photo removed from the catalog leaves its selections. Previous/next follow the selection's order. **Undo / redo and a history** of the last steps (photos added, taken out, moved, sorted), per selection (`selection_history`, migration 6), also offered in the notice after "Add". | S | ✅ |
| FR-32 | **Scan exclusions:** folders or patterns skipped by the scanner (NAS system folders, the folder where batch exports land). Otherwise exported files are scanned as new photos and, with a paid provider, tagged at a cost. | S | ✅ (`[scan] exclude` and `scan --exclude`; `scan --prune` removes what was catalogued before the pattern existed) |

### AI tagging
| ID | Requirement | P | Today |
|---|---|---|---|
| FR-6 | Tagging is **optional**: catalog, EXIF, filters and viewer work fully without tags. | M | ✅ (`--no-tag`) |
| FR-7 | Tagging runs in the background and is resumable. | M | ✅ |
| FR-8 | Model, endpoint and **tag language** are configurable; the prompt is not fixed in the code. | M | ✅ (`[tagging]` model, endpoint, timeout, language, prompt in the profile) |
| FR-9 | Tag vocabulary is kept small automatically (plurals, synonyms, formatting), with **neutral** default aliases and user overrides. | S | ✅ (`[tags.aliases]`; none by default; English plural rules skipped for other tag languages) |
| FR-10 | **Guided setup:** the first run offers the choices (local Ollama, Ollama on another computer, remote API, no tagging), detects Ollama and suggests/downloads a model suited to the machine. Ollama is **optional but recommended**. | M | 🟡 (`/setup`: local Ollama with suggestion and download, another computer, no tagging; a remote API is still switched on from the terminal) |

### Inference providers
| ID | Requirement | P | Today |
|---|---|---|---|
| FR-20 | **Interchangeable provider:** Ollama (same machine), Ollama on another computer, and remote vision APIs, behind one interface. Which APIs: see Q-4. | M | ✅ (`providers.py`: Ollama and any OpenAI-compatible endpoint; others only after Q-4) |
| FR-21 | **Consent when the provider is added:** the screen where the user enters an API endpoint/key states, in plain words, where the data goes and exactly what is sent (downscaled image + prompt; never path, EXIF or GPS). Adding the provider is the consent; there is no prompt on every run. | M | 🟡 (`photocatalog provider setup` in the terminal, consent recorded per endpoint; the in-browser screen comes with Phase 3) |
| FR-22 | **Time and cost warning before every tagging run:** estimated seconds per photo **measured on this machine/provider** from a sample, number of photos, total time, and total cost for paid APIs, plus which provider and how many photos will be sent to it; the user confirms before it starts. The estimate is not guessed from a table: tagging time cannot be worked around, only announced. | M | 🟡 (`scan` tags 3 photos, then shows provider, count, measured time and cost and asks; it prints the real time next to the estimate. Terminal only: the browser refuses remote tagging until Phase 3 gives it this screen. The agreed margin is still to be fixed and checked against a real provider) |
| FR-23 | **API keys stored in the OS keyring**, never in plain text in the profile or logs. | M | ✅ (`keystore.py`; with no keyring, storing is refused and `PHOTOCATALOG_API_KEY` is the alternative) |
| FR-24 | Concurrency configurable per provider: sequential by default for a single local model, parallel allowed for remote APIs (the current "keep stage B sequential" rule is measured on Ollama only). Respect provider rate limits with retry/backoff. | S | ✅ (`[provider] concurrency`, `requests_per_minute`; 429 waits `Retry-After`) |
| FR-25 | **Short in-app guide** on getting and entering an API key and on what is sent. It stays provider-agnostic or links to the provider's own documentation, so it does not rot when their UIs change. | S | 🟡 (`photocatalog provider guide`; the in-browser version comes with Phase 3) |
| FR-26 | Folders can be marked **local only** and are never sent to a remote provider (client work under NDA). Pending Q-5. | C | ❌ |

### Browsing
| ID | Requirement | P | Today |
|---|---|---|---|
| FR-11 | Grid with filters (tag, date, camera, orientation, color, file format), sorting (date taken, file name, size, date added; each both ways) and pagination. | M | ✅ |
| FR-12 | Time-based browsing (year → month → day) and a "no date" bucket. | M | ✅ |
| FR-13 | Detail view with EXIF and tags; open file and reveal in file manager on all three OSes; previous/next photo (buttons and arrow keys) in the grid's order. | M | 🟡 (code for 3 OSes, tested only on macOS) |
| FR-14 | CSV export of the filtered results. | S | ✅ |
| FR-15 | Multilingual UI (it, en for now), initial language from system/browser, new languages addable without touching code. | S | 🟡 (language from profile, then browser, then English; strings still live in `i18n.py`, so a new language means editing code) |

### Guessed dates
| ID | Requirement | P | Today |
|---|---|---|---|
| FR-16 | Estimation of missing dates is **optional, on request only**, with a dry run before applying, sources individually switchable, and always labeled (INV-4). Sources that depend on the user's habits (filename patterns, camera per folder) are configurable. It stays open to improvement. | C | ✅ (on request, dry run, sources switchable, filename patterns and camera rules in the profile) |

### Maintenance
| ID | Requirement | P | Today |
|---|---|---|---|
| FR-17 | Stats, `prune`, compaction and restore-from-backup reachable **from the viewer**, with non-technical confirmations. | S | 🟡 (`/maintenance`: statistics, compaction with a preview and a safety copy, and listing and deleting the safety copies; `prune` waits for offline volumes (FR-5) and restore is still by hand) |

### Extensibility
Extension happens at **boundaries** (config, external programs, a documented database), not by importing the core's code. Only the core is covered by the invariants (D-14).

| ID | Requirement | P | Today |
|---|---|---|---|
| FR-27 | **Open with…:** the user defines external apps in the profile (name + command template, e.g. `{path}`); the detail view and the grid offer "Open with…" for one photo or a selection. Commands come **only from the user's configuration**, never from request data. | S | 🟡 (only OS default open / reveal) |
| FR-28 | **Selection:** select photos in the grid (a "Select" mode with a checkbox on each, available with no filter on), "select this page" and "select all N results" of the current filters. Done for **removing from the catalog** in one go (never the files: INV-2 stays one photo at a time): review page with the count and thumbnails, a safety copy first (INV-3), a ticked confirmation above 50 photos, the count re-checked when confirmed, refused while a scan runs, loopback only. A ticked selection can also be saved as a named list and exported or copied (FR-36). Still to do: acting on a ticked (unsaved) selection for "open with" / batch commands (FR-27, FR-29). | S | ◐ remove from the catalog |
| FR-29 | **Batch commands:** run a user-defined command over the selection or the filtered results (placeholders for one path, all paths, id); shows the exact command and file count and asks confirmation; reports per-file failures; cancellable. Scope for v1: export and conversion (D-17). The core runs it and does not vouch for what it does. | S | ❌ |
| FR-30 | **Reconciliation after external changes:** files moved or renamed by external tools are recognized by content (exists). Files *rewritten* by them (e.g. an embedded-XMP write changes the hash) must not silently trigger a paid re-tagging when the picture is unchanged. Lower priority: v1 batch use is export/conversion, which writes new files (D-17). | C | ❓ (a changed hash resets tags to `pending`) |
| FR-31 | **Documented database:** versioned schema documentation, stable read-only SQL views, safe concurrent reads while a scan runs. Direct writes are best effort: unsupported and at the user's own risk (D-16). | S | ❌ |

### Configuration
| ID | Requirement | P | Today |
|---|---|---|---|
| FR-18 | **User configuration file** (profile): UI language, tag language, provider/model/endpoint, tag aliases, filename patterns, camera rules, data directory. | M | ✅ (TOML profile, validated; the provider settings grow with phase 2) |
| FR-19 | The author's setup becomes **an example profile**, not code. | M | ✅ (`examples/profile-author.toml`; not installed automatically on the author's machine) |

## 5. Non-functional requirements

| ID | Requirement | P | Today |
|---|---|---|---|
| NFR-1 | **Scale: 100,000 photos.** Grid, filters, `/folders`, `/api/day-counts` stay responsive. Thresholds to be fixed (proposal: < 1 s p95) and verified on a synthetic catalog. | M | 🟡 (warm cache: every page ≤ 285 ms at 100k synthetic and ≤ 270 ms at 50.1k real, date tree included; cold cache and NAS not measured, see [benchmarks](benchmarks.md)) |
| NFR-2 | **Cross-platform:** macOS, Windows, Linux with the same features; test suite in CI on all three. | M | ✅ (suite green on macOS, Windows, Linux × Python 3.10 and 3.14; the first run found two Windows path bugs in the viewer, now fixed) |
| NFR-3 | **Data in the OS-standard directories** (Application Support / AppData / XDG), not `~/.photocatalog`. | S | 🟡 (new installs use the OS folders; an existing `~/.photocatalog` is kept and never moved; no migrate command) |
| NFR-4a | **No terminal after installation.** One command (or shortcut) starts the app and opens the browser; scanning, setup, provider choice and maintenance all happen in the viewer. | M | 🟡 (`photocatalog` alone starts it and opens the browser; scanning, setup and most of maintenance are in the viewer; `prune`, restoring a copy and the remote provider's consent are not yet) |
| NFR-4b | **Installer per OS** (no Python, no pip) for non-technical users. Not delivered by setuptools; deferred past v1 (D-12). | S | ❌ (macOS launcher only) |
| NFR-5 | Hardware needs are stated and degrade gracefully: smaller local model, remote provider, or catalog without tags. | M | 🟡 (the Setup page reads the memory, suggests a model or none, and offers the other choices; not written down as hardware requirements) |
| NFR-6 | **Understandable errors in the UI** (provider unreachable, drive not mounted, model missing, invalid API key), with a suggested action; technical detail stays in the log. | M | 🟡 |
| NFR-7 | **Versioned schema migrations:** a catalog from an earlier version upgrades with no loss and no manual step. | M | ✅ (`PRAGMA user_version`, ordered migrations, backup first, newer catalogs refused; verified on a copy of the 48,708-photo catalog) |
| NFR-8 | **Robust paths:** drive letters and UNC on Windows, case sensitivity, Unicode normalization (macOS NFD vs NFC) without identical files appearing moved or duplicated. | M | 🟡 (case and accent respelling fixed and tested on macOS; the suite passes on Windows CI, but drive letters and UNC are only covered where tests exercise them: no real-Windows or UNC scan has been run) |
| NFR-9 | Crash resilience: each photo is saved immediately; no scan restarts from zero. | M | ✅ |
| NFR-10 | Bounded memory: exports and large lists stream. | M | ✅ |
| NFR-11 | **Updates are manual.** No automatic network check (INV-1). | M | ✅ |
| NFR-12 | **Accessible viewer: WCAG 2.2 level AA.** Every screen works with the keyboard alone, has a visible focus, a name on every control and image, text at 4.5:1 contrast in light and dark, targets of at least 24 px, no motion when the system asks for less. Checked by `tests/test_viewer_accessibility.py` (structure, contrast) and by a keyboard walkthrough per screen ([ux-review](ux-review.md)). | M | 🟡 (baseline in place and tested; the walkthrough with a screen reader and the people test are not done) |

## 6. Generalizations needed

| Today (author-specific) | Becomes |
|---|---|
| `CURATED_ALIASES` in `tags.py` (protest, demonstrators, marching…) | Data: neutral default aliases + user file |
| Fixed English `PROMPT` in `vision.py` | Per-language template; the technical instructions (JSON, no colors) are not editable |
| Italian as fixed UI default | System language |
| macOS-only `.app` launcher | One start command on every OS (NFR-4a), installers later (NFR-4b) |
| `~/.photocatalog` | Standard directories (NFR-3) |
| `dates.py` heuristics tuned on the author's cameras and counters | Optional, off by default, parameters in the profile (FR-16) |
| `OLLAMA_URL`, model, timeouts in `config.py` | User configuration and provider interface (FR-18, FR-20) |
| Ollama-only `vision.py` | Provider abstraction (FR-20): done, `providers.py` |

## 7. Constraints and decisions

- **Language:** code, documentation and UI sources in English. Translations of the UI: it and en for now.
- **License:** GPL-3.0-or-later. Current dependencies (Pillow, requests, piexif, Flask, rawpy/LibRaw, pillow-heif) are compatible. Confirmed with plugins in mind (D-14).
- **Build:** setuptools, Python ≥ 3.10, SQLite, Flask. v1 is installed with `pipx`/`pip`; per-OS installers come later (D-12).
- **Ollama** is optional but recommended; remote Ollama and remote APIs are allowed, always opt-in (INV-1).
- **File management:** one photo at a time from the viewer (FR-33, FR-34, D-18): Trash, no permanent delete, a review page as the dry run. Batch rename/move and an undo are still not in v1.
- **Extension model:** boundaries first (user configuration, external commands, documented database). An in-process Python plugin API is not in v1 (Q-9).
- **Local API** for external apps: possible later, not a priority. It relies on INV-5.

## 8. Decision log

| # | Decision |
|---|---|
| D-1 | A remote Ollama (another computer) is allowed. |
| D-2 | Time to tag cannot be avoided: the user is warned before a run, with the estimate measured on their own machine (FR-22). |
| D-3 | Weak hardware is handled by remote APIs, not by a hardware floor (FR-20, NFR-5). |
| D-5 | Updates are manual (NFR-11). |
| D-7 | GPL-3.0-or-later (LGPL was considered: it only matters if third parties are to ship closed plugins that link into the app; dependency compatibility is the same under both); everything in English. |
| D-8 | UI languages stay it and en. |
| D-9 | Guessed dates stay optional and improvable (FR-16). |
| D-10 | Viewer stays desktop-only, loopback-only (INV-5). |
| D-11 | Remote providers are opt-in, with consent given when the API is added (FR-21), not on every run. Pre-run summary still names provider and photo count (FR-22). |
| D-12 | v1 is installed with setuptools/pipx; setuptools cannot serve non-technical users, so installers are deferred (NFR-4b). The non-technical promise is kept for everything *after* installation (NFR-4a). |
| D-13 | RAW support is whatever LibRaw reads, identical on every OS (FR-1). |
| D-14 | License stays GPL-3.0-or-later even with extensions; the invariants apply to the **core only**: extensions and external commands are the user's responsibility. Closed-source extensions for companies are not a goal. |
| D-15 | Extensibility wanted: users manage the database as they prefer, open trusted external software from the app, and run batch operations on photos (FR-27 to FR-31). |
| D-16 | The database is documented and readable (stable views), but direct writes are best effort and at the user's risk; the schema is not frozen (NFR-7 keeps priority). |
| D-17 | Batch operations in v1 are export and conversion, run as external commands; rename/move is not a v1 use case. |
| D-18 | INV-2 relaxed (2026-11-29, the author's decision) so the viewer can delete a photo's file and edit its date and tags in the file. Safeguards: off by default behind a profile switch, one photo at a time, a confirmation page with the exact change, the Trash instead of delete, JPEG only for writes, refusal over guessing, and POSTs accepted only for `localhost`/`127.0.0.1` host names (DNS rebinding). Batch commands keep INV-2 whole. |

## 9. Open questions

| ID | Question |
|---|---|
| Q-4 | Which remote APIs in v1: only an OpenAI-compatible endpoint (also covers many local servers), or specific providers? |
| Q-5 | Is the "local only" folder flag (FR-26) wanted, given that photographers often hold client work under NDA? |
| Q-6 | Performance thresholds for NFR-1. Proposal in [benchmarks](benchmarks.md): pages under 500 ms warm at 100k, no-change rescan under 10 s per 100k local files; a NAS threshold needs a measurement on the real NAS first. |
| Q-9 | Is an **in-process Python plugin API** (e.g. third-party inference providers, date sources) still wanted, or are the boundaries above enough for v1? |
