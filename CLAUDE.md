# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

Use the project venv (`.venv/`; the untracked `venv/` dir is not the one the macOS launcher expects).

```bash
pip install -e ".[dev]"                 # add ".[heic]" for iPhone HEIC support
.venv/bin/pytest                         # full suite
.venv/bin/pytest tests/test_scanner.py::test_name   # single test
photocatalog scan <folder> [--model M] [--no-tag] [--no-scan] [--retry-errors] [--prune]
photocatalog serve [--host --port --debug]           # viewer on http://127.0.0.1:8765; --host must be loopback (no auth)
python scripts/bench_catalog.py [--photos N --scan-files N --db PATH]   # synthetic 100k catalog + page timings
photocatalog stats | prune [--yes] | compact
scripts/build_macos_app.sh [dest]        # builds the Photocatalog.app launcher (needs .venv/bin/photocatalog)
```

No linter/formatter is configured. Tagging needs a running local Ollama with the vision model pulled (default `qwen3-vl:8b`); tests don't need it, and `tests/conftest.py` redirects thumbnails/logs to a temp dir so the suite never touches `~/.photocatalog`.

## Architecture

Single package `src/photocatalog/` with a CLI (`cli.py`, argparse subcommands) and a Flask viewer (`viewer/`) over one SQLite catalog. Runtime data lives outside the repo in `~/.photocatalog/` (`catalog.db`, `thumbnails/`, `logs/`); all paths and tunables (Ollama URL, model, timeouts, supported extensions, page size, log rotation) are in `config.py`.

### Two-stage scan (`scanner.py`)
- **Stage A** (`scan_stage_a`) walks the folder with no network: skips files whose size+mtime are unchanged; a new path matching the name+size+mtime of a row whose file is gone is a move repointed **without hashing** (remounted disks); otherwise hashes (SHA-256) and classifies. A path with **no row yet** and known content is a *move* (a row with that hash whose old path is gone → repoint it) or an *extra copy* (all old paths still exist → new row cloned from the original, tags included). A file merely *respelled* (renamed only in case, or NFC↔NFD accents) is a move, not a copy: on case-insensitive filesystems its old path still "exists", so `_respelled` requires an equal NFC+casefold path **and** `os.path.samefile` (hard links stay two copies; `tests/test_paths.py`). A path that **already has a row** with a new hash is an *update* (re-extracted, reset to `tags_status='pending'`) — never route that through the move logic, `path` is UNIQUE. `file_hash` is therefore **not unique**: identical copies share a hash and a thumbnail (named by hash), so use `db.get_images_by_hash` and only delete a thumbnail when no row references it. Extraction errors on a single file are logged and the file is skipped; they must not abort the scan.
- **Stage B** (`scan_stage_b`) tags every `pending` row (plus `error` rows with `retry_errors`) through Ollama (`vision.py`). It is scoped to the scanned `folder` by path (browser scans must pass `folder=` too). `vision.VisionUnavailable` (Ollama unreachable, or 404 for a missing model) aborts the stage and leaves rows `pending`; per-image failures raise plain `VisionError` and mark that row `error`. Each row is committed immediately, so a crash resumes where it left off; each attempt's duration is recorded in `tagging_events` (feeds the per-model speed stats).
- **Tagging speed (measured against the real catalog, ~40 s/image before):** nearly all time is the model's generated tokens, not image handling. `qwen3-vl:8b` is a *thinking* model, so `vision.PROMPT` ends by asking it not to reason (≈30% faster, similar tags). `vision.py` also sends `options.num_ctx = VISION_NUM_CTX`: qwen3-vl's default 262144-token context made Ollama allocate ~46 GB for a 6 GB model (`ollama ps`: 51%/49% CPU/GPU) on a 32 GB Mac, which swapped; at 8192 it is 6.8 GB, 100% GPU. The `format` is a JSON schema (`TAGS_SCHEMA`), not plain `"json"`: `qwen3-vl:8b-instruct` otherwise repeats the `tags` key instead of writing a list. `qwen3-vl:8b-instruct` (no reasoning, ~50 tokens out) took 6.2 s/image on 20 mixed RAW/JPEG photos vs ~28 s for the thinking model, with 12.8 vs 9 tags on average, a bit more generic. When timing a model, use different photos each run: Ollama caches the prefill of an identical image+prompt (2 s instead of 6 s). Things already tried that do **not** help: `think: false` (ignored by this model), a smaller `VISION_IMAGE_MAX_DIMENSION` (Ollama sends the same ~1147 prompt tokens regardless), and parallel requests (aggregate throughput stayed flat), so keep stage B sequential. Wide columns are still costly, so avoid `SELECT *` over many rows (`db.images_by_status` returns only `id, path`).
- Both stages accept a `threading.Event` for cancellation, checked at file boundaries, and return `False` if cancelled.
- RAW files (ARW/CR2/CR3/NEF/RAF) are never demosaiced: `raw_extract.py` pulls the embedded JPEG preview, and EXIF, color, thumbnail and vision input are all derived from it (true sensor size is still stored as width/height).

### Guessed dates (`dates.py`)
`photocatalog dates infer [--originals FOLDER...] [--sources ...] [--apply]` / `dates clear [--source S]`. For photos with no usable EXIF date it writes a guess to `date_inferred` + `date_source` (`filename`, `twin`, `original`), never touching `exif_datetime_original`; `plan_inference` writes nothing (the CLI prints a dry run, `--apply` backs up first). File mtime is deliberately not a source: on the real catalog ~9000 stripped photos carried only three copy days. `twin` and `original` require the folder's camera model (`CameraByFolder`: the model ≥90% of ≥5 dated photos agree on, nearest folder upward) because counters wrap and bodies share prefixes; shape is `dates.aspect` (long/short side, rotation-insensitive). `check_twin_rule` measures the twin rule on photos whose date is known (leave-one-out). Scanner updates reset the guess (the changed file may now have a real date). Original reads are EXIF-only (`exif_extract`), RAW via piexif then the embedded preview.

### Tags (`tags.py`)
The vocabulary is kept small by `plan_consolidation`/`apply_aliases` (CLI: `photocatalog tags consolidate [--apply]`, `tags merge`): formatting, plural→existing singular (`NOT_PLURALS` guards false pairs like glasses/glass), word order, `CURATED_ALIASES` synonyms, junk. Merges are stored in `tag_aliases` and `db.set_tags` runs every new tag through `canonical_name`, so scans keep landing on merged names; junk tags are dropped there too. `--apply` backs the catalog up first. Every command that rewrites or deletes catalog data in bulk (`tags`, `dates`, `prune`, `compact`) calls `cli._backup_catalog` before it writes; keep that for new ones (`tests/test_cli_backups.py`).

### Database (`db.py`)
`images.orientation` (`landscape`/`portrait`/`square`) is the *displayed* orientation: stored `width`/`height` are raw pixels (RAW: sensor size, so almost everything looked landscape) and `exif_extract.display_orientation` applies the EXIF Orientation tag (5-8 swap axes). `connect()` runs `_migrate` for catalogs created before a column existed (ALTER + backfill from stored data); follow that pattern for new columns.

EXIF passes through `exif_extract.slim_exif` before storage: `MakerNote` (opaque vendor binary, once ~84% of a 625 MB catalog) is dropped and XMP is stored as unpadded text. Catalogs written before that are cleaned with `photocatalog compact` (rewrite + `VACUUM`). The photos carry no usable unique ID in EXIF (no `ImageUniqueID`, serials or sub-seconds), so identity is the SHA-256 content hash.

`connect()` runs the `SCHEMA` script on every open (`CREATE TABLE IF NOT EXISTS`) — there is no migration system, so adding a column to an existing table needs explicit handling. Tables: `images` (with promoted EXIF columns plus raw `exif_json`), `tags`, `image_tags` (cascade deletes, `foreign_keys` is ON), `tagging_events`. Row access is via `sqlite3.Row`.

### Viewer (`viewer/`)
- `app.py`: `create_app(db_path)` factory; one connection per request via `flask.g`. Filter parsing (`_parse_filters`) is shared by the grid (`/`) and `/export.csv` so the export matches the current filters. EXIF dates are stored as `YYYY:MM:DD HH:MM:SS` while the UI takes `YYYY-MM-DD`, so the date filters compare normalized prefixes (`_date_clause`). A `before_request` hook rejects POSTs whose `Origin` isn't this host (local-server CSRF), and CSV cells are prefixed against spreadsheet formula injection. The grid selects only the columns the cards need and sorts via the composite `idx_images_sort`; `/export.csv` streams from its own DB connection (a full export of a ~10k-image catalog is ~600 MB, building it in memory took 5 GB). The from/to date filters use the dependency-free popup calendar in `static/calendar.js` (config injected by `_filters.html` as `window.CALENDAR_CONFIG`), fed by `/api/day-counts` (same filters as the grid minus the dates). The filter bar (`_filters.html`) is shared by the grid and `/folders`; `_filter_options` feeds it. `/folders` buckets photos by `SUBSTR` of the EXIF timestamp (year → month → day; `at=YYYY` / `at=YYYY-MM` is the open folder, anything else is the top level) under the same `_parse_filters`; a day links to the grid with `from`=`to`=that day. `_DATE_EXPR` is the date a photo is filed under (its EXIF date when well-formed, else the guess in `images.date_inferred`); the date filters, `/api/day-counts` and the folders all use it, and `_DATE_OK` / `NOT _DATE_OK` split dated buckets from the "no date" folder / `nodate=1` filter, so every photo is in exactly one place (`nodate` and `inferred` stay strings in `filters` because they go straight into `url_for`). `_GUESSED` (`inferred=1`) is a guess standing where EXIF has no date. The grid still sorts by `exif_datetime_original` (keeps `idx_images_sort`), so guessed photos sort after dated ones within a day. Other routes: `/image/<id>`, `/thumb/<id>.jpg`, `POST /open/<id>[?reveal=1]` (opens the file with the OS / reveals it in Finder; loopback clients only), `/scan*`, `/lang/<code>`.
- `jobs.py`: module-level singleton for browser-triggered scans — one background thread, one `_state` dict guarded by `_lock`, one cancel event. Only one scan runs at a time, and CLI-run scans are a separate process and are not tracked in this state (so the global status badge only reflects browser-started scans).
- Values from disk or user input (folder names, errors, model names) must go through `escapeHtml` (defined in `base.html`) before any `innerHTML`.
- `i18n.py`: flat key → string dicts for `it` (the default) and `en`; templates call `t('key')`, language is a cookie. Add every new UI string to **both** languages.
- Templates in `viewer/templates/`, a single `static/style.css`.

### Logging
`logging_setup.setup_logging()` is idempotent (called by both `cli.main` and `create_app`) and writes to stderr plus a rotating file. The CLI's user-facing progress is plain `print`; the per-file trail goes to the logger.

## Notes
- README.md and README.it.md are parallel documents; keep them in sync when changing user-facing behavior.
- HEIC/HEIF is wired up in `photocatalog/__init__.py`: only if `pillow_heif` imports does it register the Pillow opener and add `.heic`/`.heif` to `config.SUPPORTED_EXTENSIONS` (the extension list is therefore not a constant).
- Ollama tagging is deliberately sequential (single local model instance).
