"""Burst detection from what the catalog already knows: the camera, the EXIF time and the file
name. No image is read, so it is fast and works with the disk or the NAS unplugged.

A *shot* is one press of the shutter: the files of one camera, one second and one file name
(RAW+JPEG pairs share all three). A *burst* is two or more shots of one camera whose times are no
more than `config.BURST_GAP_SECONDS` apart, each to the one before it. Cameras record whole
seconds, so a fast burst has several different shots in the same second; their file names tell
them apart from a RAW+JPEG pair.

The result is derived data (INV-4): `images.burst_id`, the same number on every photo of a burst
(the smallest image id in it). `plan_detection` writes nothing; `apply_plan` changes only the rows
whose number differs; `clear` forgets all of it. Nothing here chooses a "best" frame.
"""

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from . import config

_TIME_RE = re.compile(r"^\d{4}:\d{2}:\d{2} \d{2}:\d{2}:\d{2}$")


@dataclass
class Shot:
    camera: str
    when: datetime
    stem: str
    ids: list[int] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


@dataclass
class Plan:
    bursts: list[list[Shot]] = field(default_factory=list)  # in time order per camera
    assignments: dict[int, int] = field(default_factory=dict)  # image id -> burst id
    considered: int = 0  # files with a camera and a usable time
    skipped: int = 0  # files with no camera model or no usable time
    shots: int = 0

    @property
    def files_in_bursts(self) -> int:
        return len(self.assignments)

    def size_classes(self) -> dict[str, int]:
        """How many bursts have 2, 3-4, 5-9 and 10 or more shots."""
        classes = {"2": 0, "3-4": 0, "5-9": 0, "10+": 0}
        for burst in self.bursts:
            n = len(burst)
            classes["2" if n == 2 else "3-4" if n <= 4 else "5-9" if n <= 9 else "10+"] += 1
        return classes


def _stem(path: str) -> str:
    name = re.split(r"[\\/]", path)[-1]
    return (name.rsplit(".", 1)[0] if "." in name else name).casefold()


def _parse_time(text: str | None) -> datetime | None:
    if not text or not _TIME_RE.match(text):
        return None
    try:
        return datetime.strptime(text, "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None


def plan_detection(conn: sqlite3.Connection, gap: float | None = None) -> Plan:
    """Work out the bursts of the whole catalog. Reads only the camera, time and path columns."""
    gap = config.BURST_GAP_SECONDS if gap is None else gap
    plan = Plan()
    shots: dict[tuple, Shot] = {}
    for row in conn.execute("SELECT id, path, exif_camera_model, exif_datetime_original FROM images"):
        camera = (row["exif_camera_model"] or "").strip()
        when = _parse_time(row["exif_datetime_original"])
        if not camera or when is None:
            plan.skipped += 1
            continue
        plan.considered += 1
        stem = _stem(row["path"])
        shot = shots.setdefault((camera, when, stem), Shot(camera, when, stem))
        shot.ids.append(row["id"])
        shot.paths.append(row["path"])
    plan.shots = len(shots)

    current: list[Shot] = []

    def close() -> None:
        if len(current) >= 2:
            plan.bursts.append(list(current))
            burst_id = min(i for shot in current for i in shot.ids)
            for shot in current:
                for image_id in shot.ids:
                    plan.assignments[image_id] = burst_id

    for shot in sorted(shots.values(), key=lambda s: (s.camera, s.when, s.stem)):
        if current and shot.camera == current[-1].camera and (shot.when - current[-1].when).total_seconds() <= gap:
            current.append(shot)
        else:
            close()
            current = [shot]
    close()
    return plan


def apply_plan(conn: sqlite3.Connection, plan: Plan) -> int:
    """Store the plan: only the rows whose number differs are written, in one transaction, and a
    photo that is no longer in a burst is cleared. Returns how many rows changed."""
    stored = {row["id"]: row["burst_id"] for row in conn.execute("SELECT id, burst_id FROM images WHERE burst_id IS NOT NULL")}
    changes = [(burst_id, image_id) for image_id, burst_id in plan.assignments.items() if stored.get(image_id) != burst_id]
    clears = [(None, image_id) for image_id in stored if image_id not in plan.assignments]
    try:
        conn.executemany("UPDATE images SET burst_id = ? WHERE id = ?", changes + clears)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(changes) + len(clears)


def refresh(conn: sqlite3.Connection) -> Plan:
    """Detect and store in one go (what a scan does at its end). Derived data only, recomputed
    from the catalog each time and written only where it changed, so it needs no safety copy."""
    plan = plan_detection(conn)
    apply_plan(conn, plan)
    return plan


def clear(conn: sqlite3.Connection) -> int:
    cursor = conn.execute("UPDATE images SET burst_id = NULL WHERE burst_id IS NOT NULL")
    conn.commit()
    return cursor.rowcount


def collapse_shots(rows) -> list[list]:
    """Rows (id, path, exif_datetime_original...) grouped into shots, in order: the RAW and the
    JPEG of one press of the shutter come out together."""
    shots: dict[tuple, list] = {}
    for row in rows:
        shots.setdefault((row["exif_datetime_original"], _stem(row["path"])), []).append(row)
    return [sorted(members, key=lambda r: r["path"]) for members in shots.values()]


def exposure_summary(exif: dict | None) -> dict:
    """What the EXIF says about how the frame was taken, to choose by hand: shutter, aperture, ISO,
    and `slow` when the shutter is slower than 1 / (35 mm-equivalent focal length), the old rule of
    thumb for hand-held shake. A hint, never a verdict: it knows nothing of the subject's motion."""
    exif = (exif or {}).get("Exif") or {}

    def number(key: str):
        value = exif.get(key)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None

    shutter, aperture, iso = number("ExposureTime"), number("FNumber"), number("ISOSpeedRatings")
    focal = number("FocalLengthIn35mmFilm") or number("FocalLength")
    return {
        "shutter": f"1/{round(1 / shutter)}" if shutter and shutter < 0.5 else (f"{shutter:g} s" if shutter else None),
        "aperture": f"f/{aperture:g}" if aperture else None,
        "iso": f"ISO {int(iso)}" if iso else None,
        "slow": bool(shutter and focal and shutter > 1 / focal),
    }
