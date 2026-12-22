"""The search-and-compare page.  Start with ./app  (opens http://127.0.0.1:8765)

Only this Mac can open it. Long jobs (Mitti refresh, compare) run in the background and
the page asks for their progress.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv

from . import finder, sources, uploads
from .mitti import SESSION, MittiError, NotLoggedIn
from .parse import report_label

ROOT = Path(__file__).resolve().parent.parent
PAGE = Path(__file__).with_name("static") / "index.html"
JOBS: dict[str, dict] = {}
LIST_JOB = {"id": None}          # the login / list-loading job that is running, so only one runs at a time
RUNNING = threading.Lock()


def job(kind, fn, *args):
    jid = uuid.uuid4().hex[:10]
    JOBS[jid] = j = {"id": jid, "kind": kind, "state": "running", "log": [], "result": None, "error": None,
                     "started": time.time()}

    def say(line):
        j["log"].append(line.rstrip())

    def run():
        try:
            j["result"] = fn(say, *args)
            j["state"] = "done"
        except Exception as e:                  # shown on the page as it is
            j["state"], j["error"] = "failed", str(e) or type(e).__name__
            if not isinstance(e, (sources.ApiError, StopRun, MittiError, NotLoggedIn)):
                say(traceback.format_exc())
    threading.Thread(target=run, daemon=True).start()
    return j


class StopRun(Exception):
    pass


def list_job(kind, fn, *args):
    j = JOBS.get(LIST_JOB["id"])
    if j and j["state"] == "running":
        return j
    j = job(kind, fn, *args)
    LIST_JOB["id"] = j["id"]
    return j


def check_at_start():
    """Is the saved Mitti login still good? If so, and the list was never loaded, load it now."""
    try:
        ok = SESSION.logged_in()
    except Exception:
        SESSION.state, ok = "logged_out", False
    if ok and (not sources.mitti_records()["records"] or sources.full_due()):
        list_job("sync", do_sync)


REFRESH = threading.Lock()


def quick_refresh():
    """Before each search, fetch what changed in Mitti since the last look (usually one request).
    Returns a note for the page when that was not possible, else ""."""
    m = sources.mitti_records()
    if not m["records"] or JOBS.get(LIST_JOB["id"], {}).get("state") == "running":
        return ""
    if m["synced"] and (datetime.now() - datetime.fromisoformat(m["synced"])).total_seconds() < 30:
        return ""
    with REFRESH:
        try:
            sources.sync_mitti(quick=True)
            return ""
        except NotLoggedIn:
            return " Your Mitti login has ended, so this searched the list as of the last update. Log in again to update it."
        except Exception as e:
            return f" Could not update the list from Mitti ({str(e)[:120]}), so this searched the list as of the last update."


def do_sync(say, full=False):
    say("Getting the list of inspections from Mitti" + (" (all of them)" if full else ""))
    k = sources.sync_mitti(lambda n, total: say(f"{n} of {total or '?'} read"), full)
    say(f"Done: {len(k['records'])} finished inspections in the list")
    return {"count": len(k["records"])}


def do_login(say):
    say("A Chrome window has opened. Log in to Mitti there; it closes by itself afterwards.")
    if not SESSION.login():
        raise NotLoggedIn("Not logged in. The window was closed, or 5 minutes passed. Try again.")
    say("Logged in.")
    return do_sync(say)


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def folder_for(flat, site):
    """inputs/<flat>, unless that folder already holds another site's reports."""
    base = ROOT / "inputs" / flat
    for p in base.glob("*.pdf") if base.is_dir() else []:
        try:
            other = sources.read_meta(p)["site"]
        except Exception:
            continue
        if other and finder.compact(other) != finder.compact(site):
            return f"{flat}_{finder.compact(site).title()}"
    return flat


def find_pair(say, in_id, out_id):
    """The two PDFs picked in the search results, downloaded from Mitti when needed."""
    recs = {r["id"]: r for r in sources.all_records()}
    files = {}
    for side, rid in (("move-in", in_id), ("move-out", out_id)):
        if rid not in recs:
            raise StopRun(f"The {side} inspection is no longer in the list. Search again.")
        say(f"Getting the {side} report" + (" from Mitti" if not recs[rid].get("path") else ""))
        files[side] = sources.get_pdf(recs[rid], say)
    return files


def do_compare(say, get_files, flat, site):
    """get_files(say) -> {"move-in": path, "move-out": path}"""
    if not RUNNING.acquire(blocking=False):
        raise StopRun("Another comparison is running. Wait for it to finish.")
    try:
        files = get_files(say)
        name = folder_for(flat, site)
        folder = ROOT / "inputs" / name
        folder.mkdir(parents=True, exist_ok=True)
        want = {sha(p): (side, p) for side, p in files.items()}
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        for p in folder.glob("*.pdf"):          # the tool needs exactly these two PDFs in the folder
            h = sha(p)
            if h in want:
                want.pop(h)
            else:
                dest = folder / "replaced" / stamp
                dest.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), dest / p.name)
                say(f"Moved an older PDF aside: inputs/{name}/replaced/{stamp}/{p.name}")
        for side, p in want.values():
            m = sources.read_meta(p)
            kind = re.sub(r"[^a-z0-9]+", "_", report_label(m).lower()).strip("_") or "report"
            dest = folder / f"{(m['conducted'] or '')[:10] or 'undated'}_{kind}.pdf"
            if dest.exists():
                dest = dest.with_stem(f"{dest.stem}_{side.replace('-', '_')}")
            shutil.copy2(p, dest)
        say(f"Reports are in inputs/{name}/")
        cmd = [sys.executable, "-u", "-m", "ae_compare", name]
        if shutil.which("caffeinate"):           # keep the Mac awake for long runs
            cmd = ["caffeinate", "-i", *cmd]
        p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONWARNINGS": "ignore"})
        lines = []
        for line in p.stdout:
            if line.strip():
                say(line)
                lines.append(line.rstrip())
        if p.wait() != 0:
            stop = next((i for i, l in enumerate(lines) if l.startswith("Stopped")), None)
            raise StopRun("\n".join(lines[stop:]) if stop is not None else "The comparison stopped. See the log.")
        res = json.loads((ROOT / "work" / name / "result.json").read_text())
        res["folder"] = name
        return res
    finally:
        RUNNING.release()


def status():
    m = sources.mitti_records()
    local = sources.scan_local()
    return {"mitti_state": SESSION.state, "has_profile": (ROOT / "work" / "mitti-browser").exists(),
            "synced": m["synced"], "mitti_count": len(m["records"]),
            "local_count": len({r["id"] for r in local}),
            "folders": [str(f).replace(str(Path.home()), "~") for f in sources.local_folders()],
            "running": RUNNING.locked(),
            "list_job": LIST_JOB["id"] if JOBS.get(LIST_JOB["id"], {}).get("state") == "running" else None}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/":
                return self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if u.path.startswith("/brand/"):
                f = (PAGE.parent / "brand" / u.path[len("/brand/"):]).resolve()
                if f.parent != (PAGE.parent / "brand").resolve() or f.suffix not in (".png", ".svg") or not f.exists():
                    return self.send(404, {"error": "not found"})
                return self.send(200, f.read_bytes(), "image/png" if f.suffix == ".png" else "image/svg+xml")
            if u.path == "/api/status":
                return self.send(200, status())
            if u.path == "/api/search":
                fresh = quick_refresh()
                res = finder.search(sources.all_records(), q.get("q", ""))
                res["mitti_count"] = len(sources.mitti_records()["records"])
                if fresh:
                    res["message"] = (res.get("message") or "") + fresh
                return self.send(200, res)
            if u.path == "/api/job":
                j = JOBS.get(q.get("id", ""))
                return self.send(200 if j else 404, j or {"error": "unknown job"})
            if u.path == "/download":
                f = (ROOT / q.get("file", "")).resolve()
                xlsx = f.parent == (ROOT / "output").resolve() and f.suffix == ".xlsx"
                pdf = f.parent.parent == (ROOT / "inputs").resolve() and f.suffix == ".pdf"   # inputs/<flat>/x.pdf
                if not (xlsx or pdf) or not f.exists():
                    return self.send(404, {"error": "not found"})
                name = f"{f.parent.name}_{f.name}" if pdf else f.name
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf" if pdf else
                                 "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(f.stat().st_size))
                self.end_headers()
                self.wfile.write(f.read_bytes())
                return
            self.send(404, {"error": "not found"})
        except Exception as e:
            self.send(500, {"error": str(e)})

    def do_POST(self):
        # a header other websites cannot add, so only this page can start work
        if self.headers.get("X-AE") != "1":
            return self.send(403, {"error": "forbidden"})
        u = urlparse(self.path)
        if u.path == "/api/upload":
            return self.upload()
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if u.path == "/api/sync":
            return self.send(200, list_job("sync", do_sync, bool(body.get("full"))))
        if u.path == "/api/login":
            return self.send(200, list_job("login", do_login))
        if u.path == "/api/compare":
            if RUNNING.locked():
                return self.send(409, {"error": "Another comparison is running. Wait for it to finish."})
            return self.send(200, job("compare", do_compare,
                                      lambda say: find_pair(say, body["move_in"], body["move_out"]),
                                      body.get("flat") or "flat", body.get("site") or ""))
        if u.path == "/api/compare-uploads":
            if RUNNING.locked():
                return self.send(409, {"error": "Another comparison is running. Wait for it to finish."})
            try:
                files, flat, site = uploads.pair(body.get("move_in"), body.get("move_out"))
            except uploads.BadUpload as e:
                return self.send(400, {"error": str(e)})
            return self.send(200, job("compare", do_compare, lambda say: files, flat, site))
        if u.path == "/api/open":
            f = (ROOT / body.get("file", "")).resolve()
            if f.parent == (ROOT / "output").resolve() and f.suffix == ".xlsx" and f.exists():
                subprocess.Popen(["open", str(f)])
                return self.send(200, {"ok": True})
            return self.send(404, {"error": "not found"})
        self.send(404, {"error": "not found"})


    def upload(self):
        """The body is the PDF itself."""
        try:
            return self.send(200, uploads.save(self.rfile, int(self.headers.get("Content-Length") or 0)))
        except uploads.BadUpload as e:
            return self.send(400, {"error": str(e)})
        except Exception as e:
            return self.send(500, {"error": f"Could not save the file: {e}"})


def main():
    load_dotenv(ROOT / ".env")
    port = int(os.environ.get("APP_PORT", "8765"))
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    uploads.clear()
    url = f"http://127.0.0.1:{port}"
    print(f"Open {url}   (Ctrl+C here to stop)", flush=True)
    if (ROOT / "work" / "mitti-browser").exists():
        threading.Thread(target=check_at_start, daemon=True).start()
    if "--no-browser" not in sys.argv:
        subprocess.Popen(["open", url])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
