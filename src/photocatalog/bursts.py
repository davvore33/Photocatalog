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

An export or a copy of a photo (`IMG_0001-Edit.jpg`, `IMG_0001 copy.jpg`, `IMG_0001_1.jpg`) has
the second of its original and a different name, so it would look like a second frame of a burst.
A name that continues another one after a separator (a space, `-`, `_`, `~`...) is therefore
folded into that shot. A name that continues it with a letter or a digit is not (`DSC0001` and
`DSC00010` are two shots). Cameras that number their burst frames with such a suffix on the
second frame onwards would lose one frame of the shot: an accepted limit.
"""

import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from . import config

logger = logging.getLogger(__name__)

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


def _fold_stems(stems) -> dict[str, str]:
    """For the names of the files shot in one second by one camera: each name mapped to the
    shortest name it continues after a separator (itself when it continues none)."""
    ordered = sorted(set(stems), key=lambda s: (len(s), s))
    root: dict[str, str] = {}
    for stem in ordered:
        root[stem] = stem
        for other in ordered:
            if len(other) >= len(stem):
                break
            if stem.startswith(other) and not stem[len(other)].isalnum():
                root[stem] = root[other]
                break
    return root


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
    files: dict[tuple, list] = {}  # (camera, second) -> [(stem, id, path)]
    for row in conn.execute("SELECT id, path, exif_camera_model, exif_datetime_original FROM images"):
        camera = (row["exif_camera_model"] or "").strip()
        when = _parse_time(row["exif_datetime_original"])
        if not camera or when is None:
            plan.skipped += 1
            continue
        plan.considered += 1
        files.setdefault((camera, when), []).append((_stem(row["path"]), row["id"], row["path"]))
    shots: dict[tuple, Shot] = {}
    for (camera, when), members in files.items():
        root = _fold_stems(stem for stem, _, _ in members)
        for stem, image_id, path in members:
            shot = shots.setdefault((camera, when, root[stem]), Shot(camera, when, root[stem]))
            shot.ids.append(image_id)
            shot.paths.append(path)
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


def auto_refresh(conn: sqlite3.Connection) -> Plan | None:
    """What a scan, a removal or a date edit calls: `refresh` when `config.BURST_AUTO` is on, and
    a failure is logged and swallowed. Bursts are derived data nobody asked for at that moment, so
    a locked database must not stop a scan before its tagging, or fail a removal. None when it
    did not run or failed."""
    if not config.BURST_AUTO:
        return None
    try:
        return refresh(conn)
    except Exception:  # noqa: BLE001
        logger.warning("could not refresh the bursts; `photocatalog bursts detect --apply` can", exc_info=True)
        return None


def clear(conn: sqlite3.Connection) -> int:
    cursor = conn.execute("UPDATE images SET burst_id = NULL WHERE burst_id IS NOT NULL")
    conn.commit()
    return cursor.rowcount


def collapse_shots(rows) -> list[list]:
    """Rows (id, path, exif_datetime_original...) grouped into shots, in order: the RAW and the
    JPEG of one press of the shutter come out together."""
    rows = list(rows)
    root: dict[str | None, dict[str, str]] = {}
    for when in {r["exif_datetime_original"] for r in rows}:
        root[when] = _fold_stems(_stem(r["path"]) for r in rows if r["exif_datetime_original"] == when)
    shots: dict[tuple, list] = {}
    for row in rows:
        when = row["exif_datetime_original"]
        shots.setdefault((when, root[when][_stem(row["path"])]), []).append(row)
    return [sorted(members, key=lambda r: r["path"]) for members in shots.values()]


def exposure_summary(exif: dict | None) -> dict:
    """What the EXIF says about how the frame was taken, to choose by hand: shutter, aperture, ISO,
    and `slow` when the shutter is slower than 1 / focal length, the old rule of thumb for hand-held
    shake. The focal length is the 35 mm-equivalent when the file has it; else the plain one, which
    is right on a full-frame body and too lenient on a smaller sensor (a crop-sensor photo with no
    equivalent in its EXIF can be slow without being flagged). A hint, never a verdict: it knows
    nothing of the subject's motion."""
    exif = (exif or {}).get("Exif") or {}

    def number(*keys: str):
        for key in keys:
            value = exif.get(key)
            if isinstance(value, (list, tuple)) and value:  # some writers store several values
                value = value[0]
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                return value
        return None

    shutter, aperture = number("ExposureTime"), number("FNumber")
    iso = number("ISOSpeedRatings", "PhotographicSensitivity", "ISOSpeed")
    focal = number("FocalLengthIn35mmFilm", "FocalLength")
    return {
        "shutter": f"1/{round(1 / shutter)}" if shutter and shutter < 0.5 else (f"{shutter:g} s" if shutter else None),
        "aperture": f"f/{aperture:g}" if aperture else None,
        "iso": f"ISO {int(iso)}" if iso else None,
        "slow": bool(shutter and focal and shutter > 1 / focal),
    }
