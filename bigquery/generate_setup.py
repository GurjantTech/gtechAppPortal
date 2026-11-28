#!/usr/bin/env python3
"""Builds the BigQuery SQL from apps.json.

Add or remove an app in apps.json (or download apps.json from the portal's "Apps" page), then run:

    python3 bigquery/generate_setup.py

It writes two files:
  bigquery/gtech_bi_setup.sql  run once (and after adding an app): creates dataset gtech_bi, its summary tables and views
  bigquery/gtech_bi_load.sql   run daily by refresh_data.py: reads only the given days of raw Firebase events
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "apps.json"
TEMPLATES = {ROOT / "bigquery" / "setup_template.sql": ROOT / "bigquery" / "gtech_bi_setup.sql",
             ROOT / "bigquery" / "load_template.sql": ROOT / "bigquery" / "gtech_bi_load.sql"}

RE_PROJECT = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
RE_DATASET = re.compile(r"^analytics_[0-9]+$")
RE_PACKAGE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*(\.[a-zA-Z0-9_]+)+$")
RE_EVENT = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,39}$")
RE_NAME = re.compile(r"^[^'\\\n]{1,40}$")
RE_PLAY = re.compile(r"^https://play\.google\.com/store/apps/details\?(?:[^#]*&)?id=([a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z0-9_]+)+)(?:[&#].*)?$")


def q(text: str) -> str:
    """A SQL string literal (values are validated first, so no quotes can appear)."""
    return "'" + text + "'"


def main() -> int:
    cfg = json.loads(CONFIG.read_text())
    hub = cfg["hub_project"]
    if not RE_PROJECT.match(hub):
        sys.exit(f"hub_project {hub!r} is not a valid Google Cloud project ID")

    errors, skipped, apps = [], [], []
    seen_names, seen_packages = set(), set()
    for i, app in enumerate(cfg["apps"], 1):
        name, pkg = app.get("name", ""), app.get("package", "")
        project, dataset = app.get("firebase_project", ""), app.get("bigquery_dataset", "")
        events = app.get("core_events", [])
        where = f"app #{i} ({name or pkg or 'unnamed'})"
        if not RE_NAME.match(name):
            errors.append(f"{where}: name must be 1-40 characters, without quotes")
        if not RE_PACKAGE.match(pkg):
            errors.append(f"{where}: package {pkg!r} is not a valid Android package name")
        m = RE_PLAY.match(app.get("play_store_url", "").strip())
        if not m:
            errors.append(f"{where}: play_store_url must be the app's Google Play link "
                          "(https://play.google.com/store/apps/details?id=...); only published Play Store apps are tracked")
        elif m.group(1) != pkg:
            errors.append(f"{where}: play_store_url is for {m.group(1)!r} but package is {pkg!r}")
        if not RE_PROJECT.match(project):
            errors.append(f"{where}: firebase_project {project!r} is not a valid project ID")
        bad_events = [e for e in events if not RE_EVENT.match(e)]
        if bad_events:
            errors.append(f"{where}: invalid event names {bad_events}")
        if name in seen_names or pkg in seen_packages:
            errors.append(f"{where}: duplicate name or package")
        seen_names.add(name)
        seen_packages.add(pkg)
        if not RE_DATASET.match(dataset):
            skipped.append(f"{name}: bigquery_dataset is {dataset!r}, not set yet (expected analytics_<numbers>)")
            continue
        apps.append({"name": name, "package": pkg, "project": project, "dataset": dataset, "events": events})

    if errors:
        print("apps.json has problems:\n  " + "\n  ".join(errors), file=sys.stderr)
        return 1
    if not apps:
        print("No app has a BigQuery dataset yet; nothing to generate.\n  " + "\n  ".join(skipped), file=sys.stderr)
        return 1

    # One SELECT per Firebase export dataset (several apps can share one project / dataset).
    sources = sorted({(a["project"], a["dataset"]) for a in apps})
    select = (
        "  SELECT event_date, event_timestamp, event_name, event_params, event_value_in_usd, user_pseudo_id,\n"
        "         user_first_touch_timestamp, app_info, traffic_source, geo, device\n"
        "  FROM `{project}.{dataset}.events_*`\n"
        "  WHERE _TABLE_SUFFIX BETWEEN FORMAT_DATE('%Y%m%d', @start_date) AND FORMAT_DATE('%Y%m%d', @end_date)\n"
        "    AND app_info.id IN ({packages})"
    )
    union = "\n  UNION ALL\n".join(
        select.format(project=p, dataset=d,
                      packages=", ".join(q(a["package"]) for a in apps if (a["project"], a["dataset"]) == (p, d)))
        for p, d in sources
    )
    case = "\n".join(f"    WHEN {q(a['package'])} THEN {q(a['name'])}" for a in apps)
    with_events = [a for a in apps if a["events"]]
    core = "\n     OR ".join(
        f"(app_name = {q(a['name'])} AND event_name IN ({', '.join(q(e) for e in a['events'])}))" for a in with_events
    ) or "FALSE"
    no_core = ", ".join(q(a["name"]) for a in apps if not a["events"]) or "''"

    for template, output in TEMPLATES.items():
        sql = (template.read_text()
               .replace("{{HUB}}", hub)
               .replace("{{UNION}}", union)
               .replace("{{APP_NAME_CASE}}", case)
               .replace("{{CORE_EVENTS}}", core)
               .replace("{{NO_CORE_APPS}}", no_core))
        if "{{" in sql:
            sys.exit(f"{template.name}: unfilled placeholder left")
        output.write_text(sql)

    print(f"Wrote {', '.join(str(o.relative_to(ROOT)) for o in TEMPLATES.values())} "
          f"with {len(apps)} app(s) from {len(sources)} Firebase dataset(s):")
    for a in apps:
        print(f"  + {a['name']} ({a['package']}) <- {a['project']}.{a['dataset']}"
              + ("" if a["events"] else "  [no core_events: activation not measured]"))
    if skipped:
        print("Skipped (add their BigQuery dataset to apps.json first):\n  " + "\n  ".join(skipped))
    return 0


if __name__ == "__main__":
    sys.exit(main())
