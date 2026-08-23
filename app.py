#!/usr/bin/env python3
"""
Night Watch desktop GUI.

Flask backend + pywebview window. Read-only monitoring (live transcript, alerts,
crime map, service health) plus control (edit config, switch feeds, start/stop
services). Runs on http://127.0.0.1:5018.

The API binds to loopback only, and is additionally guarded against
cross-origin abuse: mutating endpoints require an X-NightWatch header (a
custom header forces a CORS preflight, which never passes because no CORS
headers are served), and all requests must carry a loopback Host header
(blocks DNS-rebinding). Without this, any webpage could POST a new
config.json, and config.json includes notify_command, a path that gets
executed.
"""
try:
    import setproctitle
    setproctitle.setproctitle("Night Watch")
except ImportError:
    pass  # cosmetic process name only; never block startup on it
import glob
import json
import os
import re
import subprocess
import threading
import urllib.parse
import urllib.request
from datetime import datetime

from flask import Flask, jsonify, redirect, request, send_from_directory

from lib.common import CONFIG_PATH, ROOT, load_config, write_json_atomic

DATA = os.path.join(ROOT, "data")
SPOOL = os.path.join(ROOT, "spool")
PORT = 5018
SERVICES = {
    "capture": "com.nightwatch.capture",
    "transcribe": "com.nightwatch.transcribe",
    "crime": "com.nightwatch.crime",
    "cad": "com.nightwatch.cad",
    "nws": "com.nightwatch.nws",
}
# crime (weekly), cad (15 min), and nws (5 min) are scheduled jobs, not daemons.
# They're "scheduled", not "on/off". Don't bootout them (that would unschedule).
SCHEDULED = {"crime", "cad", "nws"}
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", "127.0.0.1", "localhost"}
_feeds_cache = {}

app = Flask(__name__, static_folder=os.path.join(ROOT, "static"))


@app.before_request
def _guard():
    if request.host not in ALLOWED_HOSTS:
        return jsonify({"error": "bad host"}), 403
    if request.method == "POST" and request.headers.get("X-NightWatch") != "1":
        return jsonify({"error": "missing X-NightWatch header"}), 403
    return None


# ---- helpers ---------------------------------------------------------------

def _vault_dir():
    try:
        return load_config().get("vault_dir", "")
    except SystemExit:
        return ""


def _launchctl_state():
    """Map service-key -> {loaded, running} from `launchctl list`. A label
    absent from the list means the LaunchAgent isn't installed at all, which
    the GUI surfaces (start/stop can't work until ./install.sh runs)."""
    try:
        out = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return {k: {"loaded": False, "running": False} for k in SERVICES}
    state = {}
    for key, label in SERVICES.items():
        loaded = running = False
        for line in out.splitlines():
            if line.split("\t")[-1].strip() == label:
                loaded = True
                running = line.split("\t")[0].strip().isdigit()
                break
        state[key] = {"loaded": loaded, "running": running}
    return state


def _tail(path, nbytes=65536):
    """Last nbytes of a text file (whole file if smaller)."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > nbytes:
                f.seek(-nbytes, os.SEEK_END)
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (ValueError, OSError):
        return default


# ---- static ----------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory(os.path.join(ROOT, "static"), "index.html")


# ---- read APIs --------------------------------------------------------------

@app.get("/api/status")
def api_status():
    services = _launchctl_state()
    spool = len(glob.glob(os.path.join(SPOOL, "seg-*.wav")))
    tlog = os.path.join(DATA, f"transcript-{datetime.now():%Y%m%d}.log")
    lines_today = 0
    if os.path.exists(tlog):
        with open(tlog) as f:
            lines_today = sum(1 for _ in f)
    try:
        cfg = load_config()
    except SystemExit:
        cfg = {}
    sc = cfg.get("scanner", {})
    feeds = sc.get("feeds") or ([{"id": sc.get("feed_id", "")}] if sc.get("feed_id") else [])
    for k, s in services.items():
        s["kind"] = "scheduled" if k in SCHEDULED else "daemon"

    crime_last = None
    crime = _read_json(os.path.join(DATA, "crime.json"), None)
    if crime:
        crime_last = (crime.get("generated") or "")[:16].replace("T", " ") or None

    # newest transcript activity (staleness signal for the dashboard)
    tlogs = glob.glob(os.path.join(DATA, "transcript-*.log"))
    last_heard = None
    if tlogs:
        try:
            last_heard = datetime.fromtimestamp(max(os.path.getmtime(t) for t in tlogs)).isoformat(timespec="seconds")
        except OSError:
            pass

    # alerts fired today (tail of the vault note)
    today = datetime.now().strftime("%Y-%m-%d")
    note = os.path.join(_vault_dir(), "Scanner Alerts.md")
    alerts_today = sum(1 for line in _tail(note).splitlines() if line.startswith(f"- **{today}"))

    quiet = False
    if cfg:
        try:
            from scanner_transcribe import in_quiet_hours
            quiet = in_quiet_hours(cfg)
        except Exception:  # noqa: BLE001
            quiet = False

    return jsonify({
        "services": services,
        "crime_last_run": crime_last,
        "spool_queue": spool,
        "transcribed_today": lines_today,
        "alerts_today": alerts_today,
        "last_heard": last_heard,
        "quiet": quiet,
        "cad_enabled": bool(cfg.get("cad", {}).get("enabled")),
        "nws_enabled": cfg.get("nws", {}).get("enabled") is not False,
        "feeds": feeds,
        "now": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })


@app.get("/api/transcript")
def api_transcript():
    n = int(request.args.get("n", 60))
    tlog = os.path.join(DATA, f"transcript-{datetime.now():%Y%m%d}.log")
    rows = []
    for line in _tail(tlog).splitlines()[-n:]:
        parts = line.split("\t")
        if len(parts) == 3:
            rows.append({"time": parts[0], "feed": parts[1], "text": parts[2]})
        elif len(parts) == 2:
            rows.append({"time": parts[0], "feed": "?", "text": parts[1]})
    rows.reverse()
    return jsonify(rows)


ALERT_LINE = re.compile(
    r"- \*\*(.+?)\*\* \[(\w+)\] \*\*(.+?)\*\*(?: _\(feed (.+?)\)_)? (?:—|--) (.+)")


@app.get("/api/alerts")
def api_alerts():
    note = os.path.join(_vault_dir(), "Scanner Alerts.md")
    rows = []
    for line in _tail(note, 262144).splitlines():
        m = ALERT_LINE.match(line)
        if m:
            rows.append({"when": m.group(1), "severity": m.group(2),
                         "reason": m.group(3), "feed": m.group(4) or "?", "text": m.group(5)})
    rows.reverse()
    return jsonify(rows[:100])


@app.get("/api/crime")
def api_crime():
    return jsonify(_read_json(os.path.join(DATA, "crime.json"),
                              {"generated": None, "incidents": []}))


@app.get("/api/live")
def api_live():
    """Located scanner incidents (approximate), newest first."""
    items = _read_json(os.path.join(DATA, "live.json"), [])
    return jsonify(list(reversed(items)))


@app.get("/api/cad")
def api_cad():
    return jsonify(_read_json(os.path.join(DATA, "cad.json"),
                              {"generated": None, "incidents": []}))


@app.get("/api/nws")
def api_nws():
    """Active NWS weather alerts for the home point (severest first)."""
    return jsonify(_read_json(os.path.join(DATA, "nws.json"),
                              {"generated": None, "alerts": []}))


def transcript_context(target_dt, feed, window_min):
    """Transcript lines within +/- window_min of target_dt, oldest first.
    Lines from the same feed within 90s of the target are flagged as hits
    (alert live-pins carry capture time, so the origin line lands in that
    band). Reads adjacent day files when the window crosses midnight."""
    from datetime import timedelta
    lo = target_dt - timedelta(minutes=window_min)
    hi = target_dt + timedelta(minutes=window_min)
    rows = []
    for day in sorted({lo.date(), target_dt.date(), hi.date()}):
        path = os.path.join(DATA, f"transcript-{day:%Y%m%d}.log")
        if not os.path.exists(path):
            continue
        with open(path) as f:
            for line in f.read().splitlines():
                parts = line.split("\t")
                if len(parts) == 3:
                    tstr, lfeed, text = parts
                elif len(parts) == 2:
                    tstr, lfeed, text = parts[0], "?", parts[1]
                else:
                    continue
                try:
                    t = datetime.combine(day, datetime.strptime(tstr, "%H:%M:%S").time())
                except ValueError:
                    continue
                if lo <= t <= hi:
                    near = abs((t - target_dt).total_seconds()) <= 90
                    rows.append({"date": f"{day:%Y-%m-%d}", "time": tstr, "feed": lfeed,
                                 "text": text,
                                 "hit": near and (feed in ("", "?") or lfeed == feed)})
    rows.sort(key=lambda r: (r["date"], r["time"]))
    return rows


@app.get("/api/transcript-context")
def api_transcript_context():
    """Surrounding transcript for a scanner alert / live map pin."""
    date = request.args.get("date", "")
    hhmm = request.args.get("time", "")
    feed = request.args.get("feed", "")
    window = max(1, min(60, int(request.args.get("window", 10) or 10)))
    try:
        target = datetime.strptime(f"{date} {hhmm}", "%Y-%m-%d %H:%M")
    except ValueError:
        return jsonify({"error": "bad date/time (want YYYY-MM-DD and HH:MM)"}), 400
    rows = transcript_context(target, feed, window)
    return jsonify({"target": f"{date} {hhmm}", "feed": feed, "window": window, "rows": rows})


_record_cache = {}  # (kind, id) -> (epoch, payload)
_view_cols_cache = {}  # (domain, dataset) -> (epoch, [fieldName, ...])


def _view_columns(domain, dataset):
    """A Socrata view's column fieldNames (day-cached; they basically never
    change). Needed to deep-link the portal's explore UI: its query URLs are
    only accepted when the SELECT lists the view's columns exactly, so
    SELECT * hard-errors ("mismatch between expected outputColumn and found
    view column")."""
    key = (domain, dataset)
    cached = _view_cols_cache.get(key)
    if cached and cached[0] > datetime.now().timestamp() - 86400:
        return cached[1]
    host = domain if domain.startswith("http") else f"https://{domain}"
    try:
        req = urllib.request.Request(f"{host}/api/views/{dataset}.json",
                                     headers={"User-Agent": "night-watch/1.0"})
        meta = json.load(urllib.request.urlopen(req, timeout=20))
        cols = [c["fieldName"] for c in meta.get("columns", [])
                if not c.get("fieldName", ":").startswith(":")]
    except Exception:  # noqa: BLE001
        cols = []
    if cols:
        _view_cols_cache[key] = (datetime.now().timestamp(), cols)
    return cols


def record_portal_url(host, dataset, idf, rid, cols):
    """Deep link to one record in the portal's explore UI (filtered grid,
    'Showing row 1 of 1'). Falls back to the plain dataset page when the
    column list is unavailable."""
    if not cols:
        return f"{host}/d/{dataset}/explore"
    sel = ", ".join(f"`{c}`" for c in cols)
    rid_soql = str(rid).replace("'", "''")
    q = urllib.parse.quote(f"SELECT {sel} WHERE `{idf}` = '{rid_soql}'", safe="")
    return f"{host}/d/{dataset}/explore/query/{q}/page/filter"


@app.get("/api/record/<kind>/<path:rid>")
def api_record(kind, rid):
    """Fetch the official open-data row(s) for a crime/CAD incident live from
    the configured Socrata portal (a report can span several offense rows).
    Served to the GUI's record modal; `portal` is a provenance link."""
    if kind not in ("crime", "cad"):
        return jsonify({"error": "bad kind"}), 400
    try:
        cfg = load_config()
    except SystemExit:
        return jsonify({"error": "no config"}), 400
    c = cfg.get(kind) or {}
    domain, dataset = _layer_domain(c, kind), c.get("incidents_dataset", "")
    if not (domain and dataset):
        return jsonify({"error": f"{kind} layer not configured"}), 404
    cached = _record_cache.get((kind, rid))
    if cached and cached[0] > datetime.now().timestamp() - 600:
        return jsonify(cached[1])
    default_id = "report" if kind == "crime" else "incident_number"
    idf = {**{"id": default_id}, **c.get("fields", {})}.get("id", default_id)
    from crime_pull import soda_get
    try:
        rows = soda_get(domain, dataset, {idf: rid, "$limit": 10}, c.get("app_token", ""))
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"portal lookup failed: {e}"}), 502
    host = domain if domain.startswith("http") else f"https://{domain}"
    portal = record_portal_url(host, dataset, idf, rid, _view_columns(domain, dataset))
    payload = {"rows": rows, "id_field": idf, "id": rid, "portal": portal}
    _record_cache[(kind, rid)] = (datetime.now().timestamp(), payload)
    return jsonify(payload)


def _layer_domain(layer_cfg, kind):
    """A layer's Socrata domain; the crime layer shares crime_pull's KC
    default so a config without an explicit domain still resolves."""
    return layer_cfg.get("domain") or ("data.kcmo.org" if kind == "crime" else "")


def _open_allowlist():
    """Hosts /api/open may hand to the OS: only the configured data portals."""
    hosts = set()
    try:
        cfg = load_config()
    except SystemExit:
        return hosts
    for key in ("crime", "cad"):
        d = _layer_domain(cfg.get(key) or {}, key)
        if d:
            h = urllib.parse.urlsplit(d if d.startswith("http") else "https://" + d).hostname
            if h:
                hosts.add(h)
    return hosts


@app.post("/api/open")
def api_open():
    """Open an external record URL in the default browser. pywebview's
    WKWebView swallows window.open, so the GUI falls back to this. Guarded:
    https only, host must be a configured data portal."""
    url = (request.get_json(force=True, silent=True) or {}).get("url", "")
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return jsonify({"error": "bad url"}), 400
    if u.scheme != "https" or u.hostname not in _open_allowlist():
        return jsonify({"error": "url not allowed"}), 403
    subprocess.run(["open", url], timeout=10, check=False)
    return jsonify({"ok": True})


@app.get("/api/config")
def api_config_get():
    if not os.path.exists(CONFIG_PATH):
        return jsonify({"error": "no config.json"}), 404
    cfg = _read_json(CONFIG_PATH, {})
    cfg.setdefault("scanner", {})["password"] = "********" if cfg.get("scanner", {}).get("password") else ""
    return jsonify(cfg)


@app.get("/api/feeds")
def api_feeds():
    """Live KC Metro feed directory (cached 1h)."""
    now = datetime.now().timestamp()
    if _feeds_cache.get("at", 0) > now - 3600 and _feeds_cache.get("data"):
        return jsonify(_feeds_cache["data"])
    feeds = []
    try:
        cfg = load_config()
        directory = cfg["scanner"].get("directory_url", "https://www.broadcastify.com/listen/mid/63")
    except SystemExit:
        directory = "https://www.broadcastify.com/listen/mid/63"
    try:
        req = urllib.request.Request(directory, headers={"User-Agent": UA})
        html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")
        for m in re.finditer(r'/listen/feed/(\d+)"[^>]*>([^<]+)<', html):
            fid, name = m.group(1), m.group(2).strip()
            if fid not in {f["id"] for f in feeds}:
                feeds.append({"id": fid, "name": name})
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e), "feeds": []})
    _feeds_cache.update(at=now, data=feeds)
    return jsonify(feeds)


# ---- write / control APIs ---------------------------------------------------

def _config_problem(incoming):
    """Light validation so a buggy client can't clobber config.json with
    garbage that takes every service down on its next config load."""
    if not isinstance(incoming, dict):
        return "config must be a JSON object"
    home = incoming.get("home")
    if not isinstance(home, dict) or not isinstance(home.get("lat"), (int, float)) \
            or not isinstance(home.get("lng"), (int, float)):
        return "home.lat / home.lng must be numbers"
    r = incoming.get("radius_miles")
    if not isinstance(r, (int, float)) or not r > 0:
        return "radius_miles must be a number > 0"
    if not isinstance(incoming.get("scanner", {}), dict) or not isinstance(incoming.get("alerts", {}), dict):
        return "scanner / alerts must be objects"
    for k in ("near_streets", "priority_keywords", "quiet_hours"):
        if not isinstance(incoming.get("alerts", {}).get(k, []), list):
            return f"alerts.{k} must be a list"
    return None


@app.post("/api/config")
def api_config_post():
    incoming = request.get_json(force=True, silent=True)
    problem = _config_problem(incoming)
    if problem:
        return jsonify({"error": problem}), 400
    cur = _read_json(CONFIG_PATH, {}) if os.path.exists(CONFIG_PATH) else {}
    # never overwrite the stored password with the masked placeholder
    pw = incoming.get("scanner", {}).get("password", "")
    if pw in ("", "********"):
        incoming.setdefault("scanner", {})["password"] = cur.get("scanner", {}).get("password", "")
    write_json_atomic(CONFIG_PATH, incoming, indent=2)
    return jsonify({"ok": True})


@app.post("/api/geocode")
def api_geocode():
    addr = request.get_json(force=True).get("address", "")
    if not addr:
        return jsonify({"error": "no address"}), 400
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": addr, "format": "json", "limit": 1})
    req = urllib.request.Request(url, headers={"User-Agent": "night-watch/1.0"})
    res = json.load(urllib.request.urlopen(req, timeout=20))
    if not res:
        return jsonify({"error": "not found"}), 404
    return jsonify({"lat": float(res[0]["lat"]), "lng": float(res[0]["lon"]),
                    "display": res[0]["display_name"]})


@app.post("/api/service/<key>/<action>")
def api_service(key, action):
    if key not in SERVICES or action not in {"start", "stop", "restart", "run"}:
        return jsonify({"error": "bad request"}), 400
    label = SERVICES[key]
    uid = os.getuid()
    # never bootout a scheduled job (that unschedules it). Any action on a
    # scheduled service just means "run now".
    if key in SCHEDULED:
        action = "run"
    try:
        if action == "stop":
            r = subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"],
                               capture_output=True, text=True, timeout=10)
        else:  # start / restart / run
            r = subprocess.run(["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"],
                               capture_output=True, text=True, timeout=15)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": str(e)}), 500
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip().splitlines()
        detail = detail[-1] if detail else f"launchctl exit {r.returncode}"
        if "could not find service" in detail.lower():
            detail = f"{label} is not installed. Run ./install.sh first."
        return jsonify({"error": detail}), 409
    return jsonify({"ok": True})


_stream_cache = {}  # feed_id -> (url, epoch)


@app.get("/api/stream/<feed_id>")
def api_stream(feed_id):
    """Resolve a feed's live audio URL so it can be played in-app."""
    import time as _t
    import scanner_capture as sc
    try:
        cfg = load_config()
    except SystemExit:
        return jsonify({"error": "no config"}), 400
    feeds = {str(f.get("id")): f for f in (cfg["scanner"].get("feeds") or [])}
    if feed_id not in feeds:
        return jsonify({"error": "unknown feed"}), 404

    cached = _stream_cache.get(feed_id)
    if cached and cached[1] > _t.time() - 1800:
        url = cached[0]
    else:
        try:
            op = sc.login(cfg)
            url = sc.resolve_stream(op, {**feeds[feed_id], "id": feed_id})
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": f"stream resolve failed: {e}"}), 502
        _stream_cache[feed_id] = (url, _t.time())

    # Hand the browser the real stream URL (Icecast, or an HLS playlist since
    # Broadcastify's mid-2026 migration) and let WKWebView/AVFoundation play it
    # directly, the same path the official web player and ffmpeg use; WebKit
    # plays HLS natively. Piping the bytes back through Werkzeug produced an
    # infinite chunked response with no icy headers, no Content-Length, and no
    # range support, which WebKit aborts with "The operation was aborted." The
    # CDN needs only a User-Agent (no cookie/token), which the browser sends
    # automatically.
    return redirect(url, code=302)


@app.post("/api/run-crime")
def api_run_crime():
    py = os.path.join(ROOT, ".venv", "bin", "python")
    subprocess.Popen([py, os.path.join(ROOT, "crime_pull.py")], cwd=ROOT)
    return jsonify({"ok": True})


def _serve():
    app.run(host="127.0.0.1", port=PORT, threaded=True)


def main():
    threading.Thread(target=_serve, daemon=True).start()
    try:
        import webview
        webview.create_window("Night Watch", f"http://127.0.0.1:{PORT}",
                              width=1180, height=820, min_size=(900, 640))
        webview.start()
    except Exception:
        # headless / no display: just serve
        import time
        print(f"Night Watch serving at http://127.0.0.1:{PORT}")
        while True:
            time.sleep(3600)


if __name__ == "__main__":
    main()
