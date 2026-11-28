"""Read Google Ads campaign reports (CSV downloaded from ads.google.com) from the ads_spend/ folder.

How to download (Google Ads → Campaigns):
  date range "All time" → Segment → Time → Day → Download → CSV (or Excel .csv). Save it in ads_spend/.
Columns used: Day, Campaign, Cost, Currency code, and when present Installs / Conversions, Clicks, Impr.
Several files are fine (e.g. one per month): when two files have the same day and campaign, the newest file wins.

Each campaign is matched to an app by apps.json "ads_campaign_match" (list of words), or else by the app's
name appearing in the campaign name. Unmatched campaigns are listed so you can add a match word.
"""
import csv
import datetime as dt
import io
import re
from pathlib import Path

DATE_FORMATS = ("%Y-%m-%d", "%b %d, %Y", "%d %b %Y", "%d/%m/%Y", "%m/%d/%Y", "%a, %b %d, %Y", "%B %d, %Y", "%d-%m-%Y")
INR_PER_USD = 84    # same fixed rate the portal uses


def _read(path):
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig", errors="replace")


def _num(s):
    s = re.sub(r"[^\d.\-]", "", (s or "").replace(",", ""))
    try:
        return float(s) if s not in ("", "-", ".") else 0.0
    except ValueError:
        return 0.0


def _date(s):
    s = (s or "").strip()
    for f in DATE_FORMATS:
        try:
            return dt.datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def _col(header, *names):
    low = [h.strip().lower() for h in header]
    for n in names:
        if n in low:
            return low.index(n)
    return None


def read_folder(folder: Path):
    """-> (rows, problems). rows: {(day, campaign): {cost, currency, installs, clicks, imps}}"""
    rows, problems = {}, []
    files = sorted([p for p in folder.glob("*") if p.suffix.lower() in (".csv", ".tsv", ".txt")], key=lambda p: p.stat().st_mtime)
    for path in files:
        if path.read_bytes()[:4] == b"PK\x03\x04":
            continue                      # a zip with a .csv name: handled by read_overview_zip
        text = _read(path)
        for delim in ("\t", ","):
            try:
                table = list(csv.reader(io.StringIO(text), delimiter=delim))
            except csv.Error as e:
                problems.append(f"{path.name}: unreadable ({e})")
                hi = None
                break
            hi = next((i for i, r in enumerate(table) if any(c.strip().lower() == "campaign" for c in r)
                       and any(c.strip().lower() in ("cost", "cost (converted currency)") for c in r)), None)
            if hi is not None:
                break
        if hi is None:
            problems.append(f"{path.name}: no 'Campaign' and 'Cost' columns found")
            continue
        h = table[hi]
        c_day, c_camp = _col(h, "day", "date"), _col(h, "campaign")
        c_cost = _col(h, "cost", "cost (converted currency)")
        c_cur = _col(h, "currency code", "currency")
        c_inst = _col(h, "installs", "conversions")
        c_clk, c_imp = _col(h, "clicks"), _col(h, "impr.", "impressions")
        if c_day is None:
            problems.append(f"{path.name}: no 'Day' column. Download again with Segment → Time → Day")
            continue
        n = 0
        for r in table[hi + 1:]:
            if len(r) <= max(c_day, c_camp, c_cost):
                continue
            day = _date(r[c_day])
            camp = r[c_camp].strip()
            if not day or not camp or camp.lower().startswith("total"):
                continue
            get = lambda c: _num(r[c]) if c is not None and c < len(r) else 0.0  # noqa: E731
            rows[(day, camp)] = {"cost": get(c_cost), "currency": (r[c_cur].strip() if c_cur is not None and c_cur < len(r) else "") or None,
                                 "installs": get(c_inst), "clicks": get(c_clk), "imps": get(c_imp)}
            n += 1
        if not n:
            problems.append(f"{path.name}: no data rows with a date")
    return rows, problems


def campaign_app(campaign, apps):
    norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())  # noqa: E731
    c = norm(campaign)
    for a in apps:
        for w in a.get("ads_campaign_match") or [a["name"]]:
            if norm(w) and norm(w) in c:
                return a["name"]
    return None


def to_usd(amount, currency, target):
    """Convert spend into the portal's ad-revenue currency (USD or INR)."""
    cur = (currency or target or "USD").upper()
    if cur == (target or "USD").upper():
        return amount
    if cur == "INR" and target == "USD":
        return amount / INR_PER_USD
    if cur == "USD" and target == "INR":
        return amount * INR_PER_USD
    return amount


# ---------------------------------------------------------------- "Overview cards" zip (Google Ads → Overview → Download)
def _table(text):
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    return (rows[0], rows[1:]) if rows else ([], [])


def _cur_of(*cells):
    for c in cells:
        for sym, code in (("₹", "INR"), ("$", "USD"), ("€", "EUR"), ("£", "GBP")):
            if sym in (c or ""):
                return code
    return None


def read_overview_zip(path: Path):
    """-> (overview dict or None, problems). Reads the zip in memory; nothing is extracted to disk."""
    import zipfile
    problems = []
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        return None, [f"{path.name}: not a valid zip file"]
    files = {}
    for info in zf.infolist():
        name = Path(info.filename).name
        if info.is_dir() or not name.lower().endswith(".csv") or info.file_size > 5_000_000:
            continue
        key = name.split("(")[0].strip().lower()
        files[key] = (name, zf.read(info).decode("utf-8-sig", errors="replace"))
    if "campaigns" not in files:
        return None, [f"{path.name}: no Campaigns file inside. Download it from Google Ads → Overview → Download (all cards)"]
    m = re.search(r"\((\d{4})\.(\d{2})\.(\d{2})-(\d{4})\.(\d{2})\.(\d{2})\)", files["campaigns"][0])
    start = f"{m[1]}-{m[2]}-{m[3]}" if m else None
    end = f"{m[4]}-{m[5]}-{m[6]}" if m else None
    out = {"file": path.name, "start": start, "end": end, "currency": None, "campaigns": [], "series": None,
           "networks": [], "devices": []}

    h, rows = _table(files["campaigns"][1])
    c_name, c_status, c_cost = _col(h, "campaign name", "campaign"), _col(h, "campaign status", "status"), _col(h, "cost")
    c_clk, c_ctr = _col(h, "clicks"), _col(h, "ctr")
    c_inst, c_imp = _col(h, "installs", "conversions"), _col(h, "impressions", "impr.")
    if c_name is None or c_cost is None:
        return None, [f"{path.name}: Campaigns file has no Campaign name / Cost columns"]
    g = lambda r, c: r[c] if c is not None and c < len(r) else ""  # noqa: E731
    for r in rows:
        name = g(r, c_name).strip()
        if not name or name.lower().startswith("total"):
            continue
        out["currency"] = out["currency"] or _cur_of(g(r, c_cost))
        out["campaigns"].append({"name": name, "status": g(r, c_status).strip(), "cost": _num(g(r, c_cost)),
                                 "clicks": _num(g(r, c_clk)), "ctr": g(r, c_ctr).strip(),
                                 "installs": _num(g(r, c_inst)) if c_inst is not None else None,
                                 "imps": _num(g(r, c_imp)) if c_imp is not None else None})
    if "optimization_score" in files:
        h, rows = _table(files["optimization_score"][1])
        cs, cn = _col(h, "optimization score"), _col(h, "campaign name", "campaign")
        score = {g(r, cn).strip(): g(r, cs).strip() for r in rows} if cs is not None and cn is not None else {}
        for c in out["campaigns"]:
            c["opt_score"] = score.get(c["name"])

    if "time_series" in files:
        h, rows = _table(files["time_series"][1])
        cc, cpc = _col(h, "cost"), _col(h, "cost / conv.", "cost/conv.", "cost per conversion", "cost / install")
        ci, ck, cm = _col(h, "installs", "conversions"), _col(h, "clicks"), _col(h, "impressions", "impr.")
        pts = []
        for r in rows:
            inst = _num(g(r, ci)) if ci is not None else 0
            cost = _num(g(r, cc)) if cc is not None else (_num(g(r, cpc)) * inst if cpc is not None else None)
            pts.append({"label": r[0].strip(), "installs": inst, "cost": cost, "clicks": _num(g(r, ck)), "imps": _num(g(r, cm))})
        out["series"] = {"granularity": h[0].strip() if h else "", "cost_derived": cc is None, "points": pts}
    for key, dim in (("networks", "network"), ("devices", "device")):
        if key in files:
            h, rows = _table(files[key][1])
            cd, cc, ck = _col(h, dim), _col(h, "cost"), _col(h, "clicks")
            if cd is not None and cc is not None:
                out[key] = [{"name": g(r, cd).strip(), "cost": _num(g(r, cc)), "clicks": _num(g(r, ck))} for r in rows]
    return out, problems
