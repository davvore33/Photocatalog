import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from . import tags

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
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring catalogs created by older versions up to date (CREATE TABLE IF NOT EXISTS won't)."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(images)")}
    for name in ("date_inferred", "date_source"):
        if name not in columns:
            try:
                conn.execute(f"ALTER TABLE images ADD COLUMN {name} TEXT")
            except sqlite3.OperationalError:
                pass  # another connection added it a moment ago
    if "orientation" not in columns:
        try:
            conn.execute("ALTER TABLE images ADD COLUMN orientation TEXT")
        except sqlite3.OperationalError:
            return  # another connection added it a moment ago, and will backfill it
        _backfill_orientation(conn)


def _backfill_orientation(conn: sqlite3.Connection) -> None:
    """Derive it from data already stored (no file access: the photos may be on an unmounted disk)."""
    from .exif_extract import display_orientation

    updates = []
    for row in conn.execute("SELECT id, width, height, exif_json FROM images").fetchall():
        exif = json.loads(row["exif_json"]) if row["exif_json"] else None
        value = display_orientation(row["width"], row["height"], exif)
        if value is not None:
            updates.append((value, row["id"]))
    with conn:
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


def slim_stored_exif(conn: sqlite3.Connection, slim) -> int:
    """Rewrite every stored exif_json through `slim`, in one transaction. Returns rows changed."""
    changed = 0
    rows = conn.execute("SELECT id, exif_json FROM images WHERE exif_json IS NOT NULL")
    updates = []
    for row in rows:
        original = row["exif_json"]
        slimmed = json.dumps(slim(json.loads(original)))
        if slimmed != original:
            updates.append((slimmed, row["id"]))
            changed += 1
    with conn:
        conn.executemany("UPDATE images SET exif_json = ? WHERE id = ?", updates)
    return changed
