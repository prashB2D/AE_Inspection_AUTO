"""Decide which move-in room is which move-out room.

Room names and numbers are never used as evidence. They are only used to know the
KIND of room (bedroom, bathroom ...) and to show the result.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np
from scipy.optimize import linear_sum_assignment

from .features import Shot

ACCEPT, REVIEW, ONLY, NONE = "Accepted", "Please check", "Only one of its kind", "No match"


def kind_of(room, cfg) -> str:
    for text in (room.label.lower(), room.section.lower()):
        for kind, words in cfg["room_types"].items():
            if any(w in text for w in words):
                return kind
    return "unknown"


def is_place(room, cfg) -> bool:
    return not any(w in room.label.lower() for w in cfg["not_rooms"])


def top_mean(v, k=3):
    v = np.sort(np.asarray(v))[::-1][:k]
    return float(v.mean()) if len(v) else -1.0


def refile(shots: list[Shot], E, kinds, cfg, details=None) -> list[dict]:
    """Find photos under the wrong heading and give them to the right room.

    kinds: {(side, label): kind} for real places only.
    Photos under a room heading move only as a batch (one checklist line, 3+ photos):
    single odd-looking photos are common, misfiled batches are not chance.
    details(pairs) -> {pair: matching details}, used to tell similar rooms apart.
    """
    c, log = cfg["refile"], []
    S = E @ E.T
    members = defaultdict(list)
    for i, s in enumerate(shots):
        s.room, s.moved = (s.filed if (s.side, s.filed) in kinds else ""), ""
        if s.room:
            members[s.side, s.room].append(i)

    def affinity(i, side, label, skip=()):
        idx = [j for j in members[side, label] if j != i and j not in skip]
        return top_mean(S[i, idx]) if idx else -1.0

    batches = defaultdict(list)
    for i, s in enumerate(shots):
        if s.room and s.number:
            batches[s.side, s.filed, s.item].append(i)
    moves = []
    for (side, label, item), idx in batches.items():
        if len(idx) < 3:
            continue
        own, other = kinds[side, label], "out" if side == "in" else "in"
        votes = defaultdict(list)               # kind -> how much each photo looks like it
        for kind in set(kinds.values()):
            labs = [l for (sd, l), k in kinds.items() if sd == other and k == kind and members[sd, l]]
            if labs:
                votes[kind] = [max(affinity(i, other, l) for l in labs) for i in idx]
        if own not in votes:
            continue
        if len(members[side, label]) - len(idx) < c["keep_at_least"]:
            continue                            # never empty a room: when all its photos look odd, the heading wins
        best = max(votes, key=lambda k: np.median(votes[k]))
        lead = float(np.median(votes[best]) - np.median(votes[own]))
        if best == own or np.median(votes[best]) < c["min_similarity"] or lead < c["min_lead"]:
            continue
        # which room of that kind, judged only inside the same report
        targets = [l for (sd, l), k in kinds.items() if sd == side and k == best and members[sd, l]]
        if targets:
            fit = {l: (0, float(np.median([affinity(i, side, l) for i in idx]))) for l in targets}
            if details and len(targets) > 1:
                # tiles and fittings that physically line up beat a general likeness
                pairs = {l: sorted({(i, j) for j in members[side, l]
                                    for i in sorted(idx, key=lambda i: -S[i, j])[:4]}) for l in targets}
                found = details([p for v in pairs.values() for p in v])
                fit = {l: (sum(found[p] for p in pairs[l]) / len(pairs[l]), fit[l][1]) for l in targets}
            moves.append((idx, side, label, item, max(fit, key=fit.get), best, lead))
    for idx, side, label, item, to, kind, lead in moves:
        for i in idx:
            shots[i].room = to
            shots[i].moved = f"filed under {label} / {item}, but shows a {kind}"
            members[side, label].remove(i)
            members[side, to].append(i)
        log.append({"side": side, "photos": [shots[i].number for i in idx], "from": f"{label} / {item}",
                    "to": to, "why": f"These photos look like a {kind}, not {label} (lead {lead:.2f})"})
    anchors = {k: list(v) for k, v in members.items()}
    loose = [i for i, s in enumerate(shots) if not s.room and (s.side, s.filed) not in kinds]
    fits = {i: {l: top_mean(S[i, v]) for (sd, l), v in anchors.items() if sd == shots[i].side and v} for i in loose}
    guess = {i: max(f, key=f.get) for i, f in fits.items() if f}
    taken = defaultdict(list)
    for i in guess:                             # photos under no room at all
        s, fit = shots[i], dict(fits[i])
        if s.number:                            # inspectors walk room by room, so neighbours help
            near = [guess[j] for j in guess if shots[j].side == s.side and shots[j].filed == s.filed
                    and shots[j].number and 0 < abs(shots[j].number - s.number) <= 3]
            for l in near:
                fit[l] += c["neighbour_bonus"]
        rank = sorted(((v, l) for l, v in fit.items()), reverse=True)
        if (len(rank) > 1 and fits[i][rank[0][1]] >= c["unfiled_min_similarity"]
                and rank[0][0] - rank[1][0] >= c["unfiled_min_lead"]):
            s.room, s.moved = rank[0][1], f"filed under {s.filed}, which is not a room"
            if s.number:
                taken[s.side, s.filed, s.room].append(s.number)
    for (side, frm, to), nums in taken.items():
        log.append({"side": side, "photos": nums, "from": frm, "to": to,
                    "why": "Not filed under any room. Placed with its closest look-alikes in the same report"})
    return log


def candidate_pairs(shots, E, kinds, cfg):
    """Photo pairs worth the slow detail check: the best look-alikes of each compatible room pair."""
    n, S, pairs = cfg["matching"]["sift_candidates"], E @ E.T, set()
    rooms = defaultdict(list)
    for i, s in enumerate(shots):
        if s.room:
            rooms[s.side, s.room].append(i)
    for (sa, a), ia in rooms.items():
        for (sb, b), ib in rooms.items():
            if sa != "in" or sb != "out" or not compatible(kinds[sa, a], kinds[sb, b]):
                continue
            s = S[np.ix_(ia, ib)]
            for r in range(len(ia)):
                pairs |= {(ia[r], ib[c]) for c in np.argsort(-s[r])[:n // 3]}
            for c in range(len(ib)):
                pairs |= {(ia[r], ib[c]) for r in np.argsort(-s[:, c])[:n // 3]}
    return sorted(pairs)


def compatible(a, b):
    return a == b or "unknown" in (a, b)


@dataclass
class Score:
    total: float
    coverage: float
    parts: dict                    # evidence name -> 0..1 or None when unknown
    proof: list = field(default_factory=list)      # (in index, out index, details)
    facts: list = field(default_factory=list)      # checklist facts compared


def _verified(pairs):
    """Largest set of photo pairs that does not reuse a photo, best first."""
    used_a, used_b, out = set(), set(), []
    for i, j, n in sorted(pairs, key=lambda p: -p[2]):
        if i not in used_a and j not in used_b:
            used_a.add(i), used_b.add(j), out.append((i, j, n))
    return out


def score_rooms(rooms_in, rooms_out, shots, E, details, kinds, cfg, claude=None):
    """-> {(in label, out label): Score} for every compatible pair"""
    S, w, m = E @ E.T, cfg["weights"], cfg["matching"]
    idx = {sd: {r.label: [i for i, s in enumerate(shots) if s.side == sd and s.room == r.label]
                for r in rs} for sd, rs in (("in", rooms_in), ("out", rooms_out))}
    # overall look, compared with every other room so that "all bedrooms look alike" earns nothing
    V = np.full((len(rooms_in), len(rooms_out)), np.nan)
    for x, a in enumerate(rooms_in):
        for y, b in enumerate(rooms_out):
            ia, ib = idx["in"][a.label], idx["out"][b.label]
            if ia and ib:
                s = S[np.ix_(ia, ib)]
                best = np.sort(np.r_[s.max(0), s.max(1)])[::-1]
                V[x, y] = best[:max(4, len(best) // 2)].mean()

    def soft(M, axis):
        z = np.exp((np.nan_to_num(M, nan=-9) - np.nanmax(np.nan_to_num(M, nan=-9))) / 0.04)
        return z / (z.sum(axis=axis, keepdims=True) + 1e-12)
    look = np.sqrt(soft(V, 0) * soft(V, 1))

    proof = defaultdict(list)
    for (i, j), n in details.items():
        if n >= m["min_inliers"]:
            proof[shots[i].room, shots[j].room].append((i, j, n))

    found = {ab: _verified(v) for ab, v in proof.items()}
    row, col = defaultdict(int), defaultdict(int)
    for (a, b), v in found.items():
        row[a] += len(v)
        col[b] += len(v)

    def facts(r):
        return {i.label: i.answer.strip().lower() for i in r.items if i.label in cfg["identity_items"] and i.answer}
    out = {}
    for x, a in enumerate(rooms_in):
        for y, b in enumerate(rooms_out):
            if not compatible(kinds["in", a.label], kinds["out", b.label]):
                continue
            na, nb = len(idx["in"][a.label]), len(idx["out"][b.label])
            enough = min(1.0, min(na, nb) / 6)
            good = found.get((a.label, b.label), [])
            parts, seen = {}, {}
            # identical taps or toilets in two bathrooms also match, so what counts is this
            # pair's share of all matches, not the raw number
            share = len(good) / (row[a.label] * col[b.label]) ** 0.5 if good else 0.0
            parts["geometry"] = min(1.0, len(good) / m["strong_pairs_full"]) * share if min(na, nb) else None
            # no shared details is weak evidence against: the same wall may not have been photographed
            seen["geometry"] = enough if good else 0.4 * enough
            parts["appearance"] = float(look[x, y]) if min(na, nb) else None
            seen["appearance"] = enough
            fa, fb = facts(a), facts(b)
            shared = [(k, cfg["identity_items"][k], fa[k] == fb[k]) for k in fa if k in fb and cfg["identity_items"][k]]
            total = sum(v for _, v, _ in shared)
            parts["checklist"] = sum(v for _, v, ok in shared if ok) / total if total else None
            seen["checklist"] = min(1.0, total / 3)
            weights = {k: w[k] for k in parts}
            if claude is not None and (a.label, b.label) in claude:
                parts["claude"], seen["claude"], weights["claude"] = claude[a.label, b.label], 1.0, 0.5
            num = sum(weights[k] * seen[k] * v for k, v in parts.items() if v is not None)
            den = sum(weights[k] * seen[k] for k, v in parts.items() if v is not None)
            out[a.label, b.label] = Score(num / den if den else 0.0, den / sum(weights.values()), parts,
                                          good, [(k, ok) for k, _, ok in shared])
    return out


@dataclass
class Match:
    move_in: str | None
    move_out: str | None
    status: str
    score: Score | None
    lead: float | None
    why: str


def assign(rooms_in, rooms_out, scores, kinds, cfg, labels=("move-in", "move-out")) -> list[Match]:
    """Best overall one-to-one pairing. A room may stay unmatched."""
    m, A, B = cfg["matching"], [r.label for r in rooms_in], [r.label for r in rooms_out]
    n = len(A) + len(B)
    gain = np.zeros((n, n))                     # extra rows and columns mean "no match"
    gain[:len(A), :len(B)] = -1

    def count(side, kind):
        return sum(1 for (sd, _), k in kinds.items() if sd == side and k == kind)

    def lone(a, b):                             # exactly one such room in each report
        k = kinds["in", a]
        return k != "unknown" and k == kinds["out", b] and count("in", k) == 1 and count("out", k) == 1
    for (a, b), s in scores.items():
        gain[A.index(a), B.index(b)] = s.total - m["review_score"] * 0.5 + lone(a, b)
    rows, cols = linear_sum_assignment(-gain)
    result, used = [], set()
    for x, y in zip(rows, cols):
        if x >= len(A):
            continue
        a, ka = A[x], kinds["in", A[x]]
        s = scores.get((a, B[y])) if y < len(B) else None
        if s is None:
            why = (f"The {labels[1]} report has no {ka} section" if not count("out", ka)
                   else f"No {labels[1]} room has enough matching evidence")
            result.append(Match(a, None, NONE, None, None, why))
            continue
        b = B[y]
        used.add(b)
        rivals = [t.total for (p, q), t in scores.items() if (p == a) != (q == b)]
        lead = s.total - max(rivals) if rivals else None
        if (s.total >= m["auto_score"] and s.coverage >= m["auto_coverage"]
                and (lead is None or lead >= m["auto_lead"])):
            status, why = ACCEPT, ("Strong evidence, and no other room of this kind" if lead is None
                                   else "Strong evidence and clearly ahead of every other room")
        elif lone(a, b):
            status, why = ONLY, f"Each report has exactly one {ka}; photo evidence alone is limited"
        else:
            weak = [t for t, bad in (("low score", s.total < m["auto_score"]),
                                     ("not enough photos to be sure", s.coverage < m["auto_coverage"]),
                                     ("another room is close", lead is not None and lead < m["auto_lead"])) if bad]
            status, why = REVIEW, "Best available match, but " + ", ".join(weak)
        result.append(Match(a, b, status, s, lead, why))
    # Last resort for rooms the photos could not place: the same name and kind in both reports.
    # Room numbers are not evidence, so these are never accepted, only offered for checking.
    left_out = [b for b in B if b not in used]
    for k, x in enumerate(result):
        if x.move_out is None and x.move_in:
            same = [b for b in left_out if b.lower() == x.move_in.lower() and kinds["out", b] == kinds["in", x.move_in]]
            if same:
                left_out.remove(same[0])
                result[k] = Match(x.move_in, same[0], REVIEW, None, None,
                                  "Not enough photo evidence; paired only because the name is the same. Check by hand")
    for b in left_out:
        result.append(Match(None, b, NONE, None, None, f"No {labels[0]} room has enough matching evidence"))
    return result
