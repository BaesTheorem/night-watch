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


def parse_player_page(page):
    """Pull the live audio URL out of a webPlayer page. The page hands its JS
    player a relayUrl (legacy Icecast; empty on feeds migrated to HLS) or an
    hlsUrl (playlist.m3u8; what free feeds serve since mid-2026). ffmpeg eats
    either. Falls back to the old inline cdnstream scrape for ancient pages.
    Returns "" on a miss."""
    for pat in (r'relayUrl:\s*"([^"]+)"', r'hlsUrl:\s*"([^"]+)"'):
        m = re.search(pat, page)
        if m and m.group(1):
            return m.group(1).replace("\\/", "/")
    m = re.search(r'https?://[\w.-]*(?:cdnstream\d*|audio\d*\.broadcastify)[\w./-]+', page)
    return m.group(0) if m else ""


def resolve_stream(op, feed):
    """Resolve a feed's live stream URL (override wins; else scrape player).
    Raises RuntimeError on a scrape miss so one broken feed doesn't take
    capture down for the others."""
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
    url = parse_player_page(page)
    if not url:
        raise RuntimeError(
            f"no stream URL in the webPlayer page for feed {feed['id']} "
            "(feed offline, or the page changed again; a stream_url override works too)"
        )
    return url


def spawn(feed, stream_url, seg):
    out = os.path.join(SPOOL, f"seg-{feed['id']}-%Y%m%d-%H%M%S.wav")
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "warning",
        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "30",
        # A dead TCP connection otherwise stalls ffmpeg forever: the process
        # stays alive, writes nothing, and the supervisor sees no exit. 30s
        # read timeout (microseconds) turns a stall into an exit + relaunch.
        "-rw_timeout", "30000000",
        # Broadcastify's HLS carries an ID3 timed-metadata stream next to the
        # audio, and on some feeds ffmpeg misdetects it as a second mp3 stream
        # it then tries to probe. The default 5 MB probesize takes ~18 minutes
        # to fill at scanner bitrates, which reads as a total stall (observed
        # live on feed 36219: playlist advancing, zero output, watchdog
        # cycling). 32 KB is ~7 s of stream, plenty to lock the real mp3.
        "-probesize", "32768", "-analyzeduration", "2000000",
        "-user_agent", UA, "-i", stream_url,
        # Pin the real audio stream (always the lower PID) so the misdetected
        # metadata stream can never be selected for output.
        "-map", "0:a:0",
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

    feed_by_id = {f["id"]: f for f in feeds}
    op = login(cfg)
    op_at = time.time()
    procs = {}  # feed_id -> (feed, Popen, started_epoch)
    retry_at = {fid: 0.0 for fid in feed_by_id}  # feeds waiting to (re)start

    # supervise: (re)start feeds with a 60s backoff so one broken feed can't
    # take the others down, relaunch any ffmpeg that dies (re-login if the
    # session may have gone stale), and kill any that is alive but has stopped
    # producing segments (a stall -rw_timeout didn't catch).
    stall_after = 3 * seg + 60
    last_sweep = 0.0
    while True:
        now = time.time()
        if now - last_sweep > 900:
            sweep_spool()
            last_sweep = now
        for fid, (f, p, started) in list(procs.items()):
            if p.poll() is None:
                if now - started > stall_after and newest_segment_age(fid) > stall_after:
                    log(f"capture: feed {fid} stalled (no segment in {int(stall_after)}s); killing")
                    p.kill()
                continue
            log(f"capture: feed {fid} exited ({p.returncode}); relaunching")
            del procs[fid]
            retry_at[fid] = now
        for fid, when in list(retry_at.items()):
            if now < when:
                continue
            f = feed_by_id[fid]
            try:
                if not f.get("stream_url") and (op is None or now - op_at > 900):
                    op = login(cfg)
                    op_at = now
                procs[fid] = (f, spawn(f, resolve_stream(op, f), seg), time.time())
                del retry_at[fid]
            except SystemExit:
                raise
            except Exception as e:  # noqa: BLE001
                log(f"capture: feed {fid} start failed: {e!r}; retry in 60s")
                retry_at[fid] = time.time() + 60
        time.sleep(10)


if __name__ == "__main__":
    main()
