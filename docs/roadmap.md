# Photocatalog — Roadmap to v1.0

Derived from [requirements.md](requirements.md) (v0.2+). Phases are ordered by **dependency**, not by value: each one makes the next one cheap or possible. Sizes are rough and unvalidated: **S** ≈ ≤ 1 day, **M** ≈ 2–4 days, **L** ≈ 1–2 weeks.

Rules that hold in every phase:
- The author's real catalog (~48k photos) is the migration test. **Back it up before any phase that touches schema or data location** (phases 1 and 3).
- Every behavior change ships with tests (1,153 on 2026-12-29; the suite never touches `~/.photocatalog`).
- New UI strings go to both languages; user-facing changes update README.md and README.it.md; `CLAUDE.md` is updated when the architecture changes.

## Done outside the phases

Added at the author's request, all merged: sorting of the grid, file format filter and previous/next (FR-11, FR-13); burst detection, with its page and filters (FR-35); saved selections with history and export to a folder (FR-36).

## Critical path

```
CI on 3 OS ─┐
benchmark   ├─> schema versioning ─> config + data dir ─> provider interface ─> remote provider ─> cost/time estimate ─> first-run setup
100k catalog┘                                                                        │
                                                                                     └─> keyring · consent · concurrency
```

Phase 2b (UX/UI review) sits between 2 and 3 because Phase 3 adds the first screens a new user sees; it does not depend on the rest of Phase 2, so it can start while FR-22 and FR-24 are finished.

Off the critical path (can run in parallel any time): INV-5, LICENSE, selection (FR-28), open-with (FR-27).

---

## Phase 0 — Guardrails (before changing anything)

Goal: know what is true today on all three OSes and at 100k photos, so later phases cannot regress silently.

| Item | Reqs | Size | Notes |
|---|---|---|---|
| CI matrix macOS / Windows / Linux | NFR-2 | M | Expect failures the first time: paths, Unicode, `open`/`xdg-open`, file locking on Windows. Fixing them is part of this phase. |
| Path robustness tests | NFR-8 | M | Drive letters, UNC, NFD/NFC names with accents, case-insensitive volumes; verify the "move without hashing" rule does not misfire. |
| Synthetic 100k catalog + benchmark script | NFR-1, Q-6 | M | Grid, filters, `/folders`, `/api/day-counts`, CSV export, incremental scan with no changes. Produces the thresholds Q-6 asks for. |
| Loopback-only enforcement | INV-5 | S | `serve` refuses any `--host` outside loopback. |
| Backup audit | INV-3 | S | Check `prune` and `compact`; add a backup where missing. |
| `LICENSE` (GPL-3.0-or-later), `pyproject` metadata, English docs baseline | D-7, D-14 | S | |

**Exit:** green CI on three OSes; benchmark numbers written down; viewer cannot bind outside loopback.

**Status (2026-11-27): done. CI is green on three OSes.**
- Done: INV-5, INV-3 (`prune` and `compact` had no backup), LICENSE and metadata, path tests (they found a real bug: a case-only or accent-only rename created a duplicate row on macOS/Windows; fixed with `_respelled`), benchmark script and [results](benchmarks.md).
- CI: the first run failed only on Windows (two viewer bugs that assumed `/` in paths, four POSIX assumptions in tests); fixed in `c1b9e23`, all six jobs green. Linux and macOS passed first time.
- Still unmeasured: Windows drive-letter/UNC behaviour on a real machine, the real-NAS scan time, Windows/Linux benchmark numbers, and the Q-6 thresholds are still awaiting your decision.
- The 100k risk did not materialize: every page ≤ 150 ms warm at the time (≤ 265 ms since the date tree of phase 2b, see [benchmarks](benchmarks.md)), so no index or query work is needed before phase 1.

## Phase 1 — Foundations

**Status (2026-11-28): implemented and merged (PR #2).** Schema versioning, TOML profile, OS data folders (an existing `~/.photocatalog` is kept, never moved), tag synonyms and the author's model moved to `examples/profile-author.toml`, tag language and prompt, date settings, interface language from the browser. Left: a `migrate` command to move a legacy folder to the standard one (deliberately not done automatically), making the UI strings addable without editing code, and installing the author's profile on the author's machine.

Goal: change schema and settings safely, and stop the author's setup from living in code.

| Item | Reqs | Size | Notes |
|---|---|---|---|
| Schema versioning (`PRAGMA user_version`, ordered migrations; today `_migrate` is ad hoc) | NFR-7 | M | Must come first: phases 2–4 add columns. Fold existing migrations into numbered steps. |
| User configuration file (profile) | FR-18 | M | Replaces constants in `config.py` that users should change; defaults stay in code. |
| Standard data directory + **migration of `~/.photocatalog`** | NFR-3 | M | Never strand an existing catalog: detect, move (or keep and warn), verify. Tested against a copy of the real one. |
| Author's setup becomes an example profile: aliases to data, prompt template, camera/filename rules | FR-19, FR-8, FR-9, FR-16 | M | `CURATED_ALIASES` out of `tags.py`; neutral defaults. Date sources off by default. |
| UI language from the system, strings keyed for easy translation | FR-15 | S | |

**Exit:** a fresh user gets neutral defaults; the author's profile reproduces today's behavior exactly; the real catalog opens, migrates and passes the suite.

## Phase 2 — Inference providers

Goal: tagging works with local, remote-machine and remote-API models, with the user informed of time, cost and data.

**Status:** done except what is listed under *Left*. Done: the provider interface with Ollama behind it (`providers.py`, no change in behavior); an OpenAI-compatible provider; API key in the OS keyring (FR-23); consent when the provider is added (FR-21, `photocatalog provider setup`). Then: scan exclusions (FR-32); concurrency and a request limit per provider, with 429 back-off (FR-24); a measured time and cost summary before the run, confirmed by the user (FR-22); a provider-agnostic guide (FR-25). **Left:** checking the estimate against a real paid provider to fix the margin (needs a key and a few cents), the same screens in the browser (Phase 3), and FR-26 (waiting on Q-5).

| Item | Reqs | Size | Notes |
|---|---|---|---|
| Provider interface; Ollama as first implementation, **behavior-preserving** | FR-20 | M | Same prompt, schema, `num_ctx`, error classes (`VisionUnavailable` / `VisionError`). |
| One remote provider (OpenAI-compatible endpoint first) | FR-20, Q-4 | M | Structured-output formats differ per vendor; start with the one that also covers many local servers. Other vendors only after Q-4. |
| API key in the OS keyring | FR-23 | M | Risk: no keyring backend on some Linux setups; define a clear fallback (refuse, never plain text). |
| Time and cost estimate before a run | FR-22 | M | Sample N photos on **this** machine/provider. Cost = reported token usage × a price the user enters; with no price, say "cost unknown" rather than guess. Show provider and photo count. |
| Consent screen + short guide | FR-21, FR-25 | S | Shown when the provider is added. Provider-agnostic text. |
| Per-provider concurrency, rate limits, backoff | FR-24 | S | Sequential stays the default for a single local model. |
| Scan exclusions | FR-32 | S | Needed before batch exports exist. |
| (optional) "Local only" folders | FR-26, Q-5 | S | Only if Q-5 is a yes. |

**Exit:** the same photos tagged through Ollama and the remote provider; the pre-run summary matches measured reality within an agreed margin; no key in files or logs.

## Phase 2b — UX/UI review (between phases 2 and 3)

**Status (2026-12-29): part 1 done and merged** (heuristic review, fixes, accessibility floor, visual system, message pattern, remove and edit from the viewer; details in [ux-review.md](ux-review.md)). **Left:** the test with people who are not the author, the screen-reader and keyboard walkthrough, so the phase is not closed. Phase 3 started anyway.

Goal: before Phase 3 builds new screens (first-run setup, error messages, maintenance), fix the interaction and visual foundations of the viewer, so those screens are built on them and not on habits that grew around one user. Today's UI is ~1,100 lines of templates and one 458-line stylesheet, written feature by feature; nobody but the author has used it, and the requirements have no usability or accessibility criterion at all (NFR-6 asks for understandable errors, nothing more).

| Item | Reqs | Size | Notes |
|---|---|---|---|
| Review of the existing screens: grid, detail, folders, scan, filters, calendar | new | M | Heuristic review, then three or more people who are **not** the author do the core tasks cold (find photos by tag, by date, open the original, scan a folder) while we watch and say nothing. Output: a findings list with severity. |
| Accessibility baseline (**NFR-12**: WCAG 2.2 AA for the viewer, decided) | new | M | Keyboard-only use of every screen, visible focus, contrast, labels on every control, real `alt` text, nothing that needs a mouse (the calendar popup is the likely offender), reduced motion. |
| Visual system | new | S | Colors, spacing and type sizes as named variables in the one stylesheet; light and dark following the system; one look for buttons, banners, and empty/loading/error states. No UI framework: the viewer stays dependency-free. |
| One message pattern for errors and notices | NFR-6 | S | What happened, what to do next, technical detail folded away, in both languages. Phase 3's error work builds on it. |
| Empty states and first impressions | new | S | Empty catalog, no results for a filter, scan running, photos not tagged yet. These are also the entry point of Phase 3's first-run flow. |
| Window sizes and density | new | S | Small laptop to large monitor, narrow windows, how many photos per row, large originals. |
| Text in both languages | FR-15 | S | Longer Italian strings do not break layouts; dates and numbers follow the language. |
| Remove and edit a photo from the viewer | FR-33, FR-34 | M | Added at the author's request, with INV-2 relaxed behind a profile switch (D-18). Done: remove from the catalog, file to the Trash, date and tags written into a JPEG with a review page, Host check on POSTs. The people test should include one of these tasks. |

**Exit:** findings written down with severity and every high one fixed; a keyboard-only walkthrough and an automated accessibility check pass on each screen; a first-time person completes the four core tasks without help; the visual system and the message pattern are documented in `CLAUDE.md` so Phase 3 reuses them.

**Decisions needed:** who the test people are (three to five, not developers, not you), (WCAG 2.2 AA is decided: NFR-12). **Not done here on purpose:** new features. This phase changes how existing things look and behave.

## Phase 3 — No terminal after install

Goal: a non-technical user finishes setup and does everything in the viewer.

**Status (2026-12-29): in progress.** Done: the one command, the first-run setup (except the remote API), most of Maintenance. Left: the remote provider's consent and cost screens in the browser, the rest of the errors, offline volumes, `prune` and restore in the viewer, hardware guidance, and the checkpoint with a non-developer.

| Item | Reqs | Size | Notes |
|---|---|---|---|
| One start command that opens the browser | NFR-4a | S | `photocatalog` with no arguments serves and opens the page. **Done** (`serve --open`; a viewer already running is only opened). |
| First-run setup flow (local Ollama / other computer / remote API / no tagging) | FR-10 | L | Detects Ollama, suggests a model by RAM, explains expected time. Depends on phase 2. **Done in the viewer** (`/setup`) except the remote API, still `provider setup` in a terminal until the browser has the cost screen. |
| Understandable errors in the UI | NFR-6 | M | Provider unreachable, key invalid, drive not mounted, model missing. |
| Offline volumes | FR-5 | M | New column through the migration framework. |
| Maintenance in the viewer: stats, prune, compact, restore | FR-17 | M | Needs a backup list. **Done** (`/maintenance`): stats, compact, and the list of copies with deletion. **Left**: `prune` (after offline volumes, FR-5: with the NAS unplugged it would remove its photos) and restore from a copy. |
| Hardware guidance | NFR-5 | S | Written down and surfaced in setup. |

**Exit:** on a clean machine, from `pipx install` to a first tagged scan with no terminal use after the install command. **Checkpoint:** someone who is not a developer does this on a machine they have never used, with nobody explaining, and what stops them is fixed before the phase closes (the same test as Phase 2b, on the new screens).

## Phase 4 — Extensibility

Goal: users take their data and photos to other tools.

**Status (2026-12-29):** only selection (FR-28) is under way, with saved selections (FR-36). Nothing else is started.

| Item | Reqs | Size | Notes |
|---|---|---|---|
| Selection, including "all results of this filter" | FR-28 | M | Prerequisite for the two below. Started: a Select mode in the grid that removes the chosen photos (or all results of the filters) from the catalog in one go. Acting on it for CSV export and batch commands is still open. Saved, named selections (FR-36: add from the grid or a photo, reorder, CSV, copy the files into a folder) are done. |
| Open with… | FR-27 | S | Commands only from the profile, never from the request. |
| Batch commands (export, conversion) | FR-29, D-17 | M | Confirmation shows exact command and file count; per-file failures; cancellable. Ship example profiles (e.g. ImageMagick, exiftool). |
| Documented database: schema doc + stable read-only views | FR-31, D-16 | M | **Last on purpose**: phases 1–3 still change the schema. |
| Reconciliation of rewritten files | FR-30 | M | Could. Only if rewrite-in-place batch jobs appear. |

**Exit:** a photographer selects a filtered set, converts it with an external tool, and the converted copies do not get tagged by accident (FR-32).

## Phase 5 — Release

| Item | Reqs | Size | Notes |
|---|---|---|---|
| Verify NFR-1 at 100k against the Phase 0 thresholds | NFR-1 | S | |
| Documentation in English: install, setup, providers, privacy, extending | all | M | README.it.md stays as a translation. |
| Release process: versioning, changelog, `pipx` install tested on three OSes | D-12 | M | |

**v1.0 exit:** all Must requirements ✅, CI green on three OSes, benchmark within thresholds.

**After v1.0:** installers per OS (NFR-4b), local API (needs INV-5), file management in the core (needs dry run, undo, trash), in-process plugin API (Q-9), more remote providers.

---

## Decisions still needed

| Needed by | Question |
|---|---|
| Phase 0 | **Q-6** performance thresholds (the benchmark gives candidate numbers). |
| Phase 2 | **Q-4** which remote APIs beyond an OpenAI-compatible endpoint. |
| Phase 2 | **Q-5** is the "local only" folder flag wanted? |
| Phase 2b | **Q-10** who the test people are (three to five, not developers). The accessibility target is decided: WCAG 2.2 AA (NFR-12). |
| After v1.0 | **Q-9** is an in-process plugin API wanted? Assumed **no** for v1. |
