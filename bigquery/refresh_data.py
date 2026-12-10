#!/usr/bin/env python3
"""Daily refresh for the G-Tech Apps Portal.

    python3 bigquery/refresh_data.py --setup     # first time (and after adding an app): create gtech_bi tables + views
    python3 bigquery/refresh_data.py             # every day: load new days, then write portal-demo/data.json
    python3 bigquery/refresh_data.py --dry-run   # show how much each query would read, change nothing

Cost control
  * Raw Firebase events are read only for days not loaded yet, plus the last 3 days again (Firebase adds late
    events for up to 72 hours), in chunks of at most 7 days.
  * The portal export reads only the small summary tables, never the raw export.
  * Every query runs with a maximum-bytes-billed cap (--max-gb, default 20 GB): a query that would read more
    fails instead of costing money.

Needs the Google Cloud CLI (`bq`, `gcloud`) logged in with an account that can read the Firebase export datasets
and write dataset gtech_bi in the hub project. Uses only the Python standard library.
"""
import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "apps.json"
SETUP_SQL = ROOT / "bigquery" / "gtech_bi_setup.sql"
LOAD_SQL = ROOT / "bigquery" / "gtech_bi_load.sql"
OUT = ROOT / "portal-demo" / "data.json"
HISTORY_DAYS = 180       # what the portal can show (90-day view + the 90 days before it)
FIRST_LOAD_DAYS = 120    # how far back the very first load goes, at most
LATE_DAYS = 3            # reload this many recent days every run
CHUNK_DAYS = 7


class BQ:
    def __init__(self, project: str, max_gb: float, dry_run: bool):
        self.project, self.max_bytes, self.dry_run = project, int(max_gb * 1024 ** 3), dry_run
        self.scanned = 0

    def query(self, sql: str, params: dict | None = None, label: str = "query", fetch: bool = True):
        cmd = ["bq", f"--project_id={self.project}", "--quiet", "query", "--use_legacy_sql=false",
               f"--maximum_bytes_billed={self.max_bytes}", "--format=json", "--max_rows=1000000"]
        if self.dry_run:
            cmd.append("--dry_run")
        for name, (typ, val) in (params or {}).items():
            cmd.append(f"--parameter={name}:{typ}:{val}")
        res = subprocess.run(cmd, input=sql, capture_output=True, text=True)
        if res.returncode != 0:
            msg = (res.stdout + res.stderr).strip()
            if "bytes billed" in msg.lower() or "maximum_bytes_billed" in msg.lower():
                msg += f"\n  -> stopped by the cost cap ({self.max_bytes / 1024 ** 3:.0f} GB). Raise --max-gb only if this is expected."
            sys.exit(f"BigQuery error in {label}:\n  {msg}")
        if self.dry_run:
            print(f"  [dry run] {label}: {res.stdout.strip() or res.stderr.strip()}")
            return []
        if not fetch:
            return []
        out = res.stdout.strip()
        return json.loads(out) if out.startswith("[") else []


def num(v, cast=float):
    try:
        return cast(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def check_tools():
    for tool in ("bq", "gcloud"):
        if not shutil.which(tool):
            sys.exit(f"'{tool}' not found. Install the Google Cloud CLI: https://cloud.google.com/sdk/docs/install")
    acct = subprocess.run(["gcloud", "auth", "list", "--filter=status:ACTIVE", "--format=value(account)"],
                          capture_output=True, text=True).stdout.strip()
    if not acct:
        sys.exit("Not logged in. Run:  gcloud auth login")
    return acct


def generate():
    res = subprocess.run([sys.executable, str(ROOT / "bigquery" / "generate_setup.py")], capture_output=True, text=True)
    if res.returncode != 0:
        sys.exit(res.stdout + res.stderr)
    print(res.stdout.strip())


def load(bq: BQ, hub: str, cfg: dict):
    sources = sorted({(a["firebase_project"], a["bigquery_dataset"]) for a in cfg["apps"]
                      if a.get("bigquery_dataset", "").startswith("analytics_") and a["bigquery_dataset"][10:].isdigit()})
    yesterday = dt.date.today() - dt.timedelta(days=1)
    # earliest raw export day available in any source dataset (metadata query, reads ~nothing)
    earliest = None
    for project, dataset in sources:
        rows = BQ(project, 1, False).query(
            f"SELECT MIN(table_name) AS t FROM `{project}.{dataset}.INFORMATION_SCHEMA.TABLES` "
            f"WHERE REGEXP_CONTAINS(table_name, r'^events_[0-9]{{8}}$')", label=f"export start {project}.{dataset}")
        t = rows[0].get("t") if rows else None
        if t:
            d = dt.datetime.strptime(t[-8:], "%Y%m%d").date()
            earliest = d if earliest is None else min(earliest, d)
        else:
            print(f"  ! {project}.{dataset}: no daily export tables yet (the first one appears ~24 h after linking)")
    if earliest is None:
        print("No raw export data yet; nothing to load.")
        return
    rows = bq.query(f"SELECT CAST(MAX(event_date) AS STRING) AS d FROM `{hub}.gtech_bi.user_daily`", label="last loaded day")
    last = rows[0].get("d") if rows else None
    if last:
        start = max(dt.date.fromisoformat(last) - dt.timedelta(days=LATE_DAYS - 1), earliest)
    else:
        start = max(earliest, yesterday - dt.timedelta(days=FIRST_LOAD_DAYS - 1))
    if start > yesterday:
        print("Already up to date.")
        return
    sql = LOAD_SQL.read_text()
    cur = start
    while cur <= yesterday:
        end = min(cur + dt.timedelta(days=CHUNK_DAYS - 1), yesterday)
        print(f"  loading {cur} .. {end}")
        bq.query(sql, {"start_date": ("DATE", cur.isoformat()), "end_date": ("DATE", end.isoformat())},
                 label=f"load {cur}..{end}", fetch=False)
        cur = end + dt.timedelta(days=1)


def export(bq: BQ, hub: str, cfg: dict):
    T = f"`{hub}.gtech_bi"
    q = lambda sql, label: bq.query(sql.replace("`T.", T + "."), label=label)  # noqa: E731
    last_rows = q("SELECT CAST(MAX(event_date) AS STRING) AS d, CAST(MIN(event_date) AS STRING) AS f FROM `T.user_daily`", "range")
    if bq.dry_run:
        last = dt.date.today() - dt.timedelta(days=1)
        first = last
    else:
        if not last_rows or not last_rows[0].get("d"):
            sys.exit("gtech_bi.user_daily is empty: nothing to export yet.")
        last = dt.date.fromisoformat(last_rows[0]["d"])
        first = dt.date.fromisoformat(last_rows[0]["f"])
    since = max(first, last - dt.timedelta(days=HISTORY_DAYS - 1))
    L = f"DATE '{last.isoformat()}'"
    S = f"DATE '{since.isoformat()}'"
    win = lambda col, days, agg="SUM": f"{agg}(IF(event_date > DATE_SUB({L}, INTERVAL {days} DAY), {col}, 0))"  # noqa: E731

    daily = q(f"SELECT CAST(event_date AS STRING) AS d, * EXCEPT(event_date) FROM `T.daily_kpis` WHERE event_date >= {S}", "daily kpis")
    retention = q(f"""SELECT app_name, channel,
        SUM(cohort_users) n, SUM(d1_eligible) e1, SUM(d1_retained) r1, SUM(d7_eligible) e7, SUM(d7_retained) r7,
        SUM(d30_eligible) e30, SUM(d30_retained) r30
      FROM `T.retention` WHERE cohort_date > DATE_SUB({L}, INTERVAL 90 DAY) GROUP BY 1, 2""", "retention")
    cohorts = q(f"""SELECT app_name, CAST(DATE_TRUNC(cohort_date, WEEK(MONDAY)) AS STRING) wk, SUM(cohort_users) n,
        SUM(d1_eligible) e1, SUM(d1_retained) r1, SUM(d3_eligible) e3, SUM(d3_retained) r3, SUM(d7_eligible) e7, SUM(d7_retained) r7,
        SUM(d14_eligible) e14, SUM(d14_retained) r14, SUM(d30_eligible) e30, SUM(d30_retained) r30
      FROM `T.retention` WHERE cohort_date > DATE_SUB({L}, INTERVAL 56 DAY) GROUP BY 1, 2 ORDER BY 2""", "cohorts")
    activation = q(f"""SELECT app_name, SUM(new_users) n, SUM(activated_users) a FROM `T.activation`
      WHERE cohort_date BETWEEN DATE_SUB({L}, INTERVAL 30 DAY) AND DATE_SUB({L}, INTERVAL 1 DAY) GROUP BY 1""", "activation")
    ltv = q(f"""SELECT app_name, channel, campaign, SUM(installs) installs,
        SUM(d7_eligible_users) n7, SUM(ad_rev_d7) a7, SUM(iap_usd_d7) i7, SUM(d30_eligible_users) n30, SUM(ad_rev_d30) a30, SUM(iap_usd_d30) i30
      FROM `T.cohort_ltv` WHERE cohort_date > DATE_SUB({L}, INTERVAL 120 DAY) GROUP BY 1, 2, 3""", "ltv")
    features = q(f"""SELECT app_name, event_name, ANY_VALUE(is_automatic_or_ads) auto,
        {win('event_count', 1)} c1, {win('event_count', 7)} c7, {win('event_count', 30)} c30, {win('event_count', 90)} c90,
        {win('users', 1)} u1, {win('users', 7)} u7, {win('users', 30)} u30, {win('users', 90)} u90, CAST(MAX(event_date) AS STRING) last_seen
      FROM `T.feature_usage` WHERE event_date >= {S} GROUP BY 1, 2""", "features")
    ads = q(f"""SELECT app_name, ad_format, placement, ANY_VALUE(currency) cur,
        {win('revenue', 1)} r1, {win('revenue', 7)} r7, {win('revenue', 30)} r30, {win('revenue', 90)} r90,
        {win('impressions', 1)} i1, {win('impressions', 7)} i7, {win('impressions', 30)} i30, {win('impressions', 90)} i90
      FROM `T.ad_revenue_detail` WHERE event_date > DATE_SUB({L}, INTERVAL 90 DAY) GROUP BY 1, 2, 3""", "ads")
    if bq.dry_run:
        return

    names = [a["name"] for a in cfg["apps"]]
    days = [(since + dt.timedelta(days=i)).isoformat() for i in range((last - since).days + 1)]
    keys = {"active_users": "active", "new_users": "newU", "new_users_paid": "newPaid", "new_users_organic": "newOrg",
            "sessions": "sessions", "ad_revenue": "adRev", "paid_ad_impressions": "imps", "purchasers": "purchasers",
            "iap_revenue_usd": "iap", "crashes": "crashes"}
    series = {n: {d: {k: 0 for k in keys.values()} for d in days} for n in names}
    currency = {}
    for r in daily:
        if r["app_name"] in series and r["d"] in series[r["app_name"]]:
            for src, dst in keys.items():
                series[r["app_name"]][r["d"]][dst] = num(r.get(src)) or 0
            if r.get("ad_revenue_currency"):
                currency[r["ad_revenue_currency"]] = currency.get(r["ad_revenue_currency"], 0) + 1

    def rate(r, e):
        e = num(e) or 0
        return {"rate": (num(r) or 0) / e if e else None, "n": e}

    data = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "first_date": since.isoformat(), "last_date": last.isoformat(), "dates": days,
        "ad_currency": max(currency, key=currency.get) if currency else None,
        "apps": [{k: a.get(k) for k in ("name", "package", "play_store_url", "firebase_project", "bigquery_dataset",
                                         "core_events", "iap")} for a in cfg["apps"]],
        "daily": {n: [series[n][d] for d in days] for n in names},
        "retention": {}, "cohorts": {}, "activation": {}, "ltv": {}, "campaigns": [], "features": {}, "ads": {},
    }
    for r in retention:
        data["retention"].setdefault(r["app_name"], {})[r["channel"]] = {
            "n": num(r["n"]), "d1": rate(r["r1"], r["e1"]), "d7": rate(r["r7"], r["e7"]), "d30": rate(r["r30"], r["e30"])}
    for r in cohorts:
        data["cohorts"].setdefault(r["app_name"], []).append({"week": r["wk"], "n": num(r["n"]), **{
            f"d{k}": rate(r[f"r{k}"], r[f"e{k}"]) for k in (1, 3, 7, 14, 30)}})
    for r in activation:
        n, a = num(r["n"]) or 0, num(r["a"])
        data["activation"][r["app_name"]] = {"n": n, "rate": (a / n) if (a is not None and n) else None}
    for r in ltv:
        app = data["ltv"].setdefault(r["app_name"], {"n7": 0, "a7": 0, "i7": 0, "n30": 0, "a30": 0, "i30": 0})
        for k in app:
            app[k] += num(r[k]) or 0
        if r["channel"] == "Paid" and r["campaign"] not in (None, "(none)", "(direct)"):
            data["campaigns"].append({"app": r["app_name"], "camp": r["campaign"], "installs": num(r["installs"]),
                                      "n30": num(r["n30"]), "a30": num(r["a30"]), "i30": num(r["i30"])})
    for r in features:
        data["features"].setdefault(r["app_name"], []).append({
            "event": r["event_name"], "auto": r["auto"] in (True, "true"), "last_seen": r["last_seen"],
            **{k: num(r[k]) or 0 for k in ("c7", "c30", "c90", "u7", "u30", "u90")}})
    for r in ads:
        data["ads"].setdefault(r["app_name"], []).append({
            "format": r["ad_format"], "placement": r["placement"], "currency": r["cur"],
            **{k: num(r[k]) or 0 for k in ("r7", "r30", "r90", "i7", "i30", "i90")}})

    OUT.write_text(json.dumps(data, separators=(",", ":")))
    print(f"Wrote {OUT.relative_to(ROOT)}: {len(days)} days ({since} .. {last}), {len(names)} apps.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--setup", action="store_true", help="create/update dataset gtech_bi (tables + views) first")
    ap.add_argument("--dry-run", action="store_true", help="only report how much data each query would read")
    ap.add_argument("--max-gb", type=float, default=20, help="cost cap per query in GB (default 20)")
    ap.add_argument("--skip-load", action="store_true", help="only re-export data.json from the summary tables")
    args = ap.parse_args()

    acct = check_tools()
    cfg = json.loads(CONFIG.read_text())
    hub = cfg["hub_project"]
    print(f"Account: {acct} · hub project: {hub}")
    generate()
    bq = BQ(hub, args.max_gb, args.dry_run)
    if args.setup:
        print("Setting up dataset gtech_bi ...")
        bq.query(SETUP_SQL.read_text(), label="setup", fetch=False)
    if not args.skip_load:
        load(bq, hub, cfg)
    export(bq, hub, cfg)


if __name__ == "__main__":
    main()
