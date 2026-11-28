-- =====================================================================================================
-- G-Tech BI: daily load. GENERATED FILE: do not edit by hand (edit ../apps.json, run generate_setup.py).
-- Reads ONLY the raw Firebase event tables for @start_date..@end_date and replaces those days in the
-- 3 summary tables. refresh_data.py runs it every day for the last few days (Firebase can add late events
-- for up to 72 hours), so each run scans only a few days of raw data.
-- Parameters: @start_date DATE, @end_date DATE
-- =====================================================================================================

CREATE TEMP TABLE ev AS
WITH raw AS (
{{UNION}}
)
SELECT
  PARSE_DATE('%Y%m%d', event_date) AS event_date,
  CASE app_info.id
{{APP_NAME_CASE}}
    ELSE app_info.id
  END                                                         AS app_name,
  user_pseudo_id,
  event_name,
  event_value_in_usd,
  IFNULL(traffic_source.source, '(direct)')                   AS first_source,
  IFNULL(traffic_source.medium, '(none)')                     AS first_medium,
  traffic_source.name                                         AS first_campaign,
  CASE WHEN LOWER(IFNULL(traffic_source.medium, '')) IN ('cpc', 'cpm', 'ppc', 'cpi', 'cpa', 'paid', 'paidsearch', 'display', 'app')
       THEN 'Paid' ELSE 'Organic' END                        AS channel,
  geo.country                                                 AS country,
  -- Ad revenue: our `ad_revenue` event, plus BrainBuzz's older manual `ad_impression` (it carries the custom
  -- `precision` param; AdMob's automatic ad_impression does not, so revenue is never counted twice).
  (event_name = 'ad_revenue'
   OR (event_name = 'ad_impression' AND EXISTS (SELECT 1 FROM UNNEST(event_params) WHERE key = 'precision')))
                                                              AS is_ad_revenue,
  (SELECT COALESCE(value.double_value, value.float_value, CAST(value.int_value AS FLOAT64))
     FROM UNNEST(event_params) WHERE key = 'value')           AS param_value,
  (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'currency')  AS param_currency,
  (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'ad_format') AS ad_format,
  (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'ad_source') AS ad_source,
  COALESCE((SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'placement'),
           (SELECT value.string_value FROM UNNEST(event_params) WHERE key = 'ad_unit_name')) AS ad_placement
FROM raw;

DELETE FROM `{{HUB}}.gtech_bi.user_daily`  WHERE event_date BETWEEN @start_date AND @end_date;
DELETE FROM `{{HUB}}.gtech_bi.event_daily` WHERE event_date BETWEEN @start_date AND @end_date;
DELETE FROM `{{HUB}}.gtech_bi.ad_daily`    WHERE event_date BETWEEN @start_date AND @end_date;

INSERT INTO `{{HUB}}.gtech_bi.user_daily`
SELECT
  event_date, app_name, user_pseudo_id,
  ANY_VALUE(channel), ANY_VALUE(first_source), ANY_VALUE(first_medium), ANY_VALUE(first_campaign), ANY_VALUE(country),
  LOGICAL_OR(event_name = 'first_open')                                     AS is_new,
  LOGICAL_OR(event_name IN ('session_start', 'user_engagement', 'first_open')) AS engaged,
  COUNTIF(event_name = 'session_start')                                     AS sessions,
  COUNTIF(is_ad_revenue)                                                    AS ad_impressions,
  IFNULL(SUM(IF(is_ad_revenue, param_value, NULL)), 0)                      AS ad_revenue,
  ANY_VALUE(IF(is_ad_revenue, param_currency, NULL))                        AS ad_currency,
  IFNULL(SUM(IF(event_name = 'in_app_purchase', event_value_in_usd, NULL)), 0) AS iap_usd,
  COUNTIF(event_name = 'in_app_purchase')                                   AS purchases,
  LOGICAL_OR({{CORE_EVENTS}})                                               AS did_core,
  COUNTIF(event_name = 'app_exception')                                     AS crashes
FROM ev
GROUP BY event_date, app_name, user_pseudo_id;

INSERT INTO `{{HUB}}.gtech_bi.event_daily`
SELECT event_date, app_name, event_name, COUNT(*), COUNT(DISTINCT user_pseudo_id)
FROM ev
GROUP BY event_date, app_name, event_name;

INSERT INTO `{{HUB}}.gtech_bi.ad_daily`
SELECT event_date, app_name, IFNULL(ad_format, 'unknown'), IFNULL(ad_placement, 'unknown'), IFNULL(ad_source, 'unknown'),
       param_currency, COUNT(*), SUM(param_value), COUNT(DISTINCT user_pseudo_id)
FROM ev
WHERE is_ad_revenue
GROUP BY 1, 2, 3, 4, 5, 6;
