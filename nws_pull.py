#!/usr/bin/env python3
"""
Night Watch: NWS severe-weather layer.

Polls the National Weather Service alerts API for the point at home. Free, no
auth, nationwide, and genuinely real-time, which makes it the easiest
high-value layer in the stack: tornado warnings, severe thunderstorm warnings,
flash flood warnings, the works.

Writes data/nws.json for the GUI (status chip + map polygons) and notifies on
new alerts at or above nws.min_severity (default "Severe"). Alerts at or above
nws.override_quiet_severity (default "Extreme", the tornado-warning tier)
ignore quiet hours: that is the one alert worth being woken up for.

Runs every 5 minutes via com.nightwatch.nws. Needs only home coordinates;
disable with nws.enabled=false in config.json.
"""
import json
import os
import urllib.request
from datetime import datetime

from lib.common import ROOT, load_config, log, write_json_atomic

API = "https://api.weather.gov/alerts/active"
# api.weather.gov asks for an identifying User-Agent
UA = "night-watch/1.0 (github.com/BaesTheorem/night-watch)"
SEVERITY_RANK = {"Unknown": 0, "Minor": 1, "Moderate": 2, "Severe": 3, "Extreme": 4}
SEEN_MAX = 500  # ids to remember for dedup


def fetch_active(lat, lng):
    url = f"{API}?point={lat},{lng}"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/geo+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def simplify(feature):
    p = feature.get("properties") or {}
    return {
        "id": p.get("id") or feature.get("id") or "",
        "event": p.get("event") or "Weather alert",
        "severity": p.get("severity") or "Unknown",
        "urgency": p.get("urgency") or "",
        "headline": p.get("headline") or "",
        "area": p.get("areaDesc") or "",
        "onset": p.get("onset") or "",
        "ends": p.get("ends") or p.get("expires") or "",
        # polygon (or null for zone-based alerts); the map draws it when present
        "geometry": feature.get("geometry"),
    }


def meets(severity, floor):
    return SEVERITY_RANK.get(severity, 0) >= SEVERITY_RANK.get(floor, 3)


def until_clause(ends_iso):
    """"until 3:15 PM" from an ISO timestamp, or empty if unparseable."""
    try:
        t = datetime.fromisoformat(ends_iso)
        return " until " + t.strftime("%-I:%M %p")
    except (ValueError, TypeError):
        return ""


def main():
    cfg = load_config()
    c = cfg.get("nws") or {}
    if c.get("enabled") is False:
        log("nws: disabled in config")
        return
    home = cfg["home"]
    min_sev = c.get("min_severity", "Severe")
    override_sev = c.get("override_quiet_severity", "Extreme")

    feats = (fetch_active(home["lat"], home["lng"]) or {}).get("features") or []
    alerts = [simplify(f) for f in feats]
    alerts.sort(key=lambda a: SEVERITY_RANK.get(a["severity"], 0), reverse=True)
    log(f"nws: {len(alerts)} active alert(s) for home point")

    data_dir = os.path.join(ROOT, "data")
    write_json_atomic(os.path.join(data_dir, "nws.json"),
                      {"generated": datetime.now().isoformat(), "alerts": alerts})

    # notify on genuinely new alerts (deduped by id; NWS issues a fresh id per
    # update, so an upgraded warning re-notifies, which is what you want)
    seen_path = os.path.join(data_dir, "nws_seen.json")
    first_run = not os.path.exists(seen_path)
    try:
        seen = list(json.load(open(seen_path))) if not first_run else []
    except (ValueError, OSError):
        seen = []
    seen_set = set(seen)
    new = [a for a in alerts if a["id"] and a["id"] not in seen_set and meets(a["severity"], min_sev)]
    seen += [a["id"] for a in alerts if a["id"] and a["id"] not in seen_set]
    write_json_atomic(seen_path, seen[-SEEN_MAX:])

    if first_run or not new:
        return
    from scanner_transcribe import in_quiet_hours, notify
    quiet = in_quiet_hours(cfg)
    for a in new:
        msg = f"{a['event']}{until_clause(a['ends'])}"
        q = quiet and not meets(a["severity"], override_sev)
        notify(cfg, msg, "priority", quiet=q)
        log(f"nws alert[{a['severity']}]: {msg}")


if __name__ == "__main__":
    main()
