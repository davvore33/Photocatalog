"""Saved selections ("an edit"): a named, ordered list of photos kept in the catalog.

It is what the person chooses, not something derived from the photos, so it lives next to the
tags and is never recomputed. Nothing here touches a photo's file, except `copy_files`, which only
*reads* the originals to write copies somewhere else (INV-2: it never overwrites a file either).
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePath

from . import config, db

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
    arrival = conn.execute(
        "SELECT COALESCE(MAX(arrival), 0) FROM selection_images WHERE selection_id = ?", (selection_id,)
    ).fetchone()[0]
    for image_id in wanted:
        if image_id in present:
            already += 1
            continue
        if conn.execute("SELECT 1 FROM images WHERE id = ?", (image_id,)).fetchone() is None:
            continue
        last += 1
        arrival += 1  # photos added together still arrive one after the other, in the order given
        conn.execute(
            "INSERT INTO selection_images (selection_id, image_id, position, added_at, arrival) VALUES (?, ?, ?, ?, ?)",
            (selection_id, image_id, last, now, arrival),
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
        before = member_ids(conn, selection_id)
        result = _append(conn, selection_id, image_ids)
        _record_add(conn, selection_id, before, result[0])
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
        _record_add(conn, cur.lastrowid, [], added)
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
    conn.execute("BEGIN IMMEDIATE")
    try:
        before = member_ids(conn, selection_id)
        members = set(before)  # once: a long list of ids must not rebuild it for each one
        gone = [i for i in dict.fromkeys(image_ids) if i in members]
        for image_id in gone:
            conn.execute("DELETE FROM selection_images WHERE selection_id = ? AND image_id = ?", (selection_id, image_id))
        _renumber(conn, selection_id)
        if gone:
            _record(
                conn, selection_id, "remove", before, member_ids(conn, selection_id), len(gone),
                detail=_file_name(conn, gone[0]) if len(gone) == 1 else "", image_id=gone[0],
            )
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return len(gone)


def move(conn: sqlite3.Connection, selection_id: int, image_id: int, delta: int) -> bool:
    """Move a photo one place earlier (delta -1) or later (+1). False at the ends or if it is not in.
    The order is read after the write lock is taken, so what is written and recorded is the order that
    really was there, not one another request had already changed."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        order = member_ids(conn, selection_id)
        index = order.index(image_id) if image_id in order else -1
        target = index + (-1 if delta < 0 else 1)
        if index < 0 or not 0 <= target < len(order):
            conn.rollback()
            return False
        before = list(order)
        order[index], order[target] = order[target], order[index]
        for position, member in enumerate(order, start=1):
            conn.execute(
                "UPDATE selection_images SET position = ? WHERE selection_id = ? AND image_id = ?",
                (position, selection_id, member),
            )
        _record(conn, selection_id, "move", before, order, 1, detail=_file_name(conn, image_id), image_id=image_id)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return True


# ---- sorting the whole list --------------------------------------------------------------------------------------
#
# "Sort by" rewrites the stored order, so the numbers of the copied files and the CSV follow it. It is one
# step of the history, so Undo puts the hand-made order back. The photos with no value (no date taken) go
# last in both directions, like in the grid; equal values keep the order they already had.

SORT_OPTIONS = (
    "date-asc", "date-desc", "name-asc", "name-desc", "size-desc", "size-asc",
    "added-asc", "added-desc", "joined-asc", "joined-desc",
)
_SORT_KEYS = {  # criterion -> (expression, can be empty)
    "date": ("images.exif_datetime_original", True),
    "name": (db.NAME_SORT_EXPR, False),
    "size": ("images.file_size", False),
    "added": ("images.added_at", False),  # added to the catalog
    "joined": ("selection_images.arrival", False),  # added to this selection: its own order of arrival
}


def sort_order(conn: sqlite3.Connection, selection_id: int, by: str) -> bool:
    """Put the selection in the order `by` (one of `SORT_OPTIONS`). False, and nothing recorded, if it was
    already in that order."""
    if by not in SORT_OPTIONS:
        raise SelectionError("bad_request")
    criterion, _, direction = by.partition("-")
    expr, nullable = _SORT_KEYS[criterion]
    terms = ([f"({expr} IS NULL)"] if nullable else []) + [f"{expr} {direction.upper()}", "selection_images.position ASC"]
    conn.execute("BEGIN IMMEDIATE")
    try:
        if get(conn, selection_id) is None:
            raise SelectionError("not_found")
        before = member_ids(conn, selection_id)  # read after the write lock, like move()
        after = [r[0] for r in conn.execute(
            "SELECT selection_images.image_id FROM selection_images JOIN images ON images.id = selection_images.image_id "
            f"WHERE selection_images.selection_id = ? ORDER BY {', '.join(terms)}", (selection_id,),
        )]
        if after == before:
            conn.rollback()
            return False
        conn.executemany(
            "UPDATE selection_images SET position = ? WHERE selection_id = ? AND image_id = ?",
            [(position, selection_id, image_id) for position, image_id in enumerate(after, start=1)],
        )
        _record(conn, selection_id, "sort", before, after, len(after), detail=by)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return True


# ---- undo and redo ---------------------------------------------------------------------------------------------
#
# Every change to the *list* (photos added, taken out, moved) is written down with the order before and
# after it, inside the same transaction as the change. Undo puts the order before back and marks the
# step undone; redo puts the order after back. A new change drops the steps that were undone (they can no
# longer be redone), and only the last `config.SELECTION_HISTORY_KEPT` steps are kept. Renaming a selection
# and deleting it are not steps (a deletion asks first). A photo that left the catalog in the meantime is
# simply not put back.


def _file_name(conn: sqlite3.Connection, image_id: int) -> str:
    row = conn.execute("SELECT path FROM images WHERE id = ?", (image_id,)).fetchone()
    return Path(row[0]).name if row else ""


def _record(conn, selection_id, kind, before, after, n, detail="", image_id=None) -> None:
    """Write one step down (inside the caller's transaction) and forget the ones that were undone."""
    conn.execute("DELETE FROM selection_history WHERE selection_id = ? AND undone = 1", (selection_id,))
    conn.execute(
        "INSERT INTO selection_history (selection_id, created_at, kind, n, detail, image_id, before_ids, after_ids) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (selection_id, _now(), kind, n, detail, image_id, json.dumps(before), json.dumps(after)),
    )
    kept = max(1, int(config.SELECTION_HISTORY_KEPT))
    conn.execute(
        "DELETE FROM selection_history WHERE selection_id = ? AND id NOT IN "
        "(SELECT id FROM selection_history WHERE selection_id = ? ORDER BY id DESC LIMIT ?)",
        (selection_id, selection_id, kept),
    )


def _record_add(conn: sqlite3.Connection, selection_id: int, before: list[int], added: int) -> None:
    if not added:
        return  # nothing changed: nothing to undo
    after = member_ids(conn, selection_id)
    _record(conn, selection_id, "add", before, after, added, image_id=after[len(before)])


def _restore(conn: sqlite3.Connection, selection_id: int, ids: list[int]) -> list[int]:
    """Make the selection exactly this list, in this order (photos no longer in the catalog dropped).
    Photos that stay keep the day they were added and their place in the order of arrival; one that
    had left and is put back counts as arriving now. Returns the list as it is now."""
    kept = {
        row[0]: (row[1], row[2]) for row in conn.execute(
            "SELECT image_id, added_at, arrival FROM selection_images WHERE selection_id = ?", (selection_id,)
        )
    }
    arrival = max((a for _, a in kept.values()), default=0)
    existing: set[int] = set()
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        existing.update(
            r[0] for r in conn.execute(f"SELECT id FROM images WHERE id IN ({','.join('?' * len(chunk))})", chunk)
        )
    final = [i for i in ids if i in existing]
    now = _now()
    conn.execute("DELETE FROM selection_images WHERE selection_id = ?", (selection_id,))
    rows = []
    for position, image_id in enumerate(final, 1):
        if image_id in kept:
            day, came = kept[image_id]
        else:  # a photo that had left the selection and is put back arrives again, after the others
            arrival += 1
            day, came = now, arrival
        rows.append((selection_id, image_id, position, day, came))
    conn.executemany(
        "INSERT INTO selection_images (selection_id, image_id, position, added_at, arrival) VALUES (?, ?, ?, ?, ?)", rows
    )
    return final


def _step(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return {"id": row["id"], "kind": row["kind"], "n": row["n"], "detail": row["detail"],
            "image_id": row["image_id"], "created_at": row["created_at"], "undone": bool(row["undone"])}


_STEP_COLUMNS = "id, kind, n, detail, image_id, created_at, undone"


def next_undo(conn: sqlite3.Connection, selection_id: int) -> dict | None:
    """The step an undo would take back (the latest one not undone), or None."""
    return _step(conn.execute(
        f"SELECT {_STEP_COLUMNS} FROM selection_history WHERE selection_id = ? AND undone = 0 ORDER BY id DESC LIMIT 1",
        (selection_id,),
    ).fetchone())


def next_redo(conn: sqlite3.Connection, selection_id: int) -> dict | None:
    """The step a redo would do again (the oldest undone one), or None."""
    return _step(conn.execute(
        f"SELECT {_STEP_COLUMNS} FROM selection_history WHERE selection_id = ? AND undone = 1 ORDER BY id ASC LIMIT 1",
        (selection_id,),
    ).fetchone())


def history(conn: sqlite3.Connection, selection_id: int) -> list[dict]:
    """The steps kept, newest first, with the ones undone marked (no order lists: they can be long)."""
    return [_step(r) for r in conn.execute(
        f"SELECT {_STEP_COLUMNS} FROM selection_history WHERE selection_id = ? ORDER BY id DESC", (selection_id,)
    )]


def _walk(conn: sqlite3.Connection, selection_id: int, undo: bool, expect: int | None) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        if get(conn, selection_id) is None:
            raise SelectionError("not_found")
        row = conn.execute(
            "SELECT * FROM selection_history WHERE selection_id = ? AND undone = ? ORDER BY id " + ("DESC" if undo else "ASC") + " LIMIT 1",
            (selection_id, 0 if undo else 1),
        ).fetchone()
        if row is None:
            raise SelectionError("nothing_to_undo" if undo else "nothing_to_redo")
        if expect is not None and row["id"] != expect:
            raise SelectionError("history_changed")  # something else was done since the person saw the page
        now = _restore(conn, selection_id, json.loads(row["before_ids" if undo else "after_ids"]))
        conn.execute("UPDATE selection_history SET undone = ? WHERE id = ?", (1 if undo else 0, row["id"]))
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    step = _step(row)
    step["undone"] = undo
    step["focus"] = row["image_id"] if row["image_id"] in set(now) else None  # a photo to show, if it is in
    return step


def undo(conn: sqlite3.Connection, selection_id: int, expect: int | None = None) -> dict:
    """Take back the latest step. `expect` is the id of the step the person saw as the latest: if it is
    not any more, nothing is done (`history_changed`)."""
    return _walk(conn, selection_id, True, expect)


def redo(conn: sqlite3.Connection, selection_id: int, expect: int | None = None) -> dict:
    """Do the latest undone step again."""
    return _walk(conn, selection_id, False, expect)


@dataclass
class CopyReport:
    dest: Path
    copied: list[Path] = field(default_factory=list)
    existing: list[Path] = field(default_factory=list)  # a file of that name was already there: left alone
    missing: list[Path] = field(default_factory=list)  # the original cannot be seen (a disk that is not mounted)
    failed: list[tuple[Path, str]] = field(default_factory=list)


def _mount_root(path: PurePath) -> PurePath | None:
    """The folder a disk or a share appears as, if the path is on one (a connected disk is a folder
    here: `/Volumes/NAS`, `/mnt/disk`, `/media/user/disk`, a drive letter or `\\\\nas\\share` on Windows),
    else None. When that folder is not there the disk is not connected, which is a more useful thing
    to say than "the folder does not exist"."""
    parts = path.parts
    if path.drive:  # a drive letter or a network share on Windows
        return type(path)(path.anchor)
    if len(parts) >= 3 and parts[0] == "/" and parts[1] in ("Volumes", "mnt"):
        return type(path)(*parts[:3])
    if len(parts) >= 4 and parts[0] == "/" and parts[1] == "media":
        return type(path)(*parts[:4])
    if len(parts) >= 5 and parts[0] == "/" and parts[1:3] == ("run", "media"):
        return type(path)(*parts[:5])
    return None


def _disk_name(root: PurePath) -> str:
    return root.name or str(root)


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
    rows = members(conn, selection_id)
    # Before anything is written: a disk that is not connected is told as such, not as a missing folder, and a
    # selection whose originals are all on a disk that is not connected makes no empty destination folder.
    if not folder.exists():
        root = _mount_root(folder)
        # A folder that is itself named like a disk (`/mnt/export`) is just a folder to make, unless it is in
        # /Volumes, where only the system makes folders: the disk is what is missing then.
        inside = root is not None and (folder != root or folder.parts[1:2] == ("Volumes",))
        if inside and not Path(root).exists():
            raise SelectionError("disk_unreachable", _disk_name(root))
    roots = [_mount_root(Path(r["path"])) for r in rows]
    # One look at each disk, not one per photo: on a share that has stopped answering every look can wait.
    gone = {root for root in {r for r in roots if r is not None} if not Path(root).exists()}
    if rows and gone and all(root in gone for root in roots):
        raise SelectionError("source_unreachable", ", ".join(sorted(_disk_name(g) for g in gone)))
    if not folder.exists():
        if not folder.parent.is_dir():
            raise SelectionError("dest_parent_missing")  # only the last folder is created, never a whole tree
        try:
            folder.mkdir()
        except OSError as exc:
            raise SelectionError("dest_failed", str(exc)) from exc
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
