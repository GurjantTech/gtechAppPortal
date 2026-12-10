# G-Tech Apps Portal: setup guide

Goal: one dashboard (Looker Studio, free) that shows every app's users, retention, features and revenue, so you never dig through Firebase event screens again.

Apps covered now: BrainBuzz, Curvify, Docora, Apna QR, Radha Rani. More can be added at any time (see "Adding an app later").

```
 Apps (ad_revenue + Firebase events)
        │
        ▼
 Firebase Analytics ──(daily export)──► BigQuery  ──►  gtech_bi views  ──►  Looker Studio portal
   3 projects:                           3 datasets     (generated from     (charts, refreshes itself)
   gtechprojects                                         apps.json)
   brainbuzz-c42b2                                                              ▲
   apnaqrscanner                                                                │
 AdMob ─────────────────────────────(Looker Studio AdMob connector)──────────────┘
 Google Play Console ──(BigQuery transfer: installs, uninstalls, ratings, crashes)─┘
```

## Step 1: Release the app updates (adds ad revenue tracking)
Publish new versions of the 5 apps (the `ad_revenue` event is in the code now). Revenue per user only exists for users on the new versions.

## Step 2: Link AdMob to Firebase (5 minutes per app)
AdMob → Apps → pick the app → App settings → Linked services → **Link to Firebase**.
Gives Firebase AdMob's ad data and lets the AdMob numbers in the portal line up with Firebase.

## Step 3: Turn on the BigQuery export (once per Firebase project, 3 total)
Firebase console → ⚙ Project settings → **Integrations** → BigQuery → Link.
- Do it for **gtechprojects**, **brainbuzz-c42b2** and **apnaqrscanner**.
- Tick **Analytics**, choose **Daily** export. Pick the **same location (e.g. United States)** for all three.
- Free: works on the BigQuery sandbox (no card), but sandbox tables expire after 60 days. To keep 90+ days of history, put the project on the Blaze plan; at these app sizes the cost is normally ₹0 (inside the free 10 GB storage / 1 TB query tier).
- Data starts from the day you link (no back-fill). The first table appears in about 24 hours.

## Run the portal
`python3 serve.py` → http://localhost:8080 (serves the portal and accepts Google Ads CSV uploads; local only).
The portal asks for the access ID first (a login session lasts 12 hours; **Log out** in the sidebar ends it in every tab). Only a salted hash of the ID is kept, in `secrets/portal_auth.json`. Change the ID with `python3 serve.py --set-id`. 5 wrong tries lock the login for 5 minutes.

## Website on GitHub Pages (encrypted)
The same portal as a website, with no server: `site/publish.py` encrypts `data.json` (AES-256-GCM, key derived from the
access ID with PBKDF2, 600,000 rounds) and pushes the site to the `gh-pages` branch. The login page decrypts the data in
the browser; without the access ID the published file can't be read. Each publish replaces `gh-pages` with one new
commit, so old data doesn't pile up there.
```
python3 site/publish.py --init       # once: type the access ID (saves the key in secrets/site_key.json)
python3 site/publish.py --refresh    # fetch fresh data from Google, then publish
python3 site/publish.py              # publish the current data.json
```
GitHub → Settings → Pages → Source **Deploy from a branch** → Branch **gh-pages** / **(root)**. Site:
https://gurjanttech.github.io/gtechAppPortal/ . To update ad spend, upload the Google Ads zip in the laptop portal,
then publish. Changing the access ID: `python3 serve.py --set-id`, then `python3 site/publish.py --init` and publish.

**Refresh on the website.** `.github/workflows/refresh.yml` fetches from Google and republishes every day at 08:00 IST,
and when you click **Run workflow** on GitHub. The website's **Refresh data** button opens that page and loads the new data
when the run is done. Starting it needs your GitHub login. Once, add two secrets under GitHub → Settings → Secrets and
variables → Actions:
* `GOOGLE_ADC_JSON`: contents of `~/.config/gcloud/application_default_credentials.json` (your Google login).
* `SITE_KEY`: contents of `secrets/site_key.json`.

The repository is public, so the workflow never prints the refresh output. Ad spend files travel encrypted in the
website (`ads.enc.json`), so publish from the laptop after uploading a new Google Ads zip. If you log in to Google
again, update `GOOGLE_ADC_JSON`. Changing the access ID changes the key, so update `SITE_KEY` too.

## Real data today, with history: `api/refresh_api.py`
The BigQuery export has no history before its link date. Until it has built up, fill the portal from the
Google Analytics (Firebase) and AdMob APIs, which keep the full history. Both are free.
```
python3 api/refresh_api.py --check   # which apps were found in Analytics and AdMob
python3 api/refresh_api.py           # writes portal-demo/data.json (last 180 days)
```
Login is a one-time step, using your own sign-in client in `secrets/client_secret.json` (keep it private); the command is at the
top of the script. Gives users, new users (paid/organic), sessions, crashes, IAP, retention (all channels together),
feature usage and ad revenue by format and ad unit. LTV per install and activation need the BigQuery export.
An app whose Analytics property belongs to another Google account shows ad revenue only, until that account has access.

### Google Ads spend (CSV for now)
Easiest: Google Ads → **Overview** → date range **All time** → **Download** (all cards, .zip) → upload the zip on the portal (all-time spend per campaign, spend per quarter, networks, devices, compared with all-time AdMob earnings). For spend per day instead: Google Ads → Campaigns → **All time** → **Segment → Time → Day** → **Download → CSV**. Upload it on the
portal's Overview page (**Upload Google Ads CSV**), or save it in `ads_spend/` and run `python3 api/refresh_api.py --ads-only`. Download a new one whenever you want
the numbers updated; the newest file wins for the same day and campaign. Each campaign is matched to an app by the
app's name in the campaign name, or by `"ads_campaign_match": ["word"]` on that app in `apps.json`. ₹ spend is
converted to $ at ₹84 = $1. Shown on the Overview (Google Ads investment, profit cards) and Acquisition pages.

## Step 4: Create the reporting tables and fill the portal
All apps are listed in **`apps.json`** (name, Play Store link, package, Firebase project, BigQuery dataset, core action events, IAP).
1. Put each Firebase project's dataset name (`analytics_<number>`, see the BigQuery console) in `bigquery_dataset`.
2. First time, and again after adding an app: `python3 bigquery/refresh_data.py --setup`
3. Every day: `python3 bigquery/refresh_data.py` (or schedule it, see below). It loads only the new days of raw
   events into 3 small summary tables in dataset `gtech_bi`, then writes `portal-demo/data.json`.
   When `data.json` exists the portal shows live data; without it, it shows the demo.
4. Check the cost of every query without running anything: `python3 bigquery/refresh_data.py --dry-run`

Cost control: raw events are read once per day (the last 3 days are reloaded because Firebase adds late events), the
portal reads only the small summary tables, and every query has a 20 GB cap (`--max-gb`), so a query that would read
more stops instead of charging you.

Schedule it daily (Linux, `crontab -e`), e.g. 10:30 every morning:
```
30 10 * * * cd /home/gurjantsingh/Desktop/MobileApps/AppAnalysiter && python3 bigquery/refresh_data.py >> refresh.log 2>&1
```

### Adding an app later
Only production apps published on Google Play can be added (the portal asks for the Play Store link and reads the package name from it). Before adding, the portal shows a checklist of the events the app must send, with BrainBuzz's event format as the example.
1. Add the app on the portal's **Apps** page (or add an entry to `apps.json` by hand) and download `apps.json` into this folder.
2. Make sure the app sends the `ad_revenue` event (copy `AdRevenue.kt` from BrainBuzz/Curvify) and its Firebase project has the BigQuery export on (Step 3).
3. Run `python3 bigquery/refresh_data.py --setup`. The app now appears on every portal page.
An app with an empty or `pending` dataset is skipped until you fill it in. The portal shows up to 8 apps (the chart colour palette has 8 distinguishable colours).

This creates dataset `gtech_bi` with 7 views:

| View | What it answers |
|---|---|
| `daily_kpis` | Daily active users, new users (paid / organic), sessions, ad revenue, IAP revenue, purchasers, crashes |
| `retention` | D1 / D7 / D30 retention per install-day cohort, paid vs organic |
| `activation` | % of new users who reach the app's core action in their first 2 days |
| `ad_revenue_detail` | Revenue by ad format, placement and ad network |
| `feature_usage` | Every event: how often and by how many users (most / least used features) |
| `cohort_ltv` | Revenue per install at D0 / D7 / D30, by cohort, channel and campaign |
| `events` | The merged raw events, for anything else |

## Step 5: Optional, Play Console data (installs, uninstalls, ratings, Android vitals)
BigQuery → Data transfers → Create → source **Google Play** → enter the Cloud Storage bucket ID from
Play Console → Download reports → Copy Cloud Storage URI. Target dataset: `gtech_bi_play`.

## Step 6: Build the portal in Looker Studio (about 30 minutes)
https://lookerstudio.google.com → Create → Report → add data: **BigQuery → gtechprojects → gtech_bi → daily_kpis**.
Add the other views the same way, plus the **AdMob** connector (official, by Google).
Put an **App** filter control and a **Date range** control (default: last 30 days) at the top of every page.

Calculated fields to create (Resource → Manage data sources → Edit → Add a field):

| Field | Formula | Data source |
|---|---|---|
| ARPDAU | `SUM(ad_revenue) / SUM(active_users)` | daily_kpis |
| IAP conversion | `SUM(purchasers) / SUM(active_users)` | daily_kpis |
| Paid share | `SUM(new_users_paid) / SUM(new_users)` | daily_kpis |
| D1 retention | `SUM(d1_retained) / SUM(d1_eligible)` | retention |
| D7 retention | `SUM(d7_retained) / SUM(d7_eligible)` | retention |
| D30 retention | `SUM(d30_retained) / SUM(d30_eligible)` | retention |
| Activation rate | `SUM(activated_users) / SUM(new_users)` | activation |
| LTV D7 | `SUM(ad_rev_d7) / SUM(d7_eligible_users)` | cohort_ltv |
| LTV D30 | `SUM(ad_rev_d30) / SUM(d30_eligible_users)` | cohort_ltv |
| eCPM | `SUM(revenue) / SUM(paid_impressions) * 1000` | ad_revenue_detail |

### Page 1: Overview (the weekly check, 2 minutes)
- Scorecards with **"compare to previous period"** on: Active users, New users, Ad revenue, IAP revenue, ARPDAU, D7 retention.
- Time series: active users per day, one line per app.
- Time series: ad revenue per day, stacked by app.
- Table, one row per app: active users, new users, ad revenue, ARPDAU, D1, D7, LTV D30, sorted by revenue. Turn on heatmap colouring so the best and worst stand out.

### Page 2: Acquisition
- Stacked bar: new users per day, Paid vs Organic.
- Table: first_source / first_campaign → installs, D7 retention, LTV D7 (from `cohort_ltv`).
- If you run Google Ads: add the **Google Ads** connector for cost; then CPI = cost / installs and ROAS = LTV D30 × installs / cost.

### Page 3: Retention
- Bar chart: D1 / D7 / D30 per app (from `retention`).
- Pivot table: rows = cohort_date (weekly), columns = app, value = D7 retention, heatmap on: a cohort grid.
- Bar: D7 retention Paid vs Organic per app.

### Page 4: Engagement
- Bar: top 15 events by users, filter `is_automatic_or_ads = false` (most-used features).
- Same chart sorted ascending (least-used features).
- Scorecard + trend: Activation rate per app.

### Page 5: Monetization
- Pie or bar: ad revenue by ad_format; table by placement with eCPM (find the placements that earn and the ones that only annoy users).
- Time series: ARPDAU per app.
- LTV D7 / D30 per app (from `cohort_ltv`), and IAP revenue + conversion for BrainBuzz and Apna QR.

### Page 6: Data health
- Table from `feature_usage`: last date each key event arrived, per app. A sudden 0 means tracking broke in a release.
- Ad revenue events vs AdMob-reported revenue (AdMob connector): should be within ~10%.

Then Share → **Schedule email delivery** → every Monday, to yourself: the portal arrives as a PDF with no clicking.

## Reading the numbers safely
- Treat retention or LTV from cohorts under ~100 installs as a hint, not a result. Add `cohort_users` to every retention table so the size is visible.
- `ad_revenue` is AdMob's estimate per impression. AdMob's final paid amount can differ a few percent.
- Ad revenue is in your AdMob account currency; IAP (`in_app_purchase`) is in USD. Never add them without converting.
- Users on app versions older than this release send no `ad_revenue` (BrainBuzz's older `ad_impression` history is included automatically).
- Apna QR sends no custom events yet, so its activation and feature charts stay empty until those events are added.
