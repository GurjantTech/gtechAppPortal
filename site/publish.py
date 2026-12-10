#!/usr/bin/env python3
"""Publish the G-Tech Apps Portal as a website on GitHub Pages, with your data encrypted.

    python3 site/publish.py --init        # once: enter the access ID; saves the encryption key in secrets/site_key.json
    python3 site/publish.py               # build the site from portal-demo/data.json and push it to branch gh-pages
    python3 site/publish.py --refresh     # first fetch fresh data from Google (api/refresh_api.py), then publish
    python3 site/publish.py --build-only  # build into _site/ without pushing (to check it)
    python3 site/publish.py --restore-ads # GitHub Actions: unpack ads_spend/ from the live site's ads.enc.json

How it is protected
  * The website holds your data only as data.enc.json: gzip, then AES-256-GCM with a key derived from the access ID
    (PBKDF2-SHA256, 600,000 rounds, random salt). The login page derives the same key in the browser; a wrong ID
    cannot decrypt it. Nothing readable about your numbers is published.
  * The plain access ID is never stored. secrets/site_key.json holds the derived key (gitignored, keep it private).
  * gh-pages is replaced by a single new commit on every publish, so old versions do not pile up in its history.
  * Nothing from secrets/ or the Google login is published. ads_spend/ is published only encrypted (ads.enc.json, same
    key as the data), so the daily refresh on GitHub (.github/workflows/refresh.yml) keeps your Google Ads spend.

GitHub: Settings → Pages → Source "Deploy from a branch" → Branch "gh-pages", folder "/ (root)".
The site is then at https://<user>.github.io/<repo>/ . Pushing uses your normal git login.
"""
import argparse
import base64
import getpass
import gzip
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "_site"
KEY_FILE = ROOT / "secrets" / "site_key.json"
AUTH_FILE = ROOT / "secrets" / "portal_auth.json"
DATA = ROOT / "portal-demo" / "data.json"
ADS = ROOT / "ads_spend"
ITER = 600_000
MARK = '<script>window.GT_STATIC=true</script>'
b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731


def init():
    value = getpass.getpass("Access ID for the website: ").strip()
    if not value:
        sys.exit("Empty ID.")
    if AUTH_FILE.exists():    # must be the same ID as the laptop portal
        cfg = json.loads(AUTH_FILE.read_text())
        h = hashlib.pbkdf2_hmac("sha256", value.encode(), bytes.fromhex(cfg["salt"]), 200_000).hex()
        if not hmac.compare_digest(h, cfg["hash"]):
            sys.exit("This is not the portal's current access ID (secrets/portal_auth.json). Nothing changed.")
    elif value != getpass.getpass("Repeat it: ").strip():
        sys.exit("The two entries differ. Nothing changed.")
    salt = os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha256", value.encode(), salt, ITER, dklen=32)
    KEY_FILE.parent.mkdir(exist_ok=True)
    KEY_FILE.write_text(json.dumps({"salt": b64(salt), "key": b64(key), "iter": ITER}))
    os.chmod(KEY_FILE, 0o600)
    print(f"Saved the website key in {KEY_FILE.relative_to(ROOT)}. Now run: python3 site/publish.py")


def encrypt(raw: bytes) -> dict:
    k = json.loads(KEY_FILE.read_text())
    iv = os.urandom(12)
    ct = AESGCM(base64.b64decode(k["key"])).encrypt(iv, gzip.compress(raw, mtime=0), None)
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iter": k["iter"], "salt": k["salt"], "iv": b64(iv), "ct": b64(ct)}


def site_url():
    url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    owner, repo = url.rstrip("/").removesuffix(".git").split("github.com")[-1].strip("/:").split("/")[-2:]
    return f"https://{owner.lower()}.github.io/{repo}/"


def restore_ads():
    """Unpack ads.enc.json from the live website into ads_spend/ (for the refresh on GitHub, which has no ads_spend/)."""
    import urllib.request
    k = json.loads(KEY_FILE.read_text())
    try:
        with urllib.request.urlopen(site_url() + "ads.enc.json", timeout=30) as r:
            enc = json.load(r)
    except Exception as e:  # noqa: BLE001
        return print(f"No ads.enc.json on the website yet ({e}); Google Ads spend stays empty.")
    raw = gzip.decompress(AESGCM(base64.b64decode(k["key"])).decrypt(base64.b64decode(enc["iv"]),
                                                                    base64.b64decode(enc["ct"]), None))
    ADS.mkdir(exist_ok=True)
    files = json.loads(raw)
    for f in files:
        dest = ADS / Path(f["name"]).name
        dest.write_bytes(base64.b64decode(f["data"]))
        os.utime(dest, (f["mtime"], f["mtime"]))
    print(f"Restored {len(files)} Google Ads file(s) into ads_spend/.")


def build():
    if not KEY_FILE.exists():
        sys.exit("No website key yet. Run once: python3 site/publish.py --init")
    if not DATA.exists():
        sys.exit("No portal-demo/data.json. Run: python3 api/refresh_api.py")
    enc = encrypt(DATA.read_bytes())
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir()
    (OUT / "data.enc.json").write_text(json.dumps(enc))
    ads = [p for p in sorted(ADS.glob("*")) if p.is_file()] if ADS.exists() else []
    (OUT / "ads.enc.json").write_text(json.dumps(encrypt(json.dumps(
        [{"name": p.name, "mtime": p.stat().st_mtime, "data": b64(p.read_bytes())} for p in ads]).encode())))
    for src, dst in ((ROOT / "auth" / "login.html", "index.html"), (ROOT / "portal-demo" / "index.html", "portal.html")):
        html = src.read_text()
        html = html.replace("<head>", "<head>\n" + MARK + '\n<meta name="robots" content="noindex,nofollow">', 1)
        (OUT / dst).write_text(html)
    (OUT / ".nojekyll").write_text("")
    (OUT / "robots.txt").write_text("User-agent: *\nDisallow: /\n")
    for f in OUT.iterdir():                                     # last check: nothing readable slipped in
        text = f.read_text(errors="ignore")
        if f.name not in ("data.enc.json", "ads.enc.json") and ('"daily"' in text or "client_secret" in text and "installed" in text):
            sys.exit(f"Refusing to publish: {f.name} looks like it contains private data.")
    print(f"Built {OUT.relative_to(ROOT)}/: index.html (login), portal.html, data.enc.json "
          f"({len(enc['ct']) * 3 // 4 // 1024} KB encrypted, from {DATA.stat().st_size // 1024} KB of data), "
          f"ads.enc.json ({len(ads)} Google Ads file(s)).")


def push():
    def git(*a, cwd=OUT, check=True):
        return subprocess.run(["git", *a], cwd=cwd, check=check, capture_output=True, text=True).stdout.strip()
    url = git("remote", "get-url", "origin", cwd=ROOT)
    name = git("config", "user.name", cwd=ROOT, check=False) or "G-Tech Portal"
    email = git("config", "user.email", cwd=ROOT, check=False) or "portal@localhost"
    git("init", "-q")
    git("checkout", "-q", "-b", "gh-pages")
    git("add", "-A")
    git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-q", "-m", "Publish portal")
    print(f"Pushing to gh-pages on {url} ...")
    r = subprocess.run(["git", "push", "--force", "-q", url, "gh-pages:gh-pages"], cwd=OUT)
    shutil.rmtree(OUT / ".git", ignore_errors=True)
    if r.returncode:
        sys.exit("Push failed (see the message above). Your site was built in _site/.")
    m = url.rstrip("/").removesuffix(".git").split("github.com")[-1].strip("/:").split("/")
    if len(m) == 2:
        print(f"Published. In a minute or two: https://{m[0].lower()}.github.io/{m[1]}/")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--init", action="store_true", help="set up the website key from the access ID (once)")
    ap.add_argument("--refresh", action="store_true", help="fetch fresh data from Google before publishing")
    ap.add_argument("--build-only", action="store_true", help="build _site/ but do not push")
    ap.add_argument("--restore-ads", action="store_true", help="unpack ads_spend/ from the live site's ads.enc.json")
    a = ap.parse_args()
    if a.init:
        return init()
    if a.restore_ads:
        return restore_ads()
    if a.refresh:
        subprocess.run([sys.executable, str(ROOT / "api" / "refresh_api.py")], check=True, cwd=ROOT)
    build()
    if not a.build_only:
        push()


if __name__ == "__main__":
    main()
