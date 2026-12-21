"""Looking after the catalog from the viewer (FR-17): what it holds, making the file smaller, and the
safety copies that pile up next to it.

Nothing here decides anything alone: the viewer shows what would happen (`plan_compact`, the list of
copies), the person confirms, and only then `compact` or `delete_backups` run. Compacting makes its own
safety copy first (INV-3); deleting a copy is the one thing that cannot be undone, so it only ever touches
a file named exactly like the copies this program makes, in the catalog's own folder.

Restoring a copy and pruning missing files are not here on purpose: the first throws away everything done
after the copy, the second would take a whole unplugged disk out of the catalog until offline volumes exist
(FR-5).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import db, exif_extract

logger = logging.getLogger(__name__)

# Room needed to compact: the safety copy plus the temporary file VACUUM writes, each about the size of
# the catalog, and a margin.
_MARGIN_BYTES = 50 * 1024 * 1024


class MaintenanceError(Exception):
    """A refusal with a code the viewer turns into a message (`maint.err.<code>`)."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


ERROR_CODES = ("scan_running", "catalog_busy", "disk_full", "backup_failed", "compact_failed", "nothing_selected",
               "not_a_backup", "delete_failed")


# ---- what the catalog is -------------------------------------------------------------------------

@dataclass(frozen=True)
class CatalogInfo:
    size: int          # the catalog file
    reclaimable: int   # pages SQLite has freed but not given back to the disk
    schema: int
    disk_free: int     # where the catalog lives


def catalog_info(conn: sqlite3.Connection, db_path: Path) -> CatalogInfo:
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    free_pages = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return CatalogInfo(
        size=db_path.stat().st_size,
        reclaimable=free_pages * page_size,
        schema=conn.execute("PRAGMA user_version").fetchone()[0],
        disk_free=shutil.disk_usage(db_path.parent).free,
    )


# ---- compacting ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class CompactPlan:
    rows: int          # photos whose stored EXIF holds data nothing uses
    saved: int         # roughly what dropping it frees (bytes of text)
    reclaimable: int   # what the file gives back just by being rewritten
    needs: int         # free disk space the job needs
    disk_free: int
    unreadable: int = 0  # stored EXIF blocks that could not be read (they are left alone)

    @property
    def worthwhile(self) -> bool:
        return self.rows > 0 or self.reclaimable >= 1024 * 1024

    @property
    def fits(self) -> bool:
        return self.disk_free >= self.needs


def plan_compact(conn: sqlite3.Connection, db_path: Path) -> CompactPlan:
    """What compacting would do. Reads every stored EXIF block (about a second for 50,000 photos), writes nothing."""
    rows = saved = unreadable = 0
    for row in conn.execute("SELECT exif_json FROM images WHERE exif_json IS NOT NULL"):
        original = row["exif_json"]
        slimmed = db.slimmed_exif_text(original, exif_extract.slim_exif)
        if slimmed is None:
            unreadable += 1
        elif slimmed != original:
            rows += 1
            saved += len(original) - len(slimmed)
    if unreadable:
        logger.warning("%d stored EXIF blocks cannot be read; compacting leaves them as they are", unreadable)
    info = catalog_info(conn, db_path)
    return CompactPlan(rows=rows, saved=saved, reclaimable=info.reclaimable,
                       needs=2 * info.size + _MARGIN_BYTES, disk_free=info.disk_free, unreadable=unreadable)


@dataclass(frozen=True)
class CompactResult:
    before: int
    after: int
    slimmed: int
    backup: str


def _check_nobody_is_writing(conn: sqlite3.Connection) -> None:
    """Take the write lock for an instant, before the safety copy is made: a `photocatalog scan` run from a
    terminal (the viewer cannot see it) would otherwise meet `VACUUM`'s exclusive lock half way. This cannot
    hold the lock through `VACUUM` (it refuses to run inside a transaction), but it does turn "somebody is
    writing right now" into a clear refusal before a copy of the whole catalog is made for nothing."""
    if conn.in_transaction:
        conn.rollback()
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        raise MaintenanceError("catalog_busy", str(exc)) from exc
    conn.rollback()


def compact(conn: sqlite3.Connection, db_path: Path) -> CompactResult:
    """Drop the stored EXIF nothing uses and give the freed space back to the disk, after a safety copy.

    Refuses before touching anything when the disk cannot hold the copy and the rewrite. The copy stays
    whatever happens next."""
    before = db_path.stat().st_size
    free = shutil.disk_usage(db_path.parent).free
    if free < 2 * before + _MARGIN_BYTES:
        raise MaintenanceError("disk_full", f"{free} bytes free, {2 * before + _MARGIN_BYTES} needed")
    _check_nobody_is_writing(conn)
    try:
        backup = db.backup_catalog(conn, db_path, "pre-compact")
    except (OSError, sqlite3.Error) as exc:
        raise MaintenanceError("backup_failed", str(exc)) from exc
    try:
        slimmed = db.slim_stored_exif(conn, exif_extract.slim_exif)
        conn.execute("VACUUM")
    except (sqlite3.Error, ValueError, TypeError) as exc:  # most often "database is locked": a page is being read
        logger.exception("compacting failed (the safety copy %s is kept)", backup.name)
        raise MaintenanceError("compact_failed", str(exc)) from exc
    after = db_path.stat().st_size
    logger.info("compacted the catalog: %d -> %d bytes, %d photos slimmed, copy %s", before, after, slimmed, backup.name)
    return CompactResult(before=before, after=after, slimmed=slimmed, backup=backup.name)


# ---- the safety copies ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Backup:
    name: str
    size: int
    made_at: datetime
    reason: str        # "" for a copy made by a command with no label, else what it was made before


def _name_pattern(db_path: Path) -> re.Pattern:
    """Exactly the names `db.backup_catalog` writes: `<catalog>.bak-<YYYYMMDD>-<HHMMSS>[-label][-n]`."""
    return re.compile(rf"{re.escape(db_path.name)}\.bak-(\d{{8}})-(\d{{6}})(?:-([A-Za-z0-9][A-Za-z0-9-]*))?")


def is_backup_name(db_path: Path, name: str) -> bool:
    """True for a name `db.backup_catalog` could have written for this catalog."""
    return _name_pattern(db_path).fullmatch(name) is not None


def list_backups(db_path: Path) -> list[Backup]:
    """The safety copies next to the catalog, newest first. A name that only looks similar is not listed."""
    pattern = _name_pattern(db_path)
    found = []
    for path in db_path.parent.glob(f"{glob_escape(db_path.name)}.bak-*"):
        match = pattern.fullmatch(path.name)
        if not match or not path.is_file() or path.is_symlink():
            continue
        try:
            made_at = datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
            size = path.stat().st_size
        except (ValueError, OSError):
            continue
        found.append(Backup(path.name, size, made_at, _reason(match.group(3) or "")))
    return sorted(found, key=lambda b: (b.made_at, b.name), reverse=True)


def _reason(label: str) -> str:
    """The label without the counter `db.backup_catalog` appends when two copies are made in the same
    second (`-2`, `-3`...). A label that ends in a number of its own (`pre-schema-7`) keeps it: only
    `pre-schema` is such a label, so `pre-schema-7` is the label and `pre-schema-7-2` its second copy."""
    if label.isdigit():
        return ""
    match = re.fullmatch(r"(.+)-\d+", label)
    if match and match.group(1) != "pre-schema":
        return match.group(1)
    return label


def glob_escape(text: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", text)


def all_but_newest(backups: list[Backup], keep: int) -> list[str]:
    """The names of every copy except the newest `keep` (the list must be newest first)."""
    return [b.name for b in backups[max(keep, 0):]]


def delete_backups(db_path: Path, names: list[str]) -> list[Backup]:
    """Delete these copies for good. All or none is *checked* first: every name must be a copy that is
    listed (so a path, `..`, the catalog itself or any other file is refused), then they are removed."""
    if not names:
        raise MaintenanceError("nothing_selected")
    known = {b.name: b for b in list_backups(db_path)}
    chosen = list(dict.fromkeys(names))
    for name in chosen:
        if name not in known:
            raise MaintenanceError("not_a_backup", name)
    deleted = []
    for name in chosen:
        try:
            (db_path.parent / name).unlink()
        except FileNotFoundError:
            continue  # already gone: what was asked is true
        except OSError as exc:
            raise MaintenanceError("delete_failed", f"{name}: {exc}") from exc
        deleted.append(known[name])
        logger.info("deleted a safety copy on request: %s", name)
    return deleted
