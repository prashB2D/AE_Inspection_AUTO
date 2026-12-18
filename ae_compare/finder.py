"""Find a flat's inspections by name, however the staff typed it, and pick the pair to compare.

Names look like "SNN Raj Greenbay / D2 901 final moveout inspection": the part before " / "
is the site, the rest is free text. The flat code may be written "D1004", "D1 004", "D1-004",
"D/1004" or glued to other words ("D1004moveout"). No AI: fixed rules that can be tested.

The rule for the pair: the latest move-out, with the latest move-in BEFORE it. Renewals,
half-yearly visits and the next tenant's move-in are shown but never picked.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime

# words that describe the visit, not the flat
STOP = {"MOVE", "MOVED", "MOVING", "IN", "OUT", "MOVEIN", "MOVEOUT", "FINAL", "INSPECTION", "INSPECTIONS",
        "INSP", "INS", "CHECK", "CHECKIN", "CHECKOUT", "PRE", "POST", "RENEWAL", "HALF", "YEARLY", "HALFYEARLY",
        "QUARTERLY", "ANNUAL", "PERIODIC", "MONTHLY", "ROUTINE", "VISIT", "REPORT", "HANDOVER", "FLAT", "NO",
        "NUMBER", "UNIT", "APT", "APARTMENT", "VILLA", "HOUSE", "TENANT", "OWNER", "THE", "OF", "AND", "FOR",
        "BHK", "INSPECT", "VACATING", "VACATE", "EXIT", "ENTRY", "NEW", "OLD", "AE", "TOWER", "BLOCK", "COPY",
        "REDO", "REVISED", "DRAFT", "TEST"}
MONTHS = {"JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "SEPT", "OCT", "NOV", "DEC"}


def tokens(text: str) -> list[str]:
    """Upper-case letter runs and digit runs: 'D2 901-final' -> D, 2, 901, FINAL."""
    return re.findall(r"[A-Z]+|\d+", (text or "").upper())


def compact(text: str) -> str:
    """Remove everything that is not a letter or digit: 'D1 - 004' -> 'D1004'."""
    return "".join(tokens(text))


def split_name(name: str) -> tuple[str, str]:
    """'Site / flat text' -> (site, flat text). Only a slash with a space beside it separates the site,
    so 'D/1004' stays part of the flat text. Names without one have no site part."""
    parts = re.split(r"\s/\s?|\s?/\s", name or "", maxsplit=1)
    return (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else ("", (name or "").strip())


def flat_code(text: str) -> str:
    """Best guess of the flat code inside free text: the tokens that are not visit words or dates."""
    t = tokens(text)
    keep = [x for x in t if x not in STOP and x not in MONTHS]
    # a date such as 05/10/2025 or 2025 is not part of a flat code
    keep = [x for x in keep if not (x.isdigit() and len(x) == 4 and x.startswith("20"))]
    return "".join(keep)


def parse_query(q: str) -> tuple[list[str], str]:
    """'Greenbay D1 004' -> (['GREENBAY'], 'D1004'). Words of 3+ letters that are not attached to a
    digit are taken as site words; everything else forms the flat code."""
    site, flat = [], []
    for part in re.split(r"[\s,]+", (q or "").upper().strip()):
        if not part:
            continue
        if re.fullmatch(r"[A-Z]{3,}", part) and part not in STOP:
            site.append(part)
        elif part not in STOP:
            flat += tokens(part)
    return site, "".join(flat)


def window_match(text: str, key: str) -> bool:
    """True if some run of neighbouring tokens joins to exactly `key`.
    Token edges keep 'D29' from matching 'D2901', and allow 'D1 004' to match 'D1004'."""
    if not key:
        return False
    t = tokens(text)
    for i in range(len(t)):
        s = ""
        for j in range(i, min(i + 6, len(t))):
            s += t[j]
            if s == key:
                return True
            if len(s) >= len(key) or not key.startswith(s):
                break
    return False


def edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


MOVE_OUT = re.compile(r"move\s*[-_.]?\s*out|moving\s*out|moved\s*out|vacat|check\s*[-_]?\s*out|exit\s*insp")
# 'move in' must end there or run into 'insp...': 'move inspection' is not a move-in
MOVE_IN = re.compile(r"(?:move|moving|moved|check)\s*[-_.]?\s*in(?=[^a-z]|$|insp)")
OTHER = [("renewal", r"renew"), ("half-yearly", r"half\s*[-_]?\s*year|semi|6\s*month"),
         ("quarterly", r"quarter"), ("annual", r"annual|yearly"), ("handover", r"handover|hand\s*over"),
         ("periodic", r"periodic|routine|monthly")]


DURING = {"Renewal", "Half-yearly", "Quarterly", "Annual", "Periodic"}   # visits while a tenant lives there


def classify(rec: dict) -> dict:
    """-> {'kind': move-in | move-out | other, 'final': bool, 'label': str, 'from': where it was read}.
    The report's own 'Inspection Type' answer wins over the name, because staff type names freely."""
    for text, source in ((rec.get("type_text") or "", "Inspection Type field"), (rec.get("name") or "", "name")):
        low = text.lower()
        if not low.strip():
            continue
        out_, in_ = bool(MOVE_OUT.search(low)), bool(MOVE_IN.search(low))
        final = bool(re.search(r"\bfinal\b", low))
        pre = bool(re.search(r"\bpre\b|\bpre[-_\s]?move", low))
        if out_ and not in_:
            return {"kind": "move-out", "final": final and not pre, "pre": pre,
                    "label": ("Final move-out" if final else "Pre move-out" if pre else "Move-out"), "from": source}
        if in_ and not out_:
            return {"kind": "move-in", "final": False, "pre": False, "label": "Move-in", "from": source}
        for label, pat in OTHER:
            if re.search(pat, low):
                return {"kind": "other", "final": False, "pre": False, "label": label.capitalize(), "from": source}
        if out_ and in_ and source == "name":
            continue                                   # unclear name; nothing better to read
    return {"kind": "other", "final": False, "pre": False, "label": "Type not written", "from": "name"}


def when(rec) -> datetime | None:
    for k in ("conducted", "date_started", "created_at"):
        v = rec.get(k)
        if v:
            try:
                return datetime.fromisoformat(str(v).replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                pass
    return None


def search(records: list[dict], query: str) -> dict:
    """Group the matching inspections by (site, flat) and pick the pair in each group."""
    site_words, key = parse_query(query)
    if not site_words and len(key) < 2:
        return {"query": query, "key": key, "groups": [], "message": "Type a flat number, for example D1004"}
    seen, recs = set(), []
    for r in records:                       # the same inspection can come from Mitti and a downloaded PDF
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        site, rest = split_name(r.get("name", ""))
        site = r.get("site") or site
        recs.append({**r, "site": site, "flat_text": r.get("flat_text") or rest})

    def site_ok(r):
        s = compact(r["site"] or r.get("name", ""))
        return all(w in s for w in site_words)

    exact, close, sites = [], [], set()
    for r in recs:
        if not site_ok(r):
            continue
        if not key:
            exact.append((r, flat_code(r["flat_text"]) or "(no flat number)"))
        elif window_match(r["flat_text"], key) or window_match(r.get("name", ""), key):
            exact.append((r, key))
            sites.add(compact(r["site"]))
        else:
            code = flat_code(r["flat_text"])
            if code and len(key) >= 4 and edit_distance(code, key) <= 1:
                close.append((r, code))
    message = ""
    hits = exact
    if key and not exact and close:
        hits, message = close, f"No inspection is named exactly {key}. These names are one letter or digit away; check before comparing."
    groups = defaultdict(list)
    for r, code in hits:
        groups[compact(r["site"]), code].append(r)
    # inspections at the same site whose flat field was left empty: the staff may have forgotten it
    unnamed = defaultdict(list)
    if key:
        for r in recs:
            if compact(r["site"]) in sites and not flat_code(r["flat_text"]):
                unnamed[compact(r["site"])].append(r)
    out = []
    for (skey, code), rs in groups.items():
        site = Counter(r["site"] for r in rs).most_common(1)[0][0]
        out.append(pick(site, code, rs, unnamed.get(skey, [])))
    out.sort(key=lambda g: (g["pair"] is None, -(g["latest"] or 0)))
    if not out and not message:
        message = f"Nothing found for {query!r}."
    return {"query": query, "key": key, "site_words": site_words, "groups": out, "message": message}


def pick(site, code, rs, unnamed):
    rows = []
    for r in rs + unnamed:
        c, d = classify(r), when(r)
        rows.append({"id": r["id"], "name": r.get("name", ""), "date": d.isoformat() if d else None,
                     "date_text": d.strftime("%d %b %Y, %I:%M %p") if d else "date unknown",
                     "kind": c["kind"], "label": c["label"], "final": c["final"], "read_from": c["from"],
                     "source": r.get("source", ""), "unnamed": r in unnamed, "role": "", "note": ""})
    rows.sort(key=lambda x: x["date"] or "", reverse=True)
    named = [x for x in rows if not x["unnamed"]]
    ins = [x for x in named if x["kind"] == "move-in" and x["date"]]
    outs = [x for x in named if x["kind"] == "move-out" and x["date"]]
    stay = [x for x in named if x["kind"] == "other" and x["date"] and x["label"] in DURING]
    pair, why, skipped = None, [], {}

    def next_in(d):
        return min((x["date"] for x in ins if x["date"] > d), default="9999")

    # The latest move-out that really ended a tenancy. A move-out that is not marked final and is
    # followed by a renewal or half-yearly visit (with no new move-in in between) was not the end.
    mo = None
    for x in outs:                                          # newest first
        later = [y for y in stay if x["date"] < y["date"] < next_in(x["date"])]
        if later and not x["final"]:
            skipped[x["id"]] = later[0]                    # latest visit after it
            continue
        mo = x
        break
    current = ins[0] if ins else None
    if current and (not mo or mo["date"] < current["date"]):
        last = next((y for y in named if y["date"] and y["date"] > current["date"]), None)
        why.append(f"The tenant who moved in on {current['date_text']} has no final move-out yet"
                   + (f" (latest visit: {last['label'].lower()} on {last['date_text']})" if last else "")
                   + (". Picked the last tenancy that ended." if mo else "."))
    if not mo:
        why.append("No move-out that ended a tenancy. Pick the two reports by hand." if outs else
                   "No move-out inspection found for this flat. Pick the two reports by hand.")
    else:
        if not mo["final"]:
            why.append(f"The move-out used ({mo['date_text']}) is not marked 'final'. Check that it is the last one.")
        before = [x for x in ins if x["date"] < mo["date"]]
        mi = before[0] if before else None
        ended = [x for x in outs if mi and mi["date"] < x["date"] < mo["date"] and x["final"]]
        if ended:
            why.append(f"The move-in before it ({mi['date_text']}) belongs to an older tenancy: there is a final "
                       f"move-out on {ended[0]['date_text']} in between. Pick the move-in by hand.")
            mi = None
        elif not mi:
            prev = next((x for x in outs if x["date"] < mo["date"]), None)
            why.append(f"No move-in inspection in Mitti for the tenancy that ended on {mo['date_text']}"
                       + (f" (the tenancy before it ended on {prev['date_text']})" if prev else "")
                       + ". Pick the move-in by hand.")
        mo["role"] = "move-out"
        if mi:
            mi["role"] = "move-in"
            pair = {"move_in": mi["id"], "move_out": mo["id"]}
        start_d = mi["date"] if mi else ""
        for x in rows:
            if x["role"]:
                continue
            if x["unnamed"]:
                x["note"] = "No flat number written. Same site; could be this flat"
            elif x["id"] in skipped:
                v = skipped[x["id"]]
                x["note"] = f"Not the end of the tenancy: {v['label'].lower()} on {v['date_text'][:11]} came after it. Not used"
            elif not x["date"]:
                x["note"] = "Date unknown. Not used"
            elif x["date"] > mo["date"]:
                x["note"] = ("Next tenant's move-in (after the move-out). Not used" if x["kind"] == "move-in"
                             else "After the move-out used. Not used")
            elif x["kind"] == "move-in":
                x["note"] = "Older tenancy. Not used"
            elif x["kind"] == "move-out" and x["date"] > start_d and not x["final"]:
                x["note"] = "Earlier move-out in the same tenancy. The latest one is used"
            elif x["kind"] == "move-out":
                x["note"] = "Older tenancy. Not used"
            elif start_d and x["date"] > start_d:
                x["note"] = "During the tenancy. Not used"
            else:
                x["note"] = "Older tenancy. Not used"
    latest = max((datetime.fromisoformat(x["date"]).timestamp() for x in rows if x["date"]), default=None)
    return {"site": site, "flat": code, "rows": rows, "pair": pair, "why": why, "latest": latest}
