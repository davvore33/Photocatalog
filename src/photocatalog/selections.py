"""Saved selections ("an edit"): a named, ordered list of photos kept in the catalog.

It is what the person chooses, not something derived from the photos, so it lives next to the
tags and is never recomputed. Nothing here touches a photo's file, except `copy_files`, which only
*reads* the originals to write copies somewhere else (INV-2: it never overwrites a file either).
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_NAME = 80


class SelectionError(Exception):
    """Something the person can fix; `code` is turned into a message by the viewer."""

    def __init__(self, code: str, detail: str | None = None):
        super().__init__(code if detail is None else f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def clean_name(name: str | None) -> str:
    name = " ".join((name or "").split())  # no leading/trailing space, one space between words
    if not name:
        raise SelectionError("name_empty")
    if len(name) > MAX_NAME:
        raise SelectionError("name_long")
    return name


def create(conn: sqlite3.Connection, name: str, note: str = "") -> int:
    name = clean_name(name)
    try:
        cur = conn.execute(
            "INSERT INTO selections (name, note, created_at) VALUES (?, ?, ?)", (name, note.strip(), _now())
        )
    except sqlite3.IntegrityError:
        raise SelectionError("name_taken") from None  # names are unique, whatever the case
    conn.commit()
    return cur.lastrowid


def get(conn: sqlite3.Connection, selection_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT s.id, s.name, s.note, s.created_at, "
        "(SELECT COUNT(*) FROM selection_images si WHERE si.selection_id = s.id) AS n "
        "FROM selections s WHERE s.id = ?", (selection_id,)
    ).fetchone()


def update(conn: sqlite3.Connection, selection_id: int, name: str, note: str) -> None:
    name = clean_name(name)
    if get(conn, selection_id) is None:
        raise SelectionError("not_found")
    try:
        conn.execute("UPDATE selections SET name = ?, note = ? WHERE id = ?", (name, note.strip(), selection_id))
    except sqlite3.IntegrityError:
        raise SelectionError("name_taken") from None
    conn.commit()


def delete(conn: sqlite3.Connection, selection_id: int) -> None:
    """Forget the list; the photos and their files are not touched."""
    conn.execute("DELETE FROM selections WHERE id = ?", (selection_id,))
    conn.commit()


def list_all(conn: sqlite3.Connection, covers: int = 4) -> list[dict]:
    """Every selection, newest first, with its size and the first photos to show as a cover."""
    out = []
    for row in conn.execute(
        "SELECT s.id, s.name, s.note, s.created_at, "
        "(SELECT COUNT(*) FROM selection_images si WHERE si.selection_id = s.id) AS n "
        "FROM selections s ORDER BY s.created_at DESC, s.id DESC"
    ):
        cover_ids = [
            r[0] for r in conn.execute(
                "SELECT image_id FROM selection_images WHERE selection_id = ? ORDER BY position LIMIT ?",
                (row["id"], covers),
            )
        ]
        out.append({**dict(row), "covers": cover_ids})
    return out


def names(conn: sqlite3.Connection) -> list[dict]:
    """Just `id` and `name`, newest first (one query): what the "add to a selection" menus need on
    every grid and photo page, where the size and the covers of each selection would be wasted."""
    return [
        {"id": r["id"], "name": r["name"]}
        for r in conn.execute("SELECT id, name FROM selections ORDER BY created_at DESC, id DESC")
    ]


def member_ids(conn: sqlite3.Connection, selection_id: int) -> list[int]:
    return [
        r[0] for r in conn.execute(
            "SELECT image_id FROM selection_images WHERE selection_id = ? ORDER BY position", (selection_id,)
        )
    ]


def members(conn: sqlite3.Connection, selection_id: int) -> list[sqlite3.Row]:
    """The photos in order. Only the columns the page and the CSV need (no `exif_json`)."""
    return conn.execute(
        "SELECT i.id, i.path, i.exif_datetime_original, i.exif_camera_model, "
        # a photo that left the catalog leaves a gap in the stored numbers: the place shown (page,
        # CSV, names of the copies) is the rank in the order, always 1..n
        "ROW_NUMBER() OVER (ORDER BY si.position) AS position, "
        "(SELECT GROUP_CONCAT(name, '; ') FROM (SELECT t.name AS name FROM tags t "
        " JOIN image_tags it ON it.tag_id = t.id WHERE it.image_id = i.id ORDER BY t.name)) AS tag_list "
        "FROM selection_images si JOIN images i ON i.id = si.image_id "
        "WHERE si.selection_id = ? ORDER BY si.position", (selection_id,)
    ).fetchall()


def memberships(conn: sqlite3.Connection, image_id: int) -> list[sqlite3.Row]:
    """The selections a photo is in."""
    return conn.execute(
        "SELECT s.id, s.name FROM selection_images si JOIN selections s ON s.id = si.selection_id "
        "WHERE si.image_id = ? ORDER BY s.name", (image_id,)
    ).fetchall()


def _append(conn: sqlite3.Connection, selection_id: int, image_ids: list[int]) -> tuple[int, int]:
    """The work of `add`, inside a transaction the caller holds (and that already has the write lock)."""
    wanted = list(dict.fromkeys(image_ids))
    present = set(member_ids(conn, selection_id))
    last = conn.execute(
        "SELECT COALESCE(MAX(position), 0) FROM selection_images WHERE selection_id = ?", (selection_id,)
    ).fetchone()[0]
    added = already = 0
    now = _now()
    for image_id in wanted:
        if image_id in present:
            already += 1
            continue
        if conn.execute("SELECT 1 FROM images WHERE id = ?", (image_id,)).fetchone() is None:
            continue
        last += 1
        conn.execute(
            "INSERT INTO selection_images (selection_id, image_id, position, added_at) VALUES (?, ?, ?, ?)",
            (selection_id, image_id, last, now),
        )
        added += 1
    return added, already


def add(conn: sqlite3.Connection, selection_id: int, image_ids: list[int]) -> tuple[int, int]:
    """Append photos, in the order given, to the end. Returns (added, already there). An id that is
    not in the catalog is ignored; one already in the selection keeps its place. One transaction that
    takes the write lock *before* reading who is in, so two requests at once (a double click, two tabs)
    queue instead of both computing the same places."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if get(conn, selection_id) is None:
            raise SelectionError("not_found")
        result = _append(conn, selection_id, image_ids)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return result


def create_with(conn: sqlite3.Connection, name: str, image_ids: list[int], note: str = "") -> tuple[int, int, int]:
    """A new selection holding these photos, made in one go: if anything fails (the name is taken, the
    disk is locked) no empty selection is left behind. Returns (id, added, already)."""
    name = clean_name(name)
    conn.execute("BEGIN IMMEDIATE")
    try:
        try:
            cur = conn.execute(
                "INSERT INTO selections (name, note, created_at) VALUES (?, ?, ?)", (name, note.strip(), _now())
            )
        except sqlite3.IntegrityError:
            raise SelectionError("name_taken") from None
        added, already = _append(conn, cur.lastrowid, image_ids)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return cur.lastrowid, added, already


def _renumber(conn: sqlite3.Connection, selection_id: int) -> None:
    """Positions 1..n without gaps, in the current order."""
    for position, image_id in enumerate(member_ids(conn, selection_id), start=1):
        conn.execute(
            "UPDATE selection_images SET position = ? WHERE selection_id = ? AND image_id = ?",
            (position, selection_id, image_id),
        )


def remove(conn: sqlite3.Connection, selection_id: int, image_ids: list[int]) -> int:
    """Take photos out of the selection (they stay in the catalog). Returns how many were in it."""
    removed = 0
    with conn:
        for image_id in dict.fromkeys(image_ids):
            removed += conn.execute(
                "DELETE FROM selection_images WHERE selection_id = ? AND image_id = ?", (selection_id, image_id)
            ).rowcount
        _renumber(conn, selection_id)
    return removed


def move(conn: sqlite3.Connection, selection_id: int, image_id: int, delta: int) -> bool:
    """Move a photo one place earlier (delta -1) or later (+1). False at the ends or if it is not in."""
    order = member_ids(conn, selection_id)
    if image_id not in order:
        return False
    index = order.index(image_id)
    target = index + (-1 if delta < 0 else 1)
    if not 0 <= target < len(order):
        return False
    order[index], order[target] = order[target], order[index]
    with conn:
        for position, member in enumerate(order, start=1):
            conn.execute(
                "UPDATE selection_images SET position = ? WHERE selection_id = ? AND image_id = ?",
                (position, selection_id, member),
            )
    return True


@dataclass
class CopyReport:
    dest: Path
    copied: list[Path] = field(default_factory=list)
    existing: list[Path] = field(default_factory=list)  # a file of that name was already there: left alone
    missing: list[Path] = field(default_factory=list)  # the original cannot be seen (a disk that is not mounted)
    failed: list[tuple[Path, str]] = field(default_factory=list)


def copy_files(conn: sqlite3.Connection, selection_id: int, dest: str | Path) -> CopyReport:
    """Copy the originals of a selection into a folder, numbered in the selection's order
    (`01_name.jpg`), so the folder sorts the way the edit reads. The originals are only read. A
    file that already exists at the destination is never overwritten, and a copy that fails
    half way leaves nothing behind."""
    if get(conn, selection_id) is None:
        raise SelectionError("not_found")
    folder = Path(str(dest).strip()).expanduser()
    if not str(dest).strip() or not folder.is_absolute():
        raise SelectionError("dest_relative")
    if folder.exists() and not folder.is_dir():
        raise SelectionError("dest_not_folder")
    if not folder.exists():
        if not folder.parent.is_dir():
            raise SelectionError("dest_parent_missing")  # only the last folder is created, never a whole tree
        try:
            folder.mkdir()
        except OSError as exc:
            raise SelectionError("dest_failed", str(exc)) from exc
    rows = members(conn, selection_id)
    width = max(2, len(str(len(rows))))
    report = CopyReport(dest=folder)
    for row in rows:
        source = Path(row["path"])
        target = folder / f"{row['position']:0{width}d}_{source.name}"
        if not source.is_file():
            report.missing.append(source)
            continue
        if target.exists():
            report.existing.append(target)
            continue
        try:
            with open(source, "rb") as src, open(target, "xb") as dst:  # "x": never overwrite
                shutil.copyfileobj(src, dst, 1024 * 1024)
        except FileExistsError:
            report.existing.append(target)  # appeared between the check and the open
            continue
        except OSError as exc:
            target.unlink(missing_ok=True)
            report.failed.append((source, str(exc)))
            logger.warning("could not copy %s to %s: %s", source, target, exc)
            continue
        report.copied.append(target)  # the data is there: from here on it counts as copied
        try:
            shutil.copystat(source, target)
        except OSError as exc:  # a share or an exFAT disk may refuse the date or the mode: the copy is good
            logger.warning("copied %s but could not keep its date and mode: %s", target, exc)
    return report
