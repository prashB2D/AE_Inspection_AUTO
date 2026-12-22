"""Read one Mitti / SafetyCulture inspection PDF into plain data.

Deterministic: uses only text position, size and font on the page. No AI.
Every photo, video and answer keeps its page number so it can be traced back.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import pymupdf

PHOTO = re.compile(r"^Photo (\d+)$")
SCORE = re.compile(r"(?:(\d+) flagged, )?([\d.]+) / ([\d.]+) \([\d.]+%\)$")
FLAGGED_ONLY = re.compile(r"^\d+ flagged")
LEFT_X = 66, 74           # left edge of labels, headers, notes
RIGHT_MIN = 290           # answers are right-aligned, starting beyond this
BODY = 58, 784            # between page header and footer


@dataclass
class Item:
    label: str
    answer: str = ""              # exactly as written; "" means left blank
    notes: list[str] = field(default_factory=list)
    photos: list[int] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)
    page: int = 0
    colour: str = ""              # Mitti's own marking of the answer: good / bad / warn / neutral / ""


@dataclass
class Room:
    label: str                    # the inspector's name, e.g. "Bedroom 1"
    section: str                  # parent heading, e.g. "Bedroom"
    page: int
    items: list[Item] = field(default_factory=list)

    @property
    def photos(self):
        return [p for i in self.items for p in i.photos]

    @property
    def videos(self):
        return list(dict.fromkeys(v for i in self.items for v in i.videos))


@dataclass
class Report:
    path: str
    sha256: str
    pages: int
    meta: dict
    rooms: list[Room]
    photo_pages: dict[int, int]   # photo number -> page of the large version
    video_urls: dict[str, str]    # file name -> link
    warnings: list[str]

    def room(self, label):
        return next(r for r in self.rooms if r.label == label)

    def to_dict(self):
        return asdict(self)


def _lines(page):
    """Visible text lines as (x0, y0, x1, y1, size, bold, text)."""
    out = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            spans = [s for s in line["spans"] if s["text"].strip()]
            if not spans:
                continue
            s = spans[0]
            if s["size"] < 7.5:        # hidden bookmark text and url footer
                continue
            x0, y0 = min(p["bbox"][0] for p in spans), min(p["bbox"][1] for p in spans)
            x1, y1 = max(p["bbox"][2] for p in spans), max(p["bbox"][3] for p in spans)
            if not BODY[0] <= y0 <= BODY[1]:
                continue
            text = "".join(p["text"] for p in spans).strip()
            out.append((x0, y0, x1, y1, round(s["size"], 1), "Bold" in s["font"], text))
    return out


def colour_name(fill):
    """Mitti paints every answer: green = fine, red = flagged, amber = caution, grey = neutral."""
    if not fill:
        return ""
    r, g, b = fill[:3]
    if r > 0.6 and g < 0.25 and b < 0.3:
        return "bad"
    if r > 0.85 and 0.5 < g < 0.85 and b < 0.25:
        return "warn"
    if r < 0.2 and g > 0.4 and b < 0.6:
        return "good"
    if abs(r - g) < 0.05 and abs(g - b) < 0.05 and 0.3 < r < 0.6:
        return "neutral"
    return ""


def _fill_at(rects, x0, y0, x1, y1):
    hit = [f for r, f in rects if r.x0 - 2 <= x0 and r.x1 + 2 >= x1 and r.y0 - 2 <= y0 and r.y1 + 2 >= y1]
    return colour_name(hit[-1]) if hit else ""


def _cluster(lines, gap):
    """Join wrapped lines that sit directly under each other."""
    groups = []
    for ln in sorted(lines, key=lambda l: l[1]):
        if groups and ln[1] - groups[-1][-1][1] <= gap:
            groups[-1].append(ln)
        else:
            groups.append([ln])
    return groups


def _page_events(page, video_links):
    """Page content in reading order: header / item / note / photo / video."""
    lines = _lines(page)
    rects = [(d["rect"], d["fill"]) for d in page.get_drawings() if d.get("fill") and d["rect"].width < 300]
    links = {round(l["from"].y0): l["uri"] for l in page.get_links() if l.get("uri")}
    left, right, events = [], [], []
    for ln in lines:
        x0, y0, _, _, size, bold, text = ln
        if m := PHOTO.match(text):
            events.append((y0 + x0 / 10000, "photo", int(m[1])))
        elif text.endswith(".mp4") and x0 < RIGHT_MIN:
            uri = next((u for y, u in links.items() if abs(y - y0) < 8), None)
            if uri:
                video_links[text] = uri
            events.append((y0, "video", text))
        elif LEFT_X[0] <= x0 <= LEFT_X[1]:
            left.append(ln)
        elif x0 >= RIGHT_MIN:
            right.append(ln)
    labels = _cluster([l for l in left if l[5]], 13)
    heads = [l for l in left if not l[5] and l[4] >= 9.8]
    notes = [l for l in left if not l[5] and l[4] < 9.8]
    scores = [l for l in right if l[4] < 8.5]
    answers = _cluster([l for l in right if l[4] >= 8.5], 12)

    def score_at(y):
        return next((s[6] for s in scores if abs(s[1] - y) < 8), None)

    rows = []
    for g in labels:
        text = " ".join(l[6] for l in g)
        sc = score_at(g[0][1])
        if sc is not None:
            events.append((g[0][1], "header", (text, sc)))
        else:
            rows.append([g[0][1], (g[0][1] + g[-1][3]) / 2, text, "", ""])
    for h in heads:
        events.append((h[1], "header", (h[6], score_at(h[1]))))
    for g in answers:
        mid = (g[0][1] + g[-1][3]) / 2
        if rows:
            row = min(rows, key=lambda r: abs(r[1] - mid))
            row[3] = " ".join(l[6] for l in g)
            row[4] = _fill_at(rects, min(l[0] for l in g), g[0][1], max(l[2] for l in g), g[-1][3])
    events += [(r[0], "item", (r[2], r[3], r[4])) for r in rows]
    events += [(n[1], "note", n[6]) for n in notes]
    return sorted(events, key=lambda e: e[0])


def _meta(doc):
    ev = _page_events(doc[0], {})
    kv = {e[2][0]: e[2][1] for e in ev if e[1] == "item"}
    raw = kv.get("Conducted on", "")
    m = re.match(r"(\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2} [AP]M)", raw)
    score = re.search(r"([\d.]+) / ([\d.]+) \(([\d.]+)%\)", doc[0].get_text())
    title = kv.get("Flat/Property Number", "")
    unit = re.search(r"\b([A-Z]{1,2}\d{0,2})[ -]?(\d{3,4})\b", title)
    return {
        "site": kv.get("Site conducted", ""),
        "title": title,
        "unit": (unit[1] + unit[2]) if unit else "",
        "property_type": kv.get("Property Type", ""),
        "inspection_type": kv.get("Inspection Type", ""),
        "conducted_raw": raw,
        # Mitti prints day/month/year for these India reports
        "conducted": datetime.strptime(m[1], "%d/%m/%Y %I:%M %p").isoformat() if m else None,
        "prepared_by": kv.get("Prepared by", ""),
        "score": f"{score[1]} / {score[2]} ({score[3]}%)" if score else "",
    }


def side_of(text):
    """'Final Move-out Inspection' or 'move_out_2026.pdf' -> move-out. None when the text does not say."""
    t = re.sub(r"[^a-z]", "", (text or "").lower())
    return "move-out" if "moveout" in t else "move-in" if "movein" in t else None


def report_label(meta: dict, name: str = "") -> str:
    """'Final Move-out Inspection' -> 'Final move-out'. Falls back to the visit word in the name, then ''."""
    from .finder import classify
    t = re.sub(r"\s*inspection\s*$", "", (meta.get("inspection_type") or "").strip(), flags=re.I)
    if t:
        return t[0].upper() + t[1:].lower()
    c = classify({"name": name or meta.get("title", "")})
    return "" if c["label"] == "Type not written" else c["label"]


def different_property(a: dict, b: dict) -> str:
    """Why two reports (their meta) cannot be compared, or "" when they are of the same flat."""
    if a["unit"] and b["unit"] and a["unit"] != b["unit"]:
        return f"these are different flats ({a['unit']} and {b['unit']})."
    if a["site"] != b["site"]:
        return f"these are different sites ({a['site'] or 'not written'} and {b['site'] or 'not written'})."
    return ""


def parse_report(path) -> Report:
    path = Path(path)
    doc = pymupdf.open(path)
    warnings, rooms, video_urls, photo_pages = [], [], {}, {}
    started, parent, room, item = False, "", None, None
    pending = None                                # last heading, not yet holding items
    for pno, page in enumerate(doc, 1):
        events = _page_events(page, video_urls)
        names = [e[2] for e in events if e[1] == "item"]
        if any(n[0] == "Media summary" for n in names):
            for p in range(pno - 1, doc.page_count):
                for e in _page_events(doc[p], {}):
                    if e[1] == "photo":
                        photo_pages[e[2]] = p + 1
            break
        for _, kind, val in events:
            if kind == "header":
                name, _sc = val
                if name == "Inspection":
                    started = True
                    continue
                if not started:
                    continue
                if pending and room is None:       # heading directly under heading
                    parent = pending
                elif not re.match(re.escape(parent) + r"\b", name):
                    parent = ""
                pending, room, item = name, None, None
            elif not started:
                continue
            elif kind == "item":
                if room is None:
                    room = Room(pending or "?", parent or pending or "?", pno)
                    rooms.append(room)
                item = Item(val[0], val[1], page=pno, colour=val[2])
                room.items.append(item)
            elif item is None:
                warnings.append(f"page {pno}: {kind} {val!r} is not under any checklist item")
            elif kind == "note":
                item.notes.append(val)
            elif kind == "photo":
                item.photos.append(val)
            elif kind == "video":
                item.videos.append(val)
    filed = [p for r in rooms for p in r.photos]
    dup = {p for p in filed if filed.count(p) > 1}
    if dup:
        warnings.append(f"photos filed under more than one item: {sorted(dup)}")
    missing = sorted(set(photo_pages) - set(filed))
    if missing:
        warnings.append(f"photos not filed under any room (cover page or signature): {missing}")
    if set(filed) - set(photo_pages):
        warnings.append(f"photos without a large version: {sorted(set(filed) - set(photo_pages))}")
    return Report(str(path), hashlib.sha256(path.read_bytes()).hexdigest(), doc.page_count,
                  _meta(doc), rooms, photo_pages, video_urls, warnings)


def export_photos(report: Report, out_dir) -> dict[int, Path]:
    """Save the large version of every photo as photo_<n>.<ext>."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    doc, files = pymupdf.open(report.path), {}
    for pno in sorted(set(report.photo_pages.values())):
        page = doc[pno - 1]
        caps = []
        for x0, y0, *_, text in _lines(page):
            if m := PHOTO.match(text):
                caps.append((int(m[1]), x0, y0))
        for im in page.get_image_info(xrefs=True):
            x0, y0, x1, y1 = im["bbox"]
            if y1 < BODY[0]:
                continue                            # logo
            near = [c for c in caps if abs(c[1] - x0) < 12 and -4 <= c[2] - y1 < 25]
            if not near:
                continue
            n = min(near, key=lambda c: c[2] - y1)[0]
            data = doc.extract_image(im["xref"])
            f = out_dir / f"photo_{n:03d}.{data['ext']}"
            f.write_bytes(data["image"])
            files[n] = f
    lost = set(report.photo_pages) - set(files)
    if lost:
        report.warnings.append(f"could not save photos {sorted(lost)}")
    return files
