import functools
import json
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from . import color_extract, config, db, exif_extract, providers, raw_extract, thumbnails, vision
from .hashing import sha256_file, stat_fingerprint

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ScanSummary:
    scanned: int = 0
    added: int = 0
    updated: int = 0
    moved: int = 0
    unchanged: int = 0
    skipped: list[str] = field(default_factory=list)
    tagged: int = 0
    tag_errors: int = 0
    tag_seconds: float = 0.0  # the sum of every photo's own time
    tag_wall_seconds: float = 0.0  # the time stage B took (less than the sum when photos run in parallel)
    tokens_in: int = 0  # what the provider reported using (0 when it does not say)
    tokens_out: int = 0


@functools.lru_cache(maxsize=256)
def _pattern_regex(pattern: str) -> re.Pattern:
    """``*`` and ``?`` are the only wildcards; ``[`` and everything else is a literal character."""
    return re.compile("".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern))


def _fold(text: str) -> str:
    """Same name however it is spelled: composed or decomposed accents, any case."""
    return unicodedata.normalize("NFC", text).casefold()


def is_excluded(relative: str, patterns) -> bool:
    """Is this path, relative to the scanned folder and written with '/', excluded?

    A pattern without a '/' matches the name of any folder or file on the way (``@eaDir``, ``*.tmp``);
    one with a '/' matches the path from the scanned folder (``Exports/web*``), and so everything
    below it. Matching ignores case and how accents are composed. ``*`` and ``?`` are the only
    wildcards (a ``[`` is just a bracket)."""
    parts = [_fold(p) for p in relative.replace("\\", "/").strip("/").split("/")]
    for pattern in patterns:
        pattern = _fold(pattern.replace("\\", "/").strip("/"))
        if not pattern:
            continue
        regex = _pattern_regex(pattern)
        if "/" in pattern:
            if any(regex.fullmatch("/".join(parts[:i])) for i in range(1, len(parts) + 1)):
                return True
        elif any(regex.fullmatch(part) for part in parts):
            return True
    return False


def iter_image_files(folder: Path, skip_raw: bool = False, exclude=None):
    """Image files under ``folder``, in path order. Excluded folders are not entered at all (a NAS's
    system folders can hold more files than the photos). ``exclude`` defaults to the profile's."""
    patterns = list(config.SCAN_EXCLUDE if exclude is None else exclude)
    found = []
    for current, dirs, names in os.walk(folder):
        here = Path(current)
        relative = here.relative_to(folder).as_posix()
        prefix = "" if relative == "." else relative + "/"
        if patterns:
            dirs[:] = [d for d in dirs if not is_excluded(prefix + d, patterns)]
        for name in names:
            path = here / name
            suffix = path.suffix.lower()
            if skip_raw and suffix in raw_extract.RAW_EXTENSIONS:
                continue
            if suffix not in config.SUPPORTED_EXTENSIONS:
                continue
            if patterns and is_excluded(prefix + name, patterns):
                continue
            if path.is_file():
                found.append(path)
    yield from sorted(found)


def _format_duration(seconds: float) -> str:
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _eta(done: int, total: int, started: float) -> str:
    """Time left, extrapolated from the wall-clock rate of this stage so far."""
    return _format_duration((time.monotonic() - started) / done * (total - done))


def _is_under(path_str: str, folder: Path) -> bool:
    """True if path_str is `folder` itself or lives anywhere beneath it. `folder` must be resolved."""
    return Path(path_str).is_relative_to(folder)


def _drop_thumbnail_if_unused(conn: sqlite3.Connection, file_hash: str) -> None:
    """Thumbnails are named by content hash and shared by identical copies; delete only the last one."""
    if not db.get_images_by_hash(conn, file_hash):
        thumbnails.thumbnail_path(file_hash).unlink(missing_ok=True)


def _vanished_twin(
    conn: sqlite3.Connection, path: Path, size: int, mtime: float
) -> sqlite3.Row | None:
    """A cataloged row with this file's name, size and mtime whose own path no longer exists."""
    for row in db.get_images_by_fingerprint(conn, size, mtime):
        if Path(row["path"]).name == path.name and not Path(row["path"]).exists():
            return row
    return None


def _respelled(old: str, new: str) -> bool:
    """True if `old` and `new` are the very same file entry spelled two ways.

    On case-insensitive filesystems (macOS and Windows by default) the old spelling of a file
    renamed only in case still "exists", and macOS/Windows/Linux disagree on whether é as one
    code point and as e + accent are one name. Without this the rename would look like an extra
    copy and add a second row. The `samefile` check keeps two real files apart (hard links
    have different names, and on case-sensitive volumes `A.jpg` and `a.jpg` are different files).
    """
    def key(path: str) -> str:
        return unicodedata.normalize("NFC", path).casefold()

    if old == new or key(old) != key(new):
        return False
    try:
        return os.path.samefile(old, new)
    except OSError:
        return False


def _insert_duplicate(
    conn: sqlite3.Connection, original: sqlite3.Row, path_str: str, size: int, mtime: float
) -> None:
    """Catalog another copy of an already-known file, reusing its extracted data and tags."""
    now = _now()
    fields = {key: original[key] for key in original.keys() if key != "id"}
    fields.update(
        path=path_str, file_size=size, mtime=mtime, added_at=now, updated_at=now,
        burst_id=None,  # derived: the copy is placed by the next detection, not by its original
    )
    new_id = db.insert_image(conn, fields)
    db.set_tags(conn, new_id, db.get_tags_for_image(conn, original["id"]))


def _extract_static_fields_raw(path: Path, file_hash: str) -> dict | None:
    """Same as _extract_static_fields, for RAW files: everything is derived from
    the embedded JPEG preview rather than full demosaicing of the sensor data."""
    try:
        preview_img, preview_bytes, (width, height) = raw_extract.extract_preview(path)
    except raw_extract.RawPreviewError:
        return None

    with preview_img:
        exif = exif_extract.extract_exif(path, fallback_bytes=preview_bytes)
        promoted = exif_extract.promote_fields(exif)
        color = color_extract.dominant_color_from_image(preview_img)
        thumbnails.generate_thumbnail_from_image(preview_img, file_hash)

    fields = {
        "width": width,
        "height": height,
        "format": path.suffix.upper().lstrip("."),
        "orientation": exif_extract.display_orientation(width, height, exif),
        "exif_json": json.dumps(exif),
        "dominant_color_hex": color["hex"],
        "dominant_color_name": color["name"],
        "palette_json": color_extract.palette_to_json(color["palette"]),
    }
    fields.update(promoted)
    return fields


def _extract_static_fields(path: Path, file_hash: str) -> dict | None:
    """Everything that doesn't need the network: dimensions, EXIF, color, thumbnail."""
    if path.suffix.lower() in raw_extract.RAW_EXTENSIONS:
        return _extract_static_fields_raw(path, file_hash)

    try:
        img = Image.open(path)
    except (UnidentifiedImageError, OSError):
        return None

    with img:
        width, height = img.size  # true size: read before draft() shrinks it
        fmt = img.format
        exif = exif_extract.extract_exif(path)
        # One decode feeds both the color analysis and the thumbnail. For JPEG, draft()
        # lets the decoder produce a 1/2, 1/4 or 1/8 size image directly (never smaller
        # than the thumbnail), several times cheaper than a full-resolution decode; it is
        # a no-op for other formats.
        img.draft("RGB", config.THUMBNAIL_SIZE)
        img.load()
        color = color_extract.dominant_color_from_image(img)
        thumbnails.generate_thumbnail_from_image(img, file_hash)

    promoted = exif_extract.promote_fields(exif)

    fields = {
        "width": width,
        "height": height,
        "format": fmt,
        "orientation": exif_extract.display_orientation(width, height, exif),
        "exif_json": json.dumps(exif),
        "dominant_color_hex": color["hex"],
        "dominant_color_name": color["name"],
        "palette_json": color_extract.palette_to_json(color["palette"]),
    }
    fields.update(promoted)
    return fields


def scan_stage_a(
    conn: sqlite3.Connection,
    folder: Path,
    summary: ScanSummary,
    cancel_event: threading.Event | None = None,
    skip_raw: bool = False,
    exclude=None,
) -> bool:
    """Walk the folder, dedupe by hash, and populate everything that needs no network.
    ``exclude``: patterns for folders and files to leave out (see ``is_excluded``); default the profile's.

    Returns False if cancel_event was set before the walk finished, True otherwise.
    """
    logger.info("scan stage A starting: folder=%s", folder)
    t0 = time.monotonic()
    files = list(iter_image_files(folder, skip_raw=skip_raw, exclude=exclude))
    total = len(files)
    logger.info("scan stage A: found %d image files", total)
    left_out = {row["path"] for row in db.removed_paths(conn)}  # taken out of the catalog on purpose
    last_progress = time.monotonic()
    for path in files:
        if cancel_event is not None and cancel_event.is_set():
            return False
        if time.monotonic() - last_progress >= config.PROGRESS_LOG_INTERVAL_SECONDS:
            last_progress = time.monotonic()
            logger.info(
                "scan stage A: %d/%d files (%d added, %d updated, %d moved, %d unchanged, %d skipped)",
                summary.scanned, total, summary.added, summary.updated, summary.moved,
                summary.unchanged, len(summary.skipped),
            )
        summary.scanned += 1
        path_str = str(path.resolve())
        if path_str in left_out:
            continue

        size, mtime = stat_fingerprint(path)
        existing = db.get_image_by_path(conn, path_str)

        if existing and existing["file_size"] == size and existing["mtime"] == mtime:
            summary.unchanged += 1
            continue

        # Same name, size and mtime as a row whose file is gone: the same file seen from a
        # new path (typically a disk remounted as "Untitled 1"). Repoint it and keep the
        # stored hash instead of re-reading the whole file.
        if existing is None:
            vanished = _vanished_twin(conn, path, size, mtime)
            if vanished is not None:
                db.update_image(conn, vanished["id"], {"path": path_str, "updated_at": _now()})
                summary.moved += 1
                continue

        try:
            file_hash = sha256_file(path)
        except OSError as exc:
            logger.warning("skipped %s: could not hash (%s)", path_str, exc)
            summary.skipped.append(path_str)
            continue

        if existing and existing["file_hash"] == file_hash:
            db.update_image(
                conn, existing["id"], {"mtime": mtime, "updated_at": _now()}
            )
            summary.unchanged += 1
            continue

        # A path we've never seen holding content we already know is either a move
        # (the old path is gone) or an extra copy (the old path is still there).
        # A path that already has a row is a content change and is handled below;
        # re-pointing another row at it would violate the UNIQUE path constraint.
        if existing is None:
            siblings = db.get_images_by_hash(conn, file_hash)
            if siblings:
                moved_from = next(
                    (
                        r for r in siblings
                        if not Path(r["path"]).exists() or _respelled(r["path"], path_str)
                    ),
                    None,
                )
                if moved_from is not None:
                    db.update_image(
                        conn,
                        moved_from["id"],
                        {
                            "path": path_str,
                            "file_size": size,
                            "mtime": mtime,
                            "updated_at": _now(),
                        },
                    )
                    summary.moved += 1
                else:
                    _insert_duplicate(conn, siblings[0], path_str, size, mtime)
                    summary.added += 1
                continue

        try:
            static_fields = _extract_static_fields(path, file_hash)
        except Exception as exc:  # noqa: BLE001 - one corrupt file must not abort the whole scan
            logger.warning("skipped %s: extraction failed (%s: %s)", path_str, type(exc).__name__, exc)
            summary.skipped.append(path_str)
            continue
        if static_fields is None:
            logger.warning("skipped %s: unreadable/unsupported image data", path_str)
            summary.skipped.append(path_str)
            continue

        now = _now()
        if existing:
            fields = {
                **static_fields,
                "file_hash": file_hash,
                "file_size": size,
                "mtime": mtime,
                "updated_at": now,
                "tags_status": "pending",
                "vision_raw_response": None,
                "error_message": None,
                # The file changed and was read again: a guess made for the old one may be stale
                # (the new one may even carry a real date); `dates infer` can make it afresh.
                "date_inferred": None,
                "date_source": None,
                "burst_id": None,  # its time may have changed: detection groups it again
            }
            db.update_image(conn, existing["id"], fields)
            _drop_thumbnail_if_unused(conn, existing["file_hash"])
            summary.updated += 1
        else:
            fields = {
                **static_fields,
                "path": path_str,
                "file_hash": file_hash,
                "file_size": size,
                "mtime": mtime,
                "added_at": now,
                "updated_at": now,
                "tags_status": "pending",
            }
            db.insert_image(conn, fields)
            summary.added += 1

    logger.info(
        "scan stage A finished in %.1fs: folder=%s scanned=%d added=%d updated=%d "
        "moved=%d unchanged=%d skipped=%d",
        time.monotonic() - t0,
        folder,
        summary.scanned,
        summary.added,
        summary.updated,
        summary.moved,
        summary.unchanged,
        len(summary.skipped),
    )
    return True


def _pending_rows(conn, retry_errors: bool, folder: Path | None, exclude=None, skip_ids=()):
    rows = db.images_by_status(conn, ["pending"] + (["error"] if retry_errors else []))
    if skip_ids:
        rows = [r for r in rows if r["id"] not in skip_ids]
    if folder is not None:
        root = folder.resolve()
        before = len(rows)
        rows = [r for r in rows if _is_under(r["path"], root)]
        logger.info("scan stage B: folder filter %s kept %d/%d rows", folder, len(rows), before)
        patterns = list(config.SCAN_EXCLUDE if exclude is None else exclude)
        if patterns:  # catalogued before the pattern existed: never tagged (or paid for), left pending
            kept = [r for r in rows if not is_excluded(Path(r["path"]).relative_to(root).as_posix(), patterns)]
            if len(kept) < len(rows):
                logger.info("scan stage B: %d rows are excluded by the scan patterns and are not tagged",
                            len(rows) - len(kept))
            rows = kept
    return rows


def count_pending(conn, retry_errors: bool = False, folder: Path | None = None, exclude=None, skip_ids=()) -> int:
    """How many photos stage B would tag now (for the pre-run summary)."""
    return len(_pending_rows(conn, retry_errors, folder, exclude, skip_ids))


def _tag_in_worker(path: Path, model: str, provider):
    """The part of tagging that needs no database: safe to run on a worker thread."""
    start = time.monotonic()
    try:
        tags, raw = vision.generate_tags(path, model=model, provider=provider)
    except BaseException as exc:  # handed back to the main thread, which owns the connection
        return None, None, time.monotonic() - start, exc
    return tags, raw, time.monotonic() - start, None


def scan_stage_b(
    conn: sqlite3.Connection,
    summary: ScanSummary,
    model: str | None = None,
    retry_errors: bool = False,
    cancel_event: threading.Event | None = None,
    folder: Path | None = None,
    provider=None,
    limit: int | None = None,
    exclude=None,
    skip_ids=(),
    attempted: set | None = None,
) -> bool:
    """Tag every pending (and optionally errored) image through the configured provider.

    If `folder` is given, rows whose `path` is not under `folder` are skipped
    without being marked done or error. This keeps a folder-scoped run from
    accidentally tagging stale DB rows that live elsewhere on disk. ``limit`` stops after that many
    photos (the sample that measures speed before the user is asked to go on). ``provider`` defaults
    to the profile's; pass one to keep its token counters across calls. Photos under ``folder`` that
    ``exclude`` (default the profile's patterns) leaves out are not tagged. ``skip_ids`` are left
    alone and ``attempted`` collects the ids this call tried, so a later call does not repeat them.

    ``config.PROVIDER_CONCURRENCY`` photos are in flight at once (1: strictly one after the other).
    Only the main thread touches the database. Returns False if cancel_event was set before tagging
    finished, True otherwise. Raises vision.VisionUnavailable if the provider can't be reached,
    refuses the key or doesn't have the model; photos already in flight are finished and saved first.
    """
    rows = _pending_rows(conn, retry_errors, folder, exclude, skip_ids)
    if limit is not None:
        rows = rows[:limit]

    model = model or config.DEFAULT_VISION_MODEL
    if provider is None and rows:
        provider = providers.default_provider()  # once per run: it reads the consent and the key
    workers = max(1, min(config.PROVIDER_CONCURRENCY, config.MAX_CONCURRENCY, len(rows) or 1))
    logger.info("scan stage B starting: model=%s images_to_tag=%d workers=%d", model, len(rows), workers)
    t0 = time.monotonic()
    tokens_before = (getattr(provider, "tokens_in", 0), getattr(provider, "tokens_out", 0))
    total = len(rows)
    state = {"cancelled": False, "unavailable": None}

    def record(done: int, row, path: Path, outcome) -> None:
        tags, raw, elapsed, error = outcome
        if not db.image_exists(conn, row["id"]):  # taken out of the catalog while it was in flight
            logger.info("[%d/%d] %s left the catalog while being tagged: result dropped", done, total, path)
            return
        if error is None:
            db.record_tagging_event(conn, model, elapsed, True, _now())
            logger.info(
                "[%d/%d] tagged %s in %.1fs (ETA %s, model=%s): %s",
                done, total, path.name, elapsed, _eta(done, total, t0), model, ", ".join(tags),
            )
            db.set_tags(conn, row["id"], tags)
            db.update_image(conn, row["id"], {
                "tags_status": "done", "vision_model": model, "vision_raw_response": raw,
                "error_message": None, "updated_at": _now(),
            })
            summary.tagged += 1
            summary.tag_seconds += elapsed
        elif isinstance(error, vision.VisionUnavailable):
            # Not this image's fault: leave it pending rather than marking the whole
            # catalog as errored, and stop instead of failing every remaining image.
            logger.error("tagging aborted, vision backend unavailable (model=%s): %s", model, error)
            state["unavailable"] = state["unavailable"] or error
        elif isinstance(error, (OSError, vision.VisionError)):
            db.record_tagging_event(conn, model, elapsed, False, _now())
            logger.warning(
                "[%d/%d] tagging failed for %s after %.1fs (ETA %s, model=%s): %s",
                done, total, path, elapsed, _eta(done, total, t0), model, error,
            )
            db.update_image(conn, row["id"], {
                "tags_status": "error", "vision_model": model,
                "error_message": str(error), "updated_at": _now(),
            })
            summary.tag_errors += 1
        else:
            raise error  # a bug, not a tagging failure: do not hide it

    def next_row(rows_iter):
        """The next photo whose file still exists (the others are counted as skipped), or None."""
        for done, row in rows_iter:
            if cancel_event is not None and cancel_event.is_set():
                state["cancelled"] = True
                return None
            path = Path(row["path"])
            if path.exists():
                if attempted is not None:
                    attempted.add(row["id"])
                return done, row, path
            logger.warning("[%d/%d] skipping %s: file no longer exists", done, total, path)
            summary.skipped.append(str(path))
        return None

    rows_iter = iter(enumerate(rows, 1))
    if workers == 1:
        while state["unavailable"] is None:
            nxt = next_row(rows_iter)
            if nxt is None:
                break
            done, row, path = nxt
            record(done, row, path, _tag_in_worker(path, model, provider))
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            running = {}
            while True:
                while len(running) < workers and state["unavailable"] is None and not state["cancelled"]:
                    nxt = next_row(rows_iter)
                    if nxt is None:
                        break
                    done, row, path = nxt
                    running[pool.submit(_tag_in_worker, path, model, provider)] = (done, row, path)
                if not running:
                    break
                finished, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in finished:
                    done, row, path = running.pop(future)
                    record(done, row, path, future.result())

    summary.tag_wall_seconds += time.monotonic() - t0
    summary.tokens_in += getattr(provider, "tokens_in", 0) - tokens_before[0]
    summary.tokens_out += getattr(provider, "tokens_out", 0) - tokens_before[1]
    if state["unavailable"] is not None:
        raise state["unavailable"]
    logger.info(
        "scan stage B finished in %.1fs: model=%s tagged=%d errors=%d skipped=%d",
        time.monotonic() - t0, model, summary.tagged, summary.tag_errors, len(summary.skipped),
    )
    return not state["cancelled"]


def prune(
    conn: sqlite3.Connection, folder: Path | None = None, exclude=None, dry_run: bool = False
) -> list[str]:
    """Remove catalog entries whose source file no longer exists. Returns removed paths.

    If `folder` is given, only entries under it are considered, so pruning after a
    folder-scoped scan can't wipe photos that live on an unmounted volume. With a folder, entries
    that its exclusion patterns (``exclude``, default the profile's) now leave out go too: that is how
    files catalogued before a pattern was written get cleaned up. Without a folder there is no
    "relative to" to match against, so only missing files are removed. ``dry_run`` only lists them.
    """
    root = folder.resolve() if folder is not None else None
    patterns = list(config.SCAN_EXCLUDE if exclude is None else exclude) if root is not None else []
    removed = []
    for row in conn.execute("SELECT id, path, file_hash FROM images").fetchall():
        if root is not None and not _is_under(row["path"], root):
            continue
        excluded = bool(patterns) and is_excluded(Path(row["path"]).relative_to(root).as_posix(), patterns)
        if excluded or not Path(row["path"]).exists():
            if dry_run:
                removed.append(row["path"])
                continue
            db.delete_image(conn, row["id"])
            _drop_thumbnail_if_unused(conn, row["file_hash"])
            removed.append(row["path"])
    return removed
