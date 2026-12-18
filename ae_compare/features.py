"""Numbers that describe photos: overall look (DINOv2) and matching details (SIFT)."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .media import load_rgb


@dataclass
class Shot:
    """One usable picture: a report photo or a still from a report video."""
    key: str            # "in:28" or "out:v:<file>"
    side: str           # "in" / "out"
    filed: str          # heading it was filed under
    item: str           # checklist line it was filed under
    path: Path
    number: int | None  # report photo number; None for a video still
    page: int | None
    room: str = ""      # room used for matching, after re-filing ("" = none)
    moved: str = ""     # reason, when room != filed

    @property
    def name(self):
        return f"Photo {self.number}" if self.number else "video still"


def trim_black(im):
    """Cut black bars that videos add around upright clips."""
    a = np.asarray(im).max(axis=2)
    cols, rows = np.where((a > 25).mean(0) > 0.1)[0], np.where((a > 25).mean(1) > 0.1)[0]
    if len(cols) < 50 or len(rows) < 50:
        return im
    return im.crop((cols[0], rows[0], cols[-1] + 1, rows[-1] + 1))


def embed(shots: list[Shot], cache_dir) -> np.ndarray:
    """Unit vector per picture. Cached by file content, so re-runs are instant."""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    out, todo = {}, []
    for i, s in enumerate(shots):
        f = cache_dir / (hashlib.sha256(s.path.read_bytes()).hexdigest()[:24] + ".npy")
        if f.exists():
            out[i] = np.load(f)
        else:
            todo.append((i, f, s.path))
    if todo:
        import torch
        dev = "mps" if torch.backends.mps.is_available() else "cpu"
        model = torch.hub.load("facebookresearch/dinov2", "dinov2_vits14_reg", verbose=False)
        model = model.eval().to(dev)
        mean = np.array([0.485, 0.456, 0.406], np.float32)
        std = np.array([0.229, 0.224, 0.225], np.float32)
        for b in range(0, len(todo), 16):
            part, xs = todo[b:b + 16], []
            for _, _, p in part:
                im = trim_black(load_rgb(p)).resize((336, 336))
                xs.append(((np.asarray(im, np.float32) / 255 - mean) / std).transpose(2, 0, 1))
            with torch.no_grad():
                f = model.forward_features(torch.from_numpy(np.stack(xs)).to(dev))
                v = torch.cat([f["x_norm_clstoken"], f["x_norm_patchtokens"].mean(1)], 1)
                v = torch.nn.functional.normalize(v, dim=1).cpu().numpy()
            for (i, file, _), row in zip(part, v):
                np.save(file, row)
                out[i] = row
    return np.stack([out[i] for i in range(len(shots))])


class Sift:
    """Counts physical details (corners, tile joints, grain) that line up between two photos."""

    def __init__(self):
        self.sift = cv2.SIFT_create(2000)
        self.cache = {}
        self.flann = cv2.FlannBasedMatcher({"algorithm": 1, "trees": 4}, {"checks": 48})

    def points(self, path):
        if path not in self.cache:
            im = np.asarray(trim_black(load_rgb(path, 1000)).convert("L"))
            im = cv2.createCLAHE(2.0, (8, 8)).apply(im)
            k, d = self.sift.detectAndCompute(im, None)
            if d is not None:                       # RootSIFT
                d = np.sqrt(d / (d.sum(1, keepdims=True) + 1e-7)).astype(np.float32)
            self.cache[path] = (np.float32([p.pt for p in k]).reshape(-1, 2), d)
        return self.cache[path]

    def inliers(self, a, b) -> int:
        (pa, da), (pb, db) = self.points(a), self.points(b)
        if da is None or db is None or len(pa) < 12 or len(pb) < 12:
            return 0
        good = [m for m, *n in self.flann.knnMatch(da, db, k=2) if n and m.distance < 0.78 * n[0].distance]
        good = list({m.trainIdx: m for m in good}.values())     # one-to-one
        if len(good) < 10:
            return 0
        src, dst = pa[[m.queryIdx for m in good]], pb[[m.trainIdx for m in good]]
        H, mask = cv2.findHomography(src, dst, cv2.USAC_MAGSAC, 5.0, maxIters=4000, confidence=0.999)
        if H is None:
            return 0
        n = int(mask.sum())
        det = np.linalg.det(H[:2, :2])
        # a squashed or mirrored fit is an accident, not the same surface
        return n if 0.05 < abs(det) < 20 and det > 0 else 0


class DeepMatcher:
    """DISK + LightGlue: finds matching details where plain SIFT fails (smooth walls, new angles).

    Runs in two passes so only one model is in memory at a time; both passes are cached on disk.
    """

    def __init__(self, cache_dir):
        self.dir = Path(cache_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.keys = {}

    def key(self, path):
        if path not in self.keys:
            self.keys[path] = hashlib.sha256(Path(path).read_bytes()).hexdigest()[:20]
        return self.keys[path]

    def extract(self, paths):
        todo = [p for p in dict.fromkeys(paths) if not (self.dir / f"{self.key(p)}.npz").exists()]
        if not todo:
            return
        import torch
        import kornia.feature as KF
        dev = "mps" if torch.backends.mps.is_available() else "cpu"
        disk = KF.DISK.from_pretrained("depth").eval().to(dev)
        for n, p in enumerate(todo):
            im = np.asarray(trim_black(load_rgb(p, 640)), np.float32) / 255
            with torch.inference_mode():
                t = torch.from_numpy(im.transpose(2, 0, 1).copy())[None].to(dev)
                f = disk(t, 768, window_size=5, score_threshold=0.0, pad_if_not_divisible=True)[0]
                np.savez(self.dir / f"{self.key(p)}.npz", k=f.keypoints.cpu().numpy(),
                         d=f.descriptors.cpu().numpy().astype(np.float16), s=[im.shape[1], im.shape[0]])
            del t, f
            if dev == "mps" and n % 10 == 0:
                torch.mps.empty_cache()
        del disk
        if dev == "mps":
            torch.mps.empty_cache()

    def match(self, pairs, progress=None) -> dict:
        """pairs of paths -> number of details that agree on one camera geometry."""
        out, todo = {}, []
        for a, b in pairs:
            f = self.dir / f"m_{self.key(a)}_{self.key(b)}"
            if f.exists():
                out[a, b] = int(f.read_text())
            else:
                todo.append((a, b, f))
        if not todo:
            return out
        self.extract([p for a, b, _ in todo for p in (a, b)])
        import torch
        import kornia.feature as KF
        dev = "mps" if torch.backends.mps.is_available() else "cpu"
        lg = KF.LightGlue("disk").eval().to(dev)

        def load(p):
            z = np.load(self.dir / f"{self.key(p)}.npz")
            return z["k"], {"keypoints": torch.from_numpy(z["k"])[None].to(dev),
                            "descriptors": torch.from_numpy(z["d"].astype(np.float32))[None].to(dev),
                            "image_size": torch.from_numpy(z["s"])[None].to(dev)}
        for n, (a, b, f) in enumerate(todo):
            (ka, fa), (kb, fb) = load(a), load(b)
            with torch.inference_mode():
                m = lg({"image0": fa, "image1": fb})["matches"][0].cpu().numpy()
            count = 0
            if len(m) >= 12:
                try:
                    _, mask = cv2.findHomography(ka[m[:, 0]], kb[m[:, 1]], cv2.USAC_MAGSAC, 6.0)
                    count = 0 if mask is None else int(mask.sum())
                except cv2.error:
                    pass
            f.write_text(str(count))
            out[a, b] = count
            if n % 50 == 0:
                if dev == "mps":
                    torch.mps.empty_cache()
                if progress:
                    progress(n, len(todo))
        return out
