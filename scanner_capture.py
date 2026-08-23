#!/usr/bin/env python3
"""
Night Watch: scanner capture.

Connects to one or more Broadcastify live feeds and writes rolling 16 kHz mono
WAV segments into spool/ for the transcriber. One ffmpeg process per feed;
segment filenames are tagged with the feed id (seg-<feed>-<timestamp>.wav).
Runs forever (launchd KeepAlive); dead ffmpegs are relaunched.

Broadcastify free feeds are account-gated and the stream URL is session-tokened.
Supply EITHER:
  - scanner.feeds: [{"id": "36219", "name": "KC Fire"}, ...]  (preferred, multi)
  - scanner.feed_id: "23630"                                   (single, legacy)
plus scanner.username / scanner.password (free account), or a per-feed
"stream_url" override grabbed from the logged-in web player's Network tab.
"""
import glob
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import http.cookiejar

from lib.common import ROOT, load_config, log

SPOOL = os.path.join(ROOT, "spool")
LOGIN_URL = "https://www.broadcastify.com/login/"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

# launchd does not inherit the user's PATH, so resolve ffmpeg absolutely.
FFMPEG = next(
    (p for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg") if os.path.exists(p)),
    "ffmpeg",
)


def feeds_for(cfg):
    """Normalize config into a list of {id, name, stream_url}."""
    sc = cfg["scanner"]
    feeds = sc.get("feeds")
    if not feeds:
        feeds = [{"id": sc.get("feed_id", ""), "name": sc.get("feed_id", "")}]
    out = []
    for f in feeds:
        if isinstance(f, str):
            f = {"id": f, "name": f}
        if f.get("id"):
            out.append({"id": str(f["id"]), "name": f.get("name") or str(f["id"]),
                        "stream_url": f.get("stream_url", "")})
    return out


def login(cfg):
    """Return an authenticated urllib opener, or None if no creds."""
    sc = cfg["scanner"]
    user, pw = sc.get("username"), sc.get("password")
    if not (user and pw):
        return None
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent", UA)]
    html = op.open(LOGIN_URL, timeout=30).read().decode("utf-8", "replace")
    m = re.search(r'name="__token"\s+value="([^"]+)"', html)
    token = m.group(1) if m else ""
    data = urllib.parse.urlencode(
        {"username": user, "password": pw, "action": "auth", "__token": token}
    ).encode()
    op.open(LOGIN_URL, data=data, timeout=30).read()
    return op


def resolve_stream(op, feed):
    """Resolve a feed's live stream URL (override wins; else scrape player)."""
    if feed.get("stream_url"):
        return feed["stream_url"]
    if op is None:
        sys.exit(
            "No Broadcastify session and no stream_url override. Set scanner."
            "username/password (free account) or a per-feed stream_url. See README."
        )
    page = op.open(
        f"https://www.broadcastify.com/webPlayer/{feed['id']}", timeout=30
    ).read().decode("utf-8", "replace")
    m = re.search(r'https?://[\w.-]*(?:cdnstream\d*|audio\d*\.broadcastify)[\w./-]+', page)
    if not m:
        sys.exit(
            f"Logged in but couldn't find the stream URL for feed {feed['id']}. "
            "Use a per-feed stream_url override. See README."
        )
    return m.group(0)


def spawn(feed, stream_url, seg):
    out = os.path.join(SPOOL, f"seg-{feed['id']}-%Y%m%d-%H%M%S.wav")
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "warning",
        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "30",
        # A dead TCP connection otherwise stalls ffmpeg forever: the process
        # stays alive, writes nothing, and the supervisor sees no exit. 30s
        # read timeout (microseconds) turns a stall into an exit + relaunch.
        "-rw_timeout", "30000000",
        "-user_agent", UA, "-i", stream_url,
        "-ar", "16000", "-ac", "1",
        "-f", "segment", "-segment_time", str(seg), "-reset_timestamps", "1",
        "-strftime", "1", out,
    ]
    log(f"capture: starting feed {feed['id']} ({feed['name']})")
    return subprocess.Popen(cmd)


def newest_segment_age(fid):
    """Seconds since this feed last produced a segment (inf if none)."""
    times = [os.path.getmtime(f) for f in glob.glob(os.path.join(SPOOL, f"seg-{fid}-*.wav"))]
    return time.time() - max(times) if times else float("inf")


def sweep_spool(max_age_s=4 * 3600):
    """Janitor: if the transcriber is down, the spool grows without bound
    (~1 MB per feed per segment adds up to gigabytes a day). Anything older
    than the transcriber's own staleness cutoff is garbage; delete it here too
    so a dead transcriber can't fill the disk."""
    now = time.time()
    swept = 0
    for f in glob.glob(os.path.join(SPOOL, "seg-*.wav")):
        try:
            if now - os.path.getmtime(f) > max_age_s:
                os.remove(f)
                swept += 1
        except OSError:
            pass
    if swept:
        log(f"capture: swept {swept} old segment(s) the transcriber never consumed")


def main():
    cfg = load_config()
    os.makedirs(SPOOL, exist_ok=True)
    seg = int(cfg["scanner"].get("segment_seconds", 30))
    feeds = feeds_for(cfg)
    if not feeds:
        sys.exit("No feeds configured. Set scanner.feeds or scanner.feed_id. See README.")

    op = login(cfg)
    procs = {}  # feed_id -> (feed, Popen, started_epoch)
    for f in feeds:
        try:
            procs[f["id"]] = (f, spawn(f, resolve_stream(op, f), seg), time.time())
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"capture: feed {f['id']} failed to start: {e!r}")

    # supervise: relaunch any ffmpeg that dies (re-login if the session went
    # stale), and kill any that is alive but has stopped producing segments
    # (a stall -rw_timeout didn't catch, e.g. a slow-drip connection).
    stall_after = 3 * seg + 60
    last_sweep = 0.0
    while True:
        time.sleep(10)
        if time.time() - last_sweep > 900:
            sweep_spool()
            last_sweep = time.time()
        for fid, (f, p, started) in list(procs.items()):
            if p.poll() is None:
                running_for = time.time() - started
                if running_for > stall_after and newest_segment_age(fid) > stall_after:
                    log(f"capture: feed {fid} stalled (no segment in {int(stall_after)}s); killing")
                    p.kill()
                continue
            log(f"capture: feed {fid} exited ({p.returncode}); relaunching")
            try:
                if op is None or not f.get("stream_url"):
                    op = login(cfg)
                procs[fid] = (f, spawn(f, resolve_stream(op, f), seg), time.time())
            except Exception as e:  # noqa: BLE001
                log(f"capture: feed {fid} relaunch failed: {e!r}; retry in 10s")


if __name__ == "__main__":
    main()
