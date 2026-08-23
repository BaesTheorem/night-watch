#!/usr/bin/env python3
"""
Night Watch: transcribe + alert.

Watches spool/ for finished WAV segments, transcribes them locally with
mlx-whisper (Apple Silicon), then matches each transcript against:

  - alerts.priority_keywords  -> always alert (spoken via mist-notify)
  - alerts.near_streets       -> alert when a street near home is mentioned

Alerts are spoken (unless in quiet_hours, then silent) and appended to a
"Scanner Alerts" note in the vault. Raw transcripts are kept gitignored in
data/ for later review. Runs forever (launchd KeepAlive).
"""
import array
import glob
import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
import wave
from datetime import datetime

from lib.common import CONFIG_PATH, ROOT, load_config, log, write_json_atomic

try:
    import numpy as np  # ships with mlx-whisper; used for the fast RMS path
except ImportError:
    np = None

SPOOL = os.path.join(ROOT, "spool")
DATA = os.path.join(ROOT, "data")

_recent = {}  # alert-key -> last fired epoch (rate limiting)


# Whisper hallucinates phantom phrases ("you", "thank you") on silence, and a
# scanner feed is mostly dead air. Gate on RMS energy so we only transcribe
# segments that actually contain radio traffic. The gate is windowed (peak RMS
# over 250 ms windows), not whole-file: a 2-second transmission in a 30-second
# segment barely moves the whole-file RMS but lights up its own window.
SILENCE_RMS = 250   # 16-bit PCM; tune if real traffic gets skipped or silence leaks
RMS_WINDOW_S = 0.25

# Free Broadcastify feeds inject a pre-roll ad at (re)connect. It can't trigger a
# false alert (ad copy won't match streets/keywords) but it pollutes transcripts,
# so drop lines that look like an ad read rather than dispatch.
AD_MARKERS = (
    "mistplay", "gift card", "download", "promo code", "broadcastify premium",
    "ad-free", "sign up", "use code", "terms apply", "this ad",
)


def looks_like_ad(text):
    low = text.lower()
    return sum(m in low for m in AD_MARKERS) >= 2


def _window_peak_rms(samples, rate):
    """Max RMS over fixed windows. `samples` is a numpy array or array.array."""
    win = max(1, int(rate * RMS_WINDOW_S))
    if np is not None:
        s = np.asarray(samples, dtype=np.float64)
        n = len(s) // win
        if n == 0:
            return float(np.sqrt(np.mean(s * s))) if len(s) else 0.0
        s = s[: n * win].reshape(n, win)
        return float(np.sqrt((s * s).mean(axis=1)).max())
    if not len(samples):
        return 0.0
    peak = 0.0
    for i in range(0, len(samples), win):
        chunk = samples[i:i + win]
        rms = (sum(x * x for x in chunk) / len(chunk)) ** 0.5
        peak = max(peak, rms)
    return peak


def likely_silent(wav_path):
    try:
        with wave.open(wav_path, "rb") as w:
            if w.getsampwidth() != 2:
                return False  # only know how to gate 16-bit; let it through
            rate = w.getframerate() or 16000
            frames = w.readframes(w.getnframes())
        if not frames:
            return True
        if np is not None:
            samples = np.frombuffer(frames, dtype="<i2")
        else:
            samples = array.array("h")
            samples.frombytes(frames)
        if not len(samples):
            return True
        return _window_peak_rms(samples, rate) < SILENCE_RMS
    except (wave.Error, EOFError):
        return False


def collapse_repeats(text, max_phrase=6, min_repeats=3):
    """Collapse Whisper repetition loops ("Pursuit, Summit. Pursuit, Summit.
    Pursuit, Summit. ..." x12) down to one instance. Dispatchers do repeat
    themselves, so only runs of 3+ identical phrases are collapsed. Token-based
    on purpose: a backreference regex can backtrack pathologically."""
    words = text.split()
    out = []
    i = 0
    while i < len(words):
        collapsed = False
        for n in range(1, max_phrase + 1):
            phrase = words[i:i + n]
            if len(phrase) < n:
                break
            reps = 1
            while words[i + reps * n: i + (reps + 1) * n] == phrase:
                reps += 1
            if reps >= min_repeats:
                out.extend(phrase)
                i += reps * n
                collapsed = True
                break
        if not collapsed:
            out.append(words[i])
            i += 1
    return " ".join(out)


# Scanner audio is the worst case for Whisper: lossy radio codecs, clipped
# speech, ten-codes, and the exact tokens we alert on (street names) are rare
# words it loves to mangle. An initial_prompt biases the decoder toward the
# vocabulary we care about. We seed it with the config's streets + keywords plus
# a fixed dispatch phrasebook, so "prospect" stays "Prospect" not "prospectus".
_DISPATCH_PHRASEBOOK = (
    "Police and fire radio dispatch. Units, cross streets, and call types. "
    "Copy, dispatch, en route, on scene, code three, signal, "
    "shots fired, structure fire, EMS, ambulance, suspect, vehicle, "
    "northbound, southbound, eastbound, westbound, avenue, boulevard, terrace."
)


def build_prompt(cfg):
    """Domain prompt to bias the decoder. Explicit config override wins;
    otherwise auto-assemble from the streets/keywords we alert on."""
    override = (cfg["scanner"].get("whisper_prompt") or "").strip()
    if override:
        return override
    alerts = cfg.get("alerts", {})
    terms = list(alerts.get("near_streets", [])) + list(alerts.get("priority_keywords", []))
    seen, vocab = set(), []
    for t in terms:
        t = t.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            vocab.append(t.title() if t.islower() else t)
    prompt = _DISPATCH_PHRASEBOOK
    if vocab:
        prompt += " Streets and incidents near here: " + ", ".join(vocab) + "."
    return prompt


def transcribe(wav_path, model, prompt=None):
    import mlx_whisper
    res = mlx_whisper.transcribe(
        wav_path, path_or_hf_repo=model, language="en",
        initial_prompt=prompt or None,
        # Each segment is an independent radio burst; don't let one transcript
        # seed the next, which is how Whisper spirals into repeated phantoms.
        condition_on_previous_text=False,
        # Greedy, no temperature fallback: deterministic and avoids the
        # higher-temperature re-decodes that invent text on marginal audio.
        temperature=0.0,
        # Hallucination guards: drop output that's too repetitive (high
        # compression ratio), too low-confidence, or reads as silence.
        compression_ratio_threshold=2.4,
        logprob_threshold=-1.0,
        no_speech_threshold=0.6,
    )
    return (res.get("text") or "").strip()


def in_quiet_hours(cfg):
    qh = cfg["alerts"].get("quiet_hours") or []
    if not qh:
        return False
    hour = datetime.now().hour
    for span in qh:  # e.g. ["23-6"] meaning 11pm..6am
        try:
            a, b = (int(x) for x in span.split("-"))
        except (ValueError, AttributeError):
            continue
        if a <= b:
            if a <= hour < b:
                return True
        else:  # wraps midnight
            if hour >= a or hour < b:
                return True
    return False


_term_cache = {}  # term -> compiled pattern


def _term_pattern(term):
    """Whole-word match for a config term inside lowered transcript text.
    Substring matching false-positives badly here: "armed" is inside
    "alarmed", street "main" is inside "maintain". Spaces in a term match any
    whitespace run so "39th street" survives transcript spacing."""
    pat = _term_cache.get(term)
    if pat is None:
        body = re.escape(term.lower()).replace(r"\ ", " ").replace(" ", r"\s+")
        pat = re.compile(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])")
        _term_cache[term] = pat
    return pat


def match_alerts(text, cfg):
    """Return list of (severity, reason) for a transcript line."""
    low = " " + re.sub(r"\s+", " ", text.lower()) + " "
    hits = []
    for kw in cfg["alerts"].get("priority_keywords", []):
        if _term_pattern(kw).search(low):
            hits.append(("priority", kw))
    for st in cfg["alerts"].get("near_streets", []):
        if _term_pattern(st).search(low):
            hits.append(("nearby", st))
    return hits


def feed_of(wav_path):
    """Extract the feed id from a seg-<feed>-<timestamp>.wav filename."""
    m = re.match(r"seg-([^-]+)-\d", os.path.basename(wav_path))
    return m.group(1) if m else "?"


def seg_time(wav_path):
    """When a segment was captured, from its filename (fallback: mtime).
    Transcription can lag capture (model load, backlog), so log lines carry
    the capture clock, not the transcription clock."""
    m = re.search(r"-(\d{8})-(\d{6})\.wav$", wav_path)
    if m:
        try:
            return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(os.path.getmtime(wav_path))
    except OSError:
        return datetime.now()


LIVE_PATH = os.path.join(DATA, "live.json")
_geocache = {}


def locate(text, cfg):
    """Best-effort approximate geocode of a place named in a transcript, bounded
    to near home (a mentioned near-street, enriched with a house number or cross
    street when present). Returns (lat, lng) or None. Approximate by nature;
    scanner audio is spoken and noisy."""
    home = cfg["home"]
    low = " " + re.sub(r"\s+", " ", text.lower()) + " "
    streets = [s.lower() for s in cfg["alerts"].get("near_streets", [])]
    hit = next((s for s in streets if s in low), None)
    if not hit:
        return None
    q = hit
    m = re.search(r"(\d{2,5})\s+(?:[a-z]+\s+){0,2}" + re.escape(hit), low)
    if m:
        q = f"{m.group(1)} {hit}"
    else:
        m2 = re.search(re.escape(hit) + r"\s+(?:and|at|&)\s+([a-z0-9]+(?:\s+[a-z]+)?)", low)
        if m2:
            q = f"{hit} and {m2.group(1).strip()}"
    if q in _geocache:
        return _geocache[q]
    d = 0.06  # ~4 mi box around home so results stay local
    viewbox = f"{home['lng']-d},{home['lat']+d},{home['lng']+d},{home['lat']-d}"
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": q, "format": "json", "limit": 1, "viewbox": viewbox, "bounded": 1})
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "night-watch/1.0"})
        res = json.load(urllib.request.urlopen(req, timeout=15))
        out = (float(res[0]["lat"]), float(res[0]["lon"])) if res else None
    except Exception:  # noqa: BLE001
        out = None
    _geocache[q] = out
    return out


def append_live(cfg, rec):
    """Append a located incident to the rolling live feed (last 6h, max 80)."""
    try:
        with open(LIVE_PATH) as f:
            items = json.load(f)
    except (ValueError, OSError):
        items = []
    items.append(rec)
    cutoff = datetime.now().timestamp() - 6 * 3600

    def ts(r):
        try:
            return datetime.strptime(r["time"], "%Y-%m-%d %H:%M").timestamp()
        except (ValueError, KeyError):
            return 0
    items = [r for r in items if ts(r) >= cutoff][-80:]
    write_json_atomic(LIVE_PATH, items)


def fire(cfg, severity, reason, text, feed="?", captured=None):
    key = f"{severity}:{reason.lower()}"
    now = time.time()
    if now - _recent.get(key, 0) < 600:  # 10-min rate limit per key
        return
    _recent[key] = now

    stamp = datetime.now().strftime("%H:%M")
    snippet = text.strip()[:200]

    # vault log (" -- " separator; the app's parser also accepts the old em dash)
    vault_dir = cfg["vault_dir"]
    os.makedirs(vault_dir, exist_ok=True)
    note = os.path.join(vault_dir, "Scanner Alerts.md")
    new = not os.path.exists(note)
    with open(note, "a") as f:
        if new:
            f.write("### Scanner Alerts\nReal-time matches from the Broadcastify feed. Newest at bottom.\n\n")
        f.write(f"- **{datetime.now().strftime('%Y-%m-%d %H:%M')}** [{severity}] **{reason}** _(feed {feed})_ -- {snippet}\n")

    # plot it on the live map if we can approximately locate it. The pin
    # carries capture time (not transcription time) so the GUI's transcript
    # context view lands exactly on the originating line.
    loc = locate(text, cfg)
    if loc:
        append_live(cfg, {
            "time": (captured or datetime.now()).strftime("%Y-%m-%d %H:%M"),
            "lat": loc[0], "lng": loc[1],
            "severity": severity, "reason": reason, "text": snippet, "feed": feed,
        })

    quiet = in_quiet_hours(cfg)
    msg = f"{reason} near you at {stamp}" if severity == "nearby" else f"{reason} on the scanner at {stamp}"
    notify(cfg, msg, severity, quiet)
    log(f"alert[{severity}]: {reason} :: {snippet}")


APP_NAME = "Night Watch"
APP_BUNDLE_ID = "com.nightwatch.app"


def voice_enabled():
    """Read alerts.voice fresh from config each call so the GUI toggle takes
    effect on the next alert without restarting the service. Defaults to on."""
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f).get("alerts", {}).get("voice", True) is not False
    except (ValueError, OSError):
        return True


def notify(cfg, msg, severity, quiet):
    """Deliver an alert. If alerts.notify_command is set, run it as
    `<command> <message> <severity> <voice>` (voice = "1"/"0"; point it at any
    notifier you like). Quiet hours and the voice toggle both fold into that
    flag, so the custom notifier still gets the banner during quiet hours, just
    silently. Otherwise post a clickable macOS notification that opens the app:
    prefer terminal-notifier (click activates the app), fall back to osascript."""
    voice = voice_enabled() and not quiet
    cmd = cfg["alerts"].get("notify_command")
    if cmd:
        try:
            args = ([cmd] if isinstance(cmd, str) else list(cmd)) + [msg, severity, "1" if voice else "0"]
            subprocess.run(args, timeout=20, check=False)
            return
        except Exception as e:  # noqa: BLE001
            log(f"alert: notify_command failed {e!r}")

    tn = shutil.which("terminal-notifier") or "/opt/homebrew/bin/terminal-notifier"
    if os.path.exists(tn):
        args = [tn, "-title", APP_NAME, "-message", msg,
                "-sender", APP_BUNDLE_ID,
                "-execute", f"open -b {APP_BUNDLE_ID}"]
        if severity == "priority" and voice:
            args += ["-sound", "Basso"]
        subprocess.run(args, timeout=20, check=False)
        return

    # fallback: native notification (click opens the posting tool, not the app)
    script = f'display notification "{msg}" with title "{APP_NAME}"'
    if severity == "priority" and voice:
        script += ' sound name "Basso"'
    subprocess.run(["osascript", "-e", script], check=False)


def ready_segments(cfg):
    """WAV files that ffmpeg has finished writing (older than segment+5s)."""
    grace = int(cfg["scanner"].get("segment_seconds", 30)) + 5
    now = time.time()
    files = sorted(glob.glob(os.path.join(SPOOL, "seg-*.wav")))
    return [f for f in files if now - os.path.getmtime(f) > grace]


def drop_stale(segs, cfg):
    """Delete segments older than scanner.max_segment_age_minutes (default 60)
    instead of transcribing them. After downtime (sleep, a dead service) the
    spool holds a backlog; grinding through it would fire "live" alerts about
    hours-old audio. Returns the fresh segments."""
    max_age = 60 * int(cfg["scanner"].get("max_segment_age_minutes", 60))
    now = time.time()
    fresh, dropped = [], 0
    for f in segs:
        try:
            stale = now - os.path.getmtime(f) > max_age
        except OSError:
            continue  # vanished under us
        if stale:
            try:
                os.remove(f)
                dropped += 1
            except OSError:
                pass
        else:
            fresh.append(f)
    if dropped:
        log(f"transcribe: dropped {dropped} stale segment(s) older than {max_age // 60} min")
    return fresh


def main():
    cfg = load_config()
    model = cfg["scanner"].get("whisper_model", "mlx-community/whisper-large-v3-turbo")
    prompt = build_prompt(cfg)
    os.makedirs(DATA, exist_ok=True)
    log(f"transcribe: watching spool/, model={model}, prompt={len(prompt)} chars"
        + ("" if np is not None else ", numpy missing (slow RMS path)"))
    while True:
        segs = drop_stale(ready_segments(cfg), cfg)
        if not segs:
            time.sleep(3)
            continue
        for wav in segs:
            if likely_silent(wav):
                os.remove(wav)
                continue
            try:
                text = transcribe(wav, model, prompt)
            except Exception as e:  # noqa: BLE001
                log(f"transcribe: failed on {os.path.basename(wav)}: {e!r}")
                os.remove(wav)
                continue
            text = collapse_repeats(text) if text else text
            if text and not looks_like_ad(text):
                feed = feed_of(wav)
                captured = seg_time(wav)
                tlog = os.path.join(DATA, f"transcript-{captured:%Y%m%d}.log")
                with open(tlog, "a") as f:
                    f.write(f"{captured:%H:%M:%S}\t{feed}\t{text}\n")
                for severity, reason in match_alerts(text, cfg):
                    fire(cfg, severity, reason, text, feed, captured)
            os.remove(wav)


if __name__ == "__main__":
    main()
