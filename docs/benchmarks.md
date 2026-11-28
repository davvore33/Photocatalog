# Benchmarks

Measured 2026-11-27 with `scripts/bench_catalog.py`. macOS, Python 3.14, local SSD, **warm cache** (each scenario is run once before timing), Flask test client, so network and browser rendering are not included. Median of 5 runs (3 on the real catalog); "max" is the slowest run.

## Viewer

| scenario | synthetic 100,000 photos (ms, median / max) | real catalog 48,708 photos (ms, median / max) |
|---|---:|---:|
| open connection (per request) | 0.2 / 0.4 | 0.2 / 0.2 |
| grid, first page | 6.5 / 8.4 | 11.9 / 13.1 |
| grid, deep page (50%) | 7.5 / 7.7 | 12.1 / 12.1 |
| grid, one common tag | **112.7** / 116.6 | 45.8 / 51.3 |
| grid, common AND mid tag | 45.0 / 45.7 | 24.2 / 24.5 |
| grid, one rare tag | 4.7 / 11.0 | 10.4 / 10.5 |
| grid, three tags OR | 97.9 / 106.7 | 45.9 / 49.7 |
| grid, tag text search | 52.0 / 52.4 | **131.9** / 136.5 |
| grid, camera | 25.6 / 25.9 | 26.4 / 26.5 |
| grid, colour + portrait | 17.4 / 18.3 | 10.4 / 10.7 |
| grid, one year | 80.8 / 148.6 | 64.3 / 65.3 |
| grid, no date | 59.4 / 59.6 | 44.6 / 49.3 |
| folders, top level | **147.3** / 148.7 | 94.6 / 96.5 |
| folders, a year | 98.9 / 99.4 | 65.2 / 65.3 |
| folders, a month | 95.7 / 102.1 | 65.3 / 65.3 |
| day counts, unfiltered | 91.9 / 98.0 | 53.3 / 56.6 |
| day counts, common tag | 97.7 / 140.8 | 32.2 / 32.2 |
| photo detail | 0.6 / 0.8 | 0.5 / 0.5 |
| CSV export, one year | 140.0 / 147.1 (8.8 MB) | 34.2 (1.0 MB) |
| CSV export, first 50 MB of everything | 522.8 / 523.7 | 494.1 |

Synthetic catalog: 279 MB, 967,518 tag links, 4,000 tags. Real catalog: 208 MB, 552,237 tag links, 8,696 tags.

## Incremental scan, nothing changed (100,000 empty files on local SSD)

| step | ms |
|---|---:|
| list the files (`iter_image_files`) | 582 |
| whole `scan_stage_a` rescan (walk + resolve + stat + one DB lookup per file) | 2,599 |

## What this says

- **Nothing is close to a problem at 100k** on this machine: the slowest page is 147 ms. The synthetic data tracks the real catalog (day-counts: 53 ms at 48.7k real, 92 ms at 100k synthetic, roughly linear), so the numbers are credible as a first estimate.
- **Cost scales with rows, not with the page.** The slowest scenarios are the ones that touch every row: a common tag, a year, `/folders`, `/api/day-counts`. They grow roughly linearly; at several hundred thousand photos they would become noticeable. That is beyond the 100k target.
- **HTML size scales with the tag vocabulary, not with the photos.** A grid page of 60 thumbnails is 240 KB (4,000 tags) to **558 KB** (the real catalog's 8,696 tags), because the filter bar lists every tag on every page. Harmless on localhost; worth knowing before any remote use or a much larger vocabulary.
- The scan numbers are for a local disk.

## What this does not say

- **Cold cache** (first page after starting the viewer, or a catalog bigger than RAM).
- **NAS or network volumes:** the no-change rescan is dominated by one `stat` per file, and per-file latency over SMB is orders of magnitude higher than here. This is the number that matters for the author's use and it is not measured.
- Real EXIF sizes vary: CSV size per photo here is ~1.6 KB (synthetic) and ~1.4 KB (real, after `compact`).
- Windows and Linux (waiting for CI).
- The synthetic photos have no files behind them: thumbnails and file-open are not covered.

## Proposed thresholds (Q-6)

Warm cache, 100,000 photos, local disk: grid, filters, `/folders`, `/api/day-counts` under **500 ms** (today ≤ 150 ms, so a 3× margin for slower machines); no-change rescan under **10 s per 100k files** on a local disk. A network-volume threshold needs a measurement on the real NAS first.
