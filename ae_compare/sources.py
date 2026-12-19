"""Where the list of inspections comes from.

1. Mitti itself, through your own login (see mitti.py). Free plan: no API token needed.
2. Inspection PDFs already on this Mac (Downloads and inputs/), read from their first page.

Both give the same record shape:
  {id, name, site, flat_text, type_text, conducted, source, path?}
The list is kept in work/index/ and only what changed is fetched again.
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pymupdf

from .parse import _meta

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "work" / "index"
PDF_LOCK = threading.RLock()     # PyMuPDF must not be used by two threads at once


class ApiError(Exception):
    pass


def full_due():
    k = mitti_records()
    return not k.get("full") or datetime.now() - datetime.fromisoformat(k["full"]) > timedelta(days=7)


def sync_mitti(progress=None, full=False, quick=False):
    """Fetch the list from Mitti. Normally only the newest pages (stops at the first page with
    nothing new or changed); everything when full=True, or when the last full fetch is 7+ days old."""
    from .mitti import BY_CHANGE, SESSION
    f = INDEX / "mitti.json"
    known = json.loads(f.read_text()) if f.exists() else {"synced": None, "full": None, "records": {}}
    stale = not known.get("full") or datetime.now() - datetime.fromisoformat(known["full"]) > timedelta(days=7)
    full = (full or stale) and not quick
    recs = known["records"]

    def nothing_new(page):
        return all(r["id"] in recs and recs[r["id"]].get("modified") == r["modified"] for r in page)
    # A quick refresh reads in order of last change, so new, finished and edited reports all come first.
    got, total = (SESSION.inspections(progress) if full
                  else SESSION.inspections(progress, nothing_new, page_size=50, sort=BY_CHANGE))
    fresh = {r["id"]: r for r in got if r["completed"] and r["id"]}
    if full:
        recs = fresh                    # also drops deleted and archived ones
    else:
        recs.update(fresh)
    now = datetime.now().isoformat(timespec="seconds")
    known = {"synced": now, "full": now if full else known.get("full"), "records": recs, "total": total}
    INDEX.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(known))
    return known


def mitti_records():
    f = INDEX / "mitti.json"
    return json.loads(f.read_text()) if f.exists() else {"synced": None, "full": None, "records": {}}


def local_folders():
    extra = [p.strip() for p in os.environ.get("LOCAL_PDF_FOLDERS", "").split(",") if p.strip()]
    return [Path(p).expanduser() for p in (extra or ["~/Downloads"])] + [ROOT / "inputs"]


def read_meta(path):
    with PDF_LOCK, pymupdf.open(path) as doc:
        return _meta(doc)


def scan_local():
    with PDF_LOCK:
        return _scan_local()


def _scan_local():
    """Inspection PDFs on this Mac. Only the first page is read; results are kept until the file changes."""
    f = INDEX / "local.json"
    old = json.loads(f.read_text()) if f.exists() else {}
    new = {}
    for folder in local_folders():
        if not folder.is_dir():
            continue
        for p in folder.rglob("*.pdf"):
            if any(part in ("old", "replaced") or part.startswith(".") for part in p.relative_to(folder).parts[:-1]):
                continue
            st = p.stat()
            stamp = f"{st.st_size}-{int(st.st_mtime)}"
            if str(p) in old and old[str(p)]["stamp"] == stamp:
                new[str(p)] = old[str(p)]
                continue
            rec = None
            try:
                doc = pymupdf.open(p)
                meta = doc.metadata or {}
                if meta.get("creator") == "SafetyCulture" and (meta.get("title") or "").startswith("audit_"):
                    m = _meta(doc)
                    head = [l for l in doc[0].get_text().splitlines() if l.strip()][:3]
                    name = next((l for l in head if " / " in l), f"{m['site']} / {m['title']}")
                    rec = {"id": meta["title"], "name": name, "site": m["site"], "flat_text": m["title"],
                           "type_text": m["inspection_type"], "conducted": m["conducted"],
                           "source": "This Mac", "path": str(p)}
                doc.close()
            except Exception:
                rec = None
            new[str(p)] = {"stamp": stamp, "rec": rec}
    INDEX.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(new))
    return [v["rec"] for v in new.values() if v["rec"]]


def all_records():
    """Local PDFs first: they carry the report's own Inspection Type, which beats the name."""
    recs, ids = [], set()
    for r in scan_local() + list(mitti_records()["records"].values()):
        if r["id"] in ids:
            continue
        ids.add(r["id"])
        recs.append(r)
    return recs


def get_pdf(rec, say=None) -> Path:
    """A PDF on this Mac is used as it is. A Mitti one is downloaded and kept in work/index/pdf/ until
    the report is changed in Mitti; then the new version is downloaded."""
    if rec.get("path") and Path(rec["path"]).exists():
        return Path(rec["path"])
    stamp = re.sub(r"\D", "", rec.get("modified") or "")
    dest = INDEX / "pdf" / f"{rec['id']}_{stamp}.pdf"
    if dest.exists():
        return dest
    from .mitti import SESSION
    uuid = rec.get("uuid") or _uuid(rec["id"])
    got = SESSION.export_pdf(uuid, dest, say)
    for old in dest.parent.glob(f"{rec['id']}_*.pdf"):
        if old != got:
            old.unlink()
    return got


def _uuid(audit_id):
    h = re.sub(r"^audit_", "", audit_id)
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
