"""Guess a date for photos whose file carries none (EXIF stripped by an export, a messenger...).

A guess never replaces EXIF: it goes in ``images.date_inferred``, and ``date_source`` says how it
was found, so real and guessed dates stay apart and the guesses can be listed or undone:

  filename  the name holds a date (``2020-06-18_20-05-09.jpg``, ``IMG_20201105_205700.jpg``)
  twin      another catalogued photo has the same name and shape, from the same camera
  original  an original with that name sits in a folder given to ``--originals`` (typically the
            RAW a stripped export was made from, in a folder that was never catalogued)
  sequence  the photo's shot number sits between two dated shots of the same camera taken on the
            same day (a counter only grows, so what lies between them was shot that day)

The file's modification time is deliberately not a source: a copy or a sync stamps it with the
day of the copy, which is worse than no date (on the author's catalog ~9000 stripped photos
carried just three distinct days).

"Same camera" is the folder's camera: the model most dated photos under the nearest folder that
has enough of them agree on. Camera counters wrap (``_DSC0560`` exists once per 10000 shots, and
two bodies can share a prefix), so a name alone is not enough to trust a match. The shot
numbers around it settle the doubt: a same-named photo is believed only when the dated photos of
that camera numbered just before and after agree on the day (within two weeks). On the author's
catalog the twin rule alone was right 82% of the time; when the neighbours agreed 99%, and when
they did not 9%, so contradicted guesses are dropped and unconfirmed ones are kept out unless
asked for.

The sequence source needs no same-named file, only the shot numbers: it is how exports whose
RAW is gone are dated. Its reference shots are the dated catalogue photos plus every file under
``--originals``. It is exact when both neighbours share a day; with a wider ``max_gap`` it takes
the day of the nearer neighbour, which can be off by up to that many days.
"""

import bisect
import logging
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from . import config, exif_extract, raw_extract

logger = logging.getLogger(__name__)

SOURCE_FILENAME = "filename"
SOURCE_TWIN = "twin"
SOURCE_ORIGINAL = "original"
SOURCE_SEQUENCE = "sequence"
ALL_SOURCES = (SOURCE_FILENAME, SOURCE_TWIN, SOURCE_ORIGINAL, SOURCE_SEQUENCE)  # in order of trust

# A folder tells the camera when at least this many dated photos live under it and this share
# of them agree on the model.
_MIN_DATED_PHOTOS = 5
_MIN_MODEL_SHARE = 0.9

# Neighbours of a shot: dated photos of the same camera and name prefix, numbered within this
# many shots and taken within this many days of the guess.
_NEIGHBOUR_WINDOW = 30
_NEIGHBOUR_DAYS = 14
_SHOT_NUMBER = re.compile(r"^(.*?)(\d{3,5})$")

_NAME_DATE_PATTERNS = [
    re.compile(r"(?<!\d)((?:19|20)\d\d)[-_.](\d\d)[-_.](\d\d)(?!\d)"),  # 2020-06-18, 2020_06_18
    re.compile(r"(?<!\d)((?:19|20)\d\d)(\d\d)(\d\d)(?!\d)"),  # 20200618
]
_DAY_RE = re.compile(r"^\d{4}:[0-1]\d:[0-3]\d$")


def normalize_day(value: str | None) -> str | None:
    """'YYYY:MM:DD' from an EXIF-style timestamp ('YYYY:MM:DD HH:MM:SS', or with dashes), else None.
    Mirrors the viewer's "has a usable date" test."""
    if not value or len(value) < 10:
        return None
    day = value[:10].replace("-", ":")
    return day if _DAY_RE.match(day) else None


def _filename_patterns() -> list[re.Pattern]:
    """The user's own patterns (profile ``filename_patterns``: three groups, year month day) come
    first, then the two common ones built in."""
    mine = [re.compile(p) for p in config.DATE_FILENAME_PATTERNS]
    return mine + _NAME_DATE_PATTERNS


def date_from_filename(name: str) -> str | None:
    """A calendar-valid 'YYYY:MM:DD' written in the file name, else None."""
    this_year = date.today().year
    for pattern in _filename_patterns():
        for match in pattern.finditer(name):
            try:  # a group of the user's pattern may not have taken part (None)
                year, month, day = (int(g) for g in match.groups())
                date(year, month, day)
            except (TypeError, ValueError):
                continue
            if 1990 <= year <= this_year:
                return f"{year:04d}:{month:02d}:{day:02d}"
    return None


def aspect(width: int | None, height: int | None) -> float | None:
    """Long side over short side: a photo and its rotated export have the same shape."""
    if not width or not height:
        return None
    return round(max(width, height) / min(width, height), 2)


def _stem(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[0].lower()


class CameraByFolder:
    """The camera model a folder implies, from the dated photos under it."""

    def __init__(self, dated: list[tuple[str, str]], overrides: dict[str, str] | None = None):
        """``dated``: (path, camera model) of photos with a real date and a model. ``overrides``:
        folder name or path (``"Canon M50"``) -> model, for folders with no dated photo to learn
        it from; it wins over what the photos say."""
        self._overrides = {"/" + k.strip("/") + "/": v.strip() for k, v in (overrides or {}).items()}
        self._models: dict[str, Counter] = {}
        for path, model in dated:
            folder = os.path.dirname(path)
            while True:
                self._models.setdefault(folder, Counter())[model] += 1
                parent = os.path.dirname(folder)
                if parent == folder:
                    break
                folder = parent

    def model_for(self, path: str) -> str | None:
        here = path.replace("\\", "/").rsplit("/", 1)[0] + "/"  # overrides use "/", Windows paths use "\\"
        for marker, model in self._overrides.items():
            if marker in here:
                return model
        folder = os.path.dirname(path)
        while True:
            counts = self._models.get(folder)
            if counts:
                total = sum(counts.values())
                model, n = counts.most_common(1)[0]
                if total >= _MIN_DATED_PHOTOS and n / total >= _MIN_MODEL_SHARE:
                    return model
            parent = os.path.dirname(folder)
            if parent == folder:
                return None
            folder = parent


def _days_between(a: str, b: str) -> int:
    return abs((date(*map(int, a.split(":"))) - date(*map(int, b.split(":")))).days)


class ShotNeighbours:
    """Dated photos of one camera ordered by shot number, to confirm or contradict a guessed day."""

    def __init__(self, dated: list[tuple[str, str, str]]):
        """``dated``: (path, day, camera model)."""
        self._shots: dict[tuple[str, str], list[tuple[int, str, str]]] = defaultdict(list)
        for path, day, model in dated:
            key = self._key(path)
            if key:
                self._shots[(model, key[0])].append((key[1], day, path))
        for shots in self._shots.values():
            shots.sort()
        self._numbers = {k: [n for n, _d, _p in v] for k, v in self._shots.items()}

    @staticmethod
    def _key(path: str) -> tuple[str, int] | None:
        match = _SHOT_NUMBER.match(os.path.splitext(os.path.basename(path))[0].lower())
        return (match.group(1), int(match.group(2))) if match else None

    def check(self, path: str, model: str, day: str) -> bool | None:
        """True if the neighbouring shots agree with ``day``, False if any disagrees, None if the
        photo has no shot number or no neighbours to ask."""
        key = self._key(path)
        if not key:
            return None
        shots = self._shots.get((model, key[0]), [])
        i = bisect.bisect_left(self._numbers.get((model, key[0]), []), key[1])
        near = [
            s for s in shots[max(0, i - 3) : i + 3] if s[2] != path and s[0] != key[1] and abs(s[0] - key[1]) <= _NEIGHBOUR_WINDOW
        ]
        if not near:
            return None
        return all(_days_between(s[1], day) <= _NEIGHBOUR_DAYS for s in near)


class ShotSequence:
    """Dated shots of each camera and name prefix ordered by number, to date a photo that falls between them."""

    def __init__(self, dated: list[tuple[str, str, str]]):
        """``dated``: (path, day, camera model)."""
        self._shots: dict[tuple[str, str], list[tuple[int, int, str]]] = defaultdict(list)
        for path, day, model in dated:
            key = ShotNeighbours._key(path)
            if key and model:
                self._shots[(model.strip(), key[0])].append((key[1], date(*map(int, day.split(":"))).toordinal(), path))
        for shots in self._shots.values():
            shots.sort()
        self._numbers = {k: [n for n, _d, _p in v] for k, v in self._shots.items()}

    def day_for(self, path: str, model: str, max_gap: int = 0) -> str | None:
        """The day of the photo, or None: no shot number, no dated shot on one side, the counter
        wrapped between the neighbours, or they are more than ``max_gap`` days apart."""
        key = ShotNeighbours._key(path)
        if not key:
            return None
        slot = (model.strip(), key[0])
        shots = self._shots.get(slot)
        if not shots:
            return None
        i = bisect.bisect_left(self._numbers[slot], key[1])
        lo = next((s for s in reversed(shots[:i]) if s[2] != path and s[0] != key[1]), None)
        hi = next((s for s in shots[i:] if s[2] != path and s[0] != key[1]), None)
        if lo is None or hi is None or hi[1] < lo[1] or hi[1] - lo[1] > max_gap:
            return None
        # Shots with this very number on record (typically the original of an export) must lie
        # within the neighbours; if one does not, the counter wrapped and nothing here is safe.
        same = [s[1] for s in shots[max(0, i - 4) : i + 4] if s[0] == key[1] and s[2] != path]
        if any(not lo[1] <= d <= hi[1] for d in same):
            return None
        if same:
            return date.fromordinal(same[0]).strftime("%Y:%m:%d")
        nearer = lo if key[1] - lo[0] <= hi[0] - key[1] else hi
        return date.fromordinal(nearer[1]).strftime("%Y:%m:%d")


@dataclass
class Guess:
    image_id: int
    path: str
    day: str
    source: str


@dataclass
class Plan:
    undated: int = 0  # photos still without any date (real or guessed) when planning
    guesses: list[Guess] = field(default_factory=list)
    ambiguous: Counter = field(default_factory=Counter)  # source -> photos skipped: names matching several days
    contradicted: Counter = field(default_factory=Counter)  # source -> guesses the neighbouring shots disagree with
    unchecked: Counter = field(default_factory=Counter)  # source -> guesses with no neighbours to confirm them
    conflicts: int = 0  # photos where two sources named different days (the more trusted one wins)
    # The twin rule tried on photos that have a date: (tried, right, tried with neighbours agreeing, right then)
    twin_check: tuple[int, int, int, int] | None = None
    originals_read: int = 0

    def by_source(self) -> Counter:
        return Counter(g.source for g in self.guesses)


def _unique_day(candidates: list[str]) -> tuple[str | None, bool]:
    """(day, ambiguous): the day if all candidates agree, ambiguous if there are several days."""
    days = set(candidates)
    if len(days) == 1:
        return days.pop(), False
    return None, len(days) > 1


def _read_original(path: Path) -> tuple[str | None, str | None, float | None]:
    """(day, camera model, aspect) from an original on disk; aspect only for non-RAW (RAW sizes
    need a decode, and the camera check is enough there)."""
    ext = path.suffix.lower()
    try:
        exif = exif_extract.extract_exif(path)
        if not exif and ext in raw_extract.RAW_EXTENSIONS:
            _img, preview, _size = raw_extract.extract_preview(path)
            exif = exif_extract.extract_exif(path, fallback_bytes=preview)
    except Exception:
        return None, None, None
    fields = exif_extract.promote_fields(exif) if exif else {}
    shape = None
    if ext not in raw_extract.RAW_EXTENSIONS:
        try:
            from PIL import Image

            with Image.open(path) as img:
                shape = aspect(*img.size)
        except Exception:
            shape = None
    return normalize_day(fields.get("exif_datetime_original")), fields.get("exif_camera_model"), shape


def _find_originals(roots: list[Path], stems: set[str] | None) -> list[Path]:
    """Image files under ``roots`` (only those named in ``stems`` unless that is None)."""
    wanted = set(config.SUPPORTED_EXTENSIONS) | raw_extract.RAW_EXTENSIONS
    found = []
    for root in roots:
        for folder, _dirs, files in os.walk(root):
            for name in files:
                stem, ext = os.path.splitext(name)
                if ext.lower() in wanted and (stems is None or stem.lower() in stems) and not name.startswith("._"):
                    found.append(Path(folder) / name)
    return found


def check_twin_rule(dated: list[tuple[str, str, str, float | None]]) -> tuple[int, int, int, int]:
    """How often the twin rule is right, tried on photos whose date is known: hide a photo's date,
    look for a same-name, same-shape, same-camera photo, and see whether the day they name agrees.
    ``dated``: (path, day, model, aspect). Returns (photos that had a unique candidate, right ones,
    those among them whose neighbouring shots agreed, right ones among those)."""
    index: dict[str, list[tuple[str, str, float | None, str]]] = {}
    for path, day, model, shape in dated:
        index.setdefault(_stem(path), []).append((path, day, shape, model))
    neighbours = ShotNeighbours([(path, day, model) for path, day, model, _shape in dated])
    checked = right = confirmed = confirmed_right = 0
    for path, day, model, shape in dated:
        if shape is None:
            continue
        days = [c[1] for c in index[_stem(path)] if c[0] != path and c[2] == shape and c[3] == model]
        guess, _ambiguous = _unique_day(days)
        if guess is None:
            continue
        checked += 1
        right += guess == day
        if neighbours.check(path, model, guess):
            confirmed += 1
            confirmed_right += guess == day
    return checked, right, confirmed, confirmed_right


def plan_inference(
    conn,
    sources=ALL_SOURCES,
    originals: list[Path] | None = None,
    progress=None,
    include_unchecked: bool = False,
    cameras: dict[str, str] | None = None,
    max_gap: int = 0,
) -> Plan:
    """Work out the guesses for every photo that has no usable date and no guess yet. Writes nothing.

    Twin and original guesses must be confirmed by the neighbouring shots (see the module doc):
    contradicted ones are dropped, and ones with no neighbours to ask are kept out unless
    ``include_unchecked``. ``cameras`` names the model of folders that have no dated photo to learn
    it from; ``max_gap`` is the widest span in days between the two neighbours the sequence source
    accepts (0 = they must share a day)."""
    plan = Plan()
    undated = [
        row
        for row in conn.execute("SELECT id, path, width, height, exif_datetime_original, date_inferred FROM images")
        if normalize_day(row["exif_datetime_original"]) is None and row["date_inferred"] is None
    ]
    plan.undated = len(undated)

    dated = [
        (row["path"], normalize_day(row["exif_datetime_original"]), row["exif_camera_model"], aspect(row["width"], row["height"]))
        for row in conn.execute(
            "SELECT path, exif_datetime_original, exif_camera_model, width, height FROM images "
            "WHERE exif_camera_model IS NOT NULL"
        )
        if normalize_day(row["exif_datetime_original"]) is not None
    ]
    folder_cameras = CameraByFolder([(path, model) for path, _day, model, _shape in dated], cameras)
    neighbours = ShotNeighbours([(path, day, model) for path, day, model, _shape in dated])

    def vetted(source: str, path: str, model: str, day: str) -> bool:
        verdict = neighbours.check(path, model, day)
        if verdict is False:
            plan.contradicted[source] += 1
            return False
        if verdict is None and not include_unchecked:
            plan.unchecked[source] += 1
            return False
        return True

    twins: dict[str, list[tuple[str, str, float | None]]] = {}
    for path, day, model, shape in dated:
        twins.setdefault(_stem(path), []).append((day, model, shape))
    if SOURCE_TWIN in sources:
        plan.twin_check = check_twin_rule(dated)

    original_files: dict[str, list[tuple[str, str | None, float | None]]] = {}
    sequence_refs = [(path, day, model) for path, day, model, _shape in dated]
    if (SOURCE_ORIGINAL in sources or SOURCE_SEQUENCE in sources) and originals:
        # The sequence source needs every original (any one can be a neighbouring shot); the
        # original source only those that share a name with an undated photo.
        stems = None if SOURCE_SEQUENCE in sources else {_stem(row["path"]) for row in undated}
        files = _find_originals(originals, stems)
        for i, path in enumerate(files, 1):
            day, model, shape = _read_original(path)
            plan.originals_read += 1
            if day:
                original_files.setdefault(path.stem.lower(), []).append((day, model, shape))
                if model:
                    sequence_refs.append((str(path), day, model))
            if progress and i % 200 == 0:
                progress(f"  read {i}/{len(files)} originals")

    sequence = ShotSequence(sequence_refs) if SOURCE_SEQUENCE in sources else None
    for row in undated:
        path, shape = row["path"], aspect(row["width"], row["height"])
        stem, model = _stem(path), folder_cameras.model_for(path)
        found: dict[str, str] = {}

        if SOURCE_FILENAME in sources:
            day = date_from_filename(os.path.basename(path))
            if day:
                found[SOURCE_FILENAME] = day

        if SOURCE_TWIN in sources and model is not None and shape is not None:
            day, ambiguous = _unique_day([d for d, m, s in twins.get(stem, []) if m == model and s == shape])
            if day and vetted(SOURCE_TWIN, path, model, day):
                found[SOURCE_TWIN] = day
            elif ambiguous and not day:
                plan.ambiguous[SOURCE_TWIN] += 1

        if SOURCE_ORIGINAL in sources and model is not None:
            day, ambiguous = _unique_day(
                [d for d, m, s in original_files.get(stem, []) if m == model and (s is None or shape is None or s == shape)]
            )
            if day and vetted(SOURCE_ORIGINAL, path, model, day):
                found[SOURCE_ORIGINAL] = day
            elif ambiguous and not day:
                plan.ambiguous[SOURCE_ORIGINAL] += 1

        if sequence is not None and model is not None:
            day = sequence.day_for(path, model, max_gap)
            if day:
                found[SOURCE_SEQUENCE] = day

        for source in ALL_SOURCES:  # the most trusted source that found something wins
            if source in found:
                plan.guesses.append(Guess(row["id"], path, found[source], source))
                if len(set(found.values())) > 1:
                    plan.conflicts += 1
                break
    return plan


def apply_plan(conn, plan: Plan) -> int:
    """Store the guesses; photos that got a guess in the meantime are left alone. Returns rows written."""
    with conn:
        cur = conn.executemany(
            "UPDATE images SET date_inferred = ?, date_source = ? WHERE id = ? AND date_inferred IS NULL",
            [(g.day, g.source, g.image_id) for g in plan.guesses],
        )
    return cur.rowcount


def clear_inferred(conn, source: str | None = None) -> int:
    """Forget the guesses (all of them, or those from one source). Real EXIF dates are untouched."""
    with conn:
        if source:
            cur = conn.execute(
                "UPDATE images SET date_inferred = NULL, date_source = NULL WHERE date_source = ?", (source,)
            )
        else:
            cur = conn.execute("UPDATE images SET date_inferred = NULL, date_source = NULL WHERE date_inferred IS NOT NULL")
    return cur.rowcount
