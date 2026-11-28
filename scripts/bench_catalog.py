#!/usr/bin/env python
"""Synthetic catalog + timings for the viewer's heavy pages and for an incremental scan (NFR-1).

    python scripts/bench_catalog.py                       # 100k photos, 5 repetitions
    python scripts/bench_catalog.py --photos 10000 --reps 3
    python scripts/bench_catalog.py --scan-files 100000   # also time a no-change rescan of real files
    python scripts/bench_catalog.py --db ~/.photocatalog/catalog.db   # time an existing catalog, nothing generated

Everything is written under a temporary directory (logs and thumbnails included); nothing touches
~/.photocatalog unless you point --db at it, and then it is only read the way the viewer reads it.
The data is random but shaped like a real library: photos come in events (a day each), a Zipf
tag vocabulary, a handful of cameras, ~2 KB of EXIF per photo, ~12% without a date.
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import statistics
import string
import sys
import tempfile
import time
from datetime import datetime, timedelta
from itertools import accumulate
from pathlib import Path

from photocatalog import config, db

CAMERAS = [
    ("SONY", "ILCE-6400", 0.30), ("Canon", "Canon EOS M50", 0.25), ("SONY", "ILCE-7M3", 0.15),
    ("NIKON CORPORATION", "NIKON D750", 0.10), ("FUJIFILM", "X-T4", 0.08), ("Apple", "iPhone 13", 0.07),
    ("Canon", "Canon EOS 5D Mark IV", 0.03), (None, None, 0.02),
]
COLORS = ["red", "orange", "yellow", "green", "teal", "blue", "purple", "pink", "brown", "gray", "black", "white"]
COMMON_TAGS = ["people", "outdoor", "street", "portrait", "building", "tree", "sky", "city", "car", "night"]
TAG_VOCABULARY = 4000
FIRST_DAY = datetime(2008, 1, 1)
LAST_DAY = datetime(2026, 11, 1)
UNDATED_SHARE = 0.12
EVENT_SIZE = 60  # photos per event, on average


def _words(rng: random.Random, count: int) -> list[str]:
    seen = set(COMMON_TAGS)
    out = list(COMMON_TAGS)
    while len(out) < count:
        word = "".join(rng.choice(string.ascii_lowercase) for _ in range(rng.randint(4, 10)))
        if word not in seen:
            seen.add(word)
            out.append(word)
    return out


def build_catalog(db_path: Path, photos: int, seed: int = 1) -> dict:
    """Fill a new catalog with `photos` rows; returns the tag/camera names the scenarios need."""
    rng = random.Random(seed)
    vocabulary = _words(rng, TAG_VOCABULARY)
    cumulative = list(accumulate(1 / (rank + 1) for rank in range(TAG_VOCABULARY)))  # Zipf: a few tags on most photos
    camera_pool = rng.choices(CAMERAS, weights=[c[2] for c in CAMERAS], k=photos)

    events = max(1, photos // EVENT_SIZE)
    span_days = (LAST_DAY - FIRST_DAY).days
    event_days = sorted(FIRST_DAY + timedelta(days=rng.randrange(span_days)) for _ in range(events))
    now = datetime(2026, 11, 27).isoformat()

    conn = db.connect(db_path)
    conn.execute("PRAGMA synchronous = OFF")
    conn.executemany("INSERT INTO tags (id, name) VALUES (?, ?)", list(enumerate(vocabulary, 1)))
    image_cols = (
        "path, file_hash, file_size, mtime, width, height, format, orientation, added_at, updated_at, "
        "exif_json, exif_datetime_original, exif_camera_make, exif_camera_model, exif_lens_model, "
        "exif_gps_lat, exif_gps_lon, date_inferred, date_source, dominant_color_hex, dominant_color_name, "
        "palette_json, tags_status, vision_model, vision_raw_response"
    )
    marks = ", ".join("?" for _ in image_cols.split(","))
    image_rows: list[tuple] = []
    link_rows: list[tuple[int, int]] = []

    def flush() -> None:
        conn.executemany(f"INSERT INTO images ({image_cols}) VALUES ({marks})", image_rows)
        conn.executemany("INSERT INTO image_tags (image_id, tag_id) VALUES (?, ?)", link_rows)
        image_rows.clear()
        link_rows.clear()

    for i in range(photos):
        day = event_days[min(i * events // photos, events - 1)]
        taken = day + timedelta(seconds=rng.randrange(86400))
        undated = rng.random() < UNDATED_SHARE
        make, model, _ = camera_pool[i]
        folder = f"Cameras/{model or 'unknown'}" if undated else f"{day:%Y}/{day:%Y-%m}-{i * events // photos:05d}"
        stamp = None if undated else f"{taken:%Y:%m:%d %H:%M:%S}"
        guess = f"{day:%Y:%m:%d}" if undated and rng.random() < 0.5 else None
        width, height = rng.choice([(6000, 4000), (4000, 6000), (6000, 6000), (4032, 3024)])
        orientation = "square" if width == height else "landscape" if width > height else "portrait"
        exif = {
            "0th": {"Make": make, "Model": model, "Software": "ILCE-6400 v2.00"},
            "Exif": {f"Tag{j}": [rng.randint(0, 9999), rng.randint(1, 100)] for j in range(60)},
            "GPS": {},
        }
        color = rng.choice(COLORS)
        image_rows.append((
            f"/Volumes/Photos/{folder}/IMG_{i:06d}.JPG", f"{i:064x}", rng.randint(3_000_000, 30_000_000),
            1.5e9 + i, width, height, "JPEG", orientation, now, now,
            json.dumps(exif), stamp, make, model, "FE 24-70mm F2.8 GM" if make == "SONY" else None,
            rng.uniform(35, 48) if rng.random() < 0.1 else None, rng.uniform(5, 14) if rng.random() < 0.1 else None,
            guess, "sequence" if guess else None, "#%06x" % rng.randrange(1 << 24), color,
            json.dumps([{"hex": "#%06x" % rng.randrange(1 << 24), "fraction": 0.2} for _ in range(5)]),
            "done", "qwen3-vl:8b-instruct", json.dumps({"tags": ["x"] * 10}),
        ))
        chosen = set()
        for tag_index in rng.choices(range(TAG_VOCABULARY), cum_weights=cumulative, k=rng.randint(6, 14) + 3):
            chosen.add(tag_index + 1)
            if len(chosen) == 10:
                break
        link_rows.extend((i + 1, tag_id) for tag_id in chosen)
        if len(image_rows) >= 10_000:
            flush()
    flush()
    conn.commit()
    conn.execute("ANALYZE")
    conn.close()
    cameras = [c[1] for c in CAMERAS if c[1]]
    return {"common": vocabulary[0], "mid": vocabulary[200], "rare": vocabulary[3500], "camera": cameras[0]}


def scenarios(photos: int, names: dict) -> list[tuple[str, str]]:
    return [
        ("grid, first page", "/"),
        ("grid, deep page (50%)", f"/?page={max(1, photos // config.DEFAULT_PAGE_SIZE // 2)}"),
        ("grid, one common tag", f"/?tags={names['common']}"),
        ("grid, common AND mid tag", f"/?tags={names['common']}&tags={names['mid']}"),
        ("grid, one rare tag", f"/?tags={names['rare']}"),
        ("grid, three tags OR", f"/?tag_mode=or&tags={names['common']}&tags={names['mid']}&tags={names['rare']}"),
        ("grid, tag text search", "/?q=ca"),
        ("grid, camera", f"/?camera={names['camera']}"),
        ("grid, colour + portrait", "/?color=blue&orientation=portrait"),
        ("grid, one year", "/?from=2020-01-01&to=2020-12-31"),
        ("grid, no date", "/?nodate=1"),
        ("folders, top level", "/folders"),
        ("folders, a year", "/folders?at=2020"),
        ("folders, a month", "/folders?at=2020-06"),
        ("day counts, unfiltered", "/api/day-counts"),
        ("day counts, common tag", f"/api/day-counts?tags={names['common']}"),
        ("photo detail", f"/image/{photos // 2}"),
    ]


def _summarize(name: str, samples: list[float], status: int, size: int) -> dict:
    return {
        "name": name, "status": status, "bytes": size, "reps": len(samples),
        "median_ms": statistics.median(samples) * 1000, "max_ms": max(samples) * 1000,
    }


def bench_viewer(db_path: Path, photos: int, names: dict, reps: int) -> list[dict]:
    from photocatalog.viewer.app import create_app

    client = create_app(db_path).test_client()
    results = []

    samples = []
    for _ in range(reps):
        started = time.perf_counter()
        db.connect(db_path).close()  # every request opens a connection, which runs the schema script
        samples.append(time.perf_counter() - started)
    results.append(_summarize("open connection (per request)", samples, 0, 0))

    for name, url in scenarios(photos, names):
        client.get(url)  # warm the OS cache and SQLite's page cache: this is the steady state a user sees
        samples, response = [], None
        for _ in range(reps):
            started = time.perf_counter()
            response = client.get(url)
            body = response.get_data()
            samples.append(time.perf_counter() - started)
        results.append(_summarize(name, samples, response.status_code, len(body)))

    for name, url, limit in [
        ("CSV export, one year (whole)", "/export.csv?from=2020-01-01&to=2020-12-31", None),
        ("CSV export, everything (first 50 MB)", "/export.csv", 50_000_000),
    ]:
        samples, total, status = [], 0, 0
        for _ in range(max(1, reps // 2)):
            started = time.perf_counter()
            response = client.get(url, buffered=False)
            status, total = response.status_code, 0
            for chunk in response.response:
                total += len(chunk)
                if limit and total >= limit:
                    break
            response.close()
            samples.append(time.perf_counter() - started)
        results.append(_summarize(name, samples, status, total))
    return results


def bench_scan(photos: int, workdir: Path, reps: int) -> list[dict]:
    """A rescan where nothing changed: the walk plus one stat and one DB lookup per file."""
    from photocatalog import scanner

    root = (workdir / "library").resolve()
    for i in range(photos):
        folder = root / f"{i // EVENT_SIZE:05d}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"IMG_{i:06d}.jpg").touch()
    conn = db.connect(workdir / "scan.db")
    rows = []
    for path in root.rglob("*.jpg"):
        st = path.stat()
        rows.append((str(path), f"{len(rows):064x}", st.st_size, st.st_mtime, "x", "x", "done"))
    conn.executemany(
        "INSERT INTO images (path, file_hash, file_size, mtime, added_at, updated_at, tags_status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)", rows,
    )
    conn.commit()

    results = []
    samples = []
    for _ in range(reps):
        started = time.perf_counter()
        count = sum(1 for _ in scanner.iter_image_files(root))
        samples.append(time.perf_counter() - started)
    results.append(_summarize(f"scan: list {count} files", samples, 0, count))

    samples = []
    for _ in range(max(1, reps // 2)):
        summary = scanner.ScanSummary()
        started = time.perf_counter()
        scanner.scan_stage_a(conn, root, summary)
        samples.append(time.perf_counter() - started)
        if summary.unchanged != photos:
            print(f"warning: expected {photos} unchanged, got {summary}", file=sys.stderr)
    results.append(_summarize(f"scan: no-change rescan of {photos} files", samples, 0, photos))
    conn.close()
    return results


def print_table(title: str, results: list[dict]) -> None:
    print(f"\n### {title}\n")
    print("| scenario | status | median ms | max ms | bytes |")
    print("|---|---|---:|---:|---:|")
    for r in results:
        flag = " **FAILED**" if r["status"] not in (0, 200) else ""  # a fast error page is not a fast page
        print(f"| {r['name']}{flag} | {r['status'] or ''} | {r['median_ms']:.1f} | {r['max_ms']:.1f} | {r['bytes'] or ''} |")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--photos", type=int, default=100_000)
    parser.add_argument("--reps", type=int, default=5)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--db", type=Path, help="time this existing catalog instead of generating one")
    parser.add_argument("--scan-files", type=int, default=0, metavar="N", help="also time a no-change rescan of N real (empty) files")
    parser.add_argument("--workdir", type=Path, help="parent of the temporary directory the script creates (default: the system one)")
    parser.add_argument("--keep", action="store_true", help="keep the generated files")
    parser.add_argument("--json", type=Path, help="also write the results here")
    args = parser.parse_args()

    # always a fresh directory of our own, so the cleanup below can never delete anything of the user's
    if args.workdir:
        args.workdir.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="photocatalog-bench-", dir=args.workdir))
    config.LOG_DIR = workdir / "logs"  # create_app() sets up file logging: keep it out of ~/.photocatalog
    config.LOG_FILE = config.LOG_DIR / "photocatalog.log"
    config.THUMBNAILS_DIR = workdir / "thumbnails"

    report: dict = {"photos": args.photos, "reps": args.reps, "python": sys.version.split()[0], "platform": sys.platform}
    try:
        if args.db:
            db_path = args.db.expanduser()
            with db.open_db(db_path) as conn:
                photos = conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
                names = {  # the most/median/least used tags and the most common camera, from the real data
                    "common": conn.execute("SELECT name FROM tags t JOIN image_tags it ON it.tag_id = t.id GROUP BY t.id ORDER BY COUNT(*) DESC LIMIT 1").fetchone()[0],
                    "mid": conn.execute("SELECT name FROM tags t JOIN image_tags it ON it.tag_id = t.id GROUP BY t.id ORDER BY COUNT(*) DESC LIMIT 1 OFFSET 100").fetchone()[0],
                    "rare": conn.execute("SELECT name FROM tags t JOIN image_tags it ON it.tag_id = t.id GROUP BY t.id ORDER BY COUNT(*) ASC LIMIT 1").fetchone()[0],
                    "camera": conn.execute("SELECT exif_camera_model FROM images WHERE exif_camera_model IS NOT NULL GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT 1").fetchone()[0],
                }
        else:
            db_path = workdir / "catalog.db"
            photos = args.photos
            started = time.perf_counter()
            names = build_catalog(db_path, photos, args.seed)
            print(f"generated {photos} photos in {time.perf_counter() - started:.0f}s", file=sys.stderr)

        with db.open_db(db_path) as conn:
            counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("images", "tags", "image_tags")}
        report.update(catalog=counts, catalog_mb=round(db_path.stat().st_size / 1e6), tags_used=names)
        print(f"catalog: {counts}, {report['catalog_mb']} MB, python {report['python']} on {sys.platform}")

        report["viewer"] = bench_viewer(db_path, photos, names, args.reps)
        print_table(f"Viewer at {photos} photos (warm cache, {args.reps} reps)", report["viewer"])
        if args.scan_files:
            report["scan"] = bench_scan(args.scan_files, workdir, args.reps)
            print_table(f"Incremental scan, {args.scan_files} files", report["scan"])
    finally:
        if args.json:
            args.json.write_text(json.dumps(report, indent=2))
        if args.keep:
            print(f"kept {workdir}", file=sys.stderr)
        else:
            shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
