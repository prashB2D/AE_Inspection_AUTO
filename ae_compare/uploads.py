"""PDFs added by hand on the page, for reports that are not in Mitti or on this Mac's list.

Each one is read as soon as it arrives, so a wrong file is refused before a comparison starts.
They wait in work/uploads/ until then; comparing copies them to inputs/<flat>/ like any other report.
"""
from __future__ import annotations

import hashlib
import shutil
import uuid
from datetime import datetime
from pathlib import Path

from . import finder
from .parse import different_property, parse_report, side_of
from .sources import PDF_LOCK, ROOT

FOLDER = ROOT / "work" / "uploads"
MAX_BYTES = 300 * 1024 * 1024
KNOWN: dict[str, dict] = {}          # id -> {"path", "meta"}


class BadUpload(Exception):
    """The message is shown on the page."""


def clear():
    """At start: copies left from the last time the app ran."""
    shutil.rmtree(FOLDER, ignore_errors=True)
    KNOWN.clear()


def save(stream, size: int) -> dict:
    """Store one PDF and say what it is."""
    if size <= 0:
        raise BadUpload("The file is empty.")
    if size > MAX_BYTES:
        raise BadUpload(f"The file is larger than {MAX_BYTES // 1024 // 1024} MB.")
    FOLDER.mkdir(parents=True, exist_ok=True)
    tmp, digest, left = FOLDER / f"{uuid.uuid4().hex}.part", hashlib.sha256(), size
    try:
        with tmp.open("wb") as f:
            while left:
                chunk = stream.read(min(left, 1 << 20))
                if not chunk:
                    raise BadUpload("The upload was cut off. Add the file again.")
                f.write(chunk)
                digest.update(chunk)
                left -= len(chunk)
        meta = check(tmp)
        uid = digest.hexdigest()
        path = tmp.replace(FOLDER / f"{uid}.pdf")
    finally:
        tmp.unlink(missing_ok=True)
    KNOWN[uid] = {"path": path, "meta": meta}
    when = datetime.fromisoformat(meta["conducted"])
    return {"id": uid, "site": meta["site"], "title": meta["title"], "type": meta["inspection_type"],
            "side": side_of(meta["inspection_type"]), "date": meta["conducted"], "date_text": when.strftime("%d %b %Y")}


def check(path: Path) -> dict:
    with path.open("rb") as f:
        if b"%PDF-" not in f.read(1024):
            raise BadUpload("This is not a PDF file.")
    try:
        with PDF_LOCK:
            report = parse_report(path)
    except Exception:
        raise BadUpload("This PDF could not be read. It may be damaged or locked with a password.") from None
    if not report.rooms:
        raise BadUpload("This does not look like a Mitti inspection report: no rooms were found in it.")
    if not report.meta["conducted"]:
        raise BadUpload("This report has no inspection date (\"Conducted on\"), so it cannot be compared.")
    return report.meta


def pair(in_id, out_id):
    """-> ({"move-in": path, "move-out": path}, flat, site), or BadUpload when they cannot be compared."""
    files, metas = {}, {}
    for side, uid in (("move-in", in_id), ("move-out", out_id)):
        if uid not in KNOWN or not KNOWN[uid]["path"].exists():
            raise BadUpload(f"The {side} PDF is missing. Add it again.")
        files[side], metas[side] = KNOWN[uid]["path"], KNOWN[uid]["meta"]
    if in_id == out_id:
        raise BadUpload("Both files are the same report. Add one move-in and one move-out.")
    for side, m in metas.items():
        says = side_of(m["inspection_type"])
        if says and says != side:
            raise BadUpload(f"The file added as {side} says it is a {says} report ({m['inspection_type']}, "
                            f"{m['conducted'][:10]}). Add one move-in and one move-out.")
    a, b = metas["move-in"], metas["move-out"]
    if why := different_property(a, b):
        raise BadUpload(f"Cannot compare: {why}")
    flat = a["unit"] or b["unit"] or finder.flat_code(a["title"]) or finder.flat_code(b["title"]) or "Uploaded"
    return files, flat, a["site"]
