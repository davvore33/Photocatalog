"""Changes to the user's own files, the one place INV-2 is relaxed (and only when the user switched
it on: ``config.FILES_ALLOW_CHANGES``).

Two operations, both refusing rather than guessing:

* ``move_to_trash``: the system Trash, never a permanent delete; with no Trash (a network volume
  without one) it refuses.
* ``rewrite_jpeg``: a JPEG's capture date (EXIF DateTimeOriginal/DateTimeDigitized) and keywords
  (XMP ``dc:subject``). The pixels are never decoded and re-encoded: only the header segments in
  front of the image data change, the image data is copied byte for byte and checked to be
  identical. RAW, HEIC and everything else is refused. The new file is written next to the old one,
  checked (it decodes, the date and keywords read back), and swapped in with one rename, so a
  crash leaves either the old file or the new one. Finder tags and other extended attributes are
  not carried over.

The date is patched *in place* when the file already has one (same length, nothing moves, so a
camera's MakerNote, whose offsets break when it moves, stays valid). A file with EXIF but no date
and a MakerNote is refused for that reason. XMP is edited as text around ``dc:subject`` only, so
whatever else the packet holds (Lightroom settings, ratings) is kept as it is.
"""
from __future__ import annotations

import io
import os
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

import piexif
from PIL import Image

JPEG_EXTENSIONS = {".jpg", ".jpeg"}

_SOI = b"\xff\xd8"
_EXIF_ID = b"Exif\x00\x00"
_XMP_ID = b"http://ns.adobe.com/xap/1.0/\x00"
_DC_NS = "http://purl.org/dc/elements/1.1/"
_RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_MAX_SEGMENT = 65533  # the largest payload a JPEG segment can carry

_TAG_DATETIME_ORIGINAL = 0x9003
_TAG_DATETIME_DIGITIZED = 0x9004
_TAG_EXIF_POINTER = 0x8769
_TAG_MAKERNOTE = 0x927C


class FileChangeError(Exception):
    """A change that was refused or failed. ``code`` is what the viewer turns into a message;
    ``detail`` is the technical text. The file is untouched whenever this is raised."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# ---- the Trash ---------------------------------------------------------------------------------


def move_to_trash(path: Path) -> None:
    try:
        from send2trash import send2trash
    except ImportError as exc:  # a broken install: say so rather than delete for good
        raise FileChangeError("no_trash", str(exc)) from exc
    try:
        send2trash(str(path))
    except Exception as exc:  # noqa: BLE001 - the library raises OSError and its own errors
        raise FileChangeError("trash_failed", str(exc)) from exc
    if Path(path).exists():
        raise FileChangeError("trash_failed", "the file is still there after the request")


# ---- JPEG structure ----------------------------------------------------------------------------


def can_rewrite(path: Path) -> bool:
    return Path(path).suffix.lower() in JPEG_EXTENSIONS


def _split_jpeg(data: bytes) -> tuple[list[tuple[int, bytes]], bytes]:
    """The header segments before the image data as (marker, payload), and the rest, from the
    start-of-scan marker to the end of the file, untouched."""
    if data[:2] != _SOI:
        raise FileChangeError("unsupported_format", "not a JPEG")
    segments: list[tuple[int, bytes]] = []
    pos = 2
    while True:
        if pos + 4 > len(data) or data[pos] != 0xFF:
            raise FileChangeError("unsupported_format", "unexpected JPEG structure")
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker == 0xDA:  # start of scan: everything from here is image data
            return segments, data[pos:]
        if marker in (0x01, 0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            raise FileChangeError("unsupported_format", "unexpected marker in the header")
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        if length < 2 or pos + 2 + length > len(data):
            raise FileChangeError("unsupported_format", "truncated JPEG header")
        segments.append((marker, data[pos + 4 : pos + 2 + length]))
        pos += 2 + length


_MPF_ID = b"MPF\x00"


def _check_no_absolute_offsets(segments: list[tuple[int, bytes]]) -> None:
    """A multi-picture file (MPO: some phones and Sony bodies) keeps, in an APP2 segment, the
    offsets of its other images. Changing the header's length would leave them pointing at the
    wrong bytes, and the first image would still decode, so nothing would notice."""
    if any(marker == 0xE2 and payload.startswith(_MPF_ID) for marker, payload in segments):
        raise FileChangeError("unsafe_exif", "multi-picture file (MPF segment)")


def _check_not_linked(path: Path) -> None:
    """The swap writes a new file: a hard link to the old one would silently keep the old content."""
    try:
        if os.stat(path).st_nlink > 1:
            raise FileChangeError("linked_file", str(path))
    except OSError as exc:
        raise FileChangeError("write_failed", str(exc)) from exc


def check_editable(path: Path) -> None:
    """Raise the FileChangeError ``rewrite_jpeg`` would, for what can be known before writing."""
    _check_not_linked(path)
    try:
        segments, _rest = _split_jpeg(Path(path).read_bytes())
    except OSError as exc:
        raise FileChangeError("write_failed", str(exc)) from exc
    _check_no_absolute_offsets(segments)


def _join(segments: list[tuple[int, bytes]], rest: bytes) -> bytes:
    out = [_SOI]
    for marker, payload in segments:
        if len(payload) > _MAX_SEGMENT:
            raise FileChangeError("too_large", f"a header segment would be {len(payload)} bytes")
        out.append(b"\xff" + bytes([marker]) + (len(payload) + 2).to_bytes(2, "big") + payload)
    out.append(rest)
    return b"".join(out)


def _insertion_index(segments: list[tuple[int, bytes]], after_exif: bool) -> int:
    """New metadata goes after the leading JFIF (APP0) and, for XMP, after the Exif segment."""
    i = 0
    while i < len(segments) and segments[i][0] == 0xE0:
        i += 1
    if after_exif and i < len(segments) and segments[i][0] == 0xE1 and segments[i][1].startswith(_EXIF_ID):
        i += 1
    return i


def _find(segments, prefix: bytes) -> int | None:
    for i, (marker, payload) in enumerate(segments):
        if marker == 0xE1 and payload.startswith(prefix):
            return i
    return None


# ---- the date ----------------------------------------------------------------------------------


def _patch_dates_in_place(payload: bytearray, value: bytes) -> bool:
    """Overwrite DateTimeOriginal (and DateTimeDigitized, when there) inside an Exif segment, in
    place. True when DateTimeOriginal was found and patched; False when the structure has none
    (or is not what it should be: nothing is modified then)."""
    tiff = len(_EXIF_ID)
    order = bytes(payload[tiff : tiff + 2])
    if order not in (b"II", b"MM"):
        return False
    big = order == b"MM"
    size = len(payload)

    def u16(at: int) -> int:
        if at < 0 or at + 2 > size:
            raise ValueError("outside the segment")
        return int.from_bytes(payload[at : at + 2], "big" if big else "little")

    def u32(at: int) -> int:
        if at < 0 or at + 4 > size:
            raise ValueError("outside the segment")
        return int.from_bytes(payload[at : at + 4], "big" if big else "little")

    def entry(ifd: int, tag: int) -> int | None:
        base = tiff + ifd
        for k in range(u16(base)):
            at = base + 2 + 12 * k
            if u16(at) == tag:
                return at
        return None

    try:
        exif_pointer = entry(u32(tiff + 4), _TAG_EXIF_POINTER)
        if exif_pointer is None:
            return False
        exif_ifd = u32(exif_pointer + 8)
        patches = []
        for tag in (_TAG_DATETIME_ORIGINAL, _TAG_DATETIME_DIGITIZED):
            at = entry(exif_ifd, tag)
            if at is None:
                continue
            if u16(at + 2) != 2 or u32(at + 4) != 20:  # ASCII, 20 bytes: "YYYY:MM:DD HH:MM:SS\0"
                if tag == _TAG_DATETIME_ORIGINAL:
                    return False
                continue
            start = tiff + u32(at + 8)
            if start + 20 > size:
                return False
            patches.append((tag, start))
    except ValueError:
        return False
    if not any(tag == _TAG_DATETIME_ORIGINAL for tag, _ in patches):
        return False
    for _tag, start in patches:
        payload[start : start + 19] = value[:19]
    return True


def _with_date(segments: list[tuple[int, bytes]], date: str) -> list[tuple[int, bytes]]:
    value = date.encode("ascii") + b"\x00"
    if len(value) != 20 or not re.fullmatch(r"\d{4}:\d{2}:\d{2} \d{2}:\d{2}:\d{2}", date):
        raise FileChangeError("bad_date", date)
    segments = list(segments)
    at = _find(segments, _EXIF_ID)
    if at is not None:
        payload = bytearray(segments[at][1])
        if _patch_dates_in_place(payload, value):
            segments[at] = (0xE1, bytes(payload))
            return segments
        try:
            exif = piexif.load(bytes(segments[at][1]))
        except Exception as exc:  # noqa: BLE001 - piexif raises its own errors on a damaged block
            raise FileChangeError("unsafe_exif", str(exc)) from exc
        if exif["Exif"].get(_TAG_MAKERNOTE) is not None:
            # Rebuilding the block would move the camera's MakerNote, whose inner offsets would
            # then point nowhere.
            raise FileChangeError("unsafe_exif", "the file has camera-specific data and no date to patch")
    else:
        exif = {"0th": {}, "Exif": {}, "GPS": {}, "Interop": {}, "1st": {}, "thumbnail": None}
    exif["Exif"][_TAG_DATETIME_ORIGINAL] = value[:19]
    exif["Exif"][_TAG_DATETIME_DIGITIZED] = value[:19]
    try:
        block = piexif.dump(exif)
    except Exception as exc:  # noqa: BLE001
        raise FileChangeError("unsafe_exif", str(exc)) from exc
    if at is not None:
        segments[at] = (0xE1, block)
    else:
        segments.insert(_insertion_index(segments, after_exif=False), (0xE1, block))
    return segments


# ---- the keywords ------------------------------------------------------------------------------


def _xmp_text(payload: bytes) -> str:
    try:
        text = payload[len(_XMP_ID) :].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FileChangeError("unsafe_xmp", "not UTF-8") from exc
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise FileChangeError("unsafe_xmp", "the packet declares entities")
    return text


def _xmp_keywords(text: str) -> list[str]:
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError as exc:
        raise FileChangeError("unsafe_xmp", str(exc)) from exc
    found: list[str] = []
    for subject in root.iter(f"{{{_DC_NS}}}subject"):
        for li in subject.iter(f"{{{_RDF_NS}}}li"):
            found.append((li.text or "").strip())
    return found


def read_keywords(path: Path) -> list[str] | None:
    """The keywords a JPEG carries in its XMP (None: no XMP, or the packet is not readable)."""
    try:
        segments, _rest = _split_jpeg(Path(path).read_bytes())
        at = _find(segments, _XMP_ID)
        if at is None:
            return None
        return _xmp_keywords(_xmp_text(segments[at][1]))
    except (OSError, FileChangeError):
        return None


def _subject_block(keywords: list[str], declare: bool = False) -> str:
    items = "".join(f"<rdf:li>{escape(k)}</rdf:li>" for k in keywords)
    namespace = f' xmlns:dc="{_DC_NS}"' if declare else ""
    return f"<dc:subject{namespace}><rdf:Bag>{items}</rdf:Bag></dc:subject>"


_SUBJECT_RE = re.compile(r"<dc:subject\b[^>]*?(?:/>|>.*?</dc:subject>)", re.S)
_DESCRIPTION_RE = re.compile(r"<rdf:Description\b[^>]*>", re.S)
_DC_DECL_RE = re.compile(r"xmlns:dc\s*=\s*([\"'])(.*?)\1")


def _new_xmp_packet(keywords: list[str]) -> bytes:
    body = (
        '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        f'<rdf:RDF xmlns:rdf="{_RDF_NS}">'
        f'<rdf:Description rdf:about="" xmlns:dc="{_DC_NS}">{_subject_block(keywords)}</rdf:Description>'
        "</rdf:RDF></x:xmpmeta>\n"
        '<?xpacket end="w"?>'
    )
    return _XMP_ID + body.encode("utf-8")


def _edit_xmp(text: str, keywords: list[str]) -> str:
    _xmp_keywords(text)  # the packet must be well-formed before we cut into it
    declared = {m.group(2) for m in _DC_DECL_RE.finditer(text)}
    if declared and declared != {_DC_NS}:
        raise FileChangeError("unsafe_xmp", "the 'dc' prefix is bound to something else")
    if re.search(r"\bdc:subject\s*=", text):
        raise FileChangeError("unsafe_xmp", "keywords stored as an attribute")
    block = _subject_block(keywords) if keywords else ""
    if len(_SUBJECT_RE.findall(text)) > 1:
        raise FileChangeError("unsafe_xmp", "more than one keyword list")
    found = _SUBJECT_RE.search(text)
    if found:
        # the old element may have been the one declaring the prefix: keep the declaration with it
        replacement = _subject_block(keywords, declare="xmlns:dc" in found.group(0)) if keywords else ""
        return text[: found.start()] + replacement + text[found.end() :]
    if not keywords:
        return text
    opening = _DESCRIPTION_RE.search(text)
    if opening is None:
        raise FileChangeError("unsafe_xmp", "no rdf:Description to add the keywords to")
    tag = opening.group(0)
    self_closing = tag.endswith("/>")
    inner = (tag[:-2] if self_closing else tag[:-1]).rstrip()
    if "xmlns:dc" not in inner:
        inner += f' xmlns:dc="{_DC_NS}"'
    tag = inner + ">" + block + ("</rdf:Description>" if self_closing else "")
    return text[: opening.start()] + tag + text[opening.end() :]


def _with_keywords(segments: list[tuple[int, bytes]], keywords: list[str]) -> list[tuple[int, bytes]]:
    segments = list(segments)
    at = _find(segments, _XMP_ID)
    if at is None:
        if not keywords:
            return segments
        segments.insert(_insertion_index(segments, after_exif=True), (0xE1, _new_xmp_packet(keywords)))
        return segments
    text = _edit_xmp(_xmp_text(segments[at][1]), keywords)
    segments[at] = (0xE1, _XMP_ID + text.encode("utf-8"))
    return segments


# ---- writing -----------------------------------------------------------------------------------


def _verify(new: bytes, rest: bytes, date: str | None, keywords: list[str] | None) -> None:
    """The new file must still be the same image, and say what we meant it to say."""
    if not new.endswith(rest):
        raise FileChangeError("verify_failed", "the image data changed")
    try:
        with Image.open(io.BytesIO(new)) as image:
            image.draft("RGB", (64, 64))
            image.load()
        if date is not None:
            stored = piexif.load(new)["Exif"].get(_TAG_DATETIME_ORIGINAL)
            if stored != date.encode("ascii"):
                raise FileChangeError("verify_failed", "the date does not read back")
        if keywords is not None:
            segments, _ = _split_jpeg(new)
            at = _find(segments, _XMP_ID)
            found = _xmp_keywords(_xmp_text(segments[at][1])) if at is not None else []
            if found != keywords:
                raise FileChangeError("verify_failed", "the keywords do not read back")
    except FileChangeError:
        raise
    except Exception as exc:  # noqa: BLE001 - whatever stops the new file from reading is a refusal
        raise FileChangeError("verify_failed", f"{type(exc).__name__}: {exc}") from exc


def rewrite_jpeg(path: Path, date: str | None = None, keywords: list[str] | None = None) -> None:
    """Write ``date`` ("YYYY:MM:DD HH:MM:SS") and/or ``keywords`` into the JPEG at ``path``.
    ``None`` leaves that part alone; an empty keyword list removes the keywords. Raises
    FileChangeError, with the file untouched, when anything about it is unusual."""
    path = Path(path)
    if not can_rewrite(path):
        raise FileChangeError("unsupported_format", path.suffix)
    if not os.access(path, os.W_OK):
        raise FileChangeError("read_only", str(path))
    _check_not_linked(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise FileChangeError("write_failed", str(exc)) from exc

    segments, rest = _split_jpeg(data)
    if _join(segments, rest) != data:  # our reading of the file must give the file back
        raise FileChangeError("unsupported_format", "the header does not round-trip")
    _check_no_absolute_offsets(segments)
    if date is not None:
        segments = _with_date(segments, date)
    if keywords is not None:
        segments = _with_keywords(segments, keywords)
    new = _join(segments, rest)
    _verify(new, rest, date, keywords)
    if new == data:
        return

    temp = path.with_name(f".{path.name}.photocatalog-tmp")
    try:
        with open(temp, "wb") as handle:
            handle.write(new)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copymode(path, temp)
        os.replace(temp, path)
    except OSError as exc:
        raise FileChangeError("write_failed", str(exc)) from exc
    finally:
        temp.unlink(missing_ok=True)
