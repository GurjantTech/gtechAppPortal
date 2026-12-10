#!/usr/bin/env python3
"""Fill the G-Tech Apps Portal from the Google Analytics (Firebase) and AdMob APIs, history included.

    python3 api/refresh_api.py            # writes portal-demo/data.json
    python3 api/refresh_api.py --check    # only show which apps were found in Analytics and AdMob
    python3 api/refresh_api.py --ads-only # only re-import Google Ads spend CSVs from ads_spend/ (seconds)

Why this exists: the BigQuery export starts on the day it is linked, with no back-fill. Firebase Analytics data
lives in a Google Analytics 4 property per Firebase project, and that keeps the history the Firebase screens show.

Where each number comes from
  * Google Analytics Data API: active / new users (paid vs organic by first-user channel), sessions, crashes,
    purchasers and IAP revenue per day; event counts and users (features); D1/D7/D30 retention from daily cohorts.
  * AdMob API: ad revenue and impressions per day, and by ad format and ad unit.
  Not available from aggregated APIs (needs the BigQuery export, per user): LTV per install, activation, campaigns.

Login (once): gcloud auth application-default login --client-id-file=secrets/client_secret.json \
    --scopes=https://www.googleapis.com/auth/analytics.readonly,https://www.googleapis.com/auth/admob.readonly,https://www.googleapis.com/auth/cloud-platform
Free: both APIs are quota based with no charge. Uses only the Python standard library.
"""
import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ads_csv  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "apps.json"
OUT = ROOT / "portal-demo" / "data.json"
ADS_DIR = ROOT / "ads_spend"
LIFETIME_START = dt.date(2019, 1, 1)
PORTAL_TZ = ZoneInfo(os.environ.get("PORTAL_TZ", "Asia/Kolkata"))  # what "today" means
HISTORY_DAYS = 180          # 90-day view + the 90 days before it, for comparisons
COHORT_DAYS = 90            # install-day cohorts used for retention
COHORT_BATCH = 30
QUOTA_PROJECT = "brainbuzz-c42b2"   # project whose API quota is used (APIs enabled there)
GA = "https://analyticsdata.googleapis.com/v1beta"
ADMIN = "https://analyticsadmin.googleapis.com/v1beta"
ADMOB = "https://admob.googleapis.com/v1"
AUTO_EVENTS = {"first_open", "session_start", "user_engagement", "screen_view", "app_update", "os_update", "app_remove",
               "app_clear_data", "app_exception", "notification_receive", "notification_open", "notification_dismiss",
               "notification_foreground", "firebase_campaign", "ad_impression", "ad_revenue", "ad_click", "ad_exposure",
               "ad_query", "ad_reward", "in_app_purchase", "dynamic_link_first_open",
               "firebase_in_app_message_impression"}
FEAT_ZERO = {f"{k}{w}": 0 for k in ("c", "u") for w in (1, 7, 30, 90)}
ZERO = {"active": 0, "newU": 0, "newPaid": 0, "newOrg": 0, "sessions": 0, "adRev": 0, "imps": 0, "purchasers": 0,
        "iap": 0, "crashes": 0, "spend": 0, "adsInstalls": 0}


class Api:
    def __init__(self):
        adc = os.environ.get("GOOGLE_ADC_JSON")   # GitHub Actions: the gcloud login file, from a repository secret
        if adc:
            c = json.loads(adc)
            body = urllib.parse.urlencode({"client_id": c["client_id"], "client_secret": c["client_secret"],
                                           "refresh_token": c["refresh_token"], "grant_type": "refresh_token"}).encode()
            try:
                with urllib.request.urlopen("https://oauth2.googleapis.com/token", body, timeout=30) as r:
                    self.token = json.load(r)["access_token"]
            except urllib.error.HTTPError as e:
                sys.exit(f"Google login from GOOGLE_ADC_JSON failed (HTTP {e.code}). Log in again and update the secret.")
            return
        gcloud =shutil.which("gcloud") or str(Path.home() / "google-cloud-sdk/bin/gcloud")
        r = subprocess.run([gcloud, "auth", "application-default", "print-access-token"], capture_output=True, text=True)
        if r.returncode:
            sys.exit("Not logged in. Run the login command at the top of this file.\n" + r.stderr.strip())
        self.token = r.stdout.strip()

    def call(self, url, body=None):
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                     method="POST" if body is not None else "GET")
        req.add_header("Authorization", "Bearer " + self.token)
        req.add_header("x-goog-user-project", QUOTA_PROJECT)
        req.add_header("Content-Type", "application/json")
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(5 * (attempt + 1))
                    continue
                self._raise(e)
            except (TimeoutError, urllib.error.URLError, ConnectionError) as e:
                if attempt == 3:
                    raise RuntimeError(f"network: {e}") from None
                print(f"    (network timeout, retrying {attempt + 1}/3)")
                time.sleep(5 * (attempt + 1))

    @staticmethod
    def _raise(e):
        msg = e.read().decode(errors="replace")
        try:
            msg = json.loads(msg)["error"]["message"]
        except Exception:
            pass
        raise RuntimeError(f"{e.code}: {msg}") from None

    def pages(self, url, key):
        out, tok = [], None
        while True:
            d = self.call(url + ("&" if "?" in url else "?") + "pageSize=200" + (f"&pageToken={tok}" if tok else ""))
            out += d.get(key, [])
            tok = d.get("nextPageToken")
            if not tok:
                return out

    def report(self, prop, body):
        rows, offset = [], 0
        while True:
            d = self.call(f"{GA}/{prop}:runReport", {**body, "limit": 100000, "offset": offset})
            dims = [h["name"] for h in d.get("dimensionHeaders", [])]
            mets = [h["name"] for h in d.get("metricHeaders", [])]
            for r in d.get("rows", []):
                row = {n: v["value"] for n, v in zip(dims, r["dimensionValues"])}
                row.update({n: float(v["value"] or 0) for n, v in zip(mets, r["metricValues"])})
                rows.append(row)
            offset += len(d.get("rows", []))
            if not d.get("rows") or offset >= d.get("rowCount", 0):
                return rows


def find_properties(api):
    """package name -> (GA4 property, currency, stream id), from every Analytics property this login can read."""
    found = {}
    for acc in api.pages(f"{ADMIN}/accountSummaries", "accountSummaries"):
        for p in acc.get("propertySummaries", []):
            prop = p["property"]
            try:
                streams = api.pages(f"{ADMIN}/{prop}/dataStreams", "dataStreams")
                cur = api.call(f"{ADMIN}/{prop}").get("currencyCode", "USD")
            except RuntimeError as e:
                print(f"  ! {prop}: {e}")
                continue
            for s in streams:
                pkg = s.get("androidAppStreamData", {}).get("packageName")
                if pkg:
                    found[pkg] = (prop, cur, s["name"].rsplit("/", 1)[1])
    return found


def admob_report(api, account, start, end, dims):
    spec = {"dateRange": {"startDate": {"year": start.year, "month": start.month, "day": start.day},
                          "endDate": {"year": end.year, "month": end.month, "day": end.day}},
            "dimensions": dims, "metrics": ["ESTIMATED_EARNINGS", "IMPRESSIONS"]}
    out = []
    for x in api.call(f"{ADMOB}/{account}/networkReport:generate", {"reportSpec": spec}):
        r = x.get("row")
        if not r:
            continue
        dv, mv = r["dimensionValues"], r["metricValues"]
        out.append({**{k: dv.get(k, {}).get("value") for k in dims},
                    **{k + "_label": dv.get(k, {}).get("displayLabel") for k in dims},
                    "rev": int(mv.get("ESTIMATED_EARNINGS", {}).get("microsValue", 0)) / 1e6,
                    "imps": int(mv.get("IMPRESSIONS", {}).get("integerValue", 0))})
    return out


def users_by_channel(api, prop, stream, last):
    """All-time users by first-user channel (paid = Google Ads etc.), their ad revenue, and who is still active."""
    flt = {"dimensionFilter": {"filter": {"fieldName": "streamId", "stringFilter": {"value": stream}}}} if stream else {}
    out = {"paid": {"users": 0, "ad_rev": 0}, "organic": {"users": 0, "ad_rev": 0}, "sources": {}}
    for r in api.report(prop, {"dateRanges": [{"startDate": LIFETIME_START.isoformat(), "endDate": last.isoformat()}],
                               "dimensions": [{"name": "firstUserDefaultChannelGroup"}, {"name": "firstUserSourceMedium"}],
                               "metrics": [{"name": "totalUsers"}, {"name": "totalAdRevenue"}], **flt}):
        k = "paid" if is_paid(r["firstUserDefaultChannelGroup"]) else "organic"
        out[k]["users"] += r["totalUsers"]
        out[k]["ad_rev"] += r["totalAdRevenue"]
        if k == "paid":
            out["sources"][r["firstUserSourceMedium"]] = out["sources"].get(r["firstUserSourceMedium"], 0) + r["totalUsers"]
    for days in (7, 30):
        for r in api.report(prop, {"dateRanges": [{"startDate": (last - dt.timedelta(days=days - 1)).isoformat(), "endDate": last.isoformat()}],
                                   "dimensions": [{"name": "firstUserDefaultChannelGroup"}], "metrics": [{"name": "activeUsers"}], **flt}):
            k = "paid" if is_paid(r["firstUserDefaultChannelGroup"]) else "organic"
            out[k][f"active{days}"] = out[k].get(f"active{days}", 0) + r["activeUsers"]
    return out


def admob_lifetime(api, admob_ids, last):
    """All-time AdMob earnings per app (every app in the account, also apps not in the portal)."""
    out = {}
    for acc in {acc for acc, _ in admob_ids.values()}:
        for r in admob_report(api, acc, LIFETIME_START, last, ["APP"]):
            pkg = admob_ids.get(r["APP"], (None, None))[1]
            out[r["APP"]] = {"package": pkg, "label": r["APP_label"], "rev": r["rev"], "imps": r["imps"]}
    return out


def is_auto(event):
    """Automatic Firebase events and ad-tracking events: kept out of the 'features' charts."""
    e = event.lower()
    return e in AUTO_EVENTS or e.startswith("ad_") or "_ad_" in e or e.endswith("_ad") or e == "(not set)"


def is_paid(channel):
    c = (channel or "").lower()
    return c.startswith("paid") or c in ("cross-network", "display", "audio")


def apply_overview_zip(data, cfg):
    """Newest Google Ads 'Overview cards' zip in ads_spend/ -> data["ads_overview"] (all-time spend per campaign)."""
    zips = sorted(ADS_DIR.glob("*.zip"), key=lambda p: p.stat().st_mtime)
    data["ads_overview"] = None
    if not zips:
        return
    ov, problems = ads_csv.read_overview_zip(zips[-1])
    for p in problems:
        print("  ! Google Ads zip:", p)
    if not ov:
        return
    cur = data.get("ad_currency") or "USD"
    # cost_cur = the same spend converted into the portal currency (e.g. ₹ ÷ 84 = $). It is NOT cost per conversion:
    # the Campaigns card has no installs column, so per-campaign cost per install is unknown.
    conv = lambda v: ads_csv.to_usd(v, ov["currency"], cur) if v is not None else None  # noqa: E731
    lifetime = (data.get("admob_lifetime") or {}).get("apps", [])
    pkg_name = {a["package"]: a["name"] for a in cfg["apps"]}
    norm = lambda x: "".join(ch for ch in x.lower() if ch.isalnum())  # noqa: E731
    for c in ov["campaigns"]:
        c["cost_cur"] = conv(c["cost"])
        app = ads_csv.campaign_app(c["name"], cfg["apps"])
        pkg = next((a["package"] for a in cfg["apps"] if a["name"] == app), None)
        if not app:   # an app that is in AdMob but not in the portal: match the first word of its AdMob name
            for l in lifetime:
                word = norm((l.get("label") or "").replace(":", " ").split()[0] if l.get("label") else "")
                if len(word) >= 4 and word in norm(c["name"]):
                    app, pkg = (l["label"].split(":")[0].strip(), l["package"])
                    break
        c["app"], c["package"], c["in_portal"] = app, pkg, pkg in pkg_name
        if pkg in pkg_name:
            c["app"] = pkg_name[pkg]
    if ov["series"]:
        for pt in ov["series"]["points"]:
            pt["cost_cur"] = conv(pt["cost"])
    for k in ("networks", "devices"):
        for x in ov[k]:
            x["cost_cur"] = conv(x["cost"])
    data["ads_overview"] = ov
    tot = sum(c["cost"] for c in ov["campaigns"])
    print(f"Google Ads overview ({zips[-1].name}): {len(ov['campaigns'])} campaigns, {ov['start']} .. {ov['end']}, "
          f"total {tot:,.2f} {ov['currency'] or ''}")
    for c in ov["campaigns"]:
        if not c["app"]:
            print(f"  ! Campaign not matched to an app: {c['name']!r}. Add a word from its name to \"ads_campaign_match\" in apps.json.")


def apply_ads(data, cfg):
    """Google Ads spend from ads_spend/*.csv into daily[app][i].spend, campaigns, and all-time totals."""
    ADS_DIR.mkdir(exist_ok=True)
    apply_overview_zip(data, cfg)
    rows, problems = ads_csv.read_folder(ADS_DIR)
    for p in problems:
        print("  ! Google Ads CSV:", p)
    cur = data.get("ad_currency") or "USD"
    ix = {d: i for i, d in enumerate(data["dates"])}
    last = dt.date.fromisoformat(data["last_date"])
    today = data.get("today") or {}
    series_all = list(data["daily"].values()) + [[r] for r in today.get("daily", {}).values()]
    for series in series_all:
        for d in series:
            d["spend"], d["adsInstalls"] = 0, 0
    total, camps, unmatched, currencies, first, latest = defaultdict(float), {}, defaultdict(float), set(), None, None
    for (day, camp), r in rows.items():
        app = ads_csv.campaign_app(camp, cfg["apps"])
        cost = ads_csv.to_usd(r["cost"], r["currency"], cur)
        if r["currency"]:
            currencies.add(r["currency"])
        if not app:
            unmatched[camp] += cost
            continue
        first, latest = min(first or day, day), max(latest or day, day)
        total[app] += cost
        c = camps.setdefault((app, camp), {"app": app, "camp": camp, "spend_all": 0, "installs_all": 0,
                                           **{f"{k}{w}": 0 for k in ("s", "inst", "clk") for w in (1, 7, 30, 90)}})
        c["spend_all"] += cost
        c["installs_all"] += r["installs"]
        age = (last - day).days
        for w in (1, 7, 30, 90):   # 1 = today (partial day), the others end yesterday
            if (age == -1) if w == 1 else (0 <= age < w):
                c[f"s{w}"] += cost
                c[f"inst{w}"] += r["installs"]
                c[f"clk{w}"] += r["clicks"]
        i = ix.get(day.isoformat())
        d = data["daily"][app][i] if i is not None else (
            today["daily"].get(app) if today and day.isoformat() == today["date"] else None)
        if d is not None:
            d["spend"] += cost
            d["adsInstalls"] += r["installs"]
    data["campaigns"] = list(camps.values())
    data["ads_spend"] = {"connected": bool(rows), "first_date": first and first.isoformat(),
                         "last_date": latest and latest.isoformat(), "source_currency": sorted(currencies),
                         "all_time": dict(total),
                         "unmatched": [{"camp": k, "spend": v} for k, v in sorted(unmatched.items(), key=lambda x: -x[1])]}
    if rows:
        print(f"Google Ads: {len(rows)} day-campaign rows, {first} .. {latest}; spend all time: "
              + ", ".join(f"{k} {v:.2f}" for k, v in total.items()) + f" ({cur})")
    elif not data.get("ads_overview"):
        print(f"Google Ads: no CSV or zip in {ADS_DIR.relative_to(ROOT)}/ yet.")
    for u in data["ads_spend"]["unmatched"]:
        print(f"  ! Campaign not matched to an app: {u['camp']!r} ({u['spend']:.2f}). "
              'Add a word from its name to "ads_campaign_match" for that app in apps.json.')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="only list which apps were found")
    ap.add_argument("--ads-only", action="store_true", help="only re-import Google Ads spend into the existing data.json")
    args = ap.parse_args()

    cfg = json.loads(CONFIG.read_text())
    if args.ads_only:
        if not OUT.exists():
            sys.exit("No data.json yet: run without --ads-only first.")
        data = json.loads(OUT.read_text())
        apply_ads(data, cfg)
        OUT.write_text(json.dumps(data, separators=(",", ":")))
        return
    api = Api()
    today = dt.datetime.now(PORTAL_TZ).date()
    last = today - dt.timedelta(days=1)          # last complete day: the 7/30/90-day views end here
    since = last - dt.timedelta(days=HISTORY_DAYS - 1)
    days = [(since + dt.timedelta(days=i)).isoformat() for i in range(HISTORY_DAYS)]
    ix = {d: i for i, d in enumerate(days)}

    print("Finding Analytics properties ...")
    props = find_properties(api)
    print("Finding AdMob apps ...")
    accounts = api.call(f"{ADMOB}/accounts").get("account", [])
    admob_ids, ad_cur = {}, None
    for acc in accounts:
        ad_cur = ad_cur or acc.get("currencyCode")
        for a in api.pages(f"{ADMOB}/{acc['name']}/apps", "apps"):
            pkg = a.get("linkedAppInfo", {}).get("appStoreId")
            if pkg:
                admob_ids[a["appId"]] = (acc["name"], pkg)
    by_pkg = {pkg: app_id for app_id, (_, pkg) in admob_ids.items()}

    print()
    for a in cfg["apps"]:
        prop = a.get("ga4_property") or props.get(a["package"], (None,))[0]
        print(f"  {a['name']:<12} Analytics: {prop or 'NOT FOUND (property is in another Google account?)':<30}"
              f" AdMob: {'yes' if a['package'] in by_pkg else 'NOT FOUND'}")
    if args.check:
        return

    names = [a["name"] for a in cfg["apps"]]
    daily = {n: [dict(ZERO) for _ in days] for n in names}
    today_daily = {n: dict(ZERO) for n in names}   # today so far (still incomplete), for the "Today" view

    def day_row(app, d):
        """The daily row of an app for ISO day d (also today), or None outside the range."""
        if d == today.isoformat():
            return today_daily[app]
        return daily[app][ix[d]] if d in ix else None
    data = {"source": "api", "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "first_date": since.isoformat(), "last_date": last.isoformat(), "dates": days, "ad_currency": ad_cur,
            "apps": [{k: a.get(k) for k in ("name", "package", "play_store_url", "firebase_project", "bigquery_dataset",
                                             "core_events", "iap")} for a in cfg["apps"]],
            "daily": daily, "today": {"date": today.isoformat(), "daily": today_daily}, "retention": {}, "cohorts": {}, "activation": {}, "ltv": {}, "campaigns": [],
            "features": {}, "ads": {}, "missing": {}}
    rng = {"startDate": since.isoformat(), "endDate": today.isoformat()}
    gad = lambda s: f"{s[:4]}-{s[4:6]}-{s[6:]}"  # noqa: E731  GA/AdMob YYYYMMDD -> ISO

    # ---- AdMob: revenue per day, and by format + ad unit
    pkg_app = {a["package"]: a["name"] for a in cfg["apps"]}
    for acc in {acc for acc, _ in admob_ids.values()}:
        print("AdMob: daily revenue ...")
        for r in admob_report(api, acc, since, today, ["DATE", "APP"]):
            app = pkg_app.get(admob_ids.get(r["APP"], (None, None))[1])
            row = app and day_row(app, gad(r["DATE"]))
            if row:
                row["adRev"] += r["rev"]
                row["imps"] += r["imps"]
        print("AdMob: formats and ad units ...")
        units = {u["adUnitId"]: u.get("displayName", u["adUnitId"]) for u in api.pages(f"{ADMOB}/{acc}/adUnits", "adUnits")}
        agg = defaultdict(lambda: {f"{k}{w}": 0 for k in ("r", "i") for w in (1, 7, 30, 90)})
        for r in admob_report(api, acc, last - dt.timedelta(days=89), today, ["DATE", "APP", "FORMAT", "AD_UNIT"]):
            app = pkg_app.get(admob_ids.get(r["APP"], (None, None))[1])
            if not app:
                continue
            age = (last - dt.date.fromisoformat(gad(r["DATE"]))).days
            k = agg[(app, (r["FORMAT"] or "other").lower(), units.get(r["AD_UNIT"], r["AD_UNIT"]))]
            for w in (1, 7, 30, 90):   # 1 = today (age -1), the others end yesterday
                if (age == -1) if w == 1 else (0 <= age < w):
                    k[f"r{w}"] += r["rev"]
                    k[f"i{w}"] += r["imps"]
        for (app, fmt, unit), v in agg.items():
            data["ads"].setdefault(app, []).append({"format": fmt, "placement": unit, "currency": ad_cur, **v})

    print("AdMob: all-time earnings per app ...")
    data["admob_lifetime"] = {"since": LIFETIME_START.isoformat(), "until": last.isoformat(),
                              "apps": list(admob_lifetime(api, admob_ids, last).values())}

    # ---- Google Analytics, per app
    for a in cfg["apps"]:
        name = a["name"]
        prop, cur, stream = (a["ga4_property"], "USD", None) if a.get("ga4_property") else props.get(a["package"], (None,) * 3)
        if not prop:
            data["missing"][name] = "analytics"
            continue
        print(f"Analytics: {name} ({prop}) ...")
        # One property can hold several apps (one Firebase project): every report is filtered to this app's stream.
        flt = {"dimensionFilter": {"filter": {"fieldName": "streamId", "stringFilter": {"value": stream}}}} if stream else {}
        try:
            for r in api.report(prop, {"dateRanges": [rng], "dimensions": [{"name": "date"}],
                                       "metrics": [{"name": m} for m in ("activeUsers", "newUsers", "sessions",
                                                   "totalPurchasers", "purchaseRevenue", "crashAffectedUsers")], **flt}):
                d = day_row(name, gad(r["date"]))
                if d is None:
                    continue
                d.update(active=r["activeUsers"], newU=r["newUsers"], sessions=r["sessions"],
                         purchasers=r["totalPurchasers"], crashes=r["crashAffectedUsers"],
                         iap=r["purchaseRevenue"] / (84 if cur == "INR" else 1))
                d["newOrg"] = r["newUsers"]
            for r in api.report(prop, {"dateRanges": [rng], "dimensions": [{"name": "date"}, {"name": "firstUserDefaultChannelGroup"}],
                                       "metrics": [{"name": "newUsers"}], **flt}):
                if is_paid(r["firstUserDefaultChannelGroup"]):
                    d = day_row(name, gad(r["date"]))
                    if d is None:
                        continue
                    d["newPaid"] += r["newUsers"]
                    d["newOrg"] -= r["newUsers"]

            # features: event counts / users today and over 7, 30, 90 days, plus the last day each event arrived
            feats = {}
            for w in (1, 7, 30, 90):
                end = today if w == 1 else last
                for r in api.report(prop, {"dateRanges": [{"startDate": (end - dt.timedelta(days=w - 1)).isoformat(),
                                                           "endDate": end.isoformat()}],
                                           "dimensions": [{"name": "eventName"}],
                                           "metrics": [{"name": "eventCount"}, {"name": "totalUsers"}], **flt}):
                    f = feats.setdefault(r["eventName"], {"event": r["eventName"], "auto": is_auto(r["eventName"]),
                                                          "last_seen": None, **FEAT_ZERO})
                    f[f"c{w}"], f[f"u{w}"] = r["eventCount"], r["totalUsers"]
            for r in api.report(prop, {"dateRanges": [rng], "dimensions": [{"name": "eventName"}, {"name": "date"}],
                                       "metrics": [{"name": "eventCount"}], **flt}):
                f = feats.setdefault(r["eventName"], {"event": r["eventName"], "auto": is_auto(r["eventName"]),
                                                      "last_seen": None, **FEAT_ZERO})
                d = gad(r["date"])
                if r["eventCount"] and (f["last_seen"] is None or d > f["last_seen"]):
                    f["last_seen"] = d
            data["features"][name] = list(feats.values())

            # retention: daily install cohorts of the last COHORT_DAYS days
            cohorts = []
            start = last - dt.timedelta(days=COHORT_DAYS - 1)
            for b in range(0, COHORT_DAYS, COHORT_BATCH):
                batch = [(start + dt.timedelta(days=b + i)).isoformat() for i in range(min(COHORT_BATCH, COHORT_DAYS - b))]
                body = {"dimensions": [{"name": "cohort"}, {"name": "cohortNthDay"}, {"name": "firstUserDefaultChannelGroup"}],
                        "metrics": [{"name": "cohortActiveUsers"}, {"name": "cohortTotalUsers"}],
                        "cohortSpec": {"cohorts": [{"name": c, "dimension": "firstSessionDate",
                                                    "dateRange": {"startDate": c, "endDate": c}} for c in batch],
                                       "cohortsRange": {"granularity": "DAILY", "startOffset": 0, "endOffset": 30}}, **flt}
                cohorts += api.report(prop, body)
            size, kept, chsize = defaultdict(float), defaultdict(float), defaultdict(float)
            for r in cohorts:
                ch = "Paid" if is_paid(r["firstUserDefaultChannelGroup"]) else "Organic"
                nth = int(r["cohortNthDay"])
                kept[(r["cohort"], nth)] += r["cohortActiveUsers"]
                kept[(r["cohort"], nth, ch)] += r["cohortActiveUsers"]
                if nth == 0:
                    size[r["cohort"]] += r["cohortTotalUsers"]
                    chsize[(r["cohort"], ch)] += r["cohortTotalUsers"]
            tot = {k: [0, 0] for k in (1, 3, 7, 14, 30)}
            chtot = {ch: {k: [0, 0] for k in (1, 7, 30)} for ch in ("Paid", "Organic")}
            for (c, ch), n in chsize.items():
                for k in (1, 7, 30):
                    if n and dt.date.fromisoformat(c) + dt.timedelta(days=k) <= last:
                        chtot[ch][k][0] += n
                        chtot[ch][k][1] += kept[(c, k, ch)]
            weeks = {}
            for c, n in size.items():
                if not n:
                    continue
                cd = dt.date.fromisoformat(c)
                wk = (cd - dt.timedelta(days=cd.weekday())).isoformat()
                w = weeks.setdefault(wk, {"week": wk, "n": 0, **{f"d{k}": [0, 0] for k in (1, 3, 7, 14, 30)}})
                w["n"] += n
                for k in (1, 3, 7, 14, 30):
                    if cd + dt.timedelta(days=k) <= last:
                        for t in (tot[k], w[f"d{k}"]):
                            t[0] += n
                            t[1] += kept[(c, k)]
            rate = lambda e, r: {"rate": r / e if e else None, "n": e}  # noqa: E731
            if size:
                data["retention"][name] = {ch: {"n": sum(n for (c, x), n in chsize.items() if x == ch),
                                                **{f"d{k}": rate(*chtot[ch][k]) for k in (1, 7, 30)}}
                                           for ch in ("Paid", "Organic") if any(x == ch and n for (c, x), n in chsize.items())}
            cutoff = (last - dt.timedelta(days=56)).isoformat()
            data["cohorts"][name] = [{"week": w["week"], "n": w["n"], **{f"d{k}": rate(*w[f"d{k}"]) for k in (1, 3, 7, 14, 30)}}
                                     for w in sorted(weeks.values(), key=lambda x: x["week"]) if w["week"] > cutoff]
        except RuntimeError as e:
            print(f"  ! {name}: {e}")
            data["missing"][name] = "analytics"

    # ---- users from ads per app (every app with Analytics: portal apps and other AdMob apps)
    pkgs = {a["package"] for a in cfg["apps"]} | {pkg for _, pkg in admob_ids.values()}
    data["acquisition"] = {}
    for pkg in sorted(pkgs):
        if pkg not in props:
            continue
        prop, _, stream = props[pkg]
        print(f"Analytics: users from ads, {pkg} ...")
        try:
            data["acquisition"][pkg] = users_by_channel(api, prop, stream, last)
        except RuntimeError as e:
            print(f"  ! {pkg}: {e}")

    apply_ads(data, cfg)
    OUT.write_text(json.dumps(data, separators=(",", ":")))
    print(f"\nWrote {OUT.relative_to(ROOT)}: {since} .. {last}, {len(names)} apps"
          + (f"; no Analytics access for: {', '.join(data['missing'])}" if data["missing"] else "") + ".")


if __name__ == "__main__":
    main()
