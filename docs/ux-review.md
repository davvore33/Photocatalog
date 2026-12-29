# UX/UI review of the viewer (Phase 2b)

Status (2026-12-29): **part 1 done** (heuristic review by the developer, fixes for what it found, automated floor; the pages added since, bursts, selections, setup and maintenance, are under the automated checks but had no heuristic review of their own). **Part 2 not done**: the people test, a screen-reader pass, and sizes below 500 px. Part 1 is not a substitute for part 2: it was done by the person who knows how the pages work.

## 1. Heuristic review: findings

Method: every page (grid, filtered grid, no results, folders, detail, detail with an error, scan, the three scan errors) read in both languages against WCAG 2.2 AA and Nielsen's heuristics, then looked at in a browser (dark, 1200 px and 1000 px wide). Severity: **High** stops or misleads someone; **Medium** costs time or effort; **Low** polish.

| # | Finding | Sev. | State |
|---|---|---|---|
| 1 | Grid thumbnails are links with no name: a screen reader says "link" fifty times. | High | Fixed: each card is named by its file. |
| 2 | Search, selects, dates and the tag list have no label, only a placeholder or a `title` (invisible to keyboard and touch). | High | Fixed: every control has a name; tag mode is a `fieldset` with a legend; the tag hint is visible text, tied to the list. |
| 3 | An empty result and an empty catalog show the same text ("run photocatalog scan"), so a typo in the search tells you your catalog is empty. | High | Fixed: two states; "no results" offers Reset, "empty" points to the Scan page. |
| 4 | Errors were red lines with no next step ("Impossibile aprire il file"), and a failed photo showed a raw exception. | High | Fixed: one notice pattern (what happened, what to do, technical text folded), used for every error on the scan and detail pages. |
| 5 | Calendar: day buttons are named "5", not a date; Tab out leaves the popup open over the page; Escape drops the focus; no arrows. | High | Fixed: full-date names with the photo count, closes when focus leaves, Escape returns to the input, arrows move between days, a labelled dialog. |
| 6 | Error red on the dark background fell short of 4.5:1; muted text on the card background was 4.2:1. | Medium | Fixed: colors are named variables, tested pair by pair in both schemes. |
| 7 | No skip link, no `nav`, the logo emoji is read aloud, the active page is not marked, language links lack `lang`. | Medium | Fixed. |
| 8 | No visible focus ring defined; targets under 24 px (language toggle, remove-filter ×, tags). | Medium | Fixed: one 3 px ring, minimum target sizes. |
| 9 | The scan progress panel changes silently; the pulsing dot ignores "reduce motion". | Medium | Fixed: live region, motion off when asked. |
| 10 | The path box on the scan page had a hardcoded Italian placeholder. | Low | Fixed: both languages. |
| 11 | The header could not wrap on a narrow window. | Low | Fixed. Not checked below 500 px (see part 2). |
| 12 | The main photo on the detail page had empty `alt`. | Medium | Fixed: file name and tags. |
| 13 | Sizes on the detail page are printed `1234.5 KB` in Italian too; dates in the grid/detail are not localised. | Low | Open (FR-15 text work). |
| 14 | The multi-select tag list needs ⌘/Ctrl-click: slow with hundreds of tags and unclear on touch. | Medium | Fixed (Library layout): a search box lists the matching tags; chosen tags are removable pills. |
| 15 | `/folders` and the grid show the same filter bar with an Export button that exports the photos, not the folders. | Low | Fixed (Library layout): Export CSV is in the grid's status bar only. |
| 16 | Tagging errors and "retry" can only be done from the terminal; the detail page says so. | Medium | Open: Phase 3 (the Setup and Maintenance pages do not retry yet). |
| 17 | The scan model had to be typed by hand, with no list and no hint that the default was not pulled. | High | Fixed: a list of what Ollama has pulled, text-only models apart, and a message with the `ollama pull` command when the default is missing or Ollama does not answer. Found by the author using the scan page. |
| 18 | After stopping a scan there was no way back to the page it was started from, and no view of the work in progress from the catalog. | High | Fixed: an Activity panel on every page (status, Stop, Resume / Scan again, link to the scan page on that folder and model); `/scan` opens on the last folder and model. Found by the author. |

## 2. What the automated checks cover (and do not)

`tests/test_viewer_accessibility.py`, on every page and its main states × two languages: one `main`, one `h1`, no skipped heading level, unique ids, every `aria-describedby`/skip-link target exists, every image has `alt`, every control, button and link has a name; every string the templates use exists in both languages; every text/background pair of the stylesheet is at least 4.5:1 in light and dark, focus ring and accent at least 3:1.

It does **not** see: whether the focus order makes sense, whether a name is a *good* name, anything the scripts add after load (the calendar, the scan panel), zoom to 200 %, or any real screen reader. That is what the checklist below is for.

## 3. Keyboard walkthrough (do this per screen before the phase closes)

Unplug the mouse. For each of: grid, folders, detail, scan. Tick when true. The file-action pages have their own list right after this one.

- [ ] Tab reaches every control, in reading order; nothing is skipped, nothing traps.
- [ ] The focus ring is visible on every stop, in light and dark.
- [ ] "Skip to content" appears on the first Tab and works.
- [ ] Calendar: open with Tab into the date box, move with arrows, pick with Enter, close with Escape and land back in the box; Tab away closes it.
- [ ] Filtering, opening a photo, going back keeps the filters.
- [ ] Scan: choose a folder, start, stop; the progress is announced.
- [ ] 200 % zoom: nothing is cut off, nothing overlaps.
- [ ] VoiceOver (macOS) / NVDA (Windows): the grid, a photo and an error are understandable without seeing the screen.

### Keyboard walkthrough: removing and editing a photo (FR-33, FR-34)

Needs `[files] allow_changes = true` in the settings file for everything below except the first item. Use a **copy** of a JPEG that is not in your real catalog (scan a scratch folder): an edit rewrites the file and there is no undo. Tick when true.

- [ ] Detail page, without the switch: the "Manage" section offers "Remove from the catalog" and says how to turn the rest on (a sentence, not a dead button).
- [ ] Detail page, with the switch: Remove, Delete file and Edit are reachable with Tab, in that reading order, after the photo data and before the footer.
- [ ] Remove page: the two choices (catalog only / file to the Trash) are separate buttons with different names; the focus lands on the page heading or the first control, not on a destructive button; Escape or the "back to the photo" link leaves without doing anything.
- [ ] Remove page for a file that is not on disk (rename it, reload): only the catalog choice is offered, and the page says why.
- [ ] Edit form: date and tags are labelled; Tab goes date → tags → Review; typing a wrong date and pressing Enter brings the form back with what was typed and a message that says what to do (the focus is on the message or the field, and a screen reader announces it).
- [ ] Review page: the before/after of the date and of each tag is readable without colour (added and removed tags differ by text, not only by shade); "Confirm" and "Back" are both reachable; Back returns to the form with the typed values, including when the photo was opened from a filtered or paged grid.
- [ ] Result page: says what changed in the file **and** in the catalog; has a link back to the photo (keeping the grid's filters) and to the grid.
- [ ] A refused file (a RAW, a read-only file, a copy with a hard link): the message names what happened and what to do next; the technical text is folded under "details".
- [ ] During a browser scan: Remove and Edit are refused with a message, not a blank page.
- [ ] 200 % zoom and dark mode on the remove, edit and review pages: nothing is cut off or overlaps, and the before/after table is still readable.
- [ ] VoiceOver / NVDA: the remove page, the review page and an error are understandable without seeing the screen; the destructive button says what it does ("Move the file to the Trash"), not "OK".

## 4. People test (part 2, needs three to five people who are not developers)

The sheet to print or copy for each person is [people-test.md](people-test.md). Do it on their own machine or yours, they use the browser, **you say nothing** except the task; write down where they hesitate, what they click that does nothing, and what they say aloud. Stop a task after five minutes and note it as failed.

Setup: a catalog of at least a few hundred of *their kind* of photos, already tagged, plus one folder of untagged photos that is not in the catalog.

Tasks (read aloud, one at a time; task 5 is optional and needs the file-actions switch on, on a copy of a JPEG):

1. "Find the photos of a beach." (tag search)
2. "Find the photos you took in a given month of last year." (dates or folders)
3. "Open the original file of one of them in your photo program." (detail → Open)
4. "Add the photos in this folder to the catalog." (Scan page, with a local model; a person who has no Ollama is a finding about Phase 3, not a failure)
5. "This photo has the wrong date. Fix it to the 3rd of May 2019." (detail → Edit → review → confirm; or, for a photo they do not want in the catalog: "Take this one out of the catalog but keep the file.")

Record per person and task: done / done with help / failed, the time, the first wrong click, one quote. A finding that two people hit is **High**; one person, **Medium**, unless it blocks the task.

Exit of the phase (from the roadmap): every High finding fixed, the checklist above ticked on each screen, and all four core tasks done unaided by a first-time person.
