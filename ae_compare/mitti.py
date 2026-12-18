"""Talk to Mitti the way its own website does, through your own login.

You log in once in a Chrome window this tool opens (work/mitti-browser/ keeps that login,
like any browser profile). Your password is never seen or stored by the tool. Requests then
run inside a hidden window of that same browser, so cookies and token renewal work exactly
as on app.mitti.com.

The requests (found in a recording of the website, 18 Dec 2026):
  s12.inspections.v1.InspectionService/GetInspections   the list, 7,000+ inspections, newest first
  s12.reports.v1.ReportsService/StartInspectionExport    one PDF; answers with a download link
They use gRPC-Web (binary protobuf). Mitti does not publish these, so they can change.
"""
from __future__ import annotations

import base64
import json
import os
import queue
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "work" / "mitti-browser"
COOKIES = PROFILE / "saved_login.json"   # Chrome drops session cookies when the window closes; keep them here
SITE = "https://app.mitti.com"
API = SITE + "/api/v3/"
IST = timezone(timedelta(hours=5, minutes=30))


class NotLoggedIn(Exception):
    pass


class MittiError(Exception):
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code


# ---------- protobuf, just enough for these two requests ----------

def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def enc(fields) -> bytes:
    """fields: [(number, value)]; int -> varint, str/bytes -> bytes, list -> nested message."""
    out = bytearray()
    for num, v in fields:
        if isinstance(v, bool) or isinstance(v, int):
            out += _varint(num << 3) + _varint(int(v))
        else:
            b = enc(v) if isinstance(v, list) else v.encode() if isinstance(v, str) else v
            out += _varint(num << 3 | 2) + _varint(len(b)) + b
    return bytes(out)


def dec(b: bytes) -> dict[int, list]:
    """Schemaless: {field: [int or bytes, ...]}. Nested messages stay bytes; call dec again."""
    out, i = {}, 0
    while i < len(b):
        key = shift = 0
        while True:
            x = b[i]; i += 1; key |= (x & 0x7F) << shift; shift += 7
            if not x & 0x80:
                break
        f, t = key >> 3, key & 7
        if t == 0:
            v = shift = 0
            while True:
                x = b[i]; i += 1; v |= (x & 0x7F) << shift; shift += 7
                if not x & 0x80:
                    break
        elif t == 1:
            v, i = b[i:i + 8], i + 8
        elif t == 5:
            v, i = b[i:i + 4], i + 4
        elif t == 2:
            n = shift = 0
            while True:
                x = b[i]; i += 1; n |= (x & 0x7F) << shift; shift += 7
                if not x & 0x80:
                    break
            v, i = b[i:i + n], i + n
        else:
            raise MittiError(f"unexpected protobuf wire type {t}")
        out.setdefault(f, []).append(v)
    return out


def frame(msg: bytes) -> bytes:
    return b"\x00" + len(msg).to_bytes(4, "big") + msg


def unframe(b: bytes) -> tuple[bytes, dict]:
    msg, trailers, i = b"", {}, 0
    while i + 5 <= len(b):
        flag, n = b[i], int.from_bytes(b[i + 1:i + 5], "big")
        part, i = b[i + 5:i + 5 + n], i + 5 + n
        if flag & 0x80:
            for line in part.decode(errors="replace").split("\r\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    trailers[k.strip().lower()] = v.strip()
        else:
            msg = part
    return msg, trailers


def _s(d, f, default=""):
    v = d.get(f)
    return v[0].decode(errors="replace") if v and isinstance(v[0], bytes) else default


def _ts(d, f):
    """google.protobuf.Timestamp -> India time, as the PDFs print it."""
    v = d.get(f)
    if not v:
        return None
    sec = dec(v[0]).get(1, [0])[0]
    return datetime.fromtimestamp(sec, IST).replace(tzinfo=None).isoformat() if sec else None


BY_DATE, BY_CHANGE = 3, 6       # sort keys (tested on the live list): 3 = inspection date, 6 = last change


def list_request(page_size, token=None, search=None, sort=BY_DATE) -> bytes:
    # copied from the website's own request; (2, 2) = newest first; 6 and 8 as the site sends them
    f = [(1, page_size)]
    if token:
        f.append((2, token))
    f.append((3, [(1, sort), (2, 2)]))
    if search:
        f.append((4, [(1, search)]))
    f += [(6, 1), (8, 1)]
    return enc(f)


def read_inspection(b: bytes) -> dict:
    d = dec(b)
    uuid = _s(d, 1)
    loc = dec(d[17][0]) if d.get(17) else {}
    return {"id": "audit_" + uuid.replace("-", ""), "uuid": uuid, "name": _s(d, 2).strip(),
            "completed": d.get(3, [0])[0] == 1, "conducted": _ts(d, 13) or _ts(d, 10),
            "modified": _ts(d, 11), "address": _s(loc, 1).split("\n")[0],
            "template": _s(dec(d[16][0]), 2) if d.get(16) else "",
            "site": "", "flat_text": "", "type_text": "", "source": "Mitti"}


def export_request(uuid) -> bytes:
    zero = "00000000-0000-0000-0000-000000000000"            # the default report layout
    return enc([(1, [(1, uuid), (2, "en-GB"), (3, zero)]), (2, 1), (3, "Asia/Calcutta")])


# ---------- the browser ----------

FETCH = """async ({url, body}) => {
  const bytes = Uint8Array.from(atob(body), c => c.charCodeAt(0));
  try {
    const r = await fetch(url, {method: "POST", credentials: "include", body: bytes,
      headers: {"content-type": "application/grpc-web+proto", "x-grpc-web": "1", "accept": "*/*"}});
    const buf = new Uint8Array(await r.arrayBuffer());
    let s = ""; for (let i = 0; i < buf.length; i += 32768) s += String.fromCharCode.apply(null, buf.subarray(i, i + 32768));
    return {status: r.status, url: r.url, body: btoa(s),
            grpc: r.headers.get("grpc-status"), msg: r.headers.get("grpc-message")};
  } catch (e) { return {status: 0, error: String(e)}; }
}"""


class Session:
    """One Chrome in the background. Playwright is not thread-safe, so everything runs on one thread."""

    def __init__(self):
        self.jobs: queue.Queue = queue.Queue()
        self.state = "unknown"           # unknown | ok | logged_out
        self.thread = None
        self.ctx = self.page = self.pw = None

    # every public call goes through here
    def _do(self, fn, *args, timeout=600):
        if not self.thread or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()
        box = queue.Queue()
        self.jobs.put((fn, args, box))
        ok, val = box.get(timeout=timeout)
        if ok:
            return val
        raise val

    def _loop(self):
        from playwright.sync_api import sync_playwright
        self.pw = sync_playwright().start()
        while True:
            fn, args, box = self.jobs.get()
            try:
                box.put((True, fn(*args)))
            except Exception as e:
                box.put((False, e))

    def _save_login(self):
        try:
            jar = [c for c in self.ctx.cookies() if "mitti.com" in c["domain"] or "safetyculture" in c["domain"]]
        except Exception:
            return
        if jar:
            COOKIES.write_text(json.dumps(jar))
            os.chmod(COOKIES, 0o600)

    def _restore_login(self):
        if not COOKIES.exists():
            return
        try:
            have = {(c["name"], c["domain"], c["path"]) for c in self.ctx.cookies()}
            now = time.time()
            add = [c for c in json.loads(COOKIES.read_text())
                   if (c["name"], c["domain"], c["path"]) not in have and (c.get("expires", -1) in (-1, None) or c["expires"] > now)]
            if add:
                self.ctx.add_cookies(add)
        except Exception:
            pass

    def _close(self):
        if self.ctx:
            self._save_login()
            try:
                self.ctx.close()
            except Exception:
                pass
        self.ctx = self.page = None

    def _open(self, visible=False):
        PROFILE.mkdir(parents=True, exist_ok=True)
        self.ctx = self.pw.chromium.launch_persistent_context(
            str(PROFILE), channel="chrome", headless=not visible, viewport=None if visible else {"width": 1200, "height": 800},
            args=["--window-size=1100,900"] if visible else [])
        self._restore_login()
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()

    def _check(self):
        """Is the saved login still good? Opens a tiny Mitti address in the hidden window."""
        if not self.ctx:
            self._open()
        r = self.page.goto(SITE + "/api/v2/userstate", wait_until="domcontentloaded", timeout=60000)
        self.state = "ok" if r and r.status == 200 and self.page.url.startswith(SITE) else "logged_out"
        if self.state == "ok":
            # Requests must come from Mitti's own page: Chrome blocks them from the bare address above.
            self.page.goto(SITE + "/inspections", wait_until="domcontentloaded", timeout=90000)
            self.state = "ok" if self._on_app() else "logged_out"
        if self.state == "ok":
            self._save_login()
        return self.state == "ok"

    def _on_app(self):
        return bool(self.page) and self.page.url.startswith(SITE) and "/api/" not in self.page.url

    # ---- run on the browser thread ----
    def _login(self, wait_s):
        self._close()
        self._open(visible=True)
        self.page.goto(SITE + "/inspections", wait_until="domcontentloaded", timeout=60000)
        self.page.bring_to_front()
        end = time.time() + wait_s
        while time.time() < end:
            time.sleep(2)
            try:
                if not self.page.url.startswith(SITE):
                    continue
                r = self.page.evaluate("fetch('/api/v2/userstate', {credentials: 'include'}).then(r => r.status).catch(() => 0)")
                if r == 200:
                    time.sleep(2)                  # let the site finish saving its cookies
                    self._save_login()
                    self._close()
                    self._open()
                    return self._check()
            except Exception:
                if self.ctx is None or not self.ctx.pages:  # window was closed by the user
                    break
        self._close()
        self.state = "logged_out"
        return False

    def _rpc(self, method, msg: bytes) -> bytes:
        if not self.ctx or not self._on_app():
            if not self._check():
                raise NotLoggedIn("Not logged in to Mitti. Click 'Log in to Mitti'.")
        for attempt in range(3):
            r = self.page.evaluate(FETCH, {"url": API + method, "body": base64.b64encode(frame(msg)).decode()})
            if r["status"] == 200 and r.get("grpc") in (None, "0"):
                body, tr = unframe(base64.b64decode(r["body"]))
                if tr.get("grpc-status", "0") != "0":
                    raise MittiError(f"Mitti refused {method.split('/')[-1]}: {tr.get('grpc-message', '')} (code {tr['grpc-status']})",
                                     int(tr["grpc-status"]) if tr["grpc-status"].isdigit() else None)
                self.state = "ok"
                return body
            if r["status"] in (401, 403) or r.get("grpc") == "16" or (r["status"] == 0 and attempt == 0 and not self._check()):
                self.state = "logged_out"
                raise NotLoggedIn("Your Mitti login has ended. Click 'Log in to Mitti' and log in again.")
            if r["status"] == 429:
                time.sleep(10)
                continue
            if attempt == 2:
                raise MittiError(f"Mitti answered {r['status']} {r.get('msg') or r.get('error') or ''} for {method.split('/')[-1]}")
            time.sleep(2)
        raise MittiError("Mitti did not answer")

    # ---- public ----
    def login(self, wait_s=300):
        return self._do(self._login, wait_s, timeout=wait_s + 60)

    def logged_in(self):
        return self._do(self._check)

    def inspections(self, progress=None, stop_when=None, page_size=100, sort=BY_DATE):
        """All inspections, newest first. stop_when(page_records) -> True ends early (nothing new)."""
        out, token, seen_first = [], None, set()
        total = dec(self._do(self._rpc, "s12.inspections.v1.InspectionService/GetInspectionsCount", enc([(6, 1)]))).get(1, [None])[0]
        for _ in range(1000):
            body = self._do(self._rpc, "s12.inspections.v1.InspectionService/GetInspections", list_request(page_size, token, sort=sort))
            d = dec(body)
            page = [read_inspection(x) for x in d.get(1, [])]
            if page and page[0]["id"] in seen_first:     # the server ignored the page token: stop, don't loop
                raise MittiError("Mitti sent the same page twice; the list request needs updating.")
            if page:
                seen_first.add(page[0]["id"])
            out += page
            if progress:
                progress(len(out), total)
            token = d.get(2, [b""])[0]
            if not page or not token or (stop_when and stop_when(page)):
                return out, total
        return out, None

    def export_pdf(self, uuid, dest: Path, say=None, wait_s=720) -> Path:
        """Ask Mitti for the PDF until it is ready. A large report takes Mitti several minutes; each request
        gives up after about a minute (code 4) while Mitti carries on making it, so asking again is right."""
        end, told = time.time() + wait_s, False
        while time.time() < end:
            try:
                d = dec(self._do(self._rpc, "s12.reports.v1.ReportsService/StartInspectionExport", export_request(uuid)))
            except MittiError as e:
                if e.code not in (4, 14):                 # 4 = took too long, 14 = briefly unavailable
                    raise
                if say and not told:
                    say("     Mitti is still making this PDF. A large report can take a few minutes; waiting.")
                    told = True
                time.sleep(5)
                continue
            url, status = _s(d, 1), d.get(2, [0])[0]
            if url and status == 3:                       # 3 = done
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_suffix(".part")
                with urllib.request.urlopen(url, timeout=300) as r:
                    tmp.write_bytes(r.read())
                if not tmp.read_bytes()[:5] == b"%PDF-":
                    tmp.unlink()
                    raise MittiError("The file Mitti sent is not a PDF.")
                tmp.rename(dest)
                return dest
            if status == 2:                               # 2 = failed
                raise MittiError("Mitti could not make this PDF.")
            time.sleep(4)                                 # 1 = still being made: ask again, as the website does
        raise MittiError(f"Mitti has not finished the PDF after {wait_s // 60} minutes. It keeps working on it, "
                         "so click Compare again in a few minutes.")


SESSION = Session()
