"""Videos -> still frames, photo loading, and contact sheets."""
from __future__ import annotations

import shutil
import urllib.request
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps


def fetch_videos(urls: dict[str, str], out_dir, warnings: list[str]) -> dict[str, Path]:
    """Download each linked video once. Links in a PDF can expire, so failures are reported."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    got = {}
    for name, url in urls.items():
        f = out_dir / Path(name).name
        if not f.exists():
            tmp = f.with_suffix(".part")
            try:
                with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as w:
                    shutil.copyfileobj(r, w)
                tmp.rename(f)
            except Exception as e:
                tmp.unlink(missing_ok=True)
                warnings.append(f"video {name} could not be downloaded ({type(e).__name__})")
                continue
        got[name] = f
    return got


def sharpest_frames(video: Path, out_dir, count=6) -> list[Path]:
    """Split the video into equal parts and keep the sharpest frame of each."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    done = sorted(out_dir.glob(f"{video.stem}_*.jpg"))
    if done:
        return done
    cap = cv2.VideoCapture(str(video))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    best = {}
    i = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if i % 3 == 0:
            g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            g = cv2.resize(g, (320, 320))
            sharp = cv2.Laplacian(g, cv2.CV_64F).var()
            part = min(count - 1, i * count // total)
            if part not in best or sharp > best[part][0]:
                best[part] = (sharp, frame, i)
        i += 1
    cap.release()
    files = []
    for part, (_, frame, idx) in sorted(best.items()):
        h, w = frame.shape[:2]
        s = min(1.0, 1280 / max(h, w))
        frame = cv2.resize(frame, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
        f = out_dir / f"{video.stem}_{idx:05d}.jpg"
        cv2.imwrite(str(f), frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
        files.append(f)
    return files


def load_rgb(path, max_side=None) -> Image.Image:
    im = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    if max_side:
        im.thumbnail((max_side, max_side), Image.LANCZOS)
    return im


def contact_sheet(cells, out, cols=8, size=200, pad=4):
    """cells: list of (path, caption)."""
    rows = -(-len(cells) // cols)
    sheet = Image.new("RGB", (cols * (size + pad), rows * (size + 16 + pad)), "white")
    d = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(13)
    for k, (p, cap) in enumerate(cells):
        x, y = (k % cols) * (size + pad), (k // cols) * (size + 16 + pad)
        im = load_rgb(p, size)
        sheet.paste(im, (x + (size - im.width) // 2, y + 15 + (size - im.height) // 2))
        d.text((x + 2, y), cap, fill="black", font=font)
    sheet.save(out, quality=85)
    return out
