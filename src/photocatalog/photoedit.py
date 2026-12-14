"""What the viewer's "remove" and "edit" buttons do to the catalog and to the user's files.

* ``remove_from_catalog``: the row goes, the file stays, and its path is remembered so a scan does
  not add it back (``photocatalog removed`` lists and releases them). Touches no file: always on.
* ``delete_photo``: the file to the system Trash, then the row. Needs ``[files] allow_changes``.
* ``plan_edit`` / ``apply_edit``: the capture date and the tags, written into the JPEG *and* the
  catalog together (a change to only one would be undone or contradicted by the other at the next
  scan). ``plan_edit`` writes nothing and says what would change: that is the dry run the viewer
  shows before asking for confirmation. Needs ``[files] allow_changes``.

Everything that goes wrong is a ``FileChangeError`` with a ``code`` (see ``filemods``); a file the
code could not change is exactly as it was.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import bursts, config, db, filemods, scanner, tags
from .filemods import FileChangeError
from .hashing import sha256_file, stat_fingerprint

logger = logging.getLogger(__name__)

MAX_TAGS = 60
_DATE_FORMS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")
_TIME_RE = re.compile(r"^\d{4}:\d{2}:\d{2} (\d{2}:\d{2}:\d{2})$")
_DEFAULT_TIME = "12:00:00"  # a date alone: noon, so no time zone moves it to the next day


@dataclass
class EditPlan:
    date_old: str | None  # what the catalog shows now, "YYYY-MM-DD HH:MM:SS"
    date_new: str | None  # EXIF form "YYYY:MM:DD HH:MM:SS"; None: the date stays
    tags_old: list[str]
    tags_new: list[str] | None  # None: the tags stay
    keywords_in_file: list[str] | None  # what the JPEG's XMP holds now (replaced when tags change)

    @property
    def date_new_display(self) -> str | None:
        return self.date_new.replace(":", "-", 2) if self.date_new else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def require_allowed() -> None:
    if not config.FILES_ALLOW_CHANGES:
        raise FileChangeError("disabled")


# ---- removing ----------------------------------------------------------------------------------


def remove_from_catalog(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    """Take the photo out of the catalog and keep scans from adding it back. The path is always
    remembered, even when the file cannot be seen now: an unplugged disk or an offline NAS looks
    the same as a deleted file, and the photo would otherwise return at the next scan. The file is
    not touched."""
    db.delete_image(conn, row["id"])
    scanner._drop_thumbnail_if_unused(conn, row["file_hash"])
    db.remember_removed(conn, row["path"], _now())
    logger.info("removed from the catalog (file kept): %s", row["path"])
    bursts.auto_refresh(conn)  # a burst that lost a shot may be none any more


def remove_many_from_catalog(conn: sqlite3.Connection, rows) -> int:
    """`remove_from_catalog` for a selection: every photo leaves the catalog and its path is
    remembered, in one transaction (all or none). Files are not touched. The caller backs the
    catalog up first (INV-3). Returns how many were removed."""
    rows = list(rows)
    now = _now()
    try:
        for row in rows:
            conn.execute("DELETE FROM images WHERE id = ?", (row["id"],))
            conn.execute("INSERT OR REPLACE INTO removed_paths (path, removed_at) VALUES (?, ?)", (row["path"], now))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    for file_hash in {row["file_hash"] for row in rows}:
        scanner._drop_thumbnail_if_unused(conn, file_hash)
    logger.info("removed %d photos from the catalog (files kept)", len(rows))
    bursts.auto_refresh(conn)
    return len(rows)


def delete_photo(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    """Move the file to the Trash and take the photo out of the catalog. If the Trash refuses,
    nothing changes."""
    require_allowed()
    path = Path(row["path"])
    if not path.exists():  # gone, or on a disk that is not connected: do not claim it was trashed
        raise FileChangeError("file_missing", str(path))
    filemods.move_to_trash(path)
    db.delete_image(conn, row["id"])
    scanner._drop_thumbnail_if_unused(conn, row["file_hash"])
    logger.info("moved to the Trash and removed from the catalog: %s", row["path"])
    bursts.auto_refresh(conn)


# ---- editing -----------------------------------------------------------------------------------


def _parse_date(text: str, current_exif: str | None) -> str:
    text = text.strip().replace("T", " ")
    for form in _DATE_FORMS:
        try:
            moment = datetime.strptime(text, form)
        except ValueError:
            continue
        if form == "%Y-%m-%d":
            kept = _TIME_RE.match(current_exif or "")
            time_part = kept.group(1) if kept else _DEFAULT_TIME
            return moment.strftime("%Y:%m:%d") + " " + time_part
        return moment.strftime("%Y:%m:%d %H:%M:%S")
    raise FileChangeError("bad_date", text)


def _parse_tags(conn: sqlite3.Connection, text: str) -> list[str]:
    result: list[str] = []
    invalid: list[str] = []
    for raw in re.split(r"[,\n;]", text):
        raw = raw.strip()
        if not raw:
            continue
        name = tags.canonical_name(conn, raw)
        if not name:
            invalid.append(raw)
        elif name not in result:
            result.append(name)
    if invalid:
        raise FileChangeError("bad_tags", ", ".join(invalid))
    if len(result) > MAX_TAGS:
        raise FileChangeError("too_many_tags", str(len(result)))
    return result


def plan_edit(conn: sqlite3.Connection, row: sqlite3.Row, date_text: str, tags_text: str | None) -> EditPlan:
    """What saving this form would change. Writes nothing."""
    require_allowed()
    path = Path(row["path"])
    if not path.exists():
        raise FileChangeError("file_missing", str(path))
    if not filemods.can_rewrite(path):
        raise FileChangeError("unsupported_format", path.suffix)
    filemods.check_editable(path)

    current = row["exif_datetime_original"]
    date_new = _parse_date(date_text, current) if date_text.strip() else None
    if date_new == current:
        date_new = None
    tags_old = db.get_tags_for_image(conn, row["id"])
    # the form always posts the tags field: unchanged text is not a request to touch them
    untouched = tags_text is None or tags_text.strip() == ", ".join(tags_old)
    tags_new = None if untouched else _parse_tags(conn, tags_text)
    if tags_new is not None and sorted(tags_new) == sorted(tags_old):
        tags_new = None
    if date_new is None and tags_new is None:
        raise FileChangeError("nothing_to_change")
    shown = current.replace(":", "-", 2) if current and _TIME_RE.match(current) else None
    return EditPlan(
        date_old=shown,
        date_new=date_new,
        tags_old=tags_old,
        tags_new=tags_new,
        keywords_in_file=filemods.read_keywords(path) if tags_new is not None else None,
    )


def apply_edit(conn: sqlite3.Connection, row: sqlite3.Row, plan: EditPlan) -> None:
    """Write the plan into the file, then bring the catalog row in line with the file that is
    now on disk (new hash, size, date, thumbnail) without losing its tags."""
    require_allowed()
    path = Path(row["path"])
    filemods.rewrite_jpeg(path, date=plan.date_new, keywords=plan.tags_new)
    logger.info(
        "edited %s: date %s -> %s, tags %s -> %s",
        path, plan.date_old, plan.date_new, plan.tags_old, plan.tags_new,
    )

    # Whatever happens next, the file now holds the date and tags: the catalog must say so too.
    fields: dict = {"updated_at": _now()}
    if plan.date_new is not None:
        fields.update(exif_datetime_original=plan.date_new, date_inferred=None, date_source=None,  # INV-4
                      burst_id=None)  # a new time may put the photo in another burst, or none
    reread_error: str | None = None
    try:
        size, mtime = stat_fingerprint(path)
        new_hash = sha256_file(path)
        extracted = scanner._extract_static_fields(path, new_hash)
        if extracted is None:
            reread_error = "the file could not be read back"
        else:  # the row now describes the file on disk, so the next scan sees "unchanged"
            fields.update(extracted)
            fields.update(file_hash=new_hash, file_size=size, mtime=mtime)
    except OSError as exc:
        reread_error = str(exc)
    if plan.tags_new is not None and row["tags_status"] in ("pending", "error"):
        fields.update(tags_status="done", error_message=None)  # the model must not overwrite them
    db.update_image(conn, row["id"], fields)
    if plan.tags_new is not None:
        db.set_tags(conn, row["id"], plan.tags_new)
    if plan.date_new is not None:
        bursts.auto_refresh(conn)
    if reread_error is not None:  # the row keeps its old fingerprint: a scan re-reads the file
        raise FileChangeError("reread_failed", reread_error)
    scanner._drop_thumbnail_if_unused(conn, row["file_hash"])
