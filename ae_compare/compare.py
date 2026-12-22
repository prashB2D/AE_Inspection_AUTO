"""Compare checklist lines of matched rooms. Fixed rules, no AI, nothing guessed."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from .parse import Item, Report

REPAIRED = "Problem no longer reported"
PENDING = "Problem in both"
NEW = "New problem"
HALF = "Problem in one report, other blank"
NOTED = "Note says problem, tick says fine"
GONE = "Present before, not recorded later"
ADDED = "Not recorded before, present later"
SAME = "No change"
BLANK = "Not enough information"
ERROR = "Checklist conflict"
CHANGED = "Answer changed"
ORDER = [NEW, NOTED, HALF, GONE, PENDING, ERROR, REPAIRED, ADDED, CHANGED, BLANK, SAME]


@dataclass
class Row:
    room: str
    move_in_room: str
    move_out_room: str
    item: str
    move_out: str
    move_in: str
    result: str
    why: str
    notes: str = ""
    photos_out: list[int] = field(default_factory=list)
    photos_in: list[int] = field(default_factory=list)
    pages: str = ""
    videos_out: list[str] = field(default_factory=list)
    videos_in: list[str] = field(default_factory=list)
    note_last: str = ""           # what the inspector typed in the later report
    action: str = ""              # for a new problem: Replace, Repair / fix, ... (see action())


def timeline(move_in: Report, move_out: Report, forced=None):
    """Which report came first decides what a difference means."""
    a, b = move_in.meta["conducted"], move_out.meta["conducted"]
    if forced in ("turnaround", "tenancy"):
        kind = forced
    elif not a or not b:
        raise ValueError("An inspection date is missing. Set the order with --order.")
    else:
        kind = "turnaround" if datetime.fromisoformat(b) < datetime.fromisoformat(a) else "tenancy"
    days = abs((datetime.fromisoformat(a) - datetime.fromisoformat(b)).days) if a and b else None
    return kind, days


def read_answer(label: str, answer: str, cfg, colour: str = ""):
    """-> (present yes/no/na/text/None, condition good/bad/unknown/None)

    The answer list in items.yaml comes first. Where it says nothing about the condition,
    Mitti's own colour for the answer decides (red = problem, green = fine), and for
    typed answers without a colour, problem words such as "not working" do.
    """
    a, low = answer.strip().lower(), label.lower()
    if not a:
        return None, None
    if any(w in low for w in cfg["problem_if_present"]):          # "Is there any seepage?" Yes / Present = bad
        cond = {"present": "bad", "yes": "bad", "not present": "good", "no": "good"}.get(a)
        return "na", cond or (colour if colour in ("good", "bad") else "unknown")
    if a in ("yes", "no") and any(w in low for w in cfg["yes_no_problem"]):
        return "na", "good" if a == "no" else "bad"
    hit = cfg["answers"].get(a)
    present = {True: "yes", False: "no"}.get(hit[0], hit[0]) if hit else "text"
    cond = hit[1] if hit else "unknown"
    if cond == "unknown" and colour in ("good", "bad"):
        cond = colour
    if cond == "unknown" and not hit and re.search(cfg["problem_words"], a):
        cond = "bad"
    return present, cond


def _number(text):
    m = re.search(r"\d+", text)
    return int(m[0]) if m else None


def classify(label, first: str, last: str, cfg, days, names, colours=("", "")):
    """first / last = answers in time order, colours likewise. Returns (result, reason)."""
    (p1, c1), (p2, c2) = read_answer(label, first, cfg, colours[0]), read_answer(label, last, cfg, colours[1])
    if p1 is None or p2 is None:
        who = " and ".join(n for n, p in zip(names, (p1, p2)) if p is None)
        return BLANK, f"Left blank at {who}"
    if label in cfg["fixed_features"] and {p1, p2} == {"yes", "no"}:
        if days is not None and days <= 30:
            return ERROR, f"Part of the building; it cannot appear or vanish in {days} days. One report is wrong"
        return ERROR, "Part of the building, so probably a recording mistake, unless it was altered. Check the photos"
    if first.strip().lower() == last.strip().lower():
        if c1 == c2 == "bad":
            return PENDING, f"Reported at {names[0]} and again at {names[1]}"
        return SAME, ""
    if re.search(cfg["count_items"], label.lower()):
        n1, n2 = _number(first), _number(last)
        if n1 is not None and n2 is not None:
            if n2 < n1:
                return NEW, f"{n1} at {names[0]}, only {n2} at {names[1]}"
            if n2 == n1:
                return SAME, ""
    if "text" in (p1, p2):
        if c2 == "bad":
            if c1 == "bad":
                return PENDING, f"Reported at {names[0]} and again at {names[1]}"
            return NEW, f"'{first}' at {names[0]}, problem at {names[1]}"
        if c1 == "bad" and c2 == "good":
            return REPAIRED, f"Problem at {names[0]}, fine at {names[1]}"
        return CHANGED, ""
    if p1 == "yes" and p2 == "no":
        return GONE, f"Recorded at {names[0]}, marked absent at {names[1]}. Check the photos"
    if p1 == "no" and p2 == "yes":
        if c2 == "bad":
            return NEW, f"Absent at {names[0]}; present with a problem at {names[1]}"
        return ADDED, f"Marked absent at {names[0]}. Added later, or missed by the inspector"
    if c1 == "bad" and c2 == "bad":
        return PENDING, f"Reported at {names[0]} and again at {names[1]}"
    if c1 == "bad" and c2 == "good":
        return REPAIRED, f"Problem at {names[0]}, fine at {names[1]}"
    if c1 == "bad":
        return BLANK, f"Problem at {names[0]}; condition not stated at {names[1]}"
    if c2 == "bad":
        return NEW, f"No problem recorded at {names[0]}, problem at {names[1]}"
    return SAME, ""


def _by_key(items: list[Item], cfg):
    out, n = {}, {}
    for i in items:
        key = cfg["same_item"].get(i.label, i.label)
        n[key] = n.get(key, 0) + 1
        out[(key, n[key])] = i
    return out


def note_text(item: Item, cfg):
    parts = list(item.notes)
    if item.label.lower() in cfg["text_items"] and item.answer:
        parts.insert(0, item.answer)
    t = " ".join(parts).strip()
    return "" if t.lower() in ("", "nothing", "storage") else t


def compare_rooms(name, a, b, kind, days, cfg, labels=("move-in", "move-out")) -> list[Row]:
    """a = room in the first report, b = the same room in the second. labels name the two reports."""
    rows, ia, ib = [], _by_key(a.items, cfg), _by_key(b.items, cfg)
    names = (labels[1], labels[0]) if kind == "turnaround" else tuple(labels)
    for key in list(dict.fromkeys([*ib, *ia])):
        label = key[0]
        if label in cfg["skip"] or label.lower() in cfg["text_items"]:
            continue
        x, y = ia.get(key), ib.get(key)
        ax, ay = x.answer if x else "", y.answer if y else ""
        if not ax and not ay:
            result, why = BLANK, "Left blank in both reports"
        elif x is None or y is None:
            result, why = BLANK, f"This line is only in the {labels[0] if x else labels[1]} report"
        else:
            first, last = (ay, ax) if kind == "turnaround" else (ax, ay)
            cols = (y.colour, x.colour) if kind == "turnaround" else (x.colour, y.colour)
            result, why = classify(label, first, last, cfg, days, names, cols)
        if result == BLANK:
            for side, it in ((labels[1], y), (labels[0], x)):
                if it and it.answer and read_answer(label, it.answer, cfg, it.colour)[1] == "bad":  # never bury a problem
                    result, why = HALF, f"Problem at {side}; the other report does not say"
        notes = "; ".join(f"{s}: {note_text(i, cfg)}" for s, i in ((labels[1], y), (labels[0], x))
                          if i and note_text(i, cfg))
        later = x if kind == "turnaround" else y
        rows.append(Row(name, a.label, b.label, label, ay or "(blank)", ax or "(blank)", result, why, notes,
                        y.photos if y else [], x.photos if x else [],
                        f"out p{y.page if y else '-'} / in p{x.page if x else '-'}",
                        y.videos if y else [], x.videos if x else [], note_text(later, cfg) if later else ""))
    return rows


def note_findings(report: Report, side: str, cfg) -> list[dict]:
    """Every free-text note, plus a flag when it disagrees with the checklist in the same room."""
    out = []
    for room in report.rooms:
        answers = {cfg["same_item"].get(i.label, i.label): i for i in room.items}
        for item in room.items:
            text = note_text(item, cfg)
            if not text:
                continue
            clash, about = [], []
            for word, labels in cfg["note_words"].items():
                if word not in text.lower():
                    continue
                for lab in labels:
                    if lab == item.label or lab not in answers:
                        continue
                    _, cond = read_answer(lab, answers[lab].answer, cfg, answers[lab].colour)
                    if cond == "good":
                        clash.append(f"{lab} is marked '{answers[lab].answer}'")
                        about.append(lab)
                    break
            out.append({"side": side, "room": room.label, "item": item.label, "page": item.page,
                        "note": text, "clash": "; ".join(dict.fromkeys(clash)), "about": about})
    return out


def use_notes(rows: list[Row], notes: list[dict], second="Move-out"):
    """A problem the inspector typed must not be listed as "No change" because the tick says fine.
    second = the side name the notes of the second report carry."""
    for n in notes:
        for x in rows:
            if x.item in n["about"] and n["room"] == (x.move_out_room if n["side"] == second else x.move_in_room):
                if x.result not in (NEW, PENDING):
                    x.result, x.why = NOTED, f"Typed at {n['side'].lower()} (page {n['page']}): {n['note']}"


# What has to be done about a new problem. First rule that fits wins; order matters.
ACTIONS = ["Replace", "Repair / fix", "Not working", "Service", "Missing / not handed over",
           "Painting", "Cleaning", "Payment due", "Check by hand"]


def action(label: str, answer: str, note: str = "", count_items: str = "quantity") -> str:
    """'Need Replacement' -> Replace, 'Wall Painting: Required' -> Painting, and so on. Fixed word rules."""
    lab, t = label.lower(), f"{answer} {note}".lower()
    if re.search(r"paint|polish", lab):
        return "Painting"
    if re.search(r"clean|debris", lab):
        return "Cleaning"
    if re.search(r"\bfees?\b|charges|payment|\bdues?\b|\brent\b", lab) or re.search(r"unpaid|\bdue\b", t):
        return "Payment due"
    if re.search(r"replac", t):
        return "Replace"
    if re.search(r"not\s*working|not\s*on(ing)?\b|not turning on|\bdead\b", t):
        return "Not working"
    if re.search(r"servic", t):
        return "Service"
    if (re.search(r"missing|not available|not handed|\blost\b", t) or "missing" in lab
            or re.search(count_items, lab)):
        return "Missing / not handed over"
    if re.search(r"repair|\bfix|broken|damage|crack|loose|shak|worn|leak|noise|\btie|stain|torn|scratch|chip", t):
        return "Repair / fix"
    if re.search(r"seepage|leak|grouting", lab):         # "Is there any seepage?" Yes
        return "Repair / fix"
    return "Check by hand"
