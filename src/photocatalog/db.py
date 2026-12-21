import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import tags

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    path                    TEXT NOT NULL UNIQUE,
    file_hash               TEXT NOT NULL,
    file_size               INTEGER NOT NULL,
    mtime                   REAL NOT NULL,
    width                   INTEGER,
    height                  INTEGER,
    format                  TEXT,
    orientation             TEXT,
    added_at                TEXT NOT NULL,
    updated_at              TEXT NOT NULL,

    exif_json               TEXT,
    exif_datetime_original  TEXT,
    exif_camera_make        TEXT,
    exif_camera_model       TEXT,
    exif_lens_model         TEXT,
    exif_gps_lat            REAL,
    exif_gps_lon            REAL,

    -- A guess for photos whose file has no usable EXIF date ('YYYY:MM:DD'), kept apart from
    -- the real thing: date_source says how it was found (see dates.py).
    date_inferred           TEXT,
    date_source             TEXT,

    -- Derived (see bursts.py): the photos shot in one burst share this number; NULL = in none.
    burst_id                INTEGER,

    dominant_color_hex      TEXT,
    dominant_color_name     TEXT,
    palette_json             TEXT,

    tags_status              TEXT NOT NULL DEFAULT 'pending',
    vision_model              TEXT,
    vision_raw_response        TEXT,
    error_message               TEXT
);

CREATE TABLE IF NOT EXISTS tags (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS image_tags (
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    tag_id   INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (image_id, tag_id)
);

CREATE INDEX IF NOT EXISTS idx_images_hash     ON images(file_hash);
CREATE INDEX IF NOT EXISTS idx_images_stat     ON images(file_size, mtime);
CREATE INDEX IF NOT EXISTS idx_images_datetime ON images(exif_datetime_original);
CREATE INDEX IF NOT EXISTS idx_images_sort     ON images(exif_datetime_original DESC, added_at DESC);
CREATE INDEX IF NOT EXISTS idx_images_camera   ON images(exif_camera_model);
CREATE INDEX IF NOT EXISTS idx_images_color    ON images(dominant_color_name);
CREATE INDEX IF NOT EXISTS idx_images_status   ON images(tags_status);
CREATE INDEX IF NOT EXISTS idx_image_tags_tag  ON image_tags(tag_id);

CREATE TABLE IF NOT EXISTS tag_aliases (
    alias     TEXT PRIMARY KEY,
    canonical TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tagging_events (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    model             TEXT NOT NULL,
    duration_seconds  REAL NOT NULL,
    success           INTEGER NOT NULL,
    created_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tagging_events_model ON tagging_events(model);

-- Photos taken out of the catalog while their file stays on disk: a scan must not bring them back.
CREATE TABLE IF NOT EXISTS removed_paths (
    path       TEXT PRIMARY KEY,
    removed_at TEXT NOT NULL
);

-- Saved selections ("an edit"): a named list of photos with an order, kept in the catalog.
-- User-made data, not derived: removing a photo from the catalog takes it out of its selections.
CREATE TABLE IF NOT EXISTS selections (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS selection_images (
    selection_id INTEGER NOT NULL REFERENCES selections(id) ON DELETE CASCADE,
    image_id     INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    added_at     TEXT NOT NULL,
    arrival      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (selection_id, image_id)
);
CREATE INDEX IF NOT EXISTS idx_selection_images_position ON selection_images(selection_id, position);
CREATE INDEX IF NOT EXISTS idx_selection_images_image ON selection_images(image_id);

-- what was done to a selection (add / remove / move), with the order before and after: to undo and redo it
CREATE TABLE IF NOT EXISTS selection_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    selection_id INTEGER NOT NULL REFERENCES selections(id) ON DELETE CASCADE,
    created_at   TEXT NOT NULL,
    kind         TEXT NOT NULL,
    n            INTEGER NOT NULL,
    detail       TEXT NOT NULL DEFAULT '',
    image_id     INTEGER,
    before_ids   TEXT NOT NULL,
    after_ids    TEXT NOT NULL,
    undone       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_selection_history ON selection_history(selection_id, id);
"""


# The file name, lower case, whatever the separator (a Windows path has backslashes): what the
# viewer sorts "by name" on. The viewer's ORDER BY must be this very expression to use the index.
_SLASHED = "REPLACE(path, '\\', '/')"
NAME_SORT_EXPR = f"LOWER(REPLACE({_SLASHED}, RTRIM({_SLASHED}, REPLACE({_SLASHED}, '/', '')), ''))"

# Indexes: those on columns a migration adds are created after the migrations, since SCHEMA runs
# on a catalog that may not have the column yet; the ones for the viewer's sort orders (see
# viewer/app.py, SORT_OPTIONS) go here too, so that a catalog made before them gets them on the
# next opening. Each is built once (~0.2 s on 50,000 photos) and costs a MB or two.
LATE_INDEXES = f"""
CREATE INDEX IF NOT EXISTS idx_images_burst ON images(burst_id);
CREATE INDEX IF NOT EXISTS idx_images_sort_asc ON images((exif_datetime_original IS NULL), exif_datetime_original, added_at);
CREATE INDEX IF NOT EXISTS idx_images_name ON images({NAME_SORT_EXPR}, path);
CREATE INDEX IF NOT EXISTS idx_images_size ON images(file_size);
CREATE INDEX IF NOT EXISTS idx_images_added ON images(added_at);
"""


class CatalogTooNew(RuntimeError):
    """The catalog was written by a newer Photocatalog than this one: opening it could corrupt it."""


def _add_column(conn: sqlite3.Connection, table: str, name: str, decl: str) -> bool:
    """ALTER TABLE ... ADD COLUMN unless it is already there (a catalog older than the version
    stamp may or may not have it). Returns True when the column was added."""
    if name in {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    return True


def _m1_date_guess_columns(conn: sqlite3.Connection) -> None:
    _add_column(conn, "images", "date_inferred", "TEXT")
    _add_column(conn, "images", "date_source", "TEXT")


def _m2_orientation(conn: sqlite3.Connection) -> None:
    if _add_column(conn, "images", "orientation", "TEXT"):
        _backfill_orientation(conn)


def _m3_removed_paths(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS removed_paths (path TEXT PRIMARY KEY, removed_at TEXT NOT NULL)")


def _m4_burst_id(conn: sqlite3.Connection) -> None:
    _add_column(conn, "images", "burst_id", "INTEGER")


_SELECTIONS_SQL = """CREATE TABLE IF NOT EXISTS selections (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS selection_images (
    selection_id INTEGER NOT NULL REFERENCES selections(id) ON DELETE CASCADE,
    image_id     INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    added_at     TEXT NOT NULL,
    PRIMARY KEY (selection_id, image_id)
);
CREATE INDEX IF NOT EXISTS idx_selection_images_position ON selection_images(selection_id, position);
CREATE INDEX IF NOT EXISTS idx_selection_images_image ON selection_images(image_id);
"""


def _m5_selections(conn: sqlite3.Connection) -> None:
    # executescript would commit the migration's own transaction: run the statements one by one
    for statement in _SELECTIONS_SQL.split(";"):
        if statement.strip():
            conn.execute(statement)


_HISTORY_SQL = """CREATE TABLE IF NOT EXISTS selection_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    selection_id INTEGER NOT NULL REFERENCES selections(id) ON DELETE CASCADE,
    created_at   TEXT NOT NULL,
    kind         TEXT NOT NULL,
    n            INTEGER NOT NULL,
    detail       TEXT NOT NULL DEFAULT '',
    image_id     INTEGER,
    before_ids   TEXT NOT NULL,
    after_ids    TEXT NOT NULL,
    undone       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_selection_history ON selection_history(selection_id, id);
"""


def _m6_selection_history(conn: sqlite3.Connection) -> None:
    for statement in _HISTORY_SQL.split(";"):
        if statement.strip():
            conn.execute(statement)


def _m7_selection_arrival(conn: sqlite3.Connection) -> None:
    """`selection_images.arrival`: the order the photos came into the selection, 1..n, kept when they
    are moved. Photos added together shared one `added_at`, so that could not tell them apart; for
    selections that already exist the best that is known is the day, then the current order."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(selection_images)")}
    if "arrival" not in columns:
        conn.execute("ALTER TABLE selection_images ADD COLUMN arrival INTEGER NOT NULL DEFAULT 0")
    for (selection_id,) in conn.execute("SELECT DISTINCT selection_id FROM selection_images").fetchall():
        order = conn.execute(
            "SELECT image_id FROM selection_images WHERE selection_id = ? ORDER BY added_at, position", (selection_id,)
        ).fetchall()
        conn.executemany(
            "UPDATE selection_images SET arrival = ? WHERE selection_id = ? AND image_id = ?",
            [(n, selection_id, row[0]) for n, row in enumerate(order, start=1)],
        )


# Ordered, append-only: entry N takes a catalog from version N-1 to N (PRAGMA user_version). Never
# edit or reorder a shipped step; add a new one, and keep SCHEMA describing the newest shape.
# Each step must be safe on a catalog that already has its change (older versions did not stamp).
MIGRATIONS = [
    _m1_date_guess_columns,
    _m2_orientation,
    _m3_removed_paths,
    _m4_burst_id,
    _m5_selections,
    _m6_selection_history,
    _m7_selection_arrival,
]
SCHEMA_VERSION = len(MIGRATIONS)


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def connect(db_path: Path) -> sqlite3.Connection:
    """Open the catalog, creating it or bringing it up to SCHEMA_VERSION. A catalog that has
    something to migrate is copied aside first (INV-3); one from a newer version is refused."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        existed = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'images'").fetchone() is not None
        version = schema_version(conn)
        if version > SCHEMA_VERSION:
            raise CatalogTooNew(
                f"{db_path} has schema version {version}, but this Photocatalog only understands up to "
                f"{SCHEMA_VERSION}. Update Photocatalog; the catalog was left untouched."
            )
        if existed and version < SCHEMA_VERSION and conn.execute("SELECT 1 FROM images LIMIT 1").fetchone():
            backup_catalog(conn, db_path, f"pre-schema-{SCHEMA_VERSION}")
        conn.executescript(SCHEMA)
        if not existed:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")  # created in the newest shape
        else:
            _migrate(conn)
        try:
            conn.executescript(LATE_INDEXES)
        except sqlite3.OperationalError as exc:
            # Read-only media, or another process holding the write lock (a long scan): the
            # indexes only make sorting and the burst filter faster, so do not refuse to open.
            logger.warning("could not create the catalog's indexes (%s); sorting is slower until it can", exc)
    except BaseException:
        conn.close()
        raise
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Apply the pending steps, each in its own transaction that re-checks the version under the
    write lock, so two processes opening the same old catalog do not both run it."""
    for number, step in enumerate(MIGRATIONS, start=1):
        if schema_version(conn) >= number:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            if schema_version(conn) < number:
                step(conn)
                conn.execute(f"PRAGMA user_version = {number}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:  # a failed COMMIT already closed it
                conn.execute("ROLLBACK")
            raise


def prune_backups(db_path: Path, label: str, keep: int, keep_also: Path | None = None) -> list[Path]:
    """Delete the oldest safety copies made with this label, keeping the newest `keep` (and
    `keep_also`, the one just made). Only `<name>.bak-<timestamp>-<label>[-n]` files are looked at,
    so a copy made for another reason (a schema change, `tags`, `prune`...) is never touched.
    Returns what was deleted."""
    mine = [
        p for p in db_path.parent.glob(f"{db_path.name}.bak-*-{label}*")
        if re.fullmatch(rf"{re.escape(db_path.name)}\.bak-\d{{8}}-\d{{6}}-{re.escape(label)}(-\d+)?", p.name)
    ]
    mine.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    doomed = [p for p in mine[max(keep, 0):] if p != keep_also]
    for path in doomed:
        path.unlink(missing_ok=True)
        logger.info("deleted an old safety copy: %s", path.name)
    return doomed


def backup_catalog(conn: sqlite3.Connection, db_path: Path, label: str = "") -> Path:
    """Copy the catalog next to itself as ``<name>.bak-<timestamp>[-label]`` and return the copy.
    Never overwrites an earlier backup, even one made in the same second."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + (f"-{label}" if label else "")
    dest = db_path.with_name(f"{db_path.name}.bak-{stamp}")
    n = 1
    while dest.exists():
        n += 1
        dest = db_path.with_name(f"{db_path.name}.bak-{stamp}-{n}")
    target = sqlite3.connect(dest)
    try:
        conn.backup(target)
    finally:
        target.close()
    return dest


def _backfill_orientation(conn: sqlite3.Connection) -> None:
    """Derive it from data already stored (no file access: the photos may be on an unmounted disk).
    Runs inside the caller's transaction."""
    from .exif_extract import display_orientation

    updates = []
    for row in conn.execute("SELECT id, width, height, exif_json FROM images").fetchall():
        exif = json.loads(row["exif_json"]) if row["exif_json"] else None
        value = display_orientation(row["width"], row["height"], exif)
        if value is not None:
            updates.append((value, row["id"]))
    conn.executemany("UPDATE images SET orientation = ? WHERE id = ?", updates)


@contextmanager
def open_db(db_path: Path):
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


def get_image_by_path(conn: sqlite3.Connection, path: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM images WHERE path = ?", (path,)).fetchone()


def get_image_by_hash(conn: sqlite3.Connection, file_hash: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM images WHERE file_hash = ?", (file_hash,)
    ).fetchone()


def get_images_by_hash(conn: sqlite3.Connection, file_hash: str) -> list[sqlite3.Row]:
    """Every row with this content hash: identical copies of a file share one hash."""
    return conn.execute(
        "SELECT * FROM images WHERE file_hash = ? ORDER BY id", (file_hash,)
    ).fetchall()


def get_images_by_fingerprint(conn: sqlite3.Connection, size: int, mtime: float) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM images WHERE file_size = ? AND mtime = ? ORDER BY id", (size, mtime)
    ).fetchall()


def get_image(conn: sqlite3.Connection, image_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()


def image_exists(conn: sqlite3.Connection, image_id: int) -> bool:
    return conn.execute("SELECT 1 FROM images WHERE id = ?", (image_id,)).fetchone() is not None


def insert_image(conn: sqlite3.Connection, fields: dict) -> int:
    columns = ", ".join(fields.keys())
    placeholders = ", ".join("?" for _ in fields)
    cur = conn.execute(
        f"INSERT INTO images ({columns}) VALUES ({placeholders})",
        tuple(fields.values()),
    )
    conn.commit()
    return cur.lastrowid


def update_image(conn: sqlite3.Connection, image_id: int, fields: dict) -> None:
    if not fields:
        return
    assignments = ", ".join(f"{key} = ?" for key in fields)
    conn.execute(
        f"UPDATE images SET {assignments} WHERE id = ?",
        (*fields.values(), image_id),
    )
    conn.commit()


def update_image_path(conn: sqlite3.Connection, image_id: int, new_path: str, updated_at: str) -> None:
    conn.execute(
        "UPDATE images SET path = ?, updated_at = ? WHERE id = ?",
        (new_path, updated_at, image_id),
    )
    conn.commit()


def delete_image(conn: sqlite3.Connection, image_id: int) -> None:
    conn.execute("DELETE FROM images WHERE id = ?", (image_id,))
    conn.commit()


def remember_removed(conn: sqlite3.Connection, path: str, removed_at: str) -> None:
    """A photo left out of the catalog on purpose: scans skip this path from now on."""
    conn.execute("INSERT OR REPLACE INTO removed_paths (path, removed_at) VALUES (?, ?)", (path, removed_at))
    conn.commit()


def removed_paths(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT path, removed_at FROM removed_paths ORDER BY removed_at DESC, path").fetchall()


def forget_removed(conn: sqlite3.Connection, path: str | None = None) -> int:
    """Let scans see these paths again (one path, or all of them). Returns how many were let go."""
    if path is None:
        cursor = conn.execute("DELETE FROM removed_paths")
    else:
        cursor = conn.execute("DELETE FROM removed_paths WHERE path = ?", (path,))
    conn.commit()
    return cursor.rowcount


def set_tags(conn: sqlite3.Connection, image_id: int, tag_names: list[str]) -> None:
    conn.execute("DELETE FROM image_tags WHERE image_id = ?", (image_id,))
    for raw in tag_names:
        name = tags.canonical_name(conn, raw)  # merged/normalized like the existing vocabulary
        if not name:
            continue
        conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (name,))
        tag_id = conn.execute(
            "SELECT id FROM tags WHERE name = ?", (name,)
        ).fetchone()["id"]
        conn.execute(
            "INSERT OR IGNORE INTO image_tags (image_id, tag_id) VALUES (?, ?)",
            (image_id, tag_id),
        )
    conn.commit()


def get_tags_for_image(conn: sqlite3.Connection, image_id: int) -> list[str]:
    rows = conn.execute(
        """
        SELECT t.name FROM tags t
        JOIN image_tags it ON it.tag_id = t.id
        WHERE it.image_id = ?
        ORDER BY t.name
        """,
        (image_id,),
    ).fetchall()
    return [row["name"] for row in rows]


def all_paths(conn: sqlite3.Connection) -> list[str]:
    return [row["path"] for row in conn.execute("SELECT path FROM images")]


def images_by_status(conn: sqlite3.Connection, statuses: list[str]) -> list[sqlite3.Row]:
    """Rows (id, path only: the wide EXIF/response columns are slow to load for thousands of rows)."""
    placeholders = ", ".join("?" for _ in statuses)
    return conn.execute(
        f"SELECT id, path FROM images WHERE tags_status IN ({placeholders})", statuses
    ).fetchall()


def record_tagging_event(
    conn: sqlite3.Connection,
    model: str,
    duration_seconds: float,
    success: bool,
    created_at: str,
) -> None:
    conn.execute(
        "INSERT INTO tagging_events (model, duration_seconds, success, created_at) "
        "VALUES (?, ?, ?, ?)",
        (model, duration_seconds, int(success), created_at),
    )
    conn.commit()


def recent_tagging_seconds(conn: sqlite3.Connection, model: str, n: int) -> list[float]:
    """How long the last ``n`` successful taggings with this model took, newest first."""
    return [
        row[0]
        for row in conn.execute(
            "SELECT duration_seconds FROM tagging_events WHERE model = ? AND success = 1 "
            "ORDER BY id DESC LIMIT ?",
            (model, n),
        )
    ]


def model_speed_stats(conn: sqlite3.Connection) -> list[dict]:
    """Per-model tagging throughput, most-used model first."""
    rows = conn.execute(
        """
        SELECT
            model,
            COUNT(*) AS n,
            SUM(success) AS successes,
            AVG(CASE WHEN success THEN duration_seconds END) AS avg_seconds
        FROM tagging_events
        GROUP BY model
        ORDER BY n DESC
        """
    ).fetchall()
    return [
        {
            "model": row["model"],
            "n": row["n"],
            "successes": row["successes"],
            "avg_seconds": row["avg_seconds"],
        }
        for row in rows
    ]


def stats(conn: sqlite3.Connection) -> dict:
    total = conn.execute("SELECT COUNT(*) AS n FROM images").fetchone()["n"]
    by_status = {
        row["tags_status"]: row["n"]
        for row in conn.execute(
            "SELECT tags_status, COUNT(*) AS n FROM images GROUP BY tags_status"
        )
    }
    top_tags = conn.execute(
        """
        SELECT t.name, COUNT(*) AS n FROM tags t
        JOIN image_tags it ON it.tag_id = t.id
        GROUP BY t.id ORDER BY n DESC LIMIT 20
        """
    ).fetchall()
    return {
        "total_images": total,
        "by_status": by_status,
        "top_tags": [(row["name"], row["n"]) for row in top_tags],
        "model_stats": model_speed_stats(conn),
    }


def slimmed_exif_text(original: str, slim) -> str | None:
    """The stored EXIF text rewritten through `slim`, or None when it cannot be read (truncated text, or
    JSON that is not the object `slim` expects). One bad row must not stop the others."""
    try:
        return json.dumps(slim(json.loads(original)))
    except (ValueError, TypeError, AttributeError):
        return None


def slim_stored_exif(conn: sqlite3.Connection, slim) -> int:
    """Rewrite every stored exif_json through `slim`, in one transaction. Returns rows changed. A row that
    cannot be read is left as it is (and logged), not rewritten."""
    changed = 0
    rows = conn.execute("SELECT id, exif_json FROM images WHERE exif_json IS NOT NULL")
    updates = []
    for row in rows:
        original = row["exif_json"]
        slimmed = slimmed_exif_text(original, slim)
        if slimmed is None:
            logger.warning("the stored EXIF of photo %s cannot be read: left as it is", row["id"])
            continue
        if slimmed != original:
            updates.append((slimmed, row["id"]))
            changed += 1
    with conn:
        conn.executemany("UPDATE images SET exif_json = ? WHERE id = ?", updates)
    return changed
