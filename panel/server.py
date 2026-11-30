#!/usr/bin/env python3
"""Tiny sensor server: serves panel.html, its theme stylesheets and a JSON endpoint read from sysfs/procfs."""
import datetime, glob, json, os, re, signal, subprocess, threading, time, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("SENSOR_PANEL_PORT", "8765"))


def read(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def hwmon_by_name(name):
    return [h for h in glob.glob("/sys/class/hwmon/hwmon*") if read(f"{h}/name") == name]


def find_cpu_hwmon():
    found = hwmon_by_name("k10temp") or hwmon_by_name("coretemp")
    return found[0] if found else None


def find_dgpu_hwmon():
    # Pick the amdgpu with the most VRAM, so the discrete card wins over the iGPU.
    best, best_vram = None, -1
    for h in hwmon_by_name("amdgpu"):
        vram = int(read(f"{h}/device/mem_info_vram_total", "0"))
        if vram > best_vram:
            best, best_vram = h, vram
    return best


def labelled(hwmon, kind, label):
    for lp in glob.glob(f"{hwmon}/{kind}*_label"):
        if read(lp) == label:
            return read(lp.replace("_label", "_input"))
    return None


CPU_HW, GPU_HW = find_cpu_hwmon(), find_dgpu_hwmon()
CPU_MAX_MHZ = max(
    (int(read(p, "0")) for p in glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/cpuinfo_max_freq")),
    default=0,
) / 1000


# Readings that are a rate of change (CPU load, power from an energy counter, network speed) need the previous
# sample. Several pages can poll at once, so a rate younger than MIN_RATE_SECS is reused instead of recomputed.
MIN_RATE_SECS = 0.5
_prev = {}  # key -> (time, counters, rate)


def rate(key, counters, fn):
    """fn(previous counters, current counters, seconds between them) -> rate, or None on the first sample."""
    now, p = time.time(), _prev.get(key)
    if p and now - p[0] < MIN_RATE_SECS:
        return p[2]
    try:
        r = fn(p[1], counters, now - p[0]) if p else None
    except (ZeroDivisionError, TypeError):
        r = p[2] if p else None
    _prev[key] = (now, counters, r)
    return r


def per_sec(scale=1.0):
    # A counter that went backwards wrapped or was reset: keep the last rate for that sample.
    return lambda a, b, dt: (b - a) / dt * scale if b >= a else None


def cpu_load():
    f = read("/proc/stat", "").splitlines()
    if not f:
        return None
    v = [int(x) for x in f[0].split()[1:9]]
    idle, total = v[3] + v[4], sum(v)
    return rate("cpu_load", (idle, total), lambda a, b, dt: 100 * (1 - (b[0] - a[0]) / (b[1] - a[1])))


def cpu_power():
    # Package power in watts, from the socket energy counter (zenergy on AMD; RAPL where it's readable).
    for h in hwmon_by_name("zenergy"):
        for lp in glob.glob(f"{h}/energy*_label"):
            if read(lp, "").startswith("Esocket"):
                e = read(lp.replace("_label", "_input"))
                if e:
                    return rate("cpu_power", int(e), per_sec(1e-6))
    e = read("/sys/class/powercap/intel-rapl:0/energy_uj")
    return rate("cpu_power", int(e), per_sec(1e-6)) if e else None


def hottest(name, kind="temp1_input"):
    temps = [int(t) / 1000 for t in (read(f"{h}/{kind}") for h in hwmon_by_name(name)) if t]
    return max(temps) if temps else None


def network():
    # Bytes per second on the interface that holds the default route.
    iface = next((l.split()[0] for l in read("/proc/net/route", "").splitlines()[1:]
                  if len(l.split()) > 1 and l.split()[1] == "00000000"), None)
    if not iface:
        return {"down": None, "up": None}
    rx, tx = (read(f"/sys/class/net/{iface}/statistics/{k}_bytes") for k in ("rx", "tx"))
    return {"down": rate("net_rx", int(rx), per_sec()) if rx else None,
            "up": rate("net_tx", int(tx), per_sec()) if tx else None}


def sample():
    freqs = [int(read(p, "0")) / 1000 for p in glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq")]
    cpu_temp = None
    if CPU_HW:
        t = labelled(CPU_HW, "temp", "Tctl") or read(f"{CPU_HW}/temp1_input")
        cpu_temp = int(t) / 1000 if t else None

    gpu = {"freq": None, "freq_max": None, "temp": None, "hotspot": None, "load": None, "power": None, "volt": None}
    if GPU_HW:
        f = labelled(GPU_HW, "freq", "sclk")
        gpu["freq"] = int(f) / 1e6 if f else None
        sclk = read(f"{GPU_HW}/device/pp_dpm_sclk", "")
        mhz = [int(l.split()[1].rstrip("Mhz")) for l in sclk.splitlines() if len(l.split()) > 1]
        gpu["freq_max"] = max(mhz) if mhz else None
        e, j = labelled(GPU_HW, "temp", "edge"), labelled(GPU_HW, "temp", "junction")
        gpu["temp"] = int(e) / 1000 if e else None
        gpu["hotspot"] = int(j) / 1000 if j else None
        b = read(f"{GPU_HW}/device/gpu_busy_percent")
        gpu["load"] = int(b) if b else None
        w = read(f"{GPU_HW}/power1_average") or read(f"{GPU_HW}/power1_input")
        gpu["power"] = int(w) / 1e6 if w else None
        v = labelled(GPU_HW, "in", "vddgfx")
        gpu["volt"] = int(v) / 1000 if v else None

    mem = {}
    for line in read("/proc/meminfo", "").splitlines():
        k, v = line.split(":", 1)
        mem[k] = int(v.split()[0])  # kB
    total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)

    return {
        "cpu": {
            "freq": sum(freqs) / len(freqs) if freqs else None,
            "freq_peak": max(freqs) if freqs else None,
            "freq_max": CPU_MAX_MHZ or None,
            "temp": cpu_temp,
            "load": cpu_load(),
            "power": cpu_power(),
        },
        "gpu": gpu,
        "ram": {"used": (total - avail) / 1048576, "total": total / 1048576, "temp": hottest("spd5118")},
        "ssd": {"temp": hottest("nvme")},
        "net": network(),
        "claude": claude_status(),
        "music": now_playing,
    }


# ---- Claude (Claude Code session logs on this machine + the account's plan limits) --------------

CLAUDE_DIR = os.path.expanduser("~/.claude")
ACTIVE_SECS = 120          # Claude counts as active this long after its last logged message
ELSEWHERE_SECS = 300       # ...or this long after the 5-hour limit last went up with nothing running here
LIMITS_URL = "https://api.anthropic.com/api/oauth/usage"  # what Claude Code's /usage reads; not a public API

claude_lock = threading.Lock()
claude_msgs = {}           # (message id, request id) -> (time, output tokens, session id); today only
claude_last = {"at": 0, "model": None, "project": None, "session": None}
claude_limits = {"data": None, "at": 0, "rose_at": 0}


def _iso(ts):
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def _model_name(m):
    # claude-opus-5-5 -> Opus 5.5
    p = (m or "").removeprefix("claude-").split("-")
    nums = [x for x in p[1:] if x.isdigit() and len(x) < 3]
    return f"{p[0].title()} {'.'.join(nums)}".strip() if p and p[0] else None


def watch_claude_logs():
    """Tail ~/.claude/projects/**/*.jsonl. Each reply is logged once per content block, so dedupe by message id."""
    offsets, day = {}, None
    while True:
        today = datetime.date.today()
        midnight = datetime.datetime.combine(today, datetime.time()).timestamp()
        if today != day:
            day = today
            with claude_lock:
                claude_msgs.clear()
            offsets = {}
        for f in glob.glob(f"{CLAUDE_DIR}/projects/**/*.jsonl", recursive=True):
            try:
                st = os.stat(f)
            except OSError:
                continue
            if st.st_mtime < midnight or offsets.get(f) == st.st_size:
                continue
            start = offsets.get(f, 0) if offsets.get(f, 0) <= st.st_size else 0
            try:
                with open(f, "rb") as fh:
                    fh.seek(start)
                    chunk = fh.read()
            except OSError:
                continue
            end = chunk.rfind(b"\n") + 1  # leave a half-written last line for next time
            offsets[f] = start + end
            for line in chunk[:end].splitlines():
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                t = _iso(d.get("timestamp"))
                if not t or t < midnight or d.get("type") not in ("user", "assistant"):
                    continue
                m = d.get("message") if isinstance(d.get("message"), dict) else {}
                with claude_lock:
                    if t >= claude_last["at"]:
                        claude_last.update(at=t, session=d.get("sessionId"),
                                           project=os.path.basename(d.get("cwd") or "") or claude_last["project"])
                        if m.get("model") and not m["model"].startswith("<"):
                            claude_last["model"] = _model_name(m["model"])
                    u = m.get("usage")
                    if d.get("type") == "assistant" and u:
                        claude_msgs[(m.get("id"), d.get("requestId"))] = (t, u.get("output_tokens") or 0, d.get("sessionId"))
        time.sleep(3)


def _read_token():
    # Claude Code refreshes this token and rewrites the file; only read it, never refresh it here.
    try:
        with open(f"{CLAUDE_DIR}/.credentials.json") as f:
            o = json.load(f).get("claudeAiOauth", {})
    except (OSError, ValueError):
        return None
    return o.get("accessToken") if o.get("expiresAt", 0) / 1000 > time.time() + 30 else None


def poll_claude_limits():
    wait = 0
    while True:
        time.sleep(wait)
        active = time.time() - max(claude_last["at"], claude_limits["rose_at"]) < ELSEWHERE_SECS
        wait = 60 if active else 180
        token = _read_token()
        if not token:
            continue
        req = urllib.request.Request(LIMITS_URL, headers={
            "Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20", "User-Agent": "bazzite-sensor-panel"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:
            wait = 600 if e.code == 429 else wait
            continue
        except (OSError, ValueError):
            continue

        def window(k):
            w = d.get(k) or {}
            return {"pct": w.get("utilization"), "resets_at": _iso(w.get("resets_at"))} if w else None
        spend = (d.get("spend") or {})
        money = lambda o: o["amount_minor"] / 10 ** o.get("exponent", 2) if o and o.get("amount_minor") is not None else None
        limits = {"five_hour": window("five_hour"), "seven_day": window("seven_day"),
                  "extra": {"used": money(spend.get("used")), "limit": money(spend.get("limit")),
                            "currency": (spend.get("used") or {}).get("currency")} if spend.get("enabled") else None}
        with claude_lock:
            old = (claude_limits["data"] or {}).get("five_hour") or {}
            new = limits["five_hour"] or {}
            if old.get("pct") is not None and new.get("pct") is not None and new["pct"] > old["pct"]:
                claude_limits["rose_at"] = time.time()
            claude_limits.update(data=limits, at=time.time())


def claude_status():
    now = time.time()
    with claude_lock:
        here = now - claude_last["at"] < ACTIVE_SECS
        elsewhere = not here and now - claude_limits["rose_at"] < ELSEWHERE_SECS
        msgs = list(claude_msgs.values())
        session = claude_last["session"]
        return {
            "active": here or elsewhere, "where": "here" if here else "elsewhere" if elsewhere else None,
            "model": claude_last["model"], "project": claude_last["project"],
            "session_output": sum(o for _, o, s in msgs if s == session) if session else None,
            "today_output": sum(o for _, o, _ in msgs),
            "output_per_min": sum(o for t, o, _ in msgs if now - t < 60),
            "limits": claude_limits["data"],
            "limits_age": round(now - claude_limits["at"]) if claude_limits["at"] else None,
        }


# ---- Now playing (MPRIS over D-Bus, via busctl) -----------------------------------------------

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH, MPRIS_PLAYER = "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player"
# Prefer these players when several are playing at once (matched against the bus name).
PREFERRED = ("audiotube", "youtube", "music", "chromium", "chrome", "firefox", "plasma-browser-integration")
ART_DIRS = ("/tmp/", "/run/user/", os.path.expanduser("~/.var/app/"), os.path.expanduser("~/.cache/"))

now_playing = {"playing": False}
art_file = None  # local path of the current album art, when the player gave us a file:// URL


def busctl(*args):
    try:
        out = subprocess.run(["busctl", "--user", "--json=short", *args],
                             capture_output=True, text=True, timeout=2)
        return out.stdout if out.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def mpris_players():
    out = busctl("list", "--no-pager", "--acquired")
    names = [b["name"] for b in json.loads(out)] if out else []
    return [n for n in names if n.startswith(MPRIS_PREFIX)]


def unwrap(v):
    return v.get("data") if isinstance(v, dict) else v


def read_player(name):
    out = busctl("get-property", name, MPRIS_PATH, MPRIS_PLAYER, "PlaybackStatus", "Metadata", "Position")
    if not out:
        return None
    lines = out.strip().splitlines()
    if len(lines) < 2:
        return None
    status = unwrap(json.loads(lines[0]))
    meta = {k: unwrap(v) for k, v in (unwrap(json.loads(lines[1])) or {}).items()}
    position = unwrap(json.loads(lines[2])) if len(lines) > 2 else None
    artist = meta.get("xesam:artist") or []
    return {
        "player": name[len(MPRIS_PREFIX):],
        "status": status,
        "title": meta.get("xesam:title") or "",
        "artist": ", ".join(artist) if isinstance(artist, list) else str(artist),
        "album": meta.get("xesam:album") or "",
        "art_url": meta.get("mpris:artUrl") or "",
        "length": (meta.get("mpris:length") or 0) / 1e6,
        "position": (position or 0) / 1e6,
    }


def rank(p):
    name = p["player"].lower()
    pref = next((i for i, k in enumerate(PREFERRED) if k in name), len(PREFERRED))
    return (p["status"] != "Playing", pref)


def resolve_art(url):
    """Return (url for the page, local file path or None)."""
    global art_file
    if url.startswith("file://"):
        path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
        if not os.path.isfile(path) and path.startswith("/tmp/"):
            # Flatpak apps (e.g. Chrome) have a private /tmp, exposed on the host under /run/user/<uid>/.flatpak/<app>/tmp
            found = glob.glob(f"/run/user/{os.getuid()}/.flatpak/*/tmp/{path[len('/tmp/'):]}")
            path = found[0] if found else path
        path = os.path.realpath(path)
        if path.startswith(ART_DIRS) and os.path.isfile(path):
            return f"/art?v={abs(hash((path, os.path.getmtime(path))))}", path
        return "", None
    if url.startswith(("http://", "https://")):
        return url, None
    return "", None


def poll_music():
    global now_playing, art_file
    while True:
        try:
            players = [p for p in map(read_player, mpris_players()) if p and p["title"]]
            best = min(players, key=rank) if players else None
            if best:
                art, art_file = resolve_art(best.pop("art_url"))
                best.update(art=art, playing=best["status"] == "Playing", t=time.time())
                now_playing = best
            else:
                now_playing, art_file = {"playing": False}, None
        except Exception:
            now_playing = {"playing": False}
        time.sleep(1)


# ---- Watchdog: restart the panel window if its page stops polling (e.g. Chrome's renderer died) ----

PROFILE = os.path.expanduser("~/.var/app/com.google.Chrome/data/sensor-panel")
STALL_SECS = 60
last_poll = 0.0  # time of the last /api request from the panel page


def panel_pids():
    out = subprocess.run(["pgrep", "-f", "--", f"--user-data-dir={PROFILE}"], capture_output=True, text=True)
    return [int(p) for p in out.stdout.split()]


def restart_panel():
    pids = panel_pids()
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        for _ in range(20):
            if not panel_pids():
                break
            time.sleep(0.25)
        pids = panel_pids()
        if not pids:
            break
    subprocess.Popen([os.path.join(HERE, "launch.sh")], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def watchdog():
    global last_poll
    while True:
        time.sleep(10)
        # Only act if the panel has polled before (so we know it's meant to be running) and is still open.
        if last_poll and time.time() - last_poll > STALL_SECS and panel_pids():
            restart_panel()
            last_poll = time.time()  # give the new window time to load before checking again


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        global last_poll
        if self.path.startswith("/api"):
            if self.headers.get("X-Sensor-Panel"):
                last_poll = time.time()
            body, ctype = json.dumps(sample()).encode(), "application/json"
        elif self.path.startswith("/health"):
            age = round(time.time() - last_poll, 1) if last_poll else None
            body, ctype = json.dumps({"panel_last_poll_secs_ago": age, "panel_pids": panel_pids()}).encode(), "application/json"
        elif self.path.startswith("/art"):
            path = art_file
            if not path or not os.path.isfile(path):
                self.send_error(404)
                return
            with open(path, "rb") as f:
                body = f.read()
            ctype = ("image/png" if body[:4] == b"\x89PNG" else
                     "image/webp" if body[:4] == b"RIFF" and body[8:12] == b"WEBP" else
                     "image/gif" if body[:3] == b"GIF" else "image/jpeg")
        elif urllib.parse.urlsplit(self.path).path in ("/", "/index.html"):
            with open(os.path.join(HERE, "panel.html"), "rb") as f:
                body, ctype = f.read(), "text/html; charset=utf-8"
        elif m := re.fullmatch(r"/themes/([a-z0-9-]+)\.css", urllib.parse.urlsplit(self.path).path):
            path = os.path.join(HERE, "themes", m[1] + ".css")
            if not os.path.isfile(path):
                self.send_error(404)
                return
            with open(path, "rb") as f:
                body, ctype = f.read(), "text/css; charset=utf-8"
        elif m := re.fullmatch(r"/themes/fonts/([A-Za-z0-9-]+)\.woff2", urllib.parse.urlsplit(self.path).path):
            # Fonts bundled with the themes: the panel can't rely on a CDN at startup.
            path = os.path.join(HERE, "themes", "fonts", m[1] + ".woff2")
            if not os.path.isfile(path):
                self.send_error(404)
                return
            with open(path, "rb") as f:
                body, ctype = f.read(), "font/woff2"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=poll_music, daemon=True).start()
    threading.Thread(target=watch_claude_logs, daemon=True).start()
    threading.Thread(target=poll_claude_limits, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
