#!/usr/bin/env python3
"""
Icecast 2.4 listener logger + small stats web page.

- Every POLL_SECONDS it asks Icecast's admin API who is listening (all mounts),
  looks up country/city/network owner (optional, GeoLite2), flags likely bots,
  and stores one row per listener in a single SQLite table.
- It also serves a page (index.html next to this file) + a JSON API on BIND:PORT.

Standard library only. `geoip2` is optional: without it you just get no locations.
Settings come from environment variables (see icecast-stats.env.example).
"""
import base64
import bisect
import ipaddress
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ---------------------------------------------------------------- settings
ICECAST_URL = os.environ.get("ICECAST_URL", "http://127.0.0.1:8000").rstrip("/")
ICECAST_USER = os.environ.get("ICECAST_USER", "admin")
ICECAST_PASS = os.environ.get("ICECAST_PASS", "")
DATA_DIR = os.environ.get("DATA_DIR", "/var/lib/icecast-stats")
DB_PATH = os.environ.get("DB_PATH", os.path.join(DATA_DIR, "stats.db"))


def _first_file(*names):
    """First of these files that exists in DATA_DIR (else the first name, which then just won't open)."""
    paths = [os.path.join(DATA_DIR, n) for n in names]
    return next((p for p in paths if os.path.exists(p)), paths[0])


# Free DB-IP "Lite" files (db-ip.com, CC BY 4.0) or MaxMind GeoLite2 files, dropped into DATA_DIR.
GEOIP_CITY = os.environ.get("GEOIP_CITY") or _first_file("dbip-city-lite.mmdb", "GeoLite2-City.mmdb")
GEOIP_ASN = os.environ.get("GEOIP_ASN") or _first_file("dbip-asn-lite.mmdb", "GeoLite2-ASN.mmdb")
BIND = os.environ.get("BIND", "127.0.0.1")  # set to your LAN (or Tailscale) IP
PORT = int(os.environ.get("PORT", "8080"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
MIN_SECONDS = int(os.environ.get("MIN_SECONDS", "30"))  # shorter = not counted as "real"
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "365"))  # 0 = keep forever
HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------- bot rules
# Rule 1: user agents that only scripts, crawlers, monitors and relays send (or none at all).
# (Not "okhttp": it is the HTTP library inside many Android radio apps used by real people.)
BOT_UA = re.compile(
    r"curl|wget|python|go-http|java/|libwww|httpclient|axios|node-fetch|"
    r"bot\b|crawl|spider|monitor|uptime|validator|^icecast|^-?$",
    re.I,
)
# Rule 2: data-centre address ranges, from a public list that is maintained for us
# (https://github.com/X4BNet/lists_vpn). People at home, work, a coffee shop or on mobile
# connect through ordinary ISPs, which are not on it. Re-downloaded every DC_REFRESH_DAYS.
DC_URLS = [
    "https://raw.githubusercontent.com/X4BNet/lists_vpn/main/output/datacenter/ipv4.txt",
    "https://raw.githubusercontent.com/X4BNet/lists_vpn/main/output/datacenter/ipv6.txt",
]
DC_FILE = os.environ.get("DC_FILE", os.path.join(DATA_DIR, "datacenter-ranges.txt"))
DC_REFRESH_DAYS = int(os.environ.get("DC_REFRESH_DAYS", "7"))
# Rule 3: streaming *software* (not something a person listens with) that stays connected
# for LONG_HOURS or more is a relay/recorder/monitor. The whole connection is flagged.
TOOL_UA = re.compile(r"^lavf/|gstreamer|^mozilla/5\.0$", re.I)  # ffmpeg, GStreamer, bare UA
LONG_SECONDS = int(float(os.environ.get("LONG_HOURS", "12")) * 3600)

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts          INTEGER NOT NULL,  -- unix time of the poll (same for every row of one poll)
    mount       TEXT,
    ip          TEXT,              -- NULL = placeholder row: poll worked, nobody listening
    user_agent  TEXT,
    connected_s INTEGER,
    country     TEXT,
    city        TEXT,
    asn_org     TEXT,
    is_bot      INTEGER NOT NULL DEFAULT 0, -- re-derived from the stored fields (see recheck)
    client_id   INTEGER,           -- Icecast's per-connection ID (same across polls of one connection)
    is_relay    INTEGER NOT NULL DEFAULT 0  -- bot connection that stayed up LONG_HOURS+ (restream,
                                            -- app proxy, recorder): counted as probably real
);
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts);
"""
COLUMNS = "ts, mount, ip, user_agent, connected_s, country, city, asn_org, is_bot, client_id, is_relay"


def migrate(db):
    """Bring databases created by older versions up to the current schema."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(samples)")}
    if "client_id" not in cols:
        db.execute("ALTER TABLE samples ADD COLUMN client_id INTEGER")
    if "is_relay" not in cols:
        db.execute("ALTER TABLE samples ADD COLUMN is_relay INTEGER NOT NULL DEFAULT 0")
    db.commit()

# ---------------------------------------------------------------- geoip (optional)
try:
    import geoip2.database
except ImportError:
    geoip2 = None


def _open(path):
    if geoip2 and os.path.exists(path):
        return geoip2.database.Reader(path)
    return None


city_db = _open(GEOIP_CITY)
asn_db = _open(GEOIP_ASN)


def normalize_ip(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip, None
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return str(addr), addr


def geolocate(addr):
    """Return (country, city, asn_org) for an ipaddress object."""
    if addr is None:
        return None, None, None
    if addr.is_private or addr.is_loopback:
        return "LAN", None, None
    country = city = org = None
    if city_db:
        try:
            r = city_db.city(addr)
            country, city = r.country.iso_code, r.city.name
        except Exception:
            pass
    if asn_db:
        try:
            org = asn_db.asn(addr).autonomous_system_organization
        except Exception:
            pass
    return country, city, org


# ---------------------------------------------------------------- data-centre ranges
_dc = {4: ([], []), 6: ([], [])}  # per IP version: sorted range starts, matching range ends


def refresh_datacenters():
    """Download the data-centre list if missing or older than DC_REFRESH_DAYS. True if updated."""
    try:
        if time.time() - os.path.getmtime(DC_FILE) < DC_REFRESH_DAYS * 86400:
            return False
    except OSError:
        pass  # no file yet
    parts = []
    for url in DC_URLS:
        with urllib.request.urlopen(url, timeout=60) as r:
            parts.append(r.read().decode("utf-8", "replace"))
    text = "\n".join(parts)
    if text.count("\n") < 1000:
        raise ValueError("downloaded data-centre list looks truncated; keeping the old one")
    tmp = DC_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, DC_FILE)
    return True


def load_datacenters():
    """Load DC_FILE into merged, sorted ranges for fast lookups. Returns the range count."""
    global _dc
    ranges = {4: [], 6: []}
    try:
        lines = Path(DC_FILE).read_text(encoding="utf-8").split()
    except OSError:
        lines = []
    for line in lines:
        try:
            n = ipaddress.ip_network(line, strict=False)
        except ValueError:
            continue
        ranges[n.version].append((int(n.network_address), int(n.broadcast_address)))
    new = {}
    for v, rs in ranges.items():
        merged = []
        for s, e in sorted(rs):
            if merged and s <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        new[v] = ([s for s, _ in merged], [e for _, e in merged])
    _dc = new
    is_datacenter.cache_clear()
    return sum(len(v[0]) for v in new.values())


@lru_cache(maxsize=200_000)
def is_datacenter(ip):
    _, addr = normalize_ip(ip or "")
    if addr is None:
        return False
    starts, ends = _dc[addr.version]
    i = bisect.bisect_right(starts, int(addr)) - 1
    return i >= 0 and int(addr) <= ends[i]


# ---------------------------------------------------------------- the bot test
def classify(ip, ua, connected_s):
    """Bot verdict for one row. Rule 3's "whole connection" part is applied in recheck()."""
    ua = ua or ""
    if BOT_UA.search(ua):                                            # rule 1
        return 1
    if is_datacenter(ip):                                            # rule 2
        return 1
    if TOOL_UA.search(ua) and (connected_s or 0) >= LONG_SECONDS:    # rule 3
        return 1
    return 0


def is_tool(ua):
    return int(bool(TOOL_UA.search(ua or "")))


def recheck(db, since=0, quiet=False):
    """Re-apply geo data and the bot test to stored rows with ts >= since (0 = all of them)."""
    t0 = time.time()
    p = {"since": since, "long": LONG_SECONDS}
    filled = 0
    if city_db or asn_db:
        cache = {}

        def geo(ip, i):
            if ip not in cache:
                cache[ip] = geolocate(normalize_ip(ip)[1])
            return cache[ip][i]

        db.create_function("geo", 2, geo, deterministic=True)
        filled = db.execute(
            "UPDATE samples SET country = COALESCE(country, geo(ip, 0)), "
            "city = COALESCE(city, geo(ip, 1)), asn_org = COALESCE(asn_org, geo(ip, 2)) "
            "WHERE ip IS NOT NULL AND ts >= :since AND (country IS NULL OR asn_org IS NULL)", p
        ).rowcount
    db.create_function("classify", 3, classify, deterministic=True)
    db.create_function("is_tool", 1, is_tool, deterministic=True)
    # Rule 3, whole connection: connections (Icecast ID + IP + player) that ever reached
    # LONG_SECONDS with streaming software are flagged from their first minute on.
    db.execute("DROP TABLE IF EXISTS temp.long_conn")
    db.execute("CREATE TEMP TABLE long_conn (client_id INTEGER, ip TEXT, ua TEXT)")
    db.execute(
        "INSERT INTO long_conn SELECT DISTINCT client_id, ip, user_agent FROM samples "
        "WHERE ts >= :since AND client_id IS NOT NULL AND connected_s >= :long AND is_tool(user_agent)", p
    )
    db.execute("CREATE INDEX temp.long_conn_k ON long_conn (client_id, ip, ua)")
    verdict = (
        "(CASE WHEN classify(ip, user_agent, connected_s) THEN 1 "
        "WHEN client_id IS NOT NULL AND EXISTS (SELECT 1 FROM long_conn l WHERE "
        "l.client_id = samples.client_id AND l.ip = samples.ip AND l.ua = samples.user_agent) THEN 1 "
        "ELSE 0 END)"
    )
    changed = db.execute(
        f"UPDATE samples SET is_bot = {verdict} WHERE ip IS NOT NULL AND ts >= :since AND is_bot != {verdict}", p
    ).rowcount
    # Relays: bot connections that ever stayed up LONG_SECONDS, flagged from their first minute.
    db.execute("DELETE FROM long_conn")
    db.execute(
        "INSERT INTO long_conn SELECT DISTINCT client_id, ip, user_agent FROM samples "
        "WHERE ts >= :since AND client_id IS NOT NULL AND connected_s >= :long AND is_bot = 1", p
    )
    relay = (
        "(CASE WHEN is_bot = 0 THEN 0 WHEN connected_s >= :long THEN 1 "
        "WHEN client_id IS NOT NULL AND EXISTS (SELECT 1 FROM long_conn l WHERE "
        "l.client_id = samples.client_id AND l.ip = samples.ip AND l.ua = samples.user_agent) THEN 1 "
        "ELSE 0 END)"
    )
    changed += db.execute(
        f"UPDATE samples SET is_relay = {relay} WHERE ip IS NOT NULL AND ts >= :since AND is_relay != {relay}", p
    ).rowcount
    db.execute("DROP TABLE temp.long_conn")
    db.commit()
    if not quiet or filled or changed:
        print(f"recheck{' (recent)' if since else ''}: geo looked up for {filled} rows, "
              f"bot verdict changed on {changed} rows ({time.time() - t0:.1f}s)", flush=True)


# ---------------------------------------------------------------- icecast
def admin_get(command, **params):
    url = f"{ICECAST_URL}/admin/{command}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    token = base64.b64encode(f"{ICECAST_USER}:{ICECAST_PASS}".encode()).decode()
    req.add_header("Authorization", "Basic " + token)
    with urllib.request.urlopen(req, timeout=10) as r:
        return ET.fromstring(r.read())


def child_text(el, name):
    """Case-insensitive child lookup (Icecast's tag casing is inconsistent)."""
    name = name.lower()
    for c in el:
        if c.tag.lower() == name:
            return (c.text or "").strip()
    return ""


def poll_once(db):
    ts = int(time.time())
    mounts = [s.get("mount") for s in admin_get("listmounts").iter("source")]
    rows = []
    for mount in mounts:
        tree = admin_get("listclients", mount=mount)
        listeners = list(tree.iter("listener"))
        if not listeners:
            rows.append((ts, mount, None, None, None, None, None, None, 0, None, 0))
        for l in listeners:
            ip, addr = normalize_ip(child_text(l, "IP"))
            ua = child_text(l, "UserAgent")
            try:
                connected = int(child_text(l, "Connected") or 0)
            except ValueError:
                connected = 0
            try:
                client_id = int(child_text(l, "ID"))
            except ValueError:
                client_id = None
            country, city, org = geolocate(addr)
            bot = classify(ip, ua, connected)
            relay = int(bool(bot) and connected >= LONG_SECONDS)  # earlier rows: hourly recheck
            rows.append((ts, mount, ip, ua, connected, country, city, org, bot, client_id, relay))
    if not mounts:  # source offline: still record "0 listeners", not a gap
        rows.append((ts, None, None, None, None, None, None, None, 0, None, 0))
    db.executemany(f"INSERT INTO samples ({COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    db.commit()


def connect():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    return db


def update_datacenters():
    """Refresh the data-centre list if it is due; reload it. True if the list changed."""
    try:
        updated = refresh_datacenters()
    except Exception as e:  # offline etc.: keep using the copy we have
        print(f"data-centre list download failed: {e}", flush=True)
        updated = False
    if updated or not _dc[4][0]:
        n = load_datacenters()
        print(f"data-centre list: {n} ranges{' (downloaded)' if updated else ''}", flush=True)
    return updated


def poller():
    db = connect()
    update_datacenters()
    try:
        recheck(db)  # everything: the rules may have changed since the last start
    except Exception as e:
        print(f"recheck failed: {e}", flush=True)
    last_prune = last_recheck = time.time()
    while True:
        started = time.time()
        try:
            poll_once(db)
        except Exception as e:  # Icecast down etc.: no rows -> shows as a gap
            print(f"poll failed: {e}", flush=True)
        if started - last_recheck > 3600:
            # Hourly: catch connections that just crossed LONG_HOURS (and flag their earlier
            # rows). After a new data-centre list, re-check the whole history.
            try:
                if update_datacenters():
                    recheck(db)
                else:
                    recheck(db, since=int(started) - LONG_SECONDS - 86400, quiet=True)
            except Exception as e:
                print(f"recheck failed: {e}", flush=True)
            last_recheck = started
        if RETENTION_DAYS and started - last_prune > 3600:
            db.execute("DELETE FROM samples WHERE ts < ?", (int(started) - RETENTION_DAYS * 86400,))
            db.commit()
            last_prune = started
        time.sleep(max(1, POLL_SECONDS - (time.time() - started)))


# ---------------------------------------------------------------- web
# "Probably real": people connecting directly, plus relays (which may carry listeners).
REAL = "(ip IS NOT NULL AND (is_bot = 0 OR is_relay = 1) AND connected_s >= :min)"


def stats(hours):
    now = int(time.time())
    since = now - hours * 3600
    # Aim for ~720 points on the chart; each point = max within its bucket.
    bucket = max(POLL_SECONDS, (hours * 3600 // 720) // 60 * 60)
    p = {"since": since, "min": MIN_SECONDS, "b": bucket}
    db = connect()
    db.row_factory = sqlite3.Row
    per_poll = f"""
        SELECT ts, COUNT(ip) AS total, SUM({REAL}) AS real
        FROM samples WHERE ts >= :since GROUP BY ts"""

    series, prev = [], None
    for r in db.execute(
        f"SELECT (ts / :b) * :b AS t, MAX(total) AS total, MAX(real) AS real "
        f"FROM ({per_poll}) GROUP BY t ORDER BY t", p
    ):
        if prev is not None and r["t"] - prev > 2.5 * bucket:
            series.append([prev + bucket, None, None])  # break the line: logger was down
        series.append([r["t"], r["total"], r["real"]])
        prev = r["t"]

    peak_total = db.execute(f"SELECT ts, total FROM ({per_poll}) ORDER BY total DESC LIMIT 1", p).fetchone()
    peak_real = db.execute(f"SELECT ts, real FROM ({per_poll}) ORDER BY real DESC LIMIT 1", p).fetchone()
    last_ts = db.execute("SELECT MAX(ts) FROM samples").fetchone()[0]
    current = [
        dict(r)
        for r in db.execute(
            # kind: a bot connection that stays up LONG_HOURS+ is a "relay" (restream, app proxy,
            # recorder): it may carry listeners we can't see. Short-lived bots are just "bot".
            "SELECT mount, ip, user_agent, connected_s, country, city, asn_org, is_bot, client_id, "
            "CASE WHEN is_relay = 1 THEN 'relay' WHEN is_bot = 0 THEN 'listener' ELSE 'bot' END AS kind "
            "FROM samples WHERE ts = ? AND ip IS NOT NULL ORDER BY connected_s DESC",
            (last_ts,),
        )
    ]
    countries = [
        dict(r)
        for r in db.execute(
            f"SELECT COALESCE(country, '?') AS country, COUNT(DISTINCT ip) AS ips "
            f"FROM samples WHERE ts >= :since AND {REAL} GROUP BY 1 ORDER BY 2 DESC LIMIT 20",
            p,
        )
    ]
    unique_real = db.execute(
        f"SELECT COUNT(DISTINCT ip) FROM samples WHERE ts >= :since AND {REAL}", p
    ).fetchone()[0]
    db.close()
    return {
        "now": now,
        "hours": hours,
        "bucket_s": bucket,
        "min_seconds": MIN_SECONDS,
        "long_seconds": LONG_SECONDS,
        # Which geolocation data is in use, so the page can credit it (DB-IP's licence asks for that).
        "geoip": ("dbip" if "dbip" in os.path.basename(GEOIP_CITY).lower() else "maxmind") if city_db else None,
        "last_poll": last_ts,
        "series": series,
        "peak_total": dict(peak_total) if peak_total else None,
        "peak_real": dict(peak_real) if peak_real else None,
        "unique_real_ips": unique_real,
        "current": current,
        "countries": countries,
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/":
            self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/api/stats":
            q = urllib.parse.parse_qs(url.query)
            try:
                hours = min(max(int(q.get("hours", ["24"])[0]), 1), 24 * 400)
            except ValueError:
                hours = 24
            self._send(200, json.dumps(stats(hours)).encode(), "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, *args):  # keep journal quiet
        pass


def main():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    db = connect()
    db.executescript(SCHEMA)
    migrate(db)
    db.close()
    print(
        f"icecast-stats: polling {ICECAST_URL} every {POLL_SECONDS}s, "
        f"geoip={'on' if city_db else 'off'}, serving http://{BIND}:{PORT}/",
        flush=True,
    )
    threading.Thread(target=poller, daemon=True).start()
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
