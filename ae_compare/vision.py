"""Claude looks at the photos. Two jobs, both optional and cached:

1. match_rooms  - which room in report A is which room in report B (labels hidden)
2. check_room   - what the photos show for one matched room, against the checklist

Claude never decides alone: its answers are one more piece of evidence, and
disagreements go to the review list.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from .media import load_rgb

PRICE = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0)}   # $ per million tokens


class Pair(BaseModel):
    room_a: str
    room_b: str                      # "none" if no room in B is the same place
    certainty: Literal["certain", "likely", "unsure"]
    permanent_features_in_both: list[str]
    contradictions: list[str]
    photos_a: list[str]
    photos_b: list[str]


class Matches(BaseModel):
    pairs: list[Pair]


class Finding(BaseModel):
    item: str
    kind: Literal["damage_in_both", "damage_only_earlier", "damage_only_later",
                  "checklist_wrong", "item_missing_later", "item_added_later"]
    what_is_visible: str
    earlier_photos: list[str]
    later_photos: list[str]
    certainty: Literal["clear", "probable", "unclear"]


class RoomCheck(BaseModel):
    findings: list[Finding]
    could_not_verify: list[str]


MATCH_TASK = """These photos come from two inspections of the same flat. Each inspection has several \
rooms of the same kind, under neutral names. Decide which room in inspection A is the same physical \
room as which room in inspection B.

Rely on things that stay with the building: floor and wall tiles, wall cladding and texture, ceiling \
design, windows and doors, built-in wardrobes, basin and counter shape, switchboard positions. Beds, \
bedding, curtains, bags and other loose items can move between rooms, so they are weak evidence. \
Lighting and camera angle differ between visits.

Use each B room at most once. Answer "none" when no B room is the same place or the photos cannot \
settle it. Cite the photo names you relied on."""

CHECK_TASK = """Both photo sets show the same room of a rental flat: EARLIER was taken first, LATER a \
few days or months afterwards. The checklist answers the inspectors wrote are listed below.

Report only what the photos show:
- damage or wear visible in EARLIER, LATER or both (tears, cracks, stains, holes, broken or loose parts)
- items whose checklist answer disagrees with a photo, for example marked "Not Present" but visible
- fixed or large items visible in one set and clearly gone from the same spot in the other

A photo cannot show whether a tap, lock, light switch or appliance works, so leave that out. If an \
area was not photographed in one set, you cannot say it changed: list it under could_not_verify. Do \
not say who caused anything. Name the photos that support each finding. An empty list is a fine answer."""


class Budget(Exception):
    pass


class Claude:
    def __init__(self, cfg, cache_dir, max_usd):
        import anthropic
        self.sdk = anthropic
        self.client = anthropic.Anthropic()
        self.cfg, self.max_usd, self.spent = cfg, max_usd, 0.0
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)

    def _image(self, path):
        im = load_rgb(path, self.cfg["image_side"])
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
        return buf.getvalue()

    def _ask(self, task: str, parts: list, schema):
        """parts: strings and (caption, image path) tuples."""
        content, h = [], hashlib.sha256(f"{self.cfg['model']}|{self.cfg['effort']}|{task}|"
                                        f"{schema.model_json_schema()}".encode())
        for p in parts:
            if isinstance(p, str):
                content.append({"type": "text", "text": p})
                h.update(p.encode())
            else:
                data = self._image(p[1])
                content.append({"type": "text", "text": p[0]})
                content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                            "data": base64.b64encode(data).decode()}})
                h.update(p[0].encode() + data)
        f = self.cache / f"{h.hexdigest()[:32]}.json"
        if f.exists():
            return schema.model_validate_json(f.read_text())
        if self.spent >= self.max_usd:
            raise Budget(f"spending limit of ${self.max_usd:.2f} reached")
        r = self.client.beta.messages.parse(
            model=self.cfg["model"], max_tokens=16000, system=task,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": self.cfg["effort"]}, output_format=schema,
            betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        pin, pout = PRICE.get(self.cfg["model"], (10.0, 50.0))
        self.spent += (r.usage.input_tokens * pin + r.usage.output_tokens * pout) / 1e6
        if r.stop_reason in ("refusal", "max_tokens") or r.parsed_output is None:
            raise RuntimeError(f"Claude gave no usable answer ({r.stop_reason})")
        f.write_text(r.parsed_output.model_dump_json(indent=1))
        return r.parsed_output

    def match_rooms(self, rooms_a: dict, rooms_b: dict) -> Matches:
        """rooms_x: neutral name -> list of Shot"""
        parts = []
        for side, rooms in (("A", rooms_a), ("B", rooms_b)):
            for name, shots in rooms.items():
                parts.append(f"=== Inspection {side}, room {name} ===")
                parts += [(f"{name} / {i}", s.path) for i, s in enumerate(shots, 1)]
        return self._ask(MATCH_TASK, parts, Matches)

    def check_room(self, earlier, later, checklist: list[dict]) -> RoomCheck:
        parts = ["Checklist (earlier answer -> later answer):\n" + "\n".join(
            f"- {c['item']}: {c['first']} -> {c['last']}" for c in checklist)]
        for title, shots in (("EARLIER", earlier), ("LATER", later)):
            parts.append(f"=== {title} ===")
            parts += [(f"{title} {s.name if s.number else 'video still ' + str(i)}", s.path)
                      for i, s in enumerate(shots, 1)]
        return self._ask(CHECK_TASK, parts, RoomCheck)


def available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
                or (Path.home() / ".config/anthropic").exists())
