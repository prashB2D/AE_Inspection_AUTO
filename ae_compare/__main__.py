"""./compare D2901   (reads the two PDFs in inputs/D2901)"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import sys
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import yaml
from dotenv import load_dotenv

from . import compare as C
from . import excel, matching, vision
from .features import DeepMatcher, Shot, Sift, embed
from .media import fetch_videos, sharpest_frames
from .parse import export_photos, parse_report

ROOT = Path(__file__).resolve().parent.parent


def say(*a):
    print(*a, flush=True)


def find_reports(flat):
    """The folder holds one move-in and one move-out PDF, under any file names. The report itself says which is which."""
    folder = ROOT / "inputs" / flat
    if not folder.is_dir():
        have = ", ".join(sorted(p.name for p in (ROOT / "inputs").iterdir() if p.is_dir())) or "none yet"
        sys.exit(f"Stopped: there is no folder {folder}\nMake it and put the two PDFs inside. Folders I can see: {have}")
    found = {"move-in": [], "move-out": []}
    for f in sorted(p for p in folder.iterdir() if p.suffix.lower() == ".pdf" and not p.name.startswith(".")):
        r = parse_report(f)
        kind = re.sub(r"[^a-z]", "", r.meta["inspection_type"].lower() or f.name.lower())
        side = "move-out" if "moveout" in kind else "move-in" if "movein" in kind else None
        if side is None:
            sys.exit(f"Stopped: {f.name} does not say whether it is a move-in or a move-out report.")
        say(f"     {side:8} = {f.name}  ({r.meta['conducted_raw']})")
        found[side].append((f, r))
    for side, got in found.items():
        if len(got) != 1:
            names = "".join(f"\n  {f.name}  ({r.meta['conducted_raw']})" for f, r in got)
            sys.exit(f"Stopped: {folder} must hold exactly one {side} report, but has {len(got)}.{names}")
    return found["move-in"][0][1], found["move-out"][0][1]


def forget_old_photos(report, folder):
    """Photos saved from a different PDF must never mix with this one."""
    mark = folder / "from.txt"
    if folder.exists() and (not mark.exists() or mark.read_text() != report.sha256):
        shutil.rmtree(folder)
    folder.mkdir(parents=True, exist_ok=True)
    mark.write_text(report.sha256)


def build_shots(report, side, work):
    forget_old_photos(report, work / side)
    photos = export_photos(report, work / side / "photos")
    videos = fetch_videos(report.video_urls, work / side / "videos", report.warnings)
    shots = []
    for room in report.rooms:
        for item in room.items:
            shots += [Shot(f"{side}:{n}", side, room.label, item.label, photos[n], n, report.photo_pages[n])
                      for n in item.photos if n in photos]
            for v in item.videos:
                if v in videos:
                    shots += [Shot(f"{side}:v:{f.stem}", side, room.label, item.label, f, None, item.page)
                              for f in sharpest_frames(videos[v], work / side / "frames", 4)]
    return shots, len(videos)


def spread(idx, E, k):
    """k pictures that differ from each other as much as possible."""
    if len(idx) <= k:
        return list(idx)
    chosen = [idx[int(np.argmax(E[idx] @ E[idx].mean(0)))]]
    while len(chosen) < k:
        far = (E[idx] @ E[chosen].T).max(1)
        chosen.append(idx[int(np.argmin(far))])
    return sorted(chosen)


def claude_rooms(client, rooms_in, rooms_out, kinds, shots, E, per_room):
    """Ask once per kind of room, with the labels hidden. -> {(in, out): 0..1}"""
    votes, why = {}, {}
    for kind in dict.fromkeys(kinds.values()):
        A = [r.label for r in rooms_in if kinds["in", r.label] == kind]
        B = [r.label for r in rooms_out if kinds["out", r.label] == kind]
        if not A or not B or len(A) + len(B) < 3:
            continue
        pick = lambda sd, l: [shots[i] for i in spread(
            [i for i, s in enumerate(shots) if s.side == sd and s.room == l], E, per_room)]
        # reversed order on one side, so position gives no hint either
        na = {f"A{i}": l for i, l in enumerate(A, 1)}
        nb = {f"B{i}": l for i, l in enumerate(reversed(B), 1)}
        res = client.match_rooms({k: pick("in", l) for k, l in na.items()}, {k: pick("out", l) for k, l in nb.items()})
        for a in A:
            for b in B:
                votes[a, b] = 0.0
        for p in res.pairs:
            if p.room_a in na and p.room_b in nb:
                votes[na[p.room_a], nb[p.room_b]] = {"certain": 1.0, "likely": 0.8, "unsure": 0.5}[p.certainty]
                why[na[p.room_a], nb[p.room_b]] = p
    return votes, why


def room_names(matches):
    return {(m.move_in, m.move_out): (m.move_in if m.move_in == m.move_out else
                                      f"{m.move_in or m.move_out} ({'move-in' if m.move_in else 'move-out'} name)")
            for m in matches}


def read_reference(path):
    """Your hand-made answer sheet. Read only after matching is finished."""
    ref = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            a, b = row["Move-in label"].strip(), row["Move-out label"].strip()
            ref[None if a == "(missing)" else a] = None if b == "(missing)" else b
    return ref


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ae_compare", description="Compare two inspection reports of one property.")
    ap.add_argument("flat", help="folder name inside inputs/, for example D2901")
    ap.add_argument("--order", choices=["turnaround", "tenancy"], help="override the date order")
    ap.add_argument("--reference", help="CSV with the correct matches, only used to score the result")
    ap.add_argument("--no-claude", action="store_true")
    ap.add_argument("--max-usd", type=float, default=5.0, help="stop asking Claude after this much (default 5)")
    ap.add_argument("--fast", action="store_true", help="skip the slow DISK/LightGlue matcher")
    o = ap.parse_args(argv)
    warnings.filterwarnings("ignore")
    load_dotenv(ROOT / ".env")
    flat = o.flat.rstrip("/").split("/")[-1]
    name = re.sub(r"[^\w-]", "_", flat)
    cfg = yaml.safe_load((ROOT / "config/settings.yaml").read_text())
    items = yaml.safe_load((ROOT / "config/items.yaml").read_text())
    work, cache = ROOT / "work" / name, ROOT / "work" / "cache"

    say("1/6 Reading both PDFs")
    a, b = find_reports(flat)
    if a.meta["unit"] and b.meta["unit"] and a.meta["unit"] != b.meta["unit"]:
        sys.exit(f"Stopped: these are different flats ({a.meta['unit']} and {b.meta['unit']}).")
    if a.meta["site"] != b.meta["site"]:
        sys.exit(f"Stopped: these are different sites ({a.meta['site']} and {b.meta['site']}).")
    order, days = C.timeline(a, b, o.order)

    say("2/6 Photos and videos")
    sa, va = build_shots(a, "in", work)
    sb, vb = build_shots(b, "out", work)
    shots = sa + sb
    E = embed(shots, cache / "dino")
    rin = [r for r in a.rooms if matching.is_place(r, cfg)]
    rout = [r for r in b.rooms if matching.is_place(r, cfg)]
    kinds = {("in", r.label): matching.kind_of(r, cfg) for r in rin}
    kinds |= {("out", r.label): matching.kind_of(r, cfg) for r in rout}

    deep = None if o.fast else DeepMatcher(cache / "disk")

    def details(pairs, deep_pairs=None):
        """Matching physical details per photo pair; only counts that pass the threshold."""
        out = sift_details(pairs, shots, cache)
        if deep:
            use = pairs if deep_pairs is None else deep_pairs
            got = deep.match([(shots[i].path, shots[j].path) for i, j in use],
                             lambda n, t: say(f"     detail check {n}/{t}") if n % 200 == 0 else None)
            for i, j in use:
                n = got[shots[i].path, shots[j].path]
                if n >= cfg["matching"]["min_inliers_deep"]:
                    out[i, j] = max(out[i, j], n)
        return {k: n if n >= cfg["matching"]["min_inliers"] else 0 for k, n in out.items()}

    say("3/6 Looking for misfiled photos")
    moved = matching.refile(shots, E, kinds, cfg, details)

    say("4/6 Matching rooms")
    pairs = matching.candidate_pairs(shots, E, kinds, cfg)
    found = details(pairs, best_for_deep(pairs, shots, E, cfg["matching"]["deep_per_room_pair"]))
    limits, findings, votes, client = [], [], None, None
    if o.no_claude or not vision.available():
        limits.append(("Claude photo check not run", "No API key was found" if not o.no_claude else "Switched off for this run"))
    else:
        try:
            client = vision.Claude(cfg["claude"], cache / "claude", o.max_usd)
            votes, _ = claude_rooms(client, rin, rout, kinds, shots, E, cfg["claude"]["max_photos_per_room"])
        except Exception as e:
            limits.append(("Claude room check failed", f"{type(e).__name__}: {str(e)[:200]}"))
            votes = None
    scores = matching.score_rooms(rin, rout, shots, E, found, kinds, cfg, votes)
    matches = matching.assign(rin, rout, scores, kinds, cfg)
    names = room_names(matches)

    say("5/6 Comparing items")
    rows = []
    for m in matches:
        if m.move_in and m.move_out:
            rows += C.compare_rooms(names[m.move_in, m.move_out], a.room(m.move_in), b.room(m.move_out), order, days, items)
    ga, gb = ([r for r in rep.rooms if r.label.lower() == "miscellaneous"] for rep in (a, b))
    if ga and gb:
        rows += C.compare_rooms("Whole flat", ga[0], gb[0], order, days, items)
    if client:
        for m in matches:
            if not (m.move_in and m.move_out) or m.status == matching.REVIEW:
                continue
            side = {sd: [shots[i] for i in spread([i for i, s in enumerate(shots) if s.side == sd and s.room == l],
                                                  E, cfg["claude"]["max_photos_per_room"])]
                    for sd, l in (("in", m.move_in), ("out", m.move_out))}
            early, late = ("out", "in") if order == "turnaround" else ("in", "out")
            nm = names[m.move_in, m.move_out]
            check = [{"item": x.item, "first": x.move_out if early == "out" else x.move_in,
                      "last": x.move_in if early == "out" else x.move_out} for x in rows if x.room == nm]
            try:
                res = client.check_room(side[early], side[late], check)
                findings += [[nm, f.item, f.kind.replace("_", " "), f.what_is_visible, ", ".join(f.earlier_photos),
                              ", ".join(f.later_photos), f.certainty] for f in res.findings]
            except Exception as e:
                limits.append((f"Claude check failed: {nm}", f"{type(e).__name__}: {str(e)[:200]}"))
        say(f"     Claude cost this run: ${client.spent:.2f}")
    notes = C.note_findings(b, "Move-out", items) + C.note_findings(a, "Move-in", items)
    C.use_notes(rows, notes)
    rows.sort(key=lambda x: C.ORDER.index(x.result))

    reference = {}
    if o.reference:
        ref = read_reference(o.reference)
        good = 0
        for m in matches:
            if m.move_in in ref:
                want, ok = ref[m.move_in], ref[m.move_in] == m.move_out
                good += ok
                reference[m.move_in, m.move_out] = ("Same" if ok else f"Different: {want or '(missing)'}")
        say(f"     Agrees with your CSV on {good} of {len(ref)} rooms")

    say("6/6 Writing Excel")
    look = [[f"{len(x['photos'])} {'move-in' if x['side'] == 'in' else 'move-out'} photos under the wrong heading",
             f"Photos {excel.ranges(x['photos'])} are filed under {x['from']} but show {x['to']}. Used for {x['to']} here."]
            for x in moved if "look like a" in x["why"]]
    look += [[f"{names[m.move_in, m.move_out]}: {m.status.lower()}", m.why] for m in matches
             if m.status in (matching.REVIEW, matching.NONE)]
    for side, word in (("out", "move-out"), ("in", "move-in")):
        by = {}
        for s in shots:
            if s.side == side and s.number and not s.room and s.filed.lower() != "miscellaneous":
                by.setdefault(s.filed, []).append(s.number)
        for filed, nums in by.items():
            look.append([f"{len(nums)} {word} photos not placed in any room",
                         f"Photos {excel.ranges(nums)}, filed under {filed}. Look at them by hand; they may show damage."])
    clash = sum(1 for n in notes if n["clash"])
    if clash:
        look.append([f"{clash} notes disagree with the checklist", "The inspector typed a problem but ticked the item as fine. See Notes."])
    out = ROOT / "output" / f"{name}_comparison.xlsx"
    if out.exists():                            # it may hold your "Your check" marks
        kept = out.parent / "old" / f"{name}_{datetime.fromtimestamp(out.stat().st_mtime):%Y-%m-%d_%H%M%S}.xlsx"
        kept.parent.mkdir(parents=True, exist_ok=True)
        out.rename(kept)
        say(f"     Your previous result was kept as {kept.relative_to(ROOT)}")
    d = [datetime.fromisoformat(r.meta["conducted"]).strftime("%d %b %Y") if r.meta["conducted"] else "?" for r in (a, b)]
    turn = order == "turnaround"
    excel.write(out, {
        "move_in": a, "move_out": b, "matches": matches, "names": names, "rows": rows, "notes": notes, "moved": moved,
        "findings": findings, "reference": reference, "dates": d, "videos": (va, vb), "attention": look,
        "lost_photos": [w for r in (a, b) for w in r.warnings if "could not save" in w],
        "in_first": not turn,
        "headline": f"{a.meta['site']}, {a.meta['unit']}: " + (f"move-out {d[1]} compared with move-in {d[0]}" if turn
                                                               else f"move-in {d[0]} compared with move-out {d[1]}"),
        "order_text": (f"The move-in is {days} days AFTER the move-out, so this is the next move-in. "
                       "It shows what changed between tenants, not what a tenant damaged") if turn else
                      f"The move-out is {days} days after the move-in, so this shows what changed during the stay",
        "meaning": {C.NEW: "Fine or absent in the first report, a problem in the second",
                    C.NOTED: "The inspector typed a problem in the notes but ticked the item as fine",
                    C.HALF: "Cannot tell if it is new. Check the photos",
                    C.GONE: "Check the photos: it may be missing, or the inspector may have skipped it",
                    C.PENDING: "Still open", C.ERROR: "A fixed part of the building was recorded differently. Probably a recording mistake; confirm",
                    C.REPAIRED: "The later checklist says fine. That is a tick, not proof of repair; confirm with the photos", C.ADDED: "New, or missed the first time",
                    C.CHANGED: "Different text", C.BLANK: "Blank in at least one report. Not treated as damage",
                    C.SAME: "Same answer"},
        "limits": limits + [
            ("Who is responsible", "Not decided here. Two reports cannot show who caused a problem"),
            ("Scores", "They rank the evidence. They are not a tested chance of being right")],
        "pairs": {(m.move_in, m.move_out): show_pairs(m, shots, E) for m in matches if m.move_in and m.move_out}})
    counts = {k: sum(1 for r in rows if r.result == k) for k in C.ORDER}
    (work / "result.json").write_text(json.dumps({
        "excel": str(out.relative_to(ROOT)), "dates": {"in": d[0], "out": d[1]},
        "pdfs": {"move_in": str(Path(a.path).resolve().relative_to(ROOT)),
                 "move_out": str(Path(b.path).resolve().relative_to(ROOT))},
        "site": a.meta["site"], "unit": a.meta["unit"] or b.meta["unit"],
        "items": {k: v for k, v in counts.items() if v},
        "problems": [{"room": r.room, "item": r.item, "result": r.result, "move_in": r.move_in,
                      "move_out": r.move_out, "notes": r.notes} for r in rows if r.result in (C.NEW, C.NOTED, C.HALF, C.GONE)],
        "look_first": look,
        "order": order, "days": days, "moved": moved,
        "matches": [{"in": m.move_in, "out": m.move_out, "status": m.status, "lead": m.lead,
                     "score": m.score and m.score.total, "coverage": m.score and m.score.coverage,
                     "parts": m.score and m.score.parts, "verified_pairs": m.score and len(m.score.proof)} for m in matches],
        "warnings": {"in": a.warnings, "out": b.warnings}}, indent=1, default=float))
    for m in matches:
        s = m.score
        say(f"  {str(m.move_out):13} = {str(m.move_in):13} {m.status:22}" + (
            f" score {s.total:.2f} seen {s.coverage:.2f} lead {m.lead if m.lead is None else round(m.lead, 2)} photo pairs {len(s.proof)}"
            if s else f" {m.why}"))
    say("Saved", out)


def best_for_deep(pairs, shots, E, per_room):
    by = {}
    for i, j in pairs:
        by.setdefault((shots[i].room, shots[j].room), []).append((float(E[i] @ E[j]), i, j))
    return [(i, j) for v in by.values() for _, i, j in sorted(v, reverse=True)[:per_room]]


def sift_details(pairs, shots, cache):
    f = cache / "sift.json"
    known = json.loads(f.read_text()) if f.exists() else {}
    sift, out, ids = Sift(), {}, {}

    def key(p):
        if p not in ids:
            ids[p] = hashlib.sha256(p.read_bytes()).hexdigest()[:20]
        return ids[p]
    for i, j in pairs:
        k = f"{key(shots[i].path)}-{key(shots[j].path)}"
        if k not in known:
            known[k] = sift.inliers(shots[i].path, shots[j].path)
        out[i, j] = known[k]
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(known))
    return out


def show_pairs(m, shots, E, n=6):
    """Photo pairs for the side-by-side sheet: proven ones first, then best look-alikes."""
    out, ua, ub = [], set(), set()
    for i, j, k in (m.score.proof if m.score else []):
        out.append((shots[j], shots[i], f"{k} matching details"))
        ua.add(i), ub.add(j)
    if len(out) < n:
        ia = [i for i, s in enumerate(shots) if s.side == "in" and s.room == m.move_in and i not in ua]
        ib = [i for i, s in enumerate(shots) if s.side == "out" and s.room == m.move_out and i not in ub]
        if ia and ib:
            S = E[ia] @ E[ib].T
            for f in np.argsort(-S, axis=None):
                x, y = np.unravel_index(f, S.shape)
                if ia[x] in ua or ib[y] in ub:
                    continue
                ua.add(ia[x]), ub.add(ib[y])
                out.append((shots[ib[y]], shots[ia[x]], "Looks similar, not proven"))
                if len(out) >= n:
                    break
    return out[:n]


if __name__ == "__main__":
    main()
