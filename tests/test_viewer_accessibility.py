"""Automated accessibility checks on every viewer page (NFR-12, WCAG 2.2 AA).

This is a floor, not a review: it catches what a parser can see (a control without a name, an
image without `alt`, a skipped heading level, a duplicate id, text that is too faint). Whether
the pages are *usable* with a keyboard or a screen reader is checked by hand, see
docs/ux-review.md. No browser and no extra dependency: the pages are parsed with the standard
library.
"""

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from photocatalog import config, db, selections
from photocatalog.viewer import i18n
from photocatalog.viewer.app import create_app

VIEWER = Path(__file__).resolve().parents[1] / "src" / "photocatalog" / "viewer"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class Page(HTMLParser):
    """Collects what the checks need from one HTML document."""

    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.lang = None
        self.title = ""
        self.ids: list[str] = []
        self.idrefs: list[tuple[str, str]] = []  # (attribute, id) that must exist
        self.labels_for: set[str] = set()
        self.headings: list[int] = []
        self.imgs: list[dict] = []
        self.controls: list[dict] = []  # inputs, selects, textareas
        self.buttons: list[dict] = []
        self.links: list[dict] = []
        self.mains = 0
        self._stack: list[dict] = []
        self._in_title = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "html":
            self.lang = a.get("lang")
        if tag == "title":
            self._in_title = True
        if tag == "main":
            self.mains += 1
        if "id" in a:
            self.ids.append(a["id"])
        for attr in ("aria-describedby", "aria-labelledby", "aria-controls"):
            for ref in (a.get(attr) or "").split():
                self.idrefs.append((attr, ref))
        if tag == "a" and (a.get("href") or "").startswith("#") and len(a["href"]) > 1:
            self.idrefs.append(("href", a["href"][1:]))
        if re.fullmatch(r"h[1-6]", tag):
            self.headings.append(int(tag[1]))
        if tag == "label" and a.get("for"):
            self.labels_for.add(a["for"])
        item = {"tag": tag, "attrs": a, "text": "", "in_label": any(s["tag"] == "label" for s in self._stack),
                "img_alt": False, "hidden": "hidden" in a}
        if tag == "img":
            self.imgs.append(a)
            for s in self._stack:
                s["img_alt"] = s["img_alt"] or bool(a.get("alt"))
        if tag in ("input", "select", "textarea") and a.get("type") not in ("hidden", "submit", "button"):
            self.controls.append(item)
        if tag == "button":
            self.buttons.append(item)
        if tag == "a" and "href" in a:
            self.links.append(item)
        if tag not in VOID:
            self._stack.append(item)

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i]["tag"] == tag:
                del self._stack[i:]
                break

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        for s in self._stack:
            s["text"] += data


def _name(item: dict, page: Page) -> str:
    a = item["attrs"]
    if (a.get("aria-label") or "").strip():
        return a["aria-label"].strip()
    if a.get("id") in page.labels_for or item["in_label"]:
        return "label"
    if a.get("title"):
        return a["title"]
    return (item["text"] + (" alt" if item["img_alt"] else "")).strip()


@pytest.fixture
def pages(tmp_path, monkeypatch):
    """The same catalog rendered as every page, in both languages."""
    from jpeg_helpers import make_jpeg

    monkeypatch.setattr(config, "FILES_ALLOW_CHANGES", True)  # so the file actions have their pages
    real = make_jpeg(tmp_path / "real.jpg")
    conn = db.connect(tmp_path / "catalog.db")
    row = {"file_size": 100, "mtime": 1.0, "added_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00"}
    ok = db.insert_image(conn, {**row, "path": "/photos/a.jpg", "file_hash": "a", "tags_status": "done",
                                "exif_datetime_original": "2024:03:05 10:00:00", "exif_camera_model": "Canon R6",
                                "dominant_color_hex": "#aa5500", "dominant_color_name": "brown", "burst_id": 5,
                                "exif_json": '{"Exif": {"ExposureTime": 0.05, "FocalLength": 85.0, "ISOSpeedRatings": 400}}'})
    db.set_tags(conn, ok, ["beach", "sunset"])
    bad = db.insert_image(conn, {**row, "path": "/photos/b.jpg", "file_hash": "b", "tags_status": "error",
                                 "error_message": "Ollama non risponde"})
    here = db.insert_image(conn, {**row, "path": str(real), "file_hash": "c", "tags_status": "done",
                                  "exif_datetime_original": "2024:03:05 10:00:01", "exif_camera_model": "Canon R6",
                                  "burst_id": 5})
    db.set_tags(conn, here, ["beach"])
    chosen = selections.create(conn, "Mostra 2026", "per la galleria")
    selections.add(conn, chosen, [ok, here])
    selections.remove(conn, chosen, [here])
    selections.undo(conn, chosen)  # a step undone: the history shows it, and Redo is on
    add_step = selections.next_undo(conn, chosen)["id"]
    selections.create(conn, "Vuota")
    conn.close()
    for stamp in ("20261001-100000", "20261002-100000-pre-remove", "20261003-100000-pre-schema-7"):
        (tmp_path / f"catalog.db.bak-{stamp}").write_bytes(b"x" * 3000)  # safety copies, for the Maintenance page

    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    urls = {
        "grid": "/",
        "grid-filtered": "/?tags=beach&tags=sunset&camera=Canon+R6&nodate=1",
        "grid-no-results": "/?q=zzzz",
        "grid-burst": "/?burst=1",
        "grid-not-burst": "/?burst=none&format=jpg",
        "grid-burst-group": "/?burst=5",
        "bursts": "/bursts",
        "setup": "/setup",
        "folders": "/folders",
        "folder-open": "/folders?at=2024-03",
        "detail": f"/image/{ok}",
        "detail-error": f"/image/{bad}",
        "scan": f"/scan?path={tmp_path}",
        "scan-notfound": "/scan?error=notfound",
        "scan-remote": "/scan?error=remote",
        "remove": f"/image/{here}/remove",
        "remove-file-missing": f"/image/{ok}/remove",
        "edit": f"/image/{here}/edit",
        "edit-review": (f"/image/{here}/edit", {"date": "2023-01-02", "tags": "beach, sea"}),
        "edit-error": (f"/image/{here}/edit", {"date": "yesterday", "tags": "beach"}, 400),
        "file-error": (f"/image/{here}/remove", {"mode": "nonsense"}, 400),  # the result page, for an error
        "remove-many": f"/remove-selected?ids={ok},{here}",
        "remove-many-all": "/remove-selected?scope=all&filter_qs=tags%3Dbeach",
        "remove-many-empty": ("/remove-selected", {"ids": ""}, 400),  # the error page for no selection
        "selections": "/selections",
        "selection": f"/selections/{chosen}",
        "selection-empty": f"/selections/{chosen + 1}",
        "selection-delete": f"/selections/{chosen}/delete",
        "selection-copied": (f"/selections/{chosen}/copy", {"dest": str(tmp_path / "out")}),
        "selection-error": ("/selections/new", {"name": ""}, 400),
        "selection-add-error": ("/selections/add", {"ids": ""}, 400),
        "detail-in-selection": f"/image/{ok}?back=selection%3D{chosen}",
        "grid-added-notice": f"/?sel_added=2&sel_already=0&sel_id={chosen}&sel_action={add_step}",
        "grid-undone-notice": f"/?sel_undone={chosen}",
        "maintenance": "/maintenance",
        "maintenance-check": "/maintenance?check=compact",
        "maintenance-compacted": "/maintenance?compacted=1&before=215000000&after=180000000&slimmed=3&backup=catalog.db.bak-20261003-100000-pre-compact",
        "maintenance-deleted": "/maintenance?deleted=2&freed=6000",
        "backups-delete": "/maintenance/backups/delete?keep=1",
        "backups-delete-all": "/maintenance/backups/delete?keep=0",
        "backups-delete-none": ("/maintenance/backups/delete", {"expected": "0"}, 400),
    }

    def fetch(name: str, lang: str) -> str:
        with app.test_client() as c:
            c.set_cookie("lang", lang)
            target = urls[name]
            if isinstance(target, tuple):
                resp = c.post(target[0], data=target[1])
                expected = target[2] if len(target) > 2 else 200
            else:
                resp = c.get(target)
                expected = 200
            assert resp.status_code == expected, (name, resp.status_code)
            return resp.get_data(as_text=True)

    fetch.names = list(urls)
    return fetch


NAMES = ["grid", "grid-filtered", "grid-no-results", "folders", "folder-open", "detail", "detail-error",
         "scan", "scan-notfound", "scan-remote", "remove", "remove-file-missing", "edit", "edit-review",
         "edit-error", "file-error", "selections", "selection", "selection-empty", "selection-delete",
         "selection-copied", "selection-error", "selection-add-error", "detail-in-selection", "grid-not-burst",
         "grid-added-notice", "grid-undone-notice", "maintenance", "maintenance-check", "maintenance-compacted",
         "maintenance-deleted", "backups-delete", "backups-delete-all", "backups-delete-none"]


@pytest.mark.parametrize("lang", ["it", "en"])
@pytest.mark.parametrize("name", NAMES)
def test_page_passes_the_structural_checks(pages, name, lang):
    html = pages(name, lang)
    page = Page(html)
    where = f"{name} ({lang})"

    assert page.lang == lang, where
    assert page.title.strip(), where
    assert page.mains == 1, where

    # exactly one h1, and no heading level skipped on the way down
    assert page.headings.count(1) == 1, (where, page.headings)
    for before, after in zip(page.headings, page.headings[1:]):
        assert after <= before + 1, (where, page.headings)

    assert len(page.ids) == len(set(page.ids)), (where, [i for i in page.ids if page.ids.count(i) > 1])
    for attr, ref in page.idrefs:
        assert ref in page.ids, (where, attr, ref)

    for img in page.imgs:
        assert "alt" in img, (where, img)
    # a hidden element is filled in by a script when it is shown (the scan badge, the stop button)
    # (a link that is aria-hidden and out of the tab order is a duplicate of a named link next to it,
    # like the picture of a selection that its title already links to: nothing reaches it)
    for item in (*page.controls, *page.buttons, *page.links):
        a = item["attrs"]
        unreachable = a.get("aria-hidden") == "true" and a.get("tabindex") == "-1"
        if not item["hidden"] and not unreachable:
            assert _name(item, page), (where, item["tag"], item["attrs"])


def test_grid_cards_are_named_by_the_file(pages):
    page = Page(pages("grid", "en"))
    cards = [link for link in page.links if "card" in (link["attrs"].get("class") or "")]
    assert {c["attrs"]["aria-label"] for c in cards} == {"a.jpg", "b.jpg", "real.jpg"}


def test_an_empty_search_says_so_and_offers_a_way_out(pages):
    html = pages("grid-no-results", "en")
    assert "No photos match the filters." in html
    assert "The catalog is empty." not in html


def test_an_error_notice_has_what_to_do_and_folds_the_technical_text(pages):
    html = pages("detail-error", "en")
    assert 'role="alert"' in html
    assert "This photo could not be analyzed." in html
    assert "<details" in html and "Ollama non risponde" in html


def test_every_translation_key_a_template_or_script_uses_exists_in_both_languages():
    used = set()
    for path in [*(VIEWER / "templates").glob("*.html"), *(VIEWER / "static").glob("*.js")]:
        used.update(re.findall(r"""\bt\(\s*['"]([a-z0-9_.]+)['"]""", path.read_text(encoding="utf-8")))
    # a key built at run time ('orientation.' + name) is checked by its prefix
    exact = {k for k in used if not k.endswith((".", "_"))}
    prefixes = {k for k in used if k.endswith((".", "_"))}
    for lang, table in i18n.TRANSLATIONS.items():
        assert not sorted(k for k in exact if k not in table), lang
        assert not sorted(p for p in prefixes if not any(k.startswith(p) for k in table)), lang


# ---- contrast: the colors the stylesheet names, checked as pairs ----

def _luminance(hex_color: str) -> float:
    channels = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _ratio(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _palettes() -> dict[str, dict[str, str]]:
    css = (VIEWER / "static" / "style.css").read_text(encoding="utf-8")
    light = dict(re.findall(r"--([a-z-]+):\s*(#[0-9a-fA-F]{6})", css.split("@media (prefers-color-scheme: dark)")[0]))
    dark_block = css.split("@media (prefers-color-scheme: dark)")[1].split("@media")[0]
    dark = {**light, **dict(re.findall(r"--([a-z-]+):\s*(#[0-9a-fA-F]{6})", dark_block))}
    return {"light": light, "dark": dark}


# (text color, background it is drawn on): every pair the stylesheet actually uses
TEXT_ON = [
    ("fg", "bg"), ("fg", "bg-card"), ("muted", "bg"), ("muted", "bg-card"),
    ("danger", "bg"), ("danger", "bg-card"), ("danger", "danger-bg"), ("fg", "danger-bg"),
    ("warn", "warn-bg"), ("fg", "warn-bg"), ("fg", "info-bg"), ("muted", "info-bg"),
    ("on-accent", "accent"),  # the filled buttons
]


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("fg,bg", TEXT_ON)
def test_text_colors_reach_4_5_to_1(scheme, fg, bg):
    palette = _palettes()[scheme]
    assert _ratio(palette[fg], palette[bg]) >= 4.5, (scheme, fg, bg, round(_ratio(palette[fg], palette[bg]), 2))


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_focus_ring_and_the_accent_reach_3_to_1(scheme):
    palette = _palettes()[scheme]
    for color in ("focus", "accent"):
        assert _ratio(palette[color], palette["bg"]) >= 3, (scheme, color)
