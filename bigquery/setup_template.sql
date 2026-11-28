-- =====================================================================================================
-- G-Tech BI: setup (run once, and again after adding an app). GENERATED FILE: do not edit by hand.
-- Edit ../apps.json, then run:  python3 bigquery/generate_setup.py
--
-- Creates dataset `gtech_bi` in project {{HUB}} with 3 small summary tables (filled day by day by
-- load_daily.sql, which reads only the new day of raw Firebase events) and 7 views on top of them.
-- The views read the small tables, never the raw export, so the portal stays inside BigQuery's free tier.
-- All Firebase export datasets and `gtech_bi` must be in the SAME location (e.g. all "US").
-- Re-running is safe: tables are only created if missing; views are replaced.
-- =====================================================================================================

CREATE SCHEMA IF NOT EXISTS `{{HUB}}.gtech_bi`;

-- One row per user per app per day.
CREATE TABLE IF NOT EXISTS `{{HUB}}.gtech_bi.user_daily` (
  event_date DATE, app_name STRING, user_pseudo_id STRING,
  channel STRING, first_source STRING, first_medium STRING, first_campaign STRING, country STRING,
  is_new BOOL, engaged BOOL, sessions INT64,
  ad_impressions INT64, ad_revenue FLOAT64, ad_currency STRING,
  iap_usd FLOAT64, purchases INT64, did_core BOOL, crashes INT64
)
PARTITION BY event_date CLUSTER BY app_name;

-- One row per event name per app per day (feature usage, data health).
CREATE TABLE IF NOT EXISTS `{{HUB}}.gtech_bi.event_daily` (
  event_date DATE, app_name STRING, event_name STRING, event_count INT64, users INT64
)
PARTITION BY event_date CLUSTER BY app_name;

-- Ad revenue per format / placement / network per app per day.
CREATE TABLE IF NOT EXISTS `{{HUB}}.gtech_bi.ad_daily` (
  event_date DATE, app_name STRING, ad_format STRING, placement STRING, ad_network STRING,
  currency STRING, impressions INT64, revenue FLOAT64, users INT64
)
PARTITION BY event_date CLUSTER BY app_name;

-- ----------------------------------------------------------------------------------------- views
CREATE OR REPLACE VIEW `{{HUB}}.gtech_bi.daily_kpis` AS
SELECT
  event_date, app_name,
  COUNTIF(engaged)                                 AS active_users,
  COUNTIF(is_new)                                  AS new_users,
  COUNTIF(is_new AND channel = 'Paid')             AS new_users_paid,
  COUNTIF(is_new AND channel = 'Organic')          AS new_users_organic,
  SUM(sessions)                                    AS sessions,
  SUM(ad_impressions)                              AS paid_ad_impressions,
  SUM(ad_revenue)                                  AS ad_revenue,
  ANY_VALUE(ad_currency)                           AS ad_revenue_currency,
  SUM(iap_usd)                                     AS iap_revenue_usd,
  SUM(purchases)                                   AS purchases,
  COUNTIF(purchases > 0)                           AS purchasers,
  SUM(crashes)                                     AS crashes
FROM `{{HUB}}.gtech_bi.user_daily`
GROUP BY event_date, app_name;

CREATE OR REPLACE VIEW `{{HUB}}.gtech_bi.installs` AS
SELECT app_name, user_pseudo_id, MIN(event_date) AS cohort_date,
       ARRAY_AGG(channel ORDER BY event_date LIMIT 1)[OFFSET(0)]        AS channel,
       ARRAY_AGG(IFNULL(first_campaign, '(none)') ORDER BY event_date LIMIT 1)[OFFSET(0)] AS campaign
FROM `{{HUB}}.gtech_bi.user_daily`
WHERE is_new
GROUP BY app_name, user_pseudo_id;

-- D1 / D7 / D30 by install-day cohort. Rate = SUM(dN_retained) / SUM(dN_eligible) (only cohorts old enough count).
CREATE OR REPLACE VIEW `{{HUB}}.gtech_bi.retention` AS
WITH loaded AS (SELECT MAX(event_date) AS last_day FROM `{{HUB}}.gtech_bi.user_daily`),
per_user AS (
  SELECT i.app_name, i.cohort_date, i.channel, i.user_pseudo_id,
         LOGICAL_OR(u.engaged AND DATE_DIFF(u.event_date, i.cohort_date, DAY) = 1)  AS back_d1,
         LOGICAL_OR(u.engaged AND DATE_DIFF(u.event_date, i.cohort_date, DAY) = 3)  AS back_d3,
         LOGICAL_OR(u.engaged AND DATE_DIFF(u.event_date, i.cohort_date, DAY) = 7)  AS back_d7,
         LOGICAL_OR(u.engaged AND DATE_DIFF(u.event_date, i.cohort_date, DAY) = 14) AS back_d14,
         LOGICAL_OR(u.engaged AND DATE_DIFF(u.event_date, i.cohort_date, DAY) = 30) AS back_d30
  FROM `{{HUB}}.gtech_bi.installs` i
  LEFT JOIN `{{HUB}}.gtech_bi.user_daily` u
    ON u.app_name = i.app_name AND u.user_pseudo_id = i.user_pseudo_id AND u.event_date > i.cohort_date
  GROUP BY 1, 2, 3, 4
)
SELECT p.app_name, p.cohort_date, p.channel,
  COUNT(*) AS cohort_users,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 1,  COUNT(*), 0) AS d1_eligible,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 1,  COUNTIF(back_d1), 0) AS d1_retained,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 3,  COUNT(*), 0) AS d3_eligible,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 3,  COUNTIF(back_d3), 0) AS d3_retained,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 7,  COUNT(*), 0) AS d7_eligible,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 7,  COUNTIF(back_d7), 0) AS d7_retained,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 14, COUNT(*), 0) AS d14_eligible,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 14, COUNTIF(back_d14), 0) AS d14_retained,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 30, COUNT(*), 0) AS d30_eligible,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 30, COUNTIF(back_d30), 0) AS d30_retained
FROM per_user p CROSS JOIN loaded l
GROUP BY p.app_name, p.cohort_date, p.channel, l.last_day;

-- Share of new users who did the app's core action (apps.json core_events) on day 0 or 1.
CREATE OR REPLACE VIEW `{{HUB}}.gtech_bi.activation` AS
SELECT i.app_name, i.cohort_date, i.channel,
  COUNT(DISTINCT i.user_pseudo_id) AS new_users,
  IF(i.app_name IN ({{NO_CORE_APPS}}), NULL,
     COUNT(DISTINCT IF(u.did_core AND DATE_DIFF(u.event_date, i.cohort_date, DAY) <= 1, i.user_pseudo_id, NULL))) AS activated_users
FROM `{{HUB}}.gtech_bi.installs` i
LEFT JOIN `{{HUB}}.gtech_bi.user_daily` u
  ON u.app_name = i.app_name AND u.user_pseudo_id = i.user_pseudo_id
GROUP BY 1, 2, 3;

-- Revenue per install at D7 / D30 (ad revenue in the AdMob currency, IAP in USD, kept apart).
CREATE OR REPLACE VIEW `{{HUB}}.gtech_bi.cohort_ltv` AS
WITH loaded AS (SELECT MAX(event_date) AS last_day FROM `{{HUB}}.gtech_bi.user_daily`),
per_user AS (
  SELECT i.app_name, i.cohort_date, i.channel, i.campaign, i.user_pseudo_id,
         SUM(IF(DATE_DIFF(u.event_date, i.cohort_date, DAY) <= 7,  u.ad_revenue, 0)) AS ad_d7,
         SUM(IF(DATE_DIFF(u.event_date, i.cohort_date, DAY) <= 30, u.ad_revenue, 0)) AS ad_d30,
         SUM(IF(DATE_DIFF(u.event_date, i.cohort_date, DAY) <= 7,  u.iap_usd, 0))    AS iap_d7,
         SUM(IF(DATE_DIFF(u.event_date, i.cohort_date, DAY) <= 30, u.iap_usd, 0))    AS iap_d30
  FROM `{{HUB}}.gtech_bi.installs` i
  LEFT JOIN `{{HUB}}.gtech_bi.user_daily` u
    ON u.app_name = i.app_name AND u.user_pseudo_id = i.user_pseudo_id AND u.event_date >= i.cohort_date
  GROUP BY 1, 2, 3, 4, 5
)
SELECT p.app_name, p.cohort_date, p.channel, p.campaign,
  COUNT(*) AS installs,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 7,  COUNT(*), 0)            AS d7_eligible_users,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 7,  SUM(IFNULL(ad_d7, 0)), 0)  AS ad_rev_d7,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 7,  SUM(IFNULL(iap_d7, 0)), 0) AS iap_usd_d7,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 30, COUNT(*), 0)            AS d30_eligible_users,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 30, SUM(IFNULL(ad_d30, 0)), 0)  AS ad_rev_d30,
  IF(DATE_DIFF(l.last_day, p.cohort_date, DAY) >= 30, SUM(IFNULL(iap_d30, 0)), 0) AS iap_usd_d30
FROM per_user p CROSS JOIN loaded l
GROUP BY p.app_name, p.cohort_date, p.channel, p.campaign, l.last_day;

CREATE OR REPLACE VIEW `{{HUB}}.gtech_bi.feature_usage` AS
SELECT event_date, app_name, event_name, event_count, users,
  event_name IN ('first_open', 'session_start', 'user_engagement', 'screen_view', 'app_update', 'os_update',
                 'app_remove', 'app_clear_data', 'app_exception', 'notification_receive', 'notification_open',
                 'notification_dismiss', 'notification_foreground', 'firebase_campaign', 'ad_impression',
                 'ad_revenue', 'ad_click', 'ad_exposure', 'ad_query', 'ad_reward', 'in_app_purchase',
                 'dynamic_link_first_open', 'firebase_in_app_message_impression', 'screen_view')
    AS is_automatic_or_ads
FROM `{{HUB}}.gtech_bi.event_daily`;

CREATE OR REPLACE VIEW `{{HUB}}.gtech_bi.ad_revenue_detail` AS
SELECT * FROM `{{HUB}}.gtech_bi.ad_daily`;
