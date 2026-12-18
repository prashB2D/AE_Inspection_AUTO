"""The workbook a person checks by eye."""
from __future__ import annotations

import io
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from . import compare as C
from .media import load_rgb

FONT = "Arial"
HEAD = PatternFill("solid", fgColor="1F3A4D")
INPUT = PatternFill("solid", fgColor="FFF6CC")
LINE = Border(bottom=Side(style="thin", color="D9DEE3"))
COLOR = {"Accepted": "D5EBDD", "Only one of its kind": "E3EEF5", "Please check": "FCE8C5", "No match": "E7E7E7",
         C.NEW: "F6D0CC", C.HALF: "F6D0CC", C.NOTED: "F6D0CC", C.GONE: "F6D0CC", C.PENDING: "FCE8C5", C.ERROR: "E9DDF3", C.REPAIRED: "D5EBDD",
         C.ADDED: "E3EEF5", C.CHANGED: "E3EEF5", C.BLANK: "F0F0F0"}


def _sheet(wb, title, intro, heads, widths):
    ws = wb.create_sheet(title)
    ws.sheet_view.showGridLines = False
    ws["A1"] = title
    ws["A1"].font = Font(name=FONT, size=14, bold=True)
    ws["A2"] = intro
    ws["A2"].font = Font(name=FONT, size=10, color="555555")
    if heads:
        for c, h in enumerate(heads, 1):
            x = ws.cell(4, c, h)
            x.font, x.fill = Font(name=FONT, size=10, bold=True, color="FFFFFF"), HEAD
            x.alignment = Alignment(wrap_text=True, vertical="center")
        ws.row_dimensions[4].height = 30
    for c, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.page_setup.orientation, ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = "landscape", 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    return ws


def _row(ws, r, values, widths, color_col=None, inputs=()):
    lines = 1
    for c, v in enumerate(values, 1):
        if isinstance(v, str) and v[:1] in tuple("=+-@") and not v.startswith("=COUNTIF") and v != "-":
            v = " " + v                       # report text must never run as a formula
        x = ws.cell(r, c, v)
        x.font, x.border = Font(name=FONT, size=10), LINE
        x.alignment = Alignment(wrap_text=True, vertical="top")
        if c in inputs:
            x.fill = INPUT
        if isinstance(v, float):
            x.number_format = "0%"
        if isinstance(v, str):
            lines = max(lines, sum(-(-max(len(p), 1) // max(1, int(widths[c - 1] * 1.05))) for p in v.split("\n")))
    if color_col and values[color_col - 1] in COLOR:
        ws.cell(r, color_col).fill = PatternFill("solid", fgColor=COLOR[values[color_col - 1]])
    ws.row_dimensions[r].height = max(16, 13.5 * lines + 3)


def _verdict(ws, col, first, last, options):
    if last >= first:
        dv = DataValidation(type="list", formula1=f'"{",".join(options)}"', allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(f"{col}{first}:{col}{last}")


def ranges(nums):
    """[1,2,3,7] -> '1-3, 7'"""
    out, nums = [], sorted(set(nums))
    for n in nums:
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


def _picture(ws, cell, path, side=250):
    im = load_rgb(path, 520)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=72)
    buf.seek(0)
    x = XImage(buf)
    k = side / max(im.size)
    x.width, x.height = int(im.width * k), int(im.height * k)
    ws.add_image(x, cell)
    return x.height


def _pct(v):
    return "-" if v is None else f"{v:.0%}"


def write(out, run):
    wb = Workbook()
    wb.remove(wb.active)
    names = run["names"]                 # physical room name per (in, out)
    rows, matches = run["rows"], run["matches"]
    paired = [m for m in matches if m.move_in and m.move_out]

    # 1 ---------------------------------------------------------------- Summary
    ws = _sheet(wb, "Summary", run["headline"], None, [34, 24, 24, 62])
    r = 4

    def block(title, lines):
        nonlocal r
        ws.cell(r, 1, title).font = Font(name=FONT, size=11, bold=True)
        r += 1
        for ln in lines:
            _row(ws, r, ln, [34, 24, 24, 62])
            r += 1
        r += 1
    a, b = run["move_in"], run["move_out"]
    # the earlier report always comes first; pass values as (move-out, move-in)
    turn = (lambda o, i: [i, o]) if run["in_first"] else (lambda o, i: [o, i])
    first, second = turn("Move-out", "Move-in")
    block("Reports", [["", first, second, ""],
                      ["Inspection date", *turn(b.meta["conducted_raw"], a.meta["conducted_raw"]), run["order_text"]],
                      ["Score in the report", *turn(b.meta["score"], a.meta["score"]), ""],
                      ["Photos read", *turn(len(b.photo_pages), len(a.photo_pages)), "Every photo in both PDFs was read"
                       if not run["lost_photos"] else f"Could not read: {run['lost_photos']}"],
                      ["Videos read", *turn(run["videos"][1], run["videos"][0]), ""],
                      ["PDF report", *turn(Path(b.path).name, Path(a.path).name), "Click a file name to open that report"]])
    for col, rep in zip((2, 3), turn(b, a)):           # the row just written, two above the next free row
        c = ws.cell(r - 2, col)
        c.hyperlink = Path(rep.path).resolve().as_uri()
        c.font = Font(name=FONT, size=10, color="0563C1", underline="single")
    if run["attention"]:
        block("Look at these first", [[t, "", "", d] for t, d in run["attention"]])
    n = lambda s: sum(1 for x in rows if x.result == s)
    block("Room matching", [[s, sum(1 for m in matches if m.status == s), "", t] for s, t in (
        ("Accepted", "Strong photo evidence"), ("Only one of its kind", "One in each report, so matched by kind"),
        ("Please check", "Best match found, but not certain"), ("No match", "In one report only"))])
    block("Checklist comparison", [[s, n(s), "", run["meaning"][s]] for s in C.ORDER])
    last_room, last_item = 4 + len(matches), 4 + len(rows)
    block("Your check (fills in as you work)", [
        ["Rooms you marked Correct", f"=COUNTIF('Rooms'!K5:K{last_room},\"Correct\")", "", "Use the yellow column in Rooms"],
        ["Rooms you marked Wrong", f"=COUNTIF('Rooms'!K5:K{last_room},\"Wrong\")", "", ""],
        ["Items you marked Correct", f"=COUNTIF('Items'!I5:I{last_item},\"Correct\")", "", "Use the yellow column in Items"],
        ["Items you marked Wrong", f"=COUNTIF('Items'!I5:I{last_item},\"Wrong\")", "", ""]])
    block("Limits of this run", [[t, "", "", d] for t, d in run["limits"]])

    # 2 ------------------------------------------------------------------ Rooms
    w = [24, 14, 14, 18, 9, 10, 10, 38, 16, 24, 14, 26]
    ws = _sheet(wb, "Rooms", "Which room is which. Room numbers were not used as evidence. Photos are in the next sheet.",
                ["Physical room", *turn("Move-out label", "Move-in label"), "Result", "Score", "Evidence seen",
                 "Lead over next", "Why", "Matching photo pairs", "Your CSV says", "Your check", "Comment"], w)
    for k, m in enumerate(matches, 5):
        s = m.score
        _row(ws, k, [names[m.move_in, m.move_out], *turn(m.move_out or "(missing)", m.move_in or "(missing)"), m.status,
                     round(s.total, 2) if s else "-", round(s.coverage, 2) if s else "-",
                     round(m.lead, 2) if m.lead is not None else "-",
                     m.why + (f".\nLook {_pct(s.parts['appearance'])}, details {_pct(s.parts['geometry'])}, "
                              f"checklist facts {_pct(s.parts['checklist'])}"
                              + (f", Claude {_pct(s.parts['claude'])}" if "claude" in s.parts else "") if s else ""),
                     len(s.proof) if s else "-", run["reference"].get((m.move_in, m.move_out), "-"), None, None],
             w, 4, (11, 12))
    _verdict(ws, "K", 5, last_room, ["Correct", "Wrong", "Not sure"])
    ws.freeze_panes = "B5"

    # 3 ------------------------------------------------------------ Room photos
    ws = _sheet(wb, "Room photos", f"{first} on the left, {second.lower()} on the right. Same place?", None, [38, 38, 38, 38])
    r = 4
    for m in paired:
        ws.cell(r, 1, f"{names[m.move_in, m.move_out]}:  " + "  =  ".join(turn(f"move-out {m.move_out}", f"move-in {m.move_in}")) + f"   ({m.status})"
                ).font = Font(name=FONT, size=12, bold=True)
        r += 1
        pairs = run["pairs"][m.move_in, m.move_out]
        if not pairs:
            ws.cell(r, 1, "No photos to compare for this room.").font = Font(name=FONT, size=10)
            r += 2
        for k in range(0, len(pairs), 2):
            tall = 0
            for c, (so, si, text) in enumerate(pairs[k:k + 2]):
                for off, (s, side) in enumerate(turn((so, "Move-out"), (si, "Move-in")), 1):
                    x = ws.cell(r, c * 2 + off, f"{side} {s.name}" + (f"\n{text}" if off == 1 else "\n"))
                    x.font, x.alignment = Font(name=FONT, size=9), Alignment(wrap_text=True, vertical="top")
                    tall = max(tall, _picture(ws, f"{get_column_letter(c * 2 + off)}{r + 1}", s.path))
            ws.row_dimensions[r].height, ws.row_dimensions[r + 1].height = 27, tall * 0.75 + 8
            r += 2
        r += 1

    # 4 ------------------------------------------------------------------ Items
    w = [24, 34, 22, 22, 26, 46, 34, 24, 14, 26]
    ws = _sheet(wb, "Items", "Problems first. Use the filter arrows to see one room or one result.",
                ["Physical room", "Item", *turn(f"Move-out ({run['dates'][1]})", f"Move-in ({run['dates'][0]})"), "Result",
                 "Why", "Inspector notes", "Photos and PDF pages", "Your check", "Comment"], w)
    for k, x in enumerate(rows, 5):
        ph = [f"{t} photo {ranges(p)}" for t, p in turn(("out", x.photos_out), ("in", x.photos_in)) if p]
        ph += [f"{t} video" for t, v in turn(("out", x.videos_out), ("in", x.videos_in)) if v]
        _row(ws, k, [x.room, x.item, *turn(x.move_out, x.move_in), x.result, x.why, x.notes,
                     "\n".join(ph + [x.pages]), None, None], w, 5, (9, 10))
    ws.auto_filter.ref = f"A4:J{last_item}"
    _verdict(ws, "I", 5, last_item, ["Correct", "Wrong", "Not sure"])
    ws.freeze_panes = "C5"

    # 5 ------------------------------------------------------------ Photo check
    if run["findings"]:
        w = [24, 26, 24, 60, 20, 20, 12, 14]
        ws = _sheet(wb, "Photo check", "What Claude saw in the photos. Please confirm before acting on it.",
                    ["Physical room", "Item", "Finding", "What is visible", "Earlier photos", "Later photos",
                     "Certainty", "Your check"], w)
        for k, f in enumerate(run["findings"], 5):
            _row(ws, k, f + [None], w, None, (8,))
        _verdict(ws, "H", 5, 4 + len(run["findings"]), ["Correct", "Wrong", "Not sure"])
        ws.freeze_panes = "A5"

    # 6 ------------------------------------------------------------------ Notes
    w = [12, 18, 32, 60, 54, 8]
    ws = _sheet(wb, "Notes", "Everything the inspectors typed, and where it disagrees with their own checklist.",
                ["Report", "Filed under", "Item", "Note", "Disagrees with checklist", "Page"], w)
    for k, x in enumerate(run["notes"], 5):
        _row(ws, k, [x["side"], x["room"], x["item"], x["note"], x["clash"], x["page"]], w)

    # 7 ----------------------------------------------------------- Moved photos
    w = [12, 46, 30, 24, 60]
    ws = _sheet(wb, "Moved photos", "Photos filed under the wrong heading, and the room they were used for.",
                ["Report", "Photos", "Filed under", "Used for", "Why"], w)
    for k, x in enumerate(run["moved"], 5):
        _row(ws, k, ["Move-in" if x["side"] == "in" else "Move-out", ranges(x["photos"]), x["from"], x["to"], x["why"]], w)

    wb.save(out)
