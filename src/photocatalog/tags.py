"""Keeping the tag vocabulary small: normalization, plural/singular and synonym merging.

The vision model words things differently from one image to the next ("banner" / "banners",
"street_lamp" / "street lamp", "raised arm" / "arm raised"), which splits one concept across
many tags. Everything here is deterministic and auditable: `plan_consolidation` computes what
would change, `apply_aliases` does it and records each merge in `tag_aliases` so later scans
land on the same names (`canonical_name`, used by `db.set_tags`).
"""
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

MAX_TAG_LENGTH = 40

# Characters that never belong in a tag: they mean the model's JSON leaked into the value.
_JUNK_RE = re.compile(r"[\[\]{}<>,;:|\\/\"]")
_SPACES_RE = re.compile(r"\s+")

# Plurals whose "singular" is a different thing (glasses/glass) or isn't a singular at all.
NOT_PLURALS = {
    "glasses", "jeans", "pants", "shorts", "clothes", "scissors", "goggles", "stairs",
    "news", "arms", "gas", "lens", "series", "species",
}

# Synonyms that mean the same thing in a photo library (alias -> canonical). Judgment calls,
# so they are listed here rather than inferred; edit freely, or add more with `tags merge`.
CURATED_ALIASES = {
    "demonstration": "protest",
    "public demonstration": "protest",
    "street protest": "protest",
    "demonstrators": "protesters",
    "public gathering": "gathering",
    "people gathering": "gathering",
    "city street": "street",
    "urban street": "street",
    "public square": "square",
    "city square": "square",
    "plaza": "square",
    "marching": "march",
    "historical building": "historic building",
    "historical buildings": "historic building",
}


def normalize_name(name: str) -> str:
    """Lowercase, 'a_b' -> 'a b', collapse spaces, trim edge punctuation. '' means junk."""
    cleaned = _SPACES_RE.sub(" ", str(name).replace("_", " ")).strip().lower()
    cleaned = cleaned.strip(" .,!?*'\"-")
    if (
        len(cleaned) < 2
        or len(cleaned) > MAX_TAG_LENGTH
        or _JUNK_RE.search(cleaned)
        or not any(ch.isalpha() for ch in cleaned)
    ):
        return ""
    return cleaned


def singular_candidates(name: str) -> list[str]:
    """Possible singular forms of the tag's last word, most specific first. Several can be
    plausible (beanies -> beany/beanie, caches -> cach/cache); callers keep the one that exists."""
    if name in NOT_PLURALS:
        return []
    *head, last = name.split(" ")
    if len(last) <= 3 or last in NOT_PLURALS:
        return []
    forms = []
    if last.endswith("ies"):
        forms.append(last[:-3] + "y")
    if last.endswith(("ches", "shes", "xes", "sses", "zes")):
        forms.append(last[:-2])
    if last.endswith("s") and not last.endswith(("ss", "us", "is")):
        forms.append(last[:-1])
    return [" ".join([*head, form]) for form in forms]


def canonical_name(conn: sqlite3.Connection, raw: str) -> str:
    """The name a freshly generated tag should be stored under ('' if it is junk)."""
    name = normalize_name(raw)
    if not name:
        return ""
    row = conn.execute("SELECT canonical FROM tag_aliases WHERE alias = ?", (name,)).fetchone()
    if row is not None:
        return row["canonical"]
    if conn.execute("SELECT 1 FROM tags WHERE name = ?", (name,)).fetchone() is not None:
        return name
    for form in singular_candidates(name):
        if conn.execute("SELECT 1 FROM tags WHERE name = ?", (form,)).fetchone() is not None:
            return form
    return name


@dataclass
class Plan:
    delete: list[str] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)  # alias -> why
    usage: dict[str, int] = field(default_factory=dict)  # tag -> number of images
    distinct_before: int = 0
    distinct_after: int = 0


def plan_consolidation(conn: sqlite3.Connection) -> Plan:
    usage = {
        row["name"]: row["n"]
        for row in conn.execute(
            "SELECT t.name, COUNT(it.image_id) AS n FROM tags t "
            "LEFT JOIN image_tags it ON it.tag_id = t.id GROUP BY t.id"
        )
    }
    plan = Plan(usage=usage, distinct_before=len(usage))
    step: dict[str, tuple[str, str]] = {}  # tag -> (next name, reason)

    def vocabulary() -> dict[str, int]:
        """Tags as they would stand after the steps decided so far."""
        merged: dict[str, int] = defaultdict(int)
        for tag, n in usage.items():
            if tag in plan.delete:
                continue
            target = resolve(tag)
            merged[target] += n
        return merged

    def resolve(tag: str) -> str:
        for _ in range(10):
            if tag not in step:
                return tag
            tag = step[tag][0]
        return tag

    junk = set()
    for tag in usage:
        normalized = normalize_name(tag)
        if not normalized:
            junk.add(tag)
        elif normalized != tag:
            step[tag] = (normalized, "formatting")
    plan.delete = sorted(junk)

    for alias, canonical in CURATED_ALIASES.items():
        if alias in usage and canonical != alias:
            step[resolve(alias)] = (canonical, "synonym")

    vocab = vocabulary()
    for tag in sorted(vocab):
        for form in singular_candidates(tag):
            # the singular may itself have been merged away (demonstration -> protest)
            if form in vocab or (form in usage and form not in junk):
                target = resolve(form)
                if target != tag:
                    step[tag] = (target, "plural")
                    break

    vocab = vocabulary()
    by_words: dict[str, list[str]] = defaultdict(list)
    for tag in vocab:
        by_words[" ".join(sorted(tag.split(" ")))].append(tag)
    for group in by_words.values():
        if len(group) > 1:
            keep = max(group, key=lambda t: (vocab[t], t))
            for tag in group:
                if tag != keep:
                    step[tag] = (keep, "word order")

    for tag in usage:
        if tag in junk:
            continue
        target = resolve(tag)
        if target != tag:
            plan.aliases[tag] = target
            plan.reasons[tag] = step[tag][1]
    plan.distinct_after = len({resolve(t) for t in usage if t not in junk})
    return plan


def apply_aliases(conn: sqlite3.Connection, aliases: dict[str, str], delete=()) -> None:
    """Merge each alias tag into its canonical one (one transaction) and remember the mapping."""
    ids = {row["name"]: row["id"] for row in conn.execute("SELECT id, name FROM tags")}
    with conn:
        for name in delete:
            if name in ids:
                conn.execute("DELETE FROM tags WHERE id = ?", (ids.pop(name),))
        for alias, canonical in aliases.items():
            alias_id = ids.get(alias)
            if alias_id is not None:
                canonical_id = ids.get(canonical)
                if canonical_id is None:
                    conn.execute("UPDATE tags SET name = ? WHERE id = ?", (canonical, alias_id))
                    ids[canonical] = ids.pop(alias)
                else:
                    conn.execute(
                        "INSERT OR IGNORE INTO image_tags (image_id, tag_id) "
                        "SELECT image_id, ? FROM image_tags WHERE tag_id = ?",
                        (canonical_id, alias_id),
                    )
                    conn.execute("DELETE FROM tags WHERE id = ?", (alias_id,))
                    ids.pop(alias)
            conn.execute(
                "INSERT OR REPLACE INTO tag_aliases (alias, canonical) VALUES (?, ?)",
                (alias, canonical),
            )
