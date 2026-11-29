# Benchmarks

Measured 2026-11-29 (after the Library layout: date tree, filter panel; the first measurement, 2026-11-27, is summarised below) with `scripts/bench_catalog.py`. macOS, Python 3.14, local SSD, **warm cache** (each scenario is run once before timing), Flask test client, so network and browser rendering are not included. Median of 5 runs (3 on the real catalog); "max" is the slowest run.

## Viewer

| scenario | synthetic 100,000 photos (ms, median / max) | real catalog 48,940 photos (ms, median / max) |
|---|---:|---:|
| open connection (per request) | 0.2 / 0.4 | 0.1 / 0.2 |
| grid, first page | 132.3 / 133.6 | 73.7 / 73.9 |
| grid, deep page (50%) | 133.3 / 137.5 | 74.2 / 74.7 |
| grid, one common tag | 272.7 / 274.7 | 84.2 / 84.3 |
| grid, common AND mid tag | 84.8 / 85.3 | 28.2 / 28.4 |
| grid, one rare tag | 1.7 / 1.8 | 2.2 / 2.3 |
| grid, three tags OR | 236.1 / 238.0 | 87.2 / 92.5 |
| grid, tag text search | 118.2 / 146.6 | 259.9 / 271.5 |
| grid, camera | 80.5 / 81.0 | 67.2 / 67.8 |
| grid, colour + portrait | 30.0 / 30.3 | 2.1 / 2.2 |
| grid, one year | 253.1 / 253.5 | 158.0 / 158.1 |
| grid, no date | 187.4 / 189.1 | 104.9 / 105.2 |
| folders, top level | 264.7 / 280.9 | 161.8 / 193.4 |
| folders, a year | 215.9 / 216.8 | 127.5 / 128.3 |
| folders, a month | 219.6 / 238.6 | 134.0 / 135.3 |
| day counts, unfiltered | 93.6 / 93.9 | 50.1 / 50.3 |
| day counts, common tag | 97.3 / 97.7 | 29.9 / 30.0 |
| photo detail | 0.7 / 0.8 | 0.5 / 0.6 |
| CSV export, one year | 130.3 / 130.5 | 31.6 / 31.6 |
| CSV export, first 50 MB of everything | 525.7 / 526.2 | 470.3 / 470.3 |

Synthetic catalog: 279 MB, 967,518 tag links, 4,000 tags. Real catalog: 210 MB, 555,064 tag links, 8,699 tags.

## Incremental scan, nothing changed (100,000 empty files on local SSD)

| step | ms |
|---|---:|
| list the files (`iter_image_files`) | 582 |
| whole `scan_stage_a` rescan (walk + resolve + stat + one DB lookup per file) | 2,599 |

## What this says

- **Nothing breaks the threshold at 100k** on this machine: the slowest page is 265 ms (`/folders`), under the 500 ms proposed below. The synthetic data tracks the real catalog (day-counts: 50 ms at 48.9k real, 94 ms at 100k synthetic, roughly linear), so the numbers are credible as a first estimate.
- **The date tree costs about 125 ms per page at 100k** (about 60 ms on the real catalog, where the first grid page went from 12 to 74 ms). It sits on every grid and `/folders` page and runs a month-bucket query over every row (the date expression has no index). Before it (2026-11-27) the first grid page took 6.5 ms and `/folders` 147 ms at 100k; now 132 ms and 265 ms. Not worth a cache yet. If the catalog grows well past 100k, or a page feels slow, cache the tree per filter set, keyed by a catalog-change marker, or index a stored date column.
- **Cost scales with rows, not with the page.** The slowest scenarios are the ones that touch every row: a common tag, a year, `/folders`, `/api/day-counts`. They grow roughly linearly; at several hundred thousand photos they would become noticeable. That is beyond the 100k target.
- **HTML size no longer depends on the tag vocabulary.** The filter bar used to list every tag on every page (240 KB with 4,000 tags, 558 KB with the real catalog's 8,699); tags are now fetched on demand and a grid page is about 29 KB.
- The scan numbers are for a local disk.

## What this does not say

- **Cold cache** (first page after starting the viewer, or a catalog bigger than RAM).
- **NAS or network volumes:** the no-change rescan is dominated by one `stat` per file, and per-file latency over SMB is orders of magnitude higher than here. This is the number that matters for the author's use and it is not measured.
- Real EXIF sizes vary: CSV size per photo here is ~1.6 KB (synthetic) and ~1.4 KB (real, after `compact`).
- Windows and Linux (waiting for CI).
- The synthetic photos have no files behind them: thumbnails and file-open are not covered.

## Proposed thresholds (Q-6)

Warm cache, 100,000 photos, local disk: grid, filters, `/folders`, `/api/day-counts` under **500 ms** (today ≤ 265 ms, so about a 2× margin for slower machines); no-change rescan under **10 s per 100k files** on a local disk. A network-volume threshold needs a measurement on the real NAS first.
