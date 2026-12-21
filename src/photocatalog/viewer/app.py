import calendar
import csv
import io
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qsl, urlencode, urlparse

from werkzeug.datastructures import MultiDict
from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, send_file, url_for

from .. import bursts, config, db, filemods, firstrun, folderpicker, logging_setup, maintenance, photoedit, providers, selections, thumbnails
from ..filemods import FileChangeError
from . import i18n, jobs

logger = logging.getLogger(__name__)

_LOOPBACK_ADDRS = {"127.0.0.1", "::1"}
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

# What a refused or failed file action can say (files.err.<code> and files.err.<code>.action).
FILE_ERROR_CODES = (
    "disabled", "file_missing", "unsupported_format", "bad_date", "bad_tags", "too_many_tags",
    "nothing_to_change", "unsafe_exif", "unsafe_xmp", "too_large", "read_only", "write_failed",
    "verify_failed", "linked_file", "trash_failed", "no_trash", "reread_failed", "scan_running", "bad_request",
    "empty_selection", "selection_changed", "confirm_needed", "backup_failed",
)

# "Delete the old safety copies" keeps this many of the newest.
KEEP_NEWEST_BACKUPS = 3


class MaintenanceErrorBox(NamedTuple):
    what: str
    action: str
    detail: str | None


# Removing more photos than this at once from the grid needs a ticked confirmation as well.
BULK_CONFIRM_ABOVE = 50

BURSTS_PER_PAGE = 10
# Codes of selections.SelectionError, each with `coll.err.<code>` and `.action` strings (a test checks).
SELECTION_ERROR_CODES = (
    "name_empty", "name_long", "name_taken", "not_found", "dest_relative", "dest_not_folder",
    "dest_parent_missing", "dest_failed", "empty_selection", "bad_request",
    "nothing_to_undo", "nothing_to_redo", "history_changed", "disk_unreachable", "source_unreachable",
)

ORIENTATIONS = ("landscape", "portrait", "square")

# The format filter works on the file's extension, which is what a person sees (a camera JPEG is
# "MPO" or "JPEG" in `images.format`, Pillow's own name for it, and both are a .jpg here). A few
# extensions are one format under two spellings and the filter treats them as one.
FORMAT_ALIASES = {"jpeg": "jpg", "jpe": "jpg", "tiff": "tif", "heif": "heic"}
FORMAT_SPELLINGS = {"jpg": ("jpg", "jpeg", "jpe"), "tif": ("tif", "tiff"), "heic": ("heic", "heif")}

# How the grid is ordered: `sort=<criterion>-<direction>`; no `sort` is date-desc, the order the
# grid always had. Each criterion is a list of (SQL expression, can be NULL), most significant first,
# followed by `id` to make the order total (photos of one second and one scan tie). The expressions
# are the ones the indexes in db.LATE_INDEXES are built on, so no ORDER BY needs a sort (a test checks
# it): that is why the tie-break direction is a rule and not a taste (see _id_direction).
SORT_OPTIONS = ("date-desc", "date-asc", "name-asc", "name-desc", "size-desc", "size-asc", "added-desc", "added-asc")
DEFAULT_SORT = "date-desc"
# `sort` is how the photos are shown, not which ones: it must not count as a filter (the grid's
# "filtered" state, the removal page's "this is the whole catalog" warning).
NOT_FILTERS = ("tag_mode", "sort")
_SORT_KEYS = {
    "date": [("images.exif_datetime_original", True), ("images.added_at", False)],  # undated last, both ways
    "name": [(db.NAME_SORT_EXPR, False), ("images.path", False)],  # the file name, whatever the folder
    "size": [("images.file_size", False)],
    "added": [("images.added_at", False)],
}


def _sort_parts(sort: str) -> tuple[list[tuple[str, bool]], str, str]:
    """(keys, direction, tie-break direction) of a sort option."""
    sort = sort if sort in SORT_OPTIONS else DEFAULT_SORT
    criterion, _, direction = sort.partition("-")
    return _SORT_KEYS[criterion], direction, _id_direction(sort)


def _id_direction(sort: str) -> str:
    """The direction `id` is sorted in after the other keys. An index lists equal keys by rowid
    ascending and a scan backwards lists them descending, so to serve both a sort and its reverse
    from one index the id follows the sort's direction. The exception is the original order (date,
    newest first), whose index idx_images_sort is declared DESC on its two columns and has the
    rowid ascending."""
    return "asc" if sort == DEFAULT_SORT else sort.partition("-")[2]


def _order_terms(keys, direction: str, nulls_last: bool, id_direction: str) -> str:
    terms = []
    for expr, nullable in keys:
        # SQLite puts NULL first when ascending and last when descending.
        if nullable and nulls_last and direction == "asc":
            terms.append(f"({expr} IS NULL)")
        if nullable and not nulls_last and direction == "desc":
            terms.append(f"({expr} IS NULL) DESC")
        terms.append(f"{expr} {direction.upper()}")
    terms.append(f"images.id {id_direction.upper()}")
    return ", ".join(terms)


def _order_by(sort: str) -> tuple[str, str]:
    """The ORDER BY of the grid for a sort option, and the exact reverse (to find the previous
    photo). Undated photos come last in the date sort whichever way it goes."""
    keys, direction, id_dir = _sort_parts(sort)
    flip = {"asc": "desc", "desc": "asc"}
    return (
        _order_terms(keys, direction, True, id_dir),
        _order_terms(keys, flip[direction], False, flip[id_dir]),
    )

EXPORT_COLUMNS = [
    "filename",
    "path",
    "width",
    "height",
    "orientation",
    "format",
    "file_size_bytes",
    "camera_make",
    "camera_model",
    "lens_model",
    "datetime_original",
    "date_inferred",
    "date_source",
    "gps_lat",
    "gps_lon",
    "dominant_color_name",
    "dominant_color_hex",
    "tags",
    "tags_status",
    "added_at",
    "exif_json",
]


# A photo has a real date when the EXIF timestamp starts with a well-formed YYYY:MM:DD (or
# YYYY-MM-DD). It is filed under that date, else under the guess in date_inferred (see dates.py),
# else it has none. The date filters, the calendar and the folders all go through _DATE_EXPR, and
# the "no date" folder / filter takes exactly what has neither, so every photo lands in one place
# and none is counted twice.
_EXIF_DATE_OK = (
    "COALESCE(LENGTH(images.exif_datetime_original) >= 10 AND "
    "REPLACE(SUBSTR(images.exif_datetime_original, 1, 10), '-', ':') "
    "GLOB '[0-9][0-9][0-9][0-9]:[0-1][0-9]:[0-3][0-9]', 0)"
)
_DATE_EXPR = (
    f"(CASE WHEN {_EXIF_DATE_OK} THEN images.exif_datetime_original ELSE images.date_inferred END)"
)
_DATE_OK = f"({_DATE_EXPR} IS NOT NULL)"
# A guess is only ever used where the file has no real date.
_GUESSED = f"(images.date_inferred IS NOT NULL AND NOT {_EXIF_DATE_OK})"


def _date_clause(value: str, op: str) -> tuple[str, str]:
    """Compare a user-typed date (YYYY-MM-DD, or a shorter prefix like YYYY-MM) with the
    EXIF timestamp, which is stored as 'YYYY:MM:DD HH:MM:SS'. Both sides are cut to the
    same length, so the bound is inclusive of the whole day/month/year."""
    prefix = value.replace("-", ":")
    return (
        f"REPLACE(SUBSTR({_DATE_EXPR}, 1, {len(prefix)}), '-', ':') {op} ?",
        prefix,
    )


_FOLDER_PREFIX_RE = re.compile(r"^\d{4}(-\d{2})?$")


def _folder_prefix(value: str) -> str:
    """The folder being opened: '' (top level), 'YYYY' or 'YYYY-MM'. Anything else is the top level."""
    value = value.strip()
    return value if _FOLDER_PREFIX_RE.match(value) else ""


def _month_name(tr, month: int, capitalize: bool = True) -> str:
    """Month name in the interface language. Names are stored as they read mid-sentence
    ('marzo', 'March'); folder titles capitalize the first letter. Out-of-range months come
    from bad EXIF and fall back to the number."""
    if not 1 <= month <= 12:
        return str(month)
    name = tr(f"month.{month}")
    return name[:1].upper() + name[1:] if capitalize else name


def _csv_safe(value):
    """Defuse spreadsheet formula injection: tags and EXIF text come from files/models we don't control."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _safe_next(target: str | None, fallback: str | None = None) -> str:
    """Only allow same-site relative redirects (no scheme/host, no '//evil.com' or '/\\evil.com').
    A control character is refused too: `urlparse` and browsers drop a tab or a line break, so
    '/<TAB>/evil.com' would turn into '//evil.com' after the check."""
    if (
        target
        and target.startswith("/")
        and not target.startswith("//")
        and "\\" not in target
        and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in target)
    ):
        return target
    return fallback if fallback is not None else url_for("index")


def _open_with_system(path: Path, reveal: bool) -> None:
    """Hand the file to the OS: its default app, or the file manager with it selected."""
    if sys.platform == "darwin":
        cmd = ["open", "-R", str(path)] if reveal else ["open", str(path)]
    elif sys.platform.startswith("win"):
        cmd = ["explorer", f"/select,{path}"] if reveal else ["cmd", "/c", "start", "", str(path)]
    else:
        cmd = ["xdg-open", str(path.parent if reveal else path)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=15)


def _parse_filters(args) -> tuple[str, list, dict]:
    """Build a SQL WHERE clause + params from query args, shared by the grid and CSV export."""
    tags_selected = list(dict.fromkeys(t for t in args.getlist("tags") if t))
    tag_mode = args.get("tag_mode", "and")
    if tag_mode not in ("and", "or"):
        tag_mode = "and"
    camera = args.get("camera", "").strip()
    color = args.get("color", "").strip()
    orientation = args.get("orientation", "").strip()
    if orientation not in ORIENTATIONS:
        orientation = ""
    search = args.get("q", "").strip()
    date_from = args.get("from", "").strip()
    date_to = args.get("to", "").strip()
    nodate = args.get("nodate", "").strip() == "1"
    inferred = args.get("inferred", "").strip() == "1"
    # "1": photos in any burst; "none": the photos in no burst (the rest, so that "1" and "none" split
    # the catalog in two); a number: that burst only
    burst = args.get("burst", "").strip()
    if burst not in ("1", "none") and not re.fullmatch(r"[0-9]{1,18}", burst):
        burst = ""
    sort = args.get("sort", "").strip()
    if sort not in SORT_OPTIONS or sort == DEFAULT_SORT:
        sort = ""  # the default is not written into addresses
    fmt = args.get("format", "").strip().lower().lstrip(".")
    fmt = FORMAT_ALIASES.get(fmt, fmt) if re.fullmatch(r"[a-z0-9]{1,8}", fmt) else ""

    clauses = ["1=1"]
    params: list = []

    if tags_selected:
        placeholders = ", ".join("?" for _ in tags_selected)
        if tag_mode == "or":
            clauses.append(
                "images.id IN (SELECT it.image_id FROM image_tags it "
                f"JOIN tags t ON t.id = it.tag_id WHERE t.name IN ({placeholders}))"
            )
            params.extend(tags_selected)
        else:
            clauses.append(
                "images.id IN (SELECT it.image_id FROM image_tags it "
                f"JOIN tags t ON t.id = it.tag_id WHERE t.name IN ({placeholders}) "
                "GROUP BY it.image_id HAVING COUNT(DISTINCT t.name) = ?)"
            )
            params.extend(tags_selected)
            params.append(len(tags_selected))

    if camera:
        clauses.append("images.exif_camera_model = ?")
        params.append(camera)

    if color:
        clauses.append("images.dominant_color_name = ?")
        params.append(color)

    if orientation:
        clauses.append("images.orientation = ?")
        params.append(orientation)

    if search:
        clauses.append(
            "images.id IN (SELECT it3.image_id FROM image_tags it3 "
            "JOIN tags t3 ON t3.id = it3.tag_id WHERE t3.name LIKE ? ESCAPE '\\')"
        )
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(f"%{escaped}%")

    if date_from:
        clause, value = _date_clause(date_from, ">=")
        clauses.append(clause)
        params.append(value)
    if date_to:
        clause, value = _date_clause(date_to, "<=")
        clauses.append(clause)
        params.append(value)

    if nodate:
        clauses.append(f"NOT {_DATE_OK}")
    if inferred:
        clauses.append(_GUESSED)
    if burst == "1":
        clauses.append("images.burst_id IS NOT NULL")
    elif burst == "none":
        clauses.append("images.burst_id IS NULL")
    elif burst:
        clauses.append("images.burst_id = ?")
        params.append(int(burst))
    if fmt:
        spellings = FORMAT_SPELLINGS.get(fmt, (fmt,))
        # LIKE is case-insensitive for ASCII, so .ARW and .arw match; fmt is letters and digits only.
        clauses.append("(" + " OR ".join("images.path LIKE ?" for _ in spellings) + ")")
        params.extend(f"%.{s}" for s in spellings)

    filters = {
        "tags": tags_selected,
        "tag_mode": tag_mode,
        "camera": camera,
        "color": color,
        "orientation": orientation,
        "q": search,
        "from": date_from,
        "to": date_to,
        # A string, not a bool: filters go straight into url_for(), and "False" would read as set.
        "nodate": "1" if nodate else "",
        "inferred": "1" if inferred else "",
        "burst": burst,  # a string too, for url_for()
        "format": fmt,
        "sort": sort,
    }
    return " AND ".join(clauses), params, filters


_FORMATS_CACHE: dict[str, tuple[tuple, list[str]]] = {}  # catalog file -> (stamp, formats)


def _catalog_stamp(file: str) -> tuple | None:
    """Changes whenever anything is written to the catalog, by this process or another one (a CLI
    scan): SQLite's file change counter (header bytes 24-27, bumped by every commit in the default
    journal mode) plus the file's modification time and size, for the case the counter is not
    kept. None when the file cannot be read: the caller then does not cache."""
    try:
        with open(file, "rb") as f:
            header = f.read(100)
        stat = os.stat(file)
    except OSError:
        return None
    return header[24:28], stat.st_mtime_ns, stat.st_size


def _formats(conn: sqlite3.Connection) -> list[str]:
    """The file formats in the catalog (extension, lower case, spellings joined: jpeg is jpg),
    most used first. It reads every path (~40 ms on 50,000 photos), so it is kept until the
    catalog is written to (_catalog_stamp): a removal or a scan shows up in the list at once."""
    file = next((r["file"] for r in conn.execute("PRAGMA database_list") if r["name"] == "main"), "")
    stamp = _catalog_stamp(file) if file else None
    cached = _FORMATS_CACHE.get(file)
    if stamp is not None and cached and cached[0] == stamp:
        return cached[1]
    counts: dict[str, int] = {}
    for r in conn.execute(
        "SELECT LOWER(REPLACE(path, RTRIM(path, REPLACE(path, '.', '')), '')) AS ext, COUNT(*) AS n "
        "FROM images GROUP BY ext"
    ):
        ext = FORMAT_ALIASES.get(r["ext"], r["ext"])
        if re.fullmatch(r"[a-z0-9]{1,8}", ext):  # no extension, or an odd one the filter would refuse
            counts[ext] = counts.get(ext, 0) + r["n"]
    formats = sorted(counts, key=lambda e: (-counts[e], e))
    if stamp is not None:  # read before the query: a write in between only costs one more computation
        _FORMATS_CACHE[file] = (stamp, formats)
    return formats


def _filter_options(conn: sqlite3.Connection) -> dict:
    """What the filter bar offers (cameras, colors, formats), shared by the grid and the folders."""
    return {
        "sort_options": SORT_OPTIONS,
        "default_sort": DEFAULT_SORT,
        "formats": _formats(conn),
        "cameras": [
            r["exif_camera_model"]
            for r in conn.execute(
                "SELECT DISTINCT exif_camera_model FROM images "
                "WHERE exif_camera_model IS NOT NULL ORDER BY 1"
            )
        ],
        "colors": [
            r["dominant_color_name"]
            for r in conn.execute(
                "SELECT DISTINCT dominant_color_name FROM images "
                "WHERE dominant_color_name IS NOT NULL ORDER BY 1"
            )
        ],
    }


def _position_clause(keys, direction: str, id_direction: str, values: list, follows: bool) -> tuple[str, list]:
    """SQL (and its parameters) for "the photos that come after (follows) or before the one whose
    key values are `values`", in the order _order_by gives: for each key, the earlier keys equal
    and this one past it. A key that can be NULL has the NULLs last: a NULL is after every value
    and equal only to NULL."""
    items = [(expr, nullable, direction) for expr, nullable in keys] + [("images.id", False, id_direction)]
    alternatives: list[str] = []
    params: list = []
    for j, (expr, nullable, dir_) in enumerate(items):
        value = values[j]
        parts: list[str] = []
        part_params: list = []
        for (e, _n, _d), v in zip(items[:j], values[:j]):
            if v is None:
                parts.append(f"{e} IS NULL")
            else:
                parts.append(f"{e} = ?")
                part_params.append(v)
        op = "<" if (dir_ == "asc") != follows else ">"
        if nullable and value is None:
            if follows:
                continue  # nothing is after a NULL within the NULLs
            parts.append(f"{expr} IS NOT NULL")
        elif nullable and follows:
            parts.append(f"({expr} {op} ? OR {expr} IS NULL)")
            part_params.append(value)
        else:
            parts.append(f"{expr} {op} ?")
            part_params.append(value)
        alternatives.append("(" + " AND ".join(parts) + ")")
        params += part_params
    return ("(" + " OR ".join(alternatives) + ")" if alternatives else "0"), params


def _grid_position(conn: sqlite3.Connection, where: str, params: list, image_id: int, sort: str = "") -> dict:
    """Where a photo stands among the grid's results: its place (0-based), how many there are
    and the ids of the photos before and after it, in the grid's own order (_order_by, for the
    grid's sort). The photo need not be in the results (a link kept from an old filter): the
    neighbours are then the ones that would surround it, and `place` is None."""
    keys, direction, id_dir = _sort_parts(sort)
    exprs = ", ".join([expr for expr, _ in keys] + ["images.id"])
    values = list(conn.execute(f"SELECT {exprs} FROM images WHERE images.id = ?", (image_id,)).fetchone())
    before, before_p = _position_clause(keys, direction, id_dir, values, follows=False)
    after, after_p = _position_clause(keys, direction, id_dir, values, follows=True)
    forward, backward = _order_by(sort)
    total, found = conn.execute(
        f"SELECT COUNT(*), COALESCE(MAX(images.id = ?), 0) FROM images WHERE {where}", [image_id, *params]
    ).fetchone()
    place = (
        conn.execute(f"SELECT COUNT(*) FROM images WHERE {where} AND {before}", [*params, *before_p]).fetchone()[0]
        if found else None
    )
    prev_row = conn.execute(
        f"SELECT images.id FROM images WHERE {where} AND {before} ORDER BY {backward} LIMIT 1",
        [*params, *before_p],
    ).fetchone()
    next_row = conn.execute(
        f"SELECT images.id FROM images WHERE {where} AND {after} ORDER BY {forward} LIMIT 1",
        [*params, *after_p],
    ).fetchone()
    return {
        "place": place,
        "total": total,
        "prev": prev_row["id"] if prev_row else None,
        "next": next_row["id"] if next_row else None,
    }


def _list_subdirs(path: Path) -> tuple[list[Path], str | None]:
    """Returns (entries, error). error is None, 'permission', or a raw OSError message."""
    try:
        entries = [p for p in path.iterdir() if p.is_dir() and not p.name.startswith(".")]
    except PermissionError:
        return [], "permission"
    except OSError as exc:
        return [], str(exc)
    return sorted(entries, key=lambda p: p.name.lower()), None


def _shortcuts() -> list[tuple[str, Path]]:
    """Returns (i18n key suffix, path) pairs for folders that exist."""
    home = Path.home()
    candidates = [
        ("home", home),
        ("desktop", home / "Desktop"),
        ("pictures", home / "Pictures"),
        ("documents", home / "Documents"),
        ("volumes", Path("/Volumes")),
    ]
    return [(key, p) for key, p in candidates if p.is_dir()]


def _stop_server() -> None:
    """Fallback when nothing better was installed: interrupt the process like Ctrl+C. It does
    not work when the process was started with SIGINT ignored (a shell's `cmd &`), so
    `photocatalog serve` replaces it with the server's own `shutdown`."""
    signal.raise_signal(signal.SIGINT)


def normalize_host(value: str) -> str | None:
    """The host name of what `--allow-host` was given: `mac.ts.net`, `mac.ts.net:443` and
    `https://mac.ts.net/` are all `mac.ts.net` (the POST check compares the name only). None if it has none."""
    value = value.strip().lower()
    try:
        return urlparse(value if "//" in value else "//" + value).hostname or None
    except ValueError:
        return None


def create_app(db_path: Path, allowed_hosts: tuple[str, ...] = ()) -> Flask:
    """`allowed_hosts`: names a reverse proxy on this computer (`tailscale serve`) reaches the viewer as. With any,
    every request is treated as coming from another machine: the proxy connects from 127.0.0.1, so the address
    can no longer tell this computer's own browser from the proxy's clients, and the actions that act on this
    computer (open a file, the folder dialog, the Trash, stopping the viewer) are refused for all of them."""
    logging_setup.setup_logging()
    _FORMATS_CACHE.clear()
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path
    app.config["ALLOWED_HOSTS"] = frozenset(filter(None, (normalize_host(h) for h in allowed_hosts)))
    app.config["STOP_SERVER"] = _stop_server  # tests replace it: they must not interrupt pytest

    def get_conn() -> sqlite3.Connection:
        if "conn" not in g:
            g.conn = db.connect(app.config["DB_PATH"])
        return g.conn

    @app.teardown_appcontext
    def close_conn(_exc):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    def current_lang() -> str:
        """The user's choice (cookie), else the profile's, else what the browser asks for."""
        for lang in (request.cookies.get("lang"), config.UI_LANGUAGE):
            if lang in i18n.TRANSLATIONS:
                return lang
        return i18n.negotiate(request.headers.get("Accept-Language")) or i18n.DEFAULT_LANG

    @app.template_filter("size")
    def human_size(n) -> str:
        """A byte count a person can read: 215 MB, 1.4 GB (decimal units, like the disk's own)."""
        n = float(n or 0)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            # round first, then look at the unit: 999.6 KB is "1.0 MB", not "1000 KB"
            shown = round(n) if unit in ("B", "KB") or n >= 99.95 else round(n, 1)
            if shown < 1000 or unit == "TB":
                return f"{shown:.0f} {unit}" if unit in ("B", "KB") or shown >= 100 else f"{shown:.1f} {unit}"
            n /= 1000
        return ""

    @app.template_filter("basename")
    def basename(path: str) -> str:
        """The file name of a stored path, whichever separator the catalog's OS used."""
        return str(path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]

    @app.context_processor
    def inject_i18n():
        lang = current_lang()
        return {"t": lambda key, **kw: i18n.translate(lang, key, **kw), "current_lang": lang,
                "set_up": firstrun.is_done()}

    @app.before_request
    def behind_a_proxy():
        if app.config["ALLOWED_HOSTS"]:
            request.remote_addr = "proxied"  # not a loopback address: see create_app (set on the request: it is read once)

    @app.before_request
    def reject_cross_origin_posts():
        # Browsers attach Origin to cross-site POSTs; without this, any web page the
        # user visits could start/stop scans on this local server.
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if origin and urlparse(origin).netloc != request.host:
                abort(403)
            # DNS rebinding: a page on evil.example whose name is later pointed at 127.0.0.1 is
            # "same origin" with itself, so Origin alone proves nothing. Our own pages are only ever
            # reached as localhost or 127.0.0.1, and since a POST can now move a file to the Trash,
            # nothing else is accepted.
            if (urlparse("//" + request.host).hostname or "").lower() not in _LOOPBACK_HOSTS | app.config["ALLOWED_HOSTS"]:
                abort(403)

    @app.route("/lang/<code>")
    def set_lang(code: str):
        resp = redirect(_safe_next(request.args.get("next")))
        if code in i18n.TRANSLATIONS:
            resp.set_cookie("lang", code, max_age=60 * 60 * 24 * 365)
        return resp

    @app.route("/")
    def index():
        conn = get_conn()

        where, params, filters = _parse_filters(request.args)
        page = max(1, request.args.get("page", 1, type=int))
        page_size = config.DEFAULT_PAGE_SIZE

        count_sql = f"SELECT COUNT(*) AS n FROM images WHERE {where}"
        total = conn.execute(count_sql, params).fetchone()["n"]

        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, total_pages)  # a link to a page that emptied (photos removed) lands on the last one

        offset = (page - 1) * page_size
        list_sql = (
            f"SELECT id, path FROM images WHERE {where} "
            f"ORDER BY {_order_by(filters['sort'])[0]} "
            "LIMIT ? OFFSET ?"
        )
        rows = conn.execute(list_sql, [*params, page_size, offset]).fetchall()

        # The filters without the page: what "all the results" means for the selection.
        filter_qs = urlencode([(k, v) for k, v in request.args.items(multi=True) if k != "page"])

        return render_template(
            "index.html",
            images=rows,
            filter_qs=filter_qs,
            total=total,
            page=page,
            total_pages=total_pages,
            filters=filters,
            tree=date_tree(conn, filters),
            filtered=any(v for k, v in filters.items() if k not in NOT_FILTERS),
            back_qs=request.query_string.decode(),
            all_selections=selections.names(conn),
            **_filter_options(conn),
        )

    @app.route("/bursts")
    def bursts_page():
        """The bursts found in the catalog (bursts.py), one block per burst with its shots side by
        side and what the EXIF says about each, to choose by hand. Nothing here picks a winner."""
        conn = get_conn()
        sort = "size" if request.args.get("sort") == "size" else "date"
        page = max(1, request.args.get("page", 1, type=int))
        per_page = BURSTS_PER_PAGE
        total = conn.execute(
            "SELECT COUNT(*) FROM (SELECT burst_id FROM images WHERE burst_id IS NOT NULL "
            "GROUP BY burst_id HAVING COUNT(*) > 1)"
        ).fetchone()[0]
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        order = "files DESC, first DESC, burst_id DESC" if sort == "size" else "first DESC, burst_id DESC"
        heads = conn.execute(
            "SELECT burst_id, COUNT(*) AS files, MIN(exif_datetime_original) AS first, "
            "MAX(exif_datetime_original) AS last, MIN(exif_camera_model) AS camera "
            f"FROM images WHERE burst_id IS NOT NULL GROUP BY burst_id HAVING COUNT(*) > 1 "
            f"ORDER BY {order} LIMIT ? OFFSET ?",
            (per_page, (page - 1) * per_page),
        ).fetchall()
        members: dict[int, list] = {}
        if heads:
            ids = [h["burst_id"] for h in heads]
            for row in conn.execute(
                "SELECT id, path, burst_id, exif_datetime_original, exif_json FROM images "
                f"WHERE burst_id IN ({','.join('?' * len(ids))}) ORDER BY exif_datetime_original, path",
                ids,
            ):
                members.setdefault(row["burst_id"], []).append(row)

        def day(text: str | None) -> str:
            return (text or "").replace(":", "-", 2)

        groups = []
        for head in heads:
            shots = []
            for shot in bursts.collapse_shots(members.get(head["burst_id"], [])):
                first = shot[0]
                try:
                    exif = json.loads(first["exif_json"]) if first["exif_json"] else {}
                except ValueError:
                    exif = {}
                shots.append({
                    "id": first["id"], "name": Path(first["path"]).name,
                    "kinds": "+".join(sorted({Path(r["path"]).suffix.lstrip(".").upper() for r in shot})),
                    **bursts.exposure_summary(exif),
                })
            first_t, last_t = day(head["first"]), day(head["last"])
            if first_t == last_t:
                when = first_t
            elif first_t[:10] == last_t[:10]:
                when = f"{first_t} – {last_t[11:]}"  # the same day: the end needs only the time
            else:
                when = f"{first_t} – {last_t}"
            groups.append({
                "id": head["burst_id"], "camera": head["camera"], "files": head["files"],
                "shots": shots, "when": when,
            })
        return render_template(
            "bursts.html", groups=groups, total=total, page=page, total_pages=total_pages, sort=sort,
        )

    @app.route("/folders")
    def folders():
        """The catalog as folders by time: years, then months, then days (a day opens the
        grid). The grid's filters still apply, so which folders exist and their counts follow
        them. Photos without a usable date sit in a "no date" folder at the top level."""
        conn = get_conn()
        lang = current_lang()

        def tr(key: str, **kw) -> str:
            return i18n.translate(lang, key, **kw)

        def count_label(n: int) -> str:
            return tr("folders.count_one" if n == 1 else "folders.count_many", n=n)

        # "nodate" is a grid filter; here the undated photos are a folder of their own.
        args = MultiDict((k, v) for k, v in request.args.items(multi=True) if k != "nodate")
        where, params, filters = _parse_filters(args)
        # The filters worth carrying in links: no empty ones, and tag_mode only matters with tags.
        base = {
            k: v
            for k, v in filters.items()
            if v not in ("", []) and k != "nodate" and not (k == "tag_mode" and not filters["tags"])
        }
        at = _folder_prefix(request.args.get("at", ""))
        child_len = {0: 4, 4: 7, 7: 10}[len(at)]

        parent_sql, parent_params = "", []
        if at:
            parent_sql = (
                f" AND REPLACE(SUBSTR({_DATE_EXPR}, 1, {len(at)}), '-', ':') = ?"
            )
            parent_params = [at.replace("-", ":")]
        rows = conn.execute(
            f"SELECT REPLACE(SUBSTR({_DATE_EXPR}, 1, {child_len}), ':', '-') AS bucket, "
            "COUNT(*) AS n, MIN(images.id) AS cover "
            f"FROM images WHERE {where} AND {_DATE_OK}{parent_sql} "
            "GROUP BY bucket ORDER BY bucket DESC",
            [*params, *parent_params],
        ).fetchall()

        entries = []
        for row in rows:
            bucket = row["bucket"]
            if child_len == 4:
                label = bucket
                href = url_for("folders", **{**base, "at": bucket})
            elif child_len == 7:
                label = _month_name(tr, int(bucket[5:7]))
                href = url_for("folders", **{**base, "at": bucket})
            else:
                label = tr(
                    "folders.day_label",
                    d=int(bucket[8:10]),
                    month=_month_name(tr, int(bucket[5:7]), capitalize=False),
                    y=bucket[:4],
                )
                href = url_for("index", **{**base, "from": bucket, "to": bucket})
            entries.append(
                {"label": label, "count": count_label(row["n"]), "cover": row["cover"], "href": href}
            )

        undated, total = None, sum(row["n"] for row in rows)
        if not at:
            row = conn.execute(
                "SELECT COUNT(*) AS n, MIN(images.id) AS cover "
                f"FROM images WHERE {where} AND NOT {_DATE_OK}",
                params,
            ).fetchone()
            if row["n"]:
                total += row["n"]
                undated = {
                    "label": tr("folders.undated"),
                    "count": count_label(row["n"]),
                    "cover": row["cover"],
                    "href": url_for("index", **{**base, "nodate": "1"}),
                }

        # How many photos in view are filed under a guessed date, with a way to list just those
        # (not offered when the list is already limited to them).
        guessed = None
        if not filters["inferred"]:
            n = conn.execute(
                f"SELECT COUNT(*) AS n FROM images WHERE {where} AND {_GUESSED}{parent_sql}",
                [*params, *parent_params],
            ).fetchone()["n"]
            if n:
                scope = {"from": at, "to": at} if at else {}
                guessed = {"n": n, "href": url_for("index", **{**base, **scope, "inferred": "1"})}

        crumbs = [(tr("folders.root"), url_for("folders", **base) if at else None)]
        if at:
            year = at[:4]
            if len(at) == 7:
                crumbs.append((year, url_for("folders", **{**base, "at": year})))
                crumbs.append((f"{_month_name(tr, int(at[5:7]))} {year}", None))
            else:
                crumbs.append((year, None))
        all_href = url_for("index", **({**base, "from": at, "to": at} if at else base))

        return render_template(
            "folders.html",
            folders=entries,
            undated=undated,
            guessed=guessed,
            crumbs=crumbs,
            at=at,
            all_href=all_href,
            total=total,
            filters=filters,
            tree=date_tree(conn, filters),
            **_filter_options(conn),
        )

    def date_tree(conn: sqlite3.Connection, filters_in_view: dict) -> dict:
        """The left panel: every year with its photo count; the open year shows its months and
        the open month its days. "Open" and "current" come from the from/to filters, so the tree
        is the grid's own state, not a second one. Counts follow every filter except the dates
        (like the calendar), so choosing a day does not empty the tree."""
        lang = current_lang()

        def tr(key: str, **kw) -> str:
            return i18n.translate(lang, key, **kw)

        args = MultiDict(
            (k, v) for k, v in request.args.items(multi=True) if k not in ("from", "to", "nodate", "page", "at")
        )
        where, params, filters = _parse_filters(args)
        base = {
            k: v
            for k, v in filters.items()
            if v not in ("", []) and k not in ("nodate", "from", "to") and not (k == "tag_mode" and not filters["tags"])
        }
        cur_from, cur_to = filters_in_view["from"], filters_in_view["to"]
        nodate_now = bool(filters_in_view["nodate"])

        def link(lo: str, hi: str) -> str:
            return url_for("index", **{**base, "from": lo, "to": hi})

        month_rows = conn.execute(
            f"SELECT REPLACE(SUBSTR({_DATE_EXPR}, 1, 7), ':', '-') AS m, COUNT(*) AS n "
            f"FROM images WHERE {where} AND {_DATE_OK} GROUP BY m HAVING LENGTH(m) = 7 ORDER BY m DESC",
            params,
        ).fetchall()
        open_year = cur_from[:4] if re.match(r"^\d{4}", cur_from) else ""
        open_month = cur_from[:7] if re.match(r"^\d{4}-\d{2}", cur_from) else ""

        years: dict[str, dict] = {}
        for row in month_rows:
            y, m = row["m"][:4], row["m"][5:7]
            year = years.setdefault(
                y,
                {
                    "label": y,
                    "count": 0,
                    "href": link(f"{y}-01-01", f"{y}-12-31"),
                    "current": cur_from == f"{y}-01-01" and cur_to == f"{y}-12-31",
                    "open": y == open_year,
                    "children": [],
                },
            )
            year["count"] += row["n"]
            last = calendar.monthrange(int(y), int(m))[1] if 1 <= int(m) <= 12 else 28
            year["children"].append(
                {
                    "label": _month_name(tr, int(m)),
                    "count": row["n"],
                    "href": link(f"{y}-{m}-01", f"{y}-{m}-{last:02d}"),
                    "current": cur_from == f"{y}-{m}-01" and cur_to == f"{y}-{m}-{last:02d}",
                    "open": row["m"] == open_month,
                    "children": [],
                }
            )
        if open_month:
            day_rows = conn.execute(
                f"SELECT REPLACE(SUBSTR({_DATE_EXPR}, 1, 10), ':', '-') AS d, COUNT(*) AS n "
                f"FROM images WHERE {where} AND {_DATE_OK} "
                f"AND REPLACE(SUBSTR({_DATE_EXPR}, 1, 7), ':', '-') = ? GROUP BY d ORDER BY d",
                [*params, open_month],
            ).fetchall()
            for year in years.values():
                for month in year["children"]:
                    if month["open"]:
                        month["children"] = [
                            {
                                "label": f"{int(r['d'][8:10])} {_month_name(tr, int(r['d'][5:7]), capitalize=False)}",
                                "count": r["n"],
                                "href": link(r["d"], r["d"]),
                                "current": cur_from == r["d"] and cur_to == r["d"],
                                "children": [],
                            }
                            for r in day_rows
                            if len(r["d"]) == 10
                        ]

        dated = sum(y["count"] for y in years.values())
        undated_n = conn.execute(
            f"SELECT COUNT(*) AS n FROM images WHERE {where} AND NOT {_DATE_OK}", params
        ).fetchone()["n"]
        return {
            "all": {
                "count": dated + undated_n,
                "href": url_for("index", **base),
                "current": not (cur_from or cur_to or nodate_now),
            },
            "years": list(years.values()),
            "undated": {
                "count": undated_n,
                "href": url_for("index", **{**base, "nodate": "1"}),
                "current": nodate_now,
            }
            if undated_n
            else None,
        }

    @app.route("/api/tags")
    def tag_suggestions():
        """Tags matching what the user typed, most used first (the filter panel's tag search).
        Counts are over the whole catalog, not the current filters: a suggestion must not
        disappear because another filter is on."""
        q = request.args.get("q", "").strip()[:80]
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = get_conn().execute(
            "SELECT t.name AS name, COUNT(*) AS n FROM tags t JOIN image_tags it ON it.tag_id = t.id "
            "WHERE t.name LIKE ? ESCAPE '\\' GROUP BY t.id ORDER BY n DESC, t.name LIMIT 24",
            (f"%{escaped}%",),
        ).fetchall()
        return jsonify([{"name": r["name"], "n": r["n"]} for r in rows])

    @app.route("/api/day-counts")
    def day_counts():
        """Photos per day (for the date pickers), under the same filters as the grid except the dates."""
        conn = get_conn()
        args = MultiDict((k, v) for k, v in request.args.items(multi=True) if k not in ("from", "to"))
        where, params, _filters = _parse_filters(args)
        rows = conn.execute(
            f"SELECT REPLACE(SUBSTR({_DATE_EXPR}, 1, 10), ':', '-') AS day, COUNT(*) AS n "
            f"FROM images WHERE {where} AND {_DATE_OK} "
            "GROUP BY day HAVING LENGTH(day) = 10",
            params,
        ).fetchall()
        return jsonify({row["day"]: row["n"] for row in rows})

    @app.route("/export.csv")
    def export_csv():
        where, params, export_filters = _parse_filters(request.args)
        db_path = app.config["DB_PATH"]
        # Tags come from a correlated subquery (one pass, no query per row), and only the
        # exported columns are read: exif_json alone averages tens of KB per image.
        list_sql = (
            "SELECT path, width, height, orientation, format, file_size, exif_camera_make, "
            "exif_camera_model, exif_lens_model, exif_datetime_original, date_inferred, date_source, exif_gps_lat, "
            "exif_gps_lon, dominant_color_name, dominant_color_hex, tags_status, "
            "added_at, exif_json, "
            "(SELECT GROUP_CONCAT(name, '; ') FROM (SELECT t.name AS name FROM tags t "
            " JOIN image_tags it ON it.tag_id = t.id WHERE it.image_id = images.id "
            " ORDER BY t.name)) AS tag_list "
            f"FROM images WHERE {where} "
            f"ORDER BY {_order_by(export_filters['sort'])[0]}"
        )

        def generate():
            # Streamed so a big catalog isn't built in memory; it gets its own connection
            # because the request-scoped one is closed before the body is consumed.
            conn = db.connect(db_path)
            try:
                buffer = io.StringIO()
                writer = csv.writer(buffer)

                def drain() -> bytes:
                    data = buffer.getvalue().encode("utf-8")
                    buffer.seek(0)
                    buffer.truncate(0)
                    return data

                writer.writerow(EXPORT_COLUMNS)
                yield b"\xef\xbb\xbf" + drain()  # UTF-8 BOM so Excel detects the encoding
                for row in conn.execute(list_sql, params):
                    writer.writerow(
                        _csv_safe(cell)
                        for cell in [
                            Path(row["path"]).name,
                            row["path"],
                            row["width"],
                            row["height"],
                            row["orientation"],
                            row["format"],
                            row["file_size"],
                            row["exif_camera_make"],
                            row["exif_camera_model"],
                            row["exif_lens_model"],
                            row["exif_datetime_original"],
                            row["date_inferred"],
                            row["date_source"],
                            row["exif_gps_lat"],
                            row["exif_gps_lon"],
                            row["dominant_color_name"],
                            row["dominant_color_hex"],
                            row["tag_list"] or "",
                            row["tags_status"],
                            row["added_at"],
                            row["exif_json"] or "",
                        ]
                    )
                    if buffer.tell() > 64 * 1024:
                        yield drain()
                yield drain()
            finally:
                conn.close()

        return Response(
            generate(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=photocatalog-export.csv"},
        )

    @app.route("/image/<int:image_id>")
    def image_detail(image_id: int):
        conn = get_conn()
        row = db.get_image(conn, image_id)
        if row is None:
            abort(404)
        tags = db.get_tags_for_image(conn, image_id)
        exif = json.loads(row["exif_json"]) if row["exif_json"] else {}
        palette = json.loads(row["palette_json"]) if row["palette_json"] else []

        # Previous / next photo: the grid's own order under the filters the grid had (`back`), or,
        # when the photo was opened from a saved selection (`back=selection=<id>`), the selection's.
        back_qs = request.args.get("back", "")
        back_args = MultiDict(parse_qsl(back_qs))
        in_selection = None
        order: list[int] = []
        if re.fullmatch(r"[0-9]{1,18}", back_args.get("selection", "")):
            candidate = selections.get(conn, int(back_args["selection"]))
            order = selections.member_ids(conn, candidate["id"]) if candidate else []
            in_selection = candidate if image_id in order else None
        where, params, back_filters = _parse_filters(back_args)
        if in_selection is not None:
            index = order.index(image_id)
            pos = {
                "place": index, "total": len(order),
                "prev": order[index - 1] if index else None,
                "next": order[index + 1] if index + 1 < len(order) else None,
            }
        else:
            pos = _grid_position(conn, where, params, image_id, back_filters["sort"])

        def grid_page(place: int | None) -> int | None:
            return None if place is None else place // config.DEFAULT_PAGE_SIZE + 1

        def back_for(place: int | None) -> str:
            """The grid's query with `page` set to the page that holds the photo at `place`, so
            that "back to the grid" lands where the person is after stepping through photos."""
            page = grid_page(place)
            if page is None or in_selection is not None:
                return back_qs
            kept = [(k, v) for k, v in parse_qsl(back_qs) if k != "page"]
            return urlencode(kept + ([("page", page)] if page > 1 else []))

        place = pos["place"]
        nav = {
            "place": None if place is None else place + 1,
            "total": pos["total"],
            "prev": pos["prev"],
            "next": pos["next"],
            "prev_back": back_for(None if place is None else place - 1),
            "next_back": back_for(None if place is None else place + 1),
        }
        return render_template(
            "detail.html",
            nav=nav,
            image=row,
            filename=Path(row["path"]).name,  # a Windows path has backslashes
            tags=tags,
            exif=exif,
            palette=palette,
            back_qs=back_for(place),
            back_url=url_for("selection_page", sid=in_selection["id"]) if in_selection is not None else None,
            in_selections=selections.memberships(conn, image_id),
            all_selections=selections.names(conn),
            selection_context=in_selection,
            files_allowed=config.FILES_ALLOW_CHANGES,
            can_rewrite=filemods.can_rewrite(Path(row["path"])),
            edited=request.args.get("edited") == "1",
        )

    # ---- saved selections ("an edit"): selections.py ----

    def _selection_error_texts(err: selections.SelectionError) -> tuple[str, str]:
        """What went wrong and what to do, in the person's language (a disk's name goes into the text)."""
        lang = current_lang()
        code = err.code if err.code in SELECTION_ERROR_CODES else "bad_request"
        name = err.detail or ""
        return (i18n.translate(lang, f"coll.err.{code}", name=name),
                i18n.translate(lang, f"coll.err.{code}.action", name=name))

    def _selection_error(err: selections.SelectionError, status: int = 400):
        what, action = _selection_error_texts(err)
        return _result("error", what, status=status, action=action, detail=err.detail)

    def _with_params(url: str, **params) -> str:
        parts = urlparse(url)
        query = [(k, v) for k, v in parse_qsl(parts.query) if k not in params]
        return parts._replace(query=urlencode(query + list(params.items()))).geturl()

    @app.context_processor
    def selection_flash():
        """The line "Added 3 photos to «X»" a page shows after photos were added (sel_added, sel_id)."""
        def flash():
            undone = request.args.get("sel_undone", "")
            if undone.isdigit() and len(undone) <= 18:  # after "Undo" in the notice below
                chosen = selections.get(get_conn(), int(undone))
                return {"kind": "undone", "name": chosen["name"], "id": chosen["id"]} if chosen else None
            added = request.args.get("sel_added", "")
            ident = request.args.get("sel_id", "")
            if not (added.isdigit() and ident.isdigit()) or len(added) > 9 or len(ident) > 18:
                return None
            chosen = selections.get(get_conn(), int(ident))
            if chosen is None:
                return None
            already = request.args.get("sel_already", "")
            # "Undo" is offered only while the step that added them is still the latest one
            action = request.args.get("sel_action", "")
            latest = selections.next_undo(get_conn(), chosen["id"])
            can_undo = action.isdigit() and len(action) <= 18 and latest is not None and latest["id"] == int(action)
            back = [(k, v) for k, v in request.args.items(multi=True) if not k.startswith("sel_")]
            return {
                "kind": "added", "added": int(added), "already": int(already) if already.isdigit() and len(already) <= 9 else 0,
                "name": chosen["name"], "id": chosen["id"],
                "action": int(action) if can_undo else None,
                "return_to": request.path + ("?" + urlencode(back) if back else ""),
            }
        return {"selection_flash": flash}

    @app.route("/selections")
    def selections_page():
        return render_template("selections.html", items=selections.list_all(get_conn()))

    @app.route("/selections/new", methods=["POST"])
    def selection_new():
        try:
            sid = selections.create(get_conn(), request.form.get("name", ""), request.form.get("note", ""))
        except selections.SelectionError as err:
            return _selection_error(err)
        return redirect(url_for("selection_page", sid=sid), 303)

    def _selection_or_404(sid: int):
        chosen = selections.get(get_conn(), sid)
        if chosen is None:
            abort(404)
        return chosen

    @app.route("/selections/<int:sid>")
    def selection_page(sid: int):
        chosen = _selection_or_404(sid)
        conn = get_conn()
        steps = selections.history(conn, sid)
        for step in steps:
            step["label"] = _history_label(step)
            step["when"] = _local_time(step["created_at"])
        undo_step, redo_step = selections.next_undo(conn, sid), selections.next_redo(conn, sid)
        lang = current_lang()
        sort_menu = [(o, i18n.translate(lang, _sort_label_key(o))) for o in selections.SORT_OPTIONS]
        sorted_arg = request.args.get("sorted", "")
        sorted_note = ""  # what the notice after "Sort" says
        if sorted_arg == "same":
            sorted_note = i18n.translate(lang, "coll.sorted_same")
        elif sorted_arg in selections.SORT_OPTIONS:
            sorted_note = i18n.translate(lang, "coll.sorted_done", how=i18n.translate(lang, _sort_label_key(sorted_arg)))
        return render_template(
            "selection.html", sel=chosen, rows=selections.members(conn, sid),
            sort_menu=sort_menu, sorted_note=sorted_note,
            local=request.remote_addr in _LOOPBACK_ADDRS, history=steps,
            undo=undo_step, undo_label=_history_label(undo_step) if undo_step else "",
            redo=redo_step, redo_label=_history_label(redo_step) if redo_step else "",
        )

    def _local_time(stamp: str) -> str:
        """A step's time as the person's own clock shows it (the viewer runs on their computer): stored in UTC."""
        try:
            return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return stamp[:16].replace("T", " ")

    def _sort_label_key(option: str) -> str:
        """The grid's wording for the orders it has, the selection's own for the one it adds."""
        return f"sort.{option}" if option in SORT_OPTIONS else f"coll.sort.{option}"

    def _history_label(step: dict) -> str:
        """What a step did, in the person's language ("Added 3 photos", "Took out IMG_0012.jpg")."""
        lang, n, name = current_lang(), step["n"], step["detail"]
        if step["kind"] == "sort":
            return i18n.translate(lang, "coll.hist.sort", how=i18n.translate(lang, _sort_label_key(name)))
        if step["kind"] == "add":
            return i18n.translate(lang, "coll.hist.add_one") if n == 1 else i18n.translate(lang, "coll.hist.add", n=n)
        if step["kind"] == "remove":
            if name:
                return i18n.translate(lang, "coll.hist.remove_one", name=name)
            return i18n.translate(lang, "coll.hist.remove_one_unnamed") if n == 1 else i18n.translate(lang, "coll.hist.remove", n=n)
        return i18n.translate(lang, "coll.hist.move", name=name) if name else i18n.translate(lang, "coll.hist.move_unnamed")

    def _history_step(sid: int, which: str):
        _selection_or_404(sid)
        expect = request.form.get("expect", "")
        expect_id = int(expect) if re.fullmatch(r"[0-9]{1,18}", expect) else None
        wants_json = request.accept_mimetypes.best == "application/json"
        try:
            step = (selections.undo if which == "undo" else selections.redo)(get_conn(), sid, expect_id)
        except selections.SelectionError as err:
            if wants_json:  # the page shows the state the server has, and says why nothing was done
                lang = current_lang()
                code = err.code if err.code in SELECTION_ERROR_CODES else "bad_request"
                message = f"{i18n.translate(lang, f'coll.err.{code}')} {i18n.translate(lang, f'coll.err.{code}.action')}"
                return jsonify({"error": err.code, "message": message}), 409
            return _selection_error(err, 404 if err.code == "not_found" else 400)
        if wants_json:
            return jsonify({"ok": True, "which": which, "label": _history_label(step), "focus": step["focus"]})
        go = url_for("selection_page", sid=sid) + (f"#photo-{step['focus']}" if step["focus"] else "")
        if request.form.get("return"):  # from the notice after "Add" on the grid or a photo's page
            go = _safe_next(request.form["return"], go)
            if which == "undo":
                go = _with_params(go, sel_undone=sid)
        return redirect(go, 303)

    @app.route("/selections/<int:sid>/undo", methods=["POST"])
    def selection_undo(sid: int):
        return _history_step(sid, "undo")

    @app.route("/selections/<int:sid>/redo", methods=["POST"])
    def selection_redo(sid: int):
        return _history_step(sid, "redo")

    @app.route("/selections/<int:sid>/update", methods=["POST"])
    def selection_update(sid: int):
        _selection_or_404(sid)
        try:
            selections.update(get_conn(), sid, request.form.get("name", ""), request.form.get("note", ""))
        except selections.SelectionError as err:
            return _selection_error(err)
        return redirect(url_for("selection_page", sid=sid), 303)

    @app.route("/selections/<int:sid>/delete", methods=["GET", "POST"])
    def selection_delete(sid: int):
        chosen = _selection_or_404(sid)
        if request.method == "GET":
            return render_template("selection_delete.html", sel=chosen)
        selections.delete(get_conn(), sid)
        return redirect(url_for("selections_page"), 303)

    @app.route("/selections/add", methods=["POST"])
    def selection_add():
        """Add the photos ticked in the grid (or all its results) or one photo to a selection, an
        existing one or a new one. Nothing is lost by it (take them out again), so no review page."""
        conn = get_conn()
        rows, _all = _selected_rows(conn)
        if not rows:
            return _selection_error(selections.SelectionError("empty_selection"))
        target = request.form.get("selection", "new")
        try:
            ids = [r["id"] for r in rows]
            if target in ("", "new"):
                sid, added, already = selections.create_with(conn, request.form.get("new_name", ""), ids)
            elif re.fullmatch(r"[0-9]{1,18}", target):
                sid = int(target)
                added, already = selections.add(conn, sid, ids)
            else:
                raise selections.SelectionError("bad_request")
        except selections.SelectionError as err:
            return _selection_error(err, 404 if err.code == "not_found" else 400)
        go = _safe_next(request.form.get("return", ""), url_for("selection_page", sid=sid))
        step = selections.next_undo(conn, sid) if added else None
        extra = {"sel_action": step["id"]} if step else {}
        return redirect(_with_params(go, sel_added=added, sel_already=already, sel_id=sid, **extra), 303)

    @app.route("/selections/<int:sid>/remove", methods=["POST"])
    def selection_remove(sid: int):
        _selection_or_404(sid)
        ids = [int(n) for n in re.findall(r"\d+", request.form.get("ids", "")) if len(n) <= 18]
        conn = get_conn()
        order = selections.member_ids(conn, sid)
        gone = selections.remove(conn, sid, ids)
        if request.accept_mimetypes.best == "application/json":  # the page takes the photo out on the spot
            # counted after the removal, not worked out from `order`: a request that came in between
            # (another tab) is then in the number too, and the page can tell it is out of step
            return jsonify({"removed": gone, "remaining": len(selections.member_ids(conn, sid))})
        # Without the script the page reloads: open it on the photo that took the place of the first
        # one removed (or the one before it, at the end), not at the top, so the place is not lost.
        taken = set(ids)
        left = [i for i in order if i not in taken]
        first = next((n for n, i in enumerate(order) if i in taken), None)
        keep = None
        if first is not None and left:
            after = [i for i in order[first:] if i not in taken]
            keep = after[0] if after else left[-1]
        url = url_for("selection_page", sid=sid)
        return redirect(f"{url}#photo-{keep}" if keep else url, 303)

    @app.route("/selections/<int:sid>/move", methods=["POST"])
    def selection_move(sid: int):
        _selection_or_404(sid)
        image_id = request.form.get("image", "")
        if re.fullmatch(r"[0-9]{1,18}", image_id):
            selections.move(get_conn(), sid, int(image_id), -1 if request.form.get("dir") == "up" else 1)
        return redirect(url_for("selection_page", sid=sid) + f"#photo-{image_id}" if image_id.isdigit() else url_for("selection_page", sid=sid), 303)

    @app.route("/selections/<int:sid>/sort", methods=["POST"])
    def selection_sort(sid: int):
        _selection_or_404(sid)
        by = request.form.get("by", "")
        try:
            changed = selections.sort_order(get_conn(), sid, by)
        except selections.SelectionError as err:
            return _selection_error(err, 404 if err.code == "not_found" else 400)
        return redirect(url_for("selection_page", sid=sid, sorted=by if changed else "same"), 303)

    @app.route("/selections/<int:sid>/export.csv")
    def selection_csv(sid: int):
        chosen = _selection_or_404(sid)
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["position", "filename", "path", "date", "camera", "tags"])
        for row in selections.members(get_conn(), sid):
            writer.writerow([_csv_safe(v) for v in (
                row["position"], Path(row["path"]).name, row["path"],
                (row["exif_datetime_original"] or "").replace(":", "-", 2), row["exif_camera_model"] or "",
                row["tag_list"] or "",
            )])
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", chosen["name"]).strip("_") or "selection"
        return Response(
            out.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{name}.csv"'},
        )

    @app.route("/selections/<int:sid>/copy", methods=["POST"])
    def selection_copy(sid: int):
        """Copy the selection's originals into a folder (they are only read). It writes files on
        this machine, so only its own browser may ask, like the actions on a photo's file."""
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        chosen = _selection_or_404(sid)
        wants_json = request.accept_mimetypes.best == "application/json"  # the export dialog
        try:
            report = selections.copy_files(get_conn(), sid, request.form.get("dest", ""))
        except selections.SelectionError as err:
            if wants_json:
                what, action = _selection_error_texts(err)
                return jsonify({"ok": False, "notices": [
                    {"kind": "error", "what": what, "action": action, "detail": err.detail if err.code == "dest_failed" else None},
                ]}), 404 if err.code == "not_found" else 400
            return _selection_error(err)
        notices = _copy_notices(report)
        if wants_json:
            return jsonify({"ok": True, "notices": notices})
        return render_template("selection_copied.html", sel=chosen, notices=notices)

    @app.route("/choose-folder", methods=["POST"])
    def choose_folder():
        """Show the operating system's folder dialog on this machine and answer with the folder chosen.
        It waits for the person, and only the browser on this machine may ask (the dialog opens on this
        screen). `start` is where to open it: the folder in the page's box, or the one that holds it."""
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        lang = current_lang()
        try:
            chosen = folderpicker.choose_folder(i18n.translate(lang, "coll.pick_prompt"), _picker_start(request.form.get("start", "")))
        except folderpicker.PickerBusy:
            return jsonify({"ok": False, "busy": True, "notices": [{
                "kind": "warning", "what": i18n.translate(lang, "coll.pick_busy"),
                "action": i18n.translate(lang, "coll.pick_busy_action"), "detail": None,
            }]}), 409
        except folderpicker.PickerUnavailable:
            return jsonify({"ok": False, "unavailable": True})  # the page keeps the box the path is typed in
        if chosen is None:
            return jsonify({"ok": False, "cancelled": True})
        return jsonify({"ok": True, "path": chosen})

    @app.route("/choose-folder/cancel", methods=["POST"])
    def cancel_choose_folder():
        """Close the folder dialog that is open on this machine (the page's window was told to close and the
        dialog may be somewhere the keyboard does not reach)."""
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        return jsonify({"ok": True, "closed": folderpicker.cancel()})

    def _picker_start(text: str) -> str:
        """The folder to open the dialog in: the one typed if it exists, else the one that would hold it."""
        text = text.strip()
        if not text or len(text) > 4096:
            return ""
        path = Path(text).expanduser()
        if not path.is_absolute():
            return ""
        for candidate in (path, path.parent):
            try:
                if candidate.is_dir():
                    return str(candidate)
            except OSError:
                return ""
        return ""

    def _copy_notices(report: selections.CopyReport) -> list[dict]:
        """What a copy did, as the notices the report page and the export dialog both show."""
        lang = current_lang()

        def notice(kind, what, action=None, detail=None):
            return {"kind": kind, "what": what, "action": action, "detail": detail}

        found = [notice("info", i18n.translate(lang, "coll.copy_summary", n=len(report.copied), dest=report.dest))]
        if report.existing:
            found.append(notice("warning", i18n.translate(lang, "coll.copy_existing", n=len(report.existing)),
                                i18n.translate(lang, "coll.copy_existing_action")))
        if report.missing:
            found.append(notice("warning", i18n.translate(lang, "coll.copy_missing", n=len(report.missing)),
                                i18n.translate(lang, "coll.copy_missing_action"), "\n".join(str(p) for p in report.missing)))
        if report.failed:
            found.append(notice("error", i18n.translate(lang, "coll.copy_failed", n=len(report.failed)),
                                i18n.translate(lang, "coll.copy_failed_action"), "\n".join(f"{p}: {e}" for p, e in report.failed)))
        return found

    # ---- removing and editing a photo (INV-2 as amended: see photoedit.py) ----

    def _scan_running() -> bool:
        return jobs.get_status().get("status") == "running"

    def _error_texts(err: FileChangeError) -> dict:
        lang = current_lang()
        code = err.code if err.code in FILE_ERROR_CODES else "bad_request"
        return {
            "what": i18n.translate(lang, f"files.err.{code}"),
            "action": i18n.translate(lang, f"files.err.{code}.action"),
            "detail": err.detail or None,
        }

    def _result(kind: str, what: str, status: int = 200, row=None, action=None, detail=None):
        return (
            render_template(
                "files_result.html",
                kind=kind, what=what, action=action, detail=detail, image=row,
                back_qs=request.values.get("back", ""),
            ),
            status,
        )

    def _file_error(err: FileChangeError, row=None, status: int = 400):
        return _result("error", status=status, row=row, **_error_texts(err))

    def _photo_for_action(image_id: int):
        # These change files on the machine running the server: only its own browser may ask.
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        row = db.get_image(get_conn(), image_id)
        if row is None:
            abort(404)
        return row

    @app.route("/image/<int:image_id>/remove", methods=["GET", "POST"])
    def remove_photo(image_id: int):
        row = _photo_for_action(image_id)
        conn = get_conn()
        exists = Path(row["path"]).exists()
        if request.method == "GET":
            return render_template(
                "remove.html", image=row, filename=Path(row["path"]).name, exists=exists,
                files_allowed=config.FILES_ALLOW_CHANGES, back_qs=request.args.get("back", ""),
            )
        mode = request.form.get("mode")
        lang = current_lang()
        if mode == "catalog":
            if _scan_running():
                return _file_error(FileChangeError("scan_running"), row, 409)
            photoedit.remove_from_catalog(conn, row)
            return _result("info", i18n.translate(lang, "files.removed_catalog"))
        if mode == "file":
            if _scan_running():
                return _file_error(FileChangeError("scan_running"), row, 409)
            try:
                photoedit.delete_photo(conn, row)
            except FileChangeError as err:
                return _file_error(err, row, 403 if err.code == "disabled" else 500)
            return _result("info", i18n.translate(lang, "files.removed_file"))
        return _file_error(FileChangeError("bad_request"), row)

    def _selected_rows(conn) -> tuple[list, bool]:
        """The photos a selection names: the ids ticked on the page, or (`scope=all`) every
        result of the grid's filters, which is worked out again here so the page cannot lie about
        it. Returns (rows with id, path, file_hash; whether it is "all the results")."""
        if request.values.get("scope") == "all":
            args = MultiDict(
                (k, v) for k, v in parse_qsl(request.values.get("filter_qs", "")) if k != "page"
            )
            where, params, shown = _parse_filters(args)
            return conn.execute(
                f"SELECT id, path, file_hash FROM images WHERE {where} ORDER BY {_order_by(shown['sort'])[0]}", params
            ).fetchall(), True
        ids = list(dict.fromkeys(
            n for n in (int(d) for d in re.findall(r"\d+", request.values.get("ids", ""))) if n <= 2**63 - 1
        ))  # SQLite integers stop at 2**63-1: anything bigger is no id (and would raise)
        rows = []
        for start in range(0, len(ids), 500):  # SQLite's limit on `?` parameters
            chunk = ids[start:start + 500]
            rows += conn.execute(
                f"SELECT id, path, file_hash FROM images WHERE id IN ({','.join('?' * len(chunk))})", chunk
            ).fetchall()
        place = {image_id: i for i, image_id in enumerate(ids)}
        return sorted(rows, key=lambda r: place[r["id"]]), False  # the order the ticks came in

    @app.route("/remove-selected", methods=["GET", "POST"])
    def remove_selected():
        """Remove the photos selected in the grid from the catalog (never their files: INV-2 stays
        one photo at a time). GET is the review page, POST does it, after a backup (INV-3)."""
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        conn = get_conn()
        rows, scope_all = _selected_rows(conn)
        n = len(rows)
        if not n:
            return _file_error(FileChangeError("empty_selection"))
        needs_check = n > BULK_CONFIRM_ABOVE
        if request.method == "GET":
            filter_qs = request.values.get("filter_qs", "")
            active = _parse_filters(MultiDict(parse_qsl(filter_qs)))[2]
            return render_template(
                "remove_many.html", n=n, sample=[r["id"] for r in rows[:12]], scope_all=scope_all,
                unfiltered=scope_all and not any(v for k, v in active.items() if k not in NOT_FILTERS),
                needs_check=needs_check, ids=request.values.get("ids", ""), filter_qs=filter_qs,
                back_qs=request.values.get("back", ""),
            )
        if _scan_running():
            return _file_error(FileChangeError("scan_running"), status=409)
        if request.form.get("expected", type=int) != n:  # the catalog changed after the page was shown
            return _file_error(FileChangeError("selection_changed"), status=409)
        if needs_check and request.form.get("understood") != "1":
            return _file_error(FileChangeError("confirm_needed"))
        backup = None
        if n > 1:
            try:
                backup = db.backup_catalog(conn, Path(app.config["DB_PATH"]), "pre-remove")
            except (OSError, sqlite3.Error) as exc:
                return _file_error(FileChangeError("backup_failed", str(exc)), status=500)
            db.prune_backups(Path(app.config["DB_PATH"]), "pre-remove", config.REMOVE_BACKUPS_KEPT, keep_also=backup)
        photoedit.remove_many_from_catalog(conn, rows)
        lang = current_lang()
        return _result(
            "info", i18n.translate(lang, "files.removed_many", n=n),
            detail=i18n.translate(lang, "files.removed_many.backup", name=backup.name) if backup else None,
        )

    @app.route("/image/<int:image_id>/edit", methods=["GET", "POST"])
    def edit_photo(image_id: int):
        row = _photo_for_action(image_id)
        conn = get_conn()
        back_qs = request.values.get("back", "")
        if not config.FILES_ALLOW_CHANGES:
            return _file_error(FileChangeError("disabled"), row, 403)
        if not filemods.can_rewrite(Path(row["path"])):
            return _file_error(FileChangeError("unsupported_format", Path(row["path"]).suffix), row)

        current = row["exif_datetime_original"] or ""
        values = {
            "date": current.replace(":", "-", 2) if re.match(r"^\d{4}:\d{2}:\d{2} ", current) else "",
            "tags": ", ".join(db.get_tags_for_image(conn, image_id)),
        }

        def form_page(err: FileChangeError | None = None, status: int = 200):
            return (
                render_template(
                    "edit.html", image=row, filename=Path(row["path"]).name, values=values,
                    error=_error_texts(err) if err else None, back_qs=back_qs,
                ),
                status,
            )

        if request.method == "GET":
            return form_page()
        if "tags" not in request.form or "date" not in request.form:
            return _file_error(FileChangeError("bad_request"), row)
        values = {"date": request.form["date"], "tags": request.form["tags"]}
        if request.form.get("action") == "back":  # ("back" is the grid's query string)
            return form_page()
        if _scan_running():
            return _file_error(FileChangeError("scan_running"), row, 409)
        try:
            plan = photoedit.plan_edit(conn, row, values["date"], values["tags"])
        except FileChangeError as err:
            return form_page(err, 400)
        if request.form.get("confirm") != "1":
            added = [t for t in plan.tags_new or [] if t not in plan.tags_old]
            removed = [t for t in plan.tags_old if plan.tags_new is not None and t not in plan.tags_new]
            return render_template(
                "edit_confirm.html", image=row, filename=Path(row["path"]).name, values=values, plan=plan,
                added=added, removed=removed, back_qs=back_qs,
            )
        try:
            photoedit.apply_edit(conn, row, plan)
        except FileChangeError as err:
            return _file_error(err, row, 500)
        return redirect(url_for("image_detail", image_id=image_id, edited=1, back=back_qs), 303)

    @app.route("/thumb/<int:image_id>.jpg")
    def thumb(image_id: int):
        conn = get_conn()
        row = db.get_image(conn, image_id)
        if row is None:
            abort(404)
        path = thumbnails.thumbnail_path(row["file_hash"])
        if not path.exists():
            abort(404)
        return send_file(path, mimetype="image/jpeg")

    @app.route("/scan")
    def scan_page():
        conn = get_conn()
        raw_path = request.args.get("path", "").strip()
        last = jobs.last_job()
        if not raw_path and last:
            raw_path = last[0]  # come back to the folder of the last scan, not to the home folder
        browse_path = Path(raw_path).expanduser() if raw_path else Path.home()
        if not browse_path.is_dir():
            browse_path = Path.home()

        # The model picker: what Ollama has pulled, the model of the last scan (or the one asked
        # for in the link) selected, else the default. None = Ollama did not answer.
        models = providers.ollama_models() if config.PROVIDER_KIND == "ollama" else None
        wanted = request.args.get("model", "").strip() or (last[1] if last else "") or jobs.default_model(models)
        if models:
            models = providers.by_speed(models)  # fastest known model first

        entries, list_error = _list_subdirs(browse_path)

        return render_template(
            "scan.html",
            status=jobs.get_status(),
            browse_path=browse_path,
            parent=browse_path.parent if browse_path != browse_path.parent else None,
            entries=entries,
            list_error=list_error,
            shortcuts=_shortcuts(),
            default_model=wanted,
            models=models,
            ollama_url=config.OLLAMA_URL,
            provider_is_ollama=config.PROVIDER_KIND == "ollama",
            error=request.args.get("error"),
            model_stats=db.model_speed_stats(conn),
            tag_by_default=firstrun.tagging_by_default(),
            set_up=firstrun.is_done(),
        )

    @app.route("/scan/start", methods=["POST"])
    def scan_start():
        folder_str = request.form.get("folder", "").strip()
        model = request.form.get("model", "").strip() or jobs.default_model()
        folder = Path(folder_str).expanduser()
        wants_json = request.accept_mimetypes.best == "application/json"  # the Activity panel

        def refuse(code: str, status: int):
            if wants_json:
                return jsonify(started=False, error=code), status
            return redirect(url_for("scan_page", path=folder_str, error=code))

        if not folder.is_dir():
            return refuse("notfound", 400)
        # the scan page's box (a hidden 0 first); the Activity panel sends nothing: what was chosen in the setup
        tag = (request.form.getlist("tag") or ["1" if firstrun.tagging_by_default() else "0"])[-1] != "0"
        try:
            started = jobs.start_scan(app.config["DB_PATH"], folder, model, tag=tag)
        except jobs.NeedsTerminal:
            return refuse("remote", 400)
        if not started:
            return refuse("busy", 409)

        if wants_json:
            return jsonify(started=True, error=None)
        return redirect(url_for("scan_page", path=folder_str))

    # ---- the first run (FR-10) ------------------------------------------------------------------------

    def _setup_facts(url: str | None = None) -> dict:
        ram = firstrun.ram_gb()
        rec = firstrun.recommend(ram)
        saved = firstrun.state()
        url = url or saved["ollama_url"] or config.OLLAMA_URL
        found = firstrun.detect(url)
        return {"ram": ram, "rec": rec, "saved": saved, "found": found, "url": url,
                "pulled": rec.model in found["models"] if rec.model else False}

    @app.route("/setup")
    def setup_page():
        return render_template("setup.html", **_setup_facts(), local=request.remote_addr in _LOOPBACK_ADDRS,
                               remote_ready=config.PROVIDER_KIND == "openai",
                               pull=firstrun.pull_status(), error=request.args.get("error"))

    @app.route("/setup/check", methods=["POST"])
    def setup_check():
        """Ask the Ollama at an address whether it answers and what it has. Looks at that address only, and
        from this computer only: behind a proxy anyone could make it contact any address and read the answer."""
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        url = request.form.get("url", "").strip()
        if url and not firstrun.valid_ollama_url(url):
            return jsonify(ok=False, error="url"), 400
        facts = _setup_facts(url or None)
        return jsonify(ok=True, reachable=facts["found"]["reachable"], models=facts["found"]["models"],
                       pulled=facts["pulled"], model=facts["rec"].model)

    @app.route("/setup/pull", methods=["POST"])
    def setup_pull():
        """Download one of the known models into the Ollama the person chose. It acts on that server and
        takes gigabytes, so only this machine's own browser may start it."""
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        model = request.form.get("model", "").strip()
        url = request.form.get("url", "").strip() or None
        if url and not firstrun.valid_ollama_url(url):
            return jsonify(started=False, error="url"), 400
        try:
            started = firstrun.start_pull(model, url)
        except ValueError:
            return jsonify(started=False, error="model"), 400
        if not started:
            return jsonify(started=False, error="busy"), 409
        return jsonify(started=True)

    @app.route("/setup/pull/status")
    def setup_pull_status():
        return jsonify(firstrun.pull_status())

    @app.route("/setup/finish", methods=["POST"])
    def setup_finish():
        if request.remote_addr not in _LOOPBACK_ADDRS:  # it decides where every later scan sends the photos
            abort(403)
        mode = request.form.get("mode", "")
        url = request.form.get("url", "").strip()
        if mode == "remote":  # consent to a remote service is given in a terminal until the browser has that screen
            return redirect(url_for("setup_page", error="remote"))
        if mode not in firstrun.MODES:
            return redirect(url_for("setup_page", error="mode"))
        try:
            firstrun.save(mode, url)
        except ValueError:
            return redirect(url_for("setup_page", error="url"))
        firstrun.refresh_url()  # this running viewer uses the choice now, not after a restart
        return redirect(url_for("scan_page"))

    # ---- looking after the catalog (FR-17; the logic is in maintenance.py) ----

    def _maintenance_page(error: MaintenanceErrorBox | None = None, status: int = 200, check: bool = False):
        conn = get_conn()
        db_path = Path(app.config["DB_PATH"])
        backups = maintenance.list_backups(db_path)
        args = request.args
        done = None
        if args.get("compacted") == "1":
            done = {"kind": "compact", "before": args.get("before", type=int, default=0),
                    "after": args.get("after", type=int, default=0), "slimmed": args.get("slimmed", type=int, default=0),
                    "backup": args.get("backup", "") if maintenance.is_backup_name(db_path, args.get("backup", "")) else ""}
        elif args.get("deleted", type=int) is not None:
            done = {"kind": "deleted", "n": args.get("deleted", type=int), "freed": args.get("freed", type=int, default=0)}
        return render_template(
            "maintenance.html",
            info=maintenance.catalog_info(conn, db_path), stats=db.stats(conn), backups=backups,
            backups_total=sum(b.size for b in backups), plan=maintenance.plan_compact(conn, db_path) if check else None,
            done=done, error=error, local=request.remote_addr in _LOOPBACK_ADDRS, scan_running=_scan_running(),
            keep=KEEP_NEWEST_BACKUPS,
        ), status

    def _maintenance_error(err: maintenance.MaintenanceError, status: int = 400):
        lang = current_lang()
        code = err.code if err.code in maintenance.ERROR_CODES else "compact_failed"
        return _maintenance_page(MaintenanceErrorBox(
            what=i18n.translate(lang, f"maint.err.{code}"), action=i18n.translate(lang, f"maint.err.{code}.action"),
            detail=err.detail or None), status)

    @app.route("/maintenance")
    def maintenance_page():
        # The check reads every stored EXIF block (a second or more on a big catalog): only this computer's
        # own browser may ask for it, not whoever reaches the viewer through a proxy.
        check = request.args.get("check") == "compact" and request.remote_addr in _LOOPBACK_ADDRS
        return _maintenance_page(check=check)

    @app.route("/maintenance/compact", methods=["POST"])
    def maintenance_compact():
        """Drop the unused stored EXIF and shrink the file, after a safety copy. It rewrites the whole catalog,
        so only this computer's own browser may ask and not while a scan is writing to it."""
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        with jobs.hold_catalog() as held:  # no browser scan may start while the catalog is rewritten
            if not held:
                code = "scan_running" if _scan_running() else "catalog_busy"
                return _maintenance_error(maintenance.MaintenanceError(code), 409)
            try:
                result = maintenance.compact(get_conn(), Path(app.config["DB_PATH"]))
            except maintenance.MaintenanceError as err:
                status = {"disk_full": 507, "catalog_busy": 409}.get(err.code, 500)
                return _maintenance_error(err, status)
        return redirect(url_for("maintenance_page", compacted=1, before=result.before, after=result.after,
                                slimmed=result.slimmed, backup=result.backup))

    @app.route("/maintenance/backups/delete", methods=["GET", "POST"])
    def maintenance_delete_backups():
        """Delete safety copies for good. GET is the review page (the copies named, or all but the newest
        `keep`), POST does it. Only this computer's own browser may ask: a copy is a whole catalog."""
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        db_path = Path(app.config["DB_PATH"])
        backups = maintenance.list_backups(db_path)
        if "keep" in request.values:
            names = maintenance.all_but_newest(backups, request.values.get("keep", type=int, default=KEEP_NEWEST_BACKUPS))
        else:
            names = request.values.getlist("names")
        chosen = [b for b in backups if b.name in set(names)]
        if request.method == "GET":
            if not chosen:
                return _maintenance_error(maintenance.MaintenanceError("nothing_selected"))
            return render_template(
                "backups_delete.html", chosen=chosen, total=sum(b.size for b in chosen),
                includes_newest=bool(backups) and backups[0] in chosen, all_of_them=len(chosen) == len(backups),
            )
        if request.form.get("expected", type=int) != len(chosen):  # the folder changed after the page was shown
            return _maintenance_error(maintenance.MaintenanceError("not_a_backup"), 409)
        try:
            deleted = maintenance.delete_backups(db_path, [b.name for b in chosen])
        except maintenance.MaintenanceError as err:
            return _maintenance_error(err, 500 if err.code == "delete_failed" else 400)
        return redirect(url_for("maintenance_page", deleted=len(deleted), freed=sum(b.size for b in deleted)))

    @app.route("/scan/status")
    def scan_status():
        return jsonify(jobs.get_status())

    @app.route("/scan/stop", methods=["POST"])
    def scan_stop():
        stopped = jobs.request_stop()
        if request.accept_mimetypes.best == "application/json":
            return jsonify(stopped=stopped)
        return redirect(url_for("scan_page", path=request.form.get("folder", "")))

    @app.route("/quit", methods=["POST"])
    def quit_viewer():
        """Stop the viewer (the only other way is to kill the process). Like /open, it acts on
        the machine running the server, so only that machine may ask; the Origin check above
        keeps a web page from asking on the user's behalf. A running scan is stopped: photos
        already saved stay, the one being tagged stays pending."""
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        scan_was_running = jobs.request_stop()
        logger.info("viewer stop requested (scan running: %s)", scan_was_running)
        threading.Timer(0.5, app.config["STOP_SERVER"]).start()
        if request.accept_mimetypes.best == "application/json":
            return jsonify(stopped=True, app="photocatalog", scan_stopped=scan_was_running)
        return render_template("stopped.html", scan_stopped=scan_was_running)

    @app.route("/ping")
    def ping():
        """Who answers here: lets `photocatalog` tell its own running viewer from another program on the port."""
        return jsonify(app="photocatalog")

    @app.route("/open/<int:image_id>", methods=["POST"])
    def open_original(image_id: int):
        # This launches apps on the machine running the server, so only that machine's
        # own browser may ask (matters if someone runs `serve --host 0.0.0.0`).
        if request.remote_addr not in _LOOPBACK_ADDRS:
            abort(403)
        conn = get_conn()
        row = db.get_image(conn, image_id)
        if row is None:
            abort(404)
        path = Path(row["path"])
        if not path.exists():
            abort(404)
        reveal = request.args.get("reveal") == "1"
        try:
            _open_with_system(path, reveal)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("could not open %s (reveal=%s): %s", path, reveal, exc)
            return jsonify(error=str(exc)), 500
        return "", 204

    return app
