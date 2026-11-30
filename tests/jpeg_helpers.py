"""Small JPEGs with the metadata a test needs."""
from pathlib import Path

import piexif
from PIL import Image

from photocatalog import filemods


def make_jpeg(path: Path, exif: dict | None = None, xmp: str | None = None) -> Path:
    Image.new("RGB", (32, 24), (200, 100, 50)).save(path, "JPEG", exif=piexif.dump(exif) if exif else b"")
    if xmp is not None:
        data = path.read_bytes()
        payload = filemods._XMP_ID + xmp.encode("utf-8")
        segment = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
        path.write_bytes(data[:2] + segment + data[2:])
    return path


def exif_with(date: bytes | None = b"2020:01:01 10:00:00", maker: bytes | None = None) -> dict:
    exif: dict = {}
    if date:
        exif[piexif.ExifIFD.DateTimeOriginal] = date
        exif[piexif.ExifIFD.DateTimeDigitized] = date
    if maker:
        exif[piexif.ExifIFD.MakerNote] = maker
    return {"0th": {piexif.ImageIFD.Make: b"ACME"}, "Exif": exif, "GPS": {}, "Interop": {}, "1st": {}, "thumbnail": None}
