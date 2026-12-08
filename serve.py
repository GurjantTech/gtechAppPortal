#!/usr/bin/env python3
"""Run the G-Tech Apps Portal locally:  python3 serve.py   →  http://localhost:8080

Access is protected by an access ID. Every page, data file and API call needs a logged-in session; without one
the browser is sent to the login page. The ID itself is never stored, only a salted PBKDF2 hash in
secrets/portal_auth.json. Change it with:  python3 serve.py --set-id

Endpoints (local machine only):
  POST /api/login             {"id": "..."} → session cookie (5 wrong tries → locked for 5 minutes)
  POST /api/logout            ends every session: all open portal tabs return to the login page
  GET  /api/session           200 when logged in, 401 otherwise (open tabs check this)
  POST /api/ads-upload        body = a Google Ads CSV or Overview zip; saved in ads_spend/, then imported
  GET  /api/ads-files         list the files in ads_spend/
  POST /api/ads-delete?name=  delete one of them, then re-import
  POST /api/refresh           fetch fresh data from Google Analytics + AdMob (api/refresh_api.py) in the background
  GET  /api/refresh           status of that fetch: {"running", "ok", "output", "finished"}
"""
import datetime as dt
import getpass
import hashlib
import hmac
import http.cookies
import http.server
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "portal-demo"
LOGIN_PAGE = ROOT / "auth" / "login.html"
AUTH_FILE = ROOT / "secrets" / "portal_auth.json"
ADS = ROOT / "ads_spend"
MAX_BYTES = 20 * 1024 * 1024
SESSION_HOURS = 12
MAX_FAILS, LOCK_SECONDS = 5, 300
COOKIE = "gtech_session"

SESSIONS = {}            # token -> expiry (epoch seconds)
FAILS = {"count": 0, "until": 0.0}
LOCK = threading.Lock()


# ---------------------------------------------------------------- access ID
def hash_id(value: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", value.strip().encode(), salt, 200_000).hex()


def set_id(value: str):
    salt = secrets.token_bytes(16)
    AUTH_FILE.parent.mkdir(exist_ok=True)
    AUTH_FILE.write_text(json.dumps({"salt": salt.hex(), "hash": hash_id(value, salt), "algo": "pbkdf2-sha256-200k"}))
    os.chmod(AUTH_FILE, 0o600)


def check_id(value: str) -> bool:
    cfg = json.loads(AUTH_FILE.read_text())
    return hmac.compare_digest(hash_id(value, bytes.fromhex(cfg["salt"])), cfg["hash"])


def reimport():
    r = subprocess.run([sys.executable, str(ROOT / "api" / "refresh_api.py"), "--ads-only"],
                       capture_output=True, text=True, cwd=ROOT, timeout=120)
    return r.returncode == 0, (r.stdout + r.stderr).strip()


REFRESH = {"running": False, "ok": None, "output": "", "started": None, "finished": None}


def run_refresh():
    try:
        r = subprocess.run([sys.executable, str(ROOT / "api" / "refresh_api.py")],
                           capture_output=True, text=True, cwd=ROOT, timeout=900)
        ok, out = r.returncode == 0, (r.stdout + r.stderr).strip()
    except Exception as e:                                    # timeout, missing python, ...
        ok, out = False, str(e)
    with LOCK:
        REFRESH.update(running=False, ok=ok, output=out[-4000:], finished=dt.datetime.now().isoformat(timespec="seconds"))


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(WEB), **kw)

    # -------------------------------------------------------- helpers
    def send_json(self, code, obj, cookie=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")          # nothing from the portal stays in the browser cache
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def token(self):
        c = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
        return c[COOKIE].value if COOKIE in c else None

    def logged_in(self):
        t = self.token()
        with LOCK:
            exp = SESSIONS.get(t) if t else None
            if exp and exp > time.time():
                return True
            SESSIONS.pop(t, None)
        return False

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(min(n, 10_000)) or b"{}")
        except ValueError:
            return {}

    def send_login_page(self):
        body = LOGIN_PAGE.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def deny(self):
        if self.path.startswith("/api/") or self.path.split("?")[0].endswith(".json"):
            return self.send_json(401, {"ok": False, "error": "login required"})
        self.send_response(302)
        self.send_header("Location", "/login")
        self.end_headers()

    # -------------------------------------------------------- routes
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/login":
            if self.logged_in():
                self.send_response(302)
                self.send_header("Location", "/")
                return self.end_headers()
            return self.send_login_page()
        if not self.logged_in():
            return self.deny()
        if path == "/api/session":
            return self.send_json(200, {"ok": True})
        if path == "/api/ads-files":
            ADS.mkdir(exist_ok=True)
            files = sorted(ADS.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
            return self.send_json(200, {"files": [{"name": p.name, "size": p.stat().st_size,
                                                   "saved": dt.datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="minutes")}
                                                  for p in files if p.is_file()]})
        if path == "/api/refresh":
            with LOCK:
                return self.send_json(200, dict(REFRESH))
        return super().do_GET()

    def do_HEAD(self):
        if not self.logged_in():
            return self.deny()
        return super().do_HEAD()

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/api/login":
            with LOCK:
                wait = FAILS["until"] - time.time()
            if wait > 0:
                return self.send_json(429, {"ok": False, "error": f"Too many wrong attempts. Try again in {int(wait // 60) + 1} min."})
            value = str(self.body_json().get("id", ""))
            if value and check_id(value):
                t = secrets.token_urlsafe(32)
                with LOCK:
                    SESSIONS[t] = time.time() + SESSION_HOURS * 3600
                    FAILS.update(count=0, until=0.0)
                return self.send_json(200, {"ok": True},
                                      cookie=f"{COOKIE}={t}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_HOURS * 3600}")
            with LOCK:
                FAILS["count"] += 1
                left = MAX_FAILS - FAILS["count"]
                if left <= 0:
                    FAILS.update(count=0, until=time.time() + LOCK_SECONDS)
            time.sleep(1)                                     # slow down guessing
            msg = "Wrong access ID." + (f" {left} {'try' if left == 1 else 'tries'} left." if left > 0 else f" Locked for {LOCK_SECONDS // 60} minutes.")
            return self.send_json(401, {"ok": False, "error": msg})
        if url.path == "/api/logout":
            with LOCK:
                SESSIONS.clear()                              # every tab and browser is logged out
            return self.send_json(200, {"ok": True}, cookie=f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
        if not self.logged_in():
            return self.deny()
        if url.path == "/api/ads-upload":
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= MAX_BYTES:
                return self.send_json(400, {"ok": False, "output": "Empty file or larger than 20 MB."})
            data = self.rfile.read(n)
            orig = urllib.parse.unquote(self.headers.get("X-Filename") or "report.csv")
            stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(orig).stem)[:40] or "report"
            ADS.mkdir(exist_ok=True)
            ext = ".zip" if data[:4] == b"PK\x03\x04" else ".csv"
            dest = ADS / f"{dt.datetime.now():%Y%m%d-%H%M%S}_{stem}{ext}"
            dest.write_bytes(data)
            ok, out = reimport()
            if f"{dest.name}:" in out:          # this file could not be read: don't keep it
                dest.unlink()
                reimport()
                return self.send_json(200, {"ok": False, "output": out.replace(dest.name, orig)})
            return self.send_json(200, {"ok": ok, "saved": dest.name, "output": out})
        if url.path == "/api/refresh":
            with LOCK:
                if not REFRESH["running"]:
                    REFRESH.update(running=True, ok=None, output="", finished=None,
                                   started=dt.datetime.now().isoformat(timespec="seconds"))
                    threading.Thread(target=run_refresh, daemon=True).start()
                return self.send_json(200, dict(REFRESH))
        if url.path == "/api/ads-delete":
            name = urllib.parse.parse_qs(url.query).get("name", [""])[0]
            target = ADS / Path(name).name
            if not name or not target.is_file() or target.parent != ADS:
                return self.send_json(404, {"ok": False, "output": "File not found."})
            target.unlink()
            ok, out = reimport()
            return self.send_json(200, {"ok": ok, "output": out})
        self.send_error(404)


if __name__ == "__main__":
    if "--set-id" in sys.argv:
        new = getpass.getpass("New access ID: ")
        if not new.strip() or new != getpass.getpass("Repeat it: "):
            sys.exit("Not changed: empty or the two entries differ.")
        set_id(new)
        sys.exit("Access ID changed. Restart the portal to log everyone out.")
    if not AUTH_FILE.exists():
        sys.exit("No access ID set yet. Run: python3 serve.py --set-id")
    port = int(next((a for a in sys.argv[1:] if a.isdigit()), 8080))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"G-Tech Apps Portal: http://localhost:{port}  (Ctrl+C to stop)")
    srv.serve_forever()
