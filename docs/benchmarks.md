# Benchmarks

Measured 2026-12-29 (with sorting indexes, selections and bursts; the earlier measurements, 2026-11-27 and 2026-11-29, are summarised below) with `scripts/bench_catalog.py`. macOS, Python 3.14, local SSD, **warm cache** (each scenario is run once before timing), Flask test client, so network and browser rendering are not included. Median and slowest run of 5. The real catalog was timed on a copy. **The machine was not idle** (other builds and system indexing): single figures moved by up to 3× between runs, so read them as orders of magnitude, not as a regression test.

## Viewer

| scenario | synthetic 100,000 photos (ms, median / max) | real catalog 50,097 photos (ms, median / max) |
|---|---:|---:|
| open connection (per request) | 0.4 / 0.6 | 0.2 / 0.4 |
| grid, first page | 143.5 / 147.0 | 83.6 / 86.2 |
| grid, deep page (50%) | 147.0 / 152.3 | 88.3 / 91.8 |
| grid, one common tag | 281.1 / 298.2 | 92.4 / 93.0 |
| grid, common AND mid tag | 92.3 / 92.6 | 29.2 / 30.6 |
| grid, one rare tag | 2.1 / 2.2 | 2.7 / 2.8 |
| grid, three tags OR | 248.9 / 259.9 | 99.8 / 143.3 |
| grid, tag text search | 115.4 / 121.5 | 268.0 / 273.8 |
| grid, camera | 83.6 / 87.9 | 78.0 / 81.6 |
| grid, colour + portrait | 29.8 / 30.3 | 2.7 / 2.9 |
| grid, one year | 273.4 / 286.3 | 182.8 / 187.8 |
| grid, no date | 198.5 / 217.3 | 117.9 / 123.2 |
| folders, top level | 284.5 / 285.9 | 174.4 / 191.9 |
| folders, a year | 229.4 / 232.0 | 141.5 / 142.9 |
| folders, a month | 232.6 / 238.7 | 147.6 / 156.4 |
| day counts, unfiltered | 96.9 / 99.8 | 55.1 / 67.7 |
| day counts, common tag | 102.2 / 106.0 | 43.0 / 55.4 |
| photo detail | 6.9 / 7.1 | 7.2 / 9.3 |
| CSV export, one year | 139.0 / 139.2 | 40.3 / 41.1 |
| CSV export, first 50 MB of everything | 584.9 / 592.8 | 528.1 / 538.8 |

Synthetic catalog: 298 MB, 967,518 tag links, 4,000 tags. Real catalog: 226 MB, 568,915 tag links, 8,792 tags.

## Incremental scan, nothing changed (100,000 empty files on local SSD)

| step | ms |
|---|---:|
| list the files (`iter_image_files`) | 1,300–1,500 |
| whole `scan_stage_a` rescan (walk + resolve + stat + one DB lookup per file) | 4,000–8,000 (2,599 on 2026-11-29) |

## What this says

- **Nothing breaks the threshold at 100k** on this machine: the slowest page is about 285 ms (`/folders`), under the 500 ms proposed below. The synthetic data tracks the real catalog (day-counts: 55 ms at 50k real, 97 ms at 100k synthetic, roughly linear), so the numbers are credible as a first estimate.
- **The date tree costs about 125 ms per page at 100k** (about 60 ms on the real catalog; measured 2026-11-29, when the first grid page went from 12 to 74 ms). It sits on every grid and `/folders` page and runs a month-bucket query over every row (the date expression has no index). Before it (2026-11-27) the first grid page took 6.5 ms and `/folders` 147 ms at 100k; now 132 ms and 265 ms. Not worth a cache yet. If the catalog grows well past 100k, or a page feels slow, cache the tree per filter set, keyed by a catalog-change marker, or index a stored date column.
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

Warm cache, 100,000 photos, local disk: grid, filters, `/folders`, `/api/day-counts` under **500 ms** (today ≤ 285 ms; a loaded machine can eat that margin); no-change rescan under **10 s per 100k files** on a local disk. A network-volume threshold needs a measurement on the real NAS first.
